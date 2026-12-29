import asyncio
import copy
import inspect
import logging
from typing import Annotated, Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response

from utils import storage
from utils.executors import DEFAULT_EXPORT_MAX_WORKERS, run_in_export_executor
from utils.http_etag import conditional_json_response, etag_matches, make_weak_etag
from utils.jobs_manager import create_job
from utils.language_codes import to_code
from utils.project_scan_cache import (
    GLOBAL_SCAN_PROJECT_KEY,
    collect_episode_data_stats,
    compute_fingerprint,
    get_scan_cache_entry,
    invalidate_project_scan_cache,
    make_scan_etag,
    project_json_stat,
    put_scan_cache_entry,
    resolved_projects_root,
)

router = APIRouter()
logger = logging.getLogger(__name__)

_export_tasks: Dict[Tuple[str, str], asyncio.Task] = {}


def _export_latest_episode(project_name: str, episode_name: str) -> Optional[str]:
    from services.translation.export_formatter import auto_export_translated_subtitle
    data = storage.load_episode(project_name, episode_name)
    if not data or not data.get("data"):
        return None
    metadata = storage.load_episode_metadata(project_name, episode_name) or {}
    return auto_export_translated_subtitle(project_name, episode_name, data["data"], metadata, force=True)


def _schedule_debounced_review_export(project_name: str, episode_name: str, delay: float = 2.5) -> asyncio.Task:
    key = (project_name, episode_name)
    existing_task = _export_tasks.get(key)
    if existing_task and not existing_task.done():
        existing_task.cancel()

    async def _debounced():
        try:
            await asyncio.sleep(delay)
            await asyncio.to_thread(_export_latest_episode, project_name, episode_name)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"Debounced export failed for {project_name}/{episode_name}: {e}")
        finally:
            if _export_tasks.get(key) is asyncio.current_task():
                _export_tasks.pop(key, None)

    task = asyncio.create_task(_debounced())
    _export_tasks[key] = task
    return task

# The review-queue scan walks every episode's data.json. That's filesystem-heavy on a
# large library, so it MUST run off the event loop (asyncio.to_thread) and the hot global
# endpoint (polled by the TopBar badge) is cached with a short TTL.
_GLOBAL_REVIEW_TTL = 120.0
_global_review_cache = {"ts": 0.0, "data": None}
# Single-flight: only ONE global scan runs at a time. Concurrent pollers await the
# in-flight scan and share its result instead of each launching a duplicate full-library
# scan (which would thrash the disk).
_global_review_lock = asyncio.Lock()


async def _refresh_global_review_cache(force: bool = False):
    import time
    now = time.time()
    cached = _global_review_cache["data"]
    if not force and cached is not None and (now - _global_review_cache["ts"]) < _GLOBAL_REVIEW_TTL:
        return cached
    async with _global_review_lock:
        # Re-check: another request may have refreshed while we waited for the lock.
        now = time.time()
        cached = _global_review_cache["data"]
        if not force and cached is not None and (now - _global_review_cache["ts"]) < _GLOBAL_REVIEW_TTL:
            return cached
        flagged = await asyncio.to_thread(_scan_review_queue, None)
        result = {"items": flagged, "count": len(flagged)}
        _global_review_cache["data"] = result
        _global_review_cache["ts"] = time.time()
        return result


async def warm_global_review_cache():
    """At startup, warm the first page of the global review queue cache from the index
    (fast, bounded). We deliberately do NOT bulk-scan every episode's data.json here — on
    a large library that bulk read saturates the disk and degrades the whole app.
    needs_review counts populate incrementally as episodes are saved;
    ``POST /projects/review-queue/reindex`` can seed historical counts on demand."""
    try:
        await asyncio.to_thread(
            _review_queue_cached,
            None,
            None,
            40,
            0,
            None,
            True,
            False,
        )
    except Exception as e:
        logger.warning(f"review cache warm failed (non-critical): {e}")


@router.post("/projects/review-queue/reindex")
async def reindex_review_counts():
    """Manually seed needs_review counts for pre-existing episodes (gentle background scan).
    Use this once if you want historical review flags to show up in the queue."""
    async def _run():
        try:
            n = await asyncio.to_thread(_seed_review_index)
            _invalidate_global_review_cache()
            await warm_global_review_cache()
            logger.info(f"review reindex complete: {n} episode(s) scanned")
        except Exception as e:
            logger.warning(f"review reindex failed: {e}")
    asyncio.create_task(_run())
    return {"status": "started", "note": "Seeding needs_review counts in the background; counts will fill in gradually."}


