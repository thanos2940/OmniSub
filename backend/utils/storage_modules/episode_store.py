"""
Episode Persistence, Loading, Metadata Caching, and Query Helpers.
"""

from collections import OrderedDict
import copy
import hashlib
import json
import logging
import os
import shutil
import sys
import threading
from pathlib import Path
from typing import Iterable, List, Dict, NamedTuple, Optional, Tuple

from utils.storage_modules.atomic_io import (
    _safe_project_dir,
    _safe_episode_dir,
    safe_name,
    get_episode_lock,
    write_json_atomic,
)
import utils.paths as paths


PROJECTS_DIR = paths.PROJECTS_DIR

logger = logging.getLogger(__name__)

_VIDEO_EXTS = frozenset({".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov"})

# Per-project cache of the assembled episode-list-with-metadata (the project page).
_episodes_list_cache: Dict[str, List[Dict]] = {}
_episodes_list_gen: Dict[str, int] = {}
_episodes_list_cache_lock = threading.Lock()

# Bounded, thread-safe, mtime/size-validated in-memory cache for episode metadata.json.
_EPISODE_METADATA_CACHE_MAX = 4096


class _EpisodeMetadataCacheEntry(NamedTuple):
    path: str
    stat: Tuple[int, int, int]
    meta: Dict
    has_orig: Optional[bool]


class EpisodeSyncState(NamedTuple):
    meta: Optional[Dict]
    has_data: bool
    has_original: bool


_episode_metadata_cache: "OrderedDict[Tuple[str, str], _EpisodeMetadataCacheEntry]" = OrderedDict()
_episode_metadata_cache_lock = threading.Lock()
_metadata_version = 0


def get_metadata_cache_version() -> int:
    """Return the monotonic metadata mutation counter for lightweight ETag checks."""
    with _episode_metadata_cache_lock:
        return _metadata_version


def bump_metadata_cache_version() -> int:
    """Increment and return the monotonic metadata mutation counter."""
    global _metadata_version
    with _episode_metadata_cache_lock:
        _metadata_version += 1
        return _metadata_version


def _stat_metadata_file(path: Path) -> Optional[Tuple[int, int, int]]:
    """Return (st_mtime_ns, st_size, st_ino) for metadata.json, or None if unavailable."""
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _normalize_loaded_metadata(ep_dir: Path, meta: Dict) -> Tuple[Dict, Optional[bool]]:
    """Normalize loaded episode metadata without mutating the caller's dict."""
    if not meta:
        return dict(meta), None
    normalized = dict(meta)
    if normalized.get("line_count", 0) > 0:
        normalized["has_source_sub"] = True
        return normalized, None
    if normalized.get("has_source_sub"):
        return normalized, None
    has_orig = _has_original_file(ep_dir, normalized)
    if has_orig:
        normalized["has_source_sub"] = True
    return normalized, has_orig


def _put_episode_metadata_cache(
    project_name: str,
    episode_name: str,
    metadata_path: str,
    stat_sig: Tuple[int, int, int],
    meta: Dict,
    has_orig: Optional[bool],
    *,
    bump_version: bool = False,
) -> None:
    """Insert or update a cached episode metadata entry, enforcing the LRU bound."""
    global _metadata_version
    key = (project_name, episode_name)
    # Deep copy: callers mutate nested values (e.g. arr_targets[code]) in place.
    entry = _EpisodeMetadataCacheEntry(metadata_path, stat_sig, copy.deepcopy(meta), has_orig)
    with _episode_metadata_cache_lock:
        _episode_metadata_cache[key] = entry
        _episode_metadata_cache.move_to_end(key)
        while len(_episode_metadata_cache) > _EPISODE_METADATA_CACHE_MAX:
            _episode_metadata_cache.popitem(last=False)
        if bump_version:
            _metadata_version += 1


def _invalidate_episode_metadata_cache(
    project_name: str,
    episode_name: str,
    *,
    bump_version: bool = True,
) -> bool:
    """Evict a single episode metadata cache entry. Returns True if an entry was removed."""
    global _metadata_version
    key = (project_name, episode_name)
    with _episode_metadata_cache_lock:
        removed = _episode_metadata_cache.pop(key, None) is not None
        if bump_version:
            _metadata_version += 1
        return removed


