"""Tests for SubtitleEdit-style export line auto-balancing.

Covers:
  - wrap_text: balanced minimal-line re-flow, punctuation preference, no mega-lines
  - autobalance_rows: only violating cues touched; dash-dialogue kept intact
  - reconstruct_cleaned_srt: balancing lands in the OUTPUT of every export seam,
    for SRT rows and ASS dialogue events (signs/karaoke untouched), and never
    leaks back into the caller's row list
"""

import pytest

import utils.storage as storage
from utils.subtitle_conformance import wrap_text, autobalance_rows, _visible_len


# ---------------------------------------------------------------- wrap_text

def test_wrap_text_short_text_untouched():
    assert wrap_text("Hello there", 42) == "Hello there"


def test_wrap_text_two_balanced_lines_under_limit():
    text = "This is a fairly long sentence that no longer fits on a single line"
    out = wrap_text(text, 42)
    lines = out.split("\n")
    assert len(lines) == 2
    assert all(len(l) <= 42 for l in lines)
    # Balanced: neither line is a tiny orphan.
    assert min(len(l) for l in lines) > len(text) * 0.25


def test_wrap_text_three_lines_when_two_cannot_fit():
    # ~100 chars can't fit 2×42 — a balanced 3rd line beats one over-long line.
    text = ("It takes a lot more courage to get your bottom off the ground "
            "and take a proper stance than people think")
    out = wrap_text(text, 42)
    lines = out.split("\n")
    assert len(lines) == 3
    assert all(len(l) <= 42 for l in lines)


def test_wrap_text_prefers_breaking_after_punctuation():
    # Comma near the midpoint: the break should snap to it rather than a plain
    # space a couple of characters closer to the exact middle.
    text = "I was walking home very late, when it suddenly started raining"
    out = wrap_text(text, 42)
    lines = out.split("\n")
    assert len(lines) == 2
    assert lines[0].endswith(",")
    assert all(len(l) <= 42 for l in lines)


def test_wrap_text_single_long_word_left_alone():
    word = "x" * 60
    assert wrap_text(word, 42) == word


def test_wrap_text_tags_do_not_count_toward_length():
    text = "<i>" + "a b " * 9 + "end</i>"  # visible ~40 chars, raw > 42
    out = wrap_text(text, 42)
    assert "\n" not in out  # visible length fits one line


# ---------------------------------------------------------- autobalance_rows

LIMITS = {"max_cps": 17.0, "max_chars_per_line": 42, "max_lines": 2}


def _row(text):
    return {"timecode": "00:00:01,000 --> 00:00:04,000", "original": "src", "translated": text}


def test_autobalance_leaves_compliant_cues_untouched():
    rows = [_row("Short line"), _row("First line\nSecond line")]
    assert autobalance_rows(rows, LIMITS) == 0
    assert rows[0]["translated"] == "Short line"
    assert rows[1]["translated"] == "First line\nSecond line"


def test_autobalance_wraps_overlong_single_line():
    long = "ου παίρνει να σηκώσεις τον κώλο σου από το έδαφος και να πάρεις μια σωστή στάση"
    rows = [_row(long)]
    assert autobalance_rows(rows, LIMITS) == 1
    lines = rows[0]["translated"].split("\n")
    assert len(lines) >= 2
    assert all(_visible_len(l) <= 42 for l in lines)


def test_autobalance_collapses_three_short_lines_to_two():
    rows = [_row("One short\npiece of\ntext here")]
    assert autobalance_rows(rows, LIMITS) == 1
    assert len(rows[0]["translated"].split("\n")) <= 2


def test_autobalance_keeps_dash_dialogue_breaks():
    rows = [_row("- Are you coming with us tonight or staying home?\n- I am staying.")]
    # First dash line is over 42 chars, but the two-speaker break is semantic.
    assert autobalance_rows(rows, LIMITS) == 0
    assert rows[0]["translated"].startswith("- Are")


# ----------------------------------------------- reconstruct_cleaned_srt seam

LONG_GREEK = ("Θα χρειαστεί πολύ περισσότερο θάρρος για να σηκωθείς από το έδαφος "
              "και να πάρεις μια σωστή στάση απ' όσο νομίζεις")

ORIGINAL_SRT = """1
00:00:01,000 --> 00:00:04,000
A long English source line for the first cue

2
00:00:05,000 --> 00:00:06,000
Short
"""

