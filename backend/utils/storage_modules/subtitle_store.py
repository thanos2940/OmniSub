"""
Original Subtitle File Storage (SRT, ASS, SSA).
"""

import logging
from typing import Iterable, Optional, Set, Tuple

from utils.storage_modules.atomic_io import (
    _get_resolved_projects_dir,
    _safe_episode_dir,
    _safe_project_dir,
    safe_name,
)

logger = logging.getLogger(__name__)


def save_original_subtitle(
    project_name: str,
    episode_name: str,
    content: str,
    filename: Optional[str] = None,
    update_stats: bool = True,
    write_metadata: bool = True,
) -> str:
    """Save the original subtitle using its true original file extension (e.g. original.ass).
    
    Check for its presence under any valid extension (.srt, .ass, .ssa),
    and optionally save the format mapping in metadata (using original_extension and original_format keys).
    Returns the detected extension (``srt``, ``ass``, or ``ssa``).
    """
    from utils.storage_modules.episode_store import load_episode_metadata, save_episode_metadata

    ep_dir = _safe_episode_dir(project_name, episode_name)
    ep_dir.mkdir(parents=True, exist_ok=True)

    ext = "srt"
    if filename:
        lower_fn = filename.lower()
        if lower_fn.endswith(".srt"):
            ext = "srt"
        elif lower_fn.endswith(".ass"):
            ext = "ass"
        elif lower_fn.endswith(".ssa"):
            ext = "ssa"
        else:
            from utils.subtitle_io import detect_format
            ext = detect_format(content=content)
    else:
        # Content sniffing wins over any original.<ext> already on disk: re-saving
        # different content (e.g. an SRT-reconstructed source over a former .ass)
        # must land in the file matching the new content, not inherit the stale one.
        from utils.subtitle_io import detect_format
        ext = detect_format(content=content)

    from utils.storage_modules.atomic_io import write_text_atomic
    write_text_atomic(ep_dir / f"original.{ext}", content, encoding='utf-8')

    # Clean up other extensions
    for possible_ext in ["srt", "ass", "ssa"]:
        if possible_ext != ext:
            try:
                (ep_dir / f"original.{possible_ext}").unlink(missing_ok=True)
            except Exception:
                pass

    if write_metadata:
        # Save the format mapping in metadata
        meta = load_episode_metadata(project_name, episode_name) or {}
        meta["original_extension"] = ext
        meta["original_format"] = "ass" if ext in ["ass", "ssa"] else "srt"
        save_episode_metadata(project_name, episode_name, meta, update_stats=update_stats)

    return ext


def save_original_srt(
    project_name: str,
    episode_name: str,
    content: str,
    filename: Optional[str] = None,
    update_stats: bool = True,
    write_metadata: bool = True,
) -> str:
    """Save original SRT file content (delegates to generalized helper)."""
    return save_original_subtitle(
        project_name,
        episode_name,
        content,
        filename=filename,
        update_stats=update_stats,
        write_metadata=write_metadata,
    )


def load_original_subtitle(project_name: str, episode_name: str) -> Tuple[Optional[str], Optional[str]]:
    """Load original subtitle file content and its extension, returning (content, extension)."""
    from utils.storage_modules.episode_store import load_episode_metadata

    meta = load_episode_metadata(project_name, episode_name)
    ext = None
    if meta:
        ext = meta.get("original_extension")

    ep_dir = _safe_episode_dir(project_name, episode_name)

    if ext in ["srt", "ass", "ssa"]:
        subtitle_file = ep_dir / f"original.{ext}"
        if subtitle_file.exists():
            with open(subtitle_file, 'r', encoding='utf-8') as f:
                return f.read(), ext

    # Fall back to checking files on disk
    for possible_ext in ["srt", "ass", "ssa"]:
        subtitle_file = ep_dir / f"original.{possible_ext}"
        if subtitle_file.exists():
            with open(subtitle_file, 'r', encoding='utf-8') as f:
                return f.read(), possible_ext

    return None, None


def load_original_srt(project_name: str, episode_name: str) -> Optional[str]:
    """Load original subtitle file content (supporting srt, ass, ssa)."""
    content, _ = load_original_subtitle(project_name, episode_name)
    return content


def original_subtitle_exists(project_name: str, episode_name: str) -> bool:
    """Check if an original subtitle file exists with any valid extension (srt, ass, ssa)."""
    from utils.storage_modules.episode_store import load_episode_metadata

    ep_dir = _safe_episode_dir(project_name, episode_name)
    # Check metadata first
    meta = load_episode_metadata(project_name, episode_name)
    if meta:
        ext = meta.get("original_extension")
        if ext in ["srt", "ass", "ssa"] and (ep_dir / f"original.{ext}").exists():
            return True

    # Fallback to checking disk
    for possible_ext in ["srt", "ass", "ssa"]:
        if (ep_dir / f"original.{possible_ext}").exists():
            return True
    return False


def missing_original_subtitles(project_name: str, episode_names: Iterable[str]) -> Set[str]:
    """Return the subset of ``episode_names`` that do not have an ``original.{srt,ass,ssa}`` file.

    Checks all candidate episode directories directly on disk in a single pass without
    invoking ``load_episode_metadata`` per episode.
    """
    names = list(episode_names)
    if not names:
        return set()
    root = _get_resolved_projects_dir()
    proj_dir = _safe_project_dir(project_name, resolved_root=root)
    episodes_root = proj_dir / "episodes"
    if not episodes_root.is_dir():
        for ep_name in names:
            safe_name(ep_name)
        return set(names)
    missing: Set[str] = set()
    for ep_name in names:
        ep_dir = episodes_root / safe_name(ep_name)
        if ep_dir.is_symlink():
            resolved = ep_dir.resolve()
            if not resolved.is_relative_to(root):
                raise ValueError(f"Path escapes projects directory: {ep_name!r}")
            ep_dir = resolved
        if not (
            (ep_dir / "original.srt").exists()
            or (ep_dir / "original.ass").exists()
            or (ep_dir / "original.ssa").exists()
        ):
            missing.add(ep_name)
    return missing


def target_subtitle_exists(project_name: str, episode_name: str, lang_code: Optional[str] = None) -> bool:
    """Check if target subtitle exists in storage or on disk for this episode (Plan BE-P1-06)."""
    from utils.storage_modules.episode_store import load_episode_metadata, episode_has_target
    import json

    ep_dir = _safe_episode_dir(project_name, episode_name)
    meta = load_episode_metadata(project_name, episode_name)
    if episode_has_target(meta, lang_code=lang_code):
        return True
    if meta and (meta.get("translated") or meta.get("translation_status") == "completed" or meta.get("arr_has_target")):
        return True

    # Check disk inside episode folder
    target_files = ["target.srt", "target.ass", "target.ssa"]
    if lang_code:
        target_files.extend([f"target.{lang_code}.srt", f"target.{lang_code}.ass", f"target.{lang_code}.ssa"])
    for tf in target_files:
        if (ep_dir / tf).exists():
            return True

    # Check if data.json has translated cues (fast text probe first before full JSON parse)
    data_file = ep_dir / "data.json"
    if data_file.exists():
        try:
            with open(data_file, "r", encoding="utf-8") as f:
                content = f.read(65536)
                if '"translated": "' in content or '"translations": {' in content:
                    f.seek(0)
                    d = json.load(f)
                    if any(line.get("translated") for line in d.get("data", [])):
                        return True
        except Exception:
            pass
    return False