def _invalidate_episode_metadata_cache_for_project(project_name: str) -> None:
    """Evict all cached episode metadata entries belonging to ``project_name``."""
    global _metadata_version
    with _episode_metadata_cache_lock:
        stale_keys = [k for k in _episode_metadata_cache if k[0] == project_name]
        for k in stale_keys:
            _episode_metadata_cache.pop(k, None)
        _metadata_version += 1


def check_metadata_files_unchanged(episode_keys: Iterable[Tuple[str, str]]) -> bool:
    """Validate that cached metadata.json files for ``episode_keys`` are unchanged on disk.

    Performs only ``os.stat`` checks (zero file opens). If any file was modified,
    deleted, or newly created out-of-band, invalidates the stale entry, bumps the
    metadata version counter, and returns False.
    """
    global _metadata_version
    changed = False
    for project_name, episode_name in episode_keys:
        try:
            metadata_file = _safe_episode_dir(project_name, episode_name) / "metadata.json"
        except ValueError:
            continue
        metadata_path = str(metadata_file)
        cur_stat = _stat_metadata_file(metadata_file)
        key = (project_name, episode_name)
        with _episode_metadata_cache_lock:
            entry = _episode_metadata_cache.get(key)
            if entry is None:
                if cur_stat is not None:
                    _metadata_version += 1
                    changed = True
            elif entry.path != metadata_path or entry.stat != cur_stat:
                _episode_metadata_cache.pop(key, None)
                _metadata_version += 1
                changed = True
    return not changed


def _invalidate_episodes_list_cache(project_name: str) -> None:
    with _episodes_list_cache_lock:
        _episodes_list_cache.pop(project_name, None)
        _episodes_list_gen[project_name] = _episodes_list_gen.get(project_name, 0) + 1


def _clone_episodes_list(items: List[Dict]) -> List[Dict]:
    """Return a copy of the episode list and its dicts so callers cannot mutate cached entries."""
    return [
        {**ep, "metadata": copy.deepcopy(ep["metadata"])} if "metadata" in ep else dict(ep)
        for ep in items
    ]


def episode_has_target(ep_meta: Optional[Dict], lang_code: Optional[str] = None) -> bool:
    """True if an episode already has a target subtitle.

    ``lang_code=None`` checks the primary language (flat ``arr_has_target``).
    A non-None ``lang_code`` checks the per-language
    ``arr_targets[code]`` record (Plan 15 — multiple target languages).
    """
    if not ep_meta:
        return False
    if lang_code:
        return bool((ep_meta.get("arr_targets") or {}).get(lang_code, {}).get("has_target"))
    return bool(ep_meta.get("arr_has_target"))


def episode_translation_is_stale(ep_meta: Optional[Dict], lang_code: Optional[str] = None) -> bool:
    """True if the source changed since the target (for ``lang_code``) was produced.

    Compares the current source fingerprint against the fingerprint the existing
    target was translated from. ``lang_code=None`` uses the primary (flat) fields;
    a code uses ``arr_targets[code]``.
    """
    if not ep_meta:
        return False
    current_fp = ep_meta.get("arr_sub_fingerprint")
    if lang_code:
        translated_fp = (ep_meta.get("arr_targets") or {}).get(lang_code, {}).get("translated_from_fingerprint")
    else:
        translated_fp = ep_meta.get("arr_translated_from_fingerprint")
    return bool(translated_fp and current_fp and translated_fp != current_fp)


def list_episodes(project_name: str) -> List[str]:
    """List all episode names for a project."""
    episodes_dir = _safe_project_dir(project_name) / "episodes"
    if not episodes_dir.exists():
        return []
    return sorted([d.name for d in episodes_dir.iterdir() if d.is_dir()])


