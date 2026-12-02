# Spotify → YouTube Music playlist migration

A local-first tool for moving playlists from Spotify to YouTube Music,
checking afterwards that they actually match, and fixing the entries that
don't — without ever guessing on your behalf.

Everything runs on your machine. Nothing is uploaded anywhere except the
API calls to Spotify and YouTube Music that the workflows you run require.

## Core principle

**The app never silently substitutes one track for another.**

Matching is deterministic: no AI, no fuzzy similarity, no scoring
thresholds. Every match, non-match, and "can't tell" result carries an
explicit, human-readable reason. When the evidence is ambiguous, the app
stops and asks you to choose rather than picking its best guess. See
[docs/matching-rules.md](docs/matching-rules.md) for the exact rules.

## Architecture

```
 ┌────────────────────┐        /api/* (HTTP, proxied        ┌───────────────────────────┐
 │  Frontend           │        by Vite dev server)         │  Backend                    │
 │  React + TypeScript │ ──────────────────────────────────▶ │  FastAPI, Python 3.12       │
 │  frontend/           │ ◀────────────────────────────────── │  backend/app/                │
 │  vite dev :5173     │                                      │  binds 127.0.0.1:8765 only  │
 └────────────────────┘                                      └──────────────┬──────────────┘
                                                                              │
                                 ┌────────────────────────────┬─────────────┴─────────────┬───────────────────────────┐
                                 ▼                              ▼                            ▼                           ▼
                     ┌─────────────────────┐       ┌─────────────────────┐      ┌─────────────────────┐    ┌─────────────────────┐
                     │ Matching engine       │       │ SQLite                │      │ Spotify adapter       │    │ YouTube Music adapter │
                     │ app/matching/         │       │ data/app.sqlite3     │      │ app/adapters/spotify  │    │ app/adapters/ytmusic   │
                     │ deterministic rules,  │       │ tokens, mappings,    │      │ PKCE, no client       │    │ ytmusicapi, browser    │
                     │ no AI / no fuzzy match│       │ verification runs,   │      │ secret                │    │ cookie auth            │
                     └─────────────────────┘       │ corrections, audit    │      └──────────┬────────────┘    └──────────┬────────────┘
                                                      │ log                   │                 │                              │
                                                      └─────────────────────┘                 ▼                              ▼
                                                                                      Spotify Web API                YouTube Music
                                                                                      (official, OAuth)              (unofficial, via
                                                                                                                      internal web client)
```

Everything the app knows — tokens, cached playlist metadata, match
decisions, verification history, correction log — lives in `data/`, which
is gitignored and never leaves your machine.

## The three workflows

- **Import** — fetch a Spotify playlist, search YouTube Music for each
  track, run the matching engine, show you a preview of proposed matches
  and unresolved ones, and only create the YouTube Music playlist once you
  approve it. Positions with no acceptable match are reported as skipped,
  never filled with a guess.
- **Verify** — read-only. Compares an existing Spotify ↔ YouTube Music
  playlist pair track-by-track and produces a report. Never modifies the
  YouTube Music playlist.
- **Correct** — an approved, logged replacement of specific wrong entries
  found by Verify. For each item: add the replacement → confirm it's
  present → move it into the old entry's position → remove the old entry →
  re-confirm. Every step is recorded so an interrupted correction can be
  recovered rather than silently left half-done.

## Quick start

Prerequisites: Python 3.12, Node 18+.

### Backend

```sh
cd backend
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
export SPOTIFY_CLIENT_ID=your_spotify_client_id
.venv/bin/python -m app.main
```

The backend binds to `127.0.0.1:8765` and serves everything under `/api`.
See [docs/spotify-setup.md](docs/spotify-setup.md) for how to get a
`SPOTIFY_CLIENT_ID`.

### Frontend

```sh
cd frontend
npm install
npm run dev
```

Open the URL Vite prints (`http://localhost:5173`). The dev server proxies
`/api` requests to the backend — both must be running.

### Connect your accounts

Once both are running, open the app and use the Connections page to sign
in to Spotify (opens a browser tab for the official OAuth flow) and to
YouTube Music (paste browser headers — see
[docs/ytmusic-auth.md](docs/ytmusic-auth.md)).

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `SPOTIFY_CLIENT_ID` | *(none — required)* | Client ID of your Spotify app. No client secret is used anywhere; auth is PKCE-only. |
| `SPOTIFY_REDIRECT_URI` | `http://{SYM_HOST}:{SYM_PORT}/api/auth/spotify/callback` | Must exactly match a redirect URI registered on your Spotify app. |
| `SYM_DATA_DIR` | `<repo>/data` | Where the SQLite database and credential files are stored. |
| `SYM_HOST` | `127.0.0.1` | Interface the backend binds to. |
| `SYM_PORT` | `8765` | Port the backend binds to. |

## Security and privacy

- **Local only.** The backend binds to `127.0.0.1` by default; nothing is
  reachable from the network unless you deliberately change `SYM_HOST`.
- **No telemetry.** The app makes no calls to any service other than
  Spotify's and YouTube Music's APIs, and only when a workflow you started
  requires it.
- **No secrets in logs or API responses.** Tokens, cookies, and auth
  headers never appear in any HTTP response or in the audit log
  (`operation_log` table) — by design, not just by convention.
- **Credential storage.** Spotify tokens and YouTube Music browser auth
  are written to `data/spotify_token.json` and
  `data/ytmusic_browser.json`. The data directory is created with
  permissions `0700` and these files should be treated as `0600`
  (owner read/write only). The whole `data/` directory is covered by
  `.gitignore`, so none of this is ever committed.
- **Revoking access:**
  - Spotify: remove the app at
    [spotify.com/account/apps](https://www.spotify.com/account/apps), or
    disconnect from the app's Connections page (deletes the local token
    file) — do both if you want the app's access fully revoked.
  - YouTube Music: sign out of the browser session the headers were taken
    from at
    [myaccount.google.com](https://myaccount.google.com) → Security →
    manage devices/sessions, or disconnect from the Connections page
    (deletes the local headers file).

## Further documentation

- [docs/spotify-setup.md](docs/spotify-setup.md) — creating a Spotify app and connecting it
- [docs/ytmusic-auth.md](docs/ytmusic-auth.md) — getting YouTube Music browser auth working
- [docs/usage.md](docs/usage.md) — walkthrough of Import, Verify, Correct
- [docs/matching-rules.md](docs/matching-rules.md) — the exact deterministic matching rules
- [docs/api.md](docs/api.md) — HTTP API reference
- [docs/troubleshooting.md](docs/troubleshooting.md) — common problems and fixes
- [docs/limitations.md](docs/limitations.md) — what this tool honestly cannot do

## Running tests

```sh
cd backend
.venv/bin/python -m pytest
```
