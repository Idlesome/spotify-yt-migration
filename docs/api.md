# Local HTTP API

Backend binds to `127.0.0.1:8765`. All routes are under `/api`. JSON in/out.
No tokens, cookies, or auth headers ever appear in any response or log.

Long-running operations return a job id immediately:
`{"job_id": "..."}` → poll `GET /api/jobs/{job_id}` →
`{"id", "kind", "status": "running|done|failed", "progress": {"done": n, "total": n, "message": str}, "result": any|null, "error": str|null, "error_code": "spotify_rate_limited"|null, "retry_at": iso|null}`

Matching jobs (`import.prepare`, `import.resume.prepare`, `import.all`) also put a live per-track feed in `progress`:
`"current": TrackEvent|null` (the track being looked up now), `"recent": [TrackEvent]` (last 50 outcomes, newest
first) and `"counts": {"matched","needs_review","not_found","dismissed": n}`. `TrackEvent` = `{"phase": "checking"|"result",
"position","n","total","spotify_title","spotify_artists"}` plus, for results, `"outcome": "matched"|"needs_review"|
"not_found"|"dismissed"`, `"status"`, `"reason"`, `"youtube_title"`, `"youtube_artists"`, `"video_id"`; `import.all` events also carry
`"playlist_id"`, `"playlist_name"`.

A job that fails because Spotify is rate-limited has `error` = the rate-limit message, `error_code: "spotify_rate_limited"` and `retry_at` (ISO UTC); both are `null` for other errors.

## Spotify rate limits
When Spotify answers 429 with a wait over 30 s, the adapter persists `spotify:rate_limited_until` (kv table) and every later Spotify request fails immediately, without any HTTP call, until that time passes (more requests during a ban can extend it). Any route that hits the limit answers **HTTP 429**:
`{"detail": "Spotify is rate-limiting this app. Wait about 15 h 30 min (until 14 Nov 16:05 local time) before trying again. Requests made before then may extend the limit.", "code": "spotify_rate_limited", "retry_after_s": number|null, "retry_at": iso-utc|null}` with a `Retry-After` header (seconds). The local time in `detail` is the server's; clients should format `retry_at` themselves. Routes with a cache fallback (below) return 200 instead.

`POST /api/jobs/{job_id}/cancel` → `{"ok": true}` (404 if unknown). Sets a cooperative cancel flag; long jobs
(`import.all`, `import.resume.execute`) check it between playlists / positions and finish with status `done` and
`result.stopped = {"reason": "cancelled", ...}` plus `result.remaining`. Other jobs ignore it.

## Auth / connections
- `GET  /api/status` (never calls Spotify while rate-limited; `user` then comes from the cached value, possibly `null`) → `{"spotify": {"connected": bool, "user": {"id","display_name"}|null, "client_id_configured": bool, "rate_limited_until": iso-utc|null, "rate_limit_message": str|null}, "ytmusic": {"connected": bool, "auth_source": "firefox"|"headers"|null, "blocked_until": iso-utc|null, "block_message": str|null}}`.
  Each service block also has `health` (`disconnected|blocked|rate_limited|auth_error|error|ok|unknown`, computed from the DB only, no network), `health_message` (short sentence), `last_ok_at` (iso|null) and `last_error` (`{"at","code","message"}`|null; `code` is `blocked|auth|error|rate_limited`). The last-call outcome is recorded in `kv` (`ytmusic:*` / `spotify:*` `last_ok_at`, `last_error`; ok writes throttled to one per 30 s; no cookies or tokens). Precedence: no credentials → `disconnected`; active block/limit → `blocked`/`rate_limited`; last error newer than last success → `auth_error` (code `auth`) or `error`; success → `ok`; nothing recorded → `unknown`.
