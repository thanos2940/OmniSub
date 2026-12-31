"""
Batch Translation, Targeted Retranslation, and Comparison Workflows.
"""

import asyncio
import inspect
import logging
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from utils import storage
from utils.executors import run_in_export_executor
from utils.language_codes import to_code
from utils.work_origin import is_japanese_work
from utils.translation_rules import resolve_style_preferences
from utils.translation_lookup import set_entry_translation
from utils.srt_parser import build_scene_ast, build_macro_chunks, get_scene_context_hint
from utils.llm_utils import strip_reasoning_blocks
from utils.cue_breaks import restore_cue_breaks
from utils.structured_output import parse_structured
from utils.rate_limiter import per_model_rate_limiter, active_model_var
from utils.translation_memory import (
    build_glossary_matcher,
    build_priority_glossary_block,
    filter_glossary_for_chunk,
)
from utils.character_profiles import CharacterProfileManager
from utils.jobs_manager import update_job, jobs

from adk_agents import (
    create_translation_pipeline,
)
from adk_agents.translator_agent import SYSTEM_GLOSSARY_LIMIT

from services.prompt_assembler import (
    assemble_episode_request,
    assemble_scene_request,
    compile_bible,
    speaker_hints_for,
)
from services.translation.atomic_runner import _translate_episode_atomic
from services.translation.cue_dedup import (
    fan_out_map,
    is_translatable_cue as _shared_is_translatable_cue,
    plan_episode_cues,
    resolve_translate_lyrics,
)
from services.translation.helpers import _pipeline_pause
from services.unit_finalizer import finalize_units, finalizer_options, flag_cue

logger = logging.getLogger(__name__)


def _is_translatable_cue(entry: Dict, translate_lyrics: bool = True) -> bool:
    """Return False for ASS passthrough, untranslatable text, or blank cues."""
    return _shared_is_translatable_cue(entry, translate_lyrics=translate_lyrics)


def _is_job_cancelled(job_id: str) -> bool:
    """Safely check whether the given job has been marked cancelled."""
    return bool(job_id and job_id in jobs and jobs[job_id].cancelled)


def _finalize_reply(
    rows: List[Dict],
    replies: Dict[int, str],
    target_code: str,
    target_lang: str,
    project_meta: Dict,
    global_config: Dict,
    glossary: Optional[Dict],
    vocab: Any,
) -> tuple[Dict[int, str], Dict[int, List[str]]]:
    """``finalize_units`` for retranslated rows (by row number), their speaker breaks put back first."""
    sources = {i: rows[i].get("original") or "" for i in replies}
    options = {**finalizer_options(project_meta, global_config, vocab), "glossary": glossary}
    restored = {i: restore_cue_breaks(text, sources[i]) for i, text in replies.items()}
    return finalize_units(sources, restored, target_code, target_lang, **options)


def _load_project_glossary_vocab(project_name: str, glossary: Optional[Dict]) -> Any:
    """Load project vocabulary once per job when glossary exceeds SYSTEM_GLOSSARY_LIMIT."""
    if len((glossary or {}).get("terms") or []) <= SYSTEM_GLOSSARY_LIMIT:
        return None
    try:
        from utils.glossary_judgment import project_vocabulary
        return project_vocabulary(project_name)
    except Exception:
        return None


def _build_priority_block(
    glossary: Optional[Dict],
    source_texts: List[str],
    vocab: Any,
    has_active_cache: bool,
    matcher: Any = None,
) -> str:
    """Build priority glossary block (reminder when cached, full when uncached) above SYSTEM_GLOSSARY_LIMIT."""
    if len((glossary or {}).get("terms") or []) <= SYSTEM_GLOSSARY_LIMIT:
        return ""
    filtered = filter_glossary_for_chunk(glossary, source_texts, vocab=vocab, matcher=matcher)
    if not filtered.get("terms"):
        return ""
    if has_active_cache:
        from utils.translation_memory import build_priority_glossary_reminder_block
        return build_priority_glossary_reminder_block(filtered)
    return build_priority_glossary_block(filtered)


