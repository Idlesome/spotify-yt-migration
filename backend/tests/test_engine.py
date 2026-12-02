"""Tests for app.matching.engine.classify_pair."""
from __future__ import annotations

import unicodedata

import pytest

from app.matching.engine import classify_pair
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


class TestReasonAlwaysPresent:
    def test_all_classifications_produce_nonempty_reason(self):
        pairs = [
            (tm("Hey Jude", ("The Beatles",), duration_ms=431000, isrc="A"),
             tm("Hey Jude", ("The Beatles",), duration_ms=431000, isrc="A")),
            (tm("Hey Jude", ("The Beatles",), isrc="A"),
             tm("Hey Jude", ("The Beatles",), isrc="B")),
            (tm("Hey Jude", ("The Beatles",), duration_ms=431000),
             tm("Hey Jude", ("The Beatles",), duration_ms=431500)),
            (tm("Hey Jude", ("The Beatles",), duration_ms=431000),
             tm("Hey Jude", ("The Beatles",), duration_ms=500000)),
            (tm("Hey Jude", ("The Beatles",), duration_ms=431000),
             tm("Hey Jude", ("The Beatles",))),
            (tm("Hey Jude", ("The Beatles",)), tm("Hey Jude", ("Wings",))),
            (tm("Song", ("Artist",)), tm("Song (Live)", ("Artist",))),
            (tm("Song A", ("Artist X",)), tm("Song B", ("Artist Y",))),
        ]
        for source, candidate in pairs:
            result = classify_pair(source, candidate)
            assert result.reason, f"empty reason for {source!r} vs {candidate!r}"
            assert isinstance(result.reason, str)


class TestOriginalMix:
    def test_original_mix_suffix_is_strong_match(self):
        source = tm("Cherry Lipz - Original Mix", ("Artist",), duration_ms=300000)
        candidate = tm("Cherry Lipz", ("Artist",), duration_ms=300500)
        result = classify_pair(source, candidate)
        assert result.classification == Classification.STRONG_MATCH
        assert result.evidence["title_equal"] is True

    def test_original_mix_in_video_title_pattern(self):
        source = tm("Cherry Lipz - Original Mix", ("Artist",), duration_ms=300000)
        candidate = tm("Artist - Cherry Lipz (Official Video)", ("Uploader",), duration_ms=300500)
        result = classify_pair(source, candidate)
        assert result.classification == Classification.STRONG_MATCH
        assert result.evidence.get("video_title_match") is True


class TestExactMatches:
    def test_exact_title_and_artist_strong_match(self):
        source = tm("Hey Jude", ("The Beatles",), duration_ms=431000)
        candidate = tm("Hey Jude", ("The Beatles",), duration_ms=432000)
        result = classify_pair(source, candidate)
        assert result.classification == Classification.STRONG_MATCH
        assert result.evidence["title_equal"] is True
        assert result.evidence["artists_equal"] is True

    def test_different_capitalisation_still_matches(self):
        source = tm("Hey Jude", ("The Beatles",), duration_ms=431000)
        candidate = tm("HEY JUDE", ("THE BEATLES",), duration_ms=431000)
        result = classify_pair(source, candidate)
        assert result.classification == Classification.STRONG_MATCH

    def test_leading_trailing_whitespace_still_matches(self):
        source = tm("Hey Jude", ("The Beatles",), duration_ms=431000)
        candidate = tm("  Hey Jude  ", ("  The Beatles  ",), duration_ms=431000)
        result = classify_pair(source, candidate)
        assert result.classification == Classification.STRONG_MATCH

    def test_unicode_nfc_vs_nfd_still_matches(self):
        nfc_name = unicodedata.normalize("NFC", "Beyoncé")
        nfd_name = unicodedata.normalize("NFD", "Beyoncé")
        assert nfc_name != nfd_name
        source = tm("Halo", (nfc_name,), duration_ms=215000)
        candidate = tm("Halo", (nfd_name,), duration_ms=215000)
        result = classify_pair(source, candidate)
        assert result.classification == Classification.STRONG_MATCH

    def test_full_width_characters_still_match(self):
        source = tm("Hey Jude", ("The Beatles",), duration_ms=431000)
        candidate = tm("Ｈｅｙ　Ｊｕｄｅ", ("The Beatles",), duration_ms=431000)
        result = classify_pair(source, candidate)
        assert result.classification == Classification.STRONG_MATCH

    def test_multiple_artists_different_order_equal_as_sets(self):
        source = tm("Song", ("Artist A", "Artist B"), duration_ms=200000)
        candidate = tm("Song", ("Artist B", "Artist A"), duration_ms=200000)
        result = classify_pair(source, candidate)
        assert result.classification == Classification.STRONG_MATCH
        assert result.evidence["artists_equal"] is True


