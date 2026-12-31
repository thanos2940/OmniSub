"""
Translator Agent - Context-Aware Subtitle Translation

Translates subtitle text while maintaining glossary consistency,
cultural adaptation, and natural dialogue flow.
"""

import re

from google.adk.agents import Agent
from .llm_factory import create_model
from typing import Dict, List, Optional, Sequence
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
    _formality_rule,
    _custom_instructions_rule,
)


_SPEAKER_BREAK_NOTE = ("[format] A literal \\n inside a line separates its two speakers: keep it between the same "
                       "two parts of the translation.\n")
_ASS_SPEAKER_BREAK_NOTE = _SPEAKER_BREAK_NOTE.replace("\\n inside", "\\N inside")


def _flatten_cue_keeping_speakers(text: str) -> str:
    """``_flatten_cue``, but the break between the speakers of a dash-dialogue cue stays: as the
    ``\\N`` an ASS cue is written with, otherwise as a literal ``\\n``."""
    from utils.cue_breaks import ASS_BREAK_TOKEN, BREAK_TOKEN
    from utils.subtitle_conformance import _detect_line_break, is_dash_dialogue, split_visual_lines
    if not text or not is_dash_dialogue(text):
        return _flatten_cue(text)
    token = ASS_BREAK_TOKEN if _detect_line_break(text) == ASS_BREAK_TOKEN else BREAK_TOKEN
    return token.join(_flatten_cue(part) for part in split_visual_lines(text) if part.strip())


def _speaker_break_notes(lines: Sequence[str], flat_lines: Sequence[str]) -> str:
    """The note for each kind of speaker break the numbered lines carry ("" when there is none)."""
    from utils.subtitle_conformance import _detect_line_break, is_dash_dialogue
    ass = srt = False
    for line, flat in zip(lines, flat_lines):
        if not is_dash_dialogue(line):
            continue
        if _detect_line_break(line) != "\n":
            ass = True
        elif flat != _flatten_cue(line):
            srt = True
    return (_SPEAKER_BREAK_NOTE if srt else "") + (_ASS_SPEAKER_BREAK_NOTE if ass else "")


def format_speaker_hints(speakers: Sequence[str]) -> str:
    """Who says which numbered line, as "1-3 Tanjiro; 4 Nezuko" ("" when nobody is named).

    Kept out of the numbered lines so that a translation never carries a name along."""
    spans: List[List] = []   # [first number, last number, speaker]
    for n, who in enumerate(speakers, start=1):
        if not who:
            continue
        if spans and spans[-1][2] == who and spans[-1][1] == n - 1:
            spans[-1][1] = n
        else:
            spans.append([n, n, who])
    return "; ".join(f"{a}{f'-{b}' if b != a else ''} {who}" for a, b, who in spans)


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


def _build_shared_rules(
    target_language: str,
    japanese_work: bool = True,
    formality_preference: str = "auto",
    custom_instructions: str = "",
) -> str:
    """Assemble shared translator rule bullets, omitting empty rules without blank lines.

    The formality and custom-instruction bullets are the ones ``translation_rules.build_style_guide`` writes
    for the agent lane, in the same places; unset they are empty and leave the instruction as it was."""
    rules = [
        GLOSSARY_JUDGMENT_RULE,
        _morphological_guidance_rule(target_language),
        _spoken_greek_idioms_rule(target_language),
        _pro_drop_rule(target_language),
        _active_voice_rule(target_language),
        _contractions_rule(target_language),
        _register_boundaries_and_slang_rule(target_language),
        _profanity_rule(target_language),
        _subtitle_cadence_rule(target_language),
        _second_person_rule(target_language),
        _formality_rule(target_language, formality_preference),
        _gender_agreement_rule(target_language),
        _script_integrity_rule(target_language),
        _greek_punctuation_rule(target_language),
        _japanese_names_greek_rule(target_language) if japanese_work else "",
        _custom_instructions_rule(custom_instructions),
        "- Flags: cs=match case exactly, ci=adapt casing naturally, ko=KEEP ORIGINAL (do not translate!).",
        '- Translate only what appears in source: "Rin" ≠ "Rin Tohsaka" unless the full name is present.',
        f'- TRANSLATION PURITY: Output ONLY the translated target text in {target_language}. NEVER repeat or include the original source text in your translation. NEVER output dual-language or paired text (e.g. "source -> target", "English -> Greek", "EN: ... EL: ..."). Never use arrows ("->", "=>", "→") to separate original and translation.',
    ]
    return "\n".join(rule for rule in rules if rule)


