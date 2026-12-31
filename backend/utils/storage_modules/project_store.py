"""
Project Metadata, Universe Inheritance, and Hierarchy Resolution.
"""

import json
import logging
import os
import shutil
import threading
import uuid
from pathlib import Path
from typing import List, Dict, Optional, Set, Tuple

from utils.storage_modules.atomic_io import (
    _safe_project_dir,
    ensure_projects_dir,
    _get_projects_dir,
    _get_resolved_projects_dir,
    write_json_atomic as _atomic_write_json,
)
from utils.storage_modules.config_store import load_global_config
import utils.paths as paths

PROJECTS_DIR = paths.PROJECTS_DIR

logger = logging.getLogger(__name__)

_project_locks = {}
_project_locks_lock = threading.Lock()
_DELETING_PREFIX = ".deleting_"


def _get_project_lock(project_name: str) -> threading.RLock:
    """Return a per-project threading.RLock for thread-safe metadata operations.

    Lock order: an episode lock may be held while taking this one, never the other way round. Saving and
    loading an episode read its project, so code holding this lock must not load, save or lock an episode.
    """
    with _project_locks_lock:
        if project_name not in _project_locks:
            _project_locks[project_name] = threading.RLock()
        return _project_locks[project_name]


get_project_lock = _get_project_lock

# The exact prefix load_resolved_project_metadata appends when merging a parent's
# context into a child. Single source of truth so the strip helper can't drift from
# the format above.
_UNIVERSE_CONTEXT_PREFIX = "\n\n--- Universe Context ("


def project_target_languages(proj_meta: Optional[Dict]) -> list:
    """Return the list of target-language NAMES for a project (Plan 15).

    Defaults to ``[target_language]`` so single-language projects are unchanged.
    """
    if not proj_meta:
        return ["English"]
    langs = proj_meta.get("target_languages")
    primary = proj_meta.get("target_language", "English")
    if not langs:
        return [primary]
    # Ensure the primary is included and first.
    ordered = [primary] + [l for l in langs if l and l != primary]
    return list(dict.fromkeys(ordered))


def list_projects() -> List[str]:
    """List all project names in alphabetical order."""
    ensure_projects_dir()
    projects_dir = _get_projects_dir()
    return sorted([
        d.name for d in projects_dir.iterdir()
        if d.is_dir() and not d.name.startswith(_DELETING_PREFIX)
    ])


VALID_PRIORITY_TIERS = {"high", "normal", "low", "ignored"}


def resolve_project_priority(project_meta: Optional[Dict]) -> str:
    """Resolve the effective priority tier ("high", "normal", "low", "ignored") for a project."""
    if not project_meta or not isinstance(project_meta, dict):
        return "normal"
    arr_disabled = bool(project_meta.get("arr_disabled"))
    tp = project_meta.get("translation_priority")
    if tp in VALID_PRIORITY_TIERS:
        if arr_disabled and tp == "normal":
            return "ignored"
        return str(tp)
    if arr_disabled:
        return "ignored"
    return "normal"


def _stored_tier(meta: Dict) -> str:
    tp = str(meta.get("translation_priority") or "").lower().strip()
    return tp if tp in VALID_PRIORITY_TIERS else ""


def _sync_priority_fields(metadata: Dict, previous: Optional[Dict]) -> None:
    """Keep ``translation_priority`` and ``arr_disabled`` in step (disabled == tier "ignored").

    Older code paths flip only ``arr_disabled`` (Sonarr/Radarr sync when a title leaves
    or returns to the library, the on-demand re-enable, the legacy enable/disable
    routes); the priority API sets ``translation_priority``. Whichever of the two the
    caller changed against the stored copy wins. Ignoring remembers the tier it
    replaced (``priority_before_ignore``) so re-enabling restores it, and a tier set to
    "ignored" explicitly is marked ``ignored_by_user`` so sync never re-enables it.
    """
    if not previous:
        tier = resolve_project_priority(metadata)
        if tier != "ignored":
            metadata.pop("ignored_by_user", None)
        metadata["translation_priority"] = tier
        metadata["arr_disabled"] = tier == "ignored"
        return

    prev_tier = resolve_project_priority(previous)
    tier = _stored_tier(metadata)
    disabled = bool(metadata.get("arr_disabled"))
    if tier and tier != prev_tier:                       # an explicit priority choice
        if tier == "ignored":
            metadata["ignored_by_user"] = True
    elif disabled != (prev_tier == "ignored"):           # a path that only flips arr_disabled
        before = metadata.get("priority_before_ignore") or previous.get("priority_before_ignore")
        tier = "ignored" if disabled else (before if before in ("high", "normal", "low") else "normal")
    else:
        tier = prev_tier

    if tier == "ignored":
        if prev_tier != "ignored":
            metadata["priority_before_ignore"] = prev_tier
        elif previous.get("ignored_by_user"):
            metadata.setdefault("ignored_by_user", True)
    else:
        metadata.pop("priority_before_ignore", None)
        metadata.pop("ignored_by_user", None)
    metadata["translation_priority"] = tier
    metadata["arr_disabled"] = tier == "ignored"


