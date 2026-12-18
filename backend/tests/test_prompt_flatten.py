"""Source cues are flattened to a single line before translation.

A two-line source cue fed to the model as ``<br>`` made it emit two numbered
entries (split-and-shift). We now send flat text and ask for one line back;
wrapping is reapplied later by the SubtitleEdit /splitlonglines (or conformance)
pass.
"""

from adk_agents.translator_agent import (
    _flatten_cue,
    build_translation_prompt,
    build_translator_instruction,
)


def test_flatten_cue_collapses_breaks_and_whitespace():
    assert _flatten_cue("a<br>b") == "a b"
    assert _flatten_cue("a\nb\r\nc") == "a b c"
    assert _flatten_cue("  x   y  ") == "x y"
    assert _flatten_cue("") == ""


def test_multiline_source_cue_is_flattened_in_prompt():
    prompt = build_translation_prompt(
        ["Previously, we were forced to\nretreat by the party of heroes."],
        "Greek",
    )
    assert "1| Previously, we were forced to retreat by the party of heroes." in prompt
    assert "<br>" not in prompt          # no break markers handed to the model
    assert prompt.count("\n1|") <= 1      # exactly one numbered entry for one cue


def test_instructions_drop_br_preservation_and_require_single_line():
    for structured in (True, False):
        instr = build_translator_instruction("Greek", {"terms": []}, "", structured=structured)
        assert "Preserve <br>" not in instr
        assert "ONE LINE PER CUE" in instr


def test_instructions_include_second_person_number_register_rule():
    for structured in (True, False):
        instr = build_translator_instruction("Greek", {"terms": []}, "", structured=structured)
        assert "SECOND PERSON" in instr
        # Biases toward singular-familiar and names the target language explicitly.
        assert "SINGULAR" in instr
        assert "Greek" in instr


def test_second_person_rule_omitted_for_english_targets_and_kept_for_others():
    from utils.translation_rules import _second_person_rule

    for eng in ("English", "en", "en-US", "en_GB", "English (US)"):
        assert _second_person_rule(eng) == ""
        for structured in (True, False):
            instr = build_translator_instruction(eng, {"terms": []}, "", structured=structured)
            assert "SECOND PERSON" not in instr

    for lang in ("Greek", "Spanish", "es", "", "UnknownLang"):
        assert "SECOND PERSON" in _second_person_rule(lang)
        for structured in (True, False):
            instr = build_translator_instruction(lang, {"terms": []}, "", structured=structured)
            assert "SECOND PERSON" in instr


def test_japanese_names_rule_gated_by_japanese_work():
    for structured in (True, False):
        default_instr = build_translator_instruction("Greek", {"terms": []}, "", structured=structured)
        jp_instr = build_translator_instruction(
            "Greek", {"terms": []}, "", structured=structured, japanese_work=True
        )
        non_jp_instr = build_translator_instruction(
            "Greek", {"terms": []}, "", structured=structured, japanese_work=False
        )
        assert "JAPANESE NAMES TONOS" in default_instr
        assert "JAPANESE NAMES TONOS" in jp_instr
        assert "JAPANESE NAMES TONOS" not in non_jp_instr


def test_instructions_emit_no_stray_blank_lines_in_rules_section():
    cases = [
        ("English", True),
        ("English", False),
        ("Greek", True),
        ("Greek", False),
        ("Spanish", False),
    ]
    for lang, jp in cases:
        for structured in (True, False):
            instr = build_translator_instruction(
                lang, {"terms": []}, "", structured=structured, japanese_work=jp
            )
            rules_start = instr.index("Rules:\n") + len("Rules:\n")
            rules_end = instr.index("\n\nGlossary (")
            rules_block = instr[rules_start:rules_end]
            assert "\n\n" not in rules_block, (
                f"Stray blank line in Rules block for lang={lang!r}, jp={jp}, structured={structured}"
            )
            assert all(line.strip() for line in rules_block.splitlines())
