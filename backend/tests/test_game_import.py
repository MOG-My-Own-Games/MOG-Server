from types import SimpleNamespace

import pytest
from endpoints import games as games_endpoints
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from handler import scrape_handler
from handler.auth import get_current_user, require_admin
from handler.database import db_game_handler, db_library_handler
from handler.filesystem import fs_game_handler
from handler.scan_handler import scan_library
from handler.sizes import game_sizes
from models.game import Game
from models.library import Library


@pytest.fixture
def api(db, monkeypatch):
    """The games router on a minimal app, signed in as a plain user; the scrape is recorded, not run."""
    scraped, rematched = [], []
    monkeypatch.setattr(games_endpoints, "scrape_imported_in_background", scraped.append)
    monkeypatch.setattr(games_endpoints, "rematch_imported_in_background", rematched.append)
    app = FastAPI()
    app.include_router(games_endpoints.router, prefix="/api")
    user = SimpleNamespace(id=1, is_admin=False, hidden_library_ids=[])
    app.dependency_overrides[get_current_user] = lambda: user
    client = TestClient(app)
    client.scraped = scraped
    client.rematched = rematched
    return client


def test_importing_a_game_makes_an_entry_with_no_library_a_second_machine_shares(api):
    first = api.post("/api/games/import", json={"name": "Silent  Beetle"})

    assert first.status_code == 200
    body = first.json()
    assert (body["imported"], body["library_id"], body["missing_from_fs"]) == (True, None, True)
    assert body["name"] == "Silent Beetle"
    assert api.scraped == [body["id"]]

    # the other machine, typed a bit differently
    again = api.post("/api/games/import", json={"name": "silent beetle!"})

    assert again.json()["id"] == body["id"]
    assert len(api.get("/api/games").json()) == 1
    assert api.scraped == [body["id"]]  # not looked up twice


def test_a_port_is_its_own_entry_matched_under_the_original_game(api):
    original = api.post("/api/games/import", json={"name": "Pokopia"}).json()

    port = api.post(
        "/api/games/import",
        json={"name": "Recompia", "title": "Pokemon Pokopia", "igdb_id": 4242, "port": "recomp:recompia"},
    ).json()

    assert port["id"] != original["id"]
    assert (port["name"], port["fs_name"], port["port"], port["title_key"]) == ("Pokemon Pokopia", "Recompia", "recomp:recompia", "igdb:4242")
    assert original["port"] is None


def test_a_port_is_found_again_by_its_launcher_id_not_by_name(api):
    port = api.post("/api/games/import", json={"name": "Recompia", "port": "recomp:recompia"}).json()
    db_game_handler.update_game(port["id"], {"name": "Pokemon Pokopia"})  # what the match does to it

    assert api.post("/api/games/import", json={"name": "Recompia (other machine)", "port": "recomp:recompia"}).json()["id"] == port["id"]
    # the original game, called what the port was renamed to, is not the port
    assert api.post("/api/games/import", json={"name": "Pokemon Pokopia"}).json()["id"] != port["id"]
    # another launcher's port of the same name is another entry
    assert api.post("/api/games/import", json={"name": "Recompia", "port": "quiver:recompia"}).json()["id"] != port["id"]


def _old_entry(api, name="Ship of Harkinian", igdb_id=194694):
    """What an older client made for a port: an imported game named by the port and matched with it."""
    game = api.post("/api/games/import", json={"name": name}).json()
    db_game_handler.update_game(game["id"], {"igdb_id": igdb_id, "metadata_source": "igdb", "provider_ids": {"igdb": igdb_id, "steam": 5}, "sgdb_id": 9})
    api.scraped.clear()
    return game


def test_an_entry_made_before_ports_is_claimed_and_becomes_the_original_game(api):
    old = _old_entry(api)

    claimed = api.post(
        "/api/games/import",
        json={"name": "Hookshot", "port": "quiver:github:notrexed/hookshot", "title": "The Legend of Zelda: Ocarina of Time", "igdb_id": 405460, "claim_id": old["id"]},
    ).json()

    assert claimed["id"] == old["id"] and len(api.get("/api/games").json()) == 1  # the entry, with its saves, not a second one
    assert (claimed["name"], claimed["port"], claimed["title_key"]) == ("The Legend of Zelda: Ocarina of Time", "quiver:github:notrexed/hookshot", "igdb:405460")
    game = db_game_handler.get_game(old["id"])
    assert (game.metadata_source, game.provider_ids, game.sgdb_id, game.fs_name) == (None, {}, None, "Ship of Harkinian")
    assert api.rematched == [old["id"]] and api.scraped == []


