"""Service health (dot states): computed from kv only, recorded by the YT
session hook / Spotify _request, and the manual probes. No network."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db, health
from app.adapters import ytmusic as ym
from app.adapters.spotify import SpotifyAdapter, SpotifyRateLimited
from app.main import app
from app.routers import auth
from tests.test_ytmusic_blocked import SORRY, _session


@pytest.fixture(autouse=True)
def _reset():
    health._last_ok_write.clear()


def _set(key, value):
    conn = db.connect()
    try:
        db.kv_set(conn, key, value)
    finally:
        conn.close()


def _get(key):
    conn = db.connect()
    try:
        return db.kv_get(conn, key)
    finally:
        conn.close()


def _ago(s):
    return (datetime.now(timezone.utc) - timedelta(seconds=s)).isoformat()


def _err(code, ago):
    return json.dumps({"at": _ago(ago), "code": code, "message": "boom"})


def test_all_health_states():
    c = health.compute
    assert c("ytmusic", False)["health"] == "disconnected"
    assert c("ytmusic", True, "blocked", "waiting")["health"] == "blocked"
    assert c("spotify", True, "rate_limited", "wait")["health"] == "rate_limited"
    assert c("ytmusic", True)["health"] == "unknown"
    _set("ytmusic:last_ok_at", _ago(100))
    r = c("ytmusic", True, name="YouTube Music")
    assert r["health"] == "ok" and r["last_ok_at"] and r["health_message"]
    _set("ytmusic:last_error", _err("error", 50))
    r = c("ytmusic", True)
    assert r["health"] == "error" and r["last_error"]["code"] == "error"
    _set("ytmusic:last_error", _err("auth", 10))
    assert c("ytmusic", True)["health"] == "auth_error"
    _set("ytmusic:last_error", _err("auth", 500))  # older than success
    assert c("ytmusic", True)["health"] == "ok"
    # error with no success at all
    _set("spotify:last_error", _err("error", 5))
    assert c("spotify", True)["health"] == "error"
    # disconnected wins over everything
    assert c("spotify", False)["health"] == "disconnected"


def test_hook_never_records_ok_but_records_errors():
    s, _ = _session(200, '{"ok": true}', "application/json")
    s.get("https://music.youtube.com/x")
    assert _get("ytmusic:last_ok_at") is None  # a 200 proves nothing about the login
    s5, _ = _session(500, "oops", "text/plain")
    s5.get("https://music.youtube.com/x")
    e = json.loads(_get("ytmusic:last_error"))
    assert e["code"] == "error" and "500" in e["message"]


def test_public_session_records_nothing_but_still_detects_blocks():
    s, _ = _session(200, '{"ok": true}', "application/json")
    s._record_health = False
    s.get("https://music.youtube.com/x")
    assert _get("ytmusic:last_ok_at") is None
    s5, _ = _session(500, "oops", "text/plain")
    s5._record_health = False
    s5.get("https://music.youtube.com/x")
    assert _get("ytmusic:last_error") is None
    sb, _ = _session(403, SORRY)
    sb._record_health = False
    with pytest.raises(ym.YTMusicBlocked):
        sb.get("https://music.youtube.com/x")
    assert ym.current_block() is not None
    ym.clear_block()


class _FakeYtm:
    def __init__(self, info=None, exc=None):
        self.info, self.exc = info, exc

    def get_account_info(self):
        if self.exc:
            raise self.exc
        return self.info

    def create_playlist(self, title, description):
        return "PL123"


def _adapter(ytm):
    a = ym.YTMusicAdapter()
    a._client = ytm
    return a


def test_public_client_uses_non_recording_session():
    a = ym.YTMusicAdapter()
    c = a._get_public_client()
    assert c._session._record_health is False


def test_ping_logged_out_raises_and_records_auth_error():
    _set("ytmusic:last_ok_at", _ago(3600))
    a = _adapter(_FakeYtm(exc=KeyError("activeAccountHeaderRenderer")))
    with pytest.raises(ym.YTMusicAuthError):
        a.ping()
    assert json.loads(_get("ytmusic:last_error"))["code"] == "auth"
    assert health.compute("ytmusic", True)["health"] == "auth_error"


def test_ping_signed_in_records_ok():
    a = _adapter(_FakeYtm(info={"accountName": "Me"}))
    a.ping()
    assert _get("ytmusic:last_ok_at")
    assert health.compute("ytmusic", True)["health"] == "ok"


def test_create_playlist_records_ok(monkeypatch):
    monkeypatch.setattr(ym, "_pace_write", lambda: None)
    a = _adapter(_FakeYtm())
    assert a.create_playlist("t") == "PL123"
    assert _get("ytmusic:last_ok_at")


def test_hook_records_blocked_and_auth():
    s, _ = _session(403, SORRY)
    with pytest.raises(ym.YTMusicBlocked):
        s.get("https://music.youtube.com/x")
    assert json.loads(_get("ytmusic:last_error"))["code"] == "blocked"
    ym.clear_block()
    s, _ = _session(401, '{"error": "x"}', "application/json")
    with pytest.raises(ym.YTMusicAuthError):
        s.get("https://music.youtube.com/x")
    e = json.loads(_get("ytmusic:last_error"))
    assert e["code"] == "auth"
    assert "cookie" not in json.dumps(e).lower()
    assert health.compute("ytmusic", True)["health"] == "auth_error"


class _FakeYT:
    def __init__(self, authed=True):
        self.authed, self.pings = authed, 0

    def is_authenticated(self):
        return self.authed

    def ping(self):
        self.pings += 1


def _client(monkeypatch, yt=None, sp=None):
    if yt is not None:
        monkeypatch.setattr(auth, "_get_ytmusic", lambda: yt)
    if sp is not None:
        monkeypatch.setattr(auth, "_get_spotify", lambda: sp)
    return TestClient(app)


def test_ytmusic_probe_skips_network_while_blocked(monkeypatch):
    yt = _FakeYT()
    ym._store_block(datetime.now(timezone.utc) + timedelta(minutes=20))
    r = _client(monkeypatch, yt).post("/api/ytmusic/check")
    assert r.status_code == 200 and r.json()["health"] == "blocked"
    assert yt.pings == 0


def test_ytmusic_probe_throttled_60s(monkeypatch):
    yt = _FakeYT()
    c = _client(monkeypatch, yt)
    assert c.post("/api/ytmusic/check").json()["health"] == "unknown"
    c.post("/api/ytmusic/check")
    assert yt.pings == 1
    _set("ytmusic:last_check_at", str(time.time() - 61))
    c.post("/api/ytmusic/check")
    assert yt.pings == 2


def test_ytmusic_probe_disconnected_makes_no_call(monkeypatch):
    yt = _FakeYT(authed=False)
    r = _client(monkeypatch, yt).post("/api/ytmusic/check")
    assert r.json()["health"] == "disconnected" and yt.pings == 0


class _FakeSp:
    def __init__(self):
        self.calls = 0

    def is_authenticated(self):
        return True

    def current_user(self):
        self.calls += 1
        return {"id": "u", "display_name": "U"}


def test_spotify_probe_respects_limit_and_throttle(monkeypatch):
    sp = _FakeSp()
    c = _client(monkeypatch, sp=sp)
    assert c.post("/api/spotify/check").json()["user"]["id"] == "u"
    c.post("/api/spotify/check")
    assert sp.calls == 1
    from app.adapters import spotify as sa
    sa._store_limit(datetime.now(timezone.utc) + timedelta(hours=1))
    _set("spotify:last_check_at", "0")
    r = c.post("/api/spotify/check").json()
    assert r["health"] == "rate_limited" and sp.calls == 1


def test_status_includes_health(monkeypatch):
    c = _client(monkeypatch, _FakeYT(), _FakeSp())
    j = c.get("/api/status").json()
    for k in ("spotify", "ytmusic"):
        assert {"health", "health_message", "last_ok_at", "last_error"} <= set(j[k])


def test_spotify_request_records_ok_and_error(monkeypatch):
    sp = SpotifyAdapter.__new__(SpotifyAdapter)
    sp.on_wait = None
    codes = [200, 500]
    sp._client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(codes.pop(0))))
    monkeypatch.setattr(sp, "_access_token", lambda: "t")
    sp._request("GET", "https://api.spotify.com/v1/me")
    assert _get("spotify:last_ok_at")
    sp._request("GET", "https://api.spotify.com/v1/me")
    e = json.loads(_get("spotify:last_error"))
    assert e["code"] == "error" and "t" != e["message"]
    assert health.compute("spotify", True)["health"] == "error"
