"""The ``.omnisub-skip`` marker file: media in a folder that holds one (or whose season or show folder does) is left
alone by every automatic path (the Autopilot, playback-triggered work, "Translate all missing"). It complements the
``omnisub-skip`` Sonarr tag and also works for movies and folders that are not in Sonarr."""
from pathlib import Path
from typing import Dict, Optional

MARKER = ".omnisub-skip"
LEVELS = 3   # the video's folder, its season folder, its show folder

# Known media/subtitle file suffixes so batch checks can skip p.is_dir() stat calls
# on every video file while still supporting directory paths passed directly.
_FILE_SUFFIXES = frozenset({
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".wmv", ".ts", ".m2ts",
    ".webm", ".flv", ".mpg", ".mpeg", ".ogm", ".ogv", ".vob",
    ".srt", ".ass", ".ssa", ".vtt", ".sub",
})


def marked_folder(
    media_path: Optional[str],
    cache: Optional[Dict[str, bool]] = None,
) -> Optional[str]:
    """The folder whose marker applies to ``media_path`` (a video file or its folder), or None.

    When ``cache`` is provided (a per-batch ``dict[str, bool]``), directory marker lookups
    are memoized by folder path for the duration of that batch so repeated checks in the
    same season/show folder avoid redundant filesystem stats.
    """
    if not media_path:
        return None
    try:
        p = Path(str(media_path))
        if p.suffix.lower() in _FILE_SUFFIXES:
            folder = p.parent
        else:
            folder = p if p.is_dir() else p.parent
        for _ in range(LEVELS):
            folder_key = str(folder)
            if cache is not None:
                has_marker = cache.get(folder_key)
                if has_marker is None:
                    has_marker = (folder / MARKER).exists()
                    cache[folder_key] = has_marker
            else:
                has_marker = (folder / MARKER).exists()
            if has_marker:
                return folder_key
            if folder.parent == folder:
                break
            folder = folder.parent
    except OSError:
        return None
    return None


def is_skipped(
    media_path: Optional[str],
    cache: Optional[Dict[str, bool]] = None,
) -> bool:
    return marked_folder(media_path, cache=cache) is not None


def episode_skipped(
    ep_meta: Optional[dict],
    cache: Optional[Dict[str, bool]] = None,
) -> bool:
    """For an episode's stored metadata: is its video under a marked folder?"""
    meta = ep_meta or {}
    return is_skipped(
        meta.get("arr_media_path") or meta.get("media_path") or meta.get("video_path"),
        cache=cache,
    )
