"""Tests for brace safety in ASS text output (utils.ass_parser)."""

import os
import sys
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from utils import ass_parser
from utils.ass_parser import (
    _plain_to_ass_text,
    ass_text_to_dialogue_srt,
    parse_ass,
    reconstruct_ass,
    strip_ass_overrides_to_plain_text,
)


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


_ASS_HEADER = (
    "[Script Info]\n"
    "Title: Sample\n"
    "ScriptType: v4.00+\n"
    "PlayResX: 1920\n"
    "PlayResY: 1080\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
    "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
    "Style: Sign,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
)


def _assert_balanced_ass_braces(text: str) -> None:
    """Assert that ASS curly braces are balanced with no nesting (depth 0 or 1)."""
    depth = 0
    for ch in text:
        if ch == "{":
            depth += 1
            assert depth == 1, f"Nested open brace in {text!r}"
        elif ch == "}":
            depth -= 1
            assert depth == 0, f"Unmatched close brace in {text!r}"
    assert depth == 0, f"Unclosed open brace in {text!r}"


def _dialogue_texts(ass_content: str):
    texts = []
    for line in ass_content.splitlines():
        if line.startswith("Dialogue:"):
            # Format has 9 commas before Text
            parts = line.split(",", 9)
            texts.append(parts[9])
    return texts


def test_parse_ass_strips_unclosed_source_override_tails():
    sample_ass = (
        _ASS_HEADER
        + "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\i1Hello world\n"
        + "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,Wait for me{\\i0\n"
        + "Dialogue: 0,0:00:07.00,0:00:09.00,Default,,0,0,0,,{\\an8\\i1Hello again\n"
        + "Dialogue: 0,0:00:10.00,0:00:12.00,Default,,0,0,0,,{\\pos(100,200)Pinned sign\n"
    )
    entries = parse_ass(sample_ass)
    assert [e["original"] for e in entries] == [
        "Hello world",
        "Wait for me",
        "Hello again",
        "Pinned sign",
    ]
    for e in entries:
        assert "{" not in e["original"] and "}" not in e["original"]
        assert "\\i1" not in e["original"] and "\\i0" not in e["original"]
        assert "\\an8" not in e["original"] and "\\pos" not in e["original"]


def test_parse_ass_normalizes_nested_prefix_braces():
    sample_ass = (
        _ASS_HEADER
        + "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{{\\i1}First line{\\i0}\n"
        + "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,{\\an8{\\i1}Second line\n"
    )
    entries = parse_ass(sample_ass)
    assert len(entries) == 2
    assert entries[0]["_ass"]["prefix_tags"] == "{\\i1}"
    assert entries[0]["_ass"]["suffix_tags"] == "{\\i0}"
    assert entries[0]["original"] == "First line"

    assert entries[1]["_ass"]["prefix_tags"] == "{\\an8\\i1}"
    assert entries[1]["_ass"]["suffix_tags"] == ""
    assert entries[1]["original"] == "Second line"

    entries[0]["translated"] = "Πρώτη γραμμή"
    entries[1]["translated"] = "Δεύτερη γραμμή"
    out = reconstruct_ass(entries, original_content=sample_ass)
    texts = _dialogue_texts(out)
    assert texts == ["{\\i1}Πρώτη γραμμή{\\i0}", "{\\an8\\i1}Δεύτερη γραμμή"]
    for t in texts:
        _assert_balanced_ass_braces(t)


