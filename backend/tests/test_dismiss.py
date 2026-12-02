"""Dismissing a track ("no YT match, ignore it")."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.services import importer, overview, verifier
from app.matching.normalize import search_query
from tests.fakes import FakeSpotify, FakeYT, make_conn, sp_track, yt_track


def noop(*_a, **_k):
    pass


def setup(tracks_by_playlist):
    sp, yt, conn = FakeSpotify(), FakeYT(), make_conn()
    for pid, tracks in tracks_by_playlist.items():
        sp.add_playlist(pid, pid, tracks)
    return sp, yt, conn


def mapping_id(conn, pid, pos):
    return conn.execute("SELECT id FROM track_mappings WHERE spotify_playlist_id = ? AND position = ?",
                        (pid, pos)).fetchone()["id"]


def row(conn, pid, pos):
    return conn.execute("SELECT * FROM track_mappings WHERE spotify_playlist_id = ? AND position = ?",
                        (pid, pos)).fetchone()


def test_dismiss_roundtrip_across_playlists():
    t = sp_track("t1", "Obscure")
    sp, yt, conn = setup({"A": [t, sp_track("t2", "Other")], "B": [t]})
    importer.prepare("A", sp, yt, conn, noop)
    importer.prepare("B", sp, yt, conn, noop)
    ma, mb = mapping_id(conn, "A", 0), mapping_id(conn, "B", 0)
    conn.execute("UPDATE track_mappings SET candidates = ? WHERE id = ?",
                 (json.dumps([{"video_id": "cand0000001", "title": "x", "artists": [], "album": None,
                               "duration_ms": 1, "classification": "mismatch", "reason": "r",
                               "kind": "song"}]), ma))
    out = importer.set_dismissed(conn, ma, True)
    assert out["status"] == "dismissed" and out["match_method"] == "dismissed" and out["proposed"] is None
    assert out["reason"] == "dismissed by user: no YouTube Music match"
    assert out["candidates"][0]["video_id"] == "cand0000001"  # untouched
    assert row(conn, "B", 0)["status"] == "dismissed"
    assert row(conn, "A", 1)["status"] != "dismissed"
    assert conn.execute("SELECT COUNT(*) FROM dismissed_tracks").fetchone()[0] == 1
    importer.set_dismissed(conn, ma, True)  # idempotent
    assert conn.execute("SELECT COUNT(*) FROM dismissed_tracks").fetchone()[0] == 1
    with pytest.raises(ValueError):
        importer.manual_select(conn, ma, "cand0000001")

    out = importer.set_dismissed(conn, mb, False)
    assert out["status"] == "unverified" and out["match_method"] is None
    assert out["reason"] == "dismissal undone by user"
    assert row(conn, "A", 0)["status"] == "unverified"
    assert conn.execute("SELECT COUNT(*) FROM dismissed_tracks").fetchone()[0] == 0


def test_dismiss_drops_queued_review_add_rows():
    sp, yt, conn = setup({"A": [sp_track("t1", "Obscure")]})
    importer.prepare("A", sp, yt, conn, noop)
    m = mapping_id(conn, "A", 0)
    conn.execute("INSERT INTO review_add_queue (id, spotify_playlist_id, position, mapping_id, video_id,"
                 " state, created_at, updated_at) VALUES ('q','A',0,?,'v','queued','t','t')", (m,))
    conn.execute("UPDATE track_mappings SET proposed_video_id = 'v' WHERE id = ?", (m,))
    importer.set_dismissed(conn, m, True)
    assert conn.execute("SELECT COUNT(*) FROM review_add_queue").fetchone()[0] == 0
    assert row(conn, "A", 0)["proposed_video_id"] is None


def test_cannot_dismiss_already_added_or_unknown():
    sp, yt, conn = setup({"A": [sp_track("t1", "S")]})
    importer.prepare("A", sp, yt, conn, noop)
    m = mapping_id(conn, "A", 0)
    conn.execute("UPDATE track_mappings SET youtube_video_id = 'yy' WHERE id = ?", (m,))
    with pytest.raises(ValueError, match="already added"):
        importer.set_dismissed(conn, m, True)
    with pytest.raises(ValueError):
        importer.set_dismissed(conn, "nope", True)


def test_prepare_skips_search_and_reuse_for_dismissed():
    t = sp_track("t1", "Song")
    sp, yt, conn = setup({"A": [t], "B": [t]})
    yt.search_results[search_query("Song", ("Artist",))] = [yt_track("good0000001", "Song")]
    importer.prepare("A", sp, yt, conn, noop)
    assert row(conn, "A", 0)["status"] in ("verified", "strong_match")
    # A holds a trusted match; dismissal makes B (never prepared) ignore it too.
    importer.set_dismissed(conn, mapping_id(conn, "A", 0), True)
    n_search = len(yt.calls_to("search_songs"))
    events = []
    importer.prepare("A", sp, yt, conn, noop, on_track=events.append)
    importer.prepare("B", sp, yt, conn, noop, on_track=events.append)
    assert len(yt.calls_to("search_songs")) == n_search
    for pid in "AB":
        r = row(conn, pid, 0)
        assert r["status"] == "dismissed" and r["proposed_video_id"] is None
    assert [e["outcome"] for e in events if e["phase"] == "result"] == ["dismissed", "dismissed"]
    # candidates from the earlier search are kept
    assert json.loads(row(conn, "B", 0)["candidates"])
    assert importer.reusable_match(conn, t, "B", 0) is None


def test_execute_skips_dismissed_with_reason():
    sp, yt, conn = setup({"A": [sp_track("t1", "Song"), sp_track("t2", "Ghost")]})
    yt.search_results[search_query("Song", ("Artist",))] = [yt_track("good0000001", "Song")]
    importer.prepare("A", sp, yt, conn, noop)
    importer.set_dismissed(conn, mapping_id(conn, "A", 1), True)
    res = importer.execute("A", None, None, yt, conn, noop)
    assert res["added"] == 1
    assert res["skipped"] == [{"position": 1, "spotify_title": "Ghost",
                               "reason": "dismissed by user: no YouTube Music match"}]


def _overview_setup(yt_count):
    sp, yt, conn = setup({"A": [sp_track(f"t{i}", f"S{i}") for i in range(4)]})
    importer.prepare("A", sp, yt, conn, noop)
    conn.execute("UPDATE spotify_playlists SET track_count = 4")
    conn.execute("INSERT INTO yt_playlists (id, title, track_count) VALUES ('Y','A',?)", (yt_count,))
    conn.execute("UPDATE track_mappings SET proposed_video_id = 'v', status = 'strong_match'"
                 " WHERE position < 2")
    conn.commit()
    return conn


def test_overview_dismissed_counts():
    conn = _overview_setup(2)
    r = overview.overview_row(conn, "A")
    assert r["status"] == "partial" and r["unmatched_count"] == 2 and r["dismissed_count"] == 0
    importer.set_dismissed(conn, mapping_id(conn, "A", 2), True)
    r = overview.overview_row(conn, "A")
    assert r["unmatched_count"] == 1 and r["dismissed_count"] == 1
    assert r["status"] == "partial" and "(1 dismissed)" in r["reason"]
    importer.set_dismissed(conn, mapping_id(conn, "A", 3), True)
    r = overview.overview_row(conn, "A")
    assert r["status"] == "imported" and r["reason"] == "YT has 2 of 4 tracks (2 dismissed)"
    assert r["unmatched_count"] == 0 and r["dismissed_count"] == 2


def test_overview_unprepared_dismissed_count_none():
    conn = make_conn()
    conn.execute("INSERT INTO spotify_playlists (id, name, track_count) VALUES ('P','P',3)")
    assert overview.overview_row(conn, "P")["dismissed_count"] is None


def test_verifier_classifies_dismissed():
    tracks = [sp_track("t1", "Here"), sp_track("t2", "Gone")]
    sp, yt, conn = setup({"A": tracks})
    yt.seed("Y", "YL", [yt_track("v1", "Here")])
    importer.prepare("A", sp, yt, conn, noop)
    importer.set_dismissed(conn, mapping_id(conn, "A", 1), True)
    rep = verifier.verify("A", "Y", sp, yt, conn, noop)
    cls = {r["spotify_position"]: r for r in rep["results"]}
    assert cls[1]["classification"] == "dismissed"
    assert cls[1]["reason"] == "dismissed by user (no YouTube Music match)"
    assert rep["summary"]["dismissed"] == 1 and rep["summary"]["missing"] == 0
    assert row(conn, "A", 1)["status"] == "dismissed"
    # dismissed by track id alone (mapping row still says missing) also counts
    conn.execute("UPDATE track_mappings SET status = 'missing' WHERE position = 1")
    conn.execute("INSERT OR IGNORE INTO dismissed_tracks VALUES ('t2','now')")
    rep = verifier.verify("A", "Y", sp, yt, conn, noop)
    assert rep["summary"]["dismissed"] == 1


def test_align_default_unchanged():
    items = FakeSpotify()
    items.add_playlist("A", "A", [sp_track("t1", "Gone")])
    res, _ = verifier.align(items.playlist_items("A"), [], {}, 3000)
    assert res[0]["classification"] == "missing"
    res, _ = verifier.align(items.playlist_items("A"), [], {}, 3000, dismissed={0})
    assert res[0]["classification"] == "dismissed"


def test_dismiss_endpoint():
    conn = db.connect()
    mid = db.new_id()
    conn.execute(
        "INSERT INTO track_mappings (id, spotify_playlist_id, position, spotify_track_id, spotify_title,"
        " spotify_artists, status) VALUES (?,?,?,?,?,?,?)", (mid, "P", 0, "t1", "S", "[]", "missing"))
    conn.commit()
    c = TestClient(app)
    r = c.post("/api/import/dismiss", json={"mapping_id": mid, "dismissed": True})
    assert r.status_code == 200 and r.json()["status"] == "dismissed"
    r = c.post("/api/import/dismiss", json={"mapping_id": mid, "dismissed": False})
    assert r.json()["status"] == "unverified"
    conn.execute("UPDATE track_mappings SET youtube_video_id = 'v' WHERE id = ?", (mid,))
    conn.commit()
    r = c.post("/api/import/dismiss", json={"mapping_id": mid, "dismissed": True})
    assert r.status_code == 400 and "Correct page" in r.json()["detail"]
    assert c.post("/api/import/dismiss", json={"mapping_id": "x", "dismissed": True}).status_code == 400
