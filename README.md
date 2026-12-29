# slopband3 Spotify + RhythmVerse Companion

A standalone, zero-dependency local web app (Python 3 stdlib + single-page HTML UI) that runs alongside `band3.exe` without modifying or recompiling `slopband3`.

## What it does
- Connects to your Spotify account via **OAuth 2.0 Authorization Code with PKCE** (no Client Secret needed).
- Browses your **Liked Songs**, **Playlists**, **Saved Albums**, **Top Tracks** (4 weeks / 6 months / all time), and **Recently Played**.
- Scans tracks against **RhythmVerse** through `band3`'s built-in `/rv/search` API (so you automatically get `In Library`, `Downloaded`, `Chart Available`, and instrument tier badges).
- Normalizes Spotify titles (strips remaster/live/edit tags) and falls back to artist search when RhythmVerse doesn't match by title.
- Caches match results in `rv_cache.json` (7-day TTL) so reopening big playlists is instant.
- Queues downloads straight into `band3` via `POST /rv/download` and tracks progress in the **Downloads** drawer.
- Includes a **RhythmVerse Search** tab for quick manual lookups.
- Optional **Google Drive folder importer**: indexes a shared Drive folder, matches tracks by title/artist, and imports files into `songs/` via **Google account OAuth** (downloads as you, bypassing the public API-key quota) with an automatic copy-then-download fallback.

## Prerequisites
This repository only contains the companion app; it does **not** include `band3.exe` or the rest of slopband3.

1. Download the slopband3 files/release from the official project repository: **https://github.com/idio-sync/slopband3**
2. Set up and launch `band3.exe` with `http_enabled = true` in `band3.toml` (default port `21070`).
3. Run this companion app alongside it. You can keep the `spotify_companion` folder next to `band3.exe` or anywhere else and point **Settings > band3 Local Server URL** at the running server.

## Quick start
1. Make sure `band3.exe` from [slopband3](https://github.com/idio-sync/slopband3) is running with `http_enabled = true` in `band3.toml` (default port `21070`).
2. Double-click `start.bat` (or run `python server.py` in this folder).
3. Your browser opens the companion app on port `21075`.

## One-time Spotify setup
1. Open the Spotify Developer Dashboard and create a new app.
2. In your app's **Settings**, add the exact **Redirect URI** shown in the companion app's **Settings** modal (port `21075`, path `/callback`, using `127.0.0.1` — Spotify does not allow `localhost` for loopback HTTP redirects).
3. Copy the app's **Client ID**, paste it into **Settings** in the companion app, and click **Save**.
4. Click **Connect Spotify** and approve access.

## Google Drive importer setup (step-by-step)
The importer works best signed in with your own Google account. Downloads then run as your account (the same way a browser download does), instead of through an anonymous API key that shares a heavily hit public per-file quota (`403 downloadQuotaExceeded`).

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create a new project (or select an existing one).
2. Go to **APIs & Services → Library**, search for **Google Drive API**, and click **Enable**.
3. Go to **APIs & Services → OAuth consent screen** (or **Google Auth Platform → Branding/Audience**):
   - Choose **External** user type, fill in app name + your email, and save.
   - Under **Data access / Scopes**, add `https://www.googleapis.com/auth/drive`, `openid`, and `email`. (Full Drive scope is needed so the copy fallback can create/delete its temporary copy.)
   - Under **Audience / Test users**, add your own Google account.
4. Click **Publish app** so the publishing status becomes **In production**. In *Testing* mode Google expires refresh tokens after **7 days**. The app can stay unverified — you'll see a "Google hasn't verified this app" warning once during sign-in; click **Advanced → Go to … (unsafe)**.
5. Go to **APIs & Services → Credentials → + Create Credentials → OAuth client ID**, choose **Desktop app**, create it, and copy the **Client ID** and **Client secret**.
6. In the companion app's **Settings**, open the Google Drive section and:
   - Paste the **OAuth Client ID** and **OAuth Client Secret**.
   - Paste the shared folder URL or ID into **Google Drive Folder ID**.
   - Check **Enable** and click **Save**.
7. Click **Connect Google Account**, approve the permissions in the browser, and you'll be redirected back to the app. Settings should show **Connected as you@example.com**.
8. Find tracks in your library — matched files show an amber **Import from Drive** button. Clicking it downloads the file into your configured songs folder; restart `band3.exe` afterwards to load it.

### How downloads work
1. **Direct OAuth download** — calls the Drive API with your account's OAuth token (no API key), streaming to `.part` and atomically moving into `songs/`.
2. **Copy fallback** — if Google still returns `403 downloadQuotaExceeded` (possible when someone else owns the file), the app copies the file into a `slopband3_imports` folder in **your** My Drive (new file ID = fresh quota), downloads the copy as you, then deletes the temp copy. The folder is left empty; it is reused for future fallbacks. This temporarily uses ~one song's worth of your Drive storage.
3. **API key fallback** — if no Google account is connected, the old API-key download path is used. An optional API key is also still accepted for folder listing.

### API key fallback (optional)
If you prefer not to use OAuth for listing, create an API key under **Credentials → + Create Credentials → API key** (restrict it to the Google Drive API) and paste it into Settings. The shared folder must be *Anyone with the link can view*. Note that API-key downloads still hit the public per-file quota and can fail with `downloadQuotaExceeded`.

If Google Drive downloads fail in the app but work in the browser:
- Make sure Settings shows **Connected as …** (click **Reconnect** if your access was revoked or expired).
- If the folder owner has disabled copying/downloading for viewers, neither OAuth nor the copy fallback can fetch the file — ask the owner to allow it or use the browser manually.

## Local data and secrets
These files are created/updated locally at runtime and are **gitignored** — never commit them:
- `config.json` — local settings including Spotify client ID, optional Google Drive API key / OAuth client secret, and folder ID.
- `tokens.json` — Spotify OAuth access/refresh tokens.
- `gdrive_tokens.json` — Google Drive OAuth tokens.
- `rv_cache.json`, `gdrive_cache.json` — local search/folder index caches.

Use `config.example.json` as a template (`copy config.example.json config.json`) or configure everything through the **Settings** modal in the app. The example file contains no credentials.

## Notes
- Spotify's Web API lets standard developer-mode apps read your **Liked Songs**, **Saved Albums**, **Top Tracks**, **Recently Played**, and **user/followed playlists**. Spotify-curated algorithmic playlists (such as Daily Mixes) are restricted by Spotify for standard dev-mode apps.
- Tokens are stored locally in `tokens.json` (Spotify) and `gdrive_tokens.json` (Google) and auto-refresh. Click **Disconnect** to remove them. Client secrets/tokens are never echoed back to the browser or logged.
- You can move this entire `spotify_companion` folder anywhere (e.g., to `E:\RB3\spotify_companion`) — it does not depend on being inside the `band3` folder, so updating `slopband3` won't overwrite it.
