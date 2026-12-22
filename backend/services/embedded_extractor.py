"""
Embedded Subtitle Extractor Service.

Provides standalone and batch extraction of embedded subtitle tracks (ASS/SRT)
from media video containers (MKV/MP4), used by routes, the background translation worker,
and the auto pipeline.
"""

import asyncio
import functools
import logging
import os
from pathlib import Path
from typing import List, Dict, Optional, Any
from datetime import datetime, timezone

from utils import storage, media_probe_cache
from utils.language_codes import to_code
from integrations import embedded_subs
from integrations.media_sync_engine import MediaSyncEngine, prefer_ass_for_project
from integrations.subtitle_scanner import SubtitleScannerService
from utils.source_clean import import_and_clean_srt

logger = logging.getLogger(__name__)

_UNSET = object()

BATCH_EXTRACT_CONCURRENCY = 4


def _get_batch_extract_concurrency() -> int:
    try:
        return max(1, int(BATCH_EXTRACT_CONCURRENCY))
    except (TypeError, ValueError):
        return 4


def _norm_parent(path_value: Any) -> Path:
    return Path(os.path.normpath(str(path_value))).parent


def _cache_matches_media_dir(
    media_path: str,
    dir_files: Optional[List[Path]],
    dir_index: Optional[dict],
    initial_media_path: Optional[str],
) -> bool:
    """Return True when cached dir_files/dir_index belong to media_path's parent directory."""
    resolved_dir = _norm_parent(media_path)
    if initial_media_path and _norm_parent(initial_media_path) != resolved_dir:
        return False
    if dir_files:
        return _norm_parent(dir_files[0]) == resolved_dir
    if dir_index:
        first = next(iter(dir_index.values()), None)
        if first is not None and getattr(first, "media_path", None):
            return _norm_parent(first.media_path) == resolved_dir
    return initial_media_path is not None and _norm_parent(initial_media_path) == resolved_dir


def _get_tools_and_config(global_config: Optional[Dict[str, Any]] = None):
    if global_config is None:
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


def _preflight_extract_episode_sync(
    project_name: str,
    episode_name: str,
    *,
    proj_meta: Optional[Dict[str, Any]],
    ep_meta: Optional[Dict[str, Any]],
    global_config: Optional[Dict[str, Any]],
    tools: Any,
    path_resolver: Optional[Any],
):
    if proj_meta is None:
        proj_meta = storage.load_project_metadata(project_name)
    if not proj_meta:
        raise ValueError(f"Project '{project_name}' not found.")

    if ep_meta is None:
        ep_meta = storage.load_episode_metadata(project_name, episode_name)
        if ep_meta is None:
            if not storage.episode_dir(project_name, episode_name).exists():
                raise ValueError(f"Episode '{episode_name}' not found.")
            ep_meta = {}
    else:
        ep_meta = dict(ep_meta)

    media_path = ep_meta.get("arr_media_path") or ep_meta.get("media_path")
    initial_media_path = media_path
    if media_path:
        resolver = path_resolver
        if resolver is None:
            from integrations.path_resolver import PathResolver
            if global_config is None:
                global_config = storage.load_global_config()
            resolver = PathResolver(global_config.get("arr_path_mappings", []))
        found = resolver.find_media_file(media_path, episode_name=episode_name)
        if found:
            media_path = found
            if ep_meta.get("arr_media_path") != media_path:
                ep_meta["arr_media_path"] = media_path
                storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)
        else:
            resolved = resolver.resolve(media_path)
            if Path(resolved).exists():
                media_path = resolved
                ep_meta["arr_media_path"] = media_path
                storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)

    if not media_path or not Path(media_path).exists():
        ep_dir = storage.episode_dir(project_name, episode_name)
        if ep_dir.exists():
            video_exts = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov"}
            for vf in ep_dir.iterdir():
                if vf.is_file() and vf.suffix.lower() in video_exts:
                    media_path = str(vf)
                    ep_meta["arr_media_path"] = media_path
                    storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)
                    break
        if not media_path:
            # Fallback: search project directory for video files matching episode name
            proj_dir = storage.project_dir(project_name)
            if proj_dir.exists():
                video_exts = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov"}
                for vf in proj_dir.iterdir():
                    if vf.is_file() and vf.suffix.lower() in video_exts and episode_name.lower() in vf.stem.lower():
                        media_path = str(vf)
                        ep_meta["arr_media_path"] = media_path
                        storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)
                        break

    if not media_path or not Path(media_path).exists():
        raise ValueError(f"No reachable media file linked for episode '{episode_name}'.")

    if tools is _UNSET:
        if global_config is None:
            tools, global_config = _get_tools_and_config()
        else:
            tools, global_config = _get_tools_and_config(global_config)
    elif global_config is None:
        global_config = storage.load_global_config()
    if not tools:
        raise ValueError("ffmpeg / ffprobe not found. Configure ffmpeg_path in Settings.")

    return proj_meta, ep_meta, media_path, initial_media_path, global_config, tools


