"""Firefox cookie login: profile discovery, cookie reading, refresh, retry.
All values are fake; no network."""
import json
import shutil
import sqlite3
import time

import pytest

from app import config
from app.adapters import firefox_cookies as fc
from app.adapters import ytmusic
from app.adapters.firefox_cookies import FirefoxCookieError

FUTURE = int(time.time()) + 86400
PAST = int(time.time()) - 86400


def make_cookies(profile, rows, wal=False):
    profile.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(profile / "cookies.sqlite"))
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE moz_cookies (name TEXT, value TEXT, host TEXT, expiry INTEGER)")
    conn.executemany("INSERT INTO moz_cookies VALUES (?,?,?,?)", rows)
    conn.commit()
    return conn  # caller keeps it open for the WAL case


SIGNED_IN = [("SAPISID", "fake-sapisid", ".youtube.com", FUTURE),
             ("__Secure-3PAPISID", "fake-3p", ".youtube.com", FUTURE)]


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch):
    monkeypatch.setattr(config, "FIREFOX_PROFILE_DIR", "")


def write_ini(ffdir, text):
    ffdir.mkdir(parents=True, exist_ok=True)
    (ffdir / "profiles.ini").write_text(text)


def test_profile_selection_prefers_install_default_over_flagged(tmp_path):
    ff = tmp_path / "ff"
    make_cookies(ff / "Profiles/real", SIGNED_IN).close()
    (ff / "Profiles/empty").mkdir(parents=True)
    write_ini(ff, "[Profile0]\nName=x\nIsRelative=1\nPath=Profiles/empty\nDefault=1\n\n"
                  "[Profile1]\nName=y\nIsRelative=1\nPath=Profiles/real\n\n"
                  "[Install123]\nDefault=Profiles/real\nLocked=1\n")
    assert fc.find_profile_dir(ff) == ff / "Profiles/real"


def test_profile_selection_skips_profiles_without_sapisid(tmp_path):
    ff = tmp_path / "ff"
    make_cookies(ff / "Profiles/a", [("other", "v", ".youtube.com", FUTURE)]).close()
    make_cookies(ff / "Profiles/b", SIGNED_IN).close()
    write_ini(ff, "[Install1]\nDefault=Profiles/a\n\n[Profile0]\nIsRelative=1\nPath=Profiles/b\n")
    assert fc.find_profile_dir(ff) == ff / "Profiles/b"


def test_find_profile_errors(tmp_path):
    with pytest.raises(FirefoxCookieError, match="not found"):
        fc.find_profile_dir(tmp_path / "nothing")
    ff = tmp_path / "ff"
    make_cookies(ff / "Profiles/a", []).close()
    write_ini(ff, "[Install1]\nDefault=Profiles/a\n")
    with pytest.raises(FirefoxCookieError, match="Not signed in"):
        fc.find_profile_dir(ff)


