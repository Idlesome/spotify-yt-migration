"""Read-only playlist verification.

STRICTLY READ-ONLY with respect to YouTube Music: this module only calls
``my_playlists`` and ``playlist_items`` on the YT port and never any
mutating method (create_playlist/add_items/remove_item/move_item).
"""
from __future__ import annotations

import json
import sqlite3
from typing import Callable, Dict, List, Optional

from .. import db
from ..adapters.interfaces import SpotifyPort, YTItem, YTMusicPort
from ..matching.engine import classify_pair as _classify_pair
from ..matching.models import Classification, TrackMeta
from . import catalog, jobs

ReportFn = Callable[[int, int, str], None]


def yt_meta_dict(item: YTItem) -> dict:
    d = item.track.to_dict()
    d["video_id"] = item.video_id
    d["set_video_id"] = item.set_video_id
    d["position"] = item.position
    return d


def _delta(a: Optional[int], b: Optional[int]) -> Optional[int]:
    return None if a is None or b is None else abs(a - b)


def align(sp_items: List, yt_items: List[YTItem], expected: Dict[int, Optional[str]],
          tol, classify_pair=_classify_pair, dismissed: Optional[set] = None):
    """Pure, read-only alignment + classification (no I/O, no db).

    ``expected`` maps Spotify position -> video id the importer proposed or
    placed. Returns ``(results, paired_class)``: result dicts in the shape
    persisted by verify(), and spotify position -> classification for the
    paired positions. ``dismissed`` = Spotify positions the user dismissed:
    when unpaired they are classified 'dismissed' instead of 'missing'."""
    sp_by_pos = {i.position: i.track for i in sp_items}
    sp_positions = sorted(sp_by_pos)
    claimed: set = set()          # indices into yt_items
    pairs: Dict[int, int] = {}    # spotify position -> index into yt_items

    # Pass 1: by expected video id, earliest unclaimed.
    for sp_pos in sp_positions:
        want = expected.get(sp_pos)
        if not want:
            continue
        for k, y in enumerate(yt_items):
            if k not in claimed and y.video_id == want:
                pairs[sp_pos] = k
                claimed.add(k)
                break

    # Pass 2: engine-confirmed verified/strong_match, earliest unclaimed.
    good = (Classification.VERIFIED, Classification.STRONG_MATCH)
    for sp_pos in sp_positions:
        if sp_pos in pairs:
            continue
        for k, y in enumerate(yt_items):
            if k in claimed:
                continue
            if classify_pair(sp_by_pos[sp_pos], y.track, duration_tolerance_ms=tol).classification in good:
                pairs[sp_pos] = k
                claimed.add(k)
                break

    # Order check among paired items.
    paired_sp = sorted(pairs)
    actual_seq = [yt_items[pairs[p]].position for p in paired_sp]
    ideal_seq = sorted(actual_seq)
    order_note = {
        p: f"out of order: YT position {a} vs expected {e}"
        for p, a, e in zip(paired_sp, actual_seq, ideal_seq) if a != e
    }

    results: List[dict] = []
    paired_class: Dict[int, str] = {}
    for sp_pos in sp_positions:
        meta: TrackMeta = sp_by_pos[sp_pos]
        if sp_pos in pairs:
            y = yt_items[pairs[sp_pos]]
            res = classify_pair(meta, y.track, duration_tolerance_ms=tol)
            reason = res.reason
            if sp_pos in order_note:
                reason = f"{reason}; {order_note[sp_pos]}"
            cls = res.classification.value
            paired_class[sp_pos] = cls
            data = {"spotify": meta.to_dict(), "youtube": yt_meta_dict(y),
                    "duration_delta_ms": _delta(meta.duration_ms, y.track.duration_ms)}
            ypos: Optional[int] = y.position
        elif dismissed and sp_pos in dismissed:
            cls, reason, ypos = "dismissed", "dismissed by user (no YouTube Music match)", None
            data = {"spotify": meta.to_dict(), "youtube": None, "duration_delta_ms": None}
        else:
            cls, reason, ypos = "missing", "no YT entry matches this Spotify track", None
            data = {"spotify": meta.to_dict(), "youtube": None, "duration_delta_ms": None}
        results.append({"idx": len(results), "spotify_position": sp_pos, "yt_position": ypos,
                        "classification": cls, "reason": reason, "data": data})

    paired_vid_to_sp: Dict[str, int] = {}
    for sp_pos in paired_sp:
        paired_vid_to_sp.setdefault(yt_items[pairs[sp_pos]].video_id, sp_pos)
    for k, y in enumerate(yt_items):
        if k in claimed:
            continue
        reason = "present on YT but not in Spotify source"
        if y.video_id in paired_vid_to_sp:
            reason += f" (duplicate of position {paired_vid_to_sp[y.video_id]})"
        results.append({"idx": len(results), "spotify_position": None, "yt_position": y.position,
                        "classification": "extra", "reason": reason,
                        "data": {"spotify": None, "youtube": yt_meta_dict(y), "duration_delta_ms": None}})
    return results, paired_class


