"""Read the signed-in YouTube session from a local Firefox profile.

Firefox keeps cookies in ``cookies.sqlite`` (WAL mode, locked while running),
so the database is copied -- with any -wal/-shm sidecars -- into a private
mkdtemp directory, read there, and the copy is always deleted.

SECURITY: cookie values never appear in logs or exception messages; only
names/counts do.
"""
from __future__ import annotations

import configparser
import shutil
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional

from .. import config

NOT_SIGNED_IN = ("Not signed in to YouTube in Firefox — open music.youtube.com "
                 "in Firefox and sign in")
_HOSTS = (".youtube.com", "youtube.com", "music.youtube.com", ".music.youtube.com")
_PREFERRED_HOST = ".youtube.com"
# ytmusicapi derives the SAPISIDHASH from __Secure-3PAPISID specifically.
_SAPISID_NAMES = ("__Secure-3PAPISID",)


class FirefoxCookieError(RuntimeError):
    """Firefox profile/cookies unavailable. Message is always safe to show."""


def default_firefox_dir() -> Path:
    mac = Path.home() / "Library" / "Application Support" / "Firefox"
    if mac.exists():
        return mac
    linux = Path.home() / ".mozilla" / "firefox"
    return linux if linux.exists() else mac


@contextmanager
def _db_copy(profile_dir: Path) -> Iterator[Optional[sqlite3.Connection]]:
    """Yield a connection to a private copy of cookies.sqlite (None if the
    profile has no cookies file). The copy is removed on exit."""
    src = Path(profile_dir) / "cookies.sqlite"
    if not src.is_file():
        yield None
        return
    tmp = Path(tempfile.mkdtemp(prefix="sym-ffcookies-"))  # 0700
    conn: Optional[sqlite3.Connection] = None
    try:
        for suffix in ("", "-wal", "-shm"):
            s = Path(str(src) + suffix)
            if s.is_file():
                shutil.copy2(s, tmp / ("cookies.sqlite" + suffix))
        conn = sqlite3.connect(str(tmp / "cookies.sqlite"))
        yield conn
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(tmp, ignore_errors=True)


def _expired(expiry: object, now: float) -> bool:
    try:
        exp = float(expiry)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if exp <= 0:
        return False  # session cookie
    if exp > 1e11:  # milliseconds (newer Firefox)
        exp /= 1000.0
    return exp < now


def _read_rows(conn: sqlite3.Connection) -> List[tuple]:
    marks = ",".join("?" * len(_HOSTS))
    return conn.execute(
        f"SELECT name, value, host, expiry FROM moz_cookies WHERE host IN ({marks})", _HOSTS
    ).fetchall()


def _has_sapisid(profile_dir: Path) -> bool:
    try:
        with _db_copy(profile_dir) as conn:
            if conn is None:
                return False
            now = time.time()
            return any(n in _SAPISID_NAMES and not _expired(exp, now)
                       for n, _v, _h, exp in _read_rows(conn))
    except (sqlite3.Error, OSError):
        return False


def _candidate_profiles(firefox_dir: Path) -> List[Path]:
    ini = firefox_dir / "profiles.ini"
    if not ini.is_file():
        return []
    cp = configparser.RawConfigParser()
    try:
        cp.read(ini, encoding="utf-8")
    except configparser.Error:
        return []

    def resolve(path: str, is_rel: bool) -> Path:
        p = Path(path)
        return firefox_dir / p if is_rel else p

    out: List[Path] = []
    for sec in cp.sections():
        if sec.startswith("Install") and cp.has_option(sec, "Default"):
            out.append(resolve(cp.get(sec, "Default"), True))
    for sec in cp.sections():
        if sec.startswith("Profile") and cp.has_option(sec, "Path"):
            rel = cp.get(sec, "IsRelative", fallback="1").strip() != "0"
            out.append(resolve(cp.get(sec, "Path"), rel))
    seen, uniq = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def find_profile_dir(firefox_dir: Optional[Path] = None) -> Path:
    """The Firefox profile holding a YouTube login. ``FIREFOX_PROFILE_DIR``
    overrides discovery. Otherwise the install-default profile is preferred,
    then the others; the first with a YouTube __Secure-3PAPISID cookie wins."""
    if config.FIREFOX_PROFILE_DIR:
        p = Path(config.FIREFOX_PROFILE_DIR).expanduser()
        if not p.is_dir():
            raise FirefoxCookieError("FIREFOX_PROFILE_DIR does not point to a directory.")
        return p
    base = firefox_dir or default_firefox_dir()
    if not (base / "profiles.ini").is_file():
        raise FirefoxCookieError("Firefox profile not found — is Firefox installed and has it been run?")
    candidates = [p for p in _candidate_profiles(base) if p.is_dir()]
    if not candidates:
        raise FirefoxCookieError("No Firefox profile found in profiles.ini.")
    for p in candidates:
        if _has_sapisid(p):
            return p
    raise FirefoxCookieError(NOT_SIGNED_IN)


def youtube_cookie_header(profile_dir: Optional[Path] = None) -> str:
    """``name=value; ...`` for the YouTube cookies in the profile."""
    profile = Path(profile_dir) if profile_dir else find_profile_dir()
    try:
        with _db_copy(profile) as conn:
            if conn is None:
                raise FirefoxCookieError("Firefox cookie database not found in the profile.")
            rows = _read_rows(conn)
    except sqlite3.Error as exc:
        raise FirefoxCookieError("Could not read the Firefox cookie database.") from exc
    now = time.time()
    by_name: dict = {}
    for name, value, host, expiry in rows:
        if _expired(expiry, now) or not name:
            continue
        cur = by_name.get(name)
        if cur is None or (host == _PREFERRED_HOST and cur[1] != _PREFERRED_HOST):
            by_name[name] = (value, host)
    if not any(n in by_name for n in _SAPISID_NAMES):
        raise FirefoxCookieError(NOT_SIGNED_IN)
    return "; ".join(f"{n}={v[0]}" for n, v in by_name.items())
