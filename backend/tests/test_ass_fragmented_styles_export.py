"""Regression tests for fragmented ASS style detection and export preservation after compaction."""

import json
import sys
from pathlib import Path

import pysubs2

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from utils import ass_parser
from utils.storage_modules.episode_store import _compact_ass_cues
import scripts.compact_ass_episodes as compactor


ANIM_WORDS = [
    "Shadow", "Flame", "Blade", "Storm", "Light", "Crown", "Spark",
    "Frost", "Thorn", "Pulse", "Drift", "Crest", "Gleam", "Shards",
]

OP_ENG_WORDS = [
    "Like", "the", "scar", "that", "burns", "into", "our", "hearts",
]


def _build_fragmented_ass() -> str:
    header = (
        "[Script Info]\n"
        "Title: Fragmented Styles Repro\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1920\n"
        "PlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Sign,Arial,40,&H00FFFF00,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n"
        "Style: AnimWords,Arial,42,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,5,10,10,10,1\n"
        "Style: OP-ENG,Arial,36,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n"
        "Style: ED-ENG,Arial,36,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = [
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,First dialogue line",
        "Dialogue: 0,0:00:03.50,0:00:05.50,Sign,,0,0,0,,{\\pos(960,120)}Tokyo Station",
    ]
    for i, word in enumerate(ANIM_WORDS):
        s_sec = 6 + i
        lines.append(
            f"Dialogue: 0,0:00:{s_sec:02d}.00,0:00:{s_sec:02d}.80,AnimWords,,0,0,0,,{{\\pos({200 + i * 60},300)}}{word}"
        )
    for i, word in enumerate(OP_ENG_WORDS):
        s_sec = 25 + i
        lines.append(
            f"Dialogue: 0,0:00:{s_sec:02d}.00,0:00:{s_sec:02d}.80,OP-ENG,,0,0,0,,{{\\pos({300 + i * 70},100)}}{word}"
        )
    lines.extend([
        "Dialogue: 0,0:00:40.00,0:00:43.00,ED-ENG,,0,0,0,,{\\pos(960,980)}Walking home under the evening sky",
        "Dialogue: 0,0:00:44.00,0:00:47.00,Default,,0,0,0,,Second dialogue line",
    ])
    return header + "\n".join(lines) + "\n"


def _build_multiword_op_eng_ass() -> str:
    header = (
        "[Script Info]\n"
        "Title: Multiword Lyrics\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1920\n"
        "PlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: OP-ENG,Arial,36,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lyrics = [
        "Never gonna give you up",
        "Never gonna let you down",
        "Never gonna run around",
        "And desert you today",
        "Never gonna make you cry",
        "Never gonna say goodbye",
    ]
    lines = [
        f"Dialogue: 0,0:00:{i * 3:02d}.00,0:00:{i * 3 + 2:02d}.50,OP-ENG,,0,0,0,,{{\\pos(960,80)}}{line}"
        for i, line in enumerate(lyrics)
    ]
    return header + "\n".join(lines) + "\n"


def test_parse_ass_demotes_positioned_single_word_op_eng():
    """Positioned single-word OP-ENG song fragments must be demoted to karaoke passthrough."""
    ass_text = _build_fragmented_ass()
    entries = ass_parser.parse_ass(ass_text, include_passthrough=True, translate_lyrics=True)

    op_entries = [e for e in entries if e["_ass"]["style"] == "OP-ENG"]
    assert len(op_entries) == 8
    assert all(e["_ass"]["kind"] == "karaoke" for e in op_entries)
    assert all(e["_ass"]["translatable"] is False for e in op_entries)

    anim_entries = [e for e in entries if e["_ass"]["style"] == "AnimWords"]
    assert len(anim_entries) == 14
    assert all(e["_ass"]["kind"] == "karaoke" for e in anim_entries)
    assert all(e["_ass"]["translatable"] is False for e in anim_entries)

    # Readable multi-word ED-ENG lyrics remain translatable
    ed_entries = [e for e in entries if e["_ass"]["style"] == "ED-ENG"]
    assert len(ed_entries) == 1
    assert ed_entries[0]["_ass"]["kind"] == "lyrics"
    assert ed_entries[0]["_ass"]["translatable"] is True


