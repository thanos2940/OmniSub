"""Shared media root and path containment helpers.

Omnisub works without any path mapping when the media is mounted at the same path everywhere, so
keeping paths inside the mapped folders is opt-in: the ``strict_media_roots`` setting. With it off,
``runtime_roots`` returns ``None`` and every check below lets a path through that has no NUL byte.

Also provides cross-platform root checks (POSIX ``/``, Windows drive roots like ``C:\\``, and bare
UNC server/drive-share roots) for backup import sanitization.
"""

import os
import re
import stat
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

from utils import paths, storage

_UNC_ABSOLUTE_RE = re.compile(r"^(?:\\\\|//)([^\\/]+)(?:[\\/]+([^\\/]+))?(?:[\\/]+(.*))?$")
_DRIVE_ABSOLUTE_RE = re.compile(r"^[a-zA-Z]:[\\/]")
_DRIVE_ROOT_RE = re.compile(r"^[a-zA-Z]:[\\/]*\.?$")
_UNC_DRIVE_SHARE_RE = re.compile(r"^[a-zA-Z]\$?$")

MAPPING_CONFIG_KEYS = ("arr_path_mappings", "plex_path_mappings", "path_mappings")
_LOCAL_ROOT_KEYS = ("local", "local_path")

_ROOTS_CACHE_TTL = 5.0
_ROOTS_CACHE_MAX_ENTRIES = 64
_ROOTS_CACHE_LOCK = threading.Lock()
_ROOTS_CACHE: Dict[Tuple[Any, ...], Tuple[float, Tuple[Path, ...]]] = {}


def clear_media_roots_cache() -> None:
    """Clear cached resolved media roots (e.g. after global config changes)."""
    with _ROOTS_CACHE_LOCK:
        _ROOTS_CACHE.clear()


def _get_cached_roots(cache_key: Tuple[Any, ...]) -> Optional[List[Path]]:
    now = time.monotonic()
    with _ROOTS_CACHE_LOCK:
        entry = _ROOTS_CACHE.get(cache_key)
        if entry is not None:
            expires_at, roots_tuple = entry
            if now < expires_at:
                return list(roots_tuple)
            _ROOTS_CACHE.pop(cache_key, None)
    return None


def _set_cached_roots(cache_key: Tuple[Any, ...], roots: List[Path]) -> None:
    now = time.monotonic()
    expires_at = now + _ROOTS_CACHE_TTL
    roots_tuple = tuple(roots)
    with _ROOTS_CACHE_LOCK:
        if len(_ROOTS_CACHE) >= _ROOTS_CACHE_MAX_ENTRIES:
            expired = [k for k, (exp, _) in _ROOTS_CACHE.items() if now >= exp]
            for k in expired:
                _ROOTS_CACHE.pop(k, None)
            if len(_ROOTS_CACHE) >= _ROOTS_CACHE_MAX_ENTRIES:
                _ROOTS_CACHE.clear()
        _ROOTS_CACHE[cache_key] = (expires_at, roots_tuple)


def strict_media_roots(global_config: Optional[dict] = None) -> bool:
    """True when paths must stay inside the configured mappings (setting ``strict_media_roots``, off by default)."""
    if global_config is None:
        try:
            global_config = storage.load_global_config() or {}
        except Exception:
            global_config = {}
    return isinstance(global_config, dict) and global_config.get("strict_media_roots") is True


def _mapping_local_paths(mappings: Any) -> List[str]:
    if not isinstance(mappings, list):
        return []
    return [
        mapping[lk].strip()
        for mapping in mappings if isinstance(mapping, dict)
        for lk in _LOCAL_ROOT_KEYS
        if isinstance(mapping.get(lk), str) and mapping[lk].strip()
    ]


