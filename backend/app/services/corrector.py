"""Manual correction workflow with a safe, resumable swap sequence.

Per item: add replacement -> confirm -> move into old entry's position ->
remove old entry -> confirm. The corrections table records the current step
after every mutation, so an interrupted run is visible (pending_recovery)
and apply() resumes it from the recorded step instead of re-adding.
Nothing is ever removed before its replacement is confirmed present.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Callable, List, Optional

from .. import db
from ..adapters.interfaces import YTMusicPort
from ..adapters.ytmusic import YTMusicBlocked
from ..matching.engine import classify_pair as _classify_pair
from ..matching.models import TrackMeta
from ..matching.normalize import search_query

ReportFn = Callable[[int, int, str], None]

NON_TERMINAL = ("pending", "added", "moved", "old_removed")


class _Failed(Exception):
    def __init__(self, message: str, state: str = "failed"):
        super().__init__(message)
        self.state = state


def _meta_from_dict(d: Optional[dict]) -> Optional[TrackMeta]:
    if d is None:
        return None
    return TrackMeta(title=d["title"], artists=tuple(d.get("artists") or ()), album=d.get("album"),
                     duration_ms=d.get("duration_ms"), isrc=d.get("isrc"), source_id=d.get("source_id"))


def search_replacements(
    run_id: str, idx: int, yt: YTMusicPort, conn: sqlite3.Connection,
    *, classify_pair=_classify_pair,
) -> List[dict]:
    """Fresh YT search for the Spotify side of a result, evaluated by the engine."""
    row = conn.execute("SELECT * FROM verification_results WHERE run_id = ? AND idx = ?",
                       (run_id, idx)).fetchone()
    if row is None:
        raise ValueError(f"no result {idx} in run {run_id}")
    run = conn.execute("SELECT * FROM verification_runs WHERE id = ?", (run_id,)).fetchone()
    source = _meta_from_dict(json.loads(row["data"]).get("spotify"))
    if source is None:
        return []
    limit = db.get_setting(conn, "search_limit")
    tol = db.get_setting(conn, "duration_tolerance_ms")
    query = search_query(source.title, source.artists)
    found = list(yt.search_songs(query, limit=limit))
    seen = {c.source_id for c in found}
    for c in yt.search_songs_public(query, limit=limit):  # non-personalised; auth results first
        if c.source_id not in seen:
            seen.add(c.source_id)
            found.append(c)
    candidates = []
    for c in found:
        res = classify_pair(source, c, duration_tolerance_ms=tol)
        candidates.append({"video_id": c.source_id, "title": c.title, "artists": list(c.artists),
                           "album": c.album, "duration_ms": c.duration_ms,
                           "classification": res.classification.value, "reason": res.reason})
    if run is not None and row["spotify_position"] is not None:
        conn.execute("UPDATE track_mappings SET candidates = ? WHERE spotify_playlist_id = ? AND position = ?",
                     (json.dumps(candidates), run["spotify_playlist_id"], row["spotify_position"]))
        conn.commit()
    return candidates


def candidate_from_url(run_id: str, idx: int, url: str, yt: YTMusicPort, conn: sqlite3.Connection,
                       *, classify_pair=_classify_pair) -> dict:
    """Classify a pasted YT/YT Music link against the Spotify side of a result
    and merge it (front, deduped by video id) into the position's stored candidates."""
    from . import manual_link
    row = conn.execute("SELECT * FROM verification_results WHERE run_id = ? AND idx = ?",
                       (run_id, idx)).fetchone()
    if row is None:
        raise ValueError(f"no result {idx} in run {run_id}")
    source = _meta_from_dict(json.loads(row["data"]).get("spotify"))
    if source is None:
        raise ValueError("this result has no Spotify track to compare against")
    video_id = manual_link.parse_video_id(url)
    cand = manual_link.build_candidate(yt, conn, source, video_id, classify_pair)
    run = conn.execute("SELECT * FROM verification_runs WHERE id = ?", (run_id,)).fetchone()
    if run is not None and row["spotify_position"] is not None:
        m = conn.execute("SELECT id, candidates FROM track_mappings WHERE spotify_playlist_id = ?"
                         " AND position = ?", (run["spotify_playlist_id"], row["spotify_position"])).fetchone()
        if m is not None:
            conn.execute("UPDATE track_mappings SET candidates = ? WHERE id = ?",
                         (json.dumps(manual_link.merge_candidate(m["candidates"], cand)), m["id"]))
            conn.commit()
    db.log_op(conn, "correct.candidate_from_url", {"run_id": run_id, "idx": idx, "video_id": video_id,
                                                   "classification": cand["classification"]})
    return cand


