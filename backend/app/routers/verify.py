"""Read-only verification routes."""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import db
from ..services import jobs, verifier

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


class VerifyBody(BaseModel):
    spotify_playlist_id: str
    yt_playlist_id: str


def _run_dict(r) -> dict:
    return {"id": r["id"], "spotify_playlist_id": r["spotify_playlist_id"],
            "yt_playlist_id": r["yt_playlist_id"], "started_at": r["started_at"],
            "finished_at": r["finished_at"],
            "summary": json.loads(r["summary"]) if r["summary"] else None}


@router.post("/api/verify")
def verify(body: VerifyBody) -> dict:
    spotify, yt = _get_spotify(), _get_ytmusic()

    def run(report):
        conn = db.connect()
        try:
            return verifier.verify(body.spotify_playlist_id, body.yt_playlist_id,
                                   spotify, yt, conn, report)
        finally:
            conn.close()

    return {"job_id": jobs.run_job("verify", run)}


@router.get("/api/verify/runs")
def list_runs(spotify_playlist_id: str) -> list:
    conn = db.connect()
    try:
        rows = conn.execute("SELECT * FROM verification_runs WHERE spotify_playlist_id = ?"
                            " ORDER BY started_at DESC", (spotify_playlist_id,)).fetchall()
        return [_run_dict(r) for r in rows]
    finally:
        conn.close()


@router.get("/api/verify/runs/{run_id}")
def get_run(run_id: str) -> dict:
    conn = db.connect()
    try:
        run = conn.execute("SELECT * FROM verification_runs WHERE id = ?", (run_id,)).fetchone()
        if run is None:
            raise HTTPException(status_code=404, detail="no such run")
        rows = conn.execute("SELECT * FROM verification_results WHERE run_id = ? ORDER BY idx",
                            (run_id,)).fetchall()
        results = [{"idx": r["idx"], "spotify_position": r["spotify_position"],
                    "yt_position": r["yt_position"], "classification": r["classification"],
                    "reason": r["reason"], "data": json.loads(r["data"])} for r in rows]
        rd = _run_dict(run)
        return {"run": rd, "results": results, "summary": rd["summary"] or {}}
    finally:
        conn.close()
