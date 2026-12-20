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
from utils.srt_parser import build_scene_ast, build_macro_chunks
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
from services.tm_policy import prefill_exact_matches, writeback_filtered_translations

logger = logging.getLogger(__name__)


class _ItemPlan:
    """Per-episode reassembly state."""
    __slots__ = ("item", "rows", "target_code", "is_primary", "n_scenes",
                 "scenes_applied", "bible_fp", "model", "tm", "tm_enabled")

    def __init__(self, item, rows, target_code, is_primary, n_scenes, bible_fp="", model="",
                 tm=None, tm_enabled=True):
        self.item = item
        self.rows = rows
        self.target_code = target_code
        self.is_primary = is_primary
        self.n_scenes = n_scenes
        self.scenes_applied = 0
        self.bible_fp = bible_fp
        self.model = model
        self.tm = tm
        self.tm_enabled = tm_enabled


def _has_translation(row: Dict, target_code: str, is_primary: bool) -> bool:
    """Return True if the row already has a non-empty translation for target_code."""
    tgt = (row.get("translations") or {}).get(target_code)
    if not str(tgt or "").strip() and is_primary:
        tgt = row.get("translated")
    return bool(str(tgt or "").strip())


class BatchTranslator:
    def __init__(self):
        self.queue = TranslationQueue()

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

        proj_meta = storage.load_project_metadata(project) or {}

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

        bible = compile_bible(
            project, proj_meta, model, target_language=target_name, explicit_cache=False
        )

        # ASS/SSA passthrough events (karaoke timing, vector drawings) are never
        # translated. Seed their raw text as the "translation" — same as the live worker
        # (translation_service pre-fills translated_map for these) — so gap detection
        # doesn't flag them and the editor/export stay consistent. _apply_scene skips
        # overwriting them, and reconstruct_ass emits their original markup regardless.
        for r in rows:
            if r.get("_ass", {}).get("translatable") is False:
                if is_primary:
                    r["translated"] = r.get("original", "")
                r.setdefault("translations", {})[target_code] = r.get("original", "")

        # TranslationMemory exact-match pre-filling (shared lane policy).
        prefill_res = prefill_exact_matches(
            rows,
            project_name=project,
            target_code=target_code,
            is_primary=is_primary,
            config=config,
            disable_tm=bool(options.get("disable_tm", False)),
        )
        tm_enabled = prefill_res.enabled
        tm = prefill_res.tm
        if prefill_res.error:
            logger.warning(f"Batch: TM exact match check failed for {project}/{episode}: {prefill_res.error}")
        elif prefill_res.count > 0:
            logger.info(
                f"Batch: {project}/{episode}: pre-filled {prefill_res.count} exact match(es) "
                "from Translation Memory."
            )

        from utils.translation_memory import filter_glossary_for_chunk, build_priority_glossary_block
        tm_sim_threshold = float(config.get("tm_similarity_threshold", 0.80))
        tm_exact_threshold = float(config.get("tm_exact_match_threshold", 0.95))

        untranslated_indices: List[int] = []
        for idx, row in enumerate(rows):
            orig = row.get("original") or ""
            if not orig.strip():
                continue
            if row.get("_ass", {}).get("translatable") is False:
                continue
            if _has_translation(row, target_code, is_primary):
                continue
            untranslated_indices.append(idx)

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
        if not bible.glossary_in_system and (bible.glossary or {}).get("terms"):
            try:
                from utils.glossary_judgment import project_vocabulary
                glossary_vocab = project_vocabulary(bible.project_name)
            except Exception:
                glossary_vocab = None

        reqs: List[TranslationRequest] = []
        if use_whole_episode:
            whole_lines = [rows[i] for i in untranslated_indices]
            whole_sources = [rows[i].get("original", "") for i in untranslated_indices]
            few_shot_block = _build_chunk_few_shot(untranslated_indices, whole_sources)
            priority_block = ""
            if not bible.glossary_in_system:
                filtered = filter_glossary_for_chunk(bible.glossary, whole_sources, vocab=glossary_vocab)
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
            if use_macro and max_lines >= 100:
                scenes = build_macro_chunks(rows, max_lines_per_chunk=max_lines, gap_threshold_ms=3000)
            else:
                scenes = build_scene_ast(rows, gap_threshold_ms=3000, max_lines_per_scene=max_lines)

            for scene in scenes:
                lines = scene.get("lines", [])
                start_idx = scene["start_index"]
                source_texts: List[str] = []
                indices: List[int] = []
                for j, line in enumerate(lines):
                    global_idx = start_idx + j
                    row = rows[global_idx] if 0 <= global_idx < len(rows) else line
                    orig = row.get("original") or ""
                    if not orig.strip():
                        continue
                    if row.get("_ass", {}).get("translatable") is False:
                        continue
                    if _has_translation(row, target_code, is_primary):
                        continue
                    source_texts.append(orig)
                    indices.append(global_idx)

                if not source_texts:
                    continue

                few_shot_block = _build_chunk_few_shot(indices, source_texts)

                priority_block = ""
                if not bible.glossary_in_system:
                    filtered = filter_glossary_for_chunk(bible.glossary, source_texts, vocab=glossary_vocab)
                    if filtered.get("terms"):
                        priority_block = build_priority_glossary_block(filtered)
                reqs.append(assemble_scene_request(
                    bible,
                    source_texts,
                    indices,
                    few_shot_block=few_shot_block,
                    priority_block=priority_block,
                ))

        plan = _ItemPlan(
            item, rows, target_code, is_primary, len(reqs), bible.fingerprint,
            model=model, tm=tm, tm_enabled=tm_enabled,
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
        parsed = parse_structured(text or "", expected_count=req.expected_count)
        if getattr(req, "verify_echo", False) and parsed:
            from utils.alignment_audit import filter_by_source_echo
            source_texts = [
                plan.rows[gi].get("original", "") if 0 <= gi < len(plan.rows) else ""
                for gi in req.index_map
            ]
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

        # Write clean recurring/short completed lines back to Translation Memory (shared lane policy).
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
                job = await rate_limited_call(
                    lambda: asyncio.to_thread(client.batches.get, name=name),
                    rate_limiter=limiter,
                )
            except DailyLimitExhausted as e:
                logger.warning(
                    f"Batch poll halted by daily quota exhaustion for model {submit_model} ({e}); "
                    f"pausing {len(plans)} item(s) until daily quota resets."
                )
                await asyncio.to_thread(self._pause_daily_limit_items, plans, str(e))
                raise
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
            applied += 1

        logger.info(f"Batch: applied {local_applied + applied}/{local_applied + len(plans)} item(s).")
        return local_applied + applied


batch_translator = BatchTranslator()