def list_translated_episodes(project_name: str) -> List[str]:
    """List episode names in sorted order that may contain translated cues.

    Reads stat-validated cached episode metadata via ``load_episode_metadata``
    to skip episodes confirmed to have no translations without opening
    ``data.json``. Episodes with missing metadata or without the
    ``has_translated_cues`` flag are retained for safe legacy fallback.
    """
    storage_mod = sys.modules.get("utils.storage")
    _list_episodes = (
        getattr(storage_mod, "list_episodes", list_episodes)
        if storage_mod is not None
        else list_episodes
    )
    _load_meta = (
        getattr(storage_mod, "load_episode_metadata", load_episode_metadata)
        if storage_mod is not None
        else load_episode_metadata
    )

    result: List[str] = []
    for ep_name in _list_episodes(project_name):
        meta = _load_meta(project_name, ep_name)
        if isinstance(meta, dict):
            meta_has_translated_cues = meta.get("has_translated_cues")
            meta_marked_translated = bool(
                meta.get("translated")
                or meta.get("translation_status") == "completed"
            )
            if not meta_marked_translated:
                if meta_has_translated_cues is False:
                    continue
                if meta.get("line_count") == 0 and meta_has_translated_cues is not True:
                    continue
        result.append(ep_name)
    return result


def list_episodes_with_metadata(project_name: str) -> List[Dict]:
    """Assemble the episode list with metadata for a project, cached until an episode
    in the project changes. Used by GET /projects/{name}/episodes."""
    with _episodes_list_cache_lock:
        cached = _episodes_list_cache.get(project_name)
        if cached is not None:
            return _clone_episodes_list(cached)
        gen = _episodes_list_gen.get(project_name, 0)

    proj_dir = _safe_project_dir(project_name)
    episodes_dir = proj_dir / "episodes"
    episodes_is_symlink = episodes_dir.is_symlink()

    ep_entries: List[Tuple[str, str, bool]] = []
    try:
        with os.scandir(episodes_dir) as it:
            for entry in it:
                if entry.is_dir():
                    ep_entries.append((entry.name, entry.path, entry.is_symlink()))
    except (FileNotFoundError, NotADirectoryError):
        pass
    ep_entries.sort(key=lambda item: item[0])

    proj_videos: Optional[List[Tuple[str, str]]] = None
    result = []
    for ep_name, ep_path, is_symlink in ep_entries:
        safe_name(ep_name)
        ep_dir = _safe_episode_dir(project_name, ep_name) if (is_symlink or episodes_is_symlink) else Path(ep_path)

        raw_meta, has_orig = _load_episode_metadata_from_dir(project_name, ep_name, ep_dir)
        meta = raw_meta or {}
        has_source = meta.get("has_source_sub", True)
        if meta.get("line_count", 0) > 0 or meta.get("arr_sub_path"):
            has_source = True
        else:
            orig_ex = has_orig if has_orig is not None else _has_original_file(ep_dir, meta)
            if orig_ex:
                has_source = True
            elif meta.get("line_count", 0) == 0:
                has_source = False

        media_path = meta.get("arr_media_path") or meta.get("media_path")
        if not media_path:
            try:
                with os.scandir(ep_dir) as it:
                    for vf in it:
                        if vf.is_file():
                            _, ext = os.path.splitext(vf.name)
                            if ext.lower() in _VIDEO_EXTS:
                                media_path = vf.path
                                meta["arr_media_path"] = media_path
                                break
            except OSError:
                pass
            if not media_path:
                if proj_videos is None:
                    proj_videos = []
                    try:
                        with os.scandir(proj_dir) as it:
                            for vf in it:
                                if vf.is_file():
                                    stem, ext = os.path.splitext(vf.name)
                                    if ext.lower() in _VIDEO_EXTS:
                                        proj_videos.append((stem.lower(), vf.path))
                    except OSError:
                        pass
                ep_lower = ep_name.lower()
                for stem_lower, vf_path in proj_videos:
                    if ep_lower in stem_lower:
                        media_path = vf_path
                        meta["arr_media_path"] = media_path
                        break

        needs_review = meta.get("needs_review_count", 0)
        auto_repaired = meta.get("auto_repaired_count", 0)
        client_meta = dict(meta)
        client_meta.pop("clean_to_orig_map", None)
        result.append({
            "name": ep_name,
            "season": meta.get("season"),
            "line_count": meta.get("line_count", 0),
            "translated": meta.get("translated", False) or bool(meta.get("arr_has_target")),
            "has_source": has_source,
            "has_media": bool(media_path),
            "media_path": media_path,
            "has_ass": meta.get("has_ass", False) or (meta.get("original_format") or "").lower() in ("ass", "ssa"),
            "needs_review_count": needs_review,
            "auto_repaired_count": auto_repaired,
            "metadata": client_meta,
        })

    with _episodes_list_cache_lock:
        if _episodes_list_gen.get(project_name, 0) == gen:
            _episodes_list_cache[project_name] = _clone_episodes_list(result)
    return result


