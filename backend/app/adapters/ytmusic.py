"""YouTube Music adapter wrapping ytmusicapi with browser-copied auth headers.

Mapping from ytmusicapi's raw dict shapes to our TrackMeta/PlaylistSummary
dataclasses is factored into module-level functions so it can be tested
without any network access or a real ytmusicapi client.
"""
from __future__ import annotations

import functools
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import time as _real_time  # tests patch `time` in this module
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicServerError
from ytmusicapi.setup import setup as ytmusicapi_setup

from .. import config, db, health
from ..matching.models import TrackMeta
from . import firefox_cookies
from .interfaces import AlbumRef, PlaylistSummary, YTItem
from .spotify import _format_wait

log = logging.getLogger(__name__)

_SUCCESS = "STATUS_SUCCEEDED"
_ADD_CHUNK_SIZE = 50
_REMOVE_CHUNK_SIZE = 100

BLOCK_KEY = "ytmusic:blocked_until"
SOURCE_KEY = "ytmusic:auth_source"            # "firefox" | "headers"
FIREFOX_SYNCED_KEY = "ytmusic:firefox_synced_at"  # epoch seconds
# Re-read Firefox cookies when the last sync is older than this.
_FIREFOX_REFRESH_S = 5 * 60
# Minimum gap between refreshes forced by an auth rejection.
_FORCED_REFRESH_GAP_S = 60
# Google sends no Retry-After with its "unusual traffic" page, so assume this.
_BLOCK_COOLDOWN_S = 30 * 60
# Minimum seconds between YT *mutating* calls (tests set this to 0).
_WRITE_PACE_S = 1.0


_SENSITIVE = re.compile(r"cookie|authorization|sapisid|x-goog|bearer|token|set-cookie", re.I)


def _sanitize_reason(text: str, limit: int = 300) -> str:
    """Make an upstream error message safe to store/show: drop any line that
    could carry credentials or headers, collapse whitespace, truncate."""
    lines = [ln for ln in str(text).splitlines() if not _SENSITIVE.search(ln)]
    out = " ".join(" ".join(lines).split())
    if not out:
        out = "(message withheld)"
    return out if len(out) <= limit else out[: limit - 1] + "\u2026"


