"""Pasted YouTube / YT Music links as candidates."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import db
from app.adapters.ytmusic import YTMusicAdapter
from app.main import app
from app.routers import correct as correct_router
from app.routers import imports as imports_router
from app.services import manual_link
from tests.fakes import FakeYT, yt_track

VID = "dQw4w9WgXcQ"


@pytest.mark.parametrize("text", [
    f"https://music.youtube.com/watch?v={VID}&list=RDAMVM{VID}",
    f"https://www.youtube.com/watch?v={VID}",
    f"https://m.youtube.com/watch?v={VID}&t=5s",
    f"youtube.com/watch?v={VID}",
    f"https://youtu.be/{VID}?si=abc",
    f"https://www.youtube.com/shorts/{VID}",
    f"https://youtube.com/embed/{VID}",
    f"https://www.youtube.com/live/{VID}?feature=share",
    f"  {VID}\n",
])
def test_parse_ok(text):
    assert manual_link.parse_video_id(text) == VID


@pytest.mark.parametrize("text", [
    "", "   ", "hello", "https://www.youtube.com/playlist?list=PLabcdefghijk",
    "https://music.youtube.com/playlist?list=OLAK5uy_abc", "https://example.com/watch?v=" + VID,
    "https://www.youtube.com/watch?v=short", "https://www.youtube.com/watch",
    "https://youtu.be/", "https://evil.com/https://youtu.be/" + VID, VID + "x",
])
def test_parse_rejects(text):
    with pytest.raises(ValueError):
        manual_link.parse_video_id(text)


def _seed_mapping(conn, pid="P", pos=0, tid="s0", cands=None, status="missing", proposed=None):
    mid = db.new_id()
    conn.execute(
        "INSERT INTO track_mappings (id, spotify_playlist_id, position, spotify_track_id, spotify_title,"
        " spotify_artists, spotify_album, spotify_duration_ms, status, candidates, proposed_video_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (mid, pid, pos, tid, "Song", json.dumps(["Artist"]), "Album", 200000, status,
         json.dumps(cands or []), proposed))
    conn.commit()
    return mid


@pytest.fixture
def client(monkeypatch):
    yt = FakeYT()
    monkeypatch.setattr(imports_router, "_get_ytmusic", lambda: yt)
    monkeypatch.setattr(correct_router, "_get_ytmusic", lambda: yt)
    return TestClient(app), yt


def test_candidate_from_url_then_select(client):
    c, yt = client
    yt.lookups[VID] = yt_track(VID, "Song", ("Artist",), 200500, "Album")
    yt.lookup_types[VID] = "song"
    conn = db.connect()
    old = {"video_id": "old00000001", "title": "X", "artists": [], "album": None, "duration_ms": 1,
           "classification": "mismatch", "reason": "r", "kind": "song"}
    mid = _seed_mapping(conn, cands=[old])
    r = c.post("/api/import/candidate-from-url", json={"mapping_id": mid, "url": f"https://youtu.be/{VID}?si=1"})
    assert r.status_code == 200, r.text
    body = r.json()
    cand = body["candidate"]
    assert cand["video_id"] == VID and cand["kind"] == "pasted" and cand["video_type"] == "song"
    assert cand["classification"] in ("verified", "strong_match")
    assert cand["reason"].startswith("Pasted link: ")
    assert [x["video_id"] for x in body["mapping"]["candidates"]] == [VID, "old00000001"]
    assert body["mapping"]["status"] == "missing" and body["mapping"]["proposed"] is None
    # pasting again replaces in place, no duplicate
    c.post("/api/import/candidate-from-url", json={"mapping_id": mid, "url": VID})
    row = conn.execute("SELECT candidates FROM track_mappings WHERE id = ?", (mid,)).fetchone()
    assert [x["video_id"] for x in json.loads(row["candidates"])] == [VID, "old00000001"]
    s = c.post("/api/import/select", json={"mapping_id": mid, "video_id": VID})
    assert s.status_code == 200 and s.json()["proposed"]["video_id"] == VID
    assert s.json()["status"] in ("verified", "strong_match")


def test_different_title_not_trusted(client):
    c, yt = client
    yt.lookups[VID] = yt_track(VID, "Totally Other Thing", ("Someone",), 90000, None)
    conn = db.connect()
    mid = _seed_mapping(conn)
    cand = c.post("/api/import/candidate-from-url", json={"mapping_id": mid, "url": VID}).json()["candidate"]
    assert cand["classification"] not in ("verified", "strong_match")
    assert cand["video_type"] == "video"
    s = c.post("/api/import/select", json={"mapping_id": mid, "video_id": VID}).json()
    assert s["status"] == "unverified"


def test_errors(client):
    c, yt = client
    conn = db.connect()
    mid = _seed_mapping(conn)
    assert c.post("/api/import/candidate-from-url", json={"mapping_id": mid, "url": "nope"}).status_code == 400
    r = c.post("/api/import/candidate-from-url", json={"mapping_id": mid, "url": VID})
    assert r.status_code == 400 and "Couldn't find" in r.json()["detail"]
    assert c.post("/api/import/candidate-from-url", json={"mapping_id": "zzz", "url": VID}).status_code == 400


def test_correct_candidate_from_url(client):
    c, yt = client
    yt.lookups[VID] = yt_track(VID, "Song", ("Artist",), 200000, "Album")
    conn = db.connect()
    _seed_mapping(conn, status="mismatch")
    conn.execute("INSERT INTO verification_runs (id, spotify_playlist_id, yt_playlist_id, started_at)"
                 " VALUES ('R','P','Y','t')")
    sp = {"title": "Song", "artists": ["Artist"], "album": "Album", "duration_ms": 200000,
          "isrc": None, "source_id": "s0"}
    conn.execute("INSERT INTO verification_results VALUES ('R',0,0,NULL,'missing','r',?)",
                 (json.dumps({"spotify": sp, "youtube": None}),))
    conn.execute("INSERT INTO verification_results VALUES ('R',1,NULL,3,'extra','r',?)",
                 (json.dumps({"spotify": None, "youtube": {}}),))
    conn.commit()
    r = c.post("/api/correct/candidate-from-url", json={"run_id": "R", "idx": 0, "url": VID})
    assert r.status_code == 200
    assert r.json()["candidate"]["kind"] == "pasted"
    row = conn.execute("SELECT candidates FROM track_mappings").fetchone()
    assert json.loads(row["candidates"])[0]["video_id"] == VID
    assert c.post("/api/correct/candidate-from-url",
                  json={"run_id": "R", "idx": 1, "url": VID}).status_code == 400


# ---- real adapter mapping with a stubbed ytmusicapi client

class _Stub:
    def __init__(self, watch=None, song=None):
        self.watch, self.song = watch, song

    def get_watch_playlist(self, videoId, limit=1):
        return {"tracks": self.watch if self.watch is not None else []}

    def get_song(self, video_id):
        if self.song is None:
            raise RuntimeError("boom")
        return self.song


def _adapter(stub):
    a = YTMusicAdapter()
    a._get_public_client = lambda: stub
    return a


def test_adapter_atv_track_uses_length_key():
    stub = _Stub(watch=[{"videoId": "lYBUbBu4W08", "title": "Never Gonna Give You Up",
                         "artists": [{"name": "Rick Astley", "id": "x"}],
                         "album": {"name": "Whenever You Need Somebody", "id": "MPREb_1"},
                         "length": "3:34", "videoType": "MUSIC_VIDEO_TYPE_ATV"}])
    meta, kind = _adapter(stub).lookup_video("lYBUbBu4W08")
    assert kind == "song" and meta.duration_ms == 214000 and meta.album == "Whenever You Need Somebody"
    assert meta.artists == ("Rick Astley",) and meta.source_id == "lYBUbBu4W08"
    assert _adapter(stub).track_by_video_id("lYBUbBu4W08") == meta


def test_adapter_omv_has_no_album():
    stub = _Stub(watch=[{"videoId": VID, "title": "T", "artists": [{"name": "A"}], "album": None,
                         "length": "1:02:03", "videoType": "MUSIC_VIDEO_TYPE_OMV"}])
    meta, kind = _adapter(stub).lookup_video(VID)
    assert kind == "video" and meta.album is None and meta.duration_ms == 3723000


def test_adapter_falls_back_to_get_song_on_mismatch():
    stub = _Stub(watch=[{"videoId": "other000000", "title": "No"}],
                 song={"playabilityStatus": {"status": "OK"},
                       "videoDetails": {"videoId": VID, "title": "T", "author": "Chan",
                                        "lengthSeconds": "215"}})
    meta, kind = _adapter(stub).lookup_video(VID)
    assert kind == "video" and meta.artists == ("Chan",) and meta.duration_ms == 215000


def test_adapter_unplayable_returns_none():
    stub = _Stub(watch=[], song={"playabilityStatus": {"status": "ERROR"}, "videoDetails": {}})
    assert _adapter(stub).lookup_video(VID) is None
