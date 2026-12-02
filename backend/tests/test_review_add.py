"""Review-mode background add: approve -> serial worker via resume.execute."""
from __future__ import annotations

import pytest

from app.adapters.ytmusic import YTMusicBlocked
from app.services import jobs, review_add
from tests.fakes import FakeSpotify, FakeYT, make_conn, sp_track, yt_track
from app.services import resume


def noop(done, total, msg=""):
    pass


class KeepOpen:
    """Connection proxy whose close() is a no-op (the worker closes its conn)."""

    def __init__(self, conn):
        self._c = conn

    def __getattr__(self, n):
        return getattr(self._c, n)

    def close(self):
        pass

    def __enter__(self):
        return self._c.__enter__()

    def __exit__(self, *a):
        return self._c.__exit__(*a)


class SyncStarter:
    def __init__(self):
        self.calls = 0

    def __call__(self, kind, fn):
        for j in jobs._jobs.values():
            if j.exclusive and j.status == "running":
                raise jobs.JobRunning(j.kind, j.id, "busy")
        self.calls += 1
        fn(noop)
        return "job1"


class DeferredStarter:
    def __init__(self):
        self.fns = []

    def __call__(self, kind, fn):
        self.fns.append(fn)
        return "job1"


@pytest.fixture(autouse=True)
def clean():
    review_add.reset()
    yield
    review_add.reset()
    for k in [k for k, j in jobs._jobs.items() if j.id == "fake-busy"]:
        del jobs._jobs[k]


def build(yt_letters="ACE", sp_letters="ABCDE", searchable="BD", planned=True):
    sp = FakeSpotify()
    sp.add_playlist("P", "L", [sp_track(f"s{l}", l) for l in sp_letters])
    yt = FakeYT()
    if yt_letters:
        yt.seed("Y", "L", [yt_track(f"v{l}", l) for l in yt_letters])
    for l in searchable:
        yt.search_results[f"{l} Artist"] = [yt_track(f"v{l}", l)]
    conn = make_conn()
    if planned:
        resume.prepare("P", sp, yt, conn, noop)
    return yt, conn


def mid(conn, pos):
    return conn.execute("SELECT id FROM track_mappings WHERE spotify_playlist_id='P' AND position=?",
                        (pos,)).fetchone()["id"]


def do_approve(conn, yt, pos, vid, starter):
    return review_add.approve(conn, mid(conn, pos), vid, yt, lambda: KeepOpen(conn), starter)


def test_approve_adds_in_position():
    yt, conn = build()
    st = SyncStarter()
    res = do_approve(conn, yt, 1, "vB", st)
    assert res["add"] == "scheduled" and res["mapping"]["position"] == 1
    assert yt.order("Y") == ["vA", "vB", "vC", "vE"]
    s = review_add.status("P", conn)
    assert not s["running"] and [a["position"] for a in s["added"]] == [1]


def test_two_approvals_one_worker_serial_in_order_no_dupes():
    yt, conn = build()
    st = DeferredStarter()
    r1 = do_approve(conn, yt, 3, "vD", st)
    r2 = do_approve(conn, yt, 1, "vB", st)
    assert r1["add"] == r2["add"] == "scheduled" and r2["queue_length"] == 2
    assert len(st.fns) == 1                       # second approval joined the running worker
    assert review_add.status("P", conn)["queued"] == [1, 3]
    st.fns[0](noop)
    assert yt.order("Y") == ["vA", "vB", "vC", "vD", "vE"]
    assert [kw["video_ids"] for kw in yt.calls_to("add_items")] == [["vB"], ["vD"]]
    s = review_add.status("P", conn)
    assert not s["running"] and s["queued"] == [] and len(s["added"]) == 2


def test_arrival_during_run_is_drained_by_same_worker():
    yt, conn = build()
    st = DeferredStarter()
    do_approve(conn, yt, 1, "vB", st)
    orig = yt.add_items

    def add_and_enqueue(pid, vids):
        out = orig(pid, vids)
        if vids == ["vB"] and not getattr(yt, "_done", False):
            yt._done = True
            do_approve(conn, yt, 3, "vD", st)
        return out

    yt.add_items = add_and_enqueue
    st.fns[0](noop)
    assert len(st.fns) == 1
    assert yt.order("Y") == ["vA", "vB", "vC", "vD", "vE"]


