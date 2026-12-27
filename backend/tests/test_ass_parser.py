"""Tests for the first-version ASS subtitle adapter."""

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from utils import ass_parser
from utils import subtitle_io


SAMPLE_ASS = """\
[Script Info]
Title: Sample
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1
Style: Sign,Arial,36,&H00FFFF00,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:02.00,0:00:04.00,Default,Alice,0,0,0,,Are you sure about this?
Dialogue: 0,0:00:05.00,0:00:07.00,Default,Bob,0,0,0,,{\\pos(960,820)}I am absolutely certain.
Dialogue: 0,0:00:01.00,0:00:03.50,Sign,,0,0,0,,{\\an8\\pos(960,80)}WELCOME TO TOKYO
Dialogue: 0,0:00:08.00,0:00:10.00,Default,Carol,0,0,0,,Wait, {\\i1}what{\\i0} did you say?
Comment: 0,0:00:00.00,0:00:00.00,Default,,0,0,0,,this is a translator note
Dialogue: 0,0:00:11.00,0:00:14.00,Default,,0,0,0,,{\\k20}は{\\k15}じ{\\k25}め
"""


def test_parse_returns_srt_compatible_shape():
    entries = ass_parser.parse_ass(SAMPLE_ASS)
    assert entries, "expected parsed entries"
    for e in entries:
        assert set(["id", "timecode", "original", "translated",
                    "is_edited", "needs_review"]).issubset(e.keys())
        assert "-->" in e["timecode"]
    # Comment events are not surfaced for translation.
    assert all("translator note" not in e["original"] for e in entries)


def test_entries_sorted_by_start_and_renumbered():
    entries = ass_parser.parse_ass(SAMPLE_ASS)
    # The sign starts at 0:00:01 so it should sort first.
    assert entries[0]["original"] == "WELCOME TO TOKYO"
    assert [e["id"] for e in entries] == [str(i) for i in range(1, len(entries) + 1)]


def test_leading_position_tag_is_stripped_from_translatable_text():
    entries = ass_parser.parse_ass(SAMPLE_ASS)
    bob = next(e for e in entries if "certain" in e["original"])
    assert bob["original"] == "I am absolutely certain."
    assert bob["_ass"]["prefix_tags"] == "{\\pos(960,820)}"
    assert bob["_ass"]["translatable"] is True


def test_inline_tag_line_flagged_for_review():
    entries = ass_parser.parse_ass(SAMPLE_ASS)
    carol = next(e for e in entries if "did you say" in e["original"])
    assert carol["needs_review"] is True
    assert carol["_ass"]["inline_tags_dropped"] == ["{\\i1}", "{\\i0}"]


def test_karaoke_is_passthrough_not_translatable():
    entries = ass_parser.parse_ass(SAMPLE_ASS)
    kara = next(e for e in entries if e["_ass"]["kind"] == "karaoke")
    assert kara["_ass"]["translatable"] is False
    assert kara["needs_review"] is False


def test_romaji_karaoke_style_is_passthrough():
    """Karaoke templaters emit thousands of per-syllable events that carry \\pos/\\t but
    no \\k tag; keyed off the *style* name ("...Romaji...") they must be passthrough, not
    translated as signs (regression: a real episode had 5432 such events)."""
    ass = (
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Opening1-Romaji-L1,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Real dialogue line\n"
        "Dialogue: 0,0:00:05.00,0:00:05.58,Opening1-Romaji-L1,,0,0,0,,{\\an5\\pos(463,68)\\t(0,60,\\fr0.02)}ko\n"
    )
    entries = ass_parser.parse_ass(ass)
    dialogue = next(e for e in entries if "Real dialogue" in e["original"])
    romaji = next(e for e in entries if e["_ass"]["style"] == "Opening1-Romaji-L1")
    assert dialogue["_ass"]["translatable"] is True
    assert romaji["_ass"]["kind"] == "karaoke"
    assert romaji["_ass"]["translatable"] is False


def test_sign_classified_but_translatable():
    entries = ass_parser.parse_ass(SAMPLE_ASS)
    sign = next(e for e in entries if e["original"] == "WELCOME TO TOKYO")
    assert sign["_ass"]["kind"] == "sign"
    assert sign["_ass"]["translatable"] is True


# Goal: karaoke/effect events are passthrough; signs, moving text and on-screen written
# text (books/panels/screens) stay translatable. `_classify(style, text, effect)`.
@pytest.mark.parametrize("style,text,effect,expected_kind", [
    # --- karaoke / effect typesetting -> passthrough ---
    ("Opening1-Romaji-L1", "{\\an5\\pos(463,68)\\t(0,60,\\fr2)}ko", "fx", "karaoke"),  # templater fx marker
    ("OP-Romaji", "{\\pos(1,2)}ka", "", "karaoke"),                                     # romaji style, no \k
    ("ED2-Kanji", "{\\pos(1,2)}空", "", "karaoke"),                                # kanji syllable layer
    ("Default", "{\\k50}la{\\k50}la", "", "karaoke"),                                   # \k timing tags
    ("SongLine", "{\\pos(1,2)}na", "karaoke", "karaoke"),                               # effect=karaoke
    ("Whatever", "{\\k10}x", "template line", "karaoke"),                               # effect=template
    # --- signs / moving text / written text -> translatable ---
    ("Sign-EpTitle", "{\\an4\\pos(700,80)}The Curtain Rises", "", "sign"),
    ("Sign-Book", "{\\pos(500,400)\\frz10}DIARY OF SHIROU", "", "sign"),                # book/panel text
    ("Sign", "{\\move(0,0,500,0)}WANTED", "", "sign"),                                  # moving text
    ("Sign", "{\\clip(1,2,3,4)\\pos(5,6)}STORE OPEN", "", "sign"),                      # clipped sign
    ("Credits", "Rolling credits text", "Banner;0;0;0", "dialogue"),                    # scrolling readable text
    ("Default", "News ticker headline", "Scroll up;0;0;0;0", "dialogue"),              # scroll effect is readable
    ("Default", "Are you sure about this?", "", "dialogue"),                            # plain dialogue
])
def test_classify_karaoke_vs_signs(style, text, effect, expected_kind):
    kind = ass_parser._classify(style, text, effect)
    assert kind == expected_kind
    translatable = kind not in ("karaoke", "drawing")
    # sanity: the two moving-text effects and signs must remain translatable
    if expected_kind in ("sign", "dialogue"):
        assert translatable is True
    else:
        assert translatable is False