- `POST /api/ytmusic/check` → the `ytmusic` status block (as above). Makes ONE `get_library_playlists(limit=1)` call; skipped (block status returned) while blocked or disconnected, and at most once per 60 s (otherwise the current status is returned).
- `POST /api/spotify/check` → the `spotify` status block. Makes ONE `/me` call; skipped while rate-limited or disconnected, and at most once per 60 s.
- `GET  /api/auth/spotify/login` → `{"auth_url": str}` (frontend opens it in a new tab)
- `GET  /api/auth/spotify/callback?code&state` → tiny HTML page: "Connected — you can close this tab."
- `POST /api/auth/spotify/disconnect` → `{"ok": true}` (deletes local token file)
- `POST /api/auth/ytmusic/setup` body `{"headers_raw": str}` → `{"ok": true}` or 400 with detail
- `POST /api/auth/ytmusic/firefox` (no body) → `{"ok": true}` or 400 with a clean `detail` (e.g. "Not signed in to YouTube in Firefox — open music.youtube.com in Firefox and sign in"). Reads the YouTube cookies from the local Firefox profile (`FIREFOX_PROFILE_DIR` overrides discovery via `profiles.ini`; a private temp copy of `cookies.sqlite` is read and deleted), verifies the login against YouTube Music, and only then atomically replaces the saved auth file (old file kept on failure). Sets `ytmusic:auth_source=firefox`. While the source is `firefox` the cookies are re-read at most every 5 min (file rewritten only if they changed), and an auth rejection forces one re-read (max once per 60 s) and a single retry. Cookie values are never logged or returned. `setup` sets the source to `headers`; `disconnect` clears it.
- `POST /api/auth/ytmusic/disconnect` → `{"ok": true}`

## Playlists
- `GET  /api/spotify/playlists` → `[{"id","name","description","track_count","owner","owner_id","owned": bool}]`. When Spotify is rate-limited and cached playlists exist, the cached rows are returned (200) with header `X-Spotify-Rate-Limited-Until: <iso utc>`; with an empty cache the 429 above is returned.
  `owned` = `owner_id` equals the current Spotify user id (cached in `kv` as `spotify:user_id`, refreshed whenever the
  caches refresh). Owner-id only: a collaborative playlist created by someone else is `owned: false`. If either id is
  unknown, `owned` is `true` (missing data never hides a playlist). `GET /api/ytmusic/playlists` has no `owned`/`owner_id`.
- `GET  /api/ytmusic/playlists` → `[{"id","name","description","track_count","owner"}]`
- `GET  /api/links` → `[{"spotify_playlist_id","yt_playlist_id","spotify_name","yt_title","spotify_track_count","yt_track_count","created_at","last_verified_at","last_run_id","unresolved_count"}]`
- `POST /api/links` body `{"spotify_playlist_id","yt_playlist_id"}` → `{"ok": true}`
- `DELETE /api/links/{spotify_playlist_id}` → `{"ok": true}`
- `POST /api/ytmusic/wipe` body `{"yt_playlist_ids": [str], "mode": "delete"|"clear", "confirm": "WIPE"}` → `{"job_id"}`.
  400 if the list is empty, `mode` is invalid, or `confirm != "WIPE"`. Job kind `ytmusic_wipe`; result
  `{"done": [{"id","title","mode","removed"?}], "failed": [{"id","title","error"}]}`. `delete` removes the playlist
  (and its local links/cache); `clear` removes every track but keeps the playlist. Playlists `LM`, `SE` and `RD*`
  are refused and reported in `failed`. A failure on one playlist does not stop the others.

## Import
- `POST /api/import/prepare` body `{"spotify_playlist_id"}` → `{"job_id"}`.
  Fetches the Spotify playlist, searches YT Music per track (staged fallbacks; see matching-rules.md "Search fallbacks"; `match_method` is isrc|exact_metadata|album_track|video_title|manual), runs the matching
  engine, persists track_mappings. Job result = the preview (below).
- `GET  /api/import/preview/{spotify_playlist_id}` →
  `{"playlist": {...}, "mappings": [{"id","position","spotify_title","spotify_artists","spotify_album","spotify_duration_ms","spotify_isrc","status","match_method","reason","proposed": {"video_id","title","artists","duration_ms"}|null, "candidates": [{"video_id","title","artists","album","duration_ms","classification","reason","kind": "song"|"video"|"album_track"|"pasted", "video_type"?: "song"|"video"}]}], "summary": {"total": n, "<status>": n, ...}}`
- `POST /api/import/select` body `{"mapping_id","video_id"|null}` → updated mapping.
  Manual pick from candidates (or clear). Sets match_method="manual".
