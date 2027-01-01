"""
Missing Line Recovery, Minority Term Reconciliation, and Project-Wide Gap Repair.
"""

import asyncio
import inspect
import logging
from typing import Any, Callable, List, Dict, Optional, Set, Tuple

from utils import storage
from utils.executors import run_in_export_executor
from utils.language_codes import to_code
from utils.rate_limiter import RateLimiter, DailyLimitExhausted, per_model_rate_limiter, active_model_var
from utils.llm_utils import strip_reasoning_blocks, parse_translations_from_text
from utils.jobs_manager import update_job, jobs
from utils.qc_funnel import reconcile_review_flags
from utils.cue_breaks import BREAK_NOTE, BREAK_TOKEN, escape_cue_breaks, restore_cue_breaks
from utils.subtitle_conformance import is_dash_dialogue
from utils.translation_lookup import get_entry_translation, set_entry_translation
from services.translation.cue_dedup import (
    is_song_cue,
    is_translatable_cue as _shared_is_translatable_cue,
    layer_duplicates,
    resolve_translate_lyrics,
)
from services.translation.export_formatter import auto_export_translated_subtitle

logger = logging.getLogger(__name__)


def _one_prompt_line(text: Optional[str], keep_break: bool) -> str:
    """A cue on one line of a prompt: a wrapped cue is joined; ``keep_break`` (a cue of two speakers) writes its
    break as a literal ``\\n`` instead."""
    return escape_cue_breaks(text or "") if keep_break else (text or "").replace("\n", " ")


