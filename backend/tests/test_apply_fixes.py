"""Manual 'Apply common fixes' rebuild logic (SubtitleEdit), with the SE CLI mocked.

These cover the part we can test without SubtitleEdit installed: rendering a track to
SRT, re-reading a (re-segmented) output, and re-attaching the counterpart track by
timecode overlap — including the line-count-changing split case.
"""

import random
import time
import pytest
from unittest.mock import patch

from utils import subtitle_fixer
from utils.subtitle_fixer import (
    apply_common_fixes,
    SubtitleEditUnavailable,
    _best_overlap_index,
    _CueRangeIndex,
)


def _cue(cid, tc, original, translated=""):
    return {
        "id": cid, "timecode": tc, "original": original,
        "translated": translated,
        "translations": ({"el": translated} if translated else {}),
    }


# Three cues; the middle one is long and the mocked SE splits it into two.
_ROWS = [
    _cue("1", "00:00:01,000 --> 00:00:02,000", "Hello there", "Γεια σου"),
    _cue("2", "00:00:03,000 --> 00:00:06,000", "This is a very long line that gets split", "Μια πολύ μακριά γραμμή"),
    _cue("3", "00:00:07,000 --> 00:00:08,000", "Bye", "Αντίο"),
]

_SPLIT_OUTPUT = (
    "1\n00:00:01,000 --> 00:00:02,000\nHello there\n\n"
    "2\n00:00:03,000 --> 00:00:04,500\nThis is a very long line\n\n"
    "3\n00:00:04,600 --> 00:00:06,000\nthat gets split\n\n"
    "4\n00:00:07,000 --> 00:00:08,000\nBye\n"
)


def test_unconfigured_se_raises():
    with patch.object(subtitle_fixer, "_se_executable", return_value=None):
        with pytest.raises(SubtitleEditUnavailable):
            apply_common_fixes(_ROWS, "source", "el", "el")


def test_source_split_rebuilds_and_flags_new_line():
    with patch.object(subtitle_fixer, "_run_se_cli", return_value=_SPLIT_OUTPUT):
        new_data, stats = apply_common_fixes(_ROWS, "source", "el", "el")

    assert stats == {"before": 3, "after": 4, "changed": True, "track": "source"}
    # Fixed text becomes the source on each cue.
    assert [c["original"] for c in new_data] == [
        "Hello there", "This is a very long line", "that gets split", "Bye",
    ]
    # Untouched cues keep their translation.
    assert new_data[0]["translated"] == "Γεια σου"
    assert new_data[3]["translated"] == "Αντίο"
    # First half of a split carries the old translation; the new half is flagged.
    assert new_data[1]["translated"] == "Μια πολύ μακριά γραμμή"
    assert new_data[2]["translated"] == ""
    assert new_data[2]["needs_review"] is True


def test_target_attaches_source_by_timecode():
    # Same split, but on the translation track: fixed text → translations[el],
    # source re-attached by timecode overlap for editor context.
    with patch.object(subtitle_fixer, "_run_se_cli", return_value=_SPLIT_OUTPUT):
        new_data, stats = apply_common_fixes(_ROWS, "target", "el", "el")

    assert stats["after"] == 4 and stats["track"] == "target"
    # The two split cues both overlap the long middle source cue.
    assert new_data[1]["original"] == "This is a very long line that gets split"
    assert new_data[2]["original"] == "This is a very long line that gets split"
    # Fixed translation text lands on the language track.
    assert new_data[1]["translations"]["el"] == "This is a very long line"
    assert new_data[2]["translations"]["el"] == "that gets split"
    assert new_data[1]["translated"] == "This is a very long line"


def test_no_change_keeps_line_count():
    identity = (
        "1\n00:00:01,000 --> 00:00:02,000\nHello there\n\n"
        "2\n00:00:03,000 --> 00:00:06,000\nThis is a very long line that gets split\n\n"
        "3\n00:00:07,000 --> 00:00:08,000\nBye\n"
    )
    with patch.object(subtitle_fixer, "_run_se_cli", return_value=identity):
        new_data, stats = apply_common_fixes(_ROWS, "source", "el", "el")
    assert stats["changed"] is False
    assert len(new_data) == 3
    assert all(not c.get("needs_review") for c in new_data)
    assert [c["translated"] for c in new_data] == ["Γεια σου", "Μια πολύ μακριά γραμμή", "Αντίο"]