def configured_media_roots(
    global_config: Optional[Dict[str, Any]] = None,
    *,
    include_app_dirs: bool = False,
    extra_mappings: Optional[List[Dict[str, Any]]] = None,
) -> List[Path]:
    """Deduplicated, resolved local folders of every path mapping (plus *extra_mappings*).

    ``DATA_DIR`` and ``PROJECTS_DIR`` are only included with ``include_app_dirs``, for operations on
    Omnisub's own files, so that outside input such as a webhook cannot point at them.
    """
    if global_config is None:
        try:
            global_config = storage.load_global_config() or {}
        except Exception:
            global_config = {}

    mapping_raw: List[str] = []
    if isinstance(global_config, dict):
        for key in MAPPING_CONFIG_KEYS:
            mapping_raw.extend(_mapping_local_paths(global_config.get(key)))
    mapping_raw.extend(_mapping_local_paths(extra_mappings))

    eff_data_dir = paths.DATA_DIR if include_app_dirs else None
    eff_projects_dir = storage.PROJECTS_DIR if include_app_dirs else None
    cache_key = (
        "configured",
        tuple(mapping_raw),
        bool(include_app_dirs),
        str(eff_data_dir) if eff_data_dir is not None else None,
        str(eff_projects_dir) if eff_projects_dir is not None else None,
    )
    cached = _get_cached_roots(cache_key)
    if cached is not None:
        return cached

    raw_roots: List[Any] = [eff_data_dir, eff_projects_dir] if include_app_dirs else []
    raw_roots.extend(mapping_raw)

    resolved_roots: List[Path] = []
    seen = set()
    for root in raw_roots:
        if not root:
            continue
        try:
            resolved = Path(os.path.realpath(str(root)))
        except (OSError, RuntimeError, ValueError):
            continue
        key = str(resolved)
        if key not in seen:
            seen.add(key)
            resolved_roots.append(resolved)

    _set_cached_roots(cache_key, resolved_roots)
    return resolved_roots


def mapped_roots(
    global_config: Optional[dict] = None,
    extra_mappings: Optional[List[Dict[str, Any]]] = None,
) -> Optional[List[Path]]:
    """The mapped folders a path from outside (webhook, path test) must stay inside, or ``None`` for no restriction (strict mode off)."""
    if not strict_media_roots(global_config):
        return None
    return configured_media_roots(global_config, extra_mappings=extra_mappings)


def runtime_roots(global_config: Optional[dict] = None) -> Optional[List[Path]]:
    """The folders a path must stay inside at run time, or ``None`` for no restriction (strict mode off)."""
    return get_configured_media_roots(global_config) if strict_media_roots(global_config) else None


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


def _has_symlink_inside_root(norm_candidate: str, containing_root: Path) -> bool:
    """Walk ancestors of *norm_candidate* with ``os.path.islink()`` (no per-level ``Path.resolve()``).

    Returns True if any ancestor strictly inside *containing_root* is a symlink. Symlinks at or
    above *containing_root* (e.g. ``/var`` -> ``/private/var`` or a symlinked mapped root) are
    permitted because their parent directory resolves outside *containing_root*.
    """
    cur = Path(norm_candidate).parent
    visited = set()
    while True:
        cur_str = _strip_trailing_seps(str(cur))
        if cur_str in visited:
            break
        visited.add(cur_str)

        parent = cur.parent
        if parent == cur:
            break

        try:
            if os.path.islink(cur_str):
                parent_resolved = Path(os.path.realpath(str(parent)))
                if parent_resolved.is_relative_to(containing_root):
                    return True
        except (OSError, ValueError):
            return True

        cur = parent

    return False