def create_project(project_name: str, metadata: Optional[Dict] = None) -> Dict:
    """Create a new project with default or custom metadata.
    
    Args:
        project_name: Name of the project (becomes directory name)
        metadata: Optional initial metadata
        
    Returns:
        Complete project metadata
    """
    ensure_projects_dir()
    project_dir = _safe_project_dir(project_name)
    project_dir.mkdir(exist_ok=True)
    (project_dir / "episodes").mkdir(exist_ok=True)
    
    global_config = load_global_config()
    # Only what a project decides for itself. Models and everything else are left out on purpose: an empty setting
    # follows Settings (config_store.get_project_setting), so changing a default there reaches every project.
    default_settings = {
        "inherit_glossary": True,
        "inherit_context": True,
        "inherit_characters": True,
        "inherit_tm": True,
    }
    
    default_metadata = {
        "show_name": project_name,
        "target_language": global_config.get("default_target_language", "English"),
        "glossary": {"terms": []},
        "context_guide": "",
        "parent_project": None,
        "type": "show",
        "translation_priority": "normal",
        "arr_disabled": False,
        "settings": default_settings,
    }
    
    if metadata:
        passed_settings = metadata.get("settings")
        default_metadata.update(metadata)
        if passed_settings and isinstance(passed_settings, dict):
            merged_settings = dict(default_settings)
            merged_settings.update(passed_settings)
            default_metadata["settings"] = merged_settings
    
    save_project_metadata(project_name, default_metadata)
    return default_metadata


def load_project_metadata(project_name: str) -> Optional[Dict]:
    """Load project metadata from JSON file."""
    project_file = _safe_project_dir(project_name) / "project.json"
    with _get_project_lock(project_name):
        if not project_file.exists():
            return None
        with open(project_file, 'r', encoding='utf-8') as f:
            return json.load(f)


