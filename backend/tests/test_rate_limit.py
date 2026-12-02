"""429 handling, graceful import-all stop, cancel, and YT timeouts."""
from __future__ import annotations

from typing import List

import httpx
import pytest

from app import config, db
from app.adapters import spotify as spotify_mod
from app.adapters import ytmusic as yt_mod
from app.adapters.spotify import SpotifyAdapter, SpotifyRateLimited
from app.services import jobs, overview
from tests.fakes import FakeSpotify, FakeYT, make_conn, sp_track, yt_track
from tests.test_adapters import _write_token, isolated_config  # noqa: F401


def noop(done, total, msg=""):
    pass


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch):
    monkeypatch.setattr(overview, "_PACE_S", 0)


def _adapter(handler):
    a = SpotifyAdapter()
    _write_token(config.SPOTIFY_TOKEN_PATH)
    a._client = httpx.Client(transport=httpx.MockTransport(handler))
    return a


def test_short_retry_after_sleeps_and_retries(isolated_config, monkeypatch):
    sleeps: List[float] = []
    monkeypatch.setattr(spotify_mod.time, "sleep", lambda s: sleeps.append(s))
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "12"}, json={})
        return httpx.Response(200, json={"id": "x", "display_name": "X"})

    a = _adapter(handler)
    waits: List[float] = []
    a.on_wait = waits.append
    assert a.current_user()["id"] == "x"
    assert sleeps == [12.0] and waits == [12.0]


def test_long_retry_after_raises_without_sleeping(isolated_config, monkeypatch):
    sleeps: List[float] = []
    monkeypatch.setattr(spotify_mod.time, "sleep", lambda s: sleeps.append(s))
    a = _adapter(lambda r: httpx.Response(429, headers={"Retry-After": "2820"}, json={}))
    with pytest.raises(SpotifyRateLimited) as ei:
        a.current_user()
    assert sleeps == []
    assert ei.value.retry_after_s == 2820.0
    assert "47 min" in str(ei.value)
    assert ei.value.retry_at is not None
    assert "AT" not in str(ei.value)


def test_exhausted_retries_raise(isolated_config, monkeypatch):
    sleeps: List[float] = []
    monkeypatch.setattr(spotify_mod.time, "sleep", lambda s: sleeps.append(s))
    a = _adapter(lambda r: httpx.Response(429, headers={"Retry-After": "1"}, json={}))
    with pytest.raises(SpotifyRateLimited):
        a.current_user()
    assert len(sleeps) == spotify_mod._MAX_RETRIES - 1


def _setup(n=4):
    sp, yt, conn = FakeSpotify(), FakeYT(), make_conn()
    for i in range(n):
        sp.add_playlist(f"P{i}", f"Play {i}", [sp_track(f"s{i}", f"Alpha{i}")])
        yt.search_results[f"Alpha{i} Artist"] = [yt_track(f"v{i}", f"Alpha{i}")]
    return sp, yt, conn


def test_import_all_stops_on_rate_limit_and_rerun_continues():
    sp, yt, conn = _setup()
    sp.fail_on = {"P2"}
    res = overview.import_all(sp, yt, conn, noop)
    assert [i["name"] for i in res["imported"]] == ["Play 0", "Play 1"]
    assert res["stopped"]["reason"] == "spotify_rate_limited"
    assert res["stopped"]["retry_after_s"] == 2820.0
    assert "47 min" in res["stopped"]["message"]
    assert [r["name"] for r in res["remaining"]] == ["Play 2", "Play 3"]
    assert res["failed"] == []
    assert len(yt.calls_to("create_playlist")) == 2  # nothing after the limit
    assert any(o["operation"] == "import.all" and "spotify_rate_limited" in o["detail"]
               for o in conn.execute("SELECT operation, detail FROM operation_log").fetchall())

    # Later: limit is gone; re-run only does the remaining playlists.
    sp.fail_on = set()
    res2 = overview.import_all(sp, yt, conn, noop)
    assert [i["name"] for i in res2["imported"]] == ["Play 2", "Play 3"]
    assert "stopped" not in res2
    assert len(yt.calls_to("create_playlist")) == 4


def test_import_all_cancel_between_playlists():
    sp, yt, conn = _setup()
    seen = {"n": 0}

    def should_stop():
        seen["n"] += 1
        return seen["n"] > 2  # allow two playlists

    res = overview.import_all(sp, yt, conn, noop, should_stop=should_stop)
    assert len(res["imported"]) == 2
    assert res["stopped"]["reason"] == "cancelled"
    assert [r["name"] for r in res["remaining"]] == ["Play 2", "Play 3"]
    assert len(yt.calls_to("create_playlist")) == 2


def test_cancel_flag_via_jobs():
    import threading
    gate = threading.Event()
    seen = {}

    def fn(report):
        gate.wait(5)
        seen["stop"] = jobs.should_stop()
        return {"ok": 1}

    jid = jobs.run_job("t", fn)
    assert jobs.cancel(jid) and jobs.is_cancelled(jid)
    gate.set()
    for _ in range(100):
        if jobs.get_job(jid).status != "running":
            break
        import time as _t
        _t.sleep(0.02)
    assert seen["stop"] is True
    assert jobs.get_job(jid).status == "done"
    assert jobs.cancel("nope") is False


def test_yt_session_default_timeout(monkeypatch):
    captured = {}

    def fake_request(self, method, url, **kw):
        captured.update(kw)
        return "resp"

    monkeypatch.setattr(yt_mod.requests.Session, "request", fake_request)
    s = yt_mod._TimeoutSession()
    s.get("http://x.invalid/")
    assert captured["timeout"] == (10, 60)
    s.get("http://x.invalid/", timeout=5)
    assert captured["timeout"] == 5