def _validate_mapping_root_path(
    value: Any,
    *,
    require_existing_dir: bool = False,
    allow_symlink: bool = False,
    allow_drive_root: bool = False,
) -> Tuple[bool, Optional[Path], str]:
    """Internal helper validating a configured media root and returning its resolved ``Path``."""
    if not isinstance(value, str):
        return False, None, "not a string"
    if not value or not value.strip():
        return False, None, "empty path"
    if "\x00" in value or "\r" in value or "\n" in value:
        return False, None, "contains control or NUL characters"
    if has_traversal_segment(value):
        return False, None, "contains path traversal segment"
    if not is_absolute_any_platform(value):
        return False, None, "path is not absolute"
    whole_drive = allow_drive_root and not value.strip().startswith("/")
    if is_filesystem_root(value) and not whole_drive:
        return False, None, "points to a filesystem root"

    if is_native_local_path(value):
        cleaned = _strip_trailing_seps(value)
        try:
            if not allow_symlink and os.path.islink(cleaned):
                return False, None, "points to a symlink"
            resolved_str = os.path.realpath(cleaned)
            resolved = Path(resolved_str)
            if resolved == resolved.parent and not whole_drive:
                return False, None, "resolves to a filesystem root"

            try:
                st = os.stat(resolved_str)
            except OSError:  # missing, or on a share that is offline right now: not a reason to refuse the root
                st = None

            if require_existing_dir:
                if st is None or not stat.S_ISDIR(st.st_mode):
                    return False, None, "is not an existing directory"
            elif st is not None:
                if not stat.S_ISDIR(st.st_mode):
                    return False, None, "points to a non-directory"
            else:
                norm_cleaned = os.path.normpath(os.path.abspath(cleaned))
                if os.path.normcase(norm_cleaned) != os.path.normcase(resolved_str) and os.path.lexists(cleaned):
                    return False, None, "points to a non-directory"
        except OSError as e:
            return False, None, f"os error: {e}"
        return True, resolved, ""
    elif require_existing_dir:
        return False, None, "not a local existing directory"

    return True, None, ""


def validate_mapping_root_path(
    value: Any,
    *,
    require_existing_dir: bool = False,
    allow_symlink: bool = False,
    allow_drive_root: bool = False,
) -> Tuple[bool, str]:
    """Validate a configured media root or mapping ``local``/``local_path`` directory.

    ``allow_drive_root`` accepts a whole Windows drive or drive share (``Z:\\``), a common mapping
    on Windows; ``/`` is always refused.
    """
    ok, _, reason = _validate_mapping_root_path(
        value,
        require_existing_dir=require_existing_dir,
        allow_symlink=allow_symlink,
        allow_drive_root=allow_drive_root,
    )
    return ok, reason


def get_configured_media_roots(
    global_config: Optional[dict] = None,
    *,
    data_dir: Optional[Path] = None,
    projects_dir: Optional[Path] = None,
) -> List[Path]:
    """Return resolved allowed root directories for runtime filesystem operations in strict mode.

    Always includes ``DATA_DIR`` and ``PROJECTS_DIR`` (unless somehow a filesystem root).
    For configured path mappings (``arr_path_mappings``, ``plex_path_mappings``,
    ``path_mappings``), discards any root equal to a filesystem root, containing ``..``, or
    pointing to a non-directory. A folder that is offline right now stays allowed, so its
    exports fail as unreachable and are retried instead of being refused.
    """
    eff_data_dir = data_dir if data_dir is not None else paths.DATA_DIR
    eff_projects_dir = projects_dir if projects_dir is not None else storage.PROJECTS_DIR

    if global_config is None:
        try:
            global_config = storage.load_global_config() or {}
        except Exception:
            global_config = {}

    configured_raw: List[str] = []
    if isinstance(global_config, dict):
        for key in MAPPING_CONFIG_KEYS:
            configured_raw.extend(_mapping_local_paths(global_config.get(key)))

    cache_key = (
        "runtime",
        tuple(configured_raw),
        True,
        str(eff_data_dir) if eff_data_dir else None,
        str(eff_projects_dir) if eff_projects_dir else None,
    )
    cached = _get_cached_roots(cache_key)
    if cached is not None:
        return cached

    base_roots: List[Any] = [eff_data_dir, eff_projects_dir]
    resolved_roots: List[Path] = []
    seen = set()

    for root in base_roots:
        if not root:
            continue
        try:
            r = Path(os.path.realpath(str(root)))
        except OSError:
            continue
        if r == r.parent:
            continue
        key = str(r)
        if key not in seen:
            seen.add(key)
            resolved_roots.append(r)

    for val in configured_raw:
        ok, r, _ = _validate_mapping_root_path(val, allow_symlink=True)
        if not ok:
            continue
        if r is None:
            try:
                r = Path(os.path.realpath(_strip_trailing_seps(val)))
            except OSError:
                continue
        if r == r.parent:
            continue
        key = str(r)
        if key not in seen:
            seen.add(key)
            resolved_roots.append(r)

    _set_cached_roots(cache_key, resolved_roots)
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
    allowed_roots: Optional[List[Path]],
    *,
    must_exist: bool = False,
    expect_dir: bool = False,
) -> Tuple[bool, Optional[Path], str]:
    """Validate that *path_value* is a safe, non-symlink path contained within *allowed_roots*.

    Returns ``(is_valid, resolved_path, reason)``. With ``allowed_roots=None`` (strict mode off)
    only an unusable path is refused, and the path is returned as given.
    """
    if isinstance(path_value, Path):
        path_str = str(path_value)
    elif isinstance(path_value, str):
        path_str = path_value
    else:
        return False, None, "path is not a string"

    if not path_str or not path_str.strip():
        return False, None, "empty path"
    if allowed_roots is None:
        if "\x00" in path_str:
            return False, None, "contains control or NUL characters"
        return True, Path(path_str), ""
    if "\x00" in path_str or "\r" in path_str or "\n" in path_str:
        return False, None, "contains control or NUL characters"
    if has_traversal_segment(path_str):
        return False, None, "contains path traversal segment"
    if is_filesystem_root(path_str):
        return False, None, "points to a filesystem root"

    cleaned = _strip_trailing_seps(path_str)

    try:
        resolved_str = os.path.realpath(cleaned)
        resolved = Path(resolved_str)
        if resolved == resolved.parent:
            return False, None, "resolves to a filesystem root"

        containing_root = _find_containing_root(resolved, allowed_roots)
        if containing_root is None:
            return False, None, "resolves outside allowed roots"

        norm_candidate = os.path.normpath(os.path.abspath(cleaned))
        if os.path.normcase(norm_candidate) != os.path.normcase(resolved_str):
            if os.path.islink(cleaned):
                return False, None, "path is a symlink"
            if _has_symlink_inside_root(norm_candidate, containing_root):
                return False, None, "contains symlink component"

        try:
            st = os.stat(resolved_str)
        except (FileNotFoundError, NotADirectoryError):
            st = None

        if st is None:
            if must_exist:
                return False, None, "path does not exist"
        else:
            is_dir = stat.S_ISDIR(st.st_mode)
            if expect_dir and not is_dir:
                return False, None, "path is not a directory"
            if not expect_dir and is_dir:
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