async def _retranslate_minority_lines(
    project_name: str,
    parsed_srt: List[Dict],
    drift_findings: List[Dict],
    target_lang_code: str,
    target_lang_name: str,
    job_id: str,
    rate_limiter: RateLimiter,
    cache_name: Optional[str] = None,
    on_cache_invalidated: Optional[Callable[[str], Any]] = None,
) -> int:
    """Re-translate drifting lines to the canonical term renderings.

    ONE batched Gemini call for the whole episode — never one call per line.
    """
    line_to_constraints: Dict[int, List] = {}
    for drift in drift_findings:
        term = drift["term"]
        canonical = drift["canonical"]
        for ml in drift["minority_lines"]:
            line_to_constraints.setdefault(ml["index"], []).append((term, canonical))

    if not line_to_constraints:
        return 0

    from utils.model_resolver import resolve_model
    from utils.language_codes import to_code
    metadata = storage.load_effective_project_metadata(project_name)
    model_name = resolve_model("reconciliation", metadata)
    primary_code = to_code(metadata.get("target_language", "Greek"))

    items = sorted(line_to_constraints.items())
    blocks = []
    keeps_breaks = False
    for n, (idx, constraints) in enumerate(items, start=1):
        line = parsed_srt[idx]
        two_speakers = is_dash_dialogue(line.get("original") or "")
        orig = _one_prompt_line(line.get("original"), two_speakers)
        curr = _one_prompt_line(get_entry_translation(
            line,
            target_lang_code,
            primary_lang_code=primary_code,
        ), two_speakers)
        keeps_breaks = keeps_breaks or BREAK_TOKEN in orig
        required = "; ".join(f"\"{term}\" -> \"{canonical}\"" for term, canonical in constraints)
        blocks.append(f"{n}| EN: {orig}\n   CURRENT: {curr}\n   REQUIRED TERMS: {required}")
    listing = "\n".join(blocks)

    prompt = (
        f"Re-translate each {target_lang_name} subtitle line below so it uses the "
        f"REQUIRED term rendering(s) consistently, while inflecting them naturally for "
        f"grammatical case, gender, number, and articles in {target_lang_name} (do NOT "
        f"paste a nominative lemma or article verbatim where grammar requires another case). "
        f"Stay faithful to the EN source and keep each translation on a single line. "
        f"If CURRENT already uses the required term(s) with proper grammar, return CURRENT unchanged.\n\n"
        f"{BREAK_NOTE + chr(10) * 2 if keeps_breaks else ''}"
        f"{listing}\n\n"
        f"Output ONLY numbered corrected lines, one per item:\n"
        f"1| corrected line one\n2| corrected line two"
    )

    from adk_agents.llm_factory import generate

    reconcile_sys_inst = f"You are a {target_lang_name} subtitle term-consistency enforcer."
    gen_kwargs: Dict[str, Any] = {
        "model_name": model_name,
        "prompt": prompt,
        "system_instruction": reconcile_sys_inst,
        "role": "reconciliation",
    }
    if cache_name:
        gen_kwargs["cache_name"] = cache_name
        gen_kwargs["request_rules"] = (
            f"{reconcile_sys_inst} Follow the reconciliation instructions and numbered output format in this request."
        )
        if on_cache_invalidated is not None:
            gen_kwargs["on_cache_invalidated"] = on_cache_invalidated

    try:
        response_text = await generate(**gen_kwargs)
    except DailyLimitExhausted:
        raise
    except Exception as e:
        update_job(job_id, log=f"Reconciliation batch call failed (non-critical): {e}")
        return 0

    reconcile_source_lines = [parsed_srt[idx].get("original", "") for idx, _ in items]
    parsed = parse_translations_from_text(
        strip_reasoning_blocks(response_text or ""),
        source_lines=reconcile_source_lines,
        target_lang=target_lang_name,
        target_lang_code=target_lang_code,
    )
    by_item = {p["index"]: p["text"] for p in parsed}

    retranslated_count = 0
    from services.unit_finalizer import finalize_units, finalizer_options
    from utils.qc_funnel import build_validation_kwargs, new_validator_issues
    sources = {idx: parsed_srt[idx].get("original") or "" for idx, _ in items}
    replies = {
        idx: restore_cue_breaks((by_item.get(n) or "").strip(), sources[idx])
        for n, (idx, _constraints) in enumerate(items, start=1)
    }
    options = finalizer_options(metadata, storage.load_global_config() or {})
    finals, issues = finalize_units(sources, replies, target_lang_code, target_lang_name, **options)
    check = build_validation_kwargs(options["glossary"], target_lang_code)
    for idx, _constraints in items:
        new_trans = finals.get(idx) or ""
        if not new_trans:
            continue
        curr = get_entry_translation(
            parsed_srt[idx],
            target_lang_code,
            primary_lang_code=primary_code,
        )
        if new_trans == curr:
            continue
        broken = new_validator_issues(sources[idx], curr, new_trans, target_lang_code, **check)
        if broken:
            update_job(job_id, log=f"Line {idx + 1} not reconciled, the new text has a problem: {', '.join(broken)}")
            continue
        _write_back(parsed_srt, idx, new_trans, target_lang_code, primary_code, issues.get(idx))
        retranslated_count += 1
        update_job(job_id, log=f"Line {idx + 1} reconciled: '{curr}' -> '{new_trans}'")

    return retranslated_count


MISSING_LINE_BATCH_SIZE = 25


RECOVERED_NOTE = "Translation missing — API failure (Fixed via context-aware fallback)"
# What the other passes note on a line they found no translation for: outdated once it has one.
_MISSING_NOTE_PATTERNS = (r"Translation missing — [^;|]*",)


def _recovery_options(
    metadata: Optional[Dict],
    glossary: Optional[Dict],
    vocab: Optional[Set[str]],
    is_japanese: Optional[bool],
) -> Dict[str, Any]:
    """The ``finalize_units`` options of one recovery call: the project's, with what the caller already knows."""
    from services.unit_finalizer import finalizer_options
    options = finalizer_options(metadata, storage.load_global_config() or {}, vocab=vocab)
    if glossary is not None:
        options["glossary"] = glossary
    if is_japanese is not None:
        options["japanese_work"] = bool(is_japanese)
    return options


