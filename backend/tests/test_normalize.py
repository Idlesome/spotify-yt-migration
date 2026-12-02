"""Tests for app.matching.normalize."""
from __future__ import annotations

import unicodedata

from app.matching.normalize import canonical_title, normalize_artists, normalize_text, version_markers


class TestNormalizeText:
    def test_casefold(self):
        assert normalize_text("Hey Jude") == normalize_text("HEY JUDE")

    def test_strips_leading_trailing_whitespace(self):
        assert normalize_text("  Hey Jude  ") == normalize_text("Hey Jude")

    def test_collapses_internal_whitespace_runs(self):
        assert normalize_text("Hey   Jude") == normalize_text("Hey Jude")

    def test_unicode_nfc_vs_nfd_equal(self):
        nfc = unicodedata.normalize("NFC", "Beyoncé")  # Beyoncé, composed
        nfd = unicodedata.normalize("NFD", "Beyoncé")  # decomposed e + combining acute
        assert nfc != nfd  # sanity: they differ at the raw string level
        assert normalize_text(nfc) == normalize_text(nfd)

    def test_full_width_chars_normalise_to_ascii_equivalent(self):
        full_width = "Ｈｅｙ"  # fullwidth "Hey"
        assert normalize_text(full_width) == normalize_text("Hey")

    def test_punctuation_is_preserved_not_stripped(self):
        assert normalize_text("Hey, Jude") != normalize_text("Hey Jude")

    def test_does_not_strip_version_labels(self):
        assert "(live)" in normalize_text("Song (Live)")


class TestNormalizeArtists:
    def test_order_insensitive(self):
        assert normalize_artists(["A", "B"]) == normalize_artists(["B", "A"])

    def test_case_and_whitespace_insensitive(self):
        assert normalize_artists([" artist "]) == normalize_artists(["Artist"])

    def test_content_exact(self):
        assert normalize_artists(["Artist A"]) != normalize_artists(["Artist B"])

    def test_returns_frozenset(self):
        assert isinstance(normalize_artists(["A"]), frozenset)


class TestVersionMarkers:
    def test_live_marker_detected(self):
        assert "live" in version_markers("Song (Live)")

    def test_live_as_whole_word_in_normal_title_is_a_hit(self):
        # Per spec: word-boundary matching accepts this as a legitimate hit.
        assert "live" in version_markers("Love Me Live Forever")

    def test_live_does_not_false_positive_inside_delivered(self):
        assert "live" not in version_markers("Delivered")

    def test_remix_marker(self):
        assert "remix" in version_markers("Song (Remix)")

    def test_remixed_marker_maps_to_remix(self):
        assert "remix" in version_markers("Song (Remixed)")

    def test_acoustic_marker(self):
        assert "acoustic" in version_markers("Song (Acoustic)")

    def test_remaster_is_not_a_version_marker(self):
        # User-approved 2026-11-17: remaster no longer blocks.
        assert version_markers("Song (Remaster)") == frozenset()
        assert version_markers("Song (Remastered 2021)") == frozenset()

    def test_demo_marker(self):
        assert "demo" in version_markers("Song (Demo)")

    def test_instrumental_marker(self):
        assert "instrumental" in version_markers("Song (Instrumental)")

    def test_karaoke_marker(self):
        assert "karaoke" in version_markers("Song (Karaoke Version)")

    def test_cover_marker(self):
        assert "cover" in version_markers("Song (Cover)")

    def test_radio_edit_edit_and_extended_map_to_edit(self):
        assert version_markers("Song (Radio Edit)") == frozenset({"edit"})
        assert version_markers("Song (Edit)") == frozenset({"edit"})
        assert version_markers("Song (Extended)") == frozenset({"edit"})

    def test_sped_up_marker(self):
        assert "sped_up" in version_markers("Song (Sped Up)")

    def test_slowed_marker(self):
        assert "slowed" in version_markers("Song (Slowed)")

    def test_no_markers_in_plain_title(self):
        assert version_markers("Hey Jude") == frozenset()

    def test_markers_detected_case_insensitively(self):
        assert version_markers("SONG (LIVE)") == frozenset({"live"})

    def test_returns_frozenset(self):
        assert isinstance(version_markers("Song"), frozenset)


