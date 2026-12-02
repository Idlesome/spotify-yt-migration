"""Additive "Continue import" (resume) tests: plan, execute, invariants."""
from __future__ import annotations

import pytest

from app.services import importer, overview, resume
from tests.fakes import FakeSpotify, FakeYT, expect, make_conn, sp_track, yt_track


def noop(done, total, msg=""):
    pass


LETTERS = "ABCDE"


def sp_tracks(letters=LETTERS):
    return [sp_track(f"s{l}", l) for l in letters]


def build(yt_letters="ACE", fail_on=None, searchable="BD", sp_letters=LETTERS):
    sp = FakeSpotify()
    sp.add_playlist("P", "L", sp_tracks(sp_letters))
    yt = FakeYT(fail_on=fail_on)
    yt.seed("Y", "L", [yt_track(f"v{l}", l) for l in yt_letters])
    for l in searchable:
        yt.search_results[f"{l} Artist"] = [yt_track(f"v{l}", l)]
    return sp, yt, make_conn()


def assert_additive(yt, pre_svids, pid="Y"):
    names = [n for n, _ in yt.mutations]
    assert set(names) <= {"add_items", "move_item"}
    for forbidden in ("remove_item", "delete_playlist", "clear_playlist", "create_playlist"):
        assert forbidden not in names
    for kw in yt.calls_to("move_item"):
        assert kw["set_video_id"] not in pre_svids      # only entries added during the resume
    for kw in yt.calls_to("add_items"):
        assert kw["playlist_id"] == pid and len(kw["video_ids"]) == 1
    now = yt.svids(pid)
    assert [s for s in now if s in pre_svids] == [s for s in pre_svids if s in now] == pre_svids


def test_plan_classifies_and_searches_only_missing():
    sp, yt, conn = build(yt_letters=["A", "Cx", "E"])
    yt._pl["Y"]["items"][1]["video_id"] = "vCx"
    yt._pl["Y"]["items"][1]["track"] = yt_track("vCx", "C Live")
    expect(conn, "P", 2, "C", "vCx")          # importer had placed vCx for C -> paired, but a mismatch
    plan = resume.prepare("P", sp, yt, conn, noop)
    assert plan["yt_playlist_id"] == "Y" and plan["present"] == 2
    assert [(n["position"], n["classification"]) for n in plan["needs_correct"]] == [(2, "mismatch")]
    assert plan["needs_correct"][0]["spotify_title"] == "C" and plan["needs_correct"][0]["reason"]
    assert [m["position"] for m in plan["to_add"]] == [1, 3]
    assert [m["proposed"]["video_id"] for m in plan["to_add"]] == ["vB", "vD"]
    assert plan["unmatched"] == []
    assert sorted(q["query"] for q in yt.calls_to("search_songs")) == ["B Artist", "D Artist"]
    assert yt.mutations == []                  # planning is read-only
    # last plan is retrievable
    assert resume.last_plan(conn, "P")["present"] == 2
    assert resume.last_plan(conn, "other") is None


def test_unmatched_reported_never_substituted():
    sp, yt, conn = build(searchable="B")          # D has no results
    plan = resume.prepare("P", sp, yt, conn, noop)
    assert [m["position"] for m in plan["to_add"]] == [1]
    assert [m["position"] for m in plan["unmatched"]] == [3]
    pre = yt.svids("Y")
    res = resume.execute("P", None, yt, conn, noop)
    assert [a["position"] for a in res["added"]] == [1]
    assert [s["position"] for s in res["skipped"]] == [3]
    assert yt.order("Y") == ["vA", "vB", "vC", "vE"]
    assert_additive(yt, pre)
    # explicit position selection
    sp2, yt2, conn2 = build()
    resume.prepare("P", sp2, yt2, conn2, noop)
    res2 = resume.execute("P", [1, 0, 9], yt2, conn2, noop)
    assert [a["position"] for a in res2["added"]] == [1]
    reasons = {s["position"]: s["reason"] for s in res2["skipped"]}
    assert reasons[0] == "already present on YT" and reasons[3] == "not selected" and 9 in reasons
    assert yt2.order("Y") == ["vA", "vB", "vC", "vE"]


