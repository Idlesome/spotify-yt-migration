# Usage guide

This walks through the app page by page, in the order you'd normally use
them: Connections, Playlists, Import, Verify, Correct, History, Settings.

## Connections

Connect both accounts before doing anything else.

- **Spotify**: click Connect, approve access in the browser tab that
  opens, then come back — the tab will say "Connected — you can close
  this tab." See [docs/spotify-setup.md](spotify-setup.md) if this fails.
- **YouTube Music**: paste browser request headers as described in
  [docs/ytmusic-auth.md](ytmusic-auth.md).

This page also shows connection status at a glance and lets you
disconnect either side (which deletes the locally stored credentials for
that side only).

## Playlists

Lists your Spotify playlists and your YouTube Music playlists side by
side, and shows which pairs are already **linked** (an established
Spotify playlist ↔ YouTube Music playlist association, created either by
running Import or by linking two existing playlists manually). Linking
is what Verify and Correct operate on.

If a Spotify playlist you expect to see is missing, check it isn't a
*followed* playlist someone else owns and hasn't shared as collaborative
— only playlists the read scopes can see are listed. If a YouTube Music
playlist is missing, confirm it's visible in your own library (not a
public playlist you've only favourited).

### Wiping YT Music playlists

To redo a migration cleanly, the Playlists page has a wipe panel for
YouTube Music playlists. Tick the playlists (or "select all visible",
which follows the search filter), then choose a mode:

- **Delete playlists** removes the whole playlist from your YouTube Music
  library, along with any link to it in this app.
- **Remove all tracks (keep playlists)** empties each playlist but keeps
  it, and its links, in place.

You must type `WIPE` to confirm. **Deletion is irreversible**; the app
cannot restore a deleted playlist or its tracks. Protected playlists
(Liked Music, Episodes for Later and auto-generated `RD` mixes) cannot be
selected and are always skipped. Playlists are processed one at a time; if
one fails, the rest still run and the results list shows each reason.
Verify and Correct history is kept.

## Import

Takes a Spotify playlist and produces a matched YouTube Music playlist,
with a mandatory preview step before anything is created.

1. Pick a Spotify playlist. The app fetches every track, searches YouTube
   Music for each one, and runs the matching engine against the search
   results. Tracks that already have a trustworthy match (verified, strong
   match, corrected or a manual pick) from any playlist are reused without
   searching and are labelled "Already matched". This can take a while for
   large playlists — progress is shown.
2. Review the **preview**: every Spotify track with its proposed match
   (if any), a status, and the reason behind that status. Tracks with no
   acceptable proposal are shown with their alternative candidates (if
   any were found) so you can pick manually, or left unresolved.
3. For any track you want to handle yourself, open its candidate list and
   select one — or clear a proposed match you disagree with. A manual
   pick is marked as such and takes priority over the engine's own
   selection.
4. When you're happy, execute the import. The app creates a new YouTube
   Music playlist containing only tracks that have a proposed match
   (verified, strong match, or your manual pick), in the same order as
   the Spotify playlist, duplicates included. Anything left unresolved is
   **skipped**, not filled in with a guess — the result tells you exactly
   which positions were skipped and why, so you can go back and handle
   them (including, later, via Correct once you've linked the result and
   run Verify).

### Continuing a partial import

A playlist marked **partial** (or an imported one that lost tracks) can be topped up without creating a duplicate
playlist. Open it in the Import page and press **Continue import (add missing tracks)**.

1. The plan runs first and changes nothing on YouTube Music. It shows how many tracks are already present, how many
   will be added, how many are unmatched, and how many need Correct. "Present" uses the same alignment as Verify.
2. Only tracks missing from YT are searched. Unmatched ones are listed with the usual candidate picker; a pick you
   made earlier is kept. Nothing is ever substituted.
3. Tracks that exist on YT but are the wrong version (mismatch/unverified) are not touched: use Verify, then Correct.
4. **Add N tracks** adds each missing track and moves it to its place in Spotify order. Only the new entry is moved;
   existing entries are never changed or removed. Running it again adds nothing new. If a move fails, the track
   stays at the end of the playlist and is reported.

Import all has a checkbox, "Also continue partial playlists (add missing tracks only)", ticked by default, that does the same for every
partial playlist with an unambiguous counterpart, adding only proposed matches.

