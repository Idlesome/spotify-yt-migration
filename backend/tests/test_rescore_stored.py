"""Stored candidates are re-scored with the current engine before any search."""
from __future__ import annotations

import json

from app.services import importer, resume
from app.services.importer import RESCORED_MARKER
from tests.fakes import FakeSpotify, FakeYT, make_conn, sp_track, yt_track


def noop(done, total, msg=""):
    pass


SEARCHES = ("search_songs", "search_songs_public", "search_albums", "search_videos")


def cand(vid, title="Starman", kind="song", cls="mismatch", dur=200000, artists=("Artist",)):
    return {"video_id": vid, "title": title, "artists": list(artists), "album": "Album",
            "duration_ms": dur, "classification": cls, "reason": "old", "kind": kind}


def seed_row(conn, pid, pos, tid, title, cands, status="mismatch"):
    conn.execute(
        "INSERT INTO track_mappings (id, spotify_playlist_id, position, spotify_track_id,"
        " spotify_title, spotify_artists, spotify_album, spotify_duration_ms, status, reason,"
        " candidates) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (f"m-{pid}-{pos}", pid, pos, tid, title, json.dumps(["Artist"]), "Album", 200000,
         status, "old", json.dumps(cands)))
    conn.commit()


def row(conn, pid, pos=0):
    return conn.execute("SELECT * FROM track_mappings WHERE spotify_playlist_id=? AND position=?",
                        (pid, pos)).fetchone()


def no_searches(yt):
    return all(not yt.calls_to(n) for n in SEARCHES)


def setup(cands, tracks=None):
    sp = FakeSpotify()
    sp.add_playlist("A", "Alpha", tracks or [sp_track("s1", "Starman")])
    yt = FakeYT()
    conn = make_conn()
    seed_row(conn, "A", 0, "s1", "Starman", cands)
    return sp, yt, conn


def test_importer_rescores_without_search_and_updates_candidates():
    sp, yt, conn = setup([cand("v1", "Starman - 2012 Remaster", cls="mismatch")])
    events = []
    importer.prepare("A", sp, yt, conn, noop, on_track=events.append)
    assert no_searches(yt)
    r = row(conn, "A")
    assert r["proposed_video_id"] == "v1"
    assert r["reason"].startswith(RESCORED_MARKER + ": ")
    cs = json.loads(r["candidates"])
    assert cs[0]["classification"] != "mismatch" and cs[0]["kind"] == "song"
    res = [e for e in events if e["phase"] == "result"][0]
    assert res["rescored"] is True and res["reused"] is False and res["outcome"] == "matched"


def test_resume_rescores_without_search():
    sp, yt, conn = setup([cand("v1", "Starman - 2012 Remaster")])
    yt.seed("Y", "Alpha", [])
    plan = resume.prepare("A", sp, yt, conn, noop)
    assert no_searches(yt)
    assert [m["proposed"]["video_id"] for m in plan["to_add"]] == ["v1"]
    assert row(conn, "A")["reason"].startswith(RESCORED_MARKER)


def test_identical_strong_candidates_first_chosen():
    sp, yt, conn = setup([cand("v1"), cand("v2")])
    importer.prepare("A", sp, yt, conn, noop)
    assert no_searches(yt)
    assert row(conn, "A")["proposed_video_id"] == "v1"


def test_no_viable_candidate_searches():
    sp, yt, conn = setup([cand("v1", "Totally Different", artists=("Other",))])
    yt.search_results["Starman Artist"] = [yt_track("v9", "Starman")]
    events = []
    importer.prepare("A", sp, yt, conn, noop, on_track=events.append)
    assert yt.calls_to("search_songs")
    r = row(conn, "A")
    assert r["proposed_video_id"] == "v9" and not r["reason"].startswith(RESCORED_MARKER)
    assert [e for e in events if e["phase"] == "result"][0]["rescored"] is False


def test_song_beats_video():
    sp, yt, conn = setup([cand("vid", kind="video"), cand("song", kind="song")])
    importer.prepare("A", sp, yt, conn, noop)
    assert no_searches(yt)
    assert row(conn, "A")["proposed_video_id"] == "song"
    assert {c["kind"] for c in json.loads(row(conn, "A")["candidates"])} == {"song", "video"}


def test_video_used_when_no_song():
    sp, yt, conn = setup([cand("vid", kind="video")])
    importer.prepare("A", sp, yt, conn, noop)
    assert no_searches(yt)
    r = row(conn, "A")
    assert r["proposed_video_id"] == "vid" and r["match_method"] == "video_title"


def test_candidates_from_other_playlist_used():
    sp = FakeSpotify()
    sp.add_playlist("A", "Alpha", [sp_track("s1", "Starman")])
    yt = FakeYT()
    conn = make_conn()
    seed_row(conn, "B", 0, "s1", "Starman", [cand("v7")])
    importer.prepare("A", sp, yt, conn, noop)
    assert no_searches(yt)
    assert row(conn, "A")["proposed_video_id"] == "v7"


def test_nothing_persisted_when_no_selection():
    sp, yt, conn = setup([cand("v1", "Nope", artists=("Other",))])
    assert importer.rescore_stored(conn, sp_track("s1", "Starman"), "A", 0, 1500) is None
    assert row(conn, "A")["reason"] == "old"
