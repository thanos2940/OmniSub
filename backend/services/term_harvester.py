"""
Term Harvester Service — Automated Named Entity & Key Term Extraction from Subtitles.

Scans translated dialogue for high-value entities (characters, locations, organizations,
unique lore items/jargon) not yet present in the project or parent universe glossaries.
"""

import asyncio
import logging
from typing import List, Dict, Optional
from pydantic import BaseModel, Field

from utils import storage
from utils.llm_utils import attach_local_quotes, loads_tolerant, strip_reasoning_blocks
from utils.text_normalize import normalize_japanese_term
from utils.language_codes import to_code
from utils.work_origin import is_japanese_work

logger = logging.getLogger(__name__)

DEFAULT_GLOSSARY_HARVEST_MAX_TERMS = 150


class HarvestedTerm(BaseModel):
    term: str = Field(description="Canonical English source term as it appears or should be indexed")
    translation: str = Field(description="Exact localized translation used or recommended in the target language")
    type: str = Field(default="other", description="character|location|organization|object|technique|other")
    gender: str = Field(default="n/a", description="masculine|feminine|neuter|n/a")
    description: str = Field(default="", description="Brief context or role description (1 short sentence)")
    confidence: float = Field(default=0.9, description="Confidence score between 0.0 and 1.0")


class HarvestedTermsResponse(BaseModel):
    discovered_terms: List[HarvestedTerm] = Field(default_factory=list)


def resolve_glossary_harvest_max_terms(global_config: Optional[Dict] = None) -> int:
    """Resolve the automatic glossary harvest maturity cap (<= 0 disables cap)."""
    if not isinstance(global_config, dict):
        return DEFAULT_GLOSSARY_HARVEST_MAX_TERMS
    raw = global_config.get("glossary_harvest_max_terms", DEFAULT_GLOSSARY_HARVEST_MAX_TERMS)
    if raw is None:
        return DEFAULT_GLOSSARY_HARVEST_MAX_TERMS
    try:
        return int(raw)
    except (TypeError, ValueError):
        return DEFAULT_GLOSSARY_HARVEST_MAX_TERMS


def count_glossary_terms(glossary: Optional[Dict]) -> int:
    """Count unique non-empty normalized terms in a glossary dict."""
    if not isinstance(glossary, dict):
        return 0
    terms = glossary.get("terms")
    if not isinstance(terms, list):
        return 0
    seen = set()
    for t in terms:
        if not isinstance(t, dict):
            continue
        term_str = (t.get("term") or t.get("source") or "").lower().strip()
        if term_str:
            seen.add(term_str)
    return len(seen)

def _build_harvest_instruction(target_language: str, use_schema: bool) -> str:
    is_greek = (target_language or "").strip().lower() in ("greek", "el", "ελληνικά")
    greek_rule = (
        "\n6. For Greek target language, Japanese names in anime and other Japanese works place the Greek accent "
        "(τόνος) on the FIRST syllable (e.g., Tanjiro -> Τάντζιρο, Zenitsu -> Ζένιτσου, Nezuko -> Νέζουκο, "
        "Naruto -> Νάρουτο), or on the third syllable from the end when the name has four or more syllables "
        "(Inosuke -> Ινόσουκε)."
        if is_greek
        else ""
    )

    instruction = (
        "You are an expert subtitle terminology and localization analyst.\n"
        "Your task is to analyze translated dialogue lines and extract key named entities and domain-specific "
        "terminology that should be added to the project's localization glossary.\n\n"
        "Focus on:\n"
        "1. Character names, nicknames, aliases, and titles (e.g., \"Doctor Strange\", \"Iron Man\", \"Cap\", \"Sensei\").\n"
        "2. Locations, fictional realms, planets, and landmarks (e.g., \"Asgard\", \"Wakanda\", \"Sanctum Sanctorum\").\n"
        "3. Organizations, factions, military units, and groups (e.g., \"S.H.I.E.L.D.\", \"Hydra\", \"Avengers\").\n"
        "4. Unique objects, artifacts, spells, weapons, and technology (e.g., \"Mjolnir\", \"Infinity Stones\", \"Tesseract\").\n"
        "5. Specialized lore jargon or recurring cultural terms."
        f"{greek_rule}\n\n"
        "Exclude:\n"
        "- Common, everyday conversational words (e.g., \"car\", \"house\", \"friend\", \"morning\", \"police\").\n"
        "- Terms already provided in the existing glossary."
    )

    if not use_schema:
        instruction += (
            "\n\nFor each term, output:\n"
            "- \"term\": Canonical English source term as it appears or should be indexed.\n"
            "- \"translation\": The exact localized translation used or recommended in the target language.\n"
            "- \"type\": One of \"character\", \"location\", \"organization\", \"object\", \"technique\", \"other\".\n"
            "- \"gender\": Grammatical gender in the target language (\"masculine\", \"feminine\", \"neuter\", or \"n/a\").\n"
            "- \"description\": Brief context or role description (1 short sentence).\n"
            "- \"confidence\": Float between 0.0 and 1.0.\n\n"
            "You MUST return a valid JSON object matching this schema:\n"
            "{\n"
            "  \"discovered_terms\": [\n"
            "    {\n"
            "      \"term\": \"...\",\n"
            "      \"translation\": \"...\",\n"
            "      \"type\": \"...\",\n"
            "      \"gender\": \"...\",\n"
            "      \"description\": \"...\",\n"
            "      \"confidence\": 0.95\n"
            "    }\n"
            "  ]\n"
            "}\n"
        )

    return instruction