def test_manual_pick_preserved_and_not_researched():
    sp, yt, conn = build()
    yt.search_results["B Artist"] = [yt_track("vB", "B"), yt_track("vB2", "B Remix")]
    plan = resume.prepare("P", sp, yt, conn, noop)
    mid = next(m["id"] for m in plan["to_add"] if m["position"] == 1)
    importer.manual_select(conn, mid, "vB2")
    n_before = len(yt.calls_to("search_songs"))
    plan2 = resume.prepare("P", sp, yt, conn, noop)
    b = next(m for m in plan2["to_add"] if m["position"] == 1)
    assert b["id"] == mid and b["proposed"]["video_id"] == "vB2" and b["match_method"] == "manual"
    # B kept; D already has a strong match from the first plan, so it is reused, not searched again
    assert yt.calls_to("search_songs")[n_before:] == []
    # GET-plan reflects the pick as well
    assert resume.last_plan(conn, "P")["to_add"][0]["proposed"]["video_id"] == "vB2"
    pre = yt.svids("Y")
    resume.execute("P", None, yt, conn, noop)
    assert yt.order("Y") == ["vA", "vB2", "vC", "vD", "vE"]
    assert_additive(yt, pre)


def test_execute_order_and_placement_middle_start_end():
    # missing at start, middle and end relative to existing entries
    sp, yt, conn = build(yt_letters="C", searchable="ABDE")
    resume.prepare("P", sp, yt, conn, noop)
    pre = yt.svids("Y")
    res = resume.execute("P", None, yt, conn, noop)
    assert [a["position"] for a in res["added"]] == [0, 1, 3, 4]       # ascending Spotify order
    assert res["failed"] == []
    assert yt.order("Y") == ["vA", "vB", "vC", "vD", "vE"]
    assert_additive(yt, pre)
    # successor of A and B is C's entry; D/E are simply appended
    moves = yt.calls_to("move_item")
    assert [m["successor_set_video_id"] for m in moves] == [pre[0], pre[0]]
    rows = conn.execute("SELECT youtube_video_id, youtube_set_video_id FROM track_mappings"
                        " WHERE position IN (0,1,3,4) ORDER BY position").fetchall()
    assert [r[0] for r in rows] == ["vA", "vB", "vD", "vE"] and all(r[1] for r in rows)


def test_additive_invariant_and_idempotent():
    sp, yt, conn = build()
    resume.prepare("P", sp, yt, conn, noop)
    pre = yt.svids("Y")
    res = resume.execute("P", None, yt, conn, noop)
    assert [a["position"] for a in res["added"]] == [1, 3]
    assert yt.order("Y") == ["vA", "vB", "vC", "vD", "vE"]
    assert_additive(yt, pre)
    adds = len(yt.calls_to("add_items"))
    res2 = resume.execute("P", None, yt, conn, noop)
    assert res2["added"] == [] and res2["failed"] == [] and res2["skipped"] == []
    assert len(yt.calls_to("add_items")) == adds
    assert yt.order("Y") == ["vA", "vB", "vC", "vD", "vE"]
    # a fresh plan now sees everything present
    plan = resume.prepare("P", sp, yt, conn, noop)
    assert plan["present"] == 5 and plan["to_add"] == [] and plan["unmatched"] == []


def test_execute_noop_on_imported_playlist():
    sp, yt, conn = build(yt_letters="ABCDE", searchable="")
    plan = resume.prepare("P", sp, yt, conn, noop)
    assert plan["present"] == 5 and yt.calls_to("search_songs") == []
    res = resume.execute("P", None, yt, conn, noop)
    assert res == {"added": [], "failed": [], "skipped": [], "matched": []}
    assert yt.mutations == []


def test_move_failure_keeps_entry_and_reports():
    sp, yt, conn = build(fail_on={"move_item": 1})
    resume.prepare("P", sp, yt, conn, noop)
    pre = yt.svids("Y")
    res = resume.execute("P", None, yt, conn, noop)
    assert [a["position"] for a in res["added"]] == [3]
    assert len(res["failed"]) == 1
    f = res["failed"][0]
    assert f["position"] == 1 and f["state"] == "added_move_failed"
    assert "added at end; move failed" in f["error"]
    assert "vB" in yt.order("Y")                       # new entry kept, not removed
    assert yt.order("Y") == ["vA", "vC", "vD", "vE", "vB"]
    assert_additive(yt, pre)
    # mapping records the entry, so a re-run does not duplicate it
    res2 = resume.execute("P", None, yt, conn, noop)
    assert res2["added"] == [] and res2["failed"] == []
    assert yt.order("Y").count("vB") == 1