- `POST /api/import/candidate-from-url` body `{"mapping_id","url"}` → `{"mapping": <mapping, as /select>, "candidate": {...}}`.
  Paste a YouTube / YT Music link (watch, youtu.be, shorts, embed, live, or a bare 11-char id; playlist-only URLs
  are rejected). The video is looked up (unauthenticated client), classified against the Spotify track by the
  normal engine (`classify_pair`), and stored as a candidate: `{"video_id","title","artists","album","duration_ms",
  "classification","reason": "Pasted link: ...","kind": "pasted","video_type": "song"|"video"}`. An entry with the same
  video id is replaced in place, otherwise the candidate is inserted at the front. `proposed_video_id`/`status` are NOT
  changed; approve it afterwards with `/api/import/select` or `/api/import/review/approve` (an unverified/mismatch
  classification stays `unverified` there). 400 on a bad URL, unknown mapping or a video YT Music cannot find
  (`"Couldn't find that video on YouTube Music"`); YT block/auth errors use the usual handlers.
- `POST /api/import/dismiss` body `{"mapping_id","dismissed": bool}` → updated mapping. "No YT match, ignore it."
  `true`: records the Spotify track in `dismissed_tracks` (global across playlists) and sets every mapping of that
  Spotify track that is not yet on YT to `status` and `match_method` `dismissed`, no proposed video, reason
  `dismissed by user: no YouTube Music match`; queued review-add rows are dropped; candidates are kept. 400 for an
  unknown mapping or one already on YT (`already added to YouTube Music; fix it on the Correct page instead`).
  `false`: removes the dismissal; its dismissed mappings become `unverified` (reason `dismissal undone by user`,
  candidates kept). While dismissed, `/api/import/select` on that mapping returns 400. Prepare / re-import / import-all /
  Continue import never search or reuse a match for a dismissed track and report outcome `dismissed`; `execute` lists
  them in `skipped` with the dismissal reason.
- `POST /api/import/execute` body `{"spotify_playlist_id","title"?,"description"?}` → `{"job_id"}`.
  Creates the YT playlist with only mappings that have a proposed video
  (verified/strong/manual), in Spotify order, duplicates preserved; unmatched
  positions are reported, never substituted. Records playlist link. Job result =
  `{"yt_playlist_id","added": n,"skipped": [{"position","spotify_title","reason"}]}`
- `GET  /api/import/overview` → refreshes the Spotify and YT playlist caches, then returns
  `{"rows": [row], "warning": {"detail","code","retry_after_s","retry_at"}|null}`; `warning` is set (and rows come from the cached Spotify playlists, YT still refreshed) when Spotify is rate-limited. Each row:
  `{"spotify": {"id","name","description","track_count","owner","owner_id","owned"}, "yt": {"id","title","track_count"}|null, "status": "imported"|"partial"|"not_imported", "reason": str, "linked": bool, "ambiguous_yt_ids": [str], "prepared": bool, "unmatched_count": int|null, "dismissed_count": int|null, "last_verified_at": str|null}`.
  Counterpart: the `playlist_links` row if its YT playlist still exists, else the `yt_playlists` row whose
  `title` equals the Spotify `name` exactly (case-sensitive, untrimmed; same rule as Verify). Several exact-name
  YT playlists: none is used, status `not_imported`, `ambiguous_yt_ids` lists them. Status: `not_imported` = no
  counterpart; `imported` = counterpart, YT `track_count` >= Spotify `track_count` minus `dismissed_count`, and no
  non-dismissed `track_mappings` row lacks a proposed/chosen video; otherwise `partial`. `prepared` = track_mappings
  exist; `unmatched_count` and `dismissed_count` (mappings with status `dismissed`) are null when not prepared.
  The reason mentions dismissals when any: `YT has 18 of 20 tracks (2 dismissed)`.
- `GET  /api/import/overview/{spotify_playlist_id}` → same row plus `mappings` (the preview mapping list, `[]` if
  not prepared) and, when there is a counterpart, `yt_items` `[{"title","artists","duration_ms","position"}]` from
  the cache. DB only, no network. 404 if the playlist is not cached.
