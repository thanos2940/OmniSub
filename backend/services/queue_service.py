import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from utils import skip_marker, storage
from utils.translation_queue import (
    TranslationQueue,
    PRIORITY_HIGH,
    PRIORITY_WEBHOOK,
    PRIORITY_MANUAL,
    PRIORITY_SYNC,
    PRIORITY_BACKLOG,
    PRIORITY_LOW,
    PRIORITY_RUN_NOW,
    KIND_TRANSLATION,
    KIND_EXTRACTION,
    KIND_EXPORT_RETRY,
)

logger = logging.getLogger(__name__)


def get_queue(db_path: Optional[Union[str, Path]] = None) -> TranslationQueue:
    """Return a TranslationQueue instance pointing to db_path (or default DB_FILE)."""
    if db_path:
        return TranslationQueue(Path(db_path))
    return TranslationQueue()


def _wake_worker() -> None:
    try:
        from services.background_worker import worker
        worker.trigger()
    except ImportError as e:
        logger.warning(f"Could not trigger background worker (this is normal during startup or in tests): {e}")


def _wake_runner() -> None:
    """A watching agent runner takes the new translation now rather than at its next minute."""
    try:
        from services import agent_runner
        agent_runner.nudge()
    except Exception as e:  # never let a wake-up break an enqueue
        logger.debug(f"Could not nudge the agent runner: {e}")


# An explicit request for one episode: allowed even for a project set to Ignored.
EXPLICIT_PRIORITIES = (PRIORITY_MANUAL, PRIORITY_RUN_NOW)


def skips_ignored(project_meta: Optional[Dict], priority: int, options: Optional[Dict] = None) -> bool:
    """True when an Ignored project must not get this work.

    Ignored stops automatic work (webhook, sync, backlog); an explicit request for an
    episode (Translate, Run Now, an on-demand request, or ``force``) still goes through.
    """
    return (storage.resolve_project_priority(project_meta) == "ignored"
            and priority not in EXPLICIT_PRIORITIES
            and not (options or {}).get("force"))


def enqueue_translation(project_name: str, episode_name: str, priority: int = PRIORITY_MANUAL, options: Optional[Dict] = None,
                        lang: str = "", delay_seconds: int = 0, next_retry_at: Optional[str] = None) -> str:
    """Enqueue an episode for translation (target language ``lang``, '' = primary) and wake the worker."""
    if not project_name or not str(project_name).strip() or not episode_name or not str(episode_name).strip():
        logger.warning(f"Skipping enqueue_translation with empty project ({project_name!r}) or episode ({episode_name!r})")
        return ""

    proj_meta = storage.load_project_metadata(project_name) or {}
    if skips_ignored(proj_meta, priority, options):
        logger.info(f"Project '{project_name}' is ignored; not queueing {episode_name} (priority {priority}).")
        return ""

    opts = dict(options or {})
    tier = storage.resolve_project_priority(proj_meta)
    if priority not in EXPLICIT_PRIORITIES:
        opts["base_priority"] = priority
        if tier == "high":
            priority = PRIORITY_HIGH
        elif tier == "low":
            priority = PRIORITY_LOW

    queue = TranslationQueue()
    item_id = queue.enqueue(
        project_name.strip(), episode_name.strip(), priority, opts, lang,
        KIND_TRANSLATION, next_retry_at=next_retry_at, delay_seconds=delay_seconds
    )
    _wake_worker()
    _wake_runner()
    return item_id


# Captured so batch callers can still honor test monkeypatches on enqueue_translation.
_ORIG_ENQUEUE_TRANSLATION = enqueue_translation


