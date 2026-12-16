import copy
import random
from typing import Dict, List

import pytest

from utils import source_clean


def _ms_to_tc(ms: int) -> str:
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1_000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _make_cue(idx: int, start_ms: int, end_ms: int, text: str, translated: str = "") -> Dict:
    return {
        "id": str(idx),
        "timecode": f"{_ms_to_tc(start_ms)} --> {_ms_to_tc(end_ms)}",
        "original": text,
        "translated": translated,
    }


def _naive_align_target_subtitles(
    cleaned_source_data: List[Dict], parsed_target_data: List[Dict]
) -> int:
    """Reference O(N * M) implementation matching the original align_target_subtitles."""
    aligned = 0
    if not cleaned_source_data or not parsed_target_data:
        return aligned

    for tgt_cue in parsed_target_data:
        tc = tgt_cue.get("timecode", "")
        if not tc:
            continue
        try:
            tgt_start = source_clean._get_start_ms(tc)
            tgt_end = source_clean._get_end_ms(tc)
        except Exception:
            continue

        best_match_idx = -1
        max_overlap = 0

        for idx, src_cue in enumerate(cleaned_source_data):
            src_tc = src_cue.get("timecode", "")
            if not src_tc:
                continue
            try:
                src_start = source_clean._get_start_ms(src_tc)
                src_end = source_clean._get_end_ms(src_tc)
            except Exception:
                continue

            overlap_start = max(tgt_start, src_start)
            overlap_end = min(tgt_end, src_end)
            overlap = overlap_end - overlap_start

            if overlap > max_overlap:
                max_overlap = overlap
                best_match_idx = idx

        if best_match_idx != -1 and max_overlap > 0:
            existing = cleaned_source_data[best_match_idx].get("translated", "")
            new_text = tgt_cue.get("original", "").strip()
            if existing:
                cleaned_source_data[best_match_idx]["translated"] = f"{existing} {new_text}"
            else:
                cleaned_source_data[best_match_idx]["translated"] = new_text
            aligned += 1

    return aligned


def _assert_matches_naive(source: List[Dict], target: List[Dict]) -> int:
    src_actual = copy.deepcopy(source)
    src_expected = copy.deepcopy(source)

    actual_aligned = source_clean.align_target_subtitles(src_actual, target)
    expected_aligned = _naive_align_target_subtitles(src_expected, target)

    assert actual_aligned == expected_aligned
    assert src_actual == src_expected
    return actual_aligned


def test_standard_sequential_cues():
    source = [
        _make_cue(1, 1000, 3000, "Hello"),
        _make_cue(2, 4000, 6000, "World"),
        _make_cue(3, 7000, 9000, "Bye"),
    ]
    target = [
        _make_cue(1, 1100, 2900, "Hola"),
        _make_cue(2, 4200, 6100, "Mundo"),
        _make_cue(3, 7000, 8500, "Adios"),
    ]
    aligned = _assert_matches_naive(source, target)
    assert aligned == 3


def test_overlapping_and_long_spanning_cues():
    # Includes a long-duration sign spanning many subsequent dialogue cues
    source = [
        _make_cue(1, 0, 30000, "SIGN: Chapter 1"),
        _make_cue(2, 2000, 4000, "Dialogue A"),
        _make_cue(3, 3500, 6000, "Dialogue B"),
        _make_cue(4, 15000, 17000, "Dialogue C"),
    ]
    target = [
        _make_cue(1, 2100, 3900, "Dialogo A"),
        _make_cue(2, 5000, 14000, "LETRERO: Capitulo 1"),
        _make_cue(3, 15500, 16800, "Dialogo C"),
    ]
    aligned = _assert_matches_naive(source, target)
    assert aligned == 3


def test_unsorted_source_cues():
    # Out-of-order source cues (common in ASS with signs/overlapping styles)
    source = [
        _make_cue(1, 10000, 12000, "Late cue first"),
        _make_cue(2, 1000, 3000, "Early cue second"),
        _make_cue(3, 5000, 8000, "Middle cue third"),
        _make_cue(4, 2000, 6000, "Spanning cue fourth"),
    ]
    target = [
        _make_cue(1, 1200, 2500, "Temprano"),
        _make_cue(2, 3000, 5500, "Puente"),
        _make_cue(3, 10500, 11500, "Tarde"),
        _make_cue(4, 5200, 7900, "Medio"),
    ]
    aligned = _assert_matches_naive(source, target)
    assert aligned == 4


def test_equal_overlap_tie_breaks_to_lowest_original_index():
    # Two source cues have identical overlap (1000ms) with the target cue.
    # Even when source cues are unsorted, the lowest original index must win.
    source = [
        _make_cue(1, 5000, 7000, "Later start, lower orig_idx (0)"),
        _make_cue(2, 3000, 5000, "Earlier start, higher orig_idx (1)"),
        _make_cue(3, 4000, 6000, "Exact overlap 2000ms for second target"),
        _make_cue(4, 4000, 6000, "Duplicate timecode, higher orig_idx (3)"),
    ]
    target = [
        # Overlaps cue 0 by 1000ms [5000, 6000] and cue 1 by 1000ms [4000, 5000]
        # Note: cue 2 & 3 overlap by 2000ms, so test pure 2-way tie separately below
        _make_cue(1, 4000, 6000, "Matches cue 2 over cue 3"),
    ]
    _assert_matches_naive(source, target)

    tie_source = [
        _make_cue(1, 5000, 7000, "orig_idx 0"),
        _make_cue(2, 3000, 5000, "orig_idx 1"),
    ]
    tie_target = [
        _make_cue(1, 4000, 6000, "Tied 1000ms each"),
    ]
    src_copy = copy.deepcopy(tie_source)
    aligned = source_clean.align_target_subtitles(src_copy, tie_target)
    assert aligned == 1
    assert src_copy[0]["translated"] == "Tied 1000ms each"
    assert src_copy[1]["translated"] == ""
    _assert_matches_naive(tie_source, tie_target)