def dismissed_positions(conn: sqlite3.Connection, spotify_playlist_id: str) -> set:
    """Positions whose mapping is dismissed or whose Spotify track is in dismissed_tracks."""
    return {r["position"] for r in conn.execute(
        """SELECT position FROM track_mappings WHERE spotify_playlist_id = ?
           AND (status = 'dismissed' OR spotify_track_id IN (SELECT spotify_track_id FROM dismissed_tracks))""",
        (spotify_playlist_id,))}


def verify(
    spotify_playlist_id: str,
    yt_playlist_id: str,
    spotify: SpotifyPort,
    yt: YTMusicPort,
    conn: sqlite3.Connection,
    report: ReportFn,
    *,
    classify_pair=_classify_pair,
) -> dict:
    """Align Spotify tracks with YT entries deterministically, classify each
    pair with the engine, persist a run, and return the report dict."""
    tol = db.get_setting(conn, "duration_tolerance_ms")
    report(0, 4, "fetching Spotify playlist")
    jobs.step("Fetching Spotify playlist…")
    sp_summary = spotify.playlist(spotify_playlist_id)
    catalog.upsert_spotify_playlist(conn, sp_summary)
    sp_items = sorted(spotify.playlist_items(spotify_playlist_id), key=lambda i: i.position)
    catalog.check_spotify_fetch(sp_summary, sp_items)
    catalog.upsert_spotify_items(conn, spotify_playlist_id, sp_items)

    report(1, 4, "fetching YouTube Music playlist")
    jobs.step("Fetching YouTube Music playlist…")
    title, desc = yt_playlist_id, None
    cached = conn.execute("SELECT * FROM yt_playlists WHERE id = ?", (yt_playlist_id,)).fetchone()
    if cached:
        title, desc = cached["title"], cached["description"]
    for s in yt.my_playlists():
        if s.id == yt_playlist_id:
            title, desc = s.name, s.description
            break
    yt_items = sorted(yt.playlist_items(yt_playlist_id), key=lambda i: i.position)
    catalog.upsert_yt_playlist(conn, yt_playlist_id, title, desc, len(yt_items))
    catalog.upsert_yt_items(conn, yt_playlist_id, yt_items)

    run_id = db.new_id()
    started_at = db.now_iso()
    conn.execute(
        "INSERT INTO verification_runs (id, spotify_playlist_id, yt_playlist_id, started_at) VALUES (?,?,?,?)",
        (run_id, spotify_playlist_id, yt_playlist_id, started_at),
    )
    conn.commit()

    report(2, 4, "aligning and classifying")
    jobs.step(f"Comparing {len(sp_items)} Spotify tracks with {len(yt_items)} YouTube entries…")
    expected: Dict[int, Optional[str]] = {}
    for r in conn.execute("SELECT * FROM track_mappings WHERE spotify_playlist_id = ?", (spotify_playlist_id,)):
        expected[r["position"]] = r["youtube_video_id"] or r["proposed_video_id"]

    results, paired_class = align(sp_items, yt_items, expected, tol, classify_pair,
                                  dismissed=dismissed_positions(conn, spotify_playlist_id))

    summary = {"total": len(results), "verified": 0, "strong_match": 0, "mismatch": 0,
               "unverified": 0, "missing": 0, "dismissed": 0, "extra": 0, "duplicate_extra": 0}
    for r in results:
        summary[r["classification"]] += 1
        if r["classification"] == "extra" and "duplicate of position" in r["reason"]:
            summary["duplicate_extra"] += 1

    report(3, 4, "saving results")
    jobs.step("Saving verification results…")
    now = db.now_iso()
    with conn:
        for r in results:
            conn.execute(
                "INSERT INTO verification_results (run_id, idx, spotify_position, yt_position,"
                " classification, reason, data) VALUES (?,?,?,?,?,?,?)",
                (run_id, r["idx"], r["spotify_position"], r["yt_position"],
                 r["classification"], r["reason"], json.dumps(r["data"])),
            )
        for sp_pos, cls in paired_class.items():
            conn.execute(
                "UPDATE track_mappings SET last_verified_at = ?, status = ?"
                " WHERE spotify_playlist_id = ? AND position = ?",
                (now, cls, spotify_playlist_id, sp_pos),
            )
        conn.execute("UPDATE verification_runs SET finished_at = ?, summary = ? WHERE id = ?",
                     (now, json.dumps(summary), run_id))
    db.log_op(conn, "verify.run", {"run_id": run_id, "spotify_playlist_id": spotify_playlist_id,
                                   "yt_playlist_id": yt_playlist_id, "summary": summary})
    report(4, 4, "done")
    run = {"id": run_id, "spotify_playlist_id": spotify_playlist_id, "yt_playlist_id": yt_playlist_id,
           "started_at": started_at, "finished_at": now, "summary": summary}
    return {"run": run, "results": results, "summary": summary}