SAMPLE_ASS = """[Script Info]
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1
Style: Sign,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:04.00,Default,,0,0,0,,A long English dialogue line goes here
Dialogue: 0,0:00:05.00,0:00:07.00,Sign,,0,0,0,,{\\pos(960,80)}SHOP SIGN
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    import utils.metadata_index as metadata_index
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)
    monkeypatch.setattr(storage, "load_global_config", lambda: {
        "autobalance_export_lines": True,
        "max_chars_per_line": 42, "max_lines": 2, "max_cps": 17.0,
        "source_clean_enabled": False, "incremental_retranslate_enabled": False,
    })
    storage.create_project("TP", {"target_language": "Greek"})
    return tmp_path


def test_srt_export_balances_but_editor_rows_untouched(env):
    from utils.source_clean import reconstruct_cleaned_srt
    data = [
        {"id": "1", "timecode": "00:00:01,000 --> 00:00:04,000",
         "original": "A long English source line for the first cue",
         "translated": LONG_GREEK, "translations": {"el": LONG_GREEK}},
        {"id": "2", "timecode": "00:00:05,000 --> 00:00:06,000",
         "original": "Short", "translated": "Σύντομο", "translations": {"el": "Σύντομο"}},
    ]
    meta = {"clean_to_orig_map": {"0": [0], "1": [1]}, "line_count": 2}
    storage.save_episode("TP", "E01", data, meta)
    ep_dir = storage.PROJECTS_DIR / "TP" / "episodes" / "E01"
    (ep_dir / "original.srt").write_text(ORIGINAL_SRT, encoding="utf-8")

    out = reconstruct_cleaned_srt("TP", "E01", data, "el")

    # Output: the long cue is wrapped into balanced lines within limits.
    block = next(b for b in out.split("\n\n") if "θάρρος" in b)
    text_lines = block.splitlines()[2:]
    assert len(text_lines) >= 2
    assert all(len(l) <= 42 for l in text_lines)
    # Editor rows keep the raw single-line translation (1:1 invariant).
    assert data[0]["translated"] == LONG_GREEK
    assert "\n" not in data[0]["translated"]


def test_ass_export_balances_dialogue_but_not_signs(env):
    from utils.source_clean import import_and_clean_srt, reconstruct_cleaned_srt
    import_and_clean_srt("TP", "E02", SAMPLE_ASS, filename="video.ass")
    ep = storage.load_episode("TP", "E02")
    data = ep["data"]
    for d in data:
        if d["_ass"]["kind"] == "dialogue":
            d["translated"] = LONG_GREEK
        elif d["_ass"]["kind"] == "sign":
            d["translated"] = "ΤΑΜΠΕΛΑ ΚΑΤΑΣΤΗΜΑΤΟΣ ΠΟΥ ΕΙΝΑΙ ΑΡΚΕΤΑ ΜΕΓΑΛΗ ΓΙΑ ΝΑ ΞΕΠΕΡΝΑ ΤΟ ΟΡΙΟ"

    out = reconstruct_cleaned_srt("TP", "E02", data, "el")

    # Dialogue got \N breaks; the positioned sign kept its exact (long) text.
    assert "\\N" in out
    assert "ΤΑΜΠΕΛΑ ΚΑΤΑΣΤΗΜΑΤΟΣ ΠΟΥ ΕΙΝΑΙ ΑΡΚΕΤΑ ΜΕΓΑΛΗ ΓΙΑ ΝΑ ΞΕΠΕΡΝΑ ΤΟ ΟΡΙΟ" in out


# ------------------------------------------------------- cue auto-splitting

# ~110 visible chars: needs 3 lines at 42 chars — must be SPLIT into two cues.
VERY_LONG_GREEK = ("Πόση ώρα σου παίρνει να σηκώσεις τον κώλο σου από το έδαφος "
                   "και να πάρεις μια σωστή στάση όπως πρέπει επιτέλους")


def test_split_text_parts_two_parts_each_two_lines():
    from utils.subtitle_conformance import split_text_parts
    parts = split_text_parts(VERY_LONG_GREEK, 42, 2)
    assert len(parts) == 2
    for p in parts:
        lines = p.split("\n")
        assert len(lines) <= 2
        assert all(_visible_len(l) <= 42 for l in lines)


def test_split_text_parts_no_split_when_two_lines_fit():
    from utils.subtitle_conformance import split_text_parts
    text = "This is a fairly long sentence that no longer fits on a single line"
    assert len(split_text_parts(text, 42, 2)) == 1


def test_srt_export_splits_long_cue_sharing_duration(env):
    from utils.source_clean import reconstruct_cleaned_srt
    from utils.srt_parser import timecode_to_ms
    data = [
        {"id": "1", "timecode": "00:00:01,000 --> 00:00:07,000",
         "original": "A long English source line for the first cue",
         "translated": VERY_LONG_GREEK, "translations": {"el": VERY_LONG_GREEK}},
        {"id": "2", "timecode": "00:00:08,000 --> 00:00:09,000",
         "original": "Short", "translated": "Σύντομο", "translations": {"el": "Σύντομο"}},
    ]
    meta = {"clean_to_orig_map": {"0": [0], "1": [1]}, "line_count": 2}
    storage.save_episode("TP", "E04", data, meta)
    ep_dir = storage.PROJECTS_DIR / "TP" / "episodes" / "E04"
    (ep_dir / "original.srt").write_text(
        ORIGINAL_SRT.replace("00:00:01,000 --> 00:00:04,000", "00:00:01,000 --> 00:00:07,000"),
        encoding="utf-8")

    out = reconstruct_cleaned_srt("TP", "E04", data, "el")
    blocks = [b for b in out.strip().split("\n\n") if b.strip()]
    # 2 source cues -> 3 output cues (the long one split in two).
    assert len(blocks) == 3
    # Sequential renumbering.
    assert [b.splitlines()[0] for b in blocks] == ["1", "2", "3"]
    # The two parts share the original duration contiguously.
    tc1, tc2 = blocks[0].splitlines()[1], blocks[1].splitlines()[1]
    s1, e1 = (t.strip() for t in tc1.split("-->"))
    s2, e2 = (t.strip() for t in tc2.split("-->"))
    assert timecode_to_ms(s1) == 1000
    assert e1 == s2
    assert timecode_to_ms(e2) == 7000
    # Each part has at most 2 lines, all within the char limit.
    for b in blocks[:2]:
        lines = b.splitlines()[2:]
        assert 1 <= len(lines) <= 2
        assert all(_visible_len(l) <= 42 for l in lines)


def test_ass_export_splits_long_dialogue_into_cloned_events(env):
    from utils.source_clean import import_and_clean_srt, reconstruct_cleaned_srt
    import pysubs2
    long_ass = SAMPLE_ASS.replace("0:00:01.00,0:00:04.00", "0:00:01.00,0:00:08.00")
    import_and_clean_srt("TP", "E05", long_ass, filename="video.ass")
    ep = storage.load_episode("TP", "E05")
    data = ep["data"]
    for d in data:
        if d["_ass"]["kind"] == "dialogue":
            d["translated"] = VERY_LONG_GREEK
        elif d["_ass"]["kind"] == "sign":
            d["translated"] = "ΤΑΜΠΕΛΑ"

    out = reconstruct_cleaned_srt("TP", "E05", data, "el")
    subs = pysubs2.SSAFile.from_string(out)
    # 2 source events -> 3 exported events (dialogue split, sign untouched).
    assert len(subs.events) == 3
    dlg = [e for e in subs.events if e.style == "Default"]
    assert len(dlg) == 2
    # Parts are contiguous and span the original event exactly.
    dlg.sort(key=lambda e: e.start)
    assert dlg[0].start == 1000
    assert dlg[0].end == dlg[1].start
    assert dlg[1].end == 8000
    # Both parts fit the line cap; the style/clone carries the same style.
    for e in dlg:
        segs = e.text.split("\\N")
        assert 1 <= len(segs) <= 2
    # Sign untouched, single event.
    assert sum(1 for e in subs.events if "ΤΑΜΠΕΛΑ" in e.text) == 1


def test_no_split_when_cue_too_short_to_share(env):
    """A cue too brief for two readable parts keeps its balanced 3rd line."""
    from utils.source_clean import reconstruct_cleaned_srt
    data = [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000",
             "original": "A long English source line for the first cue",
             "translated": VERY_LONG_GREEK, "translations": {"el": VERY_LONG_GREEK}}]
    meta = {"clean_to_orig_map": {"0": [0]}, "line_count": 1}
    storage.save_episode("TP", "E06", data, meta)
    ep_dir = storage.PROJECTS_DIR / "TP" / "episodes" / "E06"
    (ep_dir / "original.srt").write_text(
        ORIGINAL_SRT.replace("00:00:01,000 --> 00:00:04,000", "00:00:01,000 --> 00:00:02,000"),
        encoding="utf-8")
    out = reconstruct_cleaned_srt("TP", "E06", data, "el")
    blocks = [b for b in out.strip().split("\n\n") if b.strip()]
    # Not split (1s duration) — balanced 3-liner instead. Exactly ONE block: the
    # unmapped "Short" raw cue is dropped from the export (unmapped cues used to be
    # emitted untranslated in English — see test_export_unmapped_cues.py).
    assert len(blocks) == 1
    long_block = blocks[0]
    lines = long_block.splitlines()[2:]
    assert len(lines) == 3
    assert all(_visible_len(l) <= 42 for l in lines)


def test_autobalance_disabled_leaves_output_as_is(env, monkeypatch):
    monkeypatch.setattr(storage, "load_global_config", lambda: {
        "autobalance_export_lines": False,
        "max_chars_per_line": 42, "max_lines": 2, "max_cps": 17.0,
        "source_clean_enabled": False, "incremental_retranslate_enabled": False,
    })
    from utils.source_clean import reconstruct_cleaned_srt
    data = [{"id": "1", "timecode": "00:00:01,000 --> 00:00:04,000",
             "original": "A long English source line for the first cue",
             "translated": LONG_GREEK, "translations": {"el": LONG_GREEK}}]
    meta = {"clean_to_orig_map": {"0": [0]}, "line_count": 1}
    storage.save_episode("TP", "E03", data, meta)
    ep_dir = storage.PROJECTS_DIR / "TP" / "episodes" / "E03"
    (ep_dir / "original.srt").write_text(ORIGINAL_SRT, encoding="utf-8")

    out = reconstruct_cleaned_srt("TP", "E03", data, "el")
    assert LONG_GREEK in out  # still one unwrapped line


# --------------------------------- spaced tags & ASS line break regressions

def test_wrap_text_preserves_spaced_ass_override_tags():
    tag = r"{\fnArial Unicode MS\fs24}"
    text = f"{tag}This is a fairly long subtitle sentence that must wrap cleanly across lines"
    out = wrap_text(text, 42)
    assert tag in out
    lines = out.split("\n")
    assert len(lines) == 2
    assert lines[0].startswith(tag)
    assert all(_visible_len(l) <= 42 for l in lines)


def test_wrap_text_preserves_spaced_html_attributes_and_no_orphan_tags():
    open_tag = '<font color="#FFFF00">'
    text = f"{open_tag}This is a fairly long colored subtitle line that must wrap cleanly</font>"
    out = wrap_text(text, 42)
    assert open_tag in out
    assert "</font>" in out
    lines = out.split("\n")
    assert len(lines) == 2
    assert lines[0].startswith(open_tag)
    assert lines[1].endswith("</font>")
    assert all(_visible_len(l) <= 42 for l in lines)

    # Space between opening/closing tags and text must not strand tags alone on a line.
    spaced = f"{open_tag} This is a fairly long colored subtitle line that must wrap cleanly </font>"
    out_spaced = wrap_text(spaced, 42)
    assert open_tag in out_spaced
    assert "</font>" in out_spaced
    for line in out_spaced.split("\n"):
        assert _visible_len(line.strip()) > 0


def test_wrap_text_consecutive_tags_before_word():
    tags = r"{\an8}{\fnArial Unicode MS}"
    text = f"{tags}Word followed by enough additional words to require wrapping onto two lines"
    out = wrap_text(text, 42)
    assert f"{tags}Word" in out
    lines = out.split("\n")
    assert len(lines) == 2
    assert all(_visible_len(l) <= 42 for l in lines)


def test_measure_line_and_conformance_recognize_ass_linebreaks_and_hard_spaces():
    from utils.subtitle_conformance import measure_line, apply_wrapping

    # Compliant 2-line ASS cue: each line <= 42 chars, total > 42.
    cue = "First compliant line under the limit\\NSecond compliant line under the limit"
    m = measure_line(cue, "00:00:01,000 --> 00:00:04,000")
    assert m["line_count"] == 2
    assert m["max_line_len"] == len("Second compliant line under the limit")
    assert m["char_count"] == len("First compliant line under the limit") + len("Second compliant line under the limit")

    # ASS soft break (\n) and hard space (\h)
    soft_cue = "Hello\\hworld\\nSecond\\hline"
    ms = measure_line(soft_cue, "00:00:01,000 --> 00:00:03,000")
    assert ms["line_count"] == 2
    assert ms["max_line_len"] == len("Hello world")
    assert ms["char_count"] == len("Hello world") + len("Second line")

    # Neither autobalance_rows nor apply_wrapping should touch a compliant ASS \N cue.
    rows_ab = [_row(cue)]
    assert autobalance_rows(rows_ab, LIMITS) == 0
    assert rows_ab[0]["translated"] == cue

    rows_aw = [_row(cue)]
    assert apply_wrapping(rows_aw, LIMITS) == 0
    assert rows_aw[0]["translated"] == cue


def test_overlong_ass_cue_preserves_ass_linebreak_delimiter():
    from utils.subtitle_conformance import apply_wrapping

    cue = (
        r"{\fnArial Unicode MS\fs24}This first ASS line is way too long to fit within the character limit"
        r"\NAnd a second line"
    )
    rows = [_row(cue)]
    assert apply_wrapping(rows, LIMITS) == 1
    out = rows[0]["translated"]
    assert r"{\fnArial Unicode MS\fs24}" in out
    assert "\\N" in out
    assert "\n" not in out
    assert all(_visible_len(l) <= 42 for l in out.split("\\N"))


def test_ass_two_speaker_dash_dialogue_preserved():
    from utils.subtitle_conformance import is_dash_dialogue

    ass_dialogue = r"- Are you coming with us tonight or staying home?\N- I am staying."
    assert is_dash_dialogue(ass_dialogue) is True
    rows = [_row(ass_dialogue)]
    assert autobalance_rows(rows, LIMITS) == 0
    assert rows[0]["translated"] == ass_dialogue

    tagged_ass_dialogue = r"{\i1}- Are you coming with us tonight or staying home?\N- I am staying.{\i0}"
    assert is_dash_dialogue(tagged_ass_dialogue) is True


def test_empty_and_tag_only_visual_lines_handled_safely():
    from utils.subtitle_conformance import measure_line

    assert wrap_text("", 42) == ""
    assert wrap_text("   ", 42) == ""
    assert wrap_text(r"{\an8}", 42) == r"{\an8}"
    assert wrap_text(r"{\an8}\N{\i1}", 42) == r"{\an8} {\i1}"

    m = measure_line(r"{\an8}\N", "00:00:01,000 --> 00:00:02,000")
    assert m["char_count"] == 0
    assert m["line_count"] == 0
    assert m["max_line_len"] == 0


# ------------------------------ apply_wrapping dash-dialogue preservation

def test_apply_wrapping_preserves_srt_two_speaker_dash_dialogue_and_keeps_violations():
    from utils.subtitle_conformance import apply_wrapping, measure, flag_violations

    cue = "- Are you coming with us tonight or staying home?\n- Short reply."
    rows = [_row(cue)]

    assert apply_wrapping(rows, LIMITS) == 0
    assert rows[0]["translated"] == cue

    # Conformance measurement and flagging remain unchanged for over-long dialogue.
    res = measure(rows, LIMITS)
    assert res["count"] == 1
    assert any("chars" in issue for issue in res["violations"][0]["issues"])
    assert flag_violations(rows, LIMITS) == 1
    assert rows[0]["needs_review"] is True


def test_apply_wrapping_preserves_ass_two_speaker_dash_dialogue_with_tags():
    from utils.subtitle_conformance import apply_wrapping

    ass_dialogue = r"- Are you coming with us tonight or staying home?\N- Short reply."
    tagged_ass_dialogue = r"{\i1}- Are you coming with us tonight or staying home?\N- Short reply.{\i0}"
    rows = [_row(ass_dialogue), _row(tagged_ass_dialogue)]

    assert apply_wrapping(rows, LIMITS) == 0
    assert rows[0]["translated"] == ass_dialogue
    assert rows[1]["translated"] == tagged_ass_dialogue


def test_apply_wrapping_wraps_overlong_single_dash_cue():
    from utils.subtitle_conformance import apply_wrapping

    single_dash = "- This single speaker line is way too long to fit within the forty-two char limit"
    rows = [_row(single_dash)]

    assert apply_wrapping(rows, LIMITS) == 1
    lines = rows[0]["translated"].split("\n")
    assert len(lines) >= 2
    assert lines[0].startswith("- ")
    assert all(_visible_len(l) <= 42 for l in lines)


def test_apply_output_conformance_preserves_dash_dialogue_and_wraps_non_dialogue():
    from services.translation.export_formatter import _apply_output_conformance

    dialogue = "- Are you coming with us tonight or staying home?\n- Short reply."
    long_line = "This is a fairly long non-dialogue sentence that no longer fits on one line"
    rows = [
        {
            "timecode": "00:00:01,000 --> 00:00:04,000",
            "original": "- Are you coming?\n- No.",
            "translated": dialogue,
            "translations": {"el": dialogue},
        },
        {
            "timecode": "00:00:05,000 --> 00:00:08,000",
            "original": "A long line.",
            "translated": long_line,
            "translations": {"el": long_line},
        },
    ]

    _apply_output_conformance(rows, "el", {"max_chars_per_line": 42, "max_lines": 2, "max_cps": 17.0})

    assert rows[0]["translated"] == dialogue
    assert rows[0]["translations"]["el"] == dialogue

    wrapped_lines = rows[1]["translated"].split("\n")
    assert len(wrapped_lines) >= 2
    assert all(_visible_len(l) <= 42 for l in wrapped_lines)
    assert rows[1]["translations"]["el"] == rows[1]["translated"]


# ---------------- CJK & non-space-delimited export conformance & auto-balance

# 26 Japanese chars: exceeds 16-CPL Japanese limit, fits in 2 lines.
JA_26 = "これは日本語の字幕テスト用の二十六文字の文章です。"
# 48 Japanese chars: exceeds 2×16 Japanese limit, requires 3 lines -> splits into 2 cues.
JA_48 = "これは非常に長い日本語の字幕テキストであり、十六文字の制限を超えて二行に収まらない文章です。"
# 3-line Japanese cue (24 chars total) that should reflow into 2 lines with NO ASCII spaces.
JA_3LINE = "これは三行に\n分かれた短い\n日本語の字幕です"
# 26 Chinese (Simplified) chars: exceeds 16-CPL Chinese limit.
ZH_26 = "这是一段用于测试中文字幕换行的二十六字例句内容。"
# 45 Thai chars (no spaces): exceeds 36-CPL Thai limit.
TH_45 = "นี่คือข้อความคำบรรยายภาษาไทยที่ยาวเกินสามสิบหกตัวอักษร"


def test_apply_output_conformance_wraps_cjk_and_thai_without_ascii_spaces():
    from services.translation.export_formatter import _apply_output_conformance

    # Japanese: 26-char and 48-char cues wrap at 16 CPL with no ASCII spaces.
    ja_rows = [
        {
            "timecode": "00:00:01,000 --> 00:00:05,000",
            "original": "A medium Japanese subtitle line.",
            "translated": JA_26,
            "translations": {"ja": JA_26},
        },
        {
            "timecode": "00:00:06,000 --> 00:00:12,000",
            "original": "A very long Japanese subtitle line.",
            "translated": JA_48,
            "translations": {"ja": JA_48},
        },
    ]
    _apply_output_conformance(ja_rows, "ja", {})
    for row, src_text in zip(ja_rows, (JA_26, JA_48)):
        out = row["translated"]
        assert "\n" in out
        assert " " not in out
        lines = out.split("\n")
        assert all(_visible_len(l) <= 16 for l in lines)
        assert "".join(lines) == src_text
        assert row["translations"]["ja"] == out

    # Chinese (Simplified): 16 CPL, no ASCII spaces.
    zh_rows = [
        {
            "timecode": "00:00:01,000 --> 00:00:05,000",
            "original": "A medium Chinese subtitle line.",
            "translated": ZH_26,
            "translations": {"zh-Hans": ZH_26},
        }
    ]
    _apply_output_conformance(zh_rows, "zh-Hans", {})
    zh_lines = zh_rows[0]["translated"].split("\n")
    assert len(zh_lines) == 2
    assert " " not in zh_rows[0]["translated"]
    assert all(_visible_len(l) <= 16 for l in zh_lines)
    assert zh_rows[0]["translations"]["zh-Hans"] == zh_rows[0]["translated"]

    # Thai: 36 CPL, no ASCII spaces.
    th_rows = [
        {
            "timecode": "00:00:01,000 --> 00:00:05,000",
            "original": "A long Thai subtitle line.",
            "translated": TH_45,
            "translations": {"th": TH_45},
        }
    ]
    _apply_output_conformance(th_rows, "th", {})
    th_lines = th_rows[0]["translated"].split("\n")
    assert len(th_lines) == 2
    assert " " not in th_rows[0]["translated"]
    assert all(_visible_len(l) <= 36 for l in th_lines)
    assert th_rows[0]["translations"]["th"] == th_rows[0]["translated"]


def test_apply_output_conformance_syncs_sanitized_text_before_wrapping():
    from services.translation.export_formatter import _apply_output_conformance

    # Raw translation contains a language-prefix leak that sanitize_translation_text strips.
    dirty_ja = f"JA: {JA_26}"
    rows = [
        {
            "timecode": "00:00:01,000 --> 00:00:05,000",
            "original": "A medium Japanese subtitle line.",
            "translated": dirty_ja,
            "translations": {"ja": dirty_ja},
        }
    ]
    _apply_output_conformance(rows, "ja", {})
    assert "JA:" not in rows[0]["translated"]
    assert "JA:" not in rows[0]["translations"]["ja"]
    assert rows[0]["translated"] == rows[0]["translations"]["ja"]
    assert "".join(rows[0]["translated"].split("\n")) == JA_26
    assert all(_visible_len(l) <= 16 for l in rows[0]["translated"].split("\n"))


def test_apply_output_conformance_secondary_japanese_isolation_and_latin_defaults():
    from services.translation.export_formatter import _apply_output_conformance

    rows = [
        {
            "timecode": "00:00:01,000 --> 00:00:05,000",
            "original": "Translated into Japanese.",
            "translated": "Ελληνική γραμμή.",
            "translations": {"el": "Ελληνική γραμμή.", "ja": JA_26},
        },
        {
            "timecode": "00:00:06,000 --> 00:00:09,000",
            "original": "Untranslated in Japanese.",
            "translated": "Αμετάφραστο στα ιαπωνικά.",
            "translations": {"el": "Αμετάφραστο στα ιαπωνικά."},
        },
    ]
    _apply_output_conformance(rows, "ja", {}, primary_lang_code="el")

    # Cue 1 wrapped at 16 CPL for Japanese.
    assert "\n" in rows[0]["translations"]["ja"]
    assert all(_visible_len(l) <= 16 for l in rows[0]["translations"]["ja"].split("\n"))
    assert rows[0]["translated"] == rows[0]["translations"]["ja"]
    # Cue 2 stays empty and does not create a "ja" key.
    assert "ja" not in rows[1]["translations"]
    assert rows[1]["translated"] == ""
    assert rows[1]["translations"]["el"] == "Αμετάφραστο στα ιαπωνικά."

    # Latin default remains 42 CPL when config omits max_chars_per_line.
    latin_35 = "This thirty-five character line fits"
    en_rows = [
        {
            "timecode": "00:00:01,000 --> 00:00:04,000",
            "original": latin_35,
            "translated": latin_35,
            "translations": {"en": latin_35},
        }
    ]
    _apply_output_conformance(en_rows, "en", {})
    assert en_rows[0]["translated"] == latin_35


def test_autobalance_for_export_cjk_reflow_split_and_none_fallback(monkeypatch):
    from utils.source_clean import _autobalance_for_export

    monkeypatch.setattr(storage, "load_global_config", lambda: {"autobalance_export_lines": True})

    # 3-line Japanese cue reflows to <= 2 lines without injecting ASCII spaces.
    rows_reflow = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:05,000",
            "original": "Three short lines.",
            "translated": JA_3LINE,
        }
    ]
    _autobalance_for_export(rows_reflow, "srt", target_lang_code="ja")
    reflowed = rows_reflow[0]["translated"]
    assert " " not in reflowed
    reflowed_lines = reflowed.split("\n")
    assert len(reflowed_lines) <= 2
    assert all(_visible_len(l) <= 16 for l in reflowed_lines)
    assert "".join(reflowed_lines) == JA_3LINE.replace("\n", "")

    # 48-char Japanese cue splits into 2 cues, each <= 2 lines and <= 16 CPL, no ASCII spaces.
    rows_split = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:07,000",
            "original": "A very long Japanese cue.",
            "translated": JA_48,
        }
    ]
    _autobalance_for_export(rows_split, "srt", target_lang_code="ja")
    assert len(rows_split) == 2
    combined = ""
    for r in rows_split:
        assert " " not in r["translated"]
        lines = r["translated"].split("\n")
        assert 1 <= len(lines) <= 2
        assert all(_visible_len(l) <= 16 for l in lines)
        if "translations" in r:
            assert r["translations"]["ja"] == r["translated"]
        combined += "".join(lines)
    assert combined == JA_48

    # Chinese and Thai cues wrap using their language profiles without ASCII spaces.
    rows_zh = [{"id": "1", "timecode": "00:00:01,000 --> 00:00:05,000", "original": "src", "translated": ZH_26}]
    _autobalance_for_export(rows_zh, "srt", target_lang_code="zh")
    assert " " not in rows_zh[0]["translated"]
    assert all(_visible_len(l) <= 16 for l in rows_zh[0]["translated"].split("\n"))

    rows_th = [{"id": "1", "timecode": "00:00:01,000 --> 00:00:05,000", "original": "src", "translated": TH_45}]
    _autobalance_for_export(rows_th, "srt", target_lang_code="th")
    assert " " not in rows_th[0]["translated"]
    assert all(_visible_len(l) <= 36 for l in rows_th[0]["translated"].split("\n"))

    # target_lang_code=None falls back cleanly to 42-char space-delimited defaults.
    latin_35 = "This thirty-five character line fits"
    rows_none = [{"id": "1", "timecode": "00:00:01,000 --> 00:00:04,000", "original": "src", "translated": latin_35}]
    _autobalance_for_export(rows_none, "srt", target_lang_code=None)
    assert rows_none[0]["translated"] == latin_35


def test_reconstruct_cleaned_srt_forwards_japanese_target_lang_and_splits_cleanly(env, monkeypatch):
    from utils.source_clean import reconstruct_cleaned_srt

    # Leave max_chars_per_line unset so language profile limits (16 CPL for ja) apply.
    monkeypatch.setattr(storage, "load_global_config", lambda: {
        "autobalance_export_lines": True,
        "source_clean_enabled": False,
        "incremental_retranslate_enabled": False,
    })

    # Secondary Japanese export on Greek primary project "TP".
    data = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:07,000",
            "original": "A very long English source line for the first cue",
            "translated": "Ελληνική μετάφραση",
            "translations": {"el": "Ελληνική μετάφραση", "ja": JA_48},
        },
        {
            "id": "2",
            "timecode": "00:00:08,000 --> 00:00:11,000",
            "original": "Second cue",
            "translated": "Δεύτερη γραμμή",
            "translations": {"el": "Δεύτερη γραμμή", "ja": JA_26},
        },
    ]
    meta = {"clean_to_orig_map": {"0": [0], "1": [1]}, "line_count": 2}
    storage.save_episode("TP", "E_JA", data, meta)
    ep_dir = storage.PROJECTS_DIR / "TP" / "episodes" / "E_JA"
    (ep_dir / "original.srt").write_text(
        "1\n00:00:01,000 --> 00:00:07,000\nA very long English source line for the first cue\n\n"
        "2\n00:00:08,000 --> 00:00:11,000\nSecond cue\n",
        encoding="utf-8",
    )

    out = reconstruct_cleaned_srt("TP", "E_JA", data, target_lang_code="ja")
    blocks = [b for b in out.strip().split("\n\n") if b.strip()]
    # Cue 1 (48 JP chars, 6s) split into 2 cues + Cue 2 (26 JP chars) wrapped into 2 lines => 3 blocks.
    assert len(blocks) == 3
    assert [b.splitlines()[0] for b in blocks] == ["1", "2", "3"]

    split_text_1 = "".join(blocks[0].splitlines()[2:])
    split_text_2 = "".join(blocks[1].splitlines()[2:])
    assert split_text_1 != split_text_2
    assert split_text_1 + split_text_2 == JA_48

    for b in blocks:
        lines = b.splitlines()[2:]
        assert 1 <= len(lines) <= 2
        assert all(" " not in l for l in lines)
        assert all(_visible_len(l) <= 16 for l in lines)

    # Editor data remains untouched (1:1 invariant).
    assert data[0]["translations"]["ja"] == JA_48
    assert data[1]["translations"]["ja"] == JA_26

    # Direct-mode reconstruct_cleaned_srt with target_lang_code=None falls back to 42-char Latin default.
    direct_rows = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:04,000",
            "original": "Short English source",
            "translated": "This thirty-five character line fits",
        }
    ]
    direct_out = reconstruct_cleaned_srt(direct_rows)
    assert "This thirty-five character line fits" in direct_out


# ------------------------- paired HTML tag balancing across split cue parts

LONG_EN_3LINE = (
    "It takes a lot more courage to get your bottom off the ground "
    "and take a proper stance than most people ever realize"
)

LONG_EN_5LINE = (
    "First we have to gather all of the evidence from the archive, "
    "then we need to cross-check every single witness statement carefully, "
    "and finally we must present our complete findings before the committee meets tomorrow morning"
)

# ---------------- ASS \N / \n visual-line counting in export auto-split

FIVE_LINE_ASS_HARD = (
    "First line of dialogue that is quite long\\N"
    "Second line of dialogue that is quite long\\N"
    "Third line of dialogue that is quite long\\N"
    "Fourth line of dialogue that is quite long\\N"
    "Fifth line of dialogue that is quite long"
)


def test_split_text_parts_balances_italic_and_nested_html_tags():
    from utils.subtitle_conformance import split_text_parts

    # Simple <i>...</i> across a 2-part split.
    italic_parts = split_text_parts(f"<i>{LONG_EN_3LINE}</i>", 42, 2)
    assert len(italic_parts) == 2
    assert italic_parts[0].startswith("<i>") and italic_parts[0].endswith("</i>")
    assert italic_parts[1].startswith("<i>") and italic_parts[1].endswith("</i>")
    for p in italic_parts:
        lines = p.split("\n")
        assert 1 <= len(lines) <= 2
        assert all(_visible_len(l) <= 42 for l in lines)

    # Nested <i><b>...</b></i> closes in reverse order (</b></i>) and reopens in stack order (<i><b>).
    nested_parts = split_text_parts(f"<i><b>{LONG_EN_3LINE}</b></i>", 42, 2)
    assert len(nested_parts) == 2
    assert nested_parts[0].startswith("<i><b>") and nested_parts[0].endswith("</b></i>")
    assert nested_parts[1].startswith("<i><b>") and nested_parts[1].endswith("</b></i>")


def test_split_text_parts_preserves_font_attributes_and_multipart_splits():
    from utils.subtitle_conformance import split_text_parts

    open_font = '<font color="#ffff00">'
    font_parts = split_text_parts(f"{open_font}{LONG_EN_3LINE}</font>", 42, 2)
    assert len(font_parts) == 2
    assert font_parts[0].startswith(open_font) and font_parts[0].endswith("</font>")
    assert font_parts[1].startswith(open_font) and font_parts[1].endswith("</font>")

    # Multi-part split (3 parts): every part has balanced opening and closing tags.
    multi_parts = split_text_parts(f"{open_font}<i>{LONG_EN_5LINE}</i></font>", 42, 2)
    assert len(multi_parts) >= 3
    for p in multi_parts:
        assert p.startswith(f"{open_font}<i>")
        assert p.endswith("</i></font>")
        assert all(_visible_len(l) <= 42 for l in p.split("\n"))


def test_split_text_parts_ignores_void_self_closing_ass_and_non_tag_brackets():
    from utils.subtitle_conformance import split_text_parts

    # Void/self-closing tags (<br/>, <br>, <hr>) are not pushed onto the tag stack.
    with_void = (
        "<i>First clause with <br/>break and <hr> divider that pushes this cue "
        "far past the two line limit so it must split across two cues</i>"
    )
    void_parts = split_text_parts(with_void, 42, 2)
    assert len(void_parts) == 2
    for p in void_parts:
        assert p.startswith("<i>") and p.endswith("</i>")
        assert "</br>" not in p
        assert "</hr>" not in p

    # ASS override blocks ({...}) carry active overrides onto continuation parts
    # without adding HTML tags or synthetic closing ASS tags to earlier parts.
    ass_text = r"{\i1}" + LONG_EN_3LINE + r"{\i0}"
    ass_parts = split_text_parts(ass_text, 42, 2)
    assert len(ass_parts) == 2
    assert ass_parts[0].startswith(r"{\i1}")
    assert not ass_parts[0].endswith("</i>")
    assert not ass_parts[0].endswith(r"{\i0}")
    assert ass_parts[1].startswith(r"{\i1}")
    assert ass_parts[1].endswith(r"{\i0}")

    # Non-tag angle brackets (< 5, <3) are ignored even when followed by real HTML tags.
    brackets_text = (
        "When x < 5 and score <3 we say <i>this long italic explanation still needs "
        "to be split across two separate timed cues cleanly</i>"
    )
    bracket_parts = split_text_parts(brackets_text, 42, 2)
    assert len(bracket_parts) == 2
    assert bracket_parts[0].endswith("</i>")
    assert bracket_parts[1].startswith("<i>") and bracket_parts[1].endswith("</i>")
    assert "</5>" not in bracket_parts[0] and "</3>" not in bracket_parts[0]


def test_split_text_parts_case_insensitive_orphan_and_unclosed_tag_edge_cases():
    from utils.subtitle_conformance import split_text_parts

    # Case-insensitive matching (<I> matched by </i>).
    mixed_case = split_text_parts(f"<I>{LONG_EN_3LINE}</i>", 42, 2)
    assert len(mixed_case) == 2
    assert mixed_case[0].startswith("<I>") and mixed_case[0].endswith("</i>")
    assert mixed_case[1].startswith("<I>") and mixed_case[1].endswith("</i>")

    # Orphan closing tag is ignored safely without crashing or emitting bogus tags.
    orphan_text = f"Orphan closing tag</b> followed by {LONG_EN_3LINE}"
    orphan_parts = split_text_parts(orphan_text, 42, 2)
    assert len(orphan_parts) == 2
    assert not orphan_parts[0].endswith("</b>")
    assert not orphan_parts[1].startswith("<b>")

    # Unclosed input tag: internal boundary balances, final part does NOT get a synthetic closing tag.
    unclosed_parts = split_text_parts(f"<i>{LONG_EN_3LINE}", 42, 2)
    assert len(unclosed_parts) == 2
    assert unclosed_parts[0].startswith("<i>") and unclosed_parts[0].endswith("</i>")
    assert unclosed_parts[1].startswith("<i>") and not unclosed_parts[1].endswith("</i>")


def test_split_text_parts_balances_cjk_formatted_cues():
    from utils.subtitle_conformance import split_text_parts

    cjk_parts = split_text_parts(f"<i>{JA_48}</i>", 16, 2, target_lang_code="ja")
    assert len(cjk_parts) == 2
    for p in cjk_parts:
        assert p.startswith("<i>") and p.endswith("</i>")
        lines = p.split("\n")
        assert 1 <= len(lines) <= 2
        assert all(_visible_len(l) <= 16 for l in lines)


def test_autobalance_for_export_srt_balances_html_tags_and_preserves_weights(monkeypatch):
    from utils.source_clean import _autobalance_for_export
    from utils.srt_parser import timecode_to_ms

    monkeypatch.setattr(storage, "load_global_config", lambda: {
        "autobalance_export_lines": True,
        "max_chars_per_line": 42,
        "max_lines": 2,
        "max_cps": 17.0,
    })

    plain_rows = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:07,000",
            "original": "Long cue",
            "translated": LONG_EN_3LINE,
            "translations": {"en": LONG_EN_3LINE},
        }
    ]
    tagged_text = f'<font color="#ffff00"><i>{LONG_EN_3LINE}</i></font>'
    tagged_rows = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:07,000",
            "original": "Long cue",
            "translated": tagged_text,
            "translations": {"en": tagged_text},
        }
    ]

    _autobalance_for_export(plain_rows, "srt", target_lang_code="en")
    _autobalance_for_export(tagged_rows, "srt", target_lang_code="en")

    assert len(plain_rows) == 2
    assert len(tagged_rows) == 2

    # Timings (duration weights) are identical to the plain-text split.
    assert [r["timecode"] for r in tagged_rows] == [r["timecode"] for r in plain_rows]
    s1, e1 = (t.strip() for t in tagged_rows[0]["timecode"].split("-->"))
    s2, e2 = (t.strip() for t in tagged_rows[1]["timecode"].split("-->"))
    assert timecode_to_ms(s1) == 1000
    assert e1 == s2
    assert timecode_to_ms(e2) == 7000

    # Each split cue has balanced tags and obeys line count & char limits.
    for row in tagged_rows:
        t = row["translated"]
        assert t.startswith('<font color="#ffff00"><i>')
        assert t.endswith("</i></font>")
        assert row["translations"]["en"] == t
        lines = t.split("\n")
        assert 1 <= len(lines) <= 2
        assert all(_visible_len(l) <= 42 for l in lines)





def _ass_dialogue_row(text, timecode="00:00:01,000 --> 00:00:09,000", start_ms=1000, end_ms=9000):
    return {
        "id": "1",
        "timecode": timecode,
        "original": "src",
        "translated": text,
        "translations": {"el": text},
        "_ass": {
            "index": 0,
            "kind": "dialogue",
            "translatable": True,
            "start_ms": start_ms,
            "end_ms": end_ms,
        },
    }


def test_autobalance_for_export_splits_ass_backslash_n_and_soft_n_cues(monkeypatch):
    from utils.source_clean import _autobalance_for_export
    from utils.subtitle_conformance import split_visual_lines

    monkeypatch.setattr(storage, "load_global_config", lambda: {
        "autobalance_export_lines": True,
        "max_chars_per_line": 42,
        "max_lines": 2,
        "max_cps": 17.0,
    })

    # Hard ASS \N breaks (5 lines over 8s) must split into 3 timed cues preserving \N.
    rows_hard = [_ass_dialogue_row(FIVE_LINE_ASS_HARD)]
    _autobalance_for_export(rows_hard, "ass", target_lang_code="el")
    assert len(rows_hard) == 3
    assert [r["id"] for r in rows_hard] == ["1", "2", "3"]
    assert rows_hard[0]["_ass"]["start_ms"] == 1000
    assert rows_hard[-1]["_ass"]["end_ms"] == 9000
    for i, r in enumerate(rows_hard):
        assert r["_ass"]["split"] is True
        if i > 0:
            assert rows_hard[i - 1]["_ass"]["end_ms"] == r["_ass"]["start_ms"]
        assert "\n" not in r["translated"]
        if len(split_visual_lines(r["translated"])) > 1:
            assert "\\N" in r["translated"]
        vis_lines = split_visual_lines(r["translated"])
        assert 1 <= len(vis_lines) <= 2
        assert all(_visible_len(l) <= 42 for l in vis_lines)
        assert r["translations"]["el"] == r["translated"]

    # Soft ASS \n breaks (5 lines over 8s) must also split into timed cues within max_lines.
    rows_soft = [_ass_dialogue_row(FIVE_LINE_ASS_HARD.replace("\\N", "\\n"))]
    _autobalance_for_export(rows_soft, "ass", target_lang_code="el")
    assert len(rows_soft) == 3
    assert rows_soft[0]["_ass"]["start_ms"] == 1000
    assert rows_soft[-1]["_ass"]["end_ms"] == 9000
    for i, r in enumerate(rows_soft):
        assert r["_ass"]["split"] is True
        if i > 0:
            assert rows_soft[i - 1]["_ass"]["end_ms"] == r["_ass"]["start_ms"]
        vis_lines = split_visual_lines(r["translated"])
        assert 1 <= len(vis_lines) <= 2
        assert all(_visible_len(l) <= 42 for l in vis_lines)


def test_autobalance_for_export_ass_edge_cases_tag_only_dash_and_short(monkeypatch):
    from utils.source_clean import _autobalance_for_export

    monkeypatch.setattr(storage, "load_global_config", lambda: {
        "autobalance_export_lines": True,
        "max_chars_per_line": 42,
        "max_lines": 2,
        "max_cps": 17.0,
    })

    # Tag-only visual line (e.g. {\an8}\N) does not count as a visible line and must not split.
    tag_only_cue = r"{\an8}\NFirst normal line under the limit\NSecond normal line under the limit"
    rows_tag = [_ass_dialogue_row(tag_only_cue)]
    _autobalance_for_export(rows_tag, "ass", target_lang_code="el")
    assert len(rows_tag) == 1
    assert rows_tag[0]["translated"] == tag_only_cue

    # Two-speaker ASS dash dialogue must not be split even with > 2 lines.
    dash_cue = (
        r"- First speaker says a very long sentence here.\N"
        r"- Second speaker replies with another long line.\N"
        r"- First speaker continues talking even more."
    )
    rows_dash = [_ass_dialogue_row(dash_cue)]
    _autobalance_for_export(rows_dash, "ass", target_lang_code="el")
    assert len(rows_dash) == 1
    assert rows_dash[0]["translated"] == dash_cue

    # Short cue below _MIN_SPLIT_PART_MS * len(parts) (1.5s < 3 * 700ms) must not split.
    rows_short = [_ass_dialogue_row(
        FIVE_LINE_ASS_HARD,
        timecode="00:00:01,000 --> 00:00:02,500",
        start_ms=1000,
        end_ms=2500,
    )]
    _autobalance_for_export(rows_short, "ass", target_lang_code="el")
    assert len(rows_short) == 1
    assert "\n" not in rows_short[0]["translated"]
    assert "\\N" in rows_short[0]["translated"]


def test_reconstruct_cleaned_srt_ass_export_splits_multiline_backslash_n_dialogue(env):
    from utils.source_clean import import_and_clean_srt, reconstruct_cleaned_srt
    from utils.subtitle_conformance import split_visual_lines
    import pysubs2

    long_ass = SAMPLE_ASS.replace("0:00:01.00,0:00:04.00", "0:00:01.00,0:00:09.00")
    import_and_clean_srt("TP", "E_ASS_N", long_ass, filename="video.ass")
    ep = storage.load_episode("TP", "E_ASS_N")
    data = ep["data"]
    for d in data:
        if d["_ass"]["kind"] == "dialogue":
            d["translated"] = FIVE_LINE_ASS_HARD
            d["translations"] = {"el": FIVE_LINE_ASS_HARD}
        elif d["_ass"]["kind"] == "sign":
            d["translated"] = "ΤΑΜΠΕΛΑ"
            d["translations"] = {"el": "ΤΑΜΠΕΛΑ"}

    out = reconstruct_cleaned_srt("TP", "E_ASS_N", data, "el")
    subs = pysubs2.SSAFile.from_string(out)

    dlg = sorted([e for e in subs.events if e.style == "Default"], key=lambda e: e.start)
    assert len(dlg) == 3
    assert dlg[0].start == 1000
    assert dlg[-1].end == 9000
    for i, e in enumerate(dlg):
        if i > 0:
            assert dlg[i - 1].end == e.start
        assert "\n" not in e.text
        vis_lines = split_visual_lines(e.text)
        assert 1 <= len(vis_lines) <= 2
        assert all(_visible_len(l) <= 42 for l in vis_lines)
        if len(vis_lines) > 1:
            assert "\\N" in e.text

    # Sign event stays untouched as a single event.
    assert sum(1 for e in subs.events if "ΤΑΜΠΕΛΑ" in e.text) == 1

    # Editor data remains untouched (1:1 invariant).
    dlg_data = [d for d in data if d["_ass"]["kind"] == "dialogue"]
    assert len(dlg_data) == 1
    assert dlg_data[0]["translated"] == FIVE_LINE_ASS_HARD


# ------------------------------ apply_wrapping max_lines enforcement

def test_apply_wrapping_rewraps_three_short_srt_and_ass_lines():
    from utils.subtitle_conformance import apply_wrapping, measure, split_visual_lines

    srt_three_lines = "First short line\nSecond short line\nThird short line"
    ass_three_lines = r"First short line\NSecond short line\NThird short line"

    srt_rows = [_row(srt_three_lines)]
    assert measure(srt_rows, LIMITS)["count"] == 1
    assert apply_wrapping(srt_rows, LIMITS) == 1
    srt_out_lines = split_visual_lines(srt_rows[0]["translated"])
    assert 1 <= len(srt_out_lines) <= 2
    assert all(_visible_len(l) <= 42 for l in srt_out_lines)
    assert measure(srt_rows, LIMITS)["count"] == 0

    ass_rows = [_row(ass_three_lines)]
    assert measure(ass_rows, LIMITS)["count"] == 1
    assert apply_wrapping(ass_rows, LIMITS) == 1
    ass_out = ass_rows[0]["translated"]
    assert "\n" not in ass_out
    assert "\\N" in ass_out
    ass_out_lines = split_visual_lines(ass_out)
    assert 1 <= len(ass_out_lines) <= 2
    assert all(_visible_len(l) <= 42 for l in ass_out_lines)
    assert measure(ass_rows, LIMITS)["count"] == 0


def test_apply_wrapping_max_lines_preserves_compliant_tag_only_and_dash_dialogue():
    from utils.subtitle_conformance import apply_wrapping, measure

    compliant_one = "Short single line"
    compliant_two = "First compliant line\nSecond compliant line"
    tag_only_ass = r"{\an8}\NFirst normal line\NSecond normal line"
    srt_dash_three = "- First speaker\n- Second speaker\n- First speaker again"
    ass_dash_three = r"- First speaker\N- Second speaker\N- First speaker again"

    rows = [
        _row(compliant_one),
        _row(compliant_two),
        _row(tag_only_ass),
        _row(srt_dash_three),
        _row(ass_dash_three),
    ]
    assert apply_wrapping(rows, LIMITS) == 0
    assert rows[0]["translated"] == compliant_one
    assert rows[1]["translated"] == compliant_two
    assert rows[2]["translated"] == tag_only_ass
    assert rows[3]["translated"] == srt_dash_three
    assert rows[4]["translated"] == ass_dash_three

    # Tag-only line does not trigger a line-count violation in measure either.
    assert measure([rows[2]], LIMITS)["count"] == 0


def test_apply_wrapping_balances_unfit_three_line_cue_and_measure_still_flags():
    from utils.subtitle_conformance import apply_wrapping, measure, split_visual_lines

    # ~105 chars split across 3 lines <= 42 chars each: cannot fit in 2x42,
    # so wrap_text still emits 3 balanced lines within max_chars and measure flags 3 > 2 lines.
    unfit_three = (
        "This first line is thirty-five chars\n"
        "This second line is thirty-six chars\n"
        "This third line is thirty-four chars"
    )
    rows = [{"timecode": "00:00:01,000 --> 00:00:10,000", "original": "src", "translated": unfit_three}]
    apply_wrapping(rows, LIMITS)
    out_lines = split_visual_lines(rows[0]["translated"])
    assert len(out_lines) == 3
    assert all(_visible_len(l) <= 42 for l in out_lines)

    res = measure(rows, LIMITS)
    assert res["count"] == 1
    assert any("lines" in issue for issue in res["violations"][0]["issues"])


def test_apply_output_conformance_collapses_three_short_srt_and_ass_lines():
    from services.translation.export_formatter import _apply_output_conformance
    from utils.subtitle_conformance import split_visual_lines

    srt_three = "First short line\nSecond short line\nThird short line"
    ass_three = r"First short line\NSecond short line\NThird short line"
    compliant = "First compliant line\nSecond compliant line"
    tag_only = r"{\an8}\NFirst normal line\NSecond normal line"
    dash_three = "- First speaker\n- Second speaker\n- First speaker again"

    rows = [
        {
            "timecode": "00:00:01,000 --> 00:00:05,000",
            "original": "Three short SRT lines.",
            "translated": srt_three,
            "translations": {"el": srt_three},
        },
        {
            "timecode": "00:00:06,000 --> 00:00:10,000",
            "original": "Three short ASS lines.",
            "translated": ass_three,
            "translations": {"el": ass_three},
        },
        {
            "timecode": "00:00:11,000 --> 00:00:15,000",
            "original": "Two compliant lines.",
            "translated": compliant,
            "translations": {"el": compliant},
        },
        {
            "timecode": "00:00:16,000 --> 00:00:20,000",
            "original": "Tag only plus two lines.",
            "translated": tag_only,
            "translations": {"el": tag_only},
        },
        {
            "timecode": "00:00:21,000 --> 00:00:25,000",
            "original": "Three dash lines.",
            "translated": dash_three,
            "translations": {"el": dash_three},
        },
    ]

    _apply_output_conformance(rows, "el", {"max_chars_per_line": 42, "max_lines": 2, "max_cps": 17.0})

    # SRT three-line cue collapsed to <= 2 lines.
    srt_lines = split_visual_lines(rows[0]["translated"])
    assert 1 <= len(srt_lines) <= 2
    assert all(_visible_len(l) <= 42 for l in srt_lines)
    assert rows[0]["translations"]["el"] == rows[0]["translated"]

    # ASS three-line cue collapsed to <= 2 lines preserving \N.
    ass_out = rows[1]["translated"]
    assert "\n" not in ass_out
    assert "\\N" in ass_out
    ass_lines = split_visual_lines(ass_out)
    assert 1 <= len(ass_lines) <= 2
    assert all(_visible_len(l) <= 42 for l in ass_lines)
    assert rows[1]["translations"]["el"] == ass_out

    # Compliant, tag-only, and dash-dialogue cues preserved untouched.
    assert rows[2]["translated"] == compliant
    assert rows[2]["translations"]["el"] == compliant
    assert rows[3]["translated"] == tag_only
    assert rows[3]["translations"]["el"] == tag_only
    assert rows[4]["translated"] == dash_three
    assert rows[4]["translations"]["el"] == dash_three
# -------------------- literal angle brackets & curly-brace placeholders

def test_literal_angle_bracket_comparisons_count_as_visible_text():
    from utils.subtitle_conformance import (
        apply_wrapping,
        flag_violations,
        measure_line,
        split_visual_lines,
    )

    text = "Verify that a < b and c > d before we run the test"  # 50 visible chars
    assert len(text) == 50

    m = measure_line(text, "00:00:01,000 --> 00:00:03,000")
    assert m["char_count"] == 50
    assert m["max_line_len"] == 50
    assert m["line_count"] == 1
    assert split_visual_lines(text) == [text]

    # wrap_text must wrap the 50-char comparison line under the 42-char limit.
    wrapped = wrap_text(text, 42)
    lines = wrapped.split("\n")
    assert len(lines) == 2
    assert all(_visible_len(l) <= 42 for l in lines)
    assert "a < b and c > d" in " ".join(lines)

    # flag_violations must flag the unwrapped 50-char comparison line.
    flag_rows = [{"timecode": "00:00:01,000 --> 00:00:04,000", "original": "src", "translated": text}]
    assert flag_violations(flag_rows, LIMITS) == 1
    assert flag_rows[0]["needs_review"] is True
    assert "line 50 > 42 chars" in flag_rows[0]["review_issues"]

    # apply_wrapping must wrap the overlong comparison line.
    wrap_rows = [_row(text)]
    assert apply_wrapping(wrap_rows, LIMITS) == 1
    assert "\n" in wrap_rows[0]["translated"]
    assert all(_visible_len(l) <= 42 for l in wrap_rows[0]["translated"].split("\n"))


def test_literal_curly_brace_placeholders_count_as_visible_text():
    from utils.subtitle_conformance import (
        apply_wrapping,
        flag_violations,
        measure_line,
        split_visual_lines,
    )

    text = "Sign in with {username} and {password_token} to continue!"  # 57 visible chars
    assert len(text) == 57

    m = measure_line(text, "00:00:01,000 --> 00:00:04,000")
    assert m["char_count"] == 57
    assert m["max_line_len"] == 57
    assert m["line_count"] == 1
    assert split_visual_lines(text) == [text]

    # wrap_text must wrap the 57-char placeholder cue under the 42-char limit.
    wrapped = wrap_text(text, 42)
    lines = wrapped.split("\n")
    assert len(lines) == 2
    assert all(_visible_len(l) <= 42 for l in lines)
    assert "{username}" in wrapped
    assert "{password_token}" in wrapped

    # flag_violations must flag the unwrapped 57-char placeholder cue.
    flag_rows = [_row(text)]
    assert flag_violations(flag_rows, LIMITS) == 1
    assert flag_rows[0]["needs_review"] is True
    assert "line 57 > 42 chars" in flag_rows[0]["review_issues"]

    # apply_wrapping must wrap the overlong placeholder cue.
    wrap_rows = [_row(text)]
    assert apply_wrapping(wrap_rows, LIMITS) == 1
    assert "\n" in wrap_rows[0]["translated"]
    assert all(_visible_len(l) <= 42 for l in wrap_rows[0]["translated"].split("\n"))


def test_cross_line_angle_brackets_preserve_visual_line_splits():
    from utils.subtitle_conformance import measure_line, split_visual_lines

    two_line_cmp = "Check x < 5\nand y > 10"
    assert split_visual_lines(two_line_cmp) == ["Check x < 5", "and y > 10"]
    m = measure_line(two_line_cmp, "00:00:01,000 --> 00:00:04,000")
    assert m["line_count"] == 2
    assert m["max_line_len"] == len("Check x < 5")
    assert m["char_count"] == len("Check x < 5") + len("and y > 10")

    # Even when `<a` starts with a letter, a newline before `>` prevents matching across lines.
    letter_cross_line = "Check x <a\nand y > 10"
    assert split_visual_lines(letter_cross_line) == ["Check x <a", "and y > 10"]
    m_letter = measure_line(letter_cross_line, "00:00:01,000 --> 00:00:04,000")
    assert m_letter["line_count"] == 2
    assert m_letter["char_count"] == len("Check x <a") + len("and y > 10")


def test_mixed_literal_brackets_braces_with_valid_html_and_ass_tags():
    from utils.subtitle_conformance import (
        apply_wrapping,
        flag_violations,
        measure_line,
        split_text_parts,
        split_visual_lines,
    )

    # Valid HTML & ASS tags remain zero-width while literal comparisons & placeholders count.
    mixed = (
        r'{\an8}{\i1\b1}{\}<font color="#FFFF00"><i>'
        r"User {username} saw x < 5 and score <3 and y > 10"
        r"</i></font><br/>"
    )
    visible = "User {username} saw x < 5 and score <3 and y > 10"
    m = measure_line(mixed, "00:00:01,000 --> 00:00:04,000")
    assert m["char_count"] == len(visible)
    assert m["max_line_len"] == len(visible)
    assert m["line_count"] == 1
    assert split_visual_lines(mixed) == [mixed]

    wrapped = wrap_text(mixed, 42)
    lines = wrapped.split("\n")
    assert len(lines) == 2
    assert all(_visible_len(l) <= 42 for l in lines)
    assert r"{\an8}" in wrapped
    assert r"{\i1\b1}" in wrapped
    assert '<font color="#FFFF00">' in wrapped
    assert "{username}" in wrapped
    assert "x < 5" in wrapped
    assert "<3" in wrapped

    # apply_wrapping and flag_violations both see the full visible length (> 42).
    flag_rows = [_row(mixed)]
    assert flag_violations(flag_rows, LIMITS) == 1
    assert f"line {len(visible)} > 42 chars" in flag_rows[0]["review_issues"]

    wrap_rows = [_row(mixed)]
    assert apply_wrapping(wrap_rows, LIMITS) == 1
    assert all(_visible_len(l) <= 42 for l in wrap_rows[0]["translated"].split("\n"))

    # Plain {placeholder} does not swallow an HTML tag during split_text_parts balancing.
    brace_with_html = (
        "Notice {prefix <i>this very long italicized explanation with {username} "
        "and x < 5 that definitely exceeds two full lines and must split across cues</i>}"
    )
    parts = split_text_parts(brace_with_html, 42, 2)
    assert len(parts) == 2
    assert parts[0].endswith("</i>")
    assert parts[1].startswith("<i>")

# ---------------- ASS override carry-over across split continuation cues


def test_split_text_parts_carries_mid_cue_italic_and_multipart_ass_overrides():
    from utils.subtitle_conformance import split_text_parts

    # Mid-cue {\i1} starts in part 0 and must be carried onto part 1, while part 0 gets no {\i0}.
    mid_cue = (
        "He looked around the room and said "
        r"{\i1}that nobody should ever forget what happened on that stormy night "
        r"in the city{\i0}"
    )
    parts = split_text_parts(mid_cue, 42, 2)
    assert len(parts) == 2
    assert not parts[0].startswith(r"{\i1}")
    assert r"{\i1}" in parts[0]
    assert not parts[0].endswith(r"{\i0}")
    assert parts[1].startswith(r"{\i1}")
    assert parts[1].endswith(r"{\i0}")

    # Multi-part (3+ parts) split carries active overrides onto every continuation part.
    multi_ass = r"{\an8\i1}" + LONG_EN_5LINE + r"{\i0}"
    multi_parts = split_text_parts(multi_ass, 42, 2)
    assert len(multi_parts) >= 3
    assert multi_parts[0].startswith(r"{\an8\i1}")
    assert not multi_parts[0].endswith(r"{\i0}")
    for p in multi_parts[1:]:
        assert p.startswith(r"{\an8\i1}")
    assert multi_parts[-1].endswith(r"{\i0}")


def test_split_text_parts_carries_combined_ass_styles_and_replaces_state_groups():
    from utils.subtitle_conformance import _balance_html_tags_across_parts, split_text_parts

    # Combined block with font name containing spaces, alignment, color, and bold.
    styled = r"{\an8\fnArial Unicode MS\fs24\c&H00FFFF&\b1}" + LONG_EN_3LINE
    parts = split_text_parts(styled, 42, 2)
    assert len(parts) == 2
    assert parts[1].startswith(r"{\an8\fnArial Unicode MS\fs24\c&H00FFFF&\b1}")

    # Newer command in same state group replaces prior command (\c -> \1c, \fr -> \frz, \1a -> \alpha).
    balanced = _balance_html_tags_across_parts([
        r"{\c&H0000FF&\fr10\1a&H00&}first {\1c&H00FF00&\frz20\alpha&H80&}more",
        "second part",
    ])
    assert balanced[1] == r"{\1c&H00FF00&\frz20\alpha&H80&}second part"

    # Toggle resets (\i0, \b0, \u0, \s0, empty \i) and empty property resets (\c, \fs) clear active state.
    cleared = _balance_html_tags_across_parts([
        r"{\an8\i1\b1\u1\s1\c&H00FF00&\fs28}first {\i0\b0\u0\s0\c\fs}end",
        "second part",
    ])
    assert cleared[1] == r"{\an8}second part"

    cleared_empty_toggle = _balance_html_tags_across_parts([
        r"{\i1\b700}first {\i\b}end",
        "second part",
    ])
    assert cleared_empty_toggle[1] == "second part"


def test_split_text_parts_handles_ass_reset_and_named_style_reset():
    from utils.subtitle_conformance import _balance_html_tags_across_parts

    # Bare \r clears non-line-wide overrides while preserving line-wide overrides like \an8.
    after_bare_r = _balance_html_tags_across_parts([
        r"{\an8\i1\c&H00FF00&}first {\r}reset",
        "second part",
    ])
    assert after_bare_r[1] == r"{\an8}second part"

    # \rStyleName stays active across splits until a later \r clears it.
    named_reset = _balance_html_tags_across_parts([
        r"{\an8\i1}first {\rAltStyle\b1}named",
        r"middle {\r}plain",
        "third part",
    ])
    assert named_reset[1] == r"{\an8\rAltStyle\b1}middle {\r}plain"
    assert named_reset[2] == r"{\an8}third part"


def test_split_text_parts_ignores_ass_comments_and_time_dependent_commands():
    from utils.subtitle_conformance import _balance_html_tags_across_parts

    # Plain {comment} blocks are ignored; commands after leading comment text are still tracked.
    comment_parts = _balance_html_tags_across_parts([
        r"{translator note}first {inline note\i1}italic",
        "second part",
    ])
    assert comment_parts[1] == r"{\i1}second part"

    only_comment = _balance_html_tags_across_parts([
        "{just a comment}first part",
        "second part",
    ])
    assert only_comment[1] == "second part"

    # Time-dependent commands (\t, \fad, \fade, \k, \K, \kf, \ko) are never carried onto continuations.
    animated = _balance_html_tags_across_parts([
        r"{\an8\fad(200,200)\fade(0,255,255,0,500,1000,1500)\t(0,500,\fscx120)\k50\K30\kf20\ko10\i1}first",
        "second part",
    ])
    assert animated[1] == r"{\an8\i1}second part"


def test_autobalance_for_export_ass_carries_overrides_and_preserves_weights(monkeypatch):
    from utils.source_clean import _autobalance_for_export

    monkeypatch.setattr(storage, "load_global_config", lambda: {
        "autobalance_export_lines": True,
        "max_chars_per_line": 42,
        "max_lines": 2,
        "max_cps": 17.0,
    })

    plain_rows = [_ass_dialogue_row(LONG_EN_3LINE)]
    ass_text = r"{\an8\i1}" + LONG_EN_3LINE + r"{\i0}"
    ass_rows = [_ass_dialogue_row(ass_text)]

    _autobalance_for_export(plain_rows, "ass", target_lang_code="el")
    _autobalance_for_export(ass_rows, "ass", target_lang_code="el")

    assert len(plain_rows) == 2
    assert len(ass_rows) == 2
    assert [r["timecode"] for r in ass_rows] == [r["timecode"] for r in plain_rows]
    assert ass_rows[0]["translated"].startswith(r"{\an8\i1}")
    assert not ass_rows[0]["translated"].endswith(r"{\i0}")
    assert ass_rows[1]["translated"].startswith(r"{\an8\i1}")
    assert ass_rows[1]["translated"].endswith(r"{\i0}")
    assert ass_rows[1]["translations"]["el"] == ass_rows[1]["translated"]


@pytest.mark.parametrize(
    "text,proclitic",
    [
        ("Δεν κατάλαβα ακριβώς πότε θα φύγουμε από το σπίτι μας.", "θα"),
        ("Είμαι βέβαιος πως πρέπει να μιλήσουμε γρήγορα σήμερα.", "να"),
        ("Μπορείς να μου δώσεις το μεγάλο βιβλίο του δασκάλου;", "το"),
        ("Πήγαμε όλοι μαζί για να βρούμε την παλιά εκκλησία.", "την"),
        ("Αυτός είναι ένας φίλος από την παλιά μας γειτονιά.", "από"),
        ("Πρέπει να προσέχουμε πολύ και να μείνουμε ενωμένοι.", "και"),
    ],
)
def test_wrap_text_penalizes_stranding_greek_proclitics_at_line_end(text, proclitic):
    from utils.subtitle_conformance import _GREEK_PROCLITICS

    assert proclitic in _GREEK_PROCLITICS
    out = wrap_text(text, 42, 2, target_lang_code="el")
    lines = out.split("\n")
    assert len(lines) == 2
    assert all(_visible_len(l) <= 42 for l in lines)
    last_word_line1 = lines[0].split()[-1].lower()
    assert last_word_line1 not in _GREEK_PROCLITICS, (lines, last_word_line1)




