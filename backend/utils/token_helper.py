from typing import Any, Dict, Optional

from adk_agents.translator_agent import (
    SYSTEM_GLOSSARY_LIMIT,
    _build_glossary_context,
    build_translator_instruction,
)


def estimate_tokens(text: str) -> int:
    """Estimate tokens using the 4-characters-per-token heuristic (len(text) // 4)."""
    if not text:
        return 0
    return len(text) // 4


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
