"""Single source of truth for where Omnisub's mutable state lives on disk.

Defaults to the backend root (unchanged dev/test behavior). Set OMNISUB_DATA_DIR
(the Dockerfile does this — see docs/PLAN_docker_deployment.md) to relocate
everything under one directory so a single volume mount survives image rebuilds.
"""
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

BACKEND_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("OMNISUB_DATA_DIR") or BACKEND_ROOT).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)

PROJECTS_DIR = DATA_DIR / "projects"
CONFIG_FILE = DATA_DIR / "config.json"
DB_FILE = DATA_DIR / "omnisub.db"
SESSIONS_DB_FILE = DATA_DIR / "omnisub_sessions.db"
RATE_LIMITER_STATE_FILE = DATA_DIR / "rate_limiter_state.json"
TRANSLATION_MEMORY_DIR = DATA_DIR / "translation_memory"
SUBTITLE_ARCHIVE_DIR = DATA_DIR / "subtitle_archive"

ALLOWED_SUBTITLE_EXTENSIONS = frozenset({".srt", ".ass", ".ssa", ".vtt"})


def get_allowed_project_roots(global_config: Optional[Dict[str, Any]] = None) -> List[Path]:
    """Return resolved root directories allowed for project auto-export and fallback path scans.

    Includes ``DATA_DIR`` and every configured ``arr_path_mappings`` local root.
    """
    if global_config is None:
        try:
            from utils import storage
            global_config = storage.load_global_config() or {}
        except Exception:
            global_config = {}

    raw_roots: List[Any] = [DATA_DIR]
    mappings = global_config.get("arr_path_mappings")
    if isinstance(mappings, list):
        for mapping in mappings:
            if isinstance(mapping, dict):
                for local_key in ("local", "local_path"):
                    val = mapping.get(local_key)
                    if isinstance(val, str) and val.strip():
                        raw_roots.append(val.strip())

    resolved_roots: List[Path] = []
    seen = set()
    for root in raw_roots:
        if not root:
            continue
        try:
            resolved = Path(root).resolve()
        except (OSError, ValueError):
            continue
        key = str(resolved)
        if key not in seen:
            seen.add(key)
            resolved_roots.append(resolved)
    return resolved_roots


def resolve_contained_dir(
    candidate: Any,
    *,
    global_config: Optional[Dict[str, Any]] = None,
    allowed_roots: Optional[List[Path]] = None,
) -> Optional[Path]:
    """Resolve ``candidate`` with ``Path.resolve()`` and return it if contained within an allowed root.

    Returns ``None`` if ``candidate`` is empty, invalid, or resolves outside ``DATA_DIR`` and
    configured ``arr_path_mappings`` local roots (including via symlinks).
    """
    if not isinstance(candidate, (str, os.PathLike)):
        return None
    raw = os.fspath(candidate)
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return None
    try:
        resolved = Path(raw.strip()).resolve()
    except (OSError, ValueError):
        return None

    roots = allowed_roots if allowed_roots is not None else get_allowed_project_roots(global_config=global_config)
    for root in roots:
        try:
            if resolved.is_relative_to(root):
                return resolved
        except (ValueError, OSError):
            continue
    return None
