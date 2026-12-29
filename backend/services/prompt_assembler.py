"""
PromptAssembler (v2 plan, D4) — one authority for translation context.

Every translation request — live scene, whole-episode (D1), or Batch API (D3) —
assembles its system instruction + user prompt + response schema here, so a batch
translation is *identical in quality* to a live one and context changes happen in
exactly one place.

The "bible" is the stable per-project context block (glossary + context guide,
rendered as the translator system instruction), hash-versioned so episodes can
record which bible they were translated under (targeted re-translation later).

Strict byte-order prefix stability for Gemini implicit prefix caching:
1. System Instruction / Bible (System rules + sorted Glossary table)
2. Conformance Hints (episode-static)
3. Episode Context Guide (episode-static)
4. Forced Translations (episode-static)
5. Character Profiles Context (per-scene)
6. Negative Blacklist Examples (per-scene)
7. Priority Glossary Block (per-scene)
8. Translation Memory (TM) Few-shot Examples (per-scene)
9. Dialogue Flow Hints: Previous scene trailing context + Lookahead peek + who speaks (per-scene)
10. Numbered Input Cues (per-scene)
"""

import hashlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from adk_agents.translator_agent import (
    SYSTEM_GLOSSARY_LIMIT,
    build_translator_instruction,
    build_translation_prompt,
    format_speaker_hints,
)
from utils.cache_manager import compute_fingerprint
from utils.structured_output import (
    SceneTranslationResponse,
    EpisodeTranslationResponse,
    VerifiedEpisodeTranslationResponse,
    use_structured_output,
    use_source_echo,
)


@dataclass
class Bible:
    """Compiled stable context for one project/target-language pair."""
    project_name: str
    target_language: str
    system_instruction: str
    fingerprint: str
    glossary: Dict
    structured: bool
    model_name: str
    glossary_in_system: bool = True


@dataclass
class TranslationRequest:
    """Everything needed to issue one translation call on any lane."""
    system_instruction: str
    prompt: str
    response_schema: Optional[type]
    expected_count: int
    structured: bool
    # Maps the request's 1-based line numbers back to global parsed_srt indices.
    index_map: List[int] = field(default_factory=list)
    # When True the response carries a per-line source echo ("s") to verify against
    # the source before mapping (source-echo guard); a mismatch drops to a gap.
    verify_echo: bool = False
    # Per-request output rules (e.g. _SOURCE_ECHO_RULE, _NEW_TERMS_RULE) appended to
    # system_instruction for uncached calls and injected into user_prompt when cached.
    request_rules: str = ""

    def extract_prompt_prefix(self) -> str:
        """Extract the static prompt prefix before the dynamic numbered cues."""
        return extract_prompt_prefix(self.prompt)

    def compute_cache_fingerprint(self) -> str:
        """Compute SHA-256 fingerprint of the full cached prefix (system instruction + static prompt prefix)."""
        prefix = self.extract_prompt_prefix()
        payload = f"{self.system_instruction}\n---\n{prefix}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def extract_prompt_prefix(prompt: str) -> str:
    """Extract everything in the user prompt prior to the first numbered cue line (e.g. '1| ...')."""
    lines = prompt.splitlines()
    prefix_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("1| ") or (stripped.startswith("1|") and len(stripped) > 2 and stripped[2] != "|"):
            break
        prefix_lines.append(line)
    return "\n".join(prefix_lines)


def verify_prefix_stability(req1: TranslationRequest, req2: TranslationRequest) -> bool:
    """Verify that two translation requests share byte-identical system instruction and static prompt prefix."""
    if req1.system_instruction != req2.system_instruction:
        return False
    return req1.extract_prompt_prefix() == req2.extract_prompt_prefix()


def compile_bible(
    project_name: str,
    project_meta: Dict,
    model_name: str,
    target_language: Optional[str] = None,
    explicit_cache: bool = False,
) -> Bible:
    """Build the stable system instruction + fingerprint for a project."""
    from utils import storage
    from utils.translation_rules import resolve_style_preferences
    from utils.work_origin import is_japanese_work
    resolved_meta = project_meta
    if project_name:
        db_meta = storage.load_resolved_project_metadata(project_name)
        if db_meta:
            resolved_meta = db_meta

    glossary = (resolved_meta or {}).get("glossary", {"terms": []})
    context_guide = (resolved_meta or {}).get("context_guide", "")
    target = target_language or (resolved_meta or {}).get("target_language", "English")
    structured = use_structured_output(model_name)
    japanese_work = is_japanese_work(resolved_meta)
    style = resolve_style_preferences(resolved_meta)
    terms = (glossary or {}).get("terms") or []
    glossary_limit = None if explicit_cache else SYSTEM_GLOSSARY_LIMIT
    glossary_in_system = bool(explicit_cache or len(terms) <= SYSTEM_GLOSSARY_LIMIT)
    instruction = build_translator_instruction(
        target,
        glossary,
        context_guide,
        structured=structured,
        glossary_limit=glossary_limit,
        japanese_work=japanese_work,
        **style,
    )
    return Bible(
        project_name=project_name,
        target_language=target,
        system_instruction=instruction,
        fingerprint=compute_fingerprint(
            glossary,
            context_guide,
            model_name=model_name,
            target_language=target,
            structured=structured,
            japanese_work=japanese_work,
            system_instruction=instruction,
            **style,
        ),
        glossary=glossary,
        structured=structured,
        model_name=model_name,
        glossary_in_system=glossary_in_system,
    )


_NEW_TERMS_RULE = (
    "\nAdditionally, output a top-level \"new_terms\" array (max 10): recurring proper "
    "nouns or domain terms in the source that are NOT in the glossary, each as "
    "{\"term\", \"translation\", \"type\"} using the rendering you chose. Empty array if none."
)

