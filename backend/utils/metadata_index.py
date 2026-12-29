"""
Episode metadata index (Plan 03) — an additive SQLite acceleration layer.

The JSON files remain the source of truth; this index is kept in sync on writes so
that "what's untranslated / stale across the library" is a single indexed query
instead of walking the filesystem and opening thousands of small JSON files.

All operations are best-effort: any error is swallowed so indexing can never break a
save, and callers fall back to a filesystem scan when the index is empty/unavailable.
"""

import functools
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, List, Dict, Optional, Sequence, Set, Tuple, Union

from utils.paths import DB_FILE

logger = logging.getLogger(__name__)

_thread_local = threading.local()
_init_lock = threading.Lock()
_init_gen = 0
# Bump whenever _normalize_line changes so stale episode_line_counts re-index automatically.
LINE_NORMALIZER_VERSION = 2
# Per-project cap on staged single-occurrence TM lines; oldest episodes are evicted first.
DEFAULT_STAGED_TM_MAX_ROWS_PER_PROJECT = 10_000
_staged_ts_lock = threading.Lock()
_last_staged_at = 0.0


def _next_staged_at() -> float:
    """Return a strictly increasing epoch timestamp for deterministic oldest-episode eviction."""
    global _last_staged_at
    with _staged_ts_lock:
        now = time.time()
        if now <= _last_staged_at:
            now = _last_staged_at + 1e-6
        _last_staged_at = now
        return now


@functools.lru_cache(maxsize=64)
def _resolve_db_path_str(raw: str) -> str:
    try:
        return str(Path(raw).resolve())
    except OSError:
        return os.path.abspath(raw)


def _resolve_db_path(db_path: Union[Path, str]) -> str:
    return _resolve_db_path_str(os.fspath(db_path))


def _close_thread_connection() -> None:
    conn = getattr(_thread_local, "conn", None)
    _thread_local.conn = None
    _thread_local.db_key = None
    _thread_local.init_gen = None
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _open_connection(db_path: Union[Path, str]) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        # busy_timeout is per-connection and cheap. WAL/synchronous are DB-level and
        # persistent — set once in _init, NOT here (PRAGMA journal_mode takes a write
        # lock, so running it on every connection causes contention with the live server).
        conn.execute("PRAGMA busy_timeout=30000")
    except Exception:
        pass
    return conn


@contextmanager
def _conn():
    db_path = DB_FILE
    db_key = _resolve_db_path(db_path)
    init_gen = _init_gen
    conn = getattr(_thread_local, "conn", None)
    current_key = getattr(_thread_local, "db_key", None)
    current_gen = getattr(_thread_local, "init_gen", None)

    if conn is not None and (current_key != db_key or current_gen != init_gen):
        _close_thread_connection()
        conn = None

    if conn is None:
        conn = _open_connection(db_path)
        _thread_local.conn = conn
        _thread_local.db_key = db_key
        _thread_local.init_gen = init_gen

    try:
        yield conn
    except sqlite3.Error:
        _close_thread_connection()
        raise
    except Exception:
        try:
            if conn.in_transaction:
                conn.rollback()
        except Exception:
            _close_thread_connection()
        raise