def load_episodes_sync_state(project_name: str) -> Dict[str, EpisodeSyncState]:
    """Scan a project's episodes/ directory once and return per-episode sync state.

    Returns a mapping of ``episode_name -> EpisodeSyncState(meta, has_data, has_original)``
    where ``meta`` is the normalized episode metadata dict (or ``None`` if missing/corrupt),
    ``has_data`` indicates whether ``data.json`` exists, and ``has_original`` indicates
    whether an ``original.<ext>`` source subtitle file exists on disk.
    """
    proj_dir = _safe_project_dir(project_name)
    episodes_dir = proj_dir / "episodes"
    episodes_is_symlink = episodes_dir.is_symlink()

    ep_entries: List[Tuple[str, str, bool]] = []
    try:
        with os.scandir(episodes_dir) as it:
            for entry in it:
                if entry.is_dir():
                    ep_entries.append((entry.name, entry.path, entry.is_symlink()))
    except (FileNotFoundError, NotADirectoryError):
        return {}

    result: Dict[str, EpisodeSyncState] = {}
    for ep_name, ep_path, is_symlink in ep_entries:
        safe_name(ep_name)
        ep_dir = _safe_episode_dir(project_name, ep_name) if (is_symlink or episodes_is_symlink) else Path(ep_path)

        meta, has_orig = _load_episode_metadata_from_dir(project_name, ep_name, ep_dir)
        has_data = os.path.exists(os.path.join(ep_dir, "data.json"))
        orig_exists = has_orig if has_orig is not None else _has_original_file(ep_dir, meta or {})
        result[ep_name] = EpisodeSyncState(
            meta=meta,
            has_data=has_data,
            has_original=bool(orig_exists),
        )
    return result



def _compact_ass_cues(data: List[Dict]) -> List[Dict]:
    """Strip legacy drawing/karaoke bloat from ASS cues and renumber ids."""
    if not isinstance(data, list):
        return data

    def _is_bloat(r: Dict) -> bool:
        ass = r.get("_ass")
        if not isinstance(ass, dict):
            return False
        return not ass.get("translatable", True) and (ass.get("kind") or ass.get("reason")) in ("drawing", "karaoke", "empty")

    bloat_rows = [r for r in data if _is_bloat(r)]
    has_drawing = any(
        (r.get("_ass") or {}).get("kind") == "drawing" or (r.get("_ass") or {}).get("reason") == "drawing"
        for r in bloat_rows
    )
    if has_drawing or len(bloat_rows) >= 2:
        compacted = [r for r in data if not _is_bloat(r)]
        for i, r in enumerate(compacted, start=1):
            r["id"] = str(i)
        return compacted
    return data


def _has_translated_cues(data: Optional[List[Dict]]) -> bool:
    """Return True if any cue has non-empty ``translated`` text or a non-empty entry in ``translations``."""
    if not data:
        return False
    for line in data:
        if not isinstance(line, dict):
            continue
        if line.get("translated"):
            return True
        translations = line.get("translations")
        if isinstance(translations, dict) and any(bool(v) for v in translations.values()):
            return True
    return False


