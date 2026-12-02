"""Tests for app.matching.engine.select_candidate."""
from __future__ import annotations

from app.matching.engine import select_candidate
from app.matching.models import Classification, TrackMeta


def tm(
    title: str,
    artists=("Artist",),
    album=None,
    duration_ms=None,
    isrc=None,
    source_id=None,
) -> TrackMeta:
    return TrackMeta(
        title=title,
        artists=tuple(artists),
        album=album,
        duration_ms=duration_ms,
        isrc=isrc,
        source_id=source_id,
    )


class TestEmptyCandidates:
    def test_empty_list_is_missing(self):
        source = tm("Song", ("Artist",))
        result = select_candidate(source, [])
        assert result.classification == Classification.MISSING
        assert result.selected is None
        assert result.ambiguous is False
        assert "no candidates found" in result.reason.lower()
        assert result.evaluations == ()


class TestSingleStrongMatch:
    def test_exactly_one_strong_among_mismatches_is_selected(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        good = tm("Song", ("Artist",), duration_ms=200500, source_id="v1")
        bad1 = tm("Song (Live)", ("Artist",), duration_ms=200000, source_id="v2")
        bad2 = tm("Totally Different", ("Someone Else",), source_id="v3")
        result = select_candidate(source, [bad1, good, bad2])
        assert result.selected == good
        assert result.selection_basis == "exact_metadata"
        assert result.classification == Classification.STRONG_MATCH
        assert result.ambiguous is False
        assert len(result.evaluations) == 3


class TestMultipleStrongMatches:
    def test_multiple_strong_candidates_selects_first(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        cand_a = tm("Song", ("Artist",), duration_ms=200500, source_id="v1")
        cand_b = tm("Song", ("Artist",), duration_ms=199800, source_id="v2")
        result = select_candidate(source, [cand_a, cand_b])
        assert result.ambiguous is False
        assert result.selected == cand_a
        assert result.selection_basis == "exact_metadata"
        assert result.classification == Classification.STRONG_MATCH
        assert "first in search order" in result.reason
        # all candidates still preserved for review
        assert [e.candidate.source_id for e in result.evaluations] == ["v1", "v2"]

    def test_first_strong_wins_regardless_of_preceding_mismatches(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        bad = tm("Song (Live)", ("Artist",), duration_ms=200000, source_id="v0")
        cand_a = tm("Song", ("Artist",), duration_ms=200500, source_id="v1")
        cand_b = tm("Song", ("Artist",), duration_ms=199800, source_id="v2")
        assert select_candidate(source, [bad, cand_b, cand_a]).selected == cand_b

    def test_verified_still_beats_earlier_strong(self):
        source = tm("Song", ("Artist",), duration_ms=200000, isrc="X1")
        strong = tm("Song", ("Artist",), duration_ms=200500, source_id="v1")
        verified = tm("Song", ("Artist",), duration_ms=200000, isrc="X1", source_id="v2")
        result = select_candidate(source, [strong, verified])
        assert result.selected == verified
        assert result.classification == Classification.VERIFIED


class TestDeduplication:
    def test_two_identical_video_ids_deduped_still_selected(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        cand = tm("Song", ("Artist",), duration_ms=200500, source_id="v1")
        cand_dup = tm("Song", ("Artist",), duration_ms=200500, source_id="v1")
        result = select_candidate(source, [cand, cand_dup])
        assert result.selected is not None
        assert result.selected.source_id == "v1"
        assert result.ambiguous is False
        assert result.classification == Classification.STRONG_MATCH
        # deduped: one evaluation, not two
        assert len(result.evaluations) == 1

    def test_duplicate_ids_do_not_create_false_ambiguity(self):
        # Same video id appearing twice must not be treated as "multiple
        # strong matches with different video ids".
        source = tm("Song", ("Artist",), duration_ms=200000)
        same_id_twice = [
            tm("Song", ("Artist",), duration_ms=200200, source_id="v1"),
            tm("Song", ("Artist",), duration_ms=200200, source_id="v1"),
        ]
        result = select_candidate(source, same_id_twice)
        assert result.ambiguous is False
        assert result.selected is not None


class TestOrderIndependence:
    def test_candidate_order_reversal_gives_same_selection(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        good = tm("Song", ("Artist",), duration_ms=200500, source_id="v1")
        bad1 = tm("Song (Live)", ("Artist",), duration_ms=200000, source_id="v2")
        bad2 = tm("Totally Different", ("Someone Else",), source_id="v3")
        forward = select_candidate(source, [bad1, good, bad2])
        backward = select_candidate(source, [bad2, good, bad1])
        assert forward.selected == backward.selected == good
        assert forward.selection_basis == backward.selection_basis
        assert forward.classification == backward.classification
        assert forward.ambiguous == backward.ambiguous is False

    def test_evaluations_preserve_input_order(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        a = tm("Song", ("Artist",), duration_ms=200500, source_id="v1")
        b = tm("Song (Live)", ("Artist",), duration_ms=200000, source_id="v2")
        result = select_candidate(source, [b, a])
        assert [e.candidate.source_id for e in result.evaluations] == ["v2", "v1"]


class TestVerifiedBeatsStrong:
    def test_verified_selected_over_coexisting_strong_match(self):
        source = tm("Song", ("Artist",), duration_ms=200000, isrc="USRC17607839")
        verified_cand = tm(
            "Song", ("Artist",), duration_ms=200200, isrc="USRC17607839", source_id="v1"
        )
        strong_cand = tm(
            "Different Title", ("Artist",), duration_ms=200000, source_id="v2"
        )
        # strong_cand won't actually classify as strong_match (title differs,
        # no artist overlap would be unverified) -- use a true metadata-only
        # strong match candidate instead, with no ISRC, matching title/artist.
        strong_cand2 = tm("Song", ("Artist",), duration_ms=200100, source_id="v3")
        result = select_candidate(source, [strong_cand2, verified_cand, strong_cand])
        assert result.selected == verified_cand
        assert result.selection_basis == "isrc"
        assert result.classification == Classification.VERIFIED
        assert result.ambiguous is False

    def test_multiple_verified_is_ambiguous(self):
        source = tm("Song", ("Artist",), duration_ms=200000, isrc="USRC17607839")
        v1 = tm("Song", ("Artist",), duration_ms=200100, isrc="USRC17607839", source_id="v1")
        v2 = tm("Song", ("Artist",), duration_ms=200200, isrc="USRC17607839", source_id="v2")
        result = select_candidate(source, [v1, v2])
        assert result.ambiguous is True
        assert result.selected is None


class TestNoneSelectable:
    def test_all_mismatches_no_selection_classification_unverified(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        bad1 = tm("Song (Live)", ("Artist",), duration_ms=200000, source_id="v1")
        bad2 = tm("Totally Different", ("Someone Else",), source_id="v2")
        result = select_candidate(source, [bad1, bad2])
        assert result.selected is None
        assert result.ambiguous is False
        assert result.classification == Classification.UNVERIFIED
        assert len(result.evaluations) == 2


class TestInvariants:
    def test_every_ambiguous_result_has_no_selection(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        cand_a = tm("Song", ("Artist",), duration_ms=200500, source_id="v1")
        cand_b = tm("Song", ("Artist",), duration_ms=199800, source_id="v2")
        scenarios = [
            select_candidate(source, []),
            select_candidate(source, [cand_a, cand_b]),
            select_candidate(source, [cand_a]),
        ]
        for result in scenarios:
            assert result.reason
            if result.ambiguous:
                assert result.selected is None

    def test_every_result_has_nonempty_reason(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        cand = tm("Song", ("Artist",), duration_ms=200500, source_id="v1")
        for result in (
            select_candidate(source, []),
            select_candidate(source, [cand]),
        ):
            assert isinstance(result.reason, str)
            assert len(result.reason) > 0
