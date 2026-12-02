"""Manually pasted YouTube / YouTube Music links as match candidates.

parse_video_id(): URL -> video id. build_candidate(): look the video up on
YT Music, classify it against a Spotify track with the normal engine (a
pasted link is never trusted on its own) and return a candidate dict.
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Optional
from urllib.parse import parse_qs, urlparse

from .. import db
from ..adapters.interfaces import YTMusicPort
from ..matching.engine import classify_pair as _classify_pair
from ..matching.models import TrackMeta

_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be",
          "www.youtu.be"}
_PATH_PREFIXES = ("shorts", "embed", "live", "v")
BAD_URL = ("That doesn't look like a YouTube or YouTube Music video link "
           "(expected e.g. https://music.youtube.com/watch?v=...)")
NOT_FOUND = "Couldn't find that video on YouTube Music"


def parse_video_id(text: str) -> str:
    s = (text or "").strip()
    if not s:
        raise ValueError(BAD_URL)
    if _ID.match(s):
        return s
    if "://" not in s:
        s = "https://" + s
    try:
        u = urlparse(s)
        host = (u.hostname or "").lower()
    except ValueError:
        raise ValueError(BAD_URL)
    if host not in _HOSTS:
        raise ValueError(BAD_URL)
    parts = [p for p in u.path.split("/") if p]
    vid: Optional[str] = None
    if host.endswith("youtu.be"):
        vid = parts[0] if parts else None
    elif parts and parts[0] == "watch":
        vid = (parse_qs(u.query).get("v") or [None])[0]
    elif len(parts) >= 2 and parts[0] in _PATH_PREFIXES:
        vid = parts[1]
    if not vid or not _ID.match(vid):
        raise ValueError(BAD_URL)
    return vid


def build_candidate(yt: YTMusicPort, conn: sqlite3.Connection, source: TrackMeta, video_id: str,
                    classify_pair=_classify_pair) -> dict:
    """Look up ``video_id`` and classify it against ``source``. ValueError when
    the video cannot be found."""
    found = yt.lookup_video(video_id)
    if found is None:
        raise ValueError(NOT_FOUND)
    meta, video_type = found
    tol = db.get_setting(conn, "duration_tolerance_ms")
    res = classify_pair(source, meta, duration_tolerance_ms=tol)
    return {
        "video_id": video_id, "title": meta.title, "artists": list(meta.artists),
        "album": meta.album, "duration_ms": meta.duration_ms,
        "classification": res.classification.value,
        "reason": f"Pasted link: {res.reason}",
        "kind": "pasted", "video_type": video_type,
    }


def merge_candidate(existing_json: Optional[str], cand: dict) -> list:
    """Candidates list with ``cand`` replacing an entry of the same video id in
    place, else inserted at the front."""
    try:
        cands = json.loads(existing_json) if existing_json else []
    except ValueError:
        cands = []
    for i, c in enumerate(cands):
        if c.get("video_id") == cand["video_id"]:
            cands[i] = cand
            return cands
    return [cand] + cands
