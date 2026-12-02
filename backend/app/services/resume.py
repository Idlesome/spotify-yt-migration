"""Additive "Continue import" for playlists that already have a YT counterpart.

HARD INVARIANT: this module never removes, replaces or reorders an existing
YT playlist entry. The only YT mutations it performs are
  1. ``add_items`` for tracks that are missing, and
  2. ``move_item`` on an entry it has just added (identified by the
     set_video_id it received), to put it in Spotify order.
It never calls remove_item / delete_playlist / clear_playlist.

"Present" is decided by the verifier's deterministic alignment
(``verifier.align``): a Spotify position is present when a YT entry is paired
with it (by the video id the importer proposed/placed, else by an
engine-confirmed verified/strong_match). Positions classified ``missing`` are
the only resume targets. ``mismatch`` / ``unverified`` pairs are reported as
"needs Correct" and left alone.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Callable, Dict, List, Optional

from .. import db
from ..adapters.interfaces import SpotifyItem, SpotifyPort, YTMusicPort
from ..adapters.ytmusic import YTMusicBlocked
from ..matching.engine import classify_pair as _classify_pair
from ..matching.engine import select_candidate as _select_candidate
from ..matching.models import TrackMeta
from . import catalog, importer, jobs, overview, verifier

ReportFn = Callable[[int, int, str], None]

PLAN_OP = "import.resume.plan"
PRESENT_CLASSES = ("verified", "strong_match")
NEEDS_CORRECT_CLASSES = ("mismatch", "unverified")


def _counterpart(conn: sqlite3.Connection, spotify_playlist_id: str) -> str:
    row = overview.overview_row(conn, spotify_playlist_id)
    if row is None:
        raise RuntimeError("Unknown Spotify playlist (refresh the overview)")
    if row["yt"] is None:
        if row["ambiguous_yt_ids"]:
            raise RuntimeError(f"Cannot continue: {row['reason']}")
        raise RuntimeError("Cannot continue: this playlist has no YT counterpart. "
                           "Use the normal import instead.")
    return row["yt"]["id"]


def _cached_spotify_items(conn: sqlite3.Connection, spotify_playlist_id: str) -> List[SpotifyItem]:
    rows = conn.execute(
        """SELECT i.position, t.* FROM spotify_playlist_items i
           JOIN spotify_tracks t ON t.id = i.track_id
           WHERE i.playlist_id = ? ORDER BY i.position""", (spotify_playlist_id,)).fetchall()
    return [SpotifyItem(position=r["position"], track=TrackMeta(
        title=r["title"], artists=tuple(json.loads(r["artists"]) if r["artists"] else ()),
        album=r["album"], duration_ms=r["duration_ms"], isrc=r["isrc"], source_id=r["id"]))
        for r in rows]


def _expected(conn: sqlite3.Connection, spotify_playlist_id: str) -> Dict[int, Optional[str]]:
    return {r["position"]: r["youtube_video_id"] or r["proposed_video_id"]
            for r in conn.execute("SELECT * FROM track_mappings WHERE spotify_playlist_id = ?",
                                  (spotify_playlist_id,))}


def _mapping_dicts(conn: sqlite3.Connection, spotify_playlist_id: str, positions) -> List[dict]:
    out = []
    for pos in sorted(positions):
        row = conn.execute("SELECT * FROM track_mappings WHERE spotify_playlist_id = ? AND position = ?",
                           (spotify_playlist_id, pos)).fetchone()
        if row is not None:
            out.append(importer._mapping_dict(row))
    return out


def _split(mappings: List[dict]):
    return ([m for m in mappings if m["proposed"]], [m for m in mappings if not m["proposed"]])


def prepare(
    spotify_playlist_id: str, spotify: SpotifyPort, yt: YTMusicPort, conn: sqlite3.Connection,
    report: ReportFn, *, select_candidate=_select_candidate, classify_pair=_classify_pair,
    on_track: Optional[importer.TrackEventFn] = None,
) -> dict:
    """Build the resume plan. Read-only toward YT (only my_playlists,
    playlist_items and the search methods are called: search_songs,
    search_songs_public, search_albums, album_tracks, search_videos)."""
    report(0, 1, "locating YT counterpart")
    jobs.step("Fetching Spotify playlist…")
    catalog.upsert_spotify_playlist(conn, spotify.playlist(spotify_playlist_id))
    jobs.step("Refreshing YouTube Music library…")
    catalog.sync_yt_playlists(conn, yt.my_playlists())
    yt_id = _counterpart(conn, spotify_playlist_id)

    # Fetches + caches both sides, aligns, classifies; persisted as a normal
    # verification run so "needs Correct" items can be handled on Verify/Correct.
    rep = verifier.verify(spotify_playlist_id, yt_id, spotify, yt, conn, lambda *_a, **_k: None,
                          classify_pair=classify_pair)
    results = [r for r in rep["results"] if r["spotify_position"] is not None]
    present = sum(1 for r in results if r["classification"] in PRESENT_CLASSES)
    needs_correct = [
        {"position": r["spotify_position"],
         "spotify_title": (r["data"]["spotify"] or {}).get("title"),
         "classification": r["classification"], "reason": r["reason"]}
        for r in results if r["classification"] in NEEDS_CORRECT_CLASSES]
    targets = [r for r in results if r["classification"] == "missing"]

    sp_by_pos = {i.position: i.track for i in _cached_spotify_items(conn, spotify_playlist_id)}
    search_limit = db.get_setting(conn, "search_limit")
    tol = db.get_setting(conn, "duration_tolerance_ms")
    cache: dict = {}
    total = len(targets)
    for n, r in enumerate(targets, start=1):
        pos = r["spotify_position"]
        track = sp_by_pos[pos]
        if on_track is not None:
            on_track(importer.checking_event(pos, track, n, total))
        existing = conn.execute(
            "SELECT * FROM track_mappings WHERE spotify_playlist_id = ? AND position = ?",
            (spotify_playlist_id, pos)).fetchone()
        keep_manual = (existing is not None and existing["match_method"] == "manual"
                       and existing["proposed_video_id"]
                       and existing["spotify_track_id"] == track.source_id)
        if not keep_manual:
            cached = cache.get(track.source_id)
            if cached is None and importer.reuse_if_possible(conn, track, spotify_playlist_id, pos):
                jobs.step(f"Reusing existing match: {track.title}", n, total)
            else:
                jobs.step(f"Matching {n}/{total}: {track.title}", n, total)
                if cached is None:
                    cached = importer.rescore_stored(conn, track, spotify_playlist_id, pos,
                                                     tol, select_candidate)
                    if cached is None:
                        cached = importer.search_and_select(yt, track, search_limit, tol,
                                                            select_candidate)
                    cache[track.source_id] = cached
                selection, cands = cached
                importer._persist_mapping(conn, spotify_playlist_id, pos, track, selection, cands)
        # The entry is not on YT any more/yet: drop stale "already placed" data.
        conn.execute(
            "UPDATE track_mappings SET youtube_video_id = NULL, youtube_set_video_id = NULL,"
            " youtube_title = NULL, youtube_artists = NULL, youtube_duration_ms = NULL"
            " WHERE spotify_playlist_id = ? AND position = ?", (spotify_playlist_id, pos))
        conn.commit()
        if on_track is not None:
            on_track(importer.result_event(conn, spotify_playlist_id, pos, n, total))
        report(n, total, f"Matched {n}/{total}: {track.title}")

    to_add, unmatched = _split(_mapping_dicts(conn, spotify_playlist_id, [r["spotify_position"] for r in targets]))
    plan = {"spotify_playlist_id": spotify_playlist_id, "yt_playlist_id": yt_id, "present": present,
            "needs_correct": needs_correct, "to_add": to_add, "unmatched": unmatched,
            "verification_run_id": rep["run"]["id"]}
    db.log_op(conn, PLAN_OP, plan)
    return plan


def last_plan(conn: sqlite3.Connection, spotify_playlist_id: str) -> Optional[dict]:
    """Most recent plan for this playlist. to_add/unmatched are rebuilt from the
    current mapping rows so manual picks made since are reflected."""
    for row in conn.execute("SELECT detail FROM operation_log WHERE operation = ? ORDER BY id DESC",
                            (PLAN_OP,)):
        plan = json.loads(row["detail"])
        if plan.get("spotify_playlist_id") != spotify_playlist_id:
            continue
        positions = [m["position"] for m in plan["to_add"] + plan["unmatched"]]
        plan["to_add"], plan["unmatched"] = _split(_mapping_dicts(conn, spotify_playlist_id, positions))
        return plan
    return None


def _blocked_stop(conn: sqlite3.Connection, yt_id: str, position: int, stage: str,
                  exc: YTMusicBlocked) -> dict:
    """Log and describe a stop caused by a YouTube Music block. The entry may
    already be on YT; the next run recomputes presence, so nothing is lost."""
    db.log_op(conn, "import.resume.blocked", {"yt_playlist_id": yt_id, "position": position,
                                              "stage": stage, "error": str(exc)})
    return {"reason": "ytmusic_blocked", "message": str(exc), "retry_after_s": exc.retry_after_s,
            "retry_at": exc.retry_at.isoformat() if exc.retry_at else None}


def execute(
    spotify_playlist_id: str, positions: Optional[List[int]], yt: YTMusicPort,
    conn: sqlite3.Connection, report: ReportFn, *, classify_pair=_classify_pair,
    should_stop: Optional[Callable[[], bool]] = None,
) -> dict:
    """Add the still-missing tracks (with a proposed video) in Spotify order.
    Idempotent: presence is recomputed from the live YT playlist."""
    yt_id = _counterpart(conn, spotify_playlist_id)
    tol = db.get_setting(conn, "duration_tolerance_ms")
    sp_items = _cached_spotify_items(conn, spotify_playlist_id)
    if not sp_items:
        raise RuntimeError("No cached Spotify items; run Continue import (plan) first.")
    title_by_pos = {i.position: i.track.title for i in sp_items}

    jobs.step("Fetching YouTube Music playlist…")
    fetched = sorted(yt.playlist_items(yt_id), key=lambda i: i.position)
    dismissed = verifier.dismissed_positions(conn, spotify_playlist_id)
    results, _ = verifier.align(sp_items, fetched, _expected(conn, spotify_playlist_id), tol, classify_pair,
                                dismissed=dismissed)
    missing = sorted(r["spotify_position"] for r in results
                     if r["spotify_position"] is not None and r["classification"] == "missing")
    # set_video_id of the YT entry aligned to each non-missing Spotify position
    anchors: Dict[int, str] = {}
    for r in results:
        if r["spotify_position"] is not None and r["classification"] != "missing":
            sv = ((r["data"].get("youtube") or {}).get("set_video_id"))
            if sv:
                anchors[r["spotify_position"]] = sv

    added: List[dict] = []
    failed: List[dict] = []
    skipped: List[dict] = []
    wanted = None if positions is None else set(positions)
    for p in sorted(wanted or ()):
        if p not in title_by_pos:
            skipped.append({"position": p, "spotify_title": None, "reason": "no such Spotify position"})
        elif p in dismissed and p not in missing:
            skipped.append({"position": p, "spotify_title": title_by_pos[p],
                            "reason": "dismissed by user (no YouTube Music match)"})
        elif p not in missing:
            skipped.append({"position": p, "spotify_title": title_by_pos[p],
                            "reason": "already present on YT"})
    todo = []
    for p in missing:
        row = conn.execute("SELECT * FROM track_mappings WHERE spotify_playlist_id = ? AND position = ?",
                           (spotify_playlist_id, p)).fetchone()
        if wanted is not None and p not in wanted:
            skipped.append({"position": p, "spotify_title": title_by_pos[p], "reason": "not selected"})
        elif row is None or not row["proposed_video_id"]:
            skipped.append({"position": p, "spotify_title": title_by_pos[p],
                            "reason": (row["reason"] if row is not None and row["reason"] else None)
                            or "no proposed video; nothing substituted"})
        else:
            todo.append((p, row["proposed_video_id"], row["id"]))

    known = {i.set_video_id for i in fetched}
    total = len(todo)
    stopped = None
    for n, (pos, vid, mapping_id) in enumerate(todo):
        if should_stop is not None and should_stop():
            stopped = {"reason": "cancelled", "message": "Cancelled by user."}
            db.log_op(conn, "import.resume.cancelled", {"yt_playlist_id": yt_id, "remaining": total - n})
            break
        title = title_by_pos[pos]
        report(n, total, f"Adding {n + 1}/{total}: {title}")
        jobs.step(f"Adding {n + 1}/{total}: {title}", n, total)

        def fail(msg, state):
            failed.append({"position": pos, "spotify_title": title, "error": msg, "state": state})
            db.log_op(conn, "import.resume.failed", {"yt_playlist_id": yt_id, "position": pos,
                                                     "video_id": vid, "error": msg, "state": state})

        try:
            rejected = yt.add_items(yt_id, [vid]) or []
            if rejected:
                msg = f"YouTube Music rejected this video: {rejected[0]['reason']}"
                skipped.append({"position": pos, "spotify_title": title, "reason": msg})
                db.log_op(conn, "import.resume.rejected", {"yt_playlist_id": yt_id, "position": pos,
                                                           "video_id": vid, "error": rejected[0]["reason"]})
                continue
            db.log_op(conn, "import.resume.add", {"yt_playlist_id": yt_id, "position": pos, "video_id": vid})
            after = yt.playlist_items(yt_id)
        except YTMusicBlocked as exc:
            stopped = _blocked_stop(conn, yt_id, pos, "add", exc)
            break
        except Exception as exc:  # noqa: BLE001
            fail(f"add failed: {exc}", "add_failed")
            continue
        new = [i for i in after if i.set_video_id not in known and i.video_id == vid]
        known = {i.set_video_id for i in after}
        if not new:
            fail("new entry not found in playlist after add; nothing was removed", "add_unconfirmed")
            continue
        entry = max(new, key=lambda i: i.position)

        jobs.step(f"Moving into position: {title}", n, total)
        successor = next((anchors[q] for q in sorted(anchors) if q > pos), None)
        move_error = None
        if successor is not None:  # no successor: the appended entry is already at the end
            try:
                yt.move_item(yt_id, entry.set_video_id, successor)
                db.log_op(conn, "import.resume.move", {"set_video_id": entry.set_video_id,
                                                       "before": successor, "position": pos})
            except YTMusicBlocked as exc:
                stopped = _blocked_stop(conn, yt_id, pos, "move", exc)
                break
            except Exception as exc:  # noqa: BLE001
                move_error = str(exc)
                db.log_op(conn, "import.resume.move_failed", {"set_video_id": entry.set_video_id,
                                                              "position": pos, "error": move_error})
        jobs.step(f"Confirming {title} is in the playlist…", n, total)
        try:
            confirm = yt.playlist_items(yt_id)
        except YTMusicBlocked as exc:
            stopped = _blocked_stop(conn, yt_id, pos, "confirm", exc)
            break
        except Exception as exc:  # noqa: BLE001
            fail(f"re-fetch after add failed: {exc}", "add_unconfirmed")
            continue
        final = next((i for i in confirm if i.set_video_id == entry.set_video_id), None)
        if final is None:
            fail("added entry could not be confirmed present", "add_unconfirmed")
            continue
        known = {i.set_video_id for i in confirm}
        conn.execute("UPDATE yt_playlists SET track_count = ? WHERE id = ?", (len(confirm), yt_id))
        catalog.upsert_yt_items(conn, yt_id, confirm)
        conn.execute(
            "UPDATE track_mappings SET youtube_video_id = ?, youtube_set_video_id = ?, youtube_title = ?,"
            " youtube_artists = ?, youtube_duration_ms = ? WHERE id = ?",
            (final.video_id, final.set_video_id, final.track.title,
             json.dumps(list(final.track.artists)), final.track.duration_ms, mapping_id))
        conn.commit()
        anchors[pos] = final.set_video_id
        if move_error is not None:
            fail(f"added at end; move failed: {move_error}", "added_move_failed")
        else:
            added.append({"position": pos, "spotify_title": title, "video_id": vid})
            db.log_op(conn, "import.resume.confirm", {"position": pos, "set_video_id": final.set_video_id})
    db.log_op(conn, "import.resume.execute", {"spotify_playlist_id": spotify_playlist_id,
                                              "added": len(added), "failed": len(failed),
                                              "skipped": len(skipped)})
    report(total, total, "done")
    jobs.step(f"Added {len(added)}, failed {len(failed)}, skipped {len(skipped)}", total, total)
    out = {"added": added, "failed": failed, "skipped": skipped,
           # Present on YT, including entries added at the end because the move failed.
           "matched": importer.matched_tracks(
               conn, spotify_playlist_id,
               [a["position"] for a in added]
               + [f["position"] for f in failed if f["state"] == "added_move_failed"])}
    if stopped is not None:
        out["stopped"] = stopped
        out["remaining"] = [{"position": p, "spotify_title": title_by_pos[p]} for p, _v, _m in todo[n:]]
    return out
