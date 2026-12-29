"""
Atomic Episode Translation Runner.
Handles single-episode translation orchestration, scene AST chunking,
translation memory lookups, structured output parsing, and QC funnels.
"""

import asyncio
import copy
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import List, Dict, Optional, Any, Iterable
from uuid import uuid4

from utils import storage
from utils.language_codes import to_code
from utils.translation_rules import resolve_style_preferences
from utils.work_origin import is_japanese_work
from utils.srt_parser import (
    build_scene_ast,
    build_macro_chunks,
    get_scene_context_hint,
    get_scene_lookahead_hint,
    get_boundary_context_hint,
    get_boundary_lookahead_hint,
)
from utils.llm_utils import strip_reasoning_blocks
from utils.structured_output import parse_structured
from utils.text_normalize import sanitize_translation_text
from utils.rate_limiter import RateLimiter, DailyLimitExhausted, active_model_var, per_model_rate_limiter
from utils.api_call_wrapper import rate_limited_call
from utils.translation_memory import (
    TranslationMemory,
    build_glossary_matcher,
    filter_glossary_for_chunk,
    build_priority_glossary_block,
    sample_lines_for_few_shot,
)
from utils.character_profiles import CharacterProfileManager
from utils.jobs_manager import update_job, jobs
from utils.storage_modules.atomic_io import write_json_atomic

from adk_agents.translator_agent import (
    SYSTEM_GLOSSARY_LIMIT,
    build_translation_prompt,
    build_translator_instruction,
)
from adk_config import get_ephemeral_session_service
from google.adk.runners import types as adk_types, Runner as _Runner

from services.translation.cue_dedup import (
    fan_out_row_translation,
    is_passthrough_cue,
    plan_episode_cues,
    resolve_translate_lyrics,
)
from services.translation.line_recovery import (
    _retranslate_minority_lines,
    _translate_missing_line_with_context,
    _translate_missing_lines_with_context,
)
from services.translation.shift_check import (
    SHIFT_ISSUE,
    STRICT_ALIGNMENT_NOTE,
    retry_is_better,
    shifted_rows,
)
_DEFAULT_SINGLE_LINE_RECOVERY = _translate_missing_line_with_context

logger = logging.getLogger(__name__)


def infer_speaker(text: str, chars: List[str] = None) -> str:
    """Infer the speaker name from subtitle prefix or character list."""
    m = re.match(r"^([A-Z][a-zA-Z\s]{1,15}):", text)
    if m:
        return m.group(1).strip()
    m2 = re.match(r"^\[([A-Z][a-zA-Z\s]{1,15})\]", text)
    if m2:
        return m2.group(1).strip()
    if chars:
        for char in chars:
            if re.search(r"\b" + re.escape(char) + r"\b", text, re.IGNORECASE):
                return char
    return ""


def _source_hash(entry: Dict) -> str:
    """Fingerprint of a cue's source text, same hash as the entries' ``src_hash``.

    Computed from the current text rather than read from ``src_hash`` so an entry
    whose source was edited after import still gets a hash that matches its text.
    """
    text = (entry.get("original") or "").strip()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _build_checkpoint(translated_map: Dict[int, str], parsed_srt: List[Dict]) -> Dict[str, Dict[str, str]]:
    """``{"<idx>": {"h": <source hash>, "t": <text>}}`` for every in-range line."""
    return {
        str(k): {"h": _source_hash(parsed_srt[k]), "t": v}
        for k, v in translated_map.items()
        if 0 <= k < len(parsed_srt)
    }


