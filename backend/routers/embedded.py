import asyncio
import functools
import logging
import os
import stat
from pathlib import Path
from typing import Dict, Iterable, List, Optional
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, BackgroundTasks

from utils import storage, media_probe_cache
from utils.jobs_manager import create_job, update_job, jobs
from utils.language_codes import to_code
from integrations import embedded_subs
from integrations.media_sync_engine import MediaSyncEngine, prefer_ass_for_project
from integrations.subtitle_scanner import SubtitleScannerService
from integrations.path_resolver import PathResolver
from services.embedded_extractor import (
    BatchDirEntryCache,
    _confine_mapped_media_path_sync,
    _confine_scan,
    _map_media_path_no_io,
    _resolve_missing_media_fallback_sync,
)
from utils.media_roots import runtime_roots, validate_runtime_path_in_roots
from utils.source_clean import import_and_clean_srt
from routers.schemas import ExtractEmbeddedRequest, BatchExtractEmbeddedRequest, ProbeMediaTestRequest

router = APIRouter()
logger = logging.getLogger(__name__)

BATCH_EXTRACT_CONCURRENCY = 4


def _get_batch_extract_concurrency() -> int:
    try:
        return max(1, int(BATCH_EXTRACT_CONCURRENCY))
    except (TypeError, ValueError):
        return 4


def _get_tools_and_config():
    global_config = storage.load_global_config()
    tools = embedded_subs.resolve_tools(global_config)
    return tools, global_config


def _get_project_embedded_settings(proj_meta: Dict, global_config: Dict):
    proj_settings = proj_meta.get("settings") or {}
    source_lang = global_config.get("arr_source_language", "en")
    
    keywords_raw = proj_settings.get("embedded_deprioritize_keywords") or global_config.get("embedded_deprioritize_keywords")
    keywords = embedded_subs.parse_keywords(keywords_raw)
    
    prefer_ass = prefer_ass_for_project(proj_meta)
    return source_lang, keywords, prefer_ass


def _batch_media_paths_exist(media_paths: Iterable[str]) -> Dict[str, bool]:
    """Check existence of media paths using one ``os.scandir()`` per unique parent directory.

    Normalizes entry names with ``os.path.normcase`` for Windows/SMB compatibility.
    Falls back to ``Path.exists()`` only for symlink entries (so broken symlinks still
    return ``False``), degenerate paths without a filename, or folders where
    ``os.scandir()`` raises ``PermissionError`` or another ``OSError``.
    """
    results: Dict[str, bool] = {}
    grouped: Dict[str, tuple[Path, List[tuple[str, str]]]] = {}

    for raw_path in media_paths:
        if not raw_path or raw_path in results:
            continue
        p = Path(raw_path)
        if not p.name:
            try:
                results[raw_path] = p.exists()
            except OSError:
                results[raw_path] = False
            continue
        parent = p.parent
        parent_key = os.path.normcase(str(parent))
        bucket = grouped.get(parent_key)
        if bucket is None:
            grouped[parent_key] = (parent, [(raw_path, os.path.normcase(p.name))])
        else:
            bucket[1].append((raw_path, os.path.normcase(p.name)))

    for parent_dir, items in grouped.values():
        try:
            with os.scandir(parent_dir) as it:
                entries: Dict[str, bool] = {}
                for entry in it:
                    norm_entry = os.path.normcase(entry.name)
                    try:
                        is_link = entry.is_symlink()
                    except OSError:
                        is_link = True
                    if norm_entry in entries:
                        entries[norm_entry] = entries[norm_entry] or is_link
                    else:
                        entries[norm_entry] = is_link
        except (FileNotFoundError, NotADirectoryError):
            for raw_path, _ in items:
                results[raw_path] = False
            continue
        except OSError:
            for raw_path, _ in items:
                try:
                    results[raw_path] = Path(raw_path).exists()
                except OSError:
                    results[raw_path] = False
            continue

        for raw_path, norm_name in items:
            is_link = entries.get(norm_name)
            if is_link is None:
                results[raw_path] = False
            elif is_link:
                try:
                    results[raw_path] = Path(raw_path).exists()
                except OSError:
                    results[raw_path] = False
            else:
                results[raw_path] = True

    return results


def _load_probe_context_sync(project_name: str, episode_name: str):
    """Load project/episode metadata, global config, and embedded tools off the event loop."""
    proj_meta = storage.load_project_metadata(project_name)
    if not proj_meta:
        raise HTTPException(status_code=404, detail="Project not found")

    ep_meta = storage.load_episode_metadata(project_name, episode_name)
    if ep_meta is None:
        if not storage.episode_dir(project_name, episode_name).exists():
            raise HTTPException(status_code=404, detail="Episode not found")
        ep_meta = {}

    tools, global_config = _get_tools_and_config()
    return proj_meta, ep_meta, tools, global_config


