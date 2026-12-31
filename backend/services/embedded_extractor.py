"""
Embedded Subtitle Extractor Service.

Provides standalone and batch extraction of embedded subtitle tracks (ASS/SRT)
from media video containers (MKV/MP4), used by routes, the background translation worker,
and the auto pipeline.
"""

import asyncio
from dataclasses import dataclass, field, replace
import functools
import logging
import ntpath
import os
import posixpath
from pathlib import Path
from typing import List, Dict, Optional, Any, Tuple
from datetime import datetime, timezone

from utils import storage, media_probe_cache
from utils.language_codes import to_code
from utils.media_roots import runtime_roots, validate_runtime_path_in_roots
from integrations import embedded_subs
from integrations.media_sync_engine import MediaSyncEngine, prefer_ass_for_project
from integrations.subtitle_scanner import SubtitleScannerService, ScanResult
from utils.source_clean import import_and_clean_srt

logger = logging.getLogger(__name__)

_UNSET = object()

BATCH_EXTRACT_CONCURRENCY = 4
_VIDEO_FALLBACK_EXTS = frozenset({".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov"})


def _get_batch_extract_concurrency() -> int:
    try:
        return max(1, int(BATCH_EXTRACT_CONCURRENCY))
    except (TypeError, ValueError):
        return 4


def normalize_dir_cache_key(path_value: Any) -> str:
    """Normalize a file or directory path for batch cache keys.

    Delegates to ``media_probe_cache.normalize_media_path`` so Windows UNC,
    Windows drive, and POSIX paths resolve consistently on every OS without
    breaking POSIX case sensitivity.
    """
    if not path_value:
        return ""
    return media_probe_cache.normalize_media_path(path_value)


def _parent_dir_str(path_value: Any) -> str:
    """Return the normalized parent directory string for POSIX, Windows drive, or UNC paths."""
    raw = str(path_value)
    if not raw:
        return ""
    is_unc = (
        (raw.startswith("\\\\") or raw.startswith("//"))
        and len(raw) > 2
        and raw[2] not in ("\\", "/")
    )
    is_win_drive = len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":"
    if is_unc or is_win_drive:
        return ntpath.dirname(ntpath.normpath(raw))
    return posixpath.dirname(posixpath.normpath(raw))


def _norm_parent(path_value: Any) -> str:
    return normalize_dir_cache_key(_parent_dir_str(path_value))


def _cache_matches_media_dir(
    media_path: str,
    dir_files: Optional[List[Path]],
    dir_index: Optional[dict],
    initial_media_path: Optional[str],
    dir_entries: Optional[Dict[str, os.DirEntry]] = None,
) -> bool:
    """Return True when cached dir_files/dir_index/dir_entries belong to media_path's parent directory."""
    resolved_dir = _norm_parent(media_path)
    if initial_media_path and _norm_parent(initial_media_path) != resolved_dir:
        return False
    if dir_files:
        return _norm_parent(dir_files[0]) == resolved_dir
    if dir_entries:
        first_key = next(iter(dir_entries.keys()), None)
        if first_key:
            return _norm_parent(first_key) == resolved_dir
    if dir_index:
        first = next(iter(dir_index.values()), None)
        if first is not None and getattr(first, "media_path", None):
            return _norm_parent(first.media_path) == resolved_dir
    return initial_media_path is not None and _norm_parent(initial_media_path) == resolved_dir


@dataclass
class _CachedDirState:
    """Cached single-pass ``SubtitleScannerService.scan_directory`` result for one folder."""
    accessible: bool
    files: List[Path] = field(default_factory=list)
    index: dict = field(default_factory=dict)
    entries: Dict[str, os.DirEntry] = field(default_factory=dict)
    file_keys: set[str] = field(default_factory=set)


