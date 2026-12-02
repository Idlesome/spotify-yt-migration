"""Wipe YouTube Music playlists: delete them, or clear all their items.

Playlists are processed one at a time; a failure on one never stops the
others. Local cache rows are cleaned up only after the remote call succeeded.
Verify and correction history are deliberately left untouched.
"""
from __future__ import annotations

import sqlite3
from typing import List

from .. import db
from ..adapters.interfaces import YTMusicPort
from ..adapters.ytmusic import YTMusicBlocked
from . import catalog
from .jobs import ReportFn

PROTECTED_IDS = {"LM": "Liked Music", "SE": "Episodes for Later"}
MODES = ("delete", "clear")


def protected_reason(playlist_id: str):
    """Why this playlist may not be wiped, or None when it is allowed."""
    if playlist_id in PROTECTED_IDS:
        return f"Protected system playlist ({PROTECTED_IDS[playlist_id]}); it cannot be wiped"
    if playlist_id.startswith("RD"):
        return "Protected auto-generated playlist (RD...); it cannot be wiped"
    return None


def _title(conn: sqlite3.Connection, playlist_id: str) -> str:
    row = conn.execute("SELECT title FROM yt_playlists WHERE id = ?", (playlist_id,)).fetchone()
    return row["title"] if row and row["title"] else playlist_id


def _forget_deleted(conn: sqlite3.Connection, playlist_id: str) -> None:
    catalog.forget_yt_playlist(conn, playlist_id)


def _forget_cleared(conn: sqlite3.Connection, playlist_id: str) -> None:
    conn.execute("DELETE FROM yt_playlist_items WHERE playlist_id = ?", (playlist_id,))
    conn.execute("UPDATE yt_playlists SET track_count = 0 WHERE id = ?", (playlist_id,))
    conn.commit()


def wipe(yt: YTMusicPort, conn: sqlite3.Connection, playlist_ids: List[str], mode: str,
         report: ReportFn) -> dict:
    if mode not in MODES:
        raise ValueError(f"Invalid wipe mode: {mode}")
    done: List[dict] = []
    failed: List[dict] = []
    stopped = None
    remaining: List[dict] = []
    total = len(playlist_ids)
    for i, pid in enumerate(playlist_ids):
        title = _title(conn, pid)
        reason = protected_reason(pid)
        if reason:
            failed.append({"id": pid, "title": title, "error": reason})
        else:
            try:
                if mode == "delete":
                    yt.delete_playlist(pid)
                    _forget_deleted(conn, pid)
                    entry = {"id": pid, "title": title, "mode": mode}
                else:
                    removed = yt.clear_playlist(pid)
                    _forget_cleared(conn, pid)
                    entry = {"id": pid, "title": title, "mode": mode, "removed": removed}
                done.append(entry)
                db.log_op(conn, f"ytmusic_wipe_{mode}", {k: v for k, v in entry.items() if k != "mode"})
            except YTMusicBlocked as exc:
                # Stop the whole batch: carrying on would only extend the block.
                stopped = {"reason": "ytmusic_blocked", "message": str(exc),
                           "retry_after_s": exc.retry_after_s,
                           "retry_at": exc.retry_at.isoformat() if exc.retry_at else None}
                remaining = [{"id": q, "title": _title(conn, q)} for q in playlist_ids[i:]]
                db.log_op(conn, "ytmusic_wipe_blocked", {"id": pid, "title": title, "mode": mode,
                                                         "stage": mode, "error": str(exc),
                                                         "remaining": len(remaining)})
                break
            except Exception as exc:  # noqa: BLE001 - one failure must not stop the rest
                failed.append({"id": pid, "title": title, "error": str(exc)})
        report(i + 1, total, f"{i + 1}/{total}: {title}")
    out = {"done": done, "failed": failed}
    if stopped is not None:
        out["stopped"] = stopped
        out["remaining"] = remaining
    return out
