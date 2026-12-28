#!/usr/bin/env python3
"""Standalone Spotify + RhythmVerse companion server for slopband3 (band3).

Zero external dependencies (Python 3 stdlib only).
Serves a local web UI that:
- Connects to Spotify via OAuth 2.0 Authorization Code with PKCE
- Browses Liked Songs, Saved Albums, Playlists, Top Tracks, and Recently Played
- Matches tracks against RhythmVerse via band3's built-in /rv/search API
- Caches match results in rv_cache.json
- Triggers downloads straight into band3 via POST /rv/download
"""

from __future__ import annotations

import base64
import hashlib
import html as html_lib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
TOKENS_PATH = APP_DIR / "tokens.json"
CACHE_PATH = APP_DIR / "rv_cache.json"
GDRIVE_CACHE_PATH = APP_DIR / "gdrive_cache.json"
GDRIVE_TOKENS_PATH = APP_DIR / "gdrive_tokens.json"
INDEX_PATH = APP_DIR / "index.html"
ICONS_DIR = APP_DIR / "icons"
TIER_ICON_FILES = ("tier_icons_white.png", "tier_icons_blue.png", "difficulty_rings.png")

DEFAULT_PORT = 21075
DEFAULT_BAND3_HOST = "127.0.0.1"
DEFAULT_BAND3_PORT = 21070
SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_HOST = "api.spotify.com"
SPOTIFY_SCOPES = (
    "user-library-read "
    "playlist-read-private "
    "playlist-read-collaborative "
    "user-top-read "
    "user-read-recently-played"
)
GDRIVE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GDRIVE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GDRIVE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GDRIVE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"
GDRIVE_API_HOST = "www.googleapis.com"
GDRIVE_FULL_SCOPE = "https://www.googleapis.com/auth/drive"
GDRIVE_SCOPES = f"{GDRIVE_FULL_SCOPE} openid email"
CACHE_TTL_SECONDS = 7 * 24 * 60 * 60  # 7 days

_lock = threading.RLock()
_pkce_state: dict[str, str] = {}
_gdrive_oauth_state: dict[str, str] = {}
_gdrive_refresh_lock = threading.Lock()
_rv_rate_lock = threading.Lock()
_rv_last_req_ts = 0.0
_page_keys_cache: dict[tuple[str, str, int, int], tuple[float, list[str]]] = {}
PAGE_KEYS_TTL_SECONDS = 10 * 60


def build_url(scheme: str, netloc: str, path: str = "", query: str = "") -> str:
    return urllib.parse.urlunparse((scheme, netloc, path, "", query, ""))


def default_band3_url() -> str:
    return build_url("http", f"{DEFAULT_BAND3_HOST}:{DEFAULT_BAND3_PORT}")


def load_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


def save_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


DEFAULT_CONTENT_IMPORT = APP_DIR.parent / "songs"
_OLD_DEFAULT_IMPORT = str(APP_DIR.parent / "content_import")


def get_config() -> dict[str, Any]:
    with _lock:
        cfg = load_json(CONFIG_PATH, {})
        target_dir = str(cfg.get("content_import_dir", str(DEFAULT_CONTENT_IMPORT))).strip() or str(DEFAULT_CONTENT_IMPORT)
        if target_dir.rstrip("\\/").lower() == _OLD_DEFAULT_IMPORT.rstrip("\\/").lower():
            target_dir = str(DEFAULT_CONTENT_IMPORT)
        return {
            "spotify_client_id": str(cfg.get("spotify_client_id", "")).strip(),
            "band3_url": str(cfg.get("band3_url", default_band3_url())).strip().rstrip("/"),
            "port": int(cfg.get("port", DEFAULT_PORT)),
            "gdrive_enabled": bool(cfg.get("gdrive_enabled", False)),
            "gdrive_api_key": str(cfg.get("gdrive_api_key", "")).strip(),
            "gdrive_folder_id": str(cfg.get("gdrive_folder_id", "")).strip(),
            "gdrive_oauth_client_id": str(cfg.get("gdrive_oauth_client_id", "")).strip(),
            "gdrive_oauth_client_secret": str(cfg.get("gdrive_oauth_client_secret", "")).strip(),
            "content_import_dir": target_dir,
        }


def extract_gdrive_folder_id(raw: str) -> str:
    s = str(raw or "").strip()
    m = re.search(r"/folders/([A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    m = re.search(r"[?&]id=([A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    return s


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    with _lock:
        cfg = get_config()
        if "spotify_client_id" in updates:
            cfg["spotify_client_id"] = str(updates["spotify_client_id"]).strip()
        if "band3_url" in updates and str(updates["band3_url"]).strip():
            cfg["band3_url"] = str(updates["band3_url"]).strip().rstrip("/")
        if "port" in updates:
            try:
                p = int(updates["port"])
                if 1 <= p <= 65535:
                    cfg["port"] = p
            except ValueError:
                pass
        if "gdrive_enabled" in updates:
            cfg["gdrive_enabled"] = bool(updates["gdrive_enabled"])
        if "gdrive_api_key" in updates and str(updates["gdrive_api_key"]).strip():
            cfg["gdrive_api_key"] = str(updates["gdrive_api_key"]).strip()
        if "gdrive_folder_id" in updates:
            cfg["gdrive_folder_id"] = extract_gdrive_folder_id(updates["gdrive_folder_id"])
        if "gdrive_oauth_client_id" in updates:
            cfg["gdrive_oauth_client_id"] = str(updates["gdrive_oauth_client_id"]).strip()
        if "gdrive_oauth_client_secret" in updates and str(updates["gdrive_oauth_client_secret"]).strip():
            cfg["gdrive_oauth_client_secret"] = str(updates["gdrive_oauth_client_secret"]).strip()
        if "content_import_dir" in updates and str(updates["content_import_dir"]).strip():
            cfg["content_import_dir"] = str(updates["content_import_dir"]).strip()
        save_json(CONFIG_PATH, cfg)
        return cfg


def get_redirect_uri(port: int) -> str:
    return build_url("http", f"127.0.0.1:{port}", "/callback")


# ---------------------------------------------------------------------------
# Spotify OAuth 2.0 PKCE + API helpers
# ---------------------------------------------------------------------------

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def start_spotify_auth(cfg: dict[str, Any]) -> str:
    client_id = cfg["spotify_client_id"]
    if not client_id:
        raise ValueError("Missing Spotify Client ID. Open Settings and paste your Client ID first.")
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    state = secrets.token_urlsafe(16)
    with _lock:
        _pkce_state["verifier"] = verifier
        _pkce_state["state"] = state
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": get_redirect_uri(cfg["port"]),
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "state": state,
        "scope": SPOTIFY_SCOPES,
    }
    return f"{SPOTIFY_AUTH_URL}?{urllib.parse.urlencode(params)}"


def _post_form(url: str, data: dict[str, str], timeout: int = 15) -> tuple[int, dict[str, Any]]:
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "slopband3-spotify-companion/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": raw or str(e)}


def exchange_spotify_code(code: str, state: str, cfg: dict[str, Any]) -> None:
    with _lock:
        expected_state = _pkce_state.get("state")
        verifier = _pkce_state.get("verifier")
    if not verifier or not expected_state or state != expected_state:
        raise ValueError("Invalid OAuth state. Please try connecting to Spotify again.")
    status, payload = _post_form(
        SPOTIFY_TOKEN_URL,
        {
            "client_id": cfg["spotify_client_id"],
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": get_redirect_uri(cfg["port"]),
            "code_verifier": verifier,
        },
    )
    if status != 200 or "access_token" not in payload:
        err = payload.get("error_description") or payload.get("error") or f"HTTP {status}"
        raise ValueError(f"Spotify token exchange failed: {err}")
    tokens = {
        "access_token": payload["access_token"],
        "refresh_token": payload.get("refresh_token", ""),
        "expires_at": int(time.time()) + int(payload.get("expires_in", 3600)) - 60,
    }
    with _lock:
        save_json(TOKENS_PATH, tokens)
        _pkce_state.clear()


def get_spotify_access_token(cfg: dict[str, Any]) -> str | None:
    with _lock:
        tokens = load_json(TOKENS_PATH, None)
    if not tokens or not tokens.get("access_token"):
        return None
    if time.time() < float(tokens.get("expires_at", 0)):
        return str(tokens["access_token"])
    refresh_token = tokens.get("refresh_token")
    if not refresh_token or not cfg["spotify_client_id"]:
        return None
    status, payload = _post_form(
        SPOTIFY_TOKEN_URL,
        {
            "client_id": cfg["spotify_client_id"],
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
    )
    if status != 200 or "access_token" not in payload:
        return None
    new_tokens = {
        "access_token": payload["access_token"],
        "refresh_token": payload.get("refresh_token") or refresh_token,
        "expires_at": int(time.time()) + int(payload.get("expires_in", 3600)) - 60,
    }
    with _lock:
        save_json(TOKENS_PATH, new_tokens)
    return str(new_tokens["access_token"])


def spotify_get(path: str, cfg: dict[str, Any]) -> tuple[int, Any]:
    token = get_spotify_access_token(cfg)
    if not token:
        return 401, {"error": "Not connected to Spotify"}
    if path.startswith("http"):
        url = path
    else:
        split = urllib.parse.urlsplit(path)
        url = build_url("https", SPOTIFY_API_HOST, f"/v1{split.path}", split.query)
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "slopband3-spotify-companion/1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": raw or str(e)}
    except Exception as e:
        return 502, {"error": str(e)}


def simplify_track(t: dict[str, Any]) -> dict[str, Any] | None:
    if not t or not t.get("name"):
        return None
    artists = [a.get("name", "") for a in (t.get("artists") or []) if a.get("name")]
    album = t.get("album") or {}
    images = album.get("images") or []
    art = images[-1]["url"] if images else ""
    if len(images) >= 2:
        art = images[1]["url"]
    return {
        "id": t.get("id") or f"{t.get('name')}|{', '.join(artists)}",
        "title": t.get("name", ""),
        "artist": artists[0] if artists else "",
        "artists": artists,
        "album": album.get("name", ""),
        "duration_ms": int(t.get("duration_ms") or 0),
        "art": art,
        "url": (t.get("external_urls") or {}).get("spotify", ""),
    }


# ---------------------------------------------------------------------------
# band3 local server helpers
# ---------------------------------------------------------------------------

def band3_request(
    method: str,
    path: str,
    cfg: dict[str, Any],
    json_body: dict[str, Any] | None = None,
    timeout: int = 12,
) -> tuple[int, Any]:
    url = f"{cfg['band3_url']}{path}"
    data = None
    headers = {"User-Agent": "slopband3-spotify-companion/1.0"}
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return resp.status, {"ok": True}
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, {"ok": True, "raw": raw}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": raw or str(e)}
    except Exception as e:
        return 0, {"error": str(e)}


# ---------------------------------------------------------------------------
# Text normalization & RhythmVerse matching / caching
# ---------------------------------------------------------------------------

_SUFFIX_RE = re.compile(
    r"\s*[\(\[]\s*(?:"
    r"remaster(?:ed)?(?:\s+\d{4})?|\d{4}\s+remaster(?:ed)?|"
    r"radio\s+edit|single\s+version|album\s+version|explicit|clean|"
    r"bonus\s+track|deluxe(?:\s+edition)?|live(?:\s+at\b[^\)\]]*)?|"
    r"acoustic(?:\s+version)?|mono|stereo|edit|mix|version|"
    r"feat\.?[^\)\]]*|ft\.?[^\)\]]*"
    r")\s*[\)\]]",
    re.IGNORECASE,
)
_DASH_SUFFIX_RE = re.compile(
    r"\s+-\s+(?:"
    r"remaster(?:ed)?(?:\s+\d{4})?|\d{4}\s+remaster(?:ed)?|"
    r"radio\s+edit|single\s+version|album\s+version|live(?:\s+at\b.*)?|"
    r"acoustic(?:\s+version)?|mono|stereo|bonus\s+track|from\s+.*"
    r")\s*$",
    re.IGNORECASE,
)
_FEAT_RE = re.compile(r"\s+(?:feat\.?|ft\.?)\s+.*$", re.IGNORECASE)
_PUNCT_RE = re.compile(r"[^a-z0-9\s]+")
_WS_RE = re.compile(r"\s+")


def clean_title(title: str) -> str:
    s = title.strip()
    prev = None
    while prev != s:
        prev = s
        s = _SUFFIX_RE.sub("", s).strip()
        s = _DASH_SUFFIX_RE.sub("", s).strip()
    s = _FEAT_RE.sub("", s).strip()
    return s or title.strip()


def norm(text: str) -> str:
    s = text.lower()
    s = s.replace("&", " and ")
    s = _PUNCT_RE.sub(" ", s)
    s = _WS_RE.sub(" ", s).strip()
    return s


def token_set(text: str) -> set[str]:
    return {t for t in norm(text).split() if len(t) > 1 or t.isdigit()}


def score_candidate(target_title: str, target_artist: str, cand: dict[str, Any]) -> int:
    nt = norm(clean_title(target_title))
    na = norm(target_artist)
    ct = norm(clean_title(str(cand.get("title", ""))))
    ca = norm(str(cand.get("artist", "")))

    if not ct:
        return 0

    score = 0
    if ct == nt:
        score += 60
    elif nt and (nt in ct or ct in nt):
        score += 42
    else:
        tt = token_set(nt)
        tc = token_set(ct)
        if tt and tc:
            overlap = len(tt & tc) / max(len(tt), len(tc))
            if overlap >= 0.7:
                score += int(38 * overlap)
            elif overlap >= 0.5:
                score += int(20 * overlap)

    if na and ca:
        if ca == na:
            score += 40
        elif na in ca or ca in na:
            score += 30
        else:
            ta = token_set(na)
            tca = token_set(ca)
            if ta and tca:
                overlap = len(ta & tca) / max(len(ta), len(tca))
                score += int(28 * overlap)

    if cand.get("in_library"):
        score += 3
    elif cand.get("download"):
        score += 2
    return score


def _rv_throttle() -> None:
    global _rv_last_req_ts
    with _rv_rate_lock:
        now = time.monotonic()
        wait = 0.25 - (now - _rv_last_req_ts)
        if wait > 0:
            time.sleep(wait)
        _rv_last_req_ts = time.monotonic()


def rv_search(text: str, cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], str, str | None]:
    """Search RhythmVerse via band3's /rv/search endpoint."""
    q = text.strip()
    if len(q) < 3:
        return [], "none", "Query shorter than 3 characters"

    _rv_throttle()
    encoded = urllib.parse.quote(q, safe="")
    status, payload = band3_request("GET", f"/rv/search?text={encoded}&page=1", cfg, timeout=15)
    if status == 200 and isinstance(payload, dict) and isinstance(payload.get("songs"), list):
        return payload["songs"], "band3", None

    if status == 0:
        return [], "band3", "band3 is not reachable. Start band3.exe with http_enabled = true."
    err = None
    if isinstance(payload, dict):
        err = payload.get("error") or payload.get("message")
    return [], "band3", str(err or f"band3 /rv/search failed (HTTP {status})")