- `POST /api/import/all` body `{"include_partial"?: bool, "include_others"?: bool, "spotify_playlist_ids"?: [str]}` (flags default false) → `{"job_id"}`.
  With `spotify_playlist_ids` (what the UI sends) only those playlists are considered: each selected `not_imported`
  one is imported and each selected `partial` one is continued, regardless of the two flags; unselected playlists are
  not listed in `skipped`. Ambiguous or already-imported selections are still skipped.
  Each `imported` and `resumed` entry also carries `"matched": [MatchedTrack]` (tracks added and present on YT) and
  `"not_added": [{"position","spotify_title","reason"}]`. `MatchedTrack` = `{"position","spotify_title",
  "spotify_artists","youtube_title","youtube_artists","video_id","status","reason"}` (`status` is the mapping
  classification, e.g. `verified`/`strong_match`/`corrected`). Import execute and resume execute results carry the
  same `matched` list. Job kind `import.all`: refreshes caches, then for each playlist
  with status `not_imported` and no `ambiguous_yt_ids` runs prepare + execute (title = Spotify name exactly).
  One failure does not stop the others. Progress message `Importing <name> (i/total)`. Result
  `{"imported": [{"spotify_playlist_id","name","yt_playlist_id","added","skipped_count"}], "failed": [{"spotify_playlist_id","name","error"}], "skipped": [{"spotify_playlist_id","name","reason"}]}`.
  Playlists that already have a counterpart (imported/partial) or are ambiguous are skipped, never re-imported.
  The batch stops early (status stays `done`) when Spotify rate-limits with a wait over 30 s (shorter waits are slept
  through, shown as `Waiting for Spotify rate limit (Ns)…`) or when the job is cancelled. The result then gains
  `"stopped": {"reason": "spotify_rate_limited"|"cancelled", "message": str, "retry_after_s": number|null, "retry_at": iso|null}` and
  `"remaining": [{"spotify_playlist_id","name"}]` (not attempted, including the one in progress). Re-running Import all
  continues, since already-created playlists are skipped. A 0.5 s pause separates playlists.
  Playlists not owned by the user (`owned: false`) are excluded from both new imports and `include_partial` resumes
  unless `include_others: true`; they appear in `skipped` with reason `created by someone else (<owner name>)`.
  With `include_partial: true`, each `partial` playlist with an unambiguous counterpart also gets resume prepare +
  execute (see below): only proposed matches are added, unmatched tracks stay skipped. Result gains
  `"resumed": [{"spotify_playlist_id","name","added","failed_count","unmatched_count","needs_correct_count"}]`
  (always present, `[]` by default). Resumed playlists are not listed in `skipped`.

### Continue import (additive resume)
Adds the tracks missing from a playlist that already has a YT counterpart. It never removes, replaces or reorders
an existing YT entry. Its only YT mutations are `add_items` and `move_item` on an entry it just added (found by the
set_video_id it received). Moving a new entry before an existing one shifts the positions of the entries after it.
- `POST /api/import/resume/prepare` body `{"spotify_playlist_id"}` → `{"job_id"}`. Job kind
  `import.resume.prepare`. Read-only toward YT. Finds the counterpart with the overview rules (fails if none or
  ambiguous), re-fetches both playlists (caches updated), and runs the verifier alignment (persisted as a normal
  verification run). Positions classified `missing` are targets; `mismatch`/`unverified` are reported as
  `needs_correct` and not touched. Only targets are searched; a manual selection (`match_method` "manual" with a
  proposed video) is kept. Result (the plan):
  `{"spotify_playlist_id","yt_playlist_id","present": n,"needs_correct": [{"position","spotify_title","classification","reason"}],"to_add": [mapping],"unmatched": [mapping],"verification_run_id"}`
  where `mapping` has the shape of the import preview mappings. `to_add` = targets with a proposed video,
  `unmatched` = targets without one. Pick candidates with `POST /api/import/select`.
- `GET  /api/import/resume/plan/{spotify_playlist_id}` → the last plan (404 if none). `to_add`/`unmatched` are
  rebuilt from current mapping rows, so manual picks made since are reflected.
- `POST /api/import/resume/execute` body `{"spotify_playlist_id","positions": [int]|null}` → `{"job_id"}`. Job kind
  `import.resume.execute`. Re-fetches the YT playlist and recomputes which positions are still missing, so running
  it twice adds nothing the second time. `null` = every missing position with a proposed video. Ascending Spotify
  order, one at a time: add, re-fetch and identify the new entry, move it before the YT entry aligned to the next
  Spotify position that is on YT (no move when there is none, it is already at the end), confirm it is present,
  store `youtube_video_id`/`youtube_set_video_id` on the mapping. A failure on one position is recorded and the
  rest continue; if the add worked but the move failed it is reported (`added at end; move failed`) and the new entry
  is left in place. Works on `imported` playlists too (usually a no-op). Result
  `{"added": [{"position","spotify_title","video_id"}],"failed": [{"position","spotify_title","error","state"}],"skipped": [{"position","spotify_title","reason"}]}`;
  `state` is `add_failed`, `add_unconfirmed` or `added_move_failed`. Every step is written to operation_log.

