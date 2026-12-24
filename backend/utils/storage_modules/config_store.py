"""
Global Configuration and Project Setting Resolution.
"""

import json
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, NamedTuple, Optional, Tuple

import utils.paths as paths
from utils.storage_modules.atomic_io import write_json_atomic as _atomic_write_json

logger = logging.getLogger(__name__)

_config_defaults_cache: Optional[Dict] = None
_config_lock = threading.RLock()
GLOBAL_CONFIG: Dict[str, Any] = {}


class _ConfigSnapshot(NamedTuple):
    """Immutable snapshot of global configuration validated by path and file stat."""

    path: str
    stat: Optional[Tuple[int, int, int]]
    raw: Dict[str, Any]
    merged: Dict[str, Any]


_config_snapshot: Optional[_ConfigSnapshot] = None


def _get_config_file_raw() -> Any:
    """Fast lookup of the current CONFIG_FILE without repeated import/Path overhead."""
    storage_mod = sys.modules.get("utils.storage")
    if storage_mod is not None:
        c = getattr(storage_mod, "CONFIG_FILE", None)
        if c is not None:
            return c
    return paths.CONFIG_FILE


def _get_config_file() -> Path:
    """Dynamic resolution of CONFIG_FILE supporting test monkeypatching."""
    c = _get_config_file_raw()
    return c if isinstance(c, Path) else Path(c)


def _resolve_config_path(cfg_file: Any) -> str:
    """Return a normalized absolute path string without extra filesystem syscalls."""
    p = os.fspath(cfg_file)
    if os.path.isabs(p) and ".." not in p and "/." not in p and "\\." not in p:
        return p
    return os.path.abspath(p)


