"""Permanent Subtitle Archive & Auto-Resync.

Saves a durable copy of every OmniSub-translated subtitle (and its source
reference subtitle) under ``DATA_DIR/subtitle_archive`` keyed by stable media
identity (TMDB/TVDB/IMDB/Arr IDs + normalized title and SxxExx).

When Radarr/Sonarr upgrades a video file (removing the old sidecars) or a user
deletes a movie/show and someone re-downloads it later, OmniSub can restore the
archived translation and resync its timestamps to the new release — spending
zero LLM tokens.

Resync priority:
1. ``alass`` / ``alass-cli`` (if on PATH and a new source subtitle is available)
2. Built-in ``pysubs2`` anchor alignment (median slope + offset fit against the
   new source subtitle; handles both intro offsets and 23.976 <-> 25 fps drift)
3. ``ffsubsync`` (if on PATH and aligning directly to the new video audio)
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pysubs2

from utils import paths
from utils.language_codes import file_lang_tag, to_code

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"\{[^}]*\}|<[^>]+>")
_NON_ALNUM_RE = re.compile(r"[^\w]+", re.UNICODE)
_SE_RE = re.compile(r"(?i)\bS(\d{1,3})E(\d{1,3})\b")
_YEAR_RE = re.compile(r"\s*\(\d{4}\)\s*$")
_TEXT_EXTS = {".srt", ".ass", ".ssa", ".vtt"}
_FORMATS = {".srt": "srt", ".ass": "ass", ".ssa": "ssa", ".vtt": "vtt"}

# Alignment safety thresholds — if a new release is a drastically different cut
# (e.g. Theatrical -> Director's Cut), we refuse to blindly resync and let
# normal translation (with Translation Memory) handle it cleanly.
MIN_ANCHORS = 8
MIN_OVERLAP_RATIO = 0.45
MAX_MEDIAN_RESIDUAL_MS = 1800.0
MIN_SCALE = 0.94
MAX_SCALE = 1.06


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm_title(text: Optional[str]) -> str:
    if not text:
        return ""
    s = _YEAR_RE.sub("", str(text).strip())
    s = _NON_ALNUM_RE.sub(" ", s.casefold()).strip()
    return " ".join(s.split())


def _norm_episode(episode_name: Optional[str], season: Optional[int] = None, episode: Optional[int] = None) -> str:
    if season is not None and episode is not None:
        try:
            return f"s{int(season):02d}e{int(episode):02d}"
        except (TypeError, ValueError):
            pass
    if episode_name:
        m = _SE_RE.search(str(episode_name))
        if m:
            return f"s{int(m.group(1)):02d}e{int(m.group(2)):02d}"
        return _norm_title(episode_name)
    return ""


def _norm_cue_text(text: str) -> str:
    if not text:
        return ""
    cleaned = _TAG_RE.sub(" ", text).replace("\\N", " ").replace("\\n", " ").replace("\\h", " ")
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned.casefold()).strip()
    return " ".join(cleaned.split())


def _archive_root() -> Path:
    root = Path(paths.SUBTITLE_ARCHIVE_DIR)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _db_path() -> Path:
    return _archive_root() / "index.db"


_init_lock = threading.Lock()
_initialized_paths: set[str] = set()
_thread_local = threading.local()

_SCHEMA_STATEMENTS: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS archived_subtitles (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        lang TEXT NOT NULL,
        tmdb_id TEXT,
        tvdb_id TEXT,
        imdb_id TEXT,
        radarr_id INTEGER,
        sonarr_series_id INTEGER,
        season INTEGER,
        episode INTEGER,
        norm_project TEXT NOT NULL,
        norm_episode TEXT NOT NULL,
        project_name TEXT NOT NULL,
        episode_name TEXT NOT NULL,
        ext TEXT NOT NULL,
        cue_count INTEGER NOT NULL DEFAULT 0,
        target_file TEXT NOT NULL,
        source_file TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "DROP INDEX IF EXISTS idx_archive_lookup",
    "DROP INDEX IF EXISTS idx_archive_ids",
    "CREATE INDEX IF NOT EXISTS idx_archive_ep_tvdb ON archived_subtitles (lang, kind, tvdb_id, season, episode, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_archive_ep_tmdb ON archived_subtitles (lang, kind, tmdb_id, season, episode, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_archive_ep_sonarr ON archived_subtitles (lang, kind, sonarr_series_id, season, episode, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_archive_movie_tmdb ON archived_subtitles (lang, kind, tmdb_id, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_archive_movie_imdb ON archived_subtitles (lang, kind, imdb_id, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_archive_movie_radarr ON archived_subtitles (lang, kind, radarr_id, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_archive_movie_project ON archived_subtitles (lang, kind, norm_project, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_archive_fallback ON archived_subtitles (lang, norm_project, norm_episode, updated_at DESC)",
)


def _resolve_db_path(db_path: Path | str) -> str:
    raw = os.fspath(db_path)
    try:
        return str(Path(raw).resolve())
    except OSError:
        return os.path.abspath(raw)


def _stat_inode(db_path: Path | str) -> Optional[Tuple[int, int]]:
    try:
        st = os.stat(db_path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _close_thread_connection() -> None:
    con = getattr(_thread_local, "conn", None)
    _thread_local.conn = None
    _thread_local.db_key = None
    _thread_local.db_inode = None
    if con is not None:
        try:
            con.close()
        except Exception:
            pass


atexit.register(_close_thread_connection)


def _discard_db_state(db_path: Path | str) -> None:
    db_key = _resolve_db_path(db_path)
    if getattr(_thread_local, "db_key", None) == db_key:
        _close_thread_connection()
    with _init_lock:
        _initialized_paths.discard(db_key)


def _open_connection(db_path: Path | str) -> sqlite3.Connection:
    con = sqlite3.connect(str(db_path), timeout=10.0)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA busy_timeout=10000")
    except Exception:
        pass
    return con


def _ensure_schema(con: sqlite3.Connection, db_key: str) -> None:
    if db_key in _initialized_paths:
        return
    with _init_lock:
        if db_key in _initialized_paths:
            return
        con.execute("PRAGMA journal_mode=WAL")
        for stmt in _SCHEMA_STATEMENTS:
            con.execute(stmt)
        con.commit()
        _initialized_paths.add(db_key)


@contextmanager
def _connect(db_path: Optional[Path] = None, *, reuse: bool = True) -> Iterator[sqlite3.Connection]:
    target_path = db_path if db_path is not None else _db_path()
    db_key = _resolve_db_path(target_path)

    if not reuse:
        with contextlib.closing(_open_connection(target_path)) as con:
            try:
                _ensure_schema(con, db_key)
                yield con
            except sqlite3.Error:
                with _init_lock:
                    _initialized_paths.discard(db_key)
                raise
            except Exception:
                if con.in_transaction:
                    try:
                        con.rollback()
                    except Exception:
                        pass
                raise
        return

    con = getattr(_thread_local, "conn", None)
    current_key = getattr(_thread_local, "db_key", None)
    cached_inode = getattr(_thread_local, "db_inode", None)

    if con is not None:
        if current_key != db_key:
            _close_thread_connection()
            con = None
        else:
            current_inode = _stat_inode(target_path)
            if current_inode is None or (cached_inode is not None and current_inode != cached_inode):
                _close_thread_connection()
                with _init_lock:
                    _initialized_paths.discard(db_key)
                con = None

    if con is None:
        con = _open_connection(target_path)
        _thread_local.conn = con
        _thread_local.db_key = db_key
        _thread_local.db_inode = _stat_inode(target_path)

    try:
        _ensure_schema(con, db_key)
        if getattr(_thread_local, "db_inode", None) is None:
            _thread_local.db_inode = _stat_inode(target_path)
        yield con
    except sqlite3.Error:
        _close_thread_connection()
        with _init_lock:
            _initialized_paths.discard(db_key)
        raise
    except Exception:
        if con.in_transaction:
            try:
                con.rollback()
            except Exception:
                pass
        raise


def _str_id(val: Any) -> Optional[str]:
    if val is None or val == "":
        return None
    return str(val).strip()


def _int_id(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _extract_ids(proj_meta: Optional[Dict], ep_meta: Optional[Dict], item: Optional[Dict] = None) -> Dict[str, Any]:
    pm = proj_meta or {}
    em = ep_meta or {}
    it = item or {}

    kind = "episode"
    media_type = (pm.get("media_type") or it.get("kind") or "").lower()
    if media_type == "movie" or em.get("arr_radarr_id") or pm.get("arr_radarr_id"):
        kind = "movie"

    season = _int_id(em.get("season") if em.get("season") is not None else it.get("season"))
    episode = _int_id(em.get("episode") if em.get("episode") is not None else it.get("episode"))
    if season is None or episode is None:
        ep_label = it.get("episode_name") or em.get("episode_name") or ""
        m = _SE_RE.search(str(ep_label))
        if m:
            season = int(m.group(1))
            episode = int(m.group(2))
            kind = "episode"

    radarr_id = _int_id(em.get("arr_radarr_id") or pm.get("arr_radarr_id") or (it.get("arr_item_id") if kind == "movie" else None))
    sonarr_series_id = _int_id(em.get("arr_sonarr_series_id") or pm.get("arr_sonarr_id") or (it.get("arr_parent_id") if kind == "episode" else None))

    return {
        "kind": kind,
        "tmdb_id": _str_id(pm.get("tmdb_id") or em.get("tmdb_id")),
        "tvdb_id": _str_id(pm.get("tvdb_id") or em.get("tvdb_id")),
        "imdb_id": _str_id(pm.get("imdb_id") or em.get("imdb_id")),
        "radarr_id": radarr_id,
        "sonarr_series_id": sonarr_series_id,
        "season": season,
        "episode": episode,
    }


def _find_existing_row(
    con: sqlite3.Connection,
    *,
    lang: str,
    ids: Dict[str, Any],
    norm_project: str,
    norm_episode: str,
) -> Optional[sqlite3.Row]:
    kind = ids["kind"]
    season = ids["season"]
    episode = ids["episode"]

    if kind == "movie":
        for col, val in (
            ("tmdb_id", ids["tmdb_id"]),
            ("imdb_id", ids["imdb_id"]),
            ("radarr_id", ids["radarr_id"]),
        ):
            if val is not None:
                row = con.execute(
                    f"SELECT * FROM archived_subtitles WHERE lang = ? AND kind = 'movie' AND {col} = ? ORDER BY updated_at DESC LIMIT 1",
                    (lang, val),
                ).fetchone()
                if row:
                    return row
    else:
        if season is not None and episode is not None:
            for col, val in (
                ("tvdb_id", ids["tvdb_id"]),
                ("tmdb_id", ids["tmdb_id"]),
                ("sonarr_series_id", ids["sonarr_series_id"]),
            ):
                if val is not None:
                    row = con.execute(
                        f"SELECT * FROM archived_subtitles WHERE lang = ? AND kind = 'episode' AND {col} = ? AND season = ? AND episode = ? ORDER BY updated_at DESC LIMIT 1",
                        (lang, val, season, episode),
                    ).fetchone()
                    if row:
                        return row

    # Fallback: normalized project + episode name
    if norm_project and norm_episode:
        row = con.execute(
            "SELECT * FROM archived_subtitles WHERE lang = ? AND norm_project = ? AND norm_episode = ? ORDER BY updated_at DESC LIMIT 1",
            (lang, norm_project, norm_episode),
        ).fetchone()
        if row:
            return row
    if kind == "movie" and norm_project:
        row = con.execute(
            "SELECT * FROM archived_subtitles WHERE lang = ? AND kind = 'movie' AND norm_project = ? ORDER BY updated_at DESC LIMIT 1",
            (lang, norm_project),
        ).fetchone()
        if row:
            return row
    return None


def archive_subtitle(
    *,
    project_name: str,
    episode_name: str,
    lang: str,
    target_path: Path | str,
    target_content: Optional[str] = None,
    cue_count: Optional[int] = None,
    source_content: Optional[str] = None,
    source_ext: Optional[str] = None,
    source_path: Optional[Path | str] = None,
    proj_meta: Optional[Dict] = None,
    ep_meta: Optional[Dict] = None,
) -> Optional[str]:
    """Copy a translated subtitle (and its source reference) into the durable archive."""
    target_p = Path(target_path)
    if target_content is None and not target_p.is_file():
        return None
    ext = target_p.suffix.lower()
    if ext not in _TEXT_EXTS:
        return None

    lang_code = to_code(lang) or "el"
    ids = _extract_ids(proj_meta, ep_meta, {"episode_name": episode_name})
    norm_project = _norm_title(project_name)
    norm_episode = _norm_episode(episode_name, ids["season"], ids["episode"])

    if cue_count is not None:
        resolved_cue_count = int(cue_count)
    elif target_content is not None:
        try:
            subs = pysubs2.SSAFile.from_string(target_content)
            resolved_cue_count = len(subs.events)
        except Exception:
            resolved_cue_count = 0
    else:
        try:
            subs = _load_subtitle_file(target_p)
            resolved_cue_count = len(subs.events)
        except Exception:
            resolved_cue_count = 0

    now = _utcnow_iso()
    with _connect() as con:
        existing = _find_existing_row(
            con, lang=lang_code, ids=ids, norm_project=norm_project, norm_episode=norm_episode
        )
        entry_id = existing["id"] if existing else uuid.uuid4().hex[:16]
        entry_dir = _archive_root() / "files" / entry_id
        entry_dir.mkdir(parents=True, exist_ok=True)

        archived_target = entry_dir / f"target{ext}"
        if target_content is not None:
            archived_target.write_bytes(target_content.encode("utf-8-sig"))
        else:
            shutil.copy2(target_p, archived_target)

        archived_source: Optional[Path] = None
        if source_content:
            s_ext = "." + (source_ext or ext).lstrip(".").lower()
            if s_ext not in _TEXT_EXTS:
                s_ext = ".srt"
            archived_source = entry_dir / f"source{s_ext}"
            archived_source.write_text(source_content, encoding="utf-8")
        elif source_path and Path(source_path).is_file():
            sp = Path(source_path)
            s_ext = sp.suffix.lower() if sp.suffix.lower() in _TEXT_EXTS else ".srt"
            archived_source = entry_dir / f"source{s_ext}"
            shutil.copy2(sp, archived_source)
        elif existing and existing["source_file"] and Path(existing["source_file"]).is_file():
            archived_source = Path(existing["source_file"])

        if existing:
            con.execute(
                """
                UPDATE archived_subtitles
                SET kind=?, tmdb_id=COALESCE(?, tmdb_id), tvdb_id=COALESCE(?, tvdb_id),
                    imdb_id=COALESCE(?, imdb_id), radarr_id=COALESCE(?, radarr_id),
                    sonarr_series_id=COALESCE(?, sonarr_series_id),
                    season=COALESCE(?, season), episode=COALESCE(?, episode),
                    norm_project=?, norm_episode=?, project_name=?, episode_name=?,
                    ext=?, cue_count=?, target_file=?, source_file=?, updated_at=?
                WHERE id=?
                """,
                (
                    ids["kind"], ids["tmdb_id"], ids["tvdb_id"], ids["imdb_id"],
                    ids["radarr_id"], ids["sonarr_series_id"], ids["season"], ids["episode"],
                    norm_project, norm_episode, project_name, episode_name,
                    ext.lstrip("."), resolved_cue_count, str(archived_target),
                    str(archived_source) if archived_source else None, now, entry_id,
                ),
            )
        else:
            con.execute(
                """
                INSERT INTO archived_subtitles (
                    id, kind, lang, tmdb_id, tvdb_id, imdb_id, radarr_id, sonarr_series_id,
                    season, episode, norm_project, norm_episode, project_name, episode_name,
                    ext, cue_count, target_file, source_file, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id, ids["kind"], lang_code, ids["tmdb_id"], ids["tvdb_id"], ids["imdb_id"],
                    ids["radarr_id"], ids["sonarr_series_id"], ids["season"], ids["episode"],
                    norm_project, norm_episode, project_name, episode_name,
                    ext.lstrip("."), resolved_cue_count, str(archived_target),
                    str(archived_source) if archived_source else None, now, now,
                ),
            )
        con.commit()
    logger.debug(f"Archived subtitle for {project_name}/{episode_name} [{lang_code}] -> {archived_target}")
    return entry_id