def resolve_within_roots(
    candidate: Union[str, Path],
    allowed_roots: Optional[List[Path]],
) -> Optional[Path]:
    """Resolve *candidate* (following symlinks); ``None`` when it is outside *allowed_roots*.

    With ``allowed_roots=None`` (strict mode off) the path is returned as given.
    """
    raw = str(candidate)
    if not raw or "\x00" in raw:
        return None
    if allowed_roots is None:
        return Path(raw)
    try:
        # realpath rather than Path.resolve(): no extra Path.stat() calls on slow shares
        resolved = Path(os.path.realpath(raw))
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved if is_path_within_roots(resolved, allowed_roots) else None


def validate_media_path_containment(
    path_str: Any,
    allowed_roots: Optional[List[Path]],
    *,
    field_name: str = "path",
) -> Tuple[Optional[Path], Optional[str]]:
    """Canonicalize *path_str* and verify it stays within *allowed_roots*.

    With ``allowed_roots=None`` (strict mode off) any folder is accepted except Omnisub's own data
    and paths with ``..``, and the path is returned as given. Fails closed when *allowed_roots* is empty. Returns ``(canonical_path, None)``
    on success or ``(None, error_message)`` on rejection.
    """
    if allowed_roots is None:
        if not isinstance(path_str, str) or not path_str.strip() or "\x00" in path_str:
            return None, f"Invalid '{field_name}': must be a non-empty path without null bytes."
        if has_traversal_segment(path_str):
            return None, f"Invalid '{field_name}': must not contain '..'."
        # By name only: resolving would wait on a network share that is offline.
        own_dirs = [Path(d) for d in (storage.PROJECTS_DIR, paths.TRANSLATION_MEMORY_DIR, paths.SUBTITLE_ARCHIVE_DIR)]
        if is_path_within_roots(Path(path_str), own_dirs):
            return None, f"Path '{field_name}' points into Omnisub's own data folder."
        return Path(path_str), None
    if not allowed_roots:
        return (
            None,
            "No media root directories are configured. Configure at least one local "
            "path mapping in Settings (arr_path_mappings, plex_path_mappings, or "
            "path_mappings) before processing webhook paths.",
        )
    if not isinstance(path_str, str) or not path_str.strip() or "\x00" in path_str:
        return None, f"Invalid '{field_name}': must be a non-empty path without null bytes."

    try:
        canonical = Path(os.path.realpath(path_str))
    except (OSError, RuntimeError, ValueError) as exc:
        return None, f"Invalid '{field_name}': could not resolve path ({exc})."

    if not is_path_within_roots(canonical, allowed_roots):
        return (
            None,
            f"Path '{field_name}' resolves outside configured media roots.",
        )
    return canonical, None