def _review_index_entries(
    project_name: Optional[str] = None,
    episode_name: Optional[str] = None,
) -> List[Tuple[str, str, int]]:
    from utils import metadata_index
    try:
        entries = metadata_index.list_with_review_counts(project_name)
    except Exception:
        entries = []
    if episode_name:
        entries = [(proj, ep, cnt) for proj, ep, cnt in entries if ep == episode_name]
    return entries


def _build_review_item(
    proj: str,
    ep_name: str,
    line_index: int,
    line: Dict,
    include_project_name: bool,
) -> Dict:
    item = {
        "episode": ep_name,
        "index": line_index,
        "original": line.get("original", ""),
        "translated": line.get("translated", ""),
        "timecode": line.get("timecode", ""),
        "review_issues": line.get("review_issues", ""),
        "review_scores": line.get("review_scores", {}),
    }
    if include_project_name:
        item["project_name"] = proj
    return item


def _scan_review_queue_window(
    project_name: Optional[str] = None,
    episode_name: Optional[str] = None,
    *,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    entries: Optional[List[Tuple[str, str, int]]] = None,
) -> Tuple[List[Dict], int, bool, bool]:
    """Collect needs_review lines within ``[offset, offset + limit)`` using indexed
    per-episode counts to skip non-intersecting episodes and stop once ``limit`` items
    are collected.

    Returns ``(items, total, has_more, drifted)``. When an opened episode's actual
    flagged count differs from its indexed count, ``total`` is adjusted, subsequent
    episodes are read if needed to fill ``limit``, and the stale counts are updated in
    ``metadata_index``.
    """
    from utils import metadata_index

    if entries is None:
        entries = _review_index_entries(project_name, episode_name)

    include_project_name = not project_name
    effective_offset = 0 if offset is None else max(0, int(offset))
    total = sum(cnt for _, _, cnt in entries)
    collected: List[Dict] = []
    cumulative = 0
    drift_updates: List[Tuple[str, str, int]] = []

    for proj, ep_name, indexed_cnt in entries:
        if limit is not None and len(collected) >= limit:
            break

        # Skip episodes whose cumulative indexed range ends at or before offset.
        if cumulative + indexed_cnt <= effective_offset:
            cumulative += indexed_cnt
            continue

        data = storage.load_episode(proj, ep_name)
        lines = data.get("data") if data else None
        if not lines:
            actual_cnt = 0
            if indexed_cnt != 0:
                total += actual_cnt - indexed_cnt
                drift_updates.append((proj, ep_name, 0))
            continue

        skip_in_ep = max(0, effective_offset - cumulative)
        actual_cnt = 0
        for i, line in enumerate(lines):
            if not line.get("needs_review"):
                continue
            if actual_cnt >= skip_in_ep and (limit is None or len(collected) < limit):
                collected.append(_build_review_item(proj, ep_name, i, line, include_project_name))
            actual_cnt += 1

        if actual_cnt != indexed_cnt:
            total += actual_cnt - indexed_cnt
            drift_updates.append((proj, ep_name, actual_cnt))

        cumulative += actual_cnt

    drifted = bool(drift_updates)
    if drift_updates:
        try:
            metadata_index.set_review_counts_batch(drift_updates)
        except Exception as e:
            logger.debug(f"Failed to update drifted review counts: {e}")

    total = max(total, effective_offset + len(collected))
    has_more = (effective_offset + len(collected)) < total if limit is not None else False
    return collected, total, has_more, drifted


def _scan_review_queue(
    project_name: Optional[str] = None,
    episode_name: Optional[str] = None
) -> List[Dict]:
    """Collect needs_review lines. Uses the metadata index to open ONLY episodes that
    actually have flags (needs_review > 0), so cost scales with the number of flagged
    episodes, not the whole library. Run via asyncio.to_thread."""
    items, _, _, _ = _scan_review_queue_window(project_name, episode_name)
    return items