def pending_recovery(conn: sqlite3.Connection) -> List[dict]:
    """Corrections stuck in a non-terminal state (interrupted runs). Calling
    apply() again with the same run_id/idx/video_id resumes them."""
    q = ",".join("?" * len(NON_TERMINAL))
    rows = conn.execute(f"SELECT * FROM corrections WHERE status IN ({q}) ORDER BY created_at",
                        NON_TERMINAL).fetchall()
    return [dict(r) for r in rows]


def _update(conn: sqlite3.Connection, cid: str, **fields) -> None:
    fields["updated_at"] = db.now_iso()
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE corrections SET {cols} WHERE id = ?", (*fields.values(), cid))
    conn.commit()


def _fail(conn: sqlite3.Connection, cid: str, message: str) -> _Failed:
    _update(conn, cid, status="failed", error=message)
    db.log_op(conn, "correct.failed", {"correction_id": cid, "error": message})
    return _Failed(message)


def _successor_set_video_id(conn: sqlite3.Connection, run_id: str, sp_pos: Optional[int]) -> Optional[str]:
    """For a 'missing' result: set_video_id of the next Spotify position that
    has a paired YT entry (new entry is inserted before it); None = append."""
    if sp_pos is None:
        return None
    rows = conn.execute(
        "SELECT data FROM verification_results WHERE run_id = ? AND spotify_position > ?"
        " ORDER BY spotify_position", (run_id, sp_pos)).fetchall()
    for r in rows:
        yt = json.loads(r["data"]).get("youtube")
        if yt and yt.get("set_video_id"):
            return yt["set_video_id"]
    return None


def _apply_one(conn: sqlite3.Connection, run: sqlite3.Row, idx: int, video_id: str,
               yt: YTMusicPort) -> str:
    run_id, pid = run["id"], run["yt_playlist_id"]
    row = conn.execute("SELECT * FROM verification_results WHERE run_id = ? AND idx = ?",
                       (run_id, idx)).fetchone()
    if row is None:
        raise ValueError(f"no result {idx} in run {run_id}")
    data = json.loads(row["data"])
    old = data.get("youtube")
    old_vid = old["video_id"] if old else None
    old_svid = old["set_video_id"] if old else None
    sp = data.get("spotify")
    sp_pos = row["spotify_position"]

    q = ",".join("?" * len(NON_TERMINAL))
    existing = conn.execute(
        f"SELECT * FROM corrections WHERE run_id = ? AND result_idx = ? AND status IN ({q})"
        " ORDER BY created_at DESC LIMIT 1", (run_id, idx, *NON_TERMINAL)).fetchone()
    if existing is not None and existing["new_video_id"] != video_id:
        _update(conn, existing["id"], status="failed", error="superseded by a new correction request")
        existing = None

    if existing is None:
        cid, now = db.new_id(), db.now_iso()
        conn.execute(
            "INSERT INTO corrections (id, yt_playlist_id, run_id, result_idx, spotify_track_id,"
            " old_video_id, old_set_video_id, new_video_id, new_set_video_id, target_position,"
            " status, error, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, pid, run_id, idx, sp.get("source_id") if sp else None, old_vid, old_svid,
             video_id, None, row["yt_position"], "pending", None, now, now))
        conn.commit()
        status, new_svid, resumed = "pending", None, False
    else:
        cid, status, new_svid, resumed = existing["id"], existing["status"], existing["new_set_video_id"], True
    db.log_op(conn, "correct.start", {"run_id": run_id, "idx": idx, "video_id": video_id,
                                      "resumed_from": status if resumed else None})

    if status == "pending":
        try:
            yt.add_items(pid, [video_id])
            db.log_op(conn, "correct.add", {"yt_playlist_id": pid, "video_id": video_id})
            fetched = yt.playlist_items(pid)
        except YTMusicBlocked:
            raise  # state stays 'pending': re-applying resumes safely
        except Exception as exc:  # noqa: BLE001
            raise _fail(conn, cid, f"add failed: {exc}")
        appended = [i for i in fetched if i.video_id == video_id]
        if not appended:
            raise _fail(conn, cid, "replacement not found in playlist after add; old entry untouched")
        new_svid = max(appended, key=lambda i: i.position).set_video_id
        _update(conn, cid, status="added", new_set_video_id=new_svid)
        status = "added"

    if status == "added":
        successor = old_svid if old_svid else _successor_set_video_id(conn, run_id, sp_pos)
        try:
            yt.move_item(pid, new_svid, successor)
            db.log_op(conn, "correct.move", {"set_video_id": new_svid, "before": successor})
        except NotImplementedError:
            if successor is not None:
                raise _fail(conn, cid, "move not supported; replacement left at end, old entry kept")
            # successor None: appended entry is already at the end.
        except YTMusicBlocked:
            raise  # state stays 'added': re-applying resumes at the move
        except Exception as exc:  # noqa: BLE001
            raise _fail(conn, cid, f"move failed (replacement added, old entry kept): {exc}")
        _update(conn, cid, status="moved")
        status = "moved"

    if status == "moved":
        if old_vid is not None:
            try:
                yt.remove_item(pid, old_vid, old_svid)
                db.log_op(conn, "correct.remove", {"video_id": old_vid, "set_video_id": old_svid})
            except YTMusicBlocked:
                raise  # state stays 'moved': re-applying resumes at the removal
            except Exception as exc:  # noqa: BLE001
                raise _fail(conn, cid, f"remove of old entry failed (old entry kept): {exc}")
        _update(conn, cid, status="old_removed")
        status = "old_removed"

    if status == "old_removed":
        try:
            fetched = yt.playlist_items(pid)
        except YTMusicBlocked:
            raise  # state stays 'old_removed': re-applying only re-confirms
        except Exception as exc:  # noqa: BLE001
            raise _fail(conn, cid, f"final re-fetch failed: {exc}")
        new_item = next((i for i in fetched if i.set_video_id == new_svid), None)
        old_gone = old_svid is None or all(i.set_video_id != old_svid for i in fetched)
        if new_item is None or not old_gone:
            raise _fail(conn, cid, "final confirmation failed (replacement missing or old entry still present)")
        if sp_pos is not None:
            conn.execute(
                "UPDATE track_mappings SET youtube_video_id = ?, youtube_set_video_id = ?, youtube_title = ?,"
                " youtube_artists = ?, youtube_duration_ms = ?, status = 'corrected', reason = ?"
                " WHERE spotify_playlist_id = ? AND position = ?",
                (new_item.video_id, new_item.set_video_id, new_item.track.title,
                 json.dumps(list(new_item.track.artists)), new_item.track.duration_ms,
                 f"corrected from {old_vid or 'missing'}", run["spotify_playlist_id"], sp_pos))
        _update(conn, cid, status="verified")
        db.log_op(conn, "correct.verify", {"idx": idx, "new_video_id": video_id})
        status = "verified"
    return status


