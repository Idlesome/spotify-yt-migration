"""Caching helpers: persist fetched Spotify/YouTube Music playlists and
items into the local db, and manage playlist links.

Each "upsert items" call replaces the cached item list wholesale, inside a
transaction, since playlists are small and re-fetched in full every time —
there is no incremental diffing to get wrong.
"""
from __future__ import annotations

import json
import sqlite3
from typing import List, Optional

from .. import db
from ..adapters.interfaces import PlaylistSummary, SpotifyItem, YTItem


def upsert_spotify_playlist(conn: sqlite3.Connection, summary: PlaylistSummary) -> None:
    conn.execute(
        """
        INSERT INTO spotify_playlists (id, name, description, snapshot_id, owner, owner_id, track_count, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name=excluded.name, description=excluded.description, snapshot_id=excluded.snapshot_id,
            owner=excluded.owner, owner_id=excluded.owner_id, track_count=excluded.track_count, fetched_at=excluded.fetched_at
        """,
        (summary.id, summary.name, summary.description, summary.snapshot_id, summary.owner,
         summary.owner_id, summary.track_count, db.now_iso()),
    )
    conn.commit()


def upsert_spotify_items(conn: sqlite3.Connection, playlist_id: str, items: List[SpotifyItem]) -> None:
    with conn:
        conn.execute("DELETE FROM spotify_playlist_items WHERE playlist_id = ?", (playlist_id,))
        for item in items:
            track = item.track
            conn.execute(
                """
                INSERT INTO spotify_tracks (id, title, artists, album, duration_ms, isrc, raw)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title=excluded.title, artists=excluded.artists, album=excluded.album,
                    duration_ms=excluded.duration_ms, isrc=excluded.isrc
                """,
                (track.source_id, track.title, json.dumps(list(track.artists)), track.album,
                 track.duration_ms, track.isrc, None),
            )
            conn.execute(
                "INSERT INTO spotify_playlist_items (playlist_id, position, track_id) VALUES (?, ?, ?)",
                (playlist_id, item.position, track.source_id),
            )


_UPSERT_YT_SQL = """
    INSERT INTO yt_playlists (id, title, description, track_count, fetched_at)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET
        title=excluded.title, description=excluded.description,
        track_count=excluded.track_count, fetched_at=excluded.fetched_at
"""


def upsert_yt_playlist(
    conn: sqlite3.Connection, playlist_id: str, title: str,
    description: Optional[str] = None, track_count: Optional[int] = None,
) -> None:
    """Upsert ONE playlist. Never prunes (not the full library)."""
    conn.execute(_UPSERT_YT_SQL, (playlist_id, title, description, track_count, db.now_iso()))
    conn.commit()


def _is_system_yt_id(playlist_id: str) -> bool:
    return playlist_id in ("LM", "SE") or playlist_id.startswith("RD")


def forget_yt_playlist(conn: sqlite3.Connection, playlist_id: str, *, commit: bool = True) -> None:
    """Drop one cached YT playlist with its items and the links pointing at it.
    Verification/correction history and the operation log are left alone."""
    conn.execute("DELETE FROM playlist_links WHERE yt_playlist_id = ?", (playlist_id,))
    conn.execute("DELETE FROM yt_playlist_items WHERE playlist_id = ?", (playlist_id,))
    conn.execute("DELETE FROM yt_playlists WHERE id = ?", (playlist_id,))
    if commit:
        conn.commit()


def sync_yt_playlists(conn: sqlite3.Connection, summaries: List[PlaylistSummary]) -> int:
    """Mirror the full YT library list into the cache: upsert every summary,
    then prune cached rows (plus items and links) not in it. One transaction.
    Call ONLY with the result of a successful full-library fetch. Returns the
    number of pruned rows."""
    keep = {s.id for s in summaries}
    cached = [r["id"] for r in conn.execute("SELECT id FROM yt_playlists").fetchall()]
    stale = [pid for pid in cached if pid not in keep]
    non_system_cached = sum(1 for pid in cached if not _is_system_yt_id(pid))
    linked = {r["yt_playlist_id"] for r in conn.execute("SELECT yt_playlist_id FROM playlist_links")}
    refusal = None
    if not summaries and non_system_cached > 0:
        refusal = "empty library"
    elif stale and len(linked) >= 2 and not (linked & keep):
        refusal = "every linked playlist would be pruned"
    if refusal:
        db.log_op(conn, "ytmusic_cache_prune_refused", {
            "reason": refusal, "summaries": len(summaries), "cached": len(cached),
            "would_prune": len(stale), "linked": len(linked)})
        from ..adapters.ytmusic import YTMusicAuthError  # RuntimeError subclass; API maps it to 401
        raise YTMusicAuthError(
            "YouTube Music returned an empty/incomplete library \u2014 the login has probably "
            "expired; nothing was removed. Reconnect and refresh.")
    now = db.now_iso()
    with conn:
        for s in summaries:
            conn.execute(_UPSERT_YT_SQL, (s.id, s.name, s.description, s.track_count, now))
        for pid in stale:
            forget_yt_playlist(conn, pid, commit=False)
    if stale:
        detail = {"pruned": len(stale), "ids": stale[:20]}
        db.log_op(conn, "ytmusic_cache_prune", detail)
    return len(stale)


