"""Matching engine data model.

The engine is pure: it knows nothing about Spotify or YouTube Music. It
receives TrackMeta values and returns structured, explainable results.
No fuzzy matching, no similarity scoring, no AI. Every decision is a
deterministic rule with a human-readable reason.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional, Sequence, Tuple


class Classification(str, Enum):
    VERIFIED = "verified"            # matching ISRC, no contradictory metadata
    STRONG_MATCH = "strong_match"    # exact title + exact credited artists + compatible duration, no reliable ISRC
    MISMATCH = "mismatch"            # conflicting ISRC or meaningful title/artist/version difference
    UNVERIFIED = "unverified"        # insufficient evidence either way
    MISSING = "missing"              # no corresponding entry at all


@dataclass(frozen=True)
class TrackMeta:
    """Normalisation-agnostic track metadata. Store ORIGINAL values here;
    the engine normalises internally for comparison only."""
    title: str
    artists: Tuple[str, ...]
    album: Optional[str] = None
    duration_ms: Optional[int] = None
    isrc: Optional[str] = None
    source_id: Optional[str] = None  # Spotify track id / YT video id

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "artists": list(self.artists),
            "album": self.album,
            "duration_ms": self.duration_ms,
            "isrc": self.isrc,
            "source_id": self.source_id,
        }


@dataclass(frozen=True)
class MatchResult:
    classification: Classification
    reason: str                      # human-readable explanation, always set
    evidence: dict = field(default_factory=dict)  # JSON-safe structured detail

    def to_dict(self) -> dict:
        return {
            "classification": self.classification.value,
            "reason": self.reason,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class CandidateEvaluation:
    candidate: TrackMeta
    result: MatchResult

    def to_dict(self) -> dict:
        return {"candidate": self.candidate.to_dict(), "result": self.result.to_dict()}


@dataclass(frozen=True)
class SelectionResult:
    """Outcome of evaluating a list of search candidates against a source track.

    selected is set ONLY when exactly one candidate is unambiguously the best
    permissible choice under the rules in engine.select_candidate. Ambiguity
    always yields selected=None with ambiguous=True; callers must route that
    to manual review, never auto-pick.
    """
    selected: Optional[TrackMeta]
    selection_basis: Optional[str]   # e.g. "isrc", "exact_metadata"
    classification: Classification   # classification of the selected pair (or UNVERIFIED/MISSING)
    ambiguous: bool
    reason: str
    evaluations: Tuple[CandidateEvaluation, ...] = ()

    def to_dict(self) -> dict:
        return {
            "selected": self.selected.to_dict() if self.selected else None,
            "selection_basis": self.selection_basis,
            "classification": self.classification.value,
            "ambiguous": self.ambiguous,
            "reason": self.reason,
            "evaluations": [e.to_dict() for e in self.evaluations],
        }
