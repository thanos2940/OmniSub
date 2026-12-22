"""Shared media root and path containment validation helpers.

Provides cross-platform root checks (POSIX ``/``, Windows drive roots like ``C:\\``,
and bare UNC server/drive-share roots), symlink rejection, and resolved root
containment for backup import sanitization and runtime filesystem sinks.
"""

import os
import re
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, List, Optional, Tuple

from utils import paths, storage

_UNC_ABSOLUTE_RE = re.compile(r"^(?:\\\\|//)([^\\/]+)(?:[\\/]+([^\\/]+))?(?:[\\/]+(.*))?$")
_DRIVE_ABSOLUTE_RE = re.compile(r"^[a-zA-Z]:[\\/]")
_DRIVE_ROOT_RE = re.compile(r"^[a-zA-Z]:[\\/]*\.?$")
_UNC_DRIVE_SHARE_RE = re.compile(r"^[a-zA-Z]\$?$")

MAPPING_CONFIG_KEYS = ("arr_path_mappings", "plex_path_mappings", "path_mappings")


def _strip_trailing_seps(value: str) -> str:
    """Strip trailing slashes/backslashes unless the path is purely separators or a drive root."""
    if not value:
        return value
    stripped = value.rstrip("/\\")
    if not stripped:
        return value[0]
    if len(stripped) == 2 and stripped[1] == ":" and stripped[0].isalpha():
        return stripped + value[2:3]
    return stripped


def is_windows_or_unc_path(path_str: str) -> bool:
    """Return True if *path_str* uses Windows drive-letter or UNC syntax."""
    if not isinstance(path_str, str):
        return False
    return bool(_DRIVE_ABSOLUTE_RE.match(path_str) or _DRIVE_ROOT_RE.match(path_str) or path_str.startswith(("\\\\", "//")))


def is_native_local_path(path_str: str) -> bool:
    """Return True if *path_str* is a native local path for the current OS."""
    if not isinstance(path_str, str) or not path_str:
        return False
    if os.name == "nt":
        return True
    return not is_windows_or_unc_path(path_str)


def is_filesystem_root(path_str: str) -> bool:
    """Return True if *path_str* represents a filesystem root (``/``, ``C:\\``, bare UNC root)."""
    if not isinstance(path_str, str):
        return False
    s = path_str.strip()
    if not s:
        return False

    # POSIX root: "/", "///", "/."
    if re.fullmatch(r"/+\.?", s):
        return True

    # Windows drive root: "C:", "C:\", "C:/", "C:\."
    if _DRIVE_ROOT_RE.fullmatch(s):
        return True

    # UNC root: "\\server", "\\server\e", "\\server\c$" (no subfolder under drive share)
    if s.startswith(("\\\\", "//")):
        m = _UNC_ABSOLUTE_RE.match(s)
        if not m:
            return True
        share = m.group(2)
        rest = (m.group(3) or "").strip("/\\")
        if not share:
            return True
        if not rest and _UNC_DRIVE_SHARE_RE.fullmatch(share):
            return True
        return False

    # Native POSIX check via PurePosixPath
    if s.startswith("/"):
        p = PurePosixPath(s)
        if p.parent == p:
            return True

    return False


def has_traversal_segment(path_str: str) -> bool:
    """Return True if any slash- or backslash-delimited segment is ``..``."""
    parts = [p for p in re.split(r"[\\/]+", path_str) if p]
    return any(part == ".." for part in parts)


def is_absolute_any_platform(path_str: str) -> bool:
    """Return True if *path_str* is an absolute POSIX, Windows drive, or UNC path."""
    if not isinstance(path_str, str) or not path_str:
        return False
    is_posix_abs = path_str.startswith("/") and not path_str.startswith("//")
    is_drive_abs = bool(_DRIVE_ABSOLUTE_RE.match(path_str))
    is_unc_abs = False
    if path_str.startswith(("\\\\", "//")):
        m = _UNC_ABSOLUTE_RE.match(path_str)
        is_unc_abs = bool(m and m.group(1) and m.group(2))
    return is_posix_abs or is_drive_abs or is_unc_abs


def _path_has_symlink_component(candidate: Path, stop_at: Optional[Path] = None) -> bool:
    """Check whether *candidate* or any ancestor down to *stop_at* is a symlink."""
    try:
        raw_str = _strip_trailing_seps(str(candidate))
        if os.path.islink(raw_str):
            return True
    except OSError:
        return True

    stop_resolved = None
    if stop_at is not None:
        try:
            stop_resolved = stop_at.resolve()
        except OSError:
            stop_resolved = None

    cur = candidate
    visited = set()
    while True:
        cur_str = _strip_trailing_seps(str(cur))
        if cur_str in visited:
            break
        visited.add(cur_str)

        if stop_resolved is not None:
            try:
                if cur.exists() and cur.resolve() == stop_resolved:
                    break
            except OSError:
                return True

        try:
            if os.path.islink(cur_str):
                return True
        except OSError:
            return True

        parent = cur.parent
        if parent == cur:
            break
        cur = parent

    return False


def validate_mapping_root_path(
    value: Any,
    *,
    require_existing_dir: bool = False,
) -> Tuple[bool, str]:
    """Validate a configured media root or mapping ``local``/``local_path`` directory."""
    if not isinstance(value, str):
        return False, "not a string"
    if not value or not value.strip():
        return False, "empty path"
    if "\x00" in value or "\r" in value or "\n" in value:
        return False, "contains control or NUL characters"
    if has_traversal_segment(value):
        return False, "contains path traversal segment"
    if not is_absolute_any_platform(value):
        return False, "path is not absolute"
    if is_filesystem_root(value):
        return False, "points to a filesystem root"

    if is_native_local_path(value):
        cleaned = _strip_trailing_seps(value)
        try:
            if os.path.islink(cleaned):
                return False, "points to a symlink"
            resolved = Path(cleaned).resolve()
            if resolved == resolved.parent:
                return False, "resolves to a filesystem root"
            if require_existing_dir:
                if not resolved.is_dir():
                    return False, "is not an existing directory"
            elif os.path.lexists(cleaned) and not os.path.isdir(cleaned):
                return False, "points to a non-directory"
        except OSError as e:
            return False, f"os error: {e}"
    elif require_existing_dir:
        return False, "not a local existing directory"

    return True, ""


