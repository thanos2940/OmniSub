"""Moving a subtitle's timings by a fixed amount — the permanent fix for "out of sync".

A viewer finds the right offset in the Plex player, then asks for it to be kept. Two
places hold it:

* the file on disk, shifted at once so every player sees the fix now, and
* for a file Omnisub wrote, ``timing_offset_ms`` in the episode metadata, applied at
  every export (``export_formatter``). The editor data stays 1:1 with the source; the
  offset belongs to the output, like conformance wrapping. A foreign file has no
  export to re-apply it to, so only the file changes.

A constant offset is all this fixes. Drift (fine at the start, worse later) comes from
a subtitle made for a different cut or frame rate and needs a different source.
"""

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional, Tuple

import pysubs2

logger = logging.getLogger(__name__)

MAX_OFFSET_MS = 60_000
ALASS_SYNC_TIMEOUT_SECONDS = 120
_SUBPROCESS_FLAGS = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

# ASS/SSA go through pysubs2, which reads and writes them losslessly enough. SRT and WebVTT
# do not (it drops {\an8}, <b>, STYLE blocks, cue settings): only their timing lines are
# rewritten. Frame-based .sub and .smi are left alone rather than risk mangling them.
_FORMATS = {".srt": "srt", ".ass": "ass", ".ssa": "ssa", ".vtt": "vtt"}


def shiftable(path) -> bool:
    return Path(path).suffix.lower() in _FORMATS


_SRT_TIME = r"(\d+):(\d{1,2}):(\d{1,2})([,.])(\d{1,3})"
_SRT_TIMING_RE = re.compile(rf"^(\ufeff?[ \t]*){_SRT_TIME}([ \t]*-+>[ \t]*){_SRT_TIME}(?=\s|$)", re.MULTILINE)
_VTT_TIME = r"(?:(\d+):)?(\d{2}):(\d{2})([.,])(\d{3})"
_VTT_TIMING_RE = re.compile(rf"^([ \t]*){_VTT_TIME}([ \t]*-->[ \t]*){_VTT_TIME}(?=\s|$)")
_VTT_METADATA_RE = re.compile(r"^(?:NOTE|STYLE|REGION)(?=\s|$)")