def lookup_archive(
    *,
    project_name: str,
    episode_name: str,
    lang: str,
    proj_meta: Optional[Dict] = None,
    ep_meta: Optional[Dict] = None,
    item: Optional[Dict] = None,
) -> Optional[Dict[str, Any]]:
    """Return the archived subtitle record if one exists on disk."""
    lang_code = to_code(lang) or "el"
    ids = _extract_ids(proj_meta, ep_meta, item or {"episode_name": episode_name})
    norm_project = _norm_title(project_name)
    norm_episode = _norm_episode(episode_name, ids["season"], ids["episode"])

    db_path = _db_path()
    if not db_path.is_file():
        _discard_db_state(db_path)
        return None
    with _connect(db_path) as con:
        row = _find_existing_row(
            con, lang=lang_code, ids=ids, norm_project=norm_project, norm_episode=norm_episode
        )
        if not row:
            return None
        d = dict(row)
    if not d.get("target_file") or not Path(d["target_file"]).is_file():
        return None
    return d


# ---------------------------------------------------------------------------
# Alignment / Resync
# ---------------------------------------------------------------------------

def _load_subtitle_file(sub_path: Path) -> pysubs2.SSAFile:
    from utils.text_repair import decode_subtitle_bytes

    text = decode_subtitle_bytes(sub_path.read_bytes())
    return pysubs2.SSAFile.from_string(text)