def _parse_duration_ms(value: Any) -> Optional[int]:
    """Parse "m:ss" / "h:mm:ss" (as on video search results) to milliseconds."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        nums = [int(p) for p in value.strip().split(":")]
    except ValueError:
        return None
    if not 1 < len(nums) <= 3 or any(n < 0 for n in nums):
        return None
    seconds = 0
    for n in nums:
        seconds = seconds * 60 + n
    return seconds * 1000


def _map_yt_track(track: Dict[str, Any]) -> Optional[TrackMeta]:
    """Map a single ytmusicapi track dict (as returned within get_playlist's
    ``tracks`` list or from ``search``) to TrackMeta. Returns None when the
    track has no videoId (unavailable)."""
    video_id = track.get("videoId")
    if not video_id:
        return None
    artists = tuple(a.get("name", "") for a in (track.get("artists") or []))
    album = track.get("album") or {}
    duration_seconds = track.get("duration_seconds")
    duration_ms = int(duration_seconds * 1000) if duration_seconds is not None else None
    if duration_ms is None:
        duration_ms = _parse_duration_ms(track.get("duration"))
    return TrackMeta(
        title=track.get("title", ""),
        artists=artists,
        album=album.get("name"),
        duration_ms=duration_ms,
        isrc=None,
        source_id=video_id,
    )


def _map_yt_playlist_item(position: int, track: Dict[str, Any]) -> Optional[YTItem]:
    """Map a single playlist track dict to a YTItem, or None if it has no
    videoId (unavailable track)."""
    meta = _map_yt_track(track)
    if meta is None:
        return None
    return YTItem(
        position=position,
        video_id=meta.source_id,  # type: ignore[arg-type]
        set_video_id=track.get("setVideoId"),
        track=meta,
    )


def _map_library_playlist(raw: Dict[str, Any]) -> PlaylistSummary:
    """Map a get_library_playlists() entry to PlaylistSummary."""
    count_raw = raw.get("count")
    try:
        track_count = int(count_raw) if count_raw is not None else 0
    except (TypeError, ValueError):
        track_count = 0
    return PlaylistSummary(
        id=raw.get("playlistId", ""),
        name=raw.get("title", ""),
        description=raw.get("description"),
        track_count=track_count,
        owner=None,
        snapshot_id=None,
    )


# -- block / auth-failure detection --------------------------------------------

_BLOCK_MARKERS = ("sorry...", "unusual traffic")


def block_message(retry_after_s: float, retry_at: datetime) -> str:
    local = retry_at.astimezone().strftime("%H:%M")
    return (
        "YouTube Music is temporarily blocking requests from this computer (Google's "
        "'unusual traffic' check), usually after many changes in a short time. "
        f"Wait about {_format_wait(retry_after_s)} (until {local} local time) and try again. "
        "Opening music.youtube.com in your browser and completing any check it shows "
        "can lift it sooner."
    )


class YTMusicBlocked(RuntimeError):
    """YouTube Music is refusing automated traffic (Google's "Sorry..." page,
    HTTP 403/429). ``retry_at`` is a timezone-aware UTC estimate: Google sends
    no Retry-After, so it is a fixed cooldown."""

    def __init__(self, message: Optional[str] = None, retry_after_s: Optional[float] = None,
                 retry_at: Optional[datetime] = None) -> None:
        if retry_at is None:
            if retry_after_s is None:
                retry_after_s = float(_BLOCK_COOLDOWN_S)
            retry_at = datetime.now(timezone.utc) + timedelta(seconds=retry_after_s)
        elif retry_after_s is None:
            retry_after_s = max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        if message is None:
            message = block_message(retry_after_s, retry_at)
        super().__init__(message)
        self.retry_after_s = retry_after_s
        self.retry_at = retry_at

    def to_payload(self) -> dict:
        return {"detail": str(self), "code": "ytmusic_blocked",
                "retry_after_s": self.retry_after_s,
                "retry_at": self.retry_at.isoformat() if self.retry_at else None}


class YTMusicAuthError(RuntimeError):
    """YouTube Music rejected the saved login (401). Not a block."""


_AUTH_MESSAGE = ("YouTube Music rejected the saved login (it has probably expired). "
                 "Reconnect YouTube Music on the Connections page, then try again.")


def _stored_block() -> Optional[datetime]:
    """The persisted block end time, or None. Tolerant of any DB failure."""
    try:
        conn = db.connect()
        try:
            raw = db.kv_get(conn, BLOCK_KEY)
        finally:
            conn.close()
        if not raw:
            return None
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001 - persistence must never break a request
        return None


def _store_block(until: Optional[datetime]) -> None:
    try:
        conn = db.connect()
        try:
            if until is None:
                db.kv_delete(conn, BLOCK_KEY)
            else:
                db.kv_set(conn, BLOCK_KEY, until.astimezone(timezone.utc).isoformat())
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        pass


def current_block() -> Optional[YTMusicBlocked]:
    """A YTMusicBlocked describing the remaining block, or None. Clears the
    stored key once it has passed. Never touches the network."""
    until = _stored_block()
    if until is None:
        return None
    remaining = (until - datetime.now(timezone.utc)).total_seconds()
    if remaining <= 0:
        _store_block(None)
        return None
    return YTMusicBlocked(retry_after_s=remaining, retry_at=until)


def clear_block() -> None:
    _store_block(None)


def _mark_blocked(where: str) -> YTMusicBlocked:
    """Persist a fresh cooldown (never shortening a longer existing one) and
    return the exception to raise. Logs one line without headers/cookies."""
    existing = current_block()
    if existing is not None:
        return existing
    exc = YTMusicBlocked(retry_after_s=float(_BLOCK_COOLDOWN_S))
    _store_block(exc.retry_at)
    log.warning("YouTube Music blocked a request (%s); pausing until %s", where,
                exc.retry_at.isoformat())
    return exc


def _looks_blocked_response(status: int, content_type: str, text: str) -> bool:
    is_html = "html" in (content_type or "").lower()
    if status in (403, 429) and is_html:
        return True
    head = (text or "")[:4000].lower()
    return is_html and any(m in head for m in _BLOCK_MARKERS)


def _is_auth_failure(status: int, text: str) -> bool:
    if status == 401:
        return True
    head = (text or "")[:2000]
    return status in (400, 403) and "UNAUTHENTICATED" in head


def _translate(exc: BaseException, fallback: str) -> RuntimeError:
    """Map an exception from a ytmusicapi call to what callers should raise:
    the block/auth error itself, a block inferred from the failure shape, or
    ``RuntimeError(fallback + type name)``. Never includes headers/cookies."""
    if isinstance(exc, (YTMusicBlocked, YTMusicAuthError)):
        return exc
    if isinstance(exc, (json.JSONDecodeError, requests.exceptions.JSONDecodeError)):
        # ytmusicapi json-parses every body: undecodable means an HTML page.
        return _mark_blocked("undecodable response")
    if isinstance(exc, YTMusicServerError) and re.search(r"\b(403|429)\b", str(exc)):
        return _mark_blocked("HTTP " + ("403" if "403" in str(exc) else "429"))
    if isinstance(exc, YTMusicServerError) and re.search(r"\b401\b", str(exc)):
        return YTMusicAuthError(_AUTH_MESSAGE)
    return RuntimeError(f"{fallback}: {type(exc).__name__}")


_pace_lock = threading.Lock()
_last_write = [0.0]


def _pace_write() -> None:
    """Block until at least ``_WRITE_PACE_S`` has passed since the previous
    mutating call (monotonic clock, shared by all adapters)."""
    pace = _WRITE_PACE_S
    with _pace_lock:
        if pace > 0:
            wait = _last_write[0] + pace - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        _last_write[0] = time.monotonic()


def _chunk(items: List[str], size: int) -> List[List[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


YT_TIMEOUT = (10, 60)  # (connect, read) seconds


class _TimeoutSession(requests.Session):
    """requests.Session that applies a default timeout; requests has none,
    so a stalled socket would otherwise hang a job forever.

    ``record_health=False`` (the unauthenticated public client) never touches
    the account's health record: block detection still applies (IP-level), but
    a 200 proves nothing about the login and its errors say nothing about it.
    The transport never records ok even when authenticated: HTTP 200 is also
    what YouTube answers a signed-out session, so ok is recorded explicitly
    by the adapter after calls that prove the login."""

    def __init__(self, *args: Any, record_health: bool = True, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._record_health = record_health

    def request(self, *args: Any, **kwargs: Any):  # type: ignore[override]
        # During a block every further request can prolong it: fail offline.
        limited = current_block()
        if limited is not None:
            raise limited
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = YT_TIMEOUT
        try:
            resp = super().request(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - timeouts, DNS, TLS...
            if self._record_health:
                health.record_error("ytmusic", "error", f"{type(exc).__name__}")
            raise
        # Inspect before ytmusicapi json-parses (and chokes on) an HTML page.
        try:
            status = resp.status_code
            ctype = resp.headers.get("Content-Type", "")
            text = resp.text if (status >= 400 or "html" in ctype.lower()) else ""
        except Exception:  # noqa: BLE001
            return resp
        if _looks_blocked_response(status, ctype, text):
            exc = _mark_blocked(f"HTTP {status}")
            health.record_error("ytmusic", "blocked", f"Blocked by YouTube Music (HTTP {status})")
            raise exc
        if _is_auth_failure(status, text):
            if self._record_health:
                health.record_error("ytmusic", "auth", "Saved login rejected (HTTP %d)" % status)
            raise YTMusicAuthError(_AUTH_MESSAGE)
        if status >= 400 and self._record_health:
            health.record_error("ytmusic", "error", f"HTTP {status}")
        return resp


_adapter_lock = threading.RLock()
_shared_adapter: Optional["YTMusicAdapter"] = None


def get_adapter() -> "YTMusicAdapter":
    """Process-wide shared adapter so a reconnect/disconnect is seen by all routers."""
    global _shared_adapter
    with _adapter_lock:
        if _shared_adapter is None:
            _shared_adapter = YTMusicAdapter()
        return _shared_adapter


class YTMusicAdapter:
    """Implements YTMusicPort using ytmusicapi with locally stored browser auth."""

    def __init__(self) -> None:
        self._client: Optional[YTMusic] = None
        self._auth_stamp: Optional[tuple] = None  # (mtime_ns, size) the client was built from
        self._public_client: Optional[YTMusic] = None
        self._public_lock = threading.Lock()
        self._clock = _real_time.time  # injectable for tests
        self._last_firefox_attempt = 0.0  # in-memory: throttles re-reads, even failed ones
        self._last_forced = float("-inf")

    # -- auth -------------------------------------------------------------

    def is_authenticated(self) -> bool:
        return config.YTMUSIC_AUTH_PATH.exists()

    def setup_with_headers(self, headers_raw: str) -> None:
        """Persist browser auth from raw request headers (ytmusicapi format).
        Never log or return the header content. The headers must be copied
        from an authenticated POST request to music.youtube.com (see
        https://ytmusicapi.readthedocs.io/en/stable/setup/browser.html)."""
        config.ensure_data_dir()
        try:
            ytmusicapi_setup(filepath=str(config.YTMUSIC_AUTH_PATH), headers_raw=headers_raw)
        except Exception as exc:
            raise ValueError(
                "Could not set up YouTube Music authentication from the provided "
                "headers. Copy the full request headers from an authenticated POST "
                "request to music.youtube.com in your browser's network inspector "
                "(see ytmusicapi browser auth setup docs) and try again."
            ) from exc
        os.chmod(config.YTMUSIC_AUTH_PATH, 0o600)
        self._client = None  # force reconstruction with new auth
        self._auth_stamp = None
        self._set_source("headers")

    # -- Firefox login ---------------------------------------------------

    @staticmethod
    def _kv_get(key: str) -> Optional[str]:
        try:
            conn = db.connect()
            try:
                return db.kv_get(conn, key)
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _kv_set(key: str, value: Optional[str]) -> None:
        try:
            conn = db.connect()
            try:
                if value is None:
                    db.kv_delete(conn, key)
                else:
                    db.kv_set(conn, key, value)
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            log.warning("could not persist %s", key)

    def auth_source(self) -> Optional[str]:
        return self._kv_get(SOURCE_KEY)

    def _set_source(self, source: Optional[str]) -> None:
        self._kv_set(SOURCE_KEY, source)
        if source != "firefox":
            self._kv_set(FIREFOX_SYNCED_KEY, None)

    def _mark_synced(self) -> None:
        now = self._clock()
        self._last_firefox_attempt = now
        self._kv_set(FIREFOX_SYNCED_KEY, str(now))

    @staticmethod
    def _write_auth_file(path, cookie_header: str) -> None:
        # ytmusicapi only treats the file as browser auth when an
        # "authorization: SAPISIDHASH ..." header is present; it recomputes
        # the real hash from the cookie on every request, so a placeholder is
        # enough. Origin comes from ytmusicapi's own default headers.
        headers_raw = (f"cookie: {cookie_header}\nx-goog-authuser: 0\n"
                       "authorization: SAPISIDHASH 0_placeholder")
        ytmusicapi_setup(filepath=str(path), headers_raw=headers_raw)
        os.chmod(path, 0o600)

    def setup_from_firefox(self) -> None:
        """Log in with the YouTube cookies of the local Firefox profile. The
        new auth is written to a temp file, verified as signed in, and only
        then atomically replaces the real auth file (old one kept on failure).
        Raises FirefoxCookieError (safe message) or YTMusicAuthError/ValueError."""
        header = firefox_cookies.youtube_cookie_header()
        config.ensure_data_dir()
        tmpdir = tempfile.mkdtemp(prefix=".ffauth-", dir=str(config.DATA_DIR))  # 0700
        try:
            tmp = os.path.join(tmpdir, "auth.json")
            try:
                self._write_auth_file(tmp, header)
            except Exception as exc:
                raise ValueError("Could not build YouTube Music authentication from the Firefox cookies.") from exc
            self._confirm_signed_in(YTMusic(auth=tmp, requests_session=_TimeoutSession()))
            with _adapter_lock:
                os.replace(tmp, config.YTMUSIC_AUTH_PATH)
                os.chmod(config.YTMUSIC_AUTH_PATH, 0o600)
                self._client = None
                self._auth_stamp = None
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        self._set_source("firefox")
        self._mark_synced()

    def _current_cookie(self) -> Optional[str]:
        try:
            with open(config.YTMUSIC_AUTH_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            for k, v in data.items():
                if k.lower() == "cookie":
                    return v
        except Exception:  # noqa: BLE001
            pass
        return None

    def _refresh_from_firefox(self) -> bool:
        """Re-read Firefox cookies; rewrite the auth file only if they changed.
        Never raises: on any failure logs a sanitized warning and returns False."""
        with _adapter_lock:
            self._last_firefox_attempt = self._clock()
            try:
                header = firefox_cookies.youtube_cookie_header()
                if header != self._current_cookie():
                    config.ensure_data_dir()
                    tmpdir = tempfile.mkdtemp(prefix=".ffauth-", dir=str(config.DATA_DIR))
                    try:
                        tmp = os.path.join(tmpdir, "auth.json")
                        self._write_auth_file(tmp, header)
                        os.replace(tmp, config.YTMUSIC_AUTH_PATH)
                    finally:
                        shutil.rmtree(tmpdir, ignore_errors=True)
                    os.chmod(config.YTMUSIC_AUTH_PATH, 0o600)
                self._mark_synced()
                return True
            except Exception as exc:  # noqa: BLE001
                log.warning("Firefox cookie refresh failed: %s", _sanitize_reason(
                    str(exc) if isinstance(exc, firefox_cookies.FirefoxCookieError) else type(exc).__name__))
                return False

    def _maybe_refresh_firefox(self) -> None:
        if self.auth_source() != "firefox":
            return
        raw = self._kv_get(FIREFOX_SYNCED_KEY)
        try:
            last = float(raw) if raw else 0.0
        except ValueError:
            last = 0.0
        last = max(last, self._last_firefox_attempt)
        if self._clock() - last > _FIREFOX_REFRESH_S:
            self._refresh_from_firefox()

    def _retry_auth(self, fn):
        """Run ``fn``; on YTMusicAuthError with Firefox auth, force one cookie
        re-read (at most once per 60 s) and retry once. An auth rejection
        means the request was not applied, so the retry is safe."""
        try:
            return fn()
        except YTMusicAuthError:
            now = self._clock()
            if self.auth_source() != "firefox" or now - self._last_forced < _FORCED_REFRESH_GAP_S:
                raise
            self._last_forced = now
            if not self._refresh_from_firefox():
                raise
            return fn()

    def disconnect(self) -> None:
        self._client = None
        self._auth_stamp = None
        self._set_source(None)
        try:
            config.YTMUSIC_AUTH_PATH.unlink()
        except OSError:
            pass

    def _get_client(self) -> YTMusic:
        limited = current_block()
        if limited is not None:
            raise limited
        self._maybe_refresh_firefox()
        with _adapter_lock:
            if self._client is not None and self._auth_stamp is not None:
                # Client was built from the auth file: rebuild if it changed
                # (reconnect from elsewhere) or vanished (disconnect).
                if self._stat_auth() != self._auth_stamp:
                    self._client = None
            if self._client is None:
                stamp = self._stat_auth()
                if stamp is None:
                    raise RuntimeError("YouTube Music is not connected. Please connect your account first.")
                self._client = YTMusic(auth=str(config.YTMUSIC_AUTH_PATH), requests_session=_TimeoutSession())
                self._auth_stamp = stamp
            return self._client

    @staticmethod
    def _stat_auth() -> Optional[tuple]:
        try:
            st = os.stat(config.YTMUSIC_AUTH_PATH)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _xlate(self, ytm: YTMusic, exc: BaseException, fallback: str) -> RuntimeError:
        """_translate, plus: ytmusicapi raises a bare KeyError when the login
        is signed out. Confirm via the signed-in check; if signed out that
        raises the auth error, otherwise the original error is kept."""
        if isinstance(exc, KeyError):
            try:
                self._confirm_signed_in(ytm)
            except YTMusicAuthError as auth_err:
                return auth_err
            except YTMusicBlocked as blocked:
                return blocked
        return _translate(exc, fallback)

    def _get_public_client(self) -> YTMusic:
        """Lazily created, cached unauthenticated client (non-personalised
        search). Shares block detection with the authenticated client."""
        limited = current_block()
        if limited is not None:
            raise limited
        with self._public_lock:
            if self._public_client is None:
                self._public_client = YTMusic(requests_session=_TimeoutSession(record_health=False))
            return self._public_client

    # -- playlists ----------------------------------------------------------

    def my_playlists(self) -> List[PlaylistSummary]:
        ytm = self._get_client()
        try:
            raw = ytm.get_library_playlists(limit=None)
        except Exception as exc:
            raise self._xlate(ytm, exc, "Failed to list YouTube Music playlists") from exc
        if not raw:
            # ytmusicapi returns [] (no error) when the login has expired: the
            # browse response is a signed-out page with no grid. Never trust an
            # empty library unless the session is provably signed in.
            self._confirm_signed_in(ytm)
        else:
            health.record_ok("ytmusic")
        return [_map_library_playlist(p) for p in raw]

    @staticmethod
    def _confirm_signed_in(ytm: YTMusic) -> None:
        """``account/account_menu`` only carries ``activeAccountHeaderRenderer``
        for a signed-in session; ytmusicapi raises when it is missing. Block
        errors propagate; anything else means the login cannot be confirmed."""
        try:
            info = ytm.get_account_info()
        except Exception as exc:  # noqa: BLE001
            err = _translate(exc, "")
            if isinstance(err, YTMusicBlocked):
                raise err from exc
            health.record_error("ytmusic", "auth", "Saved login rejected (signed out)")
            raise YTMusicAuthError(_AUTH_MESSAGE) from exc
        if not isinstance(info, dict) or not info.get("accountName"):
            health.record_error("ytmusic", "auth", "Saved login rejected (signed out)")
            raise YTMusicAuthError(_AUTH_MESSAGE)
        health.record_ok("ytmusic")

    def ping(self) -> None:
        """One lightweight authenticated call (health probe)."""
        ytm = self._get_client()
        self._confirm_signed_in(ytm)  # records ok / auth error itself

    def playlist_items(self, playlist_id: str) -> List[YTItem]:
        ytm = self._get_client()
        try:
            raw = ytm.get_playlist(playlist_id, limit=None)
        except Exception as exc:
            raise self._xlate(ytm, exc, "Failed to fetch YouTube Music playlist") from exc
        items: List[YTItem] = []
        position = 0
        for track in raw.get("tracks") or []:
            item = _map_yt_playlist_item(position, track)
            if item is None:
                continue
            items.append(item)
            position += 1
        return items

    def search_songs(self, query: str, limit: int = 8) -> List[TrackMeta]:
        """Top song results in the order the service returns them; entries
        without a videoId are dropped, nothing else is filtered or reordered."""
        ytm = self._get_client()
        try:
            raw = ytm.search(query, filter="songs", limit=limit)
        except Exception as exc:
            raise self._xlate(ytm, exc, "YouTube Music search failed") from exc
        results: List[TrackMeta] = []
        for track in raw:
            meta = _map_yt_track(track)
            if meta is None:
                continue
            results.append(meta)
            if len(results) >= limit:
                break
        return results

    def search_songs_public(self, query: str, limit: int = 8) -> List[TrackMeta]:
        """Like search_songs but through the unauthenticated client."""
        ytm = self._get_public_client()
        try:
            raw = ytm.search(query, filter="songs", limit=limit)
        except Exception as exc:
            raise self._xlate(ytm, exc, "YouTube Music search failed") from exc
        results: List[TrackMeta] = []
        for track in raw:
            meta = _map_yt_track(track)
            if meta is None:
                continue
            results.append(meta)
            if len(results) >= limit:
                break
        return results

    def search_albums(self, query: str, limit: int = 5) -> List[AlbumRef]:
        """Album results in service order (unauthenticated client)."""
        ytm = self._get_public_client()
        try:
            raw = ytm.search(query, filter="albums", limit=limit)
        except Exception as exc:
            raise _translate(exc, "YouTube Music album search failed") from exc
        refs: List[AlbumRef] = []
        for a in raw:
            browse_id = a.get("browseId")
            if not browse_id:
                continue
            refs.append(AlbumRef(
                browse_id=browse_id, title=a.get("title", ""),
                artists=tuple(x.get("name", "") for x in (a.get("artists") or []))))
            if len(refs) >= limit:
                break
        return refs

    def album_tracks(self, browse_id: str) -> List[TrackMeta]:
        """Tracks of an album in album order, album field = album title."""
        ytm = self._get_public_client()
        try:
            raw = ytm.get_album(browse_id)
        except Exception as exc:
            raise _translate(exc, "Failed to fetch YouTube Music album") from exc
        album_title = raw.get("title") or None
        tracks: List[TrackMeta] = []
        for t in raw.get("tracks") or []:
            meta = _map_yt_track({**t, "album": {"name": album_title}})
            if meta is not None:
                tracks.append(meta)
        return tracks

    def search_videos(self, query: str, limit: int = 8) -> List[TrackMeta]:
        """Top regular-video results in service order; the uploader channel is
        returned as ``artists``. Entries without a videoId are dropped."""
        ytm = self._get_client()
        try:
            raw = ytm.search(query, filter="videos", limit=limit)
        except Exception as exc:
            raise self._xlate(ytm, exc, "YouTube Music search failed") from exc
        results: List[TrackMeta] = []
        for track in raw:
            meta = _map_yt_track(track)
            if meta is None:
                continue
            results.append(meta)
            if len(results) >= limit:
                break
        return results

    def lookup_video(self, video_id: str) -> Optional[Tuple[TrackMeta, str]]:
        """Metadata for one video id via the unauthenticated client, plus
        ``"song"`` (music-catalog audio track, MUSIC_VIDEO_TYPE_ATV) or
        ``"video"`` (anything else). None when it cannot be found/played."""
        ytm = self._get_public_client()
        try:
            wp = ytm.get_watch_playlist(videoId=video_id, limit=1)
            tracks = (wp or {}).get("tracks") or []
            if tracks and tracks[0].get("videoId") == video_id:
                t = tracks[0]
                meta = _map_yt_track({**t, "duration": t.get("length") or t.get("duration")})
                if meta is not None:
                    return meta, ("song" if t.get("videoType") == "MUSIC_VIDEO_TYPE_ATV" else "video")
        except Exception as exc:  # noqa: BLE001 - fall back to get_song unless blocked
            translated = _translate(exc, "YouTube Music lookup failed")
            if isinstance(translated, (YTMusicBlocked, YTMusicAuthError)):
                raise translated from exc
        try:
            info = ytm.get_song(video_id)
        except Exception as exc:
            raise _translate(exc, "YouTube Music lookup failed") from exc
        status = ((info or {}).get("playabilityStatus") or {}).get("status")
        details = (info or {}).get("videoDetails") or {}
        if status != "OK" or details.get("videoId", video_id) != video_id or not details.get("title"):
            return None
        try:
            secs = int(details.get("lengthSeconds"))
        except (TypeError, ValueError):
            secs = None
        author = details.get("author")
        meta = TrackMeta(title=details["title"], artists=(author,) if author else (), album=None,
                         duration_ms=secs * 1000 if secs is not None else None, isrc=None,
                         source_id=video_id)
        vtype = "song" if details.get("musicVideoType") == "MUSIC_VIDEO_TYPE_ATV" else "video"
        return meta, vtype

    def track_by_video_id(self, video_id: str) -> Optional[TrackMeta]:
        found = self.lookup_video(video_id)
        return found[0] if found else None

    def create_playlist(self, title: str, description: str = "") -> str:
        ytm = self._get_client()
        _pace_write()
        try:
            result = ytm.create_playlist(title, description)
        except Exception as exc:
            raise self._xlate(ytm, exc, "Failed to create YouTube Music playlist") from exc
        if isinstance(result, dict):
            raise RuntimeError(f"Failed to create YouTube Music playlist: {result}")
        health.record_ok("ytmusic")
        return result

    def _add_once(self, ytm: YTMusic, playlist_id: str, video_ids: List[str]) -> Optional[str]:
        """One add_playlist_items call. Returns None on success, else a
        sanitised reason (the real ytmusicapi exception message or response).
        A block / auth failure is raised, never reported as a per-item reason."""
        _pace_write()
        try:
            response = ytm.add_playlist_items(playlist_id, videoIds=video_ids, duplicates=True)
        except Exception as exc:  # noqa: BLE001
            translated = _translate(exc, "")
            if isinstance(translated, (YTMusicBlocked, YTMusicAuthError)):
                raise translated from exc  # not a per-item problem: stop everything
            return _sanitize_reason(f"{type(exc).__name__}: {exc}")
        status = response.get("status") if isinstance(response, dict) else response
        if not status or _SUCCESS not in status:
            return _sanitize_reason(f"did not succeed: {response}")
        health.record_ok("ytmusic")
        return None

    def _add_once_retry(self, playlist_id: str, video_ids: List[str]) -> Optional[str]:
        # Retry per call (not per add_items) so already-applied chunks are never repeated.
        return self._retry_auth(lambda: self._add_once(self._get_client(), playlist_id, video_ids))

    def add_items(self, playlist_id: str, video_ids: List[str]) -> List[Dict[str, str]]:
        """Append in given order, duplicates allowed, in chunks of 50.

        When a chunk fails (exception or non-success status) its reason is
        captured (sanitised: no cookies/headers) and the chunk's items are
        added one by one, in order. Items that individually fail are skipped
        and returned as ``[{"video_id", "reason"}]``. If nothing at all could
        be added, raises RuntimeError with the underlying reason."""
        self._get_client()  # fail fast when disconnected/blocked
        failed: List[Dict[str, str]] = []
        added = 0
        first_reason: Optional[str] = None
        for chunk in _chunk(video_ids, _ADD_CHUNK_SIZE):
            if not chunk:
                continue
            reason = self._add_once_retry(playlist_id, chunk)
            if reason is None:
                added += len(chunk)
                continue
            first_reason = first_reason or reason
            for vid in chunk:
                item_reason = self._add_once_retry(playlist_id, [vid])
                if item_reason is None:
                    added += 1
                else:
                    failed.append({"video_id": vid, "reason": item_reason})
        if video_ids and added == 0:
            raise RuntimeError(f"Failed to add tracks to YouTube Music playlist: {first_reason}")
        return failed

    def remove_item(self, playlist_id: str, video_id: str, set_video_id: str) -> None:
        ytm = self._get_client()
        _pace_write()
        try:
            response = ytm.remove_playlist_items(
                playlist_id, [{"videoId": video_id, "setVideoId": set_video_id}]
            )
        except Exception as exc:
            raise self._xlate(ytm, exc, "Failed to remove track from YouTube Music playlist") from exc
        status = response.get("status") if isinstance(response, dict) else response
        if not status or _SUCCESS not in status:
            raise RuntimeError(f"Removing track from YouTube Music playlist did not succeed: {response}")
        health.record_ok("ytmusic")

    def move_item(self, playlist_id: str, set_video_id: str,
                  successor_set_video_id: Optional[str]) -> None:
        """Place the item identified by set_video_id before the item
        identified by successor_set_video_id, or move it to the end when
        successor_set_video_id is None.

        ytmusicapi's YTMusic.edit_playlist(moveItem=...) (ytmusicapi 1.12,
        mixins/playlists.py) accepts either a bare setVideoId string or a
        (setVideoId, successorSetVideoId) tuple:

            if moveItem:
                action = {"action": "ACTION_MOVE_VIDEO_BEFORE", "setVideoId": ...}
                if isinstance(moveItem, tuple) and len(moveItem) > 1:
                    action["movedSetVideoIdSuccessor"] = moveItem[1]

        Passing a bare string (no successor key at all) moves the item to the
        end of the playlist -- this was the fix for ytmusicapi issue #601
        ("moving a title to the end of the playlist"), merged in PR #602 and
        present in the installed 1.12.x release. Passing a tuple moves the
        item immediately before the given successor.
        """
        ytm = self._get_client()
        move_arg = set_video_id if successor_set_video_id is None else (set_video_id, successor_set_video_id)
        _pace_write()
        try:
            response = ytm.edit_playlist(playlist_id, moveItem=move_arg)
        except Exception as exc:
            raise self._xlate(ytm, exc, "Failed to move track in YouTube Music playlist") from exc
        status = response.get("status") if isinstance(response, dict) else response
        if not status or _SUCCESS not in status:
            raise RuntimeError(f"Moving track in YouTube Music playlist did not succeed: {response}")
        health.record_ok("ytmusic")

    def delete_playlist(self, playlist_id: str) -> None:
        ytm = self._get_client()
        _pace_write()
        try:
            response = ytm.delete_playlist(playlist_id)
        except Exception as exc:
            raise self._xlate(ytm, exc, "Failed to delete YouTube Music playlist") from exc
        status = response.get("status") if isinstance(response, dict) else response
        if not status or _SUCCESS not in status:
            raise RuntimeError(f"Deleting YouTube Music playlist did not succeed: {response}")
        health.record_ok("ytmusic")

    def clear_playlist(self, playlist_id: str) -> int:
        """Remove every entry in batches of 100 (videoId + setVideoId), then
        re-fetch to confirm the playlist is empty. Entries without a
        setVideoId cannot be removed; they are skipped and reported if they
        remain. Returns the number of entries removed."""
        ytm = self._get_client()
        try:
            raw = ytm.get_playlist(playlist_id, limit=None)
        except Exception as exc:
            raise self._xlate(ytm, exc, "Failed to fetch YouTube Music playlist") from exc
        tracks = raw.get("tracks") or []
        removable = [{"videoId": t["videoId"], "setVideoId": t["setVideoId"]}
                     for t in tracks if t.get("videoId") and t.get("setVideoId")]
        removed = 0
        for i in range(0, len(removable), _REMOVE_CHUNK_SIZE):
            chunk = removable[i : i + _REMOVE_CHUNK_SIZE]
            _pace_write()
            try:
                response = ytm.remove_playlist_items(playlist_id, chunk)
            except Exception as exc:
                translated = _translate(exc, "")
                if isinstance(translated, (YTMusicBlocked, YTMusicAuthError)):
                    raise translated from exc
                raise RuntimeError(
                    f"Failed to remove tracks from YouTube Music playlist after {removed} removed: "
                    f"{type(exc).__name__}") from exc
            status = response.get("status") if isinstance(response, dict) else response
            if not status or _SUCCESS not in status:
                raise RuntimeError(
                    f"Removing tracks from YouTube Music playlist did not succeed after {removed} removed: "
                    f"{response}")
            removed += len(chunk)
            health.record_ok("ytmusic")
        try:
            remaining = ytm.get_playlist(playlist_id, limit=None).get("tracks") or []
        except Exception as exc:
            raise self._xlate(ytm, exc, "Failed to re-fetch YouTube Music playlist") from exc
        if remaining:
            unremovable = sum(1 for t in remaining if not t.get("setVideoId"))
            msg = f"Playlist still has {len(remaining)} tracks after clearing ({removed} removed)"
            if unremovable:
                msg += f"; {unremovable} had no setVideoId and could not be removed"
            raise RuntimeError(msg)
        return removed


def _with_auth_retry(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        return self._retry_auth(lambda: method(self, *args, **kwargs))
    return wrapper


# Public methods that talk to YT with the saved login. add_items retries per
# API call internally (see _add_once_retry), so it is not wrapped here.
for _name in ("my_playlists", "ping", "playlist_items", "search_songs", "search_videos",
              "create_playlist", "remove_item", "move_item", "delete_playlist", "clear_playlist"):
    setattr(YTMusicAdapter, _name, _with_auth_retry(getattr(YTMusicAdapter, _name)))
