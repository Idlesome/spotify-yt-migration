"""In-process ephemeral job registry.

Jobs run on daemon threads so HTTP handlers can return a job id
immediately and the frontend polls `GET /api/jobs/{id}`. Jobs live only in
memory: a backend restart loses in-flight job state, which is acceptable
for a local single-user tool (the underlying db state they operate on is
always persisted independently).
"""
from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

from .. import db
from ..adapters.spotify import SpotifyRateLimited
from ..adapters.ytmusic import YTMusicBlocked

log = logging.getLogger(__name__)

ReportFn = Callable[[int, int, str], None]


@dataclass
class Job:
    id: str
    kind: str
    status: str = "running"  # running | done | failed
    progress: Dict[str, Any] = field(default_factory=lambda: {"done": 0, "total": 0, "message": ""})
    result: Any = None
    error: Optional[str] = None
    error_code: Optional[str] = None
    retry_at: Optional[str] = None
    cancelled: bool = False
    exclusive: bool = False

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "progress": self.progress,
            "result": self.result,
            "error": self.error,
            "error_code": self.error_code,
            "retry_at": self.retry_at,
        }


# Kinds that mutate YouTube Music; only one may run at a time.
EXCLUSIVE_KINDS = frozenset({
    "import.all", "import.execute", "import.resume.execute", "ytmusic_wipe",
    "correct.apply", "import.repair", "import.review.add",
})


class JobRunning(Exception):
    """Raised by run_job when another exclusive job is already running."""

    def __init__(self, kind: str, job_id: str, message: str) -> None:
        self.kind, self.job_id, self.message = kind, job_id, message
        detail = f"Another operation is already running: {kind}"
        if message:
            detail += f" ({message})"
        super().__init__(detail)

    def to_payload(self) -> dict:
        return {"detail": str(self), "code": "job_running", "job_id": self.job_id, "kind": self.kind}


_lock = threading.Lock()
_local = threading.local()
_jobs: Dict[str, Job] = {}


def active_jobs() -> list:
    """Running jobs, newest first."""
    with _lock:
        running = [j for j in _jobs.values() if j.status == "running"]
        return [j.to_dict() for j in reversed(running)]  # dict preserves insertion order


def get_job(job_id: str) -> Optional[Job]:
    with _lock:
        return _jobs.get(job_id)


def cancel(job_id: str) -> bool:
    """Request cooperative cancellation. Returns False for an unknown job."""
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return False
        job.cancelled = True
        return True


def is_cancelled(job_id: str) -> bool:
    with _lock:
        job = _jobs.get(job_id)
        return bool(job and job.cancelled)


def should_stop() -> bool:
    """True when the job running on the *current thread* has been cancelled.
    Job functions pass this down as their ``should_stop`` callback."""
    job_id = getattr(_local, "job_id", None)
    return job_id is not None and is_cancelled(job_id)


def _set_progress(job_id: str, done: int, total: int, message: str) -> None:
    # Progress dicts are replaced, never mutated, so a poller serialising an
    # older snapshot is never affected by the job thread.
    with _lock:
        job = _jobs.get(job_id)
        if job is not None:
            job.progress = {**job.progress, "done": done, "total": total, "message": message}


def step(message: str, done: Optional[int] = None, total: Optional[int] = None) -> None:
    """Fine-grained "what is happening right now" line for the job on the
    current thread (``progress.step``). Never touches progress.message/done/
    total. No-op outside a job."""
    job_id = getattr(_local, "job_id", None)
    if job_id is None:
        return
    with _lock:
        job = _jobs.get(job_id)
        if job is not None:
            job.progress = {**job.progress,
                            "step": {"message": message, "done": done, "total": total,
                                     "at": datetime.now(timezone.utc).isoformat()}}


RECENT_TRACKS = 50


def track_event(event: dict) -> None:
    """Live per-track feed for the job on the current thread.

    ``phase == "checking"`` sets ``progress.current`` (the track being looked
    up right now). ``phase == "result"`` clears it, prepends the event to
    ``progress.recent`` (newest first, capped) and bumps ``progress.counts``
    by its ``outcome`` (matched | needs_review | not_found)."""
    job_id = getattr(_local, "job_id", None)
    if job_id is None:
        return
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        p = dict(job.progress)
        if event.get("phase") == "checking":
            p["current"] = event
        else:
            p["current"] = None
            p["recent"] = [event] + list(p.get("recent") or [])[: RECENT_TRACKS - 1]
            counts = dict(p.get("counts") or {})
            outcome = event.get("outcome", "other")
            counts[outcome] = counts.get(outcome, 0) + 1
            p["counts"] = counts
        job.progress = p


def _log_failure(kind: str, job_id: str, error: str) -> None:
    try:
        conn = db.connect()
        try:
            db.log_op(conn, "job.failed", {"kind": kind, "job_id": job_id, "error": error})
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - logging must never mask the job outcome
        log.exception("could not persist job.failed for %s", job_id[:8])


def run_job(kind: str, fn: Callable[[ReportFn], Any], exclusive: Optional[bool] = None) -> str:
    """Create a job, run ``fn(report)`` on a daemon thread, and return the
    job id immediately. ``report(done, total, message)`` updates progress;
    ``fn``'s return value becomes the job result on success, and any
    exception it raises is captured as the job's error.

    ``exclusive`` (default: ``kind in EXCLUSIVE_KINDS``) jobs mutate YouTube
    Music: starting one while another exclusive job is running raises
    ``JobRunning`` (HTTP 409 at the route level).
    """
    if exclusive is None:
        exclusive = kind in EXCLUSIVE_KINDS
    job_id = uuid.uuid4().hex
    job = Job(id=job_id, kind=kind, exclusive=exclusive)
    with _lock:
        if exclusive:
            for other in _jobs.values():
                if other.exclusive and other.status == "running":
                    raise JobRunning(other.kind, other.id, other.progress.get("message", ""))
        _jobs[job_id] = job

    def report(done: int, total: int, message: str = "") -> None:
        _set_progress(job_id, done, total, message)

    def runner() -> None:
        _local.job_id = job_id
        try:
            result = fn(report)
            with _lock:
                job.status = "done"
                job.result = result
        except SpotifyRateLimited as exc:
            # Expected, user-actionable condition: one concise line, no traceback.
            log.warning("job %s (%s) stopped: Spotify rate limited until %s", job_id[:8], kind,
                        exc.retry_at.isoformat() if exc.retry_at else "unknown")
            _log_failure(kind, job_id, str(exc))
            with _lock:
                job.status = "failed"
                job.error = str(exc)
                job.error_code = "spotify_rate_limited"
                job.retry_at = exc.retry_at.isoformat() if exc.retry_at else None
        except YTMusicBlocked as exc:
            log.warning("job %s (%s) stopped: YouTube Music blocked requests until %s", job_id[:8], kind,
                        exc.retry_at.isoformat() if exc.retry_at else "unknown")
            _log_failure(kind, job_id, str(exc))
            with _lock:
                job.status = "failed"
                job.error = str(exc)
                job.error_code = "ytmusic_blocked"
                job.retry_at = exc.retry_at.isoformat() if exc.retry_at else None
        except Exception as exc:  # noqa: BLE001 - surface any failure to the poller
            _log_failure(kind, job_id, str(exc))
            with _lock:
                job.status = "failed"
                job.error = str(exc)

    thread = threading.Thread(target=runner, daemon=True, name=f"job-{kind}-{job_id[:8]}")
    thread.start()
    return job_id
