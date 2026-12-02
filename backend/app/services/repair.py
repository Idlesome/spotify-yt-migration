"""Repair interrupted imports / restore lost links.

Older imports created the YT playlist and only linked it after the tracks were
added, so a failed add left an empty, unlinked "orphan" and a re-run created a
duplicate. This finds every ``import.create`` in the operation log whose YT
playlist is not in ``playlist_links`` and classifies it:

  link              the Spotify playlist has no linked counterpart; the best
                    orphan (most tracks, ties -> oldest) is linked.
  delete_duplicate  a duplicate (the Spotify playlist is already linked, or
                    another orphan was chosen) that has 0 tracks. Safe to delete.
  review            a non-empty duplicate. Never auto-deleted.

Lost links (e.g. the cache was wiped after a login expiry) are also restored
from ``import.repair.link``, ``import.resume.plan`` and ``verify.run`` log
entries: the YT playlist must exist in the fresh library, the Spotify playlist
(known in the cache) must have no link, and the YT id must not be linked
elsewhere. With several YT ids for one Spotify playlist the most recent log
entry wins and the rest go to ``review``. Nothing that is known only from
these sources is ever deleted.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Callable, Dict, List

from .. import db
from ..adapters.interfaces import YTMusicPort
from ..adapters.ytmusic import YTMusicBlocked
from . import catalog

ReportFn = Callable[[int, int, str], None]


_LINK_SOURCES = ("import.repair.link", "import.resume.plan", "verify.run")


def _candidates(conn: sqlite3.Connection) -> List[dict]:
    """Unlinked YT playlists known from the log, one per YT playlist id.
    ``import.create`` ones come first (oldest first, ``created`` True); the
    rest come from the link-evidence sources, attributed to the Spotify
    playlist of their most recent entry (``created`` False, ``last_log_id``)."""
    linked = {r["yt_playlist_id"] for r in conn.execute("SELECT yt_playlist_id FROM playlist_links")}
    seen: Dict[str, dict] = {}
    latest: Dict[str, dict] = {}
    marks = ",".join("?" * len(_LINK_SOURCES))
    for r in conn.execute(
            f"SELECT id, operation, detail FROM operation_log WHERE operation IN ({marks}) ORDER BY id",
            _LINK_SOURCES):
        d = json.loads(r["detail"])
        yid, sid = d.get("yt_playlist_id"), d.get("spotify_playlist_id")
        if not yid or not sid or yid in linked:
            continue
        latest[yid] = {"log_id": r["id"], "yt_playlist_id": yid, "spotify_playlist_id": sid,
                       "yt_title": None, "created": False, "last_log_id": r["id"],
                       "source": r["operation"]}
    for r in conn.execute("SELECT id, detail FROM operation_log WHERE operation = 'import.create' ORDER BY id"):
        d = json.loads(r["detail"])
        yid, sid = d.get("yt_playlist_id"), d.get("spotify_playlist_id")
        if not yid or not sid or yid in linked or yid in seen:
            continue
        seen[yid] = {"log_id": r["id"], "yt_playlist_id": yid, "spotify_playlist_id": sid,
                     "yt_title": d.get("title"), "created": True,
                     "last_log_id": latest.get(yid, {}).get("last_log_id", r["id"]),
                     "source": "import.create"}
    known = {r["id"] for r in conn.execute("SELECT id FROM spotify_playlists")}
    extra = [c for yid, c in latest.items() if yid not in seen and c["spotify_playlist_id"] in known]
    return list(seen.values()) + extra


def _sp_name(conn: sqlite3.Connection, sid: str, fallback) -> str:
    row = conn.execute("SELECT name FROM spotify_playlists WHERE id = ?", (sid,)).fetchone()
    return row["name"] if row else (fallback or sid)


def plan(yt: YTMusicPort, conn: sqlite3.Connection) -> dict:
    """Classify orphans against the live YT library. Mutates nothing on YT;
    only refreshes the local YT playlist cache."""
    live = {s.id: s for s in yt.my_playlists()}
    catalog.sync_yt_playlists(conn, list(live.values()))
    cands = _candidates(conn)  # after sync: links to vanished playlists are already gone
    by_sp: Dict[str, List[dict]] = {}
    for c in cands:
        if c["yt_playlist_id"] not in live:
            continue  # no longer exists
        if c["created"]:
            c["track_count"] = len(yt.playlist_items(c["yt_playlist_id"]))
        else:  # evidence-only: the library listing's count is enough, spare the fetch
            c["track_count"] = live[c["yt_playlist_id"]].track_count or 0
        c["yt_title"] = live[c["yt_playlist_id"]].name or c["yt_title"]
        by_sp.setdefault(c["spotify_playlist_id"], []).append(c)

    out: Dict[str, List[dict]] = {"link": [], "delete_duplicate": [], "review": []}

    def entry(c: dict, reason: str) -> dict:
        return {"spotify_playlist_id": c["spotify_playlist_id"],
                "spotify_name": _sp_name(conn, c["spotify_playlist_id"], c["yt_title"]),
                "yt_playlist_id": c["yt_playlist_id"], "yt_title": c["yt_title"],
                "yt_track_count": c["track_count"], "reason": reason, "source": c["source"]}

    for sid, group in by_sp.items():
        has_link = conn.execute("SELECT 1 FROM playlist_links WHERE spotify_playlist_id = ?",
                                (sid,)).fetchone() is not None
        chosen = None
        if not has_link:
            if all(c["created"] for c in group):
                chosen = min(group, key=lambda c: (-c["track_count"], c["log_id"]))
                out["link"].append(entry(chosen, "No linked counterpart; best orphan "
                                                 f"({chosen['track_count']} tracks)"))
            else:  # evidence from several log sources: the most recent entry wins
                chosen = max(group, key=lambda c: (c["last_log_id"], c["log_id"]))
                out["link"].append(entry(chosen, "Lost link restored from the log "
                                                 f"({chosen['source']}, most recent of {len(group)} YT playlists)"))
        why = "Spotify playlist is already linked" if has_link else "Another copy was chosen for linking"
        for c in group:
            if c is chosen:
                continue
            if not c["created"]:
                if not has_link:  # already linked -> nothing to review, it is just stale evidence
                    out["review"].append(entry(c, f"{why}; known only from {c['source']} "
                                                  f"({c['track_count']} tracks) - never deleted automatically"))
            elif c["track_count"] == 0:
                out["delete_duplicate"].append(entry(c, f"{why}; this copy is empty"))
            else:
                out["review"].append(entry(c, f"{why}; this copy has {c['track_count']} tracks - "
                                              "not deleted automatically, use the Wipe tool"))
    return out


def apply(yt: YTMusicPort, conn: sqlite3.Connection, report: ReportFn) -> dict:
    """Plan, then perform only the link and delete_duplicate actions."""
    p = plan(yt, conn)
    total = len(p["link"]) + len(p["delete_duplicate"])
    done = 0
    linked, deleted, errors = [], [], []
    for e in p["link"]:
        done += 1
        report(done, total, f"Linking {e['spotify_name']}")
        try:
            conn.execute("UPDATE yt_playlists SET track_count = ? WHERE id = ?",
                         (e["yt_track_count"], e["yt_playlist_id"]))
            catalog.create_link(conn, e["spotify_playlist_id"], e["yt_playlist_id"])
            db.log_op(conn, "import.repair.link", {k: e[k] for k in
                      ("spotify_playlist_id", "yt_playlist_id", "yt_track_count")})
            linked.append(e)
        except Exception as exc:  # noqa: BLE001
            errors.append({**e, "action": "link", "error": str(exc)})
    stopped = None
    remaining: List[dict] = []
    for k, e in enumerate(p["delete_duplicate"]):
        done += 1
        report(done, total, f"Deleting empty duplicate of {e['spotify_name']}")
        try:
            yt.delete_playlist(e["yt_playlist_id"])
            catalog.forget_yt_playlist(conn, e["yt_playlist_id"])
            db.log_op(conn, "import.repair.delete", {k: e[k] for k in
                      ("spotify_playlist_id", "yt_playlist_id", "yt_title")})
            deleted.append(e)
        except YTMusicBlocked as exc:
            stopped = {"reason": "ytmusic_blocked", "message": str(exc),
                       "retry_after_s": exc.retry_after_s,
                       "retry_at": exc.retry_at.isoformat() if exc.retry_at else None}
            remaining = list(p["delete_duplicate"][k:])
            db.log_op(conn, "import.repair.blocked", {"stage": "delete_duplicate", "error": str(exc),
                                                      "remaining": len(remaining)})
            break
        except Exception as exc:  # noqa: BLE001
            errors.append({**e, "action": "delete_duplicate", "error": str(exc)})
    out = {**p, "linked": linked, "deleted": deleted, "errors": errors}
    if stopped is not None:
        out["stopped"] = stopped
        out["remaining"] = remaining
    return out