def test_blocked_by_other_job_keeps_proposal():
    yt, conn = build()
    jobs._jobs["fake-busy"] = jobs.Job(id="fake-busy", kind="import.repair", exclusive=True)
    res = do_approve(conn, yt, 1, "vB", SyncStarter())
    assert res["add"] == "blocked_by_job" and res["kind"] == "import.repair"
    assert yt.mutations == []
    row = conn.execute("SELECT proposed_video_id FROM track_mappings WHERE id=?", (mid(conn, 1),)).fetchone()
    assert row["proposed_video_id"] == "vB"
    s = review_add.status("P", conn)
    assert not s["running"] and s["pending"] == [1] and s["blocked"]["kind"] == "import.repair"


def test_no_counterpart_queued_until_import():
    yt, conn = build(yt_letters="", planned=False)
    # candidates are needed for manual_select; seed a mapping directly
    import json
    conn.execute(
        "INSERT INTO track_mappings (id, spotify_playlist_id, position, spotify_track_id, spotify_title,"
        " spotify_artists, status, candidates) VALUES ('m1','P',1,'sB','B','[]','unverified',?)",
        (json.dumps([{"video_id": "vB", "title": "B", "artists": [], "duration_ms": 1, "classification": "verified"}]),))
    conn.commit()
    st = SyncStarter()
    res = review_add.approve(conn, "m1", "vB", yt, lambda: KeepOpen(conn), st)
    assert res["add"] == "queued_until_import" and st.calls == 0
    assert yt.mutations == []


def test_worker_stops_on_blocked_with_pending():
    yt, conn = build()

    def blocked(pid, vids):
        raise YTMusicBlocked("blocked")

    yt.add_items = blocked
    st = SyncStarter()
    res = do_approve(conn, yt, 1, "vB", st)
    assert res["add"] == "scheduled"
    s = review_add.status("P", conn)
    assert not s["running"] and s["stopped"]["reason"] == "ytmusic_blocked"
    assert s["pending"] == [1] and s["added"] == []
    assert yt.order("Y") == ["vA", "vC", "vE"]
    # proposal persisted; a later approval starts a fresh worker that retries
    yt.add_items = FakeYT.add_items.__get__(yt)
    do_approve(conn, yt, 3, "vD", st)
    assert yt.order("Y") == ["vA", "vB", "vC", "vD", "vE"]


# ---- persistence / restart -------------------------------------------------

def rows(conn):
    return {r["position"]: r["state"] for r in conn.execute(
        "SELECT position, state FROM review_add_queue WHERE spotify_playlist_id='P'")}


def test_status_shape_has_pending_count():
    yt, conn = build()
    s = review_add.status("P", conn)
    assert set(s) >= {"running", "job_id", "queued", "pending", "pending_count", "added", "failed",
                      "skipped", "stopped", "blocked"}
    assert s["pending_count"] == 0


def test_queue_survives_restart_and_startup_drains():
    yt, conn = build()
    st = DeferredStarter()
    do_approve(conn, yt, 1, "vB", st)
    do_approve(conn, yt, 3, "vD", st)
    assert rows(conn) == {1: "queued", 3: "queued"}
    review_add.reset()                      # "restart": worker never ran, memory gone
    s = review_add.status("P", conn)
    assert s["pending"] == [1, 3] and not s["running"] and s["pending_count"] == 2
    st2 = SyncStarter()
    out = review_add.resume_all(conn, yt, lambda: KeepOpen(conn), st2)
    assert out["started"] == ["P"]
    assert yt.order("Y") == ["vA", "vB", "vC", "vD", "vE"]
    assert rows(conn) == {1: "added", 3: "added"}
    s = review_add.status("P", conn)
    assert [a["position"] for a in s["added"]] == [1, 3] and s["pending"] == []