def _init():
    global _init_gen
    with _init_lock:
        _init_gen += 1
    _close_thread_connection()
    try:
        with _conn() as c:
            try:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("PRAGMA synchronous=NORMAL")
            except Exception:
                pass
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS episodes_index (
                    project TEXT NOT NULL,
                    episode TEXT NOT NULL,
                    has_target INTEGER DEFAULT 0,
                    translated INTEGER DEFAULT 0,
                    src_fp TEXT,
                    translated_fp TEXT,
                    original_exists INTEGER DEFAULT 0,
                    disabled INTEGER DEFAULT 0,
                    arr_secondary_of TEXT,
                    line_count INTEGER,
                    auto_repaired_count INTEGER,
                    media_path TEXT,
                    PRIMARY KEY (project, episode)
                )
                """
            )
            c.execute("CREATE INDEX IF NOT EXISTS idx_ei_untranslated ON episodes_index(disabled, has_target, original_exists)")
            # needs_review count column (added later) — ALTER for existing DBs.
            cols = [r[1] for r in c.execute("PRAGMA table_info(episodes_index)")]
            if "needs_review" not in cols:
                c.execute("ALTER TABLE episodes_index ADD COLUMN needs_review INTEGER DEFAULT 0")
            if "arr_secondary_of" not in cols:
                c.execute("ALTER TABLE episodes_index ADD COLUMN arr_secondary_of TEXT")
            if "line_count" not in cols:
                c.execute("ALTER TABLE episodes_index ADD COLUMN line_count INTEGER")
            if "auto_repaired_count" not in cols:
                c.execute("ALTER TABLE episodes_index ADD COLUMN auto_repaired_count INTEGER")
            if "media_path" not in cols:
                c.execute("ALTER TABLE episodes_index ADD COLUMN media_path TEXT")
            c.execute("CREATE INDEX IF NOT EXISTS idx_ei_review ON episodes_index(disabled, needs_review, project, episode)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_ei_translated ON episodes_index(disabled, translated, project, episode)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_ei_project_untranslated ON episodes_index(project, disabled, original_exists, has_target, episode)")
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_ei_stale "
                "ON episodes_index(disabled, original_exists, has_target, project, episode, translated_fp, src_fp) "
                "WHERE disabled=0 AND original_exists=1 AND has_target=1 "
                "AND translated_fp IS NOT NULL AND src_fp IS NOT NULL AND translated_fp <> src_fp"
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS projects_index (
                    projects_root TEXT NOT NULL,
                    name TEXT NOT NULL,
                    show_name TEXT,
                    type TEXT,
                    arr_source,
                    arr_media_type TEXT,
                    target_language TEXT,
                    parent_project TEXT,
                    arr_last_sync TEXT,
                    translation_priority TEXT,
                    arr_disabled INTEGER DEFAULT 0,
                    arr_total_episodes INTEGER,
                    arr_translated_episodes INTEGER,
                    arr_tvdb_id TEXT,
                    arr_tmdb_id TEXT,
                    arr_imdb_id TEXT,
                    arr_year INTEGER,
                    arr_radarr_id TEXT,
                    PRIMARY KEY (projects_root, name)
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS projects_index_radarr_stale (
                    projects_root TEXT PRIMARY KEY
                )
                """
            )
            pcols = [r[1] for r in c.execute("PRAGMA table_info(projects_index)")]
            if "arr_tvdb_id" not in pcols:
                c.execute("ALTER TABLE projects_index ADD COLUMN arr_tvdb_id TEXT")
            if "arr_tmdb_id" not in pcols:
                c.execute("ALTER TABLE projects_index ADD COLUMN arr_tmdb_id TEXT")
            if "arr_imdb_id" not in pcols:
                c.execute("ALTER TABLE projects_index ADD COLUMN arr_imdb_id TEXT")
            if "arr_year" not in pcols:
                c.execute("ALTER TABLE projects_index ADD COLUMN arr_year INTEGER")
            if "arr_radarr_id" not in pcols:
                c.execute("ALTER TABLE projects_index ADD COLUMN arr_radarr_id TEXT")
                c.execute(
                    "INSERT OR IGNORE INTO projects_index_radarr_stale (projects_root) "
                    "SELECT DISTINCT projects_root FROM projects_index"
                )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_pi_root_parent "
                "ON projects_index(projects_root, parent_project, name)"
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_pi_root_radarr "
                "ON projects_index(projects_root, arr_radarr_id, name)"
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS episode_line_counts (
                    projects_root TEXT NOT NULL,
                    project TEXT NOT NULL,
                    episode TEXT NOT NULL,
                    norm_line TEXT NOT NULL,
                    cnt INTEGER NOT NULL,
                    PRIMARY KEY (projects_root, project, episode, norm_line)
                )
                """
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_elc_project_line "
                "ON episode_line_counts(projects_root, project, norm_line, cnt)"
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS episode_line_index_state (
                    projects_root TEXT NOT NULL,
                    project TEXT NOT NULL,
                    episode TEXT NOT NULL,
                    norm_version INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (projects_root, project, episode)
                )
                """
            )
            el_cols = [r[1] for r in c.execute("PRAGMA table_info(episode_line_index_state)")]
            if "norm_version" not in el_cols:
                c.execute("ALTER TABLE episode_line_index_state ADD COLUMN norm_version INTEGER NOT NULL DEFAULT 1")
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS tm_staged_lines (
                    projects_root TEXT NOT NULL,
                    project TEXT NOT NULL,
                    lang_code TEXT NOT NULL,
                    norm_line TEXT NOT NULL,
                    norm_speaker TEXT NOT NULL,
                    episode TEXT NOT NULL,
                    source TEXT NOT NULL,
                    target TEXT NOT NULL,
                    character TEXT NOT NULL DEFAULT '',
                    staged_at REAL NOT NULL,
                    PRIMARY KEY (projects_root, project, lang_code, norm_line, norm_speaker)
                )
                """
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_tsl_episode "
                "ON tm_staged_lines(projects_root, project, episode)"
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_tsl_project_staged_at "
                "ON tm_staged_lines(projects_root, project, staged_at, episode)"
            )
            c.commit()
    except Exception as e:
        logger.warning(f"metadata_index init failed: {e}")


_init()


def set_review_count(project: str, episode: str, count: int) -> None:
    """Update just the needs_review count for an episode (used by the one-time seed scan)."""
    try:
        with _conn() as c:
            c.execute("UPDATE episodes_index SET needs_review=? WHERE project=? AND episode=?",
                      (int(count or 0), project, episode))
            c.commit()
    except Exception:
        pass


def set_review_counts_batch(rows: Sequence[Tuple[str, str, int]]) -> int:
    """Update needs_review counts for multiple ``(project, episode, count)`` rows in one transaction."""
    params = [(int(count or 0), project, episode) for project, episode, count in rows]
    if not params:
        return 0
    try:
        with _conn() as c:
            c.executemany(
                "UPDATE episodes_index SET needs_review=? WHERE project=? AND episode=?",
                params,
            )
            c.commit()
        return len(params)
    except Exception as e:
        logger.debug(f"metadata_index set_review_counts_batch failed: {e}")
        return 0


def _extract_media_path(meta: Dict) -> str:
    """Extract media path with the exact precedence of skip_marker.episode_skipped."""
    raw = meta.get("arr_media_path") or meta.get("media_path") or meta.get("video_path")
    return str(raw) if raw else ""


def list_with_review(project: Optional[str] = None) -> List[Tuple[str, str]]:
    """Episodes that have at least one needs_review line — the only ones the review scan
    must open. Returns [] when nothing is flagged (instant)."""
    try:
        with _conn() as c:
            sql = "SELECT project, episode FROM episodes_index WHERE needs_review > 0 AND disabled = 0"
            params: list = []
            if project is not None:
                sql += " AND project = ?"
                params.append(project)
            sql += " ORDER BY project, episode"
            return [(r["project"], r["episode"]) for r in c.execute(sql, params).fetchall()]
    except Exception as e:
        logger.warning(f"metadata_index list_with_review failed: {e}")
        return []


def list_with_review_counts(project: Optional[str] = None) -> List[Tuple[str, str, int]]:
    """Episodes that have at least one needs_review line along with their indexed
    ``needs_review`` count, deterministically ordered by ``(project, episode)``."""
    try:
        with _conn() as c:
            sql = (
                "SELECT project, episode, needs_review "
                "FROM episodes_index "
                "WHERE needs_review > 0 AND disabled = 0"
            )
            params: list = []
            if project is not None:
                sql += " AND project = ?"
                params.append(project)
            sql += " ORDER BY project, episode"
            return [
                (r["project"], r["episode"], int(r["needs_review"] or 0))
                for r in c.execute(sql, params).fetchall()
            ]
    except Exception as e:
        logger.warning(f"metadata_index list_with_review_counts failed: {e}")
        return []


def count_review(project: Optional[str] = None) -> int:
    """Total needs_review lines across the library — a single indexed SUM(), so the
    TopBar badge can poll a count without loading (or serializing) any episode data."""
    try:
        with _conn() as c:
            sql = "SELECT COALESCE(SUM(needs_review), 0) AS n FROM episodes_index WHERE disabled = 0"
            params: list = []
            if project is not None:
                sql += " AND project = ?"
                params.append(project)
            row = c.execute(sql, params).fetchone()
            return int(row["n"]) if row else 0
    except Exception as e:
        logger.warning(f"metadata_index count_review failed: {e}")
        return 0


def upsert(
    project: str,
    episode: str,
    meta: Dict,
    original_exists: bool,
    disabled: bool,
    *,
    review_count: Optional[int] = None,
) -> None:
    try:
        meta = meta or {}
        line_count = _optional_int(meta.get("line_count"))
        auto_repaired_count = _optional_int(meta.get("auto_repaired_count"))
        media_path = _extract_media_path(meta)
        effective_review: Optional[int]
        if review_count is not None:
            effective_review = int(review_count)
        elif "needs_review_count" in meta and meta.get("needs_review_count") is not None:
            effective_review = _optional_int(meta.get("needs_review_count"))
        else:
            effective_review = None
        with _conn() as c:
            c.execute(
                """
                INSERT INTO episodes_index (
                    project, episode, has_target, translated, src_fp, translated_fp,
                    original_exists, disabled, needs_review, arr_secondary_of, line_count,
                    auto_repaired_count, media_path
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 0), ?, ?, COALESCE(?, 0), ?)
                ON CONFLICT(project, episode) DO UPDATE SET
                    has_target=excluded.has_target, translated=excluded.translated,
                    src_fp=excluded.src_fp, translated_fp=excluded.translated_fp,
                    original_exists=excluded.original_exists, disabled=excluded.disabled,
                    needs_review=CASE WHEN ? IS NOT NULL THEN excluded.needs_review ELSE episodes_index.needs_review END,
                    arr_secondary_of=excluded.arr_secondary_of,
                    line_count=COALESCE(excluded.line_count, episodes_index.line_count),
                    auto_repaired_count=CASE WHEN ? IS NOT NULL THEN excluded.auto_repaired_count ELSE episodes_index.auto_repaired_count END,
                    media_path=excluded.media_path
                """,
                (
                    project, episode,
                    1 if meta.get("arr_has_target") else 0,
                    1 if meta.get("translated") else 0,
                    meta.get("arr_sub_fingerprint"),
                    meta.get("arr_translated_from_fingerprint"),
                    1 if original_exists else 0,
                    1 if disabled else 0,
                    effective_review,
                    meta.get("arr_secondary_of"),
                    line_count,
                    auto_repaired_count,
                    media_path,
                    effective_review,
                    auto_repaired_count,
                ),
            )
            c.commit()
    except Exception as e:
        logger.debug(f"metadata_index upsert failed for {project}/{episode}: {e}")


def remove(project: str, episode: str) -> None:
    try:
        with _conn() as c:
            c.execute("DELETE FROM episodes_index WHERE project=? AND episode=?", (project, episode))
            c.commit()
    except Exception:
        pass


def remove_project(project: str, projects_root: Optional[str] = None) -> None:
    try:
        with _conn() as c:
            c.execute("DELETE FROM episodes_index WHERE project=?", (project,))
            if projects_root is not None:
                c.execute(
                    "DELETE FROM projects_index WHERE projects_root=? AND name=?",
                    (projects_root, project),
                )
                c.execute(
                    "DELETE FROM episode_line_counts WHERE projects_root=? AND project=?",
                    (projects_root, project),
                )
                c.execute(
                    "DELETE FROM episode_line_index_state WHERE projects_root=? AND project=?",
                    (projects_root, project),
                )
                c.execute(
                    "DELETE FROM tm_staged_lines WHERE projects_root=? AND project=?",
                    (projects_root, project),
                )
            else:
                c.execute("DELETE FROM projects_index WHERE name=?", (project,))
                c.execute("DELETE FROM episode_line_counts WHERE project=?", (project,))
                c.execute("DELETE FROM episode_line_index_state WHERE project=?", (project,))
                c.execute("DELETE FROM tm_staged_lines WHERE project=?", (project,))
            c.commit()
    except Exception:
        pass


def upsert_episode_line_counts(
    projects_root: str,
    project: str,
    episode: str,
    line_counts: Dict[str, int],
) -> bool:
    """Replace normalized line counts for one episode and mark it indexed (best-effort)."""
    try:
        rows = [
            (projects_root, project, episode, norm_line, int(cnt))
            for norm_line, cnt in (line_counts or {}).items()
            if norm_line and int(cnt or 0) > 0
        ]
        with _conn() as c:
            c.execute(
                "DELETE FROM episode_line_counts WHERE projects_root=? AND project=? AND episode=?",
                (projects_root, project, episode),
            )
            if rows:
                c.executemany(
                    """
                    INSERT INTO episode_line_counts (projects_root, project, episode, norm_line, cnt)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    rows,
                )
            c.execute(
                """
                INSERT OR REPLACE INTO episode_line_index_state (projects_root, project, episode, norm_version)
                VALUES (?, ?, ?, ?)
                """,
                (projects_root, project, episode, LINE_NORMALIZER_VERSION),
            )
            c.commit()
        return True
    except Exception as e:
        logger.debug(f"metadata_index upsert_episode_line_counts failed for {project}/{episode}: {e}")
        return False