def test_plain_to_ass_text_strips_override_blocks_and_truncated_tags():
    assert _plain_to_ass_text("{\\an8}Κάτι άλλο;") == "Κάτι άλλο;"
    assert _plain_to_ass_text("{\\i1}Hello{\\i0}") == "Hello"
    assert _plain_to_ass_text("{{\\an8}Hello") == "Hello"
    assert _plain_to_ass_text("{\\an8{\\i1}Hello") == "Hello"
    assert _plain_to_ass_text("{\\i1Hello world") == "Hello world"
    assert _plain_to_ass_text("{\\i1Hello {world}") == "Hello world"
    assert _plain_to_ass_text("Wait for me{\\i0") == "Wait for me"
    assert _plain_to_ass_text("Hello {\\pos(100,200") == "Hello "
    assert _plain_to_ass_text("{\\c&H00FF00&Green") == "Green"
    # Non-override braces still preserve inner words
    assert _plain_to_ass_text("a {b} c") == "a b c"
    assert _plain_to_ass_text("Keep {this} word") == "Keep this word"
    assert _plain_to_ass_text("x {y") == "x y"


def test_sanitize_translation_text_and_ass_reconstruct_interaction():
    from utils.text_normalize import sanitize_translation_text

    # Valid leading {\an8} is still preserved by sanitize_translation_text for SRT
    sanitized_valid = sanitize_translation_text(r"{\an8}Anything besides this? -> Κάτι άλλο;")
    assert sanitized_valid == r"{\an8}Κάτι άλλο;"

    # Malformed nested prefix is NOT captured/re-attached by _sanitize_line
    sanitized_nested = sanitize_translation_text(r"{\an8{\i1}Anything besides this? -> Κάτι άλλο;")
    assert sanitized_nested == "Κάτι άλλο;"

    # Passing sanitized_valid (carrying {\an8}) into ASS export must not leak literal \an8
    sample_ass = (
        _ASS_HEADER
        + "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\an8}Anything besides this?\n"
    )
    entries = parse_ass(sample_ass)
    entries[0]["translated"] = sanitized_valid
    out = reconstruct_ass(entries, original_content=sample_ass)
    texts = _dialogue_texts(out)
    assert texts == ["{\\an8}Κάτι άλλο;"]
    _assert_balanced_ass_braces(texts[0])


def test_reconstruct_ass_all_three_paths_sanitize_legacy_and_translated_tags():
    sample_ass = (
        _ASS_HEADER
        + "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{{\\i1}Original line{\\i0}\n"
    )

    # Path 1: index-less / plain-rows fallback with original_content
    plain_entries = [{"id": "1", "original": "Original line", "translated": "{\\an8}Translated{\\i0"}]
    out_plain = reconstruct_ass(plain_entries, original_content=sample_ass)
    texts_plain = _dialogue_texts(out_plain)
    assert texts_plain == ["{\\i1}Translated{\\i0}"]
    _assert_balanced_ass_braces(texts_plain[0])

    # Path 2: indexed path with legacy stored malformed _ass.prefix_tags / suffix_tags
    legacy_indexed = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": "Original line",
            "translated": "{\\an8}Translated{\\i0",
            "_ass": {
                "index": 0,
                "translatable": True,
                "kind": "dialogue",
                "prefix_tags": "{\\an8{\\i1}",
                "suffix_tags": "{{\\i0}",
                "start_ms": 1000,
                "end_ms": 3000,
            },
        }
    ]
    out_indexed = reconstruct_ass(legacy_indexed, original_content=sample_ass)
    texts_indexed = _dialogue_texts(out_indexed)
    assert texts_indexed == ["{\\an8\\i1}Translated{\\i0}"]
    _assert_balanced_ass_braces(texts_indexed[0])

    # Path 3: fallback without original_content and legacy malformed _ass metadata
    out_no_orig = reconstruct_ass(legacy_indexed, original_content=None)
    texts_no_orig = _dialogue_texts(out_no_orig)
    assert texts_no_orig == ["{\\an8\\i1}Translated{\\i0}"]
    _assert_balanced_ass_braces(texts_no_orig[0])