## Verify (read-only — never modifies YT)
- `POST /api/verify` body `{"spotify_playlist_id","yt_playlist_id"}` → `{"job_id"}`; result = report
- `GET  /api/verify/runs?spotify_playlist_id=` → `[{"id","spotify_playlist_id","yt_playlist_id","started_at","finished_at","summary"}]`
- `GET  /api/verify/runs/{run_id}` → `{"run": {...}, "results": [{"idx","spotify_position","yt_position","classification","reason","data": {"spotify": TrackMeta|null, "youtube": TrackMeta+{"set_video_id"}|null, "duration_delta_ms": int|null}}], "summary": {"total","verified","strong_match","mismatch","unverified","missing","extra","duplicate_extra"}}`
  Extra YT entries (no Spotify counterpart) are reported with classification "extra". Allowed classifications in results: verified, strong_match, mismatch, unverified, missing, dismissed, extra.
  `dismissed` = an unpaired Spotify position the user dismissed (reason `dismissed by user (no YouTube Music match)`);
  it is not `missing`, so Continue import and Correct skip it. `summary` also has `"dismissed": n`.

## Correct
- `GET  /api/correct/{run_id}/issues` → results from that run with classification in (mismatch, missing, unverified) plus any stored candidates and prior corrections.
- `POST /api/correct/search` body `{"run_id","idx"}` → `{"candidates": [{"video_id","title","artists","album","duration_ms","classification","reason"}]}` (fresh YT search evaluated by the engine)
- `POST /api/correct/candidate-from-url` body `{"run_id","idx","url"}` → `{"candidate": {...}}` (same shape and rules as
  `/api/import/candidate-from-url`, `kind` "pasted", classified against the Spotify side of that result; 400 when the
  result has no Spotify side). Also merged (front, deduped by video id) into that position's stored candidates.
  Pass the video id to `/api/correct/apply` as usual.
- `POST /api/correct/apply` body `{"run_id","items": [{"idx","video_id"}]}` → `{"job_id"}`.
  Per item: add replacement → re-fetch & confirm present → move into old entry's position → remove old entry (if any) → re-fetch & confirm. Every step logged in corrections table. Job result = `{"applied": [...], "failed": [{"idx","error","state"}]}`
- `GET  /api/correct/history?yt_playlist_id=` → correction log rows.

## History & settings
- `GET /api/history` → `{"operations": [...recent operation_log rows...], "corrections": [...]}`
- `GET /api/settings` → `{"duration_tolerance_ms": int, "search_limit": int}`
- `PUT /api/settings` body (same shape) → saved settings


## Job single-flight, reattach and repair

- Only one YT-mutating job runs at a time (`import.all`, `import.execute`, `import.resume.execute`,
  `ytmusic_wipe`, `correct.apply`, `import.repair`). Starting another returns **409**
  `{"detail": "Another operation is already running: <kind> (<progress message>)", "code": "job_running", "job_id": "...", "kind": "..."}`.
  Prepare and verify jobs are read-only towards YT and may run concurrently.
- `GET /api/jobs?active=1` -> running jobs, newest first (same shape as `GET /api/jobs/{id}`); the UI uses it to reattach after a reload.
- Failures are persisted in `operation_log`: `import.failed` `{spotify_playlist_id, name, yt_playlist_id|null, stage, error}` per playlist and `job.failed` `{kind, job_id, error}`.
- `import.execute` links the YT playlist right after creating it; a later add/confirm failure leaves a linked partial playlist that Continue import can fill.
  `add_items` falls back to one-by-one adds when a 50-item chunk fails and returns `[{video_id, reason}]` for rejected videos (reported in `skipped`).
- `POST /api/import/repair` body `{"apply": false}` (default) -> dry run, returns `{link, delete_duplicate, review}` entries
  `{spotify_playlist_id, spotify_name, yt_playlist_id, yt_title, yt_track_count, reason}`. `{"apply": true}` -> `{"job_id"}` (kind `import.repair`);
  the job result adds `linked`, `deleted`, `errors`. Non-empty duplicates are only ever listed under `review`.
