"""
Project Stats Calculation, Arr Library Cache, and Index Synchronization.
"""

import json
import logging
import os
import threading
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

from utils.http_etag import etag_from_payload
from utils.storage_modules.atomic_io import (
    _get_resolved_projects_dir,
    _safe_episode_dir,
    _safe_project_dir,
)

logger = logging.getLogger(__name__)

_cache_lock = threading.RLock()
_arr_library_cache = None
_arr_library_cache_root: Optional[str] = None
_library_cache = None
_library_cache_root: Optional[str] = None
_library_cache_etag: Optional[str] = None
_line_freq_cache: Dict[Tuple[str, str], Dict[str, int]] = {}

# Thread-safe cache of resolved project.json path -> ((st_mtime_ns, st_size), is_disabled).
# Intentionally separate from _arr_library_cache/_library_cache so episode-save invalidations
# do not evict project priority status.
_project_disabled_cache_lock = threading.Lock()
_project_disabled_cache: Dict[str, Tuple[Tuple[int, int], bool]] = {}

# What a Library row shows of a project's metadata (get_library); the rest (glossary, guide, settings) stays out.
LIBRARY_FIELDS = ("show_name", "type", "arr_source", "arr_media_type", "target_language", "parent_project",
                  "arr_last_sync")
# Indexed summary fields projected for list_project_summaries and get_arr_library (matches projects_index columns).
PROJECT_SUMMARY_FIELDS = (
    "show_name",
    "type",
    "arr_source",
    "arr_media_type",
    "target_language",
    "parent_project",
    "arr_last_sync",
    "arr_total_episodes",
    "arr_translated_episodes",
    "arr_tvdb_id",
    "arr_tmdb_id",
    "arr_imdb_id",
    "arr_year",
    "arr_radarr_id",
)
_LIBRARY_GROUPS = ("series", "movies", "universes", "other", "ignored")


def invalidate_project_line_frequencies_cache(
    project_name: Optional[str] = None,
    projects_root: Optional[str] = None,
) -> None:
    """Invalidate cached project line frequencies (for one project or all projects)."""
    with _cache_lock:
        if project_name is None:
            _line_freq_cache.clear()
            return
        if projects_root is not None:
            _line_freq_cache.pop((projects_root, project_name), None)
        else:
            for key in [k for k in _line_freq_cache if k[1] == project_name]:
                _line_freq_cache.pop(key, None)


def invalidate_arr_library_cache() -> None:
    global _arr_library_cache, _arr_library_cache_root, _library_cache, _library_cache_root, _library_cache_etag
    with _cache_lock:
        _arr_library_cache = None
        _arr_library_cache_root = None
        _library_cache = None
        _library_cache_root = None
        _library_cache_etag = None
        _line_freq_cache.clear()
    try:
        from services.universe import invalidate_overview_cache
        invalidate_overview_cache()
    except Exception:
        pass


def invalidate_project_disabled_cache(project_file: Optional[Union[str, Path]] = None) -> None:
    """Evict a cached project-disabled entry by resolved project.json path (or clear all if None)."""
    with _project_disabled_cache_lock:
        if project_file is None:
            _project_disabled_cache.clear()
        else:
            _project_disabled_cache.pop(os.fspath(project_file), None)


def _is_project_disabled(project_name: str) -> bool:
    """Return whether ``project_name`` has effective priority ``ignored``, cached by project.json stat."""
    project_file = _safe_project_dir(project_name) / "project.json"
    cache_key = os.fspath(project_file)
    try:
        st = os.stat(project_file)
        stat_sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        with _project_disabled_cache_lock:
            _project_disabled_cache.pop(cache_key, None)
        return False

    with _project_disabled_cache_lock:
        cached = _project_disabled_cache.get(cache_key)
        if cached is not None and cached[0] == stat_sig:
            return cached[1]

    from utils.storage_modules.project_store import load_project_metadata, resolve_project_priority
    pmeta = load_project_metadata(project_name) or {}
    disabled = (resolve_project_priority(pmeta) == "ignored")
    with _project_disabled_cache_lock:
        _project_disabled_cache[cache_key] = (stat_sig, disabled)
    return disabled


