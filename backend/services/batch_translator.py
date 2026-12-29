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
import copy
import difflib
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from utils.translation_queue import TranslationQueue
from utils import storage
from utils.language_codes import resolve_target_language, to_code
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
from adk_agents.translator_agent import SYSTEM_GLOSSARY_LIMIT
from services.prompt_assembler import (
    compile_bible,
    assemble_episode_request,
    assemble_scene_request,
    speaker_hints_for,
    TranslationRequest,
)
from services.tm_policy import (
    prefill_exact_matches,
    writeback_batch_translations,
    writeback_filtered_translations,
)
from services.translation.cue_dedup import (
    cross_episode_dedup_key,
    fan_out_row_translation,
    is_passthrough_cue,
    plan_episode_cues,
    resolve_translate_lyrics,
)

logger = logging.getLogger(__name__)

# Batch API jobs typically take minutes to hours, so explicit caches used by the
# batch lane need a longer TTL floor and expiry safety margin than live calls.
DEFAULT_BATCH_CACHE_TTL_SECONDS = 14400
DEFAULT_BATCH_CACHE_EXPIRY_MARGIN_SECONDS = 3600
DEFAULT_BATCH_CACHE_MIN_ITEMS = 2
# Google finishes a batch within 24 hours; giving up early pays for the same episodes twice.
DEFAULT_BATCH_MAX_WAIT_SECONDS = 28800


