"""Spotify -> YouTube Music import workflow.

prepare():  search + match per track, persist proposals in track_mappings.
preview():  read-only view of those proposals.
manual_select(): user picks (or clears) a proposal from stored candidates.
execute():  create the YT playlist from proposals only; never substitutes.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from collections import Counter
from typing import Callable, Optional

from .. import db
from ..adapters.interfaces import SpotifyPort, YTMusicPort
from ..adapters.ytmusic import YTMusicBlocked
from ..matching.engine import select_candidate as _select_candidate
from ..matching.models import Classification, SelectionResult, TrackMeta
from ..matching.normalize import canonical_title, normalize_artists, search_query, video_search_query
from . import catalog, jobs

ReportFn = Callable[[int, int, str], None]


class ImportStageError(RuntimeError):
    """An import step failed. ``stage`` is create | add | confirm;
    ``yt_playlist_id`` is set once the YT playlist exists (it is already
    linked then, so Continue import can complete it)."""

    def __init__(self, message: str, stage: str, yt_playlist_id: Optional[str] = None) -> None:
        super().__init__(message)
        self.stage = stage
        self.yt_playlist_id = yt_playlist_id


def _candidate_dict(evaluation, kind: str = "song") -> dict:
    c = evaluation.candidate
    r = evaluation.result
    return {
        "video_id": c.source_id,
        "title": c.title,
        "artists": list(c.artists),
        "album": c.album,
        "duration_ms": c.duration_ms,
        "classification": r.classification.value,
        "reason": r.reason,
        "kind": kind,
    }


def _has_selection(selection: SelectionResult) -> bool:
    return selection.selected is not None and not selection.ambiguous


def _status_for(selection: SelectionResult) -> str:
    if _has_selection(selection):
        return selection.classification.value  # verified | strong_match
    if selection.classification == Classification.MISSING:
        return "missing"
    return "unverified"  # ambiguous or only review-worthy candidates


def _stage(track: TrackMeta, found, tol: int, select_candidate, seen: set, kind: str,
           prefilter: bool = False, keep=None):
    """Run one search stage. Returns (selection, pairs) where pairs are
    (evaluation, candidate dict) for evaluations not already in ``seen``
    (``seen`` is updated). With ``prefilter`` already-seen results are not
    even evaluated. ``keep(evaluation)`` limits which are stored."""
    if prefilter:
        found = [t for t in found if t.source_id not in seen]
    sel = select_candidate(track, found, duration_tolerance_ms=tol)
    pairs = []
    for e in sel.evaluations:
        vid = e.candidate.source_id
        if vid in seen:
            continue
        if keep is not None and not keep(e, sel):
            continue
        seen.add(vid)
        pairs.append((e, _candidate_dict(e, kind)))
    return sel, pairs


def _first_strong(pairs):
    return [e for e, _ in pairs if e.result.classification == Classification.STRONG_MATCH]


def search_and_select(yt: YTMusicPort, track: TrackMeta, limit: int, tol: int,
                      select_candidate=_select_candidate):
    """Staged search; the first stage with a verified/strong selection wins.

    a. authenticated song search (personalised; unstable ranking)
    b. unauthenticated (non-personalised) song search
    c. album tracklist: albums with the same title and an overlapping artist
    d. regular YouTube videos (rules 3g/3i); a second query
       "{artist} - {title}" runs only if the first found no strong video

    Returns (SelectionResult, candidate dicts) in stage order, deduped by
    video id. Nothing is ever selected without select_candidate approving it."""
    query = search_query(track.title, track.artists)
    selection = select_candidate(track, yt.search_songs(query, limit=limit), duration_tolerance_ms=tol)
    seen: set = set()
    cands = []
    for e in selection.evaluations:
        if e.candidate.source_id not in seen:
            seen.add(e.candidate.source_id)
            cands.append(_candidate_dict(e, "song"))
    # A selected or ambiguous-strong song result means songs already cover it.
    if _has_selection(selection) or selection.ambiguous:
        return selection, cands
    evals = list(selection.evaluations)

    # b. non-personalised songs
    sel_b, pairs = _stage(track, yt.search_songs_public(query, limit=limit), tol, select_candidate,
                          seen, "song", prefilter=True)
    evals += [e for e, _ in pairs]
    cands += [d for _, d in pairs]
    if _has_selection(sel_b):
        note = "found via non-personalised YouTube Music search"
        return replace(sel_b, reason=f"{sel_b.reason} ({note})", evaluations=tuple(evals)), cands

    # c. album tracklist
    if track.album and track.artists:
        want_title = canonical_title(track.album)
        want_artists = normalize_artists(track.artists)
        src_title = canonical_title(track.title)
        refs = [r for r in yt.search_albums(f"{track.album} {track.artists[0]}", limit=5)
                if canonical_title(r.title) == want_title
                and normalize_artists(r.artists) & want_artists][:2]
        for ref in refs:
            sel_c, pairs = _stage(
                track, yt.album_tracks(ref.browse_id), tol, select_candidate, seen, "album_track",
                keep=lambda e, s: (canonical_title(e.candidate.title) == src_title
                                   or e.candidate is s.selected))
            evals += [e for e, _ in pairs]
            cands += [d for _, d in pairs]
            if _has_selection(sel_c):
                reason = (f"Found on YouTube Music album '{ref.title}' tracklist "
                          f"({sel_c.reason})")
                return replace(sel_c, selection_basis="album_track", reason=reason,
                               evaluations=tuple(evals)), cands

    # d. videos
    vcands = []
    q2 = video_search_query(track.title, track.artists)
    queries = [query] + ([q2] if q2 and q2 != query else [])
    for i, vq in enumerate(queries):
        if i and _first_strong(vcands):
            break  # second query only when the first found no strong video
        vsel = select_candidate(track, yt.search_videos(vq, limit=limit), duration_tolerance_ms=tol)
        for e in vsel.evaluations:
            if e.candidate.source_id in seen:
                continue
            seen.add(e.candidate.source_id)
            vcands.append((e, _candidate_dict(e, "video")))
    evals += [e for e, _ in vcands]
    cands += [d for _, d in vcands]
    strong = _first_strong(vcands)
    if not strong:
        return (replace(selection, evaluations=tuple(evals)) if len(evals) != len(selection.evaluations)
                else selection), cands
    pick = strong[0]
    extra = f" ({len(strong)} matching videos; first in search order chosen)" if len(strong) > 1 else ""
    reason = (f"No strong YouTube Music song match; using YouTube video "
              f"'{pick.candidate.title}' ({pick.result.reason}){extra}")
    chosen = SelectionResult(
        selected=pick.candidate, selection_basis="video_title",
        classification=Classification.STRONG_MATCH, ambiguous=False, reason=reason,
        evaluations=tuple(evals))
    return chosen, cands


def _persist_mapping(conn: sqlite3.Connection, playlist_id: str, position: int,
                     track: TrackMeta, selection: SelectionResult,
                     candidates: Optional[list] = None) -> None:
    existing = conn.execute(
        "SELECT id FROM track_mappings WHERE spotify_playlist_id = ? AND position = ?",
        (playlist_id, position),
    ).fetchone()
    mapping_id = existing["id"] if existing else db.new_id()
    has_sel = _has_selection(selection)
    # youtube_* / last_verified_at are deliberately not touched on conflict.
    conn.execute(
        """
        INSERT INTO track_mappings (
            id, spotify_playlist_id, position, spotify_track_id, spotify_isrc,
            spotify_title, spotify_artists, spotify_album, spotify_duration_ms,
            status, match_method, reason, candidates, proposed_video_id
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(spotify_playlist_id, position) DO UPDATE SET
            spotify_track_id=excluded.spotify_track_id, spotify_isrc=excluded.spotify_isrc,
            spotify_title=excluded.spotify_title, spotify_artists=excluded.spotify_artists,
            spotify_album=excluded.spotify_album, spotify_duration_ms=excluded.spotify_duration_ms,
            status=excluded.status, match_method=excluded.match_method, reason=excluded.reason,
            candidates=excluded.candidates, proposed_video_id=excluded.proposed_video_id
        """,
        (
            mapping_id, playlist_id, position, track.source_id, track.isrc,
            track.title, json.dumps(list(track.artists)), track.album, track.duration_ms,
            _status_for(selection),
            selection.selection_basis if has_sel else None,
            selection.reason,
            json.dumps(candidates if candidates is not None
                       else [_candidate_dict(e) for e in selection.evaluations]),
            selection.selected.source_id if has_sel else None,
        ),
    )


DISMISSED = "dismissed"
DISMISSED_REASON = "dismissed by user: no YouTube Music match"
UNDISMISSED_REASON = "dismissal undone by user"


def is_dismissed(conn: sqlite3.Connection, spotify_track_id: Optional[str]) -> bool:
    if not spotify_track_id:
        return False
    return conn.execute("SELECT 1 FROM dismissed_tracks WHERE spotify_track_id = ?",
                        (spotify_track_id,)).fetchone() is not None


def persist_dismissed(conn: sqlite3.Connection, playlist_id: str, position: int,
                      track: TrackMeta) -> None:
    """Persist this position in the dismissed state without any YT call. Stored
    candidates are kept. A row already placed on YT is left untouched."""
    existing = conn.execute(
        "SELECT id, youtube_video_id FROM track_mappings WHERE spotify_playlist_id = ? AND position = ?",
        (playlist_id, position)).fetchone()
    if existing is not None and existing["youtube_video_id"]:
        return
    cands = _stored_candidates(conn, track, playlist_id, position)
    mapping_id = existing["id"] if existing else db.new_id()
    conn.execute(
        """
        INSERT INTO track_mappings (
            id, spotify_playlist_id, position, spotify_track_id, spotify_isrc,
            spotify_title, spotify_artists, spotify_album, spotify_duration_ms,
            status, match_method, reason, candidates, proposed_video_id
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)
        ON CONFLICT(spotify_playlist_id, position) DO UPDATE SET
            spotify_track_id=excluded.spotify_track_id, spotify_isrc=excluded.spotify_isrc,
            spotify_title=excluded.spotify_title, spotify_artists=excluded.spotify_artists,
            spotify_album=excluded.spotify_album, spotify_duration_ms=excluded.spotify_duration_ms,
            status=excluded.status, match_method=excluded.match_method, reason=excluded.reason,
            candidates=excluded.candidates, proposed_video_id=NULL
        """,
        (mapping_id, playlist_id, position, track.source_id, track.isrc,
         track.title, json.dumps(list(track.artists)), track.album, track.duration_ms,
         DISMISSED, DISMISSED, DISMISSED_REASON, json.dumps(cands)))


def set_dismissed(conn: sqlite3.Connection, mapping_id: str, dismissed: bool) -> dict:
    """Dismiss ("no YT match, ignore it") or undo, for every playlist that
    contains the same Spotify track. Rows already on YT are never touched."""
    row = conn.execute("SELECT * FROM track_mappings WHERE id = ?", (mapping_id,)).fetchone()
    if row is None:
        raise ValueError(f"no such mapping: {mapping_id}")
    tid = row["spotify_track_id"]
    if dismissed:
        if row["youtube_video_id"]:
            raise ValueError("already added to YouTube Music; fix it on the Correct page instead")
        conn.execute("INSERT OR IGNORE INTO dismissed_tracks (spotify_track_id, created_at) VALUES (?,?)",
                     (tid, db.now_iso()))
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM track_mappings WHERE spotify_track_id = ? AND youtube_video_id IS NULL",
            (tid,))]
        conn.execute(
            """UPDATE track_mappings SET status = 'dismissed', match_method = 'dismissed',
               proposed_video_id = NULL, reason = ?
               WHERE spotify_track_id = ? AND youtube_video_id IS NULL""",
            (DISMISSED_REASON, tid))
        # The background add worker re-reads queued rows each pass and resume
        # skips rows without a proposed video, so dropping them is enough.
        for mid in ids:
            conn.execute("DELETE FROM review_add_queue WHERE mapping_id = ? AND state IN ('queued','pending')",
                         (mid,))
    else:
        conn.execute("DELETE FROM dismissed_tracks WHERE spotify_track_id = ?", (tid,))
        conn.execute(
            """UPDATE track_mappings SET status = 'unverified', match_method = NULL, reason = ?
               WHERE spotify_track_id = ? AND status = 'dismissed'""",
            (UNDISMISSED_REASON, tid))
    conn.commit()
    db.log_op(conn, "import.dismiss", {"mapping_id": mapping_id, "spotify_track_id": tid,
                                       "dismissed": dismissed})
    return _mapping_dict(conn.execute("SELECT * FROM track_mappings WHERE id = ?", (mapping_id,)).fetchone())


def candidate_from_url(conn: sqlite3.Connection, yt: YTMusicPort, mapping_id: str, url: str) -> dict:
    """Add a pasted YT/YT Music link to a mapping's stored candidates (front,
    replacing an entry with the same video id). Does not select it."""
    from . import manual_link
    row = conn.execute("SELECT * FROM track_mappings WHERE id = ?", (mapping_id,)).fetchone()
    if row is None:
        raise ValueError(f"no such mapping: {mapping_id}")
    video_id = manual_link.parse_video_id(url)
    source = TrackMeta(title=row["spotify_title"], artists=tuple(json.loads(row["spotify_artists"] or "[]")),
                       album=row["spotify_album"], duration_ms=row["spotify_duration_ms"],
                       isrc=row["spotify_isrc"], source_id=row["spotify_track_id"])
    cand = manual_link.build_candidate(yt, conn, source, video_id)
    merged = manual_link.merge_candidate(row["candidates"], cand)
    conn.execute("UPDATE track_mappings SET candidates = ? WHERE id = ?", (json.dumps(merged), mapping_id))
    conn.commit()
    db.log_op(conn, "import.candidate_from_url", {"mapping_id": mapping_id, "video_id": video_id,
                                                  "classification": cand["classification"]})
    mapping = _mapping_dict(conn.execute("SELECT * FROM track_mappings WHERE id = ?", (mapping_id,)).fetchone())
    return {"mapping": mapping, "candidate": cand}


REUSED_MARKER = "Already matched"
_REUSED_SUFFIX = "search skipped. "
_TRUSTED_STATUSES = ("verified", "strong_match", "corrected")


def reusable_match(conn: sqlite3.Connection, track: TrackMeta, playlist_id: str,
                   position: int) -> Optional[sqlite3.Row]:
    """An existing, trustworthy mapping for the same Spotify track (any
    playlist) that carries a video; None when the track must be searched.
    Never returns mismatch/unverified/missing rows (except a non-mismatch
    manual pick)."""
    if not track.source_id or is_dismissed(conn, track.source_id):
        return None
    return conn.execute(
        """SELECT * FROM track_mappings
           WHERE spotify_track_id = ?
             AND (youtube_video_id IS NOT NULL OR proposed_video_id IS NOT NULL)
             AND (status IN ('verified','strong_match','corrected')
                  OR (match_method = 'manual' AND status != 'mismatch'))
           ORDER BY (spotify_playlist_id = ? AND position = ?) DESC,
                    (youtube_video_id IS NOT NULL) DESC,
                    COALESCE(last_verified_at, '') DESC, id
           LIMIT 1""",
        (track.source_id, playlist_id, position)).fetchone()


def _persist_reused(conn: sqlite3.Connection, playlist_id: str, position: int,
                    track: TrackMeta, src: sqlite3.Row) -> None:
    """Write ``src``'s match into this playlist's mapping row, no YT call."""
    vid = src["youtube_video_id"] or src["proposed_video_id"]
    cands = json.loads(src["candidates"]) if src["candidates"] else []
    if not any(c.get("video_id") == vid for c in cands):
        cands.insert(0, {
            "video_id": vid, "title": src["youtube_title"],
            "artists": json.loads(src["youtube_artists"]) if src["youtube_artists"] else [],
            "album": None, "duration_ms": src["youtube_duration_ms"],
            "classification": src["status"], "reason": src["reason"], "kind": "song"})
    src_reason = src["reason"] or ""
    if src_reason.startswith(REUSED_MARKER) and _REUSED_SUFFIX in src_reason:
        src_reason = src_reason.split(_REUSED_SUFFIX, 1)[1]
    if src["spotify_playlist_id"] == playlist_id:
        prefix = f"{REUSED_MARKER} — search skipped. "
    else:
        prow = conn.execute("SELECT name FROM spotify_playlists WHERE id = ?",
                            (src["spotify_playlist_id"],)).fetchone()
        name = prow["name"] if prow and prow["name"] else src["spotify_playlist_id"]
        prefix = f"{REUSED_MARKER} in playlist '{name}' — search skipped. "
    existing = conn.execute(
        "SELECT id FROM track_mappings WHERE spotify_playlist_id = ? AND position = ?",
        (playlist_id, position)).fetchone()
    mapping_id = existing["id"] if existing else db.new_id()
    conn.execute(
        """
        INSERT INTO track_mappings (
            id, spotify_playlist_id, position, spotify_track_id, spotify_isrc,
            spotify_title, spotify_artists, spotify_album, spotify_duration_ms,
            status, match_method, reason, candidates, proposed_video_id
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(spotify_playlist_id, position) DO UPDATE SET
            spotify_track_id=excluded.spotify_track_id, spotify_isrc=excluded.spotify_isrc,
            spotify_title=excluded.spotify_title, spotify_artists=excluded.spotify_artists,
            spotify_album=excluded.spotify_album, spotify_duration_ms=excluded.spotify_duration_ms,
            status=excluded.status, match_method=excluded.match_method, reason=excluded.reason,
            candidates=excluded.candidates, proposed_video_id=excluded.proposed_video_id
        """,
        (mapping_id, playlist_id, position, track.source_id, track.isrc,
         track.title, json.dumps(list(track.artists)), track.album, track.duration_ms,
         src["status"], src["match_method"], prefix + src_reason, json.dumps(cands), vid))


def reuse_if_possible(conn: sqlite3.Connection, track: TrackMeta, playlist_id: str,
                      position: int) -> bool:
    """Persist an existing match for this track if one is reusable."""
    src = reusable_match(conn, track, playlist_id, position)
    if src is None:
        return False
    _persist_reused(conn, playlist_id, position, track, src)
    return True


RESCORED_MARKER = "Re-checked stored candidates (no search)"


def _stored_candidates(conn: sqlite3.Connection, track: TrackMeta, playlist_id: str,
                       position: int) -> list:
    """Stored candidate dicts for this Spotify track: this row first, then
    other rows with the same track id; deduped by video id (first wins)."""
    if not track.source_id:
        return []
    rows = conn.execute(
        """SELECT candidates FROM track_mappings
           WHERE spotify_track_id = ? AND candidates IS NOT NULL
           ORDER BY (spotify_playlist_id = ? AND position = ?) DESC, id""",
        (track.source_id, playlist_id, position)).fetchall()
    out, seen = [], set()
    for r in rows:
        try:
            lst = json.loads(r["candidates"]) or []
        except ValueError:
            continue
        for c in lst:
            vid = c.get("video_id")
            if vid and vid not in seen:
                seen.add(vid)
                out.append(c)
    return out


def rescore_stored(conn: sqlite3.Connection, track: TrackMeta, playlist_id: str, position: int,
                   tol: int, select_candidate=_select_candidate):
    """Re-evaluate already stored candidates with the current engine, in the
    same stage order as search_and_select (songs, album tracks, videos).
    On a selection persists it and returns (SelectionResult, candidate dicts);
    otherwise returns None and persists nothing (caller searches)."""
    stored = _stored_candidates(conn, track, playlist_id, position)
    if not stored:
        return None
    jobs.step(f"Re-checking stored candidates: {track.title}")
    groups: dict = {"song": [], "album_track": [], "video": []}
    kinds = {}
    for c in stored:
        kind = c.get("kind") or "song"
        kinds[c["video_id"]] = kind
        groups.setdefault(kind, []).append(TrackMeta(
            title=c.get("title") or "", artists=tuple(c.get("artists") or ()),
            album=c.get("album"), duration_ms=c.get("duration_ms"), isrc=None,
            source_id=c["video_id"]))
    sels = {k: select_candidate(track, v, duration_tolerance_ms=tol) if v else None
            for k, v in groups.items()}
    by_vid = {}
    for k, sel in sels.items():
        if sel is not None:
            for e in sel.evaluations:
                by_vid[e.candidate.source_id] = e
    cands = [_candidate_dict(by_vid[c["video_id"]], kinds[c["video_id"]]) if c["video_id"] in by_vid
             else c for c in stored]
    all_evals = tuple(by_vid.values())

    chosen = None
    sel = sels.get("song")
    if sel is not None and _has_selection(sel):
        chosen = sel
    if chosen is None:
        sel = sels.get("album_track")
        if sel is not None and _has_selection(sel):
            chosen = replace(sel, selection_basis="album_track",
                             reason=f"Found among stored album tracklist candidates ({sel.reason})")
    if chosen is None and sels.get("video") is not None:
        vsel = sels["video"]
        strong = [e for e in vsel.evaluations
                  if e.result.classification == Classification.STRONG_MATCH]
        if strong:
            pick = strong[0]
            extra = (f" ({len(strong)} matching videos; first in search order chosen)"
                     if len(strong) > 1 else "")
            chosen = SelectionResult(
                selected=pick.candidate, selection_basis="video_title",
                classification=Classification.STRONG_MATCH, ambiguous=False,
                reason=(f"No strong YouTube Music song match; using YouTube video "
                        f"'{pick.candidate.title}' ({pick.result.reason}){extra}"),
                evaluations=())
    if chosen is None:
        return None
    chosen = replace(chosen, reason=f"{RESCORED_MARKER}: {chosen.reason}", evaluations=all_evals)
    _persist_mapping(conn, playlist_id, position, track, chosen, cands)
    return chosen, cands


def prepare(
    spotify_playlist_id: str,
    spotify: SpotifyPort,
    yt: YTMusicPort,
    conn: sqlite3.Connection,
    report: ReportFn,
    *,
    select_candidate=_select_candidate,
    on_track: Optional[TrackEventFn] = None,
) -> dict:
    """Fetch the Spotify playlist, search YT Music per unique track, run the
    engine, persist proposals. Returns the preview dict. ``on_track`` gets a
    "checking" event before each track and a "result" event after it."""
    jobs.step("Fetching Spotify playlist…")
    sp_summary = spotify.playlist(spotify_playlist_id)
    catalog.upsert_spotify_playlist(conn, sp_summary)
    items = spotify.playlist_items(spotify_playlist_id)
    catalog.check_spotify_fetch(sp_summary, items)
    catalog.upsert_spotify_items(conn, spotify_playlist_id, items)

    search_limit = db.get_setting(conn, "search_limit")
    tolerance = db.get_setting(conn, "duration_tolerance_ms")

    total = len(items)
    cache: dict = {}  # spotify track id -> SelectionResult (duplicates reuse)
    for i, item in enumerate(items):
        track = item.track
        if on_track is not None:
            on_track(checking_event(item.position, track, i + 1, total))
        if is_dismissed(conn, track.source_id):
            jobs.step(f"Skipping dismissed track: {track.title}", i + 1, total)
            persist_dismissed(conn, spotify_playlist_id, item.position, track)
            if on_track is not None:
                on_track(result_event(conn, spotify_playlist_id, item.position, i + 1, total))
            report(i + 1, total, f"Dismissed {i + 1}/{total}: {track.title}")
            continue
        cached = cache.get(track.source_id)
        if cached is None and reuse_if_possible(conn, track, spotify_playlist_id, item.position):
            jobs.step(f"Reusing existing match: {track.title}", i + 1, total)
        else:
            jobs.step(f"Matching {i + 1}/{total}: {track.title}", i + 1, total)
            if cached is None:
                cached = rescore_stored(conn, track, spotify_playlist_id, item.position,
                                        tolerance, select_candidate)
                if cached is None:
                    cached = search_and_select(yt, track, search_limit, tolerance, select_candidate)
                cache[track.source_id] = cached
            selection, cands = cached
            _persist_mapping(conn, spotify_playlist_id, item.position, track, selection, cands)
        if on_track is not None:
            on_track(result_event(conn, spotify_playlist_id, item.position, i + 1, total))
        report(i + 1, total, f"Matched {i + 1}/{total}: {track.title}")
    conn.commit()
    db.log_op(conn, "import.prepare", {"spotify_playlist_id": spotify_playlist_id, "tracks": total})
    return preview(conn, spotify_playlist_id)


def _mapping_dict(row: sqlite3.Row) -> dict:
    candidates = json.loads(row["candidates"]) if row["candidates"] else []
    proposed = None
    if row["youtube_video_id"]:
        proposed = {
            "video_id": row["youtube_video_id"],
            "title": row["youtube_title"],
            "artists": json.loads(row["youtube_artists"]) if row["youtube_artists"] else [],
            "duration_ms": row["youtube_duration_ms"],
        }
    elif row["proposed_video_id"]:
        match = next((c for c in candidates if c["video_id"] == row["proposed_video_id"]), None)
        proposed = {
            "video_id": row["proposed_video_id"],
            "title": match["title"] if match else None,
            "artists": match["artists"] if match else [],
            "duration_ms": match["duration_ms"] if match else None,
        }
    return {
        "id": row["id"],
        "position": row["position"],
        "spotify_title": row["spotify_title"],
        "spotify_artists": json.loads(row["spotify_artists"]),
        "spotify_album": row["spotify_album"],
        "spotify_duration_ms": row["spotify_duration_ms"],
        "spotify_track_id": row["spotify_track_id"],
        "spotify_isrc": row["spotify_isrc"],
        "status": row["status"],
        "match_method": row["match_method"],
        "reason": row["reason"],
        "proposed": proposed,
        "queued": bool(row["proposed_video_id"]) and not row["youtube_video_id"],
        "candidates": candidates,
    }


def preview(conn: sqlite3.Connection, spotify_playlist_id: str) -> dict:
    """Build the import preview from the database only."""
    prow = conn.execute("SELECT * FROM spotify_playlists WHERE id = ?", (spotify_playlist_id,)).fetchone()
    playlist = dict(prow) if prow else {"id": spotify_playlist_id}
    rows = conn.execute(
        "SELECT * FROM track_mappings WHERE spotify_playlist_id = ? ORDER BY position",
        (spotify_playlist_id,),
    ).fetchall()
    mappings = [_mapping_dict(r) for r in rows]
    summary: dict = {"total": len(mappings)}
    for m in mappings:
        summary[m["status"]] = summary.get(m["status"], 0) + 1
    return {"playlist": playlist, "mappings": mappings, "summary": summary}


def manual_select(conn: sqlite3.Connection, mapping_id: str, video_id: Optional[str]) -> dict:
    """Manual pick from stored candidates, or clear with video_id=None.

    Never fabricates certainty: a pick keeps the candidate's stored engine
    classification only if it was verified/strong_match, otherwise the
    status is 'unverified'. match_method is always 'manual' for a pick.
    Clearing cannot restore the original engine outcome (selection cannot be
    re-run from stored candidates alone), so it sets status 'unverified',
    reason 'selection cleared by user' and no proposal.
    """
    row = conn.execute("SELECT * FROM track_mappings WHERE id = ?", (mapping_id,)).fetchone()
    if row is None:
        raise ValueError(f"no such mapping: {mapping_id}")
    if row["status"] == DISMISSED:
        raise ValueError("this track is dismissed; undo the dismissal first")

    if video_id is None:
        conn.execute(
            """UPDATE track_mappings SET proposed_video_id = NULL, match_method = NULL,
               status = 'unverified', reason = 'selection cleared by user' WHERE id = ?""",
            (mapping_id,),
        )
    else:
        candidates = json.loads(row["candidates"]) if row["candidates"] else []
        match = next((c for c in candidates if c["video_id"] == video_id), None)
        if match is None:
            raise ValueError(f"video_id {video_id} is not among the stored candidates")
        cls = match["classification"]
        status = cls if cls in ("verified", "strong_match") else "unverified"
        conn.execute(
            """UPDATE track_mappings SET proposed_video_id = ?, match_method = 'manual',
               status = ?, reason = ? WHERE id = ?""",
            (video_id, status, f"manually selected by user (engine classification: {cls})", mapping_id),
        )
    conn.commit()
    db.log_op(conn, "import.select", {"mapping_id": mapping_id, "video_id": video_id})
    return _mapping_dict(conn.execute("SELECT * FROM track_mappings WHERE id = ?", (mapping_id,)).fetchone())


TrackEventFn = Callable[[dict], None]


def checking_event(position: int, track: TrackMeta, n: int, total: int) -> dict:
    return {"phase": "checking", "position": position, "spotify_title": track.title,
            "spotify_artists": list(track.artists), "n": n, "total": total}


def result_event(conn: sqlite3.Connection, spotify_playlist_id: str, position: int,
                 n: int, total: int) -> dict:
    """Outcome of matching one track, read back from its persisted mapping.
    outcome: matched (has a proposed video, will be added) | needs_review
    (candidates exist but none confident; skipped) | not_found (skipped) |
    dismissed (user said "no YT match, ignore"; never searched)."""
    row = conn.execute("SELECT * FROM track_mappings WHERE spotify_playlist_id = ? AND position = ?",
                       (spotify_playlist_id, position)).fetchone()
    m = _mapping_dict(row)
    proposed = m.get("proposed")
    if m["status"] == DISMISSED:
        outcome = "dismissed"
    elif proposed:
        outcome = "matched"
    elif m["status"] == "missing":
        outcome = "not_found"
    else:
        outcome = "needs_review"
    return {"phase": "result", "position": position, "n": n, "total": total,
            "spotify_title": m["spotify_title"], "spotify_artists": m["spotify_artists"],
            "outcome": outcome, "status": m["status"], "reason": m.get("reason"),
            "reused": (m.get("reason") or "").startswith(REUSED_MARKER),
            "rescored": (m.get("reason") or "").startswith(RESCORED_MARKER),
            "youtube_title": proposed["title"] if proposed else None,
            "youtube_artists": proposed["artists"] if proposed else [],
            "video_id": proposed["video_id"] if proposed else None}


def matched_tracks(conn: sqlite3.Connection, spotify_playlist_id: str, positions) -> list:
    """Per-track report for positions that were added and confirmed: the
    Spotify track, the YouTube video it was matched to, and the match status."""
    wanted = set(positions)
    if not wanted:
        return []
    out = []
    for r in conn.execute("SELECT * FROM track_mappings WHERE spotify_playlist_id = ? ORDER BY position",
                          (spotify_playlist_id,)):
        if r["position"] not in wanted:
            continue
        out.append({
            "position": r["position"],
            "spotify_title": r["spotify_title"],
            "spotify_artists": json.loads(r["spotify_artists"] or "[]"),
            "youtube_title": r["youtube_title"],
            "youtube_artists": json.loads(r["youtube_artists"]) if r["youtube_artists"] else [],
            "video_id": r["youtube_video_id"] or r["proposed_video_id"],
            "status": r["status"],
            "reason": r["reason"],
        })
    return out


def execute(
    spotify_playlist_id: str,
    title: Optional[str],
    description: Optional[str],
    yt: YTMusicPort,
    conn: sqlite3.Connection,
    report: ReportFn,
) -> dict:
    """Create the YT playlist from mappings that have a proposed video, in
    Spotify order with duplicates preserved. Unmatched positions are skipped
    and reported, never substituted."""
    prow = conn.execute("SELECT * FROM spotify_playlists WHERE id = ?", (spotify_playlist_id,)).fetchone()
    final_title = title or (prow["name"] if prow else spotify_playlist_id)
    final_desc = description or ((prow["description"] if prow else "") or "")

    rows = conn.execute(
        "SELECT * FROM track_mappings WHERE spotify_playlist_id = ? ORDER BY position",
        (spotify_playlist_id,),
    ).fetchall()
    to_add = [r for r in rows if r["proposed_video_id"]]
    skipped = [
        {"position": r["position"], "spotify_title": r["spotify_title"], "reason": r["reason"] or r["status"]}
        for r in rows if not r["proposed_video_id"]
    ]

    steps = 3
    report(0, steps, "creating playlist")
    jobs.step("Creating YouTube Music playlist…")
    try:
        yt_id = yt.create_playlist(final_title, final_desc)
    except YTMusicBlocked as exc:
        exc.stage = "create"  # type: ignore[attr-defined] - read by log_import_failure
        raise
    except Exception as exc:  # noqa: BLE001
        raise ImportStageError(f"Creating the YT playlist failed: {exc}", "create") from exc
    db.log_op(conn, "import.create", {"spotify_playlist_id": spotify_playlist_id,
                                      "yt_playlist_id": yt_id, "title": final_title})
    # Link right away: whatever happens next, this YT playlist is a known,
    # partial counterpart that Continue import can fill - never an orphan.
    catalog.upsert_yt_playlist(conn, yt_id, final_title, final_desc, 0)
    catalog.create_link(conn, spotify_playlist_id, yt_id)

    video_ids = [r["proposed_video_id"] for r in to_add]
    report(1, steps, f"adding {len(video_ids)} tracks")
    jobs.step(f"Adding {len(video_ids)} tracks…", 0, len(video_ids))
    rejected: list = []
    try:
        if video_ids:
            rejected = yt.add_items(yt_id, video_ids) or []
    except YTMusicBlocked as exc:
        # Already linked above: stays a partial playlist that Continue import completes.
        exc.stage, exc.yt_playlist_id = "add", yt_id  # type: ignore[attr-defined]
        raise
    except Exception as exc:  # noqa: BLE001
        raise ImportStageError(f"Created YT playlist but adding tracks failed: {exc}",
                               "add", yt_id) from exc
    db.log_op(conn, "import.add", {"yt_playlist_id": yt_id, "count": len(video_ids) - len(rejected),
                                   "rejected": len(rejected)})

    # Rejected videos were skipped by the adapter; report them and drop them
    # from the alignment (a repeated video id is consumed once per failure).
    pending = Counter(f["video_id"] for f in rejected)
    reasons = {f["video_id"]: f["reason"] for f in rejected}
    kept: list = []
    for r in to_add:
        vid = r["proposed_video_id"]
        if pending[vid] > 0:
            pending[vid] -= 1
            skipped.append({"position": r["position"], "spotify_title": r["spotify_title"],
                            "reason": f"YouTube Music rejected this video: {reasons[vid]}"})
        else:
            kept.append(r)
    to_add = kept

    report(2, steps, "confirming playlist contents")
    jobs.step("Confirming playlist contents…")
    try:
        fetched = yt.playlist_items(yt_id)
        catalog.upsert_yt_playlist(conn, yt_id, final_title, final_desc, len(fetched))
        catalog.upsert_yt_items(conn, yt_id, fetched)
    except YTMusicBlocked as exc:
        exc.stage, exc.yt_playlist_id = "confirm", yt_id  # type: ignore[attr-defined]
        raise
    except Exception as exc:  # noqa: BLE001
        raise ImportStageError(f"Created YT playlist and added tracks but confirming failed: {exc}",
                               "confirm", yt_id) from exc

    # Positions were appended in order, so fetched items align with to_add.
    for row, item in zip(to_add, fetched):
        if item.video_id != row["proposed_video_id"]:
            db.log_op(conn, "import.align_mismatch", {"mapping_id": row["id"], "position": item.position})
            continue
        conn.execute(
            """UPDATE track_mappings SET youtube_video_id = ?, youtube_set_video_id = ?,
               youtube_title = ?, youtube_artists = ?, youtube_duration_ms = ? WHERE id = ?""",
            (item.video_id, item.set_video_id, item.track.title,
             json.dumps(list(item.track.artists)), item.track.duration_ms, row["id"]),
        )
    conn.commit()
    db.log_op(conn, "import.execute", {"yt_playlist_id": yt_id, "added": len(to_add), "skipped": len(skipped)})
    report(steps, steps, "done")
    jobs.step(f"Added {len(to_add)}, skipped {len(skipped)}", len(to_add), len(video_ids))
    return {"yt_playlist_id": yt_id, "added": len(to_add), "skipped": skipped,
            "matched": matched_tracks(conn, spotify_playlist_id, [r["position"] for r in to_add])}