async def harvest_terms_from_lines(
    source_lines: List[str],
    target_lines: List[str],
    target_language: str = "Greek",
    existing_glossary: Optional[Dict] = None,
    model_name: Optional[str] = None,
    japanese_work: bool = False,
    project_metadata: Optional[Dict] = None,
    max_existing_terms: Optional[int] = None,
) -> List[Dict]:
    """Extract key terms from paired source and translated dialogue lines. ``japanese_work``: the project
    is an anime or Japanese work, so romaji names get the Greek accent on their first syllable."""
    if not source_lines or not target_lines:
        return []

    # Compile existing terms to avoid duplicates
    existing_terms_set = set()
    if existing_glossary and "terms" in existing_glossary:
        for t in existing_glossary["terms"]:
            if not isinstance(t, dict):
                continue
            term_str = (t.get("term") or t.get("source") or "").lower().strip()
            if term_str:
                existing_terms_set.add(term_str)

    if max_existing_terms is not None and max_existing_terms > 0 and len(existing_terms_set) >= max_existing_terms:
        logger.info(
            f"Skipping term harvesting: existing glossary has {len(existing_terms_set)} term(s), "
            f"meeting maturity cap ({max_existing_terms})."
        )
        return []

    # Format dialogue sample (limit to representative window if huge)
    sample_pairs = []
    max_lines = min(len(source_lines), len(target_lines), 250)
    tgt_tag = to_code(target_language).upper()
    for i in range(max_lines):
        src = source_lines[i].strip()
        tgt = target_lines[i].strip()
        if src and tgt:
            sample_pairs.append(f"Line {i+1}: [EN] {src}  -->  [{tgt_tag}] {tgt}")

    if not sample_pairs:
        return []

    dialogue_block = "\n".join(sample_pairs)
    sorted_existing_terms = sorted(existing_terms_set)
    existing_terms_summary = ", ".join(sorted_existing_terms) or "(none)"

    prompt = f"""Target Language: {target_language}

Existing Glossary Terms (DO NOT output these):
{existing_terms_summary}

Translated Subtitle Dialogue:
{dialogue_block}

Analyze the dialogue above and extract all new named entities and key terms. Return JSON with the "discovered_terms" array."""

    try:
        from services import agy_llm
        if agy_llm.agent_mode():
            # Agent mode: the agent CLI answers (the Gemini API only for a prompt its filter refuses).
            from services import agent_prompts as ap
            from services.project_bootstrap import clean_terms
            pairs = [(s.strip(), t.strip()) for s, t in zip(source_lines, target_lines) if s.strip() and t.strip()]
            reply = await agy_llm.acomplete(
                ap.harvest_prompt(target_language, pairs[:max_lines], sorted(existing_terms_set)), purpose="harvest_terms")
            candidates = [{**c, "description": c.get("notes", "")}
                          for c in clean_terms(ap.parse_reply(reply, allowed=set())["terms"])]
        else:
            from adk_agents.llm_factory import generate
            from utils.model_resolver import resolve_model
            from utils.structured_output import use_structured_output

            meta = project_metadata if isinstance(project_metadata, dict) else {"settings": {}}
            chosen_model = model_name or resolve_model("glossary", meta)
            use_schema = use_structured_output(chosen_model)
            schema = HarvestedTermsResponse if use_schema else None

            # Call via LLM seam (handles Gemini, LiteLLM local models, etc.)
            response_text = await generate(
                model_name=chosen_model,
                prompt=prompt,
                system_instruction=_build_harvest_instruction(target_language, use_schema=use_schema),
                response_schema=schema,
                role="glossary",
            )

            clean_text = strip_reasoning_blocks(response_text or "")
            data = loads_tolerant(clean_text) or {}
            candidates = data.get("discovered_terms", []) if isinstance(data, dict) else []

        is_greek = (target_language or "").strip().lower() in ("greek", "el", "ελληνικά")

        # Filter and sanitize
        valid_terms = []
        for cand in candidates:
            term_name = cand.get("term", "").strip()
            translation = cand.get("translation", "").strip()
            if not term_name or not translation:
                continue
            if term_name.lower() in existing_terms_set:
                continue

            if is_greek:
                translation = normalize_japanese_term(term_name, translation, japanese_work)

            valid_terms.append({
                "term": term_name,
                "translation": translation,
                "type": cand.get("type", "other"),
                "gender": cand.get("gender", "n/a"),
                "description": cand.get("description", ""),
                "context_snippet": cand.get("context_snippet", ""),
                "confidence": cand.get("confidence", 0.9),
                "case_sensitive": True,
                "keep_original": False,
            })

        attach_local_quotes(valid_terms, source_lines[:max_lines], field="context_snippet")
        return valid_terms

    except Exception as e:
        logger.error(f"Term harvesting failed: {e}", exc_info=True)
        return []