def _to_ms(hours: Optional[str], minutes: str, seconds: str, millis: str) -> int:
    return ((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(millis.ljust(3, "0"))


def _format_like(ms: int, hours: Optional[str], separator: str) -> str:
    """``ms`` written the way the original time was: same hour width, and no hours when it had none."""
    seconds, millis = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    h, minutes = divmod(minutes, 60)
    if hours is None:
        prefix = f"{h:02d}:" if h else ""
    else:
        prefix = f"{h:0{len(hours)}d}:"
    return f"{prefix}{minutes:02d}:{seconds:02d}{separator}{millis:03d}"


def _shift_timing_match(match: re.Match, offset_ms: int) -> str:
    lead, h1, m1, s1, sep1, ms1, arrow, h2, m2, s2, sep2, ms2 = match.groups()
    start = max(0, _to_ms(h1, m1, s1, ms1) + offset_ms)
    end = max(start, _to_ms(h2, m2, s2, ms2) + offset_ms)
    return f"{lead}{_format_like(start, h1, sep1)}{arrow}{_format_like(end, h2, sep2)}"


def _shift_srt(content: str, offset_ms: int) -> str:
    """Only the times on the cue timing lines change; every other character stays."""
    return _SRT_TIMING_RE.sub(lambda m: _shift_timing_match(m, offset_ms), content)


def _shift_vtt(content: str, offset_ms: int) -> str:
    """Like ``_shift_srt``; a ``-->`` inside a NOTE, STYLE or REGION block is not a cue."""
    parts = re.split(r"(\r\n|\r|\n)", content)   # lines at even places, their line ends between them
    block_start, in_metadata = True, False
    for i in range(0, len(parts), 2):
        line = parts[i]
        if not line.strip():
            block_start, in_metadata = True, False
            continue
        if block_start:
            in_metadata = bool(_VTT_METADATA_RE.match(line))
            block_start = False
        if not in_metadata:
            parts[i] = _VTT_TIMING_RE.sub(lambda m: _shift_timing_match(m, offset_ms), line)
    return "".join(parts)


def shift_text(content: str, fmt: str, offset_ms: int) -> str:
    """``content`` with every event moved by ``offset_ms`` (positive = later), never before 0."""
    if not offset_ms or not content.strip():
        return content
    fmt = (fmt or "").strip().lower().lstrip(".")
    if fmt == "srt":
        return _shift_srt(content, offset_ms)
    if fmt == "vtt":
        return _shift_vtt(content, offset_ms)
    subs = pysubs2.SSAFile.from_string(content, format_=fmt)
    for event in subs.events:
        start = max(0, event.start + offset_ms)
        event.end = max(start, event.end + offset_ms)
        event.start = start
    return subs.to_string(fmt)


def shift_file(path, offset_ms: int) -> None:
    """Shift a subtitle file in place, atomically. Raises on an unreadable or unknown format."""
    from services.translation.export_formatter import _atomic_write_text
    from utils.text_repair import decode_subtitle_bytes

    p = Path(path)
    fmt = _FORMATS.get(p.suffix.lower())
    if fmt is None:
        raise ValueError(f"Cannot shift '{p.name}': unsupported format.")
    text = decode_subtitle_bytes(p.read_bytes())
    _atomic_write_text(p, shift_text(text, fmt, offset_ms), "utf-8-sig")
    logger.info(f"Shifted '{p.name}' by {offset_ms:+d} ms.")


def apply_export_offset(content: str, ext: str, offset_ms: Optional[int]) -> str:
    """The export-time half: ``content`` (an export about to be written) moved by the stored offset."""
    fmt = _FORMATS.get(f".{(ext or '').lstrip('.').lower()}")
    if not offset_ms or fmt is None:
        return content
    try:
        return shift_text(content, fmt, int(offset_ms))
    except Exception as e:  # an unshiftable export is still better than none
        logger.warning(f"Could not apply timing offset {offset_ms} ms at export: {e}")
        return content


def _is_valid_alass_executable(cand: Path) -> bool:
    """Return True iff ``cand`` is an absolute path to an existing alass* executable outside DATA_DIR."""
    from utils.executable_validation import validate_alass_path

    try:
        return validate_alass_path(cand) is not None
    except ValueError:
        return False


def resolve_alass_cli(configured_path: Optional[str] = None) -> Optional[str]:
    """Locate the static alass-cli executable (config/env -> PATH)."""
    for source, raw in (
        ("configured alass_path", configured_path),
        ("ALASS_PATH", os.environ.get("ALASS_PATH")),
        ("ALASS_CLI", os.environ.get("ALASS_CLI")),
    ):
        if raw is None:
            continue
        if not isinstance(raw, str):
            logger.warning("Ignoring invalid %s %r: must be an absolute path to an existing alass executable.", source, raw)
            continue
        stripped = raw.strip()
        if not stripped:
            continue
        cand = Path(stripped)
        if _is_valid_alass_executable(cand):
            return str(cand)
        logger.warning(
            "Ignoring invalid %s %r: must be an absolute path to an existing alass executable.",
            source,
            raw,
        )
    found = shutil.which("alass-cli") or shutil.which("alass")
    if found:
        return found
    return None


def sync_srt_to_media_audio(
    media_path: str,
    srt_content: str,
    *,
    alass_path: Optional[str] = None,
    ffmpeg_path: Optional[str] = None,
    timeout: int = ALASS_SYNC_TIMEOUT_SECONDS,
) -> Tuple[str, bool]:
    """Sync an external SRT's timing to the video's audio track via alass-cli.

    Non-destructive: runs in a temporary directory and returns ``(synced_srt, True)``
    on success, or safely falls back to ``(srt_content, False)`` on any error/timeout.
    """
    if not media_path or not (srt_content or "").strip():
        return srt_content, False
    if not os.path.isfile(media_path):
        return srt_content, False
    exe = resolve_alass_cli(alass_path)
    if not exe:
        logger.debug("alass-cli not found; skipping pre-translation audio sync.")
        return srt_content, False

    env = dict(os.environ)
    extra_bins = []
    for raw_ff in (ffmpeg_path, os.environ.get("FFMPEG_PATH"), shutil.which("ffmpeg")):
        if raw_ff and str(raw_ff).strip():
            fp = Path(str(raw_ff).strip())
            bin_dir = str(fp.parent if fp.is_file() else fp)
            if bin_dir not in extra_bins:
                extra_bins.append(bin_dir)
    if extra_bins:
        cur_path = env.get("PATH", "")
        env["PATH"] = os.pathsep.join([*extra_bins, cur_path]) if cur_path else os.pathsep.join(extra_bins)

    try:
        from utils.text_repair import decode_subtitle_bytes

        with tempfile.TemporaryDirectory(prefix="omnisub_alass_") as tmp_dir:
            in_srt = Path(tmp_dir) / "input.srt"
            out_srt = Path(tmp_dir) / "synced.srt"
            in_srt.write_text(srt_content, encoding="utf-8")
            proc = subprocess.run(
                [exe, str(media_path), str(in_srt), str(out_srt)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(10, int(timeout)),
                env=env,
                creationflags=_SUBPROCESS_FLAGS,
            )
            if proc.returncode != 0 or not out_srt.is_file() or out_srt.stat().st_size == 0:
                logger.warning(
                    "alass-cli sync failed (rc=%s) for '%s'; falling back to original SRT: %s",
                    proc.returncode,
                    Path(media_path).name,
                    (proc.stderr or proc.stdout or "")[:200],
                )
                return srt_content, False

            synced = decode_subtitle_bytes(out_srt.read_bytes())
            if not synced.strip():
                return srt_content, False
            parsed = pysubs2.SSAFile.from_string(synced, format_="srt")
            if not parsed.events:
                logger.warning("alass-cli produced 0 cues for '%s'; falling back to original SRT.", Path(media_path).name)
                return srt_content, False

            logger.info("alass-cli synced external SRT to audio for '%s' (%d cues).", Path(media_path).name, len(parsed.events))
            return synced.replace("\r\n", "\n").replace("\r", "\n"), True
    except subprocess.TimeoutExpired:
        logger.warning("alass-cli timed out after %ss for '%s'; falling back to original SRT.", timeout, Path(media_path).name)
        return srt_content, False
    except Exception as exc:
        logger.warning("alass-cli sync error for '%s'; falling back to original SRT: %s", Path(media_path).name, exc)
        return srt_content, False
