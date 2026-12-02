"""Comparison-only text normalisation.

Originals are always preserved on TrackMeta; everything here produces
values used solely for equality checks inside engine.py. Per
docs/matching-rules.md: Unicode NFKC, casefold, trim, collapse internal
whitespace. In the EXACT path punctuation, featured-artist tags and
version markers are never stripped ("Hey, Jude" vs "Hey Jude" stay distinct);
the loose path below is the approved exception.

One deliberate, user-approved, narrow exception: canonical_title() treats
"Title - Remix", "Title (Remix)" and "Title [Remix]" as the same title
(Spotify uses the dash style, YT Music the bracket styles). Only the
bracket kind and a spaced dash separator are affected; all other
punctuation is untouched.

Third, fourth, fifth and sixth user-approved relaxations (2026-11-17) apply
ONLY in the "loose" comparison path (loose_title / loose_artist_set, used by
engine.classify_pair rule 3 after the exact rules fail): remaster segments
are dropped (R1), featured artists in titles move to the artist set (R2),
punctuation is ignored (R3) and joint artist names are split (R4). Remaster
is no longer a version marker. canonical_title itself is unchanged.

Second user-approved exception: the phrase "Original Mix" is dropped from
titles before comparison ("Cherry Lipz - Original Mix" == "Cherry Lipz").
"""
from __future__ import annotations

import re
import unicodedata
from typing import FrozenSet, Iterable, Optional

_WHITESPACE_RE = re.compile(r"\s+")


def normalize_text(s: str) -> str:
    """NFKC-normalise, casefold, strip ends, collapse internal whitespace runs."""
    text = unicodedata.normalize("NFKC", s)
    text = text.casefold()
    text = _WHITESPACE_RE.sub(" ", text)
    return text.strip()


_SEGMENT_SEP_RE = re.compile(r"\s+[-\u2013\u2014]\s+")
_OPEN_PAREN_RE = re.compile(r"\(\s+")
_CLOSE_PAREN_RE = re.compile(r"\s+\)")


