# Matching rules

The matching engine (`backend/app/matching/`) is deterministic. No AI, no
fuzzy similarity, no scoring thresholds. Every result carries a reason.

## Normalisation (comparison only — originals are always preserved)
Allowed: Unicode NFKC normalisation, casefold, trim, collapse internal
whitespace runs to one space.
Forbidden in the exact path: stripping punctuation (except the exception below), removing "(Live)/(Remix)/(Acoustic)"
labels, dropping featured artists, reordering words. Approved exceptions
(2026-11-17) exist ONLY in the loose path, rule 3h below: remaster
segments, featured artists in titles, punctuation, joint artist names.

Single, user-approved exception for **title equality only**
(`canonical_title`): bracket style and dash-suffix style are equivalent.
`[` `]` are treated as `(` `)`, and a dash (`-`, en dash, em dash) with
whitespace on both sides is treated as a parenthesised suffix, so
"Breaking Down - Remix", "Breaking Down (Remix)" and "Breaking Down [Remix]"
are equal titles, and "a - b - c" equals "a (b) (c)". Unspaced hyphens
("Jay-Z", "Re-Up") and all other punctuation ("Hey, Jude" vs "Hey Jude",
"Don't" vs "Dont") still matter. Version markers are still detected, so
"Breaking Down - Remix" vs "Breaking Down" remains a version mismatch.

Second user-approved exception: the whole phrase "Original Mix" (any case,
in any position, with or without dash/brackets) is dropped from titles before
comparison, so "Cherry Lipz - Original Mix", "Cherry Lipz (Original Mix)" and
"Cherry Lipz" are equal titles. Other mixes ("Extended Mix", "Club Mix") are
untouched.

Artist lists compare as sets of normalised names (order-insensitive,
content-exact), except for the credit-subset exception in rule 3d' and the
loose path in rule 3h. In the exact path, featured artists embedded in a
title are NOT extracted; only rule 3h does that.

## Pairwise classification: classify_pair(source, candidate, tolerance)
Evaluated in order; first rule that applies wins.

1. Both ISRCs present, equal:
   - duration within tolerance AND normalised titles equal → **verified** ("ISRC match")
   - otherwise → **unverified** ("ISRC matches but metadata conflicts — review")
2. Both ISRCs present, different → **mismatch** ("conflicting ISRC").
   Reason text must note that remasters/re-releases can carry different
   ISRCs for audibly identical audio — this is flagged for review, not proof
   of a different recording.
