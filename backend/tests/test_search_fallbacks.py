"""Staged search fallbacks: auth songs -> public songs -> album tracklist -> videos."""
from __future__ import annotations

from app.adapters.interfaces import AlbumRef
from app.services import corrector, importer, resume, verifier
from tests.fakes import FakeSpotify, FakeYT, expect, make_conn, sp_track, yt_track
from tests.test_corrector import idx_of, scenario

Q = "Song Artist"


def src():
    return sp_track("s1", "Song", album="Rec")


def run(yt, track=None):
    return importer.search_and_select(yt, track or src(), 8, 3000)


def album(bid="B1", title="Rec", artists=("Artist",)):
    return AlbumRef(browse_id=bid, title=title, artists=tuple(artists))


def test_public_rescues_when_auth_misses():
    yt = FakeYT()
    yt.search_results[Q] = [yt_track("vX", "Other Thing", ("Zed",))]
    yt.public_results[Q] = [yt_track("vP", "Song", album="Rec")]
    sel, cands = run(yt)
    assert sel.selected.source_id == "vP" and sel.selection_basis == "exact_metadata"
    assert "non-personalised" in sel.reason
    assert [c["kind"] for c in cands] == ["song", "song"]
    assert not yt.calls_to("search_albums") and not yt.calls_to("search_videos")


def test_public_not_called_when_auth_strong():
    yt = FakeYT()
    yt.search_results[Q] = [yt_track("vA", "Song", album="Rec")]
    sel, _ = run(yt)
    assert sel.selected.source_id == "vA"
    assert not yt.calls_to("search_songs_public")


def test_album_stage_rescues():
    yt = FakeYT()
    yt.album_results["Rec Artist"] = [album()]
    yt.albums["B1"] = [yt_track("t1", "Intro", album="Rec"), yt_track("t2", "Song", album="Rec")]
    sel, cands = run(yt)
    assert sel.selected.source_id == "t2" and sel.selection_basis == "album_track"
    assert "'Rec'" in sel.reason
    assert [c["video_id"] for c in cands] == ["t2"]       # only same-title track stored
    assert cands[0]["kind"] == "album_track"
    assert not yt.calls_to("search_videos")


def test_album_stage_rejects_wrong_title_or_artist():
    yt = FakeYT()
    yt.album_results["Rec Artist"] = [album("B1", "Different"), album("B2", "Rec", ("Nobody",))]
    yt.albums["B1"] = yt.albums["B2"] = [yt_track("t2", "Song")]
    sel, _ = run(yt)
    assert sel.selected is None
    assert yt.calls_to("album_tracks") == []
    assert yt.calls_to("search_videos")                     # fell through to videos


def test_album_stage_skipped_without_album():
    yt = FakeYT()
    sel, _ = run(yt, sp_track("s1", "Song", album=None))
    assert sel.selected is None
    assert yt.calls_to("search_albums") == []


def test_video_stage_order_and_dedup():
    yt = FakeYT()
    yt.search_results[Q] = [yt_track("vDup", "Song Remix", ("Zed",))]
    yt.public_results[Q] = [yt_track("vDup", "Song Remix", ("Zed",)), yt_track("vP2", "Nope", ("Zed",))]
    yt.album_results["Rec Artist"] = [album()]
    yt.albums["B1"] = [yt_track("vDup", "Song Remix"), yt_track("t3", "Song (Live)", ("Artist",))]
    yt.video_results[Q] = [yt_track("vDup", "Song Remix", ("Zed",)),
                           yt_track("vV", "Artist - Song (Official Video)", ("Chan",))]
    sel, cands = run(yt)
    assert sel.selected.source_id == "vV" and sel.selection_basis == "video_title"
    ids = [c["video_id"] for c in cands]
    assert len(ids) == len(set(ids))
    kinds = [c["kind"] for c in cands]
    assert kinds == sorted(kinds, key=["song", "album_track", "video"].index)
    assert kinds[0] == "song" and kinds[-1] == "video"
    assert {e.candidate.source_id for e in sel.evaluations} >= {"vDup", "vP2", "vV"}


def test_corrector_merges_public_results():
    _, yt, conn, rep = scenario()
    yt.search_results["B Artist"] = [yt_track("vB1", "B"), yt_track("vB2", "B Live")]
    yt.public_results["B Artist"] = [yt_track("vB2", "B Live"), yt_track("vB3", "B")]
    out = corrector.search_replacements(rep["run"]["id"], idx_of(rep, 1), yt, conn)
    assert [c["video_id"] for c in out] == ["vB1", "vB2", "vB3"]


def test_resume_uses_new_stages():
    sp = FakeSpotify()
    sp.add_playlist("P", "L", [sp_track("sA", "A"), sp_track("sB", "B")])
    yt = FakeYT()
    yt.seed("Y", "L", [yt_track("vA", "A")])
    yt.public_results["B Artist"] = [yt_track("vB", "B")]
    plan = resume.prepare("P", sp, yt, make_conn(), lambda *a, **k: None)
    assert [m["proposed"]["video_id"] for m in plan["to_add"]] == ["vB"]


Q2 = "Artist - Song"


def test_second_video_query_used_when_first_has_no_strong():
    yt = FakeYT()
    yt.video_results[Q] = [yt_track("vJunk", "Other Thing", ("Zed",))]
    yt.video_results[Q2] = [yt_track("vJunk", "Other Thing", ("Zed",)),
                            yt_track("vGood", "Artist - Song (Official Video)", ("Chan",))]
    sel, cands = run(yt)
    assert [c["query"] for c in yt.calls_to("search_videos")] == [Q, Q2]
    assert sel.selected.source_id == "vGood" and sel.selection_basis == "video_title"
    ids = [c["video_id"] for c in cands]
    assert ids.count("vJunk") == 1 and ids[-1] == "vGood"
    assert {c["kind"] for c in cands if c["video_id"] in ("vJunk", "vGood")} == {"video"}


def test_second_video_query_not_run_when_first_succeeds():
    yt = FakeYT()
    yt.video_results[Q] = [yt_track("vV", "Artist - Song", ("Chan",))]
    yt.video_results[Q2] = [yt_track("vW", "Artist - Song", ("Chan",))]
    sel, _ = run(yt)
    assert sel.selected.source_id == "vV"
    assert [c["query"] for c in yt.calls_to("search_videos")] == [Q]


def test_second_video_query_first_strong_in_order_and_none():
    yt = FakeYT()
    yt.video_results[Q2] = [yt_track("vA", "Zed - Other", ("Chan",)),
                            yt_track("vB", "Artist - Song", ("Chan",)),
                            yt_track("vC", "Artist - Song", ("Chan",))]
    sel, _ = run(yt)
    assert sel.selected.source_id == "vB" and "2 matching videos" in sel.reason
    yt2 = FakeYT()
    sel2, _ = run(yt2)
    assert not sel2.selected and len(yt2.calls_to("search_videos")) == 2


def test_second_video_query_skipped_without_artists():
    yt = FakeYT()
    sel, _ = run(yt, sp_track("s9", "Song", artists=(), album="Rec"))
    assert len(yt.calls_to("search_videos")) == 1