def test_cue_range_index_edge_cases():
    # Empty ranges -> None
    empty_index = _CueRangeIndex([])
    assert empty_index.best_overlap_index(1000, 2000) is None
    assert _best_overlap_index(1000, 2000, []) is None

    # Equal positive overlaps pick earliest original index (even when unsorted)
    ranges = [
        (0, 5000, 7000),
        (1, 1000, 3000),
        (2, 2000, 4000),
        (3, 1000, 3000),
    ]
    index = _CueRangeIndex(ranges)
    # Query [1500, 3500]: idx=1 overlaps [1500,3000]=1500, idx=2 overlaps [2000,3500]=1500,
    # idx=3 overlaps [1500,3000]=1500 -> earliest idx=1.
    assert index.best_overlap_index(1500, 3500) == 1
    assert index.best_overlap_index(1500, 3500) == _best_overlap_index(1500, 3500, ranges)

    # Duplicate start times before query start: nearest-start fallback must pick
    # the earliest original index among all cues sharing that start time.
    dup_ranges = [
        (0, 9000, 9500),
        (1, 1000, 1200),
        (2, 1000, 1300),
        (3, 3000, 3200),
        (4, 3000, 3300),
    ]
    dup_index = _CueRangeIndex(dup_ranges)
    # Query [1500, 1800] (no overlap): closer to 1000 than 3000 -> must pick idx=1 (not idx=2)
    assert dup_index.best_overlap_index(1500, 1800) == 1
    assert dup_index.best_overlap_index(1500, 1800) == _best_overlap_index(1500, 1800, dup_ranges)
    # Query [2000, 2200] (no overlap): equidistant from 1000 and 3000 -> earliest idx=1
    assert dup_index.best_overlap_index(2000, 2200) == 1
    assert dup_index.best_overlap_index(2000, 2200) == _best_overlap_index(2000, 2200, dup_ranges)
    # Query [2500, 2600] (no overlap): closer to 3000 -> must pick idx=3 (not idx=4)
    assert dup_index.best_overlap_index(2500, 2600) == 3
    assert dup_index.best_overlap_index(2500, 2600) == _best_overlap_index(2500, 2600, dup_ranges)
    # Query [1000, 1000] (zero-length, exact start match): must pick idx=1
    assert dup_index.best_overlap_index(1000, 1000) == 1
    assert dup_index.best_overlap_index(1000, 1000) == _best_overlap_index(1000, 1000, dup_ranges)

    # Equal distance where right side has smaller original idx than left side
    tie_ranges = [
        (0, 3000, 3100),
        (1, 1000, 1100),
        (2, 1000, 1150),
    ]
    tie_index = _CueRangeIndex(tie_ranges)
    assert tie_index.best_overlap_index(2000, 2100) == 0
    assert tie_index.best_overlap_index(2000, 2100) == _best_overlap_index(2000, 2100, tie_ranges)

    # Degenerate / malformed intervals (end <= start) in both query and indexed ranges
    degen_ranges = [
        (0, 1000, 1000),  # zero-length
        (1, 2000, 1500),  # inverted
        (2, 5000, 6000),  # normal
    ]
    degen_index = _CueRangeIndex(degen_ranges)
    for qs, qe in [(1000, 1000), (1500, 1200), (1800, 2500), (5200, 5200), (5500, 5100), (0, 500)]:
        assert degen_index.best_overlap_index(qs, qe) == _best_overlap_index(qs, qe, degen_ranges)


