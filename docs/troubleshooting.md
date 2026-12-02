# Troubleshooting

## "Client ID not configured" / Spotify connect does nothing

The backend was started without `SPOTIFY_CLIENT_ID` set, or it's empty.
`GET /api/status` reports `client_id_configured: false` in that case.
Set the environment variable and restart the backend:

```sh
export SPOTIFY_CLIENT_ID=your_client_id
```

See [docs/spotify-setup.md](spotify-setup.md) for how to get one.

## Redirect URI mismatch

Spotify's authorisation screen rejects the login with an `INVALID_CLIENT`
or redirect-related error. The redirect URI the backend sends must be
registered **exactly** on the Spotify app (scheme, host, port, and path
all literal matches). Common causes:

- Registered `localhost` instead of the required loopback literal
  `127.0.0.1`.
- `SYM_PORT` or `SYM_HOST` changed from the default without updating the
  registered redirect URI (or `SPOTIFY_REDIRECT_URI`) to match.
- A trailing slash present on one side and not the other.

Check what the backend is actually sending by inspecting
`SPOTIFY_REDIRECT_URI` (or the computed default, which is
`http://{SYM_HOST}:{SYM_PORT}/api/auth/spotify/callback`), and make sure
the Spotify app's Redirect URIs list contains that string verbatim.

## 429 / rate limited on Spotify requests

Spotify's Development Mode apps share a request quota across the whole
developer account (up to 25 Client IDs share one pool — see
[docs/spotify-setup.md](spotify-setup.md)). If you or another app on the
same account have been making a lot of requests, you'll see 429s. Wait
for the quota window to reset and retry; importing very large playlists
or many playlists back-to-back is the most likely trigger.

## YouTube Music "invalid headers" / expired cookies

- **Immediately after pasting**: the headers were incomplete or copied
  from the wrong request. Make sure you copied a `POST` request's
  headers (not a `GET`), from an endpoint that is clearly authenticated
  (e.g. `browse`), and that you used your browser's full "copy request
  headers" action rather than copying individual values. See
  [docs/ytmusic-auth.md](ytmusic-auth.md).
- **Previously working, now failing**: the browser session the headers
  came from has expired or been signed out. This isn't a bug to fix —
  cookie-based auth expires periodically by design. Repeat the capture
  steps in a browser that's still logged in and re-paste the headers on
  the Connections page.

## Every playlist suddenly shows "not imported" after the YouTube Music login expired

ytmusicapi returns an empty library (instead of an error) when the saved
login has expired. The app now guards against this: `my_playlists` checks the
session is still signed in before trusting an empty result, and the cache sync
refuses to prune when the library comes back empty (or would drop every linked
playlist), failing with "YouTube Music returned an empty/incomplete library
... nothing was removed" and logging `ytmusic_cache_prune_refused`.

If links were already lost (older versions pruned them): reconnect YouTube
Music on the Connections page, refresh the playlists, then press **Repair /
restore links** on the Import page. The dry run proposes re-linking playlists
found in the operation log (`import.create`, `import.repair.link`,
`import.resume.plan`, `verify.run`) that still exist in your YT library; ones
with several candidates go to "review". Don't use Import all before restoring
links, or it will start fresh imports.

## A playlist isn't appearing in the Playlists list

- **Spotify**: only playlists visible under the granted scopes
  (`playlist-read-private`, `playlist-read-collaborative`) are listed.
  A playlist owned by someone else that you merely follow, and that
  isn't collaborative, won't show up as yours to import from.
- **YouTube Music**: the playlist needs to be in your own library, not
  just something you've favourited elsewhere. If you just created it on
  YouTube Music, give it a moment and refresh — brand-new playlists can
  take a short while to appear via the library listing.

## A correction is stuck in `added` or `moved`

This means a previous Correct run got partway through the
add → confirm → move → remove → confirm sequence and then stopped (a
network error, the backend process being killed, etc.) before reaching
`verified` or `failed`. The row in the `corrections` table records
exactly which step it reached.

This is recoverable by design: re-open Correct for that run/issue and
re-apply it. The app re-checks the current state of the playlist before
acting, so it won't blindly repeat a step that already happened (e.g. it
won't add the replacement again if it's already present) — it resumes
from where the correction log says it got to. If you're unsure, check
the item's current status in History before re-running.

## Backend port already in use

Something else is already listening on `8765` (or whatever `SYM_PORT` is
set to). Either stop that process or run the backend on a different port:

```sh
export SYM_PORT=8766
```

If you change the port, update `SPOTIFY_REDIRECT_URI` and the registered
Spotify redirect URI to match, and update the frontend's dev proxy target
if it's not reading the port from the same environment.

## CORS errors / frontend can't reach the API

The frontend talks to the backend through Vite's dev server proxy for
`/api`, not by calling `http://127.0.0.1:8765` directly from the browser.
If you're seeing CORS errors:

- Confirm the backend is actually running and bound to the host/port the
  proxy expects (`SYM_HOST`/`SYM_PORT`).
- Confirm you're loading the frontend from the Vite dev server URL
  (`http://localhost:5173`) and not opening a built file directly.
- If you changed `SYM_PORT`, make sure the Vite proxy configuration
  points at the new port.

## Where logs live

All writes the app performs are recorded in the `operation_log` SQLite
table, viewable from the **History** page. Correction-specific step
detail is in the `corrections` table, also shown on History. Neither
table ever contains tokens, cookies, or auth headers — if you need to
debug at a lower level, the SQLite database itself is at
`data/app.sqlite3` (or wherever `SYM_DATA_DIR` points), readable with any
SQLite client while the backend is stopped.