def test_reconstruct_ass_sign_fit_sanitizes_legacy_nested_prefix():
    sample_ass = (
        _ASS_HEADER
        + "Dialogue: 0,0:00:01.00,0:00:03.00,Sign,,0,0,0,,{{\\an5\\pos(960,540)\\fs60}OPEN\n"
    )
    legacy_sign = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": "OPEN",
            "translated": "{\\an8}Αυτό είναι ένα πολύ μακρύ κείμενο πινακίδας που χρειάζεται προσαρμογή{\\i0",
            "_ass": {
                "index": 0,
                "translatable": True,
                "kind": "sign",
                "prefix_tags": "{{\\an5\\pos(960,540)\\fs60}",
                "suffix_tags": "{{\\r}",
                "start_ms": 1000,
                "end_ms": 3000,
            },
        }
    ]
    out = reconstruct_ass(legacy_sign, original_content=sample_ass)
    texts = _dialogue_texts(out)
    assert len(texts) == 1
    _assert_balanced_ass_braces(texts[0])
    assert "{{" not in texts[0]
    assert "\\an8" not in texts[0]
    assert "\\i0" not in texts[0]


def test_reconcile_prefix_tags_keeps_balanced_braces_and_omits_empty_blocks():
    """Reconciling malformed/nested legacy prefix_tags against dropped inline resets
    must never leave unbalanced braces or empty '{}' blocks across any export branch."""
    sample_ass = (
        _ASS_HEADER
        + "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{{\\alpha&HFF&}Hidden{\\alpha&H00&} visible\n"
        + "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,{\\pos(960,540){\\i1}Pinned{\\i0} text\n"
    )

    # Path 1: plain-row fallback with original_content
    plain_rows = [
        {"id": "1", "original": "Hidden visible", "translated": "Ορατό κείμενο"},
        {"id": "2", "original": "Pinned text", "translated": "Καρφιτσωμένο κείμενο"},
    ]
    out_plain = reconstruct_ass(plain_rows, original_content=sample_ass)
    texts_plain = _dialogue_texts(out_plain)
    assert texts_plain == ["Ορατό κείμενο", "{\\pos(960,540)}Καρφιτσωμένο κείμενο"]
    for t in texts_plain:
        _assert_balanced_ass_braces(t)
        assert "{}" not in t

    # Legacy entries carrying malformed nested prefix_tags and inline_tags_dropped
    legacy_entries = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": "Hidden visible",
            "translated": "Ορατό κείμενο",
            "_ass": {
                "index": 0,
                "translatable": True,
                "kind": "dialogue",
                "prefix_tags": "{{\\alpha&HFF&}",
                "suffix_tags": "",
                "inline_tags_dropped": ["{{\\alpha&H00&}"],
                "start_ms": 1000,
                "end_ms": 3000,
            },
        },
        {
            "id": "2",
            "timecode": "00:00:04,000 --> 00:00:06,000",
            "original": "Pinned text",
            "translated": "Καρφιτσωμένο κείμενο",
            "_ass": {
                "index": 1,
                "translatable": True,
                "kind": "dialogue",
                "prefix_tags": "{\\pos(960,540){\\i1}{\\c&H0000FF&}",
                "suffix_tags": "",
                "inline_tags_dropped": ["{\\r}"],
                "start_ms": 4000,
                "end_ms": 6000,
            },
        },
    ]

    # Path 2: indexed with original_content
    out_indexed = reconstruct_ass(legacy_entries, original_content=sample_ass)
    texts_indexed = _dialogue_texts(out_indexed)
    assert texts_indexed == ["Ορατό κείμενο", "{\\pos(960,540)}Καρφιτσωμένο κείμενο"]
    for t in texts_indexed:
        _assert_balanced_ass_braces(t)
        assert "{}" not in t

    # Path 3: fallback without original_content
    out_no_orig = reconstruct_ass(legacy_entries, original_content=None)
    texts_no_orig = _dialogue_texts(out_no_orig)
    assert texts_no_orig == ["Ορατό κείμενο", "{\\pos(960,540)}Καρφιτσωμένο κείμενο"]
    for t in texts_no_orig:
        _assert_balanced_ass_braces(t)
        assert "{}" not in t