def test_pending_after_block_retried_on_startup_not_while_blocked(monkeypatch):
    from app.adapters import ytmusic
    yt, conn = build()

    def blocked(pid, vids):
        raise YTMusicBlocked("blocked")

    real = yt.add_items
    yt.add_items = blocked
    do_approve(conn, yt, 1, "vB", SyncStarter())
    assert rows(conn) == {1: "pending"}
    yt.add_items = real
    review_add.reset()
    monkeypatch.setattr(yt, "is_authenticated", lambda: True)
    monkeypatch.setattr(ytmusic, "current_block", lambda: YTMusicBlocked("x"))
    st = SyncStarter()
    out = review_add.resume_all(conn, yt, lambda: KeepOpen(conn), st)
    assert out["started"] == [] and out["left_pending"] == ["P"] and st.calls == 0
    assert rows(conn) == {1: "pending"}
    monkeypatch.setattr(ytmusic, "current_block", lambda: None)
    out = review_add.resume_all(conn, yt, lambda: KeepOpen(conn), st)
    assert out["started"] == ["P"] and rows(conn) == {1: "added"}
    assert yt.order("Y") == ["vA", "vB", "vC", "vE"]


def test_not_started_when_not_connected_or_job_running(monkeypatch):
    from app.adapters import ytmusic
    yt, conn = build()
    do_approve(conn, yt, 1, "vB", DeferredStarter())
    review_add.reset()
    monkeypatch.setattr(ytmusic, "current_block", lambda: None)
    monkeypatch.setattr(yt, "is_authenticated", lambda: False)
    st = SyncStarter()
    assert review_add.resume_all(conn, yt, lambda: KeepOpen(conn), st)["left_pending"] == ["P"]
    monkeypatch.setattr(yt, "is_authenticated", lambda: True)
    jobs._jobs["fake-busy"] = jobs.Job(id="fake-busy", kind="import.repair", exclusive=True)
    assert review_add.resume_all(conn, yt, lambda: KeepOpen(conn), st)["left_pending"] == ["P"]
    assert rows(conn) == {1: "queued"} or rows(conn) == {1: "pending"}


def test_reapprove_replaces_row():
    yt, conn = build()
    st = DeferredStarter()
    do_approve(conn, yt, 1, "vB", st)
    do_approve(conn, yt, 1, "vB", st)
    n = conn.execute("SELECT COUNT(*) FROM review_add_queue").fetchone()[0]
    assert n == 1 and review_add.status("P", conn)["queued"] == [1]


def test_prune_old_terminal_rows():
    yt, conn = build()
    do_approve(conn, yt, 1, "vB", SyncStarter())
    conn.execute("UPDATE review_add_queue SET updated_at='2020-01-01T00:00:00+00:00'")
    review_add.resume_all(conn, yt, lambda: KeepOpen(conn), SyncStarter())
    assert conn.execute("SELECT COUNT(*) FROM review_add_queue").fetchone()[0] == 0


def test_interrupted_add_is_repositioned(monkeypatch):
    from app.adapters import ytmusic
    yt, conn = build()
    do_approve(conn, yt, 1, "vB", DeferredStarter())
    # add done, move not done: vB sits at the end; row was mid-add at crash
    yt.add_items("Y", ["vB"])
    assert yt.order("Y") == ["vA", "vC", "vE", "vB"]
    conn.execute("UPDATE review_add_queue SET state='adding'")
    conn.commit()
    review_add.reset()
    monkeypatch.setattr(yt, "is_authenticated", lambda: True)
    monkeypatch.setattr(ytmusic, "current_block", lambda: None)
    review_add.resume_all(conn, yt, lambda: KeepOpen(conn), SyncStarter())
    assert yt.order("Y") == ["vA", "vB", "vC", "vE"]
    assert len(yt.calls_to("move_item")) == 1
    assert yt.calls_to("add_items")[-1]["video_ids"] == ["vB"] and len(yt.calls_to("add_items")) == 1
    assert rows(conn)[1] in ("skipped", "added")
    assert conn.execute("SELECT 1 FROM operation_log WHERE operation='import.review.reposition'").fetchone()


def test_migration_creates_table_on_old_db(tmp_path, monkeypatch):
    import sqlite3
    from app import config, db
    path = tmp_path / "old.sqlite3"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    c.commit()
    c.close()
    monkeypatch.setattr(config, "DB_PATH", path)
    conn = db.connect()
    assert conn.execute("SELECT COUNT(*) FROM review_add_queue").fetchone()[0] == 0
    conn.close()