def _collect_review_entries_stats(
    entries: List[Tuple[str, str, int]],
) -> List[Tuple[str, str, int, Optional[Tuple[int, int, int]]]]:
    """Collect lightweight ``os.stat`` signatures for each flagged episode's ``data.json``
    grouped by project so ``_safe_project_dir`` is resolved once per project."""
    by_project: Dict[str, List[Tuple[str, int]]] = {}
    for proj, ep_name, cnt in entries:
        by_project.setdefault(proj, []).append((ep_name, cnt))

    stats_by_pair: Dict[Tuple[str, str], Optional[Tuple[int, int, int]]] = {}
    for proj, ep_rows in by_project.items():
        ep_names = [ep for ep, _ in ep_rows]
        for ep_name, stat_sig in collect_episode_data_stats(proj, ep_names):
            stats_by_pair[(proj, ep_name)] = stat_sig

    return [
        (proj, ep_name, cnt, stats_by_pair.get((proj, ep_name)))
        for proj, ep_name, cnt in entries
    ]


def _review_queue_cached(
    project_name: Optional[str],
    episode_name: Optional[str],
    limit: Optional[int],
    offset: Optional[int],
    if_none_match: Optional[str],
    force: bool = False,
    require_project_exists: bool = False,
) -> Tuple[Optional[Dict], str, bool]:
    """Stat-validated cached review queue scan (runs in worker thread)."""
    if require_project_exists and project_name is not None:
        metadata = storage.load_project_metadata(project_name)
        if not metadata:
            raise HTTPException(status_code=404, detail="Project not found")

    projects_root = resolved_projects_root()
    cache_project_key = project_name if project_name else GLOBAL_SCAN_PROJECT_KEY
    is_paginated = limit is not None or offset is not None
    effective_offset = 0 if offset is None else max(0, int(offset))
    params_key = (
        episode_name or "",
        limit,
        offset,
        bool(require_project_exists),
    )

    def _compute_fp(current_entries: List[Tuple[str, str, int]]) -> str:
        return compute_fingerprint(
            {
                "project": project_name or "",
                "episode": episode_name or "",
                "limit": limit,
                "offset": offset,
                "paginated": is_paginated,
                "project_stat": project_json_stat(project_name) if require_project_exists and project_name else None,
                "entries": _collect_review_entries_stats(current_entries),
            }
        )

    entries = _review_index_entries(project_name, episode_name)
    fingerprint = _compute_fp(entries)
    etag = make_scan_etag("review-queue", fingerprint)

    if not force and if_none_match and etag_matches(if_none_match, etag):
        return None, etag, True

    if not force:
        cached = get_scan_cache_entry(
            projects_root,
            cache_project_key,
            "review_queue",
            params_key,
            fingerprint,
        )
        if cached is not None:
            cached_payload, cached_etag = cached
            return cached_payload, cached_etag, False

    items, total, has_more, drifted = _scan_review_queue_window(
        project_name,
        episode_name,
        limit=limit,
        offset=offset,
        entries=entries,
    )

    if is_paginated:
        payload: Dict = {
            "items": items,
            "count": len(items),
            "total": total,
            "limit": limit,
            "offset": effective_offset,
            "has_more": has_more,
        }
    else:
        payload = {"items": items, "count": len(items)}

    post_entries = _review_index_entries(project_name, episode_name) if drifted else entries
    post_fingerprint = _compute_fp(post_entries)
    post_etag = make_scan_etag("review-queue", post_fingerprint)

    put_scan_cache_entry(
        projects_root,
        cache_project_key,
        "review_queue",
        params_key,
        post_fingerprint,
        post_etag,
        payload,
    )
    return payload, post_etag, False


_REVIEW_SEED_BATCH_SIZE = 100


def _seed_review_index(batch_size: int = _REVIEW_SEED_BATCH_SIZE) -> int:
    """One-time scan to seed needs_review counts for episodes that existed before the
    index tracked them. Loads each translated episode's data.json once and records its
    flag count. After this, the review scan never needs a full-library walk again.

    Throttled: it sleeps briefly between batches so the bulk read can't monopolize the
    disk and starve live request handlers (it runs in a worker thread)."""
    import time
    from utils import metadata_index
    seeded = 0
    batch: List[Tuple[str, str, int]] = []
    chunk_limit = max(1, int(batch_size or _REVIEW_SEED_BATCH_SIZE))
    for proj, ep_name in metadata_index.list_translated(None):
        try:
            data = storage.load_episode(proj, ep_name)
            if data:
                cnt = sum(1 for l in data["data"] if l.get("needs_review"))
                batch.append((proj, ep_name, cnt))
        except Exception:
            pass
        seeded += 1
        if len(batch) >= chunk_limit:
            metadata_index.set_review_counts_batch(batch)
            batch.clear()
        # Gentle: pause frequently so the bulk read leaves disk headroom for live
        # request handlers. Makes the one-time seed take longer but never starves the app.
        if seeded % 3 == 0:
            time.sleep(0.1)
    if batch:
        metadata_index.set_review_counts_batch(batch)
    return seeded


