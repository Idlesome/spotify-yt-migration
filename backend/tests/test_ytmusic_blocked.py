"""YouTube Music block detection ("Sorry..." / unusual-traffic page): session
hook, persisted cooldown, pre-flight, reporting, graceful stops and pacing.
No network: transports and clients are faked; the DB is isolated by conftest."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient
from requests.adapters import HTTPAdapter
from ytmusicapi.exceptions import YTMusicServerError

from app import db
from app.adapters import ytmusic as ym
from app.adapters.ytmusic import YTMusicAdapter, YTMusicAuthError, YTMusicBlocked, _TimeoutSession
from app.main import app
from app.routers import auth, imports, playlists
from app.services import catalog, corrector, jobs, overview, repair, resume, wiper
from tests.fakes import FakeSpotify, FakeYT, make_conn, sp_track, yt_track

SORRY = "<html><head><title>Sorry...</title></head><body>unusual traffic from your network</body></html>"


def noop(*_a, **_k):
    pass


def _stored():
    conn = db.connect()
    try:
        return db.kv_get(conn, ym.BLOCK_KEY)
    finally:
        conn.close()


class _Transport(HTTPAdapter):
    """Returns a canned response and counts requests (no sockets)."""

    def __init__(self, status, body, ctype):
        super().__init__()
        self.status, self.body, self.ctype, self.hits = status, body, ctype, 0

    def send(self, request, **kwargs):
        self.hits += 1
        r = requests.Response()
        r.status_code = self.status
        r._content = self.body.encode()
        r.headers["Content-Type"] = self.ctype
        r.url = request.url
        r.request = request
        return r


def _session(status, body, ctype="text/html; charset=UTF-8"):
    s = _TimeoutSession()
    t = _Transport(status, body, ctype)
    s.mount("https://", t)
    return s, t


# -- detection ---------------------------------------------------------------

def test_403_html_through_session_hook_is_blocked_and_persisted():
    s, t = _session(403, SORRY)
    with pytest.raises(YTMusicBlocked) as ei:
        s.post("https://music.youtube.com/youtubei/v1/browse", json={})
    assert t.hits == 1
    assert 29 * 60 < ei.value.retry_after_s <= 30 * 60
    until = datetime.fromisoformat(_stored())
    assert timedelta(minutes=29) < until - datetime.now(timezone.utc) <= timedelta(minutes=30)
    assert "temporarily blocking requests" in str(ei.value)
    assert "cookie" not in str(ei.value).lower()


def test_429_html_and_sorry_marker_with_200_are_blocked():
    for status in (429, 200):
        s, _ = _session(status, SORRY)
        with pytest.raises(YTMusicBlocked):
            s.get("https://music.youtube.com/x")
        ym.clear_block()


def test_json_error_403_is_not_blocked_by_hook_and_normal_json_passes():
    s, _ = _session(200, '{"ok": true}', "application/json")
    assert s.post("https://music.youtube.com/x", json={}).json() == {"ok": True}
    assert _stored() is None


def test_401_is_auth_error_not_block():
    s, _ = _session(401, '{"error": {"message": "Request had invalid authentication credentials"}}',
                    "application/json")
    with pytest.raises(YTMusicAuthError) as ei:
        s.post("https://music.youtube.com/x", json={})
    assert "Connections" in str(ei.value)
    assert _stored() is None


def test_preflight_blocks_session_without_http_call():
    s, t = _session(200, "{}", "application/json")
    conn = db.connect()
    db.kv_set(conn, ym.BLOCK_KEY, (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat())
    conn.close()
    with pytest.raises(YTMusicBlocked):
        s.post("https://music.youtube.com/x", json={})
    assert t.hits == 0


class _Client:
    def __init__(self, exc=None):
        self.exc, self.calls = exc, 0

    def get_library_playlists(self, limit=None):
        self.calls += 1
        if self.exc:
            raise self.exc
        return []

    def create_playlist(self, title, description):
        self.calls += 1
        raise self.exc

    def add_playlist_items(self, *a, **k):
        self.calls += 1
        raise self.exc


def _adapter(client):
    a = YTMusicAdapter()
    a._client = client
    return a


def test_json_decode_error_maps_to_blocked():
    exc = json.JSONDecodeError("Expecting value", "<html>", 0)
    with pytest.raises(YTMusicBlocked):
        _adapter(_Client(exc)).my_playlists()
    assert _stored() is not None


@pytest.mark.parametrize("code", ["403", "429"])
def test_server_error_403_429_maps_to_blocked(code):
    with pytest.raises(YTMusicBlocked):
        _adapter(_Client(YTMusicServerError(f"Server returned HTTP {code}: Forbidden.\nx"))).my_playlists()


def test_other_error_stays_runtime_error_without_block():
    with pytest.raises(RuntimeError) as ei:
        _adapter(_Client(ValueError("x"))).my_playlists()
    assert not isinstance(ei.value, YTMusicBlocked)
    assert str(ei.value) == "Failed to list YouTube Music playlists: ValueError"
    assert _stored() is None


def test_add_items_raises_block_instead_of_per_item_retries():
    c = _Client(json.JSONDecodeError("x", "", 0))
    with pytest.raises(YTMusicBlocked):
        _adapter(c).add_items("PL", ["a", "b", "c"])
    assert c.calls == 1  # no chunk-then-per-item fallback


def test_preflight_adapter_raises_without_any_call():
    c = _Client()
    conn = db.connect()
    db.kv_set(conn, ym.BLOCK_KEY, (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat())
    conn.close()
    with pytest.raises(YTMusicBlocked) as ei:
        _adapter(c).my_playlists()
    assert c.calls == 0 and 9 * 60 < ei.value.retry_after_s <= 10 * 60


def test_expired_block_is_cleared():
    conn = db.connect()
    db.kv_set(conn, ym.BLOCK_KEY, (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    conn.close()
    assert ym.current_block() is None and _stored() is None


# -- HTTP layer ------------------------------------------------------------------

def _block_now(minutes=30):
    conn = db.connect()
    db.kv_set(conn, ym.BLOCK_KEY, (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat())
    conn.close()


class BlockedYT(FakeYT):
    def my_playlists(self):
        raise YTMusicBlocked(retry_after_s=1700)


@pytest.fixture
def client(monkeypatch):
    yt = BlockedYT()
    for mod in (auth, imports, playlists):
        monkeypatch.setattr(mod, "_get_ytmusic", lambda: yt)
        monkeypatch.setattr(mod, "_get_spotify", lambda: FakeSpotify())
    return TestClient(app, raise_server_exceptions=False)


def test_global_handler_returns_503_with_fields(client):
    r = client.get("/api/ytmusic/playlists")
    assert r.status_code == 503
    b = r.json()
    assert b["code"] == "ytmusic_blocked"
    assert b["detail"].startswith("YouTube Music is temporarily blocking requests")
    assert 1600 < b["retry_after_s"] <= 1700
    assert datetime.fromisoformat(b["retry_at"]).tzinfo is not None
    assert r.headers["Retry-After"]


def test_repair_dry_run_returns_503(client):
    assert client.post("/api/import/repair", json={}).status_code == 503


def test_clear_block_route(client):
    _block_now()
    assert _stored()
    assert client.post("/api/ytmusic/clear-block").json() == {"ok": True}
    assert _stored() is None


def test_status_reports_block_without_calling_yt(monkeypatch):
    _block_now()

    class Boom(FakeYT):
        def my_playlists(self):
            raise AssertionError("no YT call while blocked")

    monkeypatch.setattr(auth, "_get_spotify", lambda: FakeSpotify())
    monkeypatch.setattr(auth, "_get_ytmusic", lambda: Boom())
    y = TestClient(app).get("/api/status").json()["ytmusic"]
    assert y["blocked_until"] and y["block_message"].startswith("YouTube Music is temporarily")


def test_status_without_block(monkeypatch):
    monkeypatch.setattr(auth, "_get_spotify", lambda: FakeSpotify())
    monkeypatch.setattr(auth, "_get_ytmusic", lambda: FakeYT())
    y = TestClient(app).get("/api/status").json()["ytmusic"]
    assert y["blocked_until"] is None and y["block_message"] is None


def test_overview_falls_back_to_cached_yt_rows(client, monkeypatch):
    sp = FakeSpotify()
    sp.add_playlist("P1", "Live", [])
    monkeypatch.setattr(imports, "_get_spotify", lambda: sp)
    conn = db.connect()
    catalog.upsert_yt_playlist(conn, "PLX", "Live", "", 0)
    conn.close()
    r = client.get("/api/import/overview")
    assert r.status_code == 200
    body = r.json()
    assert body["warning"]["code"] == "ytmusic_blocked"
    assert [w["code"] for w in body["warnings"]] == ["ytmusic_blocked"]
    assert body["rows"][0]["yt"]["id"] == "PLX"  # cached YT row still used


def test_job_carries_error_code_and_retry_at():
    def fn(report):
        raise YTMusicBlocked(retry_after_s=600)

    jid = jobs.run_job("t", fn)
    for _ in range(100):
        if jobs.get_job(jid).status != "running":
            break
        time.sleep(0.02)
    d = jobs.get_job(jid).to_dict()
    assert d["status"] == "failed" and d["error_code"] == "ytmusic_blocked"
    assert datetime.fromisoformat(d["retry_at"]).tzinfo is not None


# -- graceful stops ----------------------------------------------------------------

class BlockingYT(FakeYT):
    """Raises YTMusicBlocked from the Nth call to ``method`` onwards."""

    def __init__(self, method, nth=1):
        super().__init__()
        self.method, self.nth, self.n = method, nth, 0

    def _gate(self, name):
        if name == self.method:
            self.n += 1
            if self.n >= self.nth:
                raise YTMusicBlocked(retry_after_s=1800)

    def create_playlist(self, title, description=""):
        self._gate("create_playlist")
        return super().create_playlist(title, description)

    def add_items(self, playlist_id, video_ids):
        self._gate("add_items")
        return super().add_items(playlist_id, video_ids)

    def delete_playlist(self, playlist_id):
        self._gate("delete_playlist")
        return super().delete_playlist(playlist_id)

    def clear_playlist(self, playlist_id):
        self._gate("clear_playlist")
        return super().clear_playlist(playlist_id)

    def move_item(self, *a, **k):
        self._gate("move_item")
        return super().move_item(*a, **k)

    def remove_item(self, *a, **k):
        self._gate("remove_item")
        return super().remove_item(*a, **k)


def _two_playlists(yt):
    sp, conn = FakeSpotify(), make_conn()
    sp.add_playlist("A", "Alpha", [sp_track("a1", "One")])
    sp.add_playlist("B", "Beta", [sp_track("b1", "Two")])
    yt.search_results["One Artist"] = [yt_track("v1", "One")]
    yt.search_results["Two Artist"] = [yt_track("v2", "Two")]
    return sp, conn


def test_import_all_stops_on_block_keeps_partial_linked_and_reports_remaining():
    yt = BlockingYT("add_items", nth=1)
    sp, conn = _two_playlists(yt)
    res = overview.import_all(sp, yt, conn, noop)
    assert res["stopped"]["reason"] == "ytmusic_blocked"
    assert res["stopped"]["retry_at"] and res["stopped"]["retry_after_s"] > 0
    assert [r["spotify_playlist_id"] for r in res["remaining"]] == ["A", "B"]
    assert res["failed"] == [] and res["imported"] == []
    # Beta never started: the batch stopped at once.
    assert len(yt.calls_to("create_playlist")) == 1
    link = conn.execute("SELECT yt_playlist_id FROM playlist_links WHERE spotify_playlist_id='A'").fetchone()
    assert link is not None and link["yt_playlist_id"] == "PL1"
    assert overview.overview_row(conn, "A")["status"] == "partial"
    log = [json.loads(r["detail"]) for r in
           conn.execute("SELECT detail FROM operation_log WHERE operation='import.failed'")]
    assert log[0]["stage"] == "add" and log[0]["yt_playlist_id"] == "PL1"
    op = json.loads(conn.execute("SELECT detail FROM operation_log WHERE operation='import.all'"
                                 ).fetchone()["detail"])
    assert op["stopped"] == "ytmusic_blocked" and op["remaining"] == 2


def test_import_all_block_on_second_playlist_keeps_first_imported():
    yt = BlockingYT("create_playlist", nth=2)
    sp, conn = _two_playlists(yt)
    res = overview.import_all(sp, yt, conn, noop)
    assert [i["spotify_playlist_id"] for i in res["imported"]] == ["A"]
    assert [r["spotify_playlist_id"] for r in res["remaining"]] == ["B"]
    assert res["stopped"]["reason"] == "ytmusic_blocked"


def test_resume_execute_stops_on_block_with_remaining():
    yt = BlockingYT("add_items", nth=2)
    sp, conn = FakeSpotify(), make_conn()
    tracks = [sp_track(f"s{i}", f"T{i}") for i in range(3)]
    sp.add_playlist("P", "Gandalf", tracks)
    yt.seed("PL9", "Gandalf", [])
    for i in range(3):
        yt.search_results[f"T{i} Artist"] = [yt_track(f"v{i}", f"T{i}")]
    catalog.upsert_spotify_playlist(conn, sp.playlist("P"))
    catalog.sync_yt_playlists(conn, yt.my_playlists())
    catalog.create_link(conn, "P", "PL9")
    resume.prepare("P", sp, yt, conn, noop)
    res = resume.execute("P", None, yt, conn, noop)
    assert res["stopped"]["reason"] == "ytmusic_blocked"
    assert len(res["added"]) == 1
    assert [r["position"] for r in res["remaining"]] == [1, 2]


def test_wipe_stops_on_block():
    yt = BlockingYT("delete_playlist", nth=2)
    conn = make_conn()
    for pid in ("PL1", "PL2", "PL3"):
        yt.seed(pid, pid, [])
    catalog.sync_yt_playlists(conn, yt.my_playlists())
    res = wiper.wipe(yt, conn, ["PL1", "PL2", "PL3"], "delete", noop)
    assert [d["id"] for d in res["done"]] == ["PL1"]
    assert res["stopped"]["reason"] == "ytmusic_blocked"
    assert [r["id"] for r in res["remaining"]] == ["PL2", "PL3"]
    assert res["failed"] == []


def test_corrector_apply_stops_and_keeps_resumable_state():
    yt = BlockingYT("add_items", nth=1)
    conn = make_conn()
    now = db.now_iso()
    conn.execute("INSERT INTO verification_runs (id, spotify_playlist_id, yt_playlist_id, started_at)"
                 " VALUES ('R','P','PL1',?)", (now,))
    for idx in (0, 1):
        conn.execute("INSERT INTO verification_results (run_id, idx, spotify_position, yt_position,"
                     " classification, reason, data) VALUES ('R',?,?,?,?,?,?)",
                     (idx, idx, None, "missing", "x", json.dumps({"spotify": None, "youtube": None})))
    conn.commit()
    yt.seed("PL1", "x", [])
    res = corrector.apply("R", [{"idx": 0, "video_id": "v1"}, {"idx": 1, "video_id": "v2"}], yt, conn, noop)
    assert res["stopped"]["reason"] == "ytmusic_blocked"
    assert res["applied"] == [] and res["failed"] == []
    assert [r["idx"] for r in res["remaining"]] == [0, 1]
    (c,) = corrector.pending_recovery(conn)
    assert c["status"] == "pending"


def test_repair_apply_stops_on_block():
    yt = BlockingYT("delete_playlist", nth=1)
    conn = make_conn()
    # A linked playlist plus two empty orphan duplicates created earlier.
    yt.seed("PL1", "Alpha", [yt_track("v1", "One")])
    yt.seed("PL2", "Alpha", [])
    yt.seed("PL3", "Alpha", [])
    conn.execute("INSERT INTO spotify_playlists (id, name, track_count) VALUES ('A','Alpha',1)")
    conn.commit()
    catalog.sync_yt_playlists(conn, yt.my_playlists())
    catalog.create_link(conn, "A", "PL1")
    for pid in ("PL2", "PL3"):
        db.log_op(conn, "import.create", {"spotify_playlist_id": "A", "yt_playlist_id": pid, "title": "Alpha"})
    res = repair.apply(yt, conn, noop)
    assert res["stopped"]["reason"] == "ytmusic_blocked"
    assert res["deleted"] == [] and len(res["remaining"]) == 2


# -- pacing ------------------------------------------------------------------------

def test_write_pacing_enforces_minimum_interval(monkeypatch):
    clock = {"t": 100.0}
    slept = []

    def sleep(s):
        slept.append(s)
        clock["t"] += s

    monkeypatch.setattr(ym, "time", SimpleNamespace(monotonic=lambda: clock["t"], sleep=sleep))
    monkeypatch.setattr(ym, "_WRITE_PACE_S", 1.0)
    monkeypatch.setattr(ym, "_last_write", [0.0])

    class C:
        def create_playlist(self, t, d):
            return "PL"

        def add_playlist_items(self, *a, **k):
            return {"status": "STATUS_SUCCEEDED"}

        def search(self, *a, **k):
            return []

    a = _adapter(C())
    a.search_songs("q")          # reads are not paced
    assert slept == []
    a.create_playlist("t", "")   # first write: last_write long ago
    assert slept == []
    clock["t"] += 0.25
    a.add_items("PL", ["a"])     # 0.25 s since create -> waits 0.75
    assert slept == [pytest.approx(0.75)]
    a.add_items("PL", ["b"])     # immediately after -> waits a full second
    assert slept[-1] == pytest.approx(1.0)


def test_pacing_defaults_and_conftest_override():
    import importlib
    src = importlib.import_module("app.adapters.ytmusic")
    assert src._BLOCK_COOLDOWN_S == 1800
    assert ym._WRITE_PACE_S == 0  # conftest zeroes it for the suite
    assert overview._PACE_S == 0
