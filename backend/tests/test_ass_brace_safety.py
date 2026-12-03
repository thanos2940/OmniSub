"""Tests for brace safety in ASS text output (utils.ass_parser)."""

import os
import sys
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from utils import ass_parser
from utils.ass_parser import _plain_to_ass_text, parse_ass, reconstruct_ass


def test_plain_to_ass_text_removes_braces():
    res1 = _plain_to_ass_text("a {b} c")
    assert "{" not in res1 and "}" not in res1
    assert res1 == "a b c"

    res2 = _plain_to_ass_text("x {y")
    assert "{" not in res2 and "}" not in res2
    assert res2 == "x y"

    res3 = _plain_to_ass_text("x }y")
    assert "{" not in res3 and "}" not in res3
    assert res3 == "x y"


def test_plain_to_ass_text_preserves_newlines_as_ass_break():
    assert _plain_to_ass_text("line1\nline2") == "line1\\Nline2"
    assert _plain_to_ass_text("line1\r\nline2") == "line1\\Nline2"


def test_plain_to_ass_text_leaves_plain_text_unchanged():
    assert _plain_to_ass_text("Hello world") == "Hello world"
    assert _plain_to_ass_text("This is 100% fine.") == "This is 100% fine."


def test_reconstruct_ass_with_stray_brace_and_trailing_tag():
    """A translation containing a stray '{' on a line with a trailing tag block
    must not turn the dialogue into an override block."""
    sample_ass = (
        "[Script Info]\n"
        "Title: Sample\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1920\n"
        "PlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\i1}Original dialogue{\\i0}\n"
    )

    entries = parse_ass(sample_ass)
    assert len(entries) == 1
    assert entries[0]["_ass"]["prefix_tags"] == "{\\i1}"
    assert entries[0]["_ass"]["suffix_tags"] == "{\\i0}"

    # Stray open brace in translation
    entries[0]["translated"] = "Translated {with stray open brace"

    out = reconstruct_ass(entries, original_content=sample_ass)

    # The stray brace was removed, so the text is outside of any override block
    assert "{\\i1}Translated with stray open brace{\\i0}" in out
    # Verify no accidental "{with stray open brace..." block exists
    assert "{with" not in out
