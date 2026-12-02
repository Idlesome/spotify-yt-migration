"""FastAPI application wiring. Adapters are constructed lazily by routers."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from . import config
from .adapters.spotify import SpotifyRateLimited
from .adapters.ytmusic import YTMusicAuthError, YTMusicBlocked
from .services.jobs import JobRunning
from .routers import auth, correct, imports, misc, playlists, verify


class RedactFilter(logging.Filter):
    """Defensive: drop any log line that mentions credentials-bearing headers."""

    def filter(self, record: logging.LogRecord) -> bool:
        text = record.getMessage().lower()
        if "authorization" in text or "cookie" in text:
            record.msg, record.args = "[redacted]", ()
        return True


logging.getLogger().addFilter(RedactFilter())


class JobPollFilter(logging.Filter):
    """Drop successful (2xx) ``GET /api/jobs/...`` access-log lines (the UI
    polls them constantly). Errors and every other route still log."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 5:
            method, path, status = args[1], str(args[2]), args[4]
            try:
                ok = 200 <= int(status) < 300
            except (TypeError, ValueError):
                ok = False
            if ok and method == "GET" and path.split("?")[0].startswith("/api/jobs"):
                return False
        return True


logging.getLogger("uvicorn.access").addFilter(JobPollFilter())

def _resume_review_add() -> None:
    """Resume the persisted Review add queue (never raises)."""
    from . import db
    from .services import review_add
    try:
        conn = db.connect()
        try:
            res = review_add.resume_all(conn, imports._get_ytmusic(), db.connect)
        finally:
            conn.close()
        if res["started"] or res["left_pending"]:
            logging.getLogger("app.review_add").info("startup resume: %s", res)
    except Exception:  # noqa: BLE001
        logging.getLogger("app.review_add").exception("startup resume failed")


@asynccontextmanager
async def _lifespan(app: FastAPI):
    _resume_review_add()
    yield


app = FastAPI(title="Spotify to YouTube Music migration", lifespan=_lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(SpotifyRateLimited)
async def _spotify_rate_limited(request: Request, exc: SpotifyRateLimited) -> JSONResponse:
    logging.getLogger("app.rate_limit").warning(
        "Spotify rate limited on %s %s; retry at %s", request.method, request.url.path,
        exc.retry_at.isoformat() if exc.retry_at else "unknown")
    headers = {}
    if exc.retry_after_s is not None:
        headers["Retry-After"] = str(max(1, int(round(exc.retry_after_s))))
    return JSONResponse(status_code=429, content=exc.to_payload(), headers=headers)


@app.exception_handler(YTMusicBlocked)
async def _ytmusic_blocked(request: Request, exc: YTMusicBlocked) -> JSONResponse:
    logging.getLogger("app.rate_limit").warning(
        "YouTube Music blocked %s %s; retry at %s", request.method, request.url.path,
        exc.retry_at.isoformat() if exc.retry_at else "unknown")
    headers = {}
    if exc.retry_after_s is not None:
        headers["Retry-After"] = str(max(1, int(round(exc.retry_after_s))))
    return JSONResponse(status_code=503, content=exc.to_payload(), headers=headers)


@app.exception_handler(YTMusicAuthError)
async def _ytmusic_auth(request: Request, exc: YTMusicAuthError) -> JSONResponse:
    logging.getLogger("app.rate_limit").warning(
        "YouTube Music login rejected on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=401, content={"detail": str(exc), "code": "ytmusic_auth"})


@app.exception_handler(JobRunning)
async def _job_running(request: Request, exc: JobRunning) -> JSONResponse:
    return JSONResponse(status_code=409, content=exc.to_payload())


for _r in (auth, playlists, imports, verify, correct, misc):
    app.include_router(_r.router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=config.HOST, port=config.PORT)
