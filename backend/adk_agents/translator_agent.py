"""
Translator Agent - Context-Aware Subtitle Translation

Translates subtitle text while maintaining glossary consistency,
cultural adaptation, and natural dialogue flow.
"""

import re

from google.adk.agents import Agent
from .llm_factory import create_model
from typing import Dict, List, Optional
from utils.cache_manager import glossary_term_sort_key

from utils.translation_rules import (  # noqa: F401 — re-exported for callers/tests
    GLOSSARY_JUDGMENT_RULE,
    _spoken_greek_idioms_rule,
    _pro_drop_rule,
    _active_voice_rule,
    _contractions_rule,
    _register_boundaries_and_slang_rule,
    _profanity_rule,
    _subtitle_cadence_rule,
    _second_person_rule,
    _morphological_guidance_rule,
    _script_integrity_rule,
    _japanese_names_greek_rule,
    _gender_agreement_rule,
    _greek_punctuation_rule,
)


def _flatten_cue(text: str) -> str:
    """Collapse a multi-line subtitle cue to a single line for translation.

    A cue's display line breaks are a layout artifact, not semantics — and feeding
    them to the model (as ``<br>``) makes it split a two-line cue into two numbered
    entries, which shifts every following line (the split-and-shift bug). We send
    flat text and ask for a single line back; subtitle wrapping is reapplied
    afterwards by the conformance / SubtitleEdit pass.
    """
    if not text:
        return text
    flat = text.replace("<br>", " ").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", flat).strip()


# Compact type/gender abbreviations to save tokens
_TYPE_ABBREV = {"person": "P", "location": "L", "organization": "O", "object": "obj", "technique": "T", "other": ""}
_GENDER_ABBREV = {"masculine": "m", "feminine": "f", "neuter": "n", "n/a": ""}


# A glossary longer than this is not written into the translator's instruction when every request carries the terms
# its own lines use ("Priority glossary for this scene"): a show with hundreds of terms would otherwise send all of
# them with every scene, for the handful each scene needs. Smaller glossaries stay, for the model's overview.
SYSTEM_GLOSSARY_LIMIT = 60


def _build_glossary_context(glossary: Dict, limit: Optional[int] = None) -> str:
    """Format glossary as a compact pipe-delimited table to minimize tokens.

    Format: source|translation|type|gender|flags
    Flags: cs=case-sensitive, ci=case-insensitive, ko=keep-original
    ``limit``: with more terms than this, only a note that each batch lists the terms its lines use.
    """
    if not glossary or not glossary.get("terms"):
        return "(none)"
    if limit is not None and len(glossary["terms"]) > limit:
        return ("(the show's glossary is long: each batch of lines comes with the glossary terms those lines use, "
                "under \"Priority glossary for this scene\"; follow those renderings)")

    rows = []
    for term in sorted(glossary["terms"], key=glossary_term_sort_key):
        src = term.get("term", "")
        if not src:
            continue

        flags = ["cs" if term.get("case_sensitive", True) else "ci"]
        if term.get("keep_original", False):
            tgt = src
            flags.append("ko")
        else:
            tgt = term.get("translation", src)

        t = _TYPE_ABBREV.get(term.get("type", ""), "")
        g = _GENDER_ABBREV.get(term.get("gender", "n/a"), "")

        # Only emit non-empty fields
        meta = "|".join(x for x in [t, g, *flags] if x)
        desc = term.get("description", "")
        sense = (term.get("sense") or "").strip()
        if sense:  # a word that also has an everyday meaning: the term applies only in this sense
            desc = f"{desc} — only as {sense}" if desc else f"only as {sense}"
        row = f"{src}|{tgt}|{meta}" + (f"|{desc}" if desc else "")
        rows.append(row)

    header = "# source|translation|type|gender|case\n"
    return header + "\n".join(rows)