def _finalize_recovered(
    replies: Dict[int, str],
    parsed_srt: List[Dict],
    target_lang_name: str,
    target_lang_code: str,
    options: Dict[str, Any],
) -> Tuple[Dict[int, str], Dict[int, List[str]]]:
    """Model replies by cue index through the same final pass as every other lane: ``(texts, issues)``.

    A cue whose reply held no translation is in neither."""
    from services.unit_finalizer import finalize_units
    sources = {idx: parsed_srt[idx].get("original") or "" for idx in replies}
    texts = {
        idx: restore_cue_breaks(strip_reasoning_blocks((raw or "").strip()).strip(), sources[idx])
        for idx, raw in replies.items()
    }
    finals, issues = finalize_units(sources, texts, target_lang_code, target_lang_name, **options)
    finals = {idx: text for idx, text in finals.items() if text}
    return finals, {idx: found for idx, found in issues.items() if idx in finals}


def _write_back(
    parsed_srt: List[Dict],
    idx: int,
    text: str,
    target_lang_code: str,
    primary_code: str,
    issues: Optional[List[str]] = None,
) -> List[int]:
    """Store a cue's new translation and the findings about it, on the cue and on the same event drawn again
    (an ASS layer); the same words at another moment are left alone. Returns the rows written."""
    from services.unit_finalizer import flag_cue
    written = [idx, *layer_duplicates(parsed_srt, idx)]
    for row in written:
        set_entry_translation(parsed_srt[row], text, target_lang_code, primary_lang_code=primary_code)
        flag_cue(parsed_srt[row], issues)
    return written


def _build_merged_context_windows(
    parsed_srt: List[Dict],
    target_indices: List[int],
    radius: int = 2,
) -> List[tuple]:
    """Build sorted, non-overlapping inclusive index windows covering each target +/- radius."""
    total = len(parsed_srt)
    if total == 0 or not target_indices:
        return []
    windows: List[tuple] = []
    for idx in sorted(set(target_indices)):
        if not (0 <= idx < total):
            continue
        start = max(0, idx - radius)
        end = min(total - 1, idx + radius)
        if windows and start <= windows[-1][1] + 1:
            windows[-1] = (windows[-1][0], max(windows[-1][1], end))
        else:
            windows.append((start, end))
    return windows


def _is_translatable_cue(entry: Dict, translate_lyrics: bool = True) -> bool:
    """Delegate cue translatability checks to the shared cue_dedup filter."""
    return _shared_is_translatable_cue(entry, translate_lyrics=translate_lyrics)


def _build_translated_map(
    parsed_srt: List[Dict],
    lang_code: str,
    primary_code: str,
    translate_lyrics: bool = True,
) -> Dict[int, str]:
    """Build a map of cue index -> existing translation for a single episode and language."""
    translated_map: Dict[int, str] = {}
    for i, entry in enumerate(parsed_srt):
        ass_meta = entry.get("_ass")
        if (isinstance(ass_meta, dict) and ass_meta.get("translatable") is False) or (
            not translate_lyrics and is_song_cue(entry)
        ):
            translated_map[i] = entry.get("original", "")
        elif not (entry.get("original") or "").strip():
            translated_map[i] = ""
        else:
            resolved = get_entry_translation(entry, lang_code, primary_lang_code=primary_code)
            if resolved:
                translated_map[i] = resolved
    return translated_map