def canonical_title(title: str) -> str:
    """normalize_text plus bracket/dash-suffix equivalence, for title equality.

    "[x]" becomes "(x)", and each " - x" / " – x" / " — x" segment (dash with
    whitespace on both sides) becomes a parenthesised suffix: "a - b - c"
    -> "a (b) (c)". Unspaced hyphens ("Jay-Z") and all other punctuation
    are left alone.
    """
    text = normalize_text(title).replace("[", "(").replace("]", ")")
    head, *rest = _SEGMENT_SEP_RE.split(text)
    text = " ".join([head] + [f"({seg})" for seg in rest])
    text = _OPEN_PAREN_RE.sub("(", text)
    text = _CLOSE_PAREN_RE.sub(")", text)
    # "Original Mix" is ignored entirely (user rule): "X - Original Mix",
    # "X (Original Mix)" and "X" are the same title.
    text = _ORIGINAL_MIX_RE.sub("", text)
    text = _EMPTY_PARENS_RE.sub("", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


_ORIGINAL_MIX_RE = re.compile(r"(?<!\w)original mix(?!\w)")
_EMPTY_PARENS_RE = re.compile(r"\(\s*\)")

# For search queries: drop "Original Mix" together with its dash or brackets,
# keeping the rest of the title as written (original case/punctuation).
_ORIGINAL_MIX_QUERY_RE = re.compile(
    r"\s*[\(\[]\s*original\s+mix\s*[\)\]]"
    r"|\s+[-–—]\s+original\s+mix(?!\w)"
    r"|(?<!\w)original\s+mix(?!\w)",
    re.IGNORECASE,
)


_RM_TOK = r"(?:re-?master(?:ed)?|digital(?:ly)?|version|edition|\d{4})"
_RM_SEG = r"(?=[^)\]]*re-?master)" + _RM_TOK + r"(?:[\s,/-]+" + _RM_TOK + r")*"
_REMASTER_QUERY_RE = re.compile(
    r"\s*[\(\[]\s*" + _RM_SEG + r"\s*[\)\]]"
    r"|\s+[-\u2013\u2014]\s+(?=(?:" + _RM_TOK + r"[\s,/-]*)*re-?master)" + _RM_TOK
    + r"(?:[\s,/-]+" + _RM_TOK + r")*\s*(?=$|\s[-\u2013\u2014]\s)",
    re.IGNORECASE,
)


def _clean_query_title(title: str) -> str:
    clean = _ORIGINAL_MIX_QUERY_RE.sub("", title)
    clean = _REMASTER_QUERY_RE.sub("", clean)
    clean = _WHITESPACE_RE.sub(" ", clean).strip()
    return clean or title.strip()


def search_query(title: str, artists: Iterable[str]) -> str:
    """Search text for YT Music: title (minus "Original Mix") + artists."""
    return " ".join([_clean_query_title(title), *artists])


def video_search_query(title: str, artists: Iterable[str]) -> Optional[str]:
    """Second video-search text "{first artist} - {clean title}" (the usual
    YouTube title shape), or None when there are no artists."""
    artists = list(artists)
    if not artists:
        return None
    return f"{artists[0]} - {_clean_query_title(title)}"


def normalize_artists(artists: Iterable[str]) -> FrozenSet[str]:
    """Artist sets compare order-insensitively, content-exact (after normalisation)."""
    return frozenset(normalize_text(a) for a in artists)


# Version markers: phrase -> canonical marker name. Longer/more specific
# phrases are listed first so "radio edit" is tried before bare "edit".
_MARKER_PHRASES: tuple[tuple[str, str], ...] = (
    ("radio edit", "edit"),
    ("sped up", "sped_up"),
    ("remixed", "remix"),
    ("remix", "remix"),
    ("live", "live"),
    ("acoustic", "acoustic"),
    # "remaster" is deliberately NOT a version marker (user-approved 2026-11-17).
    ("demo", "demo"),
    ("instrumental", "instrumental"),
    ("karaoke", "karaoke"),
    ("cover", "cover"),
    ("extended", "edit"),
    ("edit", "edit"),
    ("slowed", "slowed"),
)


def version_markers(title: str) -> FrozenSet[str]:
    """Return the set of canonical version markers present in a normalised title.

    Matching is whole-word / whole-phrase via regex word boundaries, so
    "Delivered" does not hit "live" and "Love Me Live Forever" does (the
    word "live" legitimately appears and is treated as a marker hit).
    """
    normalized = normalize_text(title)
    found: set[str] = set()
    for phrase, marker in _MARKER_PHRASES:
        pattern = r"(?<!\w)" + re.escape(phrase) + r"(?!\w)"
        if re.search(pattern, normalized):
            found.add(marker)
    return frozenset(found)


_TITLE_SEP_RE = re.compile(r"\s+[-\u2013\u2014]\s+")
_VIDEO_SUFFIXES = (
    "official music video", "official video", "official audio", "official visualizer",
    "official visualiser", "music video", "lyric video", "visualizer", "visualiser",
    "lyrics", "lyric", "audio", "video", "hd", "hq", "4k", "mv", "m/v",
)
_VIDEO_SUFFIX_RE = re.compile(
    r"\s*[\(\[]\s*(?:" + "|".join(re.escape(x) for x in _VIDEO_SUFFIXES) + r")\s*[\)\]]\s*$",
    re.IGNORECASE,
)


def strip_video_suffixes(title: str) -> str:
    """Repeatedly strip trailing bracketed video-only suffixes (Official Video,
    Lyrics, HD ...) from a title. Real version markers are kept."""
    song = title.strip()
    while True:
        stripped = _VIDEO_SUFFIX_RE.sub("", song).strip()
        if stripped == song:
            return song
        song = stripped


def parse_video_title(title: str):
    """Split a YouTube video title "Artist - Song (Official Video)" into
    (artist_part, song_part), or None when there is no " - " separator.

    Splits on the FIRST spaced hyphen/en dash/em dash. Trailing bracketed
    video-only suffixes (official video, lyrics, HD ...) are stripped from the
    song part, repeatedly. Real version markers (remix, live, ...) are kept.
    """
    parts = _TITLE_SEP_RE.split(title.strip(), maxsplit=1)
    if len(parts) != 2:
        return None
    artist, song = parts[0].strip(), strip_video_suffixes(parts[1])
    if not artist or not song:
        return None
    return artist, song


_ARTIST_SPLIT_RE = re.compile(
    r"\s*,\s*|\s*&\s*|\s+x\s+|\s+and\s+|\s+feat\.\s+|\s+ft\.\s+|\s+featuring\s+",
    re.IGNORECASE,
)


def split_artist_credit(artist_part: str) -> FrozenSet[str]:
    """Split a title's artist credit on , & x and feat. ft. featuring and normalise."""
    return normalize_artists(p for p in _ARTIST_SPLIT_RE.split(artist_part) if p.strip())


# ---------------------------------------------------------------------------
# Loose comparison (user-approved 2026-11-17): R1 remaster, R2 feat, R3
# punctuation, R4 artist splitting. Used only by engine rule 3 "loose" path.
# ---------------------------------------------------------------------------
_PAREN_SEG_RE = re.compile(r"\(([^()]*)\)")
_RM_WORDS = {
    "remaster", "remastered", "re-master", "re-mastered",
    "digital", "digitally", "version", "edition",
}
_FEAT_BRACKET_RE = re.compile(r"\(\s*(?:feat\.?|ft\.?|featuring)\s+([^()]*)\)")
_FEAT_TRAIL_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+([^()]+)$")
_FEAT_NAME_SPLIT_RE = re.compile(r"\s*,\s*|\s*&\s*|\s+and\s+|\s+x\s+")
_JOINT_SPLIT_RE = re.compile(r"\s+&\s+|,\s+|\s+and\s+|\s+x\s+")
_APOSTROPHES = "'\u2019\u2018`"


def _is_remaster_segment(seg: str) -> bool:
    toks = re.findall(r"[\w-]+", seg)
    if not toks:
        return False
    has = False
    for t in toks:
        if t in _RM_WORDS:
            has = True
        elif not re.fullmatch(r"\d{4}", t):
            return False
    return has


def drop_remaster_segments(canon: str) -> str:
    """R1: drop parenthesised segments made only of remaster words/years."""
    text = _PAREN_SEG_RE.sub(lambda m: "" if _is_remaster_segment(m.group(1)) else m.group(0), canon)
    return _WHITESPACE_RE.sub(" ", text).strip()


def _split_feat_names(raw: str) -> list:
    return [n.strip() for n in _FEAT_NAME_SPLIT_RE.split(raw) if n.strip()]


def extract_feat(canon: str):
    """R2: return (base_title, featured_names) from a canonical title."""
    names: list = []

    def _take(m):
        names.extend(_split_feat_names(m.group(1)))
        return ""

    text = _FEAT_BRACKET_RE.sub(_take, canon)
    text = _FEAT_TRAIL_RE.sub(_take, text)
    return _WHITESPACE_RE.sub(" ", text).strip(), names


def strip_punct(text: str) -> str:
    """R3: remove apostrophes, turn other Unicode punctuation into spaces."""
    out = []
    for ch in text:
        if ch in _APOSTROPHES:
            continue
        out.append(" " if unicodedata.category(ch).startswith("P") else ch)
    return _WHITESPACE_RE.sub(" ", "".join(out)).strip()


def loose_title_parts(title: str, remaster=True, feat=True, punct=True):
    """canonical_title -> R1 -> R2 -> R3. Returns (loose_title, featured_names)."""
    text = canonical_title(title)
    if remaster:
        text = drop_remaster_segments(text)
    names: list = []
    if feat:
        text, names = extract_feat(text)
    if punct:
        text = strip_punct(text)
    return text, names


def loose_title(title: str, remaster=True, feat=True, punct=True) -> str:
    return loose_title_parts(title, remaster, feat, punct)[0]


# R5 (user-approved 2026-11-25): look-alike symbols in ARTIST names read as "a"
# ("Soul▲Craft" == "SoulΔCraft"). Artists only, loose path only.
_LOOKALIKE_TABLE = {ord(c): "a" for c in "\u25b2\u25b3\u0394\u03b4\u2206"}


def map_lookalikes(text: str) -> str:
    """R5: map ▲ △ Δ δ ∆ to "a" (call on already-normalised text)."""
    return text.translate(_LOOKALIKE_TABLE)


def loose_artist_set(names: Iterable[str], extra: Iterable[str] = (),
                     split=True, punct=True, lookalike=True) -> FrozenSet[str]:
    """R4 + R3 + R5 over credited names plus featured names (extra)."""
    out = set()
    for raw in list(names) + list(extra):
        text = normalize_text(raw)
        if lookalike:
            text = map_lookalikes(text)
        for part in (_JOINT_SPLIT_RE.split(text) if split else [text]):
            part = strip_punct(part) if punct else part.strip()
            if part:
                out.add(part)
    return frozenset(out)