def test_per_position_failure_continues():
    sp, yt, conn = build(fail_on={"add_items": 1})
    resume.prepare("P", sp, yt, conn, noop)
    pre = yt.svids("Y")
    res = resume.execute("P", None, yt, conn, noop)
    assert [f["position"] for f in res["failed"]] == [1] and res["failed"][0]["state"] == "add_failed"
    assert [a["position"] for a in res["added"]] == [3]
    assert yt.order("Y") == ["vA", "vC", "vD", "vE"]
    assert_additive(yt, pre)
    # retrying picks up the failed one only
    res2 = resume.execute("P", None, yt, conn, noop)
    assert [a["position"] for a in res2["added"]] == [1]
    assert yt.order("Y") == ["vA", "vB", "vC", "vD", "vE"]


def test_no_or_ambiguous_counterpart_fails_clearly():
    sp = FakeSpotify()
    sp.add_playlist("P", "L", sp_tracks())
    yt, conn = FakeYT(), make_conn()
    with pytest.raises(RuntimeError, match="no YT counterpart"):
        resume.prepare("P", sp, yt, conn, noop)
    yt.seed("Y1", "L", [])
    yt.seed("Y2", "L", [])
    with pytest.raises(RuntimeError, match="not guessing"):
        resume.prepare("P", sp, yt, conn, noop)
    assert yt.mutations == []


def test_import_all_include_partial():
    sp, yt, conn = FakeSpotify(), FakeYT(), make_conn()
    a, b, c = sp_track("s1", "Alpha"), sp_track("s2", "Beta"), sp_track("s3", "Gamma")
    sp.add_playlist("PART", "Part", [a, b, c])
    sp.add_playlist("DONE", "Done", [a])
    sp.add_playlist("NEW", "New", [a])
    yt.search_results["Alpha Artist"] = [yt_track("vA", "Alpha")]
    yt.search_results["Beta Artist"] = [yt_track("vB", "Beta")]       # Gamma: nothing found
    yt.seed("YP", "Part", [yt_track("vA", "Alpha")])
    yt.seed("YD", "Done", [yt_track("vA", "Alpha")])

    # default behaviour: partial untouched, resumed empty
    res = overview.import_all(sp, yt, conn, noop)
    assert [i["name"] for i in res["imported"]] == ["New"]
    assert res["resumed"] == [] and "Part" in {s["name"] for s in res["skipped"]}
    assert yt.order("YP") == ["vA"]

    # include_partial: only the partial playlist is continued, additively
    before = {k: list(v) for k, v in {"YP": yt.svids("YP"), "YD": yt.svids("YD")}.items()}
    res = overview.import_all(sp, yt, conn, noop, include_partial=True)
    assert res["imported"] == []
    (r,) = res["resumed"]
    assert {k: r[k] for k in ("spotify_playlist_id", "name", "added", "failed_count",
                              "unmatched_count", "needs_correct_count")} == {
        "spotify_playlist_id": "PART", "name": "Part", "added": 1,
        "failed_count": 0, "unmatched_count": 1, "needs_correct_count": 0}
    # per-track report: Beta matched and added, Gamma not added
    (m,) = r["matched"]
    assert (m["position"], m["spotify_title"], m["youtube_title"], m["video_id"], m["status"]) == (
        1, "Beta", "Beta", "vB", "strong_match")
    assert [n["spotify_title"] for n in r["not_added"]] == ["Gamma"]
    assert yt.order("YP") == ["vA", "vB"]           # Gamma not substituted
    assert yt.order("YD") == ["vA"]
    assert "Part" not in {s["name"] for s in res["skipped"]}
    for kw in yt.calls_to("move_item"):
        assert kw["set_video_id"] not in before["YP"] + before["YD"]
    assert "remove_item" not in [n for n, _ in yt.mutations]


def test_resume_video_fallback():
    sp, yt, conn = build(yt_letters="ACE", searchable="D")
    yt.video_results["B Artist"] = [yt_track("vVB", "Artist - B (Official Video)", artists=("Chan",))]
    plan = resume.prepare("P", sp, yt, conn, noop)
    by_pos = {m["position"]: m for m in plan["to_add"]}
    assert by_pos[1]["proposed"]["video_id"] == "vVB" and by_pos[1]["status"] == "strong_match"
    assert by_pos[1]["candidates"][0]["kind"] == "video"
    assert [q["query"] for q in yt.calls_to("search_videos")] == ["B Artist"]