async def _translate_missing_lines_with_context(
    project_name: str,
    episode_name: str,
    line_indices: List[int],
    parsed_srt: List[Dict],
    translated_map: Dict[int, str],
    target_lang_name: str,
    target_lang_code: str,
    model_name: str,
    rate_limiter: RateLimiter,
    is_japanese: Optional[bool] = None,
    batch_size: int = MISSING_LINE_BATCH_SIZE,
    primary_lang_code: Optional[str] = None,
    glossary: Optional[Dict] = None,
    vocab: Optional[Set[str]] = None,
    translate_lyrics: Optional[bool] = None,
    cache_name: Optional[str] = None,
    on_cache_invalidated: Optional[Callable[[str], Any]] = None,
    issues_out: Optional[Dict[int, List[str]]] = None,
) -> Dict[int, str]:
    """Translate missing subtitle lines in batches using merged context windows and structured JSON.

    Modeled on ``_retranslate_minority_lines``: groups up to ``batch_size`` cues per
    ``generate(..., role="repair")`` call with merged +/-2 neighbor context windows
    (no duplicated neighbors), structured JSON output via ``SceneTranslationResponse``
    when enabled, and ``parse_translations_from_text`` fallback when disabled. Each batch goes
    through ``finalize_units``; what it still objects to is added to ``issues_out`` by cue index.
    """
    loaded_proj_meta: Optional[Dict] = None
    if translate_lyrics is None:
        loaded_proj_meta = storage.load_effective_project_metadata(project_name)
        translate_lyrics = resolve_translate_lyrics(loaded_proj_meta)

    valid_indices = [
        i for i in sorted(set(line_indices))
        if 0 <= i < len(parsed_srt) and _is_translatable_cue(parsed_srt[i], translate_lyrics=translate_lyrics)
    ]
    if not valid_indices:
        return {}

    if glossary is None:   # the caller has none at hand: the project's own, with what it inherits
        if loaded_proj_meta is None:
            loaded_proj_meta = storage.load_effective_project_metadata(project_name)
        glossary = loaded_proj_meta.get("glossary")

    if is_japanese is None and loaded_proj_meta is None:
        loaded_proj_meta = storage.load_effective_project_metadata(project_name)
    options = _recovery_options(loaded_proj_meta, glossary, vocab, is_japanese)

    from adk_agents.llm_factory import generate
    from utils.structured_output import (
        SceneTranslationResponse,
        parse_structured,
        use_structured_output,
    )

    structured = use_structured_output(model_name)
    effective_batch_size = max(1, int(batch_size or MISSING_LINE_BATCH_SIZE))

    if primary_lang_code is None:
        if loaded_proj_meta is None:
            loaded_proj_meta = storage.load_effective_project_metadata(project_name)
        primary_lang_code = to_code(loaded_proj_meta.get("target_language", "Greek"))

    recovered: Dict[int, str] = {}
    active_cache_name = cache_name

    async def _handle_batch_cache_invalidated(stale_name: str) -> None:
        nonlocal active_cache_name
        if not stale_name or active_cache_name == stale_name:
            active_cache_name = None
        if on_cache_invalidated is not None:
            cb_res = on_cache_invalidated(stale_name)
            if inspect.isawaitable(cb_res):
                await cb_res

    def get_trans(idx: int) -> str:
        if idx in recovered:
            return recovered[idx]
        if idx in translated_map:
            return translated_map[idx]
        return get_entry_translation(
            parsed_srt[idx],
            target_lang_code,
            primary_lang_code=primary_lang_code,
        )

    glossary_entries = []
    glossary_index = None
    if glossary and glossary.get("terms"):
        from utils.qc_funnel import _build_glossary_index
        glossary_entries, glossary_index = _build_glossary_index(
            glossary,
            target_lang_name,
            vocab=vocab,
        )

    from utils.translation_memory import build_batch_glossary_prompt_block

    for start in range(0, len(valid_indices), effective_batch_size):
        chunk_indices = valid_indices[start:start + effective_batch_size]
        target_index_map = {idx: pos for pos, idx in enumerate(chunk_indices, start=1)}
        windows = _build_merged_context_windows(parsed_srt, chunk_indices, radius=2)

        matched_terms: List[Tuple[str, str]] = []
        if glossary_index is not None and glossary_entries:
            matched_term_indices: Set[int] = set()
            for idx in chunk_indices:
                orig_text = (parsed_srt[idx].get("original", "") or "").strip()
                if orig_text:
                    matched_term_indices.update(glossary_index.match_source(orig_text))
            matched_terms = [glossary_entries[ti] for ti in sorted(matched_term_indices)]

        glossary_block = build_batch_glossary_prompt_block(
            matched_terms,
            target_lang_name,
            cached=bool(active_cache_name),
        )
        glossary_section = f"{glossary_block}\n\n" if glossary_block else ""

        window_blocks: List[str] = []
        keeps_breaks = False
        for win_start, win_end in windows:
            lines_in_window: List[str] = []
            for idx in range(win_start, win_end + 1):
                target_num = target_index_map.get(idx)
                source_text = parsed_srt[idx].get("original") or ""
                orig = _one_prompt_line(source_text, target_num is not None and is_dash_dialogue(source_text))
                if target_num is not None:
                    keeps_breaks = keeps_breaks or BREAK_TOKEN in orig
                    lines_in_window.append(f"[TARGET {target_num}] EN: {orig} | {target_lang_name}: [MISSING]")
                else:
                    existing = (get_trans(idx) or "").replace("\n", " ")
                    lines_in_window.append(f"[CONTEXT] EN: {orig} | {target_lang_name}: {existing}")
            window_blocks.append("\n".join(lines_in_window))

        context_section = "\n---\n".join(window_blocks)
        target_count = len(chunk_indices)
        target_range = f"1..{target_count}" if target_count > 1 else "1"

        if structured:
            format_instruction = (
                f'Return ONLY a JSON object with the shape {{"lines": [{{"i": <target_number>, "t": "<translation>"}}]}} '
                f"containing one entry for each [TARGET N] [MISSING] line ({target_range}), "
                f"using the sequential 1-based target numbers shown in [TARGET N]. Do not include [CONTEXT] lines."
            )
        else:
            if target_count > 1:
                example_lines = "1| translated line one\n2| translated line two"
            else:
                example_lines = "1| translated line one"
            format_instruction = (
                f"Output ONLY numbered translations for each [TARGET N] [MISSING] line ({target_range}) "
                f"using its sequential 1-based target number, one per line:\n"
                f"{example_lines}"
            )

        prompt = (
            f"Translate each [TARGET N] [MISSING] subtitle line below from English to {target_lang_name} "
            f"using the surrounding [CONTEXT] lines for continuity, tone, and terminology. "
            f"Do not re-translate [CONTEXT] lines.\n\n"
            f"{BREAK_NOTE + chr(10) * 2 if keeps_breaks else ''}"
            f"{glossary_section}"
            f"{context_section}\n\n"
            f"{format_instruction}"
        )

        base_sys_inst = (
            f"You are a {target_lang_name} subtitle translator repairing missing lines "
            f"using surrounding dialogue context."
        )
        repair_sys_inst = base_sys_inst
        if active_cache_name and matched_terms:
            full_glossary_block = build_batch_glossary_prompt_block(
                matched_terms,
                target_lang_name,
                cached=False,
            )
            if full_glossary_block:
                repair_sys_inst = f"{base_sys_inst}\n\n{full_glossary_block}"

        gen_kwargs: Dict[str, Any] = {
            "model_name": model_name,
            "prompt": prompt,
            "system_instruction": repair_sys_inst,
            "response_schema": SceneTranslationResponse if structured else None,
            "role": "repair",
        }
        if active_cache_name:
            gen_kwargs["cache_name"] = active_cache_name
            gen_kwargs["request_rules"] = (
                f"{base_sys_inst} Follow the missing-line recovery instructions and output format in this request."
            )
            gen_kwargs["on_cache_invalidated"] = _handle_batch_cache_invalidated

        try:
            response_text = await generate(**gen_kwargs)
        except DailyLimitExhausted:
            raise
        except Exception as e:
            logger.warning(
                f"Failed to translate missing lines batch ({len(chunk_indices)} lines) "
                f"for {project_name}/{episode_name}: {e}"
            )
            continue

        if not response_text:
            continue

        chunk_source_map = {
            pos: parsed_srt[idx].get("original", "")
            for pos, idx in enumerate(chunk_indices, start=1)
        }
        if structured:
            parsed = parse_structured(
                response_text,
                expected_count=0,
                source_lines=chunk_source_map,
                target_lang=target_lang_name,
                target_lang_code=target_lang_code,
            )
        else:
            parsed = parse_translations_from_text(
                strip_reasoning_blocks(response_text),
                source_lines=chunk_source_map,
                target_lang=target_lang_name,
                target_lang_code=target_lang_code,
            )

        by_batch_num: Dict[int, str] = {}
        for item in parsed:
            batch_num = item.get("index")
            if (
                isinstance(batch_num, int)
                and not isinstance(batch_num, bool)
                and 1 <= batch_num <= target_count
                and batch_num not in by_batch_num
            ):
                by_batch_num[batch_num] = item.get("text") or ""

        finals, issues = _finalize_recovered(
            {idx: by_batch_num.get(batch_num) or "" for batch_num, idx in enumerate(chunk_indices, start=1)},
            parsed_srt,
            target_lang_name,
            target_lang_code,
            options,
        )
        recovered.update(finals)
        if issues_out is not None:
            issues_out.update(issues)

    return recovered