def _resolve_and_verify_media_file_sync(resolver: PathResolver, raw_path: str, ep_name: str) -> Optional[str]:
    """Synchronous media file resolution with existence checks (INT-P1-01)."""
    try:
        found = resolver.find_media_file(raw_path, episode_name=ep_name)
        if found:
            return found
        resolved = resolver.resolve(raw_path)
        if Path(resolved).exists():
            return resolved
    except OSError:
        pass
    return None


def _resolve_and_validate_media_file_sync(
    resolver: PathResolver,
    raw_path: str,
    ep_name: str,
    global_config: Dict,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Resolve media file and validate runtime root containment off the event loop."""
    allowed_roots = runtime_roots(global_config)
    resolved_media = _resolve_and_verify_media_file_sync(resolver, raw_path, ep_name)
    if not resolved_media:
        return None, None, None

    ok_root, safe_resolved, reason = validate_runtime_path_in_roots(
        resolved_media, allowed_roots, must_exist=True, expect_dir=False
    )
    if not ok_root or safe_resolved is None:
        return None, resolved_media, reason
    return str(safe_resolved), None, None


@router.get("/projects/{project_name}/episodes/{episode_name}/embedded/probe")
async def probe_episode_embedded(project_name: str, episode_name: str, force_refresh: bool = False):
    """Probe the media container linked to an episode and return diagnostic analysis of all subtitle tracks."""
    proj_meta, ep_meta, tools, global_config = await asyncio.to_thread(
        _load_probe_context_sync, project_name, episode_name
    )

    media_path = ep_meta.get("arr_media_path")
    if media_path:
        resolver = PathResolver(global_config.get("arr_path_mappings", []))
        try:
            safe_media, blocked_media, blocked_reason = await asyncio.wait_for(
                asyncio.to_thread(
                    _resolve_and_validate_media_file_sync,
                    resolver,
                    media_path,
                    episode_name,
                    global_config,
                ),
                timeout=5.0,
            )
            if blocked_media is not None:
                logger.warning(
                    "Blocked embedded probe for unsafe or out-of-root media path %r (%s/%s): %s",
                    blocked_media,
                    project_name,
                    episode_name,
                    blocked_reason,
                )
                media_path = None
            elif safe_media is not None:
                media_path = safe_media
                if ep_meta.get("arr_media_path") != media_path:
                    ep_meta["arr_media_path"] = media_path
                    await asyncio.to_thread(
                        storage.save_episode_metadata,
                        project_name,
                        episode_name,
                        ep_meta,
                        update_stats=False,
                    )
            else:
                media_path = None
        except asyncio.TimeoutError:
            logger.warning(f"Timeout probing media file for episode {episode_name} at {media_path} (SMB offline)")
            media_path = None

    if not media_path:
        return {
            "has_media": False,
            "media_path": media_path,
            "media_filename": Path(media_path).name if media_path else None,
            "error": "No media file linked to this episode or media file is unreachable on disk.",
            "tools_available": bool(tools),
            "tracks": [],
            "current_format": (ep_meta.get("original_format") or ep_meta.get("original_extension") or "srt").lstrip(".").lower(),
        }

    if not tools:
        return {
            "has_media": True,
            "media_path": media_path,
            "media_filename": Path(media_path).name,
            "tools_available": False,
            "error": "ffmpeg / ffprobe not found. Configure ffmpeg_path in Settings or install on PATH.",
            "tracks": [],
            "current_format": (ep_meta.get("original_format") or ep_meta.get("original_extension") or "srt").lstrip(".").lower(),
        }

    loop = asyncio.get_running_loop()
    try:
        tracks = await loop.run_in_executor(
            None,
            lambda: media_probe_cache.get_or_probe_tracks(
                media_path,
                tools,
                config=global_config,
                force_refresh=force_refresh,
                raise_on_failure=True,
            ),
        )
    except embedded_subs.ProbeFailed as e:
        logger.warning(f"Probe failed for {project_name}/{episode_name} ({media_path}): {e}")
        return {
            "has_media": True,
            "media_path": media_path,
            "media_filename": Path(media_path).name,
            "tools_available": True,
            "error": f"Failed to probe media file: {e}",
            "tracks": [],
            "current_format": (ep_meta.get("original_format") or ep_meta.get("original_extension") or "srt").lstrip(".").lower(),
        }

    source_lang, keywords, prefer_ass = _get_project_embedded_settings(proj_meta, global_config)
    analysis = embedded_subs.analyze_tracks_for_ui(tracks, source_lang, keywords)

    sidecar = embedded_subs.sidecar_path_for(media_path, source_lang)
    sidecar_exists = await asyncio.to_thread(sidecar.exists)

    current_format = (ep_meta.get("original_format") or ep_meta.get("original_extension") or "srt").lstrip(".").lower()
    is_embedded_extracted = bool(ep_meta.get("embedded_extracted"))
    extracted_track = ep_meta.get("embedded_track")

    return {
        "has_media": True,
        "media_path": media_path,
        "media_filename": Path(media_path).name,
        "tools_available": True,
        "ffmpeg_path": tools.ffmpeg,
        "ffprobe_path": tools.ffprobe,
        "sidecar_exists": sidecar_exists,
        "sidecar_path": str(sidecar),
        "current_format": current_format,
        "is_embedded_extracted": is_embedded_extracted,
        "extracted_track": extracted_track,
        "source_lang_code": source_lang,
        "prefer_ass": prefer_ass,
        "tracks": analysis["tracks"],
        "recommended_stream_index": analysis["recommended_stream_index"],
        "total_tracks": analysis["total_tracks"],
        "ass_tracks_count": analysis.get("ass_tracks_count", 0),
        "srt_tracks_count": analysis.get("srt_tracks_count", 0),
        "text_tracks_count": analysis.get("text_tracks_count", 0),
        "image_tracks_count": analysis.get("image_tracks_count", 0),
        "has_candidate": analysis["has_candidate"],
    }


@router.post("/projects/{project_name}/episodes/{episode_name}/embedded/extract")
async def extract_episode_embedded(project_name: str, episode_name: str, request: ExtractEmbeddedRequest):
    """Manually extract a chosen (or recommended) embedded subtitle track from the episode's media file."""
    from services.embedded_extractor import extract_embedded_for_episode
    try:
        res = await extract_embedded_for_episode(
            project_name=project_name,
            episode_name=episode_name,
            stream_index=request.stream_index,
            force=request.force,
            migrate_srt=request.migrate_srt,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Failed to extract embedded subtitle for {project_name}/{episode_name}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Extraction error: {str(e)}")

    if request.auto_translate:
        from services.queue_service import enqueue_translation, PRIORITY_MANUAL
        await asyncio.to_thread(enqueue_translation, project_name, episode_name, PRIORITY_MANUAL)

    return res



@router.get("/projects/{project_name}/embedded/status")
def get_project_embedded_status(project_name: str):
    """Aggregate embedded subtitle status across all episodes in a project.

    Declared as a synchronous ``def`` handler so FastAPI dispatches it to AnyIO's
    default 40-thread worker pool instead of blocking the asyncio event loop.
    Media file existence checks are batched per unique parent directory via
    ``os.scandir()`` to avoid serial per-episode NAS ``stat()`` round-trips.
    """
    proj_meta = storage.load_project_metadata(project_name)
    if not proj_meta:
        raise HTTPException(status_code=404, detail="Project not found")

    tools, global_config = _get_tools_and_config()
    source_lang, keywords, prefer_ass = _get_project_embedded_settings(proj_meta, global_config)

    episodes = storage.list_episodes_with_metadata(project_name)
    total = len(episodes)
    with_media = 0
    ass_episodes = 0
    srt_episodes = 0
    extracted_count = 0
    extractable_candidates = []

    media_exists = _batch_media_paths_exist(
        (ep.get("metadata") or {}).get("arr_media_path") for ep in episodes
    )

    for ep in episodes:
        meta = ep.get("metadata") or {}
        media_path = meta.get("arr_media_path")
        orig_fmt = (meta.get("original_format") or meta.get("original_extension") or "srt").lstrip(".").lower()
        if orig_fmt in ("ass", "ssa"):
            ass_episodes += 1
        else:
            srt_episodes += 1

        if meta.get("embedded_extracted"):
            extracted_count += 1

        if media_path and media_exists.get(media_path, False):
            with_media += 1
            if orig_fmt not in ("ass", "ssa") or prefer_ass:
                extractable_candidates.append(ep.get("name"))

    return {
        "project_name": project_name,
        "tools_available": bool(tools),
        "prefer_ass": prefer_ass,
        "total_episodes": total,
        "episodes_with_media": with_media,
        "ass_episodes": ass_episodes,
        "srt_episodes": srt_episodes,
        "embedded_extracted_count": extracted_count,
        "extractable_episodes": extractable_candidates,
    }


def _keeps_source(is_ass: bool, prefer: Optional[str], prefer_ass: bool) -> bool:
    """Whether an episode's existing source stays (without "extract again"): one in the chosen format; for the
    usual pick (``prefer`` None), any source, except an SRT in a project that wants ASS (anime), which gives way
    to the video's ASS track."""
    if prefer == "srt":
        return not is_ass
    if prefer == "ass":
        return is_ass
    return is_ass or not prefer_ass


async def _run_batch_extract(job_id: str, project_name: str, episode_names: Optional[List[str]], force: bool,
                             migrate_srt: bool, prefer: Optional[str] = None, translate_after: bool = False):
    """Background task: extract the source-language subtitle track of each episode's video into a file next to
    it (``.ass`` or ``.srt``) and import it. ``prefer`` picks the format when the video has both; ``translate_after``
    queues every extracted episode for translation as soon as its subtitle is in, starts a stopped runner for it,
    and keeps a runner that does not watch the queue waiting until the last episode is extracted."""
    if not translate_after:
        return await _extract_batch(job_id, project_name, episode_names, force, migrate_srt, prefer, False)
    from services import agent_runner
    with agent_runner.expecting_translations():
        return await _extract_batch(job_id, project_name, episode_names, force, migrate_srt, prefer, True)


def _load_batch_setup_sync(
    project_name: str,
    episode_names: Optional[List[str]],
    translate_after: bool,
):
    proj_meta = storage.load_project_metadata(project_name)
    if not proj_meta:
        return None, None, None, None, None, None, None

    tools, global_config = _get_tools_and_config()
    if not tools:
        return proj_meta, None, global_config, None, None, None, None

    translate_options = None
    if translate_after:
        from services.queue_service import translation_options_for
        translate_options = {k: v for k, v in translation_options_for(project_name).items() if v is not None}

    all_episodes = storage.list_episodes_with_metadata(project_name)
    episode_meta_map: Dict[str, Optional[dict]] = {
        e["name"]: e.get("metadata")
        for e in all_episodes
        if e.get("name")
    }
    if episode_names is not None:
        target_list = [ep for ep in episode_names if ep]
    else:
        target_list = [e["name"] for e in all_episodes]

    path_resolver = PathResolver(global_config.get("arr_path_mappings", []))
    return proj_meta, tools, global_config, target_list, episode_meta_map, path_resolver, translate_options


def _preflight_batch_episode_sync(
    project_name: str,
    ep_name: str,
    path_resolver: PathResolver,
    force: bool,
    prefer: Optional[str],
    prefer_ass: bool,
    episode_meta_map: Optional[Dict[str, Optional[dict]]] = None,
    allowed_roots: Optional[List[Path]] = None,
):
    if episode_meta_map is not None and ep_name in episode_meta_map:
        cached_meta = episode_meta_map[ep_name]
        ep_meta = dict(cached_meta) if cached_meta else None
    else:
        ep_meta = storage.load_episode_metadata(project_name, ep_name)
    if not ep_meta:
        return "skip_no_meta", None, None, None

    orig_fmt = (ep_meta.get("original_format") or ep_meta.get("original_extension") or "srt").lstrip(".").lower()
    is_ass = orig_fmt in ("ass", "ssa")
    if not force and _keeps_source(is_ass, prefer, prefer_ass):
        has_actual_sub = (
            ep_meta.get("has_source_sub", True) and ep_meta.get("line_count", 0) > 0
        ) or storage.original_subtitle_exists(project_name, ep_name)
        if has_actual_sub:
            return "skip_has_sub", ep_meta, ep_meta.get("arr_media_path"), orig_fmt

    raw_media_path = ep_meta.get("arr_media_path")
    if not raw_media_path:
        return "skip_no_media", ep_meta, None, None

    resolved_media_path = _confine_mapped_media_path_sync(
        project_name,
        ep_name,
        raw_media_path,
        _map_media_path_no_io(path_resolver, raw_media_path),
        ep_meta,
        path_resolver,
        allowed_roots,
    )
    if resolved_media_path is None:
        return "skip_blocked", ep_meta, None, None
    return "extract", ep_meta, resolved_media_path, orig_fmt


async def _extract_batch(job_id: str, project_name: str, episode_names: Optional[List[str]], force: bool,
                         migrate_srt: bool, prefer: Optional[str], translate_after: bool):
    try:
        if job_id in jobs and getattr(jobs[job_id], "cancelled", False):
            update_job(
                job_id,
                status="cancelled",
                message="Batch extraction cancelled by user.",
                log="[CANCELLED] Batch extraction cancelled by user before start.",
            )
            return

        update_job(job_id, status="running", progress=0.0, message="Starting the subtitle extraction...")
        proj_meta, tools, global_config, target_list, episode_meta_map, path_resolver, translate_options = await asyncio.to_thread(
            _load_batch_setup_sync, project_name, episode_names, translate_after
        )
        if not proj_meta:
            if not (job_id in jobs and getattr(jobs[job_id], "cancelled", False)):
                update_job(job_id, status="failed", message="Project not found")
            return

        if not tools:
            if not (job_id in jobs and getattr(jobs[job_id], "cancelled", False)):
                update_job(job_id, status="failed", message="ffmpeg / ffprobe not found. Configure in Settings.")
            return

        source_lang, keywords, prefer_ass = _get_project_embedded_settings(proj_meta, global_config)
        allowed_roots = await asyncio.to_thread(runtime_roots, global_config)
        prefer = (prefer or "").strip().lower()
        if prefer not in ("ass", "srt"):
            prefer = None   # the usual pick: ASS when the video has both
        queued_for_translation = 0
        runner_problem = None
        from services import engine_policy
        engine_is_agent = engine_policy.first(global_config) == "agent"
        if translate_after:
            from services import agent_runner
            from services.queue_service import PRIORITY_MANUAL, enqueue_translation

        total = len(target_list)

        update_job(job_id, log=f"Scanning {total} episode(s) for embedded subtitle tracks "
                              f"({'SRT first' if prefer == 'srt' else 'ASS first'})...")

        extracted = 0
        skipped = 0
        failed = 0
        completed_count = 0
        indexed_results: List[tuple[int, dict]] = []

        loop = asyncio.get_running_loop()

        tgt_code = to_code(proj_meta.get("target_language", "Greek"))
        scanner = SubtitleScannerService(source_lang_code=source_lang, target_lang_code=tgt_code)
        dir_cache = BatchDirEntryCache(scanner)

        def _is_cancelled() -> bool:
            return job_id in jobs and getattr(jobs[job_id], "cancelled", False)

        sem = asyncio.Semaphore(_get_batch_extract_concurrency())
        worker_tasks: List[asyncio.Task] = []
        committing_tasks: set[asyncio.Task] = set()

        def _cancel_non_committing_tasks() -> None:
            for t in worker_tasks:
                if not t.done() and t not in committing_tasks:
                    t.cancel()

        def _record_progress() -> None:
            nonlocal completed_count
            completed_count += 1
            if not _is_cancelled() and total > 0:
                progress_pct = (completed_count / total) * 100.0
                update_job(
                    job_id,
                    progress=progress_pct,
                    message=f"Processed {completed_count}/{total} episodes ({extracted} extracted)",
                )

        async def _process_episode(idx: int, ep_name: str) -> None:
            nonlocal extracted, skipped, failed, queued_for_translation, runner_problem
            if _is_cancelled():
                return

            async with sem:
                if _is_cancelled():
                    return

                preflight_status, ep_meta, media_path, orig_fmt = await asyncio.to_thread(
                    _preflight_batch_episode_sync,
                    project_name,
                    ep_name,
                    path_resolver,
                    force,
                    prefer,
                    prefer_ass,
                    episode_meta_map,
                    allowed_roots,
                )
                if _is_cancelled():
                    return

                if preflight_status == "skip_no_meta":
                    skipped += 1
                    _record_progress()
                    return
                if preflight_status == "skip_no_media":
                    update_job(job_id, log=f"[{ep_name}] Skipped: no reachable media file.")
                    skipped += 1
                    _record_progress()
                    return
                if preflight_status == "skip_blocked":
                    update_job(job_id, log=f"[{ep_name}] Skipped: the media file is outside the allowed media folders.")
                    skipped += 1
                    _record_progress()
                    return
                if preflight_status == "skip_has_sub":
                    update_job(job_id, log=f"[{ep_name}] Skipped: already has a .{orig_fmt} source (extract again to replace it).")
                    skipped += 1
                    _record_progress()
                    return

                raw_media_path = ep_meta.get("arr_media_path")
                media_dir_entry, _ = await dir_cache.ensure_and_lookup(media_path)
                if _is_cancelled():
                    return

                if media_dir_entry is not None:
                    if ep_meta.get("arr_media_path") != media_path:
                        ep_meta["arr_media_path"] = media_path
                        await asyncio.to_thread(
                            storage.save_episode_metadata,
                            project_name,
                            ep_name,
                            ep_meta,
                            update_stats=False,
                        )
                else:
                    fallback_media = await asyncio.to_thread(
                        _resolve_missing_media_fallback_sync,
                        project_name,
                        ep_name,
                        raw_media_path,
                        media_path,
                        ep_meta,
                        path_resolver,
                        search_local_dirs=True,
                        allowed_roots=allowed_roots,
                    )
                    if _is_cancelled():
                        return
                    if not fallback_media:
                        update_job(job_id, log=f"[{ep_name}] Skipped: no reachable media file.")
                        skipped += 1
                        _record_progress()
                        return
                    media_path = fallback_media
                    media_dir_entry, _ = await dir_cache.ensure_and_lookup(media_path)
                    if _is_cancelled():
                        return

                # Probe media
                try:
                    tracks = await loop.run_in_executor(
                        None,
                        lambda mp=media_path, de=media_dir_entry: media_probe_cache.get_or_probe_tracks(
                            mp,
                            tools,
                            config=global_config,
                            force_refresh=force,
                            raise_on_failure=True,
                            dir_entry=de,
                        ),
                    )
                    if _is_cancelled():
                        return

                    chosen_track = embedded_subs.select_track(tracks, source_lang, keywords, prefer_ass=prefer_ass,
                                                              prefer_format=prefer)
                    if not chosen_track:
                        update_job(job_id, log=f"[{ep_name}] No usable subtitle track found in {Path(media_path).name}.")
                        skipped += 1
                        _record_progress()
                        return

                    sidecar = embedded_subs.sidecar_path_for(media_path, source_lang, ext=chosen_track.output_format)
                    # Files are read and written through the validated path; caches keep the path as mapped.
                    sidecar_ok, safe_sidecar, blocked_reason = await asyncio.to_thread(
                        validate_runtime_path_in_roots, sidecar, allowed_roots, must_exist=False, expect_dir=False
                    )
                    if not sidecar_ok or safe_sidecar is None:
                        logger.warning("Blocked embedded sidecar %r (%s/%s): %s",
                                       str(sidecar), project_name, ep_name, blocked_reason)
                        update_job(job_id, log=f"[{ep_name}] Skipped: subtitle file {sidecar.name} is not allowed ({blocked_reason}).")
                        skipped += 1
                        _record_progress()
                        return
                    content = ""
                    wrote_sidecar = False
                    sidecar_dir_entry = None
                    if not force:
                        if dir_cache.has_accessible_dir(str(sidecar)):
                            sidecar_dir_entry = dir_cache.lookup_entry(str(sidecar))
                            sidecar_exists = sidecar_dir_entry is not None
                        else:
                            sidecar_exists = await asyncio.to_thread(sidecar.exists)
                    else:
                        sidecar_exists = False

                    if not force and sidecar_exists:
                        if _is_cancelled():
                            return
                        existing = await loop.run_in_executor(None, MediaSyncEngine._read_file, str(safe_sidecar))
                        if existing and embedded_subs.looks_like_usable_sub(existing, ext=chosen_track.output_format):
                            content = existing
                            update_job(
                                job_id,
                                log=f"[{ep_name}] Reusing existing sidecar {sidecar.name}.",
                            )

                    if not content:
                        if _is_cancelled():
                            return
                        update_job(
                            job_id,
                            log=f"[{ep_name}] Extracting stream #{chosen_track.index} [{chosen_track.output_format.upper()}] "
                                f"({chosen_track.title or 'untitled'}, {chosen_track.frames or '?'} cues) from {Path(media_path).name}...",
                        )
                        content = await embedded_subs.extract_track(media_path, chosen_track, tools=tools, config=global_config)
                        if not embedded_subs.looks_like_usable_sub(content, ext=chosen_track.output_format):
                            update_job(job_id, log=f"[{ep_name}] Extracted track had no dialogue events — skipped.")
                            skipped += 1
                            _record_progress()
                            return
                        current = asyncio.current_task()
                        if current is not None:
                            committing_tasks.add(current)
                        if _is_cancelled():
                            _cancel_non_committing_tasks()
                        await loop.run_in_executor(None, embedded_subs.write_sidecar, safe_sidecar, content)
                        wrote_sidecar = True
                        sidecar_dir_entry = None
                    else:
                        current = asyncio.current_task()
                        if current is not None:
                            committing_tasks.add(current)

                    if wrote_sidecar:
                        scan = await dir_cache.refresh_after_sidecar_write(
                            media_path, sidecar, invalidate_entry=True, return_scan=True
                        )
                    else:
                        _, _, scan = await dir_cache.scan_media(media_path)
                    scan = await asyncio.to_thread(_confine_scan, scan, allowed_roots, f"{project_name}/{ep_name}")

                    migrated_sibling = None
                    if migrate_srt and ep_meta:
                        migrated_sibling = await loop.run_in_executor(
                            None, MediaSyncEngine._migrate_primary_format_flip,
                            project_name, ep_name, scan, ep_meta,
                        )
                        if migrated_sibling:
                            update_job(job_id, log=f"[{ep_name}] Preserved existing SRT translation at '{migrated_sibling}'.")

                    target_content = None
                    if scan.has_target_sub and scan.target_sub_path and not ep_meta.get("translated"):
                        target_content = await loop.run_in_executor(None, MediaSyncEngine._read_file, scan.target_sub_path)

                    if not wrote_sidecar and sidecar_dir_entry is not None:
                        sidecar_fingerprint = await asyncio.to_thread(
                            MediaSyncEngine._fingerprint, str(sidecar), dir_entry=sidecar_dir_entry
                        )
                    else:
                        sidecar_fingerprint = await asyncio.to_thread(MediaSyncEngine._fingerprint, str(sidecar))
                    extra_metadata = {
                        "arr_source": True,
                        "arr_sub_path": str(sidecar),
                        "arr_media_path": media_path,
                        "arr_has_target": scan.has_target_sub,
                        "arr_target_path": scan.target_sub_path if scan.has_target_sub else None,
                        "embedded_extracted": True,
                        "embedded_track": chosen_track.to_dict(),
                        "embedded_track_candidates": embedded_subs.describe_candidates(tracks),
                        "embedded_extracted_at": datetime.now(timezone.utc).isoformat(),
                    }

                    def _do_batch_import(
                        pn=project_name,
                        en=ep_name,
                        cnt=content,
                        fn=sidecar.name,
                        fp=sidecar_fingerprint,
                        tc=target_content,
                        em=extra_metadata,
                        gc=global_config,
                    ):
                        return import_and_clean_srt(
                            project_name=pn,
                            episode_name=en,
                            raw_srt_content=cnt,
                            filename=fn,
                            fingerprint=fp,
                            target_srt_content=tc,
                            extra_metadata=em,
                            update_stats=False,
                            global_config=gc,
                        )

                    res = await loop.run_in_executor(None, _do_batch_import)

                    extracted += 1
                    indexed_results.append((
                        idx,
                        {"name": ep_name, "stream": chosen_track.index, "format": chosen_track.output_format,
                         "cues": res.get("line_count", 0)},
                    ))
                    update_job(job_id, log=f"[{ep_name}] ✓ Extracted {chosen_track.output_format.upper()} to {sidecar.name} "
                                           f"and imported {res.get('line_count', 0)} cues.")
                    if (
                        not _is_cancelled()
                        and translate_after
                        and await asyncio.to_thread(
                            enqueue_translation, project_name, ep_name, PRIORITY_MANUAL, translate_options
                        )
                    ):
                        queued_for_translation += 1
                        if engine_is_agent:
                            problem = await asyncio.to_thread(
                                agent_runner.ensure_running, f"Started for the episodes the extraction of {project_name} queues.")
                            if problem and not runner_problem:
                                runner_problem = problem
                                update_job(job_id, log=f"The runner could not be started ({problem}); start it in Activity.")
                except Exception as e:
                    if _is_cancelled():
                        _cancel_non_committing_tasks()
                        return
                    failed += 1
                    logger.error(f"Failed to extract embedded ASS for {project_name}/{ep_name}: {e}", exc_info=True)
                    update_job(job_id, log=f"[{ep_name}] ✗ Error: {e}")

                _record_progress()

                if _is_cancelled():
                    _cancel_non_committing_tasks()

        async def _cancel_watcher() -> None:
            while True:
                if _is_cancelled():
                    _cancel_non_committing_tasks()
                    return
                await asyncio.sleep(0.02)

        try:
            if target_list:
                worker_tasks = [
                    asyncio.create_task(_process_episode(idx, ep_name))
                    for idx, ep_name in enumerate(target_list)
                ]
                watcher_task = asyncio.create_task(_cancel_watcher())
                try:
                    await asyncio.gather(*worker_tasks, return_exceptions=True)
                except asyncio.CancelledError:
                    for t in worker_tasks:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*worker_tasks, return_exceptions=True)
                    raise
                finally:
                    watcher_task.cancel()
                    try:
                        await watcher_task
                    except asyncio.CancelledError:
                        pass
        finally:
            storage._invalidate_episodes_list_cache(project_name)
            if extracted > 0:
                await asyncio.to_thread(storage.update_project_stats_on_change, project_name)

        if _is_cancelled():
            update_job(
                job_id,
                status="cancelled",
                message=f"Batch extraction cancelled by user after {extracted} episode(s).",
                log="[CANCELLED] Batch extraction cancelled by user.",
            )
            return

        results = [item for _, item in sorted(indexed_results, key=lambda pair: pair[0])]

        update_job(
            job_id,
            status="completed",
            progress=100.0,
            message=(f"Extraction complete: {extracted} extracted, {skipped} skipped, {failed} failed"
                     + (f"; {queued_for_translation} queued for translation." if translate_after else ".")),
            result={"extracted": extracted, "skipped": skipped, "failed": failed, "results": results,
                    "queued_for_translation": queued_for_translation},
        )

    except Exception as e:
        if job_id in jobs and getattr(jobs[job_id], "cancelled", False):
            update_job(
                job_id,
                status="cancelled",
                message="Batch extraction cancelled by user.",
                log="[CANCELLED] Batch extraction cancelled by user.",
            )
            return
        logger.error(f"Batch extraction failed for {project_name}: {e}", exc_info=True)
        update_job(job_id, status="failed", message=f"Batch extraction failed: {e}", log=str(e))


@router.post("/projects/{project_name}/embedded/extract-all")
def batch_extract_embedded_endpoint(project_name: str, background_tasks: BackgroundTasks, request: BatchExtractEmbeddedRequest):
    """Trigger a batch extraction job for embedded ASS tracks across multiple episodes."""
    proj_meta = storage.load_project_metadata(project_name)
    if not proj_meta:
        raise HTTPException(status_code=404, detail="Project not found")

    # Deduplicate: return active job ID if an extraction is already running for the project
    for existing_id, existing_job in list(jobs.items()):
        if (
            (existing_job.project_name or "").casefold() == project_name.casefold()
            and existing_id.startswith("batch_extract_embedded_")
            and existing_job.status in ("pending", "running")
            and not getattr(existing_job, "cancelled", False)
        ):
            return {"job_id": existing_id}

    job_id = create_job("batch_extract_embedded", project_name=project_name)
    background_tasks.add_task(
        _run_batch_extract,
        job_id,
        project_name,
        request.episode_names,
        request.force,
        request.migrate_srt,
        request.prefer,
        request.translate_after,
    )
    return {"job_id": job_id}


_OUTSIDE_MEDIA_ROOT_DETAIL = "Path is outside configured media roots."


def _validate_media_probe_target_sync(media_path: str):
    """Validate media_path extension and, in strict mode, media root containment before stat()."""
    from utils.media_roots import mapped_roots, resolve_within_roots
    from utils.subtitle_naming import VIDEO_EXTS

    if "\x00" in media_path:
        raise HTTPException(status_code=400, detail=_OUTSIDE_MEDIA_ROOT_DETAIL)

    p = Path(media_path)
    if p.suffix.lower() not in VIDEO_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Not a video file (expected one of {', '.join(sorted(VIDEO_EXTS))})",
        )

    tools, global_config = _get_tools_and_config()
    allowed_roots = mapped_roots(global_config)
    resolved = resolve_within_roots(p, allowed_roots)
    if resolved is None:
        raise HTTPException(status_code=400, detail=_OUTSIDE_MEDIA_ROOT_DETAIL)

    if resolved.suffix.lower() not in VIDEO_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Not a video file (expected one of {', '.join(sorted(VIDEO_EXTS))})",
        )

    try:
        st = resolved.stat()
    except OSError:
        raise HTTPException(status_code=400, detail=f"File does not exist: {media_path}")

    if not stat.S_ISREG(st.st_mode):
        raise HTTPException(
            status_code=400,
            detail=f"Not a video file (expected one of {', '.join(sorted(VIDEO_EXTS))})",
        )

    if not tools:
        raise HTTPException(status_code=400, detail="ffmpeg / ffprobe not found on system or settings.")

    return str(resolved), resolved.name, st.st_size, tools, global_config


@router.post("/api/settings/test-media-probe")
async def test_media_probe_endpoint(request: ProbeMediaTestRequest):
    """Diagnostic tool endpoint to test ffprobe on a video file (inside the mapped folders in strict mode)."""
    media_path = (request.media_path or "").strip()
    if not media_path:
        raise HTTPException(status_code=400, detail="media_path is required")

    resolved_path, media_filename, file_size_bytes, tools, global_config = await asyncio.to_thread(
        _validate_media_probe_target_sync, media_path
    )

    loop = asyncio.get_running_loop()
    tracks = await loop.run_in_executor(None, embedded_subs.probe_subtitle_tracks, resolved_path, tools)

    source_lang = global_config.get("arr_source_language", "en")
    keywords = embedded_subs.parse_keywords(global_config.get("embedded_deprioritize_keywords"))
    analysis = embedded_subs.analyze_tracks_for_ui(tracks, source_lang, keywords)

    return {
        "media_path": media_path,
        "media_filename": media_filename,
        "file_size_mb": round(file_size_bytes / (1024 * 1024), 2),
        "tools": {
            "ffmpeg": tools.ffmpeg,
            "ffprobe": tools.ffprobe,
        },
        **analysis,
    }
