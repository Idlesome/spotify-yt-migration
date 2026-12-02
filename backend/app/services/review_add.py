"""Background add worker for Review mode.

Approving a track in Review persists the proposal (``importer.manual_select``)
and, when the playlist already has a YT counterpart, schedules the position on
a per-playlist serial queue. One exclusive job (``import.review.add``) drains
the queue in batches through ``resume.execute`` (which recomputes presence
from the live playlist, adds in Spotify order and moves into place), so adds
never run concurrently and keep the additive invariant.

The queue and per-session results live in the ``review_add_queue`` table so
they survive a restart; ``resume_all`` (called at app startup) restarts the
worker for any playlist that still has queued/pending/adding rows. The
in-memory lock and ``running`` flag only serialise workers.
"""
from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

from .. import db
from . import importer, jobs, resume, verifier
from ..adapters.ytmusic import YTMusicBlocked

log = logging.getLogger("app.review_add")

_lock = threading.Lock()
LIVE = ("queued", "pending", "adding")
PRUNE_DAYS = 7


class _Session:
    def __init__(self) -> None:
        self.running = False
        self.job_id: Optional[str] = None
        self.session_id: str = uuid.uuid4().hex
        self.stopped: Optional[dict] = None
        self.blocked: Optional[dict] = None


_sessions: Dict[str, _Session] = {}


def reset() -> None:
    """Forget all in-memory state (tests; simulates a restart)."""
    with _lock:
        _sessions.clear()


def _session(sid: str) -> _Session:
    return _sessions.setdefault(sid, _Session())


# ---- table helpers (callers hold _lock where atomicity with `running` matters)

def _upsert(conn, sid: str, pos: int, mapping_id: str, video_id: str, title: Optional[str],
            session_id: str) -> None:
    now = db.now_iso()
    conn.execute(
        "INSERT INTO review_add_queue (id, spotify_playlist_id, position, mapping_id, video_id, state,"
        " error, spotify_title, created_at, updated_at, session_id, interrupted)"
        " VALUES (?, ?, ?, ?, ?, 'queued', NULL, ?, ?, ?, ?, 0)"
        " ON CONFLICT(spotify_playlist_id, position) DO UPDATE SET mapping_id=excluded.mapping_id,"
        " video_id=excluded.video_id, state='queued', error=NULL, spotify_title=excluded.spotify_title,"
        " updated_at=excluded.updated_at, session_id=excluded.session_id, interrupted=0",
        (db.new_id(), sid, pos, mapping_id, video_id, title, now, now, session_id))
    conn.commit()


def _rows(conn, sid: str, states) -> list:
    q = ",".join("?" * len(states))
    return conn.execute(
        f"SELECT * FROM review_add_queue WHERE spotify_playlist_id = ? AND state IN ({q})"
        " ORDER BY position", (sid, *states)).fetchall()


def _set(conn, sid: str, pos: int, state: str, error: Optional[str] = None,
         only_if: Optional[str] = "adding", interrupted: Optional[int] = None) -> None:
    sql = "UPDATE review_add_queue SET state = ?, error = ?, updated_at = ?"
    args: list = [state, error, db.now_iso()]
    if interrupted is not None:
        sql += ", interrupted = ?"
        args.append(interrupted)
    sql += " WHERE spotify_playlist_id = ? AND position = ?"
    args += [sid, pos]
    if only_if:
        sql += " AND state = ?"
        args.append(only_if)
    conn.execute(sql, args)
    conn.commit()


def _current_session_id(conn, sid: str) -> Optional[str]:
    s = _sessions.get(sid)
    if s is not None:
        return s.session_id
    row = conn.execute("SELECT session_id FROM review_add_queue WHERE spotify_playlist_id = ?"
                       " ORDER BY updated_at DESC LIMIT 1", (sid,)).fetchone()
    return row["session_id"] if row else None


def status(sid: str, conn=None) -> dict:
    own = conn is None
    if own:
        conn = db.connect()
    try:
        with _lock:
            s = _sessions.get(sid) or _Session()
            session_id = _current_session_id(conn, sid)
            live = [r["position"] for r in _rows(conn, sid, LIVE)]
            done = conn.execute(
                "SELECT * FROM review_add_queue WHERE spotify_playlist_id = ? AND session_id = ?"
                " AND state IN ('added','failed','skipped') ORDER BY position", (sid, session_id)).fetchall()
            return {
                "running": s.running, "job_id": s.job_id,
                "queued": live if s.running else [],
                "pending": [] if s.running else live,
                "pending_count": 0 if s.running else len(live),
                "added": [{"position": r["position"], "spotify_title": r["spotify_title"],
                           "video_id": r["video_id"]} for r in done if r["state"] == "added"],
                "failed": [{"position": r["position"], "spotify_title": r["spotify_title"],
                            "error": r["error"], "state": "failed"} for r in done if r["state"] == "failed"],
                "skipped": [{"position": r["position"], "spotify_title": r["spotify_title"],
                             "reason": r["error"]} for r in done if r["state"] == "skipped"],
                "stopped": s.stopped, "blocked": s.blocked,
            }
    finally:
        if own:
            conn.close()


