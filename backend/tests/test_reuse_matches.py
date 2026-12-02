"""Existing trustworthy matches are reused instead of searching again."""
from __future__ import annotations

from app.services import importer, resume
from tests.fakes import FakeSpotify, FakeYT, make_conn, sp_track, yt_track


def noop(done, total, msg=""):
    pass


def setup(tracks_a, tracks_b):
    sp = FakeSpotify()
    sp.add_playlist("A", "Alpha", tracks_a)
    sp.add_playlist("B", "Beta", tracks_b)
    yt = FakeYT()
    return sp, yt, make_conn()


def row(conn, pid, pos=0):
    return conn.execute("SELECT * FROM track_mappings WHERE spotify_playlist_id=? AND position=?",
                        (pid, pos)).fetchone()


def test_strong_match_reused_across_playlists():
    sp, yt, conn = setup([sp_track("s1", "Song")], [sp_track("s1", "Song")])
    yt.search_results["Song Artist"] = [yt_track("v1", "Song")]
    importer.prepare("A", sp, yt, conn, noop)
    n = len(yt.calls_to('search_songs'))
    events = []
    importer.prepare("B", sp, yt, conn, noop, on_track=events.append)
    assert len(yt.calls_to('search_songs')) == n
    a, b = row(conn, "A"), row(conn, "B")
    assert b["proposed_video_id"] == a["proposed_video_id"] == "v1"
    assert b["status"] == a["status"] and b["match_method"] == a["match_method"]
    assert b["reason"].startswith("Already matched in playlist 'Alpha' — search skipped. ")
    assert b["reason"].endswith(a["reason"])
    assert any(c["video_id"] == "v1" for c in __import__("json").loads(b["candidates"]))
    res = [e for e in events if e["phase"] == "result"][0]
    assert res["reused"] is True and res["outcome"] == "matched"


def test_fresh_result_not_flagged_reused():
    sp, yt, conn = setup([sp_track("s1", "Song")], [])
    yt.search_results["Song Artist"] = [yt_track("v1", "Song")]
    events = []
    importer.prepare("A", sp, yt, conn, noop, on_track=events.append)
    assert [e for e in events if e["phase"] == "result"][0]["reused"] is False


def _searches(yt):
    return len(yt.calls_to("search_songs"))


def test_unusable_rows_do_not_block_search():
    for status, method, vid in [("mismatch", None, "vx"), ("unverified", None, "vx"),
                                ("missing", None, None), ("mismatch", "manual", "vx")]:
        sp, yt, conn = setup([sp_track("s1", "Song")], [sp_track("s1", "Song")])
        importer.prepare("A", sp, yt, conn, noop)  # nothing found -> missing
        conn.execute("UPDATE track_mappings SET status=?, match_method=?, proposed_video_id=? "
                     "WHERE spotify_playlist_id='A'", (status, method, vid))
        yt.search_results["Song Artist"] = [yt_track("v2", "Song")]
        before = _searches(yt)
        importer.prepare("B", sp, yt, conn, noop)
        assert _searches(yt) > before, (status, method)
        assert row(conn, "B")["proposed_video_id"] == "v2"


def test_manual_pick_reused():
    sp, yt, conn = setup([sp_track("s1", "Song")], [sp_track("s1", "Song")])
    yt.search_results["Song Artist"] = [yt_track("v1", "Song"), yt_track("v2", "Song (Live)")]
    importer.prepare("A", sp, yt, conn, noop)
    importer.manual_select(conn, row(conn, "A")["id"], "v2")
    before = _searches(yt)
    importer.prepare("B", sp, yt, conn, noop)
    assert _searches(yt) == before
    b = row(conn, "B")
    assert b["proposed_video_id"] == "v2" and b["match_method"] == "manual"


def test_reprepare_same_playlist_reuses_own_rows():
    sp, yt, conn = setup([sp_track("s1", "Song")], [])
    yt.search_results["Song Artist"] = [yt_track("v1", "Song")]
    importer.prepare("A", sp, yt, conn, noop)
    before = _searches(yt)
    importer.prepare("A", sp, yt, conn, noop)
    assert _searches(yt) == before
    r = row(conn, "A")
    assert r["proposed_video_id"] == "v1" and r["reason"].startswith("Already matched — search skipped. ")
    # reusing a reused row does not stack prefixes
    importer.prepare("A", sp, yt, conn, noop)
    assert row(conn, "A")["reason"].count("Already matched") == 1


def test_youtube_columns_of_target_untouched_and_same_pos_preferred():
    sp, yt, conn = setup([sp_track("s1", "Song")], [sp_track("s1", "Song")])
    yt.search_results["Song Artist"] = [yt_track("v1", "Song")]
    importer.prepare("A", sp, yt, conn, noop)
    importer.prepare("B", sp, yt, conn, noop)
    conn.execute("UPDATE track_mappings SET youtube_video_id='placed', youtube_title='T' "
                 "WHERE spotify_playlist_id='B'")
    importer.prepare("B", sp, yt, conn, noop)
    b = row(conn, "B")
    assert b["youtube_video_id"] == "placed" and b["proposed_video_id"] == "placed"


def test_resume_reuses_match_for_missing_target():
    sp = FakeSpotify()
    sp.add_playlist("A", "Alpha", [sp_track("s1", "Song")])
    sp.add_playlist("P", "L", [sp_track("s0", "Have"), sp_track("s1", "Song")])
    yt = FakeYT()
    yt.seed("Y", "L", [yt_track("v0", "Have")])
    yt.search_results["Song Artist"] = [yt_track("v1", "Song")]
    conn = make_conn()
    importer.prepare("A", sp, yt, conn, noop)
    before = _searches(yt)
    plan = resume.prepare("P", sp, yt, conn, noop)
    assert _searches(yt) == before
    assert [m["proposed"]["video_id"] for m in plan["to_add"]] == ["v1"]
    assert plan["to_add"][0]["reason"].startswith("Already matched in playlist 'Alpha'")
