"""Import robustness: link-after-create, per-item add fallback, persisted
failures, single-flight jobs, job reattach, access-log filter, repair."""
from __future__ import annotations

import json
import logging
import threading

import pytest
from fastapi.testclient import TestClient

from app import db
from app.adapters import ytmusic as ytmusic_mod
from app.adapters.ytmusic import YTMusicAdapter
from app.main import JobPollFilter, app
from app.routers import imports as imports_router
from app.services import catalog, importer, jobs, overview, repair
from tests.fakes import FakeSpotify, FakeYT, make_conn, sp_track, yt_track


def noop(done, total, msg=""):
    pass


def ops(conn, name):
    return [json.loads(r["detail"]) for r in
            conn.execute("SELECT detail FROM operation_log WHERE operation = ? ORDER BY id", (name,))]


def scenario(fail_on=None):
    sp, yt, conn = FakeSpotify(), FakeYT(fail_on=fail_on), make_conn()
    sp.add_playlist("P", "Gandalf", [sp_track("s1", "Alpha"), sp_track("s2", "Beta")])
    yt.search_results["Alpha Artist"] = [yt_track("vA", "Alpha")]
    yt.search_results["Beta Artist"] = [yt_track("vB", "Beta")]
    return sp, yt, conn


# --- 1. link immediately after create -------------------------------------------------

def test_add_failure_leaves_linked_cached_partial_and_rerun_does_not_recreate():
    sp, yt, conn = scenario(fail_on={"add_items": 1})
    res = overview.import_all(sp, yt, conn, noop)
    assert len(res["failed"]) == 1
    assert "Created YT playlist but adding tracks failed" in res["failed"][0]["error"]
    link = conn.execute("SELECT yt_playlist_id FROM playlist_links WHERE spotify_playlist_id='P'").fetchone()
    assert link is not None
    assert conn.execute("SELECT track_count FROM yt_playlists WHERE id = ?",
                        (link["yt_playlist_id"],)).fetchone()["track_count"] == 0
    row = overview.overview_row(conn, "P")
    assert row["status"] == "partial" and row["linked"]

    creates = len(yt.calls_to("create_playlist"))
    res2 = overview.import_all(sp, yt, conn, noop)
    assert len(yt.calls_to("create_playlist")) == creates
    assert res2["imported"] == []


def test_import_failed_is_logged_with_stage_and_yt_id():
    sp, yt, conn = scenario(fail_on={"add_items": 1})
    overview.import_all(sp, yt, conn, noop)
    (d,) = ops(conn, "import.failed")
    assert d["spotify_playlist_id"] == "P" and d["name"] == "Gandalf"
    assert d["stage"] == "add" and d["yt_playlist_id"] == "PL1"
    assert "adding tracks failed" in d["error"]


def test_prepare_failure_is_logged_without_yt_id():
    sp, yt, conn = scenario()
    yt.search_songs = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("search down"))
    overview.import_all(sp, yt, conn, noop)
    (d,) = ops(conn, "import.failed")
    assert d["stage"] == "prepare" and d["yt_playlist_id"] is None and "search down" in d["error"]


def test_rejected_videos_reported_in_skipped_and_alignment_kept():
    sp, yt, conn = scenario()
    yt.reject_videos["vA"] = "video unavailable"
    importer.prepare("P", sp, yt, conn, noop)
    res = importer.execute("P", None, None, yt, conn, noop)
    assert res["added"] == 1
    assert [s["reason"] for s in res["skipped"]] == ["YouTube Music rejected this video: video unavailable"]
    assert yt.order(res["yt_playlist_id"]) == ["vB"]
    m = conn.execute("SELECT youtube_video_id FROM track_mappings WHERE position = 1").fetchone()
    assert m["youtube_video_id"] == "vB"


# --- 2. adapter per-item fallback -----------------------------------------------------

class _Client:
    def __init__(self, bad=(), mode="raise", all_bad=False):
        self.bad, self.mode, self.all_bad = set(bad), mode, all_bad
        self.calls, self.added = [], []

    def add_playlist_items(self, playlistId, videoIds=None, source_playlist=None, duplicates=False):
        self.calls.append(list(videoIds))
        if self.all_bad or self.bad & set(videoIds):
            if self.mode == "raise":
                raise RuntimeError("HTTP 400: bad video\nCookie: SECRETCOOKIE=1")
            return {"status": "STATUS_FAILED", "error": "nope"}
        self.added.extend(videoIds)
        return {"status": "STATUS_SUCCEEDED"}


def adapter(client):
    a = YTMusicAdapter()
    a._client = client
    return a