def save_episode(
    project_name: str,
    episode_name: str,
    data: List[Dict],
    metadata: Optional[Dict] = None,
    update_stats: bool = True
) -> None:
    """Save episode data and optional metadata."""
    from utils.storage_modules.stats_and_index import (
        refresh_library_cache_for_project,
        update_project_stats_on_change,
        _index_episode,
        _count_normalized_lines,
        invalidate_project_line_frequencies_cache,
    )
    _invalidate_episodes_list_cache(project_name)
    lock = get_episode_lock(project_name, episode_name)
    with lock:
        ep_dir = _safe_episode_dir(project_name, episode_name)
        ep_dir.mkdir(parents=True, exist_ok=True)

        has_ass_orig = (ep_dir / "original.ass").exists() or (ep_dir / "original.ssa").exists()
        if has_ass_orig and isinstance(data, list):
            compacted = _compact_ass_cues(data)
            if len(compacted) != len(data):
                data = compacted
                if metadata is not None:
                    metadata["line_count"] = len(data)
                    metadata.pop("clean_to_orig_map", None)

        review_count = sum(1 for l in data if l.get("needs_review")) if data else 0
        auto_repaired_count = sum(1 for l in data if l.get("auto_repaired") or l.get("repaired")) if data else 0
        has_translated_cues = _has_translated_cues(data)

        write_json_atomic(ep_dir / "data.json", {"data": data})

        if metadata is not None:
            metadata["needs_review_count"] = review_count
            if "auto_repaired_count" not in metadata or auto_repaired_count > 0:
                metadata["auto_repaired_count"] = max(metadata.get("auto_repaired_count", 0), auto_repaired_count)
            metadata["has_translated_cues"] = has_translated_cues
            metadata_file = ep_dir / "metadata.json"
            write_json_atomic(metadata_file, metadata)
            stat_sig = _stat_metadata_file(metadata_file)
            if stat_sig is not None:
                normalized, has_orig = _normalize_loaded_metadata(ep_dir, metadata)
                _put_episode_metadata_cache(
                    project_name, episode_name, str(metadata_file), stat_sig, normalized, has_orig, bump_version=True
                )
            else:
                _invalidate_episode_metadata_cache(project_name, episode_name, bump_version=True)
        else:
            metadata_file = ep_dir / "metadata.json"
            if metadata_file.exists():
                try:
                    with open(metadata_file, 'r', encoding='utf-8') as f:
                        existing_meta = json.load(f)
                    if (
                        isinstance(existing_meta, dict)
                        and existing_meta.get("has_translated_cues") is not has_translated_cues
                    ):
                        existing_meta["has_translated_cues"] = has_translated_cues
                        write_json_atomic(metadata_file, existing_meta)
                except Exception:
                    pass
            _invalidate_episode_metadata_cache(project_name, episode_name, bump_version=True)
    _invalidate_episodes_list_cache(project_name)

    # Index first, THEN recompute stats — so the indexed COUNT in
    # update_project_stats_on_change reflects this episode's new state.
    idx_meta = metadata if metadata is not None else (load_episode_metadata(project_name, episode_name) or {})
    effective_auto_repaired = (
        metadata.get("auto_repaired_count", auto_repaired_count)
        if metadata is not None
        else max(idx_meta.get("auto_repaired_count") or 0, auto_repaired_count)
    )
    idx_meta = {
        **idx_meta,
        "needs_review_count": review_count,
        "auto_repaired_count": effective_auto_repaired,
        "has_translated_cues": has_translated_cues,
    }
    _index_episode(project_name, episode_name, idx_meta, ep_dir=ep_dir, review_count=review_count)
    try:
        from utils import metadata_index
        from utils.storage_modules.atomic_io import _get_resolved_projects_dir
        projects_root = str(_get_resolved_projects_dir())
        metadata_index.upsert_episode_line_counts(
            projects_root, project_name, episode_name, _count_normalized_lines(data)
        )
        invalidate_project_line_frequencies_cache(project_name, projects_root=projects_root)
        from utils.project_scan_cache import invalidate_project_scan_cache
        invalidate_project_scan_cache(project_name, projects_root=projects_root)
        from services.universe import invalidate_overview_cache
        invalidate_overview_cache([project_name], projects_root=projects_root)
    except Exception:
        invalidate_project_line_frequencies_cache(project_name)
        try:
            from utils.project_scan_cache import invalidate_project_scan_cache
            invalidate_project_scan_cache(project_name)
        except Exception:
            pass
        try:
            from services.universe import invalidate_overview_cache
            invalidate_overview_cache([project_name])
        except Exception:
            pass

    if update_stats:
        update_project_stats_on_change(project_name)
    else:
        refresh_library_cache_for_project(project_name)