def _reposition(sid: str, positions: List[int], yt, conn) -> None:
    """For positions whose add was interrupted (added, move maybe not done):
    if the entry is present but not immediately before its successor anchor,
    move it there. Only moves; only when the entry is unambiguous."""
    yt_id = resume._counterpart(conn, sid)
    sp_items = resume._cached_spotify_items(conn, sid)
    tol = db.get_setting(conn, "duration_tolerance_ms")
    fetched = sorted(yt.playlist_items(yt_id), key=lambda i: i.position)
    results, _ = verifier.align(sp_items, fetched, resume._expected(conn, sid), tol)
    by_pos = {r["spotify_position"]: ((r["data"].get("youtube") or {}).get("set_video_id"))
              for r in results if r["spotify_position"] is not None and r["classification"] != "missing"}
    paired_svids = {sv for sv in by_pos.values() if sv}
    index = {i.set_video_id: k for k, i in enumerate(fetched)}
    for pos in positions:
        svid = by_pos.get(pos)
        row = conn.execute("SELECT video_id FROM review_add_queue WHERE spotify_playlist_id = ? AND position = ?",
                           (sid, pos)).fetchone()
        if not svid or row is None:
            continue
        same = [i for i in fetched if i.video_id == row["video_id"]]
        entry = next((i for i in same if i.set_video_id == svid), None)
        others_paired = [i for i in same if i.set_video_id != svid and i.set_video_id in paired_svids]
        if entry is None or len(same) != 1 or others_paired:
            continue
        successor = next((by_pos[q] for q in sorted(by_pos) if q > pos and by_pos[q]), None)
        if successor is None or index.get(successor) == index[svid] + 1:
            continue
        yt.move_item(yt_id, svid, successor)
        db.log_op(conn, "import.review.reposition", {"yt_playlist_id": yt_id, "position": pos,
                                                      "set_video_id": svid, "before": successor})
        log.info("repositioned interrupted add at position %s", pos)
        fetched = sorted(yt.playlist_items(yt_id), key=lambda i: i.position)
        index = {i.set_video_id: k for k, i in enumerate(fetched)}


def drain(sid: str, yt, conn, report, should_stop: Optional[Callable[[], bool]] = None) -> dict:
    """Worker body: process queued rows until none are left or a stop."""
    try:
        while True:
            with _lock:
                s = _session(sid)
                rows = _rows(conn, sid, ("queued", "pending"))
                if not rows:
                    s.running = False
                    sess = s.session_id
                    n_added = conn.execute(
                        "SELECT COUNT(*) FROM review_add_queue WHERE spotify_playlist_id = ? AND session_id = ?"
                        " AND state = 'added'", (sid, sess)).fetchone()[0]
                    return {"added": n_added}
                batch = [r["position"] for r in rows]
                interrupted = {r["position"] for r in rows if r["interrupted"]}
                titles = {r["position"]: r["spotify_title"] for r in rows}
                for p in batch:
                    _set(conn, sid, p, "adding", None, only_if=None)
            stop = None
            res = None
            try:
                res = resume.execute(sid, batch, yt, conn, report, should_stop=should_stop)
            except YTMusicBlocked as exc:
                stop = {"reason": "ytmusic_blocked", "message": str(exc)}
            except Exception as exc:  # noqa: BLE001
                stop = {"reason": "error", "message": str(exc)}
            handled = set()
            if res is not None:
                for r in res["added"]:
                    _set(conn, sid, r["position"], "added"); handled.add(r["position"])
                for r in res["failed"]:
                    _set(conn, sid, r["position"], "failed", r["error"]); handled.add(r["position"])
                for r in res["skipped"]:
                    _set(conn, sid, r["position"], "skipped", r["reason"]); handled.add(r["position"])
                if res.get("stopped"):
                    stop = res["stopped"]
                redo = [p for p in sorted(interrupted & handled)
                        if conn.execute("SELECT state FROM review_add_queue WHERE spotify_playlist_id = ?"
                                        " AND position = ?", (sid, p)).fetchone()["state"] in ("added", "skipped")]
                if redo and stop is None:
                    try:
                        _reposition(sid, redo, yt, conn)
                    except YTMusicBlocked as exc:
                        stop = {"reason": "ytmusic_blocked", "message": str(exc)}
                    except Exception as exc:  # noqa: BLE001
                        log.warning("reposition failed: %s", exc)
            if stop:
                msg = stop.get("message")
                for p in batch:
                    if p not in handled:
                        _set(conn, sid, p, "pending", msg)
            else:
                for p in batch:
                    if p not in handled:
                        _set(conn, sid, p, "skipped", "no result from add")
            conn.execute("UPDATE review_add_queue SET interrupted = 0 WHERE spotify_playlist_id = ?"
                         " AND state IN ('added','skipped','failed')", (sid,))
            conn.commit()
            if stop:
                with _lock:
                    s.stopped = stop
                    s.running = False
                return {"stopped": stop}
    except BaseException:
        with _lock:
            _session(sid).running = False
        raise