@pytest.mark.parametrize("mode", ["raise", "status"])
def test_chunk_failure_falls_back_to_single_items_in_order(mode):
    ids = [f"v{i}" for i in range(120)]
    c = _Client(bad={"v60"}, mode=mode)
    failed = adapter(c).add_items("PL", ids)
    assert [f["video_id"] for f in failed] == ["v60"]
    assert c.added == [v for v in ids if v != "v60"]
    assert "SECRETCOOKIE" not in failed[0]["reason"] and "Cookie" not in failed[0]["reason"]
    assert "bad video" in failed[0]["reason"] or "nope" in failed[0]["reason"]


def test_all_items_failing_raises_with_reason():
    with pytest.raises(RuntimeError) as ei:
        adapter(_Client(all_bad=True)).add_items("PL", ["a", "b"])
    assert "bad video" in str(ei.value) and "SECRET" not in str(ei.value)


def test_sanitizer_drops_credential_lines_and_truncates():
    out = ytmusic_mod._sanitize_reason("boom\nAuthorization: Bearer xyz\n" + "x" * 1000)
    assert "xyz" not in out and "Authorization" not in out and len(out) <= 300


# --- 3/4/5. jobs ------------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    jobs._jobs.clear()
    monkeypatch.setattr(imports_router, "_ytmusic", FakeYT())
    monkeypatch.setattr(imports_router, "_spotify", FakeSpotify())
    yield TestClient(app)
    jobs._jobs.clear()


def test_single_flight_blocks_second_exclusive_job_but_not_readonly():
    jobs._jobs.clear()
    gate = threading.Event()
    first = jobs.run_job("import.all", lambda report: (report(1, 2, "Importing X"), gate.wait(5))[1])
    try:
        with pytest.raises(jobs.JobRunning) as ei:
            jobs.run_job("ytmusic_wipe", lambda r: None)
        assert ei.value.job_id == first and "import.all (Importing X)" in str(ei.value)
        jobs.run_job("verify", lambda r: None)  # read-only: allowed
    finally:
        gate.set()
    jobs._jobs[first]  # still registered
    for _ in range(100):
        if jobs.get_job(first).status != "running":
            break
        threading.Event().wait(0.02)
    jobs.run_job("import.execute", lambda r: None)  # free again


def test_http_409_payload_and_active_listing(client):
    gate = threading.Event()
    first = jobs.run_job("import.all", lambda report: (report(1, 3, "Importing Z"), gate.wait(5))[1])
    try:
        r = client.post("/api/import/execute", json={"spotify_playlist_id": "P"})
        assert r.status_code == 409
        body = r.json()
        assert body["code"] == "job_running" and body["job_id"] == first
        assert body["detail"] == "Another operation is already running: import.all (Importing Z)"

        act = client.get("/api/jobs?active=1").json()
        assert [j["id"] for j in act] == [first]
        assert act[0] == client.get(f"/api/jobs/{first}").json()
    finally:
        gate.set()


def test_active_jobs_newest_first_and_excludes_finished():
    jobs._jobs.clear()
    gate = threading.Event()
    a = jobs.run_job("verify", lambda r: gate.wait(5))
    b = jobs.run_job("import.prepare", lambda r: gate.wait(5))
    done = jobs.run_job("verify", lambda r: 1)
    for _ in range(100):
        if jobs.get_job(done).status == "done":
            break
        threading.Event().wait(0.02)
    try:
        assert [j["id"] for j in jobs.active_jobs()] == [b, a]
    finally:
        gate.set()


def test_failed_job_is_logged():
    jobs._jobs.clear()

    def boom(report):
        raise RuntimeError("kaboom")

    jid = jobs.run_job("import.prepare", boom)
    for _ in range(100):
        if jobs.get_job(jid).status == "failed":
            break
        threading.Event().wait(0.02)
    threading.Event().wait(0.1)
    conn = db.connect()
    try:
        (d,) = ops(conn, "job.failed")
    finally:
        conn.close()
    assert d["kind"] == "import.prepare" and d["error"] == "kaboom"


# --- 6. access log filter -------------------------------------------------------------