def _snapshot_parsed_srt(parsed_srt: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Create a lightweight isolated snapshot of cue dicts for off-loop incremental saves."""
    snapshot: List[Dict[str, Any]] = []
    for cue in parsed_srt:
        cue_copy = dict(cue)
        translations = cue_copy.get("translations")
        if isinstance(translations, dict):
            cue_copy["translations"] = dict(translations)
        snapshot.append(cue_copy)
    return snapshot


def _filter_checkpoint(checkpoint_data: Any, parsed_srt: List[Dict]):
    """Entries of a checkpoint still valid for ``parsed_srt``: (map, discarded count).

    A checkpoint is keyed by list index; a re-import or the lazy ASS compaction
    changes what an index means, so an entry only counts when its source hash
    matches the cue now at that index. Old plain-string entries carry no hash and
    are dropped: a lost resume costs a retranslation, a wrong line goes out silently.
    """
    kept: Dict[int, str] = {}
    discarded = 0
    if not isinstance(checkpoint_data, dict):
        return kept, len(checkpoint_data or [])
    for k, v in checkpoint_data.items():
        try:
            idx = int(k)
        except (TypeError, ValueError):
            discarded += 1
            continue
        if (
            isinstance(v, dict)
            and isinstance(v.get("t"), str)
            and 0 <= idx < len(parsed_srt)
            and v.get("h") == _source_hash(parsed_srt[idx])
        ):
            kept[idx] = v["t"]
        else:
            discarded += 1
    return kept, discarded


def _resolve_translator_instruction(
    agent: Any,
    target_language: str,
    glossary: Optional[Dict],
    context_guide: str = "",
    model_name: str = "",
    japanese_work: bool = True,
    style: Optional[Dict[str, str]] = None,
) -> str:
    """Resolve the translator system instruction from an Agent, SequentialAgent, or fallback builder."""
    resolved: Optional[str] = None
    if agent is not None:
        direct = getattr(agent, "instruction", None)
        if isinstance(direct, str) and direct.strip():
            resolved = direct
        else:
            sub_agents = getattr(agent, "sub_agents", None) or []
            for sub in sub_agents:
                if getattr(sub, "name", "") == "TranslatorAgent":
                    sub_inst = getattr(sub, "instruction", None)
                    if isinstance(sub_inst, str) and sub_inst.strip():
                        resolved = sub_inst
                        break
            if resolved is None:
                for sub in reversed(sub_agents):
                    sub_inst = getattr(sub, "instruction", None)
                    if isinstance(sub_inst, str) and sub_inst.strip():
                        resolved = sub_inst
                        break

    if resolved is not None:
        if not japanese_work:
            from utils.translation_rules import _japanese_names_greek_rule

            jp_rule = _japanese_names_greek_rule(target_language)
            if jp_rule and jp_rule in resolved:
                resolved = (
                    resolved.replace(f"\n{jp_rule}", "")
                    .replace(f"{jp_rule}\n", "")
                    .replace(jp_rule, "")
                )
        return resolved

    from utils.structured_output import use_structured_output

    structured = use_structured_output(model_name) if model_name else False
    return build_translator_instruction(
        target_language=target_language,
        glossary=glossary,
        context_guide=context_guide,
        structured=structured,
        glossary_limit=SYSTEM_GLOSSARY_LIMIT,
        japanese_work=japanese_work,
        **(style or {}),
    )


async def _translate_episode_atomic(
    job_id: str,
    project_name: str,
    episode_name: str,
    target_lang: str,
    shared_agent: Any = None,
    rate_limiter: Optional[RateLimiter] = None,
    semaphore: Optional[asyncio.Semaphore] = None,
    global_config: Optional[Dict] = None,
    total_episodes: int = 1,
    episode_idx: int = 0,
    start_progress: float = 0.0,
    model_name: Optional[str] = None,
    lang_suffix: str = "",
    disable_tm: bool = False,
) -> bool:
    """Translates an entire episode. Resumable via checkpointing."""
    if global_config is None:
        global_config = await asyncio.to_thread(storage.load_global_config) or {}
    # The first error the model API returned. When the episode ends up failing,
    # this — "API key not valid", "quota exceeded" — is the reason worth showing,
    # not the "N lines untranslated" consequence of it.
    model_errors: List[str] = []
    if semaphore is None:
        semaphore = asyncio.Semaphore(1)
    if rate_limiter is None:
        from utils.rate_limiter import get_rate_limiter
        rate_limiter = get_rate_limiter(model_name or "default")

    from utils.model_resolver import resolve_model

    def _load_project_meta() -> Optional[Dict]:
        return storage.load_resolved_project_metadata(project_name) or storage.load_project_metadata(project_name)

    project_meta = await asyncio.to_thread(_load_project_meta)
    if model_name:
        active_model_var.set(model_name)
    elif active_model_var.get() in (None, "default"):
        active_model_var.set(resolve_model("translation", project_meta))

    try:
        from utils.telemetry import usage_ctx
        if not usage_ctx.get():
            usage_ctx.set({"project": project_name, "episode": episode_name, "lane": "live"})
    except Exception:
        pass

    _telemetry_started_mono = time.monotonic()
    _telemetry_started_iso = datetime.now(timezone.utc).isoformat()

    episode_data = await asyncio.to_thread(storage.load_episode, project_name, episode_name)
    if not episode_data:
        update_job(job_id, log=f"Episode {episode_name} not found, skipping.")
        return False

    target_lang_code = to_code(target_lang)
    primary_lang = project_meta.get("target_language", "Greek") if project_meta else "Greek"
    primary_code = to_code(primary_lang)

    parsed_srt = episode_data["data"]
    translated_map = {}
    translate_lyrics = resolve_translate_lyrics(project_meta)

    for i, entry in enumerate(parsed_srt):
        if is_passthrough_cue(entry, translate_lyrics=translate_lyrics):
            orig_text = entry.get("original", "")
            translated_map[i] = orig_text
            entry.setdefault("translations", {})[target_lang_code] = orig_text
            if target_lang_code == primary_code:
                entry["translated"] = orig_text
        elif not entry.get("original", "").strip():
            translated_map[i] = ""
        else:
            trans_dict = entry.get("translations", {})
            if target_lang_code in trans_dict and trans_dict[target_lang_code]:
                translated_map[i] = trans_dict[target_lang_code]
            elif target_lang_code == primary_code and entry.get("translated"):
                translated_map[i] = entry.get("translated")

    _cp_name = f"checkpoint.{lang_suffix}.json" if lang_suffix else "checkpoint.json"
    checkpoint_path = storage.episode_dir(project_name, episode_name) / _cp_name
    _last_incremental_save = {"t": 0.0}
    _incr_throttle = float(global_config.get("incremental_save_throttle_seconds", 8.0) or 0)
    # One lock per episode run: the scene tasks share translated_map / parsed_srt and
    # must not interleave their checkpoint + incremental-save writes.
    _save_lock = asyncio.Lock()
    _NO_CHECKPOINT = object()

    def _read_checkpoint() -> Any:
        if not checkpoint_path.exists():
            return _NO_CHECKPOINT
        return json.loads(checkpoint_path.read_text(encoding="utf-8"))

    try:
        checkpoint_data = await asyncio.to_thread(_read_checkpoint)
        if checkpoint_data is not _NO_CHECKPOINT:
            checkpoint_map, _cp_discarded = _filter_checkpoint(checkpoint_data, parsed_srt)
            translated_map.update(checkpoint_map)
            logger.info(
                f"{episode_name}: checkpoint {checkpoint_path.name}: kept {len(checkpoint_map)} "
                f"entries, discarded {_cp_discarded} (source changed or old format)."
            )
            update_job(job_id, log=f"{episode_name}: Resumed {len(checkpoint_map)} lines from checkpoint file ({_cp_discarded} stale entries discarded).")
    except Exception as e:
        update_job(job_id, log=f"{episode_name}: Failed to load checkpoint (will start fresh): {e}")

    _eph_svc = get_ephemeral_session_service()

    profile_mgr = CharacterProfileManager(project_name)
    profiles_enabled = global_config.get("character_profiles_enabled", True)

    from services.tm_policy import prefill_exact_matches, writeback_filtered_translations

    prefill_res = await asyncio.to_thread(
        prefill_exact_matches,
        parsed_srt,
        project_name=project_name,
        target_code=target_lang_code,
        is_primary=(target_lang_code == primary_code),
        config=global_config,
        disable_tm=disable_tm,
        tm_cls=TranslationMemory,
        skip_indices=set(translated_map.keys()),
        episode_name=episode_name,
    )
    tm_enabled = prefill_res.enabled
    tm = prefill_res.tm
    tm_exact_count = prefill_res.count
    for idx in prefill_res.prefilled_indices:
        translated_map[idx] = parsed_srt[idx]["translations"][target_lang_code]
    if prefill_res.error:
        update_job(job_id, log=f"{episode_name}: TM exact match check failed: {prefill_res.error}")
    elif tm_exact_count > 0:
        update_job(job_id, log=f"{episode_name}: Pre-filled {tm_exact_count} exact matches from Translation Memory.")

    # Pre-fill song lyrics from song_lyrics_memory if translate_lyrics is enabled
    if translate_lyrics:
        try:
            from utils.ass_parser import apply_song_lyrics_memory
            is_primary_target = (target_lang_code == primary_code)
            lyrics_filled = apply_song_lyrics_memory(
                parsed_srt, project_meta, target_lang_code, is_primary=is_primary_target
            )
            if lyrics_filled > 0:
                for idx, entry in enumerate(parsed_srt):
                    if entry.get("from_lyrics_memory"):
                        trans_text = (entry.get("translations") or {}).get(target_lang_code) or ""
                        if idx not in translated_map and trans_text:
                            translated_map[idx] = trans_text
                update_job(job_id, log=f"{episode_name}: Pre-filled {lyrics_filled} song lyric lines from lyrics memory.")
        except Exception as e:
            logger.warning(f"Failed to apply song lyrics memory: {e}")

    from adk_agents.llm_factory import get_recommended_chunk_size
    from utils.model_resolver import resolve_model as _resolve_model_for_chunks
    effective_model = model_name or active_model_var.get()
    if not effective_model or effective_model == "default":
        effective_model = _resolve_model_for_chunks("translation", project_meta)
    configured_max = global_config.get("max_lines_per_scene", 450)
    model_max = get_recommended_chunk_size(effective_model)
    max_lines = max(10, min(configured_max, model_max))
    if model_max < configured_max:
        update_job(job_id, log=f"{episode_name}: capping scene size at {max_lines} lines for model '{effective_model}' (configured {configured_max}).")

    dedup_plan = plan_episode_cues(
        parsed_srt,
        skip_indices=translated_map.keys(),
        translate_lyrics=translate_lyrics,
    )
    for idx in dedup_plan.passthrough_indices:
        orig_text = parsed_srt[idx].get("original", "")
        translated_map[idx] = orig_text
        parsed_srt[idx].setdefault("translations", {})[target_lang_code] = orig_text
        if target_lang_code == primary_code:
            parsed_srt[idx]["translated"] = orig_text
    for idx in dedup_plan.blank_indices:
        translated_map[idx] = ""

    _untranslated = dedup_plan.representatives
    untranslated_cues = [parsed_srt[i] for i in _untranslated]

    use_macro = global_config.get("macro_chunking", True)
    if not untranslated_cues:
        scenes = []
    elif use_macro and max_lines >= 100:
        scenes = build_macro_chunks(untranslated_cues, max_lines_per_chunk=max_lines, gap_threshold_ms=3000)
    else:
        scenes = build_scene_ast(untranslated_cues, gap_threshold_ms=3000, max_lines_per_scene=max_lines)

    for scene in scenes:
        s_start = scene.get("start_index", 0)
        s_len = len(scene.get("lines", []))
        scene["global_indices"] = [
            _untranslated[s_start + j]
            for j in range(s_len)
            if 0 <= s_start + j < len(_untranslated)
        ]

    total_scenes = len(scenes)
    if total_scenes == 0:
        update_job(job_id, log=f"{episode_name}: All cues pre-filled; skipping LLM scene translation.")
    else:
        update_job(job_id, log=f"Translating {episode_name} ({total_scenes} scenes/macro-chunks)")

    glossary = project_meta.get("glossary", {"terms": []})
    context_guide = project_meta.get("context_guide", "")

    episode_context = ""
    if global_config.get("episode_summaries_enabled", True):
        try:
            from utils.episode_summaries import EpisodeSummaryManager
            ep_summary_mgr = EpisodeSummaryManager(project_name)
            prev_summaries = await asyncio.to_thread(
                ep_summary_mgr.get_previous_summaries, episode_name, count=2
            )
            if prev_summaries:
                episode_context = ep_summary_mgr.format_summaries_for_prompt(prev_summaries)
        except Exception as e:
            logger.warning(f"Could not load episode summaries for {episode_name}: {e}")

    from utils.model_resolver import get_daily_limit_policy, resolve_model
    daily_limit_policy = get_daily_limit_policy(project_meta)
    japanese_work = is_japanese_work(project_meta)
    style = resolve_style_preferences(project_meta)

    cached_system_instruction = _resolve_translator_instruction(
        shared_agent,
        target_language=target_lang,
        glossary=glossary,
        context_guide=context_guide,
        model_name=effective_model,
        japanese_work=japanese_work,
        style=style,
    )

    use_context_cache = global_config.get("context_cache_enabled", True)
    context_cache_name = None
    cache_model = effective_model
    conformance_hint = ""

    failover_state = {
        "model_name": effective_model,
        "rate_limiter": rate_limiter or per_model_rate_limiter.get_limiter(effective_model),
        "shared_agent": shared_agent,
        "cache_model": effective_model,
        "context_cache_name": None,
        "cached_system_instruction": cached_system_instruction,
        "full_cache_instruction": None,
        "lock": asyncio.Lock(),
        "failover_count": 0,
        "stale_cache_recreated": False,
        "epoch": 0,
        "cache_refresh_future": None,
        "cache_refresh_epoch": None,
    }

    async def _create_or_reuse_cache(
        target_model: str,
        *,
        reject_cache_name: Optional[str] = None,
        raise_daily_limit: bool = False,
        expected_epoch: Optional[int] = None,
    ) -> Optional[str]:
        """Resolve or create a Gemini explicit context cache for target_model, persisting changed metadata."""
        nonlocal project_meta
        if not use_context_cache:
            return None
        try:
            from utils.cache_manager import (
                _CACHE_METADATA_KEYS,
                get_or_create_cache_async,
            )
            from utils.structured_output import use_structured_output

            cache_structured = use_structured_output(target_model)
            full_cache_instruction = build_translator_instruction(
                target_language=target_lang,
                glossary=glossary,
                context_guide=context_guide,
                structured=cache_structured,
                japanese_work=japanese_work,
                **style,
            )
            cache_meta_copy = dict(project_meta) if project_meta is not None else {}
            cache_info = await get_or_create_cache_async(
                cache_meta_copy,
                target_model,
                full_cache_instruction,
                target_language=target_lang,
                structured=cache_structured,
                japanese_work=japanese_work,
                ttl_seconds=global_config.get("context_cache_ttl_seconds"),
                project_name=project_name,
            )
            resolved_cache_name = None
            updated_cache_meta = None
            if isinstance(cache_info, tuple):
                resolved_cache_name = cache_info[0]
                if len(cache_info) > 1 and isinstance(cache_info[1], dict):
                    updated_cache_meta = cache_info[1]
            elif isinstance(cache_info, dict):
                resolved_cache_name = cache_info.get("name") or cache_info.get("context_cache_name")
                updated_cache_meta = cache_info
            else:
                resolved_cache_name = cache_info

            if expected_epoch is not None and failover_state["epoch"] != expected_epoch:
                return None

            if reject_cache_name and resolved_cache_name == reject_cache_name:
                return None
            if resolved_cache_name:
                failover_state["full_cache_instruction"] = full_cache_instruction

            if updated_cache_meta is not None:
                if isinstance(project_meta, dict):
                    merged_meta = dict(project_meta)
                    for key in _CACHE_METADATA_KEYS:
                        if key in updated_cache_meta:
                            merged_meta[key] = updated_cache_meta[key]
                    project_meta = merged_meta

            return resolved_cache_name
        except DailyLimitExhausted:
            if raise_daily_limit:
                raise
            update_job(job_id, log=f"{episode_name}: Context cache setup skipped (daily limit reached); translating directly.")
            return None
        except Exception as ce:
            update_job(job_id, log=f"{episode_name}: Context cache setup skipped ({ce}); translating directly.")
            return None

    async def _handle_daily_limit_failover(
        exc: Optional[Exception] = None,
        failed_model: Optional[str] = None,
    ) -> bool:
        """Dynamic failover to configured fallback model if daily_limit_policy == 'auto_fallback'.
        Returns True if successfully failed over to a new model, False otherwise."""
        if daily_limit_policy != "auto_fallback":
            return False

        wait_future: Optional[asyncio.Future] = None
        refresh_future: Optional[asyncio.Future] = None
        captured_epoch: Optional[int] = None
        previous_cache_name: Optional[str] = None
        fallback_model: Optional[str] = None

        async with failover_state["lock"]:
            current_model = failover_state["model_name"]
            # Concurrency guard: If a concurrent task already failed over from the model
            # that threw this exception, reuse the active fallback without latching it!
            if failed_model and failed_model != current_model:
                logger.info(
                    f"{episode_name}: Concurrency race avoided — task failed on '{failed_model}', "
                    f"but active model already failed over to '{current_model}'. Reusing fallback model."
                )
                in_flight = failover_state["cache_refresh_future"]
                if (
                    in_flight is not None
                    and not in_flight.done()
                    and failover_state["cache_refresh_epoch"] == failover_state["epoch"]
                ):
                    wait_future = in_flight
            else:
                limiter = per_model_rate_limiter.get_limiter(current_model)
                limiter.trigger_daily_limit()

                fallback_model = resolve_model(
                    "translation",
                    project_meta,
                    check_exhaustion=True,
                    daily_limit_policy="auto_fallback"
                )

                fb_limiter = per_model_rate_limiter.get_limiter(fallback_model)
                fb_is_exhausted = (
                    (hasattr(fb_limiter, "is_daily_limit_exhausted") and fb_limiter.is_daily_limit_exhausted()) or
                    fb_limiter.maybe_reset_daily()
                )

                if not fallback_model or fallback_model == current_model or fb_is_exhausted:
                    logger.warning(
                        f"{episode_name}: Mid-run failover impossible — primary model '{current_model}' exhausted and fallback '{fallback_model}' unavailable."
                    )
                    return False

                failover_msg = (
                    f"Primary model '{current_model}' encountered daily quota exhaustion (429). "
                    f"Mid-run dynamic failover to '{fallback_model}' (policy: {daily_limit_policy})."
                )
                logger.info(f"{episode_name}: {failover_msg}")
                update_job(job_id, log=f"{episode_name}: {failover_msg}")

                previous_cache_name = failover_state["context_cache_name"]
                failover_state["model_name"] = fallback_model
                failover_state["rate_limiter"] = fb_limiter
                failover_state["cache_model"] = fallback_model
                failover_state["context_cache_name"] = None
                failover_state["full_cache_instruction"] = None
                failover_state["stale_cache_recreated"] = False
                failover_state["failover_count"] += 1
                failover_state["epoch"] += 1
                captured_epoch = failover_state["epoch"]
                active_model_var.set(fallback_model)

                try:
                    from adk_agents.translation_pipeline import create_translation_pipeline
                    failover_state["shared_agent"] = create_translation_pipeline(
                        project_name=project_name,
                        target_language=target_lang,
                        glossary=glossary,
                        context_guide=context_guide,
                        cartographer_model=fallback_model,
                        translator_model=fallback_model,
                        skip_glossary_step=True,
                        temperature=global_config.get("temperature"),
                        top_k=global_config.get("top_k"),
                        top_p=global_config.get("top_p"),
                        japanese_work=japanese_work,
                        **style,
                    )
                except Exception as pipe_err:
                    logger.warning(f"Could not re-create shared_agent for fallback model {fallback_model}: {pipe_err}")
                    failover_state["shared_agent"] = None

                failover_state["cached_system_instruction"] = _resolve_translator_instruction(
                    failover_state["shared_agent"],
                    target_language=target_lang,
                    glossary=glossary,
                    context_guide=context_guide,
                    model_name=fallback_model,
                    japanese_work=japanese_work,
                    style=style,
                )

                if use_context_cache:
                    refresh_future = asyncio.get_running_loop().create_future()
                    failover_state["cache_refresh_future"] = refresh_future
                    failover_state["cache_refresh_epoch"] = captured_epoch
                else:
                    failover_state["cache_refresh_future"] = None
                    failover_state["cache_refresh_epoch"] = None

        if wait_future is not None:
            await asyncio.shield(wait_future)
            return True

        if refresh_future is not None and fallback_model is not None and captured_epoch is not None:
            recreated_cache: Optional[str] = None
            try:
                recreated_cache = await _create_or_reuse_cache(
                    fallback_model,
                    reject_cache_name=previous_cache_name,
                    expected_epoch=captured_epoch,
                )
                async with failover_state["lock"]:
                    if failover_state["epoch"] == captured_epoch and recreated_cache:
                        failover_state["context_cache_name"] = recreated_cache
                        update_job(
                            job_id,
                            log=f"{episode_name}: using Gemini context cache '{recreated_cache}' after failover (model: {fallback_model})",
                        )
            finally:
                if failover_state["cache_refresh_future"] is refresh_future:
                    failover_state["cache_refresh_future"] = None
                    failover_state["cache_refresh_epoch"] = None
                if not refresh_future.done():
                    refresh_future.set_result(recreated_cache)

        return True

    async def _handle_stale_cache(stale_name: Optional[str] = None) -> None:
        """Clear stale context cache handle from episode state and persisted metadata, then attempt one recreation."""
        nonlocal project_meta
        wait_future: Optional[asyncio.Future] = None
        refresh_future: Optional[asyncio.Future] = None
        captured_epoch: Optional[int] = None
        captured_cache_model: Optional[str] = None
        target_name: Optional[str] = None
        slot_key: Optional[str] = None
        meta_snapshot_for_persist: Optional[Dict[str, Any]] = None
        should_recreate = False

        async with failover_state["lock"]:
            current_cache = failover_state["context_cache_name"]
            target_name = stale_name or current_cache
            if stale_name and current_cache and current_cache != stale_name:
                return
            in_flight = failover_state["cache_refresh_future"]
            if (
                in_flight is not None
                and not in_flight.done()
                and failover_state["cache_refresh_epoch"] == failover_state["epoch"]
            ):
                wait_future = in_flight
            else:
                if not current_cache and not target_name:
                    return
                failover_state["context_cache_name"] = None
                failover_state["full_cache_instruction"] = None
                captured_epoch = failover_state["epoch"]
                captured_cache_model = failover_state["cache_model"]

                try:
                    from utils.cache_manager import (
                        _make_slot_key,
                        invalidate_cache_slot,
                    )
                    from utils.structured_output import use_structured_output

                    if isinstance(project_meta, dict):
                        cache_structured = use_structured_output(captured_cache_model)
                        invalidate_cache_slot(
                            project_meta,
                            captured_cache_model,
                            target_language=target_lang,
                            structured=cache_structured,
                            stale_cache_name=target_name,
                        )
                        slot_key = _make_slot_key(
                            captured_cache_model,
                            target_lang,
                            cache_structured,
                        )
                        meta_snapshot_for_persist = dict(project_meta)
                except Exception as inv_err:
                    logger.warning(f"{episode_name}: Failed to prepare invalidated cache slot: {inv_err}")

                if use_context_cache and not failover_state["stale_cache_recreated"]:
                    failover_state["stale_cache_recreated"] = True
                    should_recreate = True

                refresh_future = asyncio.get_running_loop().create_future()
                failover_state["cache_refresh_future"] = refresh_future
                failover_state["cache_refresh_epoch"] = captured_epoch

        if wait_future is not None:
            await asyncio.shield(wait_future)
            return

        if refresh_future is None or captured_epoch is None or captured_cache_model is None:
            return

        recreated_cache: Optional[str] = None
        try:
            if slot_key is not None and meta_snapshot_for_persist is not None:
                try:
                    from utils.cache_manager import persist_cache_metadata_async
                    await persist_cache_metadata_async(
                        project_name, meta_snapshot_for_persist, slot_key=slot_key
                    )
                except Exception as inv_err:
                    logger.warning(f"{episode_name}: Failed to persist invalidated cache slot: {inv_err}")

            if should_recreate:
                recreated_cache = await _create_or_reuse_cache(
                    captured_cache_model,
                    reject_cache_name=target_name,
                    expected_epoch=captured_epoch,
                )
                async with failover_state["lock"]:
                    if failover_state["epoch"] != captured_epoch:
                        logger.debug(
                            f"{episode_name}: Discarding stale cache recreation for epoch {captured_epoch} "
                            f"(active epoch is now {failover_state['epoch']})."
                        )
                        return
                    if recreated_cache:
                        failover_state["context_cache_name"] = recreated_cache
                        update_job(
                            job_id,
                            log=(
                                f"{episode_name}: context cache '{target_name}' expired or missing; "
                                f"recreated cache '{recreated_cache}' (model: {captured_cache_model})."
                            ),
                        )
                        return

            if failover_state["epoch"] == captured_epoch:
                update_job(
                    job_id,
                    log=f"{episode_name}: context cache '{target_name}' expired or missing; falling back to uncached requests.",
                )
        finally:
            if failover_state["cache_refresh_future"] is refresh_future:
                failover_state["cache_refresh_future"] = None
                failover_state["cache_refresh_epoch"] = None
            if not refresh_future.done():
                refresh_future.set_result(recreated_cache)

    def _auxiliary_rate_limiter(aux_model: Optional[str]):
        """Return the active rate limiter when aux_model matches the primary model, else the per-model limiter.

        Local providers and local model identifiers bypass cloud per-model rate limiting.
        """
        if not aux_model or aux_model == failover_state["model_name"]:
            return failover_state["rate_limiter"]
        provider = (
            storage.get_project_setting(project_meta or {}, "ai_provider")
            or global_config.get("ai_provider")
            or "cloud"
        )
        if isinstance(provider, str) and provider.strip().lower() == "local":
            from utils.rate_limiter import no_op_rate_limiter
            return no_op_rate_limiter
        if str(aux_model).lower().startswith(("local", "ollama", "lmstudio", "vllm")):
            from utils.rate_limiter import no_op_rate_limiter
            return no_op_rate_limiter
        return per_model_rate_limiter.get_limiter(aux_model)

    def _auxiliary_cache_kwargs(aux_model: Optional[str]) -> Dict[str, Any]:
        """Return cache kwargs for auxiliary passes when the active translation cache matches aux_model."""
        if not use_context_cache:
            return {}
        provider = (
            storage.get_project_setting(project_meta or {}, "ai_provider")
            or global_config.get("ai_provider")
            or "cloud"
        )
        if isinstance(provider, str) and provider.strip().lower() == "local":
            return {}
        active_cache = failover_state.get("context_cache_name")
        active_cache_model = failover_state.get("cache_model")
        if not active_cache or not aux_model or not active_cache_model:
            return {}
        if str(aux_model).lower().startswith(("local", "ollama", "lmstudio", "vllm")):
            return {}
        if aux_model != active_cache_model:
            return {}
        return {
            "cache_name": active_cache,
            "on_cache_invalidated": _handle_stale_cache,
        }

    if use_context_cache and _untranslated:
        failover_state["cached_system_instruction"] = cached_system_instruction
        try:
            context_cache_name = await _create_or_reuse_cache(cache_model, raise_daily_limit=True)
        except DailyLimitExhausted as dle:
            context_cache_name = None
            if not (daily_limit_policy == "auto_fallback" and await _handle_daily_limit_failover(dle)):
                raise
        if context_cache_name:
            failover_state["context_cache_name"] = context_cache_name
            update_job(job_id, log=f"{episode_name}: using Gemini context cache '{context_cache_name}' (model: {cache_model})")

    # Whole-episode single-call mode
    episode_mode = global_config.get("episode_request_mode", "auto")
    whole_cap = global_config.get("whole_episode_max_cues", 1200)
    use_whole_episode = (
        episode_mode != "scenes"
        and len(_untranslated) > 0
        and (episode_mode == "whole" or len(_untranslated) <= whole_cap)
    )

    def _check_queue_cancelled(raw_id: str) -> bool:
        from utils.translation_queue import TranslationQueue
        q = TranslationQueue()
        item = q.get_item(raw_id)
        return bool(item and item.get("status") == "cancelled")

    async def _is_cancelled() -> bool:
        if job_id and job_id in jobs and jobs[job_id].cancelled:
            return True
        if job_id:
            try:
                raw_id = job_id[3:] if job_id.startswith("bg_") else job_id
                if await asyncio.to_thread(_check_queue_cancelled, raw_id):
                    if job_id in jobs:
                        jobs[job_id].cancelled = True
                    return True
            except Exception:
                pass
        return False

    # Prefetch TM semantic matches once per episode for both whole-episode and scene modes.
    # Whole-episode mode injects at most 5 few-shot examples, so cap its query sample
    # deterministically; scene mode keeps full coverage for per-scene lookups.
    episode_tm_search_results: Dict[int, List[Dict]] = {}
    if tm is not None and _untranslated:
        try:
            tm_sim_threshold = float(global_config.get("tm_similarity_threshold", 0.80))
            tm_search_indices = (
                sample_lines_for_few_shot(_untranslated)
                if use_whole_episode
                else _untranslated
            )
            untranslated_sources = [parsed_srt[i].get("original", "") for i in tm_search_indices]
            raw_tm_hits = await asyncio.to_thread(
                tm.search,
                untranslated_sources,
                2,
                tm_sim_threshold,
            )
            for local_i, matches in raw_tm_hits.items():
                if 0 <= local_i < len(tm_search_indices):
                    episode_tm_search_results[tm_search_indices[local_i]] = matches
        except Exception as e:
            logger.debug(f"{episode_name}: Episode-level TM semantic search skipped: {e}")

    _glossary_vocab = None
    if (glossary or {}).get("terms"):
        try:
            from utils.glossary_judgment import project_vocabulary
            _glossary_vocab = await asyncio.to_thread(project_vocabulary, project_name)
        except Exception:
            _glossary_vocab = None
    _glossary_matcher = (
        build_glossary_matcher(glossary, vocab=_glossary_vocab)
        if len((glossary or {}).get("terms") or []) > SYSTEM_GLOSSARY_LIMIT
        else None
    )

    def _flag_shifted(rows: Iterable[int]) -> None:
        """Send lines whose translation may belong to a neighbour (and their copies) to the Review page."""
        from utils.qc_funnel import reconcile_review_flags
        for row in rows:
            for idx in dedup_plan.group_for(row):
                reconcile_review_flags(parsed_srt[idx], residual_issues=[SHIFT_ISSUE])

    def _store_recovered(idx: int, text: str) -> None:
        """Write a recovered translation to its cue and the cues that copy it."""
        translated_map[idx] = text
        parsed_srt[idx].setdefault("translations", {})[target_lang_code] = text
        if target_lang_code == primary_code:
            parsed_srt[idx]["translated"] = text
        fan_out_row_translation(
            parsed_srt,
            idx,
            text,
            dedup_plan.followers_by_rep,
            target_code=target_lang_code,
            is_primary=(target_lang_code == primary_code),
            translated_map=translated_map,
        )

    async def _recover_with_context(line_indices: List[int], aux_model: str) -> List[int]:
        """Translate missing lines from the dialogue around them (services/translation/line_recovery.py) and
        store them. Returns the ones that came back."""
        limiter = _auxiliary_rate_limiter(aux_model)
        done: List[int] = []
        if _translate_missing_line_with_context is not _DEFAULT_SINGLE_LINE_RECOVERY:
            # Preserve compatibility when tests monkeypatch the legacy single-line symbol directly.
            for i in line_indices[:25]:
                try:
                    text = await _translate_missing_line_with_context(
                        project_name=project_name,
                        episode_name=episode_name,
                        line_idx=i,
                        parsed_srt=parsed_srt,
                        translated_map=translated_map,
                        target_lang_name=target_lang,
                        target_lang_code=target_lang_code,
                        model_name=aux_model,
                        rate_limiter=limiter,
                    )
                except DailyLimitExhausted:
                    raise
                except Exception as fb_err:
                    logger.warning(f"Context fallback failed for line {i + 1}: {fb_err}")
                    continue
                if text and text.strip():
                    _store_recovered(i, text)
                    done.append(i)
            return done
        try:
            recovered_map = await _translate_missing_lines_with_context(
                project_name=project_name,
                episode_name=episode_name,
                line_indices=line_indices,
                parsed_srt=parsed_srt,
                translated_map=translated_map,
                target_lang_name=target_lang,
                target_lang_code=target_lang_code,
                model_name=aux_model,
                rate_limiter=limiter,
                is_japanese=japanese_work,
                glossary=glossary,
                vocab=_glossary_vocab,
                translate_lyrics=translate_lyrics,
                **_auxiliary_cache_kwargs(aux_model),
            )
        except DailyLimitExhausted:
            raise
        except Exception as fb_err:
            logger.warning(f"Batched context fallback failed for {len(line_indices)} lines: {fb_err}")
            return done
        for i in line_indices:
            text = (recovered_map.get(i) or "").strip()
            if text:
                _store_recovered(i, text)
                done.append(i)
        return done

    bible = None
    in_band_terms_collected = False
    in_band_new_terms: List[Dict[str, str]] = []
    in_band_summary = ""
    if use_whole_episode:
        from services.prompt_assembler import compile_bible, assemble_episode_request
        from utils.structured_output import parse_new_terms, parse_episode_summary
        from utils.consistency import save_suggestions
        bible = compile_bible(
            project_name,
            project_meta or {},
            cache_model,
            target_language=target_lang,
            explicit_cache=bool(failover_state["context_cache_name"]),
        )
        collect_terms = bool(global_config.get("new_terms_suggest_enabled", True))
        should_collect_summary = False
        _episode_cue_count = len(plan_episode_cues(parsed_srt, translate_lyrics=translate_lyrics).representatives)
        if global_config.get("episode_summaries_enabled", True) and bible.structured:
            try:
                _stored_ep_count = len(await asyncio.to_thread(storage.list_episodes, project_name))
            except Exception:
                _stored_ep_count = total_episodes
            if total_episodes > 1 or _stored_ep_count > 1:
                try:
                    from utils.episode_summaries import EpisodeSummaryManager
                    _ep_summary_mgr = EpisodeSummaryManager(project_name)
                    _existing_ep_summary = await asyncio.to_thread(_ep_summary_mgr.get_summary, episode_name)
                    if not (_existing_ep_summary and _existing_ep_summary.strip()):
                        should_collect_summary = True
                except Exception:
                    should_collect_summary = False

        whole_char_block = ""
        if profiles_enabled:
            try:
                _whole_profile_texts = [parsed_srt[i].get("original", "") for i in _untranslated]
                _profs = await asyncio.to_thread(
                    profile_mgr.get_profiles_for_chunk, _whole_profile_texts, glossary
                )
                if _profs:
                    whole_char_block = profile_mgr.build_profile_context(_profs)
            except Exception:
                pass

        def _store_whole_reply(parsed_items: List[Dict], rows: List[int], blacklisted: Dict[int, List[str]],
                               suspects: Iterable[int] = ()) -> None:
            """Write a whole-episode reply to its cues; ``suspects`` are flagged as possibly shifted."""
            for item in parsed_items:
                idx = item["index"] - 1
                if not 0 <= idx < len(rows):
                    continue
                text_val = item.get("text") or ""
                if not text_val.strip():
                    continue
                global_idx = rows[idx]
                translated_map[global_idx] = text_val
                parsed_srt[global_idx].setdefault("translations", {})[target_lang_code] = text_val
                if target_lang_code == primary_code:
                    parsed_srt[global_idx]["translated"] = text_val
                fan_out_row_translation(
                    parsed_srt,
                    global_idx,
                    text_val,
                    dedup_plan.followers_by_rep,
                    target_code=target_lang_code,
                    is_primary=(target_lang_code == primary_code),
                    translated_map=translated_map,
                )
                if blacklisted.get(global_idx) and text_val.strip() in {b.strip() for b in blacklisted[global_idx]}:
                    for flagged_idx in dedup_plan.group_for(global_idx):
                        parsed_srt[flagged_idx]["needs_review"] = True
                        parsed_srt[flagged_idx]["review_issues"] = "Reproduced a blacklisted translation"
            _flag_shifted(suspects)

        def _keep_shifted_reply(blacklisted: Dict[int, List[str]]) -> None:
            """The retry did not resolve the shift (or failed): the first reply stands, its suspect lines flagged."""
            _store_whole_reply(_shifted_reply["items"], _shifted_reply["rows"], blacklisted, _shifted_reply["suspects"])
            update_job(
                job_id,
                log=(
                    f"{episode_name}: the retry did not resolve the shift; kept the first reply and flagged "
                    f"{len(_shifted_reply['suspects'])} line(s) for review."
                ),
            )

        _force_echo_retry = False
        _shifted_reply: Optional[Dict[str, Any]] = None   # a first reply with a misplaced run, kept in case the retry is no better
        for _attempt in range(2):
            if await _is_cancelled():
                return False
            remaining = [i for i in _untranslated if i not in translated_map]
            if not remaining:
                break
            # A resumed or mostly prefilled episode sends only part of its lines: the separate summary call,
            # which reads the whole episode, describes it better.
            _ask_summary = (
                should_collect_summary and not in_band_summary and len(remaining) >= 0.8 * _episode_cue_count
            )
            priority_block = ""
            try:
                # A glossary past SYSTEM_GLOSSARY_LIMIT is not in the translator's instruction: the lines'
                # own terms must come with the request.
                if len((glossary or {}).get("terms") or []) > SYSTEM_GLOSSARY_LIMIT:
                    _whole_sources = [parsed_srt[i].get("original", "") for i in remaining]
                    _whole_filtered = filter_glossary_for_chunk(
                        glossary,
                        _whole_sources,
                        vocab=_glossary_vocab,
                        matcher=_glossary_matcher,
                    )
                    if _whole_filtered.get("terms"):
                        if use_context_cache and failover_state["context_cache_name"]:
                            from utils.translation_memory import build_priority_glossary_reminder_block
                            priority_block = build_priority_glossary_reminder_block(_whole_filtered)
                        else:
                            priority_block = build_priority_glossary_block(_whole_filtered)
            except Exception:
                pass
            whole_local_to_global = {k + 1: g for k, g in enumerate(remaining)}
            negative_block = ""
            blacklist_map = {}
            try:
                from utils import blacklist as _bl
                blacklist_map = await asyncio.to_thread(
                    _bl.for_lines, project_name, episode_name, list(whole_local_to_global.values())
                )
                if blacklist_map:
                    negative_block = _bl.build_negative_block(blacklist_map, whole_local_to_global)
            except Exception:
                pass
            whole_few_shot_block = ""
            if episode_tm_search_results:
                _whole_hits = {
                    g: episode_tm_search_results[g]
                    for g in remaining
                    if g in episode_tm_search_results
                }
                if _whole_hits:
                    whole_few_shot_block = TranslationMemory.format_few_shot_block(
                        _whole_hits,
                        target_language=target_lang,
                        max_examples=5,
                        exact_threshold=float(global_config.get("tm_exact_match_threshold", 0.95)),
                        reused_indices=set(),
                    )
            req = assemble_episode_request(
                bible,
                [parsed_srt[i] for i in remaining],
                remaining,
                episode_context=episode_context,
                conformance_hint=conformance_hint,
                character_context=whole_char_block,
                negative_examples=negative_block,
                priority_glossary=priority_block,
                few_shot_context=whole_few_shot_block,
                collect_new_terms=collect_terms and _attempt == 0,
                collect_summary=_ask_summary,
                force_echo=(_attempt > 0 and _force_echo_retry),
            )
            try:
                from adk_agents import llm_factory
                resp_text = await llm_factory.generate(
                    model_name=failover_state["cache_model"],
                    prompt=req.prompt,
                    system_instruction=req.system_instruction,
                    temperature=global_config.get("temperature"),
                    response_schema=req.response_schema,
                    cache_name=failover_state["context_cache_name"],
                    request_rules=req.request_rules,
                    role="translation",
                    on_cache_invalidated=_handle_stale_cache,
                )
                clean_resp = strip_reasoning_blocks(resp_text or "")
                _omitted_log = ""
                if collect_terms and _attempt == 0:
                    in_band_terms_collected = True
                    new_terms = parse_new_terms(clean_resp)
                    if new_terms:
                        in_band_new_terms = list(new_terms)
                        save_suggestions(project_name, new_terms)
                if _ask_summary:
                    parsed_summary = parse_episode_summary(clean_resp)
                    if parsed_summary:
                        in_band_summary = parsed_summary

                whole_source_texts = [parsed_srt[g].get("original", "") for g in remaining]
                parsed_whole = parse_structured(
                    clean_resp,
                    expected_count=len(remaining),
                    source_lines=whole_source_texts,
                    target_lang=target_lang,
                    target_lang_code=target_lang_code,
                )
                if _attempt == 0 and not req.verify_echo:
                    _parsed_indices = [item["index"] for item in parsed_whole]
                    _unique_indices = set(_parsed_indices)
                    _expected_indices = set(range(1, len(remaining) + 1))
                    _in_range_unique = _unique_indices & _expected_indices
                    _has_duplicates = len(_unique_indices) != len(_parsed_indices)
                    _has_out_of_range = not _unique_indices.issubset(_expected_indices)
                    _coverage = (len(_in_range_unique) / len(remaining)) if remaining else 0.0
                    _low_coverage = _coverage < 0.90
                    _structural_anomaly = _has_duplicates or _has_out_of_range or _low_coverage
                    _omitted_count = len(_expected_indices - _in_range_unique)
                    _drift_findings = []
                    if not _structural_anomaly and parsed_whole:
                        try:
                            from utils.alignment_audit import audit_alignment, _verbatim_terms
                            _cand_by_idx = {item["index"] - 1: item["text"] for item in parsed_whole}
                            _cand_srt = [
                                {
                                    "original": parsed_srt[g].get("original", ""),
                                    "translations": {target_lang_code: _cand_by_idx.get(k, "")},
                                }
                                for k, g in enumerate(remaining)
                            ]
                            _drift_findings = audit_alignment(_cand_srt, target_lang_code, _verbatim_terms(glossary))
                        except Exception:
                            _drift_findings = []
                    if _structural_anomaly or _drift_findings:
                        _force_echo_retry = True
                        _reasons = []
                        if _has_duplicates:
                            _reasons.append("duplicate indices")
                        if _has_out_of_range:
                            _reasons.append("out-of-range indices")
                        if _low_coverage:
                            _reasons.append(f"low coverage ({len(_in_range_unique)}/{len(remaining)})")
                        if _drift_findings:
                            _reasons.append("alignment drift")
                        if _drift_findings and not _structural_anomaly:
                            # A complete reply, only shifted: it is kept in case the retry is no better.
                            _first = {remaining[item["index"] - 1]: item["text"] for item in parsed_whole}
                            _drifted = {remaining[k] for finding in _drift_findings for k in finding["lines"]}
                            _drifted.update(await asyncio.to_thread(
                                shifted_rows, parsed_srt, remaining, _first, target_lang_code, glossary))
                            _shifted_reply = {
                                "items": parsed_whole, "rows": remaining, "texts": _first, "suspects": sorted(_drifted),
                            }
                        _reason = ", ".join(_reasons)
                        update_job(
                            job_id,
                            log=(
                                f"{episode_name}: detected {_reason} ({_omitted_count} omitted cue(s)) on lean pass; "
                                "choosing full force_echo retry (retrying with source_echo verification)."
                            ),
                        )
                        continue
                    if _omitted_count > 0:
                        _repair_path = (
                            "targeted repair"
                            if global_config.get("repair_pass_enabled", True)
                            else "scene fallback (repair pass disabled)"
                        )
                        _omitted_log = (
                            f"{episode_name}: lean pass retained {len(_in_range_unique)}/{len(remaining)} aligned cue(s) "
                            f"with {_omitted_count} omitted cue(s); choosing {_repair_path}."
                        )

                from utils.alignment_audit import filter_by_source_echo
                parsed_whole, _dropped_echo = filter_by_source_echo(
                    parsed_whole,
                    [parsed_srt[g].get("original", "") for g in remaining],
                )
                if _dropped_echo:
                    update_job(job_id, log=f"{episode_name}: dropped {_dropped_echo} shifted line(s) via source-echo check for scene/line recovery.")
                _reply = {
                    remaining[item["index"] - 1]: item.get("text") or ""
                    for item in parsed_whole if 0 < item["index"] <= len(remaining)
                }
                _suspects = await asyncio.to_thread(shifted_rows, parsed_srt, remaining, _reply, target_lang_code, glossary)
                if _shifted_reply is None and _suspects and _attempt == 0:
                    _shifted_reply = {"items": parsed_whole, "rows": remaining, "texts": _reply, "suspects": _suspects}
                    _force_echo_retry = True
                    update_job(
                        job_id,
                        log=(
                            f"{episode_name}: {len(_suspects)} translation(s) look shifted onto other lines (first at line "
                            f"{_suspects[0] + 1}); retrying once with source_echo verification."
                        ),
                    )
                    continue
                if _omitted_log:
                    update_job(job_id, log=_omitted_log)
                if _shifted_reply is None:
                    _store_whole_reply(parsed_whole, remaining, blacklist_map, _suspects)
                elif retry_is_better(_shifted_reply["texts"], _reply, _suspects):
                    _store_whole_reply(parsed_whole, remaining, blacklist_map)
                    _shifted_reply = None
                    update_job(job_id, log=f"{episode_name}: the retry put every line back in place.")
                else:
                    _keep_shifted_reply(blacklist_map)
                    _shifted_reply = None
                if _attempt == 0 and remaining:
                    got = sum(1 for g in remaining if g in translated_map)
                    if got / len(remaining) >= 0.90:
                        still_missing = [g for g in remaining if g not in translated_map and parsed_srt[g].get("original", "").strip()]
                        if still_missing and global_config.get("repair_pass_enabled", True):
                            try:
                                from utils.qc_funnel import run_repair_pass
                                from utils.model_resolver import resolve_model as _rm
                                _repair_model = _rm("reconciliation", project_meta) or failover_state["cache_model"]
                                # The lines around a gap say more than the line alone: context first, then the
                                # generic repair for what is left.
                                await _recover_with_context(still_missing, _repair_model)
                                still_missing = [g for g in still_missing if not str(translated_map.get(g, "")).strip()]
                                _tickets = [{"index": g, "issues": ["translation missing — line was dropped or untranslated"]} for g in still_missing]
                                if _tickets:
                                    await run_repair_pass(
                                        parsed_srt=parsed_srt,
                                        tickets=_tickets,
                                        target_lang_code=target_lang_code,
                                        target_lang_name=target_lang,
                                        primary_code=primary_code,
                                        model_name=_repair_model,
                                        rate_limiter=_auxiliary_rate_limiter(_repair_model),
                                        glossary=glossary,
                                        vocab=_glossary_vocab,
                                        **_auxiliary_cache_kwargs(_repair_model),
                                    )
                                for g in still_missing:
                                    repaired_val = (parsed_srt[g].get("translations") or {}).get(target_lang_code) or (
                                        parsed_srt[g].get("translated") if target_lang_code == primary_code else ""
                                    )
                                    if repaired_val and str(repaired_val).strip():
                                        _store_recovered(g, repaired_val)
                            except Exception as _rep_err:
                                logger.warning(f"Whole-episode missing-line repair failed: {_rep_err}")
                        break
            except DailyLimitExhausted as dle:
                if _shifted_reply is not None:
                    _keep_shifted_reply(blacklist_map)
                    break
                if daily_limit_policy == "auto_fallback" and await _handle_daily_limit_failover(dle):
                    bible = compile_bible(
                        project_name,
                        project_meta or {},
                        failover_state["cache_model"],
                        target_language=target_lang,
                        explicit_cache=bool(failover_state["context_cache_name"]),
                    )
                    continue
                raise
            except Exception as e:
                from utils.gemini_models import is_stale_cache_error
                if failover_state["context_cache_name"] and is_stale_cache_error(e):
                    await _handle_stale_cache(failover_state["context_cache_name"])
                logger.warning(f"Whole episode attempt {_attempt+1} failed: {e}")
                if _shifted_reply is not None:
                    _keep_shifted_reply(blacklist_map)
                    break
                model_errors.append(str(e))
                update_job(job_id, log=f"{episode_name}: whole-episode request failed ({e}); falling back to scenes.")
                break

    from services.prompt_assembler import speaker_hints_for
    scene_chunks_translated = 0
    daily_limit_abort = asyncio.Event()

    async def _translate_scene_task(
        scene: Dict,
        prev_scene_lines: List[Dict] = None,
        next_scene_lines: List[Dict] = None
    ):
        nonlocal scene_chunks_translated
        scene_label = f"Scene {scene['scene_id']}"
        update_job(job_id, scene_status={scene_label: "pending"})

        if daily_limit_abort.is_set() or await _is_cancelled():
            return

        lines = scene.get("lines", [])
        if not lines:
            update_job(job_id, scene_status={scene_label: "completed"})
            return

        scene_global_indices = scene.get("global_indices")
        if scene_global_indices is None:
            scene_global_indices = [scene["start_index"] + j for j in range(len(lines))]

        candidate_global_indices = [
            (scene_global_indices[j] if j < len(scene_global_indices) else (scene["start_index"] + j))
            for j in range(len(lines))
            if (scene_global_indices[j] if j < len(scene_global_indices) else (scene["start_index"] + j)) not in translated_map
        ]
        if not candidate_global_indices:
            update_job(job_id, scene_status={scene_label: "completed"})
            completed_count = len([s for s in jobs[job_id].scene_status.items() if s[1] == "completed" and s[0].startswith("Scene")])
            progress = start_progress + ((completed_count / max(1, total_scenes)) * (100.0 / total_episodes))
            update_job(job_id, progress=progress)
            return

        # Offload SQLite blacklist lookup before acquiring the LLM concurrency semaphore.
        blacklist_map: Dict[int, List[str]] = {}
        try:
            from utils import blacklist as _bl
            blacklist_map = await asyncio.to_thread(
                _bl.for_lines, project_name, episode_name, list(candidate_global_indices)
            )
        except Exception:
            pass

        sent_prompt = {"text": ""}
        response_text_clean = ""

        if daily_limit_abort.is_set() or await _is_cancelled():
            return

        lines_to_translate = []
        global_indices_to_translate = []
        for j, line in enumerate(lines):
            global_idx = scene_global_indices[j] if j < len(scene_global_indices) else (scene["start_index"] + j)
            if global_idx not in translated_map:
                lines_to_translate.append(line)
                global_indices_to_translate.append(global_idx)

        if not lines_to_translate:
            update_job(job_id, scene_status={scene_label: "completed"})
            completed_count = len([s for s in jobs[job_id].scene_status.items() if s[1] == "completed" and s[0].startswith("Scene")])
            progress = start_progress + ((completed_count / max(1, total_scenes)) * (100.0 / total_episodes))
            update_job(job_id, progress=progress)
            return

        scene_chunks_translated += 1
        source_texts = [line.get("original", "") for line in lines_to_translate]
        scene_speakers = speaker_hints_for([parsed_srt[g] for g in global_indices_to_translate])

        few_shot_block = ""
        if episode_tm_search_results:
            try:
                scene_hits = {
                    g_idx: episode_tm_search_results[g_idx]
                    for g_idx in global_indices_to_translate
                    if g_idx in episode_tm_search_results
                }
                if scene_hits:
                    few_shot_block = TranslationMemory.format_few_shot_block(
                        scene_hits,
                        target_language=target_lang,
                        max_examples=5,
                        exact_threshold=float(global_config.get("tm_exact_match_threshold", 0.95)),
                        reused_indices=set(),
                    )
            except Exception:
                pass

        filtered_glossary = None
        if len((glossary or {}).get("terms") or []) > SYSTEM_GLOSSARY_LIMIT:
            filtered_glossary = filter_glossary_for_chunk(
                glossary,
                source_texts,
                vocab=_glossary_vocab,
                matcher=_glossary_matcher,
            )

        def _scene_priority_block(cache_active: bool) -> str:
            if not filtered_glossary or not filtered_glossary.get("terms"):
                return ""
            if use_context_cache and cache_active:
                from utils.translation_memory import build_priority_glossary_reminder_block
                return build_priority_glossary_reminder_block(filtered_glossary)
            return build_priority_glossary_block(filtered_glossary)

        character_block = ""
        if profiles_enabled:
            try:
                scene_profiles = await asyncio.to_thread(
                    profile_mgr.get_profiles_for_chunk, list(source_texts), glossary
                )
                if scene_profiles:
                    character_block = profile_mgr.build_profile_context(scene_profiles)
            except Exception:
                pass

        scene_local_to_global = {
            k + 1: g_idx
            for k, g_idx in enumerate(global_indices_to_translate)
        }
        negative_block = ""
        if blacklist_map:
            try:
                from utils import blacklist as _bl
                negative_block = _bl.build_negative_block(blacklist_map, scene_local_to_global)
            except Exception:
                pass

        first_global_idx = global_indices_to_translate[0]
        last_global_idx = global_indices_to_translate[-1]
        lookahead_k = global_config.get("scene_lookahead_lines", 2)
        lookahead_hint = (
            get_scene_lookahead_hint(next_scene_lines, lookahead_k)
            if next_scene_lines is not None
            else get_boundary_lookahead_hint(parsed_srt, last_global_idx, lookahead_k)
        )

        # The prompt is built inside the retried call below; the job's debug view
        # reads it after the call returns, from out here.

        async def _perform_translation(strict: bool = False):
            """``strict``: the one retry after a shifted reply, with source_echo verification where supported."""
            active_cache_name = failover_state["context_cache_name"]
            priority_block = _scene_priority_block(bool(active_cache_name))
            context_hint = (
                get_scene_context_hint(prev_scene_lines)
                if prev_scene_lines is not None
                else get_boundary_context_hint(
                    parsed_srt,
                    first_global_idx,
                    translated_map=translated_map,
                    target_lang_code=target_lang_code,
                    is_primary=(target_lang_code == primary_code),
                )
            )
            prompt = build_translation_prompt(
                source_texts,
                target_lang,
                context_hint,
                few_shot_context=few_shot_block,
                priority_glossary=priority_block,
                character_context=character_block,
                episode_context=episode_context,
                conformance_hint=conformance_hint,
                negative_examples=negative_block,
                lookahead_line=lookahead_hint,
                speaker_hints=scene_speakers,
            )
            if strict:
                prompt = f"{prompt}\n\n{STRICT_ALIGNMENT_NOTE}"
            else:
                sent_prompt["text"] = prompt

            if not failover_state["shared_agent"] or use_context_cache:
                from adk_agents.llm_factory import generate
                from utils.structured_output import (
                    SceneTranslationResponse,
                    VerifiedEpisodeTranslationResponse,
                    use_structured_output,
                )
                structured = use_structured_output(failover_state["cache_model"])
                scene_system_instruction = (
                    failover_state["full_cache_instruction"] or failover_state["cached_system_instruction"]
                    if active_cache_name
                    else failover_state["cached_system_instruction"]
                )
                if strict and structured:
                    from services.prompt_assembler import _SOURCE_ECHO_RULE
                    return await generate(
                        model_name=failover_state["cache_model"],
                        prompt=prompt,
                        cache_name=active_cache_name,
                        system_instruction=f"{scene_system_instruction}{_SOURCE_ECHO_RULE}",
                        temperature=global_config.get("temperature"),
                        response_schema=VerifiedEpisodeTranslationResponse,
                        request_rules=_SOURCE_ECHO_RULE,
                        role="translation",
                        on_cache_invalidated=_handle_stale_cache,
                    )
                return await generate(
                    model_name=failover_state["cache_model"],
                    prompt=prompt,
                    cache_name=active_cache_name,
                    system_instruction=scene_system_instruction,
                    temperature=global_config.get("temperature"),
                    response_schema=SceneTranslationResponse if structured else None,
                    role="translation",
                    on_cache_invalidated=_handle_stale_cache,
                )

            session_id = f"scene_{uuid4().hex[:8]}"
            runner = _Runner(agent=failover_state["shared_agent"], app_name=f"Omnisub_{session_id}", session_service=_eph_svc)
            await _eph_svc.create_session(
                session_id=session_id, user_id="default_user", app_name=f"Omnisub_{session_id}"
            )

            response_text = ""
            async for event in runner.run_async(
                user_id="default_user",
                session_id=session_id,
                new_message=adk_types.Content(role="user", parts=[adk_types.Part(text=prompt)])
            ):
                if jobs[job_id].cancelled:
                    raise asyncio.CancelledError()

                if event.content and event.content.parts:
                    for part in event.content.parts:
                        if part.text:
                            response_text += part.text
            return response_text

        def _scene_reply_texts(items: List[Dict]) -> Dict[int, str]:
            """The sanitized translations of a scene reply by row number."""
            texts: Dict[int, str] = {}
            for item in items:
                pos = item["index"] - 1
                if 0 <= pos < len(global_indices_to_translate):
                    texts[global_indices_to_translate[pos]] = sanitize_translation_text(
                        item["text"],
                        source_text=source_texts[pos],
                        target_lang=target_lang,
                        target_lang_code=target_lang_code,
                    )
            return texts

        async def _retry_shifted_scene(first: List[Dict]) -> tuple[List[Dict], List[int]]:
            """One strict retry when ``first`` holds a misplaced run: ``(reply to store, rows to flag)``."""
            first_texts = _scene_reply_texts(first)
            suspects = await asyncio.to_thread(
                shifted_rows, parsed_srt, global_indices_to_translate, first_texts, target_lang_code, glossary)
            if not suspects:
                return first, []
            update_job(job_id, log=(
                f"Scene {scene['scene_id']}: {len(suspects)} translation(s) look shifted onto other lines (first at line "
                f"{suspects[0] + 1}); retrying once with strict alignment."))
            try:
                async with semaphore:
                    if daily_limit_abort.is_set() or await _is_cancelled():
                        return first, suspects
                    if not failover_state["shared_agent"] or use_context_cache:
                        raw = await _perform_translation(strict=True)
                    else:
                        raw = await rate_limited_call(
                            lambda: _perform_translation(strict=True),
                            rate_limiter=failover_state["rate_limiter"],
                        )
                from utils.alignment_audit import filter_by_source_echo
                retry, _ = filter_by_source_echo(parse_structured(
                    strip_reasoning_blocks(raw or ""),
                    expected_count=len(source_texts),
                    source_lines=source_texts,
                    target_lang=target_lang,
                    target_lang_code=target_lang_code,
                ), source_texts)
                retry_texts = _scene_reply_texts(retry)
                still = await asyncio.to_thread(
                    shifted_rows, parsed_srt, global_indices_to_translate, retry_texts, target_lang_code, glossary)
                if retry_is_better(first_texts, retry_texts, still):
                    update_job(job_id, log=f"Scene {scene['scene_id']}: the retry put every line back in place.")
                    return retry, []
            except Exception as retry_err:   # the first reply is still there
                logger.warning(f"{episode_name} scene {scene['scene_id']}: strict alignment retry failed: {retry_err}")
            update_job(job_id, log=(
                f"Scene {scene['scene_id']}: the retry did not resolve the shift; kept the first reply and flagged "
                f"{len(suspects)} line(s) for review."))
            return first, suspects

        response_text = ""
        for attempt_idx in range(2):
            if daily_limit_abort.is_set() or await _is_cancelled():
                return
            attempt_model = failover_state["model_name"]
            use_direct_generate = not failover_state["shared_agent"] or use_context_cache
            try:
                async with semaphore:
                    if daily_limit_abort.is_set() or await _is_cancelled():
                        return
                    update_job(job_id, scene_status={scene_label: "running"})
                    if use_direct_generate:
                        response_text = await _perform_translation()
                    else:
                        response_text = await rate_limited_call(
                            _perform_translation,
                            rate_limiter=failover_state["rate_limiter"]
                        )
                break
            except DailyLimitExhausted as dle:
                if attempt_idx == 0 and daily_limit_policy == "auto_fallback":
                    did_failover = await _handle_daily_limit_failover(dle, failed_model=attempt_model)
                    if did_failover:
                        continue
                daily_limit_abort.set()
                update_job(job_id, scene_status={scene_label: "failed"})
                raise
            except Exception as e:
                from utils.gemini_models import is_stale_cache_error
                if attempt_idx == 0 and failover_state["context_cache_name"] and is_stale_cache_error(e):
                    await _handle_stale_cache(failover_state["context_cache_name"])
                    continue
                model_errors.append(str(e))
                log_msg = f"Scene {scene['scene_id']} failed: {str(e)}"
                if response_text:
                    log_msg += f"\nModel response:\n{response_text}"
                update_job(job_id, scene_status={scene_label: "failed"}, log=log_msg)
                raise

        if daily_limit_abort.is_set() or await _is_cancelled():
            return

        try:
            reasoning_match = re.search(r'<(?:internal_reasoning|think|thinking)>(.*?)</(?:internal_reasoning|think|thinking)>', response_text, re.DOTALL | re.IGNORECASE)
            if reasoning_match:
                reasoning_text = reasoning_match.group(1).strip()
                update_job(job_id, log=f"{episode_name} S{scene['scene_id']} Reasoning: {reasoning_text[:200]}...")

            response_text_clean = strip_reasoning_blocks(response_text)
            parsed_lines = parse_structured(
                response_text_clean,
                expected_count=len(source_texts),
                source_lines=source_texts,
                target_lang=target_lang,
                target_lang_code=target_lang_code,
            )
            if len(parsed_lines) > len(source_texts):
                logger.warning(
                    f"{episode_name} Scene {scene['scene_id']}: line-count overflow "
                    f"(parsed {len(parsed_lines)}, expected {len(source_texts)}); "
                    "preserving raw indices and ignoring out-of-range entries."
                )
                update_job(
                    job_id,
                    log=(
                        f"Scene {scene['scene_id']} line-count overflow: parsed {len(parsed_lines)} lines, "
                        f"expected {len(source_texts)}; preserving raw indices and ignoring out-of-range entries."
                    ),
                )

            parsed_lines, shift_suspects = await _retry_shifted_scene(parsed_lines)

            scene_mapped = set()
            for item in parsed_lines:
                llm_idx = item["index"] - 1
                if 0 <= llm_idx < len(global_indices_to_translate):
                    global_idx = global_indices_to_translate[llm_idx]
                    raw_translated = item["text"]
                    source_text_for_line = source_texts[llm_idx] if 0 <= llm_idx < len(source_texts) else ""
                    translated_text = sanitize_translation_text(
                        raw_translated,
                        source_text=source_text_for_line,
                        target_lang=target_lang,
                        target_lang_code=target_lang_code
                    )
                    if not translated_text or not translated_text.strip():
                        continue
                    translated_map[global_idx] = translated_text
                    if "translations" not in parsed_srt[global_idx]:
                        parsed_srt[global_idx]["translations"] = {}
                    parsed_srt[global_idx]["translations"][target_lang_code] = translated_text
                    if target_lang_code == primary_code:
                        parsed_srt[global_idx]["translated"] = translated_text
                    fan_out_row_translation(
                        parsed_srt,
                        global_idx,
                        translated_text,
                        dedup_plan.followers_by_rep,
                        target_code=target_lang_code,
                        is_primary=(target_lang_code == primary_code),
                        translated_map=translated_map,
                    )
                    scene_mapped.add(global_idx)
                    if blacklist_map.get(global_idx) and translated_text.strip() in {b.strip() for b in blacklist_map[global_idx]}:
                        for flagged_idx in dedup_plan.group_for(global_idx):
                            parsed_srt[flagged_idx]["needs_review"] = True
                            parsed_srt[flagged_idx]["review_issues"] = "Reproduced a blacklisted translation"

            _flag_shifted(shift_suspects)

            missing_in_scene = len(global_indices_to_translate) - len(scene_mapped)
            if missing_in_scene > 0:
                missing_pct_scene = missing_in_scene / len(global_indices_to_translate)
                update_job(
                    job_id,
                    log=f"Scene {scene['scene_id']} translation incomplete. Expected {len(global_indices_to_translate)} lines, parsed {len(scene_mapped)}. Missing {missing_in_scene} lines ({missing_pct_scene:.1%})."
                )

                # Automated localized sub-chunk repair pass (up to 25 missing cues in scene)
                if 0 < missing_in_scene <= 25:
                    sub_missing_global = [g_idx for g_idx in global_indices_to_translate if g_idx not in scene_mapped]
                    sub_source_texts = [parsed_srt[g_idx].get("original", "") for g_idx in sub_missing_global]

                    update_job(
                        job_id,
                        log=f"Scene {scene['scene_id']}: Running automated localized sub-chunk repair for {len(sub_source_texts)} dropped cue(s)."
                    )

                    sub_few_shot_block = ""
                    if episode_tm_search_results:
                        try:
                            sub_hits = {
                                g_idx: episode_tm_search_results[g_idx]
                                for g_idx in sub_missing_global
                                if g_idx in episode_tm_search_results
                            }
                            if sub_hits:
                                sub_few_shot_block = TranslationMemory.format_few_shot_block(
                                    sub_hits,
                                    target_language=target_lang,
                                    max_examples=5,
                                    exact_threshold=float(global_config.get("tm_exact_match_threshold", 0.95)),
                                    reused_indices=set(),
                                )
                        except Exception:
                            pass

                    sub_filtered_glossary = None
                    if len((glossary or {}).get("terms") or []) > SYSTEM_GLOSSARY_LIMIT:
                        sub_filtered_glossary = filter_glossary_for_chunk(
                            glossary,
                            sub_source_texts,
                            vocab=_glossary_vocab,
                            matcher=_glossary_matcher,
                        )

                    def _sub_priority_block(cache_active: bool) -> str:
                        if not sub_filtered_glossary or not sub_filtered_glossary.get("terms"):
                            return ""
                        if use_context_cache and cache_active:
                            from utils.translation_memory import build_priority_glossary_reminder_block
                            return build_priority_glossary_reminder_block(sub_filtered_glossary)
                        return build_priority_glossary_block(sub_filtered_glossary)

                    sub_character_block = ""
                    if profiles_enabled:
                        try:
                            sub_profiles = await asyncio.to_thread(
                                profile_mgr.get_profiles_for_chunk, list(sub_source_texts), glossary
                            )
                            if sub_profiles:
                                sub_character_block = profile_mgr.build_profile_context(sub_profiles)
                        except Exception:
                            pass

                    sub_local_to_global = {
                        k + 1: g_idx
                        for k, g_idx in enumerate(sub_missing_global)
                    }
                    sub_negative_block = ""
                    if blacklist_map:
                        try:
                            from utils import blacklist as _bl
                            sub_negative_block = _bl.build_negative_block(blacklist_map, sub_local_to_global)
                        except Exception:
                            pass

                    async def _perform_sub_repair():
                        active_cache_name = failover_state["context_cache_name"]
                        sub_priority_block = _sub_priority_block(bool(active_cache_name))
                        sub_prompt = build_translation_prompt(
                            sub_source_texts,
                            target_lang,
                            context_hint=f"CRITICAL REPAIR: Translate ONLY these {len(sub_source_texts)} missing cue(s) from scene {scene['scene_id']}.",
                            few_shot_context=sub_few_shot_block,
                            priority_glossary=sub_priority_block,
                            character_context=sub_character_block,
                            episode_context="",
                            conformance_hint=conformance_hint,
                            negative_examples=sub_negative_block,
                            speaker_hints=speaker_hints_for([parsed_srt[g] for g in sub_missing_global]),
                        )
                        if not failover_state["shared_agent"] or use_context_cache:
                            from adk_agents.llm_factory import generate
                            from utils.structured_output import SceneTranslationResponse, use_structured_output
                            structured = use_structured_output(failover_state["cache_model"])
                            sub_system_instruction = (
                                failover_state["full_cache_instruction"] or failover_state["cached_system_instruction"]
                                if active_cache_name
                                else failover_state["cached_system_instruction"]
                            )
                            return await generate(
                                model_name=failover_state["cache_model"],
                                prompt=sub_prompt,
                                cache_name=active_cache_name,
                                system_instruction=sub_system_instruction,
                                temperature=global_config.get("temperature"),
                                response_schema=SceneTranslationResponse if structured else None,
                                role="repair",
                                on_cache_invalidated=_handle_stale_cache,
                            )

                        sub_session_id = f"repair_{uuid4().hex[:8]}"
                        sub_runner = _Runner(agent=failover_state["shared_agent"], app_name=f"Omnisub_{sub_session_id}", session_service=_eph_svc)
                        await _eph_svc.create_session(
                            session_id=sub_session_id, user_id="default_user", app_name=f"Omnisub_{sub_session_id}"
                        )
                        sub_resp = ""
                        async for event in sub_runner.run_async(
                            user_id="default_user",
                            session_id=sub_session_id,
                            new_message=adk_types.Content(role="user", parts=[adk_types.Part(text=sub_prompt)])
                        ):
                            if jobs[job_id].cancelled:
                                raise asyncio.CancelledError()
                            if event.content and event.content.parts:
                                for part in event.content.parts:
                                    if part.text:
                                        sub_resp += part.text
                        return sub_resp

                    try:
                        sub_resp_text = ""
                        if not failover_state["shared_agent"] or use_context_cache:
                            try:
                                async with semaphore:
                                    if daily_limit_abort.is_set() or await _is_cancelled():
                                        return
                                    sub_resp_text = await _perform_sub_repair()
                            except Exception as sub_call_err:
                                from utils.gemini_models import is_stale_cache_error
                                if failover_state["context_cache_name"] and is_stale_cache_error(sub_call_err):
                                    await _handle_stale_cache(failover_state["context_cache_name"])
                                    async with semaphore:
                                        if daily_limit_abort.is_set() or await _is_cancelled():
                                            return
                                        sub_resp_text = await _perform_sub_repair()
                                else:
                                    raise
                        else:
                            async with semaphore:
                                if daily_limit_abort.is_set() or await _is_cancelled():
                                    return
                                sub_resp_text = await rate_limited_call(
                                    _perform_sub_repair,
                                    rate_limiter=failover_state["rate_limiter"]
                                )
                        sub_parsed = parse_structured(
                            strip_reasoning_blocks(sub_resp_text or ""),
                            expected_count=len(sub_source_texts),
                            source_lines=sub_source_texts,
                            target_lang=target_lang,
                            target_lang_code=target_lang_code,
                        )
                        if len(sub_parsed) > len(sub_source_texts):
                            logger.warning(
                                f"{episode_name} Scene {scene['scene_id']}: sub-chunk repair line-count overflow "
                                f"(parsed {len(sub_parsed)}, expected {len(sub_source_texts)}); "
                                "preserving raw indices and ignoring out-of-range entries."
                            )
                        repaired_count = 0
                        for item in sub_parsed:
                            s_idx = item["index"] - 1
                            if 0 <= s_idx < len(sub_missing_global):
                                g_idx = sub_missing_global[s_idx]
                                sub_src = sub_source_texts[s_idx] if 0 <= s_idx < len(sub_source_texts) else ""
                                repaired_txt = sanitize_translation_text(
                                    item["text"].strip(),
                                    source_text=sub_src,
                                    target_lang=target_lang,
                                    target_lang_code=target_lang_code
                                )
                                if repaired_txt:
                                    translated_map[g_idx] = repaired_txt
                                    if "translations" not in parsed_srt[g_idx]:
                                        parsed_srt[g_idx]["translations"] = {}
                                    parsed_srt[g_idx]["translations"][target_lang_code] = repaired_txt
                                    if target_lang_code == primary_code:
                                        parsed_srt[g_idx]["translated"] = repaired_txt
                                    fan_out_row_translation(
                                        parsed_srt,
                                        g_idx,
                                        repaired_txt,
                                        dedup_plan.followers_by_rep,
                                        target_code=target_lang_code,
                                        is_primary=(target_lang_code == primary_code),
                                        translated_map=translated_map,
                                    )
                                    if g_idx not in scene_mapped:
                                        scene_mapped.add(g_idx)
                                        repaired_count += 1

                        update_job(
                            job_id,
                            log=f"Scene {scene['scene_id']}: Localized sub-chunk repair recovered {repaired_count}/{missing_in_scene} cues."
                        )
                    except DailyLimitExhausted:
                        raise
                    except Exception as sub_err:
                        logger.warning(f"Scene {scene['scene_id']} localized sub-chunk repair error: {sub_err}")

                # If after localized repair some residual cues remain missing, flag only those residual lines for review
                # CRITICAL: Do NOT set translated_map[g_idx] = "" here! Falsely populating translated_map
                # neutralizes the >20% atomic failure guard and bypasses the downstream batched repair pass.
                for g_idx in global_indices_to_translate:
                    if g_idx not in scene_mapped:
                        parsed_srt[g_idx]["needs_review"] = True
                        parsed_srt[g_idx]["review_issues"] = "Translation missing — dropped line unrepaired"

        except DailyLimitExhausted:
            daily_limit_abort.set()
            update_job(job_id, scene_status={scene_label: "failed"})
            raise
        except Exception as e:
            log_msg = f"Scene {scene['scene_id']} post-processing failed: {str(e)}"
            update_job(job_id, scene_status={scene_label: "failed"}, log=log_msg)
            raise

        # Release semaphore before checkpointing, incremental episode persistence, and job status updates.
        try:
            async with _save_lock:
                # Snapshot on the loop: other scene tasks keep mutating these while
                # the thread writes.
                cp_snapshot = _build_checkpoint(translated_map, parsed_srt)
                try:
                    await asyncio.to_thread(write_json_atomic, checkpoint_path, cp_snapshot)
                except Exception as e:
                    logger.error(f"Failed to write checkpoint for {episode_name}: {e}")

                _now = time.time()
                if (_now - _last_incremental_save["t"]) >= _incr_throttle:
                    _last_incremental_save["t"] = _now
                    srt_snapshot = _snapshot_parsed_srt(parsed_srt)

                    def _incremental_save():
                        metadata = storage.load_episode_metadata(project_name, episode_name) or {}
                        storage.save_episode(project_name, episode_name, srt_snapshot, metadata, update_stats=False)

                    try:
                        await asyncio.to_thread(_incremental_save)
                    except Exception as e:
                        logger.error(f"Failed to perform incremental save for {episode_name}: {e}")

            update_job(job_id, scene_status={scene_label: "completed"})

            completed_count = len([s for s in jobs[job_id].scene_status.items() if s[1] == "completed" and s[0].startswith("Scene")])
            progress = start_progress + ((completed_count / max(1, total_scenes)) * (100.0 / total_episodes))
            update_job(
                job_id,
                progress=progress,
                scenes_done=completed_count,
                scenes_total=total_scenes,
                cues_translated=len([k for k, v in translated_map.items() if str(v).strip()]),
                cues_total=len(parsed_srt),
                ai_response=response_text_clean[:10000] if response_text_clean else None,
                prompt=sent_prompt["text"][:5000] or None,
            )
        except Exception as e:
            log_msg = f"Scene {scene['scene_id']} post-processing failed: {str(e)}"
            update_job(job_id, scene_status={scene_label: "failed"}, log=log_msg)
            raise

    if scenes:
        update_job(job_id, scene_status={f"Scene {s['scene_id']}": "pending" for s in scenes})

        sequential = global_config.get("sequential_scenes", False)

        for outer_attempt in range(2):
            daily_limit_abort.clear()
            results = []
            if sequential:
                hit_daily = None
                for scene in scenes:
                    if await _is_cancelled():
                        break
                    try:
                        await _translate_scene_task(scene)
                        results.append(None)
                    except DailyLimitExhausted as dle:
                        hit_daily = dle
                        break
                    except Exception as e:
                        results.append(e)

                if hit_daily is not None:
                    if outer_attempt == 0 and daily_limit_policy == "auto_fallback":
                        if await _handle_daily_limit_failover(hit_daily):
                            continue
                    raise hit_daily
                break
            else:
                scene_tasks = [asyncio.create_task(_translate_scene_task(scene)) for scene in scenes]
                pending = set(scene_tasks)
                daily_err: Optional[DailyLimitExhausted] = None
                try:
                    while pending:
                        done, pending = await asyncio.wait(
                            pending, return_when=asyncio.FIRST_COMPLETED
                        )
                        for task in done:
                            if task.cancelled():
                                results.append(asyncio.CancelledError())
                                continue
                            exc = task.exception()
                            if exc is not None:
                                results.append(exc)
                                if isinstance(exc, DailyLimitExhausted) and daily_err is None:
                                    daily_err = exc
                            else:
                                results.append(task.result())

                        if daily_err is not None and pending:
                            daily_limit_abort.set()
                            for p_task in pending:
                                p_task.cancel()
                            await asyncio.gather(*pending, return_exceptions=True)
                            pending.clear()
                            break
                except BaseException:
                    for p_task in pending:
                        if not p_task.done():
                            p_task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    raise

                if await _is_cancelled():
                    return False

                if daily_err is not None:
                    if outer_attempt == 0 and daily_limit_policy == "auto_fallback":
                        if await _handle_daily_limit_failover(daily_err):
                            continue
                    raise daily_err
                break

        for r in results:
            if isinstance(r, DailyLimitExhausted):
                raise r

        for e in [r for r in results
                  if isinstance(r, Exception) and not isinstance(r, asyncio.CancelledError)]:
            update_job(job_id, log=f"{episode_name}: scene task error (tolerated — affected lines flagged for review): {e}")
    else:
        progress = start_progress + (100.0 / total_episodes)
        update_job(
            job_id,
            progress=progress,
            scenes_done=0,
            scenes_total=0,
            cues_translated=len([k for k, v in translated_map.items() if str(v).strip()]),
            cues_total=len(parsed_srt),
        )

    if await _is_cancelled():
        return False

    # Ensure any translated representatives are fanned out before missing-line checks.
    for _rep_idx in dedup_plan.followers_by_rep:
        _rep_txt = translated_map.get(_rep_idx, "")
        if str(_rep_txt).strip():
            fan_out_row_translation(
                parsed_srt,
                _rep_idx,
                _rep_txt,
                dedup_plan.followers_by_rep,
                target_code=target_lang_code,
                is_primary=(target_lang_code == primary_code),
                translated_map=translated_map,
            )

    _follower_set = dedup_plan.all_followers

    # Identify all translatable cues that lack a valid translation
    missing_indices = [
        i for i in range(len(parsed_srt))
        if i not in translated_map or (parsed_srt[i].get("original", "").strip() and not str(translated_map.get(i, "")).strip())
    ]
    if missing_indices:
        missing = len(missing_indices)
        missing_indices_1based = [i + 1 for i in missing_indices]
        missing_pct = missing / len(parsed_srt) if parsed_srt else 0.0
        update_job(job_id, log=f"Episode {episode_name} has {missing} untranslated lines ({missing_pct:.1%}) at line numbers: {missing_indices_1based[:50]}.... Attempting context recovery and batched repair.")

        def _still_missing() -> List[int]:
            return [
                i for i in missing_indices
                if i not in _follower_set
                and parsed_srt[i].get("original", "").strip()
                and not str(translated_map.get(i, "")).strip()
            ]

        repair_pass_enabled = global_config.get("repair_pass_enabled", True)

        # First the lines with the dialogue around them, which a generic repair prompt does not have.
        still_missing = _still_missing()
        if still_missing and repair_pass_enabled:
            from utils.model_resolver import resolve_model as _rm
            _ctx_model = _rm("reconciliation", project_meta) or failover_state["cache_model"]
            update_job(job_id, log=f"Episode {episode_name}: attempting batched context fallback ({len(still_missing)} lines)...")
            try:
                _recovered = await _recover_with_context(still_missing, _ctx_model)
            except DailyLimitExhausted as dle:
                if not (daily_limit_policy == "auto_fallback" and await _handle_daily_limit_failover(dle)):
                    raise
                _recovered = await _recover_with_context(still_missing, failover_state["model_name"])
            for i in _recovered:
                for row in dedup_plan.group_for(i):
                    parsed_srt[row]["needs_review"] = True
                    parsed_srt[row]["review_issues"] = "Translation missing — API failure (Fixed via context fallback)"
                update_job(job_id, log=f"Fixed missing translation at line {i + 1} via context fallback: '{translated_map[i]}'")

        # Then one batched repair call for what is left.
        missing_tickets = [
            {"index": i, "issues": ["translation missing — line was dropped or untranslated"]}
            for i in _still_missing()
        ]
        if missing_tickets and repair_pass_enabled:
            update_job(job_id, log=f"Episode {episode_name}: {len(missing_tickets)} lines still missing after context fallback; attempting batched repair...")
            try:
                from utils.qc_funnel import run_repair_pass
                from utils.model_resolver import resolve_model as _rm
                _repair_model = _rm("reconciliation", project_meta) or failover_state["cache_model"]
                await run_repair_pass(
                    parsed_srt=parsed_srt,
                    tickets=missing_tickets,
                    target_lang_code=target_lang_code,
                    target_lang_name=target_lang,
                    primary_code=primary_code,
                    model_name=_repair_model,
                    rate_limiter=_auxiliary_rate_limiter(_repair_model),
                    glossary=glossary,
                    vocab=_glossary_vocab,
                    **_auxiliary_cache_kwargs(_repair_model),
                )
            except DailyLimitExhausted as dle:
                if daily_limit_policy == "auto_fallback" and await _handle_daily_limit_failover(dle):
                    try:
                        await run_repair_pass(
                            parsed_srt=parsed_srt,
                            tickets=missing_tickets,
                            target_lang_code=target_lang_code,
                            target_lang_name=target_lang,
                            primary_code=primary_code,
                            model_name=failover_state["model_name"],
                            rate_limiter=failover_state["rate_limiter"],
                            glossary=glossary,
                            vocab=_glossary_vocab,
                            **_auxiliary_cache_kwargs(failover_state["model_name"]),
                        )
                    except Exception as re_err:
                        logger.warning(f"Batched missing line repair retry failed: {re_err}")
                else:
                    raise
            except Exception as e:
                logger.warning(f"Batched missing line repair pass failed: {e}")

        # Take over what the repair (or an earlier run) left on the cues.
        for i in missing_indices:
            if str(translated_map.get(i, "")).strip():
                continue
            repaired_text = (parsed_srt[i].get("translations") or {}).get(target_lang_code) or (
                parsed_srt[i].get("translated") if target_lang_code == primary_code else ""
            ) or ""
            if repaired_text and str(repaired_text).strip():
                _store_recovered(i, repaired_text)
                for row in dedup_plan.group_for(i):
                    parsed_srt[row]["needs_review"] = True
                    parsed_srt[row]["review_issues"] = "Translation missing — API failure (Fixed via batched repair)"
                update_job(job_id, log=f"Fixed missing translation at line {i + 1}: '{repaired_text}'")

        # Lines the Gemini API still could not translate (a safety block, a dropped line) go to the agent CLI when
        # the API is the first engine and the CLI the second (services/engine_policy.py).
        cli_todo = [
            i for i in range(len(parsed_srt))
            if i not in _follower_set
            and parsed_srt[i].get("original", "").strip()
            and not str(translated_map.get(i, "")).strip()
        ]
        if cli_todo and not await _is_cancelled():
            try:
                from services import agy_llm, engine_policy
                if (engine_policy.first(global_config) == "model" and engine_policy.crosses_refusals(global_config)
                        and agy_llm.cli_ready()):
                    update_job(job_id, log=f"{episode_name}: sending {len(cli_todo)} line(s) the Gemini API could not "
                                           f"translate to the agent CLI.")
                    got = await agy_llm.atranslate_lines(project_name, episode_name, parsed_srt, cli_todo,
                                                         target_lang_code, target_lang_code == primary_code)
                    for i, text in got.items():
                        translated_map[i] = text
                        parsed_srt[i].setdefault("translations", {})[target_lang_code] = text
                        if target_lang_code == primary_code:
                            parsed_srt[i]["translated"] = text
                        fan_out_row_translation(
                            parsed_srt,
                            i,
                            text,
                            dedup_plan.followers_by_rep,
                            target_code=target_lang_code,
                            is_primary=(target_lang_code == primary_code),
                            translated_map=translated_map,
                        )
                        if str(parsed_srt[i].get("review_issues") or "").startswith("Translation missing"):
                            parsed_srt[i].pop("needs_review", None)
                            parsed_srt[i].pop("review_issues", None)
                    update_job(job_id, log=f"{episode_name}: the agent CLI translated {len(got)} of them.")
            except Exception as cli_err:
                update_job(job_id, log=f"{episode_name}: the agent CLI could not translate them ({cli_err}).")

        # Final check on missing lines
        final_missing = [
            i for i in range(len(parsed_srt))
            if parsed_srt[i].get("original", "").strip() and (i not in translated_map or not str(translated_map.get(i, "")).strip())
        ]
        final_pct = len(final_missing) / len(parsed_srt) if parsed_srt else 0.0
        atomic_thresh = float(global_config.get("atomic_failure_threshold", 0.20) or 0.20)
        if final_pct > atomic_thresh:
            update_job(job_id, log=f"Episode {episode_name} still has {len(final_missing)} untranslated lines ({final_pct:.1%}) after all recovery attempts; failing atomically.")
            reason = f"{len(final_missing)} of {len(parsed_srt)} lines could not be translated"
            if model_errors:
                reason += f"; the model API said: {model_errors[0][:300]}"
            update_job(job_id, result={"failure_reason": reason})
            return False

        for i in final_missing:
            translated_map[i] = ""
            parsed_srt[i]["needs_review"] = True
            parsed_srt[i]["review_issues"] = "Translation missing — API failure"

    for idx, text in translated_map.items():
        if isinstance(idx, int) and 0 <= idx < len(parsed_srt):
            if "translations" not in parsed_srt[idx]:
                parsed_srt[idx]["translations"] = {}
            parsed_srt[idx]["translations"][target_lang_code] = text
            if target_lang_code == primary_code:
                parsed_srt[idx]["translated"] = text

    qc_stages: Dict[str, str] = {"translate": "ok"}

    # Stage 1a — deterministic glossary enforcement
    if global_config.get("glossary_enforce_enabled", True) and glossary.get("terms"):
        try:
            from utils.glossary_enforcer import enforce_glossary
            _tgt_texts = [parsed_srt[i].get("translations", {}).get(target_lang_code, "") for i in range(len(parsed_srt))]
            _src_texts = [parsed_srt[i].get("original", "") for i in range(len(parsed_srt))]
            _corrected, _n_fixed = enforce_glossary(_tgt_texts, glossary, _src_texts, target_lang)
            if _n_fixed > 0:
                for i, _txt in enumerate(_corrected):
                    parsed_srt[i].setdefault("translations", {})[target_lang_code] = _txt
                    if target_lang_code == primary_code:
                        parsed_srt[i]["translated"] = _txt
                update_job(job_id, log=f"{episode_name}: glossary enforcement corrected {_n_fixed} leaked term(s).")
            qc_stages["glossary_enforce"] = f"ok ({_n_fixed} fixed)"
        except Exception as e:
            qc_stages["glossary_enforce"] = f"failed: {e}"
            update_job(job_id, log=f"{episode_name}: glossary enforcement failed (non-critical): {e}")
    else:
        qc_stages["glossary_enforce"] = "skipped"

    # Stage 1a0 — Dual-text / arrow artifact sanitization guard
    try:
        _n_sanitized = 0
        for i in range(len(parsed_srt)):
            t_val = parsed_srt[i].get("translations", {}).get(target_lang_code) or (parsed_srt[i].get("translated") if target_lang_code == primary_code else "")
            if t_val:
                orig_txt = parsed_srt[i].get("original", "")
                clean_val = sanitize_translation_text(
                    t_val,
                    source_text=orig_txt,
                    target_lang=target_lang,
                    target_lang_code=target_lang_code
                )
                if clean_val != t_val:
                    parsed_srt[i].setdefault("translations", {})[target_lang_code] = clean_val
                    if target_lang_code == primary_code:
                        parsed_srt[i]["translated"] = clean_val
                    translated_map[i] = clean_val
                    _n_sanitized += 1
        if _n_sanitized > 0:
            update_job(job_id, log=f"{episode_name}: dual-text sanitization guard cleaned {_n_sanitized} cue(s) with arrow/paired artifacts.")
        qc_stages["sanitization_guard"] = f"ok ({_n_sanitized} cleaned)"
    except Exception as e:
        qc_stages["sanitization_guard"] = f"failed: {e}"
        update_job(job_id, log=f"{episode_name}: dual-text sanitization guard error (non-critical): {e}")

    # Stage 1a2 — script guard
    if global_config.get("script_guard_enabled", True):
        try:
            from utils.script_guard import scrub_rows
            _n_script = scrub_rows(parsed_srt, target_lang_code, primary_code)
            if _n_script:
                update_job(job_id, log=f"{episode_name}: script guard fixed {_n_script} wrong-alphabet character(s).")
            qc_stages["script_guard"] = f"ok ({_n_script} fixed)"
        except Exception as e:
            qc_stages["script_guard"] = f"failed: {e}"
            update_job(job_id, log=f"{episode_name}: script guard failed (non-critical): {e}")
    else:
        qc_stages["script_guard"] = "skipped"

    # Stage 1a3 — Japanese names Greek tonos enforcement (known names only, and only in a Japanese work:
    # elsewhere the same words are ordinary Greek, utils/work_origin.py)
    is_greek = (target_lang or "").strip().lower() in ("greek", "el", "ελληνικά") or target_lang_code in ("el", "ell", "gre", "grk")
    if is_greek and is_japanese_work(project_meta):
        try:
            from utils.text_normalize import fix_japanese_name_greek_tonos
            _n_tonos = 0
            for i in range(len(parsed_srt)):
                t_val = parsed_srt[i].get("translations", {}).get(target_lang_code) or (parsed_srt[i].get("translated") if target_lang_code == primary_code else "")
                if t_val:
                    fixed_val = fix_japanese_name_greek_tonos(t_val)
                    if fixed_val != t_val:
                        parsed_srt[i].setdefault("translations", {})[target_lang_code] = fixed_val
                        if target_lang_code == primary_code:
                            parsed_srt[i]["translated"] = fixed_val
                        translated_map[i] = fixed_val
                        _n_tonos += 1
            if _n_tonos > 0:
                update_job(job_id, log=f"{episode_name}: Japanese name tonos normalizer adjusted {_n_tonos} cue(s).")
            qc_stages["tonos_guard"] = f"ok ({_n_tonos} adjusted)"
        except Exception as e:
            qc_stages["tonos_guard"] = f"failed: {e}"
            update_job(job_id, log=f"{episode_name}: Japanese name tonos normalizer failed (non-critical): {e}")
    else:
        qc_stages["tonos_guard"] = "skipped"

    # Stage 1a4 — the project glossary's own accents on single-word Greek names ("Ερέν" -> "Έρεν")
    if is_greek and global_config.get("glossary_enforce_enabled", True) and glossary.get("terms"):
        try:
            from utils.text_normalize import prepare_glossary_tonos, sync_glossary_greek_tonos

            def _glossary_tonos_changes() -> Dict[int, str]:
                prepared = prepare_glossary_tonos(glossary)
                changed: Dict[int, str] = {}
                for i, row in enumerate(parsed_srt):
                    t_val = (row.get("translations") or {}).get(target_lang_code) or (row.get("translated") if target_lang_code == primary_code else "")
                    if t_val:
                        synced_val = sync_glossary_greek_tonos(row.get("original") or "", t_val, glossary, "el", prepared=prepared)
                        if synced_val != t_val:
                            changed[i] = synced_val
                return changed

            _tonos_changes = await asyncio.to_thread(_glossary_tonos_changes)
            for i, _txt in _tonos_changes.items():
                parsed_srt[i].setdefault("translations", {})[target_lang_code] = _txt
                if target_lang_code == primary_code:
                    parsed_srt[i]["translated"] = _txt
                translated_map[i] = _txt
            if _tonos_changes:
                update_job(job_id, log=f"{episode_name}: glossary accents restored in {len(_tonos_changes)} cue(s).")
            qc_stages["glossary_tonos"] = f"ok ({len(_tonos_changes)} adjusted)"
        except Exception as e:
            qc_stages["glossary_tonos"] = f"failed: {e}"
            update_job(job_id, log=f"{episode_name}: glossary accent sync failed (non-critical): {e}")

    def _sync_dedup_followers(updated_indices: Optional[Iterable[int]] = None) -> int:
        """Fan out updated representative translations from parsed_srt to deduplicated followers."""
        if not dedup_plan.followers_by_rep:
            return 0
        rep_indices = (
            [i for i in dict.fromkeys(updated_indices) if i in dedup_plan.followers_by_rep]
            if updated_indices is not None
            else list(dedup_plan.followers_by_rep.keys())
        )
        synced = 0
        for rep_idx in rep_indices:
            if not (0 <= rep_idx < len(parsed_srt)):
                continue
            row = parsed_srt[rep_idx]
            rep_val = (row.get("translations") or {}).get(target_lang_code)
            if not rep_val and target_lang_code == primary_code:
                rep_val = row.get("translated") or ""
            if not rep_val or not str(rep_val).strip():
                continue
            translated_map[rep_idx] = rep_val
            synced += fan_out_row_translation(
                parsed_srt,
                rep_idx,
                rep_val,
                dedup_plan.followers_by_rep,
                target_code=target_lang_code,
                is_primary=(target_lang_code == primary_code),
                translated_map=translated_map,
            )
        return synced

    # Stage 1b+2 — validators
    if global_config.get("repair_pass_enabled", True):
        try:
            from utils.qc_funnel import validate_lines, run_repair_pass
            _overflow: List[Dict] = []
            _tickets = validate_lines(
                parsed_srt,
                target_lang_code,
                glossary=glossary,
                vocab=_glossary_vocab,
                primary_code=primary_code,
                translate_lyrics=translate_lyrics,
                skip_indices=_follower_set,
                overflow=_overflow,
            )
            if _follower_set:
                _tickets = [t for t in _tickets if t.get("index") not in _follower_set]
            if _overflow:   # those rows are flagged; so are the copies of them
                from utils.qc_funnel import reconcile_review_flags
                for _t in _overflow:
                    for _copy in dedup_plan.followers_by_rep.get(_t["index"], ()):
                        reconcile_review_flags(parsed_srt[_copy], residual_issues=_t["issues"])
                update_job(job_id, log=f"{episode_name}: {len(_overflow)} more line(s) with findings flagged for review (repair limit).")
            if _tickets:
                update_job(job_id, log=f"{episode_name}: validators ticketed {len(_tickets)} line(s); running one batched repair call...")
                from utils.model_resolver import resolve_model as _rm
                _repair_model = _rm("reconciliation", project_meta) or failover_state["cache_model"]
                _fixed = await run_repair_pass(
                    parsed_srt, _tickets, target_lang_code, target_lang,
                    primary_code, _repair_model, _auxiliary_rate_limiter(_repair_model),
                    glossary=glossary,
                    vocab=_glossary_vocab,
                    translate_lyrics=translate_lyrics,
                    **_auxiliary_cache_kwargs(_repair_model),
                )
                if _fixed > 0:
                    _sync_dedup_followers(t["index"] for t in _tickets)
                update_job(job_id, log=f"{episode_name}: repair pass fixed {_fixed}/{len(_tickets)} line(s).")
                qc_stages["repair"] = f"ok ({_fixed}/{len(_tickets)})"
            else:
                qc_stages["repair"] = "ok (0 tickets)"
        except DailyLimitExhausted as dle:
            if daily_limit_policy == "auto_fallback" and await _handle_daily_limit_failover(dle):
                try:
                    _fixed = await run_repair_pass(
                        parsed_srt, _tickets, target_lang_code, target_lang,
                        primary_code, failover_state["model_name"], failover_state["rate_limiter"],
                        glossary=glossary,
                        vocab=_glossary_vocab,
                        translate_lyrics=translate_lyrics,
                        **_auxiliary_cache_kwargs(failover_state["model_name"]),
                    )
                    if _fixed > 0:
                        _sync_dedup_followers(t["index"] for t in _tickets)
                    update_job(job_id, log=f"{episode_name}: repair pass fixed {_fixed}/{len(_tickets)} line(s).")
                    qc_stages["repair"] = f"ok ({_fixed}/{len(_tickets)})"
                except Exception as e:
                    qc_stages["repair"] = f"failed: {e}"
                    update_job(job_id, log=f"{episode_name}: repair pass failed (non-critical): {e}")
            else:
                raise
        except Exception as e:
            qc_stages["repair"] = f"failed: {e}"
            update_job(job_id, log=f"{episode_name}: repair pass failed (non-critical): {e}")
    else:
        qc_stages["repair"] = "skipped"

    if await _is_cancelled():
        return False

    # Intra-episode consistency reconciliation
    is_whole_episode_single_call = bool(use_whole_episode and scene_chunks_translated == 0)
    if global_config.get("intra_episode_reconcile_enabled", True):
        strict_audit = bool(global_config.get("intra_episode_reconcile_strict", False))
        if is_whole_episode_single_call and not strict_audit:
            update_job(
                job_id,
                log=f"{episode_name}: skipping intra-episode consistency ledger (whole-episode single-call run).",
            )
            qc_stages["consistency_ledger"] = "skipped (whole-episode single-call)"
        else:
            try:
                from utils.consistency import (
                    _select_ledger_candidates,
                    build_intra_episode_ledger,
                    extract_verified_glossary_terms,
                )
                reconcile_min_freq = global_config.get("reconcile_min_freq", 2)
                reconcile_max_terms = global_config.get("reconcile_max_terms", 15)
                excluded_terms = None if strict_audit else extract_verified_glossary_terms(project_meta)
                ledger_candidates = _select_ledger_candidates(
                    parsed_srt=parsed_srt,
                    reconcile_min_freq=reconcile_min_freq,
                    reconcile_max_terms=reconcile_max_terms,
                    excluded_terms=excluded_terms,
                )
                if not ledger_candidates:
                    update_job(
                        job_id,
                        log=f"{episode_name}: skipping intra-episode consistency ledger (no unverified repeated terms).",
                    )
                    qc_stages["consistency_ledger"] = "skipped (no unverified candidates)"
                else:
                    update_job(job_id, log=f"Running intra-episode consistency reconciliation for {episode_name}...")
                    drift_findings = await build_intra_episode_ledger(
                        project_name=project_name,
                        parsed_srt=parsed_srt,
                        target_lang_code=target_lang_code,
                        target_lang_name=target_lang,
                        reconcile_min_freq=reconcile_min_freq,
                        reconcile_max_terms=reconcile_max_terms,
                        reconcile_max_occurrences_per_term=global_config.get("reconcile_max_occurrences_per_term", 12),
                        reconcile_prompt_token_budget=global_config.get("reconcile_prompt_token_budget", 4000),
                        project_meta=project_meta,
                        exclude_glossary_terms=not strict_audit,
                        preselected_candidates=ledger_candidates,
                    )
                    if drift_findings:
                        total_minority = sum(len(d["minority_lines"]) for d in drift_findings)
                        max_reconcile = global_config.get("reconcile_max_lines", 30)
                        if total_minority <= max_reconcile:
                            update_job(job_id, log=f"Found {len(drift_findings)} drifting terms affecting {total_minority} line(s). Re-translating...")
                            _reconcile_model = resolve_model("reconciliation", project_meta)
                            retranslated_count = await _retranslate_minority_lines(
                                project_name=project_name,
                                parsed_srt=parsed_srt,
                                drift_findings=drift_findings,
                                target_lang_code=target_lang_code,
                                target_lang_name=target_lang,
                                job_id=job_id,
                                rate_limiter=_auxiliary_rate_limiter(_reconcile_model),
                                **_auxiliary_cache_kwargs(_reconcile_model),
                            )
                            if retranslated_count > 0:
                                _sync_dedup_followers(
                                    ml["index"]
                                    for d in drift_findings
                                    for ml in d.get("minority_lines", ())
                                    if isinstance(ml, dict) and "index" in ml
                                )
                                update_job(job_id, log=f"Reconciled {retranslated_count} lines successfully.")
                            qc_stages["consistency_ledger"] = f"ok ({len(drift_findings)} terms, {retranslated_count} reconciled)"
                        else:
                            update_job(job_id, log=f"Drift affects {total_minority} lines (exceeds cap of {max_reconcile}), skipping auto-reconciliation.")
                            qc_stages["consistency_ledger"] = f"ok (cap exceeded: {total_minority}>{max_reconcile})"
                    else:
                        update_job(job_id, log="No intra-episode consistency drift detected.")
                        qc_stages["consistency_ledger"] = "ok (0 drift)"
            except Exception as e:
                qc_stages["consistency_ledger"] = f"failed: {e}"
                update_job(job_id, log=f"Intra-episode reconciliation failed (non-critical): {e}")
    else:
        qc_stages["consistency_ledger"] = "skipped (disabled)"
        update_job(job_id, log=f"{episode_name}: skipping intra-episode consistency ledger (disabled in settings).")

    # Sampled judge reviewer
    _review_sample_pct = float(global_config.get("review_episode_sample_pct", 1.0) or 0.0)
    import hashlib as _qc_hashlib
    _ep_bucket = int(_qc_hashlib.sha256(f"{project_name}/{episode_name}".encode("utf-8")).hexdigest(), 16) % 10000
    _reviewer_sampled_in = _ep_bucket < _review_sample_pct * 10000

    if global_config.get("enable_reviewer", False) and not _reviewer_sampled_in:
        qc_stages["review"] = "skipped (not in sample)"
    if global_config.get("enable_reviewer", False) and _reviewer_sampled_in:
        try:
            from utils.review_pipeline import select_lines_for_review, run_review, apply_review_results

            review_max_pct = global_config.get("review_max_pct", 0.25)
            review_indices = select_lines_for_review(
                parsed_srt, glossary, max_review_pct=review_max_pct,
                target_lang_code=target_lang_code,
                primary_code=primary_code,
                translate_lyrics=translate_lyrics,
            )
            if _follower_set:
                review_indices = [idx for idx in review_indices if idx not in _follower_set]

            if review_indices:
                update_job(job_id, log=f"{episode_name}: Reviewing {len(review_indices)} flagged lines...")

                from utils.model_resolver import resolve_model
                review_model = resolve_model("review", project_meta)
                review_threshold = global_config.get("review_threshold", 0.70)

                review_results = await run_review(
                    parsed_srt,
                    review_indices,
                    glossary,
                    target_lang,
                    model_name=review_model,
                    retranslation_threshold=review_threshold,
                    target_lang_code=target_lang_code,
                    primary_code=primary_code,
                    **_auxiliary_cache_kwargs(review_model),
                )

                if review_results:
                    stats = await asyncio.to_thread(
                        apply_review_results,
                        parsed_srt,
                        review_results,
                        project=project_name,
                        episode=episode_name,
                        lang_code=target_lang_code,
                        primary_code=primary_code,
                        glossary=glossary,
                        requested_indices=review_indices,
                    )
                    if stats.get("retranslated", 0) > 0:
                        _sync_dedup_followers(review_indices)
                    update_job(
                        job_id,
                        log=f"{episode_name}: Review complete. "
                            f"{stats['retranslated']} corrected, "
                            f"{stats['flagged']} flagged for user review "
                            f"(out of {stats['total_issues']} issues found)",
                    )
                else:
                    update_job(job_id, log=f"{episode_name}: Review passed — no issues found.")
                qc_stages["review"] = "ok"
            else:
                update_job(job_id, log=f"{episode_name}: No lines selected for review (heuristic filter).")
                qc_stages["review"] = "ok (no candidates)"
        except Exception as e:
            qc_stages["review"] = f"failed: {e}"
            update_job(job_id, log=f"{episode_name}: Review failed (non-critical): {e}")

    if await _is_cancelled():
        return False

    metadata = await asyncio.to_thread(storage.load_episode_metadata, project_name, episode_name) or {}
    metadata["translated"] = True
    metadata["translation_status"] = "completed"
    metadata["last_translation_attempt"] = datetime.now().isoformat()
    metadata.pop("translation_failed", None)
    metadata.pop("translation_error", None)
    metadata["qc_stages"] = qc_stages
    try:
        from utils.cache_manager import compute_fingerprint as _bible_fp
        metadata["bible_fp"] = _bible_fp(glossary, (project_meta or {}).get("context_guide", ""), **style)
    except Exception:
        pass

    await asyncio.to_thread(storage.save_episode, project_name, episode_name, parsed_srt, metadata)

    if tm is not None:
        wb_res = await asyncio.to_thread(
            writeback_filtered_translations,
            parsed_srt,
            project_name=project_name,
            episode_name=episode_name,
            target_code=target_lang_code,
            is_primary=(target_lang_code == primary_code),
            config=global_config,
            disable_tm=disable_tm,
            tm=tm,
            tm_cls=TranslationMemory,
        )
        if wb_res.error:
            update_job(job_id, log=f"{episode_name}: TM storage failed (non-critical): {wb_res.error}")
        elif wb_res.candidate_count > 0:
            update_job(job_id, log=f"{episode_name}: Stored {wb_res.stored_count} common/duplicate lines in Translation Memory (filtered from {wb_res.total_cues} total lines)")
        else:
            update_job(job_id, log=f"{episode_name}: No common/duplicate lines to store in Translation Memory")

    # Record translated song lyrics to project metadata for reuse across episodes
    if translate_lyrics:
        try:
            from utils.ass_parser import record_song_lyrics_memory, merge_song_lyrics_memory
            is_primary_target = (target_lang_code == primary_code)
            if record_song_lyrics_memory(parsed_srt, project_meta, target_lang_code, is_primary=is_primary_target):
                recorded_lyrics_memory = copy.deepcopy(project_meta.get("song_lyrics_memory"))

                def _persist_song_lyrics_memory() -> None:
                    with storage.get_project_lock(project_name):
                        latest_pmeta = storage.load_project_metadata(project_name) or {}
                        merge_song_lyrics_memory(
                            latest_pmeta,
                            recorded_lyrics_memory,
                            lang_codes=[target_lang_code],
                            primary_lang_code=target_lang_code if is_primary_target else None,
                        )
                        storage.save_project_metadata(project_name, latest_pmeta)

                await asyncio.to_thread(_persist_song_lyrics_memory)
                update_job(job_id, log=f"{episode_name}: Updated song lyrics memory in project metadata.")
        except Exception as e:
            logger.warning(f"Failed to record song lyrics memory for {episode_name}: {e}")

    if global_config.get("episode_summaries_enabled", True):
        try:
            from utils.episode_summaries import EpisodeSummaryManager
            from adk_agents.operations import generate_episode_summary_adk

            try:
                stored_episode_count = len(await asyncio.to_thread(storage.list_episodes, project_name))
            except Exception:
                stored_episode_count = total_episodes

            if total_episodes <= 1 and stored_episode_count <= 1:
                update_job(
                    job_id,
                    log=f"{episode_name}: skipping episode summary (single-episode project; no cross-episode context needed).",
                )
                qc_stages["episode_summary"] = "skipped (single-episode project)"
            else:
                ep_summary_mgr = EpisodeSummaryManager(project_name)
                existing_summary = await asyncio.to_thread(ep_summary_mgr.get_summary, episode_name)
                if existing_summary and existing_summary.strip():
                    update_job(
                        job_id,
                        log=f"{episode_name}: skipping episode summary (reusing existing summary).",
                    )
                    qc_stages["episode_summary"] = "skipped (existing summary reused)"
                elif in_band_summary:
                    await asyncio.to_thread(ep_summary_mgr.save_summary, episode_name, in_band_summary)
                    update_job(job_id, log=f"{episode_name}: Summary captured in-band and stored for future context.")
                    qc_stages["episode_summary"] = "ok"
                else:
                    proj_meta = project_meta or await asyncio.to_thread(storage.load_project_metadata, project_name)
                    show_name = proj_meta.get("show_name", project_name) if proj_meta else project_name
                    from utils.model_resolver import resolve_model
                    summary_model = resolve_model("summary", proj_meta)

                    summary = await generate_episode_summary_adk(
                        parsed_srt,
                        episode_name,
                        show_name=show_name,
                        model_name=summary_model,
                    )

                    if summary:
                        await asyncio.to_thread(ep_summary_mgr.save_summary, episode_name, summary)
                        update_job(job_id, log=f"{episode_name}: Summary stored for future context.")
                        qc_stages["episode_summary"] = "ok"
                    else:
                        qc_stages["episode_summary"] = "ok (empty)"
        except Exception as e:
            qc_stages["episode_summary"] = f"failed: {e}"
            update_job(job_id, log=f"{episode_name}: Summary generation failed (non-critical): {e}")
    else:
        qc_stages["episode_summary"] = "skipped (disabled)"
        update_job(job_id, log=f"{episode_name}: skipping episode summary (disabled in settings).")

    try:
        metadata["qc_stages"] = qc_stages
        metadata_snapshot = copy.deepcopy(metadata)
        await asyncio.to_thread(
            storage.save_episode_metadata,
            project_name,
            episode_name,
            metadata_snapshot,
            update_stats=False,
            refresh_cache=False,
        )
    except Exception as e:
        logger.debug(f"{episode_name}: failed to persist post-summary qc_stages metadata: {e}")

    def _unlink_checkpoint() -> None:
        if checkpoint_path.exists():
            try:
                checkpoint_path.unlink()
            except Exception:
                pass

    await asyncio.to_thread(_unlink_checkpoint)

    if job_id and job_id in jobs:
        job_res = dict(jobs[job_id].result or {})
        job_res["in_band_terms_collected"] = in_band_terms_collected
        job_res["in_band_new_terms"] = in_band_new_terms
        update_job(job_id, result=job_res)

    try:
        import re as _tel_re
        from utils import telemetry as _telemetry

        def _parse_pair(stage_val: str, pat: str) -> tuple[int, int]:
            m = _tel_re.search(pat, str(stage_val or ""))
            return (int(m.group(1)), int(m.group(2))) if m else (0, 0)

        _rep_fixed, _rep_att = _parse_pair(qc_stages.get("repair"), r"(\d+)/(\d+)")
        _drift_terms, _lines_rec = _parse_pair(qc_stages.get("consistency_ledger"), r"(\d+)\s+terms?,\s*(\d+)\s+reconciled")
        _rev_corr, _rev_flag = _parse_pair(qc_stages.get("review"), r"(\d+)\s+corrected,\s*(\d+)\s+flagged")
        _needs_rev_final = sum(1 for _e in parsed_srt if isinstance(_e, dict) and _e.get("needs_review"))
        _translated_final = sum(
            1 for _e in parsed_srt
            if isinstance(_e, dict) and (
                (_e.get("translations") or {}).get(target_lang_code)
                or (_e.get("translated") if target_lang_code == primary_code else "")
            )
        )
        await asyncio.to_thread(
            _telemetry.record_episode_run,
            project=project_name,
            episode=episode_name,
            engine="api",
            model=str(active_model_var.get() or model_name or ""),
            line_count=len(parsed_srt),
            translated_lines=_translated_final,
            tm_prefilled_lines=int(locals().get("tm_exact_count") or 0),
            duration_sec=time.monotonic() - _telemetry_started_mono,
            started_iso=_telemetry_started_iso,
            repair_attempted=_rep_att,
            repair_fixed=_rep_fixed,
            drift_terms=_drift_terms,
            lines_reconciled=_lines_rec,
            review_corrected=_rev_corr,
            review_flagged=_rev_flag,
            needs_review_final=_needs_rev_final,
            qc_summary=qc_stages,
        )
    except Exception as e:
        logger.debug(f"{episode_name}: failed to record episode_runs telemetry: {e}")

    return True
