"""Cache sync: full-library refresh prunes YT playlists that no longer exist."""
from __future__ import annotations

import json

import pytest

from app.adapters.interfaces import PlaylistSummary
from app.services import catalog, overview, wiper
from tests.fakes import FakeSpotify, FakeYT, make_conn, sp_track, yt_track


def _count(conn, sql, *args):
    return conn.execute(sql, args).fetchone()[0]


def _add_yt(conn, pid, title, n=0):
    conn.execute("INSERT INTO yt_playlists (id, title, track_count) VALUES (?,?,?)", (pid, title, n))
    conn.execute("INSERT INTO yt_playlist_items (playlist_id, position, video_id) VALUES (?,?,?)", (pid, 0, "x"))


def test_stale_row_pruned_with_items_and_links():
    conn = make_conn()
    _add_yt(conn, "KEEP", "Keep", 1)
    _add_yt(conn, "GONE", "Gone", 0)
    conn.execute("INSERT INTO playlist_links (spotify_playlist_id, yt_playlist_id, created_at)"
                 " VALUES ('s1','GONE','t'),('s2','KEEP','t')")
    conn.execute("INSERT INTO verification_runs (id, spotify_playlist_id, yt_playlist_id, started_at)"
                 " VALUES ('r1','s1','GONE','t')")
    conn.commit()
    n = catalog.sync_yt_playlists(conn, [PlaylistSummary(id="KEEP", name="Keep2", description="", track_count=3)])
    assert n == 1
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlists WHERE id='GONE'") == 0
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlist_items WHERE playlist_id='GONE'") == 0
    assert _count(conn, "SELECT COUNT(*) FROM playlist_links WHERE yt_playlist_id='GONE'") == 0
    assert _count(conn, "SELECT COUNT(*) FROM playlist_links WHERE yt_playlist_id='KEEP'") == 1
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlist_items WHERE playlist_id='KEEP'") == 1
    assert conn.execute("SELECT title, track_count FROM yt_playlists WHERE id='KEEP'").fetchone()[:] == ("Keep2", 3)
    assert _count(conn, "SELECT COUNT(*) FROM verification_runs") == 1  # history kept
    log = conn.execute("SELECT detail FROM operation_log WHERE operation='ytmusic_cache_prune'").fetchall()
    assert len(log) == 1 and json.loads(log[0][0])["ids"] == ["GONE"]


def test_no_prune_no_log():
    conn = make_conn()
    _add_yt(conn, "A", "A")
    assert catalog.sync_yt_playlists(conn, [PlaylistSummary(id="A", name="A", description="", track_count=0)]) == 0
    assert _count(conn, "SELECT COUNT(*) FROM operation_log") == 0


def test_empty_library_with_cache_is_refused_not_pruned():
    conn = make_conn()
    _add_yt(conn, "A", "A")
    conn.commit()
    with pytest.raises(RuntimeError):
        catalog.sync_yt_playlists(conn, [])
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlists") == 1


def test_overview_ghost_flips_to_not_imported():
    sp, yt, conn = FakeSpotify(), FakeYT(), make_conn()
    sp.add_playlist("P", "Mix", [sp_track("s1", "Alpha")])
    conn.execute("INSERT INTO yt_playlists (id, title, track_count) VALUES ('GHOST','Mix',0)")
    conn.execute("INSERT INTO spotify_playlists (id, name, track_count) VALUES ('P','Mix',1)")
    conn.commit()
    assert overview.overview_row(conn, "P")["status"] == "partial"
    yt.seed("OTHER", "Other", [])  # library is non-empty but the ghost is gone
    overview.refresh_caches(sp, yt, conn)
    assert overview.overview_row(conn, "P")["status"] == "not_imported"


def test_adapter_failure_prunes_nothing():
    sp, yt, conn = FakeSpotify(), FakeYT(), make_conn()
    _add_yt(conn, "OLD", "Old")
    conn.commit()

    def boom():
        raise RuntimeError("auth expired")
    yt.my_playlists = boom
    with pytest.raises(RuntimeError):
        overview.refresh_caches(sp, yt, conn)
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlists WHERE id='OLD'") == 1
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlist_items WHERE playlist_id='OLD'") == 1


def test_single_upsert_does_not_prune():
    conn = make_conn()
    _add_yt(conn, "OLD", "Old")
    conn.commit()
    catalog.upsert_yt_playlist(conn, "NEW", "New", "", 2)
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlists") == 2
    assert _count(conn, "SELECT COUNT(*) FROM operation_log") == 0


def test_wiper_delete_still_works():
    yt, conn = FakeYT(), make_conn()
    yt.seed("PL1", "One", [yt_track("a", "A")])
    _add_yt(conn, "PL1", "One", 1)
    conn.execute("INSERT INTO playlist_links (spotify_playlist_id, yt_playlist_id, created_at) VALUES ('s','PL1','t')")
    conn.commit()
    res = wiper.wipe(yt, conn, ["PL1"], "delete", lambda *a: None)
    assert len(res["done"]) == 1
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlists") == 0
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlist_items") == 0
    assert _count(conn, "SELECT COUNT(*) FROM playlist_links") == 0