class TestPunctuationMustNotMatch:
    def test_comma_difference_is_not_title_equal(self):
        source = tm("Hey, Jude", ("The Beatles",))
        candidate = tm("Hey Jude", ("The Beatles",))
        result = classify_pair(source, candidate)
        # Exact comparison still distinguishes them; loose path (R3) accepts.
        assert result.evidence["title_equal"] is False
        assert result.evidence["loose_match"] is True
        assert "punctuation" in result.evidence["relaxations"]


class TestFeaturedArtistInTitle:
    def test_feat_present_on_one_side_only_uses_loose_subset(self):
        # Approved R2: feat name joins the Spotify artist set, so YT's credit
        # is a subset keeping the primary artist (loose artist_subset).
        source = tm("Song (feat. Drake)", ("Artist",), duration_ms=200000)
        candidate = tm("Song", ("Artist",), duration_ms=200000)
        result = classify_pair(source, candidate)
        assert result.classification == Classification.STRONG_MATCH
        assert result.evidence["title_equal"] is False
        assert "feat" in result.evidence["relaxations"]
        assert "artist_subset" in result.evidence["relaxations"]


class TestISRC:
    def test_different_isrcs_is_mismatch_with_remaster_caveat(self):
        source = tm("Song", ("Artist",), isrc="USRC17607839")
        candidate = tm("Song", ("Artist",), isrc="USRC17607840")
        result = classify_pair(source, candidate)
        assert result.classification == Classification.MISMATCH
        assert result.evidence["isrc_comparison"] == "conflict"
        assert "remaster" in result.reason.lower()
        assert "USRC17607839" in result.reason
        assert "USRC17607840" in result.reason

    def test_matching_isrc_with_compatible_metadata_is_verified(self):
        source = tm("Song", ("Artist",), duration_ms=200000, isrc="USRC17607839")
        candidate = tm("Song", ("Artist",), duration_ms=201000, isrc="USRC17607839")
        result = classify_pair(source, candidate)
        assert result.classification == Classification.VERIFIED
        assert result.evidence["isrc_comparison"] == "match"

    def test_matching_isrc_but_duration_conflict_is_unverified(self):
        source = tm("Song", ("Artist",), duration_ms=200000, isrc="USRC17607839")
        candidate = tm("Song", ("Artist",), duration_ms=260000, isrc="USRC17607839")
        result = classify_pair(source, candidate)
        assert result.classification == Classification.UNVERIFIED
        assert "review" in result.reason.lower()

    def test_matching_isrc_but_title_conflict_is_unverified(self):
        source = tm("Song", ("Artist",), duration_ms=200000, isrc="USRC17607839")
        candidate = tm("Totally Different", ("Artist",), duration_ms=200000, isrc="USRC17607839")
        result = classify_pair(source, candidate)
        assert result.classification == Classification.UNVERIFIED

    def test_missing_isrc_on_one_side_falls_through_to_metadata_rules(self):
        source = tm("Song", ("Artist",), duration_ms=200000, isrc="USRC17607839")
        candidate = tm("Song", ("Artist",), duration_ms=200500, isrc=None)
        result = classify_pair(source, candidate)
        assert result.evidence["isrc_comparison"] == "unavailable"
        assert result.classification == Classification.STRONG_MATCH

    def test_missing_isrc_both_sides_falls_through_to_metadata_rules(self):
        source = tm("Song", ("Artist",), duration_ms=200000, isrc=None)
        candidate = tm("Song", ("Artist",), duration_ms=200500, isrc=None)
        result = classify_pair(source, candidate)
        assert result.evidence["isrc_comparison"] == "unavailable"
        assert result.classification == Classification.STRONG_MATCH