3. ISRC unavailable on at least one side (the YT side always lacks it):
   a. titles equal AND artist sets equal AND both durations known AND
      |delta| ≤ tolerance → **strong_match**
   b. titles equal AND artist sets equal AND a duration missing →
      **unverified** ("duration unavailable")
   c. titles equal AND artist sets equal AND |delta| > tolerance →
      **mismatch** ("duration differs by Ns — likely different version")
   d. titles equal, artist sets differ → **mismatch** ("artist mismatch")
   d'. **Credit subset** (third user-approved exception, 2026-11-17): titles
      equal, and the candidate's normalised artist set C is non-empty, a
      PROPER subset of the source set S, and contains the source's first
      (primary) artist → duration within tolerance = **strong_match**
      (evidence `artist_subset: true`, `missing_artists: [...]` listing the
      Spotify artists absent on YT), duration missing = **unverified**,
      duration outside tolerance = **mismatch** ("likely different
      version"). Supersets, disjoint/overlapping non-subsets and subsets
      lacking the first artist stay **mismatch** per d. Rule 3 only; ISRC
      rules 1/2 are unchanged.
   h. **Loose comparison** (user-approved 2026-11-17; deterministic). Runs in
      rule 3 after 3a–3d' fail (including before the "artist mismatch" of
      3d) and before 3g/3e/3f. Five relaxations (R1–R4 below, R5 after them):
      - R1 remaster-insensitive titles: parenthesised segments (after
        dash/bracket conversion) made only of remaster, remastered,
        re-master(ed), digital(ly), version, edition and 4-digit years are
        dropped ("September Rain - 2020 Remaster" = "(2020 Remastered)" =
        "[Remastered]" = "September Rain"). "(live / remastered)" is kept.
        Also stripped from search queries.
      - R2 featured artist in title: a `(feat. X)`, `(ft. X)`,
        `(featuring X)`, `[feat. X]` or trailing ` feat. X` / ` ft. X` clause
        is removed from the title and X (split on `,` `&` ` and ` ` x `) is
        added to that side's artist set. "with" is not treated as featuring.
      - R3 punctuation-insensitive: apostrophes are removed, other Unicode
        punctuation becomes a space (titles and loose artist names), done
        after R1/R2.
      - R4 joint artist names are split on ` & `, `, `, ` and `, ` x `.
      - R5 look-alike symbols (user-approved 2026-11-25), ARTIST names only:
        ▲ △ Δ δ ∆ are read as "a" in the loose artist comparison (Spotify
        "Soul▲Craft" = YouTube "SoulΔCraft"; "Soul▲Craft" ≠ "SoulCraft").
        Never applied to titles or to the exact path; also used by the loose
        video-title check of rule 3g. Relaxation name: `lookalike`.
      Accept when loose titles are equal AND loose artist sets are equal, or
      the candidate set is a non-empty proper subset of the source set that
      contains the source's first artist (relaxation `artist_subset`).
      Duration within tolerance = **strong_match**, missing = **unverified**,
      outside = **mismatch** ("likely different version"). The reason names
      the relaxations needed; evidence has `loose_match: true` and
      `relaxations: [...]` (remaster, feat, punctuation, artist_split,
      lookalike, artist_subset). All other markers (live, remix, acoustic, …) still
      block; fuzzy name matching ("MC Fats" vs "Fats") is NOT done.
   e. titles differ only by a version marker (one side contains a
      live/remix/acoustic/demo/instrumental/karaoke/cover/edit
      marker the other lacks; **remaster is no longer a marker**) → **mismatch** ("different version: …")
   f. titles differ otherwise → **mismatch** ("title mismatch") when artists
      overlap, else **unverified** ("insufficient evidence") — a completely
      different title+artist pair is simply not evidence of anything.
   g. **YouTube video title rule** (evaluated at the start of the "titles
      differ" branch, i.e. before e/f): the candidate title is parsed as
      "{artist} - {song}" (`parse_video_title`: split on the FIRST spaced
      `-`/`–`/`—`; trailing bracketed video-only suffixes such as
      (Official Video), [Lyrics], (Audio), (HD), (4K), (Visualizer), (MV) are
      stripped repeatedly; real version markers like Live/Remix are kept). If
      `canonical_title(song)` equals the source title AND the artist part,
      split on `,` `&` ` x ` ` and ` ` feat. ` ` ft. ` ` featuring ` and
      normalised, equals the source artist set OR equals just the source's
      first artist → duration within tolerance = **strong_match** (evidence
      `video_title_match: true`), duration missing = **unverified**, duration
      outside tolerance = **mismatch** ("likely different version / video
      intro"). The song part may also match via the loose title (R1–R3) and
      the artist part via loose artist sets (R3/R4); relaxations are then
      recorded in the evidence. Otherwise fall through to e/f unchanged.
   i. **Uploader channel rule** (user-approved 2026-11-25): for videos whose
      title is just the song ("Song (Official Video)" uploaded by channel
      "ArtistVEVO", "Artist - Topic", "Artist Official", "Artist"). Evaluated
      only when the source has at least one artist and the candidate has
      exactly ONE artist entry (the channel) and no album (i.e. a video, not a
      catalog song), and only where the pair would
      otherwise end non-strong: in 3d before "artist mismatch" (after the
      loose attempt), and in the "titles differ" branch after 3g does not
      apply and before e/f. All required:
      - Title: trailing bracketed video-only suffixes are stripped from the
        candidate title (same repeated stripping as 3g), then
        `canonical_title` equals the source's, or the loose titles are equal
        using R1 (remaster) and R3 (punctuation) only (R2 feat is NOT used
        here). "Song (Live)" therefore never matches "Song".
      - Channel: normalised, then exactly one trailing suffix is stripped if
        present: " - topic", "vevo" (spaced or not), " official",
        " official channel", " music". The non-empty remainder must equal the
        normalised first source artist exactly, or (only when "vevo" was
        stripped) equal it with all whitespace removed from both sides
        ("TaylorSwiftVEVO"). R5 look-alike symbols may also apply. Nothing
        else: "Fats" ≠ "MC Fats", "Artist Fan Page" does not match, a match
        on the second artist only does not count.
      - Duration within tolerance = **strong_match** (evidence
        `channel_match: true`, `channel_suffix` if one was stripped,
        `relaxations` if any), missing = **unverified**, outside =
        **mismatch** ("likely different version / video intro").
   Album equality is recorded in evidence and cited in reasons but never
   overrides the above (same song appears on many albums).

Duration tolerance is configurable; default 3000 ms. Duration is supporting
evidence only.

## Candidate selection: select_candidate(source, candidates, tolerance)
- Evaluate every candidate with classify_pair. Keep ALL evaluations.
- Exactly one `verified` → select it (basis "isrc").
- No verified, one or more `strong_match` → select the first strong_match in
  search order (basis "exact_metadata"); with several, the reason says how
  many there were and that the first was chosen. All candidates are kept.
- Multiple verified → **ambiguous**: selected=None, all candidates preserved
  for manual choice. (Candidates that are literally the same video id count
  as one candidate.)
- Zero verified/strong → no selection; classification = best informative
  outcome (unverified if any unverified/mismatch candidates exist to review,
  missing if the candidate list is empty).
- Input order only matters as the tie-break among multiple strong_match
  candidates (first wins). A verified candidate always beats any strong_match,
  wherever it appears.

### Dismissed tracks
A Spotify track the user dismissed ("no YT match, ignore it"; table `dismissed_tracks`, global across playlists)
takes precedence over everything below: import, re-import, import-all and Continue import never search it, never
reuse another playlist's match for it and never re-score stored candidates for it. Its mapping is persisted with
status/method `dismissed`, no proposed video, stored candidates kept. Dismissed rows are resolved, not work: they are
excluded from `unmatched_count`, from the "YT has X of Y" check, from `missing` in verification (classification
`dismissed`) and so from Continue import and Correct. Selecting a candidate on a dismissed mapping is refused until
the dismissal is undone.

### Pasted links
A YouTube / YT Music link pasted by the user is only a *candidate*: it is looked up and classified with the normal
`classify_pair` rules (same as any search result; a non-catalog video is judged by the video-title rule), stored with
`kind: "pasted"` and reason prefix "Pasted link: ". Nothing is trusted because the user pasted it: selecting it
keeps status `verified`/`strong_match` only if the engine said so, otherwise `unverified`. Pasted candidates are
re-scored with stored candidates but never auto-selected by import.

### Reusing existing matches
Before searching, import (and Continue import) looks for an existing mapping
of the same Spotify track id in any playlist, and copies it instead of
searching YouTube Music. Reusable: a row with a video whose status is
`verified`, `strong_match` or `corrected`, or a manual pick that is not
`mismatch`. Preference: same playlist/position, then rows actually placed on
YT, then most recently verified. `mismatch`, `unverified` (non-manual) and
`missing` rows are never reused, so those tracks are still searched
(including the search fallbacks). The copied row keeps status, method and
candidates, and its reason is prefixed "Already matched in playlist '...' —
search skipped." No matching rule is re-evaluated.

If nothing is reusable, the candidates already stored for that Spotify track
(this row first, then any other row with the same track id) are re-scored
with the current engine, in the same stage order as a search (songs, album
tracks, videos), before any YouTube request. A selection there is persisted
with the reason prefix "Re-checked stored candidates (no search)"; otherwise
the track is searched as usual.

## ISRC limitations
- Spotify provides ISRC via `external_ids` (its planned removal in Feb 2026
  was reverted in Mar 2026). YouTube Music exposes **no ISRC**, so pairs
  involving YT search results can reach at most **strong_match**. "Verified"
  therefore appears only where identifiers exist on both sides (e.g. future
  integrations, tests, or user-supplied data).
- A strong metadata match is NOT proof of recording identity — the UI must
  present it as its own (blue) state, never as green/verified.
- Different ISRCs on remasters of the same master are common; conflicting
  ISRCs are flagged for human review rather than auto-rejected silently.

## Search fallbacks
YT Music search through the signed-in (personalised) client is unstable: the
same query can rank the right song first, fifth, or outside the top results
between calls, while an unauthenticated client ranks it consistently. Import
and Continue import therefore run these stages and stop at the first one that
yields a verified/strong selection (an ambiguous result in stage a also stops):

a. Authenticated song search (`search_songs`), kind `song`.
b. Non-personalised song search (`search_songs_public`, unauthenticated
   client), kind `song`. Results already seen in stage a are skipped.
   match_method stays "exact_metadata"; the reason notes it was found via
   non-personalised search.
c. Album tracklist, only if the Spotify track has an album and an artist:
   search albums for "{album} {first artist}" (top 5), keep albums whose
   canonical title equals the Spotify album's canonical title AND whose
   artist set overlaps the track's artists; fetch at most the first 2 such
   albums and run candidate selection over their tracks. First
   verified/strong wins (match_method "album_track", kind `album_track`, reason
   names the album). Only album tracks whose canonical title equals the
   source's (plus the selected one) are stored as candidates.
d. Regular videos (`search_videos`), judged by rules 3g/3i. A second video
   query "{first artist} - {clean title}" (same title cleaning as the first
   query) runs only if the first query produced no strong_match video (user-
   approved 2026-11-25); skipped when there is no artist or it equals the
   first query. Results are merged deduped by video id, first query first.
   The FIRST strong_match
   video in search order is auto-selected (match_method "video_title"; the
   reason notes how many videos matched), kind `video`.

Every selection still comes from the normal candidate-selection rules; a stage
only widens where candidates are looked for. Candidates are stored in stage
order, deduplicated by video id. Corrections' replacement search merges
stage a and b results (authenticated first).