class BatchDirEntryCache:
    """Shared per-batch directory entry cache backed by ``SubtitleScannerService.scan_directory``.

    Scans each season folder at most once via ``os.scandir()`` under a per-directory
    ``asyncio.Lock`` and reuses the cached ``files``, stem ``index``, and ``os.DirEntry``
    map for media existence checks, probe fingerprinting, sidecar checks, and external
    subtitle fingerprinting.
    """

    def __init__(self, scanner: SubtitleScannerService) -> None:
        self._scanner = scanner
        self._dirs: Dict[str, _CachedDirState] = {}
        self._locks: Dict[str, asyncio.Lock] = {}

    def _get_lock(self, dir_key: str) -> asyncio.Lock:
        return self._locks.setdefault(dir_key, asyncio.Lock())

    def _scan_dir_sync(self, dir_path: str) -> _CachedDirState:
        scan_res = self._scanner.scan_directory(dir_path)
        if not scan_res.accessible:
            return _CachedDirState(accessible=False)
        norm_entries = {
            normalize_dir_cache_key(path_key): entry
            for path_key, entry in scan_res.entries.items()
        }
        file_keys = {normalize_dir_cache_key(p) for p in scan_res.files}
        return _CachedDirState(
            accessible=True,
            files=list(scan_res.files),
            index=scan_res.index,
            entries=norm_entries,
            file_keys=file_keys,
        )

    async def ensure_dir(self, dir_path: str) -> _CachedDirState:
        dir_key = normalize_dir_cache_key(dir_path)
        cached = self._dirs.get(dir_key)
        if cached is not None:
            return cached
        lock = self._get_lock(dir_key)
        async with lock:
            cached = self._dirs.get(dir_key)
            if cached is None:
                cached = await asyncio.to_thread(self._scan_dir_sync, dir_path)
                self._dirs[dir_key] = cached
            return cached

    async def ensure_and_lookup(
        self, path_str: str
    ) -> Tuple[Optional[os.DirEntry], _CachedDirState]:
        dir_path = _parent_dir_str(path_str)
        state = await self.ensure_dir(dir_path)
        if not state.accessible:
            return None, state
        return state.entries.get(normalize_dir_cache_key(path_str)), state

    def lookup_entry(self, path_str: Optional[str]) -> Optional[os.DirEntry]:
        if not path_str:
            return None
        dir_key = _norm_parent(path_str)
        state = self._dirs.get(dir_key)
        if state is None or not state.accessible:
            return None
        return state.entries.get(normalize_dir_cache_key(path_str))

    def has_accessible_dir(self, path_str: Optional[str]) -> bool:
        if not path_str:
            return False
        state = self._dirs.get(_norm_parent(path_str))
        return state is not None and state.accessible

    async def scan_media(
        self, media_path_str: str
    ) -> Tuple[_CachedDirState, Tuple[Path, ...], ScanResult]:
        dir_path = _parent_dir_str(media_path_str)
        dir_key = normalize_dir_cache_key(dir_path)
        lock = self._get_lock(dir_key)
        async with lock:
            state = self._dirs.get(dir_key)
            if state is None:
                state = await asyncio.to_thread(self._scan_dir_sync, dir_path)
                self._dirs[dir_key] = state
            files_snapshot = tuple(state.files)
            scan = await asyncio.to_thread(
                self._scanner.scan_media_file,
                media_path_str,
                dir_index=state.index,
            )
            return state, files_snapshot, scan

    async def refresh_after_sidecar_write(
        self,
        media_path_str: str,
        sidecar_path: Optional[str | Path],
        *,
        invalidate_entry: bool = False,
        return_scan: bool = False,
    ) -> Optional[ScanResult]:
        if not sidecar_path:
            return None
        dir_path = _parent_dir_str(media_path_str)
        dir_key = normalize_dir_cache_key(dir_path)
        lock = self._get_lock(dir_key)
        async with lock:
            state = self._dirs.get(dir_key)
            if state is None:
                state = await asyncio.to_thread(self._scan_dir_sync, dir_path)
                self._dirs[dir_key] = state
            sidecar_p = Path(sidecar_path)
            sidecar_key = normalize_dir_cache_key(sidecar_p)
            if invalidate_entry:
                state.entries.pop(sidecar_key, None)
            needs_refresh = sidecar_key not in state.file_keys or sidecar_key not in state.entries
            if not needs_refresh:
                if return_scan:
                    return await asyncio.to_thread(
                        self._scanner.scan_media_file,
                        media_path_str,
                        dir_index=state.index,
                    )
                return None
            if sidecar_key not in state.file_keys:
                state.files.append(sidecar_p)
                state.file_keys.add(sidecar_key)
            files_snapshot = tuple(state.files)
            scan_result = await asyncio.to_thread(
                self._scanner.scan_media_file,
                media_path_str,
                dir_files=files_snapshot,
            )
            stem = self._scanner._get_clean_stem(Path(media_path_str))
            state.index[stem] = scan_result
            if return_scan:
                return await asyncio.to_thread(
                    self._scanner.scan_media_file,
                    media_path_str,
                    dir_index=state.index,
                )
            return scan_result


