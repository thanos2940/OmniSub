import asyncio
import hashlib
import json as _json
import math
import os
import threading
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Request, Response
from pydantic import BaseModel
from typing import Dict, List, Optional, Tuple

from utils.http_etag import conditional_json_response, etag_matches, make_weak_etag
from utils.translation_queue import (
    KIND_EXPORT_RETRY,
    KIND_EXTRACTION,
    KIND_TRANSLATION,
    TranslationQueue,
    get_queue_state_version,
)
from utils.rate_limiter import per_model_rate_limiter

router = APIRouter()

class EnqueueRequest(BaseModel):
    project: str
    episodes: Optional[List[str]] = None
    priority: Optional[int] = None

class ClearQueueRequest(BaseModel):
    status: Optional[str] = None


_last_queue_reconcile_at = 0.0

# Track the completed (project_name, episode_name) pairs observed in the most recent
# full queue response for each (db_path, normalized_project) scope so fast ETag checks
# can validate out-of-band metadata.json disk edits via os.stat without opening files.
_COMPLETED_KEYS_MAX_SCOPES = 128
_completed_keys_lock = threading.Lock()
_completed_keys_by_scope: Dict[Tuple[str, str], Tuple[Tuple[str, str], ...]] = {}


def _stat_path(path: str) -> Optional[Tuple[int, int, int]]:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _record_completed_keys(db_path: str, project: Optional[str], body: Dict) -> None:
    project_key = (project or "").strip().lower()
    completed_keys = tuple(
        (it["project_name"], it["episode_name"])
        for it in body.get("items", ())
        if it.get("status") == "completed" and it.get("project_name") and it.get("episode_name")
    )
    scope = (db_path, project_key)
    with _completed_keys_lock:
        if len(_completed_keys_by_scope) >= _COMPLETED_KEYS_MAX_SCOPES and scope not in _completed_keys_by_scope:
            _completed_keys_by_scope.pop(next(iter(_completed_keys_by_scope)))
        _completed_keys_by_scope[scope] = completed_keys


def _rate_limit_etag_state(all_stats: Dict) -> List[Tuple]:
    """Rate-limiter stats at the precision the queue page shows them.

    ``tokens_available`` refills and the backoff/probe countdowns tick continuously, so hashing them raw
    gives every poll a new ETag while a bucket refills. Whole tokens, whole seconds of backoff and
    whole minutes until the next probe keep the ETag stable between real changes.
    """
    state: List[Tuple] = []
    for model, st in sorted((all_stats or {}).items()):
        if not isinstance(st, dict):
            state.append((model, str(st)))
            continue
        st = dict(st)
        if isinstance(st.get("tokens_available"), (int, float)):
            st["tokens_available"] = math.floor(st["tokens_available"])
        if isinstance(st.get("backoff_remaining"), (int, float)):
            st["backoff_remaining"] = math.ceil(st["backoff_remaining"])
        if isinstance(st.get("next_probe_in"), (int, float)):
            st["next_probe_in"] = math.ceil(st["next_probe_in"] / 60)
        state.append((model, sorted(st.items(), key=lambda kv: kv[0])))
    return state