class TestVersionMarkerDifferences:
    @pytest.mark.parametrize(
        "candidate_title",
        ["Song (Live)", "Song (Remix)", "Song (Acoustic)", "Song (Remastered 2021) (Live)"],
    )
    def test_version_marker_only_on_candidate_is_mismatch(self, candidate_title):
        source = tm("Song", ("Artist",))
        candidate = tm(candidate_title, ("Artist",))
        result = classify_pair(source, candidate)
        assert result.classification == Classification.MISMATCH
        assert "different version" in result.reason.lower()

    def test_version_marker_only_on_source_is_mismatch(self):
        source = tm("Song (Live)", ("Artist",))
        candidate = tm("Song", ("Artist",))
        result = classify_pair(source, candidate)
        assert result.classification == Classification.MISMATCH
        assert "different version" in result.reason.lower()


class TestSimilarTitleDifferentArtist:
    def test_different_title_and_no_artist_overlap_is_unverified(self):
        source = tm("Song A", ("Artist X",))
        candidate = tm("Song B", ("Artist Y",))
        result = classify_pair(source, candidate)
        assert result.classification == Classification.UNVERIFIED


class TestDurationTolerance:
    def test_within_3s_tolerance_is_strong_match(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        candidate = tm("Song", ("Artist",), duration_ms=202000)  # 2s delta
        result = classify_pair(source, candidate)
        assert result.classification == Classification.STRONG_MATCH

    def test_exactly_at_tolerance_boundary_is_strong_match(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        candidate = tm("Song", ("Artist",), duration_ms=203000)  # exactly 3s
        result = classify_pair(source, candidate)
        assert result.classification == Classification.STRONG_MATCH

    def test_outside_3s_tolerance_is_mismatch(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        candidate = tm("Song", ("Artist",), duration_ms=210000)  # 10s delta
        result = classify_pair(source, candidate)
        assert result.classification == Classification.MISMATCH
        assert "duration differs" in result.reason.lower()

    def test_custom_tolerance_is_respected(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        candidate = tm("Song", ("Artist",), duration_ms=205000)  # 5s delta
        result = classify_pair(source, candidate, duration_tolerance_ms=6000)
        assert result.classification == Classification.STRONG_MATCH

    def test_one_duration_missing_is_unverified(self):
        source = tm("Song", ("Artist",), duration_ms=200000)
        candidate = tm("Song", ("Artist",), duration_ms=None)
        result = classify_pair(source, candidate)
        assert result.classification == Classification.UNVERIFIED
        assert "duration unavailable" in result.reason.lower()


class TestEvidenceShape:
    def test_evidence_contains_required_keys(self):
        source = tm("Song", ("Artist",), duration_ms=200000, album="Album")
        candidate = tm("Song", ("Artist",), duration_ms=200000, album="Album")
        result = classify_pair(source, candidate)
        for key in (
            "title_equal",
            "artists_equal",
            "isrc_comparison",
            "duration_delta_ms",
            "version_markers_source",
            "version_markers_candidate",
            "album_equal",
        ):
            assert key in result.evidence

    def test_album_equality_recorded_but_does_not_override_strong_match(self):
        source = tm("Song", ("Artist",), duration_ms=200000, album="Album A")
        candidate = tm("Song", ("Artist",), duration_ms=200000, album="Album B")
        result = classify_pair(source, candidate)
        assert result.evidence["album_equal"] is False
        assert result.classification == Classification.STRONG_MATCH

    def test_album_equal_is_none_when_album_missing_on_a_side(self):
        source = tm("Song", ("Artist",), duration_ms=200000, album=None)
        candidate = tm("Song", ("Artist",), duration_ms=200000, album="Album B")
        result = classify_pair(source, candidate)
        assert result.evidence["album_equal"] is None


class TestDashParenEquivalence:
    def test_dash_vs_paren_classifies_like_identical_title(self):
        src = tm("Breaking Down (Remix)", ("A",), duration_ms=200000)
        same = tm("Breaking Down (Remix)", ("A",), duration_ms=200500)
        dash = tm("Breaking Down - Remix", ("A",), duration_ms=200500)
        r_same = classify_pair(src, same)
        r_dash = classify_pair(src, dash)
        assert r_dash.classification == r_same.classification == Classification.STRONG_MATCH
        assert r_dash.evidence["title_equal"] is True
        assert r_dash.evidence["version_markers_source"] == r_dash.evidence["version_markers_candidate"]

    def test_dash_remix_vs_plain_still_mismatch(self):
        r = classify_pair(
            tm("Breaking Down - Remix", ("A",), duration_ms=200000),
            tm("Breaking Down", ("A",), duration_ms=200000),
        )
        assert r.classification == Classification.MISMATCH

    def test_live_vs_remix_still_mismatch(self):
        r = classify_pair(
            tm("Song - Live", ("A",), duration_ms=200000),
            tm("Song (Remix)", ("A",), duration_ms=200000),
        )
        assert r.classification == Classification.MISMATCH


class TestYouTubeVideoTitleRule:
    SRC = dict(duration_ms=200000)

    def src(self, artists=("Artist",), title="Song"):
        return tm(title, artists, duration_ms=200000)

    def vid(self, title, dur=200500, artists=("SomeChannel",)):
        return tm(title, artists, duration_ms=dur, source_id="v1")

    def test_official_video_strong(self):
        r = classify_pair(self.src(), self.vid("Artist - Song (Official Video)"))
        assert r.classification == Classification.STRONG_MATCH
        assert r.reason.startswith("YouTube video title matches")
        assert r.evidence["video_title_match"] is True

    def test_lyrics_strong(self):
        r = classify_pair(self.src(), self.vid("Artist - Song (Lyrics)"))
        assert r.classification == Classification.STRONG_MATCH

    def test_multiple_suffixes_and_brackets(self):
        r = classify_pair(self.src(), self.vid("Artist – Song [Official Audio] (HD)"))
        assert r.classification == Classification.STRONG_MATCH

    def test_ampersand_artists(self):
        r = classify_pair(self.src(("A", "B")), self.vid("A & B - Song (Official Video)"))
        assert r.classification == Classification.STRONG_MATCH

    def test_first_artist_only(self):
        r = classify_pair(self.src(("A", "B")), self.vid("A - Song"))
        assert r.classification == Classification.STRONG_MATCH

    def test_live_not_strong(self):
        r = classify_pair(self.src(), self.vid("Artist - Song (Live)"))
        assert r.classification != Classification.STRONG_MATCH

    def test_wrong_artist_not_strong(self):
        r = classify_pair(self.src(), self.vid("Other - Song (Official Video)"))
        assert r.classification != Classification.STRONG_MATCH

    def test_duration_out_of_tolerance_mismatch(self):
        r = classify_pair(self.src(), self.vid("Artist - Song", dur=230000))
        assert r.classification == Classification.MISMATCH

    def test_duration_unavailable_unverified(self):
        r = classify_pair(self.src(), self.vid("Artist - Song", dur=None))
        assert r.classification == Classification.UNVERIFIED

    def test_no_separator_falls_through(self):
        r = classify_pair(self.src(), self.vid("Artist Song (Official Video)"))
        assert r.classification != Classification.STRONG_MATCH
        assert "video_title_match" not in r.evidence


class TestCreditSubset:
    def test_horse_with_no_name(self):
        r = classify_pair(
            tm("A Horse with No Name", ("America", "George Martin"), duration_ms=252239),
            tm("A Horse with No Name", ("America",), duration_ms=253000),
        )
        assert r.classification == Classification.STRONG_MATCH
        assert r.evidence["artist_subset"] is True
        assert r.evidence["missing_artists"] == ["George Martin"]
        assert "subset" in r.reason and "George Martin" in r.reason

    def test_remix_title_variant(self):
        r = classify_pair(
            tm("Polygon - Dirtyphonics Remix", ("ShockOne", "Dirtyphonics"), duration_ms=344998),
            tm("Polygon (Dirtyphonics Remix)", ("ShockOne",), duration_ms=345000),
        )
        assert r.classification == Classification.STRONG_MATCH

    def test_feat_title(self):
        r = classify_pair(
            tm("All We Know (feat. Phoebe Ryan)", ("The Chainsmokers", "Phoebe Ryan"), duration_ms=194000),
            tm("All We Know (feat. Phoebe Ryan)", ("The Chainsmokers",), duration_ms=194000),
        )
        assert r.classification == Classification.STRONG_MATCH

    def test_lacks_first_artist_is_mismatch(self):
        r = classify_pair(
            tm("All We Know", ("The Chainsmokers", "Phoebe Ryan"), duration_ms=194000),
            tm("All We Know", ("Phoebe Ryan",), duration_ms=194000),
        )
        assert r.classification == Classification.MISMATCH

    def test_superset_is_mismatch(self):
        r = classify_pair(
            tm("Song", ("America", "George Martin"), duration_ms=200000),
            tm("Song", ("America", "George Martin", "X"), duration_ms=200000),
        )
        assert r.classification == Classification.MISMATCH

    def test_split_vs_joined_is_loose_strong(self):
        r = classify_pair(
            tm("Song", ("Daryl Hall & John Oates",), duration_ms=200000),
            tm("Song", ("Daryl Hall", "John Oates"), duration_ms=200000),
        )
        assert r.classification == Classification.STRONG_MATCH  # approved R4
        assert r.evidence["relaxations"] == ["artist_split"]

    def test_duration_unavailable_unverified(self):
        r = classify_pair(
            tm("Song", ("A", "B"), duration_ms=None),
            tm("Song", ("A",), duration_ms=200000),
        )
        assert r.classification == Classification.UNVERIFIED
        assert "duration unavailable" in r.reason

    def test_duration_out_of_tolerance_mismatch(self):
        r = classify_pair(
            tm("Song", ("A", "B"), duration_ms=200000),
            tm("Song", ("A",), duration_ms=210000),
        )
        assert r.classification == Classification.MISMATCH
        assert "likely different version" in r.reason

    def test_select_candidate_picks_subset_strong(self):
        from app.matching.engine import select_candidate
        cand = tm("Song", ("A",), duration_ms=200500, source_id="v1")
        res = select_candidate(tm("Song", ("A", "B"), duration_ms=200000), [cand])
        assert res.selected == cand
        assert res.classification == Classification.STRONG_MATCH


class TestLooseMatching:
    def _c(self, st, sa, ct, ca, sd=200000, cd=200500):
        return classify_pair(tm(st, sa, duration_ms=sd), tm(ct, ca, duration_ms=cd))

    @pytest.mark.parametrize("a,b", [
        ("September Rain - 2020 Remaster", "September Rain (2020 Remastered)"),
        ("September Rain [Remastered]", "September Rain"),
        ("September Rain (2020 Remastered)", "September Rain"),
        ("Hey Jude - Remastered 2015", "Hey Jude"),
        ("Shattered Dreams", "Shattered Dreams (Remastered 2008)"),
        ("Song (2011 Remastered Version)", "Song (Digital Remaster)"),
        ("Voyage voyage", "Voyage, Voyage"),
        ("Hey Good Lookin'", "Hey Good Lookin"),
        ("libby\u2019s song", "libby's song"),
    ])
    def test_title_strong(self, a, b):
        r = self._c(a, ("Artist",), b, ("ARTIST",))
        assert r.classification == Classification.STRONG_MATCH, r.reason
        assert r.evidence["loose_match"] is True
        assert r.evidence["relaxations"]
        assert "relaxations needed" in r.reason

    def test_remaster_relaxation_named(self):
        r = self._c("Hey Jude - Remastered 2015", ("A",), "Hey Jude", ("A",))
        assert r.evidence["relaxations"] == ["remaster"]

    def test_blind_faith_feat(self):
        r = self._c("Blind Faith", ("Chase & Status", "Liam Bailey"),
                    "Blind Faith (feat. Liam Bailey)", ("Chase & Status",))
        assert r.classification == Classification.STRONG_MATCH
        assert "feat" in r.evidence["relaxations"]

    def test_plasticworld_not_matched(self):
        r = self._c("Plasticworld", ("Pendulum", "MC Fats", "TC"),
                    "Plasticworld (feat. Fats & TC)", ("Pendulum",))
        assert r.classification != Classification.STRONG_MATCH

    def test_joint_artist_order(self):
        r = self._c("You Make My Dreams (Come True)", ("Daryl Hall & John Oates",),
                    "You Make My Dreams (Come True)", ("John Oates", "Daryl Hall"))
        assert r.classification == Classification.STRONG_MATCH

    def test_artist_punct(self):
        r = self._c("Song", ("Guns N' Roses",), "Song", ("Guns N Roses",))
        assert r.classification == Classification.STRONG_MATCH

    def test_duration_none_unverified(self):
        r = self._c("Hey Jude - Remastered 2015", ("A",), "Hey Jude", ("A",), cd=None)
        assert r.classification == Classification.UNVERIFIED

    def test_duration_off_mismatch(self):
        r = self._c("Hey Jude - Remastered 2015", ("A",), "Hey Jude", ("A",), cd=205000)
        assert r.classification == Classification.MISMATCH
        assert "likely different version" in r.reason

    @pytest.mark.parametrize("a,b", [
        ("X (Live)", "X"),
        ("X - Remix", "X"),
        ("X (Remastered 2010) (Live)", "X"),
        ("X (Acoustic)", "X (Remastered)"),
    ])
    def test_markers_still_block(self, a, b):
        r = self._c(a, ("A",), b, ("A",))
        assert r.classification == Classification.MISMATCH

    def test_disjoint_artists(self):
        r = self._c("Hey Jude - Remastered", ("A",), "Hey Jude", ("B",))
        assert r.classification != Classification.STRONG_MATCH

    def test_feat_base_titles_differ(self):
        r = self._c("Test Pilot", ("A",), "Touch The Pilot (feat. A)", ("A",))
        assert r.classification != Classification.STRONG_MATCH

    def test_video_rule_loose_song(self):
        r = self._c("Hey Jude (Remastered)", ("The Beatles",), "The Beatles - Hey, Jude", ("Chan",))
        assert r.classification == Classification.STRONG_MATCH
        assert r.evidence["video_title_match"] is True
        assert r.evidence["relaxations"]


class TestLookalikeAndChannel:
    SRC = dict(title="Biscayne Boulevard", artists=("Polyglot", "Soul▲Craft"), duration_ms=431375)

    def test_lookalike_video_title(self):
        r = classify_pair(tm(**self.SRC), tm("Polyglot & SoulΔCraft - Biscayne Boulevard",
                                             ("Lost Tapes Soundtracks",), duration_ms=431000))
        assert r.classification == Classification.STRONG_MATCH
        assert r.evidence["video_title_match"] is True
        assert "lookalike" in r.evidence["relaxations"]

    @pytest.mark.parametrize("ch", ["△", "Δ", "δ", "∆"])
    def test_lookalike_chars(self, ch):
        r = classify_pair(tm("Song", ("Soul▲Craft",), duration_ms=1000),
                          tm("Song", (f"Soul{ch}Craft",), duration_ms=1000))
        assert r.classification == Classification.STRONG_MATCH
        assert r.evidence["relaxations"] == ["lookalike"]

    def test_lookalike_not_dropped(self):
        r = classify_pair(tm("Song", ("Soul▲Craft",), duration_ms=1000),
                          tm("Song", ("SoulCraft",), duration_ms=1000))
        assert r.classification != Classification.STRONG_MATCH

    def test_lookalike_not_in_titles(self):
        r = classify_pair(tm("Soul▲Craft", duration_ms=1000), tm("SoulACraft", duration_ms=1000))
        assert r.classification != Classification.STRONG_MATCH

    def _ch(self, cand_title, channel, src_artists=("Artist",), src_title="Song", cd=200000, sd=200000):
        return classify_pair(tm(src_title, src_artists, duration_ms=sd), tm(cand_title, (channel,), duration_ms=cd))

    def test_channel_vevo_official_video(self):
        r = self._ch("Song (Official Video)", "ArtistVEVO")
        assert r.classification == Classification.STRONG_MATCH
        assert r.evidence["channel_match"] is True and r.evidence["channel_suffix"] == "VEVO"

    def test_channel_topic(self):
        assert self._ch("Song", "Artist - Topic").classification == Classification.STRONG_MATCH

    @pytest.mark.parametrize("ch", ["Artist", "Artist Official", "Artist Official Channel", "Artist Music", "Artist VEVO"])
    def test_channel_suffixes(self, ch):
        assert self._ch("Song", ch).classification == Classification.STRONG_MATCH

    def test_channel_vevo_no_spaces(self):
        r = self._ch("Song", "TaylorSwiftVEVO", ("Taylor Swift",))
        assert r.classification == Classification.STRONG_MATCH

    def test_channel_no_space_removal_without_vevo(self):
        assert self._ch("Song", "TaylorSwift", ("Taylor Swift",)).classification != Classification.STRONG_MATCH

    def test_channel_live_not_strong(self):
        assert self._ch("Song (Live)", "Artist").classification != Classification.STRONG_MATCH

    def test_channel_fans_not_strong(self):
        assert self._ch("Song", "Artist Fans").classification != Classification.STRONG_MATCH
        assert self._ch("Song", "Artist Fan Page").classification != Classification.STRONG_MATCH

    def test_channel_no_fuzzy_name(self):
        assert self._ch("Song", "Fats", ("MC Fats",)).classification != Classification.STRONG_MATCH

    def test_channel_second_artist_only(self):
        r = self._ch("Song", "SecondVEVO", ("Artist", "Second"))
        assert r.classification != Classification.STRONG_MATCH

    def test_channel_empty_core(self):
        assert self._ch("Song", "VEVO", ("",)).classification != Classification.STRONG_MATCH

    def test_channel_duration_off(self):
        r = self._ch("Song", "ArtistVEVO", cd=210000)
        assert r.classification == Classification.MISMATCH and "video intro" in r.reason

    def test_channel_duration_missing(self):
        assert self._ch("Song", "ArtistVEVO", cd=None).classification == Classification.UNVERIFIED

    def test_channel_two_artists_not_applied(self):
        r = classify_pair(tm("Song", ("Artist",), duration_ms=1000),
                          tm("Song (Official Video)", ("ArtistVEVO", "Other"), duration_ms=1000))
        assert r.classification != Classification.STRONG_MATCH
        assert "channel_match" not in r.evidence

    def test_channel_exact_title_branch_loose_title(self):
        r = self._ch("Song - 2011 Remaster", "Artist - Topic")
        assert r.classification == Classification.STRONG_MATCH
        assert "remaster" in r.evidence["relaxations"]

    def test_channel_lookalike(self):
        r = self._ch("Song", "SoulΔCraft VEVO", ("Soul▲Craft",))
        assert r.classification == Classification.STRONG_MATCH
        assert r.evidence["relaxations"] == ["lookalike"]


def test_channel_rule_not_applied_to_catalog_songs():
    from app.matching.engine import classify_pair
    from app.matching.models import Classification, TrackMeta
    src = TrackMeta(title="Hello", artists=("Foo",), duration_ms=200000, source_id="s")
    song = TrackMeta(title="Hello", artists=("Foo Music",), album="Some Album",
                     duration_ms=200000, source_id="v")
    assert classify_pair(src, song, 3000).classification != Classification.STRONG_MATCH
    video = TrackMeta(title="Hello", artists=("Foo Music",), album=None,
                      duration_ms=200000, source_id="v")
    assert classify_pair(src, video, 3000).classification == Classification.STRONG_MATCH