def test_a_claim_without_the_igdb_id_has_the_title_searched_by_name(api):
    old = _old_entry(api)

    claimed = api.post("/api/games/import", json={"name": "Hookshot", "port": "quiver:hookshot", "title": "Ocarina of Time", "claim_id": old["id"]}).json()

    assert claimed["name"] == "Ocarina of Time" and db_game_handler.get_game(old["id"]).igdb_id is None


def test_without_a_claim_id_the_old_entry_called_like_the_port_is_found_by_its_name(api):
    old = _old_entry(api, name="Ship of Harkinian")

    found = api.post("/api/games/import", json={"name": "Ship of Harkinian", "port": "quiver:soh", "title": "Ocarina of Time"}).json()

    assert found["id"] == old["id"] and found["port"] == "quiver:soh"


def test_a_port_entry_matched_by_the_ports_own_name_is_matched_again_when_the_client_says_so(api):
    port = api.post("/api/games/import", json={"name": "Pokopia Recomp", "port": "recomp:switch2-recomp", "title": "Pokopia"}).json()
    db_game_handler.update_game(port["id"], {"name": "Pokopia Recomp", "igdb_id": 427397, "metadata_source": "igdb", "provider_ids": {"igdb": 427397}, "sgdb_id": 5503567})
    api.rematched.clear()

    asked = api.post("/api/games/import", json={"name": "Pokopia Recomp", "port": "recomp:switch2-recomp", "title": "Pokopia"}).json()
    assert asked["igdb_id"] == 427397 and api.rematched == []  # asked again with no claim: the entry is only given back

    again = api.post("/api/games/import", json={"name": "Pokopia Recomp", "port": "recomp:switch2-recomp", "title": "Pokopia", "claim_id": port["id"]}).json()

    assert again["id"] == port["id"] and (again["name"], again["igdb_id"]) == ("Pokopia", None)
    assert db_game_handler.get_game(port["id"]).sgdb_id is None and api.rematched == [port["id"]]


def test_only_an_imported_game_with_no_port_is_claimed(api):
    real = db_game_handler.add_game(Game(library_id=None, fs_name="Zelda", name="Zelda", imported=False, missing_from_fs=False))
    ported = api.post("/api/games/import", json={"name": "Hookshot", "port": "quiver:hookshot"}).json()

    other = api.post("/api/games/import", json={"name": "Longshot", "port": "quiver:longshot", "claim_id": real.id}).json()
    again = api.post("/api/games/import", json={"name": "Hookshot 2", "port": "quiver:hookshot2", "claim_id": ported["id"]}).json()

    assert other["id"] not in (real.id, ported["id"]) and again["id"] not in (ported["id"],)  # a game with files, or already a port, stays
    assert db_game_handler.get_game(real.id).port is None and db_game_handler.get_game(ported["id"]).port == "quiver:hookshot"


def test_a_folder_named_like_a_port_does_not_take_its_entry(api, tmp_path):
    port = api.post("/api/games/import", json={"name": "Recompia", "port": "recomp:recompia"}).json()
    library = db_library_handler.add_library(Library(name="PC", root_path=str(tmp_path)))
    (tmp_path / "Recompia").mkdir()
    (tmp_path / "Recompia" / "setup.exe").write_bytes(b"MZ")

    scan_library(library)

    assert db_game_handler.get_game(port["id"]).imported is True


def test_a_name_without_letters_or_digits_is_refused(api):
    assert api.post("/api/games/import", json={"name": " -- "}).status_code == 422


def test_an_imported_game_is_found_again_by_the_name_it_was_given_after_a_rename(api):
    game = api.post("/api/games/import", json={"name": "hk"}).json()
    db_game_handler.update_game(game["id"], {"name": "Silent Beetle"})

    assert api.post("/api/games/import", json={"name": "HK"}).json()["id"] == game["id"]


def test_an_imported_game_has_no_files_and_what_needs_them_says_so(api):
    game = api.post("/api/games/import", json={"name": "Celeste"}).json()

    answer = api.get(f"/api/games/{game['id']}/files")

    assert answer.status_code == 409 and answer.json()["detail"] == {"code": "no_files"}
    with pytest.raises(HTTPException) as refused:
        fs_game_handler.get_game_root_abs_path(db_game_handler.get_game(game["id"]))
    assert refused.value.detail == {"code": "no_files"}


def test_the_sizes_of_an_imported_game_count_only_what_its_saves_take(api):
    game = api.post("/api/games/import", json={"name": "Celeste"}).json()

    sizes = game_sizes(db_game_handler.get_game(game["id"]))

    assert (sizes.installer, sizes.cache, sizes.files, sizes.total) == (0, 0, 0, 0)