def _build_instruction(
    target_language: str,
    glossary_context: str,
    context_guide: str = "",
    structured: bool = False,
    japanese_work: bool = True,
    formality_preference: str = "auto",
    custom_instructions: str = "",
) -> str:
    """Build slim instruction for the translator agent."""

    context_section = f"\n{context_guide}\n" if context_guide else ""
    shared_rules = _build_shared_rules(
        target_language,
        japanese_work=japanese_work,
        formality_preference=formality_preference,
        custom_instructions=custom_instructions,
    )

    if structured:
        return f"""Translate subtitles to {target_language}. You MUST output valid JSON conforming to the requested schema.
The JSON object has a "lines" key containing an array of objects, each with:
- "i": the 1-based source index (e.g. 1, 2, 3...) matching the input line number.
- "t": the translated text for that line.

Rules:
- STRICT 1:1 MAPPING: Each input line index must appear EXACTLY ONCE in the output. Never split a translation across two JSON entries. The output array length MUST equal the input line count.
- ONE LINE PER CUE: each input line is one complete subtitle cue — return its translation as a SINGLE line of plain text with NO line breaks. Never break a cue into multiple lines or entries; subtitle wrapping is applied automatically afterwards.
{shared_rules}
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
{shared_rules}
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
    speaker_hints: str = "",
    keep_speaker_breaks: bool = False,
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
       10. speaker_hints       — who says which line (``format_speaker_hints``)
       11. numbered lines      — always unique

    ``keep_speaker_breaks``: a two-speaker cue keeps the break between its speakers as a literal ``\\n`` (``\\N`` in ASS)
    (the retranslation lanes, which put it back with ``utils.cue_breaks.restore_cue_breaks``).

    Keeping stable episode-level sections at the front maximises Gemini implicit
    prefix cache hits across scenes within the same episode.
    """
    if context_hint is not None:
        context_line = context_hint
    flatten = _flatten_cue_keeping_speakers if keep_speaker_breaks else _flatten_cue
    flat_lines = [flatten(line) for line in lines]
    numbered = "\n".join(f"{i + 1}| {line}" for i, line in enumerate(flat_lines))
    note = _speaker_break_notes(lines, flat_lines) if keep_speaker_breaks else ""
    who = f"[speakers (context only)] {speaker_hints}\n" if speaker_hints else ""
    ctx = f"[prev] {context_line}\n" if context_line else ""
    la = f"[lookahead (do NOT translate)] {lookahead_line}\n" if lookahead_line else ""
    fs = f"{few_shot_context}\n\n" if few_shot_context else ""
    pg = f"{priority_glossary}\n\n" if priority_glossary else ""
    ch = f"{character_context}\n\n" if character_context else ""
    ep = f"{episode_context}\n\n" if episode_context else ""
    cf = f"{conformance_hint}\n\n" if conformance_hint else ""
    neg = f"{negative_examples}\n\n" if negative_examples else ""
    forced = f"{forced_translations}\n\n" if forced_translations else ""
    return f"Translate to {target_language}:\n\n{cf}{ep}{forced}{ch}{neg}{pg}{fs}{ctx}{la}{who}{note}{numbered}"


def build_translator_instruction(
    target_language: str = "English",
    glossary: Dict = None,
    context_guide: str = "",
    structured: bool = False,
    glossary_limit: Optional[int] = None,
    japanese_work: bool = True,
    formality_preference: str = "auto",
    custom_instructions: str = "",
) -> str:
    """Public helper: the stable translator system-instruction text (for context caching, Plan 02)."""
    return _build_instruction(
        target_language,
        _build_glossary_context(glossary, glossary_limit),
        context_guide,
        structured,
        japanese_work=japanese_work,
        formality_preference=formality_preference,
        custom_instructions=custom_instructions,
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
    japanese_work: bool = True,
    formality_preference: str = "auto",
    custom_instructions: str = "",
) -> Agent:
    """Create Translator Agent for context-aware subtitle translation. ``glossary_limit``: see
    SYSTEM_GLOSSARY_LIMIT (only for callers whose prompts carry each batch's own glossary terms)."""
    glossary_context = _build_glossary_context(glossary, glossary_limit)

    from utils.structured_output import SceneTranslationResponse, use_structured_output
    structured = use_structured_output(model_name)
    instruction = _build_instruction(
        target_language,
        glossary_context,
        context_guide,
        structured,
        japanese_work=japanese_work,
        formality_preference=formality_preference,
        custom_instructions=custom_instructions,
    )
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