def upsert_many_episode_line_counts(
    projects_root: str,
    project: str,
    per_episode_counts: Dict[str, Dict[str, int]],
) -> bool:
    """Batch-replace normalized line counts for multiple episodes in one transaction (best-effort)."""
    if not per_episode_counts:
        return True
    try:
        episodes = list(per_episode_counts.keys())
        rows = [
            (projects_root, project, episode, norm_line, int(cnt))
            for episode, counts in per_episode_counts.items()
            for norm_line, cnt in (counts or {}).items()
            if norm_line and int(cnt or 0) > 0
        ]
        state_rows = [(projects_root, project, episode, LINE_NORMALIZER_VERSION) for episode in episodes]
        with _conn() as c:
            for start in range(0, len(episodes), 500):
                chunk = episodes[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                c.execute(
                    f"DELETE FROM episode_line_counts "
                    f"WHERE projects_root=? AND project=? AND episode IN ({placeholders})",
                    [projects_root, project, *chunk],
                )
            if rows:
                c.executemany(
                    """
                    INSERT INTO episode_line_counts (projects_root, project, episode, norm_line, cnt)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    rows,
                )
            c.executemany(
                """
                INSERT OR REPLACE INTO episode_line_index_state (projects_root, project, episode, norm_version)
                VALUES (?, ?, ?, ?)
                """,
                state_rows,
            )
            c.commit()
        return True
    except Exception as e:
        logger.debug(f"metadata_index upsert_many_episode_line_counts failed for {project}: {e}")
        return False


def remove_episode_line_counts(projects_root: str, project: str, episode: str) -> None:
    """Remove normalized line counts and indexed state for one episode (best-effort)."""
    try:
        with _conn() as c:
            c.execute(
                "DELETE FROM episode_line_counts WHERE projects_root=? AND project=? AND episode=?",
                (projects_root, project, episode),
            )
            c.execute(
                "DELETE FROM episode_line_index_state WHERE projects_root=? AND project=? AND episode=?",
                (projects_root, project, episode),
            )
            c.commit()
    except Exception as e:
        logger.debug(f"metadata_index remove_episode_line_counts failed for {project}/{episode}: {e}")


def rename_episode_line_counts(
    projects_root: str,
    project: str,
    old_episode: str,
    new_episode: str,
) -> None:
    """Move normalized line counts and indexed state when an episode is renamed (best-effort)."""
    try:
        with _conn() as c:
            c.execute(
                "DELETE FROM episode_line_counts WHERE projects_root=? AND project=? AND episode=?",
                (projects_root, project, new_episode),
            )
            c.execute(
                "DELETE FROM episode_line_index_state WHERE projects_root=? AND project=? AND episode=?",
                (projects_root, project, new_episode),
            )
            c.execute(
                "UPDATE episode_line_counts SET episode=? WHERE projects_root=? AND project=? AND episode=?",
                (new_episode, projects_root, project, old_episode),
            )
            c.execute(
                "UPDATE episode_line_index_state SET episode=? WHERE projects_root=? AND project=? AND episode=?",
                (new_episode, projects_root, project, old_episode),
            )
            c.commit()
    except Exception as e:
        logger.debug(
            f"metadata_index rename_episode_line_counts failed for {project}/{old_episode}->{new_episode}: {e}"
        )


def list_indexed_line_episodes(projects_root: str, project: str) -> Optional[Set[str]]:
    """Return the set of episodes whose line counts are indexed at the current normalizer version.

    Returns None on SQLite error so callers can fall back to an on-disk scan.
    """
    try:
        with _conn() as c:
            rows = c.execute(
                """
                SELECT episode
                FROM episode_line_index_state
                WHERE projects_root=? AND project=? AND norm_version=?
                """,
                (projects_root, project, LINE_NORMALIZER_VERSION),
            ).fetchall()
            return {r["episode"] for r in rows}
    except Exception as e:
        logger.warning(f"metadata_index list_indexed_line_episodes failed for {project}: {e}")
        return None


def get_project_line_frequencies(projects_root: str, project: str) -> Optional[Dict[str, int]]:
    """Aggregate normalized line frequencies across all indexed episodes of a project.

    Returns None on SQLite error so callers can fall back to an on-disk scan.
    """
    try:
        with _conn() as c:
            rows = c.execute(
                """
                SELECT c.norm_line, SUM(c.cnt) AS total
                FROM episode_line_counts c
                INNER JOIN episode_line_index_state s
                    ON s.projects_root = c.projects_root
                   AND s.project = c.project
                   AND s.episode = c.episode
                WHERE c.projects_root=? AND c.project=? AND s.norm_version=?
                GROUP BY c.norm_line
                """,
                (projects_root, project, LINE_NORMALIZER_VERSION),
            ).fetchall()
            return {r["norm_line"]: int(r["total"]) for r in rows}
    except Exception as e:
        logger.warning(f"metadata_index get_project_line_frequencies failed for {project}: {e}")
        return None


def _norm_lang_code(lang_code: Optional[str]) -> str:
    return str(lang_code or "").strip().lower()


def upsert_staged_tm_lines(
    projects_root: str,
    project: str,
    lang_code: str,
    episode: str,
    rows: Sequence[Tuple[str, str, str, str, str]],
    *,
    max_rows_per_project: int = DEFAULT_STAGED_TM_MAX_ROWS_PER_PROJECT,
    staged_at: Optional[float] = None,
) -> int:
    """Replace staged single-occurrence TM candidates for one episode and enforce per-project cap.

    Each entry in ``rows`` is ``(norm_line, norm_speaker, source, target, character)``.
    When total staged rows for ``(projects_root, project)`` exceed ``max_rows_per_project``,
    evicts whole oldest episodes first (by ``MAX(staged_at)`` ascending) and trims excess
    rows if a single episode alone exceeds the cap. Best-effort and non-fatal.
    """
    norm_lang = _norm_lang_code(lang_code)
    if not project or not norm_lang or not episode:
        return 0
    ts = float(staged_at) if staged_at is not None else _next_staged_at()

    dedup: Dict[Tuple[str, str], Tuple[str, str, str]] = {}
    for norm_line, norm_speaker, source, target, character in rows or ():
        nl = str(norm_line or "").strip()
        src = str(source or "").strip()
        tgt = str(target or "").strip()
        if not nl or not src or not tgt:
            continue
        ns = str(norm_speaker or "").strip().lower()
        ch = str(character or "").strip()
        dedup[(nl, ns)] = (src, tgt, ch)

    params = [
        (projects_root, project, norm_lang, nl, ns, episode, src, tgt, ch, ts)
        for (nl, ns), (src, tgt, ch) in dedup.items()
    ]

    try:
        with _conn() as c:
            c.execute(
                "DELETE FROM tm_staged_lines "
                "WHERE projects_root=? AND project=? AND lang_code=? AND episode=?",
                (projects_root, project, norm_lang, episode),
            )
            if params:
                c.executemany(
                    """
                    INSERT INTO tm_staged_lines (
                        projects_root, project, lang_code, norm_line, norm_speaker,
                        episode, source, target, character, staged_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(projects_root, project, lang_code, norm_line, norm_speaker)
                    DO UPDATE SET
                        episode=excluded.episode,
                        source=excluded.source,
                        target=excluded.target,
                        character=excluded.character,
                        staged_at=excluded.staged_at
                    """,
                    params,
                )

            cap = int(max_rows_per_project) if max_rows_per_project is not None else 0
            if cap > 0:
                total = int(
                    c.execute(
                        "SELECT COUNT(*) FROM tm_staged_lines WHERE projects_root=? AND project=?",
                        (projects_root, project),
                    ).fetchone()[0]
                )
                if total > cap:
                    ep_rows = c.execute(
                        """
                        SELECT episode, MAX(staged_at) AS latest_ts, COUNT(*) AS cnt
                        FROM tm_staged_lines
                        WHERE projects_root=? AND project=?
                        GROUP BY episode
                        ORDER BY latest_ts ASC, episode ASC
                        """,
                        (projects_root, project),
                    ).fetchall()
                    evict_episodes: List[str] = []
                    for er in ep_rows:
                        if total <= cap:
                            break
                        if er["episode"] == episode and len(ep_rows) > 1:
                            continue
                        evict_episodes.append(er["episode"])
                        total -= int(er["cnt"])
                    if evict_episodes:
                        for start in range(0, len(evict_episodes), 500):
                            chunk = evict_episodes[start : start + 500]
                            placeholders = ",".join("?" for _ in chunk)
                            c.execute(
                                f"DELETE FROM tm_staged_lines "
                                f"WHERE projects_root=? AND project=? AND episode IN ({placeholders})",
                                [projects_root, project, *chunk],
                            )
                    if total > cap:
                        overflow = total - cap
                        c.execute(
                            """
                            DELETE FROM tm_staged_lines
                            WHERE rowid IN (
                                SELECT rowid FROM tm_staged_lines
                                WHERE projects_root=? AND project=?
                                ORDER BY staged_at ASC, norm_line ASC, norm_speaker ASC
                                LIMIT ?
                            )
                            """,
                            (projects_root, project, overflow),
                        )
            c.commit()
        return len(params)
    except Exception as e:
        logger.debug(f"metadata_index upsert_staged_tm_lines failed for {project}/{episode}: {e}")
        return 0


def find_staged_tm_lines(
    projects_root: str,
    project: str,
    lang_code: str,
    norm_lines: Sequence[str],
    *,
    exclude_episode: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return staged rows for ``(projects_root, project, lang_code)`` matching ``norm_lines``.

    Excludes rows staged by ``exclude_episode`` when provided so an episode never
    self-promotes its own single-occurrence lines. Best-effort: returns ``[]`` on error.
    """
    norm_lang = _norm_lang_code(lang_code)
    unique_lines = list(dict.fromkeys(str(nl).strip() for nl in (norm_lines or ()) if str(nl or "").strip()))
    if not project or not norm_lang or not unique_lines:
        return []
    try:
        out: List[Dict[str, Any]] = []
        with _conn() as c:
            for start in range(0, len(unique_lines), 500):
                chunk = unique_lines[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                if exclude_episode:
                    sql = (
                        f"SELECT norm_line, norm_speaker, episode, source, target, character, staged_at "
                        f"FROM tm_staged_lines "
                        f"WHERE projects_root=? AND project=? AND lang_code=? "
                        f"AND episode <> ? AND norm_line IN ({placeholders}) "
                        f"ORDER BY staged_at ASC"
                    )
                    q_params: list = [projects_root, project, norm_lang, exclude_episode, *chunk]
                else:
                    sql = (
                        f"SELECT norm_line, norm_speaker, episode, source, target, character, staged_at "
                        f"FROM tm_staged_lines "
                        f"WHERE projects_root=? AND project=? AND lang_code=? "
                        f"AND norm_line IN ({placeholders}) "
                        f"ORDER BY staged_at ASC"
                    )
                    q_params = [projects_root, project, norm_lang, *chunk]
                for r in c.execute(sql, q_params).fetchall():
                    out.append(
                        {
                            "norm_line": r["norm_line"],
                            "norm_speaker": r["norm_speaker"],
                            "episode": r["episode"],
                            "source": r["source"],
                            "target": r["target"],
                            "character": r["character"],
                            "staged_at": r["staged_at"],
                        }
                    )
        return out
    except Exception as e:
        logger.debug(f"metadata_index find_staged_tm_lines failed for {project}: {e}")
        return []


def remove_staged_tm_lines(
    projects_root: str,
    project: str,
    lang_code: str,
    keys: Sequence[Tuple[str, str]],
) -> int:
    """Remove specific promoted ``(norm_line, norm_speaker)`` rows (best-effort)."""
    norm_lang = _norm_lang_code(lang_code)
    params = [
        (projects_root, project, norm_lang, str(nl), str(ns))
        for nl, ns in (keys or ())
        if nl
    ]
    if not project or not norm_lang or not params:
        return 0
    try:
        with _conn() as c:
            c.executemany(
                """
                DELETE FROM tm_staged_lines
                WHERE projects_root=? AND project=? AND lang_code=?
                  AND norm_line=? AND norm_speaker=?
                """,
                params,
            )
            c.commit()
        return len(params)
    except Exception as e:
        logger.debug(f"metadata_index remove_staged_tm_lines failed for {project}: {e}")
        return 0


def remove_staged_tm_lines_for_episode(projects_root: str, project: str, episode: str) -> None:
    """Remove all staged TM rows belonging to one episode across all languages (best-effort)."""
    try:
        with _conn() as c:
            c.execute(
                "DELETE FROM tm_staged_lines WHERE projects_root=? AND project=? AND episode=?",
                (projects_root, project, episode),
            )
            c.commit()
    except Exception as e:
        logger.debug(f"metadata_index remove_staged_tm_lines_for_episode failed for {project}/{episode}: {e}")


def rename_staged_tm_lines_episode(
    projects_root: str,
    project: str,
    old_episode: str,
    new_episode: str,
) -> None:
    """Update staged TM episode attribution when an episode is renamed (best-effort)."""
    if not old_episode or not new_episode or old_episode == new_episode:
        return
    try:
        with _conn() as c:
            c.execute(
                "DELETE FROM tm_staged_lines WHERE projects_root=? AND project=? AND episode=?",
                (projects_root, project, new_episode),
            )
            c.execute(
                "UPDATE tm_staged_lines SET episode=? WHERE projects_root=? AND project=? AND episode=?",
                (new_episode, projects_root, project, old_episode),
            )
            c.commit()
    except Exception as e:
        logger.debug(
            f"metadata_index rename_staged_tm_lines_episode failed for {project}/{old_episode}->{new_episode}: {e}"
        )


def clear_staged_tm_lines(
    projects_root: str,
    project: str,
    lang_code: Optional[str] = None,
) -> None:
    """Clear staged TM rows for a project (optionally scoped to one target language, best-effort)."""
    try:
        with _conn() as c:
            if lang_code is not None and str(lang_code).strip():
                c.execute(
                    "DELETE FROM tm_staged_lines WHERE projects_root=? AND project=? AND lang_code=?",
                    (projects_root, project, _norm_lang_code(lang_code)),
                )
            else:
                c.execute(
                    "DELETE FROM tm_staged_lines WHERE projects_root=? AND project=?",
                    (projects_root, project),
                )
            c.commit()
    except Exception as e:
        logger.debug(f"metadata_index clear_staged_tm_lines failed for {project}: {e}")


def count_staged_tm_lines(
    projects_root: str,
    project: str,
    lang_code: Optional[str] = None,
) -> int:
    """Count staged TM rows for a project (optionally scoped to one target language, best-effort)."""
    try:
        with _conn() as c:
            if lang_code is not None and str(lang_code).strip():
                row = c.execute(
                    "SELECT COUNT(*) FROM tm_staged_lines WHERE projects_root=? AND project=? AND lang_code=?",
                    (projects_root, project, _norm_lang_code(lang_code)),
                ).fetchone()
            else:
                row = c.execute(
                    "SELECT COUNT(*) FROM tm_staged_lines WHERE projects_root=? AND project=?",
                    (projects_root, project),
                ).fetchone()
            return int(row[0]) if row else 0
    except Exception as e:
        logger.debug(f"metadata_index count_staged_tm_lines failed for {project}: {e}")
        return 0


def _optional_str(value) -> Optional[str]:
    if not value:
        return None
    text = str(value).strip()
    return text if text else None


def _optional_int(value) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _normalize_radarr_id(value) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text if text else None


def _project_summary_row(projects_root: str, name: str, meta: Dict) -> Tuple:
    """Build a projects_index parameter tuple from project metadata."""
    from utils.storage_modules.project_store import resolve_project_priority
    prio = resolve_project_priority(meta)
    arr_disabled = 1 if prio == "ignored" else 0
    arr_source = meta.get("arr_source")
    if isinstance(arr_source, bool):
        arr_source = 1 if arr_source else 0
    total_eps = meta.get("arr_total_episodes")
    translated_eps = meta.get("arr_translated_episodes")
    return (
        projects_root,
        name,
        meta.get("show_name"),
        meta.get("type"),
        arr_source,
        meta.get("arr_media_type"),
        meta.get("target_language"),
        meta.get("parent_project"),
        meta.get("arr_last_sync"),
        prio,
        arr_disabled,
        int(total_eps) if total_eps is not None else None,
        int(translated_eps) if translated_eps is not None else None,
        _optional_str(meta.get("arr_tvdb_id")),
        _optional_str(meta.get("arr_tmdb_id")),
        _optional_str(meta.get("arr_imdb_id")),
        _optional_int(meta.get("arr_year")),
        _normalize_radarr_id(meta.get("arr_radarr_id")),
    )


def upsert_project(projects_root: str, name: str, meta: Dict) -> None:
    """Best-effort upsert of a single project summary row into projects_index."""
    try:
        row = _project_summary_row(projects_root, name, meta or {})
        with _conn() as c:
            c.execute(
                """
                INSERT INTO projects_index (
                    projects_root, name, show_name, type, arr_source, arr_media_type,
                    target_language, parent_project, arr_last_sync, translation_priority,
                    arr_disabled, arr_total_episodes, arr_translated_episodes,
                    arr_tvdb_id, arr_tmdb_id, arr_imdb_id, arr_year, arr_radarr_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(projects_root, name) DO UPDATE SET
                    show_name=excluded.show_name,
                    type=excluded.type,
                    arr_source=excluded.arr_source,
                    arr_media_type=excluded.arr_media_type,
                    target_language=excluded.target_language,
                    parent_project=excluded.parent_project,
                    arr_last_sync=excluded.arr_last_sync,
                    translation_priority=excluded.translation_priority,
                    arr_disabled=excluded.arr_disabled,
                    arr_total_episodes=excluded.arr_total_episodes,
                    arr_translated_episodes=excluded.arr_translated_episodes,
                    arr_tvdb_id=excluded.arr_tvdb_id,
                    arr_tmdb_id=excluded.arr_tmdb_id,
                    arr_imdb_id=excluded.arr_imdb_id,
                    arr_year=excluded.arr_year,
                    arr_radarr_id=excluded.arr_radarr_id
                """,
                row,
            )
            c.commit()
    except Exception as e:
        logger.debug(f"metadata_index upsert_project failed for {name}: {e}")


def batch_update_arr_last_sync(projects_root: str, items: Sequence[Tuple[str, str]]) -> int:
    """Best-effort batched update of arr_last_sync in projects_index in one SQLite transaction.

    ``items`` is a sequence of ``(project_name, arr_last_sync)`` tuples.
    Returns the number of updated rows (or 0 on empty input / error).
    """
    if not items:
        return 0
    try:
        rows = [(ts, projects_root, name) for name, ts in items if name and ts]
        if not rows:
            return 0
        with _conn() as c:
            cur = c.executemany(
                "UPDATE projects_index SET arr_last_sync = ? WHERE projects_root = ? AND name = ?",
                rows,
            )
            c.commit()
            return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else len(rows)
    except Exception as e:
        logger.debug(f"metadata_index batch_update_arr_last_sync failed: {e}")
        return 0


def remove_project_summary(projects_root: str, name: str) -> None:
    """Best-effort removal of a single project summary row from projects_index."""
    try:
        with _conn() as c:
            c.execute(
                "DELETE FROM projects_index WHERE projects_root=? AND name=?",
                (projects_root, name),
            )
            c.commit()
    except Exception as e:
        logger.debug(f"metadata_index remove_project_summary failed for {name}: {e}")


def replace_projects_for_root(projects_root: str, rows: List[Tuple]) -> None:
    """Atomically replace all projects_index rows for a given projects_root (best-effort)."""
    try:
        with _conn() as c:
            c.execute("DELETE FROM projects_index WHERE projects_root=?", (projects_root,))
            if rows:
                c.executemany(
                    """
                    INSERT OR REPLACE INTO projects_index (
                        projects_root, name, show_name, type, arr_source, arr_media_type,
                        target_language, parent_project, arr_last_sync, translation_priority,
                        arr_disabled, arr_total_episodes, arr_translated_episodes,
                        arr_tvdb_id, arr_tmdb_id, arr_imdb_id, arr_year, arr_radarr_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
            c.execute(
                "DELETE FROM projects_index_radarr_stale WHERE projects_root=?",
                (projects_root,),
            )
            c.commit()
    except Exception as e:
        logger.debug(f"metadata_index replace_projects_for_root failed: {e}")


def list_projects_index(projects_root: str) -> Optional[List[Dict]]:
    """Return all project summary rows for projects_root in one query.

    Returns None on SQLite error so callers can fall back to the filesystem scan.
    """
    try:
        with _conn() as c:
            rows = c.execute(
                """
                SELECT name, show_name, type, arr_source, arr_media_type,
                       target_language, parent_project, arr_last_sync,
                       translation_priority, arr_disabled,
                       arr_total_episodes, arr_translated_episodes,
                       arr_tvdb_id, arr_tmdb_id, arr_imdb_id, arr_year,
                       arr_radarr_id
                FROM projects_index
                WHERE projects_root = ?
                """,
                (projects_root,),
            ).fetchall()
        out: List[Dict] = []
        for r in rows:
            arr_source = r["arr_source"]
            if isinstance(arr_source, int):
                arr_source = bool(arr_source)
            out.append({
                "name": r["name"],
                "show_name": r["show_name"],
                "type": r["type"],
                "arr_source": arr_source,
                "arr_media_type": r["arr_media_type"],
                "target_language": r["target_language"],
                "parent_project": r["parent_project"],
                "arr_last_sync": r["arr_last_sync"],
                "translation_priority": r["translation_priority"],
                "arr_disabled": bool(r["arr_disabled"]),
                "arr_total_episodes": r["arr_total_episodes"],
                "arr_translated_episodes": r["arr_translated_episodes"],
                "arr_tvdb_id": r["arr_tvdb_id"],
                "arr_tmdb_id": r["arr_tmdb_id"],
                "arr_imdb_id": r["arr_imdb_id"],
                "arr_year": r["arr_year"],
                "arr_radarr_id": r["arr_radarr_id"],
            })
        return out
    except Exception as e:
        logger.warning(f"metadata_index list_projects_index failed: {e}")
        return None


def list_project_names_index(projects_root: str) -> Optional[Set[str]]:
    """Return all indexed project names for projects_root via a covering PK scan.

    Returns None on SQLite error so callers can fall back to the filesystem scan.
    """
    try:
        with _conn() as c:
            rows = c.execute(
                "SELECT name FROM projects_index WHERE projects_root = ?",
                (projects_root,),
            ).fetchall()
        return {r["name"] for r in rows}
    except Exception as e:
        logger.warning(f"metadata_index list_project_names_index failed: {e}")
        return None


def list_direct_children(projects_root: str, parent_project: str) -> Optional[List[str]]:
    """Return direct child project names for parent_project ordered alphabetically.

    Returns None on SQLite error so callers can fall back to the filesystem scan.
    """
    try:
        with _conn() as c:
            rows = c.execute(
                """
                SELECT name
                FROM projects_index
                WHERE projects_root = ? AND parent_project = ?
                ORDER BY name
                """,
                (projects_root, parent_project),
            ).fetchall()
        return [r["name"] for r in rows if r["name"] != parent_project]
    except Exception as e:
        logger.warning(f"metadata_index list_direct_children failed for {parent_project}: {e}")
        return None


def list_descendant_projects(projects_root: str, project_name: str) -> Optional[List[str]]:
    """Return all deduplicated descendant project names in pre-order DFS traversal order.

    Guards against corrupted parent cycles using a visited set.
    Returns None on SQLite error so callers can fall back to the filesystem scan.
    """
    try:
        visited: Set[str] = {project_name}
        descendants: List[str] = []
        with _conn() as c:
            def _walk(current: str) -> None:
                rows = c.execute(
                    """
                    SELECT name
                    FROM projects_index
                    WHERE projects_root = ? AND parent_project = ?
                    ORDER BY name
                    """,
                    (projects_root, current),
                ).fetchall()
                for r in rows:
                    child = r["name"]
                    if not child or child in visited:
                        continue
                    visited.add(child)
                    descendants.append(child)
                    _walk(child)

            _walk(project_name)
        return descendants
    except Exception as e:
        logger.warning(f"metadata_index list_descendant_projects failed for {project_name}: {e}")
        return None


def list_playback_candidates(projects_root: str) -> Optional[List[Dict]]:
    """Return lightweight playback-matching rows for projects_root ordered by name.

    Returns None on SQLite error so callers can fall back to the filesystem scan.
    """
    try:
        with _conn() as c:
            rows = c.execute(
                """
                SELECT name, show_name, type, arr_media_type,
                       arr_tvdb_id, arr_tmdb_id, arr_imdb_id, arr_year
                FROM projects_index
                WHERE projects_root = ?
                ORDER BY name
                """,
                (projects_root,),
            ).fetchall()
        return [
            {
                "name": r["name"],
                "show_name": r["show_name"],
                "type": r["type"],
                "arr_media_type": r["arr_media_type"],
                "arr_tvdb_id": r["arr_tvdb_id"],
                "arr_tmdb_id": r["arr_tmdb_id"],
                "arr_imdb_id": r["arr_imdb_id"],
                "arr_year": r["arr_year"],
            }
            for r in rows
        ]
    except Exception as e:
        logger.warning(f"metadata_index list_playback_candidates failed: {e}")
        return None


def is_radarr_index_stale(projects_root: str) -> bool:
    """Return True if projects_root has legacy projects_index rows created before
    arr_radarr_id was added and has not yet been backfilled."""
    try:
        with _conn() as c:
            row = c.execute(
                "SELECT 1 FROM projects_index_radarr_stale WHERE projects_root = ? LIMIT 1",
                (projects_root,),
            ).fetchone()
        return row is not None
    except Exception as e:
        logger.warning(f"metadata_index is_radarr_index_stale failed: {e}")
        return True


def find_project_by_radarr_id(projects_root: str, radarr_id) -> Optional[str]:
    """Return the first project name matching arr_radarr_id for projects_root.

    Uses the composite index idx_pi_root_radarr. Returns None when no row matches
    or on SQLite error.
    """
    normalized = _normalize_radarr_id(radarr_id)
    if normalized is None:
        return None
    try:
        with _conn() as c:
            row = c.execute(
                """
                SELECT name
                FROM projects_index
                WHERE projects_root = ? AND arr_radarr_id = ?
                ORDER BY name
                LIMIT 1
                """,
                (projects_root, normalized),
            ).fetchone()
        return row["name"] if row else None
    except Exception as e:
        logger.warning(f"metadata_index find_project_by_radarr_id failed for {radarr_id}: {e}")
        return None


def set_project_disabled(project: str, disabled: bool) -> int:
    try:
        with _conn() as c:
            cursor = c.execute("UPDATE episodes_index SET disabled=? WHERE project=?", (1 if disabled else 0, project))
            c.commit()
            return cursor.rowcount
    except Exception as e:
        logger.warning(f"metadata_index set_project_disabled failed: {e}")
        return 0


class MetadataIndex:
    """Class wrapper for metadata index operations."""

    def set_project_disabled(self, project: str, disabled: bool) -> int:
        return set_project_disabled(project, disabled)

    def is_populated(self) -> bool:
        return is_populated()

    def list_untranslated(self, project: Optional[str] = None) -> List[Tuple[str, str]]:
        return list_untranslated(project)

    def count_translated(self, project: str) -> Optional[int]:
        return count_translated(project)

    def list_translated(self, project: Optional[str] = None) -> List[Tuple[str, str]]:
        return list_translated(project)

    def set_review_count(self, project: str, episode: str, count: int) -> None:
        set_review_count(project, episode, count)

    def set_review_counts_batch(self, rows: Sequence[Tuple[str, str, int]]) -> int:
        return set_review_counts_batch(rows)

    def list_with_review(self, project: Optional[str] = None) -> List[Tuple[str, str]]:
        return list_with_review(project)

    def list_with_review_counts(self, project: Optional[str] = None) -> List[Tuple[str, str, int]]:
        return list_with_review_counts(project)

    def count_review(self, project: Optional[str] = None) -> int:
        return count_review(project)

    def upsert(
        self,
        project: str,
        episode: str,
        meta: Dict,
        original_exists: bool,
        disabled: bool,
        *,
        review_count: Optional[int] = None,
    ) -> None:
        upsert(project, episode, meta, original_exists, disabled, review_count=review_count)

    def remove(self, project: str, episode: str) -> None:
        remove(project, episode)

    def remove_project(self, project: str, projects_root: Optional[str] = None) -> None:
        remove_project(project, projects_root=projects_root)

    def upsert_project(self, projects_root: str, name: str, meta: Dict) -> None:
        upsert_project(projects_root, name, meta)

    def remove_project_summary(self, projects_root: str, name: str) -> None:
        remove_project_summary(projects_root, name)

    def replace_projects_for_root(self, projects_root: str, rows: List[Tuple]) -> None:
        replace_projects_for_root(projects_root, rows)

    def list_projects_index(self, projects_root: str) -> Optional[List[Dict]]:
        return list_projects_index(projects_root)

    def list_project_names_index(self, projects_root: str) -> Optional[Set[str]]:
        return list_project_names_index(projects_root)

    def list_direct_children(self, projects_root: str, parent_project: str) -> Optional[List[str]]:
        return list_direct_children(projects_root, parent_project)

    def list_descendant_projects(self, projects_root: str, project_name: str) -> Optional[List[str]]:
        return list_descendant_projects(projects_root, project_name)

    def list_playback_candidates(self, projects_root: str) -> Optional[List[Dict]]:
        return list_playback_candidates(projects_root)

    def is_radarr_index_stale(self, projects_root: str) -> bool:
        return is_radarr_index_stale(projects_root)

    def find_project_by_radarr_id(self, projects_root: str, radarr_id) -> Optional[str]:
        return find_project_by_radarr_id(projects_root, radarr_id)

    def get_project_priorities(
        self, projects_root: str, project_names: Sequence[str]
    ) -> Dict[str, Dict[str, Any]]:
        return get_project_priorities(projects_root, project_names)

    def get_episodes_batch(
        self, pairs: Sequence[Tuple[str, str]]
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        return get_episodes_batch(pairs)

    def get_episode_counts_batch(
        self,
        pairs: Sequence[Tuple[str, str]],
        *,
        project: Optional[str] = None,
    ) -> Dict[Tuple[str, str], Tuple[Optional[int], int]]:
        return get_episode_counts_batch(pairs, project=project)

    def count_project_episodes(self, project: str) -> Optional[Tuple[int, int]]:
        return count_project_episodes(project)

    def count_episodes_by_projects(self, projects: List[str]) -> Dict[str, Tuple[int, int]]:
        return count_episodes_by_projects(projects)

    def upsert_episode_line_counts(
        self, projects_root: str, project: str, episode: str, line_counts: Dict[str, int]
    ) -> bool:
        return upsert_episode_line_counts(projects_root, project, episode, line_counts)

    def upsert_many_episode_line_counts(
        self, projects_root: str, project: str, per_episode_counts: Dict[str, Dict[str, int]]
    ) -> bool:
        return upsert_many_episode_line_counts(projects_root, project, per_episode_counts)

    def remove_episode_line_counts(self, projects_root: str, project: str, episode: str) -> None:
        remove_episode_line_counts(projects_root, project, episode)

    def rename_episode_line_counts(
        self, projects_root: str, project: str, old_episode: str, new_episode: str
    ) -> None:
        rename_episode_line_counts(projects_root, project, old_episode, new_episode)

    def list_indexed_line_episodes(self, projects_root: str, project: str) -> Optional[Set[str]]:
        return list_indexed_line_episodes(projects_root, project)

    def get_project_line_frequencies(self, projects_root: str, project: str) -> Optional[Dict[str, int]]:
        return get_project_line_frequencies(projects_root, project)

    def upsert_staged_tm_lines(
        self,
        projects_root: str,
        project: str,
        lang_code: str,
        episode: str,
        rows: Sequence[Tuple[str, str, str, str, str]],
        *,
        max_rows_per_project: int = DEFAULT_STAGED_TM_MAX_ROWS_PER_PROJECT,
        staged_at: Optional[float] = None,
    ) -> int:
        return upsert_staged_tm_lines(
            projects_root,
            project,
            lang_code,
            episode,
            rows,
            max_rows_per_project=max_rows_per_project,
            staged_at=staged_at,
        )

    def find_staged_tm_lines(
        self,
        projects_root: str,
        project: str,
        lang_code: str,
        norm_lines: Sequence[str],
        *,
        exclude_episode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        return find_staged_tm_lines(
            projects_root,
            project,
            lang_code,
            norm_lines,
            exclude_episode=exclude_episode,
        )

    def remove_staged_tm_lines(
        self,
        projects_root: str,
        project: str,
        lang_code: str,
        keys: Sequence[Tuple[str, str]],
    ) -> int:
        return remove_staged_tm_lines(projects_root, project, lang_code, keys)

    def remove_staged_tm_lines_for_episode(self, projects_root: str, project: str, episode: str) -> None:
        remove_staged_tm_lines_for_episode(projects_root, project, episode)

    def rename_staged_tm_lines_episode(
        self, projects_root: str, project: str, old_episode: str, new_episode: str
    ) -> None:
        rename_staged_tm_lines_episode(projects_root, project, old_episode, new_episode)

    def clear_staged_tm_lines(
        self, projects_root: str, project: str, lang_code: Optional[str] = None
    ) -> None:
        clear_staged_tm_lines(projects_root, project, lang_code=lang_code)

    def count_staged_tm_lines(
        self, projects_root: str, project: str, lang_code: Optional[str] = None
    ) -> int:
        return count_staged_tm_lines(projects_root, project, lang_code=lang_code)

    def backfill(self) -> int:
        return backfill()

    def ensure_populated(self) -> int:
        return ensure_populated()


_metadata_index_singleton = MetadataIndex()


def get_metadata_index() -> MetadataIndex:
    return _metadata_index_singleton


def is_populated() -> bool:
    try:
        with _conn() as c:
            return c.execute("SELECT 1 FROM episodes_index LIMIT 1").fetchone() is not None
    except Exception:
        return False


def list_untranslated(project: Optional[str] = None) -> List[Tuple[str, str]]:
    """Episodes needing translation: original exists, not disabled, and either no target
    or stale (source fingerprint != translated-from fingerprint)."""
    try:
        with _conn() as c:
            if project is not None:
                sql = (
                    "SELECT project, episode FROM episodes_index "
                    "WHERE project=? AND disabled=0 AND original_exists=1 AND has_target=0 "
                    "UNION ALL "
                    "SELECT project, episode FROM episodes_index "
                    "WHERE project=? AND disabled=0 AND original_exists=1 AND has_target=1 "
                    "AND translated_fp IS NOT NULL AND src_fp IS NOT NULL AND translated_fp <> src_fp"
                )
                params: list = [project, project]
            else:
                sql = (
                    "SELECT project, episode FROM episodes_index "
                    "WHERE disabled=0 AND original_exists=1 AND has_target=0 "
                    "UNION ALL "
                    "SELECT project, episode FROM episodes_index "
                    "WHERE disabled=0 AND original_exists=1 AND has_target=1 "
                    "AND translated_fp IS NOT NULL AND src_fp IS NOT NULL AND translated_fp <> src_fp"
                )
                params = []
            return [(r["project"], r["episode"]) for r in c.execute(sql, params).fetchall()]
    except Exception as e:
        logger.warning(f"metadata_index list_untranslated failed: {e}")
        return []


def count_translated(project: str) -> Optional[int]:
    """Count translated/has-target episodes for a project in ONE query (replaces an
    O(n) per-episode metadata file scan). Returns None if the index has no rows for the
    project, so the caller can fall back to the filesystem."""
    try:
        with _conn() as c:
            total = c.execute("SELECT COUNT(*) FROM episodes_index WHERE project = ?", (project,)).fetchone()[0]
            if not total:
                return None
            row = c.execute(
                "SELECT COUNT(*) FROM episodes_index WHERE project = ? AND arr_secondary_of IS NULL AND (has_target = 1 OR translated = 1)",
                (project,),
            ).fetchone()
            return int(row[0])
    except Exception as e:
        logger.warning(f"metadata_index count_translated failed: {e}")
        return None


def count_project_episodes(project: str) -> Optional[Tuple[int, int]]:
    """Return (non_sibling_total, translated_count) for a project in ONE query.

    Returns None if episodes_index has no rows for the project or on SQLite error,
    so callers can fall back to the filesystem.
    """
    try:
        with _conn() as c:
            row = c.execute(
                """
                SELECT
                    COUNT(*) AS all_rows,
                    SUM(CASE WHEN arr_secondary_of IS NULL THEN 1 ELSE 0 END) AS non_siblings,
                    SUM(CASE WHEN arr_secondary_of IS NULL AND (has_target = 1 OR translated = 1) THEN 1 ELSE 0 END) AS translated
                FROM episodes_index
                WHERE project = ?
                """,
                (project,),
            ).fetchone()
            if not row or not row["all_rows"]:
                return None
            return int(row["non_siblings"] or 0), int(row["translated"] or 0)
    except Exception as e:
        logger.warning(f"metadata_index count_project_episodes failed: {e}")
        return None


def get_project_priorities(
    projects_root: str,
    project_names: Sequence[str],
) -> Dict[str, Dict[str, Any]]:
    """Batch-fetch project priority fields from projects_index in chunks of 500 keys.

    Returns a mapping ``{name: {"translation_priority": ..., "arr_disabled": bool}}``
    for indexed projects. Missing projects are omitted so callers can fall back to
    ``storage.load_project_metadata()``.
    """
    unique_names = list(dict.fromkeys(p for p in project_names if p))
    if not unique_names:
        return {}
    result: Dict[str, Dict[str, Any]] = {}
    try:
        with _conn() as c:
            for i in range(0, len(unique_names), 500):
                chunk = unique_names[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = c.execute(
                    f"""
                    SELECT name, translation_priority, arr_disabled
                    FROM projects_index
                    WHERE projects_root = ? AND name IN ({placeholders})
                    """,
                    [projects_root, *chunk],
                ).fetchall()
                for r in rows:
                    result[r["name"]] = {
                        "translation_priority": r["translation_priority"],
                        "arr_disabled": bool(r["arr_disabled"]),
                    }
    except Exception as e:
        logger.warning(f"metadata_index get_project_priorities failed: {e}")
        return {}
    return result


def get_episodes_batch(
    pairs: Sequence[Tuple[str, str]],
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Batch-fetch ``(line_count, has_target, src_fp, translated_fp)`` from episodes_index
    in chunks of 500 ``(project, episode)`` keys.

    Missing pairs are omitted and unbackfilled ``line_count`` values are ``None`` so
    callers can fall back to ``storage.load_episode_metadata()``.
    """
    unique_pairs = list(dict.fromkeys((p, ep) for p, ep in pairs if p and ep))
    if not unique_pairs:
        return {}
    result: Dict[Tuple[str, str], Dict[str, Any]] = {}
    try:
        with _conn() as c:
            for i in range(0, len(unique_pairs), 500):
                chunk = unique_pairs[i : i + 500]
                values_clause = ",".join("(?,?)" for _ in chunk)
                params: List[str] = []
                for proj, ep in chunk:
                    params.append(proj)
                    params.append(ep)
                rows = c.execute(
                    f"""
                    SELECT project, episode, line_count, has_target, translated, src_fp, translated_fp, media_path
                    FROM episodes_index
                    WHERE (project, episode) IN (VALUES {values_clause})
                    """,
                    params,
                ).fetchall()
                for r in rows:
                    result[(r["project"], r["episode"])] = {
                        "line_count": r["line_count"],
                        "has_target": bool(r["has_target"]),
                        "translated": bool(r["translated"]),
                        "src_fp": r["src_fp"],
                        "translated_fp": r["translated_fp"],
                        "media_path": r["media_path"],
                    }
    except Exception as e:
        logger.warning(f"metadata_index get_episodes_batch failed: {e}")
        return {}
    return result


def get_episode_counts_batch(
    pairs: Sequence[Tuple[str, str]],
    *,
    project: Optional[str] = None,
) -> Dict[Tuple[str, str], Tuple[Optional[int], int]]:
    """Batch-fetch ``(auto_repaired_count, needs_review)`` from episodes_index.

    Uses a single ``WHERE project = ?`` query when all requested pairs belong to
    one project (or when ``project`` is provided alone), and falls back to chunks
    of 500 ``(project, episode)`` keys for multi-project lookups.

    Missing pairs are omitted and unbackfilled ``auto_repaired_count`` values are
    ``None`` so callers can fall back cleanly to ``storage.load_episode_metadata``.
    """
    unique_pairs = list(dict.fromkeys((p, ep) for p, ep in (pairs or ()) if p and ep))
    if not unique_pairs and not project:
        return {}
    result: Dict[Tuple[str, str], Tuple[Optional[int], int]] = {}
    try:
        with _conn() as c:
            unique_projects = {p for p, _ in unique_pairs}
            if len(unique_projects) == 1 or (not unique_pairs and project):
                target_project = next(iter(unique_projects)) if unique_projects else project
                pair_set = set(unique_pairs) if unique_pairs else None
                rows = c.execute(
                    """
                    SELECT project, episode, auto_repaired_count, needs_review
                    FROM episodes_index
                    WHERE project = ?
                    """,
                    (target_project,),
                ).fetchall()
                for r in rows:
                    key = (r["project"], r["episode"])
                    if pair_set is None or key in pair_set:
                        result[key] = (r["auto_repaired_count"], int(r["needs_review"] or 0))
            else:
                for i in range(0, len(unique_pairs), 500):
                    chunk = unique_pairs[i : i + 500]
                    values_clause = ",".join("(?,?)" for _ in chunk)
                    params: List[str] = []
                    for proj, ep in chunk:
                        params.append(proj)
                        params.append(ep)
                    rows = c.execute(
                        f"""
                        SELECT project, episode, auto_repaired_count, needs_review
                        FROM episodes_index
                        WHERE (project, episode) IN (VALUES {values_clause})
                        """,
                        params,
                    ).fetchall()
                    for r in rows:
                        result[(r["project"], r["episode"])] = (
                            r["auto_repaired_count"],
                            int(r["needs_review"] or 0),
                        )
    except Exception as e:
        logger.warning(f"metadata_index get_episode_counts_batch failed: {e}")
        return {}
    return result


def count_episodes_by_projects(projects: List[str]) -> Dict[str, Tuple[int, int]]:
    """Batch-fetch (non_sibling_total, translated_count) for multiple projects from episodes_index."""
    if not projects:
        return {}
    result: Dict[str, Tuple[int, int]] = {}
    try:
        with _conn() as c:
            for i in range(0, len(projects), 500):
                chunk = projects[i:i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = c.execute(
                    f"""
                    SELECT
                        project,
                        SUM(CASE WHEN arr_secondary_of IS NULL THEN 1 ELSE 0 END) AS non_siblings,
                        SUM(CASE WHEN arr_secondary_of IS NULL AND (has_target = 1 OR translated = 1) THEN 1 ELSE 0 END) AS translated
                    FROM episodes_index
                    WHERE project IN ({placeholders})
                    GROUP BY project
                    """,
                    chunk,
                ).fetchall()
                for r in rows:
                    result[r["project"]] = (int(r["non_siblings"] or 0), int(r["translated"] or 0))
    except Exception as e:
        logger.warning(f"metadata_index count_episodes_by_projects failed: {e}")
    return result


def get_episode_targets_by_projects(
    projects: Sequence[str],
) -> Dict[Tuple[str, str], Tuple[bool, Optional[str], Optional[str]]]:
    """Batch-fetch (has_target, src_fp, translated_fp) for multiple projects from episodes_index.

    Returns a mapping of (project, episode) -> (has_target, src_fp, translated_fp).
    Returns {} on empty input or SQLite error so callers can fall back to disk metadata.
    """
    unique_projects = list(dict.fromkeys(p for p in projects if p))
    if not unique_projects:
        return {}
    result: Dict[Tuple[str, str], Tuple[bool, Optional[str], Optional[str]]] = {}
    try:
        with _conn() as c:
            for start in range(0, len(unique_projects), 500):
                chunk = unique_projects[start:start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = c.execute(
                    f"SELECT project, episode, has_target, src_fp, translated_fp "
                    f"FROM episodes_index WHERE project IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    result[(r["project"], r["episode"])] = (
                        bool(r["has_target"]),
                        r["src_fp"],
                        r["translated_fp"],
                    )
    except Exception as e:
        logger.warning(f"metadata_index get_episode_targets_by_projects failed: {e}")
    return result


def list_translated(project: Optional[str] = None) -> List[Tuple[str, str]]:
    """Episodes marked translated and not disabled — used to scope the review-queue scan
    so it only opens data.json for episodes that could possibly have flags."""
    try:
        with _conn() as c:
            sql = "SELECT project, episode FROM episodes_index WHERE translated = 1 AND disabled = 0"
            params: list = []
            if project is not None:
                sql += " AND project = ?"
                params.append(project)
            return [(r["project"], r["episode"]) for r in c.execute(sql, params).fetchall()]
    except Exception as e:
        logger.warning(f"metadata_index list_translated failed: {e}")
        return []


def backfill() -> int:
    """Populate the index from the JSON files. Blocking (filesystem-heavy) — callers MUST
    run it off the event loop via ``asyncio.to_thread``. Collects rows in memory first
    to avoid holding any SQLite write lock during filesystem I/O, then commits in fast batches."""
    from utils import storage
    from utils.storage_modules.atomic_io import _get_resolved_projects_dir
    from utils.storage_modules.episode_store import _has_original_file
    count = 0
    batch = []
    project_rows = []
    try:
        projects_root = str(_get_resolved_projects_dir())
        for p in storage.list_projects():
            pmeta = storage.load_project_metadata(p)
            if pmeta:
                project_rows.append(_project_summary_row(projects_root, p, pmeta))
            pmeta = pmeta or {}
            disabled = bool(pmeta.get("arr_disabled"))
            for ep in storage.list_episodes(p):
                meta = storage.load_episode_metadata(p, ep) or {}
                original_exists = _has_original_file(storage.episode_dir(p, ep), meta)
                needs_review_val = (
                    _optional_int(meta.get("needs_review_count"))
                    if "needs_review_count" in meta and meta.get("needs_review_count") is not None
                    else None
                )
                auto_repaired_val = _optional_int(meta.get("auto_repaired_count"))
                if auto_repaired_val is None:
                    auto_repaired_val = 0
                batch.append((
                    p, ep,
                    1 if meta.get("arr_has_target") else 0,
                    1 if meta.get("translated") else 0,
                    meta.get("arr_sub_fingerprint"),
                    meta.get("arr_translated_from_fingerprint"),
                    1 if original_exists else 0,
                    1 if disabled else 0,
                    needs_review_val,
                    meta.get("arr_secondary_of"),
                    _optional_int(meta.get("line_count")),
                    auto_repaired_val,
                    _extract_media_path(meta),
                    needs_review_val,
                ))
                if len(batch) >= 200:
                    with _conn() as c:
                        c.executemany(
                            """
                            INSERT INTO episodes_index (
                                project, episode, has_target, translated, src_fp, translated_fp,
                                original_exists, disabled, needs_review, arr_secondary_of, line_count,
                                auto_repaired_count, media_path
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 0), ?, ?, ?, ?)
                            ON CONFLICT(project, episode) DO UPDATE SET
                                has_target=excluded.has_target, translated=excluded.translated,
                                src_fp=excluded.src_fp, translated_fp=excluded.translated_fp,
                                original_exists=excluded.original_exists, disabled=excluded.disabled,
                                needs_review=CASE WHEN ? IS NOT NULL THEN excluded.needs_review ELSE episodes_index.needs_review END,
                                arr_secondary_of=excluded.arr_secondary_of,
                                line_count=COALESCE(excluded.line_count, episodes_index.line_count),
                                auto_repaired_count=excluded.auto_repaired_count,
                                media_path=excluded.media_path
                            """,
                            batch,
                        )
                        c.commit()
                    count += len(batch)
                    batch = []

        if batch:
            with _conn() as c:
                c.executemany(
                    """
                    INSERT INTO episodes_index (
                        project, episode, has_target, translated, src_fp, translated_fp,
                        original_exists, disabled, needs_review, arr_secondary_of, line_count,
                        auto_repaired_count, media_path
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 0), ?, ?, ?, ?)
                    ON CONFLICT(project, episode) DO UPDATE SET
                        has_target=excluded.has_target, translated=excluded.translated,
                        src_fp=excluded.src_fp, translated_fp=excluded.translated_fp,
                        original_exists=excluded.original_exists, disabled=excluded.disabled,
                        needs_review=CASE WHEN ? IS NOT NULL THEN excluded.needs_review ELSE episodes_index.needs_review END,
                        arr_secondary_of=excluded.arr_secondary_of,
                        line_count=COALESCE(excluded.line_count, episodes_index.line_count),
                        auto_repaired_count=excluded.auto_repaired_count,
                        media_path=excluded.media_path
                    """,
                    batch,
                )
                c.commit()
            count += len(batch)

        replace_projects_for_root(projects_root, project_rows)
    except Exception as e:
        logger.warning(f"metadata_index backfill failed: {e}")
    return count


def ensure_populated() -> int:
    """Populate the index from disk only when episodes_index is empty.

    Blocking (SQLite read plus potential filesystem backfill) — callers MUST
    run it off the event loop via ``asyncio.to_thread``. Returns the number of
    episodes backfilled (0 when already populated).
    """
    if is_populated():
        return 0
    return backfill()