def mark_cached_downloaded(file_id: str) -> None:
    if not file_id:
        return
    with _lock:
        cache = load_json(CACHE_PATH, {})
        if not isinstance(cache, dict):
            return
        changed = False
        for entry in cache.values():
            if not isinstance(entry, dict):
                continue
            best = entry.get("best")
            if isinstance(best, dict) and best.get("file_id") == file_id and not best.get("downloaded"):
                best["downloaded"] = True
                changed = True
            for m in (entry.get("matches") or []):
                if isinstance(m, dict) and m.get("file_id") == file_id and not m.get("downloaded"):
                    m["downloaded"] = True
                    changed = True
        if changed:
            save_json(CACHE_PATH, cache)


def _cache_key(title: str, artist: str) -> str:
    return f"{norm(clean_title(title))}||{norm(artist)}"


def spotify_playlist_entry_track(entry: Any) -> Any:
    """Track object inside a playlist entry (new API uses `item`, legacy uses `track`)."""
    if not isinstance(entry, dict):
        return None
    track = entry.get("item")
    if isinstance(track, dict):
        return track
    return entry.get("track")


def _remember_page_keys(view: str, playlist_id: str, offset: int, limit: int, tracks: list[dict[str, Any]]) -> None:
    keys = [_cache_key(t.get("title", ""), t.get("artist", "")) for t in tracks if t.get("title")]
    if keys:
        with _lock:
            _page_keys_cache[(view, playlist_id, offset, limit)] = (time.time(), keys)


def _get_page_keys(view: str, playlist_id: str, page: int, limit: int, cfg: dict[str, Any]) -> list[str] | None:
    offset = (page - 1) * limit
    cache_id = (view, playlist_id, offset, limit)
    now = time.time()
    with _lock:
        hit = _page_keys_cache.get(cache_id)
        if hit and now - hit[0] < PAGE_KEYS_TTL_SECONDS:
            return hit[1]
    if view == "saved":
        code, data = spotify_get(f"/me/tracks?offset={offset}&limit={limit}", cfg)
    elif view == "playlist" and playlist_id:
        code, data = spotify_get(
            f"/playlists/{urllib.parse.quote(playlist_id)}/items?offset={offset}&limit={limit}&fields=items(item(name,artists(name)))",
            cfg,
        )
    else:
        return None
    if code != 200 or not isinstance(data, dict):
        return None
    keys: list[str] = []
    for item in (data.get("items") or []):
        track = spotify_playlist_entry_track(item) if view == "playlist" else (item or {}).get("track")
        if not isinstance(track, dict) or not track.get("name"):
            continue
        artists = [a.get("name", "") for a in (track.get("artists") or []) if a.get("name")]
        artist = artists[0] if artists else ""
        keys.append(_cache_key(track.get("name", ""), artist))
    with _lock:
        _page_keys_cache[cache_id] = (now, keys)
    return keys


_band3_songs_cache: tuple[float, list[dict[str, str]]] | None = None
BAND3_SONGS_TTL_SECONDS = 60


def parse_band3_songs(raw: str) -> list[dict[str, str]]:
    songs: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            if cur and cur.get("shortname"):
                songs.append(cur)
                cur = None
            continue
        if line.startswith("[") and line.endswith("]"):
            if cur and cur.get("shortname"):
                songs.append(cur)
            cur = {"shortname": line[1:-1].strip()}
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            k = k.strip().lower()
            if cur is None:
                cur = {}
            if k in ("shortname", "title", "artist", "album", "origin"):
                cur[k] = v.strip()
    if cur and cur.get("shortname"):
        songs.append(cur)
    return songs


def get_band3_songs(cfg: dict[str, Any], force: bool = False) -> tuple[list[dict[str, str]], str | None]:
    global _band3_songs_cache
    now = time.time()
    with _lock:
        if not force and _band3_songs_cache and now - _band3_songs_cache[0] < BAND3_SONGS_TTL_SECONDS:
            return _band3_songs_cache[1], None
    status, payload = band3_request("GET", "/list_songs", cfg, timeout=8)
    if status != 200:
        if status == 0:
            return [], "band3 is not reachable. Start band3.exe first."
        return [], f"band3 /list_songs failed (HTTP {status})"
    raw = payload.get("raw", "") if isinstance(payload, dict) else ""
    if not isinstance(raw, str):
        return [], "Unexpected /list_songs response from band3."
    songs = parse_band3_songs(raw)
    with _lock:
        _band3_songs_cache = (now, songs)
    return songs, None


def match_track_to_library(title: str, artist: str, songs: list[dict[str, str]]) -> dict[str, str] | None:
    best_score = 0
    best_song: dict[str, str] | None = None
    for s in songs:
        sc = score_candidate(title, artist, s)
        if sc >= 75 and sc > best_score:
            best_score = sc
            best_song = s
    if not best_song:
        return None
    return {
        "shortname": best_song.get("shortname", ""),
        "title": best_song.get("title", ""),
        "artist": best_song.get("artist", ""),
        "origin": best_song.get("origin", ""),
        "match_score": str(best_score),
    }


# ---------------------------------------------------------------------------
# Google Drive OAuth 2.0 helpers
# ---------------------------------------------------------------------------

GDRIVE_USER_AGENT = "slopband3-spotify-companion/1.0"
GDRIVE_OAUTH_TIMEOUT_SECONDS = 600


class GdriveError(Exception):
    def __init__(self, message: str, status: int = 0, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def get_gdrive_redirect_uri(port: int) -> str:
    return build_url("http", f"127.0.0.1:{port}", "/gdrive/callback")


def load_gdrive_tokens() -> dict[str, Any] | None:
    with _lock:
        data = load_json(GDRIVE_TOKENS_PATH, None)
    return data if isinstance(data, dict) else None


def gdrive_tokens_connected(tokens: dict[str, Any] | None) -> bool:
    return bool(tokens and (tokens.get("refresh_token") or tokens.get("access_token")))


def gdrive_has_credentials(cfg: dict[str, Any]) -> bool:
    if gdrive_tokens_connected(load_gdrive_tokens()):
        return True
    return bool(str(cfg.get("gdrive_api_key", "")).strip())


def gdrive_public_status(cfg: dict[str, Any]) -> dict[str, Any]:
    tokens = load_gdrive_tokens()
    connected = gdrive_tokens_connected(tokens)
    has_cred = connected or bool(str(cfg.get("gdrive_api_key", "")).strip())
    return {
        "gdrive_enabled": bool(cfg.get("gdrive_enabled")),
        "gdrive_configured": bool(has_cred and cfg.get("gdrive_folder_id")),
        "gdrive_folder_id": cfg.get("gdrive_folder_id", ""),
        "gdrive_oauth_connected": connected,
        "gdrive_oauth_email": str((tokens or {}).get("email") or "") if connected else "",
        "gdrive_oauth_client_id": str(cfg.get("gdrive_oauth_client_id", "")),
        "gdrive_oauth_client_configured": bool(cfg.get("gdrive_oauth_client_id")),
        "gdrive_oauth_client_secret_saved": bool(cfg.get("gdrive_oauth_client_secret")),
        "gdrive_oauth_redirect_uri": get_gdrive_redirect_uri(int(cfg.get("port", DEFAULT_PORT))),
        "gdrive_api_key_saved": bool(cfg.get("gdrive_api_key")),
    }


def start_gdrive_auth(cfg: dict[str, Any]) -> str:
    client_id = str(cfg.get("gdrive_oauth_client_id", "")).strip()
    if not client_id:
        raise ValueError("Missing Google OAuth Client ID. Open Settings and paste your Desktop app Client ID first.")
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    state = secrets.token_urlsafe(16)
    redirect_uri = get_gdrive_redirect_uri(int(cfg["port"]))
    with _lock:
        _gdrive_oauth_state["verifier"] = verifier
        _gdrive_oauth_state["state"] = state
        _gdrive_oauth_state["redirect_uri"] = redirect_uri
        _gdrive_oauth_state["started"] = str(time.time())
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": GDRIVE_SCOPES,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "state": state,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
    }
    return f"{GDRIVE_AUTH_URL}?{urllib.parse.urlencode(params)}"


def _fetch_google_email(access_token: str) -> str:
    try:
        req = urllib.request.Request(
            GDRIVE_USERINFO_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "User-Agent": GDRIVE_USER_AGENT,
            },
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return str(data.get("email") or "")
    except Exception:
        return ""