def test_banner_scroll_effects_are_not_treated_as_karaoke():
    """The ASS standard motion effects (Banner/Scroll/Movement) are readable moving
    text and must be translated, unlike karaoke 'fx' events."""
    for eff in ("Banner;10;0;0", "Scroll up;0;0;0;0", "Scroll down;;", "Movement;0;0"):
        assert ass_parser._classify("Default", "Store closing sale today", eff) == "dialogue"


def test_reconstruct_preserves_styles_and_injects_translation():
    entries = ass_parser.parse_ass(SAMPLE_ASS)
    for e in entries:
        if e["_ass"]["translatable"]:
            e["translated"] = "[T] " + e["original"].replace("\n", " ")

    out = ass_parser.reconstruct_ass(entries, original_content=SAMPLE_ASS)

    # Script info and both styles survive.
    assert "[Script Info]" in out
    assert "Style: Sign" in out
    # Translations injected, with the position tag preserved in front.
    assert "{\\pos(960,820)}[T] I am absolutely certain." in out
    # Karaoke line left untouched.
    assert "{\\k20}" in out
    # Comment preserved.
    assert "translator note" in out


def test_unify_layer_duplicates_forces_one_translation():
    """Layered typesetting (same timecode + visible text, different style) must share one
    translation so a sign's border/fill layers don't diverge on screen."""
    ass = (
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Sign-Border,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Sign-Fill,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Sign-Border,,0,0,0,,{\\pos(700,80)}The Curtain Rises\n"
        "Dialogue: 1,0:00:01.00,0:00:03.00,Sign-Fill,,0,0,0,,{\\pos(700,80)}The Curtain Rises\n"
    )
    entries = ass_parser.parse_ass(ass)
    assert len(entries) == 2
    # Simulate the two layers getting DIFFERENT translations.
    entries[0]["translated"] = "Η αυλαία ανοίγει"
    entries[1]["translated"] = "Ανοίγει η αυλαία"

    rewritten = ass_parser.unify_layer_duplicates(entries)
    assert rewritten == 1
    assert entries[0]["translated"] == entries[1]["translated"] == "Η αυλαία ανοίγει"

    # And it survives into the rebuilt document on both layers.
    out = ass_parser.reconstruct_ass(entries, original_content=ass)
    assert out.count("Η αυλαία ανοίγει") == 2
    assert "Ανοίγει η αυλαία" not in out


def test_unify_layer_duplicates_ignores_distinct_and_passthrough():
    """Different text (not a shared layer) and karaoke passthrough are left untouched."""
    ass = (
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello\n"
        "Dialogue: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,World\n"
    )
    entries = ass_parser.parse_ass(ass)
    entries[0]["translated"] = "Γεια"
    entries[1]["translated"] = "Κόσμε"
    assert ass_parser.unify_layer_duplicates(entries) == 0
    assert entries[0]["translated"] == "Γεια"
    assert entries[1]["translated"] == "Κόσμε"


def test_reconstruct_drops_deleted_events_but_keeps_comments():
    """A surfaced (non-comment) event omitted from the entries was deleted in the
    editor and must not survive in the output — while comments, which parse_ass never
    surfaces, are always preserved."""
    entries = ass_parser.parse_ass(SAMPLE_ASS)
    for e in entries:
        if e["_ass"]["translatable"]:
            e["translated"] = "[T] " + e["original"].replace("\n", " ")

    # Simulate the user deleting the sign cue ("WELCOME TO TOKYO").
    kept = [e for e in entries if e["original"] != "WELCOME TO TOKYO"]
    out = ass_parser.reconstruct_ass(kept, original_content=SAMPLE_ASS)

    # Deleted cue is gone (neither translated nor raw source text remains).
    assert "WELCOME TO TOKYO" not in out
    assert "[T] WELCOME TO TOKYO" not in out
    # Surviving dialogue is still translated.
    assert "[T] Are you sure about this?" in out
    # Comment is preserved (it was never a surfaced entry, so it isn't a "deletion").
    assert "translator note" in out
    # Karaoke passthrough survives.
    assert "{\\k20}" in out


def test_reconstruct_fallback_without_original():
    entries = ass_parser.parse_ass(SAMPLE_ASS)
    for e in entries:
        if e["_ass"]["translatable"]:
            e["translated"] = "X"
    out = ass_parser.reconstruct_ass(entries, original_content=None)
    assert "[Events]" in out
    assert "Dialogue:" in out


def test_round_trip_without_translation_is_stable():
    """Parsing then reconstructing with no edits should keep the dialogue text."""
    entries = ass_parser.parse_ass(SAMPLE_ASS)
    out = ass_parser.reconstruct_ass(entries, original_content=SAMPLE_ASS)
    reparsed = ass_parser.parse_ass(out)
    assert [e["original"] for e in reparsed] == [e["original"] for e in entries]


def test_newline_round_trips_as_hard_break():
    ass = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,First line\\NSecond line\n"
    )
    entries = ass_parser.parse_ass(ass)
    assert entries[0]["original"] == "First line\nSecond line"
    entries[0]["translated"] = "Πρώτη\nΔεύτερη"
    out = ass_parser.reconstruct_ass(entries, original_content=ass)
    assert "Πρώτη\\NΔεύτερη" in out


