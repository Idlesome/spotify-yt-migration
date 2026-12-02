# Spotify → YouTube Music migration — frontend

Vite + React 18 + TypeScript. No UI component libraries — plain CSS in `src/styles.css`.

## Requirements

- Node 23 (or any modern Node with `fetch`/ESM support)
- The backend running locally at `http://127.0.0.1:8765` (see `../docs/api.md`)

## Run

```bash
npm install
npm run dev
```

Opens on `http://localhost:5173`. The dev server proxies `/api/*` to
`http://127.0.0.1:8765`, so the backend must be running for anything beyond the
shell UI to work. If it isn't, a red banner appears at the top of the app.

## Build

```bash
npm run build
```

Runs `tsc -b` then `vite build`, emitting static assets to `dist/`. The build
is currently green.

```bash
npm run preview   # serve the production build locally
```

## Structure

- `src/api.ts` — typed fetch client mirroring `docs/api.md`, plus the
  `usePollJob` hook (polls `GET /api/jobs/{id}` every 700ms until
  `done`/`failed`).
- `src/App.tsx` — app shell: sidebar nav + header (connection status dots,
  refreshed on window focus) + backend-down banner. Simple in-app page state
  (no router) with a small `navigate(page, params)` helper used to jump
  between pages with prefilled context (e.g. "Verify now" from a playlist
  link, "Fix issues" from a verify run into Correct).
- `src/pages/` — one component per sidebar page: Connections, Playlists,
  Import, Verify, Correct, History, Settings.
- `src/components/` — `Sidebar`, `Header`, `Banner`, `StatusBadge`.
- `src/styles.css` — all styling; light theme with a dark-mode media query.

## Notes / API-contract decisions

A few places in `docs/api.md` left room for interpretation; resolutions taken:

- **Correct page's "dropdown of recent runs"**: the API only exposes
  `GET /api/verify/runs?spotify_playlist_id=...` (scoped to one playlist),
  there is no global "list all runs" endpoint. The Correct page therefore
  first asks for a Spotify playlist, then lists that playlist's runs — same
  pattern as the Verify page's "past runs" list.
- **`corrected` badge colour (teal)**: the spec's badge table requires a teal
  `corrected` state, but no backend endpoint returns that classification
  literal (verify's allowed classifications are verified/strong_match/
  mismatch/unverified/missing/extra/duplicate_extra). It's used on the
  Correct page's per-item apply results: a successfully applied correction
  renders as a teal "Corrected" badge rather than a generic green one, so the
  distinct colour semantics from the spec are preserved without conflating a
  "metadata-corrected" item with a verified/strong match.
  Failed items render as red "Failed" badges.
  Filter rollups also fold `ambiguous` into the "Unverified" chip and
  `duplicate_extra` into the "Extra" chip, since the spec's chip list
  (All/Verified/Strong/Mismatch/Unverified/Missing/Extra) doesn't enumerate
  them separately.
- **History timestamp field name**: `docs/api.md` doesn't name the exact key
  for operation/correction timestamps. The UI reads `ts ?? timestamp` /
  `created_at ?? timestamp` defensively rather than assuming one.
- **Import preview refresh after select/clear**: `POST /api/import/select`
  returns only the updated mapping. Rather than patching that single row into
  local state (and risking the summary counts drifting from the server), the
  UI re-fetches the full `GET /api/import/preview/{id}` after every
  select/clear so the preview table and summary bar always reflect the
  backend's state.
- **Verify job result shape**: `POST /api/verify`'s job result is documented
  as "the report", while `GET /api/verify/runs/{id}` returns
  `{run, results, summary}`. The `VerifyReport` type treats `run` as optional
  so both shapes render through the same report view.
- Chose plain in-app tab state over `react-router` to keep the dependency
  surface minimal, per the task's "your choice" note.