def exchange_gdrive_code(code: str, state: str, cfg: dict[str, Any]) -> None:
    if not code:
        raise ValueError("Google did not return an authorization code. Please try connecting again.")
    with _lock:
        expected_state = _gdrive_oauth_state.get("state")
        verifier = _gdrive_oauth_state.get("verifier")
        redirect_uri = _gdrive_oauth_state.get("redirect_uri") or get_gdrive_redirect_uri(int(cfg["port"]))
        started = float(_gdrive_oauth_state.get("started") or 0)
    if not verifier or not expected_state or state != expected_state:
        raise ValueError("Invalid OAuth state. Please try connecting your Google account again.")
    if started and time.time() - started > GDRIVE_OAUTH_TIMEOUT_SECONDS:
        raise ValueError("Google sign-in timed out. Please try connecting again.")
    form = {
        "client_id": str(cfg.get("gdrive_oauth_client_id", "")).strip(),
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    client_secret = str(cfg.get("gdrive_oauth_client_secret", "")).strip()
    if client_secret:
        form["client_secret"] = client_secret
    status, payload = _post_form(GDRIVE_TOKEN_URL, form)
    if status != 200 or "access_token" not in payload:
        err = payload.get("error_description") or payload.get("error") or f"HTTP {status}"
        raise ValueError(f"Google token exchange failed: {err}")
    access_token = str(payload["access_token"])
    email = _fetch_google_email(access_token)
    tokens = {
        "access_token": access_token,
        "refresh_token": str(payload.get("refresh_token") or ""),
        "expires_at": int(time.time()) + int(payload.get("expires_in", 3600)) - 60,
        "scope": str(payload.get("scope") or GDRIVE_SCOPES),
        "token_type": str(payload.get("token_type") or "Bearer"),
        "email": email,
    }
    with _lock:
        save_json(GDRIVE_TOKENS_PATH, tokens)
        _gdrive_oauth_state.clear()


def disconnect_gdrive_auth() -> None:
    tokens = load_gdrive_tokens() or {}
    revoke_token = str(tokens.get("refresh_token") or tokens.get("access_token") or "")
    with _lock:
        try:
            if GDRIVE_TOKENS_PATH.exists():
                GDRIVE_TOKENS_PATH.unlink()
        except OSError:
            pass
        _gdrive_oauth_state.clear()
    if revoke_token:
        try:
            body = urllib.parse.urlencode({"token": revoke_token}).encode("utf-8")
            req = urllib.request.Request(
                GDRIVE_REVOKE_URL,
                data=body,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": GDRIVE_USER_AGENT,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10):
                pass
        except Exception:
            pass


def get_gdrive_access_token(cfg: dict[str, Any], force_refresh: bool = False) -> tuple[str | None, str | None]:
    """Return (access_token, error). (None, None) means no Google account is connected."""
    tokens = load_gdrive_tokens()
    if not tokens:
        return None, None
    now = time.time()
    if not force_refresh and tokens.get("access_token") and now < float(tokens.get("expires_at") or 0):
        return str(tokens["access_token"]), None
    if not tokens.get("refresh_token"):
        return None, "Google Drive session expired. Reconnect your Google account in Settings."
    client_id = str(cfg.get("gdrive_oauth_client_id", "")).strip()
    client_secret = str(cfg.get("gdrive_oauth_client_secret", "")).strip()
    if not client_id:
        return None, "Missing Google OAuth Client ID in Settings."
    with _gdrive_refresh_lock:
        tokens = load_gdrive_tokens()
        if not tokens:
            return None, "Google account is not connected. Connect it in Settings."
        now = time.time()
        if not force_refresh and tokens.get("access_token") and now < float(tokens.get("expires_at") or 0):
            return str(tokens["access_token"]), None
        refresh_token = str(tokens.get("refresh_token") or "")
        if not refresh_token:
            return None, "Google Drive session expired. Reconnect your Google account in Settings."
        form = {
            "client_id": client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        if client_secret:
            form["client_secret"] = client_secret
        status, payload = _post_form(GDRIVE_TOKEN_URL, form)
        if status != 200 or "access_token" not in payload:
            err_code = str(payload.get("error") or "")
            err_desc = str(payload.get("error_description") or err_code or f"HTTP {status}")
            sys.stderr.write(f"[gdrive] OAuth token refresh failed (HTTP {status}): {err_desc}\n")
            if err_code == "invalid_grant":
                with _lock:
                    try:
                        if GDRIVE_TOKENS_PATH.exists():
                            GDRIVE_TOKENS_PATH.unlink()
                    except OSError:
                        pass
                return None, "Google account access expired or was revoked. Reconnect your Google account in Settings."
            return None, f"Google Drive token refresh failed: {err_desc}"
        new_tokens = {
            **tokens,
            "access_token": str(payload["access_token"]),
            "refresh_token": str(payload.get("refresh_token") or refresh_token),
            "expires_at": int(time.time()) + int(payload.get("expires_in", 3600)) - 60,
        }
        if payload.get("scope"):
            new_tokens["scope"] = str(payload["scope"])
        with _lock:
            save_json(GDRIVE_TOKENS_PATH, new_tokens)
        return str(new_tokens["access_token"]), None


def _gdrive_auth(
    cfg: dict[str, Any],
    force_refresh: bool = False,
) -> tuple[dict[str, str], dict[str, str], bool, str | None]:
    """Return (headers, query_params, used_oauth, error). Prefers OAuth, falls back to API key."""
    token, err = get_gdrive_access_token(cfg, force_refresh=force_refresh)
    if token:
        return {"Authorization": f"Bearer {token}"}, {}, True, None
    api_key = str(cfg.get("gdrive_api_key", "")).strip()
    if api_key:
        return {}, {"key": api_key}, False, None
    if err:
        return {}, {}, False, err
    return {}, {}, False, "Google Drive is not configured. Connect your Google account or enter an API key in Settings."


def _gdrive_request_json(
    cfg: dict[str, Any],
    method: str,
    path: str,
    params: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: int = 30,
    force_refresh: bool = False,
) -> tuple[Any, bool]:
    headers, key_params, used_oauth, err = _gdrive_auth(cfg, force_refresh=force_refresh)
    if err:
        raise GdriveError(err)
    query = {**(params or {}), **key_params}
    url = build_url("https", GDRIVE_API_HOST, path, urllib.parse.urlencode(query) if query else "")
    req_headers = {"User-Agent": GDRIVE_USER_AGENT, **headers}
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return (json.loads(raw) if raw.strip() else {}), used_oauth
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        if e.code == 401 and used_oauth and not force_refresh:
            return _gdrive_request_json(
                cfg,
                method,
                path,
                params=params,
                body=body,
                timeout=timeout,
                force_refresh=True,
            )
        raise GdriveError(f"Google Drive API error (HTTP {e.code}): {raw[:200]}", status=e.code, body=raw) from None


_gdrive_files_cache: tuple[float, str, list[dict[str, Any]]] | None = None
_gdrive_last_folder_count = 0
GDRIVE_TTL_SECONDS = 24 * 60 * 60
GDRIVE_MAX_DEPTH = 5
GDRIVE_MAX_FOLDERS = 500
GDRIVE_MAX_FILES = 10000
GDRIVE_FOLDER_MIME = "application/vnd.google-apps.folder"


def list_gdrive_folder(cfg: dict[str, Any], force: bool = False) -> tuple[list[dict[str, Any]], str | None]:
    global _gdrive_files_cache, _gdrive_last_folder_count
    folder_id = extract_gdrive_folder_id(cfg.get("gdrive_folder_id", ""))
    if not folder_id:
        return [], "Google Drive Folder ID is missing."
    if not gdrive_has_credentials(cfg):
        return [], "Google Drive is not configured. Connect your Google account or enter an API key in Settings."
    now = time.time()
    with _lock:
        if (
            not force
            and _gdrive_files_cache
            and _gdrive_files_cache[1] == folder_id
            and now - _gdrive_files_cache[0] < GDRIVE_TTL_SECONDS
        ):
            return _gdrive_files_cache[2], None
        if not force and not _gdrive_files_cache:
            disk = load_json(GDRIVE_CACHE_PATH, None)
            if (
                isinstance(disk, dict)
                and disk.get("folder_id") == folder_id
                and isinstance(disk.get("files"), list)
                and now - float(disk.get("ts") or 0) < GDRIVE_TTL_SECONDS
            ):
                _gdrive_files_cache = (float(disk.get("ts") or 0), folder_id, disk["files"])
                _gdrive_last_folder_count = int(disk.get("folder_count") or 0)
                return disk["files"], None
    files: list[dict[str, Any]] = []
    visited: set[str] = {folder_id}
    queue: list[tuple[str, int, str]] = [(folder_id, 0, "")]
    folders_scanned = 0
    try:
        while queue and folders_scanned < GDRIVE_MAX_FOLDERS and len(files) < GDRIVE_MAX_FILES:
            current_id, depth, parent_name = queue.pop(0)
            folders_scanned += 1
            page_token: str | None = None
            q_expr = f"'{current_id}' in parents and trashed = false"
            while len(files) < GDRIVE_MAX_FILES:
                params: dict[str, str] = {
                    "q": q_expr,
                    "fields": "nextPageToken,files(id,name,size,mimeType)",
                    "pageSize": "100",
                    "supportsAllDrives": "true",
                    "includeItemsFromAllDrives": "true",
                }
                if page_token:
                    params["pageToken"] = page_token
                data, _used_oauth = _gdrive_request_json(cfg, "GET", "/drive/v3/files", params=params, timeout=15)
                if not isinstance(data, dict):
                    data = {}
                for f in (data.get("files") or []):
                    if not isinstance(f, dict) or not f.get("id") or not f.get("name"):
                        continue
                    fid = str(f["id"])
                    fname = str(f["name"])
                    mime = str(f.get("mimeType") or "")
                    if mime == GDRIVE_FOLDER_MIME:
                        if depth < GDRIVE_MAX_DEPTH and fid not in visited and len(visited) < GDRIVE_MAX_FOLDERS:
                            visited.add(fid)
                            queue.append((fid, depth + 1, fname))
                        continue
                    files.append({
                        "file_id": fid,
                        "name": fname,
                        "parent_name": parent_name,
                        "size": int(f.get("size") or 0),
                        "mime_type": mime,
                    })
                    if len(files) >= GDRIVE_MAX_FILES:
                        break
                page_token = data.get("nextPageToken")
                if not page_token:
                    break
    except GdriveError as e:
        return [], str(e)
    except Exception as e:
        return [], f"Google Drive API error: {e}"
    with _lock:
        _gdrive_files_cache = (now, folder_id, files)
        _gdrive_last_folder_count = folders_scanned
        save_json(GDRIVE_CACHE_PATH, {
            "folder_id": folder_id,
            "ts": now,
            "folder_count": folders_scanned,
            "files": files,
        })
    return files, None


def match_track_to_gdrive(
    title: str,
    artist: str,
    files: list[dict[str, Any]],
    existing_names: set[str] | None = None,
) -> dict[str, Any] | None:
    nt = norm(clean_title(title))
    na = norm(artist)
    tt = token_set(nt)
    ta = token_set(na)
    if not tt:
        return None
    best_score = 0
    best_file: dict[str, Any] | None = None
    for f in files:
        stem = Path(f["name"]).stem
        parent_name = str(f.get("parent_name") or "")
        nf = norm(f"{parent_name} {stem}" if parent_name else stem)
        if not nf:
            continue
        score = 0
        if nt and nt in nf:
            score += 60
        else:
            tf = token_set(nf)
            if tf:
                overlap = len(tt & tf) / len(tt)
                if overlap >= 0.8:
                    score += int(50 * overlap)
        if na and na in nf:
            score += 40
        elif ta:
            tf = token_set(nf)
            if tf:
                overlap = len(ta & tf) / len(ta)
                if overlap >= 0.7:
                    score += int(30 * overlap)
        if score >= 80 and score > best_score:
            best_score = score
            best_file = f
    if not best_file:
        return None
    safe_name = Path(best_file["name"]).name.lower()
    return {
        "file_id": best_file["file_id"],
        "name": best_file["name"],
        "parent_name": best_file.get("parent_name", ""),
        "size": best_file.get("size", 0),
        "match_score": best_score,
        "imported": bool(existing_names and safe_name in existing_names),
    }


GDRIVE_TMP_FOLDER_NAME = "slopband3_imports"


def _unlink_quiet(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _gdrive_download_to_tmp(
    file_id: str,
    tmp: Path,
    cfg: dict[str, Any],
    force_refresh: bool = False,
) -> tuple[bool, bool, bool, str, bool]:
    """Stream a Drive file into tmp. Returns (ok, quota_error, auth_expired, error_message, used_oauth)."""
    used_oauth = False
    try:
        headers, key_params, used_oauth, err = _gdrive_auth(cfg, force_refresh=force_refresh)
        if err:
            return False, False, False, err, False
        params = {"alt": "media", "supportsAllDrives": "true", **key_params}
        url = build_url(
            "https",
            GDRIVE_API_HOST,
            f"/drive/v3/files/{urllib.parse.quote(file_id, safe='')}",
            urllib.parse.urlencode(params),
        )
        req = urllib.request.Request(url, headers={"User-Agent": GDRIVE_USER_AGENT, **headers})
        total_bytes = 0
        with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as out:
            sys.stderr.write(
                f"[gdrive] HTTP {resp.status} (oauth={used_oauth}) "
                f"content-length={resp.headers.get('Content-Length')} content-type={resp.headers.get('Content-Type')}\n"
            )
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
                total_bytes += len(chunk)
        return True, False, False, "", used_oauth
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        sys.stderr.write(f"[gdrive] HTTP error {e.code} for file_id={file_id} (oauth={used_oauth}): {raw[:400]}\n")
        lowered = raw.lower()
        quota = e.code == 403 and ("downloadquotaexceeded" in lowered or "download quota" in lowered)
        auth_expired = e.code == 401 and used_oauth
        return False, quota, auth_expired, f"Google Drive download error (HTTP {e.code}): {raw[:200]}", used_oauth
    except Exception as e:
        sys.stderr.write(f"[gdrive] Download exception for file_id={file_id}: {type(e).__name__}: {e}\n")
        return False, False, False, f"Google Drive download failed: {e}", used_oauth


def ensure_gdrive_tmp_folder(cfg: dict[str, Any]) -> str:
    query = (
        f"name = '{GDRIVE_TMP_FOLDER_NAME}' and mimeType = '{GDRIVE_FOLDER_MIME}' "
        "and trashed = false and 'root' in parents"
    )
    data, _ = _gdrive_request_json(
        cfg,
        "GET",
        "/drive/v3/files",
        params={"q": query, "fields": "files(id,name)", "pageSize": "10", "supportsAllDrives": "true"},
    )
    if isinstance(data, dict):
        for f in (data.get("files") or []):
            if isinstance(f, dict) and f.get("id"):
                return str(f["id"])
    created, _ = _gdrive_request_json(
        cfg,
        "POST",
        "/drive/v3/files",
        params={"fields": "id", "supportsAllDrives": "true"},
        body={"name": GDRIVE_TMP_FOLDER_NAME, "mimeType": GDRIVE_FOLDER_MIME, "parents": ["root"]},
    )
    folder_id = str(created.get("id") or "") if isinstance(created, dict) else ""
    if not folder_id:
        raise GdriveError("Could not create temporary Google Drive folder for the copy fallback.")
    sys.stderr.write(f"[gdrive] Created temporary folder {GDRIVE_TMP_FOLDER_NAME!r} id={folder_id}\n")
    return folder_id


def copy_gdrive_file_to_tmp(source_id: str, name: str, folder_id: str, cfg: dict[str, Any]) -> str:
    data, _ = _gdrive_request_json(
        cfg,
        "POST",
        f"/drive/v3/files/{urllib.parse.quote(source_id, safe='')}/copy",
        params={"supportsAllDrives": "true", "fields": "id,name"},
        body={"name": name, "parents": [folder_id]},
    )
    copy_id = str(data.get("id") or "") if isinstance(data, dict) else ""
    if not copy_id:
        raise GdriveError("Google Drive did not return an ID for the temporary copy.")
    return copy_id


def delete_gdrive_file(file_id: str, cfg: dict[str, Any]) -> bool:
    try:
        _gdrive_request_json(
            cfg,
            "DELETE",
            f"/drive/v3/files/{urllib.parse.quote(file_id, safe='')}",
            params={"supportsAllDrives": "true"},
        )
        sys.stderr.write(f"[gdrive] Deleted temporary copy id={file_id}\n")
        return True
    except Exception as e:
        sys.stderr.write(f"[gdrive] WARNING: failed to delete temporary copy id={file_id}: {e}\n")
        return False


def _gdrive_copy_fallback(file_id: str, safe_name: str, tmp: Path, cfg: dict[str, Any]) -> tuple[bool, str | None]:
    """Copy the source file into the user's own Drive, download the copy, then delete it."""
    tokens = load_gdrive_tokens()
    if not gdrive_tokens_connected(tokens):
        return False, (
            "Google Drive public download quota exceeded. Connect your Google account in Settings "
            "to download through your account and enable the copy fallback."
        )
    scopes = set(str((tokens or {}).get("scope") or "").split())
    if scopes and GDRIVE_FULL_SCOPE not in scopes:
        return False, (
            "Google Drive download quota exceeded, and the connected Google account lacks full Drive access "
            "for the copy fallback. Disconnect and reconnect the Google account in Settings."
        )
    copy_id = ""
    try:
        folder_id = ensure_gdrive_tmp_folder(cfg)
        sys.stderr.write(
            f"[gdrive] Direct download hit quota; copying file_id={file_id} into "
            f"{GDRIVE_TMP_FOLDER_NAME!r} (folder_id={folder_id}) for a fresh quota\n"
        )
        copy_id = copy_gdrive_file_to_tmp(file_id, safe_name, folder_id, cfg)
        sys.stderr.write(f"[gdrive] Created temporary copy id={copy_id} name={safe_name!r}\n")
        ok, _quota, auth_expired, msg, _ = _gdrive_download_to_tmp(copy_id, tmp, cfg)
        if not ok and auth_expired:
            ok, _quota, _auth2, msg, _ = _gdrive_download_to_tmp(copy_id, tmp, cfg, force_refresh=True)
        if not ok:
            return False, f"Google Drive copy fallback failed: {msg}"
        return True, None
    except GdriveError as e:
        sys.stderr.write(f"[gdrive] Copy fallback API error for file_id={file_id}: {e}\n")
        return False, f"Google Drive copy fallback failed: {e}"
    except Exception as e:
        sys.stderr.write(f"[gdrive] Copy fallback exception for file_id={file_id}: {type(e).__name__}: {e}\n")
        return False, f"Google Drive copy fallback failed: {e}"
    finally:
        if copy_id:
            delete_gdrive_file(copy_id, cfg)


def download_gdrive_file(file_id: str, filename: str, cfg: dict[str, Any]) -> tuple[bool, str]:
    target_dir = Path(str(cfg.get("content_import_dir", str(DEFAULT_CONTENT_IMPORT))).strip() or str(DEFAULT_CONTENT_IMPORT))
    safe_name = Path(filename).name
    if not safe_name or safe_name in (".", ".."):
        sys.stderr.write(f"[gdrive] Invalid filename for file_id={file_id!r}: {filename!r}\n")
        return False, "Invalid filename."
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        sys.stderr.write(f"[gdrive] Failed to create target_dir={str(target_dir)!r}: {e}\n")
        return False, f"Could not create target directory: {e}"
    dest = target_dir / safe_name
    tmp = target_dir / f".{safe_name}.part"

    token, token_err = get_gdrive_access_token(cfg)
    has_api_key = bool(str(cfg.get("gdrive_api_key", "")).strip())
    if not token and not has_api_key:
        return False, token_err or "Google Drive is not configured. Connect your Google account or enter an API key in Settings."

    sys.stderr.write(
        f"[gdrive] Starting download file_id={file_id} name={safe_name!r} -> {dest} (oauth={bool(token)})\n"
    )
    ok, quota, auth_expired, msg, _used_oauth = _gdrive_download_to_tmp(file_id, tmp, cfg)
    if not ok and auth_expired:
        sys.stderr.write(f"[gdrive] OAuth token rejected (401); refreshing and retrying file_id={file_id}\n")
        ok, quota, _auth2, msg, _used_oauth = _gdrive_download_to_tmp(file_id, tmp, cfg, force_refresh=True)

    if ok:
        try:
            tmp.replace(dest)
        except Exception as e:
            _unlink_quiet(tmp)
            sys.stderr.write(f"[gdrive] Failed to move download into place: {e}\n")
            return False, f"Could not save downloaded file: {e}"
        sys.stderr.write(f"[gdrive] Finished download name={safe_name!r} -> {dest}\n")
        return True, str(dest)

    if quota:
        sys.stderr.write(f"[gdrive] Quota exceeded for file_id={file_id}; trying copy fallback\n")
        copy_ok, copy_err = _gdrive_copy_fallback(file_id, safe_name, tmp, cfg)
        if copy_ok:
            try:
                tmp.replace(dest)
            except Exception as e:
                _unlink_quiet(tmp)
                sys.stderr.write(f"[gdrive] Failed to move copy download into place: {e}\n")
                return False, f"Could not save downloaded file: {e}"
            sys.stderr.write(f"[gdrive] Copy fallback succeeded name={safe_name!r} -> {dest}\n")
            return True, str(dest)
        _unlink_quiet(tmp)
        return False, copy_err or "Google Drive download quota exceeded."

    _unlink_quiet(tmp)
    if not token and "quota" in msg.lower():
        msg = f"{msg} Connect your Google account in Settings to bypass the public download quota."
    return False, msg


# ---------------------------------------------------------------------------
# RhythmVerse website download / archive import (rhythmverse.co results)
# ---------------------------------------------------------------------------

RHYTHMVERSE_BASE_URL = "https://rhythmverse.co"
RHYTHMVERSE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
RV_MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024
RV_MAX_EXTRACTED_BYTES = 4 * 1024 * 1024 * 1024
RV_FILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RV_RUNNER_BOOTSTRAP = (
    "import os, sys; "
    "d = os.path.dirname(os.path.abspath(sys.executable)); "
    "\nfor _ in range(4):\n"
    " sp = os.path.join(d, 'site-packages')\n"
    " if os.path.isdir(sp):\n"
    "  sys.path.insert(0, sp); break\n"
    " d = os.path.dirname(d)\n"
    "sys.path.insert(0, sys.argv[1]); "
    "from content_import.runner import main; "
    "sys.exit(main(sys.argv[2:]))"
)


class RvDownloadError(Exception):
    pass


def _rv_http_request(url: str, referer: str | None = None) -> urllib.request.Request:
    headers = {
        "User-Agent": RHYTHMVERSE_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if referer:
        headers["Referer"] = referer
    return urllib.request.Request(url, headers=headers)


def _rv_fetch_text(url: str, timeout: int = 30) -> str:
    try:
        with urllib.request.urlopen(_rv_http_request(url), timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise RvDownloadError("RhythmVerse has no download page for this file (404).")
        raise RvDownloadError(f"RhythmVerse returned HTTP {e.code}.")
    except urllib.error.URLError as e:
        raise RvDownloadError(f"Could not reach RhythmVerse: {e.reason}")
    except Exception as e:
        raise RvDownloadError(f"Could not reach RhythmVerse: {e}")
    return raw.decode("utf-8", errors="replace")


def _rv_extract_download_link(page_html: str) -> str | None:
    for m in re.finditer(r'href\s*=\s*["\']([^"\']+)["\']', page_html, re.IGNORECASE):
        link = html_lib.unescape(m.group(1)).strip().replace("\\/", "/")
        if "/download_file/" in link:
            return link
    for m in re.finditer(
        r'(?:window\.)?location(?:\.href)?\s*=\s*["\']([^"\']+)["\']',
        page_html,
        re.IGNORECASE,
    ):
        link = html_lib.unescape(m.group(1)).strip().replace("\\/", "/")
        if "/download_file/" in link:
            return link
    return None


def _rv_absolutize_link(link: str) -> str:
    link = str(link or "").strip().replace("\\/", "/")
    if link.startswith("/"):
        link = RHYTHMVERSE_BASE_URL + link
    parsed = urllib.parse.urlparse(link)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not (host == "rhythmverse.co" or host.endswith(".rhythmverse.co")):
        raise RvDownloadError("RhythmVerse returned an unexpected download link.")
    # Quote raw spaces/unsafe characters (the site's links contain literal spaces)
    # without double-encoding anything already escaped.
    path = urllib.parse.quote(urllib.parse.unquote(parsed.path), safe="/~-._!$&'()*+,;=:@")
    return urllib.parse.urlunparse(parsed._replace(path=path, scheme="https"))


def _sanitize_filename(name: str, fallback: str = "download.bin") -> str:
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base).strip().rstrip(". ")
    if not base or base in (".", ".."):
        base = fallback
    if len(base) > 180:
        stem = Path(base).stem[:150]
        suffix = Path(base).suffix[:20]
        base = stem + suffix
    return base


def _rv_filename_from_link(link_url: str, file_id: str) -> str:
    try:
        raw_name = urllib.parse.unquote(urllib.parse.urlparse(link_url).path.rsplit("/", 1)[-1])
    except Exception:
        raw_name = ""
    short_id = str(file_id or "file").split(".", 1)[0]
    return _sanitize_filename(raw_name, f"rv_{short_id}.bin")


def _rv_download_to_file(url: str, dest: Path, referer: str) -> tuple[int, str]:
    req = _rv_http_request(url, referer=referer)
    total = 0
    ctype = ""
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            ctype = str(resp.headers.get("Content-Type") or "")
            clen = str(resp.headers.get("Content-Length") or "")
            if clen.isdigit() and int(clen) > RV_MAX_DOWNLOAD_BYTES:
                raise RvDownloadError("The RhythmVerse download is too large.")
            with open(dest, "wb") as out:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > RV_MAX_DOWNLOAD_BYTES:
                        raise RvDownloadError("The RhythmVerse download is too large.")
                    out.write(chunk)
    except RvDownloadError:
        raise
    except urllib.error.HTTPError as e:
        raise RvDownloadError(f"RhythmVerse download returned HTTP {e.code}.")
    except urllib.error.URLError as e:
        raise RvDownloadError(f"Could not download from RhythmVerse: {e.reason}")
    except Exception as e:
        raise RvDownloadError(f"Could not download from RhythmVerse: {e}")
    if total <= 0:
        raise RvDownloadError("RhythmVerse returned an empty download.")
    if "text/html" in ctype.lower():
        try:
            snippet = dest.read_bytes()[:4096].decode("utf-8", "replace").lower()
        except OSError:
            snippet = ""
        if "<html" in snippet or "<!doctype html" in snippet:
            raise RvDownloadError("RhythmVerse returned a web page instead of a file (the download link may have expired).")
    return total, ctype


def _safe_rel_parts(name: str) -> list[str] | None:
    norm = str(name or "").replace("\\", "/")
    if not norm or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return None
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if any(p == ".." or "\x00" in p for p in parts):
        return None
    return parts


def _extract_zip_safe(archive: Path, dest: Path) -> None:
    try:
        zf = zipfile.ZipFile(archive)
    except (zipfile.BadZipFile, OSError) as e:
        raise RvDownloadError(f"Could not open zip archive: {e}")
    dest_root = dest.resolve()
    with zf:
        infos = zf.infolist()
        total = sum(int(i.file_size) for i in infos)
        if total > RV_MAX_EXTRACTED_BYTES:
            raise RvDownloadError("The archive is too large to extract.")
        for info in infos:
            parts = _safe_rel_parts(info.filename)
            if parts is None:
                raise RvDownloadError("The archive contains an unsafe path.")
            if not parts:
                continue
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                continue
            target = dest.joinpath(*parts)
            try:
                target.resolve().relative_to(dest_root)
            except ValueError:
                raise RvDownloadError("The archive contains an unsafe path.")
            if info.is_dir() or info.filename.endswith(("/", "\\")):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with zf.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out, length=64 * 1024)
            except RvDownloadError:
                raise
            except Exception as e:
                raise RvDownloadError(f"Could not extract archive entry {info.filename!r}: {e}")


def _rv_find_tar_exe() -> str | None:
    candidates: list[str] = []
    if os.name == "nt":
        windir = os.environ.get("SystemRoot") or r"C:\Windows"
        candidates.append(str(Path(windir) / "System32" / "tar.exe"))
    which = shutil.which("tar")
    if which:
        candidates.append(which)
    for cand in candidates:
        try:
            if cand and Path(cand).is_file():
                return cand
        except OSError:
            continue
    return None


def _extract_with_tar_safe(archive: Path, dest: Path) -> None:
    tar_exe = _rv_find_tar_exe()
    if not tar_exe:
        raise RvDownloadError("No RAR/7z extractor is available on this PC (Windows System32 tar.exe is required).")
    try:
        listing = subprocess.run(
            [tar_exe, "-tf", str(archive)],
            capture_output=True,
            timeout=120,
        )
    except Exception as e:
        raise RvDownloadError(f"Could not inspect archive: {e}")
    if listing.returncode != 0:
        msg = (listing.stderr or b"").decode("utf-8", "replace").strip()
        raise RvDownloadError(f"Could not inspect archive: {msg[:200] or 'unsupported archive'}")
    for raw_line in listing.stdout.decode("utf-8", "replace").splitlines():
        if not raw_line.strip():
            continue
        if _safe_rel_parts(raw_line) is None:
            raise RvDownloadError("The archive contains an unsafe path.")
    try:
        proc = subprocess.run(
            [tar_exe, "-xf", str(archive), "-C", str(dest)],
            capture_output=True,
            timeout=600,
        )
    except Exception as e:
        raise RvDownloadError(f"Could not extract archive: {e}")
    if proc.returncode != 0:
        msg = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise RvDownloadError(f"Could not extract archive: {msg[:200] or 'extraction failed'}")


def _is_package_header(head: bytes) -> bool:
    return head.startswith(b"CON ") or head.startswith(b"LIVE") or head.startswith(b"PIRS")


def _scan_extracted_tree(root: Path) -> tuple[list[Path], list[Path], list[Path], bool]:
    """Return (packages, clonehero_folders, sng_files, looks_like_console_files)."""
    packages: list[Path] = []
    ch_folders: list[Path] = []
    sng_files: list[Path] = []
    console_hint = False
    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        dirnames.sort(key=str.lower)
        names = sorted(filenames, key=str.lower)
        lower = {n.lower(): n for n in names}
        if "song.ini" in lower and (
            "notes.mid" in lower
            or "notes.midi" in lower
            or any(k.endswith(".chart") for k in lower)
        ):
            ch_folders.append(d)
            dirnames[:] = []
            continue
        for name in names:
            p = d / name
            lname = name.lower()
            if lname.endswith(".sng"):
                sng_files.append(p)
                continue
            if lname in ("instructions.txt", "songs.dta") or lname.endswith(
                (".mogg", ".milo_wii", ".milo_ps3", ".milo_xbox", ".edat", "_wii")
            ):
                console_hint = True
            try:
                with open(p, "rb") as f:
                    head = f.read(4)
            except OSError:
                continue
            if _is_package_header(head):
                packages.append(p)
    return packages, ch_folders, sng_files, console_hint


def _clonehero_source_stats(path: Path, kind: str) -> tuple[int, int]:
    try:
        if kind == "sng" or path.is_file():
            st = path.stat()
            return int(st.st_size), int(st.st_mtime)
        total = 0
        latest = 0
        for entry in path.iterdir():
            try:
                if entry.is_file():
                    st = entry.stat()
                    total += int(st.st_size)
                    latest = max(latest, int(st.st_mtime))
            except OSError:
                continue
        return total, latest
    except OSError:
        return 0, 0


def _rv_find_band3_user_data() -> Path | None:
    candidates: list[Path] = []
    env_ud = os.environ.get("SLOPBAND3_USER_DATA", "").strip()
    if env_ud:
        candidates.append(Path(env_ud))
    home = Path.home()
    candidates.append(home / "Documents" / "band3")
    for env_var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        od = os.environ.get(env_var, "").strip()
        if od:
            candidates.append(Path(od) / "Documents" / "band3")
    for cand in candidates:
        try:
            if any((cand / sub).is_dir() for sub in ("runtime", "imports", "logs")):
                return cand
        except OSError:
            continue
    return candidates[0] if candidates else None


def _rv_find_runner_python() -> tuple[Path | None, Path | None]:
    user_data = _rv_find_band3_user_data()
    if not user_data:
        return None, None
    runtime_dir = user_data / "runtime"
    if not runtime_dir.is_dir():
        return None, user_data
    try:
        candidates = sorted(runtime_dir.glob("python-*/python.exe"))
    except OSError:
        candidates = []
    for py in candidates:
        if (py.parent / "site-packages").is_dir():
            return py, user_data
    return (candidates[0] if candidates else None), user_data


def _rv_find_content_import_parent() -> Path | None:
    for cand in (APP_DIR.parent, APP_DIR):
        try:
            if (cand / "content_import" / "__init__.py").is_file():
                return cand
        except OSError:
            continue
    return None


def _install_file_atomic(src: Path, dest_dir: Path, name: str) -> Path:
    safe = _sanitize_filename(name, "package.stfs")
    dest = dest_dir / safe
    if dest.exists():
        try:
            if dest.stat().st_size == src.stat().st_size:
                return dest
        except OSError:
            pass
        p = Path(safe)
        dest = dest_dir / f"{p.stem}_{secrets.token_hex(3)}{p.suffix}"
    part = dest_dir / f".{dest.name}.part"
    try:
        shutil.copyfile(src, part)
        os.replace(part, dest)
    except Exception:
        _unlink_quiet(part)
        raise
    return dest


def _install_dir_atomic(src: Path, dest_dir: Path, name: str) -> Path:
    safe = _sanitize_filename(name, "song")
    dest = dest_dir / safe
    if dest.exists():
        dest = dest_dir / f"{safe} {secrets.token_hex(2)}"
    part = dest_dir / f".{dest.name}.part"
    try:
        shutil.copytree(src, part)
        os.replace(part, dest)
    except Exception:
        shutil.rmtree(part, ignore_errors=True)
        raise
    return dest


def _rv_convert_clonehero(
    sources: list[tuple[Path, str]],
    workdir: Path,
    target_dir: Path,
) -> tuple[bool, list[str], str]:
    """Convert Clone Hero sources with band3's embedded importer.

    Returns (handled, installed_names, error). handled=False means band3's
    embedded Python runtime or content_import scripts weren't found, so the
    caller falls back to placing the source in the songs folder for band3's
    own converter at next start.
    """
    py, _user_data = _rv_find_runner_python()
    scripts_parent = _rv_find_content_import_parent()
    if not py or not scripts_parent:
        sys.stderr.write("[rv] Clone Hero embedded runtime/scripts not found; will install source folder instead\n")
        return False, [], ""
    songs = []
    for path, kind in sources:
        size, mtime = _clonehero_source_stats(path, kind)
        songs.append({
            "source": str(path),
            "kind": kind,
            "size": size,
            "mtime": mtime,
        })
    songs_json = workdir / "clonehero_songs.json"
    songs_json.write_text(
        json.dumps({"schema_version": 1, "songs": songs}, ensure_ascii=False),
        encoding="utf-8",
    )
    out_dir = workdir / "clonehero_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(py), "-I", "-c", RV_RUNNER_BOOTSTRAP, str(scripts_parent),
        "clonehero", "--songs", str(songs_json), "--out", str(out_dir),
    ]
    sys.stderr.write(f"[rv] Converting {len(sources)} Clone Hero source(s) via {py}\n")
    try:
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "timeout": 600,
            "cwd": str(scripts_parent),
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired:
        return True, [], "Clone Hero conversion timed out."
    except Exception as e:
        return True, [], f"Could not run Clone Hero converter: {e}"
    stdout = (proc.stdout or b"").decode("utf-8", "replace")
    stderr = (proc.stderr or b"").decode("utf-8", "replace")
    events: list[dict[str, Any]] = []
    for line in (stdout + "\n" + stderr).splitlines():
        idx = line.find("@@IMPORT ")
        if idx < 0:
            continue
        try:
            ev = json.loads(line[idx + len("@@IMPORT "):].strip())
        except ValueError:
            continue
        if isinstance(ev, dict):
            events.append(ev)
    built = [ev for ev in events if ev.get("stage") == "song_done" and ev.get("package")]
    errors = [
        str(ev.get("error") or "conversion failed")
        for ev in events
        if ev.get("stage") in ("song_failed", "error") and ev.get("error")
    ]
    if not built:
        if errors:
            reason = errors[0]
        elif stderr.strip():
            reason = stderr.strip().splitlines()[-1]
        else:
            reason = f"importer exited with code {proc.returncode}"
        return True, [], f"Clone Hero conversion failed: {reason[:300]}"
    installed: list[str] = []
    out_root = out_dir.resolve()
    for ev in built:
        rel = str(ev.get("package", "")).replace("\\", "/")
        try:
            src = (out_dir / rel).resolve()
            src.relative_to(out_root)
        except (ValueError, OSError):
            continue
        if not src.is_file():
            continue
        try:
            dest = _install_file_atomic(src, target_dir, src.name)
        except Exception as e:
            return True, installed, f"Could not save converted package into songs folder: {e}"
        installed.append(dest.name)
    if not installed:
        return True, [], "Clone Hero conversion produced no installable package."
    return True, installed, ""


def _rv_kick_band3_live_scan(cfg: dict[str, Any], delay: float) -> None:
    def run() -> None:
        time.sleep(delay)
        try:
            # band3's /rv/updates runs LocalFiles(), which notices packages added
            # to the content folders and hands them to the game live.
            band3_request("GET", "/rv/updates", cfg, timeout=8)
        except Exception:
            pass

    threading.Thread(target=run, daemon=True).start()


def download_rv_file(file_id: str, cfg: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    fid = str(file_id or "").strip()
    if not RV_FILE_ID_RE.match(fid):
        return False, {"error": "Invalid RhythmVerse file ID."}
    target_dir = Path(
        str(cfg.get("content_import_dir", str(DEFAULT_CONTENT_IMPORT))).strip()
        or str(DEFAULT_CONTENT_IMPORT)
    )
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        sys.stderr.write(f"[rv] Failed to create target_dir={str(target_dir)!r}: {e}\n")
        return False, {"error": f"Could not create target directory: {e}"}
    workdir = Path(tempfile.mkdtemp(prefix="slopband3_rv_"))
    try:
        page_url = f"{RHYTHMVERSE_BASE_URL}/download/{urllib.parse.quote(fid, safe='')}"
        sys.stderr.write(f"[rv] Resolving RhythmVerse download page file_id={fid}\n")
        page_html = _rv_fetch_text(page_url)
        link = _rv_extract_download_link(page_html)
        if not link:
            raise RvDownloadError("RhythmVerse has no downloadable file for this entry.")
        link_url = _rv_absolutize_link(link)
        filename = _rv_filename_from_link(link_url, fid)
        raw_path = workdir / "download.bin"
        size, ctype = _rv_download_to_file(link_url, raw_path, referer=page_url)
        sys.stderr.write(
            f"[rv] Downloaded file_id={fid} name={filename!r} bytes={size} type={ctype!r}\n"
        )
        with open(raw_path, "rb") as f:
            head = f.read(8)

        packages: list[Path] = []
        ch_folders: list[Path] = []
        ch_sngs: list[Path] = []
        console_hint = False
        if _is_package_header(head):
            packages = [raw_path]
        elif (
            head.startswith(b"PK\x03\x04")
            or head.startswith(b"PK\x05\x06")
            or head.startswith(b"Rar!\x1a\x07")
            or head.startswith(b"7z\xbc\xaf\x27\x1c")
        ):
            extract_dir = workdir / "extract"
            extract_dir.mkdir(parents=True, exist_ok=True)
            if head.startswith(b"PK"):
                _extract_zip_safe(raw_path, extract_dir)
            else:
                _extract_with_tar_safe(raw_path, extract_dir)
            packages, ch_folders, ch_sngs, console_hint = _scan_extracted_tree(extract_dir)
        else:
            raise RvDownloadError(
                "The RhythmVerse download wasn't an Xbox 360 package or a supported archive."
            )

        installed: list[str] = []
        kind = ""
        if packages:
            for p in packages:
                dest_name = filename if p == raw_path else p.name
                try:
                    dest = _install_file_atomic(p, target_dir, dest_name)
                except Exception as e:
                    raise RvDownloadError(f"Could not save package into songs folder: {e}")
                installed.append(dest.name)
            kind = "package"
            msg = (
                f"Downloaded from RhythmVerse and installed {', '.join(installed)} into the songs folder. "
                "band3 will add it live within about a minute (or restart band3)."
            )
        elif ch_folders or ch_sngs:
            sources: list[tuple[Path, str]] = (
                [(p, "folder") for p in ch_folders] + [(p, "sng") for p in ch_sngs]
            )
            handled, installed, conv_err = _rv_convert_clonehero(sources, workdir, target_dir)
            if handled:
                if conv_err:
                    raise RvDownloadError(conv_err)
                kind = "clonehero"
                msg = (
                    f"Downloaded Clone Hero chart from RhythmVerse and converted it to {', '.join(installed)}. "
                    "band3 will add it live within about a minute (or restart band3)."
                )
            else:
                for p in ch_folders:
                    try:
                        dest = _install_dir_atomic(p, target_dir, p.name)
                    except Exception as e:
                        raise RvDownloadError(f"Could not save Clone Hero folder into songs folder: {e}")
                    installed.append(dest.name)
                for p in ch_sngs:
                    try:
                        dest = _install_file_atomic(p, target_dir, p.name)
                    except Exception as e:
                        raise RvDownloadError(f"Could not save Clone Hero file into songs folder: {e}")
                    installed.append(dest.name)
                kind = "clonehero-source"
                msg = (
                    f"Saved Clone Hero chart {', '.join(installed)} into the songs folder. "
                    "Restart band3 to convert and load it."
                )
        else:
            if console_hint:
                raise RvDownloadError(
                    "This RhythmVerse upload contains Wii/PS3 files, not an Xbox 360 package "
                    "or Clone Hero chart, so band3 can't use it."
                )
            raise RvDownloadError(
                "The RhythmVerse download didn't contain an Xbox 360 package or Clone Hero chart."
            )

        mark_cached_downloaded(fid)
        if kind in ("package", "clonehero"):
            _rv_kick_band3_live_scan(cfg, 62.0)
            _rv_kick_band3_live_scan(cfg, 122.0)
            _rv_kick_band3_live_scan(cfg, 185.0)
        sys.stderr.write(f"[rv] Installed file_id={fid} kind={kind} entries={installed}\n")
        return True, {
            "ok": True,
            "file_id": fid,
            "kind": kind,
            "installed": installed,
            "name": installed[0] if installed else "",
            "message": msg,
        }
    except RvDownloadError as e:
        sys.stderr.write(f"[rv] Download failed file_id={fid}: {e}\n")
        return False, {"error": str(e)}
    except Exception as e:
        sys.stderr.write(f"[rv] Unexpected error file_id={fid}: {type(e).__name__}: {e}\n")
        return False, {"error": f"RhythmVerse download failed: {e}"}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _rv_search_upload_names(text: str) -> dict[str, str]:
    """Fetch original upload filenames for a RhythmVerse search (band3 omits them)."""
    url = f"{RHYTHMVERSE_BASE_URL}/api/rb3xbox/songfiles/search/live"
    body = urllib.parse.urlencode({
        "records": 100,
        "page": 1,
        "data_type": "full",
        "text": text,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "User-Agent": RHYTHMVERSE_USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": f"{RHYTHMVERSE_BASE_URL}/songfiles/game/rb3xbox",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read(8 * 1024 * 1024)
        payload = json.loads(raw.decode("utf-8-sig", errors="replace"))
    except Exception as e:
        sys.stderr.write(f"[rv] Could not fetch upload names for search {text!r}: {e}\n")
        return {}
    out: dict[str, str] = {}
    data = payload.get("data") if isinstance(payload, dict) else None
    songs = data.get("songs") if isinstance(data, dict) else None
    if not isinstance(songs, list):
        return out
    for entry in songs:
        if not isinstance(entry, dict):
            continue
        file_info = entry.get("file")
        if not isinstance(file_info, dict):
            continue
        file_id = str(file_info.get("file_id") or "").strip()
        file_name = str(file_info.get("file_name") or file_info.get("filename") or "").strip()
        if file_id and file_name and file_name.lower() not in ("none", "null", "undefined"):
            out[file_id] = file_name
    return out


def _rv_platform_for(song: dict[str, Any], file_name: str) -> tuple[str, str, str, str]:
    """Return (platform, label, detail, group) for an RV search result."""
    name = str(file_name or "").strip()
    lname = name.lower()
    ext = Path(lname).suffix
    host = str(song.get("host") or "").lower()
    url_hay = f"{song.get('external_url') or ''} {song.get('download_url') or ''}".lower()
    count = int(song.get("size") or 0)
    if "xbox.com" in host or "xbox.com" in url_hay:
        return ("xbox360", "Xbox 360", "Official Xbox 360 store/Marketplace chart (no direct download)", "xbox")
    is_rv_hosted = "rhythmverse.co" in host or "rhythmverse.co" in url_hay
    is_rv_direct = not host and bool(song.get("download"))
    if not is_rv_hosted and not is_rv_direct:
        return ("", "", "", "")
    if lname:
        if "wii" in lname:
            return ("wii", "Wii", f"Wii files — unsupported by band3 ({name})", "other")
        if "ps3" in lname:
            return ("ps3", "PS3", f"PS3 files — unsupported by band3 ({name})", "other")
        if "chps" in lname or "clone hero" in lname or "clonehero" in lname or ext == ".sng":
            return ("clonehero", "Clone Hero", f"Clone Hero chart — converted automatically on download ({name})", "other")
        if "rb3con" in lname or ext not in (".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz"):
            return ("xbox360", "Xbox 360", f"Xbox 360 RB3 package ({name})", "xbox")
        return ("archive", "Archive", f"Archive — contents checked on download (Xbox 360 package or Clone Hero chart): {name}", "archive")
    if song.get("download"):
        return ("xbox360", "Xbox 360", "Xbox 360 RB3 package", "xbox")
    if count > 0:
        return ("archive", "Archive", "Archive — contents checked on download (Xbox 360 package or Clone Hero chart)", "archive")
    author_hay = f"{song.get('author') or ''} {song.get('author_id') or ''}".lower()
    if "harmonix" in author_hay:
        return ("xbox360", "Xbox 360", "Official Harmonix Xbox 360 chart (no direct download)", "xbox")
    return ("", "", "", "")


def _set_rv_platform_fields(song: dict[str, Any], platform: str, label: str, detail: str, group: str) -> bool:
    changed = False
    for key, value in (
        ("platform", platform),
        ("platform_label", label),
        ("platform_detail", detail),
        ("platform_group", group),
    ):
        if song.get(key) != value:
            song[key] = value
            changed = True
    return changed


def _rv_host_hay(song: dict[str, Any]) -> str:
    return f"{song.get('host') or ''} {song.get('external_url') or ''} {song.get('download_url') or ''}".lower()


def enrich_rv_songs_platforms(
    songs: list[dict[str, Any]],
    lookup_texts: list[str] | tuple[str, ...] = (),
    name_cache: dict[str, dict[str, str]] | None = None,
) -> bool:
    """Attach platform labels; resolve upload filenames only for generic archives."""
    if not songs:
        return False
    changed = False
    pending: list[dict[str, Any]] = []
    for song in songs:
        if not isinstance(song, dict):
            continue
        file_name = str(song.get("file_name") or "")
        platform, label, detail, group = _rv_platform_for(song, file_name)
        if not platform:
            continue
        if _set_rv_platform_fields(song, platform, label, detail, group):
            changed = True
        if platform == "archive" and not file_name and "rhythmverse.co" in _rv_host_hay(song):
            pending.append(song)
    if not pending:
        return changed

    texts: list[str] = []
    for text in [*(lookup_texts or ()), *(str(s.get("title") or "") for s in pending)]:
        t = str(text or "").strip()
        if t and t.lower() not in {x.lower() for x in texts}:
            texts.append(t)
    names: dict[str, str] = {}
    for text in texts:
        if all(str(s.get("file_id") or "") in names for s in pending):
            break
        key = text.lower()
        if name_cache is not None and key in name_cache:
            fetched = name_cache[key]
        else:
            fetched = _rv_search_upload_names(text)
            if name_cache is not None:
                name_cache[key] = fetched
        if fetched:
            names.update(fetched)
    for song in pending:
        file_name = names.get(str(song.get("file_id") or ""), "")
        if not file_name:
            continue
        if "rhythmverse.co" in _rv_host_hay(song) and song.get("file_name") != file_name:
            song["file_name"] = file_name
            changed = True
        platform, label, detail, group = _rv_platform_for(song, file_name)
        if platform and _set_rv_platform_fields(song, platform, label, detail, group):
            changed = True
    return changed


def enrich_rv_search_songs(
    songs: list[dict[str, Any]],
    text: str,
    extra_texts: list[str] | tuple[str, ...] = (),
    name_cache: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Attach upload filename + platform labels to RhythmVerse search results."""
    enrich_rv_songs_platforms(songs, [text, *extra_texts], name_cache=name_cache)
    return songs


def enrich_rv_cache_entry(
    entry: dict[str, Any],
    title: str,
    artist: str,
    name_cache: dict[str, dict[str, str]] | None = None,
) -> bool:
    """Attach platform labels to a cached track match entry."""
    matches = entry.get("matches")
    if not isinstance(matches, list):
        matches = [entry["best"]] if isinstance(entry.get("best"), dict) else []
        entry["matches"] = matches
    changed = enrich_rv_songs_platforms(matches, [title, artist], name_cache=name_cache)
    if matches:
        best = matches[0]
        if entry.get("best") != best:
            entry["best"] = best
            changed = True
    return changed


def match_track_to_rv(
    title: str,
    artist: str,
    cfg: dict[str, Any],
    force: bool = False,
) -> dict[str, Any]:
    key = _cache_key(title, artist)
    if not force:
        with _lock:
            cache = load_json(CACHE_PATH, {})
            entry = cache.get(key)
        if isinstance(entry, dict):
            if enrich_rv_cache_entry(entry, title, artist):
                with _lock:
                    cache = load_json(CACHE_PATH, {})
                    if isinstance(cache, dict):
                        cache[key] = entry
                        save_json(CACHE_PATH, cache)
            return {**entry, "cached": True}

    query_title = clean_title(title)
    songs: list[dict[str, Any]] = []
    source = "none"
    error = None

    if len(query_title) >= 3:
        songs, source, error = rv_search(query_title, cfg)

    scored: list[tuple[int, dict[str, Any]]] = []
    for s in songs:
        sc = score_candidate(title, artist, s)
        if sc >= 65:
            scored.append((sc, s))

    if not scored and len(artist.strip()) >= 3:
        a_songs, a_source, a_err = rv_search(artist.strip(), cfg)
        if source == "none":
            source = a_source
        if not error:
            error = a_err
        seen_ids = {s.get("file_id") for _, s in scored}
        for s in a_songs:
            if s.get("file_id") in seen_ids:
                continue
            sc = score_candidate(title, artist, s)
            if sc >= 65:
                scored.append((sc, s))

    scored.sort(
        key=lambda item: (
            item[0],
            1 if item[1].get("in_library") else 0,
            1 if item[1].get("download") else 0,
            int(item[1].get("downloads") or 0),
        ),
        reverse=True,
    )
    matches = [{**s, "match_score": sc} for sc, s in scored[:6]]
    enrich_rv_songs_platforms(matches, [query_title, artist.strip()])

    best = matches[0] if matches else None
    result = {
        "key": key,
        "found": best is not None,
        "best": best,
        "matches": matches,
        "source": source,
        "error": error,
        "checked_at": int(time.time()),
        "cached": False,
    }
    if not error or best is not None:
        with _lock:
            cache = load_json(CACHE_PATH, {})
            cache[key] = result
            save_json(CACHE_PATH, cache)
    return result


# ---------------------------------------------------------------------------
# HTTP Request Handler
# ---------------------------------------------------------------------------

class CompanionHandler(BaseHTTPRequestHandler):
    server_version = "slopband3-spotify-companion/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write(f"[{self.log_date_time_string()}] {fmt % args}\n")

    def _send_json(self, status: int, data: Any) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, status: int, html: str) -> None:
        raw = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.end_headers()

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        return json.loads(raw)

    def do_GET(self) -> None:
        cfg = get_config()
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        def q(name: str, default: str = "") -> str:
            vals = qs.get(name)
            return vals[0] if vals else default

        if path == "/" or path == "/index.html":
            if not INDEX_PATH.exists():
                self._send_html(404, "<h1>index.html not found</h1>")
                return
            self._send_html(200, INDEX_PATH.read_text(encoding="utf-8"))
            return

        if path.startswith("/icons/"):
            icon_name = path[len("/icons/"):]
            icon_path = ICONS_DIR / icon_name
            if icon_name not in TIER_ICON_FILES or not icon_path.is_file():
                self._send_json(404, {"error": "Icon not found"})
                return
            raw = icon_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.end_headers()
            self.wfile.write(raw)
            return

        if path == "/callback":
            err = q("error")
            if err:
                self._redirect(f"/?auth_error={urllib.parse.quote(err)}")
                return
            code = q("code")
            state = q("state")
            try:
                exchange_spotify_code(code, state, cfg)
                self._redirect("/?auth=ok")
            except Exception as exc:
                self._redirect(f"/?auth_error={urllib.parse.quote(str(exc))}")
            return

        if path == "/gdrive/callback":
            err = q("error")
            if err:
                desc = q("error_description") or err
                self._redirect(f"/?gdrive_error={urllib.parse.quote(desc)}")
                return
            code = q("code")
            state = q("state")
            try:
                exchange_gdrive_code(code, state, cfg)
                self._redirect("/?gdrive=ok")
            except Exception as exc:
                self._redirect(f"/?gdrive_error={urllib.parse.quote(str(exc))}")
            return

        if path == "/api/status":
            b_status, b_data = band3_request("GET", "/status", cfg, timeout=2)
            b_in_library = bool(b_data.get("in_library")) if isinstance(b_data, dict) else False
            sp_user = None
            sp_connected = False
            if get_spotify_access_token(cfg):
                s_code, s_data = spotify_get("/me", cfg)
                if s_code == 200 and isinstance(s_data, dict):
                    sp_connected = True
                    imgs = s_data.get("images") or []
                    sp_user = {
                        "name": s_data.get("display_name") or s_data.get("id") or "Spotify User",
                        "avatar": imgs[0]["url"] if imgs else "",
                    }
            with _lock:
                cache = load_json(CACHE_PATH, {})
            status_payload: dict[str, Any] = {
                "spotify_configured": bool(cfg["spotify_client_id"]),
                "spotify_client_id": cfg["spotify_client_id"],
                "spotify_connected": sp_connected,
                "spotify_user": sp_user,
                "redirect_uri": get_redirect_uri(cfg["port"]),
                "band3_url": cfg["band3_url"],
                "band3_online": b_status == 200,
                "band3_in_library": b_in_library,
                "content_import_dir": cfg.get("content_import_dir", ""),
                "cache_count": len(cache) if isinstance(cache, dict) else 0,
            }
            status_payload.update(gdrive_public_status(cfg))
            self._send_json(200, status_payload)
            return

        if path == "/api/auth/login":
            try:
                url = start_spotify_auth(cfg)
                self._send_json(200, {"url": url})
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
            return

        if path == "/api/gdrive/auth/start":
            try:
                url = start_gdrive_auth(cfg)
                self._send_json(200, {"url": url})
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
            return

        if path == "/api/spotify/playlists":
            items: list[dict[str, Any]] = []
            next_path: str | None = "/me/playlists?limit=50"
            while next_path and len(items) < 250:
                code, data = spotify_get(next_path, cfg)
                if code != 200:
                    self._send_json(code, data)
                    return
                for p in (data.get("items") or []):
                    if not p:
                        continue
                    imgs = p.get("images") or []
                    tracks_obj = p.get("items")
                    if not isinstance(tracks_obj, dict):
                        tracks_obj = p.get("tracks") or {}
                    items.append({
                        "id": p.get("id", ""),
                        "name": p.get("name", ""),
                        "owner": (p.get("owner") or {}).get("display_name", ""),
                        "total": int(tracks_obj.get("total") or 0),
                        "art": imgs[0]["url"] if imgs else "",
                    })
                next_path = data.get("next")
            self._send_json(200, {"items": items})
            return

        if path == "/api/spotify/playlist":
            pid = q("id")
            offset = int(q("offset", "0") or 0)
            limit = min(int(q("limit", "50") or 50), 100)
            if not pid:
                self._send_json(400, {"error": "Missing playlist id"})
                return
            code, data = spotify_get(f"/playlists/{urllib.parse.quote(pid)}/items?offset={offset}&limit={limit}", cfg)
            if code != 200:
                self._send_json(code, data)
                return
            tracks = []
            for item in (data.get("items") or []):
                st = simplify_track(spotify_playlist_entry_track(item))
                if st:
                    tracks.append(st)
            _remember_page_keys("playlist", pid, offset, limit, tracks)
            self._send_json(200, {
                "items": tracks,
                "total": int(data.get("total") or 0),
                "offset": offset,
                "limit": limit,
            })
            return

        if path == "/api/spotify/saved":
            offset = int(q("offset", "0") or 0)
            limit = min(int(q("limit", "50") or 50), 50)
            code, data = spotify_get(f"/me/tracks?offset={offset}&limit={limit}", cfg)
            if code != 200:
                self._send_json(code, data)
                return
            tracks = []
            for item in (data.get("items") or []):
                st = simplify_track((item or {}).get("track"))
                if st:
                    tracks.append(st)
            _remember_page_keys("saved", "", offset, limit, tracks)
            self._send_json(200, {
                "items": tracks,
                "total": int(data.get("total") or 0),
                "offset": offset,
                "limit": limit,
            })
            return

        if path == "/api/spotify/albums":
            offset = int(q("offset", "0") or 0)
            limit = min(int(q("limit", "50") or 50), 50)
            code, data = spotify_get(f"/me/albums?offset={offset}&limit={limit}", cfg)
            if code != 200:
                self._send_json(code, data)
                return
            albums = []
            for item in (data.get("items") or []):
                al = (item or {}).get("album") or {}
                if not al.get("id"):
                    continue
                imgs = al.get("images") or []
                artists = [a.get("name", "") for a in (al.get("artists") or []) if a.get("name")]
                albums.append({
                    "id": al.get("id"),
                    "name": al.get("name", ""),
                    "artist": ", ".join(artists),
                    "total": int(al.get("total_tracks") or 0),
                    "art": imgs[1]["url"] if len(imgs) >= 2 else (imgs[0]["url"] if imgs else ""),
                })
            self._send_json(200, {
                "items": albums,
                "total": int(data.get("total") or 0),
                "offset": offset,
                "limit": limit,
            })
            return

        if path == "/api/spotify/album":
            aid = q("id")
            if not aid:
                self._send_json(400, {"error": "Missing album id"})
                return
            code, al = spotify_get(f"/albums/{urllib.parse.quote(aid)}", cfg)
            if code != 200:
                self._send_json(code, al)
                return
            imgs = al.get("images") or []
            art = imgs[1]["url"] if len(imgs) >= 2 else (imgs[0]["url"] if imgs else "")
            tracks = []
            for t in ((al.get("tracks") or {}).get("items") or []):
                if not t or not t.get("name"):
                    continue
                artists = [a.get("name", "") for a in (t.get("artists") or []) if a.get("name")]
                tracks.append({
                    "id": t.get("id") or t.get("name"),
                    "title": t.get("name", ""),
                    "artist": artists[0] if artists else "",
                    "artists": artists,
                    "album": al.get("name", ""),
                    "duration_ms": int(t.get("duration_ms") or 0),
                    "art": art,
                    "url": (t.get("external_urls") or {}).get("spotify", ""),
                })
            self._send_json(200, {"items": tracks, "total": len(tracks), "offset": 0, "limit": len(tracks)})
            return

        if path == "/api/spotify/top":
            time_range = q("time_range", "medium_term")
            if time_range not in ("short_term", "medium_term", "long_term"):
                time_range = "medium_term"
            code, data = spotify_get(f"/me/top/tracks?time_range={time_range}&limit=50", cfg)
            if code != 200:
                self._send_json(code, data)
                return
            tracks = [st for t in (data.get("items") or []) if (st := simplify_track(t))]
            self._send_json(200, {"items": tracks, "total": len(tracks), "offset": 0, "limit": 50})
            return

        if path == "/api/spotify/recent":
            code, data = spotify_get("/me/player/recently-played?limit=50", cfg)
            if code != 200:
                self._send_json(code, data)
                return
            tracks = []
            seen = set()
            for item in (data.get("items") or []):
                st = simplify_track((item or {}).get("track"))
                if st and st["id"] not in seen:
                    seen.add(st["id"])
                    tracks.append(st)
            self._send_json(200, {"items": tracks, "total": len(tracks), "offset": 0, "limit": 50})
            return

        if path == "/api/rv/search":
            text = q("text")
            songs, source, err = rv_search(text, cfg)
            if songs:
                songs = enrich_rv_search_songs(songs, text.strip())
            self._send_json(200 if not err else 502, {"songs": songs, "source": source, "error": err})
            return

        if path == "/api/band3/downloads":
            status, payload = band3_request("GET", "/rv/downloads", cfg, timeout=5)
            if status == 200 and isinstance(payload, dict):
                for d in (payload.get("downloads") or []):
                    if isinstance(d, dict) and d.get("state") == "done" and not d.get("error"):
                        mark_cached_downloaded(str(d.get("file_id") or ""))
            self._send_json(status or 503, payload)
            return

        if path == "/api/band3/library":
            status, payload = band3_request("GET", "/list_songs", cfg, timeout=8)
            self._send_json(status or 503, payload)
            return

        self._send_json(404, {"error": f"Unknown endpoint: {path}"})

    def do_POST(self) -> None:
        cfg = get_config()
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json(400, {"error": f"Invalid JSON: {exc}"})
            return

        if path == "/api/config":
            updated = save_config(body)
            config_payload: dict[str, Any] = {
                "spotify_client_id": updated["spotify_client_id"],
                "band3_url": updated["band3_url"],
                "port": updated["port"],
                "redirect_uri": get_redirect_uri(updated["port"]),
                "content_import_dir": updated["content_import_dir"],
            }
            config_payload.update(gdrive_public_status(updated))
            self._send_json(200, config_payload)
            return

        if path == "/api/auth/logout":
            with _lock:
                if TOKENS_PATH.exists():
                    TOKENS_PATH.unlink()
            self._send_json(200, {"ok": True})
            return

        if path == "/api/gdrive/auth/disconnect":
            disconnect_gdrive_auth()
            self._send_json(200, {"ok": True})
            return

        if path == "/api/rv/match":
            title = str(body.get("title", "")).strip()
            artist = str(body.get("artist", "")).strip()
            force = bool(body.get("force", False))
            if not title:
                self._send_json(400, {"error": "Missing title"})
                return
            result = match_track_to_rv(title, artist, cfg, force=force)
            self._send_json(200, result)
            return

        if path == "/api/rv/cache/lookup":
            tracks = body.get("tracks") or []
            found_map: dict[str, Any] = {}
            enriched_entries: dict[str, Any] = {}
            name_cache: dict[str, dict[str, str]] = {}
            with _lock:
                cache = load_json(CACHE_PATH, {})
            if isinstance(cache, dict) and isinstance(tracks, list):
                for t in tracks:
                    if not isinstance(t, dict):
                        continue
                    tid = str(t.get("id", ""))
                    title = str(t.get("title", "")).strip()
                    artist = str(t.get("artist", "")).strip()
                    if not tid or not title:
                        continue
                    key = _cache_key(title, artist)
                    entry = cache.get(key)
                    if isinstance(entry, dict):
                        if enrich_rv_cache_entry(entry, title, artist, name_cache=name_cache):
                            enriched_entries[key] = entry
                        found_map[tid] = {**entry, "cached": True}
            if enriched_entries:
                with _lock:
                    latest = load_json(CACHE_PATH, {})
                    if isinstance(latest, dict):
                        latest.update(enriched_entries)
                        save_json(CACHE_PATH, latest)
            self._send_json(200, {"matches": found_map})
            return

        if path == "/api/rv/cache/pages":
            view = str(body.get("view", "")).strip()
            playlist_id = str(body.get("playlist_id", "")).strip()
            limit = max(1, min(int(body.get("limit", 50) or 50), 100))
            raw_pages = body.get("pages") or []
            pages = sorted({int(p) for p in raw_pages if str(p).isdigit() and int(p) >= 1})[:15]
            if view not in ("saved", "playlist") or (view == "playlist" and not playlist_id) or not pages:
                self._send_json(200, {"scanned": [], "checked": []})
                return
            with _lock:
                cache = load_json(CACHE_PATH, {})
            scanned: list[int] = []
            checked: list[int] = []
            if isinstance(cache, dict):
                for p in pages:
                    keys = _get_page_keys(view, playlist_id, p, limit, cfg)
                    if keys is None:
                        continue
                    checked.append(p)
                    if keys and all(k in cache for k in keys):
                        scanned.append(p)
            self._send_json(200, {"scanned": scanned, "checked": checked})
            return

        if path == "/api/rv/cache/clear":
            with _lock:
                if CACHE_PATH.exists():
                    CACHE_PATH.unlink()
            self._send_json(200, {"ok": True})
            return

        if path == "/api/band3/download":
            file_id = str(body.get("file_id", "")).strip()
            if not file_id:
                self._send_json(400, {"error": "Missing file_id"})
                return
            status, payload = band3_request("POST", "/rv/download", cfg, json_body={"file_id": file_id}, timeout=12)
            self._send_json(status or 503, payload)
            return

        if path == "/api/rv/download":
            file_id = str(body.get("file_id", "")).strip()
            if not file_id:
                self._send_json(400, {"error": "Missing file_id"})
                return
            ok, result = download_rv_file(file_id, cfg)
            if not ok:
                self._send_json(422, {"error": result.get("error", "RhythmVerse download failed.")})
                return
            self._send_json(200, result)
            return

        if path == "/api/band3/library/match":
            tracks = body.get("tracks") or []
            force = bool(body.get("force", False))
            songs, err = get_band3_songs(cfg, force=force)
            if err:
                self._send_json(503, {"matches": {}, "error": err})
                return
            matches: dict[str, Any] = {}
            if isinstance(tracks, list) and songs:
                for t in tracks:
                    if not isinstance(t, dict):
                        continue
                    tid = str(t.get("id", ""))
                    title = str(t.get("title", "")).strip()
                    artist = str(t.get("artist", "")).strip()
                    if not tid or not title:
                        continue
                    hit = match_track_to_library(title, artist, songs)
                    if hit:
                        matches[tid] = hit
            self._send_json(200, {"matches": matches, "library_count": len(songs)})
            return

        if path == "/api/band3/jump":
            shortname = str(body.get("shortname", "")).strip()
            if not shortname:
                self._send_json(400, {"error": "Missing shortname"})
                return
            encoded = urllib.parse.quote(shortname, safe="")
            status, payload = band3_request("GET", f"/jump?shortname={encoded}", cfg, timeout=5)
            if status == 200:
                self._send_json(200, {"ok": True, "shortname": shortname})
            elif status == 409:
                self._send_json(409, {"error": "Open the Music Library in band3 first."})
            elif status == 404:
                self._send_json(404, {"error": "Song not found in band3 library."})
            elif status == 0:
                self._send_json(503, {"error": "band3 is not reachable. Start band3.exe first."})
            else:
                err_msg = payload.get("error") if isinstance(payload, dict) else None
                self._send_json(status or 503, {"error": str(err_msg or f"band3 /jump failed (HTTP {status})")})
            return

        if path == "/api/gdrive/test":
            api_key = str(body.get("gdrive_api_key", "")).strip() or str(cfg.get("gdrive_api_key", "")).strip()
            folder_id = extract_gdrive_folder_id(body.get("gdrive_folder_id", "") or cfg.get("gdrive_folder_id", ""))
            if not folder_id:
                self._send_json(400, {"ok": False, "error": "Enter a Google Drive Folder ID."})
                return
            test_cfg = {**cfg, "gdrive_api_key": api_key, "gdrive_folder_id": folder_id}
            if not gdrive_has_credentials(test_cfg):
                self._send_json(400, {"ok": False, "error": "Connect your Google account or enter a Google Drive API key."})
                return
            files, err = list_gdrive_folder(test_cfg, force=True)
            if err:
                self._send_json(502, {"ok": False, "error": err})
                return
            self._send_json(200, {"ok": True, "file_count": len(files), "folder_count": _gdrive_last_folder_count})
            return

        if path == "/api/gdrive/search":
            api_key = str(body.get("gdrive_api_key", "")).strip() or str(cfg.get("gdrive_api_key", "")).strip()
            folder_id = extract_gdrive_folder_id(body.get("gdrive_folder_id", "") or cfg.get("gdrive_folder_id", ""))
            if not folder_id:
                self._send_json(400, {"ok": False, "error": "Enter a Google Drive Folder ID."})
                return
            search_cfg = {**cfg, "gdrive_api_key": api_key, "gdrive_folder_id": folder_id}
            if not gdrive_has_credentials(search_cfg):
                self._send_json(400, {"ok": False, "error": "Connect your Google account or enter a Google Drive API key."})
                return
            query = str(body.get("query", "")).strip().lower()
            force = bool(body.get("force", False))
            files, err = list_gdrive_folder(search_cfg, force=force)
            if err:
                self._send_json(502, {"ok": False, "error": err})
                return
            if query:
                matched = [
                    f for f in files
                    if query in f.get("name", "").lower() or query in f.get("parent_name", "").lower()
                ]
            else:
                matched = files
            self._send_json(200, {
                "ok": True,
                "files": matched[:50],
                "matched_count": len(matched),
                "file_count": len(files),
                "folder_count": _gdrive_last_folder_count,
            })
            return

        if path == "/api/gdrive/match":
            if not cfg.get("gdrive_enabled") or not cfg.get("gdrive_folder_id") or not gdrive_has_credentials(cfg):
                self._send_json(200, {"matches": {}, "disabled": True})
                return
            tracks = body.get("tracks") or []
            force = bool(body.get("force", False))
            files, err = list_gdrive_folder(cfg, force=force)
            if err:
                self._send_json(502, {"matches": {}, "error": err})
                return
            matches: dict[str, Any] = {}
            target_dir = Path(str(cfg.get("content_import_dir", str(DEFAULT_CONTENT_IMPORT))).strip() or str(DEFAULT_CONTENT_IMPORT))
            existing_names: set[str] = set()
            if target_dir.is_dir():
                try:
                    for entry in target_dir.iterdir():
                        if entry.is_file():
                            existing_names.add(entry.name.lower())
                except OSError:
                    pass
            if isinstance(tracks, list) and files:
                for t in tracks:
                    if not isinstance(t, dict):
                        continue
                    tid = str(t.get("id", ""))
                    title = str(t.get("title", "")).strip()
                    artist = str(t.get("artist", "")).strip()
                    if not tid or not title:
                        continue
                    hit = match_track_to_gdrive(title, artist, files, existing_names=existing_names)
                    if hit:
                        matches[tid] = hit
            self._send_json(200, {"matches": matches, "file_count": len(files)})
            return

        if path == "/api/gdrive/download":
            if not cfg.get("gdrive_enabled") or not cfg.get("gdrive_folder_id") or not gdrive_has_credentials(cfg):
                self._send_json(400, {"error": "Google Drive API importer is disabled or not configured in Settings."})
                return
            file_id = str(body.get("file_id", "")).strip()
            name = str(body.get("name", "")).strip()
            if not file_id or not name:
                self._send_json(400, {"error": "Missing file_id or name"})
                return
            ok, info = download_gdrive_file(file_id, name, cfg)
            if not ok:
                self._send_json(502, {"error": info})
                return
            self._send_json(200, {"ok": True, "path": info, "name": Path(info).name})
            return

        self._send_json(404, {"error": f"Unknown endpoint: {path}"})


def main() -> None:
    cfg = get_config()
    port = cfg["port"]
    host = "127.0.0.1"
    server = ThreadingHTTPServer((host, port), CompanionHandler)
    url = build_url("http", f"{host}:{port}")
    print("=" * 60)
    print("  slopband3 Spotify + RhythmVerse Companion")
    print(f"  Open:         {url}")
    print(f"  Redirect URI: {get_redirect_uri(port)}")
    print(f"  band3 API:    {cfg['band3_url']}")
    print("=" * 60)
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.server_close()


if __name__ == "__main__":
    main()