def _index_episode(
    project_name: str,
    episode_name: str,
    ep_meta: Dict,
    *,
    ep_dir: Optional[Path] = None,
    review_count: Optional[int] = None,
) -> None:
    """Best-effort upsert into the metadata index (Plan 03)."""
    try:
        from utils import metadata_index
        from utils.storage_modules.episode_store import _has_original_file
        disabled = _is_project_disabled(project_name)
        resolved_ep_dir = ep_dir if ep_dir is not None else _safe_episode_dir(project_name, episode_name)
        meta = ep_meta or {}
        orig = _has_original_file(resolved_ep_dir, meta)
        metadata_index.upsert(
            project_name,
            episode_name,
            meta,
            orig,
            disabled,
            review_count=review_count,
        )
    except Exception:
        pass


def _is_strict_int(value: object) -> bool:
    """Return True only for non-boolean integers."""
    return isinstance(value, int) and not isinstance(value, bool)


def _store_project_stats(project_name: str, meta: Dict, non_sibling_count: int, translated: int) -> None:
    """Write the episode counts into project.json; the caller holds the project lock and just loaded ``meta``."""
    from utils.storage_modules.project_store import save_project_metadata

    prev_total = meta.get("arr_total_episodes")
    prev_translated = meta.get("arr_translated_episodes")

    if meta.get("type") == "movie" or meta.get("arr_media_type") == "movie":
        total_count = 1 if non_sibling_count > 0 else 0
        translated_count = 1 if translated > 0 else 0
    else:
        if not _is_strict_int(prev_total):
            current_total = non_sibling_count
        else:
            current_total = max(prev_total, non_sibling_count)

        total_count = current_total
        translated_count = translated

    if (
        _is_strict_int(prev_total)
        and _is_strict_int(prev_translated)
        and prev_total == total_count
        and prev_translated == translated_count
    ):
        return

    meta["arr_total_episodes"] = total_count
    meta["arr_translated_episodes"] = translated_count

    save_project_metadata(project_name, meta)


def update_project_stats_on_change(project_name: str) -> None:
    """Recalculate project stats based on imported episodes and update project.json."""
    from utils.storage_modules.project_store import (
        load_project_metadata,
        _get_project_lock,
    )
    from utils.storage_modules.episode_store import list_episodes, load_episode_metadata

    def _indexed_counts() -> Optional[Tuple[int, int]]:
        # Fast path: fetch (non_sibling_total, translated_count) in one indexed query
        # instead of scanning the episodes directory and reading sibling metadata files.
        try:
            from utils import metadata_index
            return metadata_index.count_project_episodes(project_name)
        except Exception:
            return None

    def _scanned_counts() -> Tuple[int, int]:
        non_siblings = []
        for ep_name in list_episodes(project_name):
            if ' [' in ep_name:
                ep_meta = load_episode_metadata(project_name, ep_name)
                if ep_meta and ep_meta.get("arr_secondary_of"):
                    continue
            non_siblings.append(ep_name)

        translated_total = 0
        for ep_name in non_siblings:
            ep_meta = load_episode_metadata(project_name, ep_name)
            if ep_meta and (
                ep_meta.get("arr_has_target")
                or ep_meta.get("translated")
            ):
                translated_total += 1
        return len(non_siblings), translated_total

    counts = None
    while True:
        with _get_project_lock(project_name):
            meta = load_project_metadata(project_name)
            if not meta:
                return
            # Counted under the lock, so the last writer stores the latest numbers.
            counts = _indexed_counts() or counts
            if counts is not None:
                _store_project_stats(project_name, meta, *counts)
                return
        # Reading episodes takes their locks, which must not happen while holding the project lock.
        counts = _scanned_counts()