async def _setup_retranslation_bible_and_cache(
    job_id: str,
    project_name: str,
    project_meta: Dict,
    target_lang: str,
    model_name: str,
    global_config: Dict,
    log_prefix: str,
) -> Tuple[Dict[str, Any], Callable[[Optional[str]], Any]]:
    """Compile the project bible once and optionally initialize explicit Gemini context caching."""
    resolved_meta = project_meta
    if project_name:
        db_meta = await asyncio.to_thread(storage.load_resolved_project_metadata, project_name)
        if db_meta:
            resolved_meta = db_meta

    use_context_cache = bool(global_config.get("context_cache_enabled", True))
    cache_state: Dict[str, Any] = {
        "context_cache_name": None,
        "project_meta": resolved_meta,
        "bible": None,
    }

    if use_context_cache:
        bible = await asyncio.to_thread(
            compile_bible,
            project_name,
            resolved_meta or {},
            model_name,
            target_language=target_lang,
            explicit_cache=True,
        )
        try:
            from utils.cache_manager import (
                _CACHE_METADATA_KEYS,
                get_or_create_cache_async,
            )
            from utils.work_origin import is_japanese_work

            japanese_work = is_japanese_work(resolved_meta)
            cache_meta_copy = dict(resolved_meta) if isinstance(resolved_meta, dict) else {}
            cache_info = await get_or_create_cache_async(
                cache_meta_copy,
                model_name,
                bible.system_instruction,
                target_language=target_lang,
                structured=bible.structured,
                japanese_work=japanese_work,
                ttl_seconds=global_config.get("context_cache_ttl_seconds"),
                project_name=project_name,
            )
            context_cache_name = None
            updated_cache_meta = None
            if isinstance(cache_info, tuple):
                context_cache_name = cache_info[0]
                if len(cache_info) > 1 and isinstance(cache_info[1], dict):
                    updated_cache_meta = cache_info[1]
            elif isinstance(cache_info, dict):
                context_cache_name = cache_info.get("name") or cache_info.get("context_cache_name")
                updated_cache_meta = cache_info
            else:
                context_cache_name = cache_info

            if updated_cache_meta is not None:
                if isinstance(cache_state["project_meta"], dict):
                    merged_meta = dict(cache_state["project_meta"])
                    for key in _CACHE_METADATA_KEYS:
                        if key in updated_cache_meta:
                            merged_meta[key] = updated_cache_meta[key]
                    cache_state["project_meta"] = merged_meta

            if context_cache_name:
                cache_state["context_cache_name"] = context_cache_name
                cache_state["bible"] = bible
                update_job(
                    job_id,
                    log=f"{log_prefix}: using Gemini context cache '{context_cache_name}' (model: {model_name})",
                )
            else:
                cache_state["bible"] = await asyncio.to_thread(
                    compile_bible,
                    project_name,
                    cache_state["project_meta"] or {},
                    model_name,
                    target_language=target_lang,
                    explicit_cache=False,
                )
        except Exception as ce:
            update_job(job_id, log=f"{log_prefix}: Context cache setup skipped ({ce}); translating directly.")
            cache_state["bible"] = await asyncio.to_thread(
                compile_bible,
                project_name,
                cache_state["project_meta"] or {},
                model_name,
                target_language=target_lang,
                explicit_cache=False,
            )
    else:
        cache_state["bible"] = await asyncio.to_thread(
            compile_bible,
            project_name,
            resolved_meta or {},
            model_name,
            target_language=target_lang,
            explicit_cache=False,
        )

    async def _handle_stale_cache(stale_name: Optional[str] = None) -> None:
        current_cache = cache_state["context_cache_name"]
        target_name = stale_name or current_cache
        if not current_cache and not target_name:
            return
        if stale_name and current_cache and current_cache != stale_name:
            return
        cache_state["context_cache_name"] = None
        cache_state["bible"] = await asyncio.to_thread(
            compile_bible,
            project_name,
            cache_state["project_meta"] or {},
            model_name,
            target_language=target_lang,
            explicit_cache=False,
        )
        update_job(
            job_id,
            log=f"{log_prefix}: context cache '{target_name}' expired or missing; falling back to uncached requests.",
        )
        try:
            from utils.cache_manager import (
                _make_slot_key,
                invalidate_cache_slot,
                persist_cache_metadata_async,
            )

            meta_ref = cache_state["project_meta"]
            if isinstance(meta_ref, dict):
                cache_structured = cache_state["bible"].structured
                invalidate_cache_slot(
                    meta_ref,
                    model_name,
                    target_language=target_lang,
                    structured=cache_structured,
                    stale_cache_name=target_name,
                )
                slot_key = _make_slot_key(model_name, target_lang, cache_structured)
                await persist_cache_metadata_async(project_name, meta_ref, slot_key=slot_key)
        except Exception as inv_err:
            logger.warning(f"{log_prefix}: Failed to persist invalidated cache slot: {inv_err}")

    return cache_state, _handle_stale_cache


async def _generate_retranslation_request(
    req: Any,
    *,
    model_name: str,
    cache_state: Dict[str, Any],
    on_cache_invalidated: Callable[[Optional[str]], Any],
    temperature: Optional[float],
    top_k: Optional[int],
    top_p: Optional[float],
    build_request: Optional[Callable[[], Any]] = None,
) -> str:
    """Issue a retranslation request through llm_factory.generate with stale-cache fallback."""
    from adk_agents import llm_factory

    if callable(req) and build_request is None:
        build_request = req
        req = build_request()
    elif req is None and build_request is not None:
        req = build_request()

    try:
        return await llm_factory.generate(
            model_name=model_name,
            prompt=req.prompt,
            system_instruction=req.system_instruction,
            temperature=temperature,
            top_k=top_k,
            top_p=top_p,
            response_schema=req.response_schema,
            cache_name=cache_state["context_cache_name"],
            request_rules=req.request_rules,
            role="translation",
            on_cache_invalidated=on_cache_invalidated,
        )
    except Exception as exc:
        from utils.gemini_models import is_stale_cache_error

        if cache_state["context_cache_name"] and is_stale_cache_error(exc):
            await on_cache_invalidated(cache_state["context_cache_name"])
            retry_req = build_request() if build_request is not None else req
            retry_system_instruction = (
                retry_req.system_instruction
                if build_request is not None
                else cache_state["bible"].system_instruction + (req.request_rules or "")
            )
            return await llm_factory.generate(
                model_name=model_name,
                prompt=retry_req.prompt,
                system_instruction=retry_system_instruction,
                temperature=temperature,
                top_k=top_k,
                top_p=top_p,
                response_schema=retry_req.response_schema,
                cache_name=None,
                request_rules=retry_req.request_rules,
                role="translation",
            )
        raise


def _merge_adjacent_scenes(scenes: List[Dict], max_lines: int) -> List[Dict]:
    """Merge contiguous scenes into combined chunks up to max_lines."""
    if not scenes:
        return []
    merged: List[Dict] = []
    for sc in scenes:
        lines = sc.get("lines", [])
        if (
            merged
            and merged[-1]["end_index"] == sc["start_index"]
            and len(merged[-1]["lines"]) + len(lines) <= max_lines
        ):
            merged[-1]["lines"] = list(merged[-1]["lines"]) + list(lines)
            merged[-1]["end_index"] = sc["end_index"]
        else:
            merged.append({
                "scene_id": len(merged) + 1,
                "start_index": sc["start_index"],
                "end_index": sc["end_index"],
                "lines": list(lines),
            })
    return merged


