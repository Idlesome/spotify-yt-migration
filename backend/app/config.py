"""Application configuration.

All state lives under DATA_DIR (default: <repo>/data), which is gitignored.
Credentials never leave this directory and are never sent to the frontend.
"""
from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.environ.get("SYM_DATA_DIR", REPO_ROOT / "data"))
DB_PATH = DATA_DIR / "app.sqlite3"
SPOTIFY_TOKEN_PATH = DATA_DIR / "spotify_token.json"
YTMUSIC_AUTH_PATH = DATA_DIR / "ytmusic_browser.json"

# Optional explicit Firefox profile dir for "log in from Firefox".
FIREFOX_PROFILE_DIR = os.environ.get("FIREFOX_PROFILE_DIR", "")

HOST = os.environ.get("SYM_HOST", "127.0.0.1")
PORT = int(os.environ.get("SYM_PORT", "8765"))

# Spotify app client id. No client secret is used anywhere: PKCE only.
SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
SPOTIFY_REDIRECT_URI = os.environ.get(
    "SPOTIFY_REDIRECT_URI", f"http://{HOST}:{PORT}/api/auth/spotify/callback"
)
SPOTIFY_SCOPES = "playlist-read-private playlist-read-collaborative"

DEFAULT_SETTINGS = {
    "duration_tolerance_ms": 3000,
    "search_limit": 8,
}


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA_DIR, 0o700)