def _compute_fast_queue_etag(
    project: Optional[str],
    active_only: bool,
) -> Tuple[Optional[str], bool, str]:
    """Compute a lightweight weak ETag for GET /api/queue before enriching completed items.

    Returns ``(etag, can_short_circuit, db_path)``:
    - ``etag`` is a weak ETag string (``W/"..."``) or ``None`` when full payload hashing
      should be used as a fallback (e.g. active external agent tasks or monkeypatched
      ``storage.load_episode_metadata``).
    - ``can_short_circuit`` is True when ``etag`` can safely short-circuit HTTP 304
      before running ``_queue_status``.
    """
    from services.agent_task_service import AgentTaskService, agent_task_service
    from utils import storage
    from utils.jobs_manager import jobs
    from utils.storage_modules import episode_store

    queue = TranslationQueue()
    db_path = str(Path(queue.db_path).resolve())

    if not active_only and storage.load_episode_metadata is not episode_store.load_episode_metadata:
        return None, False, db_path

    if getattr(agent_task_service.list_active_tasks, "__func__", None) is not AgentTaskService.list_active_tasks:
        return None, False, db_path

    project_key = (project or "").strip().lower()
    scoped_active_only = bool(project_key and active_only)
    active_row_sigs = None

    # Query running rows (or all active rows for project + active_only=true using
    # partial index idx_tq_active3_kind_project_nocase_status).
    try:
        with queue._conn() as conn:
            if scoped_active_only:
                active_rows = conn.execute(
                    "SELECT id, status, kind, episode_name, options, priority, attempts, lang "
                    "FROM translation_queue "
                    "WHERE kind IN (?, ?, ?) "
                    "AND project_name = ? COLLATE NOCASE "
                    "AND status IN ('pending', 'queued', 'running')",
                    (KIND_TRANSLATION, KIND_EXTRACTION, KIND_EXPORT_RETRY, project_key),
                ).fetchall()
                active_row_sigs = sorted(
                    (
                        r["id"],
                        r["status"],
                        r["kind"],
                        r["episode_name"],
                        r["options"],
                        r["priority"],
                        r["attempts"],
                        r["lang"],
                    )
                    for r in active_rows
                )
                running_rows = [r for r in active_rows if r["status"] == "running"]
            elif project_key:
                running_rows = conn.execute(
                    "SELECT id, kind, options FROM translation_queue "
                    "WHERE status = 'running' AND LOWER(project_name) = ?",
                    (project_key,),
                ).fetchall()
            else:
                running_rows = conn.execute(
                    "SELECT id, kind, options FROM translation_queue WHERE status = 'running'"
                ).fetchall()
    except Exception:
        return None, False, db_path

    running_state = []
    agent_state = []
    project_task_ids = set()
    for row in running_rows:
        row_id = row["id"]
        opts = row["options"]
        if row["kind"] == KIND_TRANSLATION and isinstance(opts, str) and "agent_task_id" in opts:
            try:
                parsed_opts = _json.loads(opts)
            except Exception:
                parsed_opts = {}
            task_id = parsed_opts.get("agent_task_id") if isinstance(parsed_opts, dict) else None
            if task_id:
                folder = agent_task_service._find_task_folder(task_id)
                if folder is None:
                    return None, False, db_path
                sig = agent_task_service.workspace_stat_signature(folder)
                if sig is None:
                    return None, False, db_path
                project_task_ids.add(task_id)
                agent_state.append((row_id, task_id, str(folder), sig))
        job = jobs.get(f"bg_{row_id}")
        if job is not None:
            scenes = job.scene_status or {}
            done = sum(1 for v in scenes.values() if v == "completed")
            running_state.append((
                row_id,
                round(job.progress, 1),
                done,
                len(scenes),
                job.cues_translated,
                job.cues_total,
                job.eta_seconds,
            ))
        else:
            running_state.append((row_id, None))
    running_state.sort(key=lambda item: item[0])
    agent_state.sort(key=lambda item: item[0])

    lane_state = []
    try:
        from services import agent_runner
        runner = agent_runner.current_runner()
        if runner is not None:
            with runner.lock:
                for v in runner.lanes.values():
                    task_id = v.get("task")
                    if not task_id:
                        continue
                    if project_key:
                        lane_project = v.get("project")
                        if lane_project:
                            if str(lane_project).strip().lower() != project_key:
                                continue
                        elif task_id not in project_task_ids:
                            continue
                    lane_state.append((
                        task_id,
                        v.get("units_total"),
                        v.get("units_done") or 0,
                        v.get("state"),
                    ))
                lane_state.sort()
    except Exception:
        lane_state = []

    if scoped_active_only:
        token_payload: Dict[str, object] = {
            "project": project_key,
            "active_only": True,
            "db_path": db_path,
            "active_rows": active_row_sigs,
            "running": running_state,
            "agent_tasks": agent_state,
            "lanes": lane_state,
        }
    else:
        token_payload = {
            "project": project_key,
            "active_only": bool(active_only),
            "db_path": db_path,
            "db_stat": _stat_path(db_path),
            "wal_stat": _stat_path(db_path + "-wal"),
            "queue_ver": get_queue_state_version(),
            "running": running_state,
            "agent_tasks": agent_state,
            "lanes": lane_state,
        }

    if not active_only:
        from utils import metadata_index
        from utils.concurrency_controller import concurrency_manager
        global_config = storage.load_global_config()
        meta_db_path = metadata_index._resolve_db_path(metadata_index.DB_FILE)
        if meta_db_path != db_path:
            token_payload["meta_db_path"] = meta_db_path
            token_payload["meta_db_stat"] = _stat_path(meta_db_path)
            token_payload["meta_wal_stat"] = _stat_path(meta_db_path + "-wal")
        token_payload["meta_ver"] = episode_store.get_metadata_cache_version()
        token_payload["config"] = (
            global_config.get("queue_worker_paused", False),
            global_config.get("translation_engine", "agent"),
            global_config.get("second_engine", "refused"),
        )
        token_payload["rate_limits"] = _rate_limit_etag_state(per_model_rate_limiter.get_all_stats())
        token_payload["concurrency"] = concurrency_manager.stats()

    canonical = _json.dumps(token_payload, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return make_weak_etag(digest), True, db_path


def _refresh_completed_episode_counts(project: Optional[str]) -> None:
    """Refresh indexed counts for tracked completed episodes from disk (explicit reconcile=true)."""
    from utils import metadata_index, storage
    from utils.storage_modules import episode_store
    from utils.storage_modules.stats_and_index import _index_episode

    if storage.load_episode_metadata is not episode_store.load_episode_metadata:
        return

    queue = TranslationQueue()
    db_path = str(Path(queue.db_path).resolve())
    project_key = (project or "").strip().lower()
    scope = (db_path, project_key)

    with _completed_keys_lock:
        tracked_keys = _completed_keys_by_scope.get(scope)

    if tracked_keys is None:
        limit = 1000 if project else 100
        items = queue.get_all(limit=limit, include_all_kinds=True, project=project, active_only=False)
        tracked_keys = tuple(
            (it["project_name"], it["episode_name"])
            for it in items
            if it.get("status") == "completed" and it.get("project_name") and it.get("episode_name")
        )

    unique_keys = list(dict.fromkeys(tracked_keys))
    if not unique_keys:
        return

    episode_store.check_metadata_files_unchanged(unique_keys)
    indexed = metadata_index.get_episode_counts_batch(unique_keys)
    any_changed = False
    for proj, ep in unique_keys:
        ep_meta = storage.load_episode_metadata(proj, ep)
        if ep_meta is None:
            if (proj, ep) in indexed:
                metadata_index.remove(proj, ep)
                any_changed = True
            continue
        disk_auto = int(ep_meta.get("auto_repaired_count") or 0)
        has_review = "needs_review_count" in ep_meta and ep_meta.get("needs_review_count") is not None
        disk_review = int(ep_meta.get("needs_review_count") or 0) if has_review else None
        idx_row = indexed.get((proj, ep))
        if (
            idx_row is None
            or idx_row[0] != disk_auto
            or (disk_review is not None and idx_row[1] != disk_review)
        ):
            _index_episode(proj, ep, ep_meta)
            any_changed = True

    if any_changed:
        episode_store.bump_metadata_cache_version()


@router.get("/api/queue")
@router.get("/queue")
async def get_queue_status(
    reconcile: bool = False,
    project: Optional[str] = None,
    active_only: bool = False,
    request: Request = None,
):
    """Queue items (100 at most) and summary. ``project`` narrows items and extractions to that project
    (case-insensitive) with a much higher cap, so a page about one show sees all its queued work.
    ``active_only`` restricts to active statuses (running/pending/queued) and skips completed metadata
    disk reads and global summaries."""
    global _last_queue_reconcile_at
    import time
    from services.agent_task_service import agent_task_service
    now = time.monotonic()
    if reconcile or (now - _last_queue_reconcile_at >= 5.0):
        _last_queue_reconcile_at = now
        try:
            await asyncio.to_thread(agent_task_service.housekeeping)
            if reconcile:
                await asyncio.to_thread(agent_task_service.reconcile_queue_with_storage)
                if not active_only:
                    await asyncio.to_thread(_refresh_completed_episode_counts, project)
        except Exception:
            pass

    fast_etag: Optional[str] = None
    db_path: Optional[str] = None
    if request is not None:
        fast_etag, can_short_circuit, db_path = await asyncio.to_thread(
            _compute_fast_queue_etag, project, active_only
        )
        if (
            fast_etag is not None
            and can_short_circuit
            and etag_matches(request.headers.get("if-none-match"), fast_etag)
        ):
            return Response(status_code=304, headers={"ETag": fast_etag})

    # SQLite and an episode metadata file per finished item: off the event loop, which the WebSocket, every
    # other request and the worker share.
    body = await asyncio.to_thread(_queue_status, project, active_only)
    if not active_only and db_path is not None:
        _record_completed_keys(db_path, project, body)
    return conditional_json_response(request, body, etag=fast_etag)


def _queue_status(project: Optional[str], active_only: bool = False):
    from services.agent_task_service import agent_task_service
    queue = TranslationQueue()
    from utils import storage
    from utils.jobs_manager import jobs

    # One project's rows sort active work first, so a wide cap still leaves nothing queued out.
    limit = 1000 if project else 100
    items = queue.get_all(limit=limit, include_all_kinds=True, project=project, active_only=active_only)
    # Embedded-subtitle extractions run on their own lane and are listed
    # separately so the translation queue keeps its existing shape.
    extractions = queue.get_extractions(limit=limit if project else 50, project=project, active_only=active_only)
    # A runner lane counts an episode's lines as its parts come back (and says what it does: translating, fixing,
    # reviewing); the work file it measures changes only between parts, so a one-part episode read 0% until
    # it was submitted while the runner panel showed it done and under review.
    lanes = {}
    try:
        from services import agent_runner
        runner = agent_runner.current_runner()
        if runner is not None:
            with runner.lock:
                lanes = {v["task"]: dict(v) for v in runner.lanes.values() if v.get("task")}
    except Exception:
        lanes = {}
    # Agent-routed items: tag them, and give claimed ones the agent's live progress
    # (measured from its work file when no runner lane supplies units_total; runner-owned
    # tasks skip full work-file parsing and stat translation.txt only for last_activity).
    skip_ids = {tid for tid, lane in lanes.items() if lane.get("units_total")}
    try:
        if skip_ids:
            try:
                active_list = agent_task_service.list_active_tasks(
                    skip_progress_task_ids=skip_ids,
                    include_last_activity=True,
                )
            except TypeError:
                active_list = agent_task_service.list_active_tasks()
        else:
            active_list = agent_task_service.list_active_tasks()
        active_agent = {t["queue_id"]: t for t in active_list}
    except Exception:
        active_agent = {}
    import json as _json
    for it in items:
        if "options" in it:
            opts = it.get("options")
            if isinstance(opts, str):
                try:
                    opts = _json.loads(opts)
                except Exception:
                    opts = {}
            it["engine"] = (opts if isinstance(opts, dict) else {}).get("engine") or "model"
        else:
            it["engine"] = it.get("engine") or "model"
        agent = active_agent.get(it.get("id"))
        if agent:
            it["agent"] = {k: agent.get(k) for k in ("task_id", "units", "units_done", "last_activity", "workspace_dir")}
            lane = lanes.get(agent.get("task_id"))
            if lane and lane.get("units_total"):
                it["agent"].update(units=lane["units_total"], units_done=lane.get("units_done") or 0,
                                   state=lane.get("state"))
            units = it["agent"].get("units")
            if units:
                it["progress"] = round(100.0 * (it["agent"].get("units_done") or 0) / units, 1)
    # Enrich running items with live progress from the in-memory job registry
    # (the worker tracks per-scene status under the "bg_<id>" job), so the queue UI
    # can show a real progress bar instead of just "running".
    from utils import metadata_index
    from utils.storage_modules import episode_store

    use_index_counts = (
        not active_only
        and storage.load_episode_metadata is episode_store.load_episode_metadata
    )
    indexed_counts: Dict[Tuple[str, str], Tuple[Optional[int], int]] = {}
    if use_index_counts:
        completed_keys = [
            (it.get("project_name"), it.get("episode_name"))
            for it in items
            if it.get("status") == "completed" and it.get("project_name") and it.get("episode_name")
        ]
        if completed_keys:
            indexed_counts = metadata_index.get_episode_counts_batch(completed_keys)

    for it in items:
        if it.get("status") == "running":
            job = jobs.get(f"bg_{it['id']}")
            if job is not None:
                scenes = job.scene_status or {}
                done = sum(1 for v in scenes.values() if v == "completed")
                it["progress"] = round(job.progress, 1)
                it["scenes_done"] = done
                it["scenes_total"] = len(scenes)
                it["cues_translated"] = job.cues_translated
                it["cues_total"] = job.cues_total
                it["eta_seconds"] = job.eta_seconds
        elif not active_only and it.get("status") == "completed":
            key = (it.get("project_name"), it.get("episode_name"))
            counts = indexed_counts.get(key) if use_index_counts else None
            if counts is not None and counts[0] is not None:
                it["auto_repaired_count"] = counts[0]
                if not it.get("review_count"):
                    it["review_count"] = counts[1]
            else:
                ep_meta = storage.load_episode_metadata(key[0], key[1]) or {}
                it["auto_repaired_count"] = ep_meta.get("auto_repaired_count", 0)
                if not it.get("review_count"):
                    it["review_count"] = ep_meta.get("needs_review_count", 0)

    if active_only:
        return {
            "items": items,
            "extractions": extractions,
        }

    from utils.concurrency_controller import concurrency_manager
    global_config = storage.load_global_config()

    by_project = {}
    try:
        with queue._conn() as conn:
            rows = conn.execute(
                "SELECT project_name, status, COUNT(*) as cnt FROM translation_queue "
                "WHERE kind = 'translation' AND status IN ('pending', 'queued', 'running') "
                "GROUP BY project_name, status"
            ).fetchall()
        for row in rows:
            pname = row["project_name"]
            if pname not in by_project:
                by_project[pname] = {"pending": 0, "running": 0}
            st = "pending" if row["status"] in ("pending", "queued") else "running"
            by_project[pname][st] += row["cnt"]
    except Exception:
        pass

    return {
        "items": items,
        "summary": queue.get_summary(),
        "by_project": by_project,
        "rate_limits": per_model_rate_limiter.get_all_stats(),
        "paused": global_config.get("queue_worker_paused", False),
        "translation_engine": global_config.get("translation_engine", "agent"),
        "second_engine": global_config.get("second_engine", "refused"),
        "concurrency": concurrency_manager.stats(),
        "extractions": extractions,
    }


@router.post("/api/queue/enqueue")
async def enqueue_episodes(request: EnqueueRequest):
    from services.queue_service import enqueue_translations, enqueue_missing_for_project, PRIORITY_MANUAL
    priority = request.priority if request.priority is not None else PRIORITY_MANUAL
    
    if request.episodes:
        items = [
            {"project_name": request.project, "episode_name": ep_name, "priority": priority}
            for ep_name in request.episodes
        ]
        enqueued_ids = await asyncio.to_thread(enqueue_translations, items)
        return {"status": "success", "enqueued_count": len(enqueued_ids), "item_ids": enqueued_ids}
    else:
        enqueued_ids = await asyncio.to_thread(enqueue_missing_for_project, request.project, priority)
        return {"status": "success", "enqueued_count": len(enqueued_ids), "item_ids": enqueued_ids}


@router.post("/api/queue/enqueue-missing")
async def enqueue_all_missing(background_tasks: BackgroundTasks):
    """Queue everything the library still lacks. Episodes whose subtitle is imported are queued now
    (``enqueued_count``); finding the never-imported ones of every Sonarr/Radarr title (their subtitle is
    inside the video) takes longer and runs as job ``job_id`` (one at a time)."""
    from services import on_demand
    from services.queue_service import enqueue_missing_for_library, PRIORITY_BACKLOG
    enqueued = await asyncio.to_thread(enqueue_missing_for_library, PRIORITY_BACKLOG)
    total_enqueued = sum(len(ids) for ids in enqueued.values())
    already = on_demand.library_job_running()
    job_id = on_demand.start_library_job()
    if not already:
        background_tasks.add_task(on_demand.translate_missing_library, job_id)
    return {"status": "success", "enqueued_count": total_enqueued, "enqueued": enqueued, "job_id": job_id}


class CancelAllRequest(BaseModel):
    status: Optional[str] = "active"


def _stop_running_work() -> None:
    """Before rows that may be running are cancelled or removed: abort the worker's translations and close
    the agents' workspaces (runner lanes on them let go at once), so nothing is saved for them later."""
    from services.background_worker import worker
    from services.queue_service import cancel_agent_claims
    worker.cancel_all_tasks()
    cancel_agent_claims()


def _cancel_all_queue_items_sync(target_status: str) -> int:
    return TranslationQueue().cancel_all(target_status)


def _clear_queue_sync(target_status: str) -> int:
    return TranslationQueue().clear(target_status)


def _delete_queue_item_sync(item_id: str) -> bool:
    return TranslationQueue().delete_item(item_id)


def _unpause_daily_limit_items_sync() -> None:
    TranslationQueue().unpause_daily_limit_items(
        lambda m: per_model_rate_limiter.get_limiter(m)._daily_exhausted
    )


@router.post("/api/queue/cancel-all")
async def cancel_all_queue_items(request: Optional[CancelAllRequest] = None, status: Optional[str] = None):
    """Cancel queue items by status: ``active`` (the default: waiting and running), ``pending`` (waiting only),
    ``running``. Work on running items stops (worker jobs aborted, agent workspaces closed). The status may come
    in the body or the query string."""
    target_status = (request.status if request and request.status else None) or status or "active"
    if target_status in ("active", "all", "running"):
        await asyncio.to_thread(_stop_running_work)
    cancelled_count = await asyncio.to_thread(_cancel_all_queue_items_sync, target_status)
    return {"status": "success", "cancelled_count": cancelled_count, "cancelled": cancelled_count,
            "target_status": target_status}


@router.delete("/api/queue/clear")
async def clear_queue(status: Optional[str] = None, request: Optional[ClearQueueRequest] = None):
    """Clear queue items by status ('history', 'pending', 'cancelled', 'active', or 'all')."""
    target_status = status
    if request and request.status:
        target_status = request.status
    if not target_status:
        target_status = "history"

    # Rows that may be running are removed: stop the work on them first (worker and agents alike).
    if target_status in ("all", "active", "*"):
        await asyncio.to_thread(_stop_running_work)

    cleared_count = await asyncio.to_thread(_clear_queue_sync, target_status)
    return {"status": "success", "cleared_count": cleared_count, "target_status": target_status}


@router.delete("/api/queue/{item_id}")
async def delete_queue_item(item_id: str):
    """Permanently delete a single queue item (work on it is stopped first)."""
    from services.queue_service import cancel_item
    await asyncio.to_thread(cancel_item, item_id)
    deleted = await asyncio.to_thread(_delete_queue_item_sync, item_id)
    return {"status": "success", "deleted": deleted}


@router.post("/api/queue/pause")
async def pause_queue():
    from utils import storage
    storage.save_global_config({"queue_worker_paused": True})
    from services.background_worker import worker
    worker.trigger()
    from utils.event_broadcaster import queue_changed
    queue_changed("paused")
    return {"status": "success", "paused": True}


@router.post("/api/queue/resume")
async def resume_queue():
    from utils import storage
    storage.save_global_config({"queue_worker_paused": False})
    from services.background_worker import worker
    worker.trigger()
    from utils.event_broadcaster import queue_changed
    queue_changed("resumed")
    return {"status": "success", "paused": False}


@router.post("/api/queue/check-daily-limit")
async def check_daily_limit():
    """Manually probe daily-exhausted models right now to see if the quota lifted.

    Bypasses the scheduled recheck interval (force=True). Any model whose quota is
    back has its latch cleared and its paused items returned to the queue, and the
    worker is woken to resume them.
    """
    from utils.daily_limit_probe import recheck_daily_limits

    outcome = await recheck_daily_limits(force=True)

    if outcome["cleared"]:
        # Return paused items to pending for the recovered models, then wake the worker.
        await asyncio.to_thread(_unpause_daily_limit_items_sync)
        from services.background_worker import worker
        worker.trigger()

    return {
        "status": "success",
        "checked": len(outcome["results"]),
        "cleared": outcome["cleared"],
        "results": outcome["results"],
    }


@router.post("/api/queue/{item_id}/retry")
def retry_queue_item(item_id: str):
    queue = TranslationQueue()
    queue.retry_now(item_id)
    try:
        from services.background_worker import worker
        worker.trigger()
    except Exception:
        pass
    return {"status": "success"}


@router.post("/api/queue/{item_id}/cancel")
async def cancel_queue_item(item_id: str):
    from services.queue_service import cancel_item
    await asyncio.to_thread(cancel_item, item_id)
    return {"status": "success"}


@router.post("/api/queue/{item_id}/release")
async def release_queue_item(item_id: str):
    """Put an item marked running that nothing works on (an orphan) back in the queue, to be translated again."""
    from fastapi import HTTPException
    from services.queue_service import release_item
    if not await asyncio.to_thread(release_item, item_id):
        raise HTTPException(status_code=409, detail="Not put back: it is not marked running, or it is being "
                                                    "worked on right now (cancel it instead).")
    return {"status": "success", "released": True, "item_id": item_id}


@router.post("/api/queue/{item_id}/prioritize")
def prioritize_queue_item(item_id: str):
    queue = TranslationQueue()
    queue.prioritize(item_id)
    return {"status": "success"}


@router.get("/api/queue/{item_id}/logs")
@router.get("/queue/{item_id}/logs")
def get_queue_item_logs(item_id: str, request: Request = None):
    queue = TranslationQueue()
    logs = queue.get_logs(item_id)
    return conditional_json_response(request, {"logs": logs})


class ContinueRequest(BaseModel):
    boost_priority: Optional[bool] = True


@router.post("/api/queue/{item_id}/postpone")
@router.post("/queue/{item_id}/postpone")
def postpone_queue_item(item_id: str):
    from services.queue_service import postpone_item
    success = postpone_item(item_id)
    return {"status": "success" if success else "not_found", "item_id": item_id}


@router.post("/api/queue/{item_id}/continue")
@router.post("/queue/{item_id}/continue")
def continue_queue_item(item_id: str, request: Optional[ContinueRequest] = None, boost_priority: Optional[bool] = None):
    boost = True
    if request is not None and request.boost_priority is not None:
        boost = request.boost_priority
    elif boost_priority is not None:
        boost = boost_priority
    from services.queue_service import continue_item
    success = continue_item(item_id, boost_priority=boost)
    if not success:
        from fastapi import HTTPException
        item = TranslationQueue().get_item(item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Queue item not found")
        if item.get("status") == "running":
            raise HTTPException(status_code=409, detail="This item is already running")
        raise HTTPException(status_code=409, detail=f"This item is {item.get('status')} and cannot be run again from the queue")
    return {"status": "success", "item_id": item_id, "boost_priority": boost}


@router.post("/api/queue/{item_id}/stop")
@router.post("/queue/{item_id}/stop")
async def stop_queue_item(item_id: str):
    from services.queue_service import stop_item
    success = await asyncio.to_thread(stop_item, item_id)
    return {"status": "success" if success else "not_found", "item_id": item_id}