async def _process_batch_translation(
    job_id: str, project_name: str, episode_names: List[str], 
    model: str, enhance_glossary_flag: bool, is_simple_pipeline: bool = False,
    context_model: Optional[str] = None,
    glossary_model: Optional[str] = None,
    force: bool = False,
    live_cartographer: bool = False,
) -> None:
    """Process batch translation across multiple episodes with optional auto-pipeline steps."""
    update_job(job_id, status="running", progress=0.0, message="Starting translation...", log="Job started")
    try:
        def _load_resolved_meta() -> Optional[Dict]:
            return (
                storage.load_resolved_project_metadata(project_name)
                or storage.load_project_metadata(project_name)
            )

        metadata = await asyncio.to_thread(_load_resolved_meta)
        if not metadata:
            update_job(job_id, status="failed", message="Project not found")
            return

        from utils.model_resolver import resolve_model
        model = resolve_model("translation", metadata, model_override=model)
        active_model_var.set(model)

        glossary = metadata.get("glossary", {"terms": []})
        target_lang = metadata.get("target_language", "English")
        context_guide = metadata.get("context_guide", "")

        global_config = await asyncio.to_thread(storage.load_global_config)
        from utils.concurrency_controller import build_scene_semaphore
        semaphore = build_scene_semaphore(model, global_config=global_config)

        shared_agent = create_translation_pipeline(
            project_name=project_name,
            target_language=target_lang,
            glossary=glossary,
            context_guide=context_guide,
            cartographer_model=model,
            translator_model=model,
            skip_glossary_step=not live_cartographer,
            temperature=storage.get_project_setting(metadata, "temperature"),
            top_k=storage.get_project_setting(metadata, "top_k"),
            top_p=storage.get_project_setting(metadata, "top_p"),
            japanese_work=is_japanese_work(metadata),
            **resolve_style_preferences(metadata),
        )

        episode_names_snapshot = list(episode_names)

        def _filter_episodes_for_batch() -> Tuple[List[str], int]:
            valid: List[str] = []
            skipped = 0
            for ep_name in episode_names_snapshot:
                ep_meta = storage.load_episode_metadata(project_name, ep_name)
                if not force and storage.episode_has_target(ep_meta):
                    skipped += 1
                    continue
                valid.append(ep_name)
            return valid, skipped

        valid_episode_names, skipped_existing = await asyncio.to_thread(_filter_episodes_for_batch)

        if skipped_existing > 0:
            update_job(job_id, log=f"Skipped {skipped_existing} episode(s) that already have a {target_lang} subtitle.")
        
        episode_names = valid_episode_names
        total = len(episode_names)
        if total == 0:
            update_job(job_id, status="completed", message="All selected episodes already have translations.", progress=100.0)
            return

        if force:
            force_code = to_code(target_lang)

            def _reset_episode_for_force(ep_name: str) -> bool:
                try:
                    ep_data = storage.load_episode(project_name, ep_name)
                    saved = False
                    if ep_data and ep_data.get("data"):
                        for line in ep_data["data"]:
                            line.pop("translated", None)
                            trans = line.get("translations")
                            if isinstance(trans, dict):
                                trans.pop(force_code, None)
                            line.pop("from_tm", None)
                            line.pop("tm_user_edited", None)
                            line.pop("needs_review", None)
                            line.pop("review_issues", None)
                            line.pop("review_scores", None)
                        ep_meta = storage.load_episode_metadata(project_name, ep_name) or {}
                        ep_meta["translated"] = False
                        ep_meta["translation_status"] = "pending"
                        ep_meta.pop("translation_failed", None)
                        ep_meta.pop("translation_error", None)
                        storage.save_episode(
                            project_name,
                            ep_name,
                            ep_data["data"],
                            ep_meta,
                            update_stats=False,
                        )
                        saved = True
                    checkpoint_path = storage.episode_dir(project_name, ep_name) / "checkpoint.json"
                    if checkpoint_path.exists():
                        try:
                            checkpoint_path.unlink()
                        except Exception:
                            pass
                    return saved
                except Exception as e:
                    logger.warning(f"Failed to reset episode {ep_name} for force-translation: {e}")
                    return False

            reset_any = False
            for ep_name in episode_names:
                if _is_job_cancelled(job_id):
                    if reset_any:
                        try:
                            await asyncio.to_thread(storage.update_project_stats_on_change, project_name)
                        except Exception as e:
                            logger.warning(f"Failed to update project stats after cancelled force-reset: {e}")
                    update_job(job_id, status="cancelled", message="Cancelled by user")
                    return
                if await asyncio.to_thread(_reset_episode_for_force, ep_name):
                    reset_any = True

            if _is_job_cancelled(job_id):
                if reset_any:
                    try:
                        await asyncio.to_thread(storage.update_project_stats_on_change, project_name)
                    except Exception as e:
                        logger.warning(f"Failed to update project stats after cancelled force-reset: {e}")
                update_job(job_id, status="cancelled", message="Cancelled by user")
                return

            if reset_any:
                await asyncio.to_thread(storage.update_project_stats_on_change, project_name)

        # Delegate initial glossary/context guide setup to ensure_project_context
        if episode_names and (not glossary.get("terms") or is_simple_pipeline):
            if is_simple_pipeline:
                update_job(job_id, message="Step 1/2: Researching and creating context guide...", progress=5.0)
            from services.project_bootstrap import ensure_project_context
            new_glossary, new_guide = await ensure_project_context(
                project_name,
                episode_names[0],
                target_lang,
                want_context=is_simple_pipeline,
                log=lambda msg: update_job(job_id, log=msg),
            )
            if new_glossary != glossary or new_guide != context_guide:
                glossary = new_glossary
                context_guide = new_guide
                metadata = await asyncio.to_thread(_load_resolved_meta) or metadata
                shared_agent = create_translation_pipeline(
                    project_name=project_name,
                    target_language=target_lang,
                    glossary=glossary,
                    context_guide=context_guide,
                    cartographer_model=model,
                    translator_model=model,
                    skip_glossary_step=True if is_simple_pipeline else not live_cartographer,
                    temperature=storage.get_project_setting(metadata, "temperature"),
                    top_k=storage.get_project_setting(metadata, "top_k"),
                    top_p=storage.get_project_setting(metadata, "top_p"),
                    japanese_work=is_japanese_work(metadata),
                    **resolve_style_preferences(metadata),
                )

        if is_simple_pipeline:
            await _pipeline_pause(job_id, "context", "Context guide generated. Review before translation.")
            if _is_job_cancelled(job_id):
                update_job(job_id, status="cancelled", message="Cancelled by user")
                return

            metadata = await asyncio.to_thread(_load_resolved_meta) or metadata
            context_guide = metadata.get("context_guide", "")
            glossary = metadata.get("glossary", {"terms": []})
            
            shared_agent = create_translation_pipeline(
                project_name=project_name,
                target_language=target_lang,
                glossary=glossary,
                context_guide=context_guide,
                cartographer_model=model,
                translator_model=model,
                skip_glossary_step=True,
                temperature=storage.get_project_setting(metadata, "temperature"),
                top_k=storage.get_project_setting(metadata, "top_k"),
                top_p=storage.get_project_setting(metadata, "top_p"),
                japanese_work=is_japanese_work(metadata),
                **resolve_style_preferences(metadata),
            )
            update_job(job_id, message="Step 2/2: Translating episodes...", progress=10.0)

        for i, ep_name in enumerate(episode_names):
            if jobs[job_id].cancelled:
                update_job(job_id, status="cancelled", message="Cancelled by user")
                return

            progress_start = (i / total) * 100.0
            update_job(job_id, progress=progress_start, message=f"Translating episode {i+1}/{total}: {ep_name}")

            success = await _translate_episode_atomic(
                job_id=job_id,
                project_name=project_name,
                episode_name=ep_name,
                target_lang=target_lang,
                shared_agent=shared_agent,
                rate_limiter=per_model_rate_limiter.get_limiter(model),
                semaphore=semaphore,
                global_config=global_config,
                total_episodes=total,
                episode_idx=i,
                start_progress=progress_start,
                model_name=model,
            )

            if not success:
                update_job(job_id, status="failed", message=f"Failed translating {ep_name}")
                return

        update_job(
            job_id,
            status="completed",
            progress=100.0,
            message=f"Batch translation complete! Translated {total} episode(s).",
            result={
                "project_name": project_name,
                "translated_episodes": total,
                "episodes": episode_names
            }
        )
    except Exception as e:
        update_job(job_id, status="failed", message=f"Error: {str(e)}", log=str(e))