def test_strip_ass_overrides_to_plain_text_handles_malformed_braces_and_escapes():
    assert strip_ass_overrides_to_plain_text("") == ""
    assert strip_ass_overrides_to_plain_text("{\\i1Hello world") == "Hello world"
    assert strip_ass_overrides_to_plain_text("{\\i1Hello {world}") == "Hello world"
    assert strip_ass_overrides_to_plain_text("Keep {this} word") == "Keep this word"
    assert strip_ass_overrides_to_plain_text("{{\\an8}Hello") == "Hello"
    assert strip_ass_overrides_to_plain_text("{\\an8{\\i1}Hello") == "Hello"
    assert strip_ass_overrides_to_plain_text(r"{\i1}Line 1\NLine 2\nLine\h3{\i0}") == "Line 1\nLine 2\nLine 3"
    assert strip_ass_overrides_to_plain_text("{\\i1}{\\i0}") == ""


def test_ass_text_to_dialogue_srt_brace_safety_and_filtering():
    sample_ass = (
        _ASS_HEADER
        + "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\i1Hello world\n"
        + "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,{\\i1Hello {world}\n"
        + "Dialogue: 0,0:00:07.00,0:00:09.00,Default,,0,0,0,,Keep {this} word\n"
        + "Dialogue: 0,0:00:10.00,0:00:12.00,Default,,0,0,0,,{\\an8{\\i1}Nested\\Nline\\nbreak\\hspace\n"
        + "Dialogue: 0,0:00:10.00,0:00:12.00,Default,,0,0,0,,{{\\an8}Nested\\Nline\\nbreak\\hspace\n"
        + "Dialogue: 0,0:00:13.00,0:00:15.00,Default,,0,0,0,,{\\i1}{\\i0}\n"
        + "Dialogue: 0,0:00:16.00,0:00:18.00,Sign,,0,0,0,,{\\pos(100,200)}ON SCREEN SIGN\n"
        + "Dialogue: 0,0:00:19.00,0:00:21.00,Default,,0,0,0,,{\\k50}Ka{\\k50}ra\n"
        + "Dialogue: 0,0:00:22.00,0:00:24.00,Default,,0,0,0,,{\\p1}m 0 0 l 10 10{\\p0}\n"
    )
    srt = ass_text_to_dialogue_srt(sample_ass)
    expected = (
        "1\n00:00:01,000 --> 00:00:03,000\nHello world\n\n"
        "2\n00:00:04,000 --> 00:00:06,000\nHello world\n\n"
        "3\n00:00:07,000 --> 00:00:09,000\nKeep this word\n\n"
        "4\n00:00:10,000 --> 00:00:12,000\nNested\nline\nbreak space\n"
    )
    assert srt == expected


def test_ass_text_to_dialogue_srt_collapses_internal_blank_lines_and_round_trips():
    from utils.srt_parser import parse_srt

    sample_ass = (
        _ASS_HEADER
        + "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,Line 1\\N\\NLine 2\n"
        + "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,Line 1\\NLine 2\n"
        + "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,Alpha\\N   \\N\t\\NBeta\n"
        + "Dialogue: 0,0:00:07.00,0:00:09.00,Default,,0,0,0,,{\\i1}\\N\\NTop\\N\\N\\NBottom\\N{\\i0}\n"
        + "Dialogue: 0,0:00:10.00,0:00:12.00,Default,,0,0,0,,\\N \\h \\N\n"
    )
    srt = ass_text_to_dialogue_srt(sample_ass)
    parsed = parse_srt(srt)
    assert [c["id"] for c in parsed] == ["1", "2", "3"]
    assert [c["timecode"] for c in parsed] == [
        "00:00:01,000 --> 00:00:03,000",
        "00:00:04,000 --> 00:00:06,000",
        "00:00:07,000 --> 00:00:09,000",
    ]
    assert [c["original"] for c in parsed] == [
        "Line 1\nLine 2",
        "Alpha\nBeta",
        "Top\nBottom",
    ]