async def _translate_missing_line_with_context(
    project_name: str,
    episode_name: str,
    line_idx: int,
    parsed_srt: List[Dict],
    translated_map: Dict[int, str],
    target_lang_name: str,
    target_lang_code: str,
    model_name: str,
    rate_limiter: RateLimiter,
    is_japanese: Optional[bool] = None,
    primary_lang_code: Optional[str] = None,
    glossary: Optional[Dict] = None,
    vocab: Optional[Set[str]] = None,
    issues_out: Optional[Dict[int, List[str]]] = None,
) -> Optional[str]:
    """Translate one missing line from its two neighbours on each side, through the same final pass as the batched
    recovery. What that still objects to is added to ``issues_out`` under ``line_idx``."""
    context_lines = []

    proj_meta: Optional[Dict] = None
    if primary_lang_code is None or glossary is None or is_japanese is None:
        proj_meta = storage.load_effective_project_metadata(project_name)
    if primary_lang_code is None:
        primary_lang_code = to_code((proj_meta or {}).get("target_language", "Greek"))

    def get_trans(idx):
        if idx in translated_map:
            return translated_map[idx]
        return get_entry_translation(
            parsed_srt[idx],
            target_lang_code,
            primary_lang_code=primary_lang_code,
        )

    for offset in [-2, -1]:
        idx = line_idx + offset
        if 0 <= idx < len(parsed_srt):
            context_lines.append(
                f"Earlier Line {offset + 3}:\n"
                f"Source (English): {parsed_srt[idx].get('original', '')}\n"
                f"Translation ({target_lang_name}): {get_trans(idx)}"
            )

    context_lines.append(
        f"Line to Translate:\n"
        f"Source (English): {parsed_srt[line_idx].get('original', '')}\n"
        f"Translation ({target_lang_name}): [TO BE TRANSLATED]"
    )

    for offset in [1, 2]:
        idx = line_idx + offset
        if 0 <= idx < len(parsed_srt):
            context_lines.append(
                f"Later Line {offset}:\n"
                f"Source (English): {parsed_srt[idx].get('original', '')}\n"
                f"Translation ({target_lang_name}): {get_trans(idx)}"
            )

    prompt = (
        f"You are translating a subtitle from English to {target_lang_name}.\n"
        f"We have a missing translation for a specific line. Here is the context of surrounding lines (2 earlier and 2 later lines if available):\n\n"
        + "\n\n".join(context_lines) +
        f"\n\nProduce ONLY the translated text in {target_lang_name} for the 'Line to Translate'. Do not include any tags, notes, markdown formatting, or extra text. Just provide the raw translation."
    )

    try:
        from adk_agents.llm_factory import generate
        res = await generate(
            model_name=model_name,
            prompt=prompt,
            role="repair",
        )
        if res:
            finals, issues = _finalize_recovered(
                {line_idx: res},
                parsed_srt,
                target_lang_name,
                target_lang_code,
                _recovery_options(proj_meta, glossary, vocab, is_japanese),
            )
            if issues_out is not None:
                issues_out.update(issues)
            return finals.get(line_idx, "")
    except DailyLimitExhausted:
        raise
    except Exception as e:
        logger.warning(f"Failed to translate missing line {line_idx} with context: {e}")
    return None