# --- router ---------------------------------------------------------------

def test_detect_format_by_extension_and_content():
    assert subtitle_io.detect_format("foo.ass") == subtitle_io.ASS
    assert subtitle_io.detect_format("foo.ssa") == subtitle_io.ASS
    assert subtitle_io.detect_format("foo.srt") == subtitle_io.SRT
    assert subtitle_io.detect_format("", SAMPLE_ASS) == subtitle_io.ASS
    assert subtitle_io.detect_format("", "1\n00:00:01,000 --> 00:00:02,000\nHi\n") == subtitle_io.SRT


def test_router_parse_and_reconstruct_ass():
    entries = subtitle_io.parse_subtitle(SAMPLE_ASS, filename="ep.ass")
    assert entries
    out = subtitle_io.reconstruct_subtitle(
        entries, filename="ep.ass", original_content=SAMPLE_ASS
    )
    assert "[Script Info]" in out


@pytest.mark.parametrize("fmt", ["ssa", ".ssa", "SSA", ".ASS", "  "])
def test_router_parse_and_reconstruct_normalized_ssa_formats(fmt):
    entries = subtitle_io.parse_subtitle(SAMPLE_ASS, fmt=fmt)
    assert len(entries) == len(ass_parser.parse_ass(SAMPLE_ASS))
    for e in entries:
        if e["_ass"]["translatable"]:
            e["translated"] = "[T] " + e["original"].replace("\n", " ")

    out = subtitle_io.reconstruct_subtitle(
        entries, fmt=fmt, original_content=SAMPLE_ASS
    )
    assert "[Script Info]" in out
    assert "Dialogue:" in out
    assert "-->" not in out
    assert "{\\pos(960,820)}[T] I am absolutely certain." in out


def test_router_unknown_format_falls_back_to_srt():
    srt_content = "1\n00:00:01,000 --> 00:00:02,000\nHello\n"
    entries = subtitle_io.parse_subtitle(srt_content, fmt="vtt")
    assert len(entries) == 1
    assert entries[0]["original"] == "Hello"
    entries[0]["translated"] = "Γεια"

    out = subtitle_io.reconstruct_subtitle(entries, fmt="vtt")
    assert "-->" in out
    assert "Γεια" in out


def test_reconstruct_ass_greek_font_remapping():
    """Greek ASS exports remap Latin-only fonts (like Fontin Sans Rg) to Arial."""
    ass_with_latin_font = (
        "[Script Info]\nTitle: Test\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Fontin Sans Rg,71,&H00FFFFFF,&H000000FF,&H00000000,&HA0000000,-1,0,0,0,100,100,0,0,1,4,1.5,2,15,15,53,1\n"
        "Style: Alt,.VnClarendon,60,&H00FFFFFF,&H000000FF,&H00000000,&HA0000000,-1,0,0,0,100,100,0,0,1,4,1.5,2,15,15,53,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\fnFontin Sans Rg\\pos(960,800)}Hold the shield!\n"
    )
    entries = ass_parser.parse_ass(ass_with_latin_font)
    entries[0]["translated"] = "Κράτα την ασπίδα!"

    # 1. Reconstruct with Greek target language code
    out = ass_parser.reconstruct_ass(entries, original_content=ass_with_latin_font, target_lang_code="el")

    # Verify all styles remapped to Arial
    assert "Style: Default,Arial" in out
    assert "Style: Alt,Arial" in out
    assert "Fontin Sans Rg" not in out
    assert ".VnClarendon" not in out
    # Verify inline \fn tag remapped to \fnArial
    assert "{\\fnArial\\pos(960,800)}Κράτα την ασπίδα!" in out


@pytest.mark.parametrize(
    "raw_text,expected_prefix,expected_suffix,expected_visible,expected_inline",
    [
        # Whitespace before a leading tag
        ("  {\\pos(960,820)}Hello", "{\\pos(960,820)}", "", "Hello", []),
        # Whitespace between leading tags
        ("{\\an8}  {\\pos(960,820)}Hello", "{\\an8}{\\pos(960,820)}", "", "Hello", []),
        # Whitespace after a trailing tag
        ("{\\i1}Hello{\\i0}  ", "{\\i1}", "{\\i0}", "Hello", []),
        # Whitespace between trailing tags and after them
        ("Hello{\\i0}  {\\r}  ", "", "{\\i0}{\\r}", "Hello", []),
        # Whitespace before, between, and after both leading and trailing tags
        (" \t{\\an8} {\\i1} Hello world {\\i0} {\\r}\t ", "{\\an8}{\\i1}", "{\\i0}{\\r}", "Hello world", []),
        # Tag-only line with surrounding and intervening whitespace
        ("  {\\pos(100,200)}  {\\fad(100,100)}  ", "{\\pos(100,200)}{\\fad(100,100)}", "", "", []),
        # Explicit ASS escapes (\N, \h) remain non-empty under .strip() and stop edge scanning
        ("\\N{\\an8}Hello", "", "", "Hello", ["{\\an8}"]),
        ("{\\an8}\\h{\\i1}Hello", "{\\an8}", "", "Hello", ["{\\i1}"]),
        ("Hello{\\i0}\\h", "", "", "Hello", ["{\\i0}"]),
        # True mid-line tags still go to inline_tags even when edge tags have whitespace
        ("  {\\an8} Wait, {\\i1}what{\\i0} did you say? {\\r}  ", "{\\an8}", "{\\r}", "Wait, what did you say?", ["{\\i1}", "{\\i0}"]),
    ],
)
def test_split_tags_whitespace_edge_cases(
    raw_text, expected_prefix, expected_suffix, expected_visible, expected_inline
):
    prefix, suffix, visible, inline_tags = ass_parser._split_tags(raw_text)
    assert prefix == expected_prefix
    assert suffix == expected_suffix
    assert visible == expected_visible
    assert inline_tags == expected_inline