def _invalidate_global_review_cache(project_name: Optional[str] = None):
    _global_review_cache["ts"] = 0.0
    _global_review_cache["data"] = None
    if project_name:
        invalidate_project_scan_cache(project_name)
    else:
        invalidate_project_scan_cache(GLOBAL_SCAN_PROJECT_KEY)


def _broadcast_review_updated(**data) -> None:
    try:
        from utils.event_broadcaster import broadcast_event
        broadcast_event("review_updated", data)
    except Exception as e:
        logger.debug(f"review_updated broadcast failed: {e}")


@router.get("/projects/review-queue")
async def get_global_review_queue(
    force: bool = False,
    project: Optional[str] = None,
    episode: Optional[str] = None,
    limit: Annotated[Optional[int], Query(ge=1)] = None,
    offset: Annotated[Optional[int], Query(ge=0)] = None,
    request: Request = None,
):
    """Get lines flagged for user review across all projects (stat-cached, off-loop, ETag).
    Supports optional project, episode, limit, and offset parameters."""
    if_none_match = request.headers.get("if-none-match") if request is not None else None
    payload, etag, not_modified = await asyncio.to_thread(
        _review_queue_cached,
        project,
        episode,
        limit,
        offset,
        if_none_match,
        force,
        False,
    )
    if not_modified and request is not None:
        return Response(status_code=304, headers={"ETag": etag})
    return conditional_json_response(request, payload, etag=etag)


@router.get("/projects/review-queue/count")
async def get_global_review_count(request: Request = None):
    """Just the badge number — a single indexed SUM() over the metadata index, no
    episode data loaded or serialized. The TopBar polls this instead of the full
    /review-queue (which returns every flagged line's text/scores) so navigating
    the app doesn't repeatedly transfer the whole flagged-line list to render one
    number."""
    from utils import metadata_index
    count = await asyncio.to_thread(metadata_index.count_review, None)
    etag = make_weak_etag(f"count-{count}")
    return conditional_json_response(request, {"count": count}, etag=etag)


@router.get("/projects/{project_name}/review-queue")
async def get_review_queue(
    project_name: str,
    episode: Optional[str] = None,
    limit: Annotated[Optional[int], Query(ge=1)] = None,
    offset: Annotated[Optional[int], Query(ge=0)] = None,
    request: Request = None,
):
    """Get lines flagged for user review across all episodes of a project (stat-cached, off-loop, ETag).
    Supports optional episode, limit, and offset parameters."""
    if_none_match = request.headers.get("if-none-match") if request is not None else None
    payload, etag, not_modified = await asyncio.to_thread(
        _review_queue_cached,
        project_name,
        episode,
        limit,
        offset,
        if_none_match,
        False,
        True,
    )
    if not_modified and request is not None:
        return Response(status_code=304, headers={"ETag": etag})
    return conditional_json_response(request, payload, etag=etag)


def _resolve_review_item_sync(
    project_name: str,
    episode_name: str,
    line_index: int,
    translated_text: Optional[str] = None,
):
    data = storage.load_episode(project_name, episode_name)
    if not data:
        raise HTTPException(status_code=404, detail="Episode not found")

    if line_index < 0 or line_index >= len(data["data"]):
        raise HTTPException(status_code=400, detail="Invalid line index")

    line = data["data"][line_index]
    old_line = copy.deepcopy(line)

    line.pop("needs_review", None)
    line.pop("review_issues", None)
    line.pop("review_scores", None)

    proj_meta = storage.load_project_metadata(project_name) or {}
    primary_lang = proj_meta.get("target_language", "Greek")
    lang_code = to_code(primary_lang)

    # Save the edited translation text if provided
    if translated_text is not None:
        line["translated"] = translated_text
        if "translations" not in line:
            line["translations"] = {}
        line["translations"][lang_code] = translated_text

        old_trans = old_line.get("translations", {}).get(lang_code) or old_line.get("translated") or ""
        if translated_text.strip() != old_trans.strip():
            from services.translation.helpers import _record_user_edits
            _record_user_edits(project_name, episode_name, [old_line], [line], lang=lang_code)

    # Check if there are any remaining needs_review lines in this episode before saving
    remaining_review = any(l.get("needs_review") for l in data["data"])
    metadata = storage.load_episode_metadata(project_name, episode_name) or {}
    if not remaining_review:
        metadata["review_status"] = "approved"
    storage.save_episode(project_name, episode_name, data["data"], metadata)
    return data["data"], metadata, remaining_review


