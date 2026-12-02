# Spotify setup

The app reads your Spotify playlists via the official Spotify Web API.
You need your own Spotify app registration — the client ID identifies
*your* app to Spotify, it is not a shared secret and is not sensitive by
itself. No client secret is used anywhere: authentication uses PKCE.

## 1. Create a Spotify app

1. Go to [developer.spotify.com/dashboard](https://developer.spotify.com/dashboard)
   and log in with your Spotify account.
2. Click **Create app**.
3. Fill in a name and description (anything — these are not shown to you
   as an end user, only in the dashboard).
4. **Redirect URI**: add exactly

   ```
   http://127.0.0.1:8765/api/auth/spotify/callback
   ```

   unless you have changed `SYM_HOST` / `SYM_PORT` / `SPOTIFY_REDIRECT_URI`,
   in which case use whatever the backend is actually configured with —
   it must match character-for-character, including the scheme, port, and
   path.

   Spotify requires the loopback IP literal `127.0.0.1` here, not
   `localhost`. If you register `http://localhost:8765/...` the callback
   will fail even though both resolve to the same machine.
5. Select the Web API under "Which API/SDKs are you planning to use?".
6. Save, then open **Settings** on the app you just created and copy the
   **Client ID**. Set it as the `SPOTIFY_CLIENT_ID` environment variable
   for the backend.

## Development Mode, as of 2026

New Spotify apps are created in **Development Mode**, which has quotas
and restrictions tightened considerably since 2025:

- **Requires Spotify Premium.** As of 2026, creating or managing an app in
  Development Mode requires the developer account to have a Spotify
  Premium subscription.
- **Maximum 25 Client IDs per account**, with a shared request quota
  across all of them — if you have other Spotify apps registered on the
  same account, this one shares the same rate-limit budget.
- **Up to 5 users** may use a Development Mode app, and each one must be
  added explicitly on the app's **Users** tab (email address tied to
  their Spotify account).

For personal use, *you* are the user: add your own Spotify account's
email on the Users tab after creating the app, or the authorisation flow
will refuse to log you in.

Extending beyond Development Mode (Extension/Quota Mode) requires
submitting the app for Spotify's review process, which is unnecessary for
running this tool for yourself or a handful of people.

## Authentication flow

The app uses **Authorization Code with PKCE** — the standard OAuth flow
for apps that cannot keep a secret safe (there is no server-side client
secret stored or transmitted anywhere). You click "Connect" on the
Connections page, a browser tab opens to Spotify's consent screen, you
approve, and Spotify redirects back to the backend's callback URL with a
code that gets exchanged for tokens locally.

Only two scopes are requested:

- `playlist-read-private`
- `playlist-read-collaborative`

The app never requests write access to your Spotify account — it only
ever reads playlists from Spotify. All writes happen on the YouTube Music
side.

## API changes context (2026)

Spotify's Web API has shifted under app developers' feet a couple of
times recently:

- In **February 2026**, the playlist tracks endpoint was renamed from
  `/playlists/{id}/tracks` to `/playlists/{id}/items`.
- A planned removal of `external_ids` (which carries the ISRC the
  matching engine relies on for verified matches) was announced for
  February 2026, then **reverted in March 2026** — ISRC data is still
  available via `external_ids` on track objects.

If Spotify imports or matching start failing outright with API errors,
check whether something has changed again; this tool depends on both the
playlist items endpoint and ISRC exposure continuing to work as described
in [docs/matching-rules.md](../docs/matching-rules.md).

## Revoking access

To revoke this app's access to your Spotify account entirely, go to
[spotify.com/account/apps](https://www.spotify.com/account/apps), find
the app, and remove its access. You can also disconnect from the app's
own Connections page first, which deletes the locally stored token file
(`data/spotify_token.json`) — do both for full revocation, since
disconnecting locally does not revoke the grant on Spotify's side.
