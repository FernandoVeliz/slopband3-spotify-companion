# slopband3 Spotify Companion — Agent Guide

Standalone, zero-dependency Python 3 web app bridging Spotify (OAuth 2.0 PKCE), RhythmVerse search/downloads, and the `slopband3` (`band3.exe`) built-in HTTP server (`127.0.0.1:21070`).

## Constraints
- **Keep all changes inside `spotify_companion\`.** Do not modify `band3.exe`, `band3.toml`, or `slopband3` C++ source.
- **Zero external Python dependencies.** `server.py` uses Python 3 stdlib only (`ThreadingHTTPServer` on `127.0.0.1:21075`).
- **Never expose secrets.** Do not echo `gdrive_api_key`, `gdrive_oauth_client_secret`, or OAuth tokens from `config.json` / `tokens.json` / `gdrive_tokens.json` in API responses or logs.

## Project Layout
- `server.py` — Backend HTTP server, Spotify PKCE OAuth, `band3` proxy, RhythmVerse caching/matching, and opt-in Google Drive API folder indexer/downloader.
- `index.html` — Single-page dark-mode web UI (vanilla HTML/CSS/JS; navigation state stored in `localStorage` under `slopband3_nav`).
- `start.bat` — Windows launcher.
- `config.json` — Local config (Spotify client ID, optional Drive API key/folder ID, Google OAuth client ID/secret, `content_import_dir`).
- `tokens.json` — Saved Spotify OAuth tokens.
- `gdrive_tokens.json` — Saved Google Drive OAuth tokens (created by Connect Google Account; never echo/refresh-log its contents).
- `rv_cache.json` — Persistent RhythmVerse search cache.
- `gdrive_cache.json` — Persistent Google Drive folder index cache (24h TTL).

## Verified `slopband3` Behavior (Do Not Assume Otherwise)
- **HTTP endpoints (`127.0.0.1:21070`):**
  - `GET /list_songs` — INI-style blocks (`[shortname]`, `shortname=`, `title=`, `artist=`, `album=`, `origin=`).
  - `GET /jump?shortname=<shortname>` — `200 OK` (highlights song; does not auto-start), `409 Conflict` (not on Music Library screen), `404 Not Found`.
  - `GET /status` — Returns `in_library`, `playing`, `screen`, `ha_state`.
  - `GET /execute?script=<url-encoded DTA>` — Gated by `http_allow_scripts`.
- **Content loading:**
  - `content_folders` defaults to `..\songs` (`band3.toml` does not override it).
  - `..\content_import\` is the bundled Python importer package (`runner.py`, `stfs.py`, `dtb.py`, etc.), **not** a watched drop folder.
  - `band3` populates its song list in memory at startup and has **no** HTTP `/rescan` endpoint. Externally added files in `songs\` only appear after restarting `band3.exe` (only internal `AddLivePackages()` updates the list live).
- **RhythmVerse downloads:**
  - `band3` prefers `external_url` over `download_url`. When `external_url` points to an Xbox Marketplace link, `file_hosts::CanDownload()` rejects it (`download: false`).
  - Entries failing `file_hosts::CanDownload()` (or with `zippata` set) return `409` from `POST /rv/download`.

## Running & Verifying Changes
- After editing `server.py`: restart `start.bat`.
- After editing `index.html`: hard-refresh the browser.
- Google Drive imports write atomically via `.part` -> final move into `content_import_dir` (defaults to `..\songs\`) with `[gdrive]` stderr logging.