def extract_webhook_path_fields(source: str, payload: Dict[str, Any]) -> List[Tuple[str, Any]]:
    """Collect all filesystem path fields present in a Sonarr or Radarr webhook payload."""
    if not isinstance(payload, dict):
        return []

    event_type = payload.get("eventType") or ""
    if event_type == "Test":
        return []

    fields: List[Tuple[str, Any]] = []

    if source == "sonarr":
        series = payload.get("series")
        if isinstance(series, dict) and series.get("path") not in (None, ""):
            fields.append(("series.path", series.get("path")))

        if event_type in ("Download", "EpisodeFileRenamed", "EpisodeFileDelete"):
            ep_file = payload.get("episodeFile")
            if isinstance(ep_file, dict) and ep_file.get("path") not in (None, ""):
                fields.append(("episodeFile.path", ep_file.get("path")))
        elif event_type == "Rename":
            renamed = payload.get("renamedEpisodeFiles")
            if isinstance(renamed, list):
                for idx, entry in enumerate(renamed):
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("path") not in (None, ""):
                        fields.append((f"renamedEpisodeFiles[{idx}].path", entry.get("path")))
                    if entry.get("previousPath") not in (None, ""):
                        fields.append((f"renamedEpisodeFiles[{idx}].previousPath", entry.get("previousPath")))
    elif source == "radarr":
        movie = payload.get("movie")
        if isinstance(movie, dict):
            if movie.get("path") not in (None, ""):
                fields.append(("movie.path", movie.get("path")))
            if movie.get("folderPath") not in (None, ""):
                fields.append(("movie.folderPath", movie.get("folderPath")))

        if event_type in ("Download", "MovieFileRenamed", "MovieFileDelete"):
            movie_file = payload.get("movieFile")
            if isinstance(movie_file, dict) and movie_file.get("path") not in (None, ""):
                fields.append(("movieFile.path", movie_file.get("path")))
        elif event_type == "Rename":
            renamed = payload.get("renamedMovieFiles")
            if isinstance(renamed, list):
                for idx, entry in enumerate(renamed):
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("path") not in (None, ""):
                        fields.append((f"renamedMovieFiles[{idx}].path", entry.get("path")))
                    if entry.get("previousPath") not in (None, ""):
                        fields.append((f"renamedMovieFiles[{idx}].previousPath", entry.get("previousPath")))

    return fields


def validate_webhook_media_paths(
    source: str,
    payload: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
    resolver: Any = None,
) -> Optional[str]:
    """Validate all paths in a webhook payload (containment in the media roots in strict mode).

    Returns ``None`` if all present path fields are acceptable
    (or if no filesystem paths are present for the event), otherwise returns an error message.
    """
    path_fields = extract_webhook_path_fields(source, payload)
    if not path_fields:
        return None

    cfg = config if isinstance(config, dict) else {}
    if resolver is None:
        from integrations.path_resolver import PathResolver
        resolver = PathResolver(cfg.get("arr_path_mappings", []))

    extra_mappings = getattr(resolver, "mappings", None)
    allowed_roots = mapped_roots(cfg, extra_mappings)

    for field_name, raw_path in path_fields:
        if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
            return f"Invalid '{field_name}': must be a non-empty path without null bytes."
        resolved = resolver.resolve(raw_path) if allowed_roots is not None else (
            resolver.map_prefix(raw_path) or raw_path
        )
        _, err = validate_media_path_containment(resolved, allowed_roots, field_name=field_name)
        if err:
            return err

    return None