def _media_path_allowed(path_value: Any, allowed_roots: Optional[List[Path]], label: str) -> bool:
    """False (with a warning) when strict media roots refuse *path_value*."""
    ok, _, reason = validate_runtime_path_in_roots(path_value, allowed_roots, must_exist=False, expect_dir=False)
    if not ok:
        logger.warning("Blocked unsafe or out-of-root path %r (%s): %s", path_value, label, reason)
    return ok


def _confine_scan(scan: Any, allowed_roots: Optional[List[Path]], label: str) -> Any:
    """Return *scan* without the subtitle files strict media roots refuse to read.

    The scan itself may be shared by the batch directory cache, so a changed copy is returned.
    When the primary source is refused, the next allowed source file takes its place.
    """
    if allowed_roots is None:
        return scan
    source = scan.source_sub_path if scan.has_source_sub else None
    target = scan.target_sub_path if scan.has_target_sub else None
    sources = [p for p in scan.source_subs if _media_path_allowed(p, allowed_roots, label)]
    if source and source not in sources:
        if source in scan.source_subs or not _media_path_allowed(source, allowed_roots, label):
            source = sources[0] if sources else None
    if target and not _media_path_allowed(target, allowed_roots, label):
        target = None
    return replace(
        scan,
        has_source_sub=bool(source),
        source_sub_path=source,
        source_subs=sources,
        has_target_sub=bool(target),
        target_sub_path=target,
    )


def _find_local_fallback_media_sync(
    project_name: str,
    episode_name: str,
    ep_meta: Dict[str, Any],
    *,
    search_project_dir: bool = True,
    allowed_roots: Optional[List[Path]] = None,
) -> Optional[str]:
    """Search local episode directory (and optionally project directory) for a video file."""
    label = f"{project_name}/{episode_name}"
    ep_dir = storage.episode_dir(project_name, episode_name)
    if ep_dir.exists():
        for vf in ep_dir.iterdir():
            if vf.is_file() and vf.suffix.lower() in _VIDEO_FALLBACK_EXTS:
                found = str(vf)
                if not _media_path_allowed(found, allowed_roots, label):
                    continue
                ep_meta["arr_media_path"] = found
                storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)
                return found
    if search_project_dir:
        proj_dir = storage.project_dir(project_name)
        if proj_dir.exists():
            ep_lower = episode_name.lower()
            for vf in proj_dir.iterdir():
                if vf.is_file() and vf.suffix.lower() in _VIDEO_FALLBACK_EXTS and ep_lower in vf.stem.lower():
                    found = str(vf)
                    if not _media_path_allowed(found, allowed_roots, label):
                        continue
                    ep_meta["arr_media_path"] = found
                    storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)
                    return found
    return None


def _map_media_path_no_io(path_resolver: Optional[Any], raw_media_path: str) -> str:
    """Apply explicit prefix mappings without filesystem I/O, falling back to raw path."""
    if not raw_media_path or path_resolver is None:
        return raw_media_path
    map_prefix = getattr(path_resolver, "map_prefix", None)
    if callable(map_prefix):
        mapped = map_prefix(raw_media_path)
        if mapped is not None:
            return mapped
        return raw_media_path
    return path_resolver.resolve(raw_media_path)


