"""Verifier tests: read-only, deterministic alignment."""
from __future__ import annotations

from app.services import verifier
from tests.fakes import FakeSpotify, FakeYT, expect, make_conn, sp_track, yt_track


def noop(done, total, msg=""):
    pass


def by(res):
    return {(r["spotify_position"], r["yt_position"]): r for r in res["results"]}


def make(sp_tracks, yt_tracks):
    sp = FakeSpotify()
    sp.add_playlist("P", "L", sp_tracks)
    yt = FakeYT()
    yt.seed("Y", "YL", yt_tracks)
    return sp, yt, make_conn()


def test_never_mutates_and_all_verified():
    a, b = sp_track("s1", "A"), sp_track("s2", "B")
    sp, yt, conn = make([a, b], [yt_track("v1", "A"), yt_track("v2", "B")])
    res = verifier.verify("P", "Y", sp, yt, conn, noop)
    assert yt.mutations == []
    assert res["summary"]["strong_match"] == 2 and res["summary"]["total"] == 2


def test_duplicates_paired_one_to_one():
    a = sp_track("s1", "A")
    sp, yt, conn = make([a, a], [yt_track("v1", "A"), yt_track("v1", "A")])
    res = verifier.verify("P", "Y", sp, yt, conn, noop)
    assert [(r["spotify_position"], r["yt_position"]) for r in res["results"]] == [(0, 0), (1, 1)]
    assert res["summary"]["extra"] == 0


def test_missing_and_extra_and_duplicate_extra():
    a, b = sp_track("s1", "A"), sp_track("s2", "B")
    sp, yt, conn = make([a, b], [yt_track("v1", "A"), yt_track("v1", "A"), yt_track("v9", "Zed", ("Q",))])
    res = verifier.verify("P", "Y", sp, yt, conn, noop)
    cls = [r["classification"] for r in res["results"]]
    assert cls == ["strong_match", "missing", "extra", "extra"]
    assert "duplicate of position 0" in res["results"][2]["reason"]
    assert res["summary"]["missing"] == 1 and res["summary"]["extra"] == 2
    assert res["summary"]["duplicate_extra"] == 1
    assert [r["idx"] for r in res["results"]] == [0, 1, 2, 3]


def test_out_of_order_detected():
    a, b = sp_track("s1", "A"), sp_track("s2", "B")
    sp, yt, conn = make([a, b], [yt_track("v2", "B"), yt_track("v1", "A")])
    res = verifier.verify("P", "Y", sp, yt, conn, noop)
    assert all("out of order" in r["reason"] for r in res["results"])
    assert all(r["classification"] == "strong_match" for r in res["results"])


def test_rerun_consistent_and_after_correction():
    a = sp_track("s1", "A")
    sp, yt, conn = make([a], [yt_track("vX", "A Live")])
    expect(conn, "P", 0, "A", "vX")
    r1 = verifier.verify("P", "Y", sp, yt, conn, noop)
    assert r1["results"][0]["classification"] in ("mismatch", "unverified")
    r1b = verifier.verify("P", "Y", sp, yt, conn, noop)
    strip = lambda r: [(x["spotify_position"], x["yt_position"], x["classification"], x["reason"])
                       for x in r["results"]]
    assert strip(r1) == strip(r1b)
    # simulate a correction on YT, then re-verify
    yt.seed("Y", "YL", [yt_track("vOK", "A")])
    r2 = verifier.verify("P", "Y", sp, yt, conn, noop)
    assert r2["results"][0]["classification"] == "strong_match"
    row = conn.execute("SELECT status, last_verified_at FROM track_mappings").fetchone()
    assert row["status"] == "strong_match" and row["last_verified_at"]
    assert yt.mutations == []


def test_refuses_when_spotify_reports_tracks_but_none_fetched():
    """An unreadable Spotify source must fail loudly, not report every YT
    entry as 'extra'."""
    import pytest
    from dataclasses import replace

    sp, yt, conn = make([], [yt_track("v1", "A"), yt_track("v2", "B")])
    sp._pl["P"] = replace(sp._pl["P"], track_count=2)
    with pytest.raises(RuntimeError, match="none could be read"):
        verifier.verify("P", "Y", sp, yt, conn, noop)
    assert conn.execute("SELECT COUNT(*) FROM verification_runs").fetchone()[0] == 0
    assert yt.mutations == []