@router.post("/projects/{project_name}/review-queue/resolve")
async def resolve_review_item(
    project_name: str,
    episode_name: str,
    line_index: int,
    translated_text: Optional[str] = None,
):
    """Mark a review-flagged line as resolved (user has verified it).

    Clears the needs_review flag and review metadata for the line.
    Optionally saves the user-edited translated text at the same time and records it in TM.
    """
    lines, metadata, remaining_review = await asyncio.to_thread(
        _resolve_review_item_sync,
        project_name,
        episode_name,
        line_index,
        translated_text,
    )

    delivered = False
    output_path = ""
    if not remaining_review:
        # All resolved: cancel debounced task, immediately auto-export
        key = (project_name, episode_name)
        existing_task = _export_tasks.pop(key, None)
        if existing_task and not existing_task.done():
            existing_task.cancel()

        try:
            from services.translation.export_formatter import auto_export_translated_subtitle
            out_path = await asyncio.to_thread(
                auto_export_translated_subtitle,
                project_name,
                episode_name,
                lines,
                metadata,
                True,
            )
            if out_path:
                output_path = str(out_path)
                delivered = True
        except Exception as e:
            logger.error(f"Failed to auto-export approved subtitle: {e}")
    else:
        # Still has review items; schedule debounced export
        _schedule_debounced_review_export(project_name, episode_name, delay=2.5)

    _invalidate_global_review_cache(project_name)
    _broadcast_review_updated(
        project_name=project_name,
        episode=episode_name,
        index=line_index,
        action="resolve",
    )
    return {
        "status": "resolved",
        "episode": episode_name,
        "index": line_index,
        "all_resolved": not remaining_review,
        "delivered": delivered,
        "output_path": output_path
    }


def _resolve_all_review_episodes_sync(project_name: str, episode: Optional[str] = None):
    """Run index lookup and review-flag clearing off the event loop."""
    from utils import metadata_index

    resolved_count = 0
    to_export = []

    if episode:
        ep_names: Optional[List[str]] = [episode]
    else:
        ep_names = None
        try:
            pairs = metadata_index.list_with_review(project_name)
            ep_names = [ep for proj, ep in pairs if proj == project_name]
            if not ep_names and not metadata_index.is_populated():
                ep_names = None
        except Exception:
            ep_names = None
        if ep_names is None:
            ep_names = storage.list_episodes(project_name)

    for ep_name in ep_names:
        data = storage.load_episode(project_name, ep_name)
        if not data:
            continue

        modified = False
        for line in data["data"]:
            if line.get("needs_review"):
                line.pop("needs_review", None)
                line.pop("review_issues", None)
                line.pop("review_scores", None)
                resolved_count += 1
                modified = True

        if modified:
            metadata = storage.load_episode_metadata(project_name, ep_name) or {}
            metadata["review_status"] = "approved"
            storage.save_episode(project_name, ep_name, data["data"], metadata)
            to_export.append((ep_name, data["data"], metadata))

    return resolved_count, to_export