def load_resolved_project_metadata(project_name: str, _seen: Optional[set] = None) -> Dict:
    """Loads child project metadata merged with parent project glossary/context if configured."""
    meta = load_project_metadata(project_name)
    if not meta:
        return {}

    # Cycle guard: a self-parent or a parent loop (A→B→A) would otherwise recurse
    # forever. Once we revisit a project, stop inheriting and treat it as a root.
    if _seen is None:
        _seen = set()
    parent_name = meta.get("parent_project")
    if parent_name and parent_name in _seen:
        parent_name = None
    _seen.add(project_name)

    if not parent_name:
        # For non-child projects, mark terms as not inherited
        if "glossary" in meta and "terms" in meta["glossary"]:
            for term in meta["glossary"]["terms"]:
                if "inherited" not in term:
                    term["inherited"] = False
        return meta

    parent_meta = load_resolved_project_metadata(parent_name, _seen)
    if not parent_meta:
        if "glossary" in meta and "terms" in meta["glossary"]:
            for term in meta["glossary"]["terms"]:
                if "inherited" not in term:
                    term["inherited"] = False
        return meta
        
    settings = meta.get("settings", {})
    inherit_glossary = settings.get("inherit_glossary", True)
    inherit_context = settings.get("inherit_context", True)
    
    # Merge glossary: child terms override parent terms (case-insensitive term match)
    suppressed_terms = {t.lower().strip() for t in meta.get("suppressed_terms", []) if t}
    if inherit_glossary:
        parent_glossary = parent_meta.get("glossary", {})
        parent_terms = parent_glossary.get("terms", [])
        parent_term_map = {t.get("term", "").lower().strip(): t for t in parent_terms if t.get("term")}
        
        child_glossary = meta.get("glossary", {})
        child_terms = child_glossary.get("terms", [])
        child_term_map = {t.get("term", "").lower().strip(): t for t in child_terms if t.get("term")}
        
        merged_terms = []
        for pt in parent_terms:
            term_name = pt.get("term", "")
            if not term_name:
                continue
            term_lower = term_name.lower().strip()
            if term_lower in suppressed_terms:
                continue
            if term_lower in child_term_map:
                continue
            pt_copy = dict(pt)
            pt_copy["inherited"] = True
            pt_copy["is_override"] = False
            pt_copy["upstream_modified"] = False
            if "inherited_from" not in pt_copy:
                pt_copy["inherited_from"] = parent_name
            merged_terms.append(pt_copy)
            
        for ct in child_terms:
            ct_copy = dict(ct)
            ct_copy["inherited"] = False
            term_lower = ct.get("term", "").lower().strip()
            if term_lower in parent_term_map:
                ct_copy["is_override"] = True
                ct_copy["inherited_from"] = parent_name
                parent_def = parent_term_map[term_lower]
                ct_copy["parent_term"] = dict(parent_def)
                is_diff = (
                    parent_def.get("translation", "") != ct.get("translation", "") or
                    parent_def.get("type", "") != ct.get("type", "") or
                    parent_def.get("gender", "") != ct.get("gender", "") or
                    parent_def.get("description", "") != ct.get("description", "") or
                    parent_def.get("keep_original", False) != ct.get("keep_original", False)
                )
                ct_copy["upstream_modified"] = is_diff
            else:
                ct_copy["is_override"] = False
                ct_copy["upstream_modified"] = False
            merged_terms.append(ct_copy)
            
        meta["glossary"] = {"terms": merged_terms}
    else:
        # If not inheriting, mark child terms as not inherited
        if "glossary" in meta and "terms" in meta["glossary"]:
            for term in meta["glossary"]["terms"]:
                term["inherited"] = False
                term["is_override"] = False
                term["upstream_modified"] = False
        
    if inherit_context:
        parent_context = parent_meta.get("context_guide", "")
        child_context = meta.get("context_guide", "")
        if parent_context:
            if child_context:
                meta["context_guide"] = f"{child_context}{_UNIVERSE_CONTEXT_PREFIX}{parent_name}) ---\n{parent_context}"
            else:
                meta["context_guide"] = parent_context

    return meta


def load_effective_project_metadata(project_name: str) -> Dict:
    """What translating, recovering or checking a project works with: its metadata with the parent's glossary
    and context merged in, or its own when that cannot be resolved (``{}`` for an unknown project).

    Read only: never save the result, or the inherited terms end up in the child's ``project.json``. Changes go
    through ``load_project_metadata``.
    """
    from utils import storage

    if storage.load_project_metadata is not load_project_metadata:   # replaced (by a test): that one is the source
        return storage.load_project_metadata(project_name) or {}
    return storage.load_resolved_project_metadata(project_name) or storage.load_project_metadata(project_name) or {}


def strip_inherited_context(context_guide: Optional[str]) -> str:
    """Remove the appended parent 'Universe Context' block(s) added at resolve time,
    leaving only the child's own context. Idempotent; self-heals compounded data."""
    if not context_guide:
        return context_guide or ""
    idx = context_guide.find(_UNIVERSE_CONTEXT_PREFIX)
    return context_guide[:idx].rstrip() if idx != -1 else context_guide


def _scan_disk_project_dirs(root: Path) -> Dict[str, str]:
    """Return mapping of project directory name -> path under root."""
    root.mkdir(parents=True, exist_ok=True)
    disk_dirs: Dict[str, str] = {}
    with os.scandir(root) as it:
        for entry in it:
            if entry.is_dir() and not entry.name.startswith(_DELETING_PREFIX):
                disk_dirs[entry.name] = entry.path
    return disk_dirs


def _is_projects_index_complete(disk_dirs: Dict[str, str], indexed_names: Optional[Set[str]]) -> bool:
    """Validate that SQLite projects_index matches the project.json directories on disk."""
    if indexed_names is None:
        return False
    if not disk_dirs and not indexed_names:
        return True
    if indexed_names:
        missing_on_disk = indexed_names - disk_dirs.keys()
        extra_on_disk = disk_dirs.keys() - indexed_names
        missing_in_index = [
            n for n in extra_on_disk
            if os.path.exists(os.path.join(disk_dirs[n], "project.json"))
        ]
        return not missing_on_disk and not missing_in_index
    return not any(
        os.path.exists(os.path.join(p, "project.json"))
        for p in disk_dirs.values()
    )