def test_whitespace_adjacent_edge_tags_parse_and_reconstruct():
    """Whitespace before, after, or between leading/trailing tags must not cause
    false needs_review flags or dropped tags in indexed or sequential export."""
    ass = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,  {\\an8}  {\\i1}Leading spaced tags{\\i0}  {\\r}  \n"
        "Dialogue: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,  {\\pos(100,200)}  {\\fad(50,50)}  \n"
        "Dialogue: 0,0:00:05.00,0:00:06.00,Default,,0,0,0,,  {\\an8} Keep {\\i1}midline{\\i0} flagged {\\r}  \n"
    )

    entries = ass_parser.parse_ass(ass)
    assert len(entries) == 3

    leading_spaced, tag_only, midline = entries

    # 1. Whitespace-bordered edge tags: no false needs_review, tags preserved without stray spaces.
    assert leading_spaced["original"] == "Leading spaced tags"
    assert leading_spaced["needs_review"] is False
    assert leading_spaced["_ass"]["translatable"] is True
    assert leading_spaced["_ass"]["prefix_tags"] == "{\\an8}{\\i1}"
    assert leading_spaced["_ass"]["suffix_tags"] == "{\\i0}{\\r}"
    assert leading_spaced["_ass"]["inline_tags_dropped"] == []

    # 2. Tag-only + whitespace line: classified as non-translatable empty, needs_review False.
    assert tag_only["_ass"]["translatable"] is False
    assert tag_only["_ass"]["reason"] == "empty"
    assert tag_only["needs_review"] is False
    assert tag_only["_ass"]["inline_tags_dropped"] == []

    # 3. Mid-line tags still flagged for review while preserving whitespace-bordered edge tags.
    assert midline["original"] == "Keep midline flagged"
    assert midline["needs_review"] is True
    assert midline["_ass"]["prefix_tags"] == "{\\an8}"
    assert midline["_ass"]["suffix_tags"] == "{\\r}"
    assert midline["_ass"]["inline_tags_dropped"] == ["{\\i1}", "{\\i0}"]

    # Indexed reconstruction path preserves edge tags without stray whitespace.
    leading_spaced["translated"] = "Μεταφρασμένο κείμενο"
    midline["translated"] = "Κράτα τη σημαία"
    out_indexed = ass_parser.reconstruct_ass(entries, original_content=ass)
    assert "{\\an8}{\\i1}Μεταφρασμένο κείμενο{\\i0}{\\r}" in out_indexed
    assert "{\\an8}Κράτα τη σημαία{\\r}" in out_indexed

    # Sequential fallback export path (plain rows without _ass index metadata).
    plain_rows = [
        {"id": "1", "original": "Leading spaced tags", "translated": "Ακολουθιακή εξαγωγή"},
        {"id": "2", "original": "Keep midline flagged", "translated": "Δεύτερη γραμμή"},
    ]
    out_sequential = ass_parser.reconstruct_ass(plain_rows, original_content=ass)
    assert "{\\an8}{\\i1}Ακολουθιακή εξαγωγή{\\i0}{\\r}" in out_sequential
    assert "{\\an8}Δεύτερη γραμμή{\\r}" in out_sequential


@pytest.mark.parametrize(
    "text,kind,expected",
    [
        # Non-Latin scripts stay translatable across dialogue, sign, lyrics, and SRT (kind=None)
        ("こんにちは世界", "dialogue", False),
        ("Привет, мир!", "dialogue", False),
        ("안녕하세요", "dialogue", False),
        ("こんにちは", None, False),
        ("Привет", "lyrics", False),
        ("館", "sign", False),  # single-kanji Japanese sign stays translatable
        # Single-letter English dialogue / SRT utterances stay translatable
        ("I", "dialogue", False),
        ("A", "dialogue", False),
        ("I...", None, False),
        # Single-letter ASCII signs remain passthrough (title-card letter animations)
        ("A", "sign", True),
        ("X!", "sign", True),
        # Repeated-glyph typesetting filler and zero-letter cues remain passthrough
        ("bbbbbbbb", "sign", True),
        ("bbbbbbbb", "dialogue", True),
        ("bbbbbbbb", None, True),
        ("...", "dialogue", True),
        ("♪", "dialogue", True),
        ("123", "sign", True),
        ("", "dialogue", True),
        # HTML-wrapped punctuation/symbols/filler/empty cues remain passthrough
        ("<i>...</i>", None, True),
        ("<i>...</i>", "dialogue", True),
        ('<font color="#009900">♪</font>', None, True),
        ("<i></i>", "dialogue", True),
        ("<i>bbbbbbbb</i>", "sign", True),
        ("<i>A</i>", "sign", True),
        # HTML-wrapped dialogue stays translatable
        ("<i>Hello</i>", None, False),
        ("<i>Hello</i>", "dialogue", False),
        ('<font color="#009900">Hello</font>', None, False),
        ("<i>I</i>", "dialogue", False),
    ],
)
def test_is_untranslatable_text_scoping(text, kind, expected):
    assert ass_parser.is_untranslatable_text(text, kind=kind) is expected