def save_episode_metadata(
    project_name: str,
    episode_name: str,
    metadata: Dict,
    update_stats: bool = True,
    refresh_cache: bool = True,
) -> None:
    """Save episode metadata only. See ``save_episode`` for ``update_stats``.

    When ``update_stats`` is False, pass ``refresh_cache=False`` to defer
    ``refresh_library_cache_for_project`` across a batch of saves.
    """
    from utils.storage_modules.stats_and_index import (
        refresh_library_cache_for_project,
        update_project_stats_on_change,
        _index_episode,
    )
    _invalidate_episodes_list_cache(project_name)
    lock = get_episode_lock(project_name, episode_name)
    with lock:
        ep_dir = _safe_episode_dir(project_name, episode_name)
        ep_dir.mkdir(parents=True, exist_ok=True)
        metadata_file = ep_dir / "metadata.json"
        write_json_atomic(metadata_file, metadata)
        stat_sig = _stat_metadata_file(metadata_file)
        if stat_sig is not None:
            normalized, has_orig = _normalize_loaded_metadata(ep_dir, metadata)
            _put_episode_metadata_cache(
                project_name, episode_name, str(metadata_file), stat_sig, normalized, has_orig, bump_version=True
            )
        else:
            _invalidate_episode_metadata_cache(project_name, episode_name, bump_version=True)
    _invalidate_episodes_list_cache(project_name)

    _index_episode(project_name, episode_name, metadata, ep_dir=ep_dir)  # index first, then count
    if update_stats:
        update_project_stats_on_change(project_name)
    elif refresh_cache:
        refresh_library_cache_for_project(project_name)


_ORIGINAL_EXTENSIONS = ("srt", "ass", "ssa")


def _has_original_file(ep_dir: Path, meta: Dict) -> bool:
    """Whether the imported source (original.<ext>) is on disk, from metadata already in hand.

    load_episode_metadata used to ask original_subtitle_exists, which loads the
    metadata again — and for any episode with no cues yet (every subtitle-less
    placeholder) the two recursed into each other until Python's recursion limit
    tripped and a bare except swallowed it: ~500 frames and ~1000 path resolutions
    per metadata read, on every sync.
    """
    ext = meta.get("original_extension")
    if ext in _ORIGINAL_EXTENSIONS and (ep_dir / f"original.{ext}").exists():
        return True
    return any((ep_dir / f"original.{e}").exists() for e in _ORIGINAL_EXTENSIONS if e != ext)


def _load_episode_metadata_from_dir(
    project_name: str,
    episode_name: str,
    ep_dir: Path,
) -> Tuple[Optional[Dict], Optional[bool]]:
    """Load episode metadata from an already-validated episode directory.

    Uses a thread-safe in-memory cache validated against ``metadata.json``'s
    ``(st_mtime_ns, st_size, st_ino)`` and path so out-of-band disk edits never
    serve stale data. Returns a deep copy so callers cannot mutate cache state.

    Returns ``(meta, has_original_file)`` where ``has_original_file`` is a bool
    if ``_has_original_file`` was evaluated during loading, or ``None`` if it was
    not needed (missing/corrupt metadata, ``line_count > 0``, or ``has_source_sub``
    already truthy).
    """
    global _metadata_version
    metadata_file = ep_dir / "metadata.json"
    metadata_path = str(metadata_file)
    stat_sig = _stat_metadata_file(metadata_file)
    key = (project_name, episode_name)

    if stat_sig is None:
        with _episode_metadata_cache_lock:
            if _episode_metadata_cache.pop(key, None) is not None:
                _metadata_version += 1
        return None, None

    with _episode_metadata_cache_lock:
        cached = _episode_metadata_cache.get(key)
        if cached is not None and cached.path == metadata_path and cached.stat == stat_sig:
            _episode_metadata_cache.move_to_end(key)
            meta_copy = copy.deepcopy(cached.meta)
            has_orig = cached.has_orig
        else:
            cached = None

    if cached is not None:
        if has_orig is False and _has_original_file(ep_dir, meta_copy):
            meta_copy["has_source_sub"] = True
            has_orig = True
            _put_episode_metadata_cache(
                project_name,
                episode_name,
                metadata_path,
                stat_sig,
                meta_copy,
                True,
                bump_version=True,
            )
        return meta_copy, has_orig

    lock = get_episode_lock(project_name, episode_name)
    with lock:
        stat_sig = _stat_metadata_file(metadata_file)
        if stat_sig is None:
            with _episode_metadata_cache_lock:
                if _episode_metadata_cache.pop(key, None) is not None:
                    _metadata_version += 1
            return None, None

        had_stale_entry = False
        with _episode_metadata_cache_lock:
            cached = _episode_metadata_cache.get(key)
            if cached is not None:
                if cached.path == metadata_path and cached.stat == stat_sig:
                    _episode_metadata_cache.move_to_end(key)
                    return copy.deepcopy(cached.meta), cached.has_orig
                had_stale_entry = True

        try:
            with open(metadata_file, 'r', encoding='utf-8') as f:
                meta = json.load(f)
            if not isinstance(meta, dict):
                if had_stale_entry:
                    _invalidate_episode_metadata_cache(project_name, episode_name, bump_version=True)
                return meta, None
            normalized, has_orig = _normalize_loaded_metadata(ep_dir, meta)
            _put_episode_metadata_cache(
                project_name,
                episode_name,
                metadata_path,
                stat_sig,
                normalized,
                has_orig,
                bump_version=had_stale_entry,
            )
            return normalized, has_orig  # the cache holds its own deep copy
        except Exception:
            if had_stale_entry:
                _invalidate_episode_metadata_cache(project_name, episode_name, bump_version=True)
            return None, None


