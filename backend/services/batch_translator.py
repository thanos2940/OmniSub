"""
Batch API backlog drainer (v2 plan, D3) — opt-in, guarded, quality-parity.

When ``batch_api_enabled``, periodically claims a window of BACKLOG queue items,
plans each episode through the same ``PromptAssembler`` the live lane uses (full
system instruction: glossary, context guide, formatting rules, structured schema),
chunks per the model-aware scene budget, and submits all scene requests as one
Gemini batch job (50% price, separate quotas). On completion the scenes are
reassembled, gap lines are flagged ``needs_review`` (never silently exported as
source language), and the target .srt is written.

Correlation: the Gemini inline batch API returns responses **index-aligned** to the
submitted requests (``InlinedResponse`` carries no echo key), so responses map back
by order; a count mismatch re-pends everything rather than risking misattribution.

The atomic claim means the normal worker never double-processes; on any failure the
items are re-pended so the normal worker still drains them — enabling batch can never
strand the backlog.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Dict, List, Optional

from utils.translation_queue import TranslationQueue
from utils import storage
from utils.language_codes import to_code
from utils.srt_parser import (
    build_scene_ast,
    build_macro_chunks,
    get_boundary_context_hint,
    get_boundary_lookahead_hint,
)
from utils.structured_output import parse_structured, parse_new_terms
from utils.model_resolver import resolve_model
from utils.translation_memory import (
    TranslationMemory as _BaseTranslationMemory,
    sample_lines_for_few_shot,
)
from adk_agents.llm_factory import get_recommended_chunk_size, resolve_thinking_budget
from services.prompt_assembler import (
    compile_bible,
    assemble_episode_request,
    assemble_scene_request,
    TranslationRequest,
)
from services.tm_policy import (
    prefill_exact_matches,
    writeback_batch_translations,
    writeback_filtered_translations,
)
from services.translation.cue_dedup import (
    fan_out_row_translation,
    is_passthrough_cue,
    plan_episode_cues,
    resolve_translate_lyrics,
)

logger = logging.getLogger(__name__)


class _WindowContext:
    """Window-scoped cache and deferred writeback collector for one ``run_once`` pass.

    Discarded when ``run_once`` returns so metadata, glossary, or bible edits
    take effect on the next run.
    """
    __slots__ = ("project_meta", "tms", "vocabularies", "glossary_matchers", "bibles", "completed_plans")

    def __init__(self):
        self.project_meta: Dict[str, Dict] = {}
        self.tms: Dict[tuple, object] = {}               # (project, target_code) -> TranslationMemory
        self.vocabularies: Dict[str, object] = {}        # project -> vocab (may be None)
        self.glossary_matchers: Dict[str, object] = {}   # project -> Matcher (may be None)
        self.bibles: Dict[tuple, object] = {}            # (project, target_code, model) -> Bible
        self.completed_plans: List["_ItemPlan"] = []


class _ItemPlan:
    """Per-episode reassembly state."""
    __slots__ = ("item", "rows", "target_code", "target_name", "is_primary", "n_scenes",
                 "scenes_applied", "bible_fp", "model", "tm", "tm_enabled",
                 "followers_by_rep")

    def __init__(self, item, rows, target_code, is_primary, n_scenes, bible_fp="", model="",
                 tm=None, tm_enabled=True, followers_by_rep=None, target_name=""):
        self.item = item
        self.rows = rows
        self.target_code = target_code
        self.target_name = target_name
        self.is_primary = is_primary
        self.n_scenes = n_scenes
        self.scenes_applied = 0
        self.bible_fp = bible_fp
        self.model = model
        self.tm = tm
        self.tm_enabled = tm_enabled
        self.followers_by_rep = followers_by_rep or {}


def _has_translation(row: Dict, target_code: str, is_primary: bool) -> bool:
    """Return True if the row already has a non-empty translation for target_code."""
    tgt = (row.get("translations") or {}).get(target_code)
    if not str(tgt or "").strip() and is_primary:
        tgt = row.get("translated")
    return bool(str(tgt or "").strip())


class BatchTranslator:
    def __init__(self):
        self.queue = TranslationQueue()
        self._window_ctx: Optional[_WindowContext] = None

    # -- planning -----------------------------------------------------------

    def _plan_item(self, item: Dict, config: Dict):
        """Build the per-scene requests + reassembly plan for one queue item.

        Returns ``(plan, [TranslationRequest])`` or ``(None, [])`` if the episode
        can't be loaded (caller re-pends).
        """
        project, episode = item["project_name"], item["episode_name"]
        data = storage.load_episode(project, episode)
        if not data or not data.get("data"):
            return None, []
        rows = data["data"]

        ctx = self._window_ctx
        if ctx is not None and project in ctx.project_meta:
            proj_meta = ctx.project_meta[project]
        else:
            proj_meta = storage.load_project_metadata(project) or {}
            if ctx is not None:
                ctx.project_meta[project] = proj_meta

        import json
        options = {}
        if item.get("options"):
            try:
                options = json.loads(item["options"])
            except Exception:
                options = {}

        # Target language (honor the item's lang for multi-language projects).
        req_lang = item.get("lang") or ""
        primary_code = to_code(proj_meta.get("target_language", "Greek"))
        is_primary = (req_lang == "" or req_lang == primary_code)
        target_code = primary_code if is_primary else req_lang
        target_name = options.get("target_language_name") or proj_meta.get("target_language", "Greek")

        model = options.get("model") or resolve_model("translation", proj_meta) \
            or config.get("default_translation_model", "gemini-flash-lite-latest")

        bible_key = (project, target_code, model)
        if ctx is not None and bible_key in ctx.bibles:
            bible = ctx.bibles[bible_key]
        else:
            bible = compile_bible(
                project, proj_meta, model, target_language=target_name, explicit_cache=False
            )
            if ctx is not None:
                ctx.bibles[bible_key] = bible

        # ASS/SSA passthrough events (karaoke timing, vector drawings), disabled song
        # lyrics, and untranslatable text (filler, symbol-only, single-letter ASCII signs)
        # are never translated. Seed their raw text as the "translation" — same as the
        # live worker — so gap detection doesn't flag them and the editor/export stay consistent.
        translate_lyrics = resolve_translate_lyrics(proj_meta)
        for r in rows:
            if is_passthrough_cue(r, translate_lyrics=translate_lyrics):
                if is_primary:
                    r["translated"] = r.get("original", "")
                r.setdefault("translations", {})[target_code] = r.get("original", "")

        # TranslationMemory exact-match pre-filling (shared lane policy).
        tm_key = (project, target_code)
        cached_tm = ctx.tms.get(tm_key) if ctx is not None else None
        prefill_res = prefill_exact_matches(
            rows,
            project_name=project,
            target_code=target_code,
            is_primary=is_primary,
            config=config,
            disable_tm=bool(options.get("disable_tm", False)),
            tm=cached_tm,
            episode_name=episode,
        )
        tm_enabled = prefill_res.enabled
        tm = prefill_res.tm
        if ctx is not None and tm is not None and tm_key not in ctx.tms:
            ctx.tms[tm_key] = tm
        if prefill_res.error:
            logger.warning(f"Batch: TM exact match check failed for {project}/{episode}: {prefill_res.error}")
        elif prefill_res.count > 0:
            logger.info(
                f"Batch: {project}/{episode}: pre-filled {prefill_res.count} exact match(es) "
                "from Translation Memory."
            )

        # Pre-fill recurring OP/ED song lyrics from project lyrics memory (parity with live runner).
        if translate_lyrics:
            try:
                from utils.ass_parser import apply_song_lyrics_memory
                lyrics_filled = apply_song_lyrics_memory(rows, proj_meta, target_code, is_primary=is_primary)
                if lyrics_filled > 0:
                    logger.info(
                        f"Batch: {project}/{episode}: pre-filled {lyrics_filled} song lyric line(s) "
                        "from lyrics memory."
                    )
            except Exception as e:
                logger.warning(f"Batch: failed to apply song lyrics memory for {project}/{episode}: {e}")

        from utils.translation_memory import (
            build_glossary_matcher,
            build_priority_glossary_block,
            filter_glossary_for_chunk,
        )
        tm_sim_threshold = float(config.get("tm_similarity_threshold", 0.80))
        tm_exact_threshold = float(config.get("tm_exact_match_threshold", 0.95))

        already_filled = {
            idx for idx, row in enumerate(rows)
            if _has_translation(row, target_code, is_primary)
        }
        dedup_plan = plan_episode_cues(
            rows,
            skip_indices=already_filled,
            translate_lyrics=translate_lyrics,
        )
        for idx in dedup_plan.passthrough_indices:
            orig_text = rows[idx].get("original", "")
            if is_primary:
                rows[idx]["translated"] = orig_text
            rows[idx].setdefault("translations", {})[target_code] = orig_text
        untranslated_indices: List[int] = dedup_plan.representatives

        # Whole-episode single-call planning vs macro-chunk / scene planning (parity with live worker).
        episode_mode = config.get("episode_request_mode", "auto")
        raw_whole_cap = config.get("whole_episode_max_cues", 1200)
        whole_cap = 1200 if raw_whole_cap is None else int(raw_whole_cap)
        use_whole_episode = (
            episode_mode != "scenes"
            and len(untranslated_indices) > 0
            and (episode_mode == "whole" or len(untranslated_indices) <= whole_cap)
        )

        # Episode-level TM semantic prefetch (one tm.search call per episode).
        # Whole-episode mode keeps at most 5 few-shot examples, so cap its query sample
        # deterministically; scene mode keeps full coverage for per-chunk lookups.
        # Fall back to tm.build_few_shot_block only if a mock object lacks `search`.
        episode_tm_search_results: Dict[int, List[Dict]] = {}
        tm_has_search = tm is not None and callable(getattr(tm, "search", None))
        if tm_has_search and untranslated_indices:
            try:
                tm_search_indices = (
                    sample_lines_for_few_shot(untranslated_indices)
                    if use_whole_episode
                    else untranslated_indices
                )
                untranslated_sources = [rows[i].get("original", "") for i in tm_search_indices]
                raw_tm_hits = tm.search(
                    untranslated_sources,
                    top_k=2,
                    similarity_threshold=tm_sim_threshold,
                )
                for local_i, matches in (raw_tm_hits or {}).items():
                    if 0 <= local_i < len(tm_search_indices):
                        episode_tm_search_results[tm_search_indices[local_i]] = matches
            except Exception as e:
                logger.warning(f"Batch: TM episode-level search failed for {project}/{episode}: {e}")

        def _build_chunk_few_shot(chunk_indices: List[int], chunk_sources: List[str]) -> str:
            if tm is None:
                return ""
            if tm_has_search:
                chunk_hits = {
                    g: episode_tm_search_results[g]
                    for g in chunk_indices
                    if g in episode_tm_search_results
                }
                if not chunk_hits:
                    return ""
                formatter = getattr(tm, "format_few_shot_block", _BaseTranslationMemory.format_few_shot_block)
                return formatter(
                    chunk_hits,
                    target_language=target_name,
                    max_examples=5,
                    exact_threshold=tm_exact_threshold,
                    reused_indices=set(),
                )
            try:
                return tm.build_few_shot_block(
                    chunk_sources,
                    target_language=target_name,
                    max_examples=5,
                    similarity_threshold=tm_sim_threshold,
                    exact_threshold=tm_exact_threshold,
                    reused_indices=set(),
                )
            except Exception as e:
                logger.warning(f"Batch: TM few-shot lookup failed for {project}/{episode}: {e}")
                return ""

        glossary_vocab = None
        glossary_matcher = None
        if not bible.glossary_in_system and (bible.glossary or {}).get("terms"):
            if ctx is not None and project in ctx.vocabularies:
                glossary_vocab = ctx.vocabularies[project]
            else:
                try:
                    from utils.glossary_judgment import project_vocabulary
                    glossary_vocab = project_vocabulary(bible.project_name)
                except Exception:
                    glossary_vocab = None
                if ctx is not None:
                    ctx.vocabularies[project] = glossary_vocab
            if ctx is not None and project in ctx.glossary_matchers:
                glossary_matcher = ctx.glossary_matchers[project]
            else:
                glossary_matcher = build_glossary_matcher(bible.glossary, vocab=glossary_vocab)
                if ctx is not None:
                    ctx.glossary_matchers[project] = glossary_matcher

        reqs: List[TranslationRequest] = []
        if use_whole_episode:
            whole_lines = [rows[i] for i in untranslated_indices]
            whole_sources = [rows[i].get("original", "") for i in untranslated_indices]
            few_shot_block = _build_chunk_few_shot(untranslated_indices, whole_sources)
            priority_block = ""
            if not bible.glossary_in_system:
                filtered = filter_glossary_for_chunk(
                    bible.glossary,
                    whole_sources,
                    vocab=glossary_vocab,
                    matcher=glossary_matcher,
                )
                if filtered.get("terms"):
                    priority_block = build_priority_glossary_block(filtered)
            collect_terms = bool(config.get("new_terms_suggest_enabled", True))
            reqs.append(assemble_episode_request(
                bible,
                whole_lines,
                untranslated_indices,
                priority_glossary=priority_block,
                few_shot_context=few_shot_block,
                collect_new_terms=collect_terms,
            ))
        elif untranslated_indices:
            configured_max = config.get("max_lines_per_scene", 450)
            max_lines = max(10, min(configured_max, get_recommended_chunk_size(model)))
            use_macro = config.get("macro_chunking", True)
            untranslated_rows = [rows[i] for i in untranslated_indices]
            if use_macro and max_lines >= 100:
                scenes = build_macro_chunks(untranslated_rows, max_lines_per_chunk=max_lines, gap_threshold_ms=3000)
            else:
                scenes = build_scene_ast(untranslated_rows, gap_threshold_ms=3000, max_lines_per_scene=max_lines)

            lookahead_k = config.get("scene_lookahead_lines", 2)
            for scene in scenes:
                lines = scene.get("lines", [])
                start_idx = scene["start_index"]
                source_texts: List[str] = []
                indices: List[int] = []
                for j, line in enumerate(lines):
                    filtered_idx = start_idx + j
                    if not (0 <= filtered_idx < len(untranslated_indices)):
                        continue
                    global_idx = untranslated_indices[filtered_idx]
                    row = rows[global_idx] if 0 <= global_idx < len(rows) else line
                    orig = row.get("original") or ""
                    if not orig.strip():
                        continue
                    source_texts.append(orig)
                    indices.append(global_idx)

                if not source_texts:
                    continue

                few_shot_block = _build_chunk_few_shot(indices, source_texts)

                priority_block = ""
                if not bible.glossary_in_system:
                    filtered = filter_glossary_for_chunk(
                        bible.glossary,
                        source_texts,
                        vocab=glossary_vocab,
                        matcher=glossary_matcher,
                    )
                    if filtered.get("terms"):
                        priority_block = build_priority_glossary_block(filtered)
                context_hint = get_boundary_context_hint(
                    rows,
                    indices[0],
                    target_lang_code=target_code,
                    is_primary=is_primary,
                )
                lookahead_hint = get_boundary_lookahead_hint(rows, indices[-1], lookahead_k)
                reqs.append(assemble_scene_request(
                    bible,
                    source_texts,
                    indices,
                    context_hint=context_hint,
                    few_shot_block=few_shot_block,
                    priority_block=priority_block,
                    lookahead_hint=lookahead_hint,
                ))

        plan = _ItemPlan(
            item, rows, target_code, is_primary, len(reqs), bible.fingerprint,
            model=model, tm=tm, tm_enabled=tm_enabled,
            followers_by_rep=dedup_plan.followers_by_rep,
            target_name=target_name,
        )
        return plan, reqs

    @staticmethod
    def _to_inline_request(req: "TranslationRequest", model: str):
        """Render one scene request into a typed InlinedRequest (per-request config
        carries the system instruction, schema, thinking budget and safety thresholds)."""
        from google.genai import types
        from utils.gemini_safety import safety_settings
        cfg_kwargs = {
            "system_instruction": req.system_instruction,
        }
        from utils.gemini_models import safety_refused
        settings = None if safety_refused(model) else safety_settings()
        if settings:
            cfg_kwargs["safety_settings"] = settings
        if req.structured and req.response_schema is not None:
            cfg_kwargs["response_mime_type"] = "application/json"
            cfg_kwargs["response_schema"] = req.response_schema
        from utils.gemini_models import thinking_config
        thinking = thinking_config(model, resolve_thinking_budget("translation"))
        if thinking is not None:
            cfg_kwargs["thinking_config"] = thinking
        return types.InlinedRequest(
            model=model,
            contents=[{"role": "user", "parts": [{"text": req.prompt}]}],
            config=types.GenerateContentConfig(**cfg_kwargs),
        )

    # -- reassembly ---------------------------------------------------------

    @staticmethod
    def _apply_scene(plan: "_ItemPlan", req: "TranslationRequest", text: str,
                     project: Optional[str] = None) -> None:
        """Parse one scene response and write its lines into the episode rows."""
        source_texts = [
            plan.rows[gi].get("original", "") if 0 <= gi < len(plan.rows) else ""
            for gi in req.index_map
        ]
        parsed = parse_structured(
            text or "",
            expected_count=req.expected_count,
            source_lines=source_texts,
            target_lang=plan.target_name or None,
            target_lang_code=plan.target_code or None,
        )
        if req.expected_count > 0 and len(parsed) > req.expected_count:
            ep_name = (plan.item or {}).get("episode_name", "<unknown>")
            logger.warning(
                f"Batch: line-count overflow for {ep_name} "
                f"(parsed {len(parsed)}, expected {req.expected_count}); "
                "preserving raw indices and ignoring out-of-range entries."
            )
        if getattr(req, "verify_echo", False) and parsed:
            from utils.alignment_audit import filter_by_source_echo
            parsed, dropped_echo = filter_by_source_echo(parsed, source_texts)
            if dropped_echo:
                logger.info(
                    f"Batch: dropped {dropped_echo} shifted line(s) via source-echo check."
                )
        for p in parsed:
            local_idx = p["index"] - 1
            if 0 <= local_idx < len(req.index_map):
                gi = req.index_map[local_idx]
                if 0 <= gi < len(plan.rows):
                    # Never overwrite ASS passthrough (karaoke/drawing) rows — they were
                    # pre-seeded with their raw text and must not take a model translation.
                    if plan.rows[gi].get("_ass", {}).get("translatable") is False:
                        continue
                    if plan.is_primary:
                        plan.rows[gi]["translated"] = p["text"]
                    tr = plan.rows[gi].setdefault("translations", {})
                    tr[plan.target_code] = p["text"]
                    fan_out_row_translation(
                        plan.rows,
                        gi,
                        p["text"],
                        plan.followers_by_rep,
                        target_code=plan.target_code,
                        is_primary=plan.is_primary,
                    )
        # D7: harvest new-term suggestions if the model emitted any.
        if project:
            try:
                terms = parse_new_terms(text)
                if terms:
                    from utils.consistency import save_suggestions
                    save_suggestions(project, terms)
            except Exception:
                pass
        plan.scenes_applied += 1

    @staticmethod
    def _finalize_item(plan: "_ItemPlan") -> Dict:
        """Flag gaps and compute completion stats for a fully-applied item.

        Returns ``{"ok": bool, "review_count": int, "gap_count": int}``. ``ok`` is
        False when too much is missing (>20%) — caller re-pends for the live worker.
        """
        rows = plan.rows
        total = len(rows)
        gap = 0
        for r in rows:
            if not (r.get("original") or "").strip():
                continue
            tgt = (r.get("translations") or {}).get(plan.target_code) or (r.get("translated") if plan.is_primary else "") or ""
            if not str(tgt).strip():
                gap += 1
                r["needs_review"] = True
                r["review_issues"] = "Translation missing — batch API gap"

        # Alignment drift (zero-token): the batch lane has no repair pass, so at
        # least surface lines whose translation belongs to a neighbouring source.
        try:
            from utils.alignment_audit import flag_drift
            flag_drift(rows, plan.target_code)
        except Exception:
            pass

        # Script guard (zero-token): fix the unambiguous wrong-alphabet characters
        # outright, then flag whatever is left — with no repair pass here, the
        # review queue is the only place the rest can surface.
        try:
            from utils.script_guard import scrub_rows, flag_rows
            scrub_rows(rows, plan.target_code, plan.target_code if plan.is_primary else None)
            flag_rows(rows, plan.target_code)
        except Exception:
            pass
        gap_pct = (gap / total) if total else 1.0
        ok = gap_pct <= 0.2
        review_count = sum(1 for r in rows if r.get("needs_review"))
        return {"ok": ok, "review_count": review_count, "gap_count": gap}

    def _write_target(self, plan: "_ItemPlan", stats: Optional[Dict] = None) -> int:
        """Persist the reassembled episode + write the .srt next to media.

        Returns the review_count for the queue item. ``stats`` may be a precomputed
        ``_finalize_item`` result so the caller doesn't pay for (and double-apply) the
        non-idempotent gap/drift flagging twice.
        """
        if stats is None:
            stats = self._finalize_item(plan)
        item = plan.item
        project, episode = item["project_name"], item["episode_name"]

        meta = storage.load_episode_metadata(project, episode) or {}
        if plan.is_primary:
            meta["translated"] = True
            meta["translation_status"] = "completed"
        meta["bible_fp"] = plan.bible_fp  # D4: which bible this run used
        storage.save_episode(project, episode, plan.rows, meta)

        # During run_once, TM writeback and song lyrics memory updates are deferred
        # and flushed once per (project, target_code) at the end of the window.
        # Standalone direct callers of _write_target still write back immediately.
        if self._window_ctx is None:
            if plan.tm_enabled:
                wb_res = writeback_filtered_translations(
                    plan.rows,
                    project_name=project,
                    episode_name=episode,
                    target_code=plan.target_code,
                    is_primary=plan.is_primary,
                    config={"tm_enabled": plan.tm_enabled},
                    tm=plan.tm,
                )
                if wb_res.error:
                    logger.warning(f"Batch: TM writeback failed for {project}/{episode} (non-critical): {wb_res.error}")
                elif wb_res.candidate_count > 0:
                    logger.info(
                        f"Batch: {project}/{episode}: stored {wb_res.stored_count} common/duplicate line(s) "
                        f"in Translation Memory (filtered from {wb_res.total_cues} total lines)."
                    )

            try:
                from utils.ass_parser import record_song_lyrics_memory
                proj_meta = storage.load_project_metadata(project) or {}
                if resolve_translate_lyrics(proj_meta) and record_song_lyrics_memory(
                    plan.rows, proj_meta, plan.target_code, is_primary=plan.is_primary
                ):
                    storage.save_project_metadata(project, proj_meta)
            except Exception as e:
                logger.warning(f"Batch: failed to record song lyrics memory for {project}/{episode}: {e}")

        media_path = meta.get("arr_media_path")
        if media_path:
            try:
                from services.translation.export_formatter import auto_export_translated_subtitle
                exported = auto_export_translated_subtitle(
                    project, episode, plan.rows, meta, lang_code=plan.target_code
                )
                if exported:
                    if plan.is_primary:
                        meta["arr_translated_from_fingerprint"] = meta.get("arr_sub_fingerprint")
                    else:
                        targets = meta.setdefault("arr_targets", {})
                        targets[plan.target_code] = {
                            "has_target": True, "target_path": exported,
                            "translated_from_fingerprint": meta.get("arr_sub_fingerprint"),
                        }
                    storage.save_episode_metadata(project, episode, meta)
            except Exception as e:
                logger.warning(f"Batch: failed writing target for {project}/{episode}: {e}")
        return stats["review_count"]

    @staticmethod
    def _flush_window_writebacks(window_ctx: _WindowContext) -> None:
        """Flush deferred TM writebacks and song lyrics memory updates once per group.

        Fetches ``storage.get_project_line_frequencies`` at most once per project
        after all episode saves have finished, executes one ``tm.add_translations``
        batch per ``(project, target_code)``, and persists ``song_lyrics_memory``
        at most once per project. Errors are logged as warnings and never fail
        already-completed queue items.
        """
        if not window_ctx.completed_plans:
            return

        groups: Dict[tuple, List[_ItemPlan]] = {}
        projects_order: Dict[str, List[str]] = {}
        for plan in window_ctx.completed_plans:
            project = plan.item["project_name"]
            target_code = plan.target_code
            key = (project, target_code)
            if key not in groups:
                groups[key] = []
                projects_order.setdefault(project, []).append(target_code)
            groups[key].append(plan)

        # 1. Batched TM writeback: one frequency lookup per project, one add_translations per (project, target_code).
        freq_cache: Dict[str, Dict] = {}
        failed_freq_projects: set = set()
        for (project, target_code), group_plans in groups.items():
            tm_plans = [p for p in group_plans if p.tm_enabled]
            if not tm_plans:
                continue
            try:
                if project in failed_freq_projects:
                    continue
                if project not in freq_cache:
                    try:
                        freq_cache[project] = storage.get_project_line_frequencies(project) or {}
                    except Exception as exc:
                        failed_freq_projects.add(project)
                        logger.warning(
                            f"Batch: failed loading line frequencies for {project} "
                            f"(skipping deferred TM writeback, non-critical): {exc}"
                        )
                        continue

                tm_handle = window_ctx.tms.get((project, target_code))
                if tm_handle is None:
                    tm_handle = next((p.tm for p in tm_plans if p.tm is not None), None)

                episode_batches = [
                    (p.item["episode_name"], p.rows, p.is_primary)
                    for p in tm_plans
                ]
                wb_res = writeback_batch_translations(
                    episode_batches,
                    project_name=project,
                    target_code=target_code,
                    config={"tm_enabled": True},
                    tm=tm_handle,
                    frequencies=freq_cache[project],
                )
                if wb_res.error:
                    logger.warning(
                        f"Batch: deferred TM writeback failed for {project} ({target_code}) "
                        f"(non-critical): {wb_res.error}"
                    )
                elif wb_res.candidate_count > 0:
                    logger.info(
                        f"Batch: {project} ({target_code}): stored {wb_res.stored_count} "
                        f"common/duplicate line(s) in Translation Memory across "
                        f"{len(tm_plans)} episode(s) (filtered from {wb_res.total_cues} total lines)."
                    )
            except Exception as exc:
                logger.warning(
                    f"Batch: deferred TM writeback failed for {project} ({target_code}) "
                    f"(non-critical): {exc}"
                )

        # 2. Batched song lyrics memory writeback: once per (project, target_code), saved once per project.
        try:
            from utils.ass_parser import record_song_lyrics_memory, merge_song_lyrics_memory
        except Exception as exc:
            logger.warning(f"Batch: unable to import record_song_lyrics_memory (non-critical): {exc}")
            return

        for project, target_codes in projects_order.items():
            try:
                cached_meta = window_ctx.project_meta.get(project) or {}
                if not resolve_translate_lyrics(cached_meta):
                    continue
                raw_cached = cached_meta.get("song_lyrics_memory") or {}
                lyrics_meta = {
                    "song_lyrics_memory": {
                        k: dict(v) if isinstance(v, dict) else v
                        for k, v in raw_cached.items()
                    }
                    if isinstance(raw_cached, dict)
                    else {}
                }
                modified_langs: List[str] = []
                primary_lang: Optional[str] = None
                for target_code in target_codes:
                    group_plans = groups[(project, target_code)]
                    is_primary = bool(group_plans[0].is_primary) if group_plans else True
                    combined_rows = [row for p in group_plans for row in p.rows]
                    if record_song_lyrics_memory(combined_rows, lyrics_meta, target_code, is_primary=is_primary):
                        modified_langs.append(target_code)
                        if is_primary:
                            primary_lang = target_code
                if modified_langs:
                    latest_pmeta = storage.load_project_metadata(project) or {}
                    merge_song_lyrics_memory(
                        latest_pmeta,
                        lyrics_meta.get("song_lyrics_memory"),
                        lang_codes=modified_langs,
                        primary_lang_code=primary_lang,
                    )
                    storage.save_project_metadata(project, latest_pmeta)
                    logger.info(f"Batch: updated song lyrics memory in project metadata for {project}.")
            except Exception as exc:
                logger.warning(
                    f"Batch: failed to record song lyrics memory for {project} (non-critical): {exc}"
                )

    # -- budget gate ---------------------------------------------------------

    @staticmethod
    def _over_budget(config: Dict) -> bool:
        """Daily budget cap (v2 D8): pause the batch lane once today's recorded
        spend crosses ``daily_budget_usd`` (0 = no cap)."""
        cap = float(config.get("daily_budget_usd", 0.0) or 0.0)
        if cap <= 0:
            return False
        try:
            from utils.telemetry import cost_today
            return cost_today() >= cap
        except Exception:
            return False

    @staticmethod
    def _save_partial_translations(plan: "_ItemPlan") -> bool:
        """Persist partially translated rows before re-pending so retries do not discard work.

        Does NOT mark ``meta["translated"] = True``. Returns True if saved.
        """
        has_any = any(
            r.get("_ass", {}).get("translatable") is not False
            and (r.get("original") or "").strip()
            and _has_translation(r, plan.target_code, plan.is_primary)
            for r in plan.rows
        )
        if not has_any:
            return False
        item = plan.item
        project, episode = item["project_name"], item["episode_name"]
        try:
            meta = storage.load_episode_metadata(project, episode) or {}
            storage.save_episode(project, episode, plan.rows, meta)
            return True
        except Exception as e:
            logger.warning(f"Batch: failed saving partial translations for {project}/{episode}: {e}")
            return False

    def _repend_items(self, item_ids: List[str]) -> None:
        for k in item_ids:
            self.queue.repend(k)

    def _pause_daily_limit_items(self, plans: Dict[str, _ItemPlan], error: str) -> None:
        for item_id, plan in plans.items():
            attempts = plan.item.get("attempts")
            kwargs: Dict = {"status": "paused_daily_limit", "error": error}
            if isinstance(attempts, int):
                kwargs["attempts"] = max(0, attempts - 1)
            self.queue.update_status(item_id, **kwargs)

    def _apply_inlined_responses(
        self,
        ordered: List,
        inlined: List,
        plans: Dict[str, _ItemPlan],
        submit_model: str,
    ) -> None:
        for (item_id, req), r in zip(ordered, inlined):
            resp = getattr(r, "response", None) or (r.get("response") if isinstance(r, dict) else None)
            text = getattr(resp, "text", None) if resp is not None else None
            plan = plans.get(item_id)
            if plan is None:
                continue
            # Telemetry (D8) — batch lane usage rides on the response objects too.
            try:
                from utils.telemetry import extract_usage, record_usage, usage_ctx
                usage_ctx.set({"project": plan.item["project_name"],
                               "episode": plan.item["episode_name"], "lane": "batch"})
                if resp is not None:
                    record_usage(plan.model or submit_model, "translation", extract_usage(resp), lane="batch")
            except Exception:
                pass
            try:
                self._apply_scene(plan, req, text or "", project=plan.item["project_name"])
            except Exception as e:
                logger.warning(f"Batch apply failed for {item_id}: {e}")
                plan.scenes_applied += 1  # count it so the item can finalize/repend

    # -- driver -------------------------------------------------------------

    async def run_once(self, config: Dict) -> int:
        from utils.executors import run_in_export_executor

        if not config.get("batch_api_enabled", False):
            return 0
        # Paused queue, or the Gemini API does not take the queue now (services/engine_policy.py): no model calls.
        from services import engine_policy
        if config.get("queue_worker_paused", False) or not engine_policy.takes_queue("model", config):
            return 0
        if await asyncio.to_thread(self._over_budget, config):
            logger.info("Batch: daily budget cap reached; deferring backlog drain.")
            return 0
        try:
            from google import genai
            client = genai.Client()
        except Exception as e:
            logger.warning(f"Batch API client unavailable ({e}); skipping batch run.")
            return 0

        items = await asyncio.to_thread(self.queue.claim_backlog_window, config.get("batch_window_size", 200))
        if not items:
            return 0
        logger.info(f"Batch: claimed {len(items)} backlog item(s) for batch submission.")

        default_model = config.get("default_translation_model", "gemini-flash-lite-latest")

        window_ctx = _WindowContext()
        self._window_ctx = window_ctx
        try:
            plans: Dict[str, _ItemPlan] = {}
            ordered: List = []  # (item_id, TranslationRequest)
            src = []
            local_applied = 0
            for it in items:
                try:
                    plan, reqs = await asyncio.to_thread(self._plan_item, it, config)
                except Exception as e:
                    logger.warning(f"Batch: planning failed for {it['id']}: {e}")
                    plan, reqs = None, []
                if not plan:
                    await asyncio.to_thread(self.queue.repend, it["id"])
                    continue
                if not reqs:
                    # 100% TM-hit (or already-translated) episode: finalize and complete locally
                    # without calling Gemini or re-pending into a loop.
                    try:
                        stats = await asyncio.to_thread(self._finalize_item, plan)
                        if not stats["ok"]:
                            logger.info(
                                f"Batch: item {it['id']} had {stats['gap_count']} gap line(s) (>20%); re-pending."
                            )
                            await asyncio.to_thread(self.queue.repend, it["id"])
                            continue
                        review_count = await run_in_export_executor(self._write_target, plan, stats)
                        await asyncio.to_thread(
                            self.queue.update_status,
                            it["id"],
                            status="completed",
                            completed_at=datetime.now(timezone.utc).isoformat(),
                            review_count=review_count,
                        )
                        window_ctx.completed_plans.append(plan)
                        local_applied += 1
                    except Exception as e:
                        logger.warning(f"Batch: local completion failed for {it['id']}: {e}")
                        await asyncio.to_thread(self.queue.repend, it["id"])
                    continue
                plans[it["id"]] = plan
                # Each request rides on its own project-resolved model (honoring per-project
                # overrides), not the global default. The per-request InlinedRequest model
                # is authoritative; the top-level batch model is just a default.
                for req in reqs:
                    ordered.append((it["id"], req))
                    src.append(self._to_inline_request(req, plan.model or default_model))

            if not src:
                return local_applied

            # Top-level batch default; each InlinedRequest carries its own model anyway.
            submit_model = next((p.model for p in plans.values() if p.model), default_model)

            from utils.api_call_wrapper import rate_limited_call
            from utils.rate_limiter import DailyLimitExhausted, per_model_rate_limiter

            limiter = per_model_rate_limiter.get_limiter(submit_model)

            try:
                job = await rate_limited_call(
                    lambda: asyncio.to_thread(client.batches.create, model=submit_model, src=src),
                    rate_limiter=limiter,
                )
                name = getattr(job, "name", None)
            except DailyLimitExhausted as e:
                logger.warning(
                    f"Batch submit halted by daily quota exhaustion for model {submit_model} ({e}); "
                    f"pausing {len(plans)} item(s) until daily quota resets."
                )
                await asyncio.to_thread(self._pause_daily_limit_items, plans, str(e))
                raise
            except Exception as e:
                err = str(e)
                if "FAILED_PRECONDITION" in err or "Precondition check failed" in err:
                    logger.error(
                        "Batch API unavailable: FAILED_PRECONDITION — the Gemini Batch API "
                        "requires a Google Cloud project with billing enabled (not a simple API key). "
                        "Disable batch_api_enabled in Settings or upgrade to a Cloud project key. "
                        f"Re-pending {len(plans)} item(s) for the live worker."
                    )
                else:
                    logger.error(f"Batch submit failed ({e}); re-pending {len(plans)} item(s).")
                await asyncio.to_thread(self._repend_items, list(plans))
                return local_applied

            # Poll (bounded). On terminal failure, re-pend everything.
            poll = max(30, config.get("batch_poll_seconds", 120))
            for _ in range(240):  # safety cap
                await asyncio.sleep(poll)
                try:
                    job = await asyncio.to_thread(client.batches.get, name=name)
                except Exception as e:
                    logger.warning(f"Batch poll error ({e}); will retry.")
                    continue
                state = str(getattr(job, "state", "")).upper()
                if any(s in state for s in ("SUCCEEDED", "COMPLETED", "DONE")):
                    break
                if any(s in state for s in ("FAILED", "CANCELLED", "EXPIRED", "ERROR")):
                    logger.error(f"Batch {name} state {state}; re-pending.")
                    await asyncio.to_thread(self._repend_items, list(plans))
                    return local_applied
            else:
                await asyncio.to_thread(self._repend_items, list(plans))
                return local_applied

            # Extract inline responses (ordered, index-aligned to `ordered`).
            dest = getattr(job, "dest", None)
            inlined = getattr(dest, "inlined_responses", None) if dest else None
            if inlined is None:
                inlined = getattr(job, "inlined_responses", None) or []
            inlined = list(inlined)

            if len(inlined) != len(ordered):
                logger.warning(
                    f"Batch: response count {len(inlined)} != request count {len(ordered)}; "
                    "re-pending all (cannot safely correlate by order)."
                )
                await asyncio.to_thread(self._repend_items, list(plans))
                return local_applied

            await asyncio.to_thread(self._apply_inlined_responses, ordered, inlined, plans, submit_model)

            # Finalize each item: write if all scenes applied and gaps acceptable, else re-pend.
            applied = 0
            for item_id, plan in plans.items():
                if plan.scenes_applied < plan.n_scenes:
                    await asyncio.to_thread(self.queue.repend, item_id)
                    continue
                stats = await asyncio.to_thread(self._finalize_item, plan)
                if not stats["ok"]:
                    logger.info(f"Batch: item {item_id} had {stats['gap_count']} gap line(s) (>20%); re-pending.")
                    await asyncio.to_thread(self._save_partial_translations, plan)
                    await asyncio.to_thread(self.queue.repend, item_id)
                    continue
                # Reuse the stats we just computed — avoids a second (non-idempotent)
                # finalize pass that would double-append drift notes to review_issues.
                review_count = await run_in_export_executor(self._write_target, plan, stats)
                await asyncio.to_thread(
                    self.queue.update_status,
                    item_id,
                    status="completed",
                    completed_at=datetime.now(timezone.utc).isoformat(),
                    review_count=review_count,
                )
                window_ctx.completed_plans.append(plan)
                applied += 1

            logger.info(f"Batch: applied {local_applied + applied}/{local_applied + len(plans)} item(s).")
            return local_applied + applied
        finally:
            try:
                if window_ctx.completed_plans:
                    await asyncio.to_thread(self._flush_window_writebacks, window_ctx)
            except Exception as e:
                logger.warning(f"Batch: deferred window writeback failed (non-critical): {e}")
            finally:
                self._window_ctx = None


batch_translator = BatchTranslator()
