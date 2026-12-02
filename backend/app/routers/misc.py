"""Job polling, history and settings routes."""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import db
from ..services import jobs

router = APIRouter()


class SettingsBody(BaseModel):
    duration_tolerance_ms: int
    search_limit: int


def _settings(conn) -> dict:
    return {"duration_tolerance_ms": db.get_setting(conn, "duration_tolerance_ms"),
            "search_limit": db.get_setting(conn, "search_limit")}


@router.get("/api/jobs")
def list_jobs(active: int = 0) -> list:
    """Running jobs, newest first (``?active=1``). Without it, same listing:
    finished jobs are looked up individually by id."""
    return jobs.active_jobs()


@router.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    job = jobs.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="no such job")
    return job.to_dict()


@router.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict:
    if not jobs.cancel(job_id):
        raise HTTPException(status_code=404, detail="no such job")
    return {"ok": True}


@router.get("/api/history")
def history() -> dict:
    """Recent operations plus all corrections (newest first). Corrections in a
    non-terminal state (pending/added/moved/old_removed) are interrupted runs
    that can be resumed by re-applying."""
    conn = db.connect()
    try:
        ops = conn.execute("SELECT * FROM operation_log ORDER BY id DESC LIMIT 200").fetchall()
        cors = conn.execute("SELECT * FROM corrections ORDER BY created_at DESC LIMIT 200").fetchall()
        return {
            "operations": [{"id": o["id"], "ts": o["ts"], "operation": o["operation"],
                            "detail": json.loads(o["detail"])} for o in ops],
            "corrections": [dict(c) for c in cors],
        }
    finally:
        conn.close()


@router.get("/api/settings")
def get_settings() -> dict:
    conn = db.connect()
    try:
        return _settings(conn)
    finally:
        conn.close()


@router.put("/api/settings")
def put_settings(body: SettingsBody) -> dict:
    if body.duration_tolerance_ms < 0 or body.search_limit < 1:
        raise HTTPException(status_code=400, detail="invalid settings")
    conn = db.connect()
    try:
        db.set_setting(conn, "duration_tolerance_ms", body.duration_tolerance_ms)
        db.set_setting(conn, "search_limit", body.search_limit)
        return _settings(conn)
    finally:
        conn.close()
