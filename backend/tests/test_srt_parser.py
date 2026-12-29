"""Targeted regression tests for backend/utils/srt_parser.py."""

import pytest

from utils.srt_parser import normalize_srt_cue_text, parse_srt, reconstruct_srt, timecode_to_ms


class TestParseSrtBlockSplitting:
    """Verify whitespace-only blank lines split cues without altering multi-line text."""

    def test_splits_blocks_separated_by_spaces_and_tabs(self):
        srt = (
            "1\n"
            "00:00:01,000 --> 00:00:02,000\n"
            "First line\n"
            "Second line\n"
            "   \n"
            "2\n"
            "00:00:03,000 --> 00:00:04,000\n"
            "Third cue\n"
            "\t\t\n"
            "3\n"
            "00:00:05,000 --> 00:00:06,000\n"
            "Fourth cue\n"
            " \t \n"
            "\n"
            "4\n"
            "00:00:07,000 --> 00:00:08,000\n"
            "Fifth cue\n"
        )
        parsed = parse_srt(srt)
        assert [c["id"] for c in parsed] == ["1", "2", "3", "4"]
        assert parsed[0]["original"] == "First line\nSecond line"
        assert parsed[1]["original"] == "Third cue"
        assert parsed[2]["original"] == "Fourth cue"
        assert parsed[3]["original"] == "Fifth cue"

    def test_handles_bom_and_crlf_line_endings(self):
        srt = (
            "\ufeff1\r\n"
            "00:00:01,000 --> 00:00:02,000\r\n"
            "Hello\r\n"
            "  \r\n"
            "2\r\n"
            "00:00:03,000 --> 00:00:04,000\r\n"
            "World\r\n"
        )
        parsed = parse_srt(srt)
        assert [c["id"] for c in parsed] == ["1", "2"]
        assert [c["original"] for c in parsed] == ["Hello", "World"]


class TestEmptyCueRoundTrip:
    """Verify valid 2-line empty cues survive reconstruct_srt -> parse_srt round-trips."""

    def test_partial_translation_round_trip_preserves_middle_empty_cue(self):
        dataset = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:02,000",
                "original": "Hello",
                "translated": "Γεια",
            },
            {
                "id": "2",
                "timecode": "00:00:03,000 --> 00:00:04,000",
                "original": "Untranslated middle cue",
                "translated": "",
            },
            {
                "id": "3",
                "timecode": "00:00:05,000 --> 00:00:06,000",
                "original": "Goodbye",
                "translated": "Αντίο",
            },
        ]
        reconstructed = reconstruct_srt(dataset)
        assert "Untranslated middle cue" not in reconstructed

        reparsed = parse_srt(reconstructed)
        assert [c["id"] for c in reparsed] == ["1", "2", "3"]
        assert [c["original"] for c in reparsed] == ["Γεια", "", "Αντίο"]
        assert [c["timecode"] for c in reparsed] == [d["timecode"] for d in dataset]

    def test_partial_translation_round_trip_preserves_trailing_empty_cue(self):
        dataset = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:02,000",
                "original": "Hello",
                "translated": "Γεια",
            },
            {
                "id": "2",
                "timecode": "00:00:03,000 --> 00:00:04,000",
                "original": "Untranslated trailing cue",
                "translated": "",
            },
        ]
        reconstructed = reconstruct_srt(dataset)
        assert "Untranslated trailing cue" not in reconstructed

        reparsed = parse_srt(reconstructed)
        assert [c["id"] for c in reparsed] == ["1", "2"]
        assert [c["original"] for c in reparsed] == ["Γεια", ""]

    def test_trailing_empty_cue_without_trailing_newline(self):
        srt = (
            "1\n"
            "00:00:01,000 --> 00:00:02,000\n"
            "Hello\n\n"
            "2\n"
            "00:00:03,000 --> 00:00:04,000"
        )
        parsed = parse_srt(srt)
        assert [c["id"] for c in parsed] == ["1", "2"]
        assert parsed[1]["original"] == ""


