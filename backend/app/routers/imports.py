"""Import workflow routes."""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import db
from ..adapters.spotify import SpotifyRateLimited
from ..adapters.ytmusic import YTMusicBlocked
from ..services import importer, jobs, overview, repair, resume, review_add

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


def _log_failure(conn, spotify_playlist_id: str, exc: Exception, stage: str) -> None:
    row = conn.execute("SELECT name FROM spotify_playlists WHERE id = ?", (spotify_playlist_id,)).fetchone()
    overview.log_import_failure(conn, spotify_playlist_id, row["name"] if row else spotify_playlist_id,
                                exc, stage)


class PrepareBody(BaseModel):
    spotify_playlist_id: str


class SelectBody(BaseModel):
    mapping_id: str
    video_id: Optional[str] = None


class CandidateUrlBody(BaseModel):
    mapping_id: str
    url: str


class DismissBody(BaseModel):
    mapping_id: str
    dismissed: bool


class ExecuteBody(BaseModel):
    spotify_playlist_id: str
    title: Optional[str] = None
    description: Optional[str] = None


@router.post("/api/import/prepare")
def prepare(body: PrepareBody) -> dict:
    spotify, yt = _get_spotify(), _get_ytmusic()

    def run(report):
        conn = db.connect()
        try:
            return importer.prepare(body.spotify_playlist_id, spotify, yt, conn, report,
                                    on_track=jobs.track_event)
        except Exception as exc:
            _log_failure(conn, body.spotify_playlist_id, exc, "prepare")
            raise
        finally:
            conn.close()

    return {"job_id": jobs.run_job("import.prepare", run)}


@router.get("/api/import/preview/{spotify_playlist_id}")
def preview(spotify_playlist_id: str) -> dict:
    conn = db.connect()
    try:
        return importer.preview(conn, spotify_playlist_id)
    finally:
        conn.close()


