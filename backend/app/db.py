"""SQLite persistence layer.

Single-file local database. JSON columns hold lists/dicts serialised with
json.dumps. All timestamps are ISO-8601 UTC strings.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spotify_playlists (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  description TEXT,
  snapshot_id TEXT,
  owner TEXT,
  owner_id TEXT,
  track_count INTEGER,
  fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS spotify_tracks (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  artists TEXT NOT NULL,          -- JSON array of artist names
  album TEXT,
  duration_ms INTEGER,
  isrc TEXT,
  raw TEXT                        -- original API payload for auditing
);

CREATE TABLE IF NOT EXISTS spotify_playlist_items (
  playlist_id TEXT NOT NULL,
  position INTEGER NOT NULL,
  track_id TEXT NOT NULL,
  PRIMARY KEY (playlist_id, position)
);

CREATE TABLE IF NOT EXISTS yt_playlists (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  description TEXT,
  track_count INTEGER,
  fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS yt_playlist_items (
  playlist_id TEXT NOT NULL,
  position INTEGER NOT NULL,
  video_id TEXT NOT NULL,
  set_video_id TEXT,
  title TEXT,
  artists TEXT,                   -- JSON array
  album TEXT,
  duration_ms INTEGER,
  PRIMARY KEY (playlist_id, position)
);

CREATE TABLE IF NOT EXISTS playlist_links (
  spotify_playlist_id TEXT PRIMARY KEY,
  yt_playlist_id TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS track_mappings (
  id TEXT PRIMARY KEY,
  spotify_playlist_id TEXT NOT NULL,
  position INTEGER NOT NULL,      -- position in the Spotify playlist
  spotify_track_id TEXT NOT NULL,
  spotify_isrc TEXT,
  spotify_title TEXT NOT NULL,
  spotify_artists TEXT NOT NULL,  -- JSON array
  spotify_album TEXT,
  spotify_duration_ms INTEGER,
  youtube_video_id TEXT,
  youtube_set_video_id TEXT,
  youtube_title TEXT,
  youtube_artists TEXT,           -- JSON array
  youtube_duration_ms INTEGER,
  status TEXT NOT NULL,           -- verified|strong_match|mismatch|unverified|missing|corrected|dismissed
  match_method TEXT,
  reason TEXT,
  candidates TEXT,                -- JSON array of candidate dicts kept for manual review
  proposed_video_id TEXT,
  last_verified_at TEXT,
  UNIQUE (spotify_playlist_id, position)
);

CREATE TABLE IF NOT EXISTS verification_runs (
  id TEXT PRIMARY KEY,
  spotify_playlist_id TEXT NOT NULL,
  yt_playlist_id TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  summary TEXT                    -- JSON {classification: count, ...}
);

CREATE TABLE IF NOT EXISTS verification_results (
  run_id TEXT NOT NULL,
  idx INTEGER NOT NULL,
  spotify_position INTEGER,
  yt_position INTEGER,
  classification TEXT NOT NULL,
  reason TEXT NOT NULL,
  data TEXT NOT NULL,             -- JSON comparison detail (both sides' metadata)
  PRIMARY KEY (run_id, idx)
);

CREATE TABLE IF NOT EXISTS corrections (
  id TEXT PRIMARY KEY,
  yt_playlist_id TEXT NOT NULL,
  run_id TEXT,
  result_idx INTEGER,
  spotify_track_id TEXT,
  old_video_id TEXT,
  old_set_video_id TEXT,
  new_video_id TEXT NOT NULL,
  new_set_video_id TEXT,
  target_position INTEGER,
  status TEXT NOT NULL,           -- pending|added|moved|old_removed|verified|failed
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS operation_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  operation TEXT NOT NULL,
  detail TEXT NOT NULL            -- JSON; must never contain tokens or cookies
);

-- Tracks the user marked "no YT match, ignore it". Per Spotify track, global
-- across playlists; import/verify treat them as resolved, never search them.
CREATE TABLE IF NOT EXISTS dismissed_tracks (
  spotify_track_id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL
);

-- Review "add in background" queue; survives restarts. One row per
-- (playlist, position): re-approving a position replaces its row.
CREATE TABLE IF NOT EXISTS review_add_queue (
  id TEXT PRIMARY KEY,
  spotify_playlist_id TEXT NOT NULL,
  position INTEGER NOT NULL,
  mapping_id TEXT,
  video_id TEXT,
  state TEXT NOT NULL,            -- queued|adding|added|failed|skipped|pending
  error TEXT,
  spotify_title TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  session_id TEXT,
  interrupted INTEGER NOT NULL DEFAULT 0,
  UNIQUE (spotify_playlist_id, position)
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id() -> str:
    return uuid.uuid4().hex


def connect() -> sqlite3.Connection:
    config.ensure_data_dir()
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """Idempotent column additions for databases created by older versions
    (CREATE TABLE IF NOT EXISTS never alters an existing table)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(spotify_playlists)")}
    if "owner_id" not in cols:
        conn.execute("ALTER TABLE spotify_playlists ADD COLUMN owner_id TEXT")
        conn.commit()


def log_op(conn: sqlite3.Connection, operation: str, detail: dict) -> None:
    """Append to the audit log. Caller must never pass secrets in detail."""
    conn.execute(
        "INSERT INTO operation_log (ts, operation, detail) VALUES (?, ?, ?)",
        (now_iso(), operation, json.dumps(detail)),
    )
    conn.commit()


def get_setting(conn: sqlite3.Connection, key: str):
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (f"setting:{key}",)).fetchone()
    if row is None:
        return config.DEFAULT_SETTINGS.get(key)
    return json.loads(row["value"])


def set_setting(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute(
        "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (f"setting:{key}", json.dumps(value)),
    )
    conn.commit()


def kv_get(conn: sqlite3.Connection, key: str):
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()


def kv_delete(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM kv WHERE key = ?", (key,))
    conn.commit()
