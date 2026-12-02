"""Manual correction routes."""
from __future__ import annotations

import json
from typing import List

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import db
from ..services import corrector, jobs

router = APIRouter()

_spotify = None
_ytmusic = None


def _get_spotify():
    global _spotify
    if _spotify is None:
        from ..adapters.spotify import SpotifyAdapter
        _spotify = SpotifyAdapter()
    return _spotify


def _get_ytmusic():
    from ..adapters.ytmusic import get_adapter
    return get_adapter()


class SearchBody(BaseModel):
    run_id: str
    idx: int


class CandidateUrlBody(BaseModel):
    run_id: str
    idx: int
    url: str


class ApplyItem(BaseModel):
    idx: int
    video_id: str


class ApplyBody(BaseModel):
    run_id: str
    items: List[ApplyItem]


@router.get("/api/correct/history")
def correction_history(yt_playlist_id: str) -> list:
    conn = db.connect()
    try:
        rows = conn.execute("SELECT * FROM corrections WHERE yt_playlist_id = ?"
                            " ORDER BY created_at DESC", (yt_playlist_id,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@router.get("/api/correct/{run_id}/issues")
def issues(run_id: str) -> list:
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT * FROM verification_results WHERE run_id = ?"
            " AND classification IN ('mismatch', 'missing', 'unverified') ORDER BY idx",
            (run_id,)).fetchall()
        run = conn.execute("SELECT * FROM verification_runs WHERE id = ?", (run_id,)).fetchone()
        out = []
        for r in rows:
            cands = []
            if run is not None and r["spotify_position"] is not None:
                m = conn.execute("SELECT candidates FROM track_mappings WHERE spotify_playlist_id = ?"
                                 " AND position = ?", (run["spotify_playlist_id"],
                                                       r["spotify_position"])).fetchone()
                if m and m["candidates"]:
                    cands = json.loads(m["candidates"])
            prior = conn.execute("SELECT * FROM corrections WHERE run_id = ? AND result_idx = ?"
                                 " ORDER BY created_at", (run_id, r["idx"])).fetchall()
            out.append({"idx": r["idx"], "spotify_position": r["spotify_position"],
                        "yt_position": r["yt_position"], "classification": r["classification"],
                        "reason": r["reason"], "data": json.loads(r["data"]),
                        "candidates": cands, "corrections": [dict(c) for c in prior]})
        return out
    finally:
        conn.close()


@router.post("/api/correct/search")
def search(body: SearchBody) -> dict:
    yt = _get_ytmusic()
    conn = db.connect()
    try:
        return {"candidates": corrector.search_replacements(body.run_id, body.idx, yt, conn)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        conn.close()


@router.post("/api/correct/candidate-from-url")
def candidate_from_url(body: CandidateUrlBody) -> dict:
    yt = _get_ytmusic()
    conn = db.connect()
    try:
        return {"candidate": corrector.candidate_from_url(body.run_id, body.idx, body.url, yt, conn)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        conn.close()


@router.post("/api/correct/apply")
def apply(body: ApplyBody) -> dict:
    yt = _get_ytmusic()
    items = [i.model_dump() for i in body.items]

    def run(report):
        conn = db.connect()
        try:
            return corrector.apply(body.run_id, items, yt, conn, report)
        finally:
            conn.close()

    return {"job_id": jobs.run_job("correct.apply", run)}