def _title_counts(
    p_name: str,
    meta: Dict,
    indexed_counts: Optional[Tuple[int, int]] = None,
) -> Tuple[int, int]:
    """(episodes, translated episodes) of a project: the stats its metadata keeps
    (update_project_stats_on_change), else queried from episodes_index, else counted
    from its episodes on disk."""
    meta_total = meta.get("arr_total_episodes")
    meta_translated = meta.get("arr_translated_episodes")
    if meta_total is not None and meta_translated is not None:
        return meta_total, meta_translated

    if indexed_counts is None:
        try:
            from utils import metadata_index
            indexed_counts = metadata_index.count_project_episodes(p_name)
        except Exception:
            indexed_counts = None
    if indexed_counts is not None:
        idx_total, idx_translated = indexed_counts
        return (
            meta_total if meta_total is not None else idx_total,
            meta_translated if meta_translated is not None else idx_translated,
        )

    from utils.storage_modules.episode_store import list_episodes, load_episode_metadata, load_episode
    non_siblings = []
    cached_ep_meta: Dict[str, Optional[Dict]] = {}
    for ep_name in list_episodes(p_name):
        if ' [' in ep_name:
            ep_meta = load_episode_metadata(p_name, ep_name)
            cached_ep_meta[ep_name] = ep_meta
            if ep_meta and ep_meta.get("arr_secondary_of"):
                continue
        non_siblings.append(ep_name)

    translated = 0
    for ep_name in non_siblings:
        ep_meta = cached_ep_meta[ep_name] if ep_name in cached_ep_meta else load_episode_metadata(p_name, ep_name)
        if ep_meta and ep_meta.get("arr_has_target"):
            translated += 1
            continue
        ep = load_episode(p_name, ep_name)
        if ep and any(entry.get("translated") for entry in ep.get("data", [])):
            translated += 1
    return (
        meta_total if meta_total is not None else len(non_siblings),
        meta_translated if meta_translated is not None else translated,
    )


def _build_project_summary(p_name: str, meta: Dict) -> Dict:
    from utils.storage_modules.project_store import resolve_project_priority
    prio = resolve_project_priority(meta)
    return {
        "name": p_name,
        **{k: meta[k] for k in PROJECT_SUMMARY_FIELDS if meta.get(k) is not None},
        "translation_priority": prio,
        "arr_disabled": prio == "ignored",
    }


def _build_arr_library_entry(
    p_name: str,
    meta: Dict,
    indexed_counts: Optional[Tuple[int, int]] = None,
) -> Tuple[str, Dict]:
    from utils.storage_modules.project_store import resolve_project_priority
    episode_count, translated = _title_counts(p_name, meta, indexed_counts=indexed_counts)
    prio = resolve_project_priority(meta)
    is_disabled = (prio == "ignored")
    entry = {
        "name": p_name,
        **{k: meta[k] for k in PROJECT_SUMMARY_FIELDS if meta.get(k) is not None},
        "translation_priority": prio,
        "arr_disabled": is_disabled,
        "episode_count": episode_count,
        "translated_count": translated,
    }
    if is_disabled:
        group = "disabled"
    elif meta.get("arr_media_type") == "movie" or meta.get("type") == "movie":
        group = "movies"
    else:
        group = "series"
    return group, entry


def _finalize_arr_library(series: list, movies: list, disabled: list) -> Dict:
    last_sync = None
    for entries in (series, movies, disabled):
        for e in entries:
            ts = e.get("arr_last_sync")
            if ts and (last_sync is None or ts > last_sync):
                last_sync = ts
    return {
        "series": sorted(series, key=lambda x: x.get("show_name") or ""),
        "movies": sorted(movies, key=lambda x: x.get("show_name") or ""),
        "disabled": sorted(disabled, key=lambda x: x.get("show_name") or ""),
        "last_sync": last_sync,
        "totals": {
            "series": len(series),
            "movies": len(movies),
            "disabled": len(disabled),
        },
    }


