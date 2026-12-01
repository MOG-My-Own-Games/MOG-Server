from __future__ import annotations

from pathlib import Path as FsPath
from pathlib import PurePosixPath
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, UploadFile, status
from fastapi.responses import FileResponse
from handler.visibility import check_visible
from handler import controller_support, titles
from handler import merge as merge_handler
from handler.auth import AdminUser, CurrentUser
from handler.database import (
    db_game_handler,
    db_install_session_handler,
    db_library_handler,
    db_playtime_handler,
    db_saves_handler,
)
from handler.filesystem import fs_game_handler
from handler.filesystem.installer_detection import category_for_path
from handler import media as media_handler
from handler import local_icons, media_uploads
from handler import video_handler
from handler.metadata import hltb_handler, igdb_handler, ludusavi_handler, providers, sgdb_handler, web
from handler import mods as mods_handler
from handler.notifications import notify_mod_downloaded, notify_mod_zipped
from handler.saves import purge_game
from handler.sizes import game_sizes
from handler.scan_handler import import_key
from handler.scrape_handler import promote_source, refresh_game, remove_match, rematch_imported_in_background, scrape_imported_in_background, search_name, set_match, set_sgdb_game
from logger.logger import log
from models.game import FS_NAME_MAX_LENGTH, NAME_MAX_LENGTH, Game
from models.install_session import InstallSessionState
from starlette.concurrency import run_in_threadpool
from utils.image_cache import COVER_MAX_HEIGHT, cached_image, cached_local, media_type
from utils.install_cache import session_cache_dir

from endpoints.responses.game import (
    GameFileSchema,
    GameFilesSchema,
    GameImportForm,
    GameMergeForm,
    GameMergePreviewSchema,
    GameSchema,
    GameSizeSchema,
    GameSizesSchema,
    GameUpdateForm,
    MediaSelectionForm,
    ModJobSchema,
    ModSchema,
    ModsSchema,
    SavePathsSchema,
)

router = APIRouter(prefix="/games", tags=["games"])


def _installed_game_ids(user_id: int) -> set[int]:
    return {
        s.game_id
        for s in db_install_session_handler.get_dashboard_sessions_for_user(user_id)
        if s.state == InstallSessionState.DONE and session_cache_dir(s.id).is_dir()
    }


_NO_PAD = {"controller_support": None, "controller_support_manual": None, "controller_support_detected": None}  # the switch is off


@router.get("")
async def list_games(user: CurrentUser, library_id: int | None = None) -> list[GameSchema]:
    if library_id is not None and not user.is_admin and library_id in user.hidden_library_ids:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    # The title of a game takes in its versions of other libraries too, so the whole library is read even for one folder.
    everything = db_game_handler.get_all_games()
    if not user.is_admin and user.hidden_library_ids:
        everything = [g for g in everything if g.library_id not in user.hidden_library_ids]
    games = [g for g in everything if library_id is None or g.library_id == library_id]
    members = titles.groups(everything)
    installed = _installed_game_ids(user.id)
    with_saves = db_saves_handler.game_ids_with_saves()
    last_played = db_saves_handler.last_saved_by_game(user.id)
    last_played_on = db_saves_handler.last_saved_on_by_game(user.id)
    playtime = db_playtime_handler.seconds_by_game(user.id)
    hide_pad = not controller_support.is_enabled()  # the switch is off: the games go out with no word on gamepads

    def played_last(ids: list[int]) -> int | None:
        return max((i for i in ids if last_played.get(i)), key=lambda i: last_played[i], default=None)

    out = []
    for g in games:
        ids = members[g.id]
        newest = played_last(ids)
        out.append(
            GameSchema.model_validate(g).model_copy(
                update={
                    "installed": g.id in installed,
                    "saves_only": g.missing_from_fs and g.id in with_saves,
                    "last_played": last_played.get(newest),
                    "last_played_on": last_played_on.get(newest),
                    "playtime_seconds": sum(playtime.get(i, 0) for i in ids),
                    **(_NO_PAD if hide_pad else {}),
                }
            )
        )
    return out


@router.get("/revision")
async def games_revision(user: CurrentUser) -> dict:
    """What changed in the library, in one short value: a client that sees it differ from the last one it saw reloads
    the games. Games in libraries hidden from the user do not count."""
    hidden = [] if user.is_admin else user.hidden_library_ids
    return {"revision": db_game_handler.revision(hidden)}


