"""Tests for app.adapters.spotify.SpotifyAdapter and
app.adapters.ytmusic.YTMusicAdapter.

No network access: Spotify HTTP calls are exercised through
httpx.MockTransport, and YTMusicAdapter's ytmusicapi client is replaced with
light fakes so we test our mapping/chunking/dispatch logic rather than
ytmusicapi or the network.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app import config
from app.adapters import spotify as spotify_mod
from app.adapters import ytmusic as ytmusic_mod
from app.adapters.interfaces import PlaylistSummary, SpotifyItem, YTItem
from app.adapters.spotify import SpotifyAdapter
from app.adapters.ytmusic import YTMusicAdapter
from app.matching.models import TrackMeta


def _perm_bits(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    """Point all config paths at a scratch directory so tests never touch
    the real data directory, and give Spotify a client id."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "SPOTIFY_TOKEN_PATH", tmp_path / "spotify_token.json")
    monkeypatch.setattr(config, "YTMUSIC_AUTH_PATH", tmp_path / "ytmusic_browser.json")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "test-client-id")
    return tmp_path


# ---------------------------------------------------------------------------
# PKCE
# ---------------------------------------------------------------------------


class TestPkce:
    def test_code_challenge_is_valid_s256(self):
        verifier = spotify_mod._gen_code_verifier()
        assert 43 <= len(verifier) <= 128
        challenge = spotify_mod._code_challenge(verifier)
        expected = (
            __import__("base64")
            .urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .decode("ascii")
            .rstrip("=")
        )
        assert challenge == expected
        # S256 challenges must not contain padding.
        assert "=" not in challenge

    def test_auth_url_missing_client_id_raises(self, isolated_config, monkeypatch):
        monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "")
        adapter = SpotifyAdapter()
        with pytest.raises(RuntimeError, match="SPOTIFY_CLIENT_ID"):
            adapter.auth_url()

    def test_auth_url_persists_verifier_and_state_with_0600(self, isolated_config):
        adapter = SpotifyAdapter()
        url = adapter.auth_url()
        qs = parse_qs(urlparse(url).query)

        pkce_path = isolated_config / "spotify_pkce.json"
        assert pkce_path.exists()
        assert _perm_bits(pkce_path) == 0o600

        pending = json.loads(pkce_path.read_text())
        assert pending["state"] == qs["state"][0]
        expected_challenge = spotify_mod._code_challenge(pending["code_verifier"])
        assert expected_challenge == qs["code_challenge"][0]
        assert qs["code_challenge_method"][0] == "S256"

    def test_handle_callback_state_mismatch_raises(self, isolated_config):
        adapter = SpotifyAdapter()
        adapter.auth_url()  # writes a real pending state
        with pytest.raises(RuntimeError, match="state"):
            adapter.handle_callback(code="some-code", state="not-the-real-state")


# ---------------------------------------------------------------------------
# Token exchange / storage
# ---------------------------------------------------------------------------


class TestTokenStorage:
    def test_handle_callback_success_stores_token_with_0600(self, isolated_config):
        adapter = SpotifyAdapter()
        url = adapter.auth_url()
        state = parse_qs(urlparse(url).query)["state"][0]

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/token"
            return httpx.Response(
                200,
                json={
                    "access_token": "AT1",
                    "refresh_token": "RT1",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                },
            )

        adapter._client = httpx.Client(transport=httpx.MockTransport(handler))
        adapter.handle_callback(code="auth-code", state=state)

        token_path = isolated_config / "spotify_token.json"
        assert token_path.exists()
        assert _perm_bits(token_path) == 0o600
        stored = json.loads(token_path.read_text())
        assert stored["access_token"] == "AT1"
        assert stored["refresh_token"] == "RT1"

        # pkce temp file is cleaned up after a successful exchange
        assert not (isolated_config / "spotify_pkce.json").exists()

    def test_is_authenticated_requires_refresh_token(self, isolated_config):
        adapter = SpotifyAdapter()
        assert adapter.is_authenticated() is False
        config.SPOTIFY_TOKEN_PATH.write_text(json.dumps({"access_token": "AT"}))
        assert adapter.is_authenticated() is False
        config.SPOTIFY_TOKEN_PATH.write_text(
            json.dumps({"access_token": "AT", "refresh_token": "RT"})
        )
        assert adapter.is_authenticated() is True

    def test_disconnect_removes_token_and_pkce_files(self, isolated_config):
        adapter = SpotifyAdapter()
        adapter.auth_url()
        config.SPOTIFY_TOKEN_PATH.write_text(json.dumps({"refresh_token": "RT"}))
        os.chmod(config.SPOTIFY_TOKEN_PATH, 0o600)

        adapter.disconnect()

        assert not config.SPOTIFY_TOKEN_PATH.exists()
        assert not (isolated_config / "spotify_pkce.json").exists()


