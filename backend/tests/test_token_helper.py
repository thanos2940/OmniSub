"""Unit tests for backend/utils/token_helper.py and /projects/{project_name}/token-summary."""

import asyncio
from unittest.mock import patch

from adk_agents.translator_agent import (
    SYSTEM_GLOSSARY_LIMIT,
    _build_glossary_context,
    build_translator_instruction,
)
from routers.projects import get_project_token_summary
from utils import storage
from utils.token_helper import (
    estimate_glossary_tokens,
    estimate_tokens,
    get_base_instruction_tokens,
)


def _sample_glossary(count: int):
    return {
        "terms": [
            {
                "term": f"Term{i}",
                "translation": f"Translation{i}",
                "type": "person",
                "gender": "masculine",
                "case_sensitive": True,
                "description": f"Character {i}",
            }
            for i in range(count)
        ]
    }


def test_estimate_tokens_uses_floor_div_by_4():
    assert estimate_tokens("") == 0
    assert estimate_tokens(None) == 0
    assert estimate_tokens("a") == 0
    assert estimate_tokens("abc") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("a" * 7) == 1
    assert estimate_tokens("a" * 8) == 2
    assert estimate_tokens("a" * 100) == 25


def test_estimate_glossary_tokens_empty_inputs_return_zero():
    assert estimate_glossary_tokens(None) == 0
    assert estimate_glossary_tokens({}) == 0
    assert estimate_glossary_tokens({"terms": []}) == 0
    assert estimate_glossary_tokens({"terms": None}) == 0


def test_estimate_glossary_tokens_matches_compact_pipe_table():
    glossary = _sample_glossary(10)
    expected_text = _build_glossary_context(glossary, limit=SYSTEM_GLOSSARY_LIMIT)
    assert estimate_glossary_tokens(glossary) == len(expected_text) // 4


def test_estimate_glossary_tokens_respects_system_glossary_limit():
    at_limit = _sample_glossary(SYSTEM_GLOSSARY_LIMIT)
    over_limit = _sample_glossary(SYSTEM_GLOSSARY_LIMIT + 20)

    expected_at_limit = len(_build_glossary_context(at_limit, limit=SYSTEM_GLOSSARY_LIMIT)) // 4
    expected_over_limit_capped = len(_build_glossary_context(over_limit, limit=SYSTEM_GLOSSARY_LIMIT)) // 4
    expected_over_limit_uncapped = len(_build_glossary_context(over_limit, limit=None)) // 4

    assert estimate_glossary_tokens(at_limit) == expected_at_limit
    assert estimate_glossary_tokens(over_limit) == expected_over_limit_capped
    assert estimate_glossary_tokens(over_limit, limit=None) == expected_over_limit_uncapped
    assert estimate_glossary_tokens(over_limit) < estimate_glossary_tokens(over_limit, limit=None)


def test_get_base_instruction_tokens_varies_by_language_and_structured_mode():
    default_tokens = get_base_instruction_tokens()
    english_plain = get_base_instruction_tokens(target_language="English", structured=False)
    english_structured = get_base_instruction_tokens(target_language="English", structured=True)
    greek_plain = get_base_instruction_tokens(target_language="Greek", structured=False)
    greek_structured = get_base_instruction_tokens(target_language="Greek", structured=True)

    greek_plain_instr = build_translator_instruction("Greek", glossary=None, context_guide="", structured=False)
    greek_structured_instr = build_translator_instruction("Greek", glossary=None, context_guide="", structured=True)

    assert default_tokens == english_plain
    assert english_plain == len(build_translator_instruction("English", glossary=None, context_guide="", structured=False)) // 4
    assert english_structured == len(build_translator_instruction("English", glossary=None, context_guide="", structured=True)) // 4
    assert greek_plain == estimate_tokens(greek_plain_instr)
    assert greek_structured == estimate_tokens(greek_structured_instr)
    assert greek_plain > len(greek_plain_instr) // 4
    assert greek_structured > len(greek_structured_instr) // 4

    assert greek_plain > english_plain
    assert greek_structured > english_structured
    assert english_plain != english_structured


def test_estimate_tokens_script_aware_weighting_non_latin_and_cjk():
    greek = "α" * 100
    cyrillic = "а" * 100
    arabic = "ا" * 100
    hebrew = "א" * 100
    devanagari = "अ" * 100
    thai = "ก" * 100

    for text in (greek, cyrillic, arabic, hebrew, devanagari, thai):
        est = estimate_tokens(text)
        assert est > len(text) // 4
        assert est == 50  # 0.50 tokens/char

    cjk_han = "漢" * 100
    hiragana = "あ" * 100
    katakana = "ア" * 100
    hangul = "한" * 100

    for text in (cjk_han, hiragana, katakana, hangul):
        est = estimate_tokens(text)
        assert est > estimate_tokens(greek)
        assert est == 75  # 0.75 tokens/char


def test_estimate_tokens_keeps_latin_and_typographic_punctuation_in_base_bucket():
    latin_accented = "éàüñçőű" * 16  # 112 chars
    typographic = "a—b…c→d≠" * 16  # 128 chars
    assert estimate_tokens(latin_accented) == len(latin_accented) // 4
    assert estimate_tokens(typographic) == len(typographic) // 4


def test_estimate_glossary_tokens_non_ascii_exceeds_uniform_div_by_4():
    glossary = {
        "terms": [
            {"term": f"Hero{i}", "translation": f"Ήρωας{i}", "type": "person", "gender": "masculine"}
            for i in range(10)
        ]
    }
    rendered = _build_glossary_context(glossary, limit=SYSTEM_GLOSSARY_LIMIT)
    assert estimate_glossary_tokens(glossary) == estimate_tokens(rendered)
    assert estimate_glossary_tokens(glossary) > len(rendered) // 4


def test_project_token_summary_uses_project_language_and_structured_mode():
    glossary = _sample_glossary(5)
    context_guide = "A cyberpunk mystery set in Neo-Tokyo."
    storage.create_project(
        "GreekShow",
        {
            "show_name": "GreekShow",
            "target_language": "Greek",
            "glossary": glossary,
            "context_guide": context_guide,
        },
    )

    with patch("routers.projects.resolve_model", return_value="gemini-2.5-flash"), patch(
        "routers.projects.use_structured_output", return_value=True
    ):
        summary_structured = asyncio.run(get_project_token_summary("GreekShow"))

    assert set(summary_structured.keys()) == {
        "glossary_tokens",
        "context_tokens",
        "base_instruction_tokens",
        "total_static_tokens",
    }
    assert summary_structured["glossary_tokens"] == estimate_glossary_tokens(glossary)
    assert summary_structured["context_tokens"] == estimate_tokens(context_guide)
    assert summary_structured["base_instruction_tokens"] == get_base_instruction_tokens(
        target_language="Greek",
        structured=True,
    )
    assert summary_structured["total_static_tokens"] == (
        summary_structured["glossary_tokens"]
        + summary_structured["context_tokens"]
        + summary_structured["base_instruction_tokens"]
    )

    with patch("routers.projects.resolve_model", return_value="gemini-2.5-flash"), patch(
        "routers.projects.use_structured_output", return_value=False
    ):
        summary_plain = asyncio.run(get_project_token_summary("GreekShow"))

    assert summary_plain["base_instruction_tokens"] == get_base_instruction_tokens(
        target_language="Greek",
        structured=False,
    )
    assert summary_plain["base_instruction_tokens"] != summary_structured["base_instruction_tokens"]