async def extract_embedded_for_episode(
    project_name: str,
    episode_name: str,
    stream_index: Optional[int] = None,
    force: bool = False,
    migrate_srt: bool = True,
    update_stats: bool = True,
    *,
    proj_meta: Optional[Dict[str, Any]] = None,
    ep_meta: Optional[Dict[str, Any]] = None,
    global_config: Optional[Dict[str, Any]] = None,
    tools: Any = _UNSET,
    path_resolver: Optional[Any] = None,
    scanner: Optional[SubtitleScannerService] = None,
    dir_index: Optional[dict] = None,
    dir_files: Optional[List[Path]] = None,
    invalidate_cache: bool = True,
) -> Dict[str, Any]:
    """Extract embedded subtitle track for a single episode."""
    proj_meta, ep_meta, media_path, initial_media_path, global_config, tools = await asyncio.to_thread(
        _preflight_extract_episode_sync,
        project_name,
        episode_name,
        proj_meta=proj_meta,
        ep_meta=ep_meta,
        global_config=global_config,
        tools=tools,
        path_resolver=path_resolver,
    )

    loop = asyncio.get_running_loop()
    try:
        tracks = await loop.run_in_executor(
            None,
            lambda: media_probe_cache.get_or_probe_tracks(
                media_path,
                tools,
                config=global_config,
                force_refresh=force,
                raise_on_failure=True,
            ),
        )
    except embedded_subs.ProbeFailed as e:
        raise ValueError(f"Failed to probe media file {Path(media_path).name}: {e}") from e

    if not tracks:
        raise ValueError(f"No subtitle tracks found in media file: {Path(media_path).name}")

    source_lang, keywords, prefer_ass = _get_project_embedded_settings(proj_meta, global_config)

    # Determine track
    chosen_track: Optional[embedded_subs.SubtitleTrack] = None
    if stream_index is not None:
        for t in tracks:
            if t.index == stream_index:
                chosen_track = t
                break
        if not chosen_track:
            raise ValueError(f"Stream index {stream_index} not found in media file.")
    else:
        chosen_track = embedded_subs.select_track(tracks, source_lang, keywords, prefer_ass=prefer_ass)
        if not chosen_track:
            raise ValueError(f"No usable subtitle track found for language '{source_lang}' in {Path(media_path).name}.")

    sidecar = embedded_subs.sidecar_path_for(media_path, source_lang, ext=chosen_track.output_format)

    # Extract or reuse existing sidecar
    content = ""
    wrote_sidecar = False
    if not force and await asyncio.to_thread(sidecar.exists):
        content = await loop.run_in_executor(None, MediaSyncEngine._read_file, str(sidecar))
        if not content:
            content = await embedded_subs.extract_track(media_path, chosen_track, tools=tools, config=global_config)
            await loop.run_in_executor(None, embedded_subs.write_sidecar, sidecar, content)
            wrote_sidecar = True
    else:
        content = await embedded_subs.extract_track(media_path, chosen_track, tools=tools, config=global_config)
        if not embedded_subs.looks_like_usable_sub(content, ext=chosen_track.output_format):
            raise ValueError(f"Extracted stream {chosen_track.index} [{chosen_track.output_format.upper()}] contains no dialogue events.")
        await loop.run_in_executor(None, embedded_subs.write_sidecar, sidecar, content)
        wrote_sidecar = True

    # Scan for target subs (and updated source subs for format-flip migration)
    if scanner is None:
        tgt_code = to_code(proj_meta.get("target_language", "Greek"))
        scanner = SubtitleScannerService(source_lang_code=source_lang, target_lang_code=tgt_code)

    cache_matches = (
        (dir_index is not None or dir_files is not None)
        and _cache_matches_media_dir(media_path, dir_files, dir_index, initial_media_path)
    )
    active_dir_index = dir_index if cache_matches else None
    active_dir_files = dir_files if cache_matches else None

    if wrote_sidecar:
        if active_dir_files is not None:
            sidecar_str = str(sidecar)
            if any(str(f) == sidecar_str for f in active_dir_files):
                files_snapshot = tuple(active_dir_files)
            else:
                files_snapshot = tuple(active_dir_files) + (sidecar,)
            scan = await loop.run_in_executor(
                None,
                functools.partial(scanner.scan_media_file, media_path, dir_files=files_snapshot),
            )
            if active_dir_index is not None:
                stem = scanner._get_clean_stem(Path(media_path))
                active_dir_index[stem] = scan
        else:
            scan = await loop.run_in_executor(None, scanner.scan_media_file, media_path)
            if active_dir_index is not None:
                stem = scanner._get_clean_stem(Path(media_path))
                active_dir_index[stem] = scan
    elif active_dir_index is not None or active_dir_files is not None:
        files_snapshot = tuple(active_dir_files) if active_dir_files is not None else None
        scan = await loop.run_in_executor(
            None,
            functools.partial(
                scanner.scan_media_file,
                media_path,
                dir_index=active_dir_index,
                dir_files=files_snapshot,
            ),
        )
    else:
        scan = await loop.run_in_executor(None, scanner.scan_media_file, media_path)

    migrated_sibling = None
    if migrate_srt and ep_meta:
        migrated_sibling = await loop.run_in_executor(
            None, MediaSyncEngine._migrate_primary_format_flip,
            project_name, episode_name, scan, ep_meta,
        )

    target_content = None
    if scan.has_target_sub and scan.target_sub_path and not ep_meta.get("translated"):
        target_content = await loop.run_in_executor(None, MediaSyncEngine._read_file, scan.target_sub_path)

    sidecar_fingerprint = await asyncio.to_thread(MediaSyncEngine._fingerprint, str(sidecar))
    extra_metadata = {
        "has_source_sub": True,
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

    def _do_import():
        return import_and_clean_srt(
            project_name=project_name,
            episode_name=episode_name,
            raw_srt_content=content,
            filename=sidecar.name,
            fingerprint=sidecar_fingerprint,
            target_srt_content=target_content,
            extra_metadata=extra_metadata,
            global_config=global_config,
            update_stats=update_stats,
        )

    res = await loop.run_in_executor(None, _do_import)
    if invalidate_cache:
        storage._invalidate_episodes_list_cache(project_name)

    return {
        "status": "success",
        "episode_name": episode_name,
        "stream_index": chosen_track.index,
        "track_title": chosen_track.title or "untitled",
        "format": chosen_track.output_format,
        "line_count": res.get("line_count", 0),
        "sidecar_path": str(sidecar),
        "migrated_sibling": migrated_sibling,
    }


def _load_auto_extract_context_sync(project_name: str):
    proj_meta = storage.load_project_metadata(project_name)
    if not proj_meta:
        return None, [], None
    all_eps = storage.list_episodes_with_metadata(project_name)
    global_cfg = storage.load_global_config()
    return proj_meta, all_eps, global_cfg


def _preflight_auto_extract_episode_sync(
    project_name: str,
    ep_info: Dict[str, Any],
    prefer_ass: bool,
    force: bool,
):
    ep_name = ep_info.get("name")
    meta = dict(ep_info.get("metadata") or {})

    has_ass = bool(
        meta.get("has_ass")
        or (meta.get("original_format") or "").lower() in ("ass", "ssa")
        or ep_info.get("has_ass")
    )

    # If it already has an ASS sub, or has sub and not anime, we're good —
    # check local metadata before scanning ep_dir or stat'ing NAS media_path.
    if (not prefer_ass or has_ass) and not force:
        has_sub = (
            meta.get("has_source_sub", True)
            and (meta.get("line_count", 0) > 0 or ep_info.get("line_count", 0) > 0)
        ) or storage.original_subtitle_exists(project_name, ep_name)
        if has_sub:
            return meta.get("arr_media_path") or ep_info.get("media_path"), meta, True

    media_path = meta.get("arr_media_path") or ep_info.get("media_path")
    if not media_path:
        ep_dir = storage.episode_dir(project_name, ep_name)
        if ep_dir.exists():
            video_exts = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov"}
            for vf in ep_dir.iterdir():
                if vf.is_file() and vf.suffix.lower() in video_exts:
                    media_path = str(vf)
                    meta["arr_media_path"] = media_path
                    storage.save_episode_metadata(project_name, ep_name, meta, update_stats=False)
                    break

    if not media_path or not Path(media_path).exists():
        return None, meta, True

    return media_path, meta, False


async def auto_extract_embedded_subs_for_episodes(
    project_name: str,
    episode_names: Optional[List[str]] = None,
    force: bool = False,
    migrate_srt: bool = True,
    progress_callback: Optional[Any] = None
) -> int:
    """Check video files for subtitles (external SRT/ASS, and embedded tracks),
    importing them for any episodes in project that lack subtitle cues.
    For anime projects (prefer_ass=True), prioritizes .ass subtitles.
    For standard projects, checks for .srt generally (and .ass if present).
    Returns the count of newly imported/extracted episodes.
    """
    proj_meta, all_eps, global_cfg = await asyncio.to_thread(_load_auto_extract_context_sync, project_name)
    if not proj_meta:
        return 0

    if episode_names:
        target_set = set(episode_names)
        episodes_to_check = [e for e in all_eps if e.get("name") in target_set]
    else:
        episodes_to_check = all_eps

    extracted_count = 0
    loop = asyncio.get_running_loop()
    prefer_ass = prefer_ass_for_project(proj_meta)
    source_lang = global_cfg.get("arr_source_language", "en")
    target_lang = proj_meta.get("target_language", "Greek")
    target_code = to_code(target_lang)
    scanner = SubtitleScannerService(source_lang_code=source_lang, target_lang_code=target_code, include_ass=True)
    dir_files_cache: Dict[str, List[Path]] = {}
    dir_index_cache: Dict[str, dict] = {}
    dir_locks: Dict[str, asyncio.Lock] = {}
    init_lock = asyncio.Lock()
    tools_resolved = False
    tools: Optional[embedded_subs.EmbeddedTools] = None
    path_resolver: Optional[Any] = None

    def _ensure_batch_extraction_state() -> None:
        nonlocal tools_resolved, tools, path_resolver
        if path_resolver is None:
            from integrations.path_resolver import PathResolver
            path_resolver = PathResolver(global_cfg.get("arr_path_mappings", []))
        if not tools_resolved:
            tools = embedded_subs.resolve_tools(global_cfg)
            tools_resolved = True

    async def _ensure_batch_extraction_state_async() -> None:
        if tools_resolved and path_resolver is not None:
            return
        async with init_lock:
            if tools_resolved and path_resolver is not None:
                return
            await asyncio.to_thread(_ensure_batch_extraction_state)

    def _get_or_build_dir_index(media_dir: str) -> dict:
        if media_dir not in dir_index_cache:
            dir_path = Path(media_dir)
            files = [f for f in dir_path.iterdir() if f.is_file()] if dir_path.exists() else []
            dir_files_cache[media_dir] = files
            dir_index_cache[media_dir] = scanner.scan_directory_index(media_dir, files=tuple(files))
        return dir_index_cache[media_dir]

    def _refresh_dir_index_entry(media_path_str: str, sidecar_path_str: Optional[str]) -> None:
        if not sidecar_path_str:
            return
        media_dir = str(Path(media_path_str).parent)
        if media_dir not in dir_index_cache:
            return
        files = dir_files_cache.setdefault(media_dir, [])
        if any(str(f) == sidecar_path_str for f in files):
            return
        files.append(Path(sidecar_path_str))
        files_snapshot = tuple(files)
        stem = scanner._get_clean_stem(Path(media_path_str))
        dir_index_cache[media_dir][stem] = scanner.scan_media_file(media_path_str, dir_files=files_snapshot)

    async def _scan_with_dir_cache(media_path_str: str):
        media_dir = str(Path(media_path_str).parent)
        lock = dir_locks.setdefault(media_dir, asyncio.Lock())
        async with lock:
            if media_dir not in dir_index_cache:
                await loop.run_in_executor(None, _get_or_build_dir_index, media_dir)
            dir_index = dir_index_cache[media_dir]
            scan = await loop.run_in_executor(
                None, functools.partial(scanner.scan_media_file, media_path_str, dir_index=dir_index)
            )
            return dir_index, tuple(dir_files_cache.get(media_dir, ())), scan

    async def _refresh_dir_index_entry_async(media_path_str: str, sidecar_path_str: Optional[str]) -> None:
        if not sidecar_path_str:
            return
        media_dir = str(Path(media_path_str).parent)
        lock = dir_locks.setdefault(media_dir, asyncio.Lock())
        async with lock:
            await asyncio.to_thread(_refresh_dir_index_entry, media_path_str, sidecar_path_str)

    sem = asyncio.Semaphore(_get_batch_extract_concurrency())
    worker_tasks: List[asyncio.Task] = []
    fatal_exc: Optional[BaseException] = None

    async def _process_episode(ep_info: Dict[str, Any]) -> None:
        nonlocal extracted_count, fatal_exc
        if fatal_exc is not None:
            return
        try:
            async with sem:
                if fatal_exc is not None:
                    return
                ep_name = ep_info.get("name")
                media_path, meta, should_skip = await asyncio.to_thread(
                    _preflight_auto_extract_episode_sync,
                    project_name,
                    ep_info,
                    prefer_ass,
                    force,
                )
                if should_skip or fatal_exc is not None:
                    return

                dir_index, dir_files_snapshot, scan = await _scan_with_dir_cache(media_path)

                imported = False

                if prefer_ass:
                    # For anime: check for external .ass first
                    if scan.has_source_sub and scan.source_sub_path and Path(scan.source_sub_path).suffix.lower() in (".ass", ".ssa"):
                        if progress_callback:
                            progress_callback(f"Found external ASS subtitle for {ep_name} ({Path(scan.source_sub_path).name}). Importing...")
                        try:
                            content = await loop.run_in_executor(None, MediaSyncEngine._read_file, str(scan.source_sub_path))
                            if not content:
                                raise ValueError(f"External ASS file is empty or unreadable: {scan.source_sub_path}")
                            fp = await asyncio.to_thread(MediaSyncEngine._fingerprint, scan.source_sub_path)
                            await loop.run_in_executor(
                                None,
                                functools.partial(
                                    import_and_clean_srt,
                                    project_name=project_name,
                                    episode_name=ep_name,
                                    raw_srt_content=content,
                                    filename=Path(scan.source_sub_path).name,
                                    fingerprint=fp,
                                    extra_metadata={"has_source_sub": True, "arr_source": True, "arr_sub_path": scan.source_sub_path, "arr_media_path": media_path, "original_format": "ass"},
                                    global_config=global_cfg,
                                    update_stats=False,
                                ),
                            )
                            extracted_count += 1
                            imported = True
                            logger.info(f"Imported external ASS subtitle for {project_name}/{ep_name}")
                        except Exception as e:
                            logger.warning(f"Failed to read external ASS subtitle for {ep_name}: {e}")

                    # If no external ASS, try extracting embedded ASS from container
                    if not imported:
                        if progress_callback:
                            progress_callback(f"Checking video container for embedded ASS subtitle for {ep_name}...")
                        try:
                            await _ensure_batch_extraction_state_async()
                            res = await extract_embedded_for_episode(
                                project_name=project_name,
                                episode_name=ep_name,
                                force=force,
                                migrate_srt=migrate_srt,
                                proj_meta=proj_meta,
                                ep_meta=dict(meta),
                                global_config=global_cfg,
                                tools=tools,
                                path_resolver=path_resolver,
                                scanner=scanner,
                                dir_index=dir_index,
                                dir_files=dir_files_snapshot,
                                invalidate_cache=False,
                                update_stats=False,
                            )
                            if isinstance(res, dict):
                                await _refresh_dir_index_entry_async(media_path, res.get("sidecar_path"))
                            extracted_count += 1
                            imported = True
                            logger.info(f"Auto-extracted embedded ASS subtitle for {project_name}/{ep_name}")
                        except Exception as e:
                            logger.debug(f"Embedded ASS extraction skipped/failed for {ep_name}: {e}")

                    # If still not imported, check external SRT
                    if not imported and scan.has_source_sub and scan.source_sub_path and Path(scan.source_sub_path).suffix.lower() == ".srt":
                        if progress_callback:
                            progress_callback(f"Found external SRT subtitle for {ep_name} ({Path(scan.source_sub_path).name}). Importing...")
                        try:
                            content = await loop.run_in_executor(None, MediaSyncEngine._read_file, str(scan.source_sub_path))
                            if not content:
                                raise ValueError(f"External SRT file is empty or unreadable: {scan.source_sub_path}")
                            fp = await asyncio.to_thread(MediaSyncEngine._fingerprint, scan.source_sub_path)
                            await loop.run_in_executor(
                                None,
                                functools.partial(
                                    import_and_clean_srt,
                                    project_name=project_name,
                                    episode_name=ep_name,
                                    raw_srt_content=content,
                                    filename=Path(scan.source_sub_path).name,
                                    fingerprint=fp,
                                    extra_metadata={"has_source_sub": True, "arr_source": True, "arr_sub_path": scan.source_sub_path, "arr_media_path": media_path, "original_format": "srt"},
                                    global_config=global_cfg,
                                    update_stats=False,
                                ),
                            )
                            extracted_count += 1
                            imported = True
                            logger.info(f"Imported external SRT subtitle for {project_name}/{ep_name}")
                        except Exception as e:
                            logger.warning(f"Failed to read external SRT subtitle for {ep_name}: {e}")

                else:
                    # General / standard: check external subtitles first (SRT or ASS)
                    if scan.has_source_sub and scan.source_sub_path and await asyncio.to_thread(Path(scan.source_sub_path).exists):
                        ext = Path(scan.source_sub_path).suffix.lower()
                        if progress_callback:
                            progress_callback(f"Found external {ext.upper()} subtitle for {ep_name}. Importing...")
                        try:
                            content = await loop.run_in_executor(None, MediaSyncEngine._read_file, str(scan.source_sub_path))
                            if not content:
                                raise ValueError(f"External subtitle file is empty or unreadable: {scan.source_sub_path}")
                            fp = await asyncio.to_thread(MediaSyncEngine._fingerprint, scan.source_sub_path)
                            await loop.run_in_executor(
                                None,
                                functools.partial(
                                    import_and_clean_srt,
                                    project_name=project_name,
                                    episode_name=ep_name,
                                    raw_srt_content=content,
                                    filename=Path(scan.source_sub_path).name,
                                    fingerprint=fp,
                                    extra_metadata={"has_source_sub": True, "arr_source": True, "arr_sub_path": scan.source_sub_path, "arr_media_path": media_path, "original_format": ext.lstrip(".")},
                                    global_config=global_cfg,
                                    update_stats=False,
                                ),
                            )
                            extracted_count += 1
                            imported = True
                            logger.info(f"Imported external subtitle for {project_name}/{ep_name}")
                        except Exception as e:
                            logger.warning(f"Failed to read external subtitle for {ep_name}: {e}")

                    # If no external subtitle found, probe container for embedded subtitles
                    if not imported:
                        if progress_callback:
                            progress_callback(f"Checking video container for embedded subtitles for {ep_name}...")
                        try:
                            await _ensure_batch_extraction_state_async()
                            res = await extract_embedded_for_episode(
                                project_name=project_name,
                                episode_name=ep_name,
                                force=force,
                                migrate_srt=migrate_srt,
                                proj_meta=proj_meta,
                                ep_meta=dict(meta),
                                global_config=global_cfg,
                                tools=tools,
                                path_resolver=path_resolver,
                                scanner=scanner,
                                dir_index=dir_index,
                                dir_files=dir_files_snapshot,
                                invalidate_cache=False,
                                update_stats=False,
                            )
                            if isinstance(res, dict):
                                await _refresh_dir_index_entry_async(media_path, res.get("sidecar_path"))
                            extracted_count += 1
                            imported = True
                            logger.info(f"Auto-extracted embedded subtitle for {project_name}/{ep_name}")
                        except Exception as e:
                            logger.warning(f"Could not auto-extract embedded subtitle for {project_name}/{ep_name}: {e}")
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            if fatal_exc is None:
                fatal_exc = exc
            current = asyncio.current_task()
            for t in worker_tasks:
                if not t.done() and t is not current:
                    t.cancel()

    try:
        if episodes_to_check:
            worker_tasks = [asyncio.create_task(_process_episode(ep_info)) for ep_info in episodes_to_check]
            try:
                await asyncio.gather(*worker_tasks, return_exceptions=True)
            except asyncio.CancelledError:
                for t in worker_tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*worker_tasks, return_exceptions=True)
                raise
            if fatal_exc is not None:
                raise fatal_exc
    finally:
        if extracted_count > 0:
            storage._invalidate_episodes_list_cache(project_name)
            await asyncio.to_thread(storage.update_project_stats_on_change, project_name)

    return extracted_count