def _scan_targeted_retranslation_episodes(
    project_name: str,
    episode_names: List[str],
    pattern: re.Pattern,
    max_lines: int,
    translate_lyrics: bool = True,
) -> List[Tuple[str, List[Dict], List[Dict]]]:
    """Load and parse each episode once, returning (ep_name, parsed_srt, merged_scenes)."""
    affected_episodes: List[Tuple[str, List[Dict], List[Dict]]] = []
    for ep_name in episode_names:
        ep_data = storage.load_episode(project_name, ep_name)
        if not ep_data:
            continue

        parsed_srt = ep_data.get("data", [])
        if not any(
            line.get("translated")
            for line in parsed_srt
            if _is_translatable_cue(line, translate_lyrics=translate_lyrics)
        ):
            continue

        scenes = build_scene_ast(parsed_srt, gap_threshold_ms=3000, max_lines_per_scene=max_lines)
        affected_scenes = []
        for scene in scenes:
            translatable_lines = [
                line
                for line in scene.get("lines", [])
                if _is_translatable_cue(line, translate_lyrics=translate_lyrics)
            ]
            if not any(line.get("translated") for line in translatable_lines):
                continue
            scene_text = " ".join(line.get("original", "") for line in translatable_lines)
            if pattern.search(scene_text):
                affected_scenes.append(scene)

        if affected_scenes:
            merged_scenes = _merge_adjacent_scenes(affected_scenes, max_lines)
            affected_episodes.append((ep_name, parsed_srt, merged_scenes))
    return affected_episodes


async def _run_auto_export_fn(
    export_fn: Callable,
    project_name: str,
    episode_name: str,
    parsed_srt: List[Dict],
    ep_meta: Dict,
    *,
    force: bool = True,
) -> Any:
    """Invoke auto_export_fn on the bounded export executor when sync, or await when async."""
    if inspect.iscoroutinefunction(export_fn):
        return await export_fn(project_name, episode_name, parsed_srt, ep_meta, force=force)
    return await run_in_export_executor(
        export_fn,
        project_name,
        episode_name,
        parsed_srt,
        ep_meta,
        force=force,
    )


