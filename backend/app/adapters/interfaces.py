"""Service adapter ports.

Services depend only on these Protocols; concrete adapters (spotify.py,
ytmusic.py) implement them. Tests substitute fakes. Keeping auth isolated
behind these ports means an integration can be replaced without touching
workflow logic.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Protocol, Tuple

from ..matching.models import TrackMeta


@dataclass(frozen=True)
class PlaylistSummary:
    id: str
    name: str
    description: Optional[str]
    track_count: int
    owner: Optional[str] = None
    snapshot_id: Optional[str] = None
    owner_id: Optional[str] = None


@dataclass(frozen=True)
class SpotifyItem:
    position: int
    track: TrackMeta          # source_id = Spotify track id, isrc populated when available


@dataclass(frozen=True)
class YTItem:
    position: int
    video_id: str
    set_video_id: Optional[str]   # unique per playlist entry; needed to move/remove
    track: TrackMeta              # source_id = video id; isrc is always None (YT exposes none)


@dataclass(frozen=True)
class AlbumRef:
    browse_id: str
    title: str
    artists: tuple


class SpotifyPort(Protocol):
    def is_authenticated(self) -> bool: ...
    def auth_url(self) -> str:
        """Build the PKCE authorize URL and remember verifier/state locally."""
    def handle_callback(self, code: str, state: str) -> None: ...
    def disconnect(self) -> None:
        """Delete locally stored tokens."""
    def current_user(self) -> dict:
        """Return {'id': ..., 'display_name': ...} only — no tokens."""
    def my_playlists(self) -> List[PlaylistSummary]: ...
    def playlist(self, playlist_id: str) -> PlaylistSummary: ...
    def playlist_items(self, playlist_id: str) -> List[SpotifyItem]:
        """All items in order, duplicates preserved, local/unavailable tracks
        included with whatever metadata exists."""


class YTMusicPort(Protocol):
    def is_authenticated(self) -> bool: ...
    def setup_with_headers(self, headers_raw: str) -> None:
        """Persist browser auth from raw request headers (ytmusicapi format).
        Never log or return the header content."""
    def setup_from_firefox(self) -> None:
        """Log in using the YouTube cookies of the local Firefox profile.
        Never log or return cookie content."""
    def disconnect(self) -> None: ...
    def my_playlists(self) -> List[PlaylistSummary]: ...
    def playlist_items(self, playlist_id: str) -> List[YTItem]: ...
    def search_songs(self, query: str, limit: int = 8) -> List[TrackMeta]:
        """Top song results; source_id = video id. Must not filter or rank
        beyond what the service returns — selection is the engine's job."""
    def search_songs_public(self, query: str, limit: int = 8) -> List[TrackMeta]:
        """Same contract as search_songs but non-personalised (unauthenticated
        client): the signed-in search ranking is unstable between calls."""
    def search_albums(self, query: str, limit: int = 5) -> List[AlbumRef]:
        """Album results in service order, unfiltered."""
    def album_tracks(self, browse_id: str) -> List[TrackMeta]:
        """Tracks of an album in album order; album = the album title,
        source_id = video id; tracks without a videoId are dropped."""
    def search_videos(self, query: str, limit: int = 8) -> List[TrackMeta]:
        """Top regular-video results (fallback for tracks absent from the song
        catalog); source_id = video id, artists = uploader channel. Must not
        filter or rank beyond what the service returns."""
    def track_by_video_id(self, video_id: str) -> Optional[TrackMeta]:
        """Metadata of one video id (unauthenticated client); None if not found."""
    def lookup_video(self, video_id: str) -> Optional[Tuple[TrackMeta, str]]:
        """Like track_by_video_id plus ``"song"`` (catalog audio track) or
        ``"video"`` (any other video type)."""
    def create_playlist(self, title: str, description: str = "") -> str: ...
    def add_items(self, playlist_id: str, video_ids: List[str]) -> List[dict]:
        """Append in given order; duplicates allowed. Items the service
        rejects individually are skipped and returned as
        ``[{"video_id", "reason"}]``; raises if nothing could be added."""
    def remove_item(self, playlist_id: str, video_id: str, set_video_id: str) -> None: ...
    def move_item(self, playlist_id: str, set_video_id: str,
                  successor_set_video_id: Optional[str]) -> None:
        """Place entry before successor; None = move to end."""
    def delete_playlist(self, playlist_id: str) -> None:
        """Delete the whole playlist from the library. Irreversible."""
    def clear_playlist(self, playlist_id: str) -> int:
        """Remove every item but keep the playlist; verify it is empty and
        return the number of items removed."""