def test_an_imported_game_still_wants_its_cover_but_a_missing_one_does_not(monkeypatch):
    monkeypatch.setattr(scrape_handler.igdb_handler, "is_configured", lambda: True)
    monkeypatch.setattr(scrape_handler.sgdb_handler, "is_configured", lambda: True)
    imported = Game(library_id=None, fs_name="A", name="A", imported=True, missing_from_fs=True)
    gone = Game(library_id=1, fs_name="B", name="B", imported=False, missing_from_fs=True)

    assert scrape_handler.needs_scrape(imported) is True
    assert scrape_handler.needs_scrape(gone) is False


def test_an_imported_game_still_moves_the_revision_of_a_user_with_hidden_libraries(db):
    hidden = db_library_handler.add_library(Library(name="restricted", root_path="/library/restricted"))
    before = db_game_handler.revision([hidden.id])

    db_game_handler.add_game(
        Game(library_id=None, fs_name="C", name="C", imported=True, missing_from_fs=True)
    )

    assert db_game_handler.revision([hidden.id]) != before


def test_a_scan_that_finds_a_folder_named_like_an_imported_game_takes_it_over(db, tmp_path, monkeypatch):
    monkeypatch.setattr("handler.scan_handler.has_mods", lambda path: False)
    root = tmp_path / "games"
    root.mkdir()
    library = db_library_handler.add_library(Library(name="games", root_path=str(root)))
    imported = db_game_handler.add_game(
        Game(
            library_id=None, fs_name="Silent Beetle", name="Silent Beetle",
            imported=True, missing_from_fs=True,
        )
    )
    (root / "Silent_Beetle").mkdir()
    (root / "Silent_Beetle" / "setup.exe").write_bytes(b"x")
    (root / "Other").mkdir()
    (root / "Other" / "setup.exe").write_bytes(b"x")

    result = scan_library(library)

    taken = db_game_handler.get_game(imported.id)
    assert (taken.library_id, taken.fs_name, taken.imported, taken.missing_from_fs) == (
        library.id, "Silent_Beetle", False, False,
    )  # fmt: skip
    assert result.added == 2 and (imported.id, "Silent_Beetle") in result.new_games
    assert sorted(g.fs_name for g in db_game_handler.get_all_games()) == ["Other", "Silent_Beetle"]


def test_one_imported_game_is_taken_by_one_folder_only(db, tmp_path, monkeypatch):
    monkeypatch.setattr("handler.scan_handler.has_mods", lambda path: False)
    root = tmp_path / "games"
    root.mkdir()
    library = db_library_handler.add_library(Library(name="games", root_path=str(root)))
    db_game_handler.add_game(
        Game(library_id=None, fs_name="Ember", name="Ember", imported=True, missing_from_fs=True)
    )
    for folder in ("Ember", "EMBER!"):
        (root / folder).mkdir()
        (root / folder / "setup.exe").write_bytes(b"x")

    scan_library(library)

    games = db_game_handler.get_all_games()
    assert len(games) == 2 and not any(g.imported for g in games)


def test_a_game_can_be_filed_under_a_library_and_still_has_no_files(api, tmp_path):
    library = db_library_handler.add_library(Library(name="Old games", root_path=str(tmp_path / "old")))

    body = api.post("/api/games/import", json={"name": "Celeste", "library_id": library.id}).json()

    assert (body["library_id"], body["imported"], body["missing_from_fs"]) == (library.id, True, True)
    assert api.get(f"/api/games/{body['id']}/files").json()["detail"] == {"code": "no_files"}
    game = db_game_handler.get_game(body["id"])
    assert game_sizes(game).total == 0
    with pytest.raises(HTTPException):
        fs_game_handler.get_game_root_abs_path(game)


def test_a_library_that_is_not_there_or_is_hidden_from_the_user_is_refused(api, db):
    hidden = db_library_handler.add_library(Library(name="Restricted", root_path="/library/restricted"))
    user = SimpleNamespace(id=1, is_admin=False, hidden_library_ids=[hidden.id])
    api.app.dependency_overrides[get_current_user] = lambda: user

    assert api.post("/api/games/import", json={"name": "A", "library_id": 99}).status_code == 404
    assert api.post("/api/games/import", json={"name": "A", "library_id": hidden.id}).status_code == 404
    assert api.get("/api/games").json() == []


def test_importing_again_files_an_entry_that_had_no_library(api, tmp_path):
    library = db_library_handler.add_library(Library(name="Old games", root_path=str(tmp_path / "old")))
    first = api.post("/api/games/import", json={"name": "Celeste"}).json()
    assert first["library_id"] is None

    again = api.post("/api/games/import", json={"name": "celeste", "library_id": library.id}).json()

    assert again["id"] == first["id"] and again["library_id"] == library.id


