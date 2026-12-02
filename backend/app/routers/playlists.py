"""Playlist listing and link management routes."""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from .. import db
from ..adapters.interfaces import PlaylistSummary
from ..adapters import ytmusic as ytmusic_adapter
from ..adapters.spotify import SpotifyRateLimited
from ..services import catalog, jobs, wiper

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


def _summary(s, user_id=None, with_owned: bool = False) -> dict:
    out = {"id": s.id, "name": s.name, "description": s.description,
           "track_count": s.track_count, "owner": s.owner}
    if with_owned:
        out["owner_id"] = s.owner_id
        out["owned"] = catalog.is_owned(s.owner_id, user_id)
    return out


class LinkBody(BaseModel):
    spotify_playlist_id: str
    yt_playlist_id: str


class WipeBody(BaseModel):
    yt_playlist_ids: List[str]
    mode: str
    confirm: str


@router.get("/api/spotify/playlists")
def spotify_playlists(response: Response) -> list:
    """Live list, refreshing the cache. When Spotify is rate-limited, falls back
    to the cached rows (if any) and flags it with an X-Spotify-Rate-Limited-Until
    header (ISO UTC); with an empty cache the 429 propagates."""
    spotify = _get_spotify()
    conn = db.connect()
    try:
        try:
            summaries = spotify.my_playlists()
            user_id = catalog.store_spotify_user_id(conn, spotify)
        except SpotifyRateLimited as exc:
            rows = conn.execute(
                "SELECT * FROM spotify_playlists ORDER BY name COLLATE NOCASE, id").fetchall()
            if not rows or exc.retry_at is None:
                raise
            response.headers["X-Spotify-Rate-Limited-Until"] = exc.retry_at.isoformat()
            summaries = [PlaylistSummary(
                id=r["id"], name=r["name"], description=r["description"],
                track_count=r["track_count"] or 0, owner=r["owner"],
                snapshot_id=r["snapshot_id"], owner_id=r["owner_id"]) for r in rows]
            user_id = catalog.cached_spotify_user_id(conn)
            return [_summary(s, user_id, with_owned=True) for s in summaries]
        for s in summaries:
            catalog.upsert_spotify_playlist(conn, s)
    finally:
        conn.close()
    return [_summary(s, user_id, with_owned=True) for s in summaries]


@router.get("/api/ytmusic/playlists")
def ytmusic_playlists() -> list:
    summaries = _get_ytmusic().my_playlists()
    conn = db.connect()
    try:
        catalog.sync_yt_playlists(conn, summaries)
    finally:
        conn.close()
    return [_summary(s) for s in summaries]


@router.post("/api/ytmusic/clear-block")
def clear_ytmusic_block() -> dict:
    """Forget the stored block so the user can retry early (e.g. after
    completing the check on music.youtube.com). Makes no YT request."""
    ytmusic_adapter.clear_block()
    return {"ok": True}


@router.get("/api/links")
def links() -> list:
    conn = db.connect()
    try:
        return catalog.list_links(conn)
    finally:
        conn.close()


@router.post("/api/links")
def create_link(body: LinkBody) -> dict:
    conn = db.connect()
    try:
        catalog.create_link(conn, body.spotify_playlist_id, body.yt_playlist_id)
    finally:
        conn.close()
    return {"ok": True}


@router.delete("/api/links/{spotify_playlist_id}")
def delete_link(spotify_playlist_id: str) -> dict:
    conn = db.connect()
    try:
        catalog.delete_link(conn, spotify_playlist_id)
    finally:
        conn.close()
    return {"ok": True}


@router.post("/api/ytmusic/wipe")
def wipe_ytmusic(body: WipeBody) -> dict:
    if not body.yt_playlist_ids:
        raise HTTPException(status_code=400, detail="No playlists selected")
    if body.mode not in wiper.MODES:
        raise HTTPException(status_code=400, detail="mode must be 'delete' or 'clear'")
    if body.confirm != "WIPE":
        raise HTTPException(status_code=400, detail="Type WIPE to confirm")
    yt = _get_ytmusic()

    def run(report):
        conn = db.connect()
        try:
            return wiper.wipe(yt, conn, body.yt_playlist_ids, body.mode, report)
        finally:
            conn.close()

    return {"job_id": jobs.run_job("ytmusic_wipe", run)}
