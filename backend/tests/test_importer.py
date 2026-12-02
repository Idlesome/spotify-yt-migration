"""Importer service tests (fake ports, in-memory db)."""
from __future__ import annotations

import pytest

from app.matching.engine import select_candidate
from app.services import importer
from tests.fakes import FakeSpotify, FakeYT, make_conn, sp_track, yt_track


def noop(done, total, msg=""):
    pass


def setup():
    a = sp_track("s1", "Alpha")
    b = sp_track("s2", "Beta")
    c = sp_track("s3", "Gamma")
    sp = FakeSpotify()
    sp.add_playlist("P", "My List", [a, b, a, c], description="desc")  # a duplicated
    yt = FakeYT()
    yt.search_results["Alpha Artist"] = [yt_track("vA", "Alpha")]
    yt.search_results["Beta Artist"] = [yt_track("vB", "Beta")]
    # Gamma: nothing found
    return sp, yt, make_conn()


def test_prepare_and_execute_order_duplicates_skips():
    sp, yt, conn = setup()
    prev = importer.prepare("P", sp, yt, conn, noop, select_candidate=select_candidate)
    assert prev["summary"]["total"] == 4
    assert [m["spotify_track_id"] for m in prev["mappings"]] == ["s1", "s2", "s1", "s3"]
    assert [m["status"] for m in prev["mappings"]] == ["strong_match", "strong_match", "strong_match", "missing"]
    # duplicate searched once
    assert len([q for q in yt.calls_to("search_songs") if q["query"] == "Alpha Artist"]) == 1

    res = importer.execute("P", None, None, yt, conn, noop)
    adds = yt.calls_to("add_items")
    assert len(adds) == 1
    assert adds[0]["video_ids"] == ["vA", "vB", "vA"]
    assert res["added"] == 3
    assert res["skipped"] == [{"position": 3, "spotify_title": "Gamma", "reason": res["skipped"][0]["reason"]}]
    assert yt.order(res["yt_playlist_id"]) == ["vA", "vB", "vA"]
    assert yt.calls_to("create_playlist")[0]["title"] == "My List"
    # youtube set ids aligned in order, distinct for duplicate
    rows = conn.execute("SELECT youtube_set_video_id FROM track_mappings ORDER BY position").fetchall()
    ids = [r[0] for r in rows]
    assert ids[0] and ids[2] and ids[0] != ids[2] and ids[3] is None
    link = conn.execute("SELECT yt_playlist_id FROM playlist_links").fetchone()
    assert link[0] == res["yt_playlist_id"]


def test_unmatched_never_substituted():
    sp, yt, conn = setup()
    importer.prepare("P", sp, yt, conn, noop)
    importer.execute("P", "T", "D", yt, conn, noop)
    assert "Gamma" not in [c for c in yt.calls_to("add_items")[0]["video_ids"]]
    assert len(yt.calls_to("add_items")[0]["video_ids"]) == 3


def test_manual_select_validation_and_clear():
    sp, yt, conn = setup()
    yt.search_results["Gamma Artist"] = [yt_track("vG1", "Gamma Live"), yt_track("vG2", "Other")]
    prev = importer.prepare("P", sp, yt, conn, noop)
    m = prev["mappings"][3]
    assert m["status"] == "unverified" and m["proposed"] is None
    with pytest.raises(ValueError):
        importer.manual_select(conn, m["id"], "not-a-candidate")
    with pytest.raises(ValueError):
        importer.manual_select(conn, "nope", None)
    out = importer.manual_select(conn, m["id"], "vG1")
    assert out["match_method"] == "manual"
    assert out["status"] == "unverified"  # candidate was mismatch; never upgraded
    assert "manually selected by user" in out["reason"]
    assert out["proposed"]["video_id"] == "vG1"
    cleared = importer.manual_select(conn, m["id"], None)
    assert cleared["proposed"] is None and cleared["reason"] == "selection cleared by user"
    importer.manual_select(conn, m["id"], "vG1")
    res = importer.execute("P", None, None, yt, conn, noop)
    assert res["added"] == 4 and res["skipped"] == []


def test_reprepare_keeps_mapping_ids():
    sp, yt, conn = setup()
    first = importer.prepare("P", sp, yt, conn, noop)
    second = importer.prepare("P", sp, yt, conn, noop)
    assert [m["id"] for m in first["mappings"]] == [m["id"] for m in second["mappings"]]
    assert len({m["id"] for m in first["mappings"]}) == 4


def _video_setup():
    sp = FakeSpotify()
    sp.add_playlist("P", "L", [sp_track("s1", "Song")])
    yt = FakeYT()
    return sp, yt, make_conn()


def test_video_fallback_auto_selects_strong_video():
    sp, yt, conn = _video_setup()
    yt.video_results["Song Artist"] = [
        yt_track("vX", "Artist - Song (Official Video)", artists=("Chan",)),
        yt_track("vY", "Artist - Song (Lyrics)", artists=("Chan2",)),
    ]
    prev = importer.prepare("P", sp, yt, conn, noop)
    m = prev["mappings"][0]
    assert m["status"] == "strong_match" and m["proposed"]["video_id"] == "vX"
    assert m["match_method"] == "video_title"
    assert {c["video_id"]: c["kind"] for c in m["candidates"]} == {"vX": "video", "vY": "video"}
    assert "2 matching videos" in m["reason"]


def test_strong_song_skips_video_search():
    sp, yt, conn = _video_setup()
    yt.search_results["Song Artist"] = [yt_track("vS", "Song")]
    prev = importer.prepare("P", sp, yt, conn, noop)
    assert prev["mappings"][0]["proposed"]["video_id"] == "vS"
    assert prev["mappings"][0]["candidates"][0]["kind"] == "song"
    assert yt.calls_to("search_videos") == []


def test_no_matching_video_unchanged():
    sp, yt, conn = _video_setup()
    yt.video_results["Song Artist"] = [yt_track("vL", "Artist - Song (Live)", artists=("Chan",))]
    prev = importer.prepare("P", sp, yt, conn, noop)
    m = prev["mappings"][0]
    assert m["status"] == "missing" and m["proposed"] is None
    assert [c["kind"] for c in m["candidates"]] == ["video"]


def test_mapping_queued_flag():
    sp, yt, conn = setup()
    prev = importer.prepare("P", sp, yt, conn, noop, select_candidate=select_candidate)
    assert all(m["queued"] for m in prev["mappings"] if m["proposed"])
    assert not prev["mappings"][3]["queued"]  # Gamma: no proposal
    importer.execute("P", None, None, yt, conn, noop)
    after = importer.preview(conn, "P")
    assert not any(m["queued"] for m in after["mappings"])