def apply(run_id: str, items: List[dict], yt: YTMusicPort, conn: sqlite3.Connection,
          report: ReportFn) -> dict:
    """Apply corrections item by item. A failure never aborts the batch and
    never removes anything that has not yet been replaced."""
    run = conn.execute("SELECT * FROM verification_runs WHERE id = ?", (run_id,)).fetchone()
    if run is None:
        raise ValueError(f"no such run: {run_id}")
    applied: List[dict] = []
    failed: List[dict] = []
    total = len(items)
    stopped = None
    remaining: List[dict] = []
    for n, item in enumerate(items):
        idx, vid = item["idx"], item["video_id"]
        report(n, total, f"correcting result {idx}")
        try:
            state = _apply_one(conn, run, idx, vid, yt)
            applied.append({"idx": idx, "video_id": vid, "state": state})
        except YTMusicBlocked as exc:
            # Stop the whole batch; this item stays in its recorded step and resumes later.
            stopped = {"reason": "ytmusic_blocked", "message": str(exc),
                       "retry_after_s": exc.retry_after_s,
                       "retry_at": exc.retry_at.isoformat() if exc.retry_at else None}
            remaining = [{"idx": i["idx"], "video_id": i["video_id"]} for i in items[n:]]
            db.log_op(conn, "correct.blocked", {"run_id": run_id, "idx": idx, "video_id": vid,
                                                "stage": "apply", "error": str(exc),
                                                "remaining": len(remaining)})
            break
        except _Failed as exc:
            failed.append({"idx": idx, "error": str(exc), "state": exc.state})
        except Exception as exc:  # noqa: BLE001
            failed.append({"idx": idx, "error": str(exc), "state": "failed"})
    report(total, total, "done")
    out = {"applied": applied, "failed": failed}
    if stopped is not None:
        out["stopped"] = stopped
        out["remaining"] = remaining
    return out