def test_tokenize_unclosed_override_before_later_braces_preserves_visible_text():
    """Unclosed override tags must never swallow visible text before a later brace block,
    while pure nested override prefixes still normalize into one balanced tag token."""
    assert ass_parser._tokenize("{\\i1Hello world{\\i0}") == [
        ("text", "Hello world"),
        ("tag", "{\\i0}"),
    ]
    assert ass_parser._tokenize("{\\i1Hello {\\i0}world") == [
        ("text", "Hello "),
        ("tag", "{\\i0}"),
        ("text", "world"),
    ]
    assert ass_parser._tokenize("{\\i1Hello {world}") == [
        ("text", "Hello world"),
    ]
    assert ass_parser._tokenize("{\\pos(100,200)Warning {\\c&H0000FF&}Danger") == [
        ("text", "Warning "),
        ("tag", "{\\c&H0000FF&}"),
        ("text", "Danger"),
    ]
    # Unclosed override in the middle between two closed overrides
    assert ass_parser._tokenize("{\\an8}Hello {\\i1world{\\i0}") == [
        ("tag", "{\\an8}"),
        ("text", "Hello world"),
        ("tag", "{\\i0}"),
    ]
    # Pure nested override prefixes with no intervening visible text stay a single tag token
    assert ass_parser._tokenize("{{\\i1}First line{\\i0}") == [
        ("tag", "{\\i1}"),
        ("text", "First line"),
        ("tag", "{\\i0}"),
    ]
    assert ass_parser._tokenize("{\\an8{\\i1}Second line") == [
        ("tag", "{\\an8\\i1}"),
        ("text", "Second line"),
    ]
    assert ass_parser._tokenize("{\\r{\\i1}Reset italic") == [
        ("tag", "{\\r\\i1}"),
        ("text", "Reset italic"),
    ]


def test_parse_and_reconstruct_unclosed_override_before_later_brace_blocks():
    """Malformed ASS cues with an unclosed override before a later '{...}' block must
    stay translatable with intact visible text, accurate inline tag detection, and
    balanced braces after reconstruction."""
    sample_ass = (
        _ASS_HEADER
        + "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\i1Hello world{\\i0}\n"
        + "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,{\\i1Hello {\\i0}world\n"
        + "Dialogue: 0,0:00:07.00,0:00:09.00,Default,,0,0,0,,{\\i1Hello {world}\n"
        + "Dialogue: 0,0:00:10.00,0:00:12.00,Sign,,0,0,0,,{\\pos(100,200)Warning {\\c&H0000FF&}Danger\n"
    )

    entries = parse_ass(sample_ass)
    assert len(entries) == 4

    assert [e["original"] for e in entries] == [
        "Hello world",
        "Hello world",
        "Hello world",
        "Warning Danger",
    ]
    assert [e["_ass"]["translatable"] for e in entries] == [True, True, True, True]
    assert [e["_ass"]["reason"] for e in entries] == ["dialogue", "dialogue", "dialogue", "sign"]
    assert [e["_ass"]["prefix_tags"] for e in entries] == ["", "", "", ""]
    assert [e["_ass"]["suffix_tags"] for e in entries] == ["{\\i0}", "", "", ""]
    assert [e["_ass"]["inline_tags_dropped"] for e in entries] == [
        [],
        ["{\\i0}"],
        [],
        ["{\\c&H0000FF&}"],
    ]
    assert [e["needs_review"] for e in entries] == [False, True, False, True]

    translations = [
        "Γεια σου κόσμε",
        "Γεια σου κόσμε",
        "Γεια σου κόσμε",
        "Προειδοποίηση Κίνδυνος",
    ]
    for entry, tr in zip(entries, translations):
        entry["translated"] = tr

    # Indexed reconstruction with original_content
    out_indexed = reconstruct_ass(entries, original_content=sample_ass)
    texts_indexed = _dialogue_texts(out_indexed)
    assert texts_indexed == [
        "Γεια σου κόσμε{\\i0}",
        "Γεια σου κόσμε",
        "Γεια σου κόσμε",
        "Προειδοποίηση Κίνδυνος",
    ]
    for t in texts_indexed:
        _assert_balanced_ass_braces(t)

    # Plain-row reconstruction with original_content
    plain_rows = [
        {"id": e["id"], "timecode": e["timecode"], "original": e["original"], "translated": e["translated"]}
        for e in entries
    ]
    out_plain = reconstruct_ass(plain_rows, original_content=sample_ass)
    texts_plain = _dialogue_texts(out_plain)
    assert texts_plain == texts_indexed
    for t in texts_plain:
        _assert_balanced_ass_braces(t)