def _build_library_entry(
    p_name: str,
    meta: Dict,
    indexed_counts: Optional[Tuple[int, int]] = None,
) -> Tuple[str, Dict]:
    from utils.storage_modules.project_store import resolve_project_priority
    prio = resolve_project_priority(meta)
    episode_count, translated = _title_counts(p_name, meta, indexed_counts=indexed_counts)
    entry = {
        "name": p_name,
        **{k: meta[k] for k in LIBRARY_FIELDS if meta.get(k) is not None},
        "translation_priority": prio,
        "arr_disabled": prio == "ignored",
        "episode_count": episode_count,
        "translated_count": translated,
    }
    if prio == "ignored":
        group = "ignored"
    elif meta.get("type") == "parent":
        group = "universes"
    elif not meta.get("arr_source"):
        group = "other"
    elif meta.get("arr_media_type") == "movie" or meta.get("type") == "movie":
        group = "movies"
    else:
        group = "series"
    return group, entry


def _finalize_library(groups: Dict[str, list]) -> Dict:
    last_sync = None
    # A universe's row says how many titles share it (any project others link to counts as one).
    linked: Dict[str, int] = {}
    for entries in groups.values():
        for e in entries:
            if e.get("arr_source"):
                ts = e.get("arr_last_sync")
                if ts and (last_sync is None or ts > last_sync):
                    last_sync = ts
            if e.get("parent_project") and e["parent_project"] != e["name"]:
                linked[e["parent_project"]] = linked.get(e["parent_project"], 0) + 1
    for entries in groups.values():
        for e in entries:
            if e["name"] in linked:
                e["members_count"] = linked[e["name"]]
            else:
                e.pop("members_count", None)
        entries.sort(key=lambda e: (e.get("show_name") or e["name"]).lower())
    return {**groups, "last_sync": last_sync, "totals": {k: len(v) for k, v in groups.items()}}


def update_library_cache_for_project(
    project_name: str,
    meta: Dict,
    projects_root: Optional[str] = None,
) -> None:
    """Patch a single project in _library_cache and _arr_library_cache without rescanning others."""
    global _library_cache, _library_cache_root, _library_cache_etag, _arr_library_cache, _arr_library_cache_root
    with _cache_lock:
        if _library_cache is None and _arr_library_cache is None:
            return
        current_root = projects_root if projects_root is not None else str(_get_resolved_projects_dir())

        if _library_cache is not None:
            if _library_cache_root != current_root:
                _library_cache = None
                _library_cache_root = None
                _library_cache_etag = None
            else:
                groups: Dict[str, list] = {
                    g: [dict(e) for e in _library_cache[g] if e["name"] != project_name]
                    for g in _LIBRARY_GROUPS
                }
                group, entry = _build_library_entry(project_name, meta)
                groups[group].append(entry)
                _library_cache = _finalize_library(groups)
                _library_cache_etag = None

        if _arr_library_cache is not None:
            if _arr_library_cache_root != current_root:
                _arr_library_cache = None
                _arr_library_cache_root = None
            else:
                arr_groups = {
                    g: [dict(e) for e in _arr_library_cache[g] if e["name"] != project_name]
                    for g in ("series", "movies", "disabled")
                }
                if meta.get("arr_source"):
                    arr_group, arr_entry = _build_arr_library_entry(project_name, meta)
                    arr_groups[arr_group].append(arr_entry)
                _arr_library_cache = _finalize_arr_library(
                    arr_groups["series"], arr_groups["movies"], arr_groups["disabled"]
                )


