import re
from typing import Any, Dict, Optional

from adk_agents.translator_agent import (
    SYSTEM_GLOSSARY_LIMIT,
    _build_glossary_context,
    build_translator_instruction,
)

# Script-aware token density buckets measured in quarter-tokens per character
# (divisor = 4, so pure ASCII and Latin/punctuation always equal len(text) // 4):
# - Base bucket (1 quarter-token = 0.25 tokens/char): ASCII, Latin-1/Extended,
#   digits, whitespace, and common typographic punctuation/symbols (—, …, →, ≠).
# - Non-Latin alphabetic/abjad/abugida scripts (2 quarter-tokens = 0.50 tokens/char,
#   extra +1): Greek, Cyrillic, Armenian, Hebrew, Arabic, Devanagari/Indic, Thai,
#   Lao, Tibetan, Myanmar, Georgian, Ethiopic, Khmer, Mongolian, etc.
# - CJK, Kana, and Hangul scripts (3 quarter-tokens = 0.75 tokens/char, extra +2):
#   Han ideographs, Hiragana, Katakana, Bopomofo, Hangul, CJK punctuation/fullwidth.
_NON_LATIN_ALPHA_RUN_RE = re.compile(
    r"[\u0370-\u10ff\u1200-\u1cff\u1f00-\u1fff\u2c00-\u2c5f\u2c80-\u2cff"
    r"\u2d00-\u2dff\ua640-\ua69f\ufb1d-\ufdff\ufe70-\ufefe]+"
)
_CJK_RUN_RE = re.compile(
    r"[\u1100-\u11ff\u2e80-\u2fff\u3000-\u9fff\ua960-\ua97f\uac00-\ud7ff"
    r"\uf900-\ufaff\ufe30-\ufe4f\uff00-\uffef\U00020000-\U0003ffff]+"
)


def estimate_quarter_tokens(text: Optional[str]) -> int:
    """Return the exact additive quarter-token count used by :func:`estimate_tokens`.

    Because every character maps independently to 1, 2, or 3 quarter-tokens,
    ``estimate_quarter_tokens(a + b) == estimate_quarter_tokens(a) + estimate_quarter_tokens(b)``
    always holds, enabling exact O(1) incremental budget accounting.
    """
    if not text:
        return 0
    if text.isascii():
        return len(text)

    extra_quarter_tokens = sum(len(m) for m in _NON_LATIN_ALPHA_RUN_RE.findall(text))
    extra_quarter_tokens += 2 * sum(len(m) for m in _CJK_RUN_RE.findall(text))
    return len(text) + extra_quarter_tokens


def estimate_tokens(text: Optional[str]) -> int:
    """Estimate Gemini token count using deterministic script-aware character weights.

    Pure ASCII, Latin-extended text, and common typographic punctuation use 0.25
    tokens/char (exact ``len(text) // 4``). Non-Latin alphabetic scripts (Greek,
    Cyrillic, Arabic, Hebrew, Devanagari, Thai, etc.) use 0.50 tokens/char, and
    CJK/Kana/Hangul characters use 0.75 tokens/char.
    """
    return estimate_quarter_tokens(text) // 4


def estimate_glossary_tokens(
    glossary: Optional[Dict[str, Any]],
    limit: Optional[int] = SYSTEM_GLOSSARY_LIMIT,
) -> int:
    """Estimate tokens for the glossary formatted as a compact prompt pipe-table."""
    if not glossary or not glossary.get("terms"):
        return 0

    glossary_context = _build_glossary_context(glossary, limit=limit)
    return estimate_tokens(glossary_context)


def get_base_instruction_tokens(
    target_language: str = "English",
    structured: bool = False,
) -> int:
    """Estimate tokens for the static TranslatorAgent system instructions."""
    instruction = build_translator_instruction(
        target_language=target_language,
        glossary=None,
        context_guide="",
        structured=structured,
    )
    return estimate_tokens(instruction)