def test_strip_unclosed_override_nested_parens_and_multiword_font():
    """Unclosed overrides with nested parenthesized transforms or multi-word \\fn font
    names must strip cleanly without leaking syntax or swallowing trailing dialogue."""
    # Nested parenthesized tags inside \t(...)
    assert strip_ass_overrides_to_plain_text("{\\t(0,500,\\clip(0,0,100,100))Hello world") == "Hello world"
    assert strip_ass_overrides_to_plain_text("{\\t(0,500,\\clip(0,0,100,100)\\fscx120)Hello world") == "Hello world"
    assert strip_ass_overrides_to_plain_text("{\\t(0,500,\\clip(0,0,100,100))") == ""
    assert strip_ass_overrides_to_plain_text("{\\t(0,500,\\clip(0,0") == ""
    assert strip_ass_overrides_to_plain_text("Hello {\\t(0,500,\\clip(0,0") == "Hello"

    # Multi-word \fn font names bounded by another override command
    assert strip_ass_overrides_to_plain_text("{\\fnFontin Sans\\i1Hello") == "Hello"
    assert strip_ass_overrides_to_plain_text("{\\fnFontin Sans\\i1") == ""
    assert strip_ass_overrides_to_plain_text("{\\fnFontin Sans Rg\\pos(960,800)Hello") == "Hello"

    # Trailing unclosed \fn without a following override command must not swallow dialogue
    assert strip_ass_overrides_to_plain_text("{\\fnArial Hello world") == "Hello world"
    assert strip_ass_overrides_to_plain_text("{\\fnArial Hello {world}") == "Hello world"
    assert strip_ass_overrides_to_plain_text("{\\fnArial Hello\\Nworld") == "Hello\nworld"
    assert strip_ass_overrides_to_plain_text("{\\fn.VnClarendon Hello") == "Hello"
    assert strip_ass_overrides_to_plain_text("Keep {this} word") == "Keep this word"

    # _plain_to_ass_text and _tokenize consistency
    assert _plain_to_ass_text("{\\t(0,500,\\clip(0,0,100,100))Hello world") == "Hello world"
    assert _plain_to_ass_text("{\\fnFontin Sans\\i1Hello") == "Hello"
    assert _plain_to_ass_text("{\\fnArial Hello world") == " Hello world"
    assert ass_parser._tokenize("{\\fnFontin Sans{\\i1}Hello") == [
        ("tag", "{\\fnFontin Sans\\i1}"),
        ("text", "Hello"),
    ]
    assert ass_parser._tokenize("{\\t(0,500,\\clip(0,0,100,100)){\\i1}Hello") == [
        ("tag", "{\\t(0,500,\\clip(0,0,100,100))\\i1}"),
        ("text", "Hello"),
    ]


def test_unclosed_nested_transform_no_catastrophic_backtracking():
    """Pathological truncated nested transforms must run in linear time without backtracking."""
    import time

    truncated_eol = "{\\t(" + "0,500,\\clip(" * 200 + "0,0"
    truncated_with_text = truncated_eol + " Hello world"

    t0 = time.perf_counter()
    assert strip_ass_overrides_to_plain_text(truncated_eol) == ""
    res = strip_ass_overrides_to_plain_text(truncated_with_text)
    elapsed = time.perf_counter() - t0

    assert "Hello world" in res
    assert elapsed < 0.5, f"Regex took too long ({elapsed:.3f}s), possible backtracking"





