"""Spotify adapter: OAuth 2.0 Authorization Code with PKCE (no client secret)
plus the subset of the Web API needed to read playlists.

All state lives under config.DATA_DIR. Tokens are never logged or included
in exception messages.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlencode

import httpx

from .. import config, db, health
from ..matching.models import TrackMeta
from .interfaces import PlaylistSummary, SpotifyItem

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API_BASE = "https://api.spotify.com/v1"

_PKCE_PATH_NAME = "spotify_pkce.json"

_MAX_RETRIES = 3
# Longest 429 Retry-After we will sleep through inline. Anything longer raises
# SpotifyRateLimited so callers can stop instead of sleeping for hours.
_MAX_INLINE_WAIT_S = 30


RATE_LIMIT_KEY = "spotify:rate_limited_until"


def _format_wait(seconds: float) -> str:
    """Humane duration: '45 s', '12 min', '15 h 30 min'."""
    seconds = max(0.0, float(seconds))
    if seconds < 90:
        return f"{round(seconds)} s"
    total_min = round(seconds / 60)
    if total_min < 60:
        return f"{total_min} min"
    hours, mins = divmod(total_min, 60)
    return f"{hours} h {mins} min" if mins else f"{hours} h"


def rate_limit_message(retry_after_s: float, retry_at: datetime) -> str:
    local = retry_at.astimezone().strftime("%-d %b %H:%M")
    return (
        f"Spotify is rate-limiting this app. Wait about {_format_wait(retry_after_s)} "
        f"(until {local} local time) before trying again. "
        "Requests made before then may extend the limit."
    )


class SpotifyRateLimited(RuntimeError):
    """Spotify returned 429 with a wait too long to sleep through (or retries
    were exhausted). ``retry_after_s`` is Spotify's Retry-After, if known and
    ``retry_at`` the matching timezone-aware UTC time."""

    def __init__(self, message: Optional[str] = None, retry_after_s: Optional[float] = None,
                 retry_at: Optional[datetime] = None) -> None:
        if retry_at is None and retry_after_s is not None:
            retry_at = datetime.now(timezone.utc) + timedelta(seconds=retry_after_s)
        if message is None:
            if retry_after_s is not None and retry_at is not None:
                message = rate_limit_message(retry_after_s, retry_at)
            else:
                message = "Spotify is rate-limiting this app. Please try again later."
        super().__init__(message)
        self.retry_after_s = retry_after_s
        self.retry_at = retry_at

    def to_payload(self) -> dict:
        return {"detail": str(self), "code": "spotify_rate_limited",
                "retry_after_s": self.retry_after_s,
                "retry_at": self.retry_at.isoformat() if self.retry_at else None}


def _stored_limit() -> Optional[datetime]:
    """The persisted ban end time, or None. Tolerant of any DB failure."""
    try:
        conn = db.connect()
        try:
            raw = db.kv_get(conn, RATE_LIMIT_KEY)
        finally:
            conn.close()
        if not raw:
            return None
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001 - persistence must never break a request
        return None


def _store_limit(until: Optional[datetime]) -> None:
    try:
        conn = db.connect()
        try:
            if until is None:
                db.kv_delete(conn, RATE_LIMIT_KEY)
            else:
                db.kv_set(conn, RATE_LIMIT_KEY, until.astimezone(timezone.utc).isoformat())
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        pass


def current_rate_limit() -> Optional[SpotifyRateLimited]:
    """A SpotifyRateLimited describing the remaining ban, or None if not limited.
    Clears the stored key once it has passed. Never touches the network."""
    until = _stored_limit()
    if until is None:
        return None
    remaining = (until - datetime.now(timezone.utc)).total_seconds()
    if remaining <= 0:
        _store_limit(None)
        return None
    return SpotifyRateLimited(retry_after_s=remaining, retry_at=until)


def _pkce_path() -> Path:
    """Path to the temporary file holding the in-flight PKCE verifier/state."""
    return config.DATA_DIR / _PKCE_PATH_NAME


def _write_json_secure(path: Path, data: dict) -> None:
    """Write JSON to path and restrict permissions to the owner only."""
    config.ensure_data_dir()
    path.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(path, 0o600)


def _gen_code_verifier() -> str:
    """43-128 char urlsafe string per RFC 7636."""
    # 96 random bytes -> 128 base64url chars after stripping padding, trimmed to spec max.
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(96)).decode("ascii").rstrip("=")
    return verifier[:128]


def _code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


class SpotifyAdapter:
    """Implements SpotifyPort using httpx and Authorization Code + PKCE."""

    def __init__(self) -> None:
        self._client = httpx.Client(timeout=30.0)
        #: optional ``on_wait(seconds)`` callback invoked before each short 429 sleep
        self.on_wait: Optional[Callable[[float], None]] = None

    # -- auth -----------------------------------------------------------

    def is_authenticated(self) -> bool:
        if not config.SPOTIFY_TOKEN_PATH.exists():
            return False
        try:
            data = json.loads(config.SPOTIFY_TOKEN_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return False
        return bool(data.get("refresh_token"))

    def auth_url(self) -> str:
        """Build the PKCE authorize URL and remember verifier/state locally."""
        if not config.SPOTIFY_CLIENT_ID:
            raise RuntimeError(
                "SPOTIFY_CLIENT_ID is not set. Create a Spotify app at "
                "https://developer.spotify.com/dashboard and set the "
                "SPOTIFY_CLIENT_ID environment variable before connecting."
            )
        verifier = _gen_code_verifier()
        challenge = _code_challenge(verifier)
        state = secrets.token_urlsafe(24)

        _write_json_secure(_pkce_path(), {"code_verifier": verifier, "state": state})

        params = {
            "client_id": config.SPOTIFY_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": config.SPOTIFY_REDIRECT_URI,
            "state": state,
            "scope": config.SPOTIFY_SCOPES,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        }
        return f"{AUTHORIZE_URL}?{urlencode(params)}"

    def handle_callback(self, code: str, state: str) -> None:
        pkce_path = _pkce_path()
        if not pkce_path.exists():
            raise RuntimeError("No Spotify login is in progress. Start the connect flow again.")
        try:
            pending = json.loads(pkce_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise RuntimeError("Could not read the pending Spotify login state.") from exc

        if not secrets.compare_digest(state, pending.get("state", "")):
            raise RuntimeError("Spotify login state mismatch; please retry connecting.")

        verifier = pending["code_verifier"]
        resp = self._client.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": config.SPOTIFY_REDIRECT_URI,
                "client_id": config.SPOTIFY_CLIENT_ID,
                "code_verifier": verifier,
            },
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"Spotify token exchange failed with status {resp.status_code}."
            )
        payload = resp.json()
        self._store_token(payload)

        try:
            pkce_path.unlink()
        except OSError:
            pass

    def disconnect(self) -> None:
        for path in (config.SPOTIFY_TOKEN_PATH, _pkce_path()):
            try:
                path.unlink()
            except OSError:
                pass

    # -- token storage / refresh -----------------------------------------

    def _store_token(self, payload: dict) -> None:
        now = time.time()
        existing_refresh = None
        if config.SPOTIFY_TOKEN_PATH.exists():
            try:
                existing_refresh = json.loads(
                    config.SPOTIFY_TOKEN_PATH.read_text(encoding="utf-8")
                ).get("refresh_token")
            except (json.JSONDecodeError, OSError):
                existing_refresh = None

        data = {
            "access_token": payload["access_token"],
            "refresh_token": payload.get("refresh_token") or existing_refresh,
            "expires_at": now + float(payload.get("expires_in", 3600)),
            "token_type": payload.get("token_type", "Bearer"),
        }
        if not data["refresh_token"]:
            raise RuntimeError("Spotify did not return a refresh token.")
        _write_json_secure(config.SPOTIFY_TOKEN_PATH, data)

    def _load_token(self) -> dict:
        if not config.SPOTIFY_TOKEN_PATH.exists():
            raise RuntimeError("Spotify is not connected. Please connect your account first.")
        try:
            return json.loads(config.SPOTIFY_TOKEN_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise RuntimeError("Spotify token storage is unreadable; please reconnect.") from exc

    def _refresh_token(self, data: dict) -> dict:
        resp = self._client.post(
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": data["refresh_token"],
                "client_id": config.SPOTIFY_CLIENT_ID,
            },
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"Spotify token refresh failed with status {resp.status_code}; please reconnect."
            )
        payload = resp.json()
        self._store_token(payload)
        return self._load_token()

    def _access_token(self) -> str:
        data = self._load_token()
        if data.get("expires_at", 0) <= time.time() + 60:
            data = self._refresh_token(data)
        return data["access_token"]

    # -- HTTP helper -------------------------------------------------------

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Make an authenticated request, refreshing on near-expiry or a 401,
        and retrying 429s honouring Retry-After, up to _MAX_RETRIES attempts."""
        # During a ban every further request can extend it: fail fast, offline.
        limited = current_rate_limit()  # also clears a stale (passed) key
        if limited is not None:
            raise limited
        did_refresh_on_401 = False
        attempt = 0
        while True:
            token = self._access_token()
            headers = kwargs.pop("headers", {}) or {}
            headers = {**headers, "Authorization": f"Bearer {token}"}
            try:
                resp = self._client.request(method, url, headers=headers, **kwargs)
            except httpx.HTTPError as exc:
                health.record_error("spotify", "error", type(exc).__name__)
                raise RuntimeError(f"Spotify request failed: {type(exc).__name__}") from exc

            if resp.status_code == 401 and not did_refresh_on_401:
                did_refresh_on_401 = True
                self._refresh_token(self._load_token())
                continue
            if resp.status_code == 401:
                health.record_error("spotify", "auth", "Spotify rejected the saved login (HTTP 401)")

            if resp.status_code == 429:
                attempt += 1
                retry_after = resp.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after is not None else 1.0
                except ValueError:
                    delay = 1.0
                if delay > _MAX_INLINE_WAIT_S:
                    err = SpotifyRateLimited(retry_after_s=delay)
                    _store_limit(err.retry_at)
                    health.record_error("spotify", "rate_limited", "Rate-limited by Spotify (HTTP 429)")
                    raise err
                if attempt >= _MAX_RETRIES:
                    health.record_error("spotify", "rate_limited", "Rate-limited by Spotify (HTTP 429)")
                    raise SpotifyRateLimited(retry_after_s=delay)
                if self.on_wait is not None:
                    try:
                        self.on_wait(delay)
                    except Exception:  # noqa: BLE001 - a progress hook must never break the request
                        pass
                time.sleep(delay)
                continue

            if resp.status_code >= 500:
                health.record_error("spotify", "error", f"HTTP {resp.status_code}")
            elif resp.status_code != 401:
                health.record_ok("spotify")  # 4xx on one resource still means the service answered
            return resp

    def _get(self, path_or_url: str, params: Optional[dict] = None) -> dict:
        url = path_or_url if path_or_url.startswith("http") else f"{API_BASE}{path_or_url}"
        resp = self._request("GET", url, params=params)
        if resp.status_code >= 400:
            raise RuntimeError(f"Spotify API error {resp.status_code} for {path_or_url.split('?')[0]}")
        return resp.json()

    # -- API ---------------------------------------------------------------

    def current_user(self) -> dict:
        data = self._get("/me")
        return {"id": data.get("id"), "display_name": data.get("display_name")}

    def my_playlists(self, max_attempts: int = 3) -> List[PlaylistSummary]:
        """All of the user's playlists, each listed once, in Spotify's order.

        A library can legitimately list the same playlist twice, so
        duplicates are dropped by id. /me/playlists is offset-paginated over
        a list ordered by recent activity, so a fetch can also come back
        short, or skip one entry while repeating another if the order shifts
        mid-fetch. Hence: a listing with fewer entries than Spotify's total
        is re-fetched (up to max_attempts), and a listing containing
        duplicates gets one confirming fetch whose playlists are merged in.
        """
        def fetch() -> tuple[List[dict], Optional[int]]:
            entries: List[dict] = []
            total: Optional[int] = None
            url: Optional[str] = f"{API_BASE}/me/playlists?limit=50"
            while url:
                page = self._get(url)
                if total is None:
                    total = page.get("total")
                entries.extend(i for i in page.get("items") or [] if i and i.get("id"))
                url = page.get("next")
            return entries, total

        merged: Dict[str, dict] = {}
        entries, total = fetch()
        for _ in range(max_attempts - 1):
            if total is None or len(entries) >= total:
                break
            entries, total = fetch()
        for item in entries:
            merged.setdefault(item["id"], item)
        if len(merged) < len(entries):
            for item in fetch()[0]:
                merged.setdefault(item["id"], item)
        return [self._to_playlist_summary(item) for item in merged.values()]

    def playlist(self, playlist_id: str) -> PlaylistSummary:
        data = self._get(
            f"/playlists/{playlist_id}",
            params={"fields": "id,name,description,snapshot_id,owner(display_name,id),items(total)"},
        )
        return self._to_playlist_summary(data)

    @staticmethod
    def _to_playlist_summary(data: dict) -> PlaylistSummary:
        owner = data.get("owner") or {}
        # Feb 2026 renamed the playlist's "tracks" object to "items".
        track_count = None
        for key in ("items", "tracks"):
            obj = data.get(key)
            if isinstance(obj, dict) and obj.get("total") is not None:
                track_count = obj["total"]
                break
        if track_count is None:
            track_count = data.get("tracks_total", 0) or 0
        return PlaylistSummary(
            id=data["id"],
            name=data.get("name", ""),
            description=data.get("description"),
            track_count=track_count,
            owner=owner.get("display_name") or owner.get("id"),
            snapshot_id=data.get("snapshot_id"),
            owner_id=owner.get("id"),
        )

    def playlist_items(self, playlist_id: str) -> List[SpotifyItem]:
        """All items in order, duplicates preserved, positions as in Spotify.

        Feb 2026 renamed each entry's "track" object to "item" (the old shape
        is still accepted for the /tracks fallback). Entries whose object is
        null (removed/unavailable) or that are podcast episodes are skipped
        without renumbering, so positions stay true to the Spotify playlist.
        Local tracks are kept with source_id=None. An entry in neither shape
        raises instead of being dropped, so an API change can never turn into
        a silently empty playlist.
        """
        base_url = f"{API_BASE}/playlists/{playlist_id}/items?limit=100"
        url: Optional[str] = base_url
        used_fallback = False
        pages: List[dict] = []
        while url:
            try:
                page = self._get(url)
            except RuntimeError as exc:
                if not used_fallback and "404" in str(exc) and "/items" in url:
                    # Old API path, pre Feb-2026 rename; fall back once.
                    used_fallback = True
                    url = url.replace("/items?", "/tracks?")
                    continue
                raise
            pages.append(page)
            url = page.get("next")

        result: List[SpotifyItem] = []
        position = 0
        for page in pages:
            for raw_item in page.get("items") or []:
                pos = position
                position += 1
                if "item" in raw_item:
                    track = raw_item["item"]
                elif "track" in raw_item:
                    track = raw_item["track"]
                else:
                    raise RuntimeError(
                        "Unrecognised Spotify playlist entry shape (no 'item' or 'track' field); "
                        "the Spotify API may have changed."
                    )
                if not isinstance(track, dict):
                    continue
                if track.get("type") and track["type"] != "track":
                    continue
                artists = tuple(a.get("name", "") for a in (track.get("artists") or []))
                album = track.get("album") or {}
                external_ids = track.get("external_ids") or {}
                is_local = bool(raw_item.get("is_local") or track.get("is_local"))
                meta = TrackMeta(
                    title=track.get("name", ""),
                    artists=artists,
                    album=album.get("name"),
                    duration_ms=track.get("duration_ms"),
                    isrc=external_ids.get("isrc"),
                    source_id=None if is_local else track.get("id"),
                )
                result.append(SpotifyItem(position=pos, track=meta))
        return result
