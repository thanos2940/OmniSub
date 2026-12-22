"""Shared helpers for resolving and enforcing configured media root containment."""

import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from utils import paths, storage


def _canonical_path(raw: Union[str, Path]) -> Path:
    """Resolve symlinks and relative segments canonically without extra Path.stat() calls."""
    return Path(os.path.realpath(os.fspath(raw)))


def configured_media_roots(
    *,
    include_data_dirs: bool = False,
    global_config: Optional[Dict[str, Any]] = None,
) -> List[Path]:
    """Return canonical resolved root directories allowed for media/subtitle access.

    Reads server-configured ``arr_path_mappings``, ``plex_path_mappings``, and
    ``path_mappings`` (``local`` / ``local_path`` entries). Set ``include_data_dirs=True``
    only when internal application directories (``DATA_DIR``, ``PROJECTS_DIR``) are also
    valid targets (e.g. episode subtitle cleanup).
    """
    raw_roots: List[Any] = [paths.DATA_DIR, storage.PROJECTS_DIR] if include_data_dirs else []

    if global_config is None:
        try:
            global_config = storage.load_global_config() or {}
        except Exception:
            global_config = {}

    for key in ("arr_path_mappings", "plex_path_mappings", "path_mappings"):
        mappings = global_config.get(key)
        if isinstance(mappings, list):
            for mapping in mappings:
                if isinstance(mapping, dict):
                    for lk in ("local", "local_path"):
                        val = mapping.get(lk)
                        if isinstance(val, str) and val.strip():
                            raw_roots.append(val.strip())

    resolved_roots: List[Path] = []
    seen = set()
    for root in raw_roots:
        if not root:
            continue
        try:
            resolved = _canonical_path(root)
        except (OSError, RuntimeError, ValueError):
            continue
        key = str(resolved)
        if key not in seen:
            seen.add(key)
            resolved_roots.append(resolved)
    return resolved_roots


def is_path_within_roots(resolved_path: Path, allowed_roots: Sequence[Path]) -> bool:
    """Return True if *resolved_path* is equal to or nested inside any root in *allowed_roots*."""
    for root in allowed_roots:
        try:
            if resolved_path.is_relative_to(root):
                return True
        except (ValueError, OSError):
            continue
    return False


def resolve_within_roots(
    candidate: Union[str, Path],
    allowed_roots: Sequence[Path],
) -> Optional[Path]:
    """Canonically resolve *candidate* (following symlinks) and verify containment in *allowed_roots*.

    Returns the resolved ``Path`` if contained within at least one root, or ``None`` otherwise.
    """
    if not allowed_roots:
        return None
    raw = str(candidate)
    if not raw or "\x00" in raw:
        return None
    try:
        resolved = _canonical_path(raw)
    except (OSError, RuntimeError, ValueError):
        return None
    if is_path_within_roots(resolved, allowed_roots):
        return resolved
    return None