def _stat_signature(cfg_path: Any) -> Optional[Tuple[int, int, int]]:
    """Return (st_mtime_ns, st_size, st_ino) for cfg_path, or None if unavailable."""
    try:
        st = os.stat(cfg_path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _config_defaults() -> Dict:
    """Canonical default values for every known setting — single source of truth
    (the SettingsRequest schema). Cached after first build."""
    global _config_defaults_cache
    if _config_defaults_cache is None:
        try:
            from routers.schemas import SettingsRequest
            _config_defaults_cache = SettingsRequest().model_dump()
        except Exception:
            _config_defaults_cache = {}
    return dict(_config_defaults_cache)


def _sync_global_config(raw: Dict[str, Any]) -> None:
    """Update GLOBAL_CONFIG in place without briefly emptying existing keys."""
    stale_keys = [k for k in list(GLOBAL_CONFIG.keys()) if k not in raw]
    GLOBAL_CONFIG.update(raw)
    for k in stale_keys:
        GLOBAL_CONFIG.pop(k, None)


def _publish_snapshot(
    cfg_path: Any,
    stat_sig: Optional[Tuple[int, int, int]],
    raw: Dict[str, Any],
) -> _ConfigSnapshot:
    """Atomically publish a new immutable config snapshot."""
    global _config_snapshot
    raw_copy = dict(raw)
    merged = {**_config_defaults(), **raw_copy}
    snap = _ConfigSnapshot(_resolve_config_path(cfg_path), stat_sig, raw_copy, merged)
    _config_snapshot = snap
    return snap


def _read_raw_config_with_stat(
    cfg_path: Any,
) -> Tuple[Optional[Tuple[int, int, int]], Dict[str, Any]]:
    """Read on-disk JSON config and its pre-read stat signature.

    Statting before reading guarantees a concurrent atomic replace cannot pair old
    file contents with the newer file's stat signature. Missing or unparseable
    files return (None, {}).
    """
    stat_sig = _stat_signature(cfg_path)
    if stat_sig is None:
        return None, {}
    try:
        with open(cfg_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None, {}
        return stat_sig, data
    except Exception:
        return None, {}


def _refresh_snapshot_from_disk(cfg_path: Any = None) -> _ConfigSnapshot:
    """Load config from disk, update GLOBAL_CONFIG in place, and publish snapshot."""
    target = _get_config_file_raw() if cfg_path is None else cfg_path
    stat_sig, raw = _read_raw_config_with_stat(target)
    _sync_global_config(raw)
    return _publish_snapshot(target, stat_sig, raw)


def _load_raw_config() -> Dict:
    """The on-disk config only (no defaults overlaid)."""
    cfg_path = _get_config_file_raw()
    _, data = _read_raw_config_with_stat(cfg_path)
    return data


def load_config_and_state() -> Dict[str, Any]:
    """Load configuration from disk into memory and sync state/keys."""
    with _config_lock:
        _refresh_snapshot_from_disk()
        try:
            from routers.settings import get_api_key
            key = get_api_key()
            if key and not os.environ.get("GOOGLE_API_KEY"):
                os.environ["GOOGLE_API_KEY"] = key
        except Exception:
            pass
        try:
            from utils.rate_limiter import per_model_rate_limiter
            per_model_rate_limiter.load_config_and_state()
        except Exception:
            pass
        return GLOBAL_CONFIG


def load_global_config() -> Dict:
    """Load global configuration: schema defaults overlaid with on-disk values.

    Reads from a lock-free, stat-validated memory snapshot so concurrent disk
    writes never stall readers or the asyncio event loop. Returns a fresh
    shallow copy so callers may safely mutate the returned dict.
    """
    resolved_path = _resolve_config_path(_get_config_file_raw())
    current_stat = _stat_signature(resolved_path)
    snap = _config_snapshot
    if snap is not None and snap.path == resolved_path and snap.stat == current_stat:
        return snap.merged.copy()

    snap = _refresh_snapshot_from_disk(resolved_path)
    return snap.merged.copy()


def update_global_config(mutator: Callable[[Dict[str, Any]], bool]) -> bool:
    """Atomically read-modify-write config.json under _config_lock and refresh the snapshot.

    ``mutator`` receives the raw on-disk config dict and mutates it in place.
    If ``mutator`` returns False, no disk write is performed and False is returned.
    Otherwise, the updated raw config is written atomically, GLOBAL_CONFIG is
    updated in place, and a new snapshot is published.
    """
    cfg_file = _get_config_file()
    with _config_lock:
        current = _load_raw_config()
        if not mutator(current):
            return False
        raw_copy = dict(current)
        _atomic_write_json(cfg_file, raw_copy)
        stat_sig = _stat_signature(cfg_file)
        _sync_global_config(raw_copy)
        _publish_snapshot(cfg_file, stat_sig, raw_copy)
        try:
            from utils.media_roots import clear_media_roots_cache
            clear_media_roots_cache()
        except Exception:
            pass
        return True


def save_global_config(new_config: Dict) -> None:
    """Merge new_config into GLOBAL_CONFIG and save atomically under lock."""
    def _merge(current: Dict[str, Any]) -> bool:
        current.update(new_config)
        return True

    update_global_config(_merge)


try:
    import sys
    _mod = sys.modules.get("utils.storage")
    if _mod is not None:
        setattr(_mod, "GLOBAL_CONFIG", GLOBAL_CONFIG)
        setattr(_mod, "load_config_and_state", load_config_and_state)
        setattr(_mod, "_config_lock", _config_lock)
except Exception:
    pass


def get_project_setting(metadata: Dict, key: str, default_val=None) -> Any:
    """Resolve a project-specific setting, falling back to global configuration.

    If the project setting matches the old hardcoded default models, it falls back
    to the global configuration defaults.
    """
    project_settings = {}
    if isinstance(metadata, dict):
        raw_settings = metadata.get("settings")
        if isinstance(raw_settings, dict):
            project_settings = raw_settings

    try:
        import utils.storage as storage_mod
        load_cfg_fn = getattr(storage_mod, "load_global_config", load_global_config)
        global_config = load_cfg_fn()
    except Exception:
        global_config = load_global_config()

    global_key_map = {
        "translation_model": "default_translation_model",
        "fallback_translation_model": "fallback_translation_model",
        "scan_model": "default_scan_model",
        "context_model": "default_context_model",
        "glossary_model": "default_glossary_model",
        "review_model": "review_model",
        "summary_model": "summary_model",
        "research_model": "research_model",
        "repair_model": "repair_model",
        "reconciliation_model": "reconciliation_model",
        "consistency_model": "consistency_model",
        "temperature": "temperature",
        "top_k": "top_k",
        "top_p": "top_p",
    }

    val = project_settings.get(key)
    if val is not None and val != "":
        # Check if it's the old hardcoded default model name
        is_default_model = (
            key in ("translation_model", "scan_model", "context_model", "glossary_model", "review_model", "summary_model", "research_model", "repair_model", "reconciliation_model", "consistency_model") and
            val in ("gemini-flash-lite-latest", "gemini-2.0-flash", "gemini-1.5-flash")
        )
        if is_default_model:
            g_key = global_key_map.get(key, key)
            if g_key and g_key in global_config and global_config[g_key]:
                return global_config[g_key]
        return val

    g_key = global_key_map.get(key, key)
    if g_key in global_config and global_config[g_key] is not None:
        return global_config[g_key]

    return default_val
