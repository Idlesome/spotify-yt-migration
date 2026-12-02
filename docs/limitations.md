# Limitations

This tool is built around the principle of accuracy over match rate —
which means it also has to be honest about what it genuinely cannot
determine. Read [docs/matching-rules.md](matching-rules.md) for the exact
rules this section describes the consequences of.

## YouTube Music recordings can never be fully proven identical

YouTube Music exposes no ISRC (International Standard Recording Code)
through any interface this app can reach. The matching engine's
`verified` classification requires a matching ISRC on both sides, so any
pair involving a YouTube Music candidate can reach at most
`strong_match` — exact title, exact credited artists, and compatible
duration. That is strong circumstantial evidence, not proof. Two
different recordings can legitimately share a title, credited artists,
and a near-identical duration (a cover, a re-recording, a slightly
different edit). The app will never label such a pair "verified" to
avoid overstating the confidence it actually has.

## Conflicting ISRCs on remasters

Different masters/releases of the same underlying recording — most
commonly remasters and reissues — are frequently assigned different
ISRCs by labels, despite being audibly the same song. When both sides of
a pair have an ISRC and they differ, the engine flags it as `mismatch`
("conflicting ISRC") for human review. It does not attempt to guess
whether the difference is meaningful (a genuinely different recording)
or administrative (a remaster of the same one) — that judgement is left
to you.

## Spotify Development Mode restrictions

Using your own Spotify app registration (required, since this tool has
no shared official integration) means living within Spotify's
Development Mode limits as of 2026:

- Requires the developer account to have Spotify Premium.
- Up to 5 users per app, each added explicitly.
- A shared request quota across up to 25 Client IDs per developer
  account — heavy use (very large playlists, many playlists at once) can
  hit rate limits.

See [docs/spotify-setup.md](spotify-setup.md) for details.

## `ytmusicapi` is unofficial and fragile

There is no supported public API for YouTube Music. `ytmusicapi`, which
this app depends on for all YouTube Music access, works by replaying
requests against the same internal web client `music.youtube.com` itself
uses, authenticated with your own browser's session headers. This means:

- Google can change the internal API's shape, add stricter checks, or
  block this pattern outright, at any time, with no notice and no
  deprecation period this app would be warned about in advance.
- The captured browser session expires periodically and has to be
  recaptured manually (see [docs/ytmusic-auth.md](ytmusic-auth.md)).
- There is no official support channel if something breaks — fixes
  depend on the `ytmusicapi` project (or this app) catching up after the
  fact.

## No atomic "replace" on YouTube Music playlists

YouTube Music's playlist API offers no primitive to atomically swap one
entry for another, and `add_items` only ever appends to the end of a
playlist — there is no "insert at position". Two consequences:

- **Import** achieves correct ordering by creating the playlist and
  appending matched tracks in Spotify order from empty — order is
  established at creation time, not by inserting into an existing list.
- **Correct** has no single-call way to put a replacement directly into
  an existing entry's slot. It has to: add the replacement (which lands
  at the end) → confirm it's present → explicitly move it into the old
  entry's position → remove the old entry → confirm the end state. This
  is why a correction has intermediate states (`added`, `moved`,
  `old_removed`) rather than happening as one indivisible step, and why
  an interruption partway through is a recoverable, well-defined state
  rather than a corrupted one — see
  [docs/troubleshooting.md](troubleshooting.md#a-correction-is-stuck-in-added-or-moved).

## Local files on Spotify can't be matched

Spotify playlists can contain "local files" — tracks added from a user's
own computer rather than Spotify's catalogue. These carry little or no
reliable metadata (often no ISRC, sometimes incomplete title/artist
data) and have no canonical identity Spotify's API can give this app.
They are imported as whatever metadata is present and will typically end
up `unverified` or unmatched rather than confidently resolved.

## Podcasts are not handled

This tool is scoped to music tracks and playlists. Podcast episodes
appearing in a Spotify playlist or library are not recognised as a
distinct content type and are not matched, imported, or verified —
expect them to show up as unmatched or to be skipped entirely rather
than handled correctly.