def batch_update_library_cache_sync_timestamps(
    updates: Dict[str, str],
    projects_root: Optional[str] = None,
) -> None:
    """Patch arr_last_sync and aggregate last_sync once in warm library caches without re-sorting."""
    global _library_cache, _library_cache_root, _library_cache_etag, _arr_library_cache, _arr_library_cache_root
    if not updates:
        return
    with _cache_lock:
        if _library_cache is None and _arr_library_cache is None:
            return
        current_root = projects_root if projects_root is not None else str(_get_resolved_projects_dir())

        if _library_cache is not None:
            if _library_cache_root != current_root:
                _library_cache = None
                _library_cache_root = None
                _library_cache_etag = None
            else:
                new_lib = dict(_library_cache)
                last_sync = None
                changed = False
                for g in _LIBRARY_GROUPS:
                    entries = _library_cache.get(g) or []
                    new_entries = None
                    for idx, e in enumerate(entries):
                        ts = updates.get(e["name"])
                        if ts and e.get("arr_last_sync") != ts:
                            if new_entries is None:
                                new_entries = list(entries)
                            patched = dict(e)
                            patched["arr_last_sync"] = ts
                            new_entries[idx] = patched
                            changed = True
                            effective_ts = ts
                        else:
                            effective_ts = e.get("arr_last_sync")
                        if e.get("arr_source") and effective_ts and (last_sync is None or effective_ts > last_sync):
                            last_sync = effective_ts
                    if new_entries is not None:
                        new_lib[g] = new_entries
                if changed or new_lib.get("last_sync") != last_sync:
                    new_lib["last_sync"] = last_sync
                    _library_cache = new_lib
                    _library_cache_etag = None

        if _arr_library_cache is not None:
            if _arr_library_cache_root != current_root:
                _arr_library_cache = None
                _arr_library_cache_root = None
            else:
                new_arr = dict(_arr_library_cache)
                last_sync = None
                changed = False
                for g in ("series", "movies", "disabled"):
                    entries = _arr_library_cache.get(g) or []
                    new_entries = None
                    for idx, e in enumerate(entries):
                        ts = updates.get(e["name"])
                        if ts and e.get("arr_last_sync") != ts:
                            if new_entries is None:
                                new_entries = list(entries)
                            patched = dict(e)
                            patched["arr_last_sync"] = ts
                            new_entries[idx] = patched
                            changed = True
                            effective_ts = ts
                        else:
                            effective_ts = e.get("arr_last_sync")
                        if effective_ts and (last_sync is None or effective_ts > last_sync):
                            last_sync = effective_ts
                    if new_entries is not None:
                        new_arr[g] = new_entries
                if changed or new_arr.get("last_sync") != last_sync:
                    new_arr["last_sync"] = last_sync
                    _arr_library_cache = new_arr


def batch_update_sync_timestamps(
    updates: Dict[str, str],
    projects_root: Optional[str] = None,
) -> None:
    """Persist arr_last_sync updates in one SQLite transaction and patch warm library caches once."""
    if not updates:
        return
    current_root = projects_root if projects_root is not None else str(_get_resolved_projects_dir())
    try:
        from utils import metadata_index
        metadata_index.batch_update_arr_last_sync(current_root, list(updates.items()))
    except Exception:
        pass
    batch_update_library_cache_sync_timestamps(updates, projects_root=current_root)


def remove_project_from_library_cache(
    project_name: str,
    projects_root: Optional[str] = None,
) -> None:
    """Remove a single project from _library_cache and _arr_library_cache without rescanning others."""
    global _library_cache, _library_cache_root, _library_cache_etag, _arr_library_cache, _arr_library_cache_root
    with _cache_lock:
        if _library_cache is None and _arr_library_cache is None:
            return
        current_root = projects_root if projects_root is not None else str(_get_resolved_projects_dir())

        if _library_cache is not None:
            if _library_cache_root != current_root:
                _library_cache = None
                _library_cache_root = None
                _library_cache_etag = None
            else:
                groups: Dict[str, list] = {
                    g: [dict(e) for e in _library_cache[g] if e["name"] != project_name]
                    for g in _LIBRARY_GROUPS
                }
                _library_cache = _finalize_library(groups)
                _library_cache_etag = None

        if _arr_library_cache is not None:
            if _arr_library_cache_root != current_root:
                _arr_library_cache = None
                _arr_library_cache_root = None
            else:
                arr_groups = {
                    g: [dict(e) for e in _arr_library_cache[g] if e["name"] != project_name]
                    for g in ("series", "movies", "disabled")
                }
                _arr_library_cache = _finalize_arr_library(
                    arr_groups["series"], arr_groups["movies"], arr_groups["disabled"]
                )