class TestTimecodeParsing:
    """Verify dot-millisecond and single-digit hour timecode support."""

    def test_parse_srt_accepts_dot_ms_and_single_digit_hours(self):
        srt = (
            "1\n"
            "0:00:01.500 --> 0:00:03.250\n"
            "Single digit hour with dots\n\n"
            "2\n"
            "00:00:04.000 --> 00:00:05.750\n"
            "Two digit hour with dots\n\n"
            "3\n"
            "1:02:03,456 --> 1:02:05,789\n"
            "Single digit hour with commas\n"
        )
        parsed = parse_srt(srt)
        assert [c["id"] for c in parsed] == ["1", "2", "3"]
        assert parsed[0]["timecode"] == "0:00:01.500 --> 0:00:03.250"
        assert parsed[1]["timecode"] == "00:00:04.000 --> 00:00:05.750"
        assert parsed[2]["timecode"] == "1:02:03,456 --> 1:02:05,789"

    @pytest.mark.parametrize(
        "tc,expected",
        [
            ("00:00:01,500", 1500),
            ("00:00:01.500", 1500),
            ("0:00:01.500", 1500),
            ("1:02:03,456", 3723456),
            ("01:02:03.456", 3723456),
            ("  00:00:02.250  ", 2250),
            ("0:00:00,000", 0),
        ],
    )
    def test_timecode_to_ms_valid_inputs(self, tc, expected):
        assert timecode_to_ms(tc) == expected

    @pytest.mark.parametrize(
        "tc",
        [
            "",
            "   ",
            "invalid",
            "aa:bb:cc,ddd",
            "00:00:01,abc",
            "00:00:01",
            "00:00:01,50",
            "100:00:01,000",
            None,
        ],
    )
    def test_timecode_to_ms_invalid_inputs_return_zero(self, tc):
        assert timecode_to_ms(tc) == 0


class TestMalformedBlockRejection:
    """Verify malformed blocks (including malformed 2-line blocks) are ignored."""

    def test_rejects_malformed_blocks(self):
        srt = (
            "not-a-number\n"
            "00:00:01,000 --> 00:00:02,000\n\n"
            "1\n"
            "not a timecode\n\n"
            "2\n"
            "00:00:01,000 -> 00:00:02,000\n\n"
            "3\n\n"
            "4\n"
            "00:00:05,000 --> 00:00:06,000\n"
            "Valid cue\n"
        )
        parsed = parse_srt(srt)
        assert len(parsed) == 1
        assert parsed[0]["id"] == "4"
        assert parsed[0]["original"] == "Valid cue"

    def test_empty_and_whitespace_only_input(self):
        assert parse_srt("") == []
        assert parse_srt("   \n\n\t\n  ") == []


class TestNormalizeSrtCueTextAndRoundTrip:
    """Verify internal blank lines are collapsed so reconstructed SRT survives parse_srt."""

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("", ""),
            (None, ""),
            ("   ", ""),
            ("\n\n  \t \n", ""),
            ("Single line", "Single line"),
            ("Line 1\nLine 2", "Line 1\nLine 2"),
            ("Line 1\n\nLine 2", "Line 1\nLine 2"),
            ("Line 1\n\n\nLine 2", "Line 1\nLine 2"),
            ("Line 1\n   \n\t\n \t \nLine 2", "Line 1\nLine 2"),
            ("Line 1\r\n\r\nLine 2", "Line 1\nLine 2"),
            ("Line 1\r\rLine 2", "Line 1\nLine 2"),
            ("\n  \nLine 1\n\nLine 2\n\t\n", "Line 1\nLine 2"),
        ],
    )
    def test_normalize_srt_cue_text(self, raw, expected):
        assert normalize_srt_cue_text(raw) == expected

    def test_reconstruct_srt_collapses_internal_blank_lines_and_round_trips(self):
        dataset = [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:03,000",
                "original": "Source 1",
                "translated": "Line 1\n\nLine 2",
            },
            {
                "id": "2",
                "timecode": "00:00:04,000 --> 00:00:06,000",
                "original": "Source 2",
                "translated": "Alpha\n   \n\t\nBeta\n\n\nGamma",
            },
            {
                "id": "3",
                "timecode": "00:00:07,000 --> 00:00:09,000",
                "original": "Source 3",
                "translated": "\r\nFirst\r\n  \r\nSecond\r\n",
            },
            {
                "id": "4",
                "timecode": "00:00:10,000 --> 00:00:12,000",
                "original": "Untranslated source should not leak",
                "translated": "   \n\t\n  ",
            },
        ]
        reconstructed = reconstruct_srt(dataset)
        assert "Untranslated source should not leak" not in reconstructed

        reparsed = parse_srt(reconstructed)
        assert [c["id"] for c in reparsed] == ["1", "2", "3", "4"]
        assert [c["timecode"] for c in reparsed] == [d["timecode"] for d in dataset]
        assert [c["original"] for c in reparsed] == [
            "Line 1\nLine 2",
            "Alpha\nBeta\nGamma",
            "First\nSecond",
            "",
        ]