def test_non_latin_and_single_letter_dialogue_translate_export_and_delete():
    """Japanese, Russian, Korean, single-letter English dialogue, and single-kanji signs
    must parse, build translation units, inject translations on export, and delete cleanly,
    while repeated-glyph filler and single-letter ASCII signs stay passthrough."""
    from services import agent_workspace as aw

    ass = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Sign,Arial,36,&H00FFFF00,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,こんにちは世界\n"
        "Dialogue: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,Привет, мир!\n"
        "Dialogue: 0,0:00:05.00,0:00:06.00,Default,,0,0,0,,안녕하세요\n"
        "Dialogue: 0,0:00:07.00,0:00:08.00,Default,,0,0,0,,I\n"
        "Dialogue: 0,0:00:09.00,0:00:10.00,Sign,,0,0,0,,{\\pos(960,80)}館\n"
        "Dialogue: 0,0:00:11.00,0:00:12.00,Sign,,0,0,0,,{\\pos(100,80)}A\n"
        "Dialogue: 0,0:00:13.00,0:00:14.00,Sign,,0,0,0,,{\\pos(200,80)}bbbbbbbb\n"
        "Dialogue: 0,0:00:15.00,0:00:16.00,Default,,0,0,0,,...\n"
    )

    entries = ass_parser.parse_ass(ass)
    assert len(entries) == 8

    # 1. build_units includes all non-Latin cues, single-letter English dialogue, and
    #    single-kanji sign, while skipping single-letter ASCII sign, filler, and punctuation.
    units, stats = aw.build_units(entries, target_code="en")
    assert [u.text for u in units] == [
        "こんにちは世界",
        "Привет, мир!",
        "안녕하세요",
        "I",
        "館",
    ]
    assert stats["passthrough_cues"] == 3

    # 2. Export injects translations for translatable cues and keeps filler / ASCII sign authored.
    translations = {
        "こんにちは世界": "Hello world",
        "Привет, мир!": "Hello, world!",
        "안녕하세요": "Hello",
        "I": "Me",
        "館": "Mansion",
        "A": "SHOULD_NOT_INJECT_SIGN",
        "bbbbbbbb": "SHOULD_NOT_INJECT_FILLER",
    }
    for e in entries:
        if e["original"] in translations:
            e["translated"] = translations[e["original"]]

    exported = ass_parser.reconstruct_ass(entries, original_content=ass)
    assert "Hello world" in exported
    assert "Hello, world!" in exported
    assert ",Hello\n" in exported or ",Hello\r\n" in exported
    assert ",Me\n" in exported or ",Me\r\n" in exported
    assert "{\\pos(960,80)}Mansion" in exported
    assert "{\\pos(100,80)}A" in exported
    assert "SHOULD_NOT_INJECT_SIGN" not in exported
    assert "{\\pos(200,80)}bbbbbbbb" in exported
    assert "SHOULD_NOT_INJECT_FILLER" not in exported

    # 3. Deleting non-Latin and single-letter dialogue cues removes them cleanly (no resurrection).
    kept = [
        e for e in entries
        if e["original"] not in {"こんにちは世界", "Привет, мир!", "안녕하세요", "I"}
    ]
    deleted_export = ass_parser.reconstruct_ass(kept, original_content=ass)
    assert "こんにちは世界" not in deleted_export
    assert "Hello world" not in deleted_export
    assert "Привет, мир!" not in deleted_export
    assert "Hello, world!" not in deleted_export
    assert "안녕하세요" not in deleted_export
    assert ",Me\n" not in deleted_export and ",I\n" not in deleted_export
    # Surviving cues and passthrough items remain intact.
    assert "{\\pos(960,80)}Mansion" in deleted_export
    assert "{\\pos(100,80)}A" in deleted_export
    assert "{\\pos(200,80)}bbbbbbbb" in deleted_export


def test_build_units_srt_cues_with_empty_meta_keep_non_latin_and_single_letter():
    """SRT cues have no _ass metadata (kind=None) and must stay translatable for all
    Unicode scripts and single-letter utterances while still filtering filler/punctuation."""
    from services import agent_workspace as aw

    srt_cues = [
        {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "こんにちは", "translated": ""},
        {"id": "2", "timecode": "00:00:03,000 --> 00:00:04,000", "original": "Привет", "translated": ""},
        {"id": "3", "timecode": "00:00:05,000 --> 00:00:06,000", "original": "안녕하세요", "translated": ""},
        {"id": "4", "timecode": "00:00:07,000 --> 00:00:08,000", "original": "I", "translated": ""},
        {"id": "5", "timecode": "00:00:09,000 --> 00:00:10,000", "original": "bbbbbbbb", "translated": ""},
        {"id": "6", "timecode": "00:00:11,000 --> 00:00:12,000", "original": "♪", "translated": ""},
    ]

    units, stats = aw.build_units(srt_cues, target_code="en")
    assert [u.text for u in units] == ["こんにちは", "Привет", "안녕하세요", "I"]
    assert stats["passthrough_cues"] == 2
def test_plain_fallback_sorts_unsorted_events_chronologically_and_preserves_ass_features():
    """Out-of-order ASS files (e.g. a 10-minute Sign before 1-second Default dialogue)
    must match plain rows in chronological start-time order while preserving headers,
    styles, comments, karaoke, drawings, and sign-fitting."""
    import pysubs2

    unsorted_ass = (
        "[Script Info]\n"
        "Title: Unsorted Fansub\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1920\n"
        "PlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Sign,Arial,44,&H00FFFF00,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Comment: 0,0:00:00.00,0:00:00.00,Default,,0,0,0,,keep this comment\n"
        "Dialogue: 0,0:10:00.00,0:10:05.00,Sign,,0,0,0,,{\\an8\\pos(960,80)}EPISODE TEN SIGN\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,Alice,0,0,0,,Hello at one second.\n"
        "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,{\\k20}ka{\\k20}ra\n"
        "Dialogue: 0,0:00:07.00,0:00:09.00,Default,,0,0,0,,{\\p1}m 0 0 l 100 0 100 100{\\p0}\n"
    )

    # parse_ass sorts chronologically: 1-second dialogue first, 10-minute sign second.
    parsed = ass_parser.parse_ass(unsorted_ass, include_passthrough=False)
    assert [e["original"] for e in parsed] == ["Hello at one second.", "EPISODE TEN SIGN"]

    # Plain rows without _ass metadata, in chronological order matching parse_ass.
    plain_rows = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": "Hello at one second.",
            "translated": "Γεια στο πρώτο δευτερόλεπτο.",
        },
        {
            "id": "2",
            "timecode": "00:10:00,000 --> 00:10:05,000",
            "original": "EPISODE TEN SIGN",
            "translated": "ΠΙΝΑΚΙΔΑ ΔΕΚΑΤΟΥ ΛΕΠΤΟΥ",
        },
    ]

    out = ass_parser.reconstruct_ass(plain_rows, original_content=unsorted_ass, target_lang_code="el")
    subs = pysubs2.SSAFile.from_string(out)

    assert "[Script Info]" in out
    assert "Style: Sign" in out
    assert any(ev.is_comment and "keep this comment" in ev.text for ev in subs.events)
    assert any("{\\k20}ka{\\k20}ra" in ev.text for ev in subs.events)
    assert any("{\\p1}m 0 0 l 100 0 100 100{\\p0}" in ev.text for ev in subs.events)

    sign_ev = next(ev for ev in subs.events if not ev.is_comment and ev.style == "Sign")
    assert (sign_ev.start, sign_ev.end) == (600_000, 605_000)
    assert "ΠΙΝΑΚΙΔΑ ΔΕΚΑΤΟΥ ΛΕΠΤΟΥ" in sign_ev.text
    assert "{\\an8\\pos(960,80)}" in sign_ev.text

    dialogue_ev = next(
        ev for ev in subs.events
        if not ev.is_comment and ev.style == "Default" and ev.start == 1000
    )
    assert (dialogue_ev.start, dialogue_ev.end) == (1000, 3000)
    assert dialogue_ev.text == "Γεια στο πρώτο δευτερόλεπτο."