@router.post("/api/import/select")
def select(body: SelectBody) -> dict:
    conn = db.connect()
    try:
        return importer.manual_select(conn, body.mapping_id, body.video_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        conn.close()


@router.post("/api/import/candidate-from-url")
def candidate_from_url(body: CandidateUrlBody) -> dict:
    yt = _get_ytmusic()
    conn = db.connect()
    try:
        return importer.candidate_from_url(conn, yt, body.mapping_id, body.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        conn.close()


@router.post("/api/import/dismiss")
def dismiss(body: DismissBody) -> dict:
    conn = db.connect()
    try:
        return importer.set_dismissed(conn, body.mapping_id, body.dismissed)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        conn.close()


@router.post("/api/import/review/approve")
def review_approve(body: SelectBody) -> dict:
    if not body.video_id:
        raise HTTPException(status_code=400, detail="video_id is required")
    yt = _get_ytmusic()
    conn = db.connect()
    try:
        return review_add.approve(conn, body.mapping_id, body.video_id, yt, db.connect)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        conn.close()


@router.get("/api/import/review/add-status/{spotify_playlist_id}")
def review_add_status(spotify_playlist_id: str) -> dict:
    return review_add.status(spotify_playlist_id)


@router.post("/api/import/review/resume/{spotify_playlist_id}")
def review_resume(spotify_playlist_id: str) -> dict:
    return review_add.resume_playlist(spotify_playlist_id, _get_ytmusic(), db.connect)


@router.post("/api/import/execute")
def execute(body: ExecuteBody) -> dict:
    yt = _get_ytmusic()

    def run(report):
        conn = db.connect()
        try:
            return importer.execute(body.spotify_playlist_id, body.title, body.description,
                                    yt, conn, report)
        except Exception as exc:
            _log_failure(conn, body.spotify_playlist_id, exc, "execute")
            raise
        finally:
            conn.close()

    return {"job_id": jobs.run_job("import.execute", run)}


class ImportAllBody(BaseModel):
    include_partial: bool = False
    include_others: bool = False
    # When given, only these playlists are imported/continued (see overview.import_all).
    spotify_playlist_ids: Optional[List[str]] = None


class ResumeExecuteBody(BaseModel):
    spotify_playlist_id: str
    positions: Optional[List[int]] = None


@router.post("/api/import/resume/prepare")
def resume_prepare(body: PrepareBody) -> dict:
    spotify, yt = _get_spotify(), _get_ytmusic()

    def run(report):
        conn = db.connect()
        try:
            return resume.prepare(body.spotify_playlist_id, spotify, yt, conn, report,
                                  on_track=jobs.track_event)
        except Exception as exc:
            _log_failure(conn, body.spotify_playlist_id, exc, "resume.prepare")
            raise
        finally:
            conn.close()

    return {"job_id": jobs.run_job("import.resume.prepare", run)}


@router.get("/api/import/resume/plan/{spotify_playlist_id}")
def resume_plan(spotify_playlist_id: str) -> dict:
    conn = db.connect()
    try:
        plan = resume.last_plan(conn, spotify_playlist_id)
    finally:
        conn.close()
    if plan is None:
        raise HTTPException(status_code=404, detail="No resume plan yet for this playlist")
    return plan


@router.post("/api/import/resume/execute")
def resume_execute(body: ResumeExecuteBody) -> dict:
    yt = _get_ytmusic()

    def run(report):
        conn = db.connect()
        try:
            return resume.execute(body.spotify_playlist_id, body.positions, yt, conn, report,
                                  should_stop=jobs.should_stop)
        except Exception as exc:
            _log_failure(conn, body.spotify_playlist_id, exc, "resume.execute")
            raise
        finally:
            conn.close()

    return {"job_id": jobs.run_job("import.resume.execute", run)}


@router.get("/api/import/overview")
def import_overview() -> dict:
    """Rows plus an optional rate-limit warning. When Spotify is rate-limited
    the rows come from the cached playlists (the YT side is still refreshed)."""
    spotify, yt = _get_spotify(), _get_ytmusic()
    conn = db.connect()
    warnings = []
    try:
        try:
            overview.refresh_spotify_cache(spotify, conn)
        except SpotifyRateLimited as exc:
            warnings.append(exc.to_payload())
        try:
            overview.refresh_yt_cache(yt, conn)
        except YTMusicBlocked as exc:
            warnings.append(exc.to_payload())  # cached YT rows are used instead
        return {"rows": overview.compute_overview(conn),
                "warning": warnings[0] if warnings else None, "warnings": warnings}
    finally:
        conn.close()


@router.get("/api/import/overview/{spotify_playlist_id}")
def import_overview_detail(spotify_playlist_id: str) -> dict:
    conn = db.connect()
    try:
        out = overview.detail(conn, spotify_playlist_id)
    finally:
        conn.close()
    if out is None:
        raise HTTPException(status_code=404, detail="Unknown Spotify playlist (refresh the overview)")
    return out


@router.post("/api/import/all")
def import_all(body: ImportAllBody) -> dict:
    spotify, yt = _get_spotify(), _get_ytmusic()

    def run(report):
        conn = db.connect()
        try:
            return overview.import_all(spotify, yt, conn, report, body.include_partial,
                                      body.include_others, should_stop=jobs.should_stop,
                                      spotify_playlist_ids=body.spotify_playlist_ids,
                                      on_track=jobs.track_event)
        finally:
            conn.close()

    return {"job_id": jobs.run_job("import.all", run)}


class RepairBody(BaseModel):
    apply: bool = False


@router.post("/api/import/repair")
def import_repair(body: Optional[RepairBody] = None) -> dict:
    """Dry run (default) returns ``{link, delete_duplicate, review}`` directly.
    With ``apply: true`` the same plan is executed as an exclusive job and
    ``{"job_id"}`` is returned; the job result adds linked / deleted / errors."""
    yt = _get_ytmusic()
    apply_ = bool(body and body.apply)

    def open_conn():
        return db.connect()

    if not apply_:
        conn = open_conn()
        try:
            return repair.plan(yt, conn)
        finally:
            conn.close()

    def run(report):
        conn = open_conn()
        try:
            return repair.apply(yt, conn, report)
        finally:
            conn.close()

    return {"job_id": jobs.run_job("import.repair", run)}