def test_a_scan_leaves_an_imported_game_filed_there_alone_and_does_not_count_it_missing(db, tmp_path):
    root = tmp_path / "games"
    root.mkdir()
    library = db_library_handler.add_library(Library(name="games", root_path=str(root)))
    kept = db_game_handler.add_game(
        Game(library_id=library.id, fs_name="Celeste", name="Celeste", imported=True, missing_from_fs=True)
    )

    result = scan_library(library)

    game = db_game_handler.get_game(kept.id)
    assert (game.imported, game.missing_from_fs, game.library_id) == (True, True, library.id)
    assert result.missing == 0


def test_a_folder_of_the_same_name_makes_a_filed_imported_game_a_normal_one(db, tmp_path, monkeypatch):
    monkeypatch.setattr("handler.scan_handler.has_mods", lambda path: False)
    root = tmp_path / "games"
    (root / "Celeste").mkdir(parents=True)
    (root / "Celeste" / "setup.exe").write_bytes(b"x")
    library = db_library_handler.add_library(Library(name="games", root_path=str(root)))
    filed = db_game_handler.add_game(
        Game(library_id=library.id, fs_name="Celeste", name="Celeste", imported=True, missing_from_fs=True)
    )

    scan_library(library)

    game = db_game_handler.get_game(filed.id)
    assert (game.imported, game.missing_from_fs) == (False, False)
    assert len(db_game_handler.get_all_games()) == 1


def test_a_folder_named_a_little_differently_takes_a_filed_imported_game_over(db, tmp_path, monkeypatch):
    monkeypatch.setattr("handler.scan_handler.has_mods", lambda path: False)
    root = tmp_path / "games"
    (root / "Silent_Beetle").mkdir(parents=True)
    (root / "Silent_Beetle" / "setup.exe").write_bytes(b"x")
    library = db_library_handler.add_library(Library(name="games", root_path=str(root)))
    filed = db_game_handler.add_game(
        Game(library_id=library.id, fs_name="Silent Beetle", name="Silent Beetle", imported=True, missing_from_fs=True)
    )

    result = scan_library(library)

    game = db_game_handler.get_game(filed.id)
    assert (game.fs_name, game.imported, game.missing_from_fs) == ("Silent_Beetle", False, False)
    assert len(db_game_handler.get_all_games()) == 1 and result.missing == 0


def test_deleting_a_library_keeps_the_games_imported_into_it(db, tmp_path):
    library = db_library_handler.add_library(Library(name="Old games", root_path=str(tmp_path / "old")))
    filed = db_game_handler.add_game(
        Game(library_id=library.id, fs_name="Celeste", name="Celeste", imported=True, missing_from_fs=True)
    )

    db_library_handler.delete_library(library.id)

    assert db_game_handler.get_game(filed.id).library_id is None


def test_a_library_is_made_with_a_name_and_a_folder_the_server_sees(db):
    from endpoints import libraries as libraries_endpoints

    app = FastAPI()
    app.include_router(libraries_endpoints.router, prefix="/api")
    admin = SimpleNamespace(id=1, is_admin=True, hidden_library_ids=[])
    app.dependency_overrides[get_current_user] = lambda: admin
    app.dependency_overrides[require_admin] = lambda: admin
    client = TestClient(app)

    made = client.post("/api/libraries", json={"name": " Old games ", "root_path": "/games/old"})
    assert made.status_code == 201 and made.json()["name"] == "Old games"
    assert client.post("/api/libraries", json={"name": "Again", "root_path": "/games/old/"}).status_code == 409
    assert client.post("/api/libraries", json={"name": "Relative", "root_path": "games/new"}).status_code == 422
    assert client.post("/api/libraries", json={"name": " ", "root_path": "/games/new"}).status_code == 422


def _library_with(db, tmp_path, *names):
    root = tmp_path / "games"
    root.mkdir()
    for name in names:
        (root / name).write_bytes(b"x")
    return db_library_handler.add_library(Library(name="games", root_path=str(root)))