def refresh_library_cache_for_project(project_name: str) -> None:
    """Reload a single project's metadata and patch warm caches (used when update_stats=False)."""
    try:
        from services.universe import invalidate_overview_cache
        invalidate_overview_cache([project_name], projects_root=str(_get_resolved_projects_dir()))
    except Exception:
        pass
    with _cache_lock:
        if _library_cache is None and _arr_library_cache is None:
            return
    from utils.storage_modules.project_store import load_project_metadata
    meta = load_project_metadata(project_name)
    if meta:
        update_library_cache_for_project(project_name, meta)
        if meta.get("parent_project"):
            try:
                from services.universe import invalidate_overview_cache
                invalidate_overview_cache([meta["parent_project"]], projects_root=str(_get_resolved_projects_dir()))
            except Exception:
                pass
    else:
        remove_project_from_library_cache(project_name)


def _load_project_summary_rows(root: Path, projects_root: str) -> List[Dict]:
    """Load projected project summary dicts from SQLite ``projects_index``.

    Validates the index against project directories on disk; if the index is
    empty, mismatched, or unavailable, falls back to scanning ``project.json``
    files on disk and backfilling ``projects_index`` via
    ``replace_projects_for_root``.
    """
    root.mkdir(parents=True, exist_ok=True)
    disk_dirs: Dict[str, str] = {}
    with os.scandir(root) as it:
        for entry in it:
            if entry.is_dir():
                disk_dirs[entry.name] = entry.path

    indexed_rows: Optional[List[Dict]] = None
    radarr_stale = True
    try:
        from utils import metadata_index
        indexed_rows = metadata_index.list_projects_index(projects_root)
        radarr_stale = metadata_index.is_radarr_index_stale(projects_root)
    except Exception:
        indexed_rows = None
        radarr_stale = True

    use_index = False
    if indexed_rows is not None and not radarr_stale:
        if not disk_dirs and not indexed_rows:
            use_index = True
        elif indexed_rows:
            indexed_names = {r["name"] for r in indexed_rows}
            missing_on_disk = indexed_names - disk_dirs.keys()
            extra_on_disk = disk_dirs.keys() - indexed_names
            missing_in_index = [
                n for n in extra_on_disk
                if os.path.exists(os.path.join(disk_dirs[n], "project.json"))
            ]
            use_index = not missing_on_disk and not missing_in_index
        else:
            # indexed_rows is empty while disk_dirs is non-empty: only treat as matching
            # if none of the directories on disk actually contain a project.json.
            use_index = not any(
                os.path.exists(os.path.join(p, "project.json"))
                for p in disk_dirs.values()
            )

    if use_index and indexed_rows is not None:
        return sorted(indexed_rows, key=lambda r: r["name"])

    from utils.storage_modules.project_store import load_project_metadata
    summaries: List[Dict] = []
    project_rows = []
    for p_name in sorted(disk_dirs.keys()):
        meta = load_project_metadata(p_name)
        if not meta:
            continue
        summaries.append(_build_project_summary(p_name, meta))
        try:
            from utils import metadata_index
            project_rows.append(metadata_index._project_summary_row(projects_root, p_name, meta))
        except Exception:
            pass

    try:
        from utils import metadata_index
        metadata_index.replace_projects_for_root(projects_root, project_rows)
    except Exception:
        pass

    return summaries