def test_parse_ass_keeps_multiword_positioned_op_eng_translatable():
    """Multi-word positioned OP-ENG lyric lines must remain translatable when translate_lyrics=True."""
    ass_text = _build_multiword_op_eng_ass()
    entries = ass_parser.parse_ass(ass_text, include_passthrough=True, translate_lyrics=True)

    assert len(entries) == 6
    assert all(e["_ass"]["kind"] == "lyrics" for e in entries)
    assert all(e["_ass"]["translatable"] is True for e in entries)


def test_reconstruct_ass_preserves_fragmented_styles_after_parse_without_passthrough():
    """Exporting after parse_ass(include_passthrough=False) preserves all AnimWords and OP-ENG events."""
    ass_text = _build_fragmented_ass()
    entries = ass_parser.parse_ass(ass_text, include_passthrough=False, translate_lyrics=True)
    assert len(entries) == 4  # 2 Default + 1 Sign + 1 ED-ENG

    for e in entries:
        e["translated"] = f"[T] {e['original']}"

    out = ass_parser.reconstruct_ass(entries, original_content=ass_text)
    out_subs = pysubs2.SSAFile.from_string(out)

    anim_out = [ev for ev in out_subs.events if ev.style == "AnimWords"]
    op_out = [ev for ev in out_subs.events if ev.style == "OP-ENG"]
    assert len(anim_out) == 14
    assert len(op_out) == 8
    for word in ANIM_WORDS:
        assert any(word in ev.text for ev in anim_out)
    for word in OP_ENG_WORDS:
        assert any(word in ev.text for ev in op_out)

    assert "[T] First dialogue line" in out
    assert "[T] Tokyo Station" in out
    assert "[T] Walking home under the evening sky" in out
    assert "[T] Second dialogue line" in out


def test_reconstruct_ass_preserves_fragmented_styles_after_compact_ass_cues():
    """Exporting after _compact_ass_cues preserves all compacted AnimWords and OP-ENG events."""
    ass_text = _build_fragmented_ass()
    entries = ass_parser.parse_ass(ass_text, include_passthrough=True, translate_lyrics=True)
    for e in entries:
        if e["_ass"]["translatable"]:
            e["translated"] = f"[T] {e['original']}"

    compacted = _compact_ass_cues(entries)
    assert len(compacted) == 4
    assert all(e["_ass"]["style"] not in ("AnimWords", "OP-ENG") for e in compacted)

    out = ass_parser.reconstruct_ass(compacted, original_content=ass_text)
    out_subs = pysubs2.SSAFile.from_string(out)

    assert len([ev for ev in out_subs.events if ev.style == "AnimWords"]) == 14
    assert len([ev for ev in out_subs.events if ev.style == "OP-ENG"]) == 8
    assert "[T] First dialogue line" in out
    assert "[T] Second dialogue line" in out


def test_reconstruct_ass_preserves_fragmented_styles_after_compact_library(tmp_path):
    """Exporting after batch compact_library preserves all compacted AnimWords and OP-ENG events."""
    ass_text = _build_fragmented_ass()
    ep_dir = tmp_path / "Show" / "episodes" / "S01E01"
    ep_dir.mkdir(parents=True)
    (ep_dir / "original.ass").write_text(ass_text, encoding="utf-8")

    entries = ass_parser.parse_ass(ass_text, include_passthrough=True, translate_lyrics=True)
    for e in entries:
        if e["_ass"]["translatable"]:
            e["translated"] = f"[T] {e['original']}"

    (ep_dir / "data.json").write_text(json.dumps({"data": entries}, indent=2), encoding="utf-8")
    (ep_dir / "metadata.json").write_text(json.dumps({"line_count": len(entries)}), encoding="utf-8")

    res = compactor.compact_library(projects_dir=tmp_path, dry_run=False)
    assert res["episodes_compacted"] == 1
    assert res["rows_removed"] == 22  # 14 AnimWords + 8 OP-ENG

    compacted_data = json.loads((ep_dir / "data.json").read_text(encoding="utf-8"))["data"]
    assert len(compacted_data) == 4

    out = ass_parser.reconstruct_ass(compacted_data, original_content=ass_text)
    out_subs = pysubs2.SSAFile.from_string(out)

    assert len([ev for ev in out_subs.events if ev.style == "AnimWords"]) == 14
    assert len([ev for ev in out_subs.events if ev.style == "OP-ENG"]) == 8
    assert "[T] First dialogue line" in out
    assert "[T] Tokyo Station" in out