def _enqueue_translations_batch(
    items: Sequence[Dict[str, Any]],
    *,
    project_metadata: Optional[Dict[str, Optional[Dict]]] = None,
    queue: Optional[TranslationQueue] = None,
) -> List[Tuple[str, str]]:
    """Batch-enqueue translation items and return ``(project_name, item_id)`` pairs."""
    if not items:
        return []

    if enqueue_translation is not _ORIG_ENQUEUE_TRANSLATION:
        pairs: List[Tuple[str, str]] = []
        for raw in items:
            proj = raw.get("project_name", "")
            ep = raw.get("episode_name", "")
            prio = raw.get("priority", PRIORITY_MANUAL)
            opts = raw.get("options")
            lang = raw.get("lang") or ""
            delay_seconds = raw.get("delay_seconds", 0)
            next_retry_at = raw.get("next_retry_at")
            if not lang and not delay_seconds and next_retry_at is None:
                item_id = enqueue_translation(proj, ep, prio, opts)
            else:
                kwargs: Dict[str, Any] = {}
                if delay_seconds:
                    kwargs["delay_seconds"] = delay_seconds
                if next_retry_at is not None:
                    kwargs["next_retry_at"] = next_retry_at
                item_id = enqueue_translation(proj, ep, prio, opts, lang, **kwargs)
            if item_id:
                pairs.append((str(proj).strip(), item_id))
        return pairs

    meta_cache: Dict[str, Optional[Dict]] = dict(project_metadata) if project_metadata is not None else {}
    tier_cache: Dict[str, str] = {}
    prepared: List[Dict[str, Any]] = []

    for raw in items:
        project_name = raw.get("project_name", "")
        episode_name = raw.get("episode_name", "")
        if not project_name or not str(project_name).strip() or not episode_name or not str(episode_name).strip():
            logger.warning(
                f"Skipping enqueue_translations item with empty project ({project_name!r}) or episode ({episode_name!r})"
            )
            continue

        proj_clean = str(project_name).strip()
        ep_clean = str(episode_name).strip()
        priority = raw.get("priority", PRIORITY_MANUAL)
        options = raw.get("options")
        lang = raw.get("lang") or ""
        delay_seconds = raw.get("delay_seconds", 0)
        next_retry_at = raw.get("next_retry_at")

        if proj_clean not in meta_cache:
            meta_cache[proj_clean] = storage.load_project_metadata(proj_clean)
        proj_meta = meta_cache[proj_clean] or {}

        if proj_clean not in tier_cache:
            tier_cache[proj_clean] = storage.resolve_project_priority(proj_meta)
        tier = tier_cache[proj_clean]

        if skips_ignored(proj_meta, priority, options):
            logger.info(f"Project '{proj_clean}' is ignored; not queueing {ep_clean} (priority {priority}).")
            continue

        opts = dict(options or {})
        if priority not in EXPLICIT_PRIORITIES:
            opts["base_priority"] = priority
            if tier == "high":
                priority = PRIORITY_HIGH
            elif tier == "low":
                priority = PRIORITY_LOW

        prepared.append({
            "project_name": proj_clean,
            "episode_name": ep_clean,
            "priority": priority,
            "options": opts,
            "lang": lang,
            "kind": KIND_TRANSLATION,
            "next_retry_at": next_retry_at,
            "delay_seconds": delay_seconds,
        })

    if not prepared:
        return []

    q = queue if queue is not None else TranslationQueue()
    item_ids = q.enqueue_many(prepared)
    if item_ids:
        _wake_worker()
        _wake_runner()
    return [(p["project_name"], item_id) for p, item_id in zip(prepared, item_ids) if item_id]


def enqueue_translations(
    items: Sequence[Dict[str, Any]],
    *,
    project_metadata: Optional[Dict[str, Optional[Dict]]] = None,
    queue: Optional[TranslationQueue] = None,
) -> List[str]:
    """Batch-enqueue multiple translation items inside one SQLite transaction.

    Loads ``project.json`` at most once per project (reusing ``project_metadata`` when
    provided), applies ``skips_ignored`` and project priority tier rules, writes all items
    via ``TranslationQueue.enqueue_many``, and triggers ``_wake_worker`` / ``_wake_runner``
    once when at least one item is queued.
    """
    return [
        item_id
        for _, item_id in _enqueue_translations_batch(
            items,
            project_metadata=project_metadata,
            queue=queue,
        )
    ]