## Verify

Read-only. Never changes anything on YouTube Music.

Pick a linked playlist pair and run Verify. The app re-fetches both
playlists and compares them position by position, producing a report:
one row per item with a classification, reason, and the metadata from
both sides so you can see exactly why. Verify runs are kept, so you can
look back at past reports from the same pair.

### Status colours

| Colour | Classification | Meaning |
|---|---|---|
| Green | `verified` | Both sides carry the same ISRC, and metadata doesn't contradict it. The strongest possible result. |
| Blue | `strong_match` | No ISRC available for comparison, but title, artists, and duration all agree exactly. Strong evidence, but **not proof** the recordings are identical. |
| Red | `mismatch` | Clear evidence of a problem — conflicting ISRCs, a title/artist/duration mismatch, or a version difference (live/remix/acoustic/remastered/etc. on one side only). |
| Amber | `unverified` | Not enough evidence either way — e.g. duration missing on one side, or an ISRC match with conflicting metadata. Needs a human look. |
| Grey | `missing` | No corresponding YouTube Music entry found at that position at all. |
| Purple | `extra` | A YouTube Music entry with no Spotify counterpart — something that's on the YT playlist but shouldn't be, or wasn't accounted for. |

When an extra entry is a duplicate of an entry that did pair with a Spotify track, its reason says so and it is counted separately as `duplicate_extra` in the run summary (shown under the Extra filter in the UI).

### Why "verified" (green) is rare for YouTube Music

YouTube Music exposes no ISRC through any interface this app can reach.
Since `verified` requires a matching ISRC on **both** sides, a Spotify ↔
YouTube Music pair can basically never reach it — the practical ceiling
for a correct YouTube Music match is `strong_match` (blue): matching
title, artists, and duration, which is strong evidence but not the same
as proving two recordings are the identical master. See
[docs/limitations.md](limitations.md) for why this ceiling exists and
isn't going to change.

## Correct

Correct lets you replace specific wrong entries that a Verify run found
— `mismatch`, `missing`, or `unverified` items — with an approved
replacement, and does so without ever leaving the playlist in an
unexplained state.

1. Open the issues list for a Verify run. Each issue shows the original
   Spotify track, what (if anything) is currently at that position on
   YouTube Music, the reason it was flagged, and any candidates already
   captured during Import or a previous search.
2. Search again if you want fresher or different candidates — this runs
   a new YouTube Music search and re-evaluates every result through the
   same matching engine used everywhere else, so the candidates you're
   shown carry the same classification and reasoning, not a raw
   unfiltered search result list.
3. Select a replacement video for each issue you want to fix, and submit
   for approval.
4. **The confirm dialog is the one place you authorise a write to your
   YouTube Music playlist.** Confirming means: for each selected item,
   add the replacement video → re-fetch the playlist and confirm it's
   actually present → move it into the exact position the old (wrong or
   missing) entry occupied → remove the old entry, if there was one → 
   re-fetch and confirm the end state. Every one of those steps is
   written to the correction log as it happens, so if anything fails
   partway through, the log shows exactly which step it reached and the
   next run of Correct offers to recover it rather than repeating steps
   that already succeeded or leaving it stuck.
5. Re-run Verify afterwards to confirm the playlist now matches —
   Correct doesn't assume its own write succeeded as intended; it trusts
   the next Verify run, same as any other change to the playlist would
   be checked.

## History

Shows the operation log (every write the app has made, with what and
when — never any token or cookie content) and the correction log (every
correction step, per item, with its status). Use this to audit what
happened, or to see why a correction is sitting in a non-final state.

## Settings

Two tunables:

- **Duration tolerance (ms)** — how much two durations are allowed to
  differ and still count as matching. Default 3000ms (3 seconds).
  Loosening this will accept looser matches as `strong_match`/`verified`;
  tightening it will push more borderline cases into `mismatch` or
  `unverified`.
- **Search limit** — how many YouTube Music search results are evaluated
  per track during Import and Correct's search step. Default 8. Raising
  it may surface more candidates for ambiguous tracks at the cost of more
  API calls per track.

Changes apply to matching done after you save; they do not retroactively
reclassify existing mappings or verification results.