def upsert_yt_items(conn: sqlite3.Connection, playlist_id: str, items: List[YTItem]) -> None:
    with conn:
        conn.execute("DELETE FROM yt_playlist_items WHERE playlist_id = ?", (playlist_id,))
        for item in items:
            conn.execute(
                """
                INSERT INTO yt_playlist_items
                    (playlist_id, position, video_id, set_video_id, title, artists, album, duration_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (playlist_id, item.position, item.video_id, item.set_video_id, item.track.title,
                 json.dumps(list(item.track.artists)), item.track.album, item.track.duration_ms),
            )


def list_links(conn: sqlite3.Connection) -> List[dict]:
    """Links joined with cached playlist metadata and the latest
    verification run's stats (unresolved_count = count of that run's
    mismatch + missing + unverified + extra results)."""
    rows = conn.execute("SELECT * FROM playlist_links ORDER BY created_at DESC").fetchall()
    out = []
    for row in rows:
        sp = conn.execute(
            "SELECT * FROM spotify_playlists WHERE id = ?", (row["spotify_playlist_id"],)
        ).fetchone()
        yt = conn.execute(
            "SELECT * FROM yt_playlists WHERE id = ?", (row["yt_playlist_id"],)
        ).fetchone()
        last_run = conn.execute(
            """
            SELECT * FROM verification_runs
            WHERE spotify_playlist_id = ? AND yt_playlist_id = ?
            ORDER BY started_at DESC LIMIT 1
            """,
            (row["spotify_playlist_id"], row["yt_playlist_id"]),
        ).fetchone()

        last_run_id = None
        last_verified_at = None
        unresolved_count = 0
        if last_run is not None:
            last_run_id = last_run["id"]
            last_verified_at = last_run["finished_at"]
            unresolved_count = conn.execute(
                """
                SELECT COUNT(*) FROM verification_results
                WHERE run_id = ? AND classification IN ('mismatch', 'missing', 'unverified', 'extra')
                """,
                (last_run_id,),
            ).fetchone()[0]

        out.append({
            "spotify_playlist_id": row["spotify_playlist_id"],
            "yt_playlist_id": row["yt_playlist_id"],
            "spotify_name": sp["name"] if sp else None,
            "yt_title": yt["title"] if yt else None,
            "spotify_track_count": sp["track_count"] if sp else None,
            "yt_track_count": yt["track_count"] if yt else None,
            "created_at": row["created_at"],
            "last_verified_at": last_verified_at,
            "last_run_id": last_run_id,
            "unresolved_count": unresolved_count,
        })
    return out


def create_link(conn: sqlite3.Connection, spotify_playlist_id: str, yt_playlist_id: str) -> None:
    conn.execute(
        """
        INSERT INTO playlist_links (spotify_playlist_id, yt_playlist_id, created_at)
        VALUES (?, ?, ?)
        ON CONFLICT(spotify_playlist_id) DO UPDATE SET
            yt_playlist_id=excluded.yt_playlist_id, created_at=excluded.created_at
        """,
        (spotify_playlist_id, yt_playlist_id, db.now_iso()),
    )
    conn.commit()


def delete_link(conn: sqlite3.Connection, spotify_playlist_id: str) -> None:
    conn.execute("DELETE FROM playlist_links WHERE spotify_playlist_id = ?", (spotify_playlist_id,))
    conn.commit()


def check_spotify_fetch(summary, items) -> None:
    """Refuse to continue when Spotify says the playlist has tracks but none
    were fetched. Proceeding would make every YT entry look 'extra' (verify)
    or produce an empty import, which is a silent wrong answer."""
    if summary.track_count and not items:
        raise RuntimeError(
            f"Spotify reports {summary.track_count} tracks in '{summary.name}' but none could be "
            "read. Nothing was compared or changed. The Spotify API response may have changed; "
            "see docs/troubleshooting.md."
        )


USER_ID_KEY = "spotify:user_id"


def store_spotify_user_id(conn: sqlite3.Connection, spotify) -> Optional[str]:
    """Fetch the current Spotify user's id via /me and cache it in kv."""
    uid = (spotify.current_user() or {}).get("id")
    if uid:
        conn.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (USER_ID_KEY, uid),
        )
        conn.commit()
    return uid


def cached_spotify_user_id(conn: sqlite3.Connection) -> Optional[str]:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (USER_ID_KEY,)).fetchone()
    return row["value"] if row else None


def is_owned(owner_id: Optional[str], user_id: Optional[str]) -> bool:
    """True when the playlist was created by the current user. If either id is
    unknown we answer True: missing data must never hide a playlist or make
    import-all silently skip it. Owner-id only, so a collaborative playlist
    created by someone else counts as "by others"."""
    if not owner_id or not user_id:
        return True
    return owner_id == user_id