async def harvest_terms_for_episode(
    project_name: str,
    episode_name: str,
    model_name: Optional[str] = None,
    max_existing_terms: Optional[int] = None,
    *,
    project_metadata: Optional[Dict] = None,
    episode_data: Optional[List[Dict]] = None,
) -> List[Dict]:
    """Harvest terms from a specific episode in a project."""
    meta = (
        project_metadata
        if project_metadata is not None
        else await asyncio.to_thread(storage.load_resolved_project_metadata, project_name)
    )
    if not meta:
        return []

    existing_glossary = meta.get("glossary", {"terms": []})
    if max_existing_terms is not None and max_existing_terms > 0:
        existing_count = count_glossary_terms(existing_glossary)
        if existing_count >= max_existing_terms:
            logger.info(
                f"Skipping term harvesting for {project_name}/{episode_name}: "
                f"existing glossary has {existing_count} term(s), meeting maturity cap ({max_existing_terms})."
            )
            return []

    if episode_data is None:
        episode_data = await asyncio.to_thread(storage.load_episode_data, project_name, episode_name)
    if not episode_data:
        return []

    target_lang = meta.get("target_language", "Greek")
    target_code = to_code(target_lang)

    source_lines = []
    target_lines = []

    for item in episode_data:
        orig = item.get("original", "")
        trans = (
            item.get("translations", {}).get(target_code)
            or item.get("translated")
            or item.get("translation")
            or ""
        )
        if orig and trans:
            source_lines.append(orig)
            target_lines.append(trans)

    if not source_lines:
        return []

    return await harvest_terms_from_lines(
        source_lines=source_lines,
        target_lines=target_lines,
        target_language=target_lang,
        existing_glossary=existing_glossary,
        model_name=model_name,
        japanese_work=is_japanese_work(meta),
        project_metadata=meta,
        max_existing_terms=max_existing_terms,
    )