@router.post("/import")
async def import_game(user: CurrentUser, form: GameImportForm) -> GameSchema:
    """Add a game a client has on disk outside MOG, so its saves can be synced. It has no files here: it shows as saves only
    (`imported`) until a scan finds a folder named like it. With a `library_id` it is listed under that library, which is only a
    label: nothing is written into the library's folder. Importing a name that is already imported gives back that entry,
    so a second machine joins the first one's saves instead of making a copy."""
    name = " ".join(form.name.split())
    key = import_key(name)
    if not key:
        raise HTTPException(status_code=422, detail="The name has no letters or digits")
    if form.library_id is not None:
        library = db_library_handler.get_library(form.library_id)
        if library is None or (not user.is_admin and library.id in user.hidden_library_ids):
            raise HTTPException(status_code=404, detail="Library not found")
    # A port is found by its launcher's id (its name is changed by the match with the original game); a game that is not one never
    # takes a port's entry, whatever the two are called.
    imported = [
        g for g in db_game_handler.get_imported_games() if user.is_admin or g.library_id not in user.hidden_library_ids
    ]
    title = " ".join((form.title or "").split())
    claimed = False
    if form.port:
        game = next((g for g in imported if g.port == form.port), None)
        # The client says it is this entry it holds, to be matched again as the game (a match made by the port's own name was wrong).
        claimed = game is not None and form.claim_id == game.id
        if game is None:
            # An entry made before ports were told apart: the one the client names, else the one called like the port. Only an imported
            # game with no port is taken; saves, play time and the id stay with it.
            game = next(
                (
                    g
                    for g in imported
                    if not g.port
                    and (g.id == form.claim_id if form.claim_id else key in (import_key(g.fs_name), import_key(g.name)))
                ),
                None,
            )
            claimed = game is not None
    else:
        game = next((g for g in imported if not g.port and key in (import_key(g.fs_name), import_key(g.name))), None)
    if claimed:
        # It is the original game's now: matched again as that, not as the port it was named by.
        db_game_handler.update_game(
            game.id,
            {
                "port": form.port,
                **({"name": title[:NAME_MAX_LENGTH]} if title else {}),
                "title_key": None,
                "igdb_id": form.igdb_id,
                "igdb_metadata": {},
                "metadata_source": None,
                "provider_ids": {},
                "provider_misses": {},
                "sgdb_id": None,
            },
        )
        log.info(f"Imported game #{game.id} ({game.name}) is the port {form.port} of {title or name}: matched again as that game")
        rematch_imported_in_background(game.id)
    elif game is None:
        game = db_game_handler.add_game(
            Game(
                library_id=form.library_id,
                fs_name=name[:FS_NAME_MAX_LENGTH],
                # The port is matched under the original game's name, so it is a version of that title; its own name stays in fs_name.
                name=title if form.port and title else name,
                igdb_id=form.igdb_id if form.port else None,
                port=form.port,
                imported=True,
                missing_from_fs=True,
            )
        )
        scrape_imported_in_background(game.id)
    elif game.library_id is None and form.library_id is not None:
        db_game_handler.update_game(game.id, {"library_id": form.library_id})  # filed now; it was not before
    return await get_game(user, game.id)


@router.get("/missing")
async def list_missing_games(user: AdminUser) -> list[GameSchema]:
    """Games a scan could not find. A game kept for its saves (`saves_only`) or added from a client for them (`imported`) has no
    folder on purpose, so it is not listed: there is nothing to look for, and nothing to clear."""
    with_saves = db_saves_handler.game_ids_with_saves()
    return [
        GameSchema.model_validate(g).model_copy(update={"saves_only": False})
        for g in db_game_handler.get_missing_games()
        if g.id not in with_saves and not g.imported
    ]


@router.delete("/missing")
async def clear_missing_games(user: AdminUser) -> dict:
    """Forget the missing games; those that still have saves stay (delete one to remove its saves too)."""
    kept = len(db_saves_handler.game_ids_with_saves() & {g.id for g in db_game_handler.get_missing_games()})
    return {"cleared": db_game_handler.delete_missing_games(), "kept_with_saves": kept}


@router.delete("/{id}")
async def delete_missing_game(
    user: AdminUser, id: Annotated[int, Path(ge=1)], delete_saves: bool = False
) -> None:
    """Only for games a scan flagged as missing: a present game would just be re-added.

    A game that still has saves is refused with 409 `has_saves` (and what would be lost) unless
    `delete_saves` says to delete those too."""
    game = check_visible(user, db_game_handler.get_game(id))
    if not game.missing_from_fs:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Game is not missing from disk")
    versions, size_bytes = db_saves_handler.summary(game_id=id)
    if versions and not delete_saves:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "has_saves", "versions": versions, "size_bytes": size_bytes},
        )
    await run_in_threadpool(purge_game, id)
    media_uploads.purge(id)
    db_game_handler.delete_game(id)


@router.get("/{id}")
async def get_game(user: CurrentUser, id: Annotated[int, Path(ge=1)]) -> GameSchema:
    game = check_visible(user, db_game_handler.get_game(id))
    installed = game.id in _installed_game_ids(user.id)
    saves_only = game.missing_from_fs and game.id in db_saves_handler.game_ids_with_saves()
    ids = titles.version_ids(game, user)
    played = db_saves_handler.last_saved_by_game(user.id)
    played_on = db_saves_handler.last_saved_on_by_game(user.id)
    newest = max((i for i in ids if played.get(i)), key=lambda i: played[i], default=None)
    return GameSchema.model_validate(game).model_copy(
        update={
            "installed": installed,
            "saves_only": saves_only,
            "last_played": played.get(newest),
            "last_played_on": played_on.get(newest),
            "playtime_seconds": db_playtime_handler.summary_for_games(user.id, ids)[0],
            **(_NO_PAD if not controller_support.is_enabled() else {}),
        }
    )