def test_plain_fallback_emits_excess_split_rows_with_authoritative_timecodes():
    """Passing more plain rows than translatable source events must clone the nearest
    template event and emit every split row with its parsed timecode (zero dropped rows)."""
    import pysubs2

    unsorted_ass = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Sign,Arial,40,&H00FFFF00,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:10:00.00,0:10:05.00,Sign,,0,0,0,,{\\pos(960,80)}LATE SIGN\n"
        "Dialogue: 0,0:00:01.00,0:00:05.00,Default,Alice,0,0,0,,Long dialogue split into two cues.\n"
    )

    # 3 plain rows for 2 translatable source events (dialogue split into 2 + late sign)
    plain_rows = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": "Long dialogue",
            "translated": "Πρώτο μέρος διαλόγου",
        },
        {
            "id": "2",
            "timecode": "00:00:03,000 --> 00:00:05,000",
            "original": "split into two cues.",
            "translated": "Δεύτερο μέρος διαλόγου",
        },
        {
            "id": "3",
            "timecode": "00:10:00,000 --> 00:10:05,000",
            "original": "LATE SIGN",
            "translated": "ΑΡΓΗ ΠΙΝΑΚΙΔΑ",
        },
    ]

    out = ass_parser.reconstruct_ass(plain_rows, original_content=unsorted_ass, target_lang_code="el")
    subs = pysubs2.SSAFile.from_string(out)

    defaults = sorted(
        [(ev.start, ev.end, ev.text) for ev in subs.events if ev.style == "Default"],
        key=lambda x: x[0],
    )
    assert defaults == [
        (1000, 3000, "Πρώτο μέρος διαλόγου"),
        (3000, 5000, "Δεύτερο μέρος διαλόγου"),
    ]
    # Zero overlap between split dialogue parts.
    assert defaults[0][1] <= defaults[1][0]

    signs = [(ev.start, ev.end, ev.text) for ev in subs.events if ev.style == "Sign"]
    assert len(signs) == 1
    assert signs[0][0] == 600_000 and signs[0][1] == 605_000
    assert "ΑΡΓΗ ΠΙΝΑΚΙΔΑ" in signs[0][2]
    assert "{\\pos(960,80)}" in signs[0][2]


def test_indexed_split_without_split_flag_retimes_non_overlapping_parts():
    """Multiple indexed rows sharing _ass['index'] without _ass['split']=True, as well as
    single indexed rows with modified authoritative timecodes, must apply updated start/end."""
    import pysubs2

    ass = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,Split me into two parts.\n"
        "Dialogue: 0,0:00:05.00,0:00:07.00,Default,,0,0,0,,Retime me.\n"
    )

    entries = ass_parser.parse_ass(ass)
    assert len(entries) == 2

    # Two rows share _ass["index"] == 0, WITHOUT _ass["split"] = True:
    # Part 1 updates via timecode only (stale _ass start_ms/end_ms),
    # Part 2 updates via _ass start_ms/end_ms and timecode.
    part1 = {
        **entries[0],
        "id": "1",
        "timecode": "00:00:01,000 --> 00:00:02,000",
        "translated": "Μέρος 1",
        "_ass": dict(entries[0]["_ass"]),  # intentionally no "split" key, stale 1000..3000
    }
    part2_meta = dict(entries[0]["_ass"])
    part2_meta["start_ms"] = 2000
    part2_meta["end_ms"] = 3000
    part2 = {
        **entries[0],
        "id": "2",
        "timecode": "00:00:02,000 --> 00:00:03,000",
        "translated": "Μέρος 2",
        "_ass": part2_meta,  # intentionally no "split" key
    }

    # Single indexed row with modified authoritative timecode.
    retimed_single = {
        **entries[1],
        "id": "3",
        "timecode": "00:00:05,500 --> 00:00:07,500",
        "translated": "Μετατοπισμένη γραμμή",
        "_ass": dict(entries[1]["_ass"]),
    }

    out = ass_parser.reconstruct_ass([part1, part2, retimed_single], original_content=ass)
    subs = pysubs2.SSAFile.from_string(out)

    exported = [(ev.start, ev.end, ev.text) for ev in subs.events]
    assert exported == [
        (1000, 2000, "Μέρος 1"),
        (2000, 3000, "Μέρος 2"),
        (5500, 7500, "Μετατοπισμένη γραμμή"),
    ]
    # Zero overlap between the two split parts.
    assert exported[0][1] <= exported[1][0]


