"""
Fingerprint-keyed cache of container subtitle-stream probes.

Without this, an enabled embedded-extraction feature runs one ffprobe per media
file on *every* sync, forever, for every file that turns out to have no embedded
ASS track at all — the common case in a mixed library. The result is keyed by the
media file's ``mtime_ns_size`` fingerprint (the same scheme
``MediaSyncEngine._fingerprint`` uses), so a replaced or re-muxed file invalidates
its own entry and nothing else has to remember to.

Lives in the existing SQLite DB rather than a JSON file: syncs probe many
directories concurrently, and a shared dict written from several threads is how
you get a truncated cache.

See docs/PLAN_embedded_ass_extraction.md §6.
"""

from __future__ import annotations

import functools
import json
import logging
import ntpath
import os
import posixpath
import sqlite3
import sys
import threading
from collections import OrderedDict
from collections.abc import MutableMapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from utils.paths import DB_FILE

logger = logging.getLogger(__name__)

L1_CACHE_MAX_ENTRIES = 2048

_init_lock = threading.Lock()
_initialized_paths: set[str] = set()
_thread_local = threading.local()


def normalize_media_path(media_path: str | os.PathLike[str]) -> str:
    """Normalize a media path for cache keys without breaking POSIX case sensitivity.

    - UNC paths (``\\\\server\\share\\...`` or ``//server/share/...``) and Windows drive
      paths (``C:\\...`` or ``C:/...``) are normalized for slash direction and case.
    - POSIX and relative paths normalize separators/segments while preserving case.
    """
    raw = str(media_path)
    if not raw:
        return ""
    is_unc = (
        (raw.startswith("\\\\") or raw.startswith("//"))
        and len(raw) > 2
        and raw[2] not in ("\\", "/")
    )
    is_win_drive = len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":"
    if is_unc or is_win_drive:
        return ntpath.normcase(ntpath.normpath(raw))
    return posixpath.normpath(raw)


def compute_fingerprint(
    media_path: Optional[str],
    *,
    dir_entry: Optional[os.DirEntry] = None,
    fingerprint: Optional[str] = None,
) -> Optional[str]:
    """Compute ``mtime_ns_size`` fingerprint with ``dir_entry.stat(follow_symlinks=True)``
    or a single ``os.stat`` call, or return a pre-computed ``fingerprint`` if provided."""
    if fingerprint:
        return fingerprint
    if not media_path and dir_entry is None:
        return None
    try:
        if dir_entry is not None:
            st = dir_entry.stat(follow_symlinks=True)
        else:
            st = os.stat(media_path)
        return f"{int(st.st_mtime_ns)}_{st.st_size}"
    except OSError:
        return None


class BoundedLRUCache(MutableMapping):
    """Thread-safe dict-like LRU cache with an optional key normalizer."""

    def __init__(
        self,
        maxsize: int = L1_CACHE_MAX_ENTRIES,
        key_normalizer: Optional[Callable[[Any], Any]] = None,
    ) -> None:
        self._maxsize = max(1, int(maxsize))
        self._normalize = key_normalizer
        self._lock = threading.RLock()
        self._data: OrderedDict[Any, Any] = OrderedDict()

    def _key(self, key: Any) -> Any:
        return self._normalize(key) if self._normalize is not None else key

    def __getitem__(self, key: Any) -> Any:
        k = self._key(key)
        with self._lock:
            val = self._data[k]
            self._data.move_to_end(k)
            return val

    def get(self, key: Any, default: Any = None) -> Any:
        k = self._key(key)
        with self._lock:
            if k not in self._data:
                return default
            self._data.move_to_end(k)
            return self._data[k]

    def __setitem__(self, key: Any, value: Any) -> None:
        k = self._key(key)
        with self._lock:
            self._data[k] = value
            self._data.move_to_end(k)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def __delitem__(self, key: Any) -> None:
        k = self._key(key)
        with self._lock:
            del self._data[k]

    def pop(self, key: Any, *default: Any) -> Any:
        if len(default) > 1:
            raise TypeError(f"pop expected at most 2 arguments, got {1 + len(default)}")
        k = self._key(key)
        with self._lock:
            if default:
                return self._data.pop(k, default[0])
            return self._data.pop(k)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def evict_where(self, predicate: Callable[[Any], bool]) -> int:
        with self._lock:
            keys = [k for k in self._data.keys() if predicate(k)]
            for k in keys:
                self._data.pop(k, None)
            return len(keys)

    def __contains__(self, key: object) -> bool:
        k = self._key(key)
        with self._lock:
            return k in self._data

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    def __iter__(self) -> Iterator[Any]:
        with self._lock:
            return iter(list(self._data.keys()))


# L1 cache keyed by (resolved_db_key, normalized_media_path) -> (fingerprint, track_dicts)
_L1_CACHE: BoundedLRUCache = BoundedLRUCache(maxsize=L1_CACHE_MAX_ENTRIES)


