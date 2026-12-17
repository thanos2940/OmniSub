"""Shared executable path validation for external CLI tools.

Centralizes resolved-path, target-name, and DATA_DIR boundary checks for
configured external binaries (SubtitleEdit, ffmpeg/ffprobe, alass) across:
  - Settings validation (``routers/settings.py``)
  - Migration bundle config sanitization (``services/backup_service.py``)
  - Runtime tool resolution (``integrations/embedded_subs.py``,
    ``utils/subtitle_fixer.py``, ``services/subtitle_timing.py``)
"""

import sys
from pathlib import Path
from typing import Optional, Tuple, Union

from utils import paths


def _candidate_names(base: str) -> Tuple[str, str]:
    """Return platform-preferred candidate filenames for a binary."""
    if sys.platform == "win32":
        return (f"{base}.exe", base)
    return (base, f"{base}.exe")


def _excluded_data_dirs(data_dir: Optional[Path] = None) -> Tuple[Path, ...]:
    """Return resolved DATA_DIR boundaries that configured executables must not reside in."""
    live = paths.DATA_DIR.resolve()
    if data_dir is None:
        return (live,)
    custom = Path(data_dir).resolve()
    if custom == live:
        return (live,)
    return (custom, live)


def _check_not_in_data_dir(resolved: Path, label: str, data_dir: Optional[Path] = None) -> None:
    for boundary in _excluded_data_dirs(data_dir):
        if resolved.is_relative_to(boundary):
            raise ValueError(
                f"{label} must not point inside OmniSub's data directory: {resolved}"
            )


def validate_executable_file(
    path: Union[str, Path],
    *,
    expected_prefix: str,
    required_suffix: Optional[str] = None,
    label: str = "executable",
    data_dir: Optional[Path] = None,
) -> Path:
    """Validate an absolute executable path, resolving symlinks and enforcing DATA_DIR exclusion.

    Allows legitimate packaged symlinks (such as ``ffmpeg -> ffmpeg-7.0`` or
    ``alass -> alass-cli``) by checking that the resolved target is a regular file
    whose stem starts with ``expected_prefix`` (and matches ``required_suffix`` if set).
    """
    if not isinstance(path, (str, Path)):
        raise ValueError(f"{label} must be a path string.")
    raw = str(path).strip()
    if not raw:
        raise ValueError(f"{label} must not be empty.")

    p = Path(raw)
    if not p.is_absolute():
        raise ValueError(f"{label} must be an absolute path.")

    prefix_lower = expected_prefix.lower()
    suffix_lower = required_suffix.lower() if required_suffix else None

    if suffix_lower and p.suffix.lower() != suffix_lower:
        raise ValueError(f"{label} must point to a {required_suffix} file.")
    if not p.stem.lower().startswith(prefix_lower):
        raise ValueError(f"{label} must point to a {expected_prefix} executable.")

    try:
        resolved = p.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"{label} does not exist or could not be resolved: {path}") from exc

    if not resolved.is_file():
        raise ValueError(f"{label} does not point to a regular file: {path}")

    if suffix_lower and resolved.suffix.lower() != suffix_lower:
        raise ValueError(f"{label} target must be a {required_suffix} file.")
    if not resolved.stem.lower().startswith(prefix_lower):
        raise ValueError(f"{label} must resolve to a {expected_prefix} executable.")

    _check_not_in_data_dir(resolved, label, data_dir=data_dir)
    return resolved


def validate_subtitle_edit_path(
    path: Optional[Union[str, Path]],
    *,
    data_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Validate ``subtitle_edit_path``. Empty returns None (not configured)."""
    if path is None:
        return None
    if not isinstance(path, (str, Path)):
        raise ValueError("subtitle_edit_path must be a path string.")
    raw = str(path).strip()
    if not raw:
        return None
    return validate_executable_file(
        raw,
        expected_prefix="subtitleedit",
        required_suffix=".exe",
        label="subtitle_edit_path",
        data_dir=data_dir,
    )


def validate_alass_path(
    path: Optional[Union[str, Path]],
    *,
    data_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Validate ``alass_path``. Empty returns None (fall back to env/PATH)."""
    if path is None:
        return None
    if not isinstance(path, (str, Path)):
        raise ValueError("alass_path must be a path string.")
    raw = str(path).strip()
    if not raw:
        return None
    return validate_executable_file(
        raw,
        expected_prefix="alass",
        label="alass_path",
        data_dir=data_dir,
    )


def _validate_sibling_ffprobe(
    directory: Path,
    *,
    data_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Validate any sibling ``ffprobe`` / ``ffprobe.exe`` in ``directory``.

    Every present (or symlinked) candidate is validated so a spoofed sibling cannot
    hide beside a valid one. Returns the first valid resolved ffprobe path, or None
    if no sibling ffprobe exists in ``directory``.
    """
    selected: Optional[Path] = None
    for name in _candidate_names("ffprobe"):
        candidate = directory / name
        if candidate.exists() or candidate.is_symlink():
            resolved = validate_executable_file(
                candidate,
                expected_prefix="ffprobe",
                label="ffprobe",
                data_dir=data_dir,
            )
            if selected is None:
                selected = resolved
    return selected


def validate_ffmpeg_path(
    path: Optional[Union[str, Path]],
    *,
    data_dir: Optional[Path] = None,
) -> Optional[Tuple[Path, Optional[Path]]]:
    """Validate ``ffmpeg_path`` (file or directory) and its sibling ``ffprobe``.

    Empty returns None (fall back to PATH). Otherwise returns
    ``(resolved_ffmpeg, resolved_ffprobe_or_none)``.
    """
    if path is None:
        return None
    if not isinstance(path, (str, Path)):
        raise ValueError("ffmpeg_path must be a path string.")
    raw = str(path).strip()
    if not raw:
        return None

    p = Path(raw)
    if not p.is_absolute():
        raise ValueError("ffmpeg_path must be an absolute path.")

    if p.is_dir():
        try:
            resolved_dir = p.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"ffmpeg_path directory could not be resolved: {path}") from exc
        if not resolved_dir.is_dir():
            raise ValueError(f"ffmpeg_path directory does not exist: {path}")

        selected_ffmpeg: Optional[Path] = None
        for name in _candidate_names("ffmpeg"):
            candidate = p / name
            if candidate.exists() or candidate.is_symlink():
                resolved_ff = validate_executable_file(
                    candidate,
                    expected_prefix="ffmpeg",
                    label="ffmpeg_path",
                    data_dir=data_dir,
                )
                if selected_ffmpeg is None:
                    selected_ffmpeg = resolved_ff

        if selected_ffmpeg is None:
            raise ValueError(
                f"ffmpeg_path directory does not contain an ffmpeg executable: {path}"
            )

        selected_ffprobe = _validate_sibling_ffprobe(p, data_dir=data_dir)
        return selected_ffmpeg, selected_ffprobe

    resolved_ffmpeg = validate_executable_file(
        p,
        expected_prefix="ffmpeg",
        label="ffmpeg_path",
        data_dir=data_dir,
    )
    selected_ffprobe = _validate_sibling_ffprobe(p.parent, data_dir=data_dir)
    return resolved_ffmpeg, selected_ffprobe