def test_reconstruct_ass_drops_user_deleted_dialogue_and_sign_but_keeps_fragmented():
    """User-deleted dialogue and sign events absent from by_index are dropped while fragmented styles survive."""
    ass_text = _build_fragmented_ass()
    entries = ass_parser.parse_ass(ass_text, include_passthrough=False, translate_lyrics=True)
    for e in entries:
        e["translated"] = f"[T] {e['original']}"

    # Simulate deleting the first dialogue line and the sign event in the editor
    kept = [e for e in entries if e["original"] not in ("First dialogue line", "Tokyo Station")]
    out = ass_parser.reconstruct_ass(kept, original_content=ass_text)
    out_subs = pysubs2.SSAFile.from_string(out)

    assert "First dialogue line" not in out
    assert "Tokyo Station" not in out
    assert "[T] Second dialogue line" in out
    assert "[T] Walking home under the evening sky" in out
    assert len([ev for ev in out_subs.events if ev.style == "AnimWords"]) == 14
    assert len([ev for ev in out_subs.events if ev.style == "OP-ENG"]) == 8


def test_reconstruct_ass_respects_deleted_event_indices_for_fragmented_styles():
    """Explicit deletions via deleted_event_indices still drop fragmented style events."""
    ass_text = _build_fragmented_ass()
    orig_subs = pysubs2.SSAFile.from_string(ass_text)
    first_anim_idx = next(i for i, ev in enumerate(orig_subs.events) if ev.style == "AnimWords")
    first_op_idx = next(i for i, ev in enumerate(orig_subs.events) if ev.style == "OP-ENG")

    entries = ass_parser.parse_ass(ass_text, include_passthrough=False, translate_lyrics=True)
    for e in entries:
        e["translated"] = f"[T] {e['original']}"

    out = ass_parser.reconstruct_ass(
        entries,
        original_content=ass_text,
        deleted_event_indices={first_anim_idx, first_op_idx},
    )
    out_subs = pysubs2.SSAFile.from_string(out)

    assert len([ev for ev in out_subs.events if ev.style == "AnimWords"]) == 13
    assert len([ev for ev in out_subs.events if ev.style == "OP-ENG"]) == 7
    assert ANIM_WORDS[0] not in [ev.text for ev in out_subs.events if ev.style == "AnimWords"]
    assert OP_ENG_WORDS[0] not in [ev.text for ev in out_subs.events if ev.style == "OP-ENG"]


def test_reconstruct_ass_sequential_fallback_skips_fragmented_without_shifting_plain_idx():
    """Sequential fallback excludes fragmented styles from translatable and keeps plain_idx aligned."""
    ass_text = _build_fragmented_ass()
    plain_entries = [
        {"id": "1", "original": "First dialogue line", "translated": "Πρώτος διάλογος"},
        {"id": "2", "original": "Tokyo Station", "translated": "Σταθμός Τόκιο"},
        {"id": "3", "original": "Walking home under the evening sky", "translated": "Περπατώντας κάτω από τον βραδινό ουρανό"},
        {"id": "4", "original": "Second dialogue line", "translated": "Δεύτερος διάλογος"},
    ]

    out = ass_parser.reconstruct_ass(plain_entries, original_content=ass_text)
    out_subs = pysubs2.SSAFile.from_string(out)

    assert len([ev for ev in out_subs.events if ev.style == "AnimWords"]) == 14
    assert len([ev for ev in out_subs.events if ev.style == "OP-ENG"]) == 8
    # Fragmented events must stay verbatim (never overwritten with dialogue translations)
    for ev in out_subs.events:
        if ev.style in ("AnimWords", "OP-ENG"):
            assert "διάλογος" not in ev.text
            assert "Τόκιο" not in ev.text
            assert "ουρανό" not in ev.text

    # Non-fragmented events must receive their exact aligned translations
    defaults = [ev.text for ev in out_subs.events if ev.style == "Default"]
    assert defaults == ["Πρώτος διάλογος", "Δεύτερος διάλογος"]
    signs = [ev.text for ev in out_subs.events if ev.style == "Sign"]
    assert signs == ["{\\pos(960,120)}Σταθμός Τόκιο"]
    eds = [ev.text for ev in out_subs.events if ev.style == "ED-ENG"]
    assert eds == ["{\\pos(960,980)}Περπατώντας κάτω από τον βραδινό ουρανό"]