def test_a_game_the_scrape_names_like_an_imported_one_becomes_that_game(db, tmp_path, monkeypatch):
    """Pocket Meadow: a client imported it, then the scan found `PocketMeadow_v2_WindowsInstaller.exe`, which is named like it only
    after the match. They stayed two entries (one with the saves, one with the installer) until the scrape merged them."""
    monkeypatch.setattr("handler.scan_handler.has_mods", lambda path: False)
    monkeypatch.setattr(scrape_handler, "warm_videos", lambda games: None)
    library = _library_with(db, tmp_path, "PocketMeadow_v2_WindowsInstaller.exe")
    imported = db_game_handler.add_game(
        Game(library_id=library.id, fs_name="Pocket Meadow", name="Pocket Meadow", imported=True, missing_from_fs=True, sgdb_id=5)
    )
    scan_library(library)
    assert len(db_game_handler.get_all_games()) == 2  # the scan alone cannot tell

    def match(game):
        db_game_handler.update_game(game.id, {"name": "Pocket Meadow", "igdb_id": 77, "summary": "camp"})
        return True

    monkeypatch.setattr(scrape_handler, "scrape_game", match)
    scrape_handler.scrape_library(library.id)

    (game,) = db_game_handler.get_all_games()
    assert game.id == imported.id  # the saves and the clients' records are on this id
    assert (game.fs_name, game.library_id, game.imported, game.missing_from_fs) == ("PocketMeadow_v2_WindowsInstaller.exe", library.id, False, False)
    assert (game.igdb_id, game.summary, game.sgdb_id, game.size_bytes) == (77, "camp", 5, 1)  # what it lacked, from the other


def test_the_next_scan_also_joins_a_game_that_was_named_after_the_fact(db, tmp_path, monkeypatch):
    monkeypatch.setattr("handler.scan_handler.has_mods", lambda path: False)
    library = _library_with(db, tmp_path, "Setup_Game.exe")
    imported = db_game_handler.add_game(
        Game(library_id=library.id, fs_name="Nice Game", name="Nice Game", imported=True, missing_from_fs=True)
    )
    scan_library(library)
    real = db_game_handler.get_game_by_fs_name(library.id, "Setup_Game.exe")
    db_game_handler.update_game(real.id, {"name": "Nice  game!"})  # renamed by hand, say

    scan_library(library)

    (game,) = db_game_handler.get_all_games()
    assert (game.id, game.fs_name) == (imported.id, "Setup_Game.exe")


def test_a_game_with_installs_or_saves_of_its_own_is_not_merged(db, tmp_path, monkeypatch):
    from handler.imports import adopt_placeholders

    library = _library_with(db, tmp_path, "Setup_Game.exe")
    db_game_handler.add_game(Game(library_id=None, fs_name="Nice Game", name="Nice Game", imported=True, missing_from_fs=True))
    real = db_game_handler.add_game(Game(library_id=library.id, fs_name="Setup_Game.exe", name="Nice Game"))
    monkeypatch.setattr(db_game_handler, "has_dependents", lambda game_id: True)

    assert adopt_placeholders(real.id) is None and len(db_game_handler.get_all_games()) == 2


def test_a_game_with_artwork_uploaded_under_its_id_is_not_merged(db, tmp_path):
    from handler.imports import adopt_placeholders

    library = _library_with(db, tmp_path, "Setup_Game.exe")
    db_game_handler.add_game(Game(library_id=None, fs_name="Nice Game", name="Nice Game", imported=True, missing_from_fs=True))
    real = db_game_handler.add_game(Game(library_id=library.id, fs_name="Setup_Game.exe", name="Nice Game"))
    db_game_handler.update_game(real.id, {"cover_path": f"/resources/media/{real.id}/cover.png"})

    assert adopt_placeholders(real.id) is None and len(db_game_handler.get_all_games()) == 2


def test_matching_a_game_again_by_name_drops_the_match_it_had(db, monkeypatch, tmp_path):
    """A game matched by another provider that is renamed is searched anew: the old source and ids must not stay, or the scrape
    would never ask IGDB or the other providers again (a game with a source is taken for matched)."""
    library = db_library_handler.add_library(Library(name="games", root_path=str(tmp_path)))
    game = db_game_handler.add_game(
        Game(library_id=library.id, fs_name="A", name="Old name", metadata_source="vndb", provider_ids={"vndb": "v17"})
    )
    seen = []
    monkeypatch.setattr(games_endpoints, "refresh_game", lambda g, keep=frozenset(), **kw: seen.append(g))
    app = FastAPI()
    app.include_router(games_endpoints.router, prefix="/api")
    admin = SimpleNamespace(id=1, is_admin=True, hidden_library_ids=[])
    app.dependency_overrides[get_current_user] = lambda: admin
    app.dependency_overrides[require_admin] = lambda: admin

    response = TestClient(app).put(f"/api/games/{game.id}", json={"name": "New name"})

    assert response.status_code == 200
    assert seen[0].metadata_source is None and seen[0].provider_ids == {}