async def _process_targeted_retranslation(job_id: str, project_name: str, affected_terms: List[str], model: str) -> None:
    """Targeted retranslation of scenes containing edited glossary terms."""
    update_job(job_id, status="running", progress=0.0, message="Scanning for affected scenes...", log="Targeted retranslation started")
    global_config = await asyncio.to_thread(storage.load_global_config) or {}
    if not model:
        model = global_config.get("default_translation_model", "gemini-flash-lite-latest")
    active_model_var.set(model)
    try:
        metadata = await asyncio.to_thread(storage.load_effective_project_metadata, project_name)
        if not metadata:
            update_job(job_id, status="failed", message="Project not found")
            return

        target_lang = metadata.get("target_language", "English")
        target_lang_code = to_code(target_lang)
        translate_lyrics = resolve_translate_lyrics(metadata)

        episode_names = await asyncio.to_thread(storage.list_translated_episodes, project_name)
        if not episode_names:
            update_job(job_id, status="completed", progress=100.0, message="No episodes to process")
            return

        escaped_terms = [re.escape(term) for term in affected_terms if term.strip()]
        if not escaped_terms:
            update_job(job_id, status="completed", progress=100.0, message="No valid terms provided")
            return

        pattern = re.compile(r'\b(' + '|'.join(escaped_terms) + r')\b', re.IGNORECASE)

        from utils.concurrency_controller import build_scene_semaphore
        semaphore = build_scene_semaphore(model, global_config=global_config)

        from adk_agents.llm_factory import get_recommended_chunk_size
        configured_max = global_config.get("max_lines_per_scene", 450)
        max_lines = max(10, min(configured_max, get_recommended_chunk_size(model)))

        # Load and parse each episode once, caching parsed cues and merged affected scenes.
        affected_episodes = await asyncio.to_thread(
            _scan_targeted_retranslation_episodes,
            project_name,
            episode_names,
            pattern,
            max_lines,
            translate_lyrics,
        )

        total = len(affected_episodes)
        if total == 0:
            update_job(job_id, status="completed", progress=100.0, message="No episodes contain the affected terms")
            return

        episodes_to_retranslate = [ep_name for ep_name, _, _ in affected_episodes]
        update_job(job_id, log=f"Found {total} episode(s) with scenes affected by term changes: {', '.join(episodes_to_retranslate)}")

        cache_state, handle_stale_cache = await _setup_retranslation_bible_and_cache(
            job_id=job_id,
            project_name=project_name,
            project_meta=metadata,
            target_lang=target_lang,
            model_name=model,
            global_config=global_config,
            log_prefix=project_name,
        )
        glossary = cache_state["bible"].glossary
        glossary_vocab = _load_project_glossary_vocab(project_name, glossary)
        glossary_matcher = (
            build_glossary_matcher(glossary, vocab=glossary_vocab)
            if len((glossary or {}).get("terms") or []) > SYSTEM_GLOSSARY_LIMIT
            else None
        )

        temperature = storage.get_project_setting(metadata, "temperature")
        top_k = storage.get_project_setting(metadata, "top_k")
        top_p = storage.get_project_setting(metadata, "top_p")

        profile_mgr = CharacterProfileManager(project_name)
        profiles_enabled = global_config.get("character_profiles_enabled", True)

        total_scenes_retranslated = 0
        total_lines_updated = 0

        for ep_idx, (ep_name, parsed_srt, affected_scenes) in enumerate(affected_episodes):
            if _is_job_cancelled(job_id):
                update_job(job_id, status="cancelled", message="Cancelled by user")
                return

            try:
                from utils.telemetry import usage_ctx
                usage_ctx.set({"project": project_name, "episode": ep_name, "lane": "targeted"})
            except Exception:
                pass

            update_job(job_id, log=f"Episode {ep_name}: Retranslating {len(affected_scenes)} affected scene(s)...")

            replies: Dict[int, str] = {}
            followers_by_global: Dict[int, List[int]] = {}

            async def _retranslate_scene_task(scene: Dict):
                async with semaphore:
                    if _is_job_cancelled(job_id):
                        return

                    lines = scene.get("lines", [])
                    scene_dedup = plan_episode_cues(lines, translate_lyrics=translate_lyrics)
                    translatable_indices: List[int] = [
                        scene["start_index"] + local_i for local_i in scene_dedup.representatives
                    ]
                    source_texts: List[str] = [
                        lines[local_i].get("original", "") for local_i in scene_dedup.representatives
                    ]
                    followers_by_global.update({
                        scene["start_index"] + rep: [scene["start_index"] + f for f in flist]
                        for rep, flist in scene_dedup.followers_by_rep.items()
                    })
                    if not source_texts:
                        return

                    character_block = ""
                    if profiles_enabled:
                        try:
                            scene_profiles = profile_mgr.get_profiles_for_chunk(source_texts, glossary)
                            if scene_profiles:
                                character_block = profile_mgr.build_profile_context(scene_profiles)
                        except Exception:
                            pass

                    def _build_scene_req():
                        priority_block = _build_priority_block(
                            glossary,
                            source_texts,
                            glossary_vocab,
                            has_active_cache=bool(cache_state["context_cache_name"]),
                            matcher=glossary_matcher,
                        )
                        return assemble_scene_request(
                            cache_state["bible"],
                            source_texts,
                            translatable_indices,
                            priority_block=priority_block,
                            character_block=character_block,
                            speaker_hints=speaker_hints_for([parsed_srt[i] for i in translatable_indices]),
                            keep_speaker_breaks=True,
                        )

                    req = _build_scene_req()

                    resp_text = await _generate_retranslation_request(
                        req,
                        model_name=model,
                        cache_state=cache_state,
                        on_cache_invalidated=handle_stale_cache,
                        temperature=temperature,
                        top_k=top_k,
                        top_p=top_p,
                        build_request=_build_scene_req,
                    )
                    if _is_job_cancelled(job_id):
                        return

                    clean_resp = strip_reasoning_blocks(resp_text or "")
                    parsed_lines = parse_structured(
                        clean_resp,
                        expected_count=req.expected_count,
                        source_lines=source_texts,
                        target_lang=target_lang,
                        target_lang_code=target_lang_code,
                    )
                    if req.expected_count > 0 and len(parsed_lines) > req.expected_count:
                        logger.warning(
                            f"{ep_name}: line-count overflow "
                            f"(parsed {len(parsed_lines)}, expected {req.expected_count}); "
                            "preserving raw indices and ignoring out-of-range entries."
                        )

                    for item in parsed_lines:
                        llm_idx = item["index"] - 1
                        if 0 <= llm_idx < len(req.index_map):
                            global_idx = req.index_map[llm_idx]
                            if 0 <= global_idx < len(parsed_srt) and _is_translatable_cue(
                                parsed_srt[global_idx], translate_lyrics=translate_lyrics
                            ) and (item.get("text") or "").strip():
                                replies[global_idx] = item["text"]

            tasks = [_retranslate_scene_task(sc) for sc in affected_scenes]
            await asyncio.gather(*tasks)

            if _is_job_cancelled(job_id):
                update_job(job_id, status="cancelled", message="Cancelled by user")
                return

            finals, issues = await asyncio.to_thread(
                _finalize_reply, parsed_srt, replies, target_lang_code, target_lang,
                metadata, global_config, glossary, glossary_vocab,
            )
            for global_idx, new_text in finals.items():
                if not new_text.strip():
                    continue   # leaked prompt text: the line keeps what it had
                # A spoken line's copies are the same event on another ASS layer (plan_episode_cues), never the
                # same words at another moment. Repeated signs and lyrics were asked for once.
                for target_idx in [global_idx, *followers_by_global.get(global_idx, ())]:
                    if 0 <= target_idx < len(parsed_srt) and _is_translatable_cue(
                        parsed_srt[target_idx], translate_lyrics=translate_lyrics
                    ):
                        if parsed_srt[target_idx].get("translated") != new_text:
                            parsed_srt[target_idx]["translated"] = new_text
                            parsed_srt[target_idx].setdefault("translations", {})[target_lang_code] = new_text
                            parsed_srt[target_idx].pop("from_tm", None)
                            total_lines_updated += 1
                        flag_cue(parsed_srt[target_idx], issues.get(global_idx))

            total_scenes_retranslated += len(affected_scenes)

            metadata_ep = await asyncio.to_thread(storage.load_episode_metadata, project_name, ep_name) or {}
            await asyncio.to_thread(storage.save_episode, project_name, ep_name, parsed_srt, metadata_ep)
            from services.translation.export_formatter import auto_export_translated_subtitle
            await run_in_export_executor(auto_export_translated_subtitle, project_name, ep_name, parsed_srt, metadata_ep)

            try:
                from services.tm_policy import writeback_filtered_translations
                from utils.translation_memory import TranslationMemory
                wb_res = await asyncio.to_thread(
                    writeback_filtered_translations,
                    parsed_srt,
                    project_name=project_name,
                    episode_name=ep_name,
                    target_code=target_lang_code,
                    is_primary=True,
                    config=global_config,
                    tm_cls=TranslationMemory,
                )
                if wb_res.error:
                    update_job(job_id, log=f"{ep_name}: TM storage failed (non-critical): {wb_res.error}")
                elif wb_res.stored_count > 0:
                    update_job(job_id, log=f"{ep_name}: Updated {wb_res.stored_count} line(s) in Translation Memory.")
            except Exception as tm_err:
                logger.warning(f"{ep_name}: TM writeback after targeted retranslation failed (non-critical): {tm_err}")

            progress = ((ep_idx + 1) / total) * 100.0
            update_job(job_id, progress=progress, message=f"Processed {ep_idx+1}/{total} episodes")

        update_job(
            job_id,
            status="completed",
            progress=100.0,
            message=f"Targeted retranslation complete! Updated {total_lines_updated} line(s) across {total_scenes_retranslated} scene(s).",
            result={
                "project_name": project_name,
                "episodes_affected": episodes_to_retranslate,
                "scenes_updated": total_scenes_retranslated,
                "lines_updated": total_lines_updated
            }
        )
    except Exception as e:
        update_job(job_id, status="failed", message=f"Error in targeted retranslation: {str(e)}", log=str(e))