def _resolve_missing_media_fallback_sync(
    project_name: str,
    episode_name: str,
    raw_media_path: Optional[str],
    resolved_media_path: Optional[str],
    ep_meta: Dict[str, Any],
    path_resolver: Any,
    *,
    search_local_dirs: bool = True,
    allowed_roots: Optional[List[Path]] = None,
) -> Optional[str]:
    """Fallback media discovery when a resolved path misses the scanned directory cache.

    A path outside *allowed_roots* is neither saved nor returned."""
    media_path = None
    label = f"{project_name}/{episode_name}"
    if raw_media_path:
        found = path_resolver.find_media_file(raw_media_path, episode_name=episode_name)
        if found and _media_path_allowed(found, allowed_roots, label):
            media_path = found
            if ep_meta.get("arr_media_path") != media_path:
                ep_meta["arr_media_path"] = media_path
                storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)
            return media_path
        resolved = path_resolver.resolve(raw_media_path) if path_resolver is not None else resolved_media_path
        if resolved and _media_path_allowed(resolved, allowed_roots, label) and Path(resolved).exists():
            media_path = resolved
            if ep_meta.get("arr_media_path") != media_path:
                ep_meta["arr_media_path"] = media_path
                storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)
            return media_path

    if search_local_dirs:
        return _find_local_fallback_media_sync(
            project_name,
            episode_name,
            ep_meta,
            search_project_dir=True,
            allowed_roots=allowed_roots,
        )
    return None