@pytest.mark.parametrize(
    "raw_text,expected_prefix,expected_suffix,expected_visible,expected_inline",
    [
        # Scoped visibility override reset mid-line -> stripped completely (no empty {})
        ("{\\alpha&HFF&}Hidden{\\alpha&H00&} visible", "", "", "Hidden visible", ["{\\alpha&H00&}"]),
        # Scoped italic override reset mid-line -> stripped
        ("{\\i1}First{\\i0} second", "", "", "First second", ["{\\i0}"]),
        # Multiple scoped overrides reset by \r or \rStyleName -> stripped
        ("{\\fs80\\c&H0000FF&}BIG{\\r} normal", "", "", "BIG normal", ["{\\r}"]),
        ("{\\fs80\\c&H0000FF&}BIG{\\rDefault} normal", "", "", "BIG normal", ["{\\rDefault}"]),
        # Line-wide \pos preserved while scoped \i1 is stripped
        ("{\\pos(960,540)\\i1}Lead{\\i0} rest", "{\\pos(960,540)}", "", "Lead rest", ["{\\i0}"]),
        # All line-wide commands survive inline \r while scoped overrides are stripped
        (
            "{\\pos(10,20)\\move(0,0,10,10)\\org(5,5)\\an8\\a2\\fad(100,100)\\fade(0,255,0,0,10,20,30)\\clip(0,0,100,100)\\iclip(1,1,2,2)\\q2\\fs80\\i1}Hi{\\r} there",
            "{\\pos(10,20)\\move(0,0,10,10)\\org(5,5)\\an8\\a2\\fad(100,100)\\fade(0,255,0,0,10,20,30)\\clip(0,0,100,100)\\iclip(1,1,2,2)\\q2}",
            "",
            "Hi there",
            ["{\\r}"],
        ),
        # Multiple prefix blocks: empty block after stripping is omitted
        ("{\\an8}{\\i1}Lead{\\i0} rest", "{\\an8}", "", "Lead rest", ["{\\i0}"]),
        # Whole-line leading/trailing tags without inline resets stay untouched
        ("{\\i1}Entire italic line{\\i0}", "{\\i1}", "{\\i0}", "Entire italic line", []),
        ("{\\fs80\\c&H0000FF&}WHOLE SIGN", "{\\fs80\\c&H0000FF&}", "", "WHOLE SIGN", []),
        # Untouched style commands survive unrelated inline overrides
        ("{\\b1\\i1}Word{\\i0} rest", "{\\b1}", "", "Word rest", ["{\\i0}"]),
        # Color aliases: \c <-> \1c
        ("{\\c&H0000FF&}Red{\\1c&HFFFFFF&} white", "", "", "Red white", ["{\\1c&HFFFFFF&}"]),
        ("{\\1c&H0000FF&}Red{\\c&HFFFFFF&} white", "", "", "Red white", ["{\\c&HFFFFFF&}"]),
        # Alpha aliases: \alpha <-> \1a..\4a, while distinct channels (\3a vs \1a) stay intact
        ("{\\alpha&HFF&}Fade{\\1a&H00&} in", "", "", "Fade in", ["{\\1a&H00&}"]),
        ("{\\1a&HFF&}Fade{\\alpha&H00&} in", "", "", "Fade in", ["{\\alpha&H00&}"]),
        ("{\\4a&HFF&}Shadow{\\alpha&H00&} on", "", "", "Shadow on", ["{\\alpha&H00&}"]),
        ("{\\3a&H80&}Outline{\\1a&H00&} fill", "{\\3a&H80&}", "", "Outline fill", ["{\\1a&H00&}"]),
        # \fn font names with spaces
        (
            "{\\fnFontin Sans Rg\\pos(960,540)}Styled{\\fnArial} plain",
            "{\\pos(960,540)}",
            "",
            "Styled plain",
            ["{\\fnArial}"],
        ),
        (
            "{\\fnFontin Sans Rg\\i1}Styled{\\i0} plain",
            "{\\fnFontin Sans Rg}",
            "",
            "Styled plain",
            ["{\\i0}"],
        ),
        # \t(...) transforms with nested backslashes
        (
            "{\\pos(960,540)\\t(0,500,\\fscx120\\alpha&H00&)}Anim{\\r} rest",
            "{\\pos(960,540)}",
            "",
            "Anim rest",
            ["{\\r}"],
        ),
        (
            "{\\alpha&HFF&}Hidden{\\t(0,500,\\alpha&H00&)} reveal",
            "",
            "",
            "Hidden reveal",
            ["{\\t(0,500,\\alpha&H00&)}"],
        ),
        (
            "{\\t(0,500,\\fscx120)\\i1}Anim{\\i0} rest",
            "{\\t(0,500,\\fscx120)}",
            "",
            "Anim rest",
            ["{\\i0}"],
        ),
    ],
)
def test_split_tags_reconciles_scoped_prefix_overrides(
    raw_text, expected_prefix, expected_suffix, expected_visible, expected_inline
):
    prefix, suffix, visible, inline_tags = ass_parser._split_tags(raw_text)
    assert prefix == expected_prefix
    assert suffix == expected_suffix
    assert visible == expected_visible
    assert inline_tags == expected_inline


