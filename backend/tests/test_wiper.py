from app import db
from app.services import wiper
from tests.fakes import FakeYT, make_conn, yt_track


def _setup():
    yt = FakeYT()
    yt.seed("PL1", "One", [yt_track("a", "A"), yt_track("b", "B")])
    yt.seed("PL2", "Two", [yt_track("c", "C")])
    conn = make_conn()
    for pid, title, n in (("PL1", "One", 2), ("PL2", "Two", 1)):
        conn.execute("INSERT INTO yt_playlists (id, title, track_count) VALUES (?,?,?)", (pid, title, n))
        conn.execute("INSERT INTO yt_playlist_items (playlist_id, position, video_id) VALUES (?,?,?)",
                     (pid, 0, "x"))
    conn.execute("INSERT INTO playlist_links (spotify_playlist_id, yt_playlist_id, created_at) VALUES"
                 " ('s1','PL1','t'),('s2','PL2','t')")
    conn.commit()
    return yt, conn


def _noop(*a):
    pass


def _count(conn, sql, *args):
    return conn.execute(sql, args).fetchone()[0]


def test_delete_success_and_cleanup():
    yt, conn = _setup()
    progress = []
    res = wiper.wipe(yt, conn, ["PL1"], "delete", lambda d, t, m: progress.append((d, t)))
    assert res == {"done": [{"id": "PL1", "title": "One", "mode": "delete"}], "failed": []}
    assert progress == [(1, 1)]
    assert "PL1" not in yt._pl and "PL2" in yt._pl
    assert _count(conn, "SELECT COUNT(*) FROM playlist_links WHERE yt_playlist_id='PL1'") == 0
    assert _count(conn, "SELECT COUNT(*) FROM playlist_links WHERE yt_playlist_id='PL2'") == 1
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlists WHERE id='PL1'") == 0
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlist_items WHERE playlist_id='PL1'") == 0
    assert _count(conn, "SELECT COUNT(*) FROM operation_log WHERE operation='ytmusic_wipe_delete'") == 1


def test_clear_success():
    yt, conn = _setup()
    res = wiper.wipe(yt, conn, ["PL1"], "clear", _noop)
    assert res["done"] == [{"id": "PL1", "title": "One", "mode": "clear", "removed": 2}]
    assert yt.order("PL1") == []
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlist_items WHERE playlist_id='PL1'") == 0
    assert _count(conn, "SELECT track_count FROM yt_playlists WHERE id='PL1'") == 0
    assert _count(conn, "SELECT COUNT(*) FROM playlist_links WHERE yt_playlist_id='PL1'") == 1
    assert _count(conn, "SELECT COUNT(*) FROM operation_log WHERE operation='ytmusic_wipe_clear'") == 1


def test_protected_ids_refused_without_adapter_call():
    yt, conn = _setup()
    res = wiper.wipe(yt, conn, ["LM", "SE", "RDabc"], "delete", _noop)
    assert res["done"] == []
    assert [f["id"] for f in res["failed"]] == ["LM", "SE", "RDabc"]
    assert all("rotected" in f["error"] for f in res["failed"])
    assert yt.calls == []


def test_partial_failure_continues():
    yt, conn = _setup()
    yt._fail_on = {"delete_playlist": 1}
    res = wiper.wipe(yt, conn, ["PL1", "PL2"], "delete", _noop)
    assert [f["id"] for f in res["failed"]] == ["PL1"]
    assert "simulated failure" in res["failed"][0]["error"]
    assert [d["id"] for d in res["done"]] == ["PL2"]
    # failed playlist keeps its local rows
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlists WHERE id='PL1'") == 1
    assert _count(conn, "SELECT COUNT(*) FROM playlist_links WHERE yt_playlist_id='PL1'") == 1
    assert _count(conn, "SELECT COUNT(*) FROM yt_playlists WHERE id='PL2'") == 0


def test_title_falls_back_to_id():
    yt, conn = _setup()
    yt.seed("PL9", "Nine", [])
    res = wiper.wipe(yt, conn, ["PL9"], "clear", _noop)
    assert res["done"][0]["title"] == "PL9"