async def _process_retranslation_for_comparison(
    job_id: str,
    project_name: str,
    episode_name: str,
    target_lang: str,
    model_name: str,
    comparison_key: str,
    *,
    apply_in_place: bool = False,
    auto_export_fn: Optional[Callable] = None,
) -> None:
    """Retranslates an episode to a comparison key for side-by-side evaluation.

    When ``apply_in_place=True`` (used by ``batch_ops``), also updates the active
    translation fields with 1-click revert metadata and invokes ``auto_export_fn``.
    """
    update_job(job_id, status="running", progress=0.0, message="Starting comparison translation...", log="Comparison translation started")
    active_model_var.set(model_name)
    try:
        from utils.telemetry import usage_ctx
        usage_ctx.set({"project": project_name, "episode": episode_name, "lane": "comparison"})
    except Exception:
        pass
    try:
        project_meta = await asyncio.to_thread(storage.load_effective_project_metadata, project_name)
        if not project_meta:
            update_job(job_id, status="failed", message="Project not found")
            return

        episode_data = await asyncio.to_thread(storage.load_episode, project_name, episode_name)
        if not episode_data:
            update_job(job_id, status="failed", message=f"Episode {episode_name} not found")
            return

        parsed_srt = episode_data["data"]
        target_lang_code = to_code(target_lang)
        global_config = await asyncio.to_thread(storage.load_global_config) or {}
        from utils.concurrency_controller import build_scene_semaphore
        semaphore = build_scene_semaphore(model_name, global_config=global_config)

        cache_state, handle_stale_cache = await _setup_retranslation_bible_and_cache(
            job_id=job_id,
            project_name=project_name,
            project_meta=project_meta,
            target_lang=target_lang,
            model_name=model_name,
            global_config=global_config,
            log_prefix=episode_name,
        )
        glossary = cache_state["bible"].glossary
        glossary_vocab = _load_project_glossary_vocab(project_name, glossary)
        glossary_matcher = (
            build_glossary_matcher(glossary, vocab=glossary_vocab)
            if len((glossary or {}).get("terms") or []) > SYSTEM_GLOSSARY_LIMIT
            else None
        )

        temperature = storage.get_project_setting(project_meta, "temperature")
        top_k = storage.get_project_setting(project_meta, "top_k")
        top_p = storage.get_project_setting(project_meta, "top_p")

        profile_mgr = CharacterProfileManager(project_name)
        profiles_enabled = global_config.get("character_profiles_enabled", True)

        translate_lyrics = resolve_translate_lyrics(project_meta)
        dedup_plan = plan_episode_cues(parsed_srt, translate_lyrics=translate_lyrics)
        translatable_indices = dedup_plan.representatives
        episode_mode = global_config.get("episode_request_mode", "auto")
        whole_cap = global_config.get("whole_episode_max_cues", 1200)
        use_whole_episode = (
            episode_mode != "scenes"
            and len(translatable_indices) > 0
            and (episode_mode == "whole" or len(translatable_indices) <= whole_cap)
        )

        translated_map: Dict[int, str] = {}

        if use_whole_episode:
            if _is_job_cancelled(job_id):
                update_job(job_id, status="cancelled", message="Cancelled by user")
                return

            whole_lines = [parsed_srt[i] for i in translatable_indices]
            whole_sources = [line.get("original", "") for line in whole_lines]

            character_block = ""
            if profiles_enabled:
                try:
                    whole_profiles = profile_mgr.get_profiles_for_chunk(whole_sources, glossary)
                    if whole_profiles:
                        character_block = profile_mgr.build_profile_context(whole_profiles)
                except Exception:
                    pass

            def _build_episode_req():
                priority_block = _build_priority_block(
                    glossary,
                    whole_sources,
                    glossary_vocab,
                    has_active_cache=bool(cache_state["context_cache_name"]),
                    matcher=glossary_matcher,
                )
                return assemble_episode_request(
                    cache_state["bible"],
                    whole_lines,
                    translatable_indices,
                    character_context=character_block,
                    priority_glossary=priority_block,
                    collect_new_terms=False,
                    keep_speaker_breaks=True,
                )

            req = _build_episode_req()

            resp_text = await _generate_retranslation_request(
                req,
                model_name=model_name,
                cache_state=cache_state,
                on_cache_invalidated=handle_stale_cache,
                temperature=temperature,
                top_k=top_k,
                top_p=top_p,
                build_request=_build_episode_req,
            )

            if _is_job_cancelled(job_id):
                update_job(job_id, status="cancelled", message="Cancelled by user")
                return

            clean_resp = strip_reasoning_blocks(resp_text or "")
            parsed_lines = parse_structured(
                clean_resp,
                expected_count=req.expected_count,
                source_lines=whole_sources,
                target_lang=target_lang,
                target_lang_code=target_lang_code,
            )
            if req.expected_count > 0 and len(parsed_lines) > req.expected_count:
                logger.warning(
                    f"{episode_name}: line-count overflow "
                    f"(parsed {len(parsed_lines)}, expected {req.expected_count}); "
                    "preserving raw indices and ignoring out-of-range entries."
                )
            if req.verify_echo:
                from utils.alignment_audit import filter_by_source_echo
                parsed_lines, _ = filter_by_source_echo(parsed_lines, whole_sources)

            for item in parsed_lines:
                llm_idx = item["index"] - 1
                if 0 <= llm_idx < len(req.index_map):
                    global_idx = req.index_map[llm_idx]
                    new_text = item.get("text") or ""
                    if not new_text.strip():
                        continue
                    if 0 <= global_idx < len(parsed_srt) and _is_translatable_cue(
                        parsed_srt[global_idx], translate_lyrics=translate_lyrics
                    ):
                        translated_map[global_idx] = new_text
        else:
            from adk_agents.llm_factory import get_recommended_chunk_size
            configured_max = global_config.get("max_lines_per_scene", 450)
            max_lines = max(10, min(configured_max, get_recommended_chunk_size(model_name)))
            use_macro = global_config.get("macro_chunking", True)
            rep_cues = [parsed_srt[i] for i in translatable_indices]
            if not rep_cues:
                scenes = []
            elif use_macro and max_lines >= 100:
                scenes = await asyncio.to_thread(
                    build_macro_chunks,
                    rep_cues,
                    max_lines_per_chunk=max_lines,
                    gap_threshold_ms=3000,
                )
            else:
                scenes = await asyncio.to_thread(
                    build_scene_ast,
                    rep_cues,
                    gap_threshold_ms=3000,
                    max_lines_per_scene=max_lines,
                )

            async def _translate_scene_task(scene: Dict, prev_lines: Optional[List[Dict]] = None):
                async with semaphore:
                    if _is_job_cancelled(job_id):
                        return

                    lines = scene.get("lines", [])
                    start_idx = scene["start_index"]
                    scene_translatable_indices: List[int] = []
                    source_texts: List[str] = []
                    for j, line in enumerate(lines):
                        rep_pos = start_idx + j
                        if not (0 <= rep_pos < len(translatable_indices)):
                            continue
                        global_idx = translatable_indices[rep_pos]
                        scene_translatable_indices.append(global_idx)
                        source_texts.append(parsed_srt[global_idx].get("original", ""))
                    if not source_texts:
                        return

                    context_hint = get_scene_context_hint(prev_lines) if prev_lines else ""

                    character_block = ""
                    if profiles_enabled:
                        try:
                            scene_profiles = profile_mgr.get_profiles_for_chunk(source_texts, glossary)
                            if scene_profiles:
                                character_block = profile_mgr.build_profile_context(scene_profiles)
                        except Exception:
                            pass

                    def _build_cmp_scene_req():
                        priority_block = _build_priority_block(
                            glossary,
                            source_texts,
                            glossary_vocab,
                            has_active_cache=bool(cache_state["context_cache_name"]),
                            matcher=glossary_matcher,
                        )
                        return assemble_scene_request(
                            cache_state["bible"],
                            source_texts,
                            scene_translatable_indices,
                            context_hint=context_hint,
                            priority_block=priority_block,
                            character_block=character_block,
                            speaker_hints=speaker_hints_for([parsed_srt[i] for i in scene_translatable_indices]),
                            keep_speaker_breaks=True,
                        )

                    req = _build_cmp_scene_req()

                    resp_text = await _generate_retranslation_request(
                        req,
                        model_name=model_name,
                        cache_state=cache_state,
                        on_cache_invalidated=handle_stale_cache,
                        temperature=temperature,
                        top_k=top_k,
                        top_p=top_p,
                        build_request=_build_cmp_scene_req,
                    )
                    if _is_job_cancelled(job_id):
                        return

                    clean_resp = strip_reasoning_blocks(resp_text or "")
                    parsed_lines = parse_structured(
                        clean_resp,
                        expected_count=req.expected_count,
                        source_lines=source_texts,
                        target_lang=target_lang,
                        target_lang_code=target_lang_code,
                    )
                    if req.expected_count > 0 and len(parsed_lines) > req.expected_count:
                        logger.warning(
                            f"{episode_name}: line-count overflow "
                            f"(parsed {len(parsed_lines)}, expected {req.expected_count}); "
                            "preserving raw indices and ignoring out-of-range entries."
                        )

                    for item in parsed_lines:
                        llm_idx = item["index"] - 1
                        if 0 <= llm_idx < len(req.index_map):
                            global_idx = req.index_map[llm_idx]
                            new_text = item.get("text") or ""
                            if not new_text.strip():
                                continue
                            if 0 <= global_idx < len(parsed_srt) and _is_translatable_cue(
                                parsed_srt[global_idx], translate_lyrics=translate_lyrics
                            ):
                                translated_map[global_idx] = new_text

            tasks = []
            for i, sc in enumerate(scenes):
                prev = scenes[i - 1]["lines"] if i > 0 else None
                tasks.append(_translate_scene_task(sc, prev))

            if tasks:
                await asyncio.gather(*tasks)

            if _is_job_cancelled(job_id):
                update_job(job_id, status="cancelled", message="Cancelled by user")
                return

        translated_map, line_issues = await asyncio.to_thread(
            _finalize_reply, parsed_srt, translated_map, target_lang_code, target_lang,
            project_meta, global_config, glossary, glossary_vocab,
        )
        fan_out_map(translated_map, dedup_plan.followers_by_rep)
        for rep, found in list(line_issues.items()):
            for copy_idx in dedup_plan.followers_by_rep.get(rep, ()):
                line_issues.setdefault(copy_idx, found)

        primary_code = to_code(project_meta.get("target_language") or "Greek")
        if apply_in_place:
            for idx in dedup_plan.passthrough_indices:
                if 0 <= idx < len(parsed_srt):
                    entry = parsed_srt[idx]
                    orig_text = entry.get("original", "")
                    set_entry_translation(
                        entry,
                        orig_text,
                        target_lang_code=target_lang_code,
                        primary_lang_code=primary_code,
                    )
        for idx, new_text in translated_map.items():
            if not new_text or not new_text.strip():
                continue
            if 0 <= idx < len(parsed_srt) and _is_translatable_cue(
                parsed_srt[idx], translate_lyrics=translate_lyrics
            ):
                entry = parsed_srt[idx]
                comparisons = entry.get("comparisons")
                if not isinstance(comparisons, dict):
                    comparisons = {}
                    entry["comparisons"] = comparisons
                comparisons[comparison_key] = new_text

                if apply_in_place:
                    # Only the primary language owns `translated` / `previous_translated`;
                    # a secondary-language retranslation writes its own translations slot.
                    if target_lang_code == primary_code:
                        old_translated = entry.get("translated", "")
                        if old_translated and old_translated != new_text:
                            entry["previous_translated"] = old_translated
                    set_entry_translation(
                        entry,
                        new_text,
                        target_lang_code=target_lang_code,
                        primary_lang_code=primary_code,
                    )
                    entry["retranslated_text"] = new_text
                    flag_cue(entry, line_issues.get(idx))

        ep_meta = await asyncio.to_thread(storage.load_episode_metadata, project_name, episode_name) or {}
        if apply_in_place:
            ep_meta["translated"] = True
            ep_meta["translation_status"] = "completed"
            ep_meta["last_translated_at"] = datetime.now(timezone.utc).isoformat()
        await asyncio.to_thread(storage.save_episode, project_name, episode_name, parsed_srt, ep_meta)

        if apply_in_place and auto_export_fn is not None:
            try:
                await _run_auto_export_fn(auto_export_fn, project_name, episode_name, parsed_srt, ep_meta, force=True)
            except Exception as export_err:
                logger.warning(f"Failed to auto-export after retranslation: {export_err}")

        update_job(
            job_id,
            status="completed",
            progress=100.0,
            message=f"Comparison translation complete for {episode_name} ({comparison_key})",
            result={
                "project_name": project_name,
                "episode_name": episode_name,
                "comparison_key": comparison_key,
                "model_name": model_name
            }
        )
    except Exception as e:
        update_job(job_id, status="failed", message=f"Error in comparison translation: {str(e)}", log=str(e))