def get_configured_media_roots(
    global_config: Optional[dict] = None,
    *,
    data_dir: Optional[Path] = None,
    projects_dir: Optional[Path] = None,
) -> List[Path]:
    """Return resolved allowed root directories for runtime filesystem operations.

    Always includes ``DATA_DIR`` and ``PROJECTS_DIR`` (unless somehow a filesystem root).
    For configured path mappings (``arr_path_mappings``, ``plex_path_mappings``,
    ``path_mappings``), discards any root equal to a filesystem root, containing ``..``,
    pointing to a symlink, or pointing to a non-directory.
    """
    base_roots: List[Any] = [
        data_dir if data_dir is not None else paths.DATA_DIR,
        projects_dir if projects_dir is not None else storage.PROJECTS_DIR,
    ]

    if global_config is None:
        try:
            global_config = storage.load_global_config() or {}
        except Exception:
            global_config = {}

    configured_raw: List[str] = []
    if isinstance(global_config, dict):
        for key in MAPPING_CONFIG_KEYS:
            mappings = global_config.get(key)
            if isinstance(mappings, list):
                for mapping in mappings:
                    if isinstance(mapping, dict):
                        for lk in ("local", "local_path"):
                            val = mapping.get(lk)
                            if isinstance(val, str) and val.strip():
                                configured_raw.append(val)

    resolved_roots: List[Path] = []
    seen = set()

    for root in base_roots:
        if not root:
            continue
        try:
            r = Path(root).resolve()
        except OSError:
            continue
        if r == r.parent:
            continue
        key = str(r)
        if key not in seen:
            seen.add(key)
            resolved_roots.append(r)

    for val in configured_raw:
        ok, _ = validate_mapping_root_path(val, require_existing_dir=True)
        if not ok:
            continue
        try:
            r = Path(_strip_trailing_seps(val)).resolve()
        except OSError:
            continue
        if r == r.parent or not r.is_dir():
            continue
        key = str(r)
        if key not in seen:
            seen.add(key)
            resolved_roots.append(r)

    return resolved_roots


def is_path_within_roots(resolved_path: Path, allowed_roots: Iterable[Path]) -> bool:
    """Return True if *resolved_path* is contained within any root in *allowed_roots*."""
    for root in allowed_roots:
        try:
            if resolved_path.is_relative_to(root):
                return True
        except (ValueError, OSError):
            continue
    return False


def _find_containing_root(resolved_path: Path, allowed_roots: Iterable[Path]) -> Optional[Path]:
    for root in allowed_roots:
        try:
            if resolved_path.is_relative_to(root):
                return root
        except (ValueError, OSError):
            continue
    return None


def validate_runtime_path_in_roots(
    path_value: Any,
    allowed_roots: List[Path],
    *,
    must_exist: bool = False,
    expect_dir: bool = False,
) -> Tuple[bool, Optional[Path], str]:
    """Validate that *path_value* is a safe, non-symlink path contained within *allowed_roots*.

    Returns ``(is_valid, resolved_path, reason)``.
    """
    if isinstance(path_value, Path):
        path_str = str(path_value)
    elif isinstance(path_value, str):
        path_str = path_value
    else:
        return False, None, "path is not a string"

    if not path_str or not path_str.strip():
        return False, None, "empty path"
    if "\x00" in path_str or "\r" in path_str or "\n" in path_str:
        return False, None, "contains control or NUL characters"
    if has_traversal_segment(path_str):
        return False, None, "contains path traversal segment"
    if is_filesystem_root(path_str):
        return False, None, "points to a filesystem root"

    cleaned = _strip_trailing_seps(path_str)
    candidate = Path(cleaned)

    try:
        if os.path.islink(cleaned):
            return False, None, "path is a symlink"

        resolved = candidate.resolve()
        if resolved == resolved.parent:
            return False, None, "resolves to a filesystem root"

        containing_root = _find_containing_root(resolved, allowed_roots)
        if containing_root is None:
            return False, None, "resolves outside allowed roots"

        if _path_has_symlink_component(candidate, stop_at=containing_root):
            return False, None, "contains symlink component"

        if must_exist and not resolved.exists():
            return False, None, "path does not exist"
        if expect_dir and resolved.exists() and not resolved.is_dir():
            return False, None, "path is not a directory"
        if not expect_dir and resolved.exists() and resolved.is_dir():
            return False, None, "path is a directory"

        return True, resolved, ""
    except OSError as e:
        return False, None, f"os error: {e}"


def is_cross_platform_path_within_raw_roots(path_str: str, raw_roots: Iterable[str]) -> bool:
    """Syntactic containment check for Windows/UNC paths against sanitized raw root strings."""
    if not isinstance(path_str, str) or not path_str.strip():
        return False
    norm_path = re.sub(r"[\\/]+", "/", path_str.strip()).rstrip("/").lower()
    for root in raw_roots:
        if not isinstance(root, str) or not root.strip():
            continue
        norm_root = re.sub(r"[\\/]+", "/", root.strip()).rstrip("/").lower()
        if not norm_root:
            continue
        if norm_path == norm_root or norm_path.startswith(norm_root + "/"):
            return True
    return False