def _rec(method, path, status):
    return logging.LogRecord("uvicorn.access", logging.INFO, "", 0,
                             '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:1", method, path, "1.1", status), None)


def test_access_log_filter():
    f = JobPollFilter()
    assert f.filter(_rec("GET", "/api/jobs/abc", 200)) is False
    assert f.filter(_rec("GET", "/api/jobs?active=1", 200)) is False
    assert f.filter(_rec("GET", "/api/jobs/abc", 404)) is True
    assert f.filter(_rec("GET", "/api/jobs/abc", 500)) is True
    assert f.filter(_rec("POST", "/api/jobs/abc/cancel", 200)) is True
    assert f.filter(_rec("GET", "/api/import/overview", 200)) is True
    assert any(isinstance(x, JobPollFilter) for x in logging.getLogger("uvicorn.access").filters)


# --- 7. repair ------------------------------------------------------------------------

def repair_setup():
    conn, yt = make_conn(), FakeYT()
    for sid, name in (("A", "Alpha"), ("B", "Bravo"), ("C", "Charlie"), ("D", "Delta")):
        conn.execute("INSERT INTO spotify_playlists (id, name, track_count) VALUES (?,?,?)", (sid, name, 2))

    def create(sid, yid, tracks):
        yt.seed(yid, "T-" + sid, [yt_track(v, v) for v in tracks])
        db.log_op(conn, "import.create", {"spotify_playlist_id": sid, "yt_playlist_id": yid, "title": "T-" + sid})

    # A: three orphans; best has 2 tracks, one empty, one non-empty (1)
    create("A", "A1", [])
    create("A", "A2", ["x", "y"])
    create("A", "A3", ["z"])
    # B: already linked; empty orphan + non-empty orphan
    yt.seed("BL", "Bravo", [yt_track("p", "p"), yt_track("q", "q")])
    catalog.create_link(conn, "B", "BL")
    create("B", "B1", [])
    create("B", "B2", ["m"])
    # C: two empty orphans -> oldest linked, other deleted
    create("C", "C1", [])
    create("C", "C2", [])
    # D: orphan whose YT playlist no longer exists
    db.log_op(conn, "import.create", {"spotify_playlist_id": "D", "yt_playlist_id": "GONE", "title": "x"})
    return conn, yt


def ids(lst):
    return sorted(e["yt_playlist_id"] for e in lst)


def test_repair_classification_and_dry_run_mutates_nothing():
    conn, yt = repair_setup()
    p = repair.plan(yt, conn)
    assert ids(p["link"]) == ["A2", "C1"]
    assert ids(p["delete_duplicate"]) == ["A1", "B1", "C2"]
    assert ids(p["review"]) == ["A3", "B2"]
    assert all(e["yt_track_count"] > 0 for e in p["review"])
    assert next(e for e in p["link"] if e["yt_playlist_id"] == "A2")["yt_track_count"] == 2
    assert yt.mutations == []
    assert conn.execute("SELECT COUNT(*) FROM playlist_links").fetchone()[0] == 1


def test_repair_apply_only_links_and_deletes_empty_duplicates():
    conn, yt = repair_setup()
    res = repair.apply(yt, conn, noop)
    assert res["errors"] == []
    deleted = sorted(c["playlist_id"] for c in yt.calls_to("delete_playlist"))
    assert deleted == ["A1", "B1", "C2"]
    assert {n for n, _ in yt.mutations} == {"delete_playlist"}
    links = {r["spotify_playlist_id"]: r["yt_playlist_id"]
             for r in conn.execute("SELECT * FROM playlist_links")}
    assert links == {"A": "A2", "B": "BL", "C": "C1"}
    # non-empty duplicates survive remotely and are not linked
    assert "A3" in yt._pl and "B2" in yt._pl
    assert not conn.execute("SELECT 1 FROM yt_playlists WHERE id IN ('A1','B1','C2')").fetchall()
    assert len(ops(conn, "import.repair.link")) == 2 and len(ops(conn, "import.repair.delete")) == 3
    # idempotent: second plan finds only the review items
    p2 = repair.plan(yt, conn)
    assert p2["link"] == [] and p2["delete_duplicate"] == [] and ids(p2["review"]) == ["A3", "B2"]


# --- selected playlists only ----------------------------------------------------------

def _three_playlists():
    sp, yt, conn = FakeSpotify(), FakeYT(), make_conn()
    sp.add_playlist("P1", "One", [sp_track("s1", "Alpha")])
    sp.add_playlist("P2", "Two", [sp_track("s2", "Beta")])
    sp.add_playlist("P3", "Three", [sp_track("s1", "Alpha")], owner_id="someone", owner="Them")
    yt.search_results["Alpha Artist"] = [yt_track("vA", "Alpha")]
    yt.search_results["Beta Artist"] = [yt_track("vB", "Beta")]
    return sp, yt, conn


def test_import_selected_only_imports_chosen_playlists():
    sp, yt, conn = _three_playlists()
    res = overview.import_all(sp, yt, conn, noop, spotify_playlist_ids=["P2"])
    assert [r["spotify_playlist_id"] for r in res["imported"]] == ["P2"]
    assert len(yt.calls_to("create_playlist")) == 1
    # unselected playlists are not reported as skipped
    assert res["skipped"] == []
    assert overview.overview_row(conn, "P1")["status"] == "not_imported"


def test_import_selected_includes_someone_elses_playlist_when_chosen():
    sp, yt, conn = _three_playlists()
    res = overview.import_all(sp, yt, conn, noop, spotify_playlist_ids=["P1", "P3"])
    assert sorted(r["spotify_playlist_id"] for r in res["imported"]) == ["P1", "P3"]


def test_import_selected_never_reimports_imported_playlist():
    sp, yt, conn = _three_playlists()
    overview.import_all(sp, yt, conn, noop, spotify_playlist_ids=["P1"])
    creates = len(yt.calls_to("create_playlist"))
    res = overview.import_all(sp, yt, conn, noop, spotify_playlist_ids=["P1"])
    assert res["imported"] == [] and len(yt.calls_to("create_playlist")) == creates
    assert [s["spotify_playlist_id"] for s in res["skipped"]] == ["P1"]


def test_import_selected_via_api(monkeypatch):
    sp, yt, conn = _three_playlists()
    seen = {}

    def fake_import_all(*a, **k):
        seen.update(k)
        return {"imported": [], "failed": [], "skipped": [], "resumed": []}
    monkeypatch.setattr(overview, "import_all", fake_import_all)
    monkeypatch.setattr(imports_router, "_get_spotify", lambda: sp)
    monkeypatch.setattr(imports_router, "_get_ytmusic", lambda: yt)
    monkeypatch.setattr(db, "connect", lambda: conn)
    client = TestClient(app)
    job_id = client.post("/api/import/all", json={"spotify_playlist_ids": ["P2"]}).json()["job_id"]
    for _ in range(200):
        if client.get(f"/api/jobs/{job_id}").json()["status"] != "running":
            break
        threading.Event().wait(0.01)
    assert seen["spotify_playlist_ids"] == ["P2"]


def test_import_reports_matched_and_not_added_tracks():
    sp, yt, conn = FakeSpotify(), FakeYT(), make_conn()
    sp.add_playlist("P", "Mix", [sp_track("s1", "Alpha"), sp_track("s2", "Nowhere")])
    yt.search_results["Alpha Artist"] = [yt_track("vA", "Alpha")]
    res = overview.import_all(sp, yt, conn, noop)
    (imp,) = res["imported"]
    (m,) = imp["matched"]
    assert m["spotify_title"] == "Alpha" and m["spotify_artists"] == ["Artist"]
    assert m["youtube_title"] == "Alpha" and m["video_id"] == "vA" and m["status"] == "strong_match"
    assert [n["spotify_title"] for n in imp["not_added"]] == ["Nowhere"]


# --- live per-track feed --------------------------------------------------------------

def test_import_all_emits_checking_and_result_events_per_track():
    sp, yt, conn = FakeSpotify(), FakeYT(), make_conn()
    sp.add_playlist("P", "Mix", [sp_track("s1", "Alpha"), sp_track("s2", "Nowhere")])
    yt.search_results["Alpha Artist"] = [yt_track("vA", "Alpha")]
    events = []
    overview.import_all(sp, yt, conn, noop, on_track=events.append)
    assert [(e["phase"], e["spotify_title"]) for e in events] == [
        ("checking", "Alpha"), ("result", "Alpha"), ("checking", "Nowhere"), ("result", "Nowhere")]
    assert all(e["playlist_name"] == "Mix" and e["playlist_id"] == "P" for e in events)
    alpha, nowhere = events[1], events[3]
    assert alpha["outcome"] == "matched" and alpha["youtube_title"] == "Alpha" and alpha["video_id"] == "vA"
    assert nowhere["outcome"] == "not_found" and nowhere["video_id"] is None
    assert (alpha["n"], alpha["total"]) == (1, 2)


def test_job_track_feed_keeps_current_recent_and_counts():
    seen = {}
    gate = threading.Event()

    def fn(report):
        report(0, 2, "Importing Mix (1/1)")
        jobs.track_event({"phase": "checking", "spotify_title": "A"})
        seen["checking"] = jobs.get_job(jobs._local.job_id).to_dict()["progress"]
        jobs.track_event({"phase": "result", "spotify_title": "A", "outcome": "matched"})
        jobs.track_event({"phase": "result", "spotify_title": "B", "outcome": "not_found"})
        report(1, 2, "still going")
        gate.wait(2)
        return {}

    job_id = jobs.run_job("test.feed", fn, exclusive=False)
    for _ in range(200):
        if "checking" in seen and jobs.get_job(job_id).progress.get("message") == "still going":
            break
        threading.Event().wait(0.01)
    assert seen["checking"]["current"]["spotify_title"] == "A"
    p = jobs.get_job(job_id).to_dict()["progress"]
    gate.set()
    assert p["current"] is None
    assert [e["spotify_title"] for e in p["recent"]] == ["B", "A"]   # newest first
    assert p["counts"] == {"matched": 1, "not_found": 1}
    assert (p["done"], p["total"]) == (1, 2)                         # report keeps the feed