def _start(sid: str, yt, conn_factory: Callable[[], object], starter) -> dict:
    """Start the worker if not running. Caller must NOT hold _lock.
    Returns {"add": scheduled|blocked_by_job, ...}."""
    with _lock:
        s = _session(sid)
        if s.running:
            return {"add": "scheduled"}
        s.stopped, s.blocked = None, None
        s.running = True

    def run(report):
        c = conn_factory()
        try:
            return drain(sid, yt, c, report, should_stop=jobs.should_stop)
        finally:
            c.close()

    try:
        job_id = starter("import.review.add", run)
    except jobs.JobRunning as exc:
        with _lock:
            s.running = False
            s.blocked = {"kind": exc.kind, "job_id": exc.job_id, "message": exc.message}
        return {"add": "blocked_by_job", "kind": exc.kind, "message": exc.message, "job_id": exc.job_id}
    with _lock:
        if s.running:
            s.job_id = job_id
    return {"add": "scheduled"}


def approve(conn, mapping_id: str, video_id: str, yt, conn_factory: Callable[[], object],
            starter=None) -> dict:
    """Persist the pick, then schedule a background add if the YT playlist exists."""
    starter = starter or jobs.run_job
    mapping = importer.manual_select(conn, mapping_id, video_id)
    row = conn.execute("SELECT spotify_playlist_id, position, spotify_title FROM track_mappings WHERE id = ?",
                       (mapping_id,)).fetchone()
    sid, pos = row["spotify_playlist_id"], row["position"]
    try:
        resume._counterpart(conn, sid)
    except RuntimeError:
        return {"mapping": mapping, "add": "queued_until_import"}

    with _lock:
        s = _session(sid)
        if not s.running:
            s.session_id = uuid.uuid4().hex  # new worker session: results restart
        _upsert(conn, sid, pos, mapping_id, video_id, row["spotify_title"], s.session_id)
    out = _start(sid, yt, conn_factory, starter)
    qlen = len(_rows(conn, sid, LIVE))
    return {"mapping": mapping, **out, "queue_length": qlen}


def resume_playlist(sid: str, yt, conn_factory: Callable[[], object], starter=None) -> dict:
    """Start the worker for existing queued/pending rows (manual Resume)."""
    c = conn_factory()
    try:
        if not _rows(c, sid, LIVE):
            return {"add": "nothing_pending"}
        with _lock:
            s = _session(sid)
            if not s.running:
                s.session_id = uuid.uuid4().hex
                c.execute("UPDATE review_add_queue SET session_id = ? WHERE spotify_playlist_id = ?"
                          " AND state IN ('queued','pending','adding')", (s.session_id, sid))
                c.commit()
    finally:
        c.close()
    return _start(sid, yt, conn_factory, starter or jobs.run_job)


def resume_all(conn, yt, conn_factory: Callable[[], object], starter=None) -> dict:
    """Startup hook: prune old terminal rows, treat interrupted ``adding`` rows
    as pending, and restart the worker per playlist unless YT is blocked or
    not connected (rows then stay pending)."""
    from ..adapters import ytmusic
    cutoff = (datetime.now(timezone.utc) - timedelta(days=PRUNE_DAYS)).isoformat()
    conn.execute("DELETE FROM review_add_queue WHERE state IN ('added','skipped') AND updated_at < ?",
                 (cutoff,))
    conn.execute("UPDATE review_add_queue SET state = 'pending', interrupted = 1, updated_at = ?"
                 " WHERE state = 'adding'", (db.now_iso(),))
    conn.commit()
    sids = [r[0] for r in conn.execute(
        "SELECT DISTINCT spotify_playlist_id FROM review_add_queue WHERE state IN ('queued','pending')")]
    if not sids:
        return {"started": [], "left_pending": []}
    try:
        ok = ytmusic.current_block() is None and yt.is_authenticated()
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        return {"started": [], "left_pending": sids}
    started, left = [], []
    for sid in sids:
        res = resume_playlist(sid, yt, conn_factory, starter)
        (started if res.get("add") == "scheduled" else left).append(sid)
    return {"started": started, "left_pending": left}