def test_multi_target_joins_into_single_source_cue():
    source = [
        _make_cue(1, 1000, 6000, "Long source line"),
    ]
    target = [
        _make_cue(1, 1000, 3000, "  First part  "),
        _make_cue(2, 3100, 5500, "Second part"),
    ]
    src_copy = copy.deepcopy(source)
    aligned = source_clean.align_target_subtitles(src_copy, target)
    assert aligned == 2
    assert src_copy[0]["translated"] == "First part Second part"
    _assert_matches_naive(source, target)


def test_malformed_empty_and_zero_duration_timecodes():
    source = [
        {"id": "1", "timecode": "", "original": "Empty tc", "translated": ""},
        {"id": "2", "timecode": "not a timecode", "original": "Malformed tc", "translated": ""},
        {"id": "3", "timecode": "00:00:05,000 --> 00:00:05,000", "original": "Zero duration", "translated": ""},
        {"id": "4", "timecode": "00:00:08,000 --> 00:00:06,000", "original": "Inverted", "translated": ""},
        _make_cue(5, 10000, 12000, "Valid source"),
    ]
    target = [
        {"id": "1", "timecode": "", "original": "Empty tgt"},
        {"id": "2", "timecode": "bad --> tc", "original": "Malformed tgt"},
        {"id": "3", "timecode": "00:00:11,000 --> 00:00:11,000", "original": "Zero duration tgt"},
        {"id": "4", "timecode": "00:00:12,000 --> 00:00:10,000", "original": "Inverted tgt"},
        _make_cue(5, 10500, 11500, "Valid target"),
    ]
    aligned = _assert_matches_naive(source, target)
    assert aligned == 1


def test_zero_overlap_and_empty_inputs():
    assert source_clean.align_target_subtitles([], [_make_cue(1, 0, 1000, "A")]) == 0
    assert source_clean.align_target_subtitles([_make_cue(1, 0, 1000, "A")], []) == 0
    assert source_clean.align_target_subtitles([], []) == 0

    # All invalid source cues returns 0 early
    invalid_source = [
        {"id": "1", "timecode": "", "original": "A", "translated": ""},
        {"id": "2", "timecode": "garbage", "original": "B", "translated": ""},
        {"id": "3", "timecode": "00:00:01,000 --> 00:00:01,000", "original": "C", "translated": ""},
    ]
    assert source_clean.align_target_subtitles(invalid_source, [_make_cue(1, 0, 5000, "T")]) == 0

    # Shifted / zero-overlap tracks (including exact touching boundary end == start)
    source = [
        _make_cue(1, 0, 1000, "A"),
        _make_cue(2, 2000, 3000, "B"),
    ]
    target = [
        _make_cue(1, 1000, 2000, "Touches boundaries only"),
        _make_cue(2, 50000, 52000, "Far shifted"),
    ]
    aligned = _assert_matches_naive(source, target)
    assert aligned == 0


def test_randomized_parity_against_naive():
    rng = random.Random(42)
    source = []
    for i in range(60):
        start = rng.randint(0, 50_000)
        duration = rng.choice([0, 200, 500, 1500, 5000, 15000])
        source.append(_make_cue(i + 1, start, start + duration, f"src-{i}"))
    rng.shuffle(source)

    target = []
    for j in range(60):
        start = rng.randint(0, 50_000)
        duration = rng.choice([0, 300, 1000, 2500, 6000])
        target.append(_make_cue(j + 1, start, start + duration, f"tgt-{j}"))

    _assert_matches_naive(source, target)


def test_timecode_to_ms_called_linear_not_quadratic(monkeypatch):
    n = 200
    m = 200
    source = [_make_cue(i + 1, i * 2000, i * 2000 + 1800, f"src-{i}") for i in range(n)]
    target = [_make_cue(j + 1, j * 2000 + 100, j * 2000 + 1900, f"tgt-{j}") for j in range(m)]

    real_timecode_to_ms = source_clean.timecode_to_ms
    call_count = 0

    def counting_timecode_to_ms(tc: str) -> int:
        nonlocal call_count
        call_count += 1
        return real_timecode_to_ms(tc)

    monkeypatch.setattr(source_clean, "timecode_to_ms", counting_timecode_to_ms)

    aligned = source_clean.align_target_subtitles(source, target)
    assert aligned == m
    # Each source cue and each target cue is parsed once (2 endpoints per cue = 2 * (N + M)),
    # rather than quadratic 2 * (N * M + M) = 80,400 calls.
    assert call_count == 2 * (n + m)