def list_project_summaries() -> List[Dict]:
    """Return projected project summary dicts backed by SQLite ``projects_index``.

    Excludes large metadata blobs (``glossary``, ``context_guide``,
    ``song_lyrics_memory``, ``context_cache_slots``, ``settings``) and falls back
    to scanning ``project.json`` files with index backfill if needed.
    """
    root = _get_resolved_projects_dir()
    projects_root = str(root)
    rows = _load_project_summary_rows(root, projects_root)
    return [_build_project_summary(row["name"], row) for row in rows]


def get_arr_library() -> Dict:
    """Return structured library data for Sonarr/Radarr-synced projects.

    Groups projects by type (series / movie) and disabled status using projected
    summary fields from SQLite ``projects_index`` (falling back to scanning
    ``project.json`` files and backfilling the index when needed).
    Reads from local project metadata — does NOT contact Sonarr/Radarr.
    """
    global _arr_library_cache, _arr_library_cache_root
    root = _get_resolved_projects_dir()
    projects_root = str(root)
    with _cache_lock:
        if _arr_library_cache is not None and _arr_library_cache_root == projects_root:
            return _arr_library_cache

    rows = _load_project_summary_rows(root, projects_root)
    arr_rows = [r for r in rows if r.get("arr_source")]
    need_counts = [
        r["name"] for r in arr_rows
        if r.get("arr_total_episodes") is None or r.get("arr_translated_episodes") is None
    ]

    batch_counts: Dict[str, Tuple[int, int]] = {}
    if need_counts:
        try:
            from utils import metadata_index
            batch_counts = metadata_index.count_episodes_by_projects(need_counts)
        except Exception:
            batch_counts = {}

    arr_groups: Dict[str, list] = {"series": [], "movies": [], "disabled": []}
    for row in arr_rows:
        p_name = row["name"]
        group, entry = _build_arr_library_entry(p_name, row, indexed_counts=batch_counts.get(p_name))
        arr_groups[group].append(entry)

    result_dict = _finalize_arr_library(arr_groups["series"], arr_groups["movies"], arr_groups["disabled"])
    with _cache_lock:
        _arr_library_cache = result_dict
        _arr_library_cache_root = projects_root
    return result_dict


def get_library() -> Dict:
    """Every project as the Library page lists it: ``series`` and ``movies`` (synced from Sonarr/Radarr), ``other``
    (projects of your own) and ``ignored``. An entry holds only what a row shows (``LIBRARY_FIELDS``, priority,
    episode and translated counts), not the glossary, guide and settings of the full metadata, so the page
    loads in one small answer however large the glossaries grow. Reads from the SQLite ``projects_index``
    table on cold cache misses and falls back to scanning ``project.json`` files if the index is empty,
    mismatched, or unavailable."""
    global _library_cache, _library_cache_root, _library_cache_etag
    root = _get_resolved_projects_dir()
    projects_root = str(root)
    with _cache_lock:
        if _library_cache is not None and _library_cache_root == projects_root:
            return _library_cache

    rows = _load_project_summary_rows(root, projects_root)
    need_counts = [
        r["name"] for r in rows
        if r.get("arr_total_episodes") is None or r.get("arr_translated_episodes") is None
    ]
    batch_counts: Dict[str, Tuple[int, int]] = {}
    if need_counts:
        try:
            from utils import metadata_index
            batch_counts = metadata_index.count_episodes_by_projects(need_counts)
        except Exception:
            batch_counts = {}

    groups: Dict[str, list] = {g: [] for g in _LIBRARY_GROUPS}
    for row in rows:
        group, entry = _build_library_entry(
            row["name"], row, indexed_counts=batch_counts.get(row["name"])
        )
        groups[group].append(entry)

    result = _finalize_library(groups)
    with _cache_lock:
        _library_cache = result
        _library_cache_root = projects_root
        _library_cache_etag = None
    return result


