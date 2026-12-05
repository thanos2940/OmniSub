"""The ``.omnisub-skip`` marker file: media in a folder that holds one (or whose season or show folder does) is left
alone by every automatic path (the Autopilot, playback-triggered work, "Translate all missing"). It complements the
``omnisub-skip`` Sonarr tag and also works for movies and folders that are not in Sonarr."""
from pathlib import Path
from typing import Optional

MARKER = ".omnisub-skip"
LEVELS = 3   # the video's folder, its season folder, its show folder


def marked_folder(media_path: Optional[str]) -> Optional[str]:
    """The folder whose marker applies to ``media_path`` (a video file or its folder), or None."""
    if not media_path:
        return None
    try:
        p = Path(str(media_path))
        folder = p if p.is_dir() else p.parent
        for _ in range(LEVELS):
            if (folder / MARKER).exists():
                return str(folder)
            if folder.parent == folder:
                break
            folder = folder.parent
    except OSError:
        return None
    return None


def is_skipped(media_path: Optional[str]) -> bool:
    return marked_folder(media_path) is not None


def episode_skipped(ep_meta: Optional[dict]) -> bool:
    """For an episode's stored metadata: is its video under a marked folder?"""
    meta = ep_meta or {}
    return is_skipped(meta.get("arr_media_path") or meta.get("media_path") or meta.get("video_path"))