def load_episode_metadata(project_name: str, episode_name: str) -> Optional[Dict]:
    """Load episode metadata only."""
    ep_dir = _safe_episode_dir(project_name, episode_name)
    meta, _ = _load_episode_metadata_from_dir(project_name, episode_name, ep_dir)
    return meta



def load_episode(project_name: str, episode_name: str) -> Optional[Dict]:
    """Load episode data and metadata."""
    from utils.storage_modules.project_store import load_project_metadata
    from utils.language_codes import to_code

    ep_dir = _safe_episode_dir(project_name, episode_name)
    data_file = ep_dir / "data.json"

    if not data_file.exists():
        return None

    lock = get_episode_lock(project_name, episode_name)
    with lock:
        with open(data_file, 'r', encoding='utf-8') as f:
            result = json.load(f)
            
        # Handle legacy list format
        if isinstance(result, list):
            logger.debug(f"Converted legacy list format for {episode_name}")
            result = {"data": result}
            write_json_atomic(data_file, result)

        proj_meta = load_project_metadata(project_name)
        primary_lang = proj_meta.get("target_language", "Greek") if proj_meta else "Greek"
        primary_code = to_code(primary_lang)

        modified = False
        for entry in result.get("data", []):
            if "translations" not in entry:
                entry["translations"] = {}
                if "translated" in entry and entry["translated"]:
                    entry["translations"][primary_code] = entry["translated"]
                modified = True
            if "src_hash" not in entry:
                orig_text = entry.get("original", "").strip()
                entry["src_hash"] = hashlib.sha256(orig_text.encode("utf-8")).hexdigest()[:16]
                modified = True
                
        if modified:
            write_json_atomic(data_file, result)

        metadata = load_episode_metadata(project_name, episode_name)
        if metadata:
            result["metadata"] = metadata

        return result


def load_episode_data(project_name: str, episode_name: str) -> Optional[List[Dict]]:
    """Load only the subtitle dialogue entries (data list) for an episode.
    
    Ensures compatibility with callers expecting item['translation'] or item['translated'].
    Returns a list of cue dictionaries, or None if the episode does not exist.
    """
    ep = load_episode(project_name, episode_name)
    if not ep or "data" not in ep:
        return None
    data = ep["data"]
    for item in data:
        if "translation" not in item:
            if "translated" in item and item["translated"]:
                item["translation"] = item["translated"]
            elif "translations" in item and isinstance(item["translations"], dict):
                # Pick primary language or first available translation
                for _code, text in item["translations"].items():
                    if text:
                        item["translation"] = text
                        break
    return data