def _image_path(url: str | None, max_height: int | None) -> FsPath | None:
    """The file to serve for an artwork URL: our own upload (shrunk for a cover), or the provider's image from the cache."""
    if not url:
        return None
    if media_uploads.is_upload(url):
        own = media_uploads.path_for(url)
        return (cached_local(own, max_height) if max_height else own) if own is not None and own.is_file() else None
    return cached_image(url, max_height)


def _serve_image(url: str | None, max_height: int | None = None) -> FileResponse:
    path = _image_path(url, max_height)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return FileResponse(path, media_type=media_type(path), headers={"Cache-Control": "private, max-age=86400"})


@router.get("/{id}/cover")
async def get_game_cover(user: CurrentUser, id: Annotated[int, Path(ge=1)]) -> FileResponse:
    """The cover through this server (cached, shrunk), for clients that cannot reach the CDN quickly."""
    game = check_visible(user, db_game_handler.get_game(id))
    url = game.cover_path or ((game.igdb_metadata or {}).get("cover") or {}).get("url")
    return await run_in_threadpool(_serve_image, url, COVER_MAX_HEIGHT)


def _chosen_url(game, kind: str) -> str | None:
    url = ((game.media or {}).get(kind) or {}).get("url")
    if url is None and kind == "cover":
        url = game.cover_path or ((game.igdb_metadata or {}).get("cover") or {}).get("url")
    return url


@router.get("/{id}/media/candidates")
async def get_media_candidates(user: AdminUser, id: Annotated[int, Path(ge=1)]) -> dict:
    """Every artwork the providers offer for this game, by kind, with the current choice and the
    providers' own default for each: what the scrape dialog shows."""
    game = check_visible(user, db_game_handler.get_game(id))
    found = await run_in_threadpool(media_handler.candidates, game)
    return {"candidates": found, "defaults": media_handler.defaults(found), "selected": game.media or {}}


@router.get("/{id}/media/local-icons")
async def get_local_icons(user: AdminUser, id: Annotated[int, Path(ge=1)]) -> dict:
    """Only the icons found in the game's own folder (the `local` ones of the icon candidates), without asking the providers:
    what the edit form offers beside an upload. Declared before `/media/{kind}`, which would take it for a kind."""
    game = check_visible(user, db_game_handler.get_game(id))
    return {"candidates": await run_in_threadpool(local_icons.candidates, game)}


@router.put("/{id}/media")
async def choose_media(user: AdminUser, id: Annotated[int, Path(ge=1)], data: MediaSelectionForm) -> GameSchema:
    """Set the artwork used for each kind named in the body (null clears it). Only images from
    the providers' own hosts are accepted."""
    game = check_visible(user, db_game_handler.get_game(id))
    media = dict(game.media or {})
    update: dict = {}
    uploaded = media_uploads.uploaded_kinds(media)
    cleared = set(game.media_cleared or [])
    for kind, url in data.model_dump(exclude_unset=True).items():
        cleared = cleared | {kind} if url is None else cleared - {kind}
        if kind in uploaded and url != (media.get(kind) or {}).get("url"):
            media_uploads.remove(media[kind]["url"])  # the upload is replaced or cleared: its file goes
        if url is None:
            media.pop(kind, None)
            if kind == "cover":
                update["cover_path"] = None
            continue
        if kind == "icon" and (found := local_icons.read(url, id)) is not None:  # an icon of the game's folder becomes an upload
            try:
                url = await run_in_threadpool(media_uploads.store, id, "icon", found)
            except media_uploads.UploadRefused as e:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
            media[kind] = {"url": url, "source": media_uploads.UPLOAD}
            continue
        chosen = media_handler.selection(url)
        if chosen is None and media_uploads.is_upload(url) and url == (game.media or {}).get(kind, {}).get("url"):
            chosen = (game.media or {})[kind]  # the upload that is already the choice, sent again
        if chosen is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{kind}: not an image from a known provider")
        media[kind] = chosen
        if kind == "cover":
            update["cover_path"] = url
    updated = db_game_handler.update_game(id, {**update, "media": media, "media_cleared": sorted(cleared)})
    for sibling in titles.versions(game, user)[1:]:  # the artwork is the title's: every version has it
        for kind in data.model_dump(exclude_unset=True):
            await run_in_threadpool(titles.share_artwork, sibling, kind, media.get(kind))
    return GameSchema.model_validate(updated)