def _load_all_projects_and_backfill(
    projects_root: str, disk_dirs: Dict[str, str]
) -> List[Tuple[str, Dict]]:
    """Load all project.json files under disk_dirs once and backfill projects_index (best-effort)."""
    loaded: List[Tuple[str, Dict]] = []
    project_rows: List[Tuple] = []
    for p_name in sorted(disk_dirs.keys()):
        try:
            meta = load_project_metadata(p_name)
        except Exception:
            meta = None
        if not meta:
            continue
        loaded.append((p_name, meta))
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

    return loaded


def list_direct_child_projects(project_name: str) -> List[str]:
    """Return alphabetically sorted names of projects whose parent_project is project_name.

    Reads from SQLite projects_index when complete and falls back to disk (with backfill)
    if rows are missing, stale, or SQLite fails.
    """
    root = _get_resolved_projects_dir()
    projects_root = str(root)
    disk_dirs = _scan_disk_project_dirs(root)

    indexed_names: Optional[Set[str]] = None
    try:
        from utils import metadata_index
        indexed_names = metadata_index.list_project_names_index(projects_root)
    except Exception:
        indexed_names = None

    if _is_projects_index_complete(disk_dirs, indexed_names):
        try:
            from utils import metadata_index
            children = metadata_index.list_direct_children(projects_root, project_name)
            if children is not None:
                return [c for c in children if c != project_name]
        except Exception:
            pass

    loaded = _load_all_projects_and_backfill(projects_root, disk_dirs)
    return [
        p_name
        for p_name, meta in loaded
        if p_name != project_name and meta.get("parent_project") == project_name
    ]


def get_descendant_projects(project_name: str) -> List[str]:
    """Find all projects that directly or indirectly inherit from project_name.

    Returns deduplicated descendant names in pre-order traversal order and stops
    safely if corrupted metadata creates a parent cycle.
    """
    root = _get_resolved_projects_dir()
    projects_root = str(root)
    disk_dirs = _scan_disk_project_dirs(root)

    indexed_names: Optional[Set[str]] = None
    try:
        from utils import metadata_index
        indexed_names = metadata_index.list_project_names_index(projects_root)
    except Exception:
        indexed_names = None

    if _is_projects_index_complete(disk_dirs, indexed_names):
        try:
            from utils import metadata_index
            descendants = metadata_index.list_descendant_projects(projects_root, project_name)
            if descendants is not None:
                return descendants
        except Exception:
            pass

    loaded = _load_all_projects_and_backfill(projects_root, disk_dirs)
    children_map: Dict[str, List[str]] = {}
    for p_name, meta in loaded:
        parent = meta.get("parent_project")
        if parent and parent != p_name:
            children_map.setdefault(parent, []).append(p_name)

    visited: Set[str] = {project_name}
    descendants: List[str] = []

    def _walk(current: str) -> None:
        for child in children_map.get(current, ()):
            if child in visited:
                continue
            visited.add(child)
            descendants.append(child)
            _walk(child)

    _walk(project_name)
    return descendants


def list_playback_project_candidates(require_provider_fields: bool = False) -> List[Dict]:
    """Return lightweight project candidate dicts for playback webhook matching.

    Reads from SQLite projects_index when complete and falls back to disk (with backfill)
    if rows are missing, provider columns are unpopulated, or SQLite fails.
    """
    root = _get_resolved_projects_dir()
    projects_root = str(root)
    disk_dirs = _scan_disk_project_dirs(root)

    rows: Optional[List[Dict]] = None
    try:
        from utils import metadata_index
        rows = metadata_index.list_playback_candidates(projects_root)
    except Exception:
        rows = None

    if rows is not None:
        indexed_names = {r["name"] for r in rows}
        if _is_projects_index_complete(disk_dirs, indexed_names):
            provider_populated = (
                not require_provider_fields
                or not rows
                or any(
                    r.get("arr_tvdb_id")
                    or r.get("arr_tmdb_id")
                    or r.get("arr_imdb_id")
                    or r.get("arr_year") is not None
                    for r in rows
                )
            )
            if provider_populated:
                return rows

    loaded = _load_all_projects_and_backfill(projects_root, disk_dirs)
    return [
        {
            "name": p_name,
            "show_name": meta.get("show_name"),
            "type": meta.get("type"),
            "arr_media_type": meta.get("arr_media_type"),
            "arr_tvdb_id": meta.get("arr_tvdb_id"),
            "arr_tmdb_id": meta.get("arr_tmdb_id"),
            "arr_imdb_id": meta.get("arr_imdb_id"),
            "arr_year": meta.get("arr_year"),
        }
        for p_name, meta in loaded
    ]


