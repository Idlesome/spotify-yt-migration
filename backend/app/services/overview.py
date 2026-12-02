"""Import overview: per-playlist status (imported / partial / not_imported)
computed from local DB rows, plus the "import all" batch job.

Counterpart rules (see docs/api.md):
  1. playlist_links row whose YT playlist still exists in yt_playlists;
  2. else the single yt_playlists row whose title == Spotify name exactly
     (case-sensitive, no trimming; same rule as the Verify page);
  3. several exact-name YT playlists -> none is used (ambiguous, reported).
"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Callable, List, Optional

from .. import db
from ..adapters.spotify import SpotifyRateLimited, _format_wait
from ..adapters.interfaces import SpotifyPort, YTMusicPort
from ..adapters.ytmusic import YTMusicBlocked
from . import catalog, importer, jobs

ReportFn = Callable[[int, int, str], None]

# Seconds to pause between playlists in import_all (tests set this to 0).
_PACE_S = 2.0

IMPORTED = "imported"
PARTIAL = "partial"
NOT_IMPORTED = "not_imported"


def refresh_spotify_cache(spotify: SpotifyPort, conn: sqlite3.Connection) -> None:
    catalog.store_spotify_user_id(conn, spotify)
    for s in spotify.my_playlists():
        catalog.upsert_spotify_playlist(conn, s)


def refresh_yt_cache(yt: YTMusicPort, conn: sqlite3.Connection) -> None:
    catalog.sync_yt_playlists(conn, yt.my_playlists())


def refresh_caches(spotify: SpotifyPort, yt: YTMusicPort, conn: sqlite3.Connection) -> None:
    """Refresh the Spotify and YT playlist caches (same as /api/*/playlists)."""
    refresh_spotify_cache(spotify, conn)
    refresh_yt_cache(yt, conn)


def _row(conn: sqlite3.Connection, sp: sqlite3.Row, yt_by_id: dict, yt_by_title: dict,
         user_id: Optional[str] = None) -> dict:
    sid = sp["id"]
    sp_count = sp["track_count"] or 0

    link = conn.execute(
        "SELECT yt_playlist_id FROM playlist_links WHERE spotify_playlist_id = ?", (sid,)
    ).fetchone()
    counterpart = None
    linked = False
    ambiguous: List[str] = []
    if link is not None and link["yt_playlist_id"] in yt_by_id:
        counterpart = yt_by_id[link["yt_playlist_id"]]
        linked = True
    else:
        matches = yt_by_title.get(sp["name"], [])
        if len(matches) == 1:
            counterpart = matches[0]
        elif len(matches) > 1:
            ambiguous = [m["id"] for m in matches]

    mappings = conn.execute(
        "SELECT proposed_video_id, youtube_video_id, status FROM track_mappings WHERE spotify_playlist_id = ?",
        (sid,),
    ).fetchall()
    prepared = len(mappings) > 0
    dismissed_count = sum(1 for m in mappings if m["status"] == "dismissed") if prepared else None
    unmatched = (
        sum(1 for m in mappings
            if m["status"] != "dismissed" and not (m["proposed_video_id"] or m["youtube_video_id"]))
        if prepared else None
    )

    last_verified_at = None
    if counterpart is not None:
        run = conn.execute(
            """SELECT finished_at FROM verification_runs
               WHERE spotify_playlist_id = ? AND yt_playlist_id = ? AND finished_at IS NOT NULL
               ORDER BY started_at DESC LIMIT 1""",
            (sid, counterpart["id"]),
        ).fetchone()
        last_verified_at = run["finished_at"] if run else None

    if counterpart is None:
        status = NOT_IMPORTED
        if ambiguous:
            reason = (f"{len(ambiguous)} YT playlists are named exactly '{sp['name']}'; "
                      "not guessing which one - resolve by linking one on the Playlists page")
        else:
            reason = "No matching YT playlist"
    else:
        yt_count = counterpart["track_count"] or 0
        problems = []
        note = f" ({dismissed_count} dismissed)" if dismissed_count else ""
        if yt_count < sp_count - (dismissed_count or 0):
            problems.append(f"YT has {yt_count} of {sp_count} tracks{note}")
        if unmatched:
            problems.append(f"{unmatched} unmatched in last import")
        if problems:
            status = PARTIAL
            reason = "; ".join(problems)
        else:
            status = IMPORTED
            reason = f"YT has {yt_count} of {sp_count} tracks{note}"

    return {
        "spotify": {"id": sid, "name": sp["name"], "description": sp["description"],
                    "track_count": sp["track_count"], "owner": sp["owner"],
                    "owner_id": sp["owner_id"],
                    "owned": catalog.is_owned(sp["owner_id"], user_id)},
        "yt": ({"id": counterpart["id"], "title": counterpart["title"],
                "track_count": counterpart["track_count"]} if counterpart is not None else None),
        "status": status,
        "reason": reason,
        "linked": linked,
        "ambiguous_yt_ids": ambiguous,
        "prepared": prepared,
        "unmatched_count": unmatched,
        "dismissed_count": dismissed_count,
        "last_verified_at": last_verified_at,
    }


def _yt_indexes(conn: sqlite3.Connection):
    yt_rows = conn.execute("SELECT * FROM yt_playlists").fetchall()
    by_id = {r["id"]: r for r in yt_rows}
    by_title: dict = {}
    for r in yt_rows:
        by_title.setdefault(r["title"], []).append(r)  # exact key: case-sensitive, untrimmed
    return by_id, by_title


def compute_overview(conn: sqlite3.Connection) -> List[dict]:
    """Overview rows for every cached Spotify playlist (DB only, no network)."""
    by_id, by_title = _yt_indexes(conn)
    sps = conn.execute("SELECT * FROM spotify_playlists ORDER BY name COLLATE NOCASE, id").fetchall()
    uid = catalog.cached_spotify_user_id(conn)
    return [_row(conn, sp, by_id, by_title, uid) for sp in sps]


def overview_row(conn: sqlite3.Connection, spotify_playlist_id: str) -> Optional[dict]:
    sp = conn.execute("SELECT * FROM spotify_playlists WHERE id = ?", (spotify_playlist_id,)).fetchone()
    if sp is None:
        return None
    by_id, by_title = _yt_indexes(conn)
    return _row(conn, sp, by_id, by_title, catalog.cached_spotify_user_id(conn))


def detail(conn: sqlite3.Connection, spotify_playlist_id: str) -> Optional[dict]:
    """Overview row + mappings + cached YT items. DB only."""
    row = overview_row(conn, spotify_playlist_id)
    if row is None:
        return None
    row["mappings"] = (importer.preview(conn, spotify_playlist_id)["mappings"]
                       if row["prepared"] else [])
    if row["yt"] is not None:
        items = conn.execute(
            "SELECT * FROM yt_playlist_items WHERE playlist_id = ? ORDER BY position",
            (row["yt"]["id"],),
        ).fetchall()
        row["yt_items"] = [
            {"title": i["title"],
             "artists": json.loads(i["artists"]) if i["artists"] else [],
             "duration_ms": i["duration_ms"], "position": i["position"]}
            for i in items
        ]
    return row


def import_all(spotify: SpotifyPort, yt: YTMusicPort, conn: sqlite3.Connection,
               report: ReportFn, include_partial: bool = False,
               include_others: bool = False,
               should_stop: Optional[Callable[[], bool]] = None,
               spotify_playlist_ids: Optional[List[str]] = None,
               on_track: Optional[Callable[[dict], None]] = None) -> dict:
    """Prepare + execute every playlist that is not_imported and unambiguous.
    Never touches playlists that already have a counterpart, except that with
    ``include_partial`` each unambiguous ``partial`` playlist gets the additive
    resume (add missing tracks with a proposed match only). One failure does
    not stop the others.

    With ``spotify_playlist_ids`` only those playlists are considered: each
    not_imported one is imported and each partial one is continued (the
    include_* flags are ignored, the explicit choice wins). Ambiguous and
    already-imported playlists are still never touched."""
    from . import resume  # local: resume imports this module
    refresh_caches(spotify, yt, conn)
    rows = compute_overview(conn)
    selected = set(spotify_playlist_ids) if spotify_playlist_ids is not None else None
    if selected is not None:
        include_partial = include_others = True
    unselected = [r for r in rows if selected is not None and r["spotify"]["id"] not in selected]
    # Playlists by others are excluded unless include_others is set.
    others = [r for r in rows if not r["spotify"]["owned"]] if not include_others else []
    eligible = [r for r in rows if r not in others and r not in unselected]
    targets = [r for r in eligible if r["status"] == NOT_IMPORTED and not r["ambiguous_yt_ids"]]
    resume_targets = ([r for r in eligible if r["status"] == PARTIAL and r["yt"] is not None
                       and not r["ambiguous_yt_ids"]] if include_partial else [])

    def skip_reason(r: dict) -> str:
        if r in others:
            return f"created by someone else ({r['spotify']['owner'] or r['spotify']['owner_id']})"
        if r["ambiguous_yt_ids"]:
            return f"ambiguous: {r['reason']}"
        return f"already {r['status']}: {r['reason']}"

    skipped = [
        {"spotify_playlist_id": r["spotify"]["id"], "name": r["spotify"]["name"],
         "reason": skip_reason(r)}
        for r in rows if r not in targets and r not in resume_targets and r not in unselected
    ]
    imported, failed, resumed = [], [], []
    total = len(targets) + len(resume_targets)
    def inner(done=None, total_=None, message=""):
        # Per-playlist progress goes to the job's fine-grained step line, never the batch message.
        if message:
            jobs.step(message, done, total_)
    stopped: Optional[dict] = None
    remaining: List[dict] = []
    queue = [(r, False) for r in targets] + [(r, True) for r in resume_targets]

    prev_on_wait = getattr(spotify, "on_wait", None)
    if hasattr(spotify, "on_wait"):
        spotify.on_wait = lambda secs: jobs.step(f"Waiting for Spotify rate limit ({_format_wait(secs)})…")
    done_so_far = [0]
    try:
        for idx, (r, is_resume) in enumerate(queue):
            sid, name = r["spotify"]["id"], r["spotify"]["name"]
            if should_stop is not None and should_stop():
                stopped = {"reason": "cancelled", "message": "Cancelled by user.", "retry_after_s": None}
                remaining = _remaining(queue[idx:])
                break
            if idx > 0 and _PACE_S > 0:
                time.sleep(_PACE_S)
            i = idx + 1
            done_so_far[0] = i
            report(i, total, f"{'Continuing' if is_resume else 'Importing'} {name} ({i}/{total})")
            # Per-track live feed, tagged with the playlist it belongs to.
            track_cb = (None if on_track is None else
                        (lambda ev, _sid=sid, _name=name: on_track({**ev, "playlist_id": _sid,
                                                                    "playlist_name": _name})))
            try:
                if is_resume:
                    plan = resume.prepare(sid, spotify, yt, conn, inner, on_track=track_cb)
                    res = resume.execute(sid, None, yt, conn, inner, should_stop=should_stop)
                    resumed.append({"spotify_playlist_id": sid, "name": name, "added": len(res["added"]),
                                    "failed_count": len(res["failed"]),
                                    "unmatched_count": len(plan["unmatched"]),
                                    "needs_correct_count": len(plan["needs_correct"]),
                                    "matched": res["matched"],
                                    "not_added": res["skipped"] + [
                                        {"position": f["position"], "spotify_title": f["spotify_title"],
                                         "reason": f["error"]} for f in res["failed"]
                                        if f["state"] != "added_move_failed"]})
                    if res.get("stopped"):
                        stopped = {"retry_after_s": None, **res["stopped"]}
                        # A block leaves this playlist unfinished: it is still to do.
                        remaining = _remaining(queue[idx + (0 if stopped["reason"] == "ytmusic_blocked" else 1):])
                        if stopped["reason"] == "ytmusic_blocked":
                            log_import_failure(conn, sid, name, YTMusicBlocked(
                                stopped["message"]), "resume")
                        break
                else:
                    # Spotify is only touched in prepare, so a rate limit there leaves
                    # no YT playlist behind; execute only talks to YT Music.
                    importer.prepare(sid, spotify, yt, conn, inner, on_track=track_cb)
                    res = importer.execute(sid, name, r["spotify"]["description"], yt, conn, inner)
                    imported.append({"spotify_playlist_id": sid, "name": name,
                                     "yt_playlist_id": res["yt_playlist_id"], "added": res["added"],
                                     "skipped_count": len(res["skipped"]),
                                     "matched": res["matched"], "not_added": res["skipped"]})
            except YTMusicBlocked as exc:
                # Do not carry on to the next playlist: that would extend the block. A
                # playlist interrupted after create stays linked (partial) for Continue.
                stopped = {"reason": "ytmusic_blocked", "message": str(exc),
                           "retry_after_s": exc.retry_after_s,
                           "retry_at": exc.retry_at.isoformat() if exc.retry_at else None}
                remaining = _remaining(queue[idx:])
                log_import_failure(conn, sid, name, exc, "resume" if is_resume else None)
                break
            except SpotifyRateLimited as exc:
                # Do not carry on to the next playlist: that would keep hammering Spotify.
                stopped = {"reason": "spotify_rate_limited", "message": str(exc),
                           "retry_after_s": exc.retry_after_s,
                           "retry_at": exc.retry_at.isoformat() if exc.retry_at else None}
                remaining = _remaining(queue[idx:])
                break
            except Exception as exc:  # noqa: BLE001 - isolate per-playlist failures
                failed.append({"spotify_playlist_id": sid, "name": name, "error": str(exc)})
                log_import_failure(conn, sid, name, exc, "resume" if is_resume else None)
    finally:
        if hasattr(spotify, "on_wait"):
            spotify.on_wait = prev_on_wait
    detail = {"imported": len(imported), "failed": len(failed),
              "skipped": len(skipped), "resumed": len(resumed)}
    if stopped is not None:
        detail["stopped"] = stopped["reason"]
        detail["remaining"] = len(remaining)
        if stopped["reason"] in ("spotify_rate_limited", "ytmusic_blocked"):
            detail["message"] = stopped["message"]
    db.log_op(conn, "import.all", detail)
    out = {"imported": imported, "failed": failed, "skipped": skipped, "resumed": resumed}
    if stopped is not None:
        out["stopped"] = stopped
        out["remaining"] = remaining
    return out


def log_import_failure(conn: sqlite3.Connection, spotify_playlist_id: str, name: str,
                       exc: Exception, default_stage: Optional[str] = None) -> None:
    """Persist a per-playlist failure so it survives restarts and shows in History."""
    try:
        db.log_op(conn, "import.failed", {
            "spotify_playlist_id": spotify_playlist_id, "name": name,
            "yt_playlist_id": getattr(exc, "yt_playlist_id", None),
            "stage": getattr(exc, "stage", None) or default_stage or "prepare",
            "error": str(exc)})
    except Exception:  # noqa: BLE001 - never mask the original failure
        pass


def _remaining(queue: list) -> List[dict]:
    return [{"spotify_playlist_id": r["spotify"]["id"], "name": r["spotify"]["name"]} for r, _ in queue]
