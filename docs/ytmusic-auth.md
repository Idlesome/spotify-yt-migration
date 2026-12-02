# YouTube Music authentication

> **This uses an unofficial library.** `ytmusicapi` works by replaying
> requests against YouTube Music's internal web client — the same API
> `music.youtube.com` itself uses — because Google does not publish a
> YouTube Music API for third parties. There is no supported integration
> path available here. Google can change the internal API, tighten
> anti-automation checks, or break this at any time, without notice, and
> there is nothing this app or `ytmusicapi` can do about it beyond
> adapting after the fact.

Because there is no OAuth app registration for this, authentication works
by capturing the authenticated request headers your own logged-in browser
sends to YouTube Music, and reusing them.

## Getting the headers

1. Open [music.youtube.com](https://music.youtube.com) in a browser,
   logged in to the Google account whose playlists you want to manage.
2. Open DevTools and go to the **Network** tab. Leave DevTools open.
3. Do something on the page that triggers a request — e.g. click into any
   playlist or library section — and look for a `POST` request named
   something like `browse` (other authenticated endpoints such as
   `library`, `playlist`, or `account` work too; any request that is
   clearly authenticated, carrying your cookies and auth headers, is
   fine).
4. Copy the request headers for that request:
   - **Firefox**: right-click the request in the Network panel → **Copy
     Value** → **Copy Request Headers**.
   - **Chrome**: Chrome does not expose a single "copy request headers"
     action for authenticated headers the way Firefox does; follow the
     manual header-copying procedure in the
     [ytmusicapi documentation](https://ytmusicapi.readthedocs.io/en/stable/setup/browser.html)
     for Chrome-based browsers, which walks through copying each required
     header (`cookie`, `authorization`, `x-goog-authuser`, etc.) from the
     request's **Headers** panel.
5. Paste the copied text into the app's **Connections** page, in the
   YouTube Music section, and submit.

The app parses and validates the pasted headers immediately; if required
headers are missing it rejects the submission rather than silently
storing something unusable (see
[docs/troubleshooting.md](troubleshooting.md) for the "invalid headers"
error).

## Where this is stored

The parsed headers are written to `data/ytmusic_browser.json` with file
permissions `0600` (owner read/write only), inside `data/`, which is
gitignored in full. They are never logged, never included in any API
response to the frontend, and never appear in the audit log.

**Never share this file, and never paste these headers anywhere other
than this app's Connections page.** Whoever holds them can act on
YouTube Music as your Google account — read your library, playlists, and
modify them — for as long as the underlying browser session remains
valid. Treat it with the same care as a password.

## When it stops working

Cookie-based auth expires periodically — sometimes after days, sometimes
after weeks, depending on Google's session policy and whether the
originating browser session was signed out. There is no reliable
"refresh" for this: when it expires, repeat the steps above in a browser
session that is still logged in, and re-paste the fresh headers on the
Connections page.

## Revoking access

Because this is just a captured browser session, there is no per-app
grant to revoke on Google's side. To cut off access:

- Disconnect from the app's Connections page (deletes the local headers
  file), **and**
- Sign out of the browser session the headers were taken from, or revoke
  it directly at
  [myaccount.google.com](https://myaccount.google.com) → **Security** →
  manage your devices / sign out of sessions you don't recognise.

Doing only the first step leaves the original browser session itself
still valid — anyone who still has a copy of the old headers could keep
using them until the session is revoked on Google's side.
