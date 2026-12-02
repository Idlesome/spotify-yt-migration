"""Connection status and auth routes."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

import json
import time

from .. import config, db, health
from ..adapters.spotify import current_rate_limit
from ..adapters.firefox_cookies import NOT_SIGNED_IN
from ..adapters.ytmusic import YTMusicAuthError, YTMusicBlocked, current_block

router = APIRouter()

_spotify = None
_ytmusic = None


def _get_spotify():
    global _spotify
    if _spotify is None:
        from ..adapters.spotify import SpotifyAdapter
        _spotify = SpotifyAdapter()
    return _spotify


def _get_ytmusic():
    from ..adapters.ytmusic import get_adapter
    return get_adapter()


class YTSetupBody(BaseModel):
    headers_raw: str


_USER_KEY = "spotify:status_user"


def _cache_user(user) -> None:
    try:
        conn = db.connect()
        try:
            if user:
                db.kv_set(conn, _USER_KEY, json.dumps(user))
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        pass


def _cached_user():
    try:
        conn = db.connect()
        try:
            raw = db.kv_get(conn, _USER_KEY)
        finally:
            conn.close()
        return json.loads(raw) if raw else None
    except Exception:  # noqa: BLE001
        return None


def _spotify_block(connected: bool, user, limited) -> dict:
    h = health.compute("spotify", connected, "rate_limited" if limited else None,
                       str(limited) if limited else None, "Spotify")
    return {"connected": connected, "user": user,
            "client_id_configured": bool(config.SPOTIFY_CLIENT_ID),
            "rate_limited_until": limited.retry_at.isoformat() if limited else None,
            "rate_limit_message": str(limited) if limited else None, **h}


def _yt_block(connected: bool, blocked) -> dict:
    h = health.compute("ytmusic", connected, "blocked" if blocked else None,
                       str(blocked) if blocked else None, "YouTube Music")
    source = getattr(_get_ytmusic(), "auth_source", lambda: None)() if connected else None
    return {"connected": connected, "auth_source": source,
            "blocked_until": blocked.retry_at.isoformat() if blocked else None,
            "block_message": str(blocked) if blocked else None, **h}


@router.get("/api/status")
def status() -> dict:
    spotify, yt = _get_spotify(), _get_ytmusic()
    connected = spotify.is_authenticated()
    user = None
    limited = current_rate_limit() if connected else None
    if connected:
        if limited is None:
            try:
                user = spotify.current_user()
                _cache_user(user)
            except Exception:  # noqa: BLE001
                user = _cached_user()
        else:
            user = _cached_user()  # never call Spotify while rate-limited
    blocked = current_block()  # DB only: never calls YT
    return {"spotify": _spotify_block(connected, user, limited),
            "ytmusic": _yt_block(yt.is_authenticated(), blocked)}


CHECK_INTERVAL_S = 60.0


def _probe_due(service: str) -> bool:
    """True (and stamps now) when the last probe was over CHECK_INTERVAL_S ago."""
    key = f"{service}:last_check_at"
    try:
        conn = db.connect()
        try:
            raw = db.kv_get(conn, key)
            if raw:
                try:
                    if time.time() - float(raw) < CHECK_INTERVAL_S:
                        return False
                except ValueError:
                    pass
            db.kv_set(conn, key, str(time.time()))
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        pass
    return True


@router.post("/api/ytmusic/check")
def ytmusic_check() -> dict:
    """One lightweight authenticated YT call; returns the ytmusic status block.
    No call while blocked or disconnected; at most once per 60 s."""
    yt = _get_ytmusic()
    if yt.is_authenticated() and current_block() is None and _probe_due("ytmusic"):
        try:
            yt.ping()
        except Exception:  # noqa: BLE001 - outcome is recorded by the session hook
            pass
    return _yt_block(yt.is_authenticated(), current_block())


@router.post("/api/spotify/check")
def spotify_check() -> dict:
    """One /me call; returns the spotify status block. Respects the persisted
    rate limit (no call) and runs at most once per 60 s."""
    sp = _get_spotify()
    connected = sp.is_authenticated()
    user = _cached_user()
    if connected and current_rate_limit() is None and _probe_due("spotify"):
        try:
            user = sp.current_user()
            _cache_user(user)
        except Exception:  # noqa: BLE001
            pass
    return _spotify_block(connected, user, current_rate_limit() if connected else None)


@router.get("/api/auth/spotify/login")
def spotify_login() -> dict:
    return {"auth_url": _get_spotify().auth_url()}


@router.get("/api/auth/spotify/callback")
def spotify_callback(code: str = "", state: str = "") -> HTMLResponse:
    try:
        _get_spotify().handle_callback(code, state)
    except Exception:  # noqa: BLE001
        return HTMLResponse("<html><body>Connection failed. Close this tab and try again.</body></html>",
                            status_code=400)
    return HTMLResponse("<html><body>Connected &mdash; you can close this tab.</body></html>")


@router.post("/api/auth/spotify/disconnect")
def spotify_disconnect() -> dict:
    _get_spotify().disconnect()
    return {"ok": True}


@router.post("/api/auth/ytmusic/setup")
def ytmusic_setup(body: YTSetupBody) -> dict:
    try:
        _get_ytmusic().setup_with_headers(body.headers_raw)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True}


@router.post("/api/auth/ytmusic/firefox")
def ytmusic_firefox() -> dict:
    """Log in with the signed-in YouTube session of the local Firefox profile."""
    from ..adapters.firefox_cookies import FirefoxCookieError
    try:
        _get_ytmusic().setup_from_firefox()
    except FirefoxCookieError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except YTMusicAuthError:
        raise HTTPException(status_code=400, detail=NOT_SIGNED_IN)
    except Exception as exc:  # noqa: BLE001 - messages here never carry cookies
        raise HTTPException(status_code=400, detail=str(exc) if isinstance(exc, (ValueError, YTMusicBlocked))
                            else "Could not log in from Firefox.")
    return {"ok": True}


@router.post("/api/auth/ytmusic/disconnect")
def ytmusic_disconnect() -> dict:
    _get_ytmusic().disconnect()
    return {"ok": True}