def _copy_track_dicts(tracks: List[Dict]) -> List[Dict]:
    copied: List[Dict] = []
    for item in tracks:
        if isinstance(item, dict):
            d = dict(item)
            if isinstance(d.get("penalty_reasons"), list):
                d["penalty_reasons"] = list(d["penalty_reasons"])
            copied.append(d)
        else:
            copied.append(item)
    return copied


@functools.lru_cache(maxsize=64)
def _resolve_db_path_str(raw: str) -> str:
    try:
        return str(Path(raw).resolve())
    except OSError:
        return os.path.abspath(raw)


def _resolve_db_path(db_path: Path | str) -> str:
    return _resolve_db_path_str(os.fspath(db_path))


def _close_thread_connection() -> None:
    conn = getattr(_thread_local, "conn", None)
    _thread_local.conn = None
    _thread_local.db_key = None
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _open_connection(db_path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        pass
    return conn


@contextmanager
def _connect(db_path: Path = DB_FILE):
    db_key = _resolve_db_path(db_path)
    conn = getattr(_thread_local, "conn", None)
    current_key = getattr(_thread_local, "db_key", None)

    if conn is not None and current_key != db_key:
        _close_thread_connection()
        conn = None

    if conn is None:
        conn = _open_connection(db_path)
        _thread_local.conn = conn
        _thread_local.db_key = db_key

    try:
        yield conn, db_key
    except sqlite3.Error:
        _close_thread_connection()
        with _init_lock:
            _initialized_paths.discard(db_key)
        raise


def _ensure_table(conn: sqlite3.Connection, db_key: str) -> None:
    if db_key in _initialized_paths:
        return
    with _init_lock:
        if db_key in _initialized_paths:
            return
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS media_probe_cache (
                media_path TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                tracks TEXT NOT NULL,
                probed_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
        _initialized_paths.add(db_key)


def _evict_embedded_stat_cache(norm_key: str, raw_key: str) -> None:
    embedded_mod = sys.modules.get("integrations.embedded_subs")
    if embedded_mod is None:
        return
    stat_cache = getattr(embedded_mod, "_PROBE_STAT_CACHE", None)
    if stat_cache is not None:
        stat_cache.pop(norm_key, None)
        if raw_key != norm_key:
            stat_cache.pop(raw_key, None)


def _clear_embedded_stat_cache() -> None:
    embedded_mod = sys.modules.get("integrations.embedded_subs")
    if embedded_mod is None:
        return
    stat_cache = getattr(embedded_mod, "_PROBE_STAT_CACHE", None)
    if stat_cache is not None:
        stat_cache.clear()


def get(media_path: str, fingerprint: Optional[str], db_path: Path = DB_FILE) -> Optional[List[Dict]]:
    """Return the cached track dicts for ``media_path``, or None on a miss.

    Checks the bounded in-memory L1 cache before querying thread-local SQLite L2.
    Falls back to the legacy raw ``media_path`` key on reads so existing DB rows
    and backup remaps stay valid.

    A missing fingerprint (unstattable file) is always a miss: we cannot prove the
    cached entry still describes the file.
    """
    if not fingerprint:
        return None
    raw_key = str(media_path)
    norm_key = normalize_media_path(raw_key)
    db_key = _resolve_db_path(db_path)

    l1_entry = _L1_CACHE.get((db_key, norm_key))
    if l1_entry is not None and l1_entry[0] == fingerprint:
        return _copy_track_dicts(l1_entry[1])

    try:
        with _connect(db_path) as (conn, resolved_key):
            _ensure_table(conn, resolved_key)
            row = None
            if norm_key == raw_key:
                row = conn.execute(
                    "SELECT fingerprint, tracks FROM media_probe_cache WHERE media_path = ?",
                    (norm_key,),
                ).fetchone()
            else:
                rows = conn.execute(
                    "SELECT media_path, fingerprint, tracks FROM media_probe_cache WHERE media_path IN (?, ?)",
                    (norm_key, raw_key),
                ).fetchall()
                for candidate in rows:
                    if candidate["media_path"] == norm_key:
                        row = candidate
                        break
                if row is None and rows:
                    row = rows[0]

            if not row or row["fingerprint"] != fingerprint:
                return None
            tracks = json.loads(row["tracks"])
            _L1_CACHE[(resolved_key, norm_key)] = (fingerprint, _copy_track_dicts(tracks))
            return _copy_track_dicts(tracks)
    except (sqlite3.Error, json.JSONDecodeError) as e:
        logger.debug(f"Probe cache read failed for {media_path}: {e}")
        return None


def put(media_path: str, fingerprint: Optional[str], tracks: List[Dict],
        db_path: Path = DB_FILE) -> None:
    """Store the probe result in L1 and L2. Failures are swallowed — the cache is an
    optimisation, never a correctness dependency."""
    if not fingerprint:
        return
    raw_key = str(media_path)
    norm_key = normalize_media_path(raw_key)
    try:
        payload = json.dumps(tracks, ensure_ascii=False)
        with _connect(db_path) as (conn, resolved_key):
            _ensure_table(conn, resolved_key)
            conn.execute(
                """
                INSERT INTO media_probe_cache (media_path, fingerprint, tracks, probed_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(media_path) DO UPDATE SET
                    fingerprint = excluded.fingerprint,
                    tracks = excluded.tracks,
                    probed_at = excluded.probed_at
                """,
                (norm_key, fingerprint, payload, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
            _L1_CACHE[(resolved_key, norm_key)] = (fingerprint, _copy_track_dicts(tracks))
    except (sqlite3.Error, TypeError, ValueError) as e:
        logger.debug(f"Probe cache write failed for {media_path}: {e}")


def invalidate(media_path: str, db_path: Path = DB_FILE) -> None:
    """Drop the cached probe for one media file across both L1 memory and SQLite L2."""
    raw_key = str(media_path)
    norm_key = normalize_media_path(raw_key)
    db_key = _resolve_db_path(db_path)

    _L1_CACHE.pop((db_key, norm_key), None)
    if raw_key != norm_key:
        _L1_CACHE.pop((db_key, raw_key), None)
    _evict_embedded_stat_cache(norm_key, raw_key)

    try:
        with _connect(db_path) as (conn, resolved_key):
            _ensure_table(conn, resolved_key)
            if norm_key == raw_key:
                conn.execute("DELETE FROM media_probe_cache WHERE media_path = ?", (norm_key,))
            else:
                conn.execute(
                    "DELETE FROM media_probe_cache WHERE media_path IN (?, ?)",
                    (norm_key, raw_key),
                )
            conn.commit()
    except sqlite3.Error as e:
        logger.debug(f"Probe cache invalidate failed for {media_path}: {e}")


def clear(db_path: Path = DB_FILE) -> int:
    """Wipe both L1 memory and SQLite L2 cache (settings changed, ffmpeg newly installed, manual reset)."""
    db_key = _resolve_db_path(db_path)
    _L1_CACHE.evict_where(lambda key: isinstance(key, tuple) and key[0] == db_key)
    _clear_embedded_stat_cache()

    try:
        with _connect(db_path) as (conn, resolved_key):
            _ensure_table(conn, resolved_key)
            cursor = conn.execute("DELETE FROM media_probe_cache")
            conn.commit()
            return cursor.rowcount
    except sqlite3.Error as e:
        logger.warning(f"Probe cache clear failed: {e}")
        return 0


def get_or_probe_tracks(
    media_path: str,
    tools=None,
    *,
    config: Optional[Dict] = None,
    force_refresh: bool = False,
    raise_on_failure: bool = False,
    db_path: Path = DB_FILE,
    dir_entry: Optional[os.DirEntry] = None,
    fingerprint: Optional[str] = None,
) -> List[Any]:
    """Unified probe facade: single stat (or reused ``dir_entry``/``fingerprint``), L1/L2 lookup, ``ffprobe`` on miss, write-back.

    - Skips ``ffprobe`` when ``media_path`` cannot be stated (``fingerprint`` is ``None``).
    - Calls ``embedded_subs.probe_subtitle_tracks(..., raise_on_failure=True)`` on misses
      and never writes to L1 or SQLite when ``ProbeFailed`` is raised.
    - Routes cache reads and writes through ``media_probe_cache.get`` and
      ``media_probe_cache.put`` so existing test monkeypatches remain effective.
    """
    from integrations import embedded_subs

    tools = tools or embedded_subs.resolve_tools(config)
    if not tools:
        return []

    fingerprint = compute_fingerprint(
        media_path,
        dir_entry=dir_entry,
        fingerprint=fingerprint,
    )
    if fingerprint is None:
        if raise_on_failure:
            raise embedded_subs.ProbeFailed(f"Media file cannot be stated: {media_path}")
        return []

    if force_refresh:
        invalidate(media_path, db_path=db_path)
    else:
        cached = get(media_path, fingerprint, db_path=db_path)
        if cached is not None:
            return [embedded_subs.SubtitleTrack.from_dict(t) for t in cached]

    try:
        tracks = embedded_subs.probe_subtitle_tracks(
            media_path,
            tools,
            config=config,
            force_refresh=True,
            raise_on_failure=True,
            fingerprint=fingerprint,
        )
    except embedded_subs.ProbeFailed:
        if raise_on_failure:
            raise
        return []

    put(media_path, fingerprint, embedded_subs.describe_candidates(tracks), db_path=db_path)
    return tracks