def find_project_by_radarr_id(radarr_id) -> Optional[str]:
    """Find the project name linked to radarr_id via SQLite projects_index.

    On an indexed hit, confirms the matched directory still has project.json on disk.
    On a miss, verifies index completeness and migration freshness, falling back to
    a disk scan + backfill if rows are missing, stale, or SQLite fails.
    """
    if radarr_id is None or isinstance(radarr_id, bool):
        return None
    target = str(radarr_id).strip()
    if not target:
        return None

    root = _get_resolved_projects_dir()
    projects_root = str(root)

    matched: Optional[str] = None
    lookup_failed = False
    try:
        from utils import metadata_index
        matched = metadata_index.find_project_by_radarr_id(projects_root, target)
    except Exception:
        lookup_failed = True

    if not lookup_failed and matched:
        try:
            if (_safe_project_dir(matched, resolved_root=root) / "project.json").exists():
                return matched
        except Exception:
            pass

    disk_dirs = _scan_disk_project_dirs(root)
    if not lookup_failed and not matched:
        indexed_names: Optional[Set[str]] = None
        radarr_stale = True
        try:
            from utils import metadata_index
            indexed_names = metadata_index.list_project_names_index(projects_root)
            radarr_stale = metadata_index.is_radarr_index_stale(projects_root)
        except Exception:
            indexed_names = None
            radarr_stale = True

        if not radarr_stale and _is_projects_index_complete(disk_dirs, indexed_names):
            return None

    loaded = _load_all_projects_and_backfill(projects_root, disk_dirs)
    for p_name, meta in loaded:
        rid = meta.get("arr_radarr_id")
        if rid is not None and not isinstance(rid, bool) and str(rid).strip() == target:
            return p_name
    return None


def save_project_metadata(project_name: str, metadata: Dict) -> None:
    """Save project metadata to JSON file under project lock atomically."""
    from utils.storage_modules.stats_and_index import (
        invalidate_project_disabled_cache,
        update_library_cache_for_project,
    )

    resolved_root = _get_resolved_projects_dir()
    projects_root = str(resolved_root)
    metadata_path = _safe_project_dir(project_name, resolved_root=resolved_root) / "project.json"
    with _get_project_lock(project_name):
        try:
            previous = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.exists() else None
        except (OSError, ValueError):
            previous = None
        was_disabled = bool((previous or {}).get("arr_disabled"))
        _sync_priority_fields(metadata, previous)
        _atomic_write_json(metadata_path, metadata)
        invalidate_project_disabled_cache(metadata_path)

    try:
        from utils import metadata_index
        metadata_index.upsert_project(projects_root, project_name, metadata)
        if previous is None or bool(metadata.get("arr_disabled")) != was_disabled:
            metadata_index.set_project_disabled(project_name, bool(metadata.get("arr_disabled")))
    except Exception:
        pass

    update_library_cache_for_project(project_name, metadata, projects_root=projects_root)
    try:
        from utils.project_scan_cache import invalidate_project_scan_cache
        invalidate_project_scan_cache(project_name, projects_root=projects_root)
    except Exception:
        pass
    try:
        from services.universe import invalidate_overview_cache
        invalidate_overview_cache(
            [project_name, (previous or {}).get("parent_project"), metadata.get("parent_project")],
            projects_root=projects_root,
        )
    except Exception:
        pass


