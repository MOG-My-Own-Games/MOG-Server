"""Library scanning: one Game per top-level entry under a Library's root_path.

No platform detection, no ROM hashing - a library is just a folder of
installers/games, and a scan's only job is to keep the `games` table in
sync with what's actually on disk. Metadata (IGDB/SteamGridDB) is matched
separately, not as part of scanning (see docs/TODO.md for auto-matching).
"""

from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from handler.database import db_game_handler
from handler.filesystem.fs_tags import name_without_tags
from handler.filesystem.installer_detection import is_addon_folder, is_base_installer
from handler.mods import has_mods
from logger.logger import log
from models.game import Game
from models.library import Library


@dataclass(frozen=True, slots=True)
class ScanResult:
    added: int
    missing: int
    total: int
    new_games: tuple[tuple[int, str], ...] = ()  # (id, name) of the games this scan added


def has_files(path: Path) -> bool:
    """A file, or a directory with a file anywhere inside: an empty folder is not a game."""
    if not path.is_dir():
        return True
    return any(files for _, _, files in os.walk(path))


def size_of(path: Path) -> int:
    """Bytes in a file, or in every file under a folder."""
    if not path.is_dir():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.stat(os.path.join(dirpath, name)).st_size
            except OSError:
                continue
    return total


def only_addons(path: Path) -> bool:
    """A folder with add-on folders (mods, DLC, ...) and nothing that installs the base game.

    Stops at the first installer of the base game, so an ordinary game costs a glance. The add-on
    folders themselves are not searched: an installer inside one is not the base game's."""
    if not path.is_dir():
        return False
    try:
        if not any(is_addon_folder(e.name) for e in path.iterdir() if e.is_dir()):
            return False
    except OSError:
        return False
    for dirpath, dirnames, filenames in os.walk(path):
        here = Path(dirpath)
        if here == path:
            dirnames[:] = [d for d in dirnames if not is_addon_folder(d)]
        rel = here.relative_to(path)
        if any(is_base_installer(PurePosixPath(*rel.parts, name).as_posix()) for name in filenames):
            return False
    return True


# A scan by hand and one the watcher starts must not run side by side: both add the games they find.
_scan_lock = threading.Lock()


def import_key(name: str) -> str:
    """What makes two names the same game for an import: case and punctuation do not count."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def scan_library(library: Library) -> ScanResult:
    with _scan_lock:
        return _scan_library(library)


# What a download manager leaves while it is still fetching a file: not a game, whatever is inside.
PARTIAL_DOWNLOAD_SUFFIXES = (".part", ".parts")


def is_partial_download(name: str) -> bool:
    return name.lower().endswith(PARTIAL_DOWNLOAD_SUFFIXES)


def _entries_on_disk(root: Path, library: Library) -> set[str]:
    """The top-level entries of the library that can be a game: not empty folders, not unfinished downloads."""
    if not root.is_dir():
        return set()
    names = set()
    for entry in root.iterdir():
        if is_partial_download(entry.name):
            log.info(f"Library '{library.name}': ignoring {entry.name}, an unfinished download (.part/.parts), not a game")
        elif has_files(entry):
            names.add(entry.name)
    return names


def _scan_library(library: Library) -> ScanResult:
    root = Path(library.root_path)
    on_disk = _entries_on_disk(root, library)

    existing = {g.fs_name: g for g in db_game_handler.get_games_for_library(library.id)}

    new_games = []
    imports: dict[str, Game] = {}
    adopted: set[int] = set()
    for imported in db_game_handler.get_imported_games():
        if imported.port:
            continue  # a port is not the game a folder of that name holds
        imports.setdefault(import_key(imported.fs_name), imported)
        imports.setdefault(import_key(imported.name), imported)
    for fs_name in sorted(on_disk - existing.keys()):
        taken = imports.get(import_key(fs_name))
        if taken is not None and taken.id not in adopted:
            existing.pop(taken.fs_name, None)  # filed under this library already: its old name is not a vanished folder
            # A game a client imported for its saves: the folder is its files now. Taken over in place, so the saves
            # (filed under the game's id) stay where they are.
            db_game_handler.update_game(
                taken.id,
                {
                    "library_id": library.id,
                    "fs_name": fs_name,
                    "imported": False,
                    "missing_from_fs": False,
                    "addons_only": only_addons(root / fs_name),
                    "has_mods": has_mods(root / fs_name),
                    "size_bytes": size_of(root / fs_name),
                },
            )
            adopted.add(taken.id)
            existing[fs_name] = db_game_handler.get_game(taken.id)
            new_games.append((taken.id, fs_name))
            continue
        game = db_game_handler.add_game(
            Game(
                library_id=library.id,
                fs_name=fs_name,
                name=name_without_tags(fs_name),
                addons_only=only_addons(root / fs_name),
                has_mods=has_mods(root / fs_name),
                size_bytes=size_of(root / fs_name),
            )
        )
        new_games.append((game.id, fs_name))

    # Vanished games are only flagged, never deleted, so their metadata and
    # install history survive a temporarily unmounted share.
    missing = 0
    for fs_name, game in existing.items():
        is_missing = fs_name not in on_disk
        if game.imported:
            # Filed under this library by a client, with no folder: that is how it is meant to be, not a vanished game. A
            # folder of its own name is its files now.
            if not is_missing:
                db_game_handler.update_game(
                    game.id,
                    {
                        "imported": False,
                        "missing_from_fs": False,
                        "addons_only": only_addons(root / fs_name),
                        "has_mods": has_mods(root / fs_name),
                        "size_bytes": size_of(root / fs_name),
                    },
                )
            continue
        changes = {}
        if is_missing != game.missing_from_fs:
            changes["missing_from_fs"] = is_missing
        addons = not is_missing and only_addons(root / fs_name)
        if addons != bool(game.addons_only):
            changes["addons_only"] = addons
        mods = not is_missing and has_mods(root / fs_name)
        if mods != bool(game.has_mods):
            changes["has_mods"] = mods
        if not is_missing and game.size_bytes is None:  # measured once; handler/sizes.py keeps it current
            changes["size_bytes"] = size_of(root / fs_name)
        if changes:
            db_game_handler.update_game(game.id, changes)
        missing += is_missing

    from handler.imports import adopt_placeholders  # imports.py needs this module's import_key

    adopt_placeholders(db=db_game_handler)  # a file that only took the name of an imported game when its metadata came
    return ScanResult(added=len(new_games), missing=missing, total=len(on_disk), new_games=tuple(new_games))