def _scan_project_missing_lines(
    project_name: str,
    target_names: List[str],
    primary_lang: str,
    primary_code: str,
    lang_codes: List[str],
    translate_lyrics: bool = True,
) -> List[Dict]:
    """Scan all episodes in a project and return missing-line task descriptors."""
    episodes = storage.list_episodes(project_name)
    missing_tasks: List[Dict] = []
    for ep_name in episodes:
        ep_data = storage.load_episode(project_name, ep_name)
        if not ep_data or "data" not in ep_data:
            continue
        parsed_srt = ep_data["data"]
        for i, line in enumerate(parsed_srt):
            if not _is_translatable_cue(line, translate_lyrics=translate_lyrics):
                continue
            for code in lang_codes:
                translated = get_entry_translation(
                    line,
                    code,
                    primary_lang_code=primary_code,
                ).strip()
                if not translated:
                    lang_name = primary_lang
                    for name in target_names:
                        if to_code(name) == code:
                            lang_name = name
                            break
                    missing_tasks.append({
                        "episode_name": ep_name,
                        "line_idx": i,
                        "lang_code": code,
                        "lang_name": lang_name,
                    })
    return missing_tasks


async def translate_project_missing_lines(job_id: str, project_name: str) -> None:
    """Background task to scan all episodes in the project, find missing lines, and translate them with context."""
    from utils.language_codes import to_code
    from utils.model_resolver import resolve_model
    from utils.work_origin import is_japanese_work

    try:
        update_job(job_id, status="running", progress=5.0, message="Scanning for missing lines...")
        proj_meta = await asyncio.to_thread(storage.load_effective_project_metadata, project_name)
        if not proj_meta:
            update_job(job_id, status="failed", message="Project not found")
            return

        is_japanese = is_japanese_work(proj_meta)
        translate_lyrics = resolve_translate_lyrics(proj_meta)
        target_names = storage.project_target_languages(proj_meta)
        primary_lang = proj_meta.get("target_language", "Greek")
        primary_code = to_code(primary_lang)
        lang_codes = [to_code(name) for name in target_names]
        if not lang_codes:
            lang_codes = [primary_code]
        glossary = proj_meta.get("glossary") or {}

        model_name = resolve_model("translation", proj_meta)
        active_model_var.set(model_name)

        missing_tasks = await asyncio.to_thread(
            _scan_project_missing_lines,
            project_name,
            target_names,
            primary_lang,
            primary_code,
            lang_codes,
            translate_lyrics,
        )

        total_missing = len(missing_tasks)
        if total_missing == 0:
            update_job(job_id, status="completed", progress=100.0, message="No missing lines found.")
            return

        vocab = None
        if isinstance(glossary, dict) and glossary.get("terms"):
            try:
                from utils.glossary_judgment import project_vocabulary
                vocab = await asyncio.to_thread(project_vocabulary, project_name)
            except Exception:
                vocab = None

        update_job(job_id, progress=10.0, message=f"Found {total_missing} missing lines. Starting context-aware translation...")

        tasks_by_episode: Dict[str, List[Dict]] = {}
        for task in missing_tasks:
            tasks_by_episode.setdefault(task["episode_name"], []).append(task)

        fixed_count = 0
        processed = 0
        for ep_name, ep_tasks in tasks_by_episode.items():
            if jobs[job_id].cancelled:
                update_job(job_id, status="cancelled", message="Cancelled by user")
                return

            ep_data = await asyncio.to_thread(storage.load_episode, project_name, ep_name)
            if not ep_data or "data" not in ep_data:
                processed += len(ep_tasks)
                continue
            parsed_srt = ep_data["data"]

            tasks_by_lang: Dict[str, List[Dict]] = {}
            for task in ep_tasks:
                tasks_by_lang.setdefault(task["lang_code"], []).append(task)

            ep_dirty = False
            for lang_code, lang_tasks in tasks_by_lang.items():
                lang_name = lang_tasks[0]["lang_name"]
                translated_map = _build_translated_map(
                    parsed_srt,
                    lang_code,
                    primary_code,
                    translate_lyrics=translate_lyrics,
                )
                missing = {t["line_idx"] for t in lang_tasks}
                filled: Set[int] = set()

                for batch_start in range(0, len(lang_tasks), MISSING_LINE_BATCH_SIZE):
                    if jobs[job_id].cancelled:
                        update_job(job_id, status="cancelled", message="Cancelled by user")
                        return

                    batch = lang_tasks[batch_start:batch_start + MISSING_LINE_BATCH_SIZE]
                    batch_indices = [
                        t["line_idx"] for t in batch
                        if 0 <= t["line_idx"] < len(parsed_srt) and t["line_idx"] not in filled
                    ]

                    if batch_indices:
                        line_issues: Dict[int, List[str]] = {}
                        recovered = await _translate_missing_lines_with_context(
                            project_name=project_name,
                            episode_name=ep_name,
                            line_indices=batch_indices,
                            parsed_srt=parsed_srt,
                            translated_map=translated_map,
                            target_lang_name=lang_name,
                            target_lang_code=lang_code,
                            model_name=model_name,
                            rate_limiter=per_model_rate_limiter.get_limiter(model_name),
                            is_japanese=is_japanese,
                            primary_lang_code=primary_code,
                            translate_lyrics=translate_lyrics,
                            glossary=glossary,
                            vocab=vocab,
                            issues_out=line_issues,
                        )

                        for line_idx, fallback_trans in recovered.items():
                            if not fallback_trans or line_idx in filled:   # filled: with the layer it repeats
                                continue
                            rows = _write_back(
                                parsed_srt, line_idx, fallback_trans, lang_code, primary_code,
                                line_issues.get(line_idx),
                            )
                            for row in rows:
                                reconcile_review_flags(
                                    parsed_srt[row],
                                    residual_issues=[RECOVERED_NOTE],
                                    resolved_patterns=_MISSING_NOTE_PATTERNS,
                                )
                                translated_map[row] = fallback_trans
                            ep_dirty = True
                            fixed_count += len((missing & set(rows)) - filled)
                            filled.update(rows)
                            update_job(job_id, log=f"{ep_name}: Translated line {line_idx + 1} with context -> '{fallback_trans}'")

                    processed += len(batch)
                    progress = 10.0 + (90.0 * processed / total_missing)
                    update_job(job_id, progress=progress, message=f"Translated {processed}/{total_missing} lines...")

            if ep_dirty:
                metadata = await asyncio.to_thread(storage.load_episode_metadata, project_name, ep_name) or {}
                metadata["translated"] = True
                await asyncio.to_thread(storage.save_episode, project_name, ep_name, parsed_srt, metadata)
                await run_in_export_executor(auto_export_translated_subtitle, project_name, ep_name, parsed_srt, metadata)

        update_job(job_id, status="completed", progress=100.0, message=f"Successfully fixed {fixed_count} missing line(s) out of {total_missing}.")

    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        logger.error(f"Failed to translate missing lines: {e}\n{tb}")
        update_job(job_id, status="failed", message=f"Translation failed: {str(e)}", log=f"{str(e)}\n{tb}")