def test_reconcile_prefix_tags_end_to_end_and_all_reconstruct_branches():
    """Verify the 4-cue reproduction (alpha, italic, fs+color+reset, pos+italic) across
    parse_ass, untranslated round-trip, and all three reconstruct_ass branches including
    legacy persisted metadata that still carries unreconciled prefix_tags."""
    import pysubs2

    ass = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\alpha&HFF&}Hidden{\\alpha&H00&} visible\n"
        "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,{\\i1}Italic{\\i0} normal\n"
        "Dialogue: 0,0:00:07.00,0:00:09.00,Default,,0,0,0,,{\\fs80\\c&H0000FF&}Big{\\r} small\n"
        "Dialogue: 0,0:00:10.00,0:00:12.00,Default,,0,0,0,,{\\pos(960,540)\\i1}Pinned{\\i0} text\n"
        "Dialogue: 0,0:00:13.00,0:00:15.00,Default,,0,0,0,,{\\i1}Whole line italic{\\i0}\n"
    )

    entries = ass_parser.parse_ass(ass)
    assert len(entries) == 5

    # Inline metadata and needs_review stay intact while scoped prefix overrides are reconciled.
    assert [e["needs_review"] for e in entries] == [True, True, True, True, False]
    assert [e["_ass"]["inline_tags_dropped"] for e in entries] == [
        ["{\\alpha&H00&}"],
        ["{\\i0}"],
        ["{\\r}"],
        ["{\\i0}"],
        [],
    ]
    assert [e["_ass"]["prefix_tags"] for e in entries] == [
        "",
        "",
        "",
        "{\\pos(960,540)}",
        "{\\i1}",
    ]

    # Untranslated round-trip preserves authored text verbatim.
    roundtrip = ass_parser.reconstruct_ass(entries, original_content=ass)
    rt_subs = pysubs2.SSAFile.from_string(roundtrip)
    assert rt_subs.events[0].text == "{\\alpha&HFF&}Hidden{\\alpha&H00&} visible"

    translations = [
        "Κρυφό ορατό",
        "Πλάγιο κανονικό",
        "Μεγάλο μικρό",
        "Καρφιτσωμένο κείμενο",
        "Ολόκληρη πλάγια γραμμή",
    ]
    for entry, tr in zip(entries, translations):
        entry["translated"] = tr

    expected_texts = [
        "Κρυφό ορατό",
        "Πλάγιο κανονικό",
        "Μεγάλο μικρό",
        "{\\pos(960,540)}Καρφιτσωμένο κείμενο",
        "{\\i1}Ολόκληρη πλάγια γραμμή{\\i0}",
    ]

    # Branch 1: plain-row / index-less fallback with original_content.
    plain_rows = [
        {"id": e["id"], "timecode": e["timecode"], "original": e["original"], "translated": e["translated"]}
        for e in entries
    ]
    out_plain = ass_parser.reconstruct_ass(plain_rows, original_content=ass)
    assert [ev.text for ev in pysubs2.SSAFile.from_string(out_plain).events] == expected_texts

    # Branch 2: indexed path with legacy persisted (unreconciled) prefix_tags + inline_tags_dropped.
    legacy_entries = [dict(e, _ass=dict(e["_ass"])) for e in entries]
    legacy_entries[0]["_ass"]["prefix_tags"] = "{\\alpha&HFF&}"
    legacy_entries[1]["_ass"]["prefix_tags"] = "{\\i1}"
    legacy_entries[2]["_ass"]["prefix_tags"] = "{\\fs80\\c&H0000FF&}"
    legacy_entries[3]["_ass"]["prefix_tags"] = "{\\pos(960,540)\\i1}"
    out_indexed = ass_parser.reconstruct_ass(legacy_entries, original_content=ass)
    assert [ev.text for ev in pysubs2.SSAFile.from_string(out_indexed).events] == expected_texts

    # Branch 3: fallback without original_content using legacy persisted metadata.
    out_no_orig = ass_parser.reconstruct_ass(legacy_entries, original_content=None)
    assert [ev.text for ev in pysubs2.SSAFile.from_string(out_no_orig).events] == expected_texts


def test_reconstruct_ass_greek_font_remapping_preserves_transform_closing_paren_all_branches():
    """Remapping inline \\fn tags inside \\t(...) for Greek must preserve the closing ')'
    across plain-row fallback, indexed, and no-original reconstruct_ass branches."""
    import pysubs2

    ass = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Fontin Sans Rg,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\t(0,500,\\fnImpact)\\pos(100,200)}Hello\n"
        "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,{\\fnFontin Sans Rg\\t(0,500,\\fnFontin Sans)\\pos(960,800)}Hello\n"
    )

    entries = ass_parser.parse_ass(ass)
    assert len(entries) == 2
    for entry in entries:
        entry["translated"] = "Γεια"

    def _assert_remapped(ass_out: str, *, expect_exact_first: bool = False) -> None:
        texts = [ev.text for ev in pysubs2.SSAFile.from_string(ass_out).events]
        assert len(texts) == 2
        if expect_exact_first:
            assert texts[0] == "{\\t(0,500,\\fnArial)\\pos(100,200)}Γεια"
        else:
            # At x=100, fit_sign_events may append a fitting block after the preserved prefix.
            assert texts[0].startswith("{\\t(0,500,\\fnArial)\\pos(100,200)}")
            assert texts[0].endswith("Γεια")
            assert "\\fnImpact" not in texts[0]
            assert "\\fnArial\\pos" not in texts[0]
        assert texts[1] == "{\\fnArial\\t(0,500,\\fnArial)\\pos(960,800)}Γεια"

    # Branch 1: plain-row / index-less fallback with original_content
    plain_rows = [
        {"id": e["id"], "timecode": e["timecode"], "original": e["original"], "translated": e["translated"]}
        for e in entries
    ]
    out_plain = ass_parser.reconstruct_ass(plain_rows, original_content=ass, target_lang_code="el")
    _assert_remapped(out_plain)

    # Branch 2: indexed path with original_content
    out_indexed = ass_parser.reconstruct_ass(entries, original_content=ass, target_lang_code="el")
    _assert_remapped(out_indexed)

    # Branch 3: fallback without original_content
    out_no_orig = ass_parser.reconstruct_ass(entries, original_content=None, target_lang_code="el")
    _assert_remapped(out_no_orig, expect_exact_first=True)




