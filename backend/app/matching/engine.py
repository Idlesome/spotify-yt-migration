"""Deterministic pairwise classification and candidate selection.

Pure functions only — no I/O, no network, no randomness, no fuzzy ratios.
Implements docs/matching-rules.md to the letter. Every MatchResult.reason
is a complete, human-readable sentence citing concrete evidence so a
reviewer never has to guess why a decision was made.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence

from .models import (
    CandidateEvaluation,
    Classification,
    MatchResult,
    SelectionResult,
    TrackMeta,
)
from .normalize import (
    canonical_title,
    loose_artist_set,
    loose_title,
    loose_title_parts,
    normalize_artists,
    normalize_text,
    parse_video_title,
    map_lookalikes,
    split_artist_credit,
    strip_video_suffixes,
    version_markers,
)


def _duration_delta(source: TrackMeta, candidate: TrackMeta) -> Optional[int]:
    if source.duration_ms is None or candidate.duration_ms is None:
        return None
    return abs(source.duration_ms - candidate.duration_ms)


def _isrc_comparison(source: TrackMeta, candidate: TrackMeta) -> str:
    if source.isrc and candidate.isrc:
        return "match" if source.isrc == candidate.isrc else "conflict"
    return "unavailable"


def _album_equal(source: TrackMeta, candidate: TrackMeta) -> Optional[bool]:
    if source.album is None or candidate.album is None:
        return None
    return normalize_text(source.album) == normalize_text(candidate.album)


def _base_evidence(source: TrackMeta, candidate: TrackMeta) -> Dict:
    title_equal = canonical_title(source.title) == canonical_title(candidate.title)
    artists_source = normalize_artists(source.artists)
    artists_candidate = normalize_artists(candidate.artists)
    artists_equal = artists_source == artists_candidate
    return {
        "title_equal": title_equal,
        "artists_equal": artists_equal,
        "isrc_comparison": _isrc_comparison(source, candidate),
        "duration_delta_ms": _duration_delta(source, candidate),
        "version_markers_source": sorted(version_markers(source.title)),
        "version_markers_candidate": sorted(version_markers(candidate.title)),
        "album_equal": _album_equal(source, candidate),
    }


_ALL_RELAX = ("remaster", "feat", "punctuation")


def _flags(disabled: str = ""):
    return dict(
        remaster=disabled != "remaster",
        feat=disabled != "feat",
        punct=disabled != "punctuation",
    )


def _loose_sets(source: TrackMeta, candidate: TrackMeta, disabled: str = ""):
    """Return (title_equal, S', C', F') for the loose path with one relaxation off."""
    f = _flags(disabled)
    split = disabled != "artist_split"
    st, sn = loose_title_parts(source.title, **f)
    ct, cn = loose_title_parts(candidate.title, **f)
    kw = dict(split=split, punct=f["punct"], lookalike=disabled != "lookalike")
    return (
        st == ct,
        loose_artist_set(source.artists, sn, **kw),
        loose_artist_set(candidate.artists, cn, **kw),
        loose_artist_set(source.artists[:1], **kw),
    )


def _loose_accept(source, candidate, disabled: str = ""):
    """None when no loose match, else True if the subset rule was needed."""
    t_eq, s, c, first = _loose_sets(source, candidate, disabled)
    if not t_eq:
        return None
    if s == c:
        return False
    if c and c < s and first <= c:
        return True
    return None


_LOOSE_ORDER = ("remaster", "feat", "punctuation", "artist_split", "lookalike", "artist_subset")


def _loose_relaxations(source, candidate, subset: bool) -> List[str]:
    needed = {
        r for r in ("remaster", "feat", "punctuation", "artist_split", "lookalike")
        if _loose_accept(source, candidate, r) is None
    }
    if subset:
        needed.add("artist_subset")
    return [r for r in _LOOSE_ORDER if r in needed]


def _loose_outcome(source, candidate, evidence, tol, relaxations, lead, album) -> MatchResult:
    evidence["loose_match"] = True
    evidence["relaxations"] = relaxations
    names = ", ".join(relaxations) if relaxations else "none"
    head = f"Loose match (relaxations needed: {names}) — {lead}"
    delta = evidence["duration_delta_ms"]
    if delta is None:
        return MatchResult(
            Classification.UNVERIFIED,
            head + "; duration is unavailable on at least one side — duration unavailable.",
            evidence,
        )
    if delta > tol:
        return MatchResult(
            Classification.MISMATCH,
            head + f"; duration differs by {delta / 1000:.1f}s — likely different version.",
            evidence,
        )
    return MatchResult(
        Classification.STRONG_MATCH,
        head + f"; duration delta {delta}ms is within the {tol}ms tolerance; "
        "no reliable ISRC on at least one side." + album,
        evidence,
    )


def _try_loose(source, candidate, evidence, tol, album) -> Optional[MatchResult]:
    subset = _loose_accept(source, candidate)
    if subset is None:
        return None
    relax = _loose_relaxations(source, candidate, subset)
    if subset:
        _, s, c, _f = _loose_sets(source, candidate)
        evidence["artist_subset"] = True
        evidence["missing_artists"] = sorted(s - c)
    lead = (
        f"titles ('{source.title}' vs '{candidate.title}') and artists are equal "
        "after the approved relaxations"
        + (" (YT credit is a subset of the Spotify credit)" if subset else "")
    )
    return _loose_outcome(source, candidate, evidence, tol, relax, lead, album)


def _video_loose(source, artist_part, song_part, disabled: str = "", _top=True):
    """Relaxations list when the loose video check passes, else None."""
    f = _flags(disabled)
    split = disabled != "artist_split"
    if loose_title(song_part, **f) != loose_title(source.title, **f):
        return None
    kw = dict(split=split, punct=f["punct"], lookalike=disabled != "lookalike")
    credit = loose_artist_set(split_artist_credit(artist_part), **kw)
    src = loose_artist_set(source.artists, **kw)
    first = loose_artist_set(source.artists[:1], **kw)
    if not (credit == src or (first and credit == first)):
        return None
    if not _top:
        return []
    needed = [
        r for r in ("remaster", "feat", "punctuation", "artist_split", "lookalike")
        if _video_loose(source, artist_part, song_part, r, False) is None
    ]
    return needed


# Rule 3i: uploader-channel rule (user-approved 2026-11-25).
_CHANNEL_SUFFIXES = (
    (" - topic", "- Topic"), (" official channel", "Official Channel"),
    (" official", "Official"), ("vevo", "VEVO"), (" music", "Music"),
)


def _channel_core(channel: str):
    """(core, stripped_suffix_label_or_None) after stripping exactly one suffix."""
    text = normalize_text(channel)
    for suffix, label in _CHANNEL_SUFFIXES:
        if text.endswith(suffix):
            return text[: -len(suffix)].strip(), label
    return text, None


def _channel_matches(core: str, vevo: bool, first: str) -> Optional[bool]:
    """None = no match, else True when the look-alike mapping was needed."""
    def eq(a, b):
        return a == b or (vevo and "".join(a.split()) == "".join(b.split()))
    if eq(core, first):
        return False
    if eq(map_lookalikes(core), map_lookalikes(first)):
        return True
    return None


def _try_channel(source, candidate, evidence, tol) -> Optional[MatchResult]:
    """Rule 3i: song-only video title uploaded by the source's first artist's channel.
    Videos only (no album): a catalog song's credit is an artist, not a channel,
    so "Foo Music" / "FooVEVO" must not be shortened to "Foo" there."""
    if not source.artists or len(candidate.artists) != 1 or candidate.album:
        return None
    stripped = strip_video_suffixes(candidate.title)
    relax: List[str] = []
    if canonical_title(stripped) != canonical_title(source.title):
        # R2 (featured artist in title) is deliberately NOT used here: a
        # "(feat. X)" title on the source artist's own channel would otherwise
        # match a source that credits X (see test_plasticworld_not_matched).
        no_feat = dict(feat=False)
        if loose_title(stripped, **no_feat) != loose_title(source.title, **no_feat):
            return None
        relax = [
            r for r in ("remaster", "punctuation")
            if loose_title(stripped, **{**_flags(r), **no_feat})
            != loose_title(source.title, **{**_flags(r), **no_feat})
        ]
    core, label = _channel_core(candidate.artists[0])
    if not core:
        return None
    look = _channel_matches(core, label == "VEVO", normalize_text(source.artists[0]))
    if look is None:
        return None
    if look:
        relax.append("lookalike")
    evidence["channel_match"] = True
    if label:
        evidence["channel_suffix"] = label
    if relax:
        evidence["loose_match"] = True
        evidence["relaxations"] = relax
    delta = evidence["duration_delta_ms"]
    lead = (
        f"YouTube video title '{candidate.title}' matches source title"
        + (f" (loose; relaxations needed: {', '.join(relax)})" if relax else "")
        + f" and uploader channel '{candidate.artists[0]}' is the source's first artist"
    )
    if delta is None:
        return MatchResult(Classification.UNVERIFIED,
                           lead + "; duration is unavailable on at least one side — duration unavailable.",
                           evidence)
    if delta > tol:
        return MatchResult(Classification.MISMATCH,
                           lead + f"; duration differs by {delta / 1000:.1f}s — likely different version / video intro.",
                           evidence)
    return MatchResult(Classification.STRONG_MATCH,
                       lead + f"; duration delta {delta}ms is within the {tol}ms tolerance; "
                       "no reliable ISRC on the YouTube side.", evidence)


def classify_pair(
    source: TrackMeta,
    candidate: TrackMeta,
    duration_tolerance_ms: int = 3000,
) -> MatchResult:
    """Classify a single (source, candidate) pair per the ordered rules in
    docs/matching-rules.md, section "Pairwise classification"."""
    evidence = _base_evidence(source, candidate)
    title_equal = evidence["title_equal"]
    artists_equal = evidence["artists_equal"]
    delta = evidence["duration_delta_ms"]
    isrc_cmp = evidence["isrc_comparison"]
    markers_source = frozenset(evidence["version_markers_source"])
    markers_candidate = frozenset(evidence["version_markers_candidate"])
    album_equal = evidence["album_equal"]

    def album_suffix() -> str:
        if album_equal is None:
            return ""
        if album_equal:
            return " Albums match."
        return " Albums differ (not conclusive on its own)."

    # Rule 1: both ISRCs present and equal.
    if isrc_cmp == "match":
        if delta is not None and delta <= duration_tolerance_ms and title_equal:
            reason = (
                f"ISRC match ({source.isrc}); titles match and duration delta "
                f"{delta}ms is within the {duration_tolerance_ms}ms tolerance."
                + album_suffix()
            )
            return MatchResult(Classification.VERIFIED, reason, evidence)
        conflicts = []
        if delta is None:
            conflicts.append("duration is unavailable on one side")
        elif delta > duration_tolerance_ms:
            conflicts.append(
                f"duration delta {delta}ms exceeds the {duration_tolerance_ms}ms tolerance"
            )
        if not title_equal:
            conflicts.append(
                f"titles differ ('{source.title}' vs '{candidate.title}')"
            )
        reason = (
            f"ISRC matches ({source.isrc}) but metadata conflicts — "
            + "; ".join(conflicts)
            + " — review."
        )
        return MatchResult(Classification.UNVERIFIED, reason, evidence)

    # Rule 2: both ISRCs present, different.
    if isrc_cmp == "conflict":
        reason = (
            f"Conflicting ISRC: source has {source.isrc}, candidate has "
            f"{candidate.isrc}. Remasters and re-releases can carry different "
            "ISRCs for audibly identical audio, so this is flagged for human "
            "review rather than treated as proof of a different recording."
        )
        return MatchResult(Classification.MISMATCH, reason, evidence)

    # Rule 3: ISRC unavailable on at least one side.
    assert isrc_cmp == "unavailable"

    if title_equal and artists_equal:
        if delta is not None and delta <= duration_tolerance_ms:
            reason = (
                "Titles and artist sets match exactly; duration delta "
                f"{delta}ms is within the {duration_tolerance_ms}ms tolerance; "
                "no reliable ISRC on at least one side." + album_suffix()
            )
            return MatchResult(Classification.STRONG_MATCH, reason, evidence)
        if delta is None:
            reason = (
                "Titles and artist sets match exactly, but duration is "
                "unavailable on at least one side — duration unavailable."
            )
            return MatchResult(Classification.UNVERIFIED, reason, evidence)
        delta_s = delta / 1000
        reason = (
            f"Titles and artist sets match exactly, but duration differs by "
            f"{delta_s:.1f}s — likely different version."
        )
        return MatchResult(Classification.MISMATCH, reason, evidence)

    if title_equal and not artists_equal:
        src_set = normalize_artists(source.artists)
        cand_set = normalize_artists(candidate.artists)
        first_set = normalize_artists(source.artists[:1])
        if cand_set and cand_set < src_set and first_set <= cand_set:
            # Rule 3d': YT credits a proper subset of Spotify's artists and
            # keeps Spotify's first/primary artist.
            missing = [
                a for a in source.artists if normalize_artists((a,)) - cand_set
            ]
            lead = (
                "Titles match exactly and the YT artist credit is a subset of "
                f"the Spotify credit (Spotify artists missing on YT: {', '.join(missing)}); "
            )
            if delta is None:
                reason = lead + "credit subset, but duration is unavailable on at least one side — duration unavailable."
                return MatchResult(Classification.UNVERIFIED, reason, evidence)
            if delta > duration_tolerance_ms:
                reason = (
                    lead + f"credit subset, but duration differs by {delta / 1000:.1f}s "
                    "— likely different version."
                )
                return MatchResult(Classification.MISMATCH, reason, evidence)
            evidence["artist_subset"] = True
            evidence["missing_artists"] = missing
            reason = (
                lead + f"duration delta {delta}ms is within the "
                f"{duration_tolerance_ms}ms tolerance; no reliable ISRC on at "
                "least one side." + album_suffix()
            )
            return MatchResult(Classification.STRONG_MATCH, reason, evidence)
        loose = _try_loose(source, candidate, evidence, duration_tolerance_ms, album_suffix())
        if loose is not None:
            return loose
        channel = _try_channel(source, candidate, evidence, duration_tolerance_ms)
        if channel is not None:
            return channel
        reason = (
            "Titles match exactly, but credited artist sets differ: "
            f"source={sorted(normalize_artists(source.artists))} vs "
            f"candidate={sorted(normalize_artists(candidate.artists))} — artist mismatch."
        )
        return MatchResult(Classification.MISMATCH, reason, evidence)

    # Titles differ. Loose path (approved relaxations), then the video rule.
    loose = _try_loose(source, candidate, evidence, duration_tolerance_ms, album_suffix())
    if loose is not None:
        return loose

    parsed = parse_video_title(candidate.title)
    if parsed is not None:
        artist_part, song_part = parsed
        credit = split_artist_credit(artist_part)
        src_artists = normalize_artists(source.artists)
        first = normalize_artists(source.artists[:1])
        exact_ok = (
            canonical_title(song_part) == canonical_title(source.title)
            and (credit == src_artists or (first and credit == first))
        )
        relax = None
        if not exact_ok:
            relax = _video_loose(source, artist_part, song_part)
        if exact_ok or relax is not None:
            evidence["video_title_match"] = True
            if relax is not None:
                evidence["loose_match"] = True
                evidence["relaxations"] = relax
            pattern = f"{artist_part} - {song_part}"
            if relax is not None:
                pattern += f" (loose; relaxations needed: {', '.join(relax) or 'none'})"
            if delta is None:
                reason = (
                    f"YouTube video title matches '{pattern}' pattern, but duration is "
                    "unavailable on at least one side — duration unavailable."
                )
                return MatchResult(Classification.UNVERIFIED, reason, evidence)
            if delta <= duration_tolerance_ms:
                reason = (
                    f"YouTube video title matches '{pattern}' pattern; duration delta "
                    f"{delta}ms is within the {duration_tolerance_ms}ms tolerance; "
                    "no reliable ISRC on the YouTube side."
                )
                return MatchResult(Classification.STRONG_MATCH, reason, evidence)
            reason = (
                f"YouTube video title matches '{pattern}' pattern, but duration differs "
                f"by {delta / 1000:.1f}s — likely different version / video intro."
            )
            return MatchResult(Classification.MISMATCH, reason, evidence)

    channel = _try_channel(source, candidate, evidence, duration_tolerance_ms)
    if channel is not None:
        return channel

    only_source_markers = markers_source - markers_candidate
    only_candidate_markers = markers_candidate - markers_source
    if only_source_markers or only_candidate_markers:
        parts = []
        if only_source_markers:
            parts.append(f"source has {sorted(only_source_markers)}")
        if only_candidate_markers:
            parts.append(f"candidate has {sorted(only_candidate_markers)}")
        reason = (
            "Titles differ only by a version marker (" + "; ".join(parts) + ") "
            f"— '{source.title}' vs '{candidate.title}' — different version."
        )
        return MatchResult(Classification.MISMATCH, reason, evidence)

    if artists_equal or (normalize_artists(source.artists) & normalize_artists(candidate.artists)):
        reason = (
            f"Titles differ ('{source.title}' vs '{candidate.title}') and do not "
            "differ only by a version marker, but artists overlap — title mismatch."
        )
        return MatchResult(Classification.MISMATCH, reason, evidence)

    reason = (
        f"Titles differ ('{source.title}' vs '{candidate.title}') and artist sets "
        "have no overlap — a completely different title/artist pair is not "
        "evidence of anything — insufficient evidence."
    )
    return MatchResult(Classification.UNVERIFIED, reason, evidence)


def _dedupe_by_source_id(candidates: Sequence[TrackMeta]) -> List[TrackMeta]:
    """Collapse candidates sharing a source_id (video id) to one entry each,
    preserving the position of each id's first occurrence."""
    seen: set = set()
    result: List[TrackMeta] = []
    for c in candidates:
        key = c.source_id
        if key is not None and key in seen:
            continue
        if key is not None:
            seen.add(key)
        result.append(c)
    return result


def select_candidate(
    source: TrackMeta,
    candidates: Sequence[TrackMeta],
    duration_tolerance_ms: int = 3000,
) -> SelectionResult:
    """Evaluate every (deduplicated) candidate and select at most one,
    per docs/matching-rules.md, section "Candidate selection"."""
    if not candidates:
        return SelectionResult(
            selected=None,
            selection_basis=None,
            classification=Classification.MISSING,
            ambiguous=False,
            reason="No candidates found.",
            evaluations=(),
        )

    deduped = _dedupe_by_source_id(candidates)
    evaluations = tuple(
        CandidateEvaluation(candidate=c, result=classify_pair(source, c, duration_tolerance_ms))
        for c in deduped
    )

    verified = [e for e in evaluations if e.result.classification == Classification.VERIFIED]
    strong = [e for e in evaluations if e.result.classification == Classification.STRONG_MATCH]

    if len(verified) == 1:
        e = verified[0]
        return SelectionResult(
            selected=e.candidate,
            selection_basis="isrc",
            classification=Classification.VERIFIED,
            ambiguous=False,
            reason=f"Exactly one verified candidate found: {e.result.reason}",
            evaluations=evaluations,
        )

    if len(verified) > 1:
        ids = sorted({e.candidate.source_id for e in verified})
        return SelectionResult(
            selected=None,
            selection_basis=None,
            classification=Classification.UNVERIFIED,
            ambiguous=True,
            reason=(
                f"Multiple verified candidates found ({len(verified)}, video ids "
                f"{ids}) — ambiguous, manual selection required."
            ),
            evaluations=evaluations,
        )

    # No verified candidates past this point.
    if strong:
        # Multiple strong matches: take the first in search order.
        e = strong[0]
        if len(strong) == 1:
            reason = f"No verified candidates; exactly one strong match found: {e.result.reason}"
        else:
            reason = (
                f"No verified candidates; {len(strong)} strong matches found, first in "
                f"search order chosen ({e.candidate.source_id}): {e.result.reason}"
            )
        return SelectionResult(
            selected=e.candidate,
            selection_basis="exact_metadata",
            classification=Classification.STRONG_MATCH,
            ambiguous=False,
            reason=reason,
            evaluations=evaluations,
        )

    # Zero verified, zero strong.
    informative = [
        e
        for e in evaluations
        if e.result.classification in (Classification.UNVERIFIED, Classification.MISMATCH)
    ]
    if informative:
        return SelectionResult(
            selected=None,
            selection_basis=None,
            classification=Classification.UNVERIFIED,
            ambiguous=False,
            reason=(
                f"No verified or strong-match candidates among {len(evaluations)} evaluated "
                "— unverified, review candidates manually."
            ),
            evaluations=evaluations,
        )

    return SelectionResult(
        selected=None,
        selection_basis=None,
        classification=Classification.MISSING,
        ambiguous=False,
        reason="No candidates found.",
        evaluations=evaluations,
    )
