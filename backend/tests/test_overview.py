"""Import overview + import-all tests (fake ports, in-memory db)."""
from __future__ import annotations

from app import db
from app.services import catalog, overview
from tests.fakes import FakeSpotify, FakeYT, make_conn, sp_track, yt_track


def noop(done, total, msg=""):
    pass


def add_sp(conn, pid, name, count):
    conn.execute("INSERT INTO spotify_playlists (id, name, track_count) VALUES (?,?,?)", (pid, name, count))


def add_yt(conn, yid, title, count):
    conn.execute("INSERT INTO yt_playlists (id, title, track_count) VALUES (?,?,?)", (yid, title, count))


def add_map(conn, pid, pos, proposed):
    conn.execute(
        "INSERT INTO track_mappings (id, spotify_playlist_id, position, spotify_track_id, spotify_title,"
        " spotify_artists, status, proposed_video_id) VALUES (?,?,?,?,?,?,?,?)",
        (db.new_id(), pid, pos, f"s{pos}", f"T{pos}", "[]", "strong_match" if proposed else "missing", proposed))


def row(conn, pid):
    return overview.overview_row(conn, pid)


def test_not_imported():
    conn = make_conn()
    add_sp(conn, "P", "Mix", 5)
    r = row(conn, "P")
    assert r["status"] == "not_imported" and r["yt"] is None and not r["linked"]
    assert r["ambiguous_yt_ids"] == [] and not r["prepared"] and r["unmatched_count"] is None


def test_imported_via_link():
    conn = make_conn()
    add_sp(conn, "P", "Mix", 3)
    add_yt(conn, "Y", "Different title", 3)
    catalog.create_link(conn, "P", "Y")
    r = row(conn, "P")
    assert r["status"] == "imported" and r["linked"] and r["yt"]["id"] == "Y"


def test_link_to_deleted_yt_falls_back():
    conn = make_conn()
    add_sp(conn, "P", "Mix", 3)
    catalog.create_link(conn, "P", "gone")
    assert row(conn, "P")["status"] == "not_imported"


def test_imported_via_exact_name():
    conn = make_conn()
    add_sp(conn, "P", "Mix", 3)
    add_yt(conn, "Y", "Mix", 4)
    r = row(conn, "P")
    assert r["status"] == "imported" and not r["linked"] and r["yt"]["id"] == "Y"


def test_partial_by_count():
    conn = make_conn()
    add_sp(conn, "P", "Mix", 42)
    add_yt(conn, "Y", "Mix", 38)
    r = row(conn, "P")
    assert r["status"] == "partial" and "38 of 42" in r["reason"]


def test_partial_by_unmatched_mappings():
    conn = make_conn()
    add_sp(conn, "P", "Mix", 3)
    add_yt(conn, "Y", "Mix", 3)
    add_map(conn, "P", 0, "v1")
    add_map(conn, "P", 1, "v2")
    add_map(conn, "P", 2, None)
    r = row(conn, "P")
    assert r["status"] == "partial" and r["prepared"] and r["unmatched_count"] == 1
    assert "1 unmatched" in r["reason"]


def test_imported_with_all_mappings_matched():
    conn = make_conn()
    add_sp(conn, "P", "Mix", 2)
    add_yt(conn, "Y", "Mix", 2)
    add_map(conn, "P", 0, "v1")
    add_map(conn, "P", 1, "v2")
    assert row(conn, "P")["status"] == "imported"


def test_ambiguous_duplicate_names():
    conn = make_conn()
    add_sp(conn, "P", "Mix", 2)
    add_yt(conn, "Y1", "Mix", 2)
    add_yt(conn, "Y2", "Mix", 2)
    r = row(conn, "P")
    assert r["status"] == "not_imported" and r["yt"] is None
    assert sorted(r["ambiguous_yt_ids"]) == ["Y1", "Y2"] and r["reason"]


def test_case_sensitive_and_untrimmed():
    conn = make_conn()
    add_sp(conn, "P", "Chill", 2)
    add_sp(conn, "Q", "Mix", 2)
    add_yt(conn, "Y", "chill", 2)
    add_yt(conn, "Z", "Mix ", 2)
    assert row(conn, "P")["status"] == "not_imported"
    assert row(conn, "Q")["status"] == "not_imported"


def test_detail_includes_mappings_and_items():
    sp, yt, conn = FakeSpotify(), FakeYT(), make_conn()
    t = yt_track("v1", "Alpha")
    yt.seed("Y", "Mix", [t])
    add_sp(conn, "P", "Mix", 1)
    catalog.upsert_yt_playlist(conn, "Y", "Mix", "", 1)
    catalog.upsert_yt_items(conn, "Y", yt.playlist_items("Y"))
    d = overview.detail(conn, "P")
    assert d["mappings"] == [] and d["yt_items"][0]["title"] == "Alpha"
    assert overview.detail(conn, "nope") is None


def test_import_all():
    sp, yt, conn = FakeSpotify(), FakeYT(), make_conn()
    a, b = sp_track("s1", "Alpha"), sp_track("s2", "Beta")
    sp.add_playlist("NEW1", "New One", [a])
    sp.add_playlist("BAD", "Bad", [b])
    sp.add_playlist("NEW2", "New Two", [a, b])
    sp.add_playlist("DONE", "Done", [a])
    sp.add_playlist("PART", "Part", [a, b])
    sp.add_playlist("AMB", "Amb", [a])
    yt.search_results["Alpha Artist"] = [yt_track("vA", "Alpha")]
    yt.search_results["Beta Artist"] = [yt_track("vB", "Beta")]
    yt.seed("YD", "Done", [yt_track("vA", "Alpha")])
    yt.seed("YP", "Part", [yt_track("vA", "Alpha")])
    yt.seed("YA1", "Amb", [])
    yt.seed("YA2", "Amb", [])

    # simulate a failure while preparing BAD
    real_prepare = overview.importer.prepare

    def prepare(pid, *args, **kw):
        if pid == "BAD":
            raise RuntimeError("boom")
        return real_prepare(pid, *args, **kw)

    overview.importer.prepare = prepare
    try:
        res = overview.import_all(sp, yt, conn, noop)
    finally:
        overview.importer.prepare = real_prepare

    assert [i["name"] for i in res["imported"]] == ["New One", "New Two"]  # sorted by name; BAD skipped over
    assert [f["name"] for f in res["failed"]] == ["Bad"]
    assert res["failed"][0]["error"] == "boom"
    assert {s["name"] for s in res["skipped"]} == {"Done", "Part", "Amb"}
    assert all(s["reason"] for s in res["skipped"])
    created = yt.calls_to("create_playlist")
    assert sorted(c["title"] for c in created) == ["New One", "New Two"]
    assert res["imported"][1]["added"] == 2 and res["imported"][1]["skipped_count"] == 0
    # nothing added to existing playlists
    assert all(c["playlist_id"] not in ("YD", "YP", "YA1", "YA2") for c in yt.calls_to("add_items"))
    # imported ones now report as imported
    by = {r["spotify"]["name"]: r["status"] for r in overview.compute_overview(conn)}
    assert by["New One"] == "imported" and by["New Two"] == "imported" and by["Bad"] == "not_imported"
    # second run imports only Bad (still failing) -> no duplicates of the others
    n = len(yt.calls_to("create_playlist"))
    overview.importer.prepare = prepare
    try:
        overview.import_all(sp, yt, conn, noop)
    finally:
        overview.importer.prepare = real_prepare
    assert len(yt.calls_to("create_playlist")) == n