def _build_instruction(
    target_language: str,
    glossary_context: str,
    context_guide: str = "",
    structured: bool = False,
) -> str:
    """Build slim instruction for the translator agent."""

    context_section = f"\n{context_guide}\n" if context_guide else ""
    second_person = _second_person_rule(target_language)
    morphology_rule = _morphological_guidance_rule(target_language)
    idioms_rule = _spoken_greek_idioms_rule(target_language)
    pro_drop = _pro_drop_rule(target_language)
    pro_drop_line = f"\n{pro_drop}" if pro_drop else ""
    active_voice = _active_voice_rule(target_language)
    active_voice_line = f"\n{active_voice}" if active_voice else ""
    contractions = _contractions_rule(target_language)
    contractions_line = f"\n{contractions}" if contractions else ""
    register_slang = _register_boundaries_and_slang_rule(target_language)
    register_slang_line = f"\n{register_slang}" if register_slang else ""
    profanity = _profanity_rule(target_language)
    profanity_line = f"\n{profanity}" if profanity else ""
    cadence = _subtitle_cadence_rule(target_language)
    cadence_line = f"\n{cadence}" if cadence else ""
    jp_names_rule = _japanese_names_greek_rule(target_language)
    jp_line = f"\n{jp_names_rule}" if jp_names_rule else ""
    script_rule = _script_integrity_rule(target_language)
    script_line = f"\n{script_rule}" if script_rule else ""
    gender_rule = _gender_agreement_rule(target_language)
    script_line = (f"\n{gender_rule}" if gender_rule else "") + script_line
    punct_rule = _greek_punctuation_rule(target_language)
    script_line += f"\n{punct_rule}" if punct_rule else ""

    if structured:
        return f"""Translate subtitles to {target_language}. You MUST output valid JSON conforming to the requested schema.
The JSON object has a "lines" key containing an array of objects, each with:
- "i": the 1-based source index (e.g. 1, 2, 3...) matching the input line number.
- "t": the translated text for that line.

Rules:
- STRICT 1:1 MAPPING: Each input line index must appear EXACTLY ONCE in the output. Never split a translation across two JSON entries. The output array length MUST equal the input line count.
- ONE LINE PER CUE: each input line is one complete subtitle cue — return its translation as a SINGLE line of plain text with NO line breaks. Never break a cue into multiple lines or entries; subtitle wrapping is applied automatically afterwards.
{GLOSSARY_JUDGMENT_RULE}
{morphology_rule}
{idioms_rule}{pro_drop_line}{active_voice_line}{contractions_line}{register_slang_line}{profanity_line}{cadence_line}
{second_person}{script_line}{jp_line}
- Flags: cs=match case exactly, ci=adapt casing naturally, ko=KEEP ORIGINAL (do not translate!).
- Translate only what appears in source: "Rin" ≠ "Rin Tohsaka" unless the full name is present.
- TRANSLATION PURITY: Output ONLY the translated target text in {target_language}. NEVER repeat or include the original source text in your translation. NEVER output dual-language or paired text (e.g. "source -> target", "English -> Greek", "EN: ... EL: ..."). Never use arrows ("->", "=>", "→") to separate original and translation.
- Do NOT output internal reasoning blocks or any text outside the JSON.
{context_section}
Glossary (source|translation|type|gender|case):
{glossary_context}"""

    return f"""Translate subtitles to {target_language}. Output ONLY numbered translations — no extra text:

1| translated line one
2| translated line two

Rules:
- STRICT 1:1 MAPPING: Every input line N must produce EXACTLY ONE output line N|. Never split a translation across two numbered lines. If the translation is long, keep it ALL on a single N| line.
- The total number of output lines MUST equal the total number of input lines. No extra lines, no missing lines.
- ONE LINE PER CUE: each input line is one complete subtitle cue — return its translation as a SINGLE line of plain text with NO line breaks; subtitle wrapping is applied automatically afterwards.
{GLOSSARY_JUDGMENT_RULE}
{morphology_rule}
{idioms_rule}{pro_drop_line}{active_voice_line}{contractions_line}{register_slang_line}{profanity_line}{cadence_line}
{second_person}{script_line}{jp_line}
- Flags: cs=match case exactly, ci=adapt casing naturally, ko=KEEP ORIGINAL (do not translate!).
- Translate only what appears in source: "Rin" ≠ "Rin Tohsaka" unless the full name is present.
- TRANSLATION PURITY: Output ONLY the translated target text in {target_language}. NEVER repeat or include the original source text in your translation. NEVER output dual-language or paired text (e.g. "source -> target", "English -> Greek", "EN: ... EL: ..."). Never use arrows ("->", "=>", "→") to separate original and translation.
{context_section}
Glossary (source|translation|type|gender|case):
{glossary_context}"""


