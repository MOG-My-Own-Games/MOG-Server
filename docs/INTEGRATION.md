# Integrating MOG Server into another client

This document is for developers of game managers, launchers, frontends and other tools who want to use a **MOG
Server as an installation provider**: your software keeps the library and the user experience, and MOG does the
hard part of getting a game that came as an installer onto the machine.

It describes what the server offers, the exact order of calls that installs a game, what our own client
([MOG Client](https://github.com/MOG-My-Own-Games/MOG-Client)) does around it, and the places where a first
implementation usually goes wrong. The server's own OpenAPI description is the reference for every field
(`GET /openapi.json`, with an interactive page at `/docs`); this guide is the story that ties the endpoints
together.

- [1. What MOG is, and what it is not](#1-what-mog-is-and-what-it-is-not)
- [2. Concepts](#2-concepts)
- [3. Talking to the server](#3-talking-to-the-server)
- [4. Browsing the library](#4-browsing-the-library)
- [5. Installing a game](#5-installing-a-game)
- [6. Downloading the result](#6-downloading-the-result)
- [7. After the download: what the client owns](#7-after-the-download-what-the-client-owns)
- [8. Saves (optional)](#8-saves-optional)
- [9. Mods (optional)](#9-mods-optional)
- [9b. Game addons](#9b-game-addons-mods-patches-dlc-and-extras-kept-on-the-server-optional)
- [10. Notifications and other endpoints](#10-notifications-and-other-endpoints)
- [11. Deep links from the web UI](#11-deep-links-from-the-web-ui)
- [12. What MOG Client does, by module](#12-what-mog-client-does-by-module)
- [13. A minimal integration, step by step](#13-a-minimal-integration-step-by-step)
- [14. Example: install one game in about 80 lines](#14-example-install-one-game-in-about-80-lines)
- [15. Security and compatibility notes](#15-security-and-compatibility-notes)

## 1. What MOG is, and what it is not

You point a MOG Server at folders of installers you own. It scans them, matches each game with metadata (IGDB,
SteamGridDB, HowLongToBeat), and, when a client asks, **runs the installer in a sandbox on the server** (bubblewrap,
a virtual display, Wine or Proton) and **streams the files the installer wrote to the client while it is still
running**. The user clicks Install, waits, and plays: nobody drives the original installer.

MOG is not a game downloader, a store, a DRM bypass, a launcher or a streaming service (it streams installation
data, never gameplay). Your client plays the part of the launcher. If a game comes as an archive with the game
already inside, or as a folder of files, the server can also hand those over as they are (see
[5.3](#53-deciding-what-to-run)).

## 2. Concepts

| Term | Meaning |
| --- | --- |
| **Library** | A folder on the server that is scanned. Every top-level file or folder in it is one game. Users can be kept away from some libraries (`hidden_library_ids`). |
| **Game** | One top-level entry of a library, with its metadata. Several games of the same title (`title_key`: the same IGDB match, or tied by hand) are versions of it. |
| **Installer candidate** | A file the server found that may install the game (a setup program, an archive, a disc image, a Linux installer script). |
| **Install session** | One attempt to install a game for one user. It has a state, a progress, and, when the installer is done, a list of files. |
| **Install cache** | The folder on the server where a session's output lives until it expires or is deleted. Your client downloads from it. |
| **Manifest** | The list of the cache's files with sizes, and, once the install is over, a SHA-1 for each. |
| **Device** | A machine a user runs a client on. Only needed for save sync. |

Everything is per user: one user's sessions, saves and notifications are not another's.

## 3. Talking to the server

**Base URL.** The API lives under `/api` on the server's address, for example `http://192.168.1.42:5000/api/...`.
The docker image listens on port 5000 inside; the mapped port is up to whoever runs it.

**Authentication.** HTTP Basic, on every request, against the server's own users. There is no token and no
session: send the `Authorization` header each time. A request without the header gets `401` with
`WWW-Authenticate: Basic`; a wrong or disabled account gets a plain `401`, so a browser does not open its own
sign-in box. The server remembers a verified password for a few minutes, so sending it every time
is cheap.

```bash
curl -u admin:secret http://localhost:5000/api/users/me
# {"id":1,"username":"admin","enabled":true,"role":"admin","avatar_path":null,"hidden_library_ids":[]}
```

Two roles exist, `admin` and `user`. What a client needs for installing and playing works for both. Settings,
creating libraries, scanning and scraping are admin only.

`GET /api/health` needs no login and answers `{"status": "ok", "version": "..."}`. Use it to tell "no server here"
from "wrong password", and to read the server's version.

`GET /api/about` (any signed-in user) answers `{"version": "...", "changelog": "..."}`: the notes of the running version as
Markdown, a `## Changes` and a `## Fixes` list of lines like `- scope: what changed [[abc1234](commit link)]`. `changelog` is
`""` when the version has nothing to list and `null` when the build carries no notes (a dev run).

**Errors.** Failures are JSON with a `detail`: usually a string, an object for the few cases that need to say more
(the `409` of device registration, see [8](#8-saves-optional)). The statuses you will meet are `401` (login),
`404` (no such game, session, file, or an endpoint an older server does not have), `409` (a conflict you can
resolve), `416` (a range is not available yet, see [6](#6-downloading-the-result)), `422` and `413` (a rejected
upload), `507` (the installer cannot fit in the installer cache, see [5.2](#52-starting-a-session)) and `429` (too many wrong passwords from one address for one user: wait for the seconds `Retry-After` says;
an older server also answered `429` when too many installs ran at once, which are queued now).

**Newer and older servers.** Optional features appear over time. A client should treat a `404` or `405` on an
optional endpoint (game sizes, the library revision, mods, save sync, save paths, download workers) as "this
server does not have that" and carry on. MOG Client does exactly this everywhere: asking for more is never a
reason to stop the install.

**Redirects and proxies.** A reverse proxy in front of the server is fine, but the client must be given the final
URL: the streaming calls do not follow a redirect to another origin.

## 4. Browsing the library

| Call | What it gives |
| --- | --- |
| `GET /api/libraries` | The libraries the user can see. |
| `POST /api/libraries` | Administrators only. Body `{"name": "...", "root_path": "/library/games"}`, a folder as the server sees it (it need not exist yet); `409` when another library uses it, `422` for a path that does not start with `/` or an empty name. Deleting a library keeps the imported games filed under it (they go on with no library, saves included). |
| `GET /api/games` | Every game the user can see, with metadata. `?library_id=` limits it to one library. |
| `GET /api/games/{id}` | One game. |
| `POST /api/games/import` | Add a game the client has outside MOG, so its saves can be synced. Body `{"name": "...", "library_id": 1}` (`library_id` is optional: the library the game is listed under, only a label, nothing is written into the library's folder; 404 for one that does not exist or is hidden from the user); answers the game. A name that is already imported (ignoring case and punctuation) gives back that entry, so a second machine joins the first one's saves. The entry has `imported: true`, `library_id` (the one given, else `null`) and `missing_from_fs: true`, and the server matches it with IGDB and SteamGridDB in the background. A port or recompilation from an external launcher (Quiver, RecompLauncher) adds `"port": "<launcher>:<its id>"` (`recomp:recompia`), optionally `"title"` (the original game's name) and `"igdb_id"`: it is its own entry, found again by `port` and never by name, matched under `title`/`igdb_id` so it is a version of the original game's title (`title_key`), and its `fs_name` stays the `name` given; the answer has `port`. A scan never gives a port's entry to a folder of the same name. `"claim_id"` (optional, with `port`) is an entry the client already has for the game, made before ports were told apart (an imported game with no `port`, named and matched by the port): the server takes it over instead of making a second one, keeping its id and saves, sets `port`, renames it to `title`, clears its old matches (`igdb_id` becomes the one given, or is searched again by `title`) and fetches the metadata and cover of the real game in the background. Without `claim_id` an imported entry with no `port` called like the port's `name` is taken the same way. An entry that is not imported is never taken, and one that already has a `port` is only matched again when `claim_id` is its own id (a client that finds its entry was matched wrong). A port is searched on IGDB, SteamGridDB and the other providers by the game's name (`title`) only, never by the port's own, and a result that is called as the port or is a recomp is not taken for the game. |
| `GET /api/games/revision` | One short string that changes when the library does. Poll it (MOG Client does, every 20 seconds) and reload the list only when it differs from the last one you saw. |

A game object carries, among others:

- `id`, `name` (the display name, matched or edited), `fs_name` (the folder or file name on disk), `library_id` (`null` for an imported game filed under no library);
- `summary`, `igdb_id`, `igdb_metadata` (the whole record of the match in use: for IGDB, its genres, release date, developers,
  publishers, modes, screenshots, age ratings, DLC and so on; for another provider, the same shape with what that provider has,
  see `metadata_source`), `sgdb_id`;
- `metadata_source`: which provider `igdb_metadata` came from: `igdb`, `romm`, `steam`, `vndb`, `dlsite` or `itch`; `null` for a
  game with no match yet. `provider_ids` holds the game's id at every provider it is matched with (`{"igdb": 42, "steam": 10}`,
  `{"vndb": "v17"}`, `{"dlsite": "RJ01660384"}`, `{"itch": "ill.portal-panic"}`); `igdb_id`, `sgdb_id` and `hltb_id` stay as they were.
  A scrape asks every provider that is on, together, and matches the game with each that has it. Only one record is the game's
  metadata (`igdb_metadata`, named by `metadata_source`): IGDB's when IGDB has the game, else the first of `romm`, `steam`,
  `vndb`, `dlsite`, `itch`; a match picked by hand from a provider makes that one the source. A game that already has a match is
  not asked again by the automatic pass, only by a scrape someone asks for. `title_key` is `igdb:<id>` or, with no IGDB id, the
  id of the first provider of that list the game is matched with. A match by name from another provider: `GET /api/games/{id}/metadata/{provider}/search?query=`
  lists its games (each with an `id` and a `name`), and `POST /api/games/{id}/metadata/{provider}/{ref}` applies one, with `{provider}`
  one of `romm`, `steam`, `vndb`, `dlsite` or `itch` (IGDB keeps its own `/metadata/igdb/...` routes). The `query` may also be a game's page address or its id at the provider (`https://dev.itch.io/game`,
  `https://www.dlsite.com/maniax/work/=/product_id/RJ155385.html`, `https://store.steampowered.com/app/220`, `https://vndb.org/v17`,
  a RomM game's address or numeric id; for IGDB its id or `https://www.igdb.com/games/<slug>`): the answer is then that game alone,
  which is how a game the provider's own search leaves out (itch.io does not list adult games) is matched. A provider that cannot
  answer (it is rate limiting or down) gives `503`, and nothing is learned about the game from it. `POST /api/games/{id}/fetch-metadata/{provider}` reads the game again from that one provider it is matched with (`409` when it is not,
  `404` when the provider no longer has it, `503` when it cannot answer): its record becomes the game's metadata as when it was picked
  (for `sgdb` the artwork of its game is chosen again, for `hltb` the times are read again), and no other provider is asked.
  `DELETE /api/games/{id}/metadata/{provider}`
  (`igdb`, `sgdb`, `hltb`, `romm`, `steam`, `vndb`, `dlsite` or `itch`) takes away the game's match with that provider: its id, and the
  metadata and summary it gave when it was their source (the next provider of the list above then becomes the source); no scrape,
  the one asked for included, matches that provider again until it is chosen again. SteamGridDB games are picked with `GET /api/games/{id}/metadata/sgdb/games?query=` (a name, an id or a
  `steamgriddb.com/game/<id>` address; each result has an `id` and a `name`) and `POST /api/games/{id}/metadata/sgdb/games/{sgdb_id}`,
  which sets `sgdb_id` and chooses the artwork again from that game; the HowLongToBeat search takes an id or address in `query` too. The search answers `409`
  when the provider is off or has no key or address; the apply answers `404` when it is not set up or has no game with that id;
- `controller_support`: whether the game plays with a gamepad, the value to go by: `full`, `partial`, or `none` (made for the keyboard
  and mouse); `null` when it is not known. It is what the administrator said by hand for the game (`controller_support_manual`, set in
  Edit metadata with `PUT /api/games/{id}` and `{"controller_support_manual": "full" | "partial" | "none" | null}`, `null` going back to
  Steam's; no scrape changes it, and the versions of one title share it), else what the Steam store declares for the game's Steam app
  (`controller_support_detected`: the app it is matched with, else the one IGDB lists it as; Steam lists the support only when the
  developer declares it, so a game it knows with none is `none`). Never take `null` for `none`. With Settings > Controller support
  off (`controller_support_enabled` in `GET/PUT /api/settings`, on by default) nothing is looked up and all three fields go out as
  `null`; what was found or said is kept;
- `hltb_id` and `hltb_metadata`: how long the game takes, in **seconds**: `main_story`, `main_plus_extra`,
  `completionist` and `all_styles` (any of them may be missing), each with a `_count` of reports. Show nothing
  when it is empty: a game that has not been matched simply has no times;
- `cover_path` and `media`: the artwork the server chose for each kind (`cover`, `banner`, `hero`, `logo`,
  `icon`), each `{url, source}` with `source` `steamgriddb`, `igdb`, `romm`, `vndb`, `dlsite`, `steam`, `itch` or `upload` (an image the administrator uploaded:
  its `url`, like `cover_path` for a cover, is relative to the server, `/resources/media/<game>/<file>`, so resolve
  it against the server's address, or better, take the image from the endpoints below), or `generated`: a cover the server made
  because the one chosen was not as tall as the cards (the art whole over a blurred copy of itself, on a 600x900 canvas) or there
  was none (a poster with the game's name). It is a file of the server like an upload (same `/resources/media/` URL), has an extra
  `from` (the image it was made of, or `null`), and a scrape replaces it when a real cover is found;
- `size_bytes`: what the game's own folder (or file) takes on the server's disk, `null` until the server has measured it
  (a scan does, and `GET /api/games/{id}/size` refreshes it). Sort by it with `null` last;
- `installed` (this user has a finished install whose cache is still on the server), `last_played` and
  `last_played_on` (from the user's save uploads), `playtime_seconds` (how long this user has played it, section 8b), `missing_from_fs`, `saves_only`, `imported` (a client added the game just to sync its saves and the server never had its files: show saves only in green instead of amber; a scan that finds a folder named like it takes the entry over and clears this), `addons_only`, `has_mods` (something sits in the game's mods folder),
  `created_at` (when a scan first saw the game), `fs_tags`.

Artwork is served by the server so a client does not depend on the metadata providers' CDNs:
`GET /api/games/{id}/cover`, `GET /api/games/{id}/media/{kind}`, `GET /api/games/{id}/screenshots/{index}` and
`GET /api/games/{id}/videos`. Ask for what the game object says exists and fall back gracefully when it does not.
An administrator sets artwork of their own with `POST /api/games/{id}/media/{kind}` (multipart field `file`; a PNG, JPEG,
WebP, GIF, AVIF, BMP or TIFF up to 10 MiB, all but PNG and JPEG being kept as PNG; `kind` is one of the five above). It becomes the choice for
that kind, replaces the earlier one, and a scrape does not replace it; `PUT /api/games/{id}/media` with `null` for the kind
removes it, whether it is an upload or a provider's image, and the automatic scrape leaves that kind empty from then on (a scrape
an administrator asks for, or choosing or uploading an image for the kind, fills it again). A refused file answers `400` with the reason. Uploaded files are served without credentials from
`/resources/media/`, like the avatars.

`GET /api/games/{id}/media/candidates` (administrators) lists what is on offer for each kind. For `icon` it also lists the
icons found in the game's own folder (`.ico` files and the icon inside each `.exe`, not the uninstaller or a bundled
prerequisite), after the providers' ones: each has `source` `local`, a `label` (the file it comes from, relative to the game's
folder) and a `url` under `/resources/media/<game>/found/`. A scrape never picks one by itself (`defaults` leaves them out).
`PUT /api/games/{id}/media` with such a `url` for `icon` copies it as the game's own upload, so the choice then reads
`{url, source: "upload"}` and no longer depends on the folder; a `url` found for another game answers `400`.
`GET /api/games/{id}/media/local-icons` (administrators) answers `{"candidates": [...]}` with only those icons, without asking
the providers: what the edit form offers beside an upload.

Other useful reads: `GET /api/games/{id}/size` and `GET /api/games/{id}/sizes` (what the game, its install
caches and its saves take on the server), and `GET /api/games/{id}/files` (the game's own files in the library,
not the install). An imported game has no files: whatever needs them (`/files`, the mods, installing) answers `409` with
`{"detail": {"code": "no_files"}}`, and `/sizes` counts only its saves.

**Grouping.** Games of the same title are versions of one game. A game's `title_key` says which: `igdb:<id>` when the
IGDB match says so, `mog:<id>` for a game by itself or one the server was told is the same game as another (a game IGDB does
not know, or a wrong match split off), `<provider>:<id>` (for example `vndb:v17`) when only another provider has matched it. Group by `title_key`; a client that does not know the field can group by `igdb_id`.
MOG Client shows a title as one entry with "N versions". When the user installs it, the installers of every version are
listed, each under its version's name, and the user picks one. Your client can do the same or show each game on its own.

What the versions of a title share: the name, summary and artwork (editing one edits all), the time played (every version
carries the title's total in `playtime_seconds`, so do not add the versions up) and the saves a client may restore
(`GET /api/games/{id}/saves` lists those of every version, each marked with the `game_id` of the version that made it, and
its `game_name` and `fs_name`). What stays with a version: its files, installs, mods and add-ons, and its launch settings. Nothing
is moved to make this so: each row keeps what was written under its own id, so correcting the `igdb_id` of a version (or
`POST /api/games/{id}/split`, administrators) takes it out of the title and gives it back what is its own.

**Merging.** `GET /api/games/{id}/merge/{other_id}` (administrators) shows what putting two games together would do and
changes nothing: both games, `mode`, `conflict` and what hangs on each (`counts`: `playtime_seconds`, `play_sessions`,
`save_versions`, `installs`, `addons`, `launch_settings`). `POST /api/games/{id}/merge` does it, with
`{"other_id": 5, "name": "...", "summary": "...", "igdb_id": "this|other", "sgdb_id": "this|other", "media": {"cover":
"this|other|none"}, "playtime": "sum|this|other"}` (everything but `other_id` optional). When at most one of the two has a
folder of its own (`mode: "merge"`), game `{id}` stays and `other_id` is deleted, with its saves (the files move to the
kept game's folder), time played, launch settings, save rules (the kept game's kind wins for a path both have), installs, add-ons and notifications moved to it. When both have files
(`mode: "link"`) they are two versions of one game: both stay and share one title. `409` with `detail.code`
`install_in_progress` when an install of either is running. A client that has a record of the deleted game finds it gone from the
list, as for any deleted game. It cannot be undone.

## 5. Installing a game

### 5.1 The whole flow

```text
GET  /api/games/{id}/install            -> is there already a finished install to download? (404 = none)
GET  /api/games/{id}/install/candidates -> what would be run? (optional, for deciding with the user)
POST /api/games/{id}/install            -> start (or resume) the session, get its id
loop every ~3 s:
  GET /api/games/{id}/install?session_id=ID                -> state, progress, errors
  GET /api/games/{id}/install/stream/manifest?session_id=ID -> the files so far
  GET /api/games/{id}/install/stream/{path}?session_id=ID   -> Range requests, as the files are written
state == done and every file downloaded
GET  /api/games/{id}/install/files?session_id=ID            -> final list with SHA-1, verify, repair
```

The server starts producing files while the installer is still running, so your download can run **alongside**
the install instead of after it. MOG Client does this: its progress bar is about the download, and "the server is
done" is only one of the two conditions for finishing (see [6.5](#65-when-is-it-finished)).

### 5.2 Starting a session

`POST /api/games/{id}/install` with a JSON body (every field optional):

| Field | Meaning |
| --- | --- |
| `installer_path` | A file to run, as a path relative to the game, taken from the candidates. Omit it to let the server pick. |
| `source_path` | An archive or disc image of the game's own to unpack and look into, with `installer_path` naming the executable inside it. |
| `extract_only` | `true`: do not run anything, take the contents as they are (an archive unpacked, or the game's own files) as the install. `false`: run an installer even if the server would have extracted. Left out: the server decides. |
| `auto_mode` | Let the server drive the installer's windows by itself (OCR driven). Left out: the server's default (`GET /api/games/install/defaults`). |
| `manual_mode` | Do not pick an installer; wait for a person to ([5.4](#54-a-person-has-to-choose)). |
| `steps` | The installers to run in order, as in the game's saved order (see [5.3](#53-deciding-what-to-run)). Left out: the saved order, else the installer picked as before. |
| `proton_build` | Which Proton build to use; left out, the server's default. |
| `ttl_seconds` | How long the install cache lives; left out, the server's default (7 days unless an admin changed it in Settings; a default of `0` means never); `0` or less means never. An admin who sets a default of days gives every cache that never expires that expiry, counted from then; `POST /api/games/install/cache/{session_id}/reset` (admin) starts one cache's expiry over from the default in force at that moment. The admin cache listing, `GET /api/games/install/cache`, carries each cache's `expires_at` (`null`: never). A client that installs from a finished cache starts its time over: listing its files (`GET /api/games/{id}/install/files`, or `.../install/stream/manifest` of a finished session) or downloading its zip gives it the default TTL again, as if it had been installed again. A cache that never expires stays so, one still running is left alone, and an expiry is never made sooner (nor rewritten for less than an hour more). |

The installer's network is a server-wide setting, not a field of the request: `enable_network` in `GET /api/games/install/defaults`
(on unless an admin turned it off in Settings > Install) says whether an installer can reach the network, which some need to
download extra files. With it off such an installer stops at its own "cannot connect" page.

The call is **idempotent while it runs**: if a session for the game is already `queued`, `installing` or `streaming`,
it is returned as it is, so a second client of the same user asking for the same game finds the first one's work.
When that session belongs to another user the answer is `409` and nothing of it is shown: its record carries the
installer display's address and keys, which are for the person who started it.

> **Check for a finished install before you start another.** A start for a game whose last session is already
> `done` would run the installer again. MOG Client first does `GET /api/games/{id}/install`: when the answer is
> `done`, it downloads from that session and does not start anything. A `404` means there is no session.

The server runs as many installs at once as it was told to (`INSTALL_MAX_CONCURRENCY`, one by default). A start made
while every place is taken is **not refused**: the session is created in the `queued` state, with `queue_position`
(1 is the next to start), and it starts by itself, in the order the starts came, as installs end or are cancelled.
Keep polling it like any other. The same happens when the installer cache has no room yet: an admin can limit what the
installers' caches take together (Settings > Install cache), and what is free is the smaller of what is left of that limit and
the free space of the disk. A start whose installer does not fit makes room by deleting the oldest caches that are not in
use while the admin's "delete the oldest caches" switch is on (those sessions turn `expired`); if only the cache of an install
in progress is in the way it is queued until that one ends; and one that could never fit gets `507` with the reason in
`detail`, and no session is made. The session's `warning` (not a failure: show it) says what happened: the cache is tight (the
installer plus 20% does not fit), older caches were deleted for it, or it waits for cache space. A start that runs no installer (`extract_only`: the files are taken as they are) takes
no place and never waits. `PUT /api/games/install/queue` with `{"session_ids": [..]}` puts the caller's waiting
installs in that order (they keep the places they hold in the line; the answer is `GET /api/games/install/active`),
and `POST /api/games/{id}/install/cancel?session_id=` takes one out of the queue. Saving games (`/api/games/{id}/saves`)
has a channel of its own on the server and never waits for an install. An older server answers such a start with `429` instead: treat it as "wait and ask
again" (MOG Client asks again every 15 seconds).

The response is the **session**:

```json
{
  "id": 17, "game_id": 83, "user_id": 1, "state": "installing",
  "installer_path": "setup_game.exe", "source_path": null,
  "phase": null, "phase_detail": null,
  "auto_mode": true, "manual_mode": false, "extract_only": false,
  "auto_status": "running", "auto_detail": "clicking Next",
  "vnc_url": "/api/games/install/vnc/6901/vnc.html?...", "cache_path": "/cache/17",
  "bytes_written": 0, "bytes_total": 0, "error": null, "warning": null
}
```

Pass `session_id` on every later call that reads or downloads, so your client stays on the attempt it started even
if a newer session for the same game appears meanwhile.

### 5.3 Deciding what to run

You can let the server decide, or look first with
`GET /api/games/{id}/install/candidates` (and `?source=<archive>` to look inside one of its archives, without
unpacking anything). A candidate has a `path`, `file_name`, `file_size_bytes`, a `kind` (`known installer`,
`executable (top level)`, `executable (nested)`, `disc image`, `archive`, `linux installer`) and a `category`
(`game`, or an add-on: `dlc`, `mod`, `update`, `patch`, ...; add-ons are listed after the game and never picked
by default). The answer also has `needs_manual_pick` (nothing was found) and `extract_suggested`.

**Installer order.** A game keeps one ordered list of installers, `GET /api/games/{id}/install/order` to read it and
`PUT /api/games/{id}/install/order` with `{"steps": [{"path": "...", "source_path": null}, ...]}` to replace it (an empty
list clears it). The first step is the game's own installer, the others are patches; each `path` must be a file inside
the game's folder. With a `source_path` (an archive or disc image of the game's own) `path` is the executable inside that archive. A path outside the folder, a file that does not
exist or the same installer twice answers `400`; more than 20 steps answers `422`. The candidates answer carries the
saved list as `order`. The list is stored per game, so it survives clearing the install cache.

`POST /api/games/{id}/install` takes the same list as `steps` (the same shape). Left out, a request that names no
installer runs the game's saved order when there is one; a request that names an installer or a source ignores it.
A chain is run as it is: no detection and no extraction. Its installers run one after another inside one session:
one VNC view, one Wine prefix, and the files are streamed once, after the last installer. The session shows
`step_index` (0-based, the installer running now) and `step_total`. A step that fails, or times out without a finished
install, stops the chain, and the error names it (`Step 2/3: ...`). All the installers of a chain must be Windows
installers or all native ones. A chain that stops early in auto mode is run again from its first step.

**Just copy as a step.** A step whose `path` is `mog:copy` is not an installer: it is the game's own files, used as they
are (with a `source_path`, that archive or disc image, unpacked). It can only be the first step, so it is the game and the
installers after it are patches; anywhere else the request answers `400`. A copy alone is the extraction `extract_only`
asks for. A copy followed by installers puts the files under `Program Files` in the session's Wine prefix, in a folder named
for the game, and runs the installers on top, so what they change is kept as their patch. They have to be Windows
installers (a native installer after a copy fails the session at step 2).

**`extract_suggested`** is what makes "this is not an installer" visible. It is true when nothing in the folder (or
in the archive you asked about) looks like an installer: the server looks for known installer names
(`gog-*`, `setup*`, `install.exe`, and any name containing "setup" or "install", never an "uninstall" or an updater), archives and
disc images to unpack further, and Linux installer scripts. If there is none, the files are probably the game
itself. What MOG Client does with that: A release packed once per system (a `-pc`, a `-mac` and a `-linux` archive inside the one you asked about, one of them for Windows) counts as a game to unpack too: extracting it keeps and unpacks the Windows build and drops the others.

1. **A game that is an archive with no installer inside:** ask the user "no installer was found in X: extract its
   contents and use them as they are?". Yes starts with `extract_only: true`; No starts with `extract_only: false`
   and the server runs what it finds inside as an installer, as before.
   If it then finds nothing to run (for example a disc image it cannot open), the session no longer fails: it
   switches itself to `extract_only` and unpacks the archive as it is, unless a specific installer was named.
2. **A game that is a folder with no installer in it:** the server does not run any executable by itself. The
   session waits in `awaiting_installer`, and the client shows the folder's executables together with a
   **"Just extract"** entry (start with `extract_only: true` and no file named) so the user can choose.
3. **Anything else:** start without asking.

**An archive that holds the installed game, said once.** The listing can be wrong about a game that ships ready to play
(a script or tool with "install" in its name). The web UI's Install section offers, for every archive or disc image of the
game, "<archive> contains the installed game: extract it as it is"; ticking it saves `[{"path": "mog:copy", "source_path":
"<archive>"}]` as the game's order. Every later start that names no installer extracts that archive with no question, and
a client should not ask either when `order` begins with a `mog:copy` step. Unticking it saves an empty list.

A client that does not ask can simply leave `extract_only` out: an archive without an installer is then extracted
as it is and nothing is run. Send `extract_only: false` only after a person said so.

A game with several installers (a base game and a patch, say) is installed one at a time: each start names one
`installer_path`, and the next one goes into the same install cache.

### 5.4 A person has to choose

A session can end up in `awaiting_installer`: nothing was found to run, `manual_mode` was set, or the server
declined to guess (the folder case above). Nothing moves until someone decides. Two ways out:

- Let the person pick from the candidates, then `POST` again with that `installer_path` (or `extract_only`).
- Hand them the installer's screen: when a display is up, `vnc_url` is a path on the server (`base + vnc_url`)
  that opens a noVNC page in a browser. It carries its own token, so an embedded web view needs no login. They
  can click through the installer themselves, and your client keeps downloading what it writes.

MOG Client treats an `awaiting_installer` that comes back from a start as "needs a pick": it opens its own list of
installers (without "let the server choose", because the server just said it cannot) rather than sending the user
to a web page.

### 5.5 Auto mode

With `auto_mode` on, the server clicks through the installer by itself. The session's `auto_status` says how it
goes (`running` with an `auto_detail` such as the button it is pressing, or `needs_manual` when it is stuck). When
it needs a person, the server also puts a notification in the user's inbox ([10](#10-notifications-and-other-endpoints));
tell the user and offer `vnc_url`. `PATCH /api/games/{id}/install/auto-mode` with `{"enabled": false}` switches it
off for a running session.

### 5.6 Session states

| `state` | What it means | What your client does |
| --- | --- | --- |
| `detecting` | The server is looking at the files. | Keep polling. |
| `awaiting_installer` | Waiting for a decision ([5.4](#54-a-person-has-to-choose)). | Ask the user. Stop waiting for files. |
| `queued` | Ready, waiting for a free place (see [5.2](#52-starting-a-session)). `queue_position` says where it stands. | Show "waiting". Keep polling; there are no files yet. Cancel works. |
| `installing` | The installer (or the extraction) is running. `phase` and `phase_detail` say what: `extracting`, `mounting`, `downloading` (a Proton build), `preparing`, `launching`. | Show it; download what is already there ([6](#6-downloading-the-result)). |
| `streaming` | The installer is done and the files are being sealed. | Keep downloading. |
| `done` | Finished; the final list is available. | Finish the download, verify. |
| `failed` | Something went wrong: read `error` (a cancelled session also ends here, with `error: "Cancelled"`). | Show `error`. |

An installer that stops before its install is never `done`: it exits with a non-zero code after writing next to nothing, or leaves only empty files, or leaves **no program to launch** whatever its exit code and however much it wrote. A program is an executable of any of the systems a game runs on: a Windows or DOS one (`.exe`, `.bat`, `.cmd`, `.com`, `.lnk`), a Linux one (`.sh`, `.x86`, `.x86_64`, `.AppImage`, an ELF binary or a script with no extension), a macOS one (the program inside a `.app` bundle, `.command`, a Mach-O binary), or a Java archive, a Python script or a `.love` file. An uninstaller, a redistributable's own setup and a library do not count. An auto mode session is run again by the server, up to 3 runs in all, with `bytes_written`/`bytes_total` back to `0` for each, and a notification of kind `install_retry` says why; after the last one the session is `failed`, `error` says the installer stopped before its install and an auto mode session also gets an `auto_mode_failed` notification with the reason in its title. A client must still not trust a `done` session without checking that the final list has files with content. (An extraction as it is, with no installer run, is not checked this way: it holds the game's own files.)
| `expired` | The cache's time ran out and was deleted. | Start again. |

`bytes_written` and `bytes_total` are the server-side progress where it knows one (unpacking, hashing the result), and are
`0` while the installer itself runs: show a percentage only when `bytes_total` is above zero, and none otherwise. They are
not your download's progress: compute that from what you have on disk.

Poll about every **3 seconds**. Cancel with `POST /api/games/{id}/install/cancel` (the session fails with
"Cancelled" and its cache is cleared), and forget a finished one with `DELETE /api/games/{id}/install`. That answers 200 with `cleared`: `1` when the game had an
install cache that was deleted, `0` when it had none (not an error: it is what was asked for); `409` while an install of it
is still running.
`GET /api/games/install/active` lists the user's installs in progress, for a dashboard: the running ones first, then the
`queued` ones in the order they will start.

## 6. Downloading the result

### 6.1 The manifest

`GET /api/games/{id}/install/stream/manifest?session_id=ID` answers **whether the install is still running or not**,
so you poll one endpoint throughout:

```json
{ "game_id": 83, "files": [
  { "path": "Game/Game.exe", "size_bytes": 7930368,  "sealed_bytes": 7930368, "complete": true  },
  { "path": "Game/data.pak", "size_bytes": 912340992, "sealed_bytes": 402653184, "complete": false }
] }
```

While the installer runs, `size_bytes` is what the file has now and may grow, `sealed_bytes` is the prefix that is
safe to read (it will not change any more), and `complete` is false. After the install is done every file is
complete and `sealed_bytes == size_bytes`. A `404` just means the list does not exist yet: wait.

While the installer runs the answer also has `"removed": ["Game/scratch.tmp", ...]`: files the installer made and
then deleted (a decompressor's scratch space, for instance, which can be gigabytes). They are no longer in `files`.
**Delete what you have of them, whole or partial, and stop fetching them, before anything else**: they would only take
disk space and bandwidth from the files that matter. A path can come back in `files` if the installer writes it again.
The field is absent from the final list, where such files are simply not there; older clients ignore it. Fetching a
removed path answers `404`.

Paths use `/` and are relative to the install folder. Percent-encode each segment when you put one in a URL.
**The list can change between the live view and the final one**: an installer may write a file in one place and
move it later. When the server is done and the list is final, drop any local file that is no longer in it (MOG
Client only deletes files that its own download created).

### 6.2 Fetching a file

`GET /api/games/{id}/install/stream/{path}?session_id=ID`, with `Range: bytes=N-` where `N` is how much you
already have of it:

- `206` with `Content-Range: bytes start-end/*`: the bytes you asked for, up to what is sealed. Append them. The
  total is not known in the header: it is the manifest's.
- `416` with `Retry-After: 1`: there is nothing new to give you yet (the file is still being written beyond what
  you have). It is not an error. Ask again later, which a loop that re-reads the manifest does anyway.
- `200`: the server ignored the range (or the file is complete and was served whole). If you asked from `N > 0`,
  **start the file over**.
- `404`: the file is not in the list (any more). Re-read the manifest.

Once a file is complete this behaves like a plain file download and ranges work as usual.

Write to disk **as the body arrives**, not at the end. A dropped connection then costs nothing: the next request
continues from the size of the file on disk. This is also how a download survives the client closing and opening
again.

### 6.3 Doing it fast and robustly

- **Parallel files.** `GET /api/games/install/defaults` has `download_workers`: how many files to fetch at once,
  as the server's owner configured it. Respect it; use one when it is missing. The server may also cap the total
  bandwidth of streaming downloads.
- **Timeouts.** Use a read timeout per socket read (MOG Client: 30 s), not for the whole transfer: a file can take
  an hour.
- **Stale connections.** When the install ends, connections that sat idle while it ran may be dead. MOG Client
  replaces them one by one when it sees the server is done, and retries a file with a growing back-off (up to 30
  s) when it fails, without losing what is on disk.
- **Do not hammer the manifest.** Re-read it about every 3 seconds, and sooner (every half second) only while
  data is flowing.

### 6.4 Verify and repair

When the session is `done`, `GET /api/games/{id}/install/files?session_id=ID` is the final list with a **SHA-1**
for every file:

```json
{ "game_id": 83, "files": [ { "path": "Game/Game.exe", "size_bytes": 7930368, "sha1": "ab12..." } ] }
```

Hash what you downloaded. For a mismatch, fetch the file whole with
`GET /api/games/{id}/install/files/{path}?session_id=ID` and check again. Files streamed while the installer was
still working can differ from the final ones in rare cases, which is why this step exists. Keep the list: MOG
Client stores it as "the game's own files", so later it can tell a game's files from the save files the game
writes.

`GET /api/games/{id}/install/download` gives the whole result as one ZIP, built on demand. It is handy for
scripts, but it cannot be resumed, so a client should prefer the per-file route.

### 6.5 When is it finished?

Only when **both** are true: the session is `done`, and every file of the final list is on disk with the right
size. The server being done is not enough (files may still be in flight), and your download having caught up is
not enough (the installer may still be writing).

## 7. After the download: what the client owns

Up to here MOG has turned an installer into a folder of files. From here on it is yours. MOG Client, for
reference, does this:

1. **Where.** The user chooses install folders in Settings. A new game goes into the first folder that is
   connected and has room for the size reported by `GET /api/games/{id}/size`; when an earlier folder is full the
   user is asked before a later one is used. The game gets its own folder named after the game (illegal
   characters replaced).
2. **Resume.** The install is recorded as `installing` before the first byte arrives. If the client is closed or
   crashes, the record and the files on disk are what resume uses (the next request is a `Range` from the file
   sizes). A game that was `extract_only` remembers it, so a restart does not ask again. Installs and mod downloads
   that were running when the client closed start again at the next start.
3. **Executable.** The installer's output is a tree of files, and the client has to find the program to run. MOG
   Client lists the executables it finds, the game's own start script first, then the `.exe` files biggest first,
   leaving out redistributables, uninstallers, crash handlers and helpers, and asks the user to pick one (with a
   Browse option). The install stays in the "awaiting executable" state until they do.
4. **Launch.** On Windows it runs the executable. On Linux it uses the first of Faugus, umu, Proton or Wine that is
   installed (the user can choose per game), with a Wine prefix in the game's own folder. A `.sh` start script
   (what GOG's Linux games use) runs as it is, as a **native** game, with no prefix.
5. **Entries.** It writes a small launch script in the game's folder, a desktop entry, and optionally a Steam
   shortcut with the artwork the server chose, so the game starts without the client. Existing entries are edited
   in place, never recreated.
6. **Uninstall.** Deletes the game's folder (asking before the prefix, which may hold saves) and, on request, also
   deletes the install cache on the server with `DELETE /api/games/{id}/install`.

None of this is required of you. A client that only wants to hand the files to another program needs steps 1 and
2.

### 7.1 Launch settings (optional)

A client that launches games through Wine or Proton can keep three settings of a game on the server, so every device
starts it the same way. They belong to the game, not to a user.

| Call | What it does |
| --- | --- |
| `GET /api/games/{id}/launch-settings?device_id=N` | `{shared, device, devices}`: the settings for all devices, the ones for device `N` (`device_id` is optional), and the ones of each of the user's devices that has any (`[{device, proton, winecfg_reg, winetricks, launch_args, executable, updated_at}]`, for a web page like the server's Settings tab). Each of the first two is `null` or `{proton, winecfg_reg, winetricks, launch_args, executable, updated_at}`. |
| `PUT /api/games/{id}/launch-settings` | Body `{scope: "device" \| "all", device_id, proton, winecfg_reg, winetricks, launch_args, launch_args_add, launch_args_remove, executable}`. `device_id` is required for the `device` scope and must be one of the user's devices. Only the fields sent change; `null` clears one. The `all` scope is for an admin: another user gets `403`, and sets the same things for their own devices. |
| `DELETE /api/games/{id}/launch-settings?scope=device\|all&device_id=N` | Remove one scope's settings (`scope=all` is for an admin, `403` otherwise). |

- `proton` is the **name** of a build (`GE-Proton9-1`), never a path, up to 200 characters: paths differ between devices.
  A device uses its own entry when it has one, else the shared one.
- `winecfg_reg` is a Windows registry export (`.reg` text, up to 64 KiB) of what winecfg changed in the game's prefix.
  The server stores it as it is and does not read it. A client must treat it as untrusted input and import only the
  keys it expects (MOG Client takes nothing outside `HKEY_CURRENT_USER\Software\Wine`).
- `winetricks` is the list of winetricks entries kept for the game's prefix (`["vcrun2019", "d3dx9", "renderer=gdi",
  "vd=1280x1024"]`, at most 100), so a reinstall or another device can apply them to its own prefix. An entry is a verb
  (lowercase letters, digits, `_`, `.` and `-`, up to 40) or a setting with a value, `name=value`, where the value is 1 to
  40 letters, digits or `_ . , : + -` (no space, quote, `$`, `;`, `|`, `&`, `/`, `\` or second `=`). There is one entry
  for each name: when a list holds the same name twice, the later one replaces the earlier (`vd=1920x1080` after
  `vd=1280x1024`), in the place the name first had. A client takes the entries of both rows together, and for a name both
  have, the device's value wins. A client applies an entry again when its value changed; taking one out of the list does
  not undo it in a prefix. They go on a command line: check them again.
- `launch_args` is the list of arguments put after the game's executable, as **tags** (`["-savetouserdir", "-res 1280 720",
  "--nosound"]`): each tag is one option with what belongs to it, up to 50 of 200 characters each, one line, no spaces at the
  ends, once each. A client splits each tag like a shell does and puts the words after the executable, in the order of the
  list: they are arguments, never a command. A tag that is one word `NAME=value` (`WINEDLLOVERRIDES=dinput8=n,b`) is an
  **environment variable** instead: the client sets it before the game starts and does not pass it as an argument. `null` means none were set; a device uses its own entry when it has one, else
  the shared one. Text typed by a person is split into tags at each word that starts with `-` or `--` (a negative number is a
  value), and at each `NAME=value`: `-res 1280 720 -windowed` is `["-res 1280 720", "-windowed"]`. Because the list is made of tags, two editors can be
  merged: `PUT` takes `launch_args` to replace the list, or `launch_args_add` and `launch_args_remove` (lists of tags, not with
  `launch_args`) to change the list the server holds by now, so a tag one editor put in is not lost when another edits.
  A client keeps the tags it last agreed on with the server and merges its list, the server's and that one by tag.
- `executable` is the executable the game starts, as a path **from the folder of the game's own files**, with `/` (a path from
  the install differs between devices, and a game that came with no folder of its own is put in one by the client): `bin/Game.exe`.
  A path that starts with `/`, has a `\`, an empty part, `.` or `..` is refused with `422`. A client sets it when the person
  chooses the executable and offers it, ready chosen, the next time the game is installed (here or on another device), when
  that file is there. A device uses its own entry when it has one, else the shared one.
- Any signed-in user who can see the game can change the shared entry.
- Settings can be deleted (the server's Settings tab of a game has a Delete button for each entry). A client that took
  or sent settings for a game and then finds `shared` and `device` both `null` should treat that as deleted and go back to
  its own defaults; a client that never saw any keeps what it has, and so does one that cannot read the answer (an older
  server). MOG Client does this when a game is about to start.

## 8. Saves (optional)

The server can keep a user's save games so they follow the person from one machine to another. It stores
**opaque zip archives** per user, game and device, and keeps the newest few of each (the response says how many,
`keep_versions`: three by default, and an administrator can set 1 to 20 in Settings > Backups > Save sync, `saves_keep_versions`
in `/api/settings`; the environment variable `SAVES_KEEP_VERSIONS` is only the default). A lower number takes effect for a game and
device at its next upload.

### 8.1 Devices

A device is a machine. Register it once and keep the answer:

```http
POST /api/devices/register
{ "client_uid": "<a random id your client keeps>", "hostname": "desktop", "platform": "linux", "os_id": "fedora" }
```

The answer is the device (`id`, `name`, ...). Send the same `client_uid` later and you get the same device back.
Two cases need the user:

- `409` with `detail.code == "hostname_taken"`: another of the user's devices already uses this hostname. The
  detail lists those `devices` and some `suggested_names`. Ask whether this is one of them (register again with
  `adopt_device_id`) or a new machine (register again with a `name` of its own).
- `409` with `detail.code == "name_taken"`: the name you asked for is used.

`GET /api/devices` lists them (each with `log_at`, when it last sent its log, or `null`); `PATCH /api/devices/{id}` with `{"name": "..."}` renames one.

**Device log (optional, opt-in).** A client whose user allowed it can send its own log, so a problem on a machine out of
reach can be read: `PUT /api/devices/{id}/log` with the log as a plain-text body (`Content-Type: text/plain`; `204`).
It replaces the one sent before, and only the newest 1 MiB is kept; a body over twice that is refused with `413`. It
is a request of its own, not part of a save archive, and it is stored apart from the saves. `GET /api/devices/{id}/log`
returns it as plain text (`404` when none was sent). Only the device's own user can use either. An older server
answers `404`: treat that as "not supported" and carry on, the log is never a reason to fail a save sync.

### 8.2 Versions

| Call | What it does |
| --- | --- |
| `POST /api/games/{id}/saves?device_id=D&trigger=T` | Upload a zip (multipart form field `file`) as the newest version of device `D`. `T` is `launch`, `quit`, `manual`, `uninstall`, `sync` or `import` (the first backup of a game just imported): a label shown next to the version. The optional `source` is a JSON object `{"launcher": "recomp", "port_id": "recompia", "port_name": "Recompia", "version": "0.21.0"}` (`launcher`, `port_id` and `port_name` required; `422` otherwise) saying which port or recompilation made the files; it comes back as `source` (`null` when not given) on every save version, so a client can warn before restoring saves of another port. The same files from a different `source` are stored as a version of their own. The answer has `created: false` when the archive is identical to the device's newest, and nothing was stored. |
| `GET /api/games/{id}/saves` | Every device's versions, newest first, with `keep_versions`. Includes those made by the other versions of the game's title: each version has its `game_id`, `game_name` and `fs_name`; offer the ones of the version installed on the client first. |
| `GET /api/saves/{version_id}` | One version with a (capped) list of the files in it. |
| `GET /api/saves/{version_id}/download` | The zip. |
| `DELETE /api/saves/{version_id}` | Remove one. |
| `POST /api/saves/{version_id}/remove-files` | Body `{"paths": ["game/cache", ...]}` (1 to 500 keys, each a file or a folder with all that is in it). Takes those files out of the version's archive, to free the space of files that were never saves, and answers the version as `GET /api/saves/{version_id}` does (new `file_count`, `size_bytes`, `content_hash`, `manifest`). When nothing is left of the version it is deleted and the answer is `null`. Only the version's own user. `422` for an unsafe key. |
| `GET /api/games/{id}/save-rules` | `{"blacklist": [...], "whitelist": [...]}`: the keys a game's clients leave out of its saves, and the ones they add to them. For the game's whole title, the same for every user and device (a game is the same for everyone). An older server answers `404`: treat it as no rules. |
| `POST /api/games/{id}/save-rules` | Body `{"kind": "blacklist" \| "whitelist", "paths": [...]}` (1 to 500 keys). Puts the keys on that list; one that is on the other list moves. Answers the lists as `GET` does. Any user who can see the game may change them. |
| `GET /api/games/{id}/save-rules/blacklisted` | What the blacklist still leaves in the caller's stored versions of the game (every version of its title): `files` (`path`, `size` and `versions` it is in, biggest first), `versions` that hold any, `bytes`, and `truncated` when a version has more files than its list holds (up to 1000), so there may be more. |
| `POST /api/games/{id}/save-rules/purge` | Takes every blacklisted file out of the caller's stored versions of the game (as `remove-files` does, rewriting their archives) and deletes a version left empty. Answers `versions_changed`, `versions_deleted` and `files_removed`. Other users' versions are not touched. |
| `POST /api/games/{id}/save-rules/remove` | Body `{"paths": [...]}`. Takes the keys off whichever list they are on, for every version of the title. Answers the lists. |

**Save rules.** A rule is a key as in 8.3 (a file, or a folder with all that is in it: `game/cache` covers `game/cache/a.bin`,
not `game/cache2/a.bin`) or a pattern:

- A **glob**, when the rule has `*`, `?` or a `[...]` class. `*` and `?` stay inside one folder name, `**` crosses folders
  (`**/` also matches none), `[abc]` is one of the characters and `[!abc]` none of them; letter case does not count. A glob
  without a `/` is matched against each name in the key, so `*.png` is every png wherever it is and `cache*` is a folder and
  all that is in it. One with a `/` is matched against the key from its start and each folder above it: `game/*/shaders`.
- A **regular expression**: `re:` and a Python regular expression, searched anywhere in the key (`re:\.(png|jpg)$`),
  case sensitive unless it says `(?i)`. At most 200 characters, and it must compile.

A key or glob is relative, without a leading `/`, `..`, `\`, an empty part or a drive letter, or the call is refused with
`422` (so is a regular expression that does not compile). A client that builds the list of files to leave out reads them
the same way. A pattern on the whitelist only keeps what the client's own scan already found (it cannot be looked for on
disk); a path on it is also searched for. The same rules name the files of `remove-files`, so `{"paths": ["*.png"]}` takes
every png out of a version. **The whitelist is stronger than the blacklist**: a key covered by a whitelist rule is kept whatever the blacklist says, whichever rule is more specific (blacklist `game/thisgame` and whitelist `game/thisgame/saves` leave out all of the game but its saves). A client leaves out a key only when a blacklist rule covers it and no whitelist rule does; the server does the same with an upload and with `purge`. Removing a rule never touches the versions already stored. Blacklisting a path stops it being
synced; taking it out of what is stored is `remove-files`, a separate step.

An archive that is too large is refused with `413` (default cap 512 MiB), and one that is not a valid zip, or has
unsafe member names, with `422`.

### 8.3 What the archive holds

The server does not look inside beyond checking that it is safe, so the layout is a contract between clients.
MOG Client's, which another client must follow to read its archives, is: each file is stored under a **key** that
says where it came from, with `/` separators.

- `game/<path>`: a file inside the game's install folder (relative path).
- `users/USER/<Documents | Saved Games | AppData/Roaming | AppData/Local | AppData/LocalLow>/<path>`: a file in
  the Windows profile of the game's Wine prefix.
- `ProgramData/<path>` and `users/Public/<path>`: shared Windows folders in the prefix.
- A native game uses keys that name the folder the files came from.

Keys are checked on the way in and on the way out: a key that tries to leave its folder refuses the whole archive.
`GET /api/games/{id}/save-paths` answers where a game keeps its saves on Linux when the community Ludusavi
manifest knows (`placeholders` such as `<xdgConfig>`, `<home>` and `<base>` are left in for the client to fill).

### 8.4 The policy MOG Client follows

- When the client starts, and when a game is launched, it looks at the newest version from **another** device. If
  nothing changed here, it takes that version, after copying every file it is about to replace into a backup
  archive. If both sides changed, it does neither and tells the user ("conflict"): each device keeps its own
  history, so nothing is lost.
- Before a backup or a restore it reads the game's save rules. It leaves a blacklisted key out of the archive (and out
  of what it tracks, and does not restore one) and backs up a whitelisted key even when its own scan would not take it.
  An upload that still has blacklisted files is stored without them (a client that has not read the rules cannot bloat the
  server); one made only of them is refused with `422`. Without a server answer, it uses the rules it read last.
- When a game closes, it uploads what changed (`trigger=quit`).
- It remembers which version it has already applied or declined, so it never asks twice.
- A restore never replaces a file without a backup first.

## 8b. Play time (optional)

The server keeps how long each user has played each game, from the runs their clients report. A client that starts a game
measures from the moment the game is running to the moment it has closed (the time its saves take to back up is left out) and
sends it once the game has closed:

`POST /api/games/{id}/playtime` with `{"started_at": "2026-10-29T18:30:00Z", "seconds": 3720, "device_id": 7}` (`device_id`
optional, one of the user's own). `seconds` is 1 to 86400 (a session is never longer than a day; send two for a longer one)
and `started_at` may not be more than a day ahead. The answer has `playtime_seconds` (the user's total for the game), `sessions`
and `recorded`. The total is the whole title's: every version of the game (section 4) carries the same figure.

A session is told by its `started_at` (to the second): sending the same one again answers `recorded: false` and adds
nothing, so a client that did not get the answer can keep the session and send it again later. `GET /api/games/{id}/playtime`
answers the same totals. `playtime_seconds` is on every game of the library and of `GET /api/games/{id}`, `0` for a game the
user has not played; the time is each user's own.

## 9. Mods (optional)

A game folder on the server can have a `mods` folder: each top-level folder or archive in it is one mod.

| Call | What it does |
| --- | --- |
| `GET /api/games/{id}/mods` | `[{name, kind, size_bytes, file_count}]`, `kind` being `folder`, `archive` or `file`. |
| `POST /api/games/{id}/mods/{name}/prepare` | A folder starts being zipped on the server; an archive or file is ready at once. |
| `GET /api/games/{id}/mods/{name}/status` | `{state, bytes_done, bytes_total, error}`, `state` being `idle`, `zipping`, `ready` or `failed`. |
| `GET /api/games/{id}/mods/{name}/download` | The file or the zip. Supports ranges and an `ETag`, so a download can resume (`If-Range`). |
| `POST /api/games/{id}/mods/{name}/cancel` | Stop zipping. |
| `POST /api/games/{id}/mods/{name}/downloaded?machine=NAME` | Tell the server the mod is on this machine: the user gets a notification. |

MOG Client does not install mods: it only fetches them into the game's `mods` folder. Percent-encode the mod's name.

## 9b. Game addons: mods, patches, DLC and extras kept on the server (optional)

An addon is a zip of the files a mod, a patch, a DLC or an extra added on top of a game, kept on the server **for good**: it is not
part of the install cache, so its expiry and clearing it leave addons alone (`MOG_BASE_PATH/addons`, one folder per
entity). The zip's member names are paths relative to the game's install folder, the same ones the install manifest uses,
so extracting it over the installed game puts the files where they belong. A client may also put files of the game's Wine
prefix in it, under the reserved top folder `__prefix__/drive_c/...` (old games write outside their own folder); the server
keeps such members as they are and a client extracts that folder into its own prefix.

Two ways make one, with the same result:

- **On the server.** An install that runs more than one installer (see [5.3](#53-deciding-what-to-run)) keeps what the
  patches after the first changed as one `patch` addon, named after the last file installed.
- **On a client.** The client runs a mod, patch, DLC or extra on its own copy of the game, zips what changed and uploads it.

| Call | What it does |
| --- | --- |
| `GET /api/games/{id}/addons` | `[{id, game_id, category, name, size_bytes, file_count, user_id, session_id, created_at}]`. `category` is `mod`, `patch`, `dlc` or `extra`. An extra is any other addon: a generic set of files added on top of a game. |
| `GET /api/games/addons` | Every addon of every game, for a cache view. |
| `POST /api/games/{id}/addons` | Multipart form: `category`, `name` and `file` (the zip). `201` with the addon. `400` for a wrong category, an empty name, a file that is not a zip, or a member path that leaves the game's folder; `413` over the size limit (`ADDONS_MAX_BYTES`, 8 GiB by default). It never overwrites: each upload is a new addon. |
| `GET /api/games/{id}/addons/{addon_id}/download` | The zip. |
| `PATCH /api/games/{id}/addons/{addon_id}` | JSON `{name}`: rename it (the name is sanitized like on upload; content and category stay). Only an admin or the user who added it (`403` otherwise); `400` for an empty name. |
| `DELETE /api/games/{id}/addons/{addon_id}` | Delete it. Only an admin or the user who added it (`403` otherwise). |

A client that applies an addon extracts the zip over the game and records the files in its install manifest, so they are
never taken for save files. MOG offers basic modding and is **not a mod manager**: there is no load order, no conflict
resolution and no enabling or disabling. Use dedicated software for that.

## 10. Notifications and other endpoints

`GET /api/notifications` returns `{notifications: [...], unread: N}`. A notification has an `id`, a `kind`, a `title`,
a `body`, optionally the `game_id` and `session_id` it is about, `read` and `created_at`. The server writes them
for things a person should hear about even if the client was not looking: an installer that needs a person, a
finished install, an install smaller than what it came from (`kind` `install_small`, a warning only: the install
stays done, but the installer may have stopped on the way), an install that is run again (`kind` `install_retry`: the installer
stopped before its install, and the body says why in a few words), an auto mode install that failed (`kind` `auto_mode_failed`:
the reason in a few words is in the title, in brackets, and the whole error is the body), a mod that is zipped or downloaded,
a save that was synced. `POST /api/notifications/read` and
`POST /api/notifications/{id}/read` mark them read; `DELETE /api/notifications` and `DELETE /api/notifications/{id}`
remove them. MOG Client polls every 15 seconds and shows the unread count on the user's picture.

Admin-only endpoints (libraries, scanning and scraping, settings, users, the install cache and Proton builds) exist
for the web UI and are not needed by a client.

## 11. Deep links from the web UI

The web UI has an **Install** button that opens `mog://install/<game id>?server=<url-encoded server address>`. A
client that registers the `mog` scheme gets the game and the server and can start its install. MOG Client does this
(it checks that the server in the link is the one the user is signed in to, and asks otherwise), and the web UI
tells the user to install the client when nothing answers. If your client registers the same scheme only one of
the two will win on a machine; use a different scheme if both should work side by side.

## 12. What MOG Client does, by module

If you want to see a working implementation, these are the files to read in
[MOG-Client](https://github.com/MOG-My-Own-Games/MOG-Client) (`mog_client/`):

| Module | What it is |
| --- | --- |
| `api.py` | The HTTP client: Basic auth, retries, Range streaming of one file, and one method for each endpoint above. |
| `transfer.py` | The download loop (manifest polling, parallel workers, stall detection, vanished files), verify-and-repair, and the session poll. |
| `manager.py` | The whole install: start or resume, download, verify, record, then entries (executable, launch script, desktop entry, Steam shortcut). |
| `mods.py` | Fetching a mod (prepare, follow the zipping, resumable download, cancel). |
| `addons.py` | Running a mod, patch, DLC or extra as a layer on an installed game: what it changed is sent to the server as an addon, or an addon the server kept is extracted over the game. Both go through the install ledger, so the files are not saves. |
| `saves/` | Devices, finding a game's save files (Wine prefix or native folders), the archive format, backup and restore with the policy of [8.4](#84-the-policy-mog-client-follows). |
| `launcher.py`, `gameplay.py`, `steam.py` | Executable discovery, launch commands per engine, watching the running game, Steam shortcuts. |
| `protocol.py` | The `mog://` link and registering it with the system. |
| `grouping.py`, `ordering.py`, `snapshot.py` | Games grouped by title, the library's sort orders, and what is kept on disk so the window opens at once. |
| `cli.py` | The same flow with no window: `mog --base URL --user U --pass P --game-id N --out DIR` starts or resumes an install and streams it into `DIR`. |

The CLI is the shortest path to understanding the protocol: it is the flow above, in a few hundred lines of
standard-library Python.

## 13. A minimal integration, step by step

1. **Sign in.** `GET /api/users/me` with Basic auth. Keep the credentials safe on your side.
2. **List the games.** `GET /api/games`. Show `name`, the cover from `/api/games/{id}/cover`, the summary.
3. **Check for an install that is already there.** `GET /api/games/{id}/install`.
4. **Start one.** `POST /api/games/{id}/install` with `{}`. It may come back `queued`; an older server may answer `429`.
5. **Poll** the session and the manifest every 3 s. Stop on `failed` or `expired`; ask the user on
   `awaiting_installer`.
6. **Download** every file with Range, as the manifest grows, writing as the body arrives.
7. **Finish** when the session is `done` and every file is complete on disk.
8. **Verify** with `/install/files`, repair mismatches.
9. **Hand the folder to your launcher.** Choosing and launching the executable is your side.
10. **Optional, in this order of value:** the extract-as-it-is question ([5.3](#53-deciding-what-to-run)), resume after
    a restart, saves, mods, notifications, the `mog://` scheme.

## 14. Example: install one game in about 80 lines

Standard library only. It follows 3 to 8 above: it reuses a finished install, starts one otherwise, downloads
while the installer runs, and verifies at the end. It does not handle `awaiting_installer` beyond telling you what
to do, and it asks nothing about extracting.

```python
import base64, hashlib, json, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

BASE, USER, PASSWORD = "http://localhost:5000", "admin", "secret"
AUTH = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()


def call(method, path, body=None, extra=None):
    """-> (status, body bytes, headers). Never raises on an HTTP status."""
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": AUTH, "Accept": "application/json", **({"Content-Type": "application/json"} if data else {}), **(extra or {})}
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def get_json(path):
    status, body, _ = call("GET", path)
    return status, (json.loads(body) if body else None)


def fetch_more(game, sid, rel, dest):
    """Ask for what is sealed beyond what is already in `dest`."""
    have = dest.stat().st_size if dest.exists() else 0
    url = f"/api/games/{game}/install/stream/{urllib.parse.quote(rel)}?session_id={sid}"
    status, body, _ = call("GET", url, extra={"Range": f"bytes={have}-"} if have else None)
    if status == 416:  # nothing new sealed yet: not an error
        return
    if status not in (200, 206):
        raise RuntimeError(f"{rel}: HTTP {status}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    mode = "wb" if status == 200 else "ab"  # 200: the server sent it whole, start over
    with open(dest, mode) as f:
        f.write(body)


def install(game, out: Path):
    status, session = get_json(f"/api/games/{game}/install")
    if status != 200 or session["state"] != "done":  # a finished install is reused, never run twice
        status, body, _ = call("POST", f"/api/games/{game}/install", {})
        if status != 200:
            sys.exit(f"could not start: HTTP {status} {body.decode()}")
        session = json.loads(body)
    sid = session["id"]
    while True:
        _, session = get_json(f"/api/games/{game}/install?session_id={sid}")
        state = session["state"]
        if state in ("failed", "expired"):
            sys.exit(f"install {state}: {session['error']}")
        if state == "awaiting_installer":
            sys.exit(f"pick an installer: GET /install/candidates, then POST again (or open {BASE}{session['vnc_url'] or ''})")
        status, manifest = get_json(f"/api/games/{game}/install/stream/manifest?session_id={sid}")
        files = manifest["files"] if status == 200 else []
        for f in files:
            dest = out / f["path"]
            have = dest.stat().st_size if dest.exists() else 0
            if f["complete"] and have >= f["size_bytes"]:
                continue
            if f["complete"] or have < f["sealed_bytes"]:
                fetch_more(game, sid, f["path"], dest)
        everything = bool(files) and all(f["complete"] and (out / f["path"]).exists() and (out / f["path"]).stat().st_size >= f["size_bytes"] for f in files)
        if state == "done" and everything:  # both: the server is done AND every file is down
            break
        time.sleep(3)
    _, final = get_json(f"/api/games/{game}/install/files?session_id={sid}")
    for f in final["files"]:
        path = out / f["path"]
        if hashlib.sha1(path.read_bytes()).hexdigest() != f["sha1"]:  # fine for small files; hash in chunks for big ones
            print("repairing", f["path"])
            path.write_bytes(call("GET", f"/api/games/{game}/install/files/{urllib.parse.quote(f['path'])}?session_id={sid}")[1])
    print(f"done: {len(final['files'])} files in {out}")


if __name__ == "__main__":
    install(int(sys.argv[1]), Path(sys.argv[2]))
```

For real use, stream bodies to disk in chunks instead of reading them whole, run several files at once
(`download_workers`), delete local files the final list no longer has, and hash in chunks.

## 15. Security and compatibility notes

- **Keep it on your LAN.** MOG Server is developed through **Human-Directed Agentic Engineering**. It uses plain HTTP with Basic Authentication by default, meaning credentials are transmitted unencrypted over the network. Do not expose it directly to the internet. If you need remote access, put it behind a VPN or a trusted TLS-terminating reverse proxy. The project does not officially support internet-exposed deployments.
- **Treat what the server sends as untrusted on your side too.** Paths in a manifest are meant to be relative to
  the install folder; refuse any that are not (`..`, absolute paths, drive letters) before writing a byte. MOG
  Client checks the keys of a save archive this way; do the same for manifest paths in yours.
- **Games you own.** MOG is for games and installers you are entitled to use. Please keep that in what you build
  on it.
- **Stability.** The API is used by the web UI and MOG Client and changes together with them; the endpoints in this
  document are the ones a client relies on and are kept compatible, with new ones added beside them. Check
  `/api/health` for the version and treat unknown fields as ignorable.
- **Licences.** MOG Server is AGPL-3.0-or-later and MOG Client is GPL-3.0. Talking to the server over HTTP is what
  the API is for. If you copy code from either, follow its licence; if you are unsure, ask in an issue.

Questions, corrections and integrations you have built are welcome as issues or pull requests on the
[MOG-Server](https://github.com/MOG-My-Own-Games/MOG-Server) repository.