def test_cue_range_index_randomized_equivalence():
    rng = random.Random(42)

    for trial in range(10):
        n = rng.randint(1, 120)
        ranges = []
        # Deliberately include out-of-order, overlapping, duplicate-start,
        # zero-length, and inverted intervals.
        start_pool = [rng.randint(0, 20_000) for _ in range(max(1, n // 3))]
        for idx in range(n):
            rs = rng.choice(start_pool) if rng.random() < 0.5 else rng.randint(0, 20_000)
            kind = rng.random()
            if kind < 0.1:
                re_ = rs  # zero-length
            elif kind < 0.15:
                re_ = rs - rng.randint(1, 500)  # malformed inverted
            else:
                re_ = rs + rng.randint(1, 4_000)
            ranges.append((idx, rs, re_))

        index = _CueRangeIndex(ranges)

        for _ in range(150):
            qs = rng.choice(start_pool) if rng.random() < 0.25 else rng.randint(-500, 22_000)
            kind = rng.random()
            if kind < 0.15:
                qe = qs  # zero-length query
            elif kind < 0.25:
                qe = qs - rng.randint(1, 500)  # malformed inverted query
            else:
                qe = qs + rng.randint(1, 4_000)

            expected = _best_overlap_index(qs, qe, ranges)
            actual = index.best_overlap_index(qs, qe)
            assert actual == expected, (
                f"trial={trial} query=({qs}, {qe}) expected={expected} actual={actual}"
            )


def _ms_to_srt_tc(ms: int) -> str:
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms_part = divmod(rem, 1_000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms_part:03d}"


def test_apply_common_fixes_3000_cues_equivalence_and_performance():
    count = 3000
    rows = []
    fixed_parts = []
    out_id = 1

    for i in range(count):
        start_ms = i * 2_000
        end_ms = start_ms + 1_500
        tc = f"{_ms_to_srt_tc(start_ms)} --> {_ms_to_srt_tc(end_ms)}"
        rows.append(_cue(str(i + 1), tc, f"Source line {i}", f"Translated line {i}"))

        if i % 100 == 0:
            # Split every 100th cue into two halves
            mid_ms = start_ms + 700
            tc1 = f"{_ms_to_srt_tc(start_ms)} --> {_ms_to_srt_tc(mid_ms)}"
            tc2 = f"{_ms_to_srt_tc(mid_ms + 50)} --> {_ms_to_srt_tc(end_ms)}"
            fixed_parts.append(f"{out_id}\n{tc1}\nSource line {i} part 1")
            out_id += 1
            fixed_parts.append(f"{out_id}\n{tc2}\nSource line {i} part 2")
            out_id += 1
        elif i % 100 == 50:
            # Non-overlapping nudged timecode (400ms before start_ms, after cue i-1 ends at start_ms-500)
            nudged_tc = f"{_ms_to_srt_tc(start_ms - 400)} --> {_ms_to_srt_tc(start_ms - 100)}"
            fixed_parts.append(f"{out_id}\n{nudged_tc}\nSource line {i}")
            out_id += 1
        else:
            fixed_parts.append(f"{out_id}\n{tc}\nSource line {i}")
            out_id += 1

    fixed_srt = "\n\n".join(fixed_parts) + "\n"

    # Benchmark indexed lookup alone (3,000 cues) to catch quadratic regressions
    ranges = [(i, i * 2_000, i * 2_000 + 1_500) for i in range(count)]
    t_idx_start = time.perf_counter()
    idx = _CueRangeIndex(ranges)
    matched = [idx.best_overlap_index(i * 2_000 + 100, i * 2_000 + 1_400) for i in range(count)]
    t_idx_elapsed = time.perf_counter() - t_idx_start
    assert matched == list(range(count))
    assert t_idx_elapsed < 0.2, f"Indexed matching took {t_idx_elapsed:.3f}s (expected < 0.2s)"

    # End-to-end apply_common_fixes on 3,000 cues
    t0 = time.perf_counter()
    with patch.object(subtitle_fixer, "_run_se_cli", return_value=fixed_srt):
        new_data, stats = apply_common_fixes(rows, "source", "el", "el")
    elapsed = time.perf_counter() - t0

    expected_splits = count // 100
    assert stats == {
        "before": count,
        "after": count + expected_splits,
        "changed": True,
        "track": "source",
    }
    flagged = [c for c in new_data if c.get("needs_review")]
    assert len(flagged) == expected_splits
    # First cue was split: first half carries translation, second half is flagged
    assert new_data[0]["translated"] == "Translated line 0"
    assert new_data[0]["needs_review"] is False
    assert new_data[1]["translated"] == ""
    assert new_data[1]["needs_review"] is True
    # Nudged non-overlapping cue 50 (at output index 51 due to cue 0 split) maps back to cue 50
    assert new_data[51]["original"] == "Source line 50"
    assert new_data[51]["translated"] == "Translated line 50"
    assert new_data[51]["needs_review"] is False
    # Catch quadratic regression (old quadratic scan took > 6s on 3,000 cues)
    assert elapsed < 3.0, f"apply_common_fixes on 3,000 cues took {elapsed:.3f}s (expected < 3.0s)"

