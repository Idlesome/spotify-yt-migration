"""Corrector tests: safe add-first sequence, failure handling, recovery."""
from __future__ import annotations

from app import db
from app.services import corrector, verifier
from tests.fakes import FakeSpotify, FakeYT, expect, make_conn, sp_track, yt_track


def noop(done, total, msg=""):
    pass


def scenario(fail_on=None):
    """Spotify A,B,C ; YT has A, wrong-B ('B Live'), C, plus unrelated U and duplicate A."""
    sp = FakeSpotify()
    sp.add_playlist("P", "L", [sp_track("s1", "A"), sp_track("s2", "B"), sp_track("s3", "C")])
    yt = FakeYT(fail_on=fail_on)
    yt.seed("Y", "YL", [yt_track("vA", "A"), yt_track("vBx", "B Live"), yt_track("vC", "C"),
                        yt_track("vU", "Unrelated", ("Zed",))])
    yt.known["vB"] = yt_track("vB", "B")
    conn = make_conn()
    expect(conn, "P", 1, "B", "vBx")
    rep = verifier.verify("P", "Y", sp, yt, conn, noop)
    return sp, yt, conn, rep


def idx_of(rep, sp_pos):
    return next(r["idx"] for r in rep["results"] if r["spotify_position"] == sp_pos)


def corr_rows(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM corrections ORDER BY created_at")]


def test_add_before_remove_and_order_preserved():
    _, yt, conn, rep = scenario()
    run_id = rep["run"]["id"]
    i = idx_of(rep, 1)
    out = corrector.apply(run_id, [{"idx": i, "video_id": "vB"}], yt, conn, noop)
    assert out["failed"] == [] and len(out["applied"]) == 1
    names = [n for n, _ in yt.mutations]
    assert names == ["add_items", "move_item", "remove_item"]
    assert yt.order("Y") == ["vA", "vB", "vC", "vU"]
    assert corr_rows(conn)[0]["status"] == "verified"
    # re-verify shows corrected entry as strong_match
    sp = FakeSpotify()
    sp.add_playlist("P", "L", [sp_track("s1", "A"), sp_track("s2", "B"), sp_track("s3", "C")])
    r2 = verifier.verify("P", "Y", sp, yt, conn, noop)
    assert [r["classification"] for r in r2["results"][:3]] == ["strong_match"] * 3
    assert r2["summary"]["extra"] == 1  # unrelated untouched


def test_remove_failure_keeps_old_and_continues():
    sp = FakeSpotify()
    sp.add_playlist("P", "L", [sp_track("s1", "A"), sp_track("s2", "B"), sp_track("s3", "C")])
    yt = FakeYT(fail_on={"remove_item": 1})
    yt.seed("Y", "YL", [yt_track("vAx", "A Live"), yt_track("vBx", "B Live"), yt_track("vC", "C")])
    yt.known.update({"vA": yt_track("vA", "A"), "vB": yt_track("vB", "B")})
    conn = make_conn()
    expect(conn, "P", 0, "A", "vAx")
    expect(conn, "P", 1, "B", "vBx")
    rep = verifier.verify("P", "Y", sp, yt, conn, noop)
    items = [{"idx": idx_of(rep, 0), "video_id": "vA"}, {"idx": idx_of(rep, 1), "video_id": "vB"}]
    out = corrector.apply(rep["run"]["id"], items, yt, conn, noop)
    assert len(out["failed"]) == 1 and len(out["applied"]) == 1
    assert "vAx" in yt.order("Y")           # old entry still present
    assert "vBx" not in yt.order("Y")       # second item continued
    statuses = [c["status"] for c in corr_rows(conn)]
    assert statuses == ["failed", "verified"]
    assert corrector.pending_recovery(conn) == []


def test_add_failure_removes_nothing():
    _, yt, conn, rep = scenario(fail_on={"add_items": 1})
    out = corrector.apply(rep["run"]["id"], [{"idx": idx_of(rep, 1), "video_id": "vB"}], yt, conn, noop)
    assert len(out["failed"]) == 1
    assert [n for n, _ in yt.mutations] == ["add_items"]
    assert yt.order("Y") == ["vA", "vBx", "vC", "vU"]
    assert corr_rows(conn)[0]["status"] == "failed"


def test_recovery_resumes_from_added_without_duplicate_add():
    _, yt, conn, rep = scenario()
    run_id, i = rep["run"]["id"], idx_of(rep, 1)
    # Simulate crash after add: replacement exists, correction row left in 'added'.
    yt.add_items("Y", ["vB"])
    new_sv = yt.svids("Y")[-1]
    old = yt._pl["Y"]["items"][1]
    now = db.now_iso()
    conn.execute(
        "INSERT INTO corrections (id, yt_playlist_id, run_id, result_idx, old_video_id, old_set_video_id,"
        " new_video_id, new_set_video_id, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("c1", "Y", run_id, i, old["video_id"], old["set_video_id"], "vB", new_sv, "added", now, now))
    conn.commit()
    assert [c["id"] for c in corrector.pending_recovery(conn)] == ["c1"]
    out = corrector.apply(run_id, [{"idx": i, "video_id": "vB"}], yt, conn, noop)
    assert out["failed"] == []
    assert len(yt.calls_to("add_items")) == 1       # only the simulated pre-crash add
    assert yt.order("Y") == ["vA", "vB", "vC", "vU"]
    assert corr_rows(conn)[0]["status"] == "verified" and len(corr_rows(conn)) == 1
    assert corrector.pending_recovery(conn) == []


def test_missing_inserted_before_next_paired_and_append_at_end():
    sp = FakeSpotify()
    sp.add_playlist("P", "L", [sp_track("s1", "A"), sp_track("s2", "B"), sp_track("s3", "C")])
    yt = FakeYT()
    yt.seed("Y", "YL", [yt_track("vA", "A"), yt_track("vC", "C"), yt_track("vU", "U", ("Z",))])
    yt.known["vB"] = yt_track("vB", "B")
    conn = make_conn()
    rep = verifier.verify("P", "Y", sp, yt, conn, noop)
    out = corrector.apply(rep["run"]["id"], [{"idx": idx_of(rep, 1), "video_id": "vB"}], yt, conn, noop)
    assert out["failed"] == []
    assert yt.order("Y") == ["vA", "vB", "vC", "vU"]
    assert "remove_item" not in [n for n, _ in yt.mutations]

    # Missing last track -> stays appended at end.
    sp2 = FakeSpotify()
    sp2.add_playlist("P2", "L", [sp_track("s1", "A"), sp_track("s9", "Z9")])
    yt2 = FakeYT()
    yt2.seed("Y2", "YL", [yt_track("vA", "A")])
    yt2.known["vZ"] = yt_track("vZ", "Z9")
    conn2 = make_conn()
    rep2 = verifier.verify("P2", "Y2", sp2, yt2, conn2, noop)
    corrector.apply(rep2["run"]["id"], [{"idx": idx_of(rep2, 1), "video_id": "vZ"}], yt2, conn2, noop)
    assert yt2.order("Y2") == ["vA", "vZ"]


def test_search_replacements_stores_candidates():
    _, yt, conn, rep = scenario()
    yt.search_results["B Artist"] = [yt_track("vB", "B"), yt_track("vB2", "B Remix")]
    c = corrector.search_replacements(rep["run"]["id"], idx_of(rep, 1), yt, conn)
    assert [x["video_id"] for x in c] == ["vB", "vB2"]
    assert c[0]["classification"] == "strong_match"
    assert conn.execute("SELECT candidates FROM track_mappings").fetchone()[0]
