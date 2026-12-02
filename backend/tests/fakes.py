"""In-memory fakes for SpotifyPort / YTMusicPort used by service tests.

Every call is recorded in ``.calls`` as (name, kwargs); ``.mutations`` is the
subset that would change remote state. ``fail_on={'remove_item': 1}`` makes
the first N calls to that method raise (before any state change); later
calls succeed. FakeYT keeps real list semantics for add/move/remove.
"""
from __future__ import annotations

import sqlite3
from typing import Dict, List, Optional, Tuple

from app import db
from app.adapters.interfaces import AlbumRef, PlaylistSummary, SpotifyItem, YTItem
from app.matching.models import TrackMeta

MUTATING = {"handle_callback", "disconnect", "setup_with_headers", "setup_from_firefox",
            "create_playlist", "add_items", "remove_item", "move_item",
            "delete_playlist", "clear_playlist"}


def make_conn() -> sqlite3.Connection:
    """Isolated in-memory database with the real schema."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    return conn


def sp_track(tid: str, title: str, artists=("Artist",), duration_ms: Optional[int] = 200000,
             album: Optional[str] = "Album", isrc: Optional[str] = None) -> TrackMeta:
    return TrackMeta(title=title, artists=tuple(artists), album=album, duration_ms=duration_ms,
                     isrc=isrc, source_id=tid)


def yt_track(vid: str, title: str, artists=("Artist",), duration_ms: Optional[int] = 200000,
             album: Optional[str] = "Album") -> TrackMeta:
    return TrackMeta(title=title, artists=tuple(artists), album=album, duration_ms=duration_ms,
                     isrc=None, source_id=vid)


class _Recorder:
    def __init__(self) -> None:
        self.calls: List[Tuple[str, dict]] = []

    def record(self, name: str, **kw) -> None:
        self.calls.append((name, kw))

    @property
    def mutations(self) -> List[Tuple[str, dict]]:
        return [c for c in self.calls if c[0] in MUTATING]

    def calls_to(self, name: str) -> List[dict]:
        return [kw for n, kw in self.calls if n == name]


class FakeSpotify(_Recorder):
    def __init__(self) -> None:
        super().__init__()
        self._pl: Dict[str, PlaylistSummary] = {}
        self._items: Dict[str, List[SpotifyItem]] = {}
        self.user_id: Optional[str] = "u"
        # playlist ids whose playlist() fetch raises SpotifyRateLimited
        self.fail_on: set = set()
        self.rate_limit_retry_after_s: float = 2820.0

    def add_playlist(self, pid: str, name: str, tracks: List[TrackMeta], description: str = "",
                     owner_id: Optional[str] = "u", owner: str = "me") -> None:
        self._pl[pid] = PlaylistSummary(id=pid, name=name, description=description,
                                        track_count=len(tracks), owner=owner, owner_id=owner_id)
        self._items[pid] = [SpotifyItem(position=i, track=t) for i, t in enumerate(tracks)]

    def is_authenticated(self) -> bool:
        return True

    def auth_url(self) -> str:
        return "https://example.invalid/authorize"

    def handle_callback(self, code: str, state: str) -> None:
        self.record("handle_callback")

    def disconnect(self) -> None:
        self.record("disconnect")

    def current_user(self) -> dict:
        return {"id": self.user_id, "display_name": "User"}

    def my_playlists(self) -> List[PlaylistSummary]:
        return list(self._pl.values())

    def playlist(self, playlist_id: str) -> PlaylistSummary:
        if playlist_id in self.fail_on:
            from app.adapters.spotify import SpotifyRateLimited
            raise SpotifyRateLimited(retry_after_s=self.rate_limit_retry_after_s)
        return self._pl[playlist_id]

    def playlist_items(self, playlist_id: str) -> List[SpotifyItem]:
        return list(self._items[playlist_id])


class FakeYT(_Recorder):
    def __init__(self, fail_on: Optional[Dict[str, int]] = None) -> None:
        super().__init__()
        self._pl: Dict[str, dict] = {}
        self.search_results: Dict[str, List[TrackMeta]] = {}
        self.video_results: Dict[str, List[TrackMeta]] = {}
        self.public_results: Dict[str, List[TrackMeta]] = {}
        self.album_results: Dict[str, List[AlbumRef]] = {}
        self.albums: Dict[str, List[TrackMeta]] = {}  # browse_id -> tracks
        self.known: Dict[str, TrackMeta] = {}  # video_id -> metadata for add_items
        self.lookups: Dict[str, TrackMeta] = {}  # video_id -> metadata for pasted links
        self.lookup_types: Dict[str, str] = {}  # video_id -> "song"|"video" (default "video")
        self._fail_on = dict(fail_on or {})
        self.reject_videos: Dict[str, str] = {}  # video_id -> reason; add_items reports these as failed
        self._counts: Dict[str, int] = {}
        self._svid = 0
        self._pid = 0

    # test setup
    def _new_svid(self) -> str:
        self._svid += 1
        return f"sv{self._svid}"

    def seed(self, pid: str, title: str, entries: List[TrackMeta]) -> List[str]:
        """Seed playlist with tracks (video id = track.source_id). Returns set_video_ids."""
        items = []
        for t in entries:
            self.known[t.source_id] = t
            items.append({"video_id": t.source_id, "set_video_id": self._new_svid(), "track": t})
        self._pl[pid] = {"title": title, "description": "", "items": items}
        return [i["set_video_id"] for i in items]

    def order(self, pid: str) -> List[str]:
        return [i["video_id"] for i in self._pl[pid]["items"]]

    def svids(self, pid: str) -> List[str]:
        return [i["set_video_id"] for i in self._pl[pid]["items"]]

    def _maybe_fail(self, name: str) -> None:
        self._counts[name] = self._counts.get(name, 0) + 1
        if self._counts[name] <= self._fail_on.get(name, 0):
            raise RuntimeError(f"simulated failure in {name}")

    # port
    def is_authenticated(self) -> bool:
        return True

    def setup_with_headers(self, headers_raw: str) -> None:
        self.record("setup_with_headers")

    def auth_source(self) -> Optional[str]:
        return None

    def setup_from_firefox(self) -> None:
        self.record("setup_from_firefox")

    def disconnect(self) -> None:
        self.record("disconnect")

    def my_playlists(self) -> List[PlaylistSummary]:
        self.record("my_playlists")
        return [PlaylistSummary(id=k, name=v["title"], description=v["description"],
                                track_count=len(v["items"])) for k, v in self._pl.items()]

    def playlist_items(self, playlist_id: str) -> List[YTItem]:
        self.record("playlist_items", playlist_id=playlist_id)
        return [YTItem(position=i, video_id=e["video_id"], set_video_id=e["set_video_id"], track=e["track"])
                for i, e in enumerate(self._pl[playlist_id]["items"])]

    def search_songs(self, query: str, limit: int = 8) -> List[TrackMeta]:
        self.record("search_songs", query=query, limit=limit)
        res = list(self.search_results.get(query, []))[:limit]
        for t in res:
            self.known[t.source_id] = t
        return res

    def search_songs_public(self, query: str, limit: int = 8) -> List[TrackMeta]:
        self.record("search_songs_public", query=query, limit=limit)
        res = list(self.public_results.get(query, []))[:limit]
        for t in res:
            self.known[t.source_id] = t
        return res

    def search_albums(self, query: str, limit: int = 5) -> List[AlbumRef]:
        self.record("search_albums", query=query, limit=limit)
        return list(self.album_results.get(query, []))[:limit]

    def album_tracks(self, browse_id: str) -> List[TrackMeta]:
        self.record("album_tracks", browse_id=browse_id)
        res = list(self.albums.get(browse_id, []))
        for t in res:
            self.known[t.source_id] = t
        return res

    def search_videos(self, query: str, limit: int = 8) -> List[TrackMeta]:
        self.record("search_videos", query=query, limit=limit)
        res = list(self.video_results.get(query, []))[:limit]
        for t in res:
            self.known[t.source_id] = t
        return res

    def lookup_video(self, video_id: str):
        self.record("lookup_video", video_id=video_id)
        t = self.lookups.get(video_id)
        return None if t is None else (t, self.lookup_types.get(video_id, "video"))

    def track_by_video_id(self, video_id: str) -> Optional[TrackMeta]:
        found = self.lookup_video(video_id)
        return found[0] if found else None

    def create_playlist(self, title: str, description: str = "") -> str:
        self.record("create_playlist", title=title, description=description)
        self._maybe_fail("create_playlist")
        self._pid += 1
        pid = f"PL{self._pid}"
        self._pl[pid] = {"title": title, "description": description, "items": []}
        return pid

    def add_items(self, playlist_id: str, video_ids: List[str]) -> List[dict]:
        self.record("add_items", playlist_id=playlist_id, video_ids=list(video_ids))
        self._maybe_fail("add_items")
        failed: List[dict] = []
        for v in video_ids:
            if v in self.reject_videos:
                failed.append({"video_id": v, "reason": self.reject_videos[v]})
                continue
            t = self.known.get(v) or TrackMeta(title=v, artists=(), source_id=v)
            self._pl[playlist_id]["items"].append(
                {"video_id": v, "set_video_id": self._new_svid(), "track": t})
        return failed

    def remove_item(self, playlist_id: str, video_id: str, set_video_id: str) -> None:
        self.record("remove_item", playlist_id=playlist_id, video_id=video_id, set_video_id=set_video_id)
        self._maybe_fail("remove_item")
        items = self._pl[playlist_id]["items"]
        for i, e in enumerate(items):
            if e["video_id"] == video_id and e["set_video_id"] == set_video_id:
                del items[i]
                return
        raise ValueError("no such entry")

    def move_item(self, playlist_id: str, set_video_id: str, successor_set_video_id: Optional[str]) -> None:
        self.record("move_item", playlist_id=playlist_id, set_video_id=set_video_id,
                    successor_set_video_id=successor_set_video_id)
        self._maybe_fail("move_item")
        items = self._pl[playlist_id]["items"]
        i = next(k for k, e in enumerate(items) if e["set_video_id"] == set_video_id)
        entry = items.pop(i)
        if successor_set_video_id is None:
            items.append(entry)
            return
        j = next((k for k, e in enumerate(items) if e["set_video_id"] == successor_set_video_id), None)
        if j is None:
            items.insert(i, entry)
            raise ValueError("no such successor")
        items.insert(j, entry)

    def delete_playlist(self, playlist_id: str) -> None:
        self.record("delete_playlist", playlist_id=playlist_id)
        self._maybe_fail("delete_playlist")
        del self._pl[playlist_id]

    def clear_playlist(self, playlist_id: str) -> int:
        self.record("clear_playlist", playlist_id=playlist_id)
        self._maybe_fail("clear_playlist")
        n = len(self._pl[playlist_id]["items"])
        self._pl[playlist_id]["items"] = []
        return n


def expect(conn: sqlite3.Connection, pid: str, position: int, title: str, video_id: str) -> None:
    """Record that an import proposed ``video_id`` for a Spotify position, so the
    verifier pairs that YT entry by video id even if the engine rejects it."""
    conn.execute(
        "INSERT INTO track_mappings (id, spotify_playlist_id, position, spotify_track_id, spotify_title,"
        " spotify_artists, status, proposed_video_id) VALUES (?,?,?,?,?,?,?,?)",
        (db.new_id(), pid, position, f"s{position}", title, "[]", "unverified", video_id))
    conn.commit()