def get_library_with_etag() -> Tuple[Dict, str]:
    """Return ``(library_payload, weak_etag)`` sharing the in-memory ``_library_cache``."""
    global _library_cache_etag
    root = _get_resolved_projects_dir()
    projects_root = str(root)
    with _cache_lock:
        if _library_cache is not None and _library_cache_root == projects_root:
            if _library_cache_etag is None:
                _library_cache_etag = etag_from_payload(_library_cache)
            return _library_cache, _library_cache_etag

    result = get_library()
    with _cache_lock:
        if _library_cache is result and _library_cache_root == projects_root:
            if _library_cache_etag is None:
                _library_cache_etag = etag_from_payload(result)
            return result, _library_cache_etag
    return result, etag_from_payload(result)


def _count_normalized_lines(data: Optional[List[Dict]]) -> Dict[str, int]:
    """Count occurrences of canonically normalized source lines in an episode cue list."""
    from utils.translation_memory import _normalize_line

    counts: Counter = Counter()
    if not isinstance(data, list):
        return {}
    for entry in data:
        if not isinstance(entry, dict):
            continue
        orig = entry.get("original", "")
        if orig:
            normalized = _normalize_line(str(orig))
            if normalized:
                counts[normalized] += 1
    return dict(counts)


def _scan_episode_line_counts_from_disk(project_name: str, episode_name: str) -> Dict[str, int]:
    """Read one episode's data.json from disk and return its normalized line counts."""
    ep_dir = _safe_episode_dir(project_name, episode_name)
    data_file = ep_dir / "data.json"
    if not data_file.exists():
        return {}
    try:
        with open(data_file, "r", encoding="utf-8") as f:
            result = json.load(f)
        data = result if isinstance(result, list) else result.get("data", [])
        return _count_normalized_lines(data)
    except Exception:
        return {}


def _scan_project_line_frequencies_from_disk(project_name: str, episodes: List[str]) -> Dict[str, int]:
    """Fallback: scan all episode data.json files in a project using canonical normalization."""
    frequencies: Counter = Counter()
    for ep_name in episodes:
        counts = _scan_episode_line_counts_from_disk(project_name, ep_name)
        if counts:
            frequencies.update(counts)
    return dict(frequencies)


def get_project_line_frequencies(project_name: str) -> Dict[str, int]:
    """Return normalized original-line frequencies across all episodes in a project.

    Uses an in-memory per-project cache backed by the incremental SQLite index in
    ``metadata_index`` (seeding unindexed episodes on demand), falling back to a
    normalized on-disk scan if SQLite is unavailable.
    """
    from utils.storage_modules.episode_store import list_episodes

    projects_root = str(_get_resolved_projects_dir())
    cache_key = (projects_root, project_name)
    with _cache_lock:
        cached = _line_freq_cache.get(cache_key)
        if cached is not None:
            return dict(cached)

    episodes = list_episodes(project_name)
    disk_episodes = set(episodes)

    try:
        from utils import metadata_index

        indexed_episodes = metadata_index.list_indexed_line_episodes(projects_root, project_name)
    except Exception:
        indexed_episodes = None

    if indexed_episodes is not None:
        stale = indexed_episodes - disk_episodes
        for ep_name in stale:
            try:
                metadata_index.remove_episode_line_counts(projects_root, project_name, ep_name)
            except Exception:
                pass

        missing = disk_episodes - indexed_episodes
        seed_ok = True
        if missing:
            per_episode_counts = {
                ep_name: _scan_episode_line_counts_from_disk(project_name, ep_name)
                for ep_name in missing
            }
            seed_ok = metadata_index.upsert_many_episode_line_counts(
                projects_root, project_name, per_episode_counts
            )

        if seed_ok:
            freqs = metadata_index.get_project_line_frequencies(projects_root, project_name)
            if freqs is not None:
                with _cache_lock:
                    _line_freq_cache[cache_key] = dict(freqs)
                return dict(freqs)

    # Best-effort fallback: normalized full-project scan from disk.
    return _scan_project_line_frequencies_from_disk(project_name, episodes)