def enqueue_extraction(project_name: str, episode_name: str, priority: int, options: Dict) -> str:
    """Enqueue an embedded-subtitle extraction and wake the worker."""
    if not project_name or not str(project_name).strip() or not episode_name or not str(episode_name).strip():
        logger.warning(f"Skipping enqueue_extraction with empty project ({project_name!r}) or episode ({episode_name!r})")
        return ""
    proj_meta = storage.load_project_metadata(project_name) or {}
    if skips_ignored(proj_meta, priority, options):
        logger.info(f"Project '{project_name}' is ignored; not queueing extraction for {episode_name} (priority {priority}).")
        return ""

    opts = dict(options or {})
    tier = storage.resolve_project_priority(proj_meta)
    if priority not in EXPLICIT_PRIORITIES:
        opts["base_priority"] = priority
        if tier == "high":
            priority = PRIORITY_HIGH
        elif tier == "low":
            priority = PRIORITY_LOW

    queue = TranslationQueue()
    item_id = queue.enqueue(project_name.strip(), episode_name.strip(), priority, opts, "", KIND_EXTRACTION)
    _wake_worker()
    return item_id


def enqueue_export_retry(project_name: str, episode_name: str, target_path: str, lang: str = "",
                         priority: int = PRIORITY_SYNC, error: Optional[str] = None,
                         queue: Optional[TranslationQueue] = None) -> str:
    """Enqueue an export retry task and wake the worker."""
    if not project_name or not str(project_name).strip() or not episode_name or not str(episode_name).strip():
        logger.warning(f"Skipping enqueue_export_retry with empty project ({project_name!r}) or episode ({episode_name!r})")
        return ""
    q = queue if queue is not None else TranslationQueue()
    options = {
        "target_path": target_path,
        "lang": lang,
        "error": error,
    }
    item_id = q.enqueue(project_name.strip(), episode_name.strip(), priority, options, lang, KIND_EXPORT_RETRY)
    _wake_worker()
    return item_id


from utils.model_resolver import resolve_model

def _skip_marked(
    project_name: str,
    episode_name: str,
    cache: Optional[Dict[str, bool]] = None,
) -> bool:
    """The episode's video is under a folder with an .omnisub-skip file (utils/skip_marker.py)."""
    return skip_marker.episode_skipped(
        storage.load_episode_metadata(project_name, episode_name),
        cache=cache,
    )