def _dialogue_cues(sub_path: Path) -> List[Tuple[int, str]]:
    subs = _load_subtitle_file(sub_path)
    out: List[Tuple[int, str]] = []
    for ev in subs.events:
        if ev.is_comment:
            continue
        norm = _norm_cue_text(ev.text)
        if len(norm) >= 3:
            out.append((int(ev.start), norm))
    out.sort(key=lambda x: x[0])
    return out


def compute_linear_alignment(
    old_source_path: Path,
    new_source_path: Path,
) -> Optional[Dict[str, float]]:
    """Compute a robust linear time mapping ``new_ms = scale * old_ms + offset_ms``
    between two source subtitle files.

    Returns ``{"scale": ..., "offset_ms": ..., "overlap": ..., "anchors": ..., "median_error_ms": ...}``
    or ``None`` if the two files do not match closely enough to resync safely.
    """
    old_cues = _dialogue_cues(old_source_path)
    new_cues = _dialogue_cues(new_source_path)
    if not old_cues or not new_cues:
        return None

    # Index unique normalized lines in both files so repeated lines ("Yeah.", "No.")
    # never produce false anchors.
    old_counts: Dict[str, int] = {}
    for _, t in old_cues:
        old_counts[t] = old_counts.get(t, 0) + 1
    new_counts: Dict[str, int] = {}
    new_pos: Dict[str, int] = {}
    for ts, t in new_cues:
        new_counts[t] = new_counts.get(t, 0) + 1
        if new_counts[t] == 1:
            new_pos[t] = ts

    anchors: List[Tuple[int, int]] = []
    for old_ts, t in old_cues:
        if old_counts.get(t) == 1 and new_counts.get(t) == 1:
            anchors.append((old_ts, new_pos[t]))

    # Keep anchors strictly monotonic in new_ts (drop any out-of-order collisions)
    if len(anchors) >= 2:
        mono: List[Tuple[int, int]] = []
        for a in anchors:
            if not mono or a[1] >= mono[-1][1] - 5000:
                mono.append(a)
        anchors = mono

    denom = max(1, min(len(old_cues), len(new_cues)))
    overlap = len(anchors) / denom
    min_needed = MIN_ANCHORS if denom >= 20 else max(3, int(denom * 0.5))
    if len(anchors) < min_needed or overlap < MIN_OVERLAP_RATIO:
        return None

    # Robust Theil-Sen slope estimate across well-separated anchor pairs
    slopes: List[float] = []
    step = max(1, len(anchors) // 40)
    sampled = anchors[::step]
    for i in range(len(sampled)):
        for j in range(i + 1, len(sampled)):
            dt_old = sampled[j][0] - sampled[i][0]
            if dt_old >= 30_000:  # at least 30s apart to avoid local jitter
                s = (sampled[j][1] - sampled[i][1]) / dt_old
                if MIN_SCALE <= s <= MAX_SCALE:
                    slopes.append(s)

    scale = statistics.median(slopes) if slopes else 1.0
    # Snap near-1.0 slopes to exact 1.0 so pure constant-offset releases don't drift
    if abs(scale - 1.0) < 0.0004:
        scale = 1.0

    offsets = [new_ts - scale * old_ts for old_ts, new_ts in anchors]
    offset_ms = statistics.median(offsets)

    residuals = [abs((scale * old_ts + offset_ms) - new_ts) for old_ts, new_ts in anchors]
    median_err = statistics.median(residuals)
    if median_err > MAX_MEDIAN_RESIDUAL_MS:
        return None

    return {
        "scale": float(scale),
        "offset_ms": float(offset_ms),
        "overlap": float(overlap),
        "anchors": float(len(anchors)),
        "median_error_ms": float(median_err),
    }


def _apply_linear_transform(target_in: Path, target_out: Path, scale: float, offset_ms: float) -> None:
    subs = _load_subtitle_file(target_in)
    for ev in subs.events:
        ev.start = max(0, int(round(ev.start * scale + offset_ms)))
        ev.end = max(ev.start + 50, int(round(ev.end * scale + offset_ms)))
    target_out.parent.mkdir(parents=True, exist_ok=True)
    tmp = target_out.with_name(f"{target_out.name}.omnisub-tmp-{uuid.uuid4().hex[:8]}")
    try:
        fmt = _FORMATS.get(target_out.suffix.lower(), "srt")
        content = subs.to_string(fmt)
        tmp.write_text(content, encoding="utf-8-sig")
        os.replace(tmp, target_out)
    finally:
        tmp.unlink(missing_ok=True)


def _try_alass(
    reference_sub: Path,
    target_in: Path,
    target_out: Path,
    alass_path: Optional[str] = None,
) -> bool:
    from services.subtitle_timing import resolve_alass_cli

    configured = alass_path
    if configured is None:
        try:
            from utils import storage

            configured = (storage.load_global_config() or {}).get("alass_path")
        except Exception:
            configured = None
    binary = resolve_alass_cli(configured) if configured else resolve_alass_cli()
    if not binary:
        return False
    tmp = target_out.with_name(f"{target_out.name}.omnisub-tmp-{uuid.uuid4().hex[:8]}{target_out.suffix}")
    try:
        res = subprocess.run(
            [binary, str(reference_sub), str(target_in), str(tmp)],
            capture_output=True,
            timeout=60,
            check=False,
        )
        if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
            os.replace(tmp, target_out)
            return True
    except Exception as e:
        logger.debug(f"alass resync failed: {e}")
    finally:
        tmp.unlink(missing_ok=True)
    return False


def _try_ffsubsync(video_path: Path, target_in: Path, target_out: Path) -> bool:
    binary = shutil.which("ffsubsync") or shutil.which("ffs")
    if not binary:
        return False
    tmp = target_out.with_name(f"{target_out.name}.omnisub-tmp-{uuid.uuid4().hex[:8]}{target_out.suffix}")
    try:
        res = subprocess.run(
            [binary, str(video_path), "-i", str(target_in), "-o", str(tmp)],
            capture_output=True,
            timeout=120,
            check=False,
        )
        if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
            os.replace(tmp, target_out)
            return True
    except Exception as e:
        logger.debug(f"ffsubsync resync failed: {e}")
    finally:
        tmp.unlink(missing_ok=True)
    return False


def _extract_embedded_to_temp(media_path: Path, stream_index: int, ext: str, tmp_dir: Path) -> Optional[Path]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    out = tmp_dir / f"extracted.{ext.lstrip('.')}"
    try:
        res = subprocess.run(
            [ffmpeg, "-y", "-nostdin", "-i", str(media_path), "-map", f"0:{stream_index}", str(out)],
            capture_output=True,
            timeout=60,
            check=False,
        )
        if res.returncode == 0 and out.is_file() and out.stat().st_size > 0:
            return out
    except Exception as e:
        logger.debug(f"ffmpeg temp extract failed for {media_path}: {e}")
    return None


def _write_srt_companion(
    ass_path: Path,
    srt_path: Path,
    ep_meta: Optional[Dict] = None,
) -> bool:
    try:
        if srt_path.exists() or srt_path.is_symlink():
            from services.autopilot import ownership

            if not ownership.is_ours(srt_path, ep_meta):
                logger.info(
                    f"Skipping SRT companion for {ass_path.name}: existing {srt_path.name} is not OmniSub-owned"
                )
                return False

        from utils.ass_parser import ass_text_to_dialogue_srt
        from utils.text_repair import decode_subtitle_bytes

        ass_text = decode_subtitle_bytes(ass_path.read_bytes())
        srt_content = ass_text_to_dialogue_srt(ass_text)
        if not srt_content.strip():
            logger.debug(f"Skipping empty SRT companion for {ass_path.name} (no dialogue cues)")
            return False

        tmp = srt_path.with_name(f"{srt_path.name}.omnisub-tmp-{uuid.uuid4().hex[:8]}")
        try:
            tmp.write_text(srt_content, encoding="utf-8-sig")
            os.replace(tmp, srt_path)
        finally:
            tmp.unlink(missing_ok=True)
        return True
    except Exception as e:
        logger.warning(f"Could not write SRT companion for {ass_path}: {e}")
        return False


def restore_and_resync(
    *,
    media_path: Path | str,
    project_name: str,
    episode_name: str,
    lang: str,
    new_source_path: Optional[Path | str] = None,
    embedded_stream_index: Optional[int] = None,
    embedded_ext: Optional[str] = None,
    proj_meta: Optional[Dict] = None,
    ep_meta: Optional[Dict] = None,
    item: Optional[Dict] = None,
    lang_style: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Look up an archived translation and restore + resync it beside ``media_path``.

    Returns ``{"outputs": [...], "method": ..., "detail": ...}`` on success, or
    ``None`` when no archive exists or resync confidence is too low.
    """
    record = lookup_archive(
        project_name=project_name,
        episode_name=episode_name,
        lang=lang,
        proj_meta=proj_meta,
        ep_meta=ep_meta,
        item=item,
    )
    if not record:
        return None

    media = Path(media_path)
    if not media.parent.exists():
        return None

    archived_target = Path(record["target_file"])
    archived_source = Path(record["source_file"]) if record.get("source_file") else None
    ext = "." + record["ext"].lstrip(".")
    lang_tag = file_lang_tag(to_code(lang) or "el", lang_style)
    out_main = media.parent / f"{media.stem}.{lang_tag}{ext}"

    with tempfile.TemporaryDirectory(prefix="omnisub_resync_") as tmp:
        ref_sub: Optional[Path] = Path(new_source_path) if new_source_path and Path(new_source_path).is_file() else None
        if ref_sub is None and embedded_stream_index is not None:
            ref_sub = _extract_embedded_to_temp(media, embedded_stream_index, embedded_ext or "srt", Path(tmp))

        method: Optional[str] = None
        detail: str = ""

        # 1. Prefer alass when available and we have a reference source subtitle
        if ref_sub and _try_alass(ref_sub, archived_target, out_main):
            method = "alass"
            detail = "aligned with alass"

        # 2. Built-in pysubs2 cue-anchor linear resync (zero external dependencies)
        if method is None and ref_sub and archived_source and archived_source.is_file():
            try:
                fit = compute_linear_alignment(archived_source, ref_sub)
                if fit is not None:
                    _apply_linear_transform(archived_target, out_main, fit["scale"], fit["offset_ms"])
                    method = "anchor_linear"
                    off_s = fit["offset_ms"] / 1000.0
                    detail = (
                        f"offset {off_s:+.2f}s, scale {fit['scale']:.4f}, "
                        f"{int(fit['anchors'])} anchors ({fit['overlap']*100:.0f}% overlap)"
                    )
            except Exception as e:
                logger.warning(
                    f"Linear archive alignment failed for {project_name}/{episode_name}; "
                    f"falling back to audio sync: {e}"
                )

        # 3. Fallback: ffsubsync against the new video's audio track
        if method is None and _try_ffsubsync(media, archived_target, out_main):
            method = "ffsubsync"
            detail = "aligned to audio with ffsubsync"

        if method is None or not out_main.is_file():
            return None

    outputs = [str(out_main)]
    if ext in (".ass", ".ssa"):
        out_srt = media.parent / f"{media.stem}.{lang_tag}.srt"
        if _write_srt_companion(out_main, out_srt, ep_meta=ep_meta):
            outputs.append(str(out_srt))

    logger.info(
        f"Restored archived {lang} subtitle for {project_name}/{episode_name} "
        f"via {method} ({detail}) -> {out_main.name}"
    )
    return {"outputs": outputs, "method": method, "detail": detail, "archive_id": record["id"]}