def _parse_int_setting(value, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _resolve_batch_cache_ttl(config: Dict) -> int:
    """Resolve batch explicit cache TTL floor, clamped within cache_manager bounds."""
    from utils.cache_manager import (
        DEFAULT_CACHE_TTL_SECONDS,
        MAX_CACHE_TTL_SECONDS,
        MIN_CACHE_TTL_SECONDS,
    )
    base_ttl = _parse_int_setting(config.get("context_cache_ttl_seconds"), DEFAULT_CACHE_TTL_SECONDS)
    batch_floor = _parse_int_setting(config.get("batch_cache_ttl_seconds"), DEFAULT_BATCH_CACHE_TTL_SECONDS)
    return max(MIN_CACHE_TTL_SECONDS, min(MAX_CACHE_TTL_SECONDS, max(base_ttl, batch_floor)))


def _resolve_batch_cache_expiry_margin(config: Dict, ttl_seconds: int) -> int:
    """Resolve minimum remaining expiry margin for batch explicit caches (clamped to ttl // 2)."""
    margin = _parse_int_setting(
        config.get("batch_cache_expiry_margin_seconds"),
        DEFAULT_BATCH_CACHE_EXPIRY_MARGIN_SECONDS,
    )
    max_margin = max(0, int(ttl_seconds) // 2)
    return max(0, min(margin, max_margin))


def _resolve_batch_cache_min_items(config: Dict) -> int:
    """Minimum planned LLM requests per (project, target_code, model) group to create a cold batch cache."""
    return max(1, _parse_int_setting(config.get("batch_cache_min_items"), DEFAULT_BATCH_CACHE_MIN_ITEMS))


def _resolve_item_routing(item: Dict, proj_meta: Dict, config: Dict) -> Tuple[Dict, str, str, bool, str]:
    """Resolve (options, target_code, target_name, is_primary, model) for one queue item."""
    options = {}
    if item.get("options"):
        try:
            options = json.loads(item["options"])
        except Exception:
            options = {}

    target_code, target_name, is_primary = resolve_target_language(
        proj_meta.get("target_language") or "Greek",
        item.get("lang"),
        options.get("target_language_name"),
    )

    model = (
        options.get("model")
        or resolve_model("translation", proj_meta)
        or config.get("default_translation_model", "gemini-flash-lite-latest")
    )
    return options, target_code, target_name, is_primary, model


class _WindowContext:
    """Window-scoped cache and deferred writeback collector for one ``run_once`` pass.

    Discarded when ``run_once`` returns so metadata, glossary, or bible edits
    take effect on the next run. Thread-safe for concurrent ``_plan_item`` calls.
    """
    __slots__ = (
        "project_meta",
        "tms",
        "vocabularies",
        "glossary_matchers",
        "bibles",
        "caches",
        "cache_group_info",
        "group_request_counts",
        "group_target_names",
        "completed_plans",
        "cross_episode_followers",
        "lock",
        "_key_locks",
    )

    def __init__(self):
        self.project_meta: Dict[str, Dict] = {}
        self.tms: Dict[tuple, object] = {}               # (project, target_code) -> TranslationMemory
        self.vocabularies: Dict[str, object] = {}        # project -> vocab (may be None)
        self.glossary_matchers: Dict[str, object] = {}   # project -> Matcher (may be None)
        self.bibles: Dict[tuple, object] = {}            # (project, target_code, model) -> Bible
        self.caches: Dict[tuple, Optional[str]] = {}     # (project, target_code, model) -> cache_name
        self.cache_group_info: Dict[tuple, Tuple[str, bool]] = {}  # key -> (target_name, structured)
        self.group_request_counts: Optional[Dict[tuple, int]] = None
        self.group_target_names: Dict[tuple, str] = {}
        self.completed_plans: List["_ItemPlan"] = []
        self.cross_episode_followers: Dict[Tuple[str, int], List[Tuple[str, int]]] = {}
        self.lock = threading.RLock()
        self._key_locks: Dict[tuple, threading.RLock] = {}

    def get_key_lock(self, namespace: str, key) -> threading.RLock:
        full_key = (namespace, key)
        with self.lock:
            klock = self._key_locks.get(full_key)
            if klock is None:
                klock = threading.RLock()
                self._key_locks[full_key] = klock
            return klock

    def get_or_load(self, namespace: str, cache: Dict, key, loader):
        with self.lock:
            if key in cache:
                return cache[key]
        klock = self.get_key_lock(namespace, key)
        with klock:
            with self.lock:
                if key in cache:
                    return cache[key]
            val = loader()
            with self.lock:
                cache[key] = val
            return val


class _PreparedItem:
    """Intermediate Stage-1 planning state across cross-episode dedup, chunking, cache resolution, and prompt assembly."""
    __slots__ = (
        "item",
        "project",
        "episode",
        "rows",
        "base_rows",
        "proj_meta",
        "options",
        "target_code",
        "target_name",
        "is_primary",
        "model",
        "tm",
        "tm_enabled",
        "translate_lyrics",
        "tm_has_search",
        "tm_sim_threshold",
        "tm_exact_threshold",
        "episode_tm_search_results",
        "followers_by_rep",
        "untranslated_indices",
        "use_whole_episode",
        "prepared_chunks",
        "planned_request_count",
        "has_cross_episode_deps",
    )

    def __init__(
        self,
        *,
        item: Dict,
        project: str,
        episode: str,
        rows: List[Dict],
        base_rows: List[Dict],
        proj_meta: Dict,
        options: Dict,
        target_code: str,
        target_name: str,
        is_primary: bool,
        model: str,
        tm: Any,
        tm_enabled: bool,
        translate_lyrics: bool = True,
        tm_has_search: bool = False,
        tm_sim_threshold: float = 0.80,
        tm_exact_threshold: float = 0.95,
        episode_tm_search_results: Optional[Dict[int, List[Dict]]] = None,
        followers_by_rep: Optional[Dict[int, List[int]]] = None,
        untranslated_indices: Optional[List[int]] = None,
        use_whole_episode: bool = False,
        prepared_chunks: Optional[List[Tuple[List[str], List[int]]]] = None,
        has_cross_episode_deps: bool = False,
    ):
        self.item = item
        self.project = project
        self.episode = episode
        self.rows = rows
        self.base_rows = base_rows
        self.proj_meta = proj_meta
        self.options = options
        self.target_code = target_code
        self.target_name = target_name
        self.is_primary = is_primary
        self.model = model
        self.tm = tm
        self.tm_enabled = tm_enabled
        self.translate_lyrics = translate_lyrics
        self.tm_has_search = tm_has_search
        self.tm_sim_threshold = tm_sim_threshold
        self.tm_exact_threshold = tm_exact_threshold
        self.episode_tm_search_results = episode_tm_search_results if episode_tm_search_results is not None else {}
        self.followers_by_rep = followers_by_rep if followers_by_rep is not None else {}
        self.untranslated_indices = untranslated_indices if untranslated_indices is not None else []
        self.use_whole_episode = use_whole_episode
        self.prepared_chunks = prepared_chunks if prepared_chunks is not None else []
        self.planned_request_count = 1 if use_whole_episode else len(self.prepared_chunks)
        self.has_cross_episode_deps = has_cross_episode_deps


class _ItemPlan:
    """Per-episode reassembly state."""
    __slots__ = ("item", "rows", "target_code", "target_name", "is_primary", "n_scenes",
                 "scenes_applied", "bible_fp", "model", "tm", "tm_enabled",
                 "followers_by_rep", "base_rows")

    def __init__(self, item, rows, target_code, is_primary, n_scenes, bible_fp="", model="",
                 tm=None, tm_enabled=True, followers_by_rep=None, target_name="",
                 base_rows=None):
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
        # The rows as they were loaded: tells this plan's own changes from everyone else's when saving.
        self.base_rows = base_rows if base_rows is not None else _snapshot_rows(rows)


# One batch window can hold several languages of one episode, finalized at the same time. Each save and
# export reads and writes the whole episode, so they go one after another.
_episode_write_locks: Dict[Tuple[str, str], threading.Lock] = {}
_episode_write_locks_guard = threading.Lock()


def _episode_write_lock(project: str, episode: str) -> threading.Lock:
    with _episode_write_locks_guard:
        return _episode_write_locks.setdefault((project, episode), threading.Lock())


def _snapshot_rows(rows: List[Dict]) -> List[Dict]:
    return [dict(r, translations=dict(r.get("translations") or {})) for r in rows]


def _row_text(row: Dict, target_code: str, is_primary: bool) -> str:
    text = (row.get("translations") or {}).get(target_code)
    if not str(text or "").strip() and is_primary:
        text = row.get("translated")
    return str(text or "")


def _merge_review_notes(row: Dict, base: Dict, planned: Dict) -> None:
    """Add the review notes this plan produced, keeping those another language or the user left meanwhile."""
    if planned.get("needs_review") and not base.get("needs_review"):
        row["needs_review"] = True
    before = str(base.get("review_issues") or "")
    after = str(planned.get("review_issues") or "")
    if after == before:
        return
    row["needs_review"] = True
    notes = [n for n in str(row.get("review_issues") or "").split("; ") if n]
    notes += [n for n in after.split("; ") if n and n not in before.split("; ") and n not in notes]
    row["review_issues"] = "; ".join(notes)


def _merge_plan_into_rows(current: List[Dict], plan: "_ItemPlan") -> bool:
    """Write what ``plan`` produced for its own language into the episode as it is now.

    Anything else that changed since the plan loaded the episode stays: other languages, lines the user
    edited in this language, and cues added, removed or re-timed. Cues are matched by their source text
    in order, so a changed source line gets no translation made for the old one. Returns whether the
    source lines changed.
    """
    sources = [r.get("original") or "" for r in plan.base_rows]
    now = [r.get("original") or "" for r in current]
    if sources == now:
        pairs = [(i, i) for i in range(len(now))]
    else:
        pairs = [
            (block.a + k, block.b + k)
            for block in difflib.SequenceMatcher(None, sources, now, autojunk=False).get_matching_blocks()
            for k in range(block.size)
        ]

    own_fields = {"translations", "translated", "needs_review", "review_issues", "original", "id", "timecode", "_ass"}
    for old_i, new_i in pairs:
        base, planned, row = plan.base_rows[old_i], plan.rows[old_i], current[new_i]
        now_text = _row_text(row, plan.target_code, plan.is_primary)
        if now_text.strip() and now_text != _row_text(base, plan.target_code, plan.is_primary):
            continue  # edited while the batch ran: the newer text wins
        text = _row_text(planned, plan.target_code, plan.is_primary)
        if text.strip():
            if not isinstance(row.get("translations"), dict):
                row["translations"] = {}
            row["translations"][plan.target_code] = text
            if plan.is_primary:
                row["translated"] = text
        for key, value in planned.items():
            if key not in own_fields and base.get(key) != value:
                row[key] = value
        _merge_review_notes(row, base, planned)
    return sources != now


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

    def _prepare_item_for_dedup(self, item: Dict, config: Dict) -> Optional[_PreparedItem]:
        """Stage 1A planning: load episode rows, apply passthrough and TM/lyrics prefill,
        and run intra-episode cue deduplication before the cross-episode dedup barrier.

        Returns ``None`` if the episode cannot be loaded (caller re-pends).
        """
        project, episode = item["project_name"], item["episode_name"]
        data = storage.load_episode(project, episode)
        if not data or not data.get("data"):
            return None
        rows = data["data"]
        base_rows = _snapshot_rows(rows)

        ctx = self._window_ctx
        if ctx is not None:
            proj_meta = ctx.get_or_load(
                "project_meta",
                ctx.project_meta,
                project,
                lambda: storage.load_resolved_project_metadata(project)
                or storage.load_project_metadata(project)
                or {},
            )
        else:
            proj_meta = (
                storage.load_resolved_project_metadata(project)
                or storage.load_project_metadata(project)
                or {}
            )

        # Target language (honor the item's lang for multi-language projects).
        options, target_code, target_name, is_primary, model = _resolve_item_routing(
            item, proj_meta, config
        )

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
        disable_tm = bool(options.get("disable_tm", False))
        if ctx is not None:
            with ctx.get_key_lock("tm", tm_key):
                with ctx.lock:
                    cached_tm = ctx.tms.get(tm_key)
                prefill_res = prefill_exact_matches(
                    rows,
                    project_name=project,
                    target_code=target_code,
                    is_primary=is_primary,
                    config=config,
                    disable_tm=disable_tm,
                    tm=cached_tm,
                    episode_name=episode,
                )
                if cached_tm is None and prefill_res.tm is not None:
                    with ctx.lock:
                        ctx.tms[tm_key] = prefill_res.tm
        else:
            prefill_res = prefill_exact_matches(
                rows,
                project_name=project,
                target_code=target_code,
                is_primary=is_primary,
                config=config,
                disable_tm=disable_tm,
                tm=None,
                episode_name=episode,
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

        return _PreparedItem(
            item=item,
            project=project,
            episode=episode,
            rows=rows,
            base_rows=base_rows,
            proj_meta=proj_meta,
            options=options,
            target_code=target_code,
            target_name=target_name,
            is_primary=is_primary,
            model=model,
            tm=tm,
            tm_enabled=tm_enabled,
            translate_lyrics=translate_lyrics,
            tm_sim_threshold=tm_sim_threshold,
            tm_exact_threshold=tm_exact_threshold,
            followers_by_rep=dedup_plan.followers_by_rep,
            untranslated_indices=list(dedup_plan.representatives),
        )

    def _build_prepared_chunks(self, prepared: _PreparedItem, config: Dict) -> _PreparedItem:
        """Stage 1B planning: run episode-level TM semantic search and compute exact
        whole-episode or scene/macro-chunk boundaries on post-dedup untranslated cues."""
        rows = prepared.rows
        project = prepared.project
        episode = prepared.episode
        model = prepared.model
        tm = prepared.tm
        untranslated_indices = prepared.untranslated_indices
        tm_sim_threshold = prepared.tm_sim_threshold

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

        prepared_chunks: List[Tuple[List[str], List[int]]] = []
        if not use_whole_episode and untranslated_indices:
            configured_max = config.get("max_lines_per_scene", 450)
            max_lines = max(10, min(configured_max, get_recommended_chunk_size(model)))
            use_macro = config.get("macro_chunking", True)
            untranslated_rows = [rows[i] for i in untranslated_indices]
            if use_macro and max_lines >= 100:
                scenes = build_macro_chunks(untranslated_rows, max_lines_per_chunk=max_lines, gap_threshold_ms=3000)
            else:
                scenes = build_scene_ast(untranslated_rows, gap_threshold_ms=3000, max_lines_per_scene=max_lines)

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
                prepared_chunks.append((source_texts, indices))

        prepared.tm_has_search = tm_has_search
        prepared.episode_tm_search_results = episode_tm_search_results
        prepared.use_whole_episode = use_whole_episode
        prepared.prepared_chunks = prepared_chunks
        prepared.planned_request_count = 1 if use_whole_episode else len(prepared_chunks)
        return prepared

    def _prepare_item_chunks(self, item: Dict, config: Dict) -> Optional[_PreparedItem]:
        """Full Stage-1 planning for a single item (prepare + chunk)."""
        prepared = self._prepare_item_for_dedup(item, config)
        if prepared is None:
            return None
        return self._build_prepared_chunks(prepared, config)

    def _assemble_prepared_item(
        self,
        prepared: _PreparedItem,
        config: Dict,
        *,
        explicit_cache: Optional[bool] = None,
    ) -> Tuple[_ItemPlan, List[TranslationRequest]]:
        """Stage 2 planning: compile or read the resolved bible and assemble final
        ``TranslationRequest`` objects from Stage-1 prepared chunks."""
        from utils.translation_memory import (
            build_glossary_matcher,
            build_priority_glossary_block,
            filter_glossary_for_chunk,
        )

        ctx = self._window_ctx
        project = prepared.project
        episode = prepared.episode
        rows = prepared.rows
        target_code = prepared.target_code
        target_name = prepared.target_name
        is_primary = prepared.is_primary
        model = prepared.model
        tm = prepared.tm
        tm_has_search = prepared.tm_has_search
        tm_sim_threshold = prepared.tm_sim_threshold
        tm_exact_threshold = prepared.tm_exact_threshold
        episode_tm_search_results = prepared.episode_tm_search_results
        proj_meta = (
            ctx.project_meta.get(project) or prepared.proj_meta
            if ctx is not None
            else prepared.proj_meta
        )

        bible_key = (project, target_code, model)
        if ctx is not None and explicit_cache is None:
            bible = ctx.get_or_load(
                "bible",
                ctx.bibles,
                bible_key,
                lambda: compile_bible(
                    project, proj_meta, model, target_language=target_name, explicit_cache=False
                ),
            )
        else:
            use_explicit = bool(explicit_cache) if explicit_cache is not None else False
            bible = compile_bible(
                project, proj_meta, model, target_language=target_name, explicit_cache=use_explicit
            )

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
            def _load_vocab():
                try:
                    from utils.glossary_judgment import project_vocabulary
                    return project_vocabulary(bible.project_name)
                except Exception:
                    return None

            if ctx is not None:
                glossary_vocab = ctx.get_or_load("vocab", ctx.vocabularies, project, _load_vocab)
                glossary_matcher = ctx.get_or_load(
                    "matcher",
                    ctx.glossary_matchers,
                    project,
                    lambda: build_glossary_matcher(bible.glossary, vocab=glossary_vocab),
                )
            else:
                glossary_vocab = _load_vocab()
                glossary_matcher = build_glossary_matcher(bible.glossary, vocab=glossary_vocab)

        reqs: List[TranslationRequest] = []
        if prepared.use_whole_episode:
            untranslated_indices = prepared.untranslated_indices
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
        elif prepared.prepared_chunks:
            lookahead_k = config.get("scene_lookahead_lines", 2)
            for source_texts, indices in prepared.prepared_chunks:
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
                    speaker_hints=speaker_hints_for([rows[i] for i in indices]),
                ))

        plan = _ItemPlan(
            prepared.item, rows, target_code, is_primary, len(reqs), bible.fingerprint,
            model=model, tm=tm, tm_enabled=prepared.tm_enabled,
            followers_by_rep=prepared.followers_by_rep,
            target_name=target_name,
            base_rows=prepared.base_rows,
        )
        return plan, reqs

    def _plan_item(self, item: Dict, config: Dict, *, explicit_cache: Optional[bool] = None):
        """Build the per-scene requests + reassembly plan for one queue item.

        Returns ``(plan, [TranslationRequest])`` or ``(None, [])`` if the episode
        can't be loaded (caller re-pends).
        """
        prepared = self._prepare_item_chunks(item, config)
        if prepared is None:
            return None, []
        return self._assemble_prepared_item(prepared, config, explicit_cache=explicit_cache)

    @staticmethod
    def _deduplicate_window_cues(
        prepared_items: List[_PreparedItem],
        default_model: str,
    ) -> Dict[Tuple[str, int], List[Tuple[str, int]]]:
        """Deduplicate recurring song lyrics and ASS signs across episodes in the same window.

        Prepared items must be passed in deterministic claimed ``items`` order.
        Sharing is strictly scoped per ``(project_name, target_code, effective_model)``
        and never touches spoken dialogue, stacked ASS layers, plain SRT cues, or
        song cues when ``translate_lyrics`` is ``False``.
        """
        owners_by_group: Dict[Tuple[str, str, str], Dict[Tuple[str, str], Tuple[str, int]]] = {}
        cross_episode_followers: Dict[Tuple[str, int], List[Tuple[str, int]]] = {}
        deduped_cues = 0
        follower_episodes: Set[str] = set()

        for prepared in prepared_items:
            effective_model = prepared.model or default_model
            group_key = (prepared.project, prepared.target_code, effective_model)
            group_owners = owners_by_group.setdefault(group_key, {})
            item_id = prepared.item["id"]

            kept_indices: List[int] = []
            for rep_idx in prepared.untranslated_indices:
                cue = prepared.rows[rep_idx]
                dedup_key = cross_episode_dedup_key(cue, translate_lyrics=prepared.translate_lyrics)
                if dedup_key is None:
                    kept_indices.append(rep_idx)
                    continue
                owner = group_owners.get(dedup_key)
                if owner is None:
                    group_owners[dedup_key] = (item_id, rep_idx)
                    kept_indices.append(rep_idx)
                else:
                    cross_episode_followers.setdefault(owner, []).append((item_id, rep_idx))
                    prepared.has_cross_episode_deps = True
                    deduped_cues += 1
                    follower_episodes.add(item_id)
            prepared.untranslated_indices = kept_indices

        if deduped_cues > 0:
            logger.info(
                f"Batch: cross-episode dedup collapsed {deduped_cues} recurring lyric/sign "
                f"cue(s) across {len(follower_episodes)} follower episode(s)."
            )
        return cross_episode_followers

    @staticmethod
    def _apply_cross_episode_fanout(
        model_plans: Dict[str, _ItemPlan],
        cross_episode_followers: Dict[Tuple[str, int], List[Tuple[str, int]]],
    ) -> int:
        """Copy owner representative translations to cross-episode follower reps and their intra-episode followers.

        Leaves follower rows empty if the owner representative is missing or empty
        (e.g., omitted by Gemini or dropped by source-echo validation) so
        ``_finalize_item`` flags gaps and re-pends episodes over the 20% threshold.
        Never overwrites rows where ``_ass.translatable`` is ``False``.
        """
        if not cross_episode_followers:
            return 0
        updated = 0
        for (owner_item_id, owner_rep_idx), followers in cross_episode_followers.items():
            owner_plan = model_plans.get(owner_item_id)
            if owner_plan is None or not (0 <= owner_rep_idx < len(owner_plan.rows)):
                continue
            owner_row = owner_plan.rows[owner_rep_idx]
            text = _row_text(owner_row, owner_plan.target_code, owner_plan.is_primary)
            if not text.strip():
                continue
            for follower_item_id, follower_rep_idx in followers:
                follower_plan = model_plans.get(follower_item_id)
                if follower_plan is None or not (0 <= follower_rep_idx < len(follower_plan.rows)):
                    continue
                if (
                    follower_plan.item.get("project_name") != owner_plan.item.get("project_name")
                    or follower_plan.target_code != owner_plan.target_code
                ):
                    continue
                follower_row = follower_plan.rows[follower_rep_idx]
                if (
                    isinstance(follower_row.get("_ass"), dict)
                    and follower_row["_ass"].get("translatable") is False
                ):
                    continue
                follower_row.setdefault("translations", {})[follower_plan.target_code] = text
                if follower_plan.is_primary:
                    follower_row["translated"] = text
                updated += 1
                updated += fan_out_row_translation(
                    follower_plan.rows,
                    follower_rep_idx,
                    text,
                    follower_plan.followers_by_rep,
                    target_code=follower_plan.target_code,
                    is_primary=follower_plan.is_primary,
                )
        return updated

    @staticmethod
    def _to_inline_request(
        req: "TranslationRequest",
        model: str,
        cache_name: Optional[str] = None,
    ):
        """Render one scene request into a typed InlinedRequest (per-request config
        carries either an explicit cached_content handle or inline system_instruction,
        plus schema, thinking budget and safety thresholds)."""
        from google.genai import types
        from utils.gemini_safety import safety_settings
        cfg_kwargs = {}
        effective_prompt = req.prompt
        if cache_name:
            cfg_kwargs["cached_content"] = cache_name
            request_rules = getattr(req, "request_rules", "") or ""
            if request_rules.strip():
                from services.cached_translator import _inject_request_rules
                effective_prompt = _inject_request_rules(req.prompt, request_rules)
        else:
            cfg_kwargs["system_instruction"] = req.system_instruction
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
            contents=[{"role": "user", "parts": [{"text": effective_prompt}]}],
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

    @staticmethod
    def _save_merged(plan: "_ItemPlan", *, completed: bool) -> None:
        """Merge the plan into the episode as it is now and save it; ``plan.rows`` becomes the saved rows.

        ``completed`` also marks the episode translated. It raises when the episode changed so much
        meanwhile that over 20% of its lines have no translation: the caller re-pends the item, and the
        next run translates the new lines.
        """
        project, episode = plan.item["project_name"], plan.item["episode_name"]
        missing = 0
        too_many_missing = False
        with storage.get_episode_lock(project, episode):
            data = storage.load_episode(project, episode) or {}
            current = data.get("data")
            if current:
                cues_changed = _merge_plan_into_rows(current, plan)
                plan.rows = current
                plan.base_rows = _snapshot_rows(current)
                if completed and cues_changed:
                    for row in current:
                        if (row.get("original") or "").strip() and not _has_translation(
                            row, plan.target_code, plan.is_primary
                        ):
                            missing += 1
                            row["needs_review"] = True
                            row["review_issues"] = row.get("review_issues") or "Translation missing — batch API gap"
                    too_many_missing = missing > 0.2 * len(current)

            meta = storage.load_episode_metadata(project, episode) or {}
            if completed and not too_many_missing:
                if plan.is_primary:
                    meta["translated"] = True
                    meta["translation_status"] = "completed"
                meta["bible_fp"] = plan.bible_fp  # D4: which bible this run used
            storage.save_episode(project, episode, plan.rows, meta, update_stats=False)
        # After releasing the lock, like save_episode itself: other work on this episode need not wait for it.
        storage.update_project_stats_on_change(project)
        if too_many_missing:
            raise RuntimeError(f"the episode changed during the batch: {missing} of {len(plan.rows)} lines untranslated")

    def _write_target(self, plan: "_ItemPlan", stats: Optional[Dict] = None) -> int:
        """Save and export one finished item; other languages of the same episode wait their turn."""
        with _episode_write_lock(plan.item["project_name"], plan.item["episode_name"]):
            return self._write_target_locked(plan, stats)

    def _write_target_locked(self, plan: "_ItemPlan", stats: Optional[Dict] = None) -> int:
        """Persist the reassembled episode + write the .srt next to media.

        Returns the review_count for the queue item. ``stats`` may be a precomputed
        ``_finalize_item`` result so the caller doesn't pay for (and double-apply) the
        non-idempotent gap/drift flagging twice.
        """
        if stats is None:
            stats = self._finalize_item(plan)
        item = plan.item
        project, episode = item["project_name"], item["episode_name"]

        self._save_merged(plan, completed=True)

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

        meta = storage.load_episode_metadata(project, episode) or {}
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
            with _episode_write_lock(project, episode):
                BatchTranslator._save_merged(plan, completed=False)
            return True
        except Exception as e:
            logger.warning(f"Batch: failed saving partial translations for {project}/{episode}: {e}")
            return False

    def _repend_items(self, item_ids: List[str]) -> None:
        for k in item_ids:
            self.queue.repend(k)

    def _defer_daily_limit_items(
        self,
        plans: Dict[str, _ItemPlan],
        error: str,
        reset_time: Optional[float] = None,
    ) -> None:
        """Release batch-quota-exhausted items back to pending with a retry timestamp.

        Avoids placing batch-only quota hits into ``paused_daily_limit``, which is
        managed by the live lane's ``recover_daily_limits`` probe.
        """
        now = time.time()
        if isinstance(reset_time, (int, float)) and reset_time > now:
            retry_ts = float(reset_time)
        else:
            retry_ts = now + 300.0
        next_retry_at = datetime.fromtimestamp(retry_ts, tz=timezone.utc).isoformat()
        for item_id, plan in plans.items():
            attempts = plan.item.get("attempts")
            kwargs: Dict = {
                "status": "pending",
                "started_at": None,
                "next_retry_at": next_retry_at,
                "error": error,
            }
            if isinstance(attempts, int):
                kwargs["attempts"] = max(0, attempts - 1)
            self.queue.update_status(item_id, **kwargs)

    @staticmethod
    def _is_non_retryable_poll_error(exc: Exception) -> bool:
        """Return True for terminal 4xx poll errors (400, 401, 403, 404, etc.).

        408 (Request Timeout) and 429 (Too Many Requests) are treated as retryable.
        """
        for attr in ("code", "status_code"):
            code = getattr(exc, attr, None)
            if isinstance(code, int):
                return 400 <= code < 500 and code not in (408, 429)

        msg = str(exc).lower()
        if any(
            marker in msg
            for marker in ("429", "resource_exhausted", "too many requests", "quota exceeded", "408", "request timeout")
        ):
            return False
        if any(
            marker in msg
            for marker in (
                "invalid_argument",
                "failed_precondition",
                "unauthenticated",
                "permission_denied",
                "not_found",
                "bad request",
                "unauthorized",
                "forbidden",
                "not found",
            )
        ):
            return True
        return bool(re.search(r"(?:^|\b(?:http|status|code|error)\s*[:=]?\s*)(400|401|403|404)\b", msg))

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

    # -- explicit context caching --------------------------------------------

    async def _resolve_window_caches(
        self,
        items: List[Dict],
        config: Dict,
        window_ctx: _WindowContext,
        *,
        group_request_counts: Optional[Dict[tuple, int]] = None,
        group_target_names: Optional[Dict[tuple, str]] = None,
        io_concurrency: Optional[int] = None,
    ) -> None:
        """Resolve per-(project, target_code, model) explicit Gemini context caches once per window.

        Reuses warm caches when remaining TTL exceeds the batch expiry margin. Creates new
        long-TTL caches when planned LLM requests meet ``batch_cache_min_items``, delegating
        token-floor verification (including 0.75 borderline ``count_tokens`` / calibrated
        checks and negative-cache cooldowns) to ``cache_manager.get_or_create_cache_async``.
        """
        if not config.get("context_cache_enabled", True):
            return

        from utils.cache_manager import (
            _LEGACY_CACHE_METADATA_KEYS,
            _make_slot_key,
            get_active_cache_name,
            get_or_create_cache_async,
            is_model_cache_supported,
        )
        from utils.executors import DEFAULT_EXPORT_MAX_WORKERS
        from utils.work_origin import is_japanese_work

        batch_ttl = _resolve_batch_cache_ttl(config)
        batch_margin = _resolve_batch_cache_expiry_margin(config, batch_ttl)
        min_requests = _resolve_batch_cache_min_items(config)
        if io_concurrency is None:
            raw_io_conc = config.get("batch_io_concurrency", DEFAULT_EXPORT_MAX_WORKERS)
            effective_io_conc = max(
                1, int(raw_io_conc if raw_io_conc is not None else DEFAULT_EXPORT_MAX_WORKERS)
            )
        else:
            effective_io_conc = max(1, int(io_concurrency))

        cache_sem = asyncio.Semaphore(effective_io_conc)

        def _load_meta_sync(project: str) -> Dict:
            if getattr(storage.load_project_metadata, "__module__", "") != "utils.storage_modules.project_store":
                return storage.load_project_metadata(project) or {}
            return (
                storage.load_resolved_project_metadata(project)
                or storage.load_project_metadata(project)
                or {}
            )

        async def _ensure_project_metas(projects_to_load: List[str]) -> None:
            with window_ctx.lock:
                existing_projects = set(window_ctx.project_meta.keys())
            missing = [p for p in dict.fromkeys(projects_to_load) if p and p not in existing_projects]
            if not missing:
                return

            async def _load_one(project: str) -> Tuple[str, Dict]:
                async with cache_sem:
                    try:
                        meta = await asyncio.to_thread(_load_meta_sync, project)
                    except Exception as e:
                        logger.warning(f"Batch: failed loading project metadata for {project}: {e}")
                        meta = {}
                    return project, meta

            loaded_metas = await asyncio.gather(*(_load_one(p) for p in missing))
            with window_ctx.lock:
                for project, meta in loaded_metas:
                    window_ctx.project_meta.setdefault(project, meta)

        if group_request_counts is not None:
            counts = dict(group_request_counts)
            target_names = dict(group_target_names or {})
        elif window_ctx.group_request_counts is not None:
            counts = dict(window_ctx.group_request_counts)
            target_names = dict(window_ctx.group_target_names)
        else:
            # Fallback for standalone direct callers of _resolve_window_caches(items, config, window_ctx).
            await _ensure_project_metas([it.get("project_name") or "" for it in items])
            counts = {}
            target_names = {}
            for it in items:
                project = it.get("project_name") or ""
                if not project:
                    continue
                with window_ctx.lock:
                    proj_meta = window_ctx.project_meta.get(project) or {}
                _, target_code, target_name, _, model = _resolve_item_routing(it, proj_meta, config)
                group_key = (project, target_code, model)
                counts[group_key] = counts.get(group_key, 0) + 1
                target_names.setdefault(group_key, target_name)

        if not counts:
            return

        # Ensure project metadata is loaded concurrently for every project present in counts.
        await _ensure_project_metas([gkey[0] for gkey in counts])

        async def _resolve_group(group_key: tuple, planned_requests: int) -> None:
            project, target_code, model = group_key
            if planned_requests <= 0:
                with window_ctx.lock:
                    window_ctx.caches[group_key] = None
                return

            if not is_model_cache_supported(model):
                with window_ctx.lock:
                    window_ctx.caches[group_key] = None
                return

            async with cache_sem:
                with window_ctx.lock:
                    proj_meta = copy.deepcopy(window_ctx.project_meta.get(project) or {})
                target_name = target_names.get(group_key) or proj_meta.get("target_language", "Greek")

                has_warm_meta = bool(
                    proj_meta.get("context_cache_name") or proj_meta.get("context_cache_slots")
                )
                if planned_requests < min_requests and not has_warm_meta:
                    # Single-request group with no warm cache: skip explicit cache creation
                    # so storage fees do not outweigh token savings; Stage 2 compiles uncached.
                    with window_ctx.lock:
                        window_ctx.caches[group_key] = None
                    return

                try:
                    bible_cached = await asyncio.to_thread(
                        compile_bible,
                        project,
                        proj_meta,
                        model,
                        target_language=target_name,
                        explicit_cache=True,
                    )
                except Exception as e:
                    logger.warning(f"Batch: explicit cache bible compilation failed for {group_key}: {e}")
                    with window_ctx.lock:
                        window_ctx.caches[group_key] = None
                    return

                japanese_work = is_japanese_work(proj_meta)
                warm_name = get_active_cache_name(
                    proj_meta,
                    model,
                    target_language=target_name,
                    structured=bible_cached.structured,
                    ttl_seconds=batch_ttl,
                    expiry_margin_seconds=batch_margin,
                    japanese_work=japanese_work,
                    system_instruction=bible_cached.system_instruction,
                )
                resolved_cache_name: Optional[str] = None
                if warm_name is not None or planned_requests >= min_requests:
                    try:
                        cache_meta_copy = copy.deepcopy(proj_meta)
                        cache_info = await get_or_create_cache_async(
                            cache_meta_copy,
                            model,
                            bible_cached.system_instruction,
                            target_language=target_name,
                            structured=bible_cached.structured,
                            japanese_work=japanese_work,
                            ttl_seconds=batch_ttl,
                            expiry_margin_seconds=batch_margin,
                            project_name=project,
                        )
                        updated_cache_meta = None
                        if isinstance(cache_info, tuple):
                            resolved_cache_name = cache_info[0]
                            if len(cache_info) > 1 and isinstance(cache_info[1], dict):
                                updated_cache_meta = cache_info[1]
                        elif isinstance(cache_info, dict):
                            resolved_cache_name = (
                                cache_info.get("name") or cache_info.get("context_cache_name")
                            )
                            updated_cache_meta = cache_info
                        else:
                            resolved_cache_name = cache_info

                        if updated_cache_meta is not None:
                            slot_key = _make_slot_key(model, target_name, bible_cached.structured)
                            with window_ctx.lock:
                                current_meta = window_ctx.project_meta.get(project) or {}
                                merged_meta = dict(current_meta)
                                incoming_slots = updated_cache_meta.get("context_cache_slots")
                                if isinstance(incoming_slots, dict):
                                    existing_slots = merged_meta.get("context_cache_slots")
                                    merged_slots = (
                                        copy.deepcopy(existing_slots)
                                        if isinstance(existing_slots, dict)
                                        else {}
                                    )
                                    if slot_key in incoming_slots:
                                        merged_slots[slot_key] = copy.deepcopy(incoming_slots[slot_key])
                                    for sk, sv in incoming_slots.items():
                                        if sk != slot_key and sk not in merged_slots:
                                            merged_slots[sk] = copy.deepcopy(sv)
                                    if merged_slots or "context_cache_slots" in merged_meta:
                                        merged_meta["context_cache_slots"] = merged_slots

                                allow_legacy = bool(resolved_cache_name) or (
                                    merged_meta.get("context_cache_name") is None
                                )
                                if allow_legacy:
                                    for key in _LEGACY_CACHE_METADATA_KEYS:
                                        if key in updated_cache_meta:
                                            merged_meta[key] = copy.deepcopy(updated_cache_meta[key])
                                window_ctx.project_meta[project] = merged_meta
                                proj_meta = copy.deepcopy(merged_meta)
                    except Exception as ce:
                        logger.warning(
                            f"Batch: context cache setup skipped for {project} ({target_code}, {model}): {ce}"
                        )
                        resolved_cache_name = None

                if resolved_cache_name:
                    with window_ctx.lock:
                        window_ctx.caches[group_key] = resolved_cache_name
                        window_ctx.bibles[group_key] = bible_cached
                        window_ctx.cache_group_info[group_key] = (target_name, bible_cached.structured)
                    logger.info(
                        f"Batch: using Gemini context cache '{resolved_cache_name}' for "
                        f"{project} ({target_code}, {model}, {planned_requests} request(s), ttl={batch_ttl}s)."
                    )
                else:
                    terms = (bible_cached.glossary or {}).get("terms") or []
                    if not bible_cached.glossary_in_system or len(terms) <= SYSTEM_GLOSSARY_LIMIT:
                        uncached_bible = bible_cached
                    else:
                        uncached_bible = await asyncio.to_thread(
                            compile_bible,
                            project,
                            proj_meta,
                            model,
                            target_language=target_name,
                            explicit_cache=False,
                        )
                    with window_ctx.lock:
                        window_ctx.caches[group_key] = None
                        window_ctx.bibles[group_key] = uncached_bible

        await asyncio.gather(
            *(_resolve_group(group_key, planned_requests) for group_key, planned_requests in counts.items())
        )

    @staticmethod
    async def _invalidate_stale_batch_caches(
        window_ctx: _WindowContext,
        attached_groups: Dict[tuple, str],
        error_text: str,
    ) -> Set[tuple]:
        """Invalidate stale explicit cache slots referenced by a Gemini error (or all attached slots)."""
        from utils.cache_manager import (
            _make_slot_key,
            invalidate_cache_slot,
            persist_cache_metadata_async,
        )

        err_lower = (error_text or "").lower()
        matched = {
            gkey: cname
            for gkey, cname in attached_groups.items()
            if cname and cname.lower() in err_lower
        }
        targets = matched or dict(attached_groups)
        invalidated: Set[tuple] = set()

        for gkey, cname in targets.items():
            project, _target_code, model = gkey
            with window_ctx.lock:
                target_name, structured = window_ctx.cache_group_info.get(gkey, ("", None))
                window_ctx.caches[gkey] = None
            invalidated.add(gkey)
            try:
                with window_ctx.lock:
                    has_meta = isinstance(window_ctx.project_meta.get(project), dict)
                if not has_meta:
                    loaded_meta = await asyncio.to_thread(storage.load_project_metadata, project) or {}
                    with window_ctx.lock:
                        if not isinstance(window_ctx.project_meta.get(project), dict):
                            window_ctx.project_meta[project] = loaded_meta
                with window_ctx.lock:
                    meta_ref = window_ctx.project_meta.get(project)
                    if not isinstance(meta_ref, dict):
                        meta_ref = {}
                        window_ctx.project_meta[project] = meta_ref
                    invalidate_cache_slot(
                        meta_ref,
                        model,
                        target_language=target_name or None,
                        structured=structured,
                        stale_cache_name=cname,
                    )
                    slot_key = _make_slot_key(
                        model,
                        target_name or meta_ref.get("target_language", ""),
                        structured,
                    )
                    meta_snapshot = copy.deepcopy(meta_ref)
                await persist_cache_metadata_async(project, meta_snapshot, slot_key=slot_key)
            except Exception as inv_err:
                logger.warning(
                    f"Batch: failed to persist invalidated cache slot for {project} ({cname}): {inv_err}"
                )
        return invalidated

    @staticmethod
    def _cached_request_model(
        model: str, attached_groups: Dict[tuple, str]
    ) -> Tuple[str, Dict[tuple, str]]:
        """The model name to submit under, and the caches that can ride along.

        A cache made for a ``-latest`` alias belongs to the concrete version behind it, and Gemini refuses a
        request that names the alias. One batch has one model, so a cache of any other version is left out.
        """
        from utils.cache_manager import get_cache_bound_model
        bound = {gkey: get_cache_bound_model(name) or model for gkey, name in attached_groups.items()}
        request_model = next(iter(bound.values()), model)
        return request_model, {g: n for g, n in attached_groups.items() if bound[g] == request_model}

    @staticmethod
    async def _cancel_remote_batch(client, name: Optional[str]) -> None:
        """Best effort: stop a batch whose items go back to the queue, so they are not billed twice."""
        if not name:
            return
        try:
            await asyncio.to_thread(client.batches.cancel, name=name)
        except Exception as e:
            logger.warning(f"Batch {name}: could not cancel the abandoned job ({e}).")

    # -- driver -------------------------------------------------------------

    async def run_once(self, config: Dict) -> int:
        from utils.executors import DEFAULT_EXPORT_MAX_WORKERS, run_in_export_executor

        if not config.get("batch_api_enabled", False):
            return 0
        # Paused queue, or the Gemini API does not take the queue now (services/engine_policy.py): no model calls.
        from services import engine_policy
        if config.get("queue_worker_paused", False) or not engine_policy.takes_queue("model", config):
            return 0
        if await asyncio.to_thread(self._over_budget, config):
            logger.info("Batch: daily budget cap reached; deferring backlog drain.")
            return 0
        items = await asyncio.to_thread(self.queue.claim_backlog_window, config.get("batch_window_size", 200))
        if not items:
            return 0
        try:
            from google import genai
            from utils.gemini_clients import shared_client
            client = shared_client(genai.Client, "batch", genai.Client)
        except Exception as e:
            logger.warning(f"Batch API client unavailable ({e}); skipping batch run.")
            for it in items:
                await asyncio.to_thread(self.queue.repend, it["id"])
            return 0
        logger.info(f"Batch: claimed {len(items)} backlog item(s) for batch submission.")

        default_model = config.get("default_translation_model", "gemini-flash-lite-latest")
        raw_io_conc = config.get("batch_io_concurrency", DEFAULT_EXPORT_MAX_WORKERS)
        io_concurrency = max(1, int(raw_io_conc if raw_io_conc is not None else DEFAULT_EXPORT_MAX_WORKERS))

        window_ctx = _WindowContext()
        self._window_ctx = window_ctx
        try:
            plan_sem = asyncio.Semaphore(io_concurrency)
            custom_plan_item = (
                getattr(self._plan_item, "__func__", None) is not BatchTranslator._plan_item
            )

            async def _complete_locally(it: Dict, plan: _ItemPlan):
                # 100% TM-hit (or already-translated) episode: finalize and complete locally
                # without calling Gemini or re-pending into a loop.
                try:
                    stats = await asyncio.to_thread(self._finalize_item, plan)
                    if not stats["ok"]:
                        logger.info(
                            f"Batch: item {it['id']} had {stats['gap_count']} gap line(s) (>20%); re-pending."
                        )
                        await asyncio.to_thread(self.queue.repend, it["id"])
                        return ("repended", it, None, [])
                    review_count = await run_in_export_executor(self._write_target, plan, stats)
                    await asyncio.to_thread(
                        self.queue.update_status,
                        it["id"],
                        status="completed",
                        completed_at=datetime.now(timezone.utc).isoformat(),
                        review_count=review_count,
                    )
                    return ("local_completed", it, plan, [])
                except Exception as e:
                    logger.warning(f"Batch: local completion failed for {it['id']}: {e}")
                    await asyncio.to_thread(self.queue.repend, it["id"])
                    return ("repended", it, None, [])

            if custom_plan_item:
                async def _plan_one_custom(it: Dict):
                    async with plan_sem:
                        try:
                            plan, reqs = await asyncio.to_thread(self._plan_item, it, config)
                        except Exception as e:
                            logger.warning(f"Batch: planning failed for {it['id']}: {e}")
                            plan, reqs = None, []
                        if not plan:
                            await asyncio.to_thread(self.queue.repend, it["id"])
                            return ("repended", it, None, [])
                        return ("custom_planned", it, plan, reqs)

                custom_results = await asyncio.gather(*(_plan_one_custom(it) for it in items))

                group_request_counts: Dict[tuple, int] = {}
                group_target_names: Dict[tuple, str] = {}
                for status, it, plan, reqs in custom_results:
                    if status == "custom_planned" and plan is not None and reqs:
                        effective_model = plan.model or default_model
                        gkey = (plan.item["project_name"], plan.target_code, effective_model)
                        group_request_counts[gkey] = group_request_counts.get(gkey, 0) + len(reqs)
                        if plan.target_name:
                            group_target_names.setdefault(gkey, plan.target_name)

                window_ctx.group_request_counts = group_request_counts
                window_ctx.group_target_names = group_target_names
                await self._resolve_window_caches(items, config, window_ctx)

                async def _finish_custom(entry):
                    status, it, plan, reqs = entry
                    if status != "custom_planned" or plan is None:
                        return ("repended", it, None, [])
                    if not reqs:
                        async with plan_sem:
                            return await _complete_locally(it, plan)
                    return ("planned", it, plan, reqs)

                planned_results = await asyncio.gather(*(_finish_custom(e) for e in custom_results))
            else:
                # Stage 1A: concurrent pre-dedup preparation across all claimed items.
                async def _prepare_one_dedup(it: Dict):
                    async with plan_sem:
                        try:
                            prepared = await asyncio.to_thread(self._prepare_item_for_dedup, it, config)
                        except Exception as e:
                            logger.warning(f"Batch: planning failed for {it['id']}: {e}")
                            prepared = None
                        if prepared is None:
                            await asyncio.to_thread(self.queue.repend, it["id"])
                            return None
                        return prepared

                prepared_slots = await asyncio.gather(*(_prepare_one_dedup(it) for it in items))
                prepared_items = [p for p in prepared_slots if p is not None]

                # Cross-episode dedup barrier in deterministic claimed `items` order.
                window_ctx.cross_episode_followers = self._deduplicate_window_cues(
                    prepared_items, default_model
                )

                # Stage 1B: concurrent chunking and TM semantic search on post-dedup cues.
                async def _chunk_one(prepared: _PreparedItem):
                    async with plan_sem:
                        try:
                            return await asyncio.to_thread(self._build_prepared_chunks, prepared, config)
                        except Exception as e:
                            logger.warning(f"Batch: planning failed for {prepared.item['id']}: {e}")
                            await asyncio.to_thread(self.queue.repend, prepared.item["id"])
                            return None

                chunked_slots = await asyncio.gather(*(_chunk_one(p) for p in prepared_items))
                chunked_items = [p for p in chunked_slots if p is not None]

                # Count exact planned LLM requests per (project, target_code, model),
                # excluding failed loads and 0-request (100% TM-hit / deduped / translated) items.
                group_request_counts = {}
                group_target_names = {}
                for payload in chunked_items:
                    if payload.planned_request_count > 0:
                        gkey = (payload.project, payload.target_code, payload.model)
                        group_request_counts[gkey] = (
                            group_request_counts.get(gkey, 0) + payload.planned_request_count
                        )
                        group_target_names.setdefault(gkey, payload.target_name)

                window_ctx.group_request_counts = group_request_counts
                window_ctx.group_target_names = group_target_names

                # Resolve explicit context caches per (project, target_code, model) between Stage 1
                # and Stage 2 using planned LLM request counts.
                await self._resolve_window_caches(items, config, window_ctx)

                # Stage 2: assemble final prompts using resolved window_ctx.bibles[group_key],
                # and complete 0-request items locally (unless waiting on cross-episode fan-out).
                async def _assemble_one(prepared: _PreparedItem):
                    it = prepared.item
                    async with plan_sem:
                        try:
                            plan, reqs = await asyncio.to_thread(
                                self._assemble_prepared_item, prepared, config
                            )
                        except Exception as e:
                            logger.warning(f"Batch: planning failed for {it['id']}: {e}")
                            plan, reqs = None, []
                        if not plan:
                            await asyncio.to_thread(self.queue.repend, it["id"])
                            return ("repended", it, None, [])
                        if not reqs and not prepared.has_cross_episode_deps:
                            return await _complete_locally(it, plan)
                        return ("planned", it, plan, reqs)

                planned_results = await asyncio.gather(*(_assemble_one(p) for p in chunked_items))

            # Group planned items by resolved model in deterministic `items` order so
            # Gemini inline batch responses remain strictly index-aligned and one
            # model's batch quota exhaustion does not block other models.
            model_groups: Dict[str, Dict[str, Any]] = {}
            local_applied = 0
            total_remote_plans = 0
            for status, it, plan, reqs in planned_results:
                if status == "local_completed" and plan is not None:
                    window_ctx.completed_plans.append(plan)
                    local_applied += 1
                    continue
                if status != "planned" or plan is None:
                    continue
                effective_model = plan.model or default_model
                group = model_groups.get(effective_model)
                if group is None:
                    group = {"plans": {}, "entries": []}
                    model_groups[effective_model] = group
                group["plans"][it["id"]] = plan
                total_remote_plans += 1
                group_key = (plan.item["project_name"], plan.target_code, effective_model)
                for req in reqs:
                    group["entries"].append((group_key, len(group["entries"]), it["id"], req))

            if not model_groups:
                return local_applied

            from utils.api_call_wrapper import rate_limited_call
            from utils.gemini_models import is_stale_cache_error
            from utils.rate_limiter import DailyLimitExhausted, batch_per_model_rate_limiter

            poll = max(30, int(config.get("batch_poll_seconds", 120) or 120))
            raw_max_err = config.get("batch_poll_max_consecutive_errors", 5)
            max_consecutive_errors = max(1, int(raw_max_err if raw_max_err is not None else 5))
            raw_max_wait = config.get("batch_max_wait_seconds", DEFAULT_BATCH_MAX_WAIT_SECONDS)
            max_wait_seconds = (
                float(raw_max_wait)
                if (raw_max_wait is not None and float(raw_max_wait) > 0)
                else float(DEFAULT_BATCH_MAX_WAIT_SECONDS)
            )
            max_polls = max(240, int(max_wait_seconds // poll) + 1)

            # Share one finalization semaphore across all concurrent model groups so total
            # disk and export I/O stays bounded by `batch_io_concurrency`.
            finalize_sem = asyncio.Semaphore(io_concurrency)

            async def _run_model_group(submit_model: str, group: Dict[str, Any]) -> Dict[str, Any]:
                model_plans: Dict[str, _ItemPlan] = group["plans"]
                # Keep the requests of one (project, target_code, model) together, in their original order:
                # uncached ones then share a prompt prefix. `ordered` and the payload stay index-aligned.
                entries = sorted(group["entries"], key=lambda entry: (entry[0], entry[1]))
                ordered: List = [(item_id, req) for _gkey, _seq, item_id, req in entries]
                if not ordered:
                    logger.warning(
                        f"Batch: model group {submit_model} has no runnable requests "
                        f"for {len(model_plans)} dependent item(s); re-pending."
                    )
                    await asyncio.to_thread(self._repend_items, list(model_plans))
                    return {
                        "submitted": False,
                        "daily_exhausted": None,
                        "completed_plans": [],
                        "applied": 0,
                    }
                attached_groups: Dict[tuple, str] = {}
                with window_ctx.lock:
                    for gkey in dict.fromkeys(entry[0] for entry in entries):
                        if window_ctx.caches.get(gkey):
                            attached_groups[gkey] = window_ctx.caches[gkey]
                limiter = batch_per_model_rate_limiter.get_limiter(submit_model)

                def _build_create_call(entries=entries, attached=attached_groups, alias=submit_model):
                    request_model, usable = self._cached_request_model(alias, attached)
                    payload = []
                    for gkey, _seq, _item_id, req in entries:
                        if usable.get(gkey):
                            payload.append(self._to_inline_request(req, request_model, cache_name=usable[gkey]))
                        else:
                            payload.append(self._to_inline_request(req, request_model))
                    return lambda: asyncio.to_thread(client.batches.create, model=request_model, src=payload)

                from utils.cache_manager import pin_cache_names

                with pin_cache_names(attached_groups.values()):
                    try:
                        try:
                            job = await rate_limited_call(_build_create_call(), rate_limiter=limiter)
                        except Exception as first_exc:
                            if not (attached_groups and is_stale_cache_error(first_exc)):
                                raise
                            logger.warning(
                                f"Batch submit rejected due to stale Gemini context cache "
                                f"({str(first_exc)[:160]}); invalidating cache slot(s) and retrying uncached."
                            )
                            for gkey in await self._invalidate_stale_batch_caches(
                                window_ctx, attached_groups, str(first_exc)
                            ):
                                attached_groups.pop(gkey, None)
                            job = await rate_limited_call(_build_create_call(), rate_limiter=limiter)
                        name = getattr(job, "name", None)
                    except DailyLimitExhausted as e:
                        logger.warning(
                            f"Batch submit halted by batch daily quota exhaustion for model {submit_model} ({e}); "
                            f"deferring {len(model_plans)} item(s) until batch quota resets."
                        )
                        await asyncio.to_thread(
                            self._defer_daily_limit_items,
                            model_plans,
                            str(e),
                            e.reset_time,
                        )
                        return {
                            "submitted": False,
                            "daily_exhausted": e,
                            "completed_plans": [],
                            "applied": 0,
                        }
                    except Exception as e:
                        err = str(e)
                        if "FAILED_PRECONDITION" in err or "Precondition check failed" in err:
                            logger.error(
                                "Batch API unavailable: FAILED_PRECONDITION — the Gemini Batch API "
                                "requires a Google Cloud project with billing enabled (not a simple API key). "
                                "Disable batch_api_enabled in Settings or upgrade to a Cloud project key. "
                                f"Re-pending {len(model_plans)} item(s) for the live worker."
                            )
                        else:
                            logger.error(f"Batch submit failed for {submit_model} ({e}); re-pending {len(model_plans)} item(s).")
                        await asyncio.to_thread(self._repend_items, list(model_plans))
                        return {
                            "submitted": False,
                            "daily_exhausted": None,
                            "completed_plans": [],
                            "applied": 0,
                        }

                    group_completed_plans: List[_ItemPlan] = []
                    group_applied = 0
                    handled_ids: Set[str] = set()

                    try:
                        # Poll (bounded by consecutive error cap, wall-clock timeout, non-retryable 4xx, and an iteration safety cap).
                        # Deliberately NOT routed through any rate limiter so status polls never consume daily counts.
                        poll_started = time.monotonic()
                        consecutive_errors = 0
                        completed_job = None
                        for _ in range(max_polls):
                            elapsed = time.monotonic() - poll_started
                            if elapsed >= max_wait_seconds:
                                logger.error(
                                    f"Batch {name} exceeded max wait ({max_wait_seconds:.0f}s); "
                                    f"re-pending {len(model_plans)} item(s)."
                                )
                                await self._cancel_remote_batch(client, name)
                                await asyncio.to_thread(self._repend_items, list(model_plans))
                                handled_ids.update(model_plans)
                                break
                            await asyncio.sleep(min(poll, max_wait_seconds - elapsed))
                            try:
                                job = await asyncio.to_thread(client.batches.get, name=name)
                            except Exception as e:
                                if self._is_non_retryable_poll_error(e):
                                    logger.error(
                                        f"Batch {name} hit non-retryable poll error ({e}); "
                                        f"re-pending {len(model_plans)} item(s)."
                                    )
                                    await asyncio.to_thread(self._repend_items, list(model_plans))
                                    handled_ids.update(model_plans)
                                    break
                                consecutive_errors += 1
                                if consecutive_errors >= max_consecutive_errors:
                                    logger.error(
                                        f"Batch {name} hit {consecutive_errors} consecutive poll error(s) "
                                        f"(cap={max_consecutive_errors}, last={e}); re-pending {len(model_plans)} item(s)."
                                    )
                                    await self._cancel_remote_batch(client, name)
                                    await asyncio.to_thread(self._repend_items, list(model_plans))
                                    handled_ids.update(model_plans)
                                    break
                                logger.warning(
                                    f"Batch poll error ({consecutive_errors}/{max_consecutive_errors}) ({e}); will retry."
                                )
                                continue
                            consecutive_errors = 0
                            state = str(getattr(job, "state", "")).upper()
                            if any(s in state for s in ("SUCCEEDED", "COMPLETED", "DONE")):
                                completed_job = job
                                break
                            if any(s in state for s in ("FAILED", "CANCELLED", "EXPIRED", "ERROR")):
                                job_err = getattr(job, "error", None)
                                if attached_groups and job_err and is_stale_cache_error(Exception(str(job_err))):
                                    logger.warning(
                                        f"Batch {name} failed with stale cache error ({str(job_err)[:160]}); "
                                        "invalidating cache slot(s) before re-pending."
                                    )
                                    await self._invalidate_stale_batch_caches(window_ctx, attached_groups, str(job_err))
                                logger.error(f"Batch {name} state {state}; re-pending.")
                                await asyncio.to_thread(self._repend_items, list(model_plans))
                                handled_ids.update(model_plans)
                                break
                        else:
                            await self._cancel_remote_batch(client, name)
                            await asyncio.to_thread(self._repend_items, list(model_plans))
                            handled_ids.update(model_plans)
                    except Exception as group_err:
                        remaining_ids = [item_id for item_id in model_plans if item_id not in handled_ids]
                        logger.error(
                            f"Batch: unexpected error in model group {submit_model} ({group_err}); "
                            f"re-pending {len(remaining_ids)} remaining item(s)."
                        )
                        if remaining_ids:
                            try:
                                await asyncio.to_thread(self._repend_items, remaining_ids)
                            except Exception as repend_err:
                                logger.warning(
                                    f"Batch: failed re-pending remaining items for {submit_model}: {repend_err}"
                                )
                        return {
                            "submitted": True,
                            "daily_exhausted": None,
                            "completed_plans": group_completed_plans,
                            "applied": group_applied,
                        }

                try:

                    if completed_job is None:
                        return {
                            "submitted": True,
                            "daily_exhausted": None,
                            "completed_plans": [],
                            "applied": 0,
                        }

                    # Extract inline responses (ordered, index-aligned to `ordered`).
                    dest = getattr(completed_job, "dest", None)
                    inlined = getattr(dest, "inlined_responses", None) if dest else None
                    if inlined is None:
                        inlined = getattr(completed_job, "inlined_responses", None) or []
                    inlined = list(inlined)

                    if len(inlined) != len(ordered):
                        logger.warning(
                            f"Batch: response count {len(inlined)} != request count {len(ordered)}; "
                            "re-pending all (cannot safely correlate by order)."
                        )
                        await asyncio.to_thread(self._repend_items, list(model_plans))
                        handled_ids.update(model_plans)
                        return {
                            "submitted": True,
                            "daily_exhausted": None,
                            "completed_plans": [],
                            "applied": 0,
                        }

                    await asyncio.to_thread(self._apply_inlined_responses, ordered, inlined, model_plans, submit_model)
                    if window_ctx.cross_episode_followers:
                        await asyncio.to_thread(
                            self._apply_cross_episode_fanout,
                            model_plans,
                            window_ctx.cross_episode_followers,
                        )

                    # Finalize & export each item with bounded concurrency; update queue status in deterministic order.
                    async def _finalize_one(item_id: str, plan: _ItemPlan):
                        async with finalize_sem:
                            try:
                                if plan.scenes_applied < plan.n_scenes:
                                    return ("repend", item_id, plan, None)
                                stats = await asyncio.to_thread(self._finalize_item, plan)
                                if not stats["ok"]:
                                    logger.info(
                                        f"Batch: item {item_id} had {stats['gap_count']} gap line(s) (>20%); re-pending."
                                    )
                                    await asyncio.to_thread(self._save_partial_translations, plan)
                                    return ("repend", item_id, plan, None)
                                # Reuse the stats we just computed — avoids a second (non-idempotent)
                                # finalize pass that would double-append drift notes to review_issues.
                                review_count = await run_in_export_executor(self._write_target, plan, stats)
                                return ("completed", item_id, plan, review_count)
                            except Exception as e:
                                logger.warning(f"Batch: finalization failed for {item_id}: {e}; re-pending.")
                                return ("repend", item_id, plan, None)

                    finalized_results = await asyncio.gather(
                        *(_finalize_one(item_id, plan) for item_id, plan in model_plans.items())
                    )
                    for outcome, item_id, plan, review_count in finalized_results:
                        if outcome == "completed":
                            await asyncio.to_thread(
                                self.queue.update_status,
                                item_id,
                                status="completed",
                                completed_at=datetime.now(timezone.utc).isoformat(),
                                review_count=review_count,
                            )
                            group_completed_plans.append(plan)
                            group_applied += 1
                        else:
                            await asyncio.to_thread(self.queue.repend, item_id)
                        handled_ids.add(item_id)
                except Exception as group_err:
                    remaining_ids = [item_id for item_id in model_plans if item_id not in handled_ids]
                    logger.error(
                        f"Batch: unexpected error in model group {submit_model} ({group_err}); "
                        f"re-pending {len(remaining_ids)} remaining item(s)."
                    )
                    if remaining_ids:
                        try:
                            await asyncio.to_thread(self._repend_items, remaining_ids)
                        except Exception as repend_err:
                            logger.warning(
                                f"Batch: failed re-pending remaining items for {submit_model}: {repend_err}"
                            )

                return {
                    "submitted": True,
                    "daily_exhausted": None,
                    "completed_plans": group_completed_plans,
                    "applied": group_applied,
                }

            group_results = await asyncio.gather(
                *(_run_model_group(submit_model, group) for submit_model, group in model_groups.items())
            )

            applied = 0
            submitted_any_group = False
            last_daily_exhausted: Optional[DailyLimitExhausted] = None
            for res in group_results:
                if res["submitted"]:
                    submitted_any_group = True
                if res["daily_exhausted"] is not None:
                    last_daily_exhausted = res["daily_exhausted"]
                if res["completed_plans"]:
                    window_ctx.completed_plans.extend(res["completed_plans"])
                applied += res["applied"]

            if not submitted_any_group and last_daily_exhausted is not None:
                raise last_daily_exhausted

            logger.info(f"Batch: applied {local_applied + applied}/{local_applied + total_remote_plans} item(s).")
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