def delete_episode(project_name: str, episode_name: str) -> bool:
    """Delete an episode and its data."""
    from utils.storage_modules.stats_and_index import (
        update_project_stats_on_change,
        invalidate_project_line_frequencies_cache,
    )
    ep_dir = _safe_episode_dir(project_name, episode_name)
    # The episode lock (an RLock, so a caller already holding it does not deadlock) keeps
    # the removal from interleaving with a save/load of the same episode.
    with get_episode_lock(project_name, episode_name):
        existed = ep_dir.exists()
        if existed:
            shutil.rmtree(ep_dir)
        _invalidate_episode_metadata_cache(project_name, episode_name, bump_version=True)
    _invalidate_episodes_list_cache(project_name)
    if existed:
        try:
            from utils import metadata_index
            from utils.storage_modules.atomic_io import _get_resolved_projects_dir
            projects_root = str(_get_resolved_projects_dir())
            metadata_index.remove(project_name, episode_name)
            metadata_index.remove_episode_line_counts(projects_root, project_name, episode_name)
            metadata_index.remove_staged_tm_lines_for_episode(projects_root, project_name, episode_name)
            invalidate_project_line_frequencies_cache(project_name, projects_root=projects_root)
            from utils.project_scan_cache import invalidate_project_scan_cache
            invalidate_project_scan_cache(project_name, projects_root=projects_root)
            from services.universe import invalidate_overview_cache
            invalidate_overview_cache([project_name], projects_root=projects_root)
        except Exception:
            invalidate_project_line_frequencies_cache(project_name)
            try:
                from utils.project_scan_cache import invalidate_project_scan_cache
                invalidate_project_scan_cache(project_name)
            except Exception:
                pass
            try:
                from services.universe import invalidate_overview_cache
                invalidate_overview_cache([project_name])
            except Exception:
                pass
        update_project_stats_on_change(project_name)
        return True
    return False


def rename_episode(project_name: str, old_name: str, new_name: str) -> bool:
    """Rename an episode folder in place, keeping its data, translations and metadata.

    Used when an episode's primary source format changes (an ``.ass`` appears next to
    the ``.srt`` an episode was imported from): the existing episode is moved to its
    dual-format sibling name rather than being overwritten by the new format. Refuses
    to clobber an existing target.
    """
    from utils.storage_modules.stats_and_index import (
        update_project_stats_on_change,
        _index_episode,
        invalidate_project_line_frequencies_cache,
    )
    _invalidate_episodes_list_cache(project_name)
    old_dir = _safe_episode_dir(project_name, old_name)
    new_dir = _safe_episode_dir(project_name, new_name)
    if not old_dir.exists() or new_dir.exists():
        return False
    try:
        old_dir.rename(new_dir)
    except OSError as e:
        logger.warning(f"Could not rename episode {project_name}/{old_name} -> {new_name}: {e}")
        return False

    _invalidate_episode_metadata_cache(project_name, old_name, bump_version=False)
    _invalidate_episode_metadata_cache(project_name, new_name, bump_version=True)
    _invalidate_episodes_list_cache(project_name)

    # Move the index entry with it, or the old name lingers as a phantom episode
    # until the next full backfill.
    try:
        from utils import metadata_index
        from utils.storage_modules.atomic_io import _get_resolved_projects_dir
        projects_root = str(_get_resolved_projects_dir())
        metadata_index.remove(project_name, old_name)
        metadata_index.rename_episode_line_counts(projects_root, project_name, old_name, new_name)
        metadata_index.rename_staged_tm_lines_episode(projects_root, project_name, old_name, new_name)
        invalidate_project_line_frequencies_cache(project_name, projects_root=projects_root)
        from utils.project_scan_cache import invalidate_project_scan_cache
        invalidate_project_scan_cache(project_name, projects_root=projects_root)
        from services.universe import invalidate_overview_cache
        invalidate_overview_cache([project_name], projects_root=projects_root)
    except Exception:
        invalidate_project_line_frequencies_cache(project_name)
        try:
            from utils.project_scan_cache import invalidate_project_scan_cache
            invalidate_project_scan_cache(project_name)
        except Exception:
            pass
        try:
            from services.universe import invalidate_overview_cache
            invalidate_overview_cache([project_name])
        except Exception:
            pass
    _index_episode(project_name, new_name, load_episode_metadata(project_name, new_name) or {}, ep_dir=new_dir)
    update_project_stats_on_change(project_name)
    return True