def _collect_missing_items_for_project(
    project_name: str,
    priority: int,
    proj_meta: Dict,
    global_config: Dict,
    skip_cache: Dict[str, bool],
    *,
    use_prebuilt_index: bool = False,
    index_missing: Optional[List[str]] = None,
    index_episodes: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Collect queue item dicts for all untranslated, non-skipped episodes in ``project_name``."""
    model = resolve_model("translation", proj_meta)
    ai_provider = storage.get_project_setting(proj_meta, "ai_provider") or global_config.get("ai_provider", "cloud")

    from utils.language_codes import to_code
    target_names = storage.project_target_languages(proj_meta)
    primary_code = to_code(proj_meta.get("target_language", "English"))

    # Single-language project: keep the fast index path (Plan 03).
    if len(target_names) <= 1:
        options = {"model": model, "ai_provider": ai_provider}
        if use_prebuilt_index:
            missing = index_missing
        else:
            missing = None
            try:
                from utils import metadata_index
                if metadata_index.is_populated():
                    missing = [ep for (_p, ep) in metadata_index.list_untranslated(project_name)]
            except Exception:
                missing = None
        if missing is None:
            missing = []
            for ep_name in storage.list_episodes(project_name):
                ep_meta = storage.load_episode_metadata(project_name, ep_name)
                original_srt_exists = storage.original_subtitle_exists(project_name, ep_name)
                if original_srt_exists and (not storage.episode_has_target(ep_meta) or storage.episode_translation_is_stale(ep_meta)):
                    if not skip_marker.episode_skipped(ep_meta, cache=skip_cache):
                        missing.append(ep_name)
        else:
            if missing:
                ep_map = index_episodes
                if ep_map is None:
                    try:
                        from utils import metadata_index
                        ep_map = metadata_index.get_episodes_batch([(project_name, ep) for ep in missing])
                    except Exception:
                        ep_map = {}
                filtered_missing: List[str] = []
                for ep in missing:
                    ep_info = ep_map.get((project_name, ep))
                    indexed_media_path = ep_info.get("media_path") if ep_info is not None else None
                    if indexed_media_path is not None:
                        skipped = skip_marker.is_skipped(indexed_media_path, cache=skip_cache)
                    else:
                        skipped = _skip_marked(project_name, ep, cache=skip_cache)
                    if not skipped:
                        filtered_missing.append(ep)
                missing = filtered_missing
        return [
            {
                "project_name": project_name,
                "episode_name": ep_name,
                "priority": priority,
                "options": options,
            }
            for ep_name in missing
        ]

    # Multi-language project (Plan 15): one queue item per (episode, language).
    items: List[Dict[str, Any]] = []
    for ep_name in storage.list_episodes(project_name):
        original_srt_exists = storage.original_subtitle_exists(project_name, ep_name)
        if not original_srt_exists:
            continue
        ep_meta = storage.load_episode_metadata(project_name, ep_name)
        if skip_marker.episode_skipped(ep_meta, cache=skip_cache):
            continue
        for name in target_names:
            code = to_code(name)
            is_primary = (code == primary_code)
            lang_code_for_check = None if is_primary else code
            if storage.episode_has_target(ep_meta, lang_code_for_check) and not storage.episode_translation_is_stale(ep_meta, lang_code_for_check):
                continue
            opts = {"model": model, "ai_provider": ai_provider, "target_language_name": name}
            items.append({
                "project_name": project_name,
                "episode_name": ep_name,
                "priority": priority,
                "options": opts,
                "lang": "" if is_primary else code,
            })
    return items


def enqueue_missing_for_project(project_name: str, priority: int = PRIORITY_BACKLOG) -> List[str]:
    """Enqueue all missing episodes (original exists, target doesn't) for a project."""
    proj_meta = storage.load_project_metadata(project_name)
    if not proj_meta or proj_meta.get("arr_disabled", False):
        logger.info(f"Project {project_name} is disabled or missing; skipping bulk enqueue.")
        return []

    global_config = storage.load_global_config()
    skip_cache: Dict[str, bool] = {}
    items = _collect_missing_items_for_project(
        project_name,
        priority,
        proj_meta,
        global_config,
        skip_cache,
    )
    if not items:
        return []
    return enqueue_translations(items, project_metadata={project_name: proj_meta})


def enqueue_missing_for_library(priority: int = PRIORITY_BACKLOG) -> Dict[str, List[str]]:
    """Enqueue all missing episodes across all enabled projects in the library."""
    projects = storage.list_projects()
    if not projects:
        return {}

    global_config = storage.load_global_config()
    index_by_project: Optional[Dict[str, List[str]]] = None
    index_episodes: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None
    try:
        from utils import metadata_index
        if metadata_index.is_populated():
            all_missing_pairs = metadata_index.list_untranslated(None)
            index_by_project = {}
            for proj, ep in all_missing_pairs:
                index_by_project.setdefault(proj, []).append(ep)
            index_episodes = metadata_index.get_episodes_batch(all_missing_pairs) if all_missing_pairs else {}
    except Exception:
        index_by_project = None
        index_episodes = None

    skip_cache: Dict[str, bool] = {}
    project_meta_cache: Dict[str, Optional[Dict]] = {}
    batch_items: List[Dict[str, Any]] = []

    for project_name in projects:
        proj_meta = storage.load_project_metadata(project_name)
        project_meta_cache[project_name] = proj_meta
        if not proj_meta or proj_meta.get("arr_disabled", False):
            logger.info(f"Project {project_name} is disabled or missing; skipping bulk enqueue.")
            continue
        if skips_ignored(proj_meta, priority):
            logger.info(f"Project '{project_name}' is ignored; skipping bulk enqueue (priority {priority}).")
            continue

        proj_index_missing = index_by_project.get(project_name, []) if index_by_project is not None else None
        batch_items.extend(
            _collect_missing_items_for_project(
                project_name,
                priority,
                proj_meta,
                global_config,
                skip_cache,
                use_prebuilt_index=True,
                index_missing=proj_index_missing,
                index_episodes=index_episodes,
            )
        )

    if not batch_items:
        return {}

    pairs = _enqueue_translations_batch(batch_items, project_metadata=project_meta_cache)
    results: Dict[str, List[str]] = {}
    for proj_name, item_id in pairs:
        results.setdefault(proj_name, []).append(item_id)
    return results


def translation_options_for(project_name: str) -> Dict:
    """Standard translation options for a project's episodes (model, provider, sampling,
    primary target language), as the Autopilot and "Translate missing" enqueue them."""
    proj_meta = storage.load_project_metadata(project_name) or {}
    global_config = storage.load_global_config()
    target_names = storage.project_target_languages(proj_meta)
    return {
        "model": resolve_model("translation", proj_meta),
        "ai_provider": storage.get_project_setting(proj_meta, "ai_provider") or global_config.get("ai_provider", "cloud"),
        "temperature": storage.get_project_setting(proj_meta, "temperature") or global_config.get("temperature"),
        "top_k": storage.get_project_setting(proj_meta, "top_k") or global_config.get("top_k"),
        "top_p": storage.get_project_setting(proj_meta, "top_p") or global_config.get("top_p"),
        "target_language_name": (
            target_names[0] if proj_meta and target_names
            else global_config.get("default_target_language") or "English"
        ),
    }


def postpone_item(item_id: Union[str, int]) -> bool:
    """Postpone a queued, pending, or failed queue item."""
    return get_queue().postpone_item(item_id)


def continue_item(item_id: Union[str, int], boost_priority: bool = True) -> bool:
    """Continue a postponed or queued item, optionally boosting its priority to 10."""
    res = get_queue().continue_item(item_id, boost_priority=boost_priority)
    if res:
        _wake_worker()
        _wake_runner()
    return res


ACTIVE_STATUSES = ("pending", "queued", "running", "paused", "paused_daily_limit", "postponed")


def _row_options(row: Optional[Dict]) -> Dict:
    raw = (row or {}).get("options")
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw) if raw else {}
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def cancel_item(item_id: Union[str, int], queue: Optional[TranslationQueue] = None) -> bool:
    """Cancel one queue item wherever its work is. A waiting row is cancelled; a worker job on it is aborted;
    an episode an agent holds (the runner, or someone running agent_task.py) has its workspace closed and the
    runner lane on it cut off, so nothing is saved or exported for it afterwards. Every cancel in the app goes
    through here. ``queue``: the queue the caller works with (the worker's). True when an active item was
    cancelled."""
    queue = queue or get_queue()
    item_id = str(item_id)
    row = queue.get_item(item_id)   # None: only an in-memory job or a worker task may be left to stop
    was_active = bool(row) and row.get("status") in ACTIVE_STATUSES
    try:
        from utils.jobs_manager import jobs
        job = jobs.get(f"bg_{item_id}")
        if job is not None:
            job.cancelled = True
    except Exception:
        pass
    try:
        from services.background_worker import worker
        worker.cancel_task(item_id)
    except Exception as e:
        logger.debug(f"Could not cancel the worker task of {item_id}: {e}")
    task_id = _row_options(row).get("agent_task_id") if row else None
    if task_id:
        try:
            from services.agent_task_service import agent_task_service
            agent_task_service.cancel_agent_task(task_id)
        except Exception as e:
            logger.warning(f"Could not close the agent workspace {task_id} of {item_id}: {e}")
    queue.cancel(item_id)
    if not was_active:
        return False
    now = queue.get_item(item_id)
    return bool(now) and now.get("status") == "cancelled"


def cancel_items(
    item_ids: Sequence[Union[str, int]],
    *,
    queue: Optional[TranslationQueue] = None,
    rows_by_id: Optional[Dict[str, Dict]] = None,
) -> int:
    """Cancel multiple queue items in one SQLite transaction, aborting any in-memory
    jobs, worker tasks, and agent workspaces for every target row first.

    ``rows_by_id``: optional pre-fetched ``{item_id: row_dict}`` map (carrying at least
    ``options``) to avoid re-reading rows from SQLite. Any ID missing from ``rows_by_id``
    is fetched in one batched query. Returns the number of rows transitioned to ``cancelled``."""
    unique_ids = list(dict.fromkeys(str(i) for i in item_ids if i is not None and str(i)))
    if not unique_ids:
        return 0
    queue = queue or get_queue()

    resolved_rows: Dict[str, Dict] = {}
    if rows_by_id:
        for k, v in rows_by_id.items():
            if v is not None:
                resolved_rows[str(k)] = v
    missing_ids = [item_id for item_id in unique_ids if item_id not in resolved_rows]
    if missing_ids:
        try:
            fetched = queue.get_items_by_ids(missing_ids, columns=("id", "status", "options"))
            for k, v in fetched.items():
                resolved_rows[str(k)] = v
        except Exception as e:
            logger.debug(f"Could not prefetch rows for cancel_items: {e}")

    jobs_mgr = None
    try:
        from utils.jobs_manager import jobs as _jobs
        jobs_mgr = _jobs
    except Exception:
        pass

    bg_worker = None
    try:
        from services.background_worker import worker as _worker
        bg_worker = _worker
    except Exception:
        pass

    agent_svc = None
    for item_id in unique_ids:
        if jobs_mgr is not None:
            try:
                job = jobs_mgr.get(f"bg_{item_id}")
                if job is not None:
                    job.cancelled = True
            except Exception:
                pass
        if bg_worker is not None:
            try:
                bg_worker.cancel_task(item_id)
            except Exception as e:
                logger.debug(f"Could not cancel the worker task of {item_id}: {e}")
        row = resolved_rows.get(item_id)
        task_id = _row_options(row).get("agent_task_id") if row else None
        if task_id:
            try:
                if agent_svc is None:
                    from services.agent_task_service import agent_task_service as _agent_svc
                    agent_svc = _agent_svc
                agent_svc.cancel_agent_task(task_id)
            except Exception as e:
                logger.warning(f"Could not close the agent workspace {task_id} of {item_id}: {e}")

    return queue.cancel_many(unique_ids)


def cancel_agent_claims() -> int:
    """Close the workspace of every episode an agent holds (``running`` rows with an agent task), cutting off
    the runner lanes on them: what "cancel everything" and "clear the queue" do before touching the rows.
    Returns how many."""
    queue = get_queue()
    with queue._conn() as conn:
        rows = conn.execute("SELECT id, options FROM translation_queue WHERE status = 'running' AND kind = ?",
                            (KIND_TRANSLATION,)).fetchall()
    task_ids = [t for t in (_row_options(dict(r)).get("agent_task_id") for r in rows) if t]
    if not task_ids:
        return 0
    from services.agent_task_service import agent_task_service
    closed = 0
    for task_id in task_ids:
        try:
            closed += bool(agent_task_service.cancel_agent_task(task_id))
        except Exception as e:
            logger.warning(f"Could not close the agent workspace {task_id}: {e}")
    return closed


def release_item(item_id: Union[str, int]) -> bool:
    """Hand an item marked ``running`` back to the queue (pending) so it is translated again by whoever takes it
    next: for a row nothing works on any more (an orphan, after a crash or a stopped runner). An agent's claim
    is released (its workspace closed, a runner lane still on it lets go); a row the worker is processing right
    now is left alone. True when the row is pending again."""
    queue = get_queue()
    item_id = str(item_id)
    row = queue.get_item(item_id)
    if not row or row.get("status") != "running":
        return False
    try:
        from services.background_worker import worker
        task = worker.active_tasks.get(item_id)
        if task is not None and not task.done():
            return False
    except Exception:
        pass
    try:
        from services import agent_runner
        runner = agent_runner.current_runner()
        if runner is not None and item_id in runner.preparing():
            return False   # a lane is preparing it right now (extracting its subtitle, say): not an orphan
    except Exception:
        pass
    task_id = _row_options(row).get("agent_task_id")
    if task_id:
        from services.agent_task_service import agent_task_service
        agent_task_service.release_agent_task(task_id)
        agent_task_service._stop_runner_lane(task_id)
    with queue._conn() as conn:
        conn.execute("UPDATE translation_queue SET status = 'pending', started_at = NULL WHERE id = ? AND status = 'running'",
                     (item_id,))
        conn.commit()
    queue._changed("release_item")
    _wake_worker()
    _wake_runner()
    now = queue.get_item(item_id)
    return bool(now) and now.get("status") == "pending"


def stop_item(item_id: Union[str, int]) -> bool:
    """Stop/cancel a queue item and abort any work on it (``cancel_item``)."""
    return cancel_item(item_id)


def list_queue_items(limit: int = 100, work_types: Optional[Union[tuple, list, str]] = None) -> List[Dict]:
    """Retrieve queue items with full visibility across work types."""
    return get_queue().get_all(limit=limit, work_types=work_types, include_all_kinds=True)