@router.post("/{id}/media/{kind}")
async def upload_game_media(
    user: AdminUser, id: Annotated[int, Path(ge=1)], kind: str, file: UploadFile
) -> GameSchema:
    """Use an image of the person's own as the game's artwork of this kind (cover, banner, hero, logo or icon). A PNG, JPEG,
    WebP, GIF, AVIF, BMP or TIFF up to 10 MiB; it replaces the earlier choice of that kind, and a scrape does not replace it."""
    if kind not in media_handler.KINDS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    game = check_visible(user, db_game_handler.get_game(id))
    data = await file.read(media_uploads.MAX_UPLOAD_BYTES + 1)
    try:
        url = await run_in_threadpool(media_uploads.store, id, kind, data)
    except media_uploads.UploadRefused as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    media = dict(game.media or {})
    previous = (media.get(kind) or {}).get("url")
    if previous and previous != url:
        media_uploads.remove(previous)
    media[kind] = {"url": url, "source": media_uploads.UPLOAD}
    update: dict = {"media": media, "media_cleared": sorted(set(game.media_cleared or []) - {kind})}
    if kind == "cover":
        update["cover_path"] = url
    updated = db_game_handler.update_game(id, update)
    for sibling in titles.versions(game, user)[1:]:
        await run_in_threadpool(titles.share_artwork, sibling, kind, media[kind])
    return GameSchema.model_validate(updated)


@router.get("/{id}/media/{kind}")
async def get_game_media(user: CurrentUser, id: Annotated[int, Path(ge=1)], kind: str) -> FileResponse:
    """One kind of the game's artwork through this server (cached), for clients building their own entries."""
    if kind not in media_handler.KINDS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    game = check_visible(user, db_game_handler.get_game(id))
    return await run_in_threadpool(_serve_image, _chosen_url(game, kind), COVER_MAX_HEIGHT if kind == "cover" else None)


@router.get("/{id}/videos")
async def get_game_videos(user: CurrentUser, id: Annotated[int, Path(ge=1)]) -> dict:
    """The game's intro and gameplay videos (YouTube ids, to be embedded), in the order to show them: from
    IGDB when it lists them, else searched for. A search that fails just leaves that video out."""
    game = check_visible(user, db_game_handler.get_game(id))
    videos = await run_in_threadpool(
        video_handler.find_videos, game.id, game.name, (game.igdb_metadata or {}).get("videos")
    )
    return {"videos": videos}


@router.get("/{id}/screenshots/{index}")
async def get_game_screenshot(
    user: CurrentUser, id: Annotated[int, Path(ge=1)], index: Annotated[int, Path(ge=0)]
) -> FileResponse:
    game = check_visible(user, db_game_handler.get_game(id))
    shots = (game.igdb_metadata or {}).get("screenshots") or []
    url = shots[index].get("url") if index < len(shots) else None
    return await run_in_threadpool(_serve_image, url, None)


def _visible_game(user, game_id: int):
    return check_visible(user, db_game_handler.get_game(game_id))


def _mod_of(user, game_id: int, name: str):
    game = _visible_game(user, game_id)
    mod = mods_handler.find_mod(fs_game_handler.get_game_root_abs_path(game), name)
    if mod is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such mod")
    return mod


def _job_schema(mod, job) -> ModJobSchema:
    if mod.kind != mods_handler.KIND_FOLDER:  # an archive or a file needs no zipping
        return ModJobSchema(name=mod.name, state="ready", bytes_done=mod.size_bytes, bytes_total=mod.size_bytes)
    if job is None:
        return ModJobSchema(name=mod.name, state="idle", bytes_total=mod.size_bytes)
    return ModJobSchema(
        name=mod.name, state=job.state, bytes_done=job.bytes_done, bytes_total=job.bytes_total, error=job.error
    )


@router.get("/{id}/mods")
async def list_game_mods(user: CurrentUser, id: Annotated[int, Path(ge=1)]) -> ModsSchema:
    """The game's mods: every folder or archive directly inside its mods folder is one."""
    game = _visible_game(user, id)
    found = await run_in_threadpool(mods_handler.list_mods, fs_game_handler.get_game_root_abs_path(game))
    return ModsSchema(
        mods=[ModSchema(name=m.name, kind=m.kind, size_bytes=m.size_bytes, file_count=m.file_count) for m in found]
    )


@router.post("/{id}/mods/{name}/prepare")
async def prepare_game_mod(user: CurrentUser, id: Annotated[int, Path(ge=1)], name: str) -> ModJobSchema:
    """Get a mod ready to download: a folder is zipped in the background (poll `/status`), and the user is told
    by a notification when it is done; an archive or a file is ready at once."""
    mod = await run_in_threadpool(_mod_of, user, id, name)
    if mod.kind != mods_handler.KIND_FOLDER:
        return _job_schema(mod, None)
    game_id = id
    job = await run_in_threadpool(
        mods_handler.start_zip,
        game_id,
        mod,
        user.id,
        lambda error: notify_mod_zipped(user.id, game_id, mod.name, error),
    )
    return _job_schema(mod, job)