_EPISODE_SUMMARY_RULE = (
    "\nAdditionally, output a top-level \"episode_summary\" string in plain English: "
    "2-3 sentences (max 50 words) summarizing key events, character developments, and "
    "new terminology introduced in this episode. Do NOT transcribe dialogue — summarize what happened."
)

_SOURCE_ECHO_RULE = (
    "\nEach line object MUST also include an \"s\" field: copy the first 3-4 words of "
    "the SOURCE line at that index VERBATIM from the input. It is used only to verify "
    "alignment — never translate or alter it, and make sure it matches the line you "
    "put in \"i\"."
)


def _should_omit_priority_glossary(bible: Bible) -> bool:
    """True when the full glossary is embedded in system_instruction and small
    enough (<= SYSTEM_GLOSSARY_LIMIT terms) that repeating a priority_glossary
    block in the user prompt is pure token bloat."""
    if bible.glossary_in_system is False:
        return False
    terms = (bible.glossary or {}).get("terms") or []
    return 0 < len(terms) <= SYSTEM_GLOSSARY_LIMIT


def speaker_hints_for(cues: Sequence[Dict]) -> str:
    """Who says which of ``cues``, numbered as in the prompt, from the subtitle file's own speaker names."""
    from services.translation.cue_dedup import cue_speaker
    return format_speaker_hints([cue_speaker(cue) for cue in cues])


def assemble_episode_request(
    bible: Bible,
    lines: List[Dict],
    indices: List[int],
    episode_context: str = "",
    conformance_hint: str = "",
    character_context: str = "",
    negative_examples: str = "",
    priority_glossary: str = "",
    few_shot_context: str = "",
    forced_translations: str = "",
    context_hint: str = "",
    lookahead_hint: str = "",
    collect_new_terms: bool = False,
    collect_summary: bool = False,
    force_echo: bool = False,
    keep_speaker_breaks: bool = False,
) -> TranslationRequest:
    """Whole-episode request (D1): all untranslated lines in one numbered list.

    ``lines``/``indices`` are the untranslated subset and their global indices.
    ``keep_speaker_breaks``: see ``build_translation_prompt``.
    """
    source_texts = [l.get("original", "") for l in lines]
    effective_priority = "" if _should_omit_priority_glossary(bible) else priority_glossary
    prompt = build_translation_prompt(
        source_texts,
        bible.target_language,
        context_line=context_hint,
        few_shot_context=few_shot_context,
        priority_glossary=effective_priority,
        character_context=character_context,
        episode_context=episode_context,
        conformance_hint=conformance_hint,
        negative_examples=negative_examples,
        lookahead_line=lookahead_hint,
        forced_translations=forced_translations,
        speaker_hints=speaker_hints_for(lines),
        keep_speaker_breaks=keep_speaker_breaks,
    )
    system_instruction = bible.system_instruction
    schema = None
    verify_echo = False
    rules_parts: List[str] = []
    if bible.structured:
        echo = force_echo or use_source_echo(bible.model_name)
        if echo:
            # The verified schema carries the source echo and optional new_terms /
            # episode_summary fields, so it covers both the collect and no-collect cases.
            schema = VerifiedEpisodeTranslationResponse
            rules_parts.append(_SOURCE_ECHO_RULE)
            verify_echo = True
            if collect_new_terms:
                rules_parts.append(_NEW_TERMS_RULE)
            if collect_summary:
                rules_parts.append(_EPISODE_SUMMARY_RULE)
        else:
            schema = (
                EpisodeTranslationResponse
                if (collect_new_terms or collect_summary)
                else SceneTranslationResponse
            )
            if collect_new_terms:
                rules_parts.append(_NEW_TERMS_RULE)
            if collect_summary:
                rules_parts.append(_EPISODE_SUMMARY_RULE)
    request_rules = "".join(rules_parts)
    if request_rules:
        system_instruction = system_instruction + request_rules
    return TranslationRequest(
        system_instruction=system_instruction,
        prompt=prompt,
        response_schema=schema,
        expected_count=len(source_texts),
        structured=bible.structured,
        index_map=list(indices),
        verify_echo=verify_echo,
        request_rules=request_rules,
    )


def assemble_scene_request(
    bible: Bible,
    source_texts: List[str],
    indices: List[int],
    context_hint: str = "",
    few_shot_block: str = "",
    priority_block: str = "",
    character_block: str = "",
    episode_context: str = "",
    conformance_hint: str = "",
    negative_block: str = "",
    lookahead_hint: str = "",
    forced_translations: str = "",
    speaker_hints: str = "",
    keep_speaker_breaks: bool = False,
) -> TranslationRequest:
    """Scene-chunk request (fallback / local lane) — same context authority."""
    effective_priority = "" if _should_omit_priority_glossary(bible) else priority_block
    prompt = build_translation_prompt(
        source_texts,
        bible.target_language,
        context_line=context_hint,
        few_shot_context=few_shot_block,
        priority_glossary=effective_priority,
        character_context=character_block,
        episode_context=episode_context,
        conformance_hint=conformance_hint,
        negative_examples=negative_block,
        lookahead_line=lookahead_hint,
        forced_translations=forced_translations,
        speaker_hints=speaker_hints,
        keep_speaker_breaks=keep_speaker_breaks,
    )
    return TranslationRequest(
        system_instruction=bible.system_instruction,
        prompt=prompt,
        response_schema=SceneTranslationResponse if bible.structured else None,
        expected_count=len(source_texts),
        structured=bible.structured,
        index_map=list(indices),
    )
