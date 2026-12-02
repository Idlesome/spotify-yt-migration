"""Rate-limit reporting: message format, persisted ban, global 429 handler,
cache fallbacks and job error codes. The DB is isolated by conftest."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db
from app.adapters import spotify as spotify_mod
from app.adapters.interfaces import PlaylistSummary
from app.adapters.spotify import SpotifyAdapter, SpotifyRateLimited, _format_wait
from app.main import app
from app.routers import auth, imports, playlists
from app.services import catalog, jobs
from tests.fakes import FakeSpotify, FakeYT
from tests.test_adapters import _write_token, isolated_config  # noqa: F401


def _key():
    conn = db.connect()
    try:
        return db.kv_get(conn, spotify_mod.RATE_LIMIT_KEY)
    finally:
        conn.close()


def _adapter(handler):
    from app import config
    a = SpotifyAdapter()
    _write_token(config.SPOTIFY_TOKEN_PATH)
    a._client = httpx.Client(transport=httpx.MockTransport(handler))
    return a


@pytest.mark.parametrize("secs,expected", [
    (0, "0 s"), (45, "45 s"), (89, "89 s"), (90, "2 min"), (720, "12 min"),
    (3600, "1 h"), (3590, "1 h"), (55800, "15 h 30 min"), (55800 + 29, "15 h 30 min"),
])
def test_format_wait(secs, expected):
    assert _format_wait(secs) == expected


def test_message_format():
    exc = SpotifyRateLimited(retry_after_s=55800)
    msg = str(exc)
    assert msg.startswith("Spotify is rate-limiting this app. Wait about 15 h 30 min (until ")
    assert msg.endswith("local time) before trying again. Requests made before then may extend the limit.")
    assert exc.retry_at.tzinfo is not None


def test_long_429_persists_then_blocks_without_http(isolated_config, monkeypatch):
    monkeypatch.setattr(spotify_mod.time, "sleep", lambda s: None)
    hits = {"n": 0}

    def handler(req):
        hits["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "3600"}, json={})

    a = _adapter(handler)
    with pytest.raises(SpotifyRateLimited):
        a.current_user()
    assert hits["n"] == 1
    until = datetime.fromisoformat(_key())
    assert timedelta(minutes=55) < until - datetime.now(timezone.utc) <= timedelta(hours=1)

    # A different adapter instance (e.g. other router) is blocked too, offline.
    b = _adapter(handler)
    with pytest.raises(SpotifyRateLimited) as ei:
        b.current_user()
    assert hits["n"] == 1
    assert 3500 < ei.value.retry_after_s <= 3600


def test_success_clears_expired_key(isolated_config):
    conn = db.connect()
    db.kv_set(conn, spotify_mod.RATE_LIMIT_KEY,
              (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    conn.close()
    a = _adapter(lambda r: httpx.Response(200, json={"id": "x", "display_name": "X"}))
    assert a.current_user()["id"] == "x"
    assert _key() is None


def test_short_wait_not_persisted(isolated_config, monkeypatch):
    monkeypatch.setattr(spotify_mod.time, "sleep", lambda s: None)
    n = {"c": 0}

    def handler(req):
        n["c"] += 1
        return httpx.Response(429, headers={"Retry-After": "5"}, json={}) if n["c"] == 1 \
            else httpx.Response(200, json={"id": "x"})

    _adapter(handler).current_user()
    assert _key() is None


# -- HTTP layer -------------------------------------------------------------

class LimitedSpotify(FakeSpotify):
    def __init__(self, retry_after_s=3600.0):
        super().__init__()
        self.retry_after_s = retry_after_s

    def my_playlists(self):
        raise SpotifyRateLimited(retry_after_s=self.retry_after_s)

    def current_user(self):
        raise SpotifyRateLimited(retry_after_s=self.retry_after_s)


@pytest.fixture
def client(monkeypatch):
    sp = LimitedSpotify()
    yt = FakeYT()
    for mod in (auth, imports, playlists):
        monkeypatch.setattr(mod, "_get_spotify", lambda: sp)
        monkeypatch.setattr(mod, "_get_ytmusic", lambda: yt)
    return TestClient(app, raise_server_exceptions=False)


def test_global_handler_returns_429(client):
    r = client.get("/api/spotify/playlists")  # empty cache -> no fallback
    assert r.status_code == 429
    body = r.json()
    assert body["code"] == "spotify_rate_limited"
    assert body["detail"].startswith("Spotify is rate-limiting this app.")
    assert 3500 < body["retry_after_s"] <= 3600
    assert datetime.fromisoformat(body["retry_at"]).tzinfo is not None
    assert 3500 < int(r.headers["Retry-After"]) <= 3600


def _seed_cache():
    conn = db.connect()
    try:
        catalog.upsert_spotify_playlist(
            conn, PlaylistSummary(id="P1", name="Cached", description=None, track_count=3,
                                  owner="me", owner_id="u"))
    finally:
        conn.close()


def test_overview_falls_back_to_cache(client):
    _seed_cache()
    r = client.get("/api/import/overview")
    assert r.status_code == 200
    body = r.json()
    assert [row["spotify"]["name"] for row in body["rows"]] == ["Cached"]
    assert body["warning"]["code"] == "spotify_rate_limited"
    assert body["warning"]["retry_at"]


def test_overview_without_limit_has_null_warning(monkeypatch):
    sp = FakeSpotify()
    sp.add_playlist("P1", "Live", [])
    for mod in (imports,):
        monkeypatch.setattr(mod, "_get_spotify", lambda: sp)
        monkeypatch.setattr(mod, "_get_ytmusic", lambda: FakeYT())
    body = TestClient(app).get("/api/import/overview").json()
    assert body["warning"] is None and len(body["rows"]) == 1


def test_playlists_fall_back_to_cache_with_header(client):
    _seed_cache()
    r = client.get("/api/spotify/playlists")
    assert r.status_code == 200
    assert [p["name"] for p in r.json()] == ["Cached"]
    assert r.headers["X-Spotify-Rate-Limited-Until"]


def test_status_reports_limit_without_calling_spotify(isolated_config, monkeypatch):
    until = datetime.now(timezone.utc) + timedelta(hours=2)
    conn = db.connect()
    db.kv_set(conn, spotify_mod.RATE_LIMIT_KEY, until.isoformat())
    conn.close()

    class Boom(FakeSpotify):
        def current_user(self):
            raise AssertionError("must not call Spotify while rate-limited")

    monkeypatch.setattr(auth, "_get_spotify", lambda: Boom())
    monkeypatch.setattr(auth, "_get_ytmusic", lambda: FakeYT())
    s = TestClient(app).get("/api/status").json()["spotify"]
    assert s["rate_limited_until"] == until.isoformat()
    assert s["rate_limit_message"].startswith("Spotify is rate-limiting")


def test_status_without_limit(monkeypatch):
    monkeypatch.setattr(auth, "_get_spotify", lambda: FakeSpotify())
    monkeypatch.setattr(auth, "_get_ytmusic", lambda: FakeYT())
    s = TestClient(app).get("/api/status").json()["spotify"]
    assert s["rate_limited_until"] is None and s["rate_limit_message"] is None


def test_job_carries_error_code():
    def fn(report):
        raise SpotifyRateLimited(retry_after_s=600)

    jid = jobs.run_job("t", fn)
    for _ in range(100):
        if jobs.get_job(jid).status != "running":
            break
        time.sleep(0.02)
    d = jobs.get_job(jid).to_dict()
    assert d["status"] == "failed"
    assert d["error_code"] == "spotify_rate_limited"
    assert d["error"].startswith("Spotify is rate-limiting this app.")
    assert datetime.fromisoformat(d["retry_at"]).tzinfo is not None


def test_job_other_error_has_no_code():
    def fn(report):
        raise ValueError("boom")

    jid = jobs.run_job("t", fn)
    for _ in range(100):
        if jobs.get_job(jid).status != "running":
            break
        time.sleep(0.02)
    d = jobs.get_job(jid).to_dict()
    assert d["error"] == "boom" and d["error_code"] is None and d["retry_at"] is None