def build_translation_prompt(
    lines: List[str],
    target_language: str,
    context_line: str = "",
    few_shot_context: str = "",
    priority_glossary: str = "",
    character_context: str = "",
    episode_context: str = "",
    conformance_hint: str = "",
    negative_examples: str = "",
    lookahead_line: str = "",
    forced_translations: str = "",
    context_hint: Optional[str] = None,
) -> str:
    """Build a compact translation prompt for a batch of subtitle lines.

    Prompt section ordering (most → least stable) for Gemini cache efficiency:
      Episode-static tier (shared across all scenes in the episode):
        1. conformance_hint    — stable episode-level conformance rules
        2. episode_context     — same for every scene in the episode
        3. forced_translations — episode-level forced translations
      Per-scene tier (varies per scene / chunk):
        4. character_context   — per-scene filtered character profiles
        5. negative_examples   — per-scene retry blacklist constraints
        6. priority_glossary   — per-chunk filtered glossary
        7. few_shot_context    — per-chunk TM examples
        8. context_line        — previous scene hint
        9. lookahead_line      — lookahead hint
       10. numbered lines      — always unique

    Keeping stable episode-level sections at the front maximises Gemini implicit
    prefix cache hits across scenes within the same episode.
    """
    if context_hint is not None:
        context_line = context_hint
    numbered = "\n".join(
        f"{i + 1}| {_flatten_cue(line)}" for i, line in enumerate(lines)
    )
    ctx = f"[prev] {context_line}\n" if context_line else ""
    la = f"[lookahead (do NOT translate)] {lookahead_line}\n" if lookahead_line else ""
    fs = f"{few_shot_context}\n\n" if few_shot_context else ""
    pg = f"{priority_glossary}\n\n" if priority_glossary else ""
    ch = f"{character_context}\n\n" if character_context else ""
    ep = f"{episode_context}\n\n" if episode_context else ""
    cf = f"{conformance_hint}\n\n" if conformance_hint else ""
    neg = f"{negative_examples}\n\n" if negative_examples else ""
    forced = f"{forced_translations}\n\n" if forced_translations else ""
    return f"Translate to {target_language}:\n\n{cf}{ep}{forced}{ch}{neg}{pg}{fs}{ctx}{la}{numbered}"


def build_translator_instruction(
    target_language: str = "English",
    glossary: Dict = None,
    context_guide: str = "",
    structured: bool = False,
    glossary_limit: Optional[int] = None,
) -> str:
    """Public helper: the stable translator system-instruction text (for context caching, Plan 02)."""
    return _build_instruction(
        target_language,
        _build_glossary_context(glossary, glossary_limit),
        context_guide,
        structured,
    )


def create_translator_agent(
    model_name: str = "gemini-flash-lite-latest",
    glossary: Dict = None,
    target_language: str = "English",
    context_guide: str = "",
    temperature: Optional[float] = None,
    top_k: Optional[int] = None,
    top_p: Optional[float] = None,
    glossary_limit: Optional[int] = None,
) -> Agent:
    """Create Translator Agent for context-aware subtitle translation. ``glossary_limit``: see
    SYSTEM_GLOSSARY_LIMIT (only for callers whose prompts carry each batch's own glossary terms)."""
    glossary_context = _build_glossary_context(glossary, glossary_limit)

    from utils.structured_output import SceneTranslationResponse, use_structured_output
    structured = use_structured_output(model_name)
    instruction = _build_instruction(target_language, glossary_context, context_guide, structured)
    final_temp = temperature  # None: the model's own (Google) default

    return Agent(
        name="TranslatorAgent",
        model=create_model(
            model_name,
            temperature=final_temp,
            top_k=top_k,
            top_p=top_p,
            response_schema=SceneTranslationResponse if structured else None,
            role="translation",
        ),
        instruction=instruction,
        tools=[],
        output_schema=None,
        output_key="translation_result",
    )
