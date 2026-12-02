"""Empty-library guard (adapter + cache sync) and link restoration from the log."""
from __future__ import annotations

import json

import pytest

from app import db
from app.adapters.interfaces import PlaylistSummary
from app.adapters.ytmusic import YTMusicAdapter, YTMusicAuthError
from app.services import catalog, repair
from tests.fakes import FakeYT, make_conn, yt_track


# -- adapter --------------------------------------------------------------------------

class _Client:
    def __init__(self, playlists, account=None, account_exc=None):
        self._p, self._a, self._e = playlists, account, account_exc

    def get_library_playlists(self, limit=None):
        return self._p

    def get_account_info(self):
        if self._e:
            raise self._e
        return self._a


def _adapter(c):
    a = YTMusicAdapter()
    a._client = c
    return a


def test_empty_library_logged_out_raises_auth_error():
    with pytest.raises(YTMusicAuthError, match="Reconnect"):
        _adapter(_Client([], account_exc=KeyError("activeAccountHeaderRenderer"))).my_playlists()


def test_empty_library_unconfirmable_raises_auth_error():
    with pytest.raises(YTMusicAuthError):
        _adapter(_Client([], account={"accountName": None})).my_playlists()


def test_empty_library_signed_in_returns_empty():
    assert _adapter(_Client([], account={"accountName": "Me"})).my_playlists() == []


def test_non_empty_library_makes_no_account_call():
    c = _Client([{"playlistId": "PL1", "title": "A", "count": "1"}], account_exc=KeyError("x"))
    assert [p.id for p in _adapter(c).my_playlists()] == ["PL1"]


# -- sync guard -----------------------------------------------------------------------

def _seed(conn, ids, links):
    for i in ids:
        conn.execute("INSERT INTO yt_playlists (id, title, track_count) VALUES (?,?,0)", (i, i))
    for sid, yid in links:
        conn.execute("INSERT INTO playlist_links (spotify_playlist_id, yt_playlist_id, created_at)"
                     " VALUES (?,?,'t')", (sid, yid))
    conn.commit()


def _n(conn, sql):
    return conn.execute(sql).fetchone()[0]


def test_empty_summaries_with_cache_refused_nothing_deleted():
    conn = make_conn()
    _seed(conn, ["A", "B"], [("s1", "A"), ("s2", "B")])
    with pytest.raises(RuntimeError, match="nothing was removed"):
        catalog.sync_yt_playlists(conn, [])
    assert _n(conn, "SELECT COUNT(*) FROM yt_playlists") == 2
    assert _n(conn, "SELECT COUNT(*) FROM playlist_links") == 2
    d = json.loads(conn.execute(
        "SELECT detail FROM operation_log WHERE operation='ytmusic_cache_prune_refused'").fetchone()[0])
    assert d["reason"] == "empty library"


def test_all_links_would_vanish_refused():
    conn = make_conn()
    _seed(conn, ["A", "B", "C"], [("s1", "A"), ("s2", "B")])
    with pytest.raises(RuntimeError):
        catalog.sync_yt_playlists(conn, [PlaylistSummary(id="C", name="C", description="", track_count=0)])
    assert _n(conn, "SELECT COUNT(*) FROM playlist_links") == 2
    assert _n(conn, "SELECT COUNT(*) FROM yt_playlists") == 3


def test_single_genuine_deletion_still_prunes():
    conn = make_conn()
    _seed(conn, ["A", "B"], [("s1", "A"), ("s2", "B")])
    n = catalog.sync_yt_playlists(conn, [PlaylistSummary(id="A", name="A", description="", track_count=0)])
    assert n == 1 and _n(conn, "SELECT COUNT(*) FROM playlist_links") == 1


def test_empty_cache_and_empty_library_ok():
    conn = make_conn()
    assert catalog.sync_yt_playlists(conn, []) == 0


# -- repair: restore lost links -------------------------------------------------------

def _setup():
    conn, yt = make_conn(), FakeYT()
    for sid in ("S1", "S2", "S3", "S4"):
        conn.execute("INSERT INTO spotify_playlists (id, name, track_count) VALUES (?,?,1)", (sid, "N" + sid))
    yt.seed("Y1", "one", [yt_track("v1", "a")])
    yt.seed("Y2", "two", [yt_track("v2", "b")])
    yt.seed("Y3", "three", [yt_track("v3", "c")])
    yt.seed("Y3b", "three b", [yt_track("v4", "d")])
    yt.seed("Y4", "four", [yt_track("v5", "e")])
    conn.commit()
    return conn, yt


def _log(conn, op, sid, yid):
    db.log_op(conn, op, {"spotify_playlist_id": sid, "yt_playlist_id": yid})


def test_links_restored_from_log_sources_and_conflicts_reviewed():
    conn, yt = _setup()
    _log(conn, "verify.run", "S1", "Y1")
    _log(conn, "import.resume.plan", "S2", "Y2")
    _log(conn, "import.repair.link", "S3", "Y3")
    _log(conn, "verify.run", "S3", "Y3b")          # most recent for S3
    _log(conn, "verify.run", "S4", "GONE")          # not in the YT library
    _log(conn, "verify.run", "NOSP", "Y4")          # unknown Spotify playlist
    p = repair.plan(yt, conn)
    got = {(e["spotify_playlist_id"], e["yt_playlist_id"]) for e in p["link"]}
    assert got == {("S1", "Y1"), ("S2", "Y2"), ("S3", "Y3b")}
    assert [(e["yt_playlist_id"]) for e in p["review"]] == ["Y3"]
    assert p["delete_duplicate"] == []
    assert _n(conn, "SELECT COUNT(*) FROM playlist_links") == 0  # dry run


def test_existing_links_are_respected_and_apply_links():
    conn, yt = _setup()
    catalog.create_link(conn, "S1", "Y2")           # Y2 linked elsewhere; S1 already linked
    _log(conn, "verify.run", "S1", "Y1")
    _log(conn, "verify.run", "S2", "Y2")
    _log(conn, "verify.run", "S4", "Y4")
    res = repair.apply(yt, conn, lambda *a: None)
    assert [e["yt_playlist_id"] for e in res["linked"]] == ["Y4"]
    assert res["deleted"] == [] and yt.mutations == []
    links = dict(conn.execute("SELECT spotify_playlist_id, yt_playlist_id FROM playlist_links").fetchall())
    assert links == {"S1": "Y2", "S4": "Y4"}


def test_new_sources_never_delete_even_when_empty():
    conn, yt = _setup()
    yt.seed("Y5", "empty", [])
    _log(conn, "verify.run", "S1", "Y1")
    _log(conn, "verify.run", "S1", "Y5")
    p = repair.plan(yt, conn)
    assert p["delete_duplicate"] == []
    assert [e["yt_playlist_id"] for e in p["link"]] == ["Y5"]
    assert [e["yt_playlist_id"] for e in p["review"]] == ["Y1"]
