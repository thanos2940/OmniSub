"""
Shared, thread-safe, bounded LRU stat-validated in-memory cache for project scan
and batch-translate estimate computations.

Entries are keyed by resolved projects root, project name, scan kind, and
normalized request parameters, and validated against lightweight filesystem
stat fingerprints ``(st_mtime_ns, st_size, st_ino)`` plus relevant semantic
configuration inputs. Payloads are deep-copied on write and read so callers
never observe or mutate shared cache structures.
"""

from collections import OrderedDict
import copy
import hashlib
import json
import os
from pathlib import Path
import threading
from typing import Any, Iterable, List, NamedTuple, Optional, Tuple

from utils.http_etag import make_weak_etag
from utils.storage_modules.atomic_io import (
    _get_resolved_projects_dir,
    _safe_project_dir,
    safe_name,
)

StatSignature = Tuple[int, int, int]

_SCAN_CACHE_MAX = 256
_EPISODE_ESTIMATE_CACHE_MAX = 4096
GLOBAL_SCAN_PROJECT_KEY = "__global__"


class _ScanCacheEntry(NamedTuple):
    fingerprint: str
    etag: str
    payload: Any


class EpisodeEstimateEntry(NamedTuple):
    stat: StatSignature
    n_lines: int
    src_chars: int
    scene_count: Optional[int]


_scan_cache: "OrderedDict[Tuple[str, str, str, Tuple[Any, ...]], _ScanCacheEntry]" = OrderedDict()
_scan_cache_lock = threading.Lock()

_episode_estimate_cache: "OrderedDict[Tuple[str, str, str, int], EpisodeEstimateEntry]" = OrderedDict()
_episode_estimate_cache_lock = threading.Lock()


def resolved_projects_root() -> str:
    """Return the resolved projects root path string for cache keying."""
    return str(_get_resolved_projects_dir())


def stat_file(path: Path) -> Optional[StatSignature]:
    """Return ``(st_mtime_ns, st_size, st_ino)`` for ``path``, or ``None`` if unavailable."""
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def project_json_stat(project_name: str, *, project_dir: Optional[Path] = None) -> Optional[StatSignature]:
    """Return the stat signature of ``project.json`` for ``project_name``, or ``None``."""
    try:
        pdir = project_dir if project_dir is not None else _safe_project_dir(project_name)
    except ValueError:
        return None
    return stat_file(pdir / "project.json")


def collect_episode_data_stats(
    project_name: str,
    episodes: Iterable[str],
    *,
    project_dir: Optional[Path] = None,
) -> List[Tuple[str, Optional[StatSignature]]]:
    """Return ``[(episode_name, data_json_stat), ...]`` for the given episodes."""
    try:
        pdir = project_dir if project_dir is not None else _safe_project_dir(project_name)
    except ValueError:
        return [(ep, None) for ep in episodes]
    episodes_dir = pdir / "episodes"
    stats: List[Tuple[str, Optional[StatSignature]]] = []
    for ep in episodes:
        try:
            safe_ep = safe_name(ep)
        except ValueError:
            stats.append((ep, None))
            continue
        stats.append((ep, stat_file(episodes_dir / safe_ep / "data.json")))
    return stats


def compute_fingerprint(parts: Any) -> str:
    """Compute a deterministic SHA-256 hex digest from JSON-serializable fingerprint inputs."""
    canonical = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def make_scan_etag(scan_kind: str, fingerprint: str) -> str:
    """Build a weak HTTP ETag from a scan kind and fingerprint hex digest."""
    return make_weak_etag(f"{scan_kind}-{fingerprint[:32]}")


def get_scan_cache_entry(
    projects_root: str,
    project_name: str,
    scan_kind: str,
    params_key: Tuple[Any, ...],
    fingerprint: str,
) -> Optional[Tuple[Any, str]]:
    """Look up a stat-validated scan cache entry.

    Returns ``(deepcopy(payload), etag)`` on a fingerprint-matching hit, or ``None``
    on miss / stale fingerprint (evicting the stale entry).
    """
    key = (projects_root, project_name, scan_kind, params_key)
    with _scan_cache_lock:
        entry = _scan_cache.get(key)
        if entry is None:
            return None
        if entry.fingerprint != fingerprint:
            _scan_cache.pop(key, None)
            return None
        _scan_cache.move_to_end(key)
        payload_snapshot = copy.deepcopy(entry.payload)
        etag = entry.etag
    return payload_snapshot, etag


def put_scan_cache_entry(
    projects_root: str,
    project_name: str,
    scan_kind: str,
    params_key: Tuple[Any, ...],
    fingerprint: str,
    etag: str,
    payload: Any,
) -> None:
    """Store a deep-copied scan payload in the bounded LRU cache."""
    key = (projects_root, project_name, scan_kind, params_key)
    entry = _ScanCacheEntry(fingerprint, etag, copy.deepcopy(payload))
    with _scan_cache_lock:
        _scan_cache[key] = entry
        _scan_cache.move_to_end(key)
        while len(_scan_cache) > _SCAN_CACHE_MAX:
            _scan_cache.popitem(last=False)


def get_episode_estimate(
    projects_root: str,
    project_name: str,
    episode_name: str,
    max_lines_per_scene: int,
    stat_sig: StatSignature,
) -> Optional[EpisodeEstimateEntry]:
    """Look up a stat-validated per-episode batch-translate estimate entry."""
    key = (projects_root, project_name, episode_name, max_lines_per_scene)
    with _episode_estimate_cache_lock:
        entry = _episode_estimate_cache.get(key)
        if entry is None:
            return None
        if entry.stat != stat_sig:
            _episode_estimate_cache.pop(key, None)
            return None
        _episode_estimate_cache.move_to_end(key)
        return entry


def put_episode_estimate(
    projects_root: str,
    project_name: str,
    episode_name: str,
    max_lines_per_scene: int,
    stat_sig: StatSignature,
    n_lines: int,
    src_chars: int,
    scene_count: Optional[int],
) -> None:
    """Store a per-episode batch-translate estimate entry in the bounded LRU cache."""
    key = (projects_root, project_name, episode_name, max_lines_per_scene)
    entry = EpisodeEstimateEntry(stat_sig, n_lines, src_chars, scene_count)
    with _episode_estimate_cache_lock:
        _episode_estimate_cache[key] = entry
        _episode_estimate_cache.move_to_end(key)
        while len(_episode_estimate_cache) > _EPISODE_ESTIMATE_CACHE_MAX:
            _episode_estimate_cache.popitem(last=False)


def invalidate_project_scan_cache(
    project_name: str,
    *,
    projects_root: Optional[str] = None,
) -> None:
    """Evict all cached project scans and per-episode estimates for ``project_name``
    as well as any cross-project global scan entries under the same ``projects_root``."""
    root = projects_root if projects_root is not None else resolved_projects_root()
    with _scan_cache_lock:
        stale_scan_keys = [
            key for key in _scan_cache
            if key[0] == root and key[1] in (project_name, GLOBAL_SCAN_PROJECT_KEY)
        ]
        for key in stale_scan_keys:
            _scan_cache.pop(key, None)
    with _episode_estimate_cache_lock:
        stale_est_keys = [
            key for key in _episode_estimate_cache
            if key[0] == root and key[1] == project_name
        ]
        for key in stale_est_keys:
            _episode_estimate_cache.pop(key, None)


def clear_project_scan_cache() -> None:
    """Clear all entries from both the project scan cache and episode estimate cache."""
    with _scan_cache_lock:
        _scan_cache.clear()
    with _episode_estimate_cache_lock:
        _episode_estimate_cache.clear()