def update_project_metadata(project_name: str, updates: Dict) -> Optional[Dict]:
    """Atomically merge updates into existing project metadata under project lock.

    Reads the current ``project.json`` once under the per-project lock, merges
    ``updates`` on top so concurrent edits to unrelated fields (glossary,
    settings, priority, etc.) are preserved, syncs priority fields, and writes
    atomically. Returns the updated metadata dict, or ``None`` if ``project.json``
    does not exist on disk.
    """
    from utils.storage_modules.stats_and_index import update_library_cache_for_project

    resolved_root = _get_resolved_projects_dir()
    projects_root = str(resolved_root)
    metadata_path = _safe_project_dir(project_name, resolved_root=resolved_root) / "project.json"
    with _get_project_lock(project_name):
        if not metadata_path.exists():
            return None
        try:
            previous = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(previous, dict):
            return None
        was_disabled = bool(previous.get("arr_disabled"))
        metadata = dict(previous)
        if updates:
            metadata.update(updates)
        _sync_priority_fields(metadata, previous)
        if metadata == previous:
            return previous
        _atomic_write_json(metadata_path, metadata)

    try:
        from utils import metadata_index
        metadata_index.upsert_project(projects_root, project_name, metadata)
        if bool(metadata.get("arr_disabled")) != was_disabled:
            metadata_index.set_project_disabled(project_name, bool(metadata.get("arr_disabled")))
    except Exception:
        pass

    update_library_cache_for_project(project_name, metadata, projects_root=projects_root)
    try:
        from utils.project_scan_cache import invalidate_project_scan_cache
        invalidate_project_scan_cache(project_name, projects_root=projects_root)
    except Exception:
        pass
    try:
        from services.universe import invalidate_overview_cache
        invalidate_overview_cache(
            [project_name, previous.get("parent_project"), metadata.get("parent_project")],
            projects_root=projects_root,
        )
    except Exception:
        pass
    return metadata


def delete_project(project_name: str) -> bool:
    """Delete a project and all its data. Safely unlinks any child projects pointing to it.

    Acquires ``_get_project_lock(project_name)`` and atomically renames the project directory
    to a hidden tombstone sibling (``.deleting_<name>_<uuid>``) before calling ``shutil.rmtree``
    so concurrent readers and writers never observe a half-deleted directory. Falls back to
    direct ``shutil.rmtree`` under the project lock if rename fails across mounts/permissions.
    """
    from utils.storage_modules.stats_and_index import (
        invalidate_project_disabled_cache,
        invalidate_project_line_frequencies_cache,
        remove_project_from_library_cache,
    )
    from utils.storage_modules.episode_store import (
        _invalidate_episodes_list_cache,
        _invalidate_episode_metadata_cache_for_project,
    )

    # Decouple any children referencing this project as their parent before acquiring
    # this project's lock (avoids holding two project locks simultaneously).
    for p in list_direct_child_projects(project_name):
        if p == project_name:
            continue
        try:
            meta = load_project_metadata(p)
            if meta and meta.get("parent_project") == project_name:
                meta["parent_project"] = None
                save_project_metadata(p, meta)
        except Exception:
            pass

    resolved_root = _get_resolved_projects_dir()
    projects_root = str(resolved_root)
    project_dir = _safe_project_dir(project_name, resolved_root=resolved_root)
    tombstone: Optional[Path] = None

    with _get_project_lock(project_name):
        if not project_dir.exists():
            return False

        candidate = project_dir.parent / f"{_DELETING_PREFIX}{project_dir.name}_{uuid.uuid4().hex}"
        try:
            os.rename(project_dir, candidate)
            tombstone = candidate
        except OSError:
            # Cross-mount or permission restriction: fall back to direct removal while
            # still holding the project lock so concurrent callers do not see partial state.
            shutil.rmtree(project_dir)

        _invalidate_episodes_list_cache(project_name)
        _invalidate_episode_metadata_cache_for_project(project_name)
        invalidate_project_disabled_cache(project_dir / "project.json")

    if tombstone is not None:
        # Remove project.json first so any external directory scan immediately ignores
        # the tombstone while recursive deletion runs.
        try:
            (tombstone / "project.json").unlink(missing_ok=True)
        except OSError:
            pass
        shutil.rmtree(tombstone)

    try:
        from utils import metadata_index
        metadata_index.remove_project(project_name, projects_root=projects_root)
    except Exception:
        pass
    invalidate_project_line_frequencies_cache(project_name, projects_root=projects_root)
    try:
        from utils.project_scan_cache import invalidate_project_scan_cache
        invalidate_project_scan_cache(project_name, projects_root=projects_root)
    except Exception:
        pass
    remove_project_from_library_cache(project_name, projects_root=projects_root)
    try:
        from services.universe import invalidate_overview_cache
        invalidate_overview_cache([project_name], projects_root=projects_root)
    except Exception:
        pass
    return True


try:
    import sys
    if "utils.storage" in sys.modules:
        setattr(sys.modules["utils.storage"], "resolve_project_priority", resolve_project_priority)
except Exception:
    pass