@router.post("/{id}/mods/{name}/cancel")
async def cancel_game_mod(user: CurrentUser, id: Annotated[int, Path(ge=1)], name: str) -> ModJobSchema:
    """Stop zipping a mod (nothing happens when it is not being zipped)."""
    mod = await run_in_threadpool(_mod_of, user, id, name)
    mods_handler.cancel_zip(id, mod.name)
    return _job_schema(mod, mods_handler.job_for(id, mod.name))


@router.post("/{id}/mods/{name}/downloaded")
async def game_mod_downloaded(
    user: CurrentUser, id: Annotated[int, Path(ge=1)], name: str, machine: Annotated[str | None, Query(max_length=64)] = None
) -> None:
    """A client says it has the mod now: the user finds that in their notifications."""
    mod = await run_in_threadpool(_mod_of, user, id, name)
    notify_mod_downloaded(user.id, id, mod.name, machine)


@router.get("/{id}/mods/{name}/status")
async def game_mod_status(user: CurrentUser, id: Annotated[int, Path(ge=1)], name: str) -> ModJobSchema:
    mod = await run_in_threadpool(_mod_of, user, id, name)
    return _job_schema(mod, mods_handler.job_for(id, mod.name))


@router.get("/{id}/mods/{name}/download")
async def download_game_mod(user: CurrentUser, id: Annotated[int, Path(ge=1)], name: str) -> FileResponse:
    """The mod as one file: the archive or file itself, or the zip made of its folder (409 until it is ready)."""
    mod = await run_in_threadpool(_mod_of, user, id, name)
    if mod.kind != mods_handler.KIND_FOLDER:
        return FileResponse(mod.path, filename=mod.path.name, media_type="application/octet-stream")
    job = mods_handler.job_for(id, mod.name)
    if job is None or job.state != "ready" or job.path is None or not job.path.is_file():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The mod is not zipped yet")
    return FileResponse(job.path, filename=f"{mod.name}.zip", media_type="application/zip")


@router.get("/{id}/size")
async def get_game_size(user: CurrentUser, id: Annotated[int, Path(ge=1)]) -> GameSizeSchema:
    """What the game's folder (or file) takes on the server's disk."""
    game = check_visible(user, db_game_handler.get_game(id))
    sizes = await run_in_threadpool(game_sizes, game)
    return GameSizeSchema(size_bytes=sizes.installer, file_count=sizes.files)


@router.get("/{id}/save-paths")
async def get_game_save_paths(user: CurrentUser, id: Annotated[int, Path(ge=1)]) -> SavePathsSchema:
    """Where the game keeps its saves on Linux, when the community manifest knows (a client asks for a native game)."""
    game = check_visible(user, db_game_handler.get_game(id))
    names = (game.name, (game.igdb_metadata or {}).get("name"))
    return SavePathsSchema(paths=ludusavi_handler.paths_for(*names))


@router.get("/{id}/sizes")
async def get_game_sizes(user: CurrentUser, id: Annotated[int, Path(ge=1)]) -> GameSizesSchema:
    """The game's folder, its install caches and its saves, and their total (remembered between calls)."""
    game = check_visible(user, db_game_handler.get_game(id))
    sizes = await run_in_threadpool(game_sizes, game)
    return GameSizesSchema(
        installer_bytes=sizes.installer,
        cache_bytes=sizes.cache,
        saves_bytes=sizes.saves,
        addons_bytes=sizes.addons,
        total_bytes=sizes.total,
    )


@router.get("/{id}/files")
async def get_game_files(user: CurrentUser, id: Annotated[int, Path(ge=1)]) -> GameFilesSchema:
    """The game's own files in its library (not the install cache)."""
    game = check_visible(user, db_game_handler.get_game(id))
    detected = await run_in_threadpool(fs_game_handler.list_game_files_flat, game)
    return GameFilesSchema(
        root_path=str(fs_game_handler.get_game_root_abs_path(game)),
        files=[
            GameFileSchema(path=f.path, size_bytes=f.size_bytes, category=category_for_path(PurePosixPath(f.path)))
            for f in sorted(detected, key=lambda f: f.path.lower())
        ],
    )


