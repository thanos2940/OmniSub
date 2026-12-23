"""Regression tests for single-pass ASS export and indexed slot matching."""

import random
from unittest.mock import patch

import pysubs2
import pytest

from utils import ass_parser, source_clean, storage


def _build_mixed_ass(
    n_dialogue: int = 8,
    n_karaoke: int = 12,
    n_drawing: int = 10,
    include_comment: bool = True,
    include_fragmented: bool = True,
) -> str:
    header = (
        "[Script Info]\n"
        "Title: Perf Regression Test\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1920\n"
        "PlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Sign,Arial,40,&H00FFFF00,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n"
        "Style: OP-ROM,Arial,36,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n"
        "Style: DrawFX,Arial,36,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,5,10,10,10,1\n"
        "Style: OP-ENG,Arial,36,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = []
    if include_comment:
        lines.append("Comment: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,Template comment")
    for i in range(n_dialogue):
        s = 1 + i * 2
        lines.append(
            f"Dialogue: 0,0:00:{s:02d}.00,0:00:{s + 1:02d}.50,Default,,0,0,0,,Dialogue line {i}"
        )
    lines.append("Dialogue: 0,0:00:30.00,0:00:32.00,Sign,,0,0,0,,{\\pos(960,120)}Tokyo Station")
    for i in range(n_karaoke):
        s = 35 + i
        lines.append(
            f"Dialogue: 1,0:00:{s:02d}.00,0:00:{s:02d}.80,OP-ROM,,0,0,0,,{{\\k20}}ka{{\\k20}}ra{i}"
        )
    for i in range(n_drawing):
        s = 50 + i
        lines.append(
            f"Dialogue: 2,0:00:{s:02d}.00,0:00:{s:02d}.50,DrawFX,,0,0,0,,{{\\an7\\p1}}m 0 0 l 10 0 10 10{{\\p0}}"
        )
    if include_fragmented:
        words = ["Like", "the", "scar", "that", "burns", "into", "our", "hearts"]
        for i, word in enumerate(words):
            s = 65 + i
            lines.append(
                f"Dialogue: 0,0:01:{s - 60:02d}.00,0:01:{s - 60:02d}.80,OP-ENG,,0,0,0,,"
                f"{{\\pos({200 + i * 60},100)}}{word}"
            )
    return header + "\n".join(lines) + "\n"


def _count_calls(fn):
    """Run ``fn()`` while counting SSAFile.from_string, _classify, and _split_tags calls."""
    from_str_orig = pysubs2.SSAFile.from_string
    classify_orig = ass_parser._classify
    split_orig = ass_parser._split_tags
    counts = {"from_string": 0, "classify": 0, "split_tags": 0}

    def w_from_string(*args, **kwargs):
        counts["from_string"] += 1
        return from_str_orig(*args, **kwargs)

    def w_classify(*args, **kwargs):
        counts["classify"] += 1
        return classify_orig(*args, **kwargs)

    def w_split(*args, **kwargs):
        counts["split_tags"] += 1
        return split_orig(*args, **kwargs)

    with patch.object(pysubs2.SSAFile, "from_string", side_effect=w_from_string), \
         patch.object(ass_parser, "_classify", side_effect=w_classify), \
         patch.object(ass_parser, "_split_tags", side_effect=w_split):
        result = fn()

    return result, counts


@pytest.fixture
def temp_projects_dir(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    return projects_dir


def test_reconstruct_cleaned_srt_single_pass_compacted_and_non_compacted(temp_projects_dir):
    """Compacted (with and without deleted_orig) and non-compacted ASS exports must parse once
    and classify/split each non-comment event at most once."""
    ass_text = _build_mixed_ass()
    non_comment_events = sum(1 for ev in pysubs2.SSAFile.from_string(ass_text).events if not ev.is_comment)

    # 1. Compacted ASS episode (empty deleted_orig)
    compacted_entries = ass_parser.parse_ass(ass_text, include_passthrough=False)
    for idx, e in enumerate(compacted_entries):
        tr = f"Μετάφραση γραμμής {idx}"
        e["translated"] = tr
        e["translations"] = {"el": tr}
    storage.save_original_subtitle("proj", "ep_compacted", ass_text, ".ass")
    storage.save_episode("proj", "ep_compacted", compacted_entries, {"original_format": "ass"})

    out_compacted, counts_compacted = _count_calls(
        lambda: source_clean.reconstruct_cleaned_srt("proj", "ep_compacted", compacted_entries, "el")
    )
    assert counts_compacted["from_string"] == 1
    assert counts_compacted["classify"] == non_comment_events
    assert counts_compacted["split_tags"] <= non_comment_events
    # Karaoke/drawing events skip _split_tags on the compacted path.
    assert counts_compacted["split_tags"] < non_comment_events
    assert "Μετάφραση γραμμής 0" in out_compacted
    assert "Μετάφραση γραμμής 8" in out_compacted
    assert "\\k20" in out_compacted
    assert "\\p1" in out_compacted
    assert "Template comment" in out_compacted

    # 2. Non-compacted ASS episode (explicit 1:1 clean_to_orig_map matching cleaned_data length)
    full_entries = ass_parser.parse_ass(ass_text, include_passthrough=True)
    tr_idx = 0
    for e in full_entries:
        if e["_ass"]["translatable"]:
            tr = f"Μετάφραση γραμμής {tr_idx}"
            e["translated"] = tr
            e["translations"] = {"el": tr}
            tr_idx += 1
    cmap = {str(i): [i] for i in range(len(full_entries))}
    storage.save_original_subtitle("proj", "ep_full", ass_text, ".ass")
    storage.save_episode("proj", "ep_full", full_entries, {"original_format": "ass"})
    # Ensure metadata on disk keeps the full clean_to_orig_map (bypassing any save-time compaction).
    meta = storage.load_episode_metadata("proj", "ep_full") or {}
    meta["clean_to_orig_map"] = cmap
    storage.save_episode_metadata("proj", "ep_full", meta)

    out_full, counts_full = _count_calls(
        lambda: source_clean.reconstruct_cleaned_srt("proj", "ep_full", full_entries, "el")
    )
    assert counts_full["from_string"] == 1
    assert counts_full["classify"] == non_comment_events
    assert counts_full["split_tags"] <= non_comment_events
    # Compacted and non-compacted exports must produce byte-for-byte identical output.
    assert out_compacted == out_full

    # 3. Compacted ASS episode with non-empty deleted_orig
    meta_del = storage.load_episode_metadata("proj", "ep_compacted") or {}
    meta_del["deleted_orig_indexes"] = [0]
    storage.save_episode_metadata("proj", "ep_compacted", meta_del)

    out_del, counts_del = _count_calls(
        lambda: source_clean.reconstruct_cleaned_srt("proj", "ep_compacted", compacted_entries, "el")
    )
    assert counts_del["from_string"] == 1
    assert counts_del["classify"] == non_comment_events
    assert counts_del["split_tags"] <= non_comment_events
    assert "Dialogue line 0" not in out_del
    assert "Μετάφραση γραμμής 0" not in out_del
    assert "Μετάφραση γραμμής 1" in out_del


def test_reconstruct_ass_indexless_single_pass_counts():
    """Index-less split-cue reconstruction must parse once and classify each non-comment event once."""
    ass_text = _build_mixed_ass(n_dialogue=5, n_karaoke=6, n_drawing=6)
    non_comment_events = sum(1 for ev in pysubs2.SSAFile.from_string(ass_text).events if not ev.is_comment)

    plain_rows = []
    for i in range(12):
        s_ms = (1 + i) * 1000
        e_ms = s_ms + 700
        plain_rows.append({
            "id": str(i + 1),
            "timecode": ass_parser._ms_to_srt_timecode(s_ms, e_ms),
            "original": f"Row {i}",
            "translated": f"Μετάφραση {i}",
        })

    out, counts = _count_calls(
        lambda: ass_parser.reconstruct_ass(plain_rows, original_content=ass_text, target_lang_code="el")
    )
    assert counts["from_string"] == 1
    assert counts["classify"] == non_comment_events
    assert counts["split_tags"] < non_comment_events
    assert "Μετάφραση 0" in out
    assert "\\k20" in out
    assert "\\p1" in out


def _reference_linear_best_slot(
    tc_start: int,
    tc_end: int,
    slots: list[tuple[int, int, int]],
    used_slots: set[int],
) -> int:
    """Reference O(M) linear matcher matching the original reconstruct_ass key."""
    return min(
        range(len(slots)),
        key=lambda s_pos: (
            -max(0, min(tc_end, slots[s_pos][2]) - max(tc_start, slots[s_pos][1])),
            abs(tc_start - slots[s_pos][1]),
            1 if slots[s_pos][0] in used_slots else 0,
            s_pos,
        ),
    )


def _build_index_arrays(slots: list[tuple[int, int, int]]):
    slot_event_indices = [s[0] for s in slots]
    slot_starts = [s[1] for s in slots]
    slot_ends = [s[2] for s in slots]
    prefix_max_end = []
    running_max = -1
    for e in slot_ends:
        if not prefix_max_end or e > running_max:
            running_max = e
        prefix_max_end.append(running_max)
    return slot_starts, slot_ends, prefix_max_end, slot_event_indices


def test_indexed_slot_matcher_exact_equivalence_edge_cases():
    """Indexed slot matcher must match linear scan across overlapping, disjoint, zero-duration,
    duplicate-start, and equidistant tie-breaking cases."""
    # Sorted by (start_ms, event_idx): (event_idx, start_ms, end_ms)
    slots = [
        (10, 1000, 1000),  # zero-duration slot
        (11, 1000, 2000),  # duplicate start with positive duration
        (12, 1000, 2000),  # identical interval, tests used_flag & s_pos tie-break
        (20, 3000, 3500),  # disjoint gap before/after
        (21, 3000, 2900),  # inverted-duration slot
        (30, 5000, 6000),  # equidistant partner with 3000 for tc_start=4000
        (31, 5000, 5500),  # duplicate start at 5000
        (40, 5200, 7000),  # overlapping with 5000..6000
        (50, 9000, 9500),  # trailing slot
    ]
    slot_starts, slot_ends, prefix_max_end, slot_event_indices = _build_index_arrays(slots)

    queries = [
        (0, 500),        # before all slots (zero overlap)
        (900, 1000),     # touches start=1000 with zero overlap
        (1000, 1000),    # zero-duration query
        (1500, 1200),    # inverted-duration query
        (1000, 2000),    # exact overlap tie across duplicate starts (1st use)
        (1000, 2000),    # exact overlap tie across duplicate starts (2nd use -> unused wins)
        (1000, 2000),    # exact overlap tie when all matching slots are used -> lowest s_pos
        (4000, 4200),    # disjoint equidistant between start=3000 and start=5000 (1st)
        (4000, 4200),    # equidistant when first left slot is used -> next unused in [3000, 5000]
        (4000, 4200),    # equidistant continuing across left->right boundary
        (4000, 4200),    # equidistant continuing into right group
        (4000, 4200),    # equidistant when all left+right tied slots are used -> lowest s_pos
        (5100, 5800),    # overlaps 5000..6000, 5000..5500, and 5200..7000
        (8000, 8100),    # disjoint closer to 9000
        (12000, 13000),  # after all slots
    ]

    used_linear: set[int] = set()
    used_indexed: set[int] = set()
    for qs, qe in queries:
        expected = _reference_linear_best_slot(qs, qe, slots, used_linear)
        actual = ass_parser._find_best_slot_indexed(
            qs, qe, slot_starts, slot_ends, prefix_max_end, slot_event_indices, used_indexed
        )
        assert actual == expected, f"Mismatch for query ({qs}, {qe}): got {actual}, expected {expected}"
        used_linear.add(slots[expected][0])
        used_indexed.add(slots[actual][0])


def test_indexed_slot_matcher_randomized_equivalence():
    """Fuzz-test indexed slot matcher against linear scan on 500 random queries over 200 slots."""
    rng = random.Random(20261222)
    raw_slots = []
    for ev_idx in range(200):
        start_ms = rng.choice([i * 250 for i in range(80)])
        duration = rng.choice([-100, 0, 200, 500, 1200, 3000])
        raw_slots.append((ev_idx * 3, start_ms, start_ms + duration))
    slots = sorted(raw_slots, key=lambda item: (item[1], item[0]))
    slot_starts, slot_ends, prefix_max_end, slot_event_indices = _build_index_arrays(slots)

    used_linear: set[int] = set()
    used_indexed: set[int] = set()
    for _ in range(500):
        qs = rng.randint(-500, 22000)
        qe = qs + rng.choice([-200, 0, 100, 400, 1500])
        expected = _reference_linear_best_slot(qs, qe, slots, used_linear)
        actual = ass_parser._find_best_slot_indexed(
            qs, qe, slot_starts, slot_ends, prefix_max_end, slot_event_indices, used_indexed
        )
        assert actual == expected
        used_linear.add(slots[expected][0])
        used_indexed.add(slots[actual][0])
