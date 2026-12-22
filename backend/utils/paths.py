"""Single source of truth for where Omnisub's mutable state lives on disk.

Defaults to the backend root (unchanged dev/test behavior). Set OMNISUB_DATA_DIR
(the Dockerfile does this — see docs/PLAN_docker_deployment.md) to relocate
everything under one directory so a single volume mount survives image rebuilds.
"""
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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

_MEDIA_MAPPING_KEYS = ("arr_path_mappings", "plex_path_mappings", "path_mappings")
_LOCAL_ROOT_KEYS = ("local", "local_path")


def configured_media_roots(
    global_config: Optional[Dict[str, Any]] = None,
    *,
    include_app_dirs: bool = False,
    extra_mappings: Optional[List[Dict[str, Any]]] = None,
) -> List[Path]:
    """Return deduplicated, canonicalized local media root directories.

    Collects local roots from ``arr_path_mappings``, ``plex_path_mappings``, and
    ``path_mappings`` (plus any *extra_mappings*). ``DATA_DIR`` and
    ``PROJECTS_DIR`` are excluded by default so external webhook inputs cannot
    target OmniSub internal state; pass ``include_app_dirs=True`` only for
    internal operations such as episode subtitle deletion.
    """
    raw_roots: List[Any] = []
    if include_app_dirs:
        from utils import storage
        raw_roots.extend([DATA_DIR, storage.PROJECTS_DIR])

    if global_config is None:
        try:
            from utils import storage
            global_config = storage.load_global_config() or {}
        except Exception:
            global_config = {}

    if isinstance(global_config, dict):
        for key in _MEDIA_MAPPING_KEYS:
            mappings = global_config.get(key)
            if isinstance(mappings, list):
                for mapping in mappings:
                    if isinstance(mapping, dict):
                        for lk in _LOCAL_ROOT_KEYS:
                            val = mapping.get(lk)
                            if isinstance(val, str) and val.strip():
                                raw_roots.append(val.strip())

    if isinstance(extra_mappings, list):
        for mapping in extra_mappings:
            if isinstance(mapping, dict):
                for lk in _LOCAL_ROOT_KEYS:
                    val = mapping.get(lk)
                    if isinstance(val, str) and val.strip():
                        raw_roots.append(val.strip())

    resolved_roots: List[Path] = []
    seen = set()
    for root in raw_roots:
        if not root:
            continue
        try:
            r = Path(root).resolve(strict=False)
        except OSError:
            continue
        key = str(r)
        if key not in seen:
            seen.add(key)
            resolved_roots.append(r)
    return resolved_roots


def is_path_within_roots(resolved_path: Path, allowed_roots: List[Path]) -> bool:
    """Return True iff *resolved_path* is inside at least one root in *allowed_roots*."""
    for root in allowed_roots:
        try:
            if resolved_path.is_relative_to(root):
                return True
        except (ValueError, OSError):
            continue
    return False


def validate_media_path_containment(
    path_str: Any,
    allowed_roots: List[Path],
    *,
    field_name: str = "path",
) -> Tuple[Optional[Path], Optional[str]]:
    """Canonicalize *path_str* and verify it stays within *allowed_roots*.

    Fails closed when *allowed_roots* is empty. Returns ``(canonical_path, None)``
    on success or ``(None, error_message)`` on rejection.
    """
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
        canonical = Path(path_str).resolve(strict=False)
    except OSError as exc:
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
    """Resolve and validate canonical media-root containment for all paths in a webhook payload.

    Returns ``None`` if all present path fields resolve inside configured media roots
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
    allowed_roots = configured_media_roots(
        cfg,
        include_app_dirs=False,
        extra_mappings=extra_mappings,
    )

    for field_name, raw_path in path_fields:
        if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
            return f"Invalid '{field_name}': must be a non-empty path without null bytes."
        resolved = resolver.resolve(raw_path)
        _, err = validate_media_path_containment(resolved, allowed_roots, field_name=field_name)
        if err:
            return err

    return None

