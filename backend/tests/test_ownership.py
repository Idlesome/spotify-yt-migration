"""Ownership (playlists by others) tests."""
from __future__ import annotations

import sqlite3

from app import config, db
from app.adapters.spotify import SpotifyAdapter
from app.services import catalog, overview
from tests.fakes import FakeSpotify, FakeYT, make_conn, sp_track, yt_track


def noop(done, total, msg=""):
    pass


def test_owner_id_mapped_from_payload():
    s = SpotifyAdapter._to_playlist_summary(
        {"id": "p", "name": "N", "items": {"total": 1}, "owner": {"id": "bob", "display_name": "Bob"}})
    assert s.owner == "Bob" and s.owner_id == "bob"
    s2 = SpotifyAdapter._to_playlist_summary({"id": "p", "name": "N", "items": {"total": 1}})
    assert s2.owner_id is None


def test_migration_adds_column_without_data_loss(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE spotify_playlists (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT,"
                " snapshot_id TEXT, owner TEXT, track_count INTEGER, fetched_at TEXT)")
    old.execute("INSERT INTO spotify_playlists (id, name, owner, track_count) VALUES ('P','Mix','Me',3)")
    old.commit()
    old.close()
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(config, "ensure_data_dir", lambda: None)
    for _ in range(2):  # idempotent
        conn = db.connect()
        cols = [r[1] for r in conn.execute("PRAGMA table_info(spotify_playlists)")]
        assert cols.count("owner_id") == 1
        row = conn.execute("SELECT * FROM spotify_playlists WHERE id='P'").fetchone()
        assert row["name"] == "Mix" and row["track_count"] == 3 and row["owner_id"] is None
        conn.close()


def _setup():
    sp, yt, conn = FakeSpotify(), FakeYT(), make_conn()
    a = sp_track("s1", "Alpha")
    sp.add_playlist("MINE", "Mine", [a])
    sp.add_playlist("THEIRS", "Theirs", [a], owner_id="bob", owner="Bob")
    yt.search_results["Alpha Artist"] = [yt_track("vA", "Alpha")]
    return sp, yt, conn


def test_overview_owned_flag():
    sp, yt, conn = _setup()
    overview.refresh_caches(sp, yt, conn)
    rows = {r["spotify"]["id"]: r["spotify"] for r in overview.compute_overview(conn)}
    assert rows["MINE"]["owned"] is True and rows["THEIRS"]["owned"] is False
    assert rows["THEIRS"]["owner_id"] == "bob"
    assert overview.detail(conn, "THEIRS")["spotify"]["owned"] is False


def test_unknown_ids_treated_as_owned():
    sp, yt, conn = _setup()
    sp.user_id = None
    overview.refresh_caches(sp, yt, conn)
    assert all(r["spotify"]["owned"] for r in overview.compute_overview(conn))
    sp2, yt2, conn2 = _setup()
    sp2.add_playlist("NOID", "No id", [sp_track("s9", "Z")], owner_id=None)
    overview.refresh_caches(sp2, yt2, conn2)
    by = {r["spotify"]["id"]: r["spotify"]["owned"] for r in overview.compute_overview(conn2)}
    assert by["NOID"] is True and by["THEIRS"] is False


def test_import_all_excludes_others_by_default():
    sp, yt, conn = _setup()
    res = overview.import_all(sp, yt, conn, noop)
    assert [i["spotify_playlist_id"] for i in res["imported"]] == ["MINE"]
    skipped = {s["spotify_playlist_id"]: s["reason"] for s in res["skipped"]}
    assert skipped["THEIRS"] == "created by someone else (Bob)"


def test_import_all_include_others():
    sp, yt, conn = _setup()
    res = overview.import_all(sp, yt, conn, noop, include_others=True)
    assert {i["spotify_playlist_id"] for i in res["imported"]} == {"MINE", "THEIRS"}


def test_include_partial_respects_ownership():
    def build():
        sp, yt, conn = _setup()
        a, b = sp_track("s1", "Alpha"), sp_track("s2", "Beta")
        sp.add_playlist("PM", "PartMine", [a, b])
        sp.add_playlist("PT", "PartTheirs", [a, b], owner_id="bob", owner="Bob")
        yt.search_results["Beta Artist"] = [yt_track("vB", "Beta")]
        yt.seed("YPM", "PartMine", [yt_track("vA", "Alpha")])
        yt.seed("YPT", "PartTheirs", [yt_track("vA", "Alpha")])
        return sp, yt, conn

    sp, yt, conn = build()
    res = overview.import_all(sp, yt, conn, noop, include_partial=True)
    assert {r["spotify_playlist_id"] for r in res["resumed"]} == {"PM"}
    assert any(s["spotify_playlist_id"] == "PT" and "someone else" in s["reason"] for s in res["skipped"])

    sp, yt, conn = build()
    res = overview.import_all(sp, yt, conn, noop, include_partial=True, include_others=True)
    assert {r["spotify_playlist_id"] for r in res["resumed"]} == {"PM", "PT"}