def _preload_review_export_context_sync(project_name: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    proj_meta = storage.load_project_metadata(project_name) or {}
    global_config = storage.load_global_config() or {}
    return proj_meta, global_config


def _call_auto_export_with_context(
    export_fn,
    project_name: str,
    episode_name: str,
    lines: List[Dict],
    metadata: Dict,
    *,
    force: bool = True,
    proj_meta: Optional[Dict] = None,
    global_config: Optional[Dict] = None,
    dir_listing_cache: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Invoke ``export_fn`` forwarding shared batch context kwargs when supported."""
    extra_kwargs = {
        "proj_meta": proj_meta,
        "global_config": global_config,
        "dir_listing_cache": dir_listing_cache,
    }
    try:
        params = inspect.signature(export_fn).parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if not accepts_var_kw:
            extra_kwargs = {k: v for k, v in extra_kwargs.items() if k in params}
    except (ValueError, TypeError):
        pass
    return export_fn(project_name, episode_name, lines, metadata, force=force, **extra_kwargs)


@router.post("/projects/{project_name}/review-queue/resolve-all")
async def resolve_all_review_items(project_name: str, episode: Optional[str] = None):
    """Mark review-flagged lines as resolved across all episodes, or a single episode when specified."""
    from services.translation.export_formatter import auto_export_translated_subtitle

    resolved_count, to_export = await asyncio.to_thread(
        _resolve_all_review_episodes_sync, project_name, episode
    )

    for ep_name, _, _ in to_export:
        key = (project_name, ep_name)
        existing_task = _export_tasks.pop(key, None)
        if existing_task and not existing_task.done():
            existing_task.cancel()

    delivered_episodes: List[str] = []
    if to_export:
        proj_meta, global_config = await asyncio.to_thread(
            _preload_review_export_context_sync, project_name
        )
        dir_listing_cache: Dict[str, Any] = {}
        semaphore = asyncio.Semaphore(DEFAULT_EXPORT_MAX_WORKERS)

        async def _export_one(ep_name: str, lines: List[Dict], metadata: Dict) -> Optional[str]:
            async with semaphore:
                try:
                    out_path = await run_in_export_executor(
                        _call_auto_export_with_context,
                        auto_export_translated_subtitle,
                        project_name,
                        ep_name,
                        lines,
                        metadata,
                        force=True,
                        proj_meta=proj_meta,
                        global_config=global_config,
                        dir_listing_cache=dir_listing_cache,
                    )
                    return ep_name if out_path else None
                except Exception as e:
                    logger.error(f"Failed to deliver approved subtitle {ep_name}: {e}")
                    return None

        results = await asyncio.gather(
            *(_export_one(ep_name, lines, metadata) for ep_name, lines, metadata in to_export)
        )
        delivered_episodes = [ep for ep in results if ep is not None]

    _invalidate_global_review_cache(project_name)
    event_data = {"project_name": project_name, "action": "resolve_all", "count": resolved_count}
    if episode:
        event_data["episode"] = episode
    _broadcast_review_updated(**event_data)
    result = {"status": "resolved", "count": resolved_count, "delivered_episodes": delivered_episodes}
    if episode:
        result["episode"] = episode
    return result


from pydantic import BaseModel


def _save_review_line_sync(
    project_name: str,
    episode_name: str,
    line_index: int,
    translated_text: str,
) -> None:
    data = storage.load_episode(project_name, episode_name)
    if not data:
        raise HTTPException(status_code=404, detail="Episode not found")

    if line_index < 0 or line_index >= len(data["data"]):
        raise HTTPException(status_code=400, detail="Invalid line index")

    line = data["data"][line_index]
    old_line = copy.deepcopy(line)
    line["translated"] = translated_text

    # Also update the translations dict for the primary language
    proj_meta = storage.load_project_metadata(project_name) or {}
    primary_lang = proj_meta.get("target_language", "Greek")
    lang_code = to_code(primary_lang)
    if "translations" not in line:
        line["translations"] = {}
    line["translations"][lang_code] = translated_text

    old_trans = old_line.get("translations", {}).get(lang_code) or old_line.get("translated") or ""
    if translated_text.strip() != old_trans.strip():
        from services.translation.helpers import _record_user_edits
        _record_user_edits(project_name, episode_name, [old_line], [line], lang=lang_code)

    metadata = storage.load_episode_metadata(project_name, episode_name) or {}
    storage.save_episode(project_name, episode_name, data["data"], metadata)


@router.post("/projects/{project_name}/review-queue/save-line")
async def save_review_line(
    project_name: str,
    episode_name: str,
    line_index: int,
    translated_text: str,
):
    """Save edited translation text for a review-flagged line without resolving it.

    The review flags remain in place so the user can continue editing.
    """
    await asyncio.to_thread(
        _save_review_line_sync, project_name, episode_name, line_index, translated_text
    )

    _schedule_debounced_review_export(project_name, episode_name, delay=2.5)
    _invalidate_global_review_cache(project_name)

    return {"status": "saved", "episode": episode_name, "index": line_index}


class AcceptSuggestionRequest(BaseModel):
    term: str
    translation: str
    type: str = "other"
    gender: str = "n/a"


class MeasureConformanceRequest(BaseModel):
    text: str
    timecode: str


class MeasureConformanceBatchRequest(BaseModel):
    items: List[MeasureConformanceRequest]


@router.get("/projects/{project_name}/feedback/suggestions")
def get_feedback_suggestions(project_name: str, min_freq: int = 2):
    """Fetch glossary/reconciliation suggestions for the project."""
    from utils.review_feedback import get_glossary_suggestions
    db_suggestions = get_glossary_suggestions(project_name, min_freq=min_freq)
    
    file_suggestions = []
    suggestions_file = storage.project_dir(project_name) / "suggestions.json"
    if suggestions_file.exists():
        try:
            import json
            with open(suggestions_file, 'r', encoding='utf-8') as f:
                file_suggestions = json.load(f)
        except Exception:
            file_suggestions = []
            
    combined = {s["term"].lower(): s for s in file_suggestions}
    for db_s in db_suggestions:
        term_lower = db_s["term"].lower()
        if term_lower in combined:
            combined[term_lower]["occurrences"] = max(combined[term_lower]["occurrences"], db_s["occurrences"])
        else:
            combined[term_lower] = {
                "term": db_s["term"],
                "suggested_translation": db_s["translation"],
                "occurrences": db_s["occurrences"],
                "accepted": False
            }
            
    proj_meta = storage.load_project_metadata(project_name) or {}
    glossary = proj_meta.get("glossary", {})
    existing_terms = {t.get("term", "").lower().strip() for t in glossary.get("terms", []) if t.get("term")}
    
    result = [s for s in combined.values() if s["term"].lower().strip() not in existing_terms]
    return {"suggestions": result, "count": len(result)}


@router.post("/projects/{project_name}/feedback/suggestions/accept")
async def accept_feedback_suggestion(project_name: str, req: AcceptSuggestionRequest):
    """Add an accepted suggestion to the project glossary."""
    proj_meta = storage.load_project_metadata(project_name)
    if not proj_meta:
        raise HTTPException(status_code=404, detail="Project not found")
        
    glossary = proj_meta.get("glossary", {"terms": []})
    
    exists = False
    for t in glossary["terms"]:
        if t.get("term", "").lower().strip() == req.term.lower().strip():
            t["translation"] = req.translation
            t["type"] = req.type
            t["gender"] = req.gender
            exists = True
            break
            
    if not exists:
        glossary["terms"].append({
            "term": req.term,
            "translation": req.translation,
            "type": req.type,
            "gender": req.gender,
            "keep_original": False,
            "case_sensitive": False
        })
        
    proj_meta["glossary"] = glossary
    storage.save_project_metadata(project_name, proj_meta)
    
    suggestions_file = storage.project_dir(project_name) / "suggestions.json"
    if suggestions_file.exists():
        try:
            import json
            with open(suggestions_file, 'r', encoding='utf-8') as f:
                sugs = json.load(f)
            for s in sugs:
                if s["term"].lower().strip() == req.term.lower().strip():
                    s["accepted"] = True
            with open(suggestions_file, 'w', encoding='utf-8') as f:
                json.dump(sugs, f, indent=2, ensure_ascii=False)
        except Exception:
            pass
            
    from utils.cache_manager import invalidate_project_cache_async
    await invalidate_project_cache_async(project_name)
    
    return {"status": "success", "term": req.term}


class ScriptGuardRepairRequest(BaseModel):
    model: Optional[str] = None    # defaults to the project's "reconciliation" role model
    use_llm: bool = True           # False = deterministic pass only, zero requests
    export: bool = True            # re-export changed episodes next to their media
    chunk_size: Optional[int] = None


def _script_guard_scan_cached(
    project_name: str,
    if_none_match: Optional[str],
) -> Tuple[Optional[Dict], str, bool]:
    from services.script_repair_service import DEFAULT_CHUNK_SIZE, collect_project_issues

    proj_meta = storage.load_project_metadata(project_name)
    if not proj_meta:
        raise HTTPException(status_code=404, detail="Project not found")
    target_code = to_code(proj_meta.get("target_language", "Greek"))
    episodes = storage.list_episodes(project_name)
    projects_root = resolved_projects_root()

    def _fingerprint() -> str:
        return compute_fingerprint(
            {
                "project_stat": project_json_stat(project_name),
                "meta_version": storage.get_metadata_cache_version(),
                "target_code": target_code,
                "episodes": collect_episode_data_stats(project_name, episodes),
            }
        )

    fingerprint = _fingerprint()
    etag = make_scan_etag("script-guard", fingerprint)
    if if_none_match and etag_matches(if_none_match, etag):
        return None, etag, True

    cached = get_scan_cache_entry(projects_root, project_name, "script_guard_scan", (), fingerprint)
    if cached is not None:
        cached_payload, cached_etag = cached
        return cached_payload, cached_etag, False

    found = collect_project_issues(project_name, target_code)
    tickets = found["tickets"]

    per_episode: Dict[str, Dict[str, int]] = {}
    for t in tickets:
        per_episode.setdefault(t["episode"], {"episode": t["episode"], "flagged": 0})["flagged"] += 1

    payload = {
        "project": project_name,
        "chars_fixed": found["chars_fixed"],          # repairable deterministically
        "lines_flagged": len(tickets),                 # need one batched model call
        "estimated_requests": -(-len(tickets) // DEFAULT_CHUNK_SIZE),   # ceil
        "episodes_affected": len(found["episodes"]),
        "episodes": sorted(per_episode.values(), key=lambda e: e["episode"]),
        "samples": [
            {"episode": t["episode"], "current": t["current"][:120], "source": t["source"][:120]}
            for t in tickets[:8]
        ],
    }

    post_fingerprint = _fingerprint()
    post_etag = make_scan_etag("script-guard", post_fingerprint)
    put_scan_cache_entry(projects_root, project_name, "script_guard_scan", (), post_fingerprint, post_etag, payload)
    return payload, post_etag, False


@router.get("/projects/{project_name}/script-guard/scan")
async def script_guard_scan(project_name: str, request: Request = None):
    """Report wrong-alphabet contamination in a project's stored translations.

    Read-only preview for the "Fix Text" action: how much is repairable for free,
    how many lines need the model, and how many requests that will take. Nothing is
    written — :func:`repair_project_scripts` does the writing.
    """
    if_none_match = request.headers.get("if-none-match") if request is not None else None
    payload, etag, not_modified = await asyncio.to_thread(
        _script_guard_scan_cached, project_name, if_none_match
    )
    if not_modified and request is not None:
        return Response(status_code=304, headers={"ETag": etag})
    return conditional_json_response(request, payload, etag=etag)


@router.post("/projects/{project_name}/script-guard/repair")
async def script_guard_repair(project_name: str, req: ScriptGuardRepairRequest,
                              background_tasks: BackgroundTasks):
    """Fix wrong-alphabet characters across a whole project, as a background job.

    Visual twins are rewritten for free; everything else is gathered across *all*
    episodes and repaired in batched requests (~60 lines each), so a show costs a
    handful of calls rather than one per episode or per line.
    """
    if not storage.load_project_metadata(project_name):
        raise HTTPException(status_code=404, detail="Project not found")

    from services.script_repair_service import DEFAULT_CHUNK_SIZE, repair_project_scripts

    job_id = create_job("script_repair", project_name=project_name)
    background_tasks.add_task(
        repair_project_scripts, job_id, project_name, req.model,
        req.chunk_size or DEFAULT_CHUNK_SIZE, req.export, req.use_llm,
    )
    return {"job_id": job_id}


def _evaluate_conformance(text: str, timecode: str, limits: Dict, measure_line_fn) -> Dict:
    metrics = measure_line_fn(text, timecode)

    issues = []
    if metrics["cps"] > limits["max_cps"]:
        issues.append(f"reading speed {metrics['cps']} CPS > {limits['max_cps']}")
    if metrics["max_line_len"] > limits["max_chars_per_line"]:
        issues.append(f"line {metrics['max_line_len']} > {limits['max_chars_per_line']} chars")
    if metrics["line_count"] > limits["max_lines"]:
        issues.append(f"{metrics['line_count']} > {limits['max_lines']} lines")

    return {
        "metrics": metrics,
        "limits": dict(limits),
        "is_conformant": len(issues) == 0,
        "issues": issues,
    }


@router.post("/projects/{project_name}/conformance/measure")
async def measure_conformance(project_name: str, req: MeasureConformanceRequest):
    """Measure a single translated subtitle line's conformance metrics and return issues."""
    global_config = storage.load_global_config()
    from utils.subtitle_conformance import measure_line, default_limits
    limits = default_limits(global_config)
    return _evaluate_conformance(req.text, req.timecode, limits, measure_line)


@router.post("/projects/{project_name}/conformance/measure-batch")
def measure_conformance_batch(project_name: str, req: MeasureConformanceBatchRequest):
    """Measure conformance metrics for a batch of subtitle lines using one config load."""
    if not req.items:
        return {"results": []}

    global_config = storage.load_global_config()
    from utils.subtitle_conformance import measure_line, default_limits
    limits = default_limits(global_config)

    return {
        "results": [
            _evaluate_conformance(item.text, item.timecode, limits, measure_line)
            for item in req.items
        ]
    }