# ---------------------------------------------------------------------------
# Playlist items pagination / retry
# ---------------------------------------------------------------------------


def _write_token(path, access_token="AT", refresh_token="RT", expires_in=3600.0):
    import time

    path.write_text(
        json.dumps(
            {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "expires_at": time.time() + expires_in,
                "token_type": "Bearer",
            }
        )
    )
    os.chmod(path, 0o600)


class TestPlaylistItemsPagination:
    def test_pagination_follows_next_and_preserves_order_and_duplicates(
        self, isolated_config
    ):
        adapter = SpotifyAdapter()
        _write_token(config.SPOTIFY_TOKEN_PATH)

        page1_url = "https://api.spotify.com/v1/playlists/PL1/items"
        page2_url = "https://api.spotify.com/v1/playlists/PL1/items?page=2"

        def track(track_id: str, name: str) -> dict:
            return {
                "track": {
                    "id": track_id,
                    "name": name,
                    "artists": [{"name": "Artist A"}],
                    "album": {"name": "Album A"},
                    "duration_ms": 200000,
                    "external_ids": {"isrc": "ISRC123"},
                    "is_local": False,
                    "type": "track",
                }
            }

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "page=2" in url:
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            track("dup", "Duplicate Song"),  # duplicate of page 1 entry
                            {"track": None},  # removed/unavailable, must be skipped
                        ],
                        "next": None,
                        "total": 4,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": [
                        track("a", "Song A"),
                        track("dup", "Duplicate Song"),
                    ],
                    "next": page2_url,
                    "total": 4,
                },
            )

        adapter._client = httpx.Client(transport=httpx.MockTransport(handler))
        items = adapter.playlist_items("PL1")

        assert [item.track.source_id for item in items] == ["a", "dup", "dup"]
        assert [item.position for item in items] == [0, 1, 2]
        assert items[0].track.isrc == "ISRC123"
        assert items[0].track.artists == ("Artist A",)

    def test_feb_2026_item_shape_with_gaps_keeps_true_positions(self, isolated_config):
        """Real 2026 response: entries carry "item" (not "track"), and the item
        has a boolean "track" flag. Null and episode entries are skipped
        without renumbering the tracks after them."""
        adapter = SpotifyAdapter()
        _write_token(config.SPOTIFY_TOKEN_PATH)

        def entry(track_id: str, name: str, kind: str = "track") -> dict:
            return {
                "added_at": "2026-01-01T00:00:00Z",
                "is_local": False,
                "item": {
                    "id": track_id,
                    "name": name,
                    "type": kind,
                    "track": kind == "track",
                    "episode": kind == "episode",
                    "artists": [{"name": "Artist A"}],
                    "album": {"name": "Album A"},
                    "duration_ms": 200000,
                    "external_ids": {"isrc": f"ISRC-{track_id}"},
                },
            }

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "items": [entry("a", "Song A"), {"is_local": False, "item": None},
                          entry("ep", "Podcast", kind="episode"), entry("b", "Song B")],
                "next": None, "total": 4,
            })

        adapter._client = httpx.Client(transport=httpx.MockTransport(handler))
        items = adapter.playlist_items("PL1")

        assert [i.track.source_id for i in items] == ["a", "b"]
        assert [i.position for i in items] == [0, 3]
        assert items[1].track.isrc == "ISRC-b"

    def test_unrecognised_entry_shape_raises_instead_of_dropping(self, isolated_config):
        adapter = SpotifyAdapter()
        _write_token(config.SPOTIFY_TOKEN_PATH)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"items": [{"thing": {"id": "a"}}], "next": None})

        adapter._client = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(RuntimeError, match="Unrecognised Spotify playlist entry shape"):
            adapter.playlist_items("PL1")

    def test_playlist_summary_reads_2026_items_total_and_legacy_tracks_total(self):
        new = SpotifyAdapter._to_playlist_summary({"id": "p", "name": "N", "items": {"total": 49}})
        old = SpotifyAdapter._to_playlist_summary({"id": "p", "name": "N", "tracks": {"total": 7}})
        assert (new.track_count, old.track_count) == (49, 7)

    def test_my_playlists_dedupes_and_refetches_when_order_shifts(self, isolated_config):
        """First listing: the order shifts between pages, so 'b' repeats and
        'c' is skipped. The adapter must notice (2 unique < total 3), fetch
        again, and return each playlist exactly once."""
        adapter = SpotifyAdapter()
        _write_token(config.SPOTIFY_TOKEN_PATH)
        pl = lambda i: {"id": i, "name": i.upper(), "items": {"total": 1}}
        pages = iter([
            {"items": [pl("a"), pl("b")], "next": "https://api.spotify.com/v1/me/playlists?offset=2", "total": 3},
            {"items": [pl("b")], "next": None, "total": 3},
            {"items": [pl("a"), pl("b")], "next": "https://api.spotify.com/v1/me/playlists?offset=2", "total": 3},
            {"items": [pl("c")], "next": None, "total": 3},
        ])
        adapter._client = httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=next(pages))))
        assert [p.id for p in adapter.my_playlists()] == ["a", "b", "c"]

    def test_my_playlists_refetches_short_listing(self, isolated_config):
        adapter = SpotifyAdapter()
        _write_token(config.SPOTIFY_TOKEN_PATH)
        pl = lambda i: {"id": i, "name": i.upper()}
        pages = iter([
            {"items": [pl("b")], "next": None, "total": 2},
            {"items": [pl("a"), pl("b")], "next": None, "total": 2},
        ])
        adapter._client = httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=next(pages))))
        assert [p.id for p in adapter.my_playlists()] == ["a", "b"]

    def test_my_playlists_stable_duplicate_costs_one_confirming_fetch(self, isolated_config):
        adapter = SpotifyAdapter()
        _write_token(config.SPOTIFY_TOKEN_PATH)
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(200, json={
                "items": [{"id": "a", "name": "A"}, {"id": "a", "name": "A"}, {"id": "b", "name": "B"}],
                "next": None, "total": 3})

        adapter._client = httpx.Client(transport=httpx.MockTransport(handler))
        assert [p.id for p in adapter.my_playlists()] == ["a", "b"]
        assert calls["n"] == 2

    def test_429_retries_honouring_retry_after(self, isolated_config, monkeypatch):
        adapter = SpotifyAdapter()
        _write_token(config.SPOTIFY_TOKEN_PATH)

        sleeps: List[float] = []
        monkeypatch.setattr(spotify_mod.time, "sleep", lambda s: sleeps.append(s))

        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(429, headers={"Retry-After": "2"}, json={})
            return httpx.Response(200, json={"id": "me-id", "display_name": "Me"})

        adapter._client = httpx.Client(transport=httpx.MockTransport(handler))
        result = adapter.current_user()

        assert result == {"id": "me-id", "display_name": "Me"}
        assert sleeps == [2.0]
        assert calls["n"] == 2

    def test_429_gives_up_after_max_retries(self, isolated_config, monkeypatch):
        adapter = SpotifyAdapter()
        _write_token(config.SPOTIFY_TOKEN_PATH)
        monkeypatch.setattr(spotify_mod.time, "sleep", lambda s: None)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={})

        adapter._client = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(RuntimeError, match="rate-limiting"):
            adapter.current_user()

    def test_401_triggers_single_refresh_and_retry(self, isolated_config, monkeypatch):
        adapter = SpotifyAdapter()
        _write_token(config.SPOTIFY_TOKEN_PATH, access_token="STALE")

        calls: List[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/token":
                calls.append("refresh")
                return httpx.Response(
                    200,
                    json={"access_token": "FRESH", "refresh_token": "RT", "expires_in": 3600},
                )
            auth = request.headers.get("Authorization", "")
            calls.append(f"api:{auth}")
            if auth == "Bearer STALE":
                return httpx.Response(401, json={})
            return httpx.Response(200, json={"id": "x", "display_name": "X"})

        adapter._client = httpx.Client(transport=httpx.MockTransport(handler))
        result = adapter.current_user()

        assert result["id"] == "x"
        assert calls == ["api:Bearer STALE", "refresh", "api:Bearer FRESH"]


# ---------------------------------------------------------------------------
# YTMusicAdapter mapping functions (pure, no network / no ytmusicapi client)
# ---------------------------------------------------------------------------


class TestYtMapping:
    def test_map_yt_track_basic(self):
        track = {
            "videoId": "vid1",
            "title": "Song",
            "artists": [{"name": "Artist One"}, {"name": "Artist Two"}],
            "album": {"name": "Album"},
            "duration_seconds": 125,
        }
        meta = ytmusic_mod._map_yt_track(track)
        assert meta == TrackMeta(
            title="Song",
            artists=("Artist One", "Artist Two"),
            album="Album",
            duration_ms=125000,
            isrc=None,
            source_id="vid1",
        )

    def test_map_yt_track_without_video_id_returns_none(self):
        assert ytmusic_mod._map_yt_track({"title": "No id"}) is None

    def test_map_yt_track_missing_album_and_duration(self):
        meta = ytmusic_mod._map_yt_track({"videoId": "v", "title": "T", "artists": []})
        assert meta.album is None
        assert meta.duration_ms is None
        assert meta.artists == ()

    def test_map_yt_playlist_item_includes_set_video_id(self):
        track = {
            "videoId": "vid1",
            "title": "Song",
            "artists": [{"name": "A"}],
            "album": {"name": "Alb"},
            "duration_seconds": 10,
            "setVideoId": "svid1",
        }
        item = ytmusic_mod._map_yt_playlist_item(3, track)
        assert item == YTItem(
            position=3,
            video_id="vid1",
            set_video_id="svid1",
            track=ytmusic_mod._map_yt_track(track),
        )

    def test_map_yt_playlist_item_without_set_video_id_is_none(self):
        track = {"videoId": "vid1", "title": "Song", "artists": []}
        item = ytmusic_mod._map_yt_playlist_item(0, track)
        assert item.set_video_id is None

    def test_map_yt_playlist_item_skips_missing_video_id(self):
        assert ytmusic_mod._map_yt_playlist_item(0, {"title": "gone"}) is None

    def test_map_library_playlist_count_variants(self):
        p1 = ytmusic_mod._map_library_playlist(
            {"playlistId": "PL1", "title": "Mix", "count": "12"}
        )
        assert p1 == PlaylistSummary(
            id="PL1", name="Mix", description=None, track_count=12, owner=None, snapshot_id=None
        )

        p2 = ytmusic_mod._map_library_playlist({"playlistId": "LM", "title": "Liked Music"})
        assert p2.track_count == 0


# ---------------------------------------------------------------------------
# YTMusicAdapter behaviour with a fake ytmusicapi client
# ---------------------------------------------------------------------------


class _FakeYtClient:
    """Stands in for ytmusicapi.YTMusic, recording calls."""

    def __init__(self):
        self.search_calls: List[Dict[str, Any]] = []
        self.add_calls: List[Dict[str, Any]] = []
        self.remove_calls: List[Dict[str, Any]] = []
        self.edit_calls: List[Dict[str, Any]] = []
        self.search_results: List[dict] = []
        self.add_status = "STATUS_SUCCEEDED"
        self.remove_status = "STATUS_SUCCEEDED"
        self.edit_status = "STATUS_SUCCEEDED"
        self.create_result: Any = "NEWPLID"

    def search(self, query, filter=None, limit=20):
        self.search_calls.append({"query": query, "filter": filter, "limit": limit})
        return self.search_results

    def add_playlist_items(self, playlistId, videoIds=None, source_playlist=None, duplicates=False):
        self.add_calls.append(
            {"playlistId": playlistId, "videoIds": list(videoIds or []), "duplicates": duplicates}
        )
        return {"status": self.add_status}

    def remove_playlist_items(self, playlistId, videos):
        self.remove_calls.append({"playlistId": playlistId, "videos": videos})
        return self.remove_status

    def edit_playlist(self, playlistId, **kwargs):
        self.edit_calls.append({"playlistId": playlistId, **kwargs})
        return self.edit_status

    def create_playlist(self, title, description):
        return self.create_result


def _adapter_with_fake(fake: _FakeYtClient) -> YTMusicAdapter:
    adapter = YTMusicAdapter()
    adapter._client = fake  # bypass real auth / construction
    return adapter


class TestSearchSongs:
    def test_preserves_service_order_and_drops_missing_video_id(self):
        fake = _FakeYtClient()
        fake.search_results = [
            {"videoId": "v1", "title": "First", "artists": []},
            {"title": "No video id, should be dropped", "artists": []},
            {"videoId": "v2", "title": "Second", "artists": []},
            {"videoId": "v3", "title": "Third", "artists": []},
        ]
        adapter = _adapter_with_fake(fake)
        results = adapter.search_songs("some query", limit=8)

        assert [t.source_id for t in results] == ["v1", "v2", "v3"]
        assert [t.title for t in results] == ["First", "Second", "Third"]
        assert fake.search_calls == [{"query": "some query", "filter": "songs", "limit": 8}]

    def test_truncates_to_limit(self):
        fake = _FakeYtClient()
        fake.search_results = [
            {"videoId": f"v{i}", "title": f"Song {i}", "artists": []} for i in range(10)
        ]
        adapter = _adapter_with_fake(fake)
        results = adapter.search_songs("q", limit=3)
        assert [t.source_id for t in results] == ["v0", "v1", "v2"]


class TestAddItems:
    def test_chunks_of_50_preserve_order(self):
        fake = _FakeYtClient()
        adapter = _adapter_with_fake(fake)
        video_ids = [f"v{i}" for i in range(120)]

        adapter.add_items("PL1", video_ids)

        assert len(fake.add_calls) == 3
        assert [c["videoIds"] for c in fake.add_calls] == [
            video_ids[0:50],
            video_ids[50:100],
            video_ids[100:120],
        ]
        assert all(c["duplicates"] is True for c in fake.add_calls)
        assert all(c["playlistId"] == "PL1" for c in fake.add_calls)

    def test_raises_on_failure_status(self):
        fake = _FakeYtClient()
        fake.add_status = "STATUS_FAILED"
        adapter = _adapter_with_fake(fake)
        with pytest.raises(RuntimeError):
            adapter.add_items("PL1", ["v1"])


class TestRemoveItem:
    def test_success(self):
        fake = _FakeYtClient()
        adapter = _adapter_with_fake(fake)
        adapter.remove_item("PL1", "vid1", "svid1")
        assert fake.remove_calls == [
            {"playlistId": "PL1", "videos": [{"videoId": "vid1", "setVideoId": "svid1"}]}
        ]

    def test_raises_on_failure_status(self):
        fake = _FakeYtClient()
        fake.remove_status = "STATUS_FAILED"
        adapter = _adapter_with_fake(fake)
        with pytest.raises(RuntimeError):
            adapter.remove_item("PL1", "vid1", "svid1")


class TestMoveItem:
    def test_move_to_end_uses_bare_set_video_id(self):
        fake = _FakeYtClient()
        adapter = _adapter_with_fake(fake)
        adapter.move_item("PL1", "svid1", None)
        assert fake.edit_calls == [{"playlistId": "PL1", "moveItem": "svid1"}]

    def test_move_before_successor_uses_tuple(self):
        fake = _FakeYtClient()
        adapter = _adapter_with_fake(fake)
        adapter.move_item("PL1", "svid1", "svid2")
        assert fake.edit_calls == [{"playlistId": "PL1", "moveItem": ("svid1", "svid2")}]

    def test_raises_on_failure_status(self):
        fake = _FakeYtClient()
        fake.edit_status = "STATUS_FAILED"
        adapter = _adapter_with_fake(fake)
        with pytest.raises(RuntimeError):
            adapter.move_item("PL1", "svid1", None)


class TestCreatePlaylist:
    def test_returns_id_string(self):
        fake = _FakeYtClient()
        fake.create_result = "NEWPL"
        adapter = _adapter_with_fake(fake)
        assert adapter.create_playlist("Title", "Desc") == "NEWPL"

    def test_raises_on_dict_error_response(self):
        fake = _FakeYtClient()
        fake.create_result = {"error": "something went wrong"}
        adapter = _adapter_with_fake(fake)
        with pytest.raises(RuntimeError):
            adapter.create_playlist("Title", "Desc")


class TestYtAuthSetup:
    def test_setup_with_headers_failure_raises_value_error_without_leaking_headers(
        self, isolated_config, monkeypatch
    ):
        secret_headers = "Cookie: super-secret-session-value"

        def boom(filepath, headers_raw):
            raise RuntimeError("boom")

        monkeypatch.setattr(ytmusic_mod, "ytmusicapi_setup", boom)
        adapter = YTMusicAdapter()
        with pytest.raises(ValueError) as excinfo:
            adapter.setup_with_headers(secret_headers)
        assert "super-secret-session-value" not in str(excinfo.value)

    def test_setup_with_headers_success_chmods_0600(self, isolated_config, monkeypatch):
        def fake_setup(filepath, headers_raw):
            with open(filepath, "w") as f:
                f.write("{}")
            return "{}"

        monkeypatch.setattr(ytmusic_mod, "ytmusicapi_setup", fake_setup)
        adapter = YTMusicAdapter()
        adapter.setup_with_headers("whatever: headers")

        assert config.YTMUSIC_AUTH_PATH.exists()
        assert _perm_bits(config.YTMUSIC_AUTH_PATH) == 0o600

    def test_disconnect_removes_auth_file(self, isolated_config):
        config.YTMUSIC_AUTH_PATH.write_text("{}")
        adapter = YTMusicAdapter()
        adapter._client = object()  # pretend constructed
        adapter.disconnect()
        assert not config.YTMUSIC_AUTH_PATH.exists()
        assert adapter._client is None