@router.put("/{id}")
async def update_game(user: AdminUser, id: Annotated[int, Path(ge=1)], data: GameUpdateForm) -> GameSchema:
    """Manual metadata edit, for a field a scrape got wrong or when there's
    no provider match to scrape at all. Changing the match (name, igdb_id or
    sgdb_id) re-scrapes everything else from the providers; fields edited in
    the same request win over the re-scraped values."""
    current = db_game_handler.get_game(id)
    if current is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    body = data.model_dump(exclude_unset=True)
    cover = body.get("cover_path")
    if cover and cover != current.cover_path and media_handler.selection(cover) is None and not media_uploads.is_upload(cover):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="cover_path: not an image from a known provider")
    changed = {k for k, v in body.items() if getattr(current, k) != v}
    rematch = changed & {"name", "igdb_id", "sgdb_id"}
    if "igdb_id" in changed:
        body["title_key"] = None  # matched again by hand: the game follows its IGDB id into the title that has it
    if rematch:
        # An id left untouched while the name or the other id changed is stale.
        if "igdb_id" not in rematch:
            body["igdb_id"] = None
        if "sgdb_id" not in rematch:
            body["sgdb_id"] = None
        if body.get("igdb_id") is None:  # no hand-set IGDB id: the game is searched anew, with no match carried over
            body["metadata_source"] = None
            body["provider_ids"] = {}

    game = db_game_handler.update_game(id, body)
    shared = {k: body[k] for k in ("name", "summary", "controller_support_manual") if k in changed}
    if shared:  # the name, the summary and whether it plays with a gamepad are the title's, not a version's
        for sibling in titles.versions(game, user)[1:]:
            db_game_handler.update_game(sibling.id, shared)
    if rematch:
        await run_in_threadpool(refresh_game, game, frozenset(changed | (body.keys() & {"cover_path"})))
        game = db_game_handler.get_game(id)
    return GameSchema.model_validate(game)


def _merge_pair(user, id: int, other_id: int):
    this = check_visible(user, db_game_handler.get_game(id))
    other = check_visible(user, db_game_handler.get_game(other_id))
    if this.id == other.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A game cannot be merged with itself")
    return this, other


@router.get("/{id}/merge/{other_id}")
async def merge_preview(
    user: AdminUser, id: Annotated[int, Path(ge=1)], other_id: Annotated[int, Path(ge=1)]
) -> GameMergePreviewSchema:
    """What Merge... shows before anything is done: both games, how they would be put together and what hangs on each.
    Changes nothing."""
    this, other = _merge_pair(user, id, other_id)
    return GameMergePreviewSchema(
        mode=merge_handler.mode(this, other),
        conflict=merge_handler.conflict(this, other),
        this=GameSchema.model_validate(this),
        other=GameSchema.model_validate(other),
        counts=merge_handler.counts(this, other),
    )


@router.post("/{id}/merge")
async def merge_game(user: AdminUser, id: Annotated[int, Path(ge=1)], form: GameMergeForm) -> GameSchema:
    """Put another game together with this one, as the person chose in the preview. Two games without a folder of their own
    each become one (the other is deleted, with its saves, time played and settings moved here); two with files are tied as
    versions of one game and both stay. Cannot be undone."""
    this, other = _merge_pair(user, id, form.other_id)
    choices = form.model_dump(exclude={"other_id"}, exclude_unset=True)
    before = {this.id: this.igdb_id, other.id: other.igdb_id}
    try:
        if merge_handler.mode(this, other) == "merge":
            result = await run_in_threadpool(merge_handler.merge, this, other, choices)
        else:
            result = await run_in_threadpool(merge_handler.link, this, other, choices, user)
            for game_id, old in before.items():  # a game whose IGDB id changed gets that game's metadata
                if result.igdb_id and old != result.igdb_id:
                    await run_in_threadpool(refresh_game, db_game_handler.get_game(game_id), frozenset({"igdb_id"}))
    except merge_handler.MergeRefused as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": e.code, "message": str(e)}) from e
    return await get_game(user, result.id)


@router.post("/{id}/split")
async def split_from_title(user: AdminUser, id: Annotated[int, Path(ge=1)]) -> GameSchema:
    """Make this game a title of its own, whatever its IGDB id says (the match put it with games it is not a version of).
    Nothing is moved: its time played and saves stay with it and the others keep theirs. Matching it again by hand to an
    IGDB id undoes this."""
    check_visible(user, db_game_handler.get_game(id))
    db_game_handler.update_game(id, {"title_key": f"mog:{id}"})
    return await get_game(user, id)


@router.post("/{id}/scrape")
async def scrape_one_game(user: AdminUser, id: Annotated[int, Path(ge=1)]) -> GameSchema:
    """Re-fetch this game's metadata and cover from the providers, replacing what is
    stored (by its IGDB/SteamGridDB id when set, otherwise by name)."""
    game = check_visible(user, db_game_handler.get_game(id))
    applied = await run_in_threadpool(refresh_game, game, frozenset(), True)
    if not applied:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"No provider has this game ({_asked_providers()}): switch on or key the ones that are off in Settings, or match it by name, address or id in Edit metadata",
        )
    return GameSchema.model_validate(db_game_handler.get_game(id))


def _asked_providers() -> str:
    """The providers a scrape asked, by name: the ones that are on and have what they need."""
    names = {"igdb": "IGDB", "sgdb": "SteamGridDB", "romm": "RomM", "steam": "Steam", "vndb": "VNDB", "dlsite": "DLsite", "itch": "itch.io"}
    asked = [names["igdb"]] if igdb_handler.is_configured() else []
    asked += [names[module.KEY] for module in providers.ORDER if module.is_configured()]
    asked += [names["sgdb"]] if sgdb_handler.is_configured() else []
    return ", ".join(asked) or "none is on"