class TestCanonicalTitle:
    def test_dash_paren_bracket_equal(self):
        a = canonical_title("Breaking Down - Remix")
        assert a == canonical_title("Breaking Down (Remix)") == canonical_title("Breaking Down [Remix]")
        assert a == "breaking down (remix)"

    def test_en_and_em_dash(self):
        assert canonical_title("Song – Live") == "song (live)"
        assert canonical_title("Song — Live") == "song (live)"

    def test_multiple_segments(self):
        assert canonical_title("A - B - C") == "a (b) (c)"

    def test_inner_paren_spaces_tidied(self):
        assert canonical_title("Song ( Remix )") == "song (remix)"

    def test_hyphenated_words_untouched(self):
        for t in ("Jay-Z", "Re-Up", "Hip-Hop"):
            assert canonical_title(t) == t.casefold()

    def test_original_mix_ignored(self):
        base = canonical_title("Cherry Lipz")
        for t in ("Cherry Lipz - Original Mix", "Cherry Lipz (Original Mix)",
                  "Cherry Lipz [Original Mix]", "Cherry Lipz – ORIGINAL MIX",
                  "Cherry Lipz Original Mix", "Cherry Lipz ( Original Mix )"):
            assert canonical_title(t) == base == "cherry lipz", t

    def test_original_mix_removed_but_other_suffixes_kept(self):
        assert canonical_title("Song - Original Mix - Remastered") == "song (remastered)"
        assert canonical_title("Song (Original Mix)") != canonical_title("Song (Extended Mix)")
        assert canonical_title("Song - Original Mixtape") == "song (original mixtape)"

    def test_commas_and_apostrophes_kept(self):
        assert canonical_title("Hey, Jude") != canonical_title("Hey Jude")
        assert canonical_title("Don't") != canonical_title("Dont")


class TestSearchQuery:
    def test_original_mix_dropped_from_query(self):
        from app.matching.normalize import search_query
        for t in ("Cherry Lipz - Original Mix", "Cherry Lipz (Original Mix)",
                  "Cherry Lipz [original mix]", "Cherry Lipz – Original Mix",
                  "Cherry Lipz Original Mix"):
            assert search_query(t, ["Artist A", "B"]) == "Cherry Lipz Artist A B", t

    def test_other_text_kept_as_written(self):
        from app.matching.normalize import search_query
        assert search_query("Song - Original Mix - Remastered", ["X"]) == "Song X"
        assert search_query("Song (Extended Mix)", ["X"]) == "Song (Extended Mix) X"
        assert search_query("Hey, Jude", ["The Beatles"]) == "Hey, Jude The Beatles"

    def test_title_that_is_only_original_mix_kept(self):
        from app.matching.normalize import search_query
        assert search_query("Original Mix", ["X"]) == "Original Mix X"


def test_search_query_strips_remaster_segments():
    from app.matching.normalize import search_query
    for t in ("Song - 2020 Remaster", "Song (Remastered 2009)", "Song [Digital Remaster]"):
        assert search_query(t, ["X"]) == "Song X", t
    assert search_query("Song (Live)", ["X"]) == "Song (Live) X"


def test_video_search_query_and_suffix_helper():
    from app.matching.normalize import strip_video_suffixes, video_search_query
    assert video_search_query("Biscayne Boulevard", ("Polyglot", "X")) == "Polyglot - Biscayne Boulevard"
    assert video_search_query("Song - Original Mix", ("A",)) == "A - Song"
    assert video_search_query("Song", ()) is None
    assert strip_video_suffixes("Song (Official Video) [HD]") == "Song"
    assert strip_video_suffixes("Song (Live)") == "Song (Live)"