def test_env_override(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FIREFOX_PROFILE_DIR", str(tmp_path))
    assert fc.find_profile_dir() == tmp_path


def test_header_expiry_seconds_and_millis_dedupe(tmp_path):
    p = tmp_path / "p"
    make_cookies(p, SIGNED_IN + [
        ("old_s", "x", ".youtube.com", PAST),
        ("old_ms", "x", ".youtube.com", PAST * 1000),
        ("new_ms", "m", ".youtube.com", FUTURE * 1000),
        ("dup", "from-music", "music.youtube.com", FUTURE),
        ("dup", "from-dot", ".youtube.com", FUTURE),
        ("elsewhere", "x", ".example.com", FUTURE),
    ]).close()
    header = fc.youtube_cookie_header(p)
    names = [kv.split("=")[0] for kv in header.split("; ")]
    assert "old_s" not in names and "old_ms" not in names and "elsewhere" not in names
    assert "new_ms" in names
    assert names.count("dup") == 1 and "dup=from-dot" in header


def test_header_missing_sapisid(tmp_path):
    p = tmp_path / "p"
    make_cookies(p, [("SAPISID", "x", ".youtube.com", PAST), ("a", "b", ".youtube.com", FUTURE)]).close()
    with pytest.raises(FirefoxCookieError) as ei:
        fc.youtube_cookie_header(p)
    assert "Not signed in to YouTube in Firefox" in str(ei.value)
    assert "x" != str(ei.value) and "a=b" not in str(ei.value)


def test_wal_copy_reads_uncheckpointed_rows_and_cleans_up(tmp_path, monkeypatch):
    p = tmp_path / "p"
    conn = make_cookies(p, SIGNED_IN, wal=True)
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("INSERT INTO moz_cookies VALUES ('walonly','w','.youtube.com',?)", (FUTURE,))
    conn.commit()
    assert (p / "cookies.sqlite-wal").exists()
    made = []
    real = fc.tempfile.mkdtemp
    monkeypatch.setattr(fc.tempfile, "mkdtemp", lambda **kw: made.append(real(**kw)) or made[-1])
    header = fc.youtube_cookie_header(p)
    conn.close()
    assert "walonly=w" in header
    import os
    assert made and not os.path.exists(made[0])


# ---- adapter ---------------------------------------------------------------

@pytest.fixture
def adapter(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "YTMUSIC_AUTH_PATH", tmp_path / "data" / "auth.json")
    a = ytmusic.YTMusicAdapter()
    a.now = 1000.0
    a._clock = lambda: a.now
    return a


class FakeCookies:
    def __init__(self, header="SAPISID=s1; __Secure-3PAPISID=t1"):
        self.header, self.calls, self.error = header, 0, None

    def __call__(self, profile_dir=None):
        self.calls += 1
        if self.error:
            raise self.error
        return self.header


def read_cookie(path):
    return json.loads(path.read_text())["cookie"]


@pytest.fixture
def ff(monkeypatch):
    f = FakeCookies()
    monkeypatch.setattr(ytmusic.firefox_cookies, "youtube_cookie_header", f)
    return f


def test_setup_from_firefox_success_and_failure_keeps_old(adapter, ff, monkeypatch):
    config.ensure_data_dir()
    config.YTMUSIC_AUTH_PATH.write_text(json.dumps({"cookie": "OLD"}))
    monkeypatch.setattr(ytmusic, "YTMusic", lambda **kw: object())

    def bad(ytm):
        raise ytmusic.YTMusicAuthError("nope")
    monkeypatch.setattr(adapter, "_confirm_signed_in", bad)
    with pytest.raises(ytmusic.YTMusicAuthError):
        adapter.setup_from_firefox()
    assert read_cookie(config.YTMUSIC_AUTH_PATH) == "OLD"
    assert adapter.auth_source() is None
    assert [p.name for p in config.DATA_DIR.iterdir() if p.name.startswith(".ffauth")] == []

    monkeypatch.setattr(adapter, "_confirm_signed_in", lambda ytm: None)
    adapter.setup_from_firefox()
    assert read_cookie(config.YTMUSIC_AUTH_PATH) == ff.header
    assert oct(config.YTMUSIC_AUTH_PATH.stat().st_mode & 0o777) == "0o600"
    assert adapter.auth_source() == "firefox"
    assert adapter._kv_get(ytmusic.FIREFOX_SYNCED_KEY) is not None
    adapter.disconnect()
    assert adapter.auth_source() is None


def test_headers_setup_sets_source(adapter, monkeypatch):
    monkeypatch.setattr(ytmusic, "ytmusicapi_setup", lambda filepath, headers_raw: open(filepath, "w").write("{}"))
    adapter.setup_with_headers("x")
    assert adapter.auth_source() == "headers"


@pytest.fixture
def connected(adapter, ff, monkeypatch):
    monkeypatch.setattr(ytmusic, "YTMusic", lambda **kw: object())
    monkeypatch.setattr(adapter, "_confirm_signed_in", lambda ytm: None)
    adapter.setup_from_firefox()
    return adapter


def test_refresh_after_five_minutes_unchanged_vs_changed(connected, ff):
    a = connected
    calls0 = ff.calls
    a.now += 100
    a._get_client()
    assert ff.calls == calls0  # fresh: no re-read
    a.now += 400  # > 5 min since sync
    mtime = config.YTMUSIC_AUTH_PATH.stat().st_mtime_ns
    a._get_client()
    assert ff.calls == calls0 + 1
    assert config.YTMUSIC_AUTH_PATH.stat().st_mtime_ns == mtime  # unchanged: not rewritten
    assert float(a._kv_get(ytmusic.FIREFOX_SYNCED_KEY)) == a.now  # timestamp bumped
    a.now += 400
    ff.header = "SAPISID=s2; __Secure-3PAPISID=t2"
    a._get_client()
    assert read_cookie(config.YTMUSIC_AUTH_PATH) == ff.header


def test_refresh_failure_does_not_break_request(connected, ff, caplog):
    a = connected
    a.now += 400
    ff.error = FirefoxCookieError("Not signed in to YouTube in Firefox")
    a._get_client()  # must not raise
    assert read_cookie(config.YTMUSIC_AUTH_PATH) == "SAPISID=s1; __Secure-3PAPISID=t1"
    assert "s1" not in caplog.text
    n = ff.calls
    a.now += 10
    a._get_client()
    assert ff.calls == n  # failed attempt also throttled


def test_no_refresh_for_header_source(adapter, ff, monkeypatch):
    config.ensure_data_dir()
    config.YTMUSIC_AUTH_PATH.write_text("{}")
    adapter._set_source("headers")
    monkeypatch.setattr(ytmusic, "YTMusic", lambda **kw: object())
    adapter.now += 10_000
    adapter._get_client()
    assert ff.calls == 0


def test_auth_error_retries_once_and_throttles(connected, ff):
    a = connected
    outcomes = []

    def op():
        outcomes.append(1)
        if len(outcomes) == 1:
            raise ytmusic.YTMusicAuthError("rejected")
        return "ok"
    ff.header = "SAPISID=s9; __Secure-3PAPISID=t9"
    assert a._retry_auth(op) == "ok"
    assert len(outcomes) == 2
    assert read_cookie(config.YTMUSIC_AUTH_PATH) == ff.header

    # second rejection within 60 s: no forced refresh, no retry
    calls = ff.calls
    n = len(outcomes)

    def always():
        outcomes.append(1)
        raise ytmusic.YTMusicAuthError("rejected")
    with pytest.raises(ytmusic.YTMusicAuthError):
        a._retry_auth(always)
    assert ff.calls == calls and len(outcomes) == n + 1

    # after 60 s a forced refresh happens again, but only one retry
    a.now += 61
    with pytest.raises(ytmusic.YTMusicAuthError):
        a._retry_auth(always)
    assert ff.calls == calls + 1 and len(outcomes) == n + 3


def test_blocked_not_retried_and_headers_source_not_retried(connected, ff, adapter):
    a = connected
    calls = ff.calls

    def blocked():
        raise ytmusic.YTMusicBlocked("b", retry_after_s=60)
    with pytest.raises(ytmusic.YTMusicBlocked):
        a._retry_auth(blocked)
    assert ff.calls == calls
    a._set_source("headers")
    tries = []

    def auth():
        tries.append(1)
        raise ytmusic.YTMusicAuthError("x")
    with pytest.raises(ytmusic.YTMusicAuthError):
        a._retry_auth(auth)
    assert len(tries) == 1 and ff.calls == calls


def test_public_method_is_wrapped(connected, ff, monkeypatch):
    a = connected
    seq = []

    class C:
        def get_library_playlists(self, limit=None):
            seq.append(1)
            if len(seq) == 1:
                raise ytmusic.YTMusicAuthError("rejected")
            return [{"playlistId": "PL1", "title": "t", "count": 1}]
    monkeypatch.setattr(a, "_get_client", lambda: C())
    out = a.my_playlists()
    assert len(seq) == 2 and out[0].id == "PL1"


def test_firefox_route(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.routers import auth

    class Y:
        def __init__(self, err=None): self.err = err
        def setup_from_firefox(self):
            if self.err:
                raise self.err
    c = TestClient(app)
    monkeypatch.setattr(auth, "_get_ytmusic", lambda: Y())
    assert c.post("/api/auth/ytmusic/firefox").json() == {"ok": True}
    monkeypatch.setattr(auth, "_get_ytmusic", lambda: Y(FirefoxCookieError(fc.NOT_SIGNED_IN)))
    r = c.post("/api/auth/ytmusic/firefox")
    assert r.status_code == 400 and r.json()["detail"] == fc.NOT_SIGNED_IN


def test_written_auth_file_is_browser_auth(tmp_path):
    """Regression: with only cookie + x-goog-authuser ytmusicapi read the file
    as OAuth and YTMusic() raised. Uses the real ytmusicapi parser, no network."""
    from ytmusicapi import YTMusic
    from ytmusicapi.auth.types import AuthType
    from app.adapters.ytmusic import YTMusicAdapter
    p = tmp_path / "auth.json"
    YTMusicAdapter._write_auth_file(p, "SAPISID=fake; __Secure-3PAPISID=fake3p; SID=x")
    ytm = YTMusic(auth=str(p))
    assert ytm.auth_type == AuthType.BROWSER
    assert ytm.sapisid == "fake3p"


def test_header_requires_3papisid(tmp_path):
    p = tmp_path / "p"
    make_cookies(p, [("SAPISID", "x", ".youtube.com", FUTURE)]).close()
    with pytest.raises(FirefoxCookieError):
        fc.youtube_cookie_header(p)