@router.get("/{id}/metadata/igdb/search")
async def search_igdb(
    user: AdminUser, id: Annotated[int, Path(ge=1)], query: Annotated[str | None, Query()] = None
) -> list[dict]:
    game = check_visible(user, db_game_handler.get_game(id))
    return await run_in_threadpool(igdb_handler.search_typed, query or search_name(game.name))


@router.post("/{id}/metadata/igdb/{igdb_id}")
async def apply_igdb_match(user: AdminUser, id: Annotated[int, Path(ge=1)], igdb_id: int) -> GameSchema:
    """Apply one IGDB search result. Re-fetches the full record by id first
    (search results can omit fields IGDB didn't populate in list context -
    see igdb_handler.get_game_by_id) so igdb_metadata always ends up with
    everything available, not just the trimmed shape search_games returns."""
    full = await run_in_threadpool(igdb_handler.get_game_by_id, igdb_id)
    if full is None:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Could not fetch this game from IGDB")
    before = db_game_handler.get_game(id)
    misses = {k: v for k, v in ((before.provider_misses if before else None) or {}).items() if k != "igdb"}  # chosen again after a removal
    game = db_game_handler.update_game(
        id,
        {
            "igdb_id": igdb_id,
            "provider_ids": {**((before.provider_ids if before else None) or {}), "igdb": igdb_id},
            "metadata_source": "igdb",  # chosen by hand: IGDB's record is the metadata again
            "name": full.get("name"),
            "summary": full.get("summary"),
            "igdb_metadata": full,
            "provider_misses": misses,
        },
    )
    if game is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    game = db_game_handler.update_game(id, {"sgdb_id": None})
    await run_in_threadpool(refresh_game, game, frozenset({"name", "summary"}))
    return GameSchema.model_validate(db_game_handler.get_game(id))


@router.get("/{id}/metadata/hltb/search")
async def search_hltb(
    user: AdminUser, id: Annotated[int, Path(ge=1)], query: Annotated[str | None, Query()] = None
) -> list[dict]:
    """HowLongToBeat games for the name, each with the times it has: {id, name, metadata}."""
    game = check_visible(user, db_game_handler.get_game(id))
    try:
        return await run_in_threadpool(hltb_handler.search_typed, query or search_name(game.name))
    except hltb_handler.HLTBUnavailable as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"HowLongToBeat could not be reached: {e}")


@router.post("/{id}/metadata/hltb/{hltb_id}")
async def apply_hltb_match(user: AdminUser, id: Annotated[int, Path(ge=1)], hltb_id: int) -> GameSchema:
    """Apply one HowLongToBeat game as this game's times. Later scrapes keep the chosen id."""
    if db_game_handler.get_game(id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    try:
        found = await run_in_threadpool(hltb_handler.get_game_by_id, hltb_id)
    except hltb_handler.HLTBUnavailable as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"HowLongToBeat could not be reached: {e}")
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="HowLongToBeat has no times for this game")
    before = db_game_handler.get_game(id)
    misses = {k: v for k, v in ((before.provider_misses if before else None) or {}).items() if k != "hltb"}  # chosen again after a removal
    game = db_game_handler.update_game(id, {"hltb_id": found["id"], "hltb_metadata": found["metadata"], "provider_misses": misses})
    return GameSchema.model_validate(game)


@router.get("/{id}/metadata/sgdb/search")
async def search_sgdb(
    user: AdminUser, id: Annotated[int, Path(ge=1)], query: Annotated[str | None, Query()] = None
) -> list[str]:
    game = check_visible(user, db_game_handler.get_game(id))
    return await run_in_threadpool(sgdb_handler.search_grids, query or search_name(game.name))


@router.post("/{id}/metadata/sgdb")
async def apply_sgdb_cover(user: AdminUser, id: Annotated[int, Path(ge=1)], cover_path: str) -> GameSchema:
    current = db_game_handler.get_game(id)
    if current is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    chosen = media_handler.selection(cover_path)
    if chosen is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="cover_path: not an image from a known provider")
    # The cover picked here is the game's chosen cover.
    update: dict = {"cover_path": cover_path, "media": {**(current.media or {}), "cover": chosen}}
    game = db_game_handler.update_game(id, update)
    return GameSchema.model_validate(game)


@router.get("/{id}/metadata/sgdb/games")
async def search_sgdb_games(
    user: AdminUser, id: Annotated[int, Path(ge=1)], query: Annotated[str | None, Query()] = None
) -> list[dict]:
    """SteamGridDB games for the name, an id or a game address, each with its `id` and `name`, to pick the game its artwork comes from."""
    game = check_visible(user, db_game_handler.get_game(id))
    return await run_in_threadpool(sgdb_handler.search_typed, (query or "").strip() or search_name(game.name))