def _confine_mapped_media_path_sync(
    project_name: str,
    episode_name: str,
    raw_media_path: str,
    mapped_media_path: str,
    ep_meta: Dict[str, Any],
    path_resolver: Any,
    allowed_roots: Optional[List[Path]],
) -> Optional[str]:
    """The mapped path when strict media roots allow it, else an allowed fallback, else ``None``.

    An unmapped path (a container path such as ``/tv/...``) is outside the roots as written but may
    still resolve to a file inside them.
    """
    if _media_path_allowed(mapped_media_path, allowed_roots, f"{project_name}/{episode_name}"):
        return mapped_media_path
    if allowed_roots is None or path_resolver is None:
        return None
    return _resolve_missing_media_fallback_sync(
        project_name,
        episode_name,
        raw_media_path,
        mapped_media_path,
        ep_meta,
        path_resolver,
        allowed_roots=allowed_roots,
    )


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
    media_dir_entry: Optional[os.DirEntry] = None,
    dir_entries: Optional[Dict[str, os.DirEntry]] = None,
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

    if global_config is None:
        global_config = storage.load_global_config()
    allowed_roots = runtime_roots(global_config)

    def _require_allowed(path_value: str, *, must_exist: bool = False) -> None:
        ok, _, reason = validate_runtime_path_in_roots(
            path_value, allowed_roots, must_exist=must_exist, expect_dir=False
        )
        if not ok:
            logger.warning("Blocked embedded extraction for %r (%s/%s): %s",
                           path_value, project_name, episode_name, reason)
            raise ValueError(f"Media file for episode '{episode_name}' is not allowed by strict media roots: {reason}")

    media_path = ep_meta.get("arr_media_path") or ep_meta.get("media_path")
    initial_media_path = media_path
    verified_entry: Optional[os.DirEntry] = None
    verified_exists = False

    if media_path:
        resolver = path_resolver
        if resolver is None:
            from integrations.path_resolver import PathResolver
            resolver = PathResolver(global_config.get("arr_path_mappings", []))

        candidate = _map_media_path_no_io(resolver, media_path) if (media_dir_entry is not None or dir_entries is not None) else None
        if candidate is not None:
            candidate_key = normalize_dir_cache_key(candidate)
            if media_dir_entry is not None and normalize_dir_cache_key(media_dir_entry.path) == candidate_key:
                verified_entry = media_dir_entry
            elif dir_entries is not None:
                verified_entry = dir_entries.get(candidate_key)

        if verified_entry is not None:
            _require_allowed(candidate)
            media_path = candidate
            verified_exists = True
            if ep_meta.get("arr_media_path") != media_path:
                ep_meta["arr_media_path"] = media_path
                storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)
        else:
            resolved = resolver.resolve(media_path)
            resolved_key = normalize_dir_cache_key(resolved)

            if media_dir_entry is not None and normalize_dir_cache_key(media_dir_entry.path) == resolved_key:
                verified_entry = media_dir_entry
            elif dir_entries is not None:
                verified_entry = dir_entries.get(resolved_key)

            if verified_entry is not None:
                _require_allowed(resolved)
                media_path = resolved
                verified_exists = True
                if ep_meta.get("arr_media_path") != media_path:
                    ep_meta["arr_media_path"] = media_path
                    storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)
            else:
                found = resolver.find_media_file(media_path, episode_name=episode_name)
                if found:
                    _require_allowed(found)
                    media_path = found
                    verified_exists = True
                    if dir_entries is not None:
                        verified_entry = dir_entries.get(normalize_dir_cache_key(media_path))
                    if ep_meta.get("arr_media_path") != media_path:
                        ep_meta["arr_media_path"] = media_path
                        storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)
                elif Path(resolved).exists():
                    _require_allowed(resolved)
                    media_path = resolved
                    verified_exists = True
                    if ep_meta.get("arr_media_path") != media_path:
                        ep_meta["arr_media_path"] = media_path
                        storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)

    if not verified_exists:
        if not media_path or not Path(media_path).exists():
            local_found = _find_local_fallback_media_sync(
                project_name,
                episode_name,
                ep_meta,
                search_project_dir=not media_path,
                allowed_roots=allowed_roots,
            )
            if local_found:
                media_path = local_found
                verified_exists = True
        else:
            verified_exists = True

    if not media_path or (not verified_exists and not Path(media_path).exists()):
        raise ValueError(f"No reachable media file linked for episode '{episode_name}'.")
    if allowed_roots is not None:
        _require_allowed(media_path, must_exist=True)

    if tools is _UNSET:
        tools, global_config = _get_tools_and_config(global_config)
    if not tools:
        raise ValueError("ffmpeg / ffprobe not found. Configure ffmpeg_path in Settings.")

    return proj_meta, ep_meta, media_path, initial_media_path, global_config, tools, verified_entry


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
    media_dir_entry: Optional[os.DirEntry] = None,
    dir_entries: Optional[Dict[str, os.DirEntry]] = None,
    invalidate_cache: bool = True,
) -> Dict[str, Any]:
    """Extract embedded subtitle track for a single episode."""
    proj_meta, ep_meta, media_path, initial_media_path, global_config, tools, resolved_dir_entry = await asyncio.to_thread(
        _preflight_extract_episode_sync,
        project_name,
        episode_name,
        proj_meta=proj_meta,
        ep_meta=ep_meta,
        global_config=global_config,
        tools=tools,
        path_resolver=path_resolver,
        media_dir_entry=media_dir_entry,
        dir_entries=dir_entries,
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
                dir_entry=resolved_dir_entry,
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
    allowed_roots = await asyncio.to_thread(runtime_roots, global_config)
    # Files are read and written through the validated path; caches and metadata keep the path as mapped.
    ok, safe_sidecar, reason = await asyncio.to_thread(
        validate_runtime_path_in_roots, sidecar, allowed_roots, must_exist=False, expect_dir=False
    )
    if not ok or safe_sidecar is None:
        logger.warning("Blocked embedded sidecar %r (%s/%s): %s", str(sidecar), project_name, episode_name, reason)
        raise ValueError(f"Subtitle file for episode '{episode_name}' is not allowed by strict media roots: {reason}")

    cache_matches = (
        (dir_index is not None or dir_files is not None or dir_entries is not None)
        and _cache_matches_media_dir(media_path, dir_files, dir_index, initial_media_path, dir_entries=dir_entries)
    )
    active_dir_index = dir_index if cache_matches else None
    active_dir_files = dir_files if cache_matches else None
    active_dir_entries = dir_entries if cache_matches else None

    # Extract or reuse existing sidecar
    content = ""
    wrote_sidecar = False
    sidecar_dir_entry: Optional[os.DirEntry] = None
    sidecar_key = normalize_dir_cache_key(sidecar)

    if not force:
        if active_dir_entries is not None:
            sidecar_dir_entry = active_dir_entries.get(sidecar_key)
            sidecar_exists = sidecar_dir_entry is not None
        else:
            sidecar_exists = await asyncio.to_thread(sidecar.exists)
    else:
        sidecar_exists = False

    if not force and sidecar_exists:
        content = await loop.run_in_executor(None, MediaSyncEngine._read_file, str(safe_sidecar))
        if not content:
            content = await embedded_subs.extract_track(media_path, chosen_track, tools=tools, config=global_config)
            await loop.run_in_executor(None, embedded_subs.write_sidecar, safe_sidecar, content)
            wrote_sidecar = True
            sidecar_dir_entry = None
            if active_dir_entries is not None:
                active_dir_entries.pop(sidecar_key, None)
    else:
        content = await embedded_subs.extract_track(media_path, chosen_track, tools=tools, config=global_config)
        if not embedded_subs.looks_like_usable_sub(content, ext=chosen_track.output_format):
            raise ValueError(f"Extracted stream {chosen_track.index} [{chosen_track.output_format.upper()}] contains no dialogue events.")
        await loop.run_in_executor(None, embedded_subs.write_sidecar, safe_sidecar, content)
        wrote_sidecar = True
        sidecar_dir_entry = None
        if active_dir_entries is not None:
            active_dir_entries.pop(sidecar_key, None)

    # Scan for target subs (and updated source subs for format-flip migration)
    if scanner is None:
        tgt_code = to_code(proj_meta.get("target_language", "Greek"))
        scanner = SubtitleScannerService(source_lang_code=source_lang, target_lang_code=tgt_code)

    if wrote_sidecar:
        if active_dir_files is not None:
            if any(normalize_dir_cache_key(f) == sidecar_key for f in active_dir_files):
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

    scan = await asyncio.to_thread(_confine_scan, scan, allowed_roots, f"{project_name}/{episode_name}")

    migrated_sibling = None
    if migrate_srt and ep_meta:
        migrated_sibling = await loop.run_in_executor(
            None, MediaSyncEngine._migrate_primary_format_flip,
            project_name, episode_name, scan, ep_meta,
        )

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
    path_resolver: Optional[Any] = None,
    allowed_roots: Optional[List[Path]] = None,
):
    ep_name = ep_info.get("name")
    meta = dict(ep_info.get("metadata") or {})

    has_ass = bool(
        meta.get("has_ass")
        or (meta.get("original_format") or "").lower() in ("ass", "ssa")
        or ep_info.get("has_ass")
    )

    # If it already has an ASS sub, or has sub and not anime, we're good —
    # check local metadata before scanning ep_dir or touching NAS paths.
    if (not prefer_ass or has_ass) and not force:
        has_sub = (
            meta.get("has_source_sub", True)
            and (meta.get("line_count", 0) > 0 or ep_info.get("line_count", 0) > 0)
        ) or storage.original_subtitle_exists(project_name, ep_name)
        if has_sub:
            raw = meta.get("arr_media_path") or ep_info.get("media_path")
            return raw, raw, meta, True

    raw_media_path = meta.get("arr_media_path") or ep_info.get("media_path")
    if not raw_media_path:
        raw_media_path = _find_local_fallback_media_sync(
            project_name,
            ep_name,
            meta,
            search_project_dir=False,
            allowed_roots=allowed_roots,
        )

    if not raw_media_path:
        return None, None, meta, True

    resolved_media_path = _confine_mapped_media_path_sync(
        project_name,
        ep_name,
        raw_media_path,
        _map_media_path_no_io(path_resolver, raw_media_path),
        meta,
        path_resolver,
        allowed_roots,
    )
    return resolved_media_path, raw_media_path, meta, resolved_media_path is None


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
    dir_cache = BatchDirEntryCache(scanner)
    from integrations.path_resolver import PathResolver
    path_resolver = PathResolver(global_cfg.get("arr_path_mappings", []))
    allowed_roots = await asyncio.to_thread(runtime_roots, global_cfg)
    init_lock = asyncio.Lock()
    tools_resolved = False
    tools: Optional[embedded_subs.EmbeddedTools] = None

    def _ensure_batch_extraction_state() -> None:
        nonlocal tools_resolved, tools
        if not tools_resolved:
            tools = embedded_subs.resolve_tools(global_cfg)
            tools_resolved = True

    async def _ensure_batch_extraction_state_async() -> None:
        if tools_resolved:
            return
        async with init_lock:
            if tools_resolved:
                return
            await asyncio.to_thread(_ensure_batch_extraction_state)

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
                media_path, raw_media_path, meta, should_skip = await asyncio.to_thread(
                    _preflight_auto_extract_episode_sync,
                    project_name,
                    ep_info,
                    prefer_ass,
                    force,
                    path_resolver,
                    allowed_roots,
                )
                if should_skip or not media_path or fatal_exc is not None:
                    return

                media_dir_entry, dir_state = await dir_cache.ensure_and_lookup(media_path)
                if media_dir_entry is not None:
                    if meta.get("arr_media_path") != media_path:
                        meta["arr_media_path"] = media_path
                        await asyncio.to_thread(
                            storage.save_episode_metadata,
                            project_name,
                            ep_name,
                            meta,
                            update_stats=False,
                        )
                else:
                    fallback_media = await asyncio.to_thread(
                        _resolve_missing_media_fallback_sync,
                        project_name,
                        ep_name,
                        raw_media_path,
                        media_path,
                        meta,
                        path_resolver,
                        search_local_dirs=True,
                        allowed_roots=allowed_roots,
                    )
                    if not fallback_media:
                        return
                    media_path = fallback_media
                    media_dir_entry, dir_state = await dir_cache.ensure_and_lookup(media_path)

                dir_state, dir_files_snapshot, scan = await dir_cache.scan_media(media_path)
                scan = await asyncio.to_thread(_confine_scan, scan, allowed_roots, f"{project_name}/{ep_name}")
                dir_index = dir_state.index
                dir_entries = dir_state.entries if dir_state.accessible else None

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
                            sub_entry = dir_cache.lookup_entry(scan.source_sub_path)
                            fp = await asyncio.to_thread(
                                MediaSyncEngine._fingerprint, scan.source_sub_path, dir_entry=sub_entry
                            )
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
                                media_dir_entry=media_dir_entry,
                                dir_entries=dir_entries,
                                invalidate_cache=False,
                                update_stats=False,
                            )
                            if isinstance(res, dict):
                                await dir_cache.refresh_after_sidecar_write(media_path, res.get("sidecar_path"))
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
                            sub_entry = dir_cache.lookup_entry(scan.source_sub_path)
                            fp = await asyncio.to_thread(
                                MediaSyncEngine._fingerprint, scan.source_sub_path, dir_entry=sub_entry
                            )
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
                    ext_sub_exists = False
                    sub_entry = None
                    if scan.has_source_sub and scan.source_sub_path:
                        if dir_cache.has_accessible_dir(scan.source_sub_path):
                            sub_entry = dir_cache.lookup_entry(scan.source_sub_path)
                            ext_sub_exists = sub_entry is not None
                        else:
                            ext_sub_exists = await asyncio.to_thread(Path(scan.source_sub_path).exists)
                    if ext_sub_exists:
                        ext = Path(scan.source_sub_path).suffix.lower()
                        if progress_callback:
                            progress_callback(f"Found external {ext.upper()} subtitle for {ep_name}. Importing...")
                        try:
                            content = await loop.run_in_executor(None, MediaSyncEngine._read_file, str(scan.source_sub_path))
                            if not content:
                                raise ValueError(f"External subtitle file is empty or unreadable: {scan.source_sub_path}")
                            fp = await asyncio.to_thread(
                                MediaSyncEngine._fingerprint, scan.source_sub_path, dir_entry=sub_entry
                            )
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
                                media_dir_entry=media_dir_entry,
                                dir_entries=dir_entries,
                                invalidate_cache=False,
                                update_stats=False,
                            )
                            if isinstance(res, dict):
                                await dir_cache.refresh_after_sidecar_write(media_path, res.get("sidecar_path"))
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