@router.post("/{id}/metadata/sgdb/games/{sgdb_id}")
async def apply_sgdb_game(user: AdminUser, id: Annotated[int, Path(ge=1)], sgdb_id: Annotated[int, Path(ge=1)]) -> GameSchema:
    """Take this SteamGridDB game as the game's, and choose its artwork again from it (the person's own uploads are kept)."""
    game = check_visible(user, db_game_handler.get_game(id))
    found = await run_in_threadpool(sgdb_handler.get_game, sgdb_id)
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="SteamGridDB has no game with this id")
    await run_in_threadpool(set_sgdb_game, game, sgdb_id)
    return GameSchema.model_validate(db_game_handler.get_game(id))


@router.delete("/{id}/metadata/{provider}")
async def remove_provider_match(user: AdminUser, id: Annotated[int, Path(ge=1)], provider: str) -> GameSchema:
    """Take away the game's match with a provider (`igdb`, `sgdb`, `hltb`, `romm`, `steam`, `vndb`, `dlsite` or `itch`): its id, and
    the metadata it gave when it was the source of them. The automatic scrape does not match that provider again."""
    game = check_visible(user, db_game_handler.get_game(id))
    if provider not in ("igdb", "sgdb", "hltb") and providers.by_key(provider) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not a metadata provider")
    updated = db_game_handler.update_game(id, remove_match(game, provider))
    promoted = await run_in_threadpool(promote_source, updated)  # the next provider's record, when the source was the one removed
    if promoted:
        updated = db_game_handler.update_game(id, promoted)
    return GameSchema.model_validate(updated)


@router.post("/{id}/fetch-metadata/{provider}")
async def fetch_provider_metadata(user: AdminUser, id: Annotated[int, Path(ge=1)], provider: str) -> GameSchema:
    """Read the game again from one provider it is matched with, and only from it: its record becomes the game's metadata (name,
    summary, genres, artwork) as when it was picked, for `sgdb` the artwork of its game is chosen again, and for `hltb` the times
    are read again. The other providers are not asked. `409` when the game is not matched with the provider."""
    game = check_visible(user, db_game_handler.get_game(id))
    if provider not in ("igdb", "sgdb", "hltb") and providers.by_key(provider) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not a metadata provider")
    ref = {"igdb": game.igdb_id, "sgdb": game.sgdb_id, "hltb": game.hltb_id or None}.get(provider) or (game.provider_ids or {}).get(provider)
    if ref is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"This game is not matched with {provider}")
    try:
        if provider == "igdb":
            return await apply_igdb_match(user, id, int(ref))
        if provider == "sgdb":
            await run_in_threadpool(set_sgdb_game, game, int(ref))
        elif provider == "hltb":
            found = await run_in_threadpool(hltb_handler.get_game_by_id, int(ref))
            if found is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="HowLongToBeat has no times for this game any more")
            db_game_handler.update_game(id, {"hltb_metadata": found["metadata"]})
        else:
            found = await run_in_threadpool(providers.by_key(provider).get, ref)
            if found is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{provider} has no game with this id any more")
            await run_in_threadpool(set_match, game, provider, found)
    except (web.Unavailable, hltb_handler.HLTBUnavailable) as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"{provider} is not answering right now: {e}") from e
    return GameSchema.model_validate(db_game_handler.get_game(id))


# The other metadata providers (RomM, Steam, VNDB, DLsite, itch.io). Declared last: the IGDB, SteamGridDB and HowLongToBeat
# routes above keep their own paths.
@router.get("/{id}/metadata/{provider}/search")
async def search_provider(
    user: AdminUser, id: Annotated[int, Path(ge=1)], provider: str, query: Annotated[str | None, Query()] = None
) -> list[dict]:
    """Games the provider has for the name (each with its id, name and what it has), for a person to pick from. A page address or an
    id of the provider as the `query` finds that game alone: it is how a game the provider's search leaves out is matched."""
    game = check_visible(user, db_game_handler.get_game(id))
    module = providers.by_key(provider)
    if module is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not a metadata provider")
    if not module.is_configured():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"{provider} is switched off or not set up")
    typed = (query or "").strip()
    try:
        pointed_at = await run_in_threadpool(providers.lookup, module, typed) if typed else None
        if pointed_at is not None:
            return pointed_at
        return await run_in_threadpool(module.search, typed or search_name(game.name))
    except web.Unavailable as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"{provider} is not answering right now: {e}") from e


@router.post("/{id}/metadata/{provider}/{ref}")
async def apply_provider_match(
    user: AdminUser, id: Annotated[int, Path(ge=1)], provider: str, ref: str
) -> GameSchema:
    """Apply one game a provider has, as this game's match: its metadata, name and artwork. It replaces the IGDB match."""
    game = check_visible(user, db_game_handler.get_game(id))
    module = providers.by_key(provider)
    if module is None or not module.is_configured():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not a metadata provider that is set up")
    try:
        found = await run_in_threadpool(module.get, ref)
    except web.Unavailable as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"{provider} is not answering right now: {e}") from e
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{provider} has no game with this id")
    await run_in_threadpool(set_match, game, provider, found)
    return GameSchema.model_validate(db_game_handler.get_game(id))
