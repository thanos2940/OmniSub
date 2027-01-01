import json
import sqlite3
import threading
import uuid
import time
import random
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, List, Dict, Optional, Sequence, Set, Tuple, Union, Any

from utils.paths import DB_FILE

# Priority constants
PRIORITY_HIGH    = -1  # High-priority project
PRIORITY_WEBHOOK = 0   # new download just landed
PRIORITY_MANUAL  = 1   # user clicked Translate / Batch / Auto in the UI
PRIORITY_SYNC    = 2   # scheduled sonarr/radarr gap-fill
PRIORITY_BACKLOG = 3   # bulk "translate everything missing"
PRIORITY_LOW     = 5   # Low-priority / deprioritized project
PRIORITY_RUN_NOW = 10  # Explicit single-episode Run Now

# Priorities that mean a person asked for this episode (same set as
# queue_service.EXPLICIT_PRIORITIES). PRIORITY_HIGH is not in it: it is the
# high-tier remap of *any* source, automatic work included.
EXPLICIT_PRIORITIES = (PRIORITY_MANUAL, PRIORITY_RUN_NOW)

# Ordered priority buckets for index-backed walks on idx_tq_kind_status_priority_created.
# Worker claims rank RUN_NOW (10) -> -3, MANUAL (1) -> -2, then natural priority order.
WORKER_PRIORITY_ORDER = (
    PRIORITY_RUN_NOW,
    PRIORITY_MANUAL,
    PRIORITY_HIGH,
    PRIORITY_WEBHOOK,
    PRIORITY_SYNC,
    PRIORITY_BACKLOG,
    PRIORITY_LOW,
)
# Agent claims rank RUN_NOW (10) -> -2, keeping MANUAL (1) in natural priority order.
AGENT_PRIORITY_ORDER = (
    PRIORITY_RUN_NOW,
    PRIORITY_HIGH,
    PRIORITY_WEBHOOK,
    PRIORITY_MANUAL,
    PRIORITY_SYNC,
    PRIORITY_BACKLOG,
    PRIORITY_LOW,
)
# Natural ascending priority order (used by get_extractions).
NATURAL_PRIORITY_ORDER = (
    PRIORITY_HIGH,
    PRIORITY_WEBHOOK,
    PRIORITY_MANUAL,
    PRIORITY_SYNC,
    PRIORITY_BACKLOG,
    PRIORITY_LOW,
    PRIORITY_RUN_NOW,
)
_KNOWN_PRIORITIES_SQL = ",".join(str(p) for p in WORKER_PRIORITY_ORDER)


def _worker_priority_rank(priority: int) -> int:
    return -3 if priority == PRIORITY_RUN_NOW else (-2 if priority == PRIORITY_MANUAL else priority)


def _agent_priority_rank(priority: int) -> int:
    return -2 if priority == PRIORITY_RUN_NOW else priority


def query_priority_buckets(
    conn: sqlite3.Connection,
    *,
    columns: str,
    kinds: Sequence[str],
    statuses: Sequence[str],
    priority_order: Sequence[int],
    priority_rank,
    max_priority: Optional[int] = None,
    extra_where: str = "",
    extra_params: Sequence[Any] = (),
    limit: Optional[int] = None,
    order_desc: bool = False,
) -> List[sqlite3.Row]:
    """Walk idx_tq_kind_status_priority_created by (kind, status, priority) without temp B-tree sorts.

    Probes each (kind, status, priority) bucket in exact created_at/rowid order and stops as soon
    as ``limit`` rows have been collected. When ``limit`` is None (full listing), discovers all
    distinct priorities present so any custom priority values are ordered accurately.
    """
    if limit is not None and limit <= 0:
        return []
    if not kinds or not statuses:
        return []

    direction = "DESC" if order_desc else "ASC"
    order_sql = f"created_at {direction}, rowid {direction}"
    extra_sql = f" AND {extra_where}" if extra_where else ""
    limit_sql = " LIMIT ?" if limit is not None else ""

    def _fetch_bucket(prio: int, remaining: Optional[int]) -> List[sqlite3.Row]:
        if len(kinds) == 1 and len(statuses) == 1:
            sql = (
                f"SELECT rowid AS _rowid, {columns} FROM translation_queue "
                f"WHERE kind = ? AND status = ? AND priority = ?{extra_sql} "
                f"ORDER BY {order_sql}{limit_sql}"
            )
            params: List[Any] = [kinds[0], statuses[0], prio, *extra_params]
            if remaining is not None:
                params.append(remaining)
            return conn.execute(sql, params).fetchall()

        cands: List[sqlite3.Row] = []
        non_empty_sources = 0
        for k in kinds:
            for st in statuses:
                sql = (
                    f"SELECT rowid AS _rowid, {columns} FROM translation_queue "
                    f"WHERE kind = ? AND status = ? AND priority = ?{extra_sql} "
                    f"ORDER BY {order_sql}{limit_sql}"
                )
                params = [k, st, prio, *extra_params]
                if remaining is not None:
                    params.append(remaining)
                batch = conn.execute(sql, params).fetchall()
                if batch:
                    non_empty_sources += 1
                    cands.extend(batch)
        if non_empty_sources > 1:
            cands.sort(key=lambda r: (r["created_at"] or "", r["_rowid"]), reverse=order_desc)
        return cands[:remaining] if remaining is not None else cands

    if limit is None:
        present: Dict[int, List[Tuple[str, str]]] = {}
        for k in kinds:
            for st in statuses:
                for r in conn.execute(
                    "SELECT DISTINCT priority FROM translation_queue WHERE kind = ? AND status = ?",
                    (k, st),
                ).fetchall():
                    if max_priority is None or r[0] <= max_priority:
                        present.setdefault(r[0], []).append((k, st))
        results: List[sqlite3.Row] = []
        for prio in sorted(present, key=priority_rank):
            pairs = present[prio]
            if len(pairs) == 1:
                k, st = pairs[0]
                sql = (
                    f"SELECT {columns} FROM translation_queue "
                    f"WHERE kind = ? AND status = ? AND priority = ?{extra_sql} "
                    f"ORDER BY {order_sql}"
                )
                results.extend(conn.execute(sql, [k, st, prio, *extra_params]).fetchall())
            else:
                cands: List[sqlite3.Row] = []
                for k, st in pairs:
                    sql = (
                        f"SELECT rowid AS _rowid, {columns} FROM translation_queue "
                        f"WHERE kind = ? AND status = ? AND priority = ?{extra_sql} "
                        f"ORDER BY {order_sql}"
                    )
                    cands.extend(conn.execute(sql, [k, st, prio, *extra_params]).fetchall())
                if len(cands) > 1:
                    cands.sort(key=lambda r: (r["created_at"] or "", r["_rowid"]), reverse=order_desc)
                results.extend(cands)
        return results

    results = []
    for prio in priority_order:
        if max_priority is not None and prio > max_priority:
            continue
        remaining = limit - len(results)
        if remaining <= 0:
            break
        results.extend(_fetch_bucket(prio, remaining))

    # Fallback for any non-standard priority values not in priority_order.
    if len(results) < limit:
        extra_prios = set()
        for k in kinds:
            for st in statuses:
                for r in conn.execute(
                    f"SELECT DISTINCT priority FROM translation_queue "
                    f"WHERE kind = ? AND status = ? AND priority NOT IN ({_KNOWN_PRIORITIES_SQL})",
                    (k, st),
                ).fetchall():
                    if max_priority is None or r[0] <= max_priority:
                        extra_prios.add(r[0])
        for prio in sorted(extra_prios, key=priority_rank):
            remaining = limit - len(results)
            if remaining <= 0:
                break
            results.extend(_fetch_bucket(prio, remaining))

    return results

# Queue Status constants
QUEUE_STATUS_QUEUED = "queued"
QUEUE_STATUS_PENDING = "pending"
QUEUE_STATUS_RUNNING = "running"
QUEUE_STATUS_COMPLETED = "completed"
QUEUE_STATUS_FAILED = "failed"
QUEUE_STATUS_CANCELLED = "cancelled"
QUEUE_STATUS_POSTPONED = "postponed"

# Work kinds. Each is drained by its own claim method so the lanes never steal
# each other's items — an embedded-subtitle extraction can take minutes of full-file
# I/O and must not occupy a translation slot (docs/PLAN_embedded_ass_extraction.md).
KIND_TRANSLATION = "translation"
KIND_EXTRACTION  = "extraction"
KIND_EXPORT_RETRY = "export_retry"


def _json_opt(key: str) -> str:
    """SQL for ``options.<key>`` as text ('' when options is NULL/invalid or lacks the key)."""
    return f"COALESCE(json_extract(CASE WHEN json_valid(options) THEN options END, '$.{key}'), '')"


# options.engine on a translation is a hand-over (services/engine_policy.py): "agent" for one given to the agent
# runner, "model" for one given to the Gemini worker. No value: either engine may take it.
NOT_AGENT_SQL = f"{_json_opt('engine')} != 'agent'"
MODEL_ONLY_SQL = f"{_json_opt('engine')} = 'model'"

_UNSET = object()


def _unique_index_columns(conn) -> set:
    """Every column covered by a UNIQUE index on translation_queue.

    Used to detect whether the schema predates the ``kind``-aware UNIQUE constraint,
    so the migration below is idempotent without a version table.
    """
    columns = set()
    for index in conn.execute("PRAGMA index_list(translation_queue)").fetchall():
        if not index["unique"]:
            continue
        for info in conn.execute(f'PRAGMA index_info("{index["name"]}")').fetchall():
            if info["name"]:
                columns.add(info["name"])
    return columns


_INITIAL_DB_FILE = DB_FILE

_ALLOWED_ITEM_COLUMNS = frozenset({
    "id", "project_name", "episode_name", "priority", "status",
    "attempts", "last_error", "created_at", "started_at", "completed_at",
    "next_retry_at", "options", "logs", "kind", "review_count", "lang",
    "updated_at",
})
_DEFAULT_SUMMARY_COLUMNS = (
    "id", "project_name", "episode_name", "priority", "status",
    "attempts", "last_error", "created_at", "started_at", "completed_at",
    "next_retry_at", "kind", "review_count", "lang",
)
_ENGINE_PROJECTION_SQL = f"COALESCE(NULLIF({_json_opt('engine')}, ''), 'model') AS engine"
_DEFAULT_BATCH_ITEM_COLUMNS = ("id", "status", "episode_name", "project_name")
_DEFAULT_EPISODE_LOOKUP_COLUMNS = (
    "id", "project_name", "episode_name", "status", "completed_at", "last_error", "kind",
)
# Rows per INSERT of enqueue_many: nine values each, below the 999 per statement that older SQLite builds allow.
_ENQUEUE_CHUNK = 100

# SQLite's built-in NOCASE collation folds only ASCII A-Z to a-z.
_ASCII_UPPER_TO_LOWER = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "abcdefghijklmnopqrstuvwxyz",
)


def _ascii_lower(value: str) -> str:
    return value.translate(_ASCII_UPPER_TO_LOWER)


def episode_lookup_key(project_name: str, episode_name: str) -> Tuple[str, str]:
    """Normalize (project_name, episode_name) to match SQLite COLLATE NOCASE semantics."""
    return (_ascii_lower(project_name), _ascii_lower(episode_name))

_queue_state_version_lock = threading.Lock()
_queue_state_version = 0


def get_queue_state_version(db_path: Optional[Path] = None) -> int:
    """Return a monotonic queue mutation counter combining in-process and SQLite trigger versions."""
    with _queue_state_version_lock:
        in_proc = _queue_state_version
    db_ver = 0
    target = db_path if db_path is not None else DB_FILE
    try:
        target_path = Path(target)
        if target_path.exists():
            q = TranslationQueue(db_path=target_path)
            with q._conn() as conn:
                row = conn.execute(
                    "SELECT value FROM queue_meta WHERE key = 'state_version'"
                ).fetchone()
                if row is not None:
                    db_ver = int(row[0] or 0)
    except Exception:
        pass
    return in_proc + db_ver


def _bump_queue_state_version() -> int:
    global _queue_state_version
    with _queue_state_version_lock:
        _queue_state_version += 1
        return _queue_state_version


class TranslationQueue:
    # Run the one-time legacy-pollution cleanup once per process, not on every
    # construction (TranslationQueue() is instantiated per request in routers).
    _migration_done = False
    _initialized_dbs = set()
    _init_lock = threading.Lock()

    def __init__(self, db_path: Path = DB_FILE):
        self.db_path = DB_FILE if db_path == _INITIAL_DB_FILE else (db_path or DB_FILE)
        db_key = str(Path(self.db_path).resolve())
        if db_key not in TranslationQueue._initialized_dbs:
            with TranslationQueue._init_lock:
                if db_key not in TranslationQueue._initialized_dbs:
                    self._init_db()
                    TranslationQueue._initialized_dbs.add(db_key)

    _thread_local = threading.local()
    _MAX_CACHED_CONNS_PER_THREAD = 2

    @classmethod
    def _close_thread_connections(cls) -> None:
        conns = getattr(cls._thread_local, "conns", None)
        if not conns:
            return
        cls._thread_local.conns = OrderedDict()
        for conn in conns.values():
            try:
                conn.close()
            except Exception:
                pass

    def _get_connection(self):
        conns = getattr(self._thread_local, "conns", None)
        if conns is None:
            conns = OrderedDict()
            self._thread_local.conns = conns
        key = str(Path(self.db_path).resolve())
        conn = conns.get(key)
        if conn is not None:
            conns.move_to_end(key)
            return conn
        while len(conns) >= self._MAX_CACHED_CONNS_PER_THREAD:
            _, old_conn = conns.popitem(last=False)
            try:
                old_conn.close()
            except Exception:
                pass
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=30000")
        except Exception:
            pass
        conns[key] = conn
        return conn

    @contextmanager
    def _conn(self):
        conn = self._get_connection()
        yield conn

    def _init_db(self):
        with self._conn() as conn:
            # WAL lets readers and a writer proceed concurrently — important now
            # that the worker runs multiple episodes in parallel and the API
            # reads the queue while the worker writes. Persists at the DB level.
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
            except Exception:
                pass
            # Fresh DBs get the multi-language schema directly: the work unit is
            # (project, episode, lang) where lang='' means the project's primary language.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS translation_queue (
                    id TEXT PRIMARY KEY,
                    project_name TEXT NOT NULL,
                    episode_name TEXT NOT NULL,
                    priority INTEGER NOT NULL, -- 0=webhook, 1=manual, 2=sync, 3=backlog
                    status TEXT NOT NULL,      -- pending, running, completed, failed, paused_daily_limit, cancelled
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    next_retry_at TEXT,
                    options TEXT,
                    logs TEXT,
                    kind TEXT NOT NULL DEFAULT 'translation',
                    review_count INTEGER NOT NULL DEFAULT 0,
                    lang TEXT NOT NULL DEFAULT '',
                    updated_at TEXT,
                    UNIQUE(project_name, episode_name, lang, kind)
                )
            """)

            # Dynamically add prerequisite columns if they don't exist (older DBs)
            cursor = conn.execute("PRAGMA table_info(translation_queue)")
            columns = [row["name"] for row in cursor.fetchall()]
            if "options" not in columns:
                conn.execute("ALTER TABLE translation_queue ADD COLUMN options TEXT")
            if "logs" not in columns:
                conn.execute("ALTER TABLE translation_queue ADD COLUMN logs TEXT")
            if "kind" not in columns:
                conn.execute("ALTER TABLE translation_queue ADD COLUMN kind TEXT NOT NULL DEFAULT 'translation'")
            if "review_count" not in columns:
                # Lines flagged needs_review (gaps + quality flags) on the last completed
                # run, so the UI can distinguish a clean completion from a flagged one.
                conn.execute("ALTER TABLE translation_queue ADD COLUMN review_count INTEGER NOT NULL DEFAULT 0")

            has_updated_at = "updated_at" in columns

            # Run table-rebuild migrations BEFORE adding updated_at (and include updated_at
            # in the rebuilt DDL) so upgrading any legacy DB never drops updated_at or triggers.
            if "lang" not in columns:
                # Rebuild to add the lang column AND widen UNIQUE to include lang + kind (Plan 15).
                # SQLite can't alter a UNIQUE constraint in place, so recreate + copy.
                updated_at_expr = "updated_at" if has_updated_at else "NULL"
                conn.executescript(
                    f"""
                    CREATE TABLE translation_queue_new (
                        id TEXT PRIMARY KEY, project_name TEXT NOT NULL, episode_name TEXT NOT NULL,
                        priority INTEGER NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                        last_error TEXT, created_at TEXT NOT NULL, started_at TEXT, completed_at TEXT,
                        next_retry_at TEXT, options TEXT, logs TEXT, kind TEXT NOT NULL DEFAULT 'translation',
                        review_count INTEGER NOT NULL DEFAULT 0,
                        lang TEXT NOT NULL DEFAULT '',
                        updated_at TEXT,
                        UNIQUE(project_name, episode_name, lang, kind)
                    );
                    INSERT INTO translation_queue_new
                        (id, project_name, episode_name, priority, status, attempts, last_error,
                         created_at, started_at, completed_at, next_retry_at, options, logs, kind,
                         review_count, lang, updated_at)
                        SELECT id, project_name, episode_name, priority, status, attempts, last_error,
                               created_at, started_at, completed_at, next_retry_at, options, logs, kind,
                               review_count, '', {updated_at_expr}
                        FROM translation_queue;
                    DROP TABLE translation_queue;
                    ALTER TABLE translation_queue_new RENAME TO translation_queue;
                    """
                )
                has_updated_at = True

            # Widen UNIQUE to include `kind`. Without it an extraction row and a
            # translation row for the same episode collide, and enqueue()'s
            # IntegrityError fallback would silently reuse the extraction row for a
            # translation request — leaving it stuck with kind='extraction' so the
            # translation lane could never claim it. SQLite can't alter a UNIQUE
            # constraint in place, so recreate + copy (same pattern as the lang
            # migration above). Idempotent via the index inspection.
            if "kind" not in _unique_index_columns(conn):
                updated_at_expr = "updated_at" if has_updated_at else "NULL"
                conn.executescript(
                    f"""
                    CREATE TABLE translation_queue_kindmig (
                        id TEXT PRIMARY KEY, project_name TEXT NOT NULL, episode_name TEXT NOT NULL,
                        priority INTEGER NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                        last_error TEXT, created_at TEXT NOT NULL, started_at TEXT, completed_at TEXT,
                        next_retry_at TEXT, options TEXT, logs TEXT, kind TEXT NOT NULL DEFAULT 'translation',
                        review_count INTEGER NOT NULL DEFAULT 0, lang TEXT NOT NULL DEFAULT '',
                        updated_at TEXT,
                        UNIQUE(project_name, episode_name, lang, kind)
                    );
                    INSERT INTO translation_queue_kindmig
                        (id, project_name, episode_name, priority, status, attempts, last_error,
                         created_at, started_at, completed_at, next_retry_at, options, logs, kind,
                         review_count, lang, updated_at)
                        SELECT id, project_name, episode_name, priority, status, attempts, last_error,
                               created_at, started_at, completed_at, next_retry_at, options, logs, kind,
                               review_count, lang, {updated_at_expr}
                        FROM translation_queue;
                    DROP TABLE translation_queue;
                    ALTER TABLE translation_queue_kindmig RENAME TO translation_queue;
                    """
                )
                has_updated_at = True

            # Add updated_at after all table rebuilds so no migration can ever drop it.
            post_columns = [row["name"] for row in conn.execute("PRAGMA table_info(translation_queue)").fetchall()]
            if "updated_at" not in post_columns:
                conn.execute("ALTER TABLE translation_queue ADD COLUMN updated_at TEXT")

            # Ensure case-insensitive unique index across project and episode names (Plan BE-P1-02)
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_translation_queue_nocase "
                "ON translation_queue (project_name COLLATE NOCASE, episode_name COLLATE NOCASE, lang, kind)"
            )

            # Composite and partial indexes for hot queue, activity, dashboard, and worker queries
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tq_kind_status_priority_created "
                "ON translation_queue (kind, status, priority, created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tq_status_priority_created "
                "ON translation_queue (status, priority, created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tq_running_started "
                "ON translation_queue (started_at) WHERE status = 'running'"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tq_completed_at "
                "ON translation_queue (kind, completed_at) "
                "WHERE status = 'completed' AND completed_at IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tq_pending_next_retry "
                "ON translation_queue (next_retry_at) "
                "WHERE status = 'pending' AND next_retry_at IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tq_active_kind_project "
                "ON translation_queue (kind, status, project_name) "
                "WHERE status IN ('pending', 'queued', 'running', 'paused_daily_limit')"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tq_active3_kind_project_status "
                "ON translation_queue (kind, project_name, status) "
                "WHERE status IN ('pending', 'queued', 'running')"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tq_active3_kind_project_nocase_status "
                "ON translation_queue (kind, project_name COLLATE NOCASE, status) "
                "WHERE status IN ('pending', 'queued', 'running')"
            )

            # Monotonic DB-level queue version table & triggers (created AFTER table rebuilds)
            # so any mutation (including raw SQL updates) bumps the version in the same transaction.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS queue_meta (
                    key TEXT PRIMARY KEY,
                    value INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.execute(
                "INSERT OR IGNORE INTO queue_meta (key, value) VALUES ('state_version', 0)"
            )
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS trg_tq_state_version_ins
                AFTER INSERT ON translation_queue
                BEGIN
                    UPDATE queue_meta SET value = value + 1 WHERE key = 'state_version';
                END
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS trg_tq_state_version_upd
                AFTER UPDATE ON translation_queue
                BEGIN
                    UPDATE queue_meta SET value = value + 1 WHERE key = 'state_version';
                END
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS trg_tq_state_version_del
                AFTER DELETE ON translation_queue
                BEGIN
                    UPDATE queue_meta SET value = value + 1 WHERE key = 'state_version';
                END
            """)

            # Create job_history table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS job_history (
                    id TEXT PRIMARY KEY,
                    job_type TEXT NOT NULL,
                    project_name TEXT NOT NULL,
                    episode_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    message TEXT,
                    logs TEXT,
                    created_at TEXT NOT NULL,
                    completed_at TEXT
                )
            """)
            
            # One-time migration: clean up legacy job-tracker pollution that older
            # builds wrote into translation_queue. Runs once per process.
            if not TranslationQueue._migration_done:
                conn.execute("""
                    DELETE FROM translation_queue
                    WHERE kind = 'translation' AND (
                        episode_name LIKE 'Scan%' OR
                        episode_name LIKE 'Pipeline%' OR
                        episode_name LIKE 'Auto Translate%' OR
                        episode_name LIKE 'Simple Pipeline%' OR
                        episode_name LIKE 'Generate Summary%' OR
                        episode_name LIKE 'Create Glossary%' OR
                        episode_name LIKE 'Enhance Glossary%' OR
                        episode_name LIKE 'Create Context%' OR
                        episode_name LIKE 'Enhance Context%' OR
                        episode_name LIKE 'Generate Character Profiles%' OR
                        episode_name LIKE 'Sonarr Sync%' OR
                        episode_name LIKE 'Radarr Sync%' OR
                        episode_name LIKE 'Arr Sync%' OR
                        project_name IN ('Sonarr Integration', 'Radarr Integration', 'Arr Integration')
                    )
                """)
                TranslationQueue._migration_done = True

            conn.commit()

    def enqueue(self, project_name: Union[str, Dict], episode_name: str = "", priority: int = 1, options: Optional[Dict] = None,
                lang: str = "", kind: str = KIND_TRANSLATION, next_retry_at: Optional[str] = None, delay_seconds: int = 0) -> str:
        """Enqueue an episode (for target language ``lang``, '' = primary). Returns the item ID."""
        if isinstance(project_name, dict):
            d = project_name
            project_name = d.get("project_name", "")
            episode_name = d.get("episode_name", "")
            priority = d.get("priority", priority)
            options = d.get("options", options)
            lang = d.get("lang", lang)
            kind = d.get("kind", kind)
            next_retry_at = d.get("next_retry_at", next_retry_at)
            delay_seconds = d.get("delay_seconds", delay_seconds)
        import json
        from datetime import timedelta
        now_dt = datetime.now(timezone.utc)
        now_str = now_dt.isoformat()
        if delay_seconds > 0 and not next_retry_at:
            next_retry_at = (now_dt + timedelta(seconds=delay_seconds)).isoformat()
        item_id = str(uuid.uuid4())
        options_str = json.dumps(options, ensure_ascii=False) if options else None
        lang = lang or ""
        kind = kind or KIND_TRANSLATION
        max_retries = 5
        for attempt in range(max_retries):
            try:
                with self._conn() as conn:
                    if conn.in_transaction:
                        conn.rollback()
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        mutated = False
                        try:
                            conn.execute(
                                """
                                INSERT INTO translation_queue
                                (id, project_name, episode_name, priority, status, created_at, options, lang, kind, next_retry_at)
                                VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)
                                """,
                                (item_id, project_name, episode_name, priority, now_str, options_str, lang, kind, next_retry_at)
                            )
                            result_id = item_id
                            mutated = True
                        except sqlite3.IntegrityError:
                            # Already enqueued; inspect status atomically under BEGIN IMMEDIATE.
                            cursor = conn.execute(
                                "SELECT id, status FROM translation_queue "
                                "WHERE project_name = ? COLLATE NOCASE AND episode_name = ? COLLATE NOCASE "
                                "AND lang = ? AND kind = ?",
                                (project_name, episode_name, lang, kind)
                            )
                            row = cursor.fetchone()
                            existing_id = row["id"] if row else item_id
                            existing_status = row["status"] if row else None
                            result_id = existing_id

                            if existing_status == QUEUE_STATUS_RUNNING:
                                # Never overwrite a running row.
                                pass
                            elif existing_status == QUEUE_STATUS_QUEUED:
                                # Run Now row (priority 10, ordered first): keep its status and
                                # priority, take the new options only.
                                if options_str is not None:
                                    cur = conn.execute(
                                        "UPDATE translation_queue SET options = ? WHERE id = ? AND status = 'queued'",
                                        (options_str, existing_id)
                                    )
                                    mutated = cur.rowcount > 0
                            elif row is not None:
                                # A postponed row stays postponed for automatic work (webhook, sync,
                                # backlog, tier-mapped priorities); only an explicit request revives it.
                                resettable = "'completed', 'failed', 'cancelled', 'paused_daily_limit', 'pending'"
                                if priority in EXPLICIT_PRIORITIES or (options or {}).get("force"):
                                    resettable += ", 'postponed'"

                                new_rank = -3 if priority == PRIORITY_RUN_NOW else (-2 if priority == PRIORITY_MANUAL else priority)
                                cur = conn.execute(
                                    f"""
                                    UPDATE translation_queue
                                    SET priority = CASE
                                            WHEN status = 'pending' THEN (
                                                CASE WHEN (CASE WHEN priority = 10 THEN -3 WHEN priority = 1 THEN -2 ELSE priority END) <= ?
                                                     THEN priority ELSE ? END
                                            )
                                            ELSE ?
                                        END,
                                        status = 'pending',
                                        next_retry_at = ?,
                                        attempts = 0,
                                        options = COALESCE(?, options),
                                        started_at = NULL,
                                        completed_at = NULL,
                                        last_error = NULL,
                                        logs = NULL
                                    WHERE id = ?
                                      AND status IN ({resettable})
                                      AND status != 'running'
                                    """,
                                    (new_rank, priority, priority, next_retry_at, options_str, existing_id)
                                )
                                mutated = cur.rowcount > 0
                        conn.commit()
                    except Exception:
                        if conn.in_transaction:
                            conn.rollback()
                        raise
                if mutated:
                    self._changed("enqueue", project_name=project_name)
                return result_id
            except sqlite3.OperationalError as e:
                if ("locked" in str(e).lower() or "busy" in str(e).lower()) and attempt < max_retries - 1:
                    time.sleep(0.1 * (2 ** attempt) + random.uniform(0.02, 0.1))
                    continue
                raise

    def enqueue_many(self, items: Sequence[Dict[str, Any]]) -> List[str]:
        """Enqueue multiple items inside a single SQLite transaction.

        New rows go in with one INSERT per ``_ENQUEUE_CHUNK`` items. Items that are already in the queue, or come
        twice in the batch, keep the exact conflict semantics of ``enqueue`` (``COLLATE NOCASE`` matching,
        ``QUEUE_STATUS_QUEUED`` preservation, ``postponed`` protection for non-explicit priorities, priority
        ranking, ``options`` coalescing, and busy-lock retries). The whole batch commits once.
        """
        if not items:
            return []

        from datetime import timedelta

        now_dt = datetime.now(timezone.utc)
        now_str = now_dt.isoformat()

        prepared: List[Tuple[str, str, str, int, Optional[str], Optional[Dict], str, str, Optional[str]]] = []
        for raw in items:
            project_name = raw.get("project_name", "")
            episode_name = raw.get("episode_name", "")
            priority = raw.get("priority", 1)
            options = raw.get("options")
            lang = raw.get("lang") or ""
            kind = raw.get("kind") or KIND_TRANSLATION
            next_retry_at = raw.get("next_retry_at")
            delay_seconds = raw.get("delay_seconds", 0)
            if delay_seconds > 0 and not next_retry_at:
                next_retry_at = (now_dt + timedelta(seconds=delay_seconds)).isoformat()
            item_id = str(uuid.uuid4())
            options_str = json.dumps(options, ensure_ascii=False) if options else None
            prepared.append(
                (item_id, project_name, episode_name, priority, options_str, options, lang, kind, next_retry_at)
            )

        max_retries = 5
        for attempt in range(max_retries):
            try:
                with self._conn() as conn:
                    if conn.in_transaction:
                        conn.rollback()
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        # A row that conflicts is skipped here and gets the conflict rules below.
                        inserted: Set[str] = set()
                        for start in range(0, len(prepared), _ENQUEUE_CHUNK):
                            chunk = prepared[start:start + _ENQUEUE_CHUNK]
                            values: List[Any] = []
                            for (item_id, project_name, episode_name, priority, options_str, _, lang, kind,
                                 next_retry_at) in chunk:
                                values += (item_id, project_name, episode_name, priority, now_str, options_str,
                                           lang, kind, next_retry_at)
                            cursor = conn.execute(
                                "INSERT OR IGNORE INTO translation_queue "
                                "(id, project_name, episode_name, priority, status, created_at, options, lang, kind, next_retry_at) "
                                "VALUES " + ", ".join(["(?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)"] * len(chunk)),
                                values,
                            )
                            chunk_ids = [prepared_item[0] for prepared_item in chunk]
                            if cursor.rowcount == len(chunk):
                                inserted.update(chunk_ids)
                            else:
                                inserted.update(r["id"] for r in conn.execute(
                                    f"SELECT id FROM translation_queue WHERE id IN ({','.join('?' * len(chunk_ids))})",
                                    chunk_ids,
                                ).fetchall())

                        result_ids: List[str] = []
                        for (
                            item_id,
                            project_name,
                            episode_name,
                            priority,
                            options_str,
                            options,
                            lang,
                            kind,
                            next_retry_at,
                        ) in prepared:
                            if item_id in inserted:
                                result_ids.append(item_id)
                                continue

                            cursor = conn.execute(
                                "SELECT id, status FROM translation_queue "
                                "WHERE project_name = ? COLLATE NOCASE AND episode_name = ? COLLATE NOCASE "
                                "AND lang = ? AND kind = ?",
                                (project_name, episode_name, lang, kind),
                            )
                            row = cursor.fetchone()
                            existing_id = row["id"] if row else item_id
                            existing_status = row["status"] if row else None

                            if existing_status == QUEUE_STATUS_RUNNING:
                                result_ids.append(existing_id)
                                continue

                            if existing_status == QUEUE_STATUS_QUEUED:
                                if options_str is not None:
                                    conn.execute(
                                        "UPDATE translation_queue SET options = ? WHERE id = ? AND status = 'queued'",
                                        (options_str, existing_id),
                                    )
                                result_ids.append(existing_id)
                                continue

                            resettable = "'completed', 'failed', 'cancelled', 'paused_daily_limit', 'pending'"
                            if priority in EXPLICIT_PRIORITIES or (options or {}).get("force"):
                                resettable += ", 'postponed'"

                            new_rank = (
                                -3
                                if priority == PRIORITY_RUN_NOW
                                else (-2 if priority == PRIORITY_MANUAL else priority)
                            )
                            conn.execute(
                                f"""
                                UPDATE translation_queue
                                SET priority = CASE
                                        WHEN status = 'pending' THEN (
                                            CASE WHEN (CASE WHEN priority = 10 THEN -3 WHEN priority = 1 THEN -2 ELSE priority END) <= ?
                                                 THEN priority ELSE ? END
                                        )
                                        ELSE ?
                                    END,
                                    status = 'pending',
                                    next_retry_at = ?,
                                    attempts = 0,
                                    options = COALESCE(?, options),
                                    started_at = NULL,
                                    completed_at = NULL,
                                    last_error = NULL,
                                    logs = NULL
                                WHERE project_name = ? COLLATE NOCASE AND episode_name = ? COLLATE NOCASE
                                  AND lang = ? AND kind = ?
                                  AND status IN ({resettable})
                                  AND status != 'running'
                                """,
                                (
                                    new_rank,
                                    priority,
                                    priority,
                                    next_retry_at,
                                    options_str,
                                    project_name,
                                    episode_name,
                                    lang,
                                    kind,
                                ),
                            )
                            result_ids.append(existing_id)
                        conn.commit()
                    except Exception:
                        if conn.in_transaction:
                            conn.rollback()
                        raise
                if result_ids:
                    self._changed("enqueue_many", project_names={item[1] for item in prepared})
                return result_ids
            except sqlite3.OperationalError as e:
                if ("locked" in str(e).lower() or "busy" in str(e).lower()) and attempt < max_retries - 1:
                    time.sleep(0.1 * (2 ** attempt) + random.uniform(0.02, 0.1))
                    continue
                raise
        return []

    def claim_next(self, max_priority: Optional[int] = None, exclude_agent: bool = False,
                   model_only: bool = False) -> Optional[Dict]:
        """Claim the next pending translation atomically (status -> 'running', attempts += 1).

        If ``max_priority`` is given, only items with ``priority <= max_priority`` are
        eligible (used by the off-peak scheduler to keep webhook/manual flowing while
        deferring sync/backlog). ``exclude_agent`` skips items handed to the agent runner
        (``options.engine == "agent"``); ``model_only`` takes only those handed to the Gemini
        worker (``options.engine == "model"``).
        """
        return self.dequeue_next(work_types=(KIND_TRANSLATION,), max_priority=max_priority,
                                 exclude_agent=exclude_agent, model_only=model_only)

    def hand_over(self, item_id: str, engine: str, note: str) -> bool:
        """Give a translation to the other engine (``engine``: "agent" or "model"): it waits in the queue again, marked
        for that engine, with ``note`` as its last message. True when the item was still there to hand over."""
        import json as _json
        with self._conn() as conn:
            row = conn.execute("SELECT options, project_name FROM translation_queue WHERE id = ?",
                               (item_id,)).fetchone()
            if not row:
                return False
            try:
                opts = _json.loads(row["options"] or "{}") or {}
            except Exception:
                opts = {}
            opts["engine"] = engine
            opts.pop("agent_task_id", None)
            cur = conn.execute(
                "UPDATE translation_queue SET status = 'pending', started_at = NULL, next_retry_at = NULL, "
                "last_error = ?, options = ? WHERE id = ? AND status IN ('pending', 'queued', 'running', "
                "'paused_daily_limit')",
                (note[:2000], _json.dumps(opts, ensure_ascii=False), item_id))
            conn.commit()
        self._changed("hand_over", project_name=row["project_name"])
        return cur.rowcount > 0

    def claim_next_for_agent(self, max_priority: Optional[int] = None) -> Optional[Dict]:
        """Claim the next pending translation for an external agent (any engine)."""
        return self._claim(KIND_TRANSLATION, max_priority)

    def claim_next_extraction(self, max_priority: Optional[int] = None) -> Optional[Dict]:
        """Claim the next pending embedded-subtitle extraction.

        Separate from ``claim_next`` so the extraction lane has its own concurrency
        budget: extracting a muxed track streams the whole container, and letting one
        occupy a translation slot would stall the queue for minutes.
        """
        return self._claim(KIND_EXTRACTION, max_priority)

    def claim_next_export_retry(self) -> Optional[Dict]:
        """Claim the next pending export retry item atomically."""
        return self._claim(KIND_EXPORT_RETRY)

    def dequeue_next(
        self,
        work_types: Optional[Union[tuple, list, str]] = None,
        max_priority: Optional[int] = None,
        exclude_agent: bool = False,
        model_only: bool = False,
    ) -> Optional[Dict]:
        """Claim and dequeue the next active item for the specified work_types.

        Only dequeues items with status in ('queued', 'pending'). Never dequeues 'postponed'.
        """
        now_str = datetime.now(timezone.utc).isoformat()
        max_retries = 5
        if isinstance(work_types, str):
            types_list = [work_types]
        elif work_types is not None:
            types_list = list(work_types)
        else:
            types_list = None

        for attempt in range(max_retries):
            try:
                with self._conn() as conn:
                    if conn.in_transaction:
                        conn.rollback()
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        agent_clause = (f"AND {MODEL_ONLY_SQL}" if model_only
                                        else f"AND {NOT_AGENT_SQL}" if exclude_agent else "")

                        if types_list is not None:
                            kinds = types_list
                        else:
                            kinds = [
                                r[0]
                                for r in conn.execute("SELECT DISTINCT kind FROM translation_queue").fetchall()
                            ]

                        extra_where = f"(next_retry_at IS NULL OR next_retry_at <= ?) {agent_clause}".strip()
                        rows = query_priority_buckets(
                            conn,
                            columns="*",
                            kinds=kinds,
                            statuses=("pending", "queued"),
                            priority_order=WORKER_PRIORITY_ORDER,
                            priority_rank=_worker_priority_rank,
                            max_priority=max_priority,
                            extra_where=extra_where,
                            extra_params=(now_str,),
                            limit=1,
                        )
                        row = rows[0] if rows else None
                        if row:
                            item = dict(row)
                            item.pop("_rowid", None)
                            conn.execute(
                                "UPDATE translation_queue SET status = 'running', started_at = ?, attempts = attempts + 1 WHERE id = ?",
                                (now_str, item["id"])
                            )
                            conn.commit()
                            item["status"] = "running"
                            item["started_at"] = now_str
                            item["attempts"] += 1
                            self._changed("claimed", project_name=item["project_name"])
                            return item
                        else:
                            conn.commit()
                            return None
                    except Exception:
                        conn.rollback()
                        raise
            except sqlite3.OperationalError as e:
                if ("locked" in str(e).lower() or "busy" in str(e).lower()) and attempt < max_retries - 1:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
        return None

    def _claim(self, kind: str, max_priority: Optional[int] = None, exclude_agent: bool = False) -> Optional[Dict]:
        return self.dequeue_next(work_types=(kind,), max_priority=max_priority, exclude_agent=exclude_agent)

    def postpone_item(self, item_id: Union[int, str]) -> bool:
        """Sets status = 'postponed', updated_at = now for an item that is queued/pending or failed."""
        now_str = datetime.now(timezone.utc).isoformat()
        item_id_str = str(item_id)
        with self._conn() as conn:
            changed, project = self._write_item(
                conn, item_id_str,
                """
                UPDATE translation_queue
                SET status = 'postponed', updated_at = ?
                WHERE (id = ? OR id = ?) AND status IN ('queued', 'pending', 'failed', 'paused_daily_limit')
                """,
                (now_str, item_id_str, item_id)
            )
            self._changed("postpone_item", project_name=project)
            return changed > 0

    # States Run Now / Continue may move to 'queued': waiting or finished without success.
    # Never 'running' (a lane owns it — re-queueing it lets a second lane claim the same
    # episode) and never 'completed'.
    CONTINUABLE_STATUSES = ("pending", "queued", "postponed", "failed", "paused_daily_limit", "paused", "cancelled")

    def continue_item(self, item_id: Union[int, str], boost_priority: bool = True) -> bool:
        """Sets status = 'queued', clears next_retry_at = None, and if boost_priority=True, sets priority = 10.

        Only rows in ``CONTINUABLE_STATUSES`` change; returns False when nothing did (unknown id,
        or a row that is running/completed)."""
        now_str = datetime.now(timezone.utc).isoformat()
        item_id_str = str(item_id)
        status_list = ", ".join(f"'{s}'" for s in self.CONTINUABLE_STATUSES)
        with self._conn() as conn:
            if boost_priority:
                changed, project = self._write_item(
                    conn, item_id_str,
                    f"""
                    UPDATE translation_queue
                    SET status = 'queued', next_retry_at = NULL, priority = 10, updated_at = ?
                    WHERE (id = ? OR id = ?) AND status IN ({status_list})
                    """,
                    (now_str, item_id_str, item_id)
                )
            else:
                changed, project = self._write_item(
                    conn, item_id_str,
                    f"""
                    UPDATE translation_queue
                    SET status = 'queued', next_retry_at = NULL, updated_at = ?
                    WHERE (id = ? OR id = ?) AND status IN ({status_list})
                    """,
                    (now_str, item_id_str, item_id)
                )
            self._changed("continue_item", project_name=project)
            return changed > 0

    def stop_item(self, item_id: Union[int, str]) -> bool:
        """Cancels queued/postponed/pending items (status = 'cancelled'), and if status == 'running',
        requests cancellation via jobs_manager / worker and marks status = 'cancelled'."""
        now_str = datetime.now(timezone.utc).isoformat()
        item_id_str = str(item_id)

        try:
            from utils.jobs_manager import jobs
            job = jobs.get(f"bg_{item_id_str}")
            if job:
                job.request_cancel()
        except Exception:
            pass

        try:
            from services.background_worker import worker
            worker.cancel_task(item_id_str)
        except Exception:
            pass

        with self._conn() as conn:
            changed, project = self._write_item(
                conn, item_id_str,
                """
                UPDATE translation_queue
                SET status = 'cancelled', updated_at = ?
                WHERE id = ? OR id = ?
                """,
                (now_str, item_id_str, item_id)
            )
            self._changed("stop_item", project_name=project)
            return changed > 0

    def claim_backlog_window(self, limit: int = 200) -> List[Dict]:
        """Atomically claim up to ``limit`` pending BACKLOG items (-> running) for batch
        processing (Plan 01). Returns the claimed rows."""
        now_str = datetime.now(timezone.utc).isoformat()
        max_retries = 5
        for attempt in range(max_retries):
            try:
                with self._conn() as conn:
                    if conn.in_transaction:
                        conn.rollback()
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        cursor = conn.execute(
                            f"""
                            SELECT * FROM translation_queue
                            WHERE status = 'pending' AND kind = 'translation' AND priority = ?
                              AND (next_retry_at IS NULL OR next_retry_at <= ?)
                              AND {NOT_AGENT_SQL}
                            ORDER BY created_at ASC, rowid ASC LIMIT ?
                            """,
                            (PRIORITY_BACKLOG, now_str, limit),
                        )
                        rows = [dict(r) for r in cursor.fetchall()]
                        for r in rows:
                            conn.execute(
                                "UPDATE translation_queue SET status='running', started_at=?, attempts=attempts+1 WHERE id=?",
                                (now_str, r["id"]),
                            )
                            r["status"] = "running"
                            r["attempts"] += 1
                        conn.commit()
                        if rows:
                            self._changed("claim_backlog_window", project_names={r["project_name"] for r in rows})
                        return rows
                    except Exception:
                        conn.rollback()
                        raise
            except sqlite3.OperationalError as e:
                if ("locked" in str(e).lower() or "busy" in str(e).lower()) and attempt < max_retries - 1:
                    time.sleep(0.1 * (2 ** attempt) + random.uniform(0.02, 0.1))
                    continue
                raise

    def repend(self, item_id: str) -> None:
        """Return a claimed item to 'pending' (e.g. batch submission failed)."""
        with self._conn() as conn:
            _, project = self._write_item(
                conn, item_id, "UPDATE translation_queue SET status='pending', started_at=NULL WHERE id=?", (item_id,))
        self._changed("repend", project_name=project)

    def update_status(self, item_id: str, status: Optional[str] = None, error: Any = _UNSET,
                      started_at: Any = _UNSET, completed_at: Any = _UNSET,
                      next_retry_at: Any = _UNSET, attempts: Any = _UNSET,
                      logs: Any = _UNSET, review_count: Any = _UNSET) -> None:
        """Update fields of a queue item."""
        import json
        updates = {}
        if status is not None:
            updates["status"] = status
        if error is not _UNSET:
            updates["last_error"] = error
        if review_count is not _UNSET:
            updates["review_count"] = review_count
        if started_at is not _UNSET:
            updates["started_at"] = started_at
        if completed_at is not _UNSET:
            updates["completed_at"] = completed_at
        if next_retry_at is not _UNSET:
            updates["next_retry_at"] = next_retry_at
        if attempts is not _UNSET:
            updates["attempts"] = attempts
        if logs is not _UNSET:
            updates["logs"] = json.dumps(logs, ensure_ascii=False) if logs is not None else None

        set_clause = ", ".join([f"{k} = ?" for k in updates.keys()])
        values = list(updates.values()) + [item_id]

        with self._conn() as conn:
            sql = f"UPDATE translation_queue SET {set_clause} WHERE id = ?"
            project = None
            if status is not None:
                _, project = self._write_item(conn, item_id, sql, values)
            else:   # progress and log writes send no event
                conn.execute(sql, values)
                conn.commit()
        if status is not None:
            self._changed("update_status", project_name=project)
        if status == "completed" and review_count is not _UNSET:
            self._review_changed(item_id, review_count)

    @staticmethod
    def _review_changed(item_id: str, review_count: Any) -> None:
        """Tell the UI a finished translation changed the lines to review, also when none are left (best effort)."""
        try:
            from utils.event_broadcaster import broadcast_event
            broadcast_event("review_updated", {"reason": "translation_completed", "queue_id": item_id,
                                               "review_count": review_count})
        except Exception:
            pass

    @staticmethod
    def _write_item(conn: sqlite3.Connection, item_id: Union[int, str], sql: str,
                    params: Sequence[Any]) -> Tuple[int, Optional[str]]:
        """Run one write on a queue item and read whose project it is, in the same transaction (the item may be gone
        afterwards). Returns ``(rows changed, project name)``; the project is None for an unknown id."""
        own_tx = not conn.in_transaction
        if own_tx:
            conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT project_name FROM translation_queue WHERE id = ?", (str(item_id),)).fetchone()
            changed = conn.execute(sql, params).rowcount
            conn.commit()
        except Exception:
            if own_tx and conn.in_transaction:
                conn.rollback()
            raise
        return changed, (row["project_name"] if row else None)

    def _changed(self, reason: str, *, project_name: Optional[str] = None,
                 project_names: Optional[Iterable[str]] = None) -> None:
        """Tell the UI the queue changed (coalesced; best effort). Without a project the change is for all of them."""
        _bump_queue_state_version()
        try:
            from utils.event_broadcaster import queue_changed
            queue_changed(reason, project_name=project_name, project_names=project_names)
        except Exception:
            pass

    def get_item(self, item_id: str) -> Optional[Dict]:
        """Retrieve a specific queue item by ID as a dictionary."""
        with self._conn() as conn:
            cursor = conn.execute("SELECT * FROM translation_queue WHERE id = ?", (item_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_items_by_ids(
        self,
        item_ids: Sequence[str],
        columns: Optional[Sequence[str]] = _DEFAULT_BATCH_ITEM_COLUMNS,
        chunk_size: int = 500,
    ) -> Dict[str, Dict]:
        """Retrieve specific queue items by ID in chunked queries, keyed by item ID.

        By default selects only the lightweight columns needed by progress monitors
        (``id``, ``status``, ``episode_name``, ``project_name``). Pass ``columns=None``
        to select all columns or an explicit sequence of valid column names.
        """
        if chunk_size <= 0:
            raise ValueError("chunk_size must be a positive integer")
        if not item_ids:
            return {}

        unique_ids = list(dict.fromkeys(item_ids))
        if not unique_ids:
            return {}

        if columns is None:
            select_sql = "*"
        else:
            selected = list(dict.fromkeys(columns))
            for col in selected:
                if col not in _ALLOWED_ITEM_COLUMNS:
                    raise ValueError(f"Invalid translation_queue column: {col!r}")
            if "id" not in selected:
                selected.insert(0, "id")
            select_sql = ", ".join(selected)

        # Stay safely below SQLite's default SQLITE_MAX_VARIABLE_NUMBER (999).
        effective_chunk = min(chunk_size, 900)
        result: Dict[str, Dict] = {}
        with self._conn() as conn:
            for start in range(0, len(unique_ids), effective_chunk):
                chunk = unique_ids[start:start + effective_chunk]
                placeholders = ",".join("?" for _ in chunk)
                cursor = conn.execute(
                    f"SELECT {select_sql} FROM translation_queue WHERE id IN ({placeholders})",
                    chunk,
                )
                for row in cursor.fetchall():
                    row_dict = dict(row)
                    result[row_dict["id"]] = row_dict
        return result

    def find_item(self, project_name: str, episode_name: str, lang: str = "",
                  kind: str = KIND_TRANSLATION) -> Optional[Dict]:
        """The row for one work unit, or None.

        The UNIQUE constraint makes (project, episode, lang, kind) a stable identity —
        re-enqueueing resets the same row — so this is how a caller that only knows the
        episode tracks its progress without holding on to item ids.
        """
        with self._conn() as conn:
            cursor = conn.execute(
                "SELECT * FROM translation_queue WHERE project_name = ? COLLATE NOCASE "
                "AND episode_name = ? COLLATE NOCASE AND lang = ? AND kind = ?",
                (project_name, episode_name, lang or "", kind),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def find_items_by_episodes(
        self,
        episodes: Sequence[Tuple[str, str]],
        lang: str = "",
        kinds: Sequence[str] = (KIND_EXTRACTION, KIND_TRANSLATION),
        columns: Optional[Sequence[str]] = _DEFAULT_EPISODE_LOOKUP_COLUMNS,
        chunk_size: int = 400,
    ) -> Dict[Tuple[str, str], Dict[str, Dict]]:
        """Retrieve queue rows for multiple ``(project_name, episode_name)`` pairs in chunked queries.

        Returns a mapping of ``episode_lookup_key(project_name, episode_name)`` -> ``{kind: row_dict}``.
        Keys are normalized with ASCII case-folding to match SQLite's ``COLLATE NOCASE`` semantics on
        ``idx_translation_queue_nocase``. By default projects only lightweight tracking columns
        (omitting ``options`` and ``logs`` JSON); pass ``columns=None`` for ``SELECT *``.
        """
        if chunk_size <= 0:
            raise ValueError("chunk_size must be a positive integer")
        if not episodes or not kinds:
            return {}

        unique_kinds = list(dict.fromkeys(kinds))
        if not unique_kinds:
            return {}

        unique_episodes: List[Tuple[str, str]] = []
        seen_keys = set()
        for project_name, episode_name in episodes:
            key = episode_lookup_key(project_name, episode_name)
            if key not in seen_keys:
                seen_keys.add(key)
                unique_episodes.append((project_name, episode_name))
        if not unique_episodes:
            return {}

        if columns is None:
            select_sql = "*"
        else:
            selected = list(dict.fromkeys(columns))
            for col in selected:
                if col not in _ALLOWED_ITEM_COLUMNS:
                    raise ValueError(f"Invalid translation_queue column: {col!r}")
            for required in ("project_name", "episode_name", "kind"):
                if required not in selected:
                    selected.append(required)
            select_sql = ", ".join(selected)

        # Stay safely below SQLite's default SQLITE_MAX_VARIABLE_NUMBER (999).
        # Each query binds 1 (lang) + len(unique_kinds) + 2 * len(chunk) parameters.
        max_pairs_per_chunk = max(1, (900 - 1 - len(unique_kinds)) // 2)
        effective_chunk = min(chunk_size, max_pairs_per_chunk)
        kind_placeholders = ",".join("?" for _ in unique_kinds)
        lang_val = lang or ""

        result: Dict[Tuple[str, str], Dict[str, Dict]] = {}
        with self._conn() as conn:
            for start in range(0, len(unique_episodes), effective_chunk):
                chunk = unique_episodes[start:start + effective_chunk]
                pair_clauses = " OR ".join(
                    "(project_name = ? COLLATE NOCASE AND episode_name = ? COLLATE NOCASE)"
                    for _ in chunk
                )
                params: List[Any] = [lang_val, *unique_kinds]
                for project_name, episode_name in chunk:
                    params.append(project_name)
                    params.append(episode_name)
                cursor = conn.execute(
                    f"SELECT {select_sql} FROM translation_queue "
                    f"WHERE lang = ? AND kind IN ({kind_placeholders}) AND ({pair_clauses})",
                    params,
                )
                for row in cursor.fetchall():
                    row_dict = dict(row)
                    key = episode_lookup_key(row_dict["project_name"], row_dict["episode_name"])
                    result.setdefault(key, {})[row_dict["kind"]] = row_dict
        return result

    def has_active_row(self, project_name: str, episode_name: str) -> bool:
        """True when any row (any kind, any lang) for this episode is waiting to run or
        running — ``pending``/``queued``/``running``/``paused_daily_limit`` — or carries an
        agent claim (``options.agent_task_id``) that is not finished. Case-insensitive."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM translation_queue WHERE project_name = ? COLLATE NOCASE "
                "AND episode_name = ? COLLATE NOCASE AND ("
                "status IN ('pending', 'queued', 'running', 'paused_daily_limit') "
                f"OR ({_json_opt('agent_task_id')} != '' AND status NOT IN ('completed', 'cancelled', 'failed'))"
                ") LIMIT 1",
                (project_name, episode_name),
            ).fetchone()
            return row is not None

    def has_pending_export_retry(self, project_name: str, episode_name: str) -> bool:
        """True when an export retry for this episode is pending, queued, or running."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM translation_queue WHERE project_name = ? COLLATE NOCASE "
                "AND episode_name = ? COLLATE NOCASE AND kind = ? "
                "AND status IN ('pending', 'queued', 'running') LIMIT 1",
                (project_name, episode_name, KIND_EXPORT_RETRY),
            ).fetchone()
            return row is not None

    def get_pending_export_retry_episodes(self, project_name: str) -> Set[str]:
        """Return lowercased episode names with a pending, queued, or running export retry."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT episode_name FROM translation_queue "
                "WHERE project_name = ? COLLATE NOCASE AND kind = ? "
                "AND status IN ('pending', 'queued', 'running')",
                (project_name, KIND_EXPORT_RETRY),
            ).fetchall()
            return {str(r["episode_name"]).lower() for r in rows if r["episode_name"] is not None}

    def has_other_active_project_items(
        self,
        project_name: str,
        exclude_item_id: Optional[str] = None,
        kind: str = KIND_TRANSLATION,
    ) -> bool:
        """True when another pending, queued, or running item exists for this project."""
        with self._conn() as conn:
            if exclude_item_id is not None:
                row = conn.execute(
                    "SELECT 1 FROM translation_queue "
                    "WHERE project_name = ? COLLATE NOCASE "
                    "AND kind = ? "
                    "AND status IN ('pending', 'queued', 'running') "
                    "AND id != ? "
                    "LIMIT 1",
                    (project_name, kind, str(exclude_item_id)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM translation_queue "
                    "WHERE project_name = ? COLLATE NOCASE "
                    "AND kind = ? "
                    "AND status IN ('pending', 'queued', 'running') "
                    "LIMIT 1",
                    (project_name, kind),
                ).fetchone()
            return row is not None

    def peek(self, max_priority: Optional[int] = None) -> Optional[Dict]:
        """Inspect the next claimable pending item without claiming it (status remains pending)."""
        now_str = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            rows = query_priority_buckets(
                conn,
                columns="*",
                kinds=(KIND_TRANSLATION,),
                statuses=("pending", "queued"),
                priority_order=WORKER_PRIORITY_ORDER,
                priority_rank=_worker_priority_rank,
                max_priority=max_priority,
                extra_where="(next_retry_at IS NULL OR next_retry_at <= ?)",
                extra_params=(now_str,),
                limit=1,
            )
            if not rows:
                return None
            item = dict(rows[0])
            item.pop("_rowid", None)
            return item

    def get_all(
        self,
        limit: int = 100,
        work_types: Optional[Union[tuple, list, str]] = None,
        include_all_kinds: bool = False,
        project: Optional[str] = None,
        active_only: bool = False,
        include_logs: bool = False,
        include_options: bool = False,
    ) -> List[Dict]:
        """Retrieve items from queue ordered by status, priority, and created time (optionally one project's)."""
        if limit <= 0:
            return []

        select_cols = list(_DEFAULT_SUMMARY_COLUMNS)
        if include_options:
            select_cols.append("options")
        else:
            select_cols.append(_ENGINE_PROJECTION_SQL)
        if include_logs:
            select_cols.append("logs")
        select_sql = ", ".join(select_cols)

        if isinstance(work_types, str):
            types_list = [work_types]
        elif work_types is not None:
            types_list = list(work_types)
        else:
            types_list = None

        if active_only:
            status_groups = (
                ("running",),
                ("pending", "queued"),
            )
        else:
            status_groups = (
                ("running",),
                ("pending", "queued"),
                ("paused_daily_limit",),
                ("postponed",),
                ("failed",),
                ("completed",),
                ("cancelled",),
            )
        known_statuses = tuple(s for grp in status_groups for s in grp)
        prio_order_sql = (
            "CASE WHEN priority = 10 THEN -3 WHEN priority = 1 THEN -2 ELSE priority END ASC, "
            "created_at DESC"
        )

        def _prio_rank(p: int) -> int:
            return -3 if p == PRIORITY_RUN_NOW else (-2 if p == PRIORITY_MANUAL else p)

        with self._conn() as conn:
            if types_list:
                kinds = types_list
            elif not include_all_kinds:
                kinds = [KIND_TRANSLATION]
            else:
                kinds = None

            items: List[Dict] = []

            for grp in status_groups:
                remaining = limit - len(items)
                if remaining <= 0:
                    break

                # For single-status, non-project queries, walk
                # idx_tq_kind_status_priority_created (when filtered by kind) or
                # idx_tq_status_priority_created (when querying all kinds) by
                # priority in reverse created_at order so large historical buckets
                # (e.g. 10,000+ completed rows) avoid temp-sorting the entire bucket.
                if len(grp) == 1 and not project:
                    st = grp[0]
                    if kinds:
                        k_ph = ",".join("?" for _ in kinds)
                        prio_rows = conn.execute(
                            f"SELECT DISTINCT priority FROM translation_queue "
                            f"WHERE kind IN ({k_ph}) AND status = ?",
                            [*kinds, st],
                        ).fetchall()
                    else:
                        prio_rows = conn.execute(
                            "SELECT DISTINCT priority FROM translation_queue "
                            "WHERE status = ?",
                            (st,),
                        ).fetchall()
                    if not prio_rows:
                        continue
                    for prio in sorted((r[0] for r in prio_rows), key=_prio_rank):
                        remaining = limit - len(items)
                        if remaining <= 0:
                            break
                        if not kinds:
                            rows = conn.execute(
                                f"SELECT {select_sql} FROM translation_queue "
                                "WHERE status = ? AND priority = ? "
                                "ORDER BY created_at DESC LIMIT ?",
                                (st, prio, remaining),
                            ).fetchall()
                        elif len(kinds) == 1:
                            rows = conn.execute(
                                f"SELECT {select_sql} FROM translation_queue "
                                "WHERE kind = ? AND status = ? AND priority = ? "
                                "ORDER BY created_at DESC LIMIT ?",
                                (kinds[0], st, prio, remaining),
                            ).fetchall()
                        else:
                            cand = []
                            for k in kinds:
                                cand.extend(
                                    conn.execute(
                                        f"SELECT {select_sql} FROM translation_queue "
                                        "WHERE kind = ? AND status = ? AND priority = ? "
                                        "ORDER BY created_at DESC LIMIT ?",
                                        (k, st, prio, remaining),
                                    ).fetchall()
                                )
                            cand.sort(key=lambda r: r["created_at"] or "", reverse=True)
                            rows = cand[:remaining]
                        for row in rows:
                            d = dict(row)
                            d["work_type"] = d.get("kind") or "translation"
                            items.append(d)
                    continue

                where_clauses = []
                params: List[Any] = []
                if kinds:
                    k_ph = ",".join("?" for _ in kinds)
                    where_clauses.append(f"kind IN ({k_ph})")
                    params.extend(kinds)
                if len(grp) == 1:
                    where_clauses.append("status = ?")
                    params.append(grp[0])
                else:
                    s_ph = ",".join("?" for _ in grp)
                    where_clauses.append(f"status IN ({s_ph})")
                    params.extend(grp)
                if project:
                    where_clauses.append("project_name = ? COLLATE NOCASE")
                    params.append(project)
                params.append(remaining)

                cursor = conn.execute(
                    f"""
                    SELECT {select_sql} FROM translation_queue
                    WHERE {' AND '.join(where_clauses)}
                    ORDER BY {prio_order_sql}
                    LIMIT ?
                    """,
                    params,
                )
                for row in cursor.fetchall():
                    d = dict(row)
                    d["work_type"] = d.get("kind") or "translation"
                    items.append(d)

            # Fallback for any unrecognized status values (preserves ELSE 8 ordering)
            remaining = limit - len(items)
            if not active_only and remaining > 0:
                where_clauses = []
                params = []
                if kinds:
                    k_ph = ",".join("?" for _ in kinds)
                    where_clauses.append(f"kind IN ({k_ph})")
                    params.extend(kinds)
                ks_ph = ",".join("?" for _ in known_statuses)
                where_clauses.append(f"status NOT IN ({ks_ph})")
                params.extend(known_statuses)
                if project:
                    where_clauses.append("project_name = ? COLLATE NOCASE")
                    params.append(project)
                params.append(remaining)
                cursor = conn.execute(
                    f"""
                    SELECT {select_sql} FROM translation_queue
                    WHERE {' AND '.join(where_clauses)}
                    ORDER BY {prio_order_sql}
                    LIMIT ?
                    """,
                    params,
                )
                for row in cursor.fetchall():
                    d = dict(row)
                    d["work_type"] = d.get("kind") or "translation"
                    items.append(d)

            return items

    def list_items(
        self,
        limit: int = 100,
        work_types: Optional[Union[tuple, list, str]] = None,
        include_all_kinds: bool = True,
        include_logs: bool = False,
        include_options: bool = False,
    ) -> List[Dict]:
        return self.get_all(
            limit=limit,
            work_types=work_types,
            include_all_kinds=include_all_kinds,
            include_logs=include_logs,
            include_options=include_options,
        )

    def get_extractions(
        self,
        limit: int = 50,
        project: Optional[str] = None,
        active_only: bool = False,
        include_logs: bool = False,
        include_options: bool = False,
    ) -> List[Dict]:
        """Pending/running/failed embedded-subtitle extractions, newest first.

        Kept out of ``get_all`` so the translation queue UI keeps its existing shape
        (review counts, per-scene progress) — extractions are surfaced as their own
        list by the queue endpoint.
        """
        if limit <= 0:
            return []

        select_cols = list(_DEFAULT_SUMMARY_COLUMNS)
        if include_options:
            select_cols.append("options")
        if include_logs:
            select_cols.append("logs")
        select_sql = ", ".join(select_cols)

        if active_only:
            status_groups: Tuple[Tuple[str, ...], ...] = (
                ("running",),
                ("pending", "queued"),
            )
        else:
            status_groups = (
                ("running",),
                ("pending", "queued"),
                ("failed",),
                ("completed",),
            )
        known_statuses = tuple(s for grp in status_groups for s in grp)

        items: List[Dict] = []
        with self._conn() as conn:
            if not project:
                # Discover present (status, priority) buckets via one covering-index SEARCH
                # on idx_tq_kind_status_priority_created so empty buckets are never probed.
                status_prios: Dict[str, set] = {}
                for r in conn.execute(
                    "SELECT DISTINCT status, priority FROM translation_queue WHERE kind = ?",
                    (KIND_EXTRACTION,),
                ).fetchall():
                    status_prios.setdefault(r[0], set()).add(r[1])

                def _walk_group(grp_statuses: Sequence[str], max_rows: int) -> None:
                    present_statuses = [st for st in grp_statuses if st in status_prios]
                    if not present_statuses:
                        return
                    prios = sorted({p for st in present_statuses for p in status_prios[st]})
                    for prio in prios:
                        rem = max_rows - len(items)
                        if rem <= 0:
                            break
                        cands: List[sqlite3.Row] = []
                        sources = 0
                        for st in present_statuses:
                            if prio not in status_prios[st]:
                                continue
                            batch = conn.execute(
                                f"SELECT rowid AS _rowid, {select_sql} FROM translation_queue "
                                "WHERE kind = ? AND status = ? AND priority = ? "
                                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                                (KIND_EXTRACTION, st, prio, rem),
                            ).fetchall()
                            if batch:
                                sources += 1
                                cands.extend(batch)
                        if sources > 1:
                            cands.sort(key=lambda r: (r["created_at"] or "", r["_rowid"]), reverse=True)
                        for row in cands[:rem]:
                            d = dict(row)
                            d.pop("_rowid", None)
                            items.append(d)

                for grp in status_groups:
                    if len(items) >= limit:
                        break
                    _walk_group(grp, limit)

                if not active_only and len(items) < limit:
                    other_statuses = [st for st in status_prios if st not in known_statuses]
                    if other_statuses:
                        _walk_group(other_statuses, limit)
            else:
                for grp in status_groups:
                    remaining = limit - len(items)
                    if remaining <= 0:
                        break
                    if len(grp) == 1:
                        status_sql = "status = ?"
                        params: List[Any] = [KIND_EXTRACTION, project, grp[0], remaining]
                    else:
                        s_ph = ",".join("?" for _ in grp)
                        status_sql = f"status IN ({s_ph})"
                        params = [KIND_EXTRACTION, project, *grp, remaining]
                    rows = conn.execute(
                        f"SELECT {select_sql} FROM translation_queue "
                        f"WHERE kind = ? AND project_name = ? COLLATE NOCASE AND {status_sql} "
                        f"ORDER BY priority ASC, created_at DESC LIMIT ?",
                        params,
                    ).fetchall()
                    items.extend(dict(row) for row in rows)

                # Fallback for any unrecognized status values (preserves ELSE 5 ordering)
                remaining = limit - len(items)
                if not active_only and remaining > 0:
                    ks_ph = ",".join("?" for _ in known_statuses)
                    rows = conn.execute(
                        f"SELECT {select_sql} FROM translation_queue "
                        f"WHERE kind = ? AND project_name = ? COLLATE NOCASE AND status NOT IN ({ks_ph}) "
                        f"ORDER BY priority ASC, created_at DESC LIMIT ?",
                        (KIND_EXTRACTION, project, *known_statuses, remaining),
                    ).fetchall()
                    items.extend(dict(row) for row in rows)

        return items

    def get_summary(self) -> Dict:
        """Get counts of tasks by status and limits consumed today."""
        counts: Dict[str, int] = {}
        postponed_count = 0
        extraction_count = 0
        export_retry_count = 0
        active_statuses = ("pending", "queued", "running")

        with self._conn() as conn:
            cursor = conn.execute(
                "SELECT kind, status, COUNT(*) as cnt FROM translation_queue GROUP BY kind, status"
            )
            for row in cursor.fetchall():
                kind = row["kind"]
                status = row["status"]
                cnt = row["cnt"]
                if kind == KIND_TRANSLATION:
                    counts[status] = cnt
                elif kind == KIND_EXTRACTION and status in active_statuses:
                    extraction_count += cnt
                elif kind == KIND_EXPORT_RETRY and status in active_statuses:
                    export_retry_count += cnt
                if status == "postponed":
                    postponed_count += cnt

            # Count completed today (UTC) via partial index idx_tq_completed_at
            today_start = datetime.now(timezone.utc).date().isoformat()
            cursor_today = conn.execute(
                "SELECT COUNT(*) as cnt FROM translation_queue "
                "WHERE kind = 'translation' AND status = 'completed' "
                "AND completed_at IS NOT NULL AND completed_at >= ?",
                (today_start,)
            )
            completed_today = cursor_today.fetchone()["cnt"]

        return {
            "pending": counts.get("pending", 0) + counts.get("queued", 0),
            "queued": counts.get("queued", 0),
            "running": counts.get("running", 0),
            "completed": counts.get("completed", 0),
            "completed_today": completed_today,
            "failed": counts.get("failed", 0),
            "paused_daily_limit": counts.get("paused_daily_limit", 0),
            "cancelled": counts.get("cancelled", 0),
            "postponed": postponed_count,
            "postponed_count": postponed_count,
            "extraction_count": extraction_count,
            "export_retry_count": export_retry_count,
        }

    def get_logs(self, item_id: str) -> List[str]:
        """Get the execution logs of a specific task."""
        import json
        with self._conn() as conn:
            cursor = conn.execute("SELECT logs FROM translation_queue WHERE id = ?", (item_id,))
            row = cursor.fetchone()
            if row and row["logs"]:
                try:
                    return json.loads(row["logs"])
                except Exception:
                    return []
            return []

    def clear(self, status: Optional[str] = None) -> int:
        """Clear queue items matching a status, category, or all items."""
        with self._conn() as conn:
            if not status or status in ("history", "completed_or_failed"):
                cursor = conn.execute("DELETE FROM translation_queue WHERE status IN ('completed', 'cancelled', 'failed')")
            elif status in ("all", "*"):
                cursor = conn.execute("DELETE FROM translation_queue")
            elif status == "active":
                cursor = conn.execute("DELETE FROM translation_queue WHERE status IN ('pending', 'queued', 'running', 'paused', 'paused_daily_limit', 'postponed')")
            elif status == "pending":
                cursor = conn.execute("DELETE FROM translation_queue WHERE status IN ('pending', 'queued')")
            elif status == "postponed":
                cursor = conn.execute("DELETE FROM translation_queue WHERE status = 'postponed'")
            elif status == "cancelled":
                cursor = conn.execute("DELETE FROM translation_queue WHERE status = 'cancelled'")
            elif status == "failed":
                cursor = conn.execute("DELETE FROM translation_queue WHERE status = 'failed'")
            elif status == "completed":
                cursor = conn.execute("DELETE FROM translation_queue WHERE status = 'completed'")
            else:
                cursor = conn.execute("DELETE FROM translation_queue WHERE status = ?", (status,))
            conn.commit()
            self._changed("clear")
            return cursor.rowcount

    def cancel(self, item_id: str) -> bool:
        """Cancel a queue item."""
        with self._conn() as conn:
            changed, project = self._write_item(
                conn, item_id,
                "UPDATE translation_queue SET status = 'cancelled' WHERE id = ? AND status IN ('pending', 'queued', 'running', 'failed', 'paused_daily_limit', 'postponed')",
                (item_id,)
            )
            self._changed("cancel", project_name=project)
            return changed > 0

    def cancel_many(self, item_ids: Sequence[Union[str, int]]) -> int:
        """Cancel multiple queue items in one transaction and emit one change event."""
        unique_ids = list(dict.fromkeys(str(i) for i in item_ids if i is not None and str(i)))
        if not unique_ids:
            return 0
        cancelled = 0
        # Whose items they were, from the UPDATE itself; an SQLite without RETURNING reports a change for every project.
        returning = " RETURNING project_name" if sqlite3.sqlite_version_info >= (3, 35) else ""
        projects: Set[str] = set()
        with self._conn() as conn:
            started_tx = not conn.in_transaction
            if started_tx:
                conn.execute("BEGIN IMMEDIATE")
            try:
                for start in range(0, len(unique_ids), 500):
                    chunk = unique_ids[start:start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    cursor = conn.execute(
                        f"UPDATE translation_queue SET status = 'cancelled' "
                        f"WHERE id IN ({placeholders}) "
                        f"AND status IN ('pending', 'queued', 'running', 'failed', 'paused_daily_limit', 'postponed'){returning}",
                        chunk,
                    )
                    if returning:
                        rows = cursor.fetchall()
                        cancelled += len(rows)
                        projects.update(row[0] for row in rows)
                    else:
                        cancelled += cursor.rowcount
                if started_tx:
                    conn.commit()
            except Exception:
                if started_tx and conn.in_transaction:
                    conn.rollback()
                raise
        if cancelled > 0:
            self._changed("cancel", project_names=projects or None)
        return cancelled

    def release_agent_items(self) -> int:
        """Waiting translations queued for the agent runner (``options.engine == "agent"``) become ordinary
        items the Gemini worker takes, for when the translation engine is switched to the model API. A full
        retranslation (``mode: full``) keeps its meaning as ``force``. Returns how many changed."""
        import json as _json
        changed = 0
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT id, options FROM translation_queue WHERE status IN ('pending', 'queued') AND kind = ? "
                f"AND {_json_opt('engine')} = 'agent'",
                (KIND_TRANSLATION,),
            ).fetchall()
            for row in rows:
                try:
                    opts = _json.loads(row["options"] or "{}")
                except Exception:
                    opts = {}
                full = opts.pop("mode", None) == "full"
                opts.pop("engine", None)
                opts.pop("agent_task_id", None)
                if full:
                    opts["force"] = True
                conn.execute("UPDATE translation_queue SET options = ? WHERE id = ?", (_json.dumps(opts), row["id"]))
                changed += 1
            conn.commit()
        if changed > 0:
            self._changed("release_agent_items")
        return changed

    def cancel_all(self, status: Optional[str] = None) -> int:
        """Cancel all pending, running, or paused queue items."""
        with self._conn() as conn:
            if not status or status in ("all", "active"):
                cursor = conn.execute(
                    "UPDATE translation_queue SET status = 'cancelled' WHERE status IN ('pending', 'queued', 'running', 'paused_daily_limit', 'paused', 'postponed')"
                )
            elif status in ("pending", "queued"):
                cursor = conn.execute(
                    "UPDATE translation_queue SET status = 'cancelled' WHERE status IN ('pending', 'queued')"
                )
            elif status == "running":
                cursor = conn.execute(
                    "UPDATE translation_queue SET status = 'cancelled' WHERE status = 'running'"
                )
            else:
                cursor = conn.execute(
                    "UPDATE translation_queue SET status = 'cancelled' WHERE status = ?",
                    (status,)
                )
            conn.commit()
            self._changed("cancel_all")
            return cursor.rowcount

    def delete_item(self, item_id: str) -> bool:
        """Permanently remove a queue item by ID."""
        with self._conn() as conn:
            changed, project = self._write_item(
                conn, item_id, "DELETE FROM translation_queue WHERE id = ?", (item_id,))
            self._changed("delete_item", project_name=project)
            return changed > 0

    def retry_now(self, item_id: str) -> None:
        """Force retry of a failed or paused task immediately."""
        with self._conn() as conn:
            _, project = self._write_item(
                conn, item_id,
                "UPDATE translation_queue SET status = 'pending', next_retry_at = NULL, attempts = 0 WHERE id = ? AND status IN ('failed', 'cancelled', 'paused_daily_limit', 'pending')",
                (item_id,)
            )
        self._changed("retry_now", project_name=project)

    def prioritize(self, item_id: str, priority: int = 0) -> None:
        """Bump priority of a task to high (0, or ``priority``)."""
        with self._conn() as conn:
            _, project = self._write_item(
                conn, item_id, "UPDATE translation_queue SET priority = ? WHERE id = ?", (priority, item_id))
        self._changed("prioritize", project_name=project)

    def unpause_daily_limit_items(self, is_model_exhausted_fn=None) -> None:
        """Resume any tasks paused due to daily rate limit exhaustion, optionally checking if their model is unexhausted."""
        if is_model_exhausted_fn is None:
            with self._conn() as conn:
                conn.execute(
                    "UPDATE translation_queue SET status = 'pending', next_retry_at = NULL WHERE status = 'paused_daily_limit'"
                )
                conn.commit()
            self._changed("unpause_daily_limit_items")
            return

        import json
        from utils.storage import load_global_config

        with self._conn() as conn:
            cursor = conn.execute(
                "SELECT id, options FROM translation_queue WHERE status = 'paused_daily_limit'"
            )
            rows = cursor.fetchall()
            if not rows:
                return

            global_config = load_global_config()
            default_model = global_config.get("default_translation_model", "gemini-flash-lite-latest")

            to_unpause = []
            for row in rows:
                item_id = row["id"]
                options_str = row["options"]
                model = None
                if options_str:
                    try:
                        options = json.loads(options_str)
                        model = options.get("model")
                    except Exception:
                        pass
                if not model:
                    model = default_model

                if not is_model_exhausted_fn(model):
                    to_unpause.append(item_id)

            if to_unpause:
                placeholders = ",".join(["?"] * len(to_unpause))
                conn.execute(
                    f"UPDATE translation_queue SET status = 'pending', next_retry_at = NULL WHERE id IN ({placeholders})",
                    to_unpause
                )
                conn.commit()
        self._changed("unpause_daily_limit_items")


    def chained_extractions(self, max_priority: Optional[int] = None) -> int:
        """Extractions that queue a translation when they finish (``translate_after``) and are running, or wait
        with nothing holding them back (no retry delay; within ``max_priority`` when the off-peak window sets
        one, as the extraction lane claims them): translations that will reach the queue soon."""
        params: List[Any] = [KIND_EXTRACTION, datetime.now(timezone.utc).isoformat()]
        prio_clause = ""
        if max_priority is not None:
            prio_clause = "AND priority <= ?"
            params.append(int(max_priority))
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT options FROM translation_queue WHERE kind = ? AND (status = 'running' OR "
                "(status IN ('queued', 'pending') AND (next_retry_at IS NULL OR next_retry_at <= ?) "
                f"{prio_clause}))", params).fetchall()
        n = 0
        for row in rows:
            try:
                if (json.loads(row[0] or "{}") or {}).get("translate_after"):
                    n += 1
            except (TypeError, ValueError, AttributeError):
                continue
        return n

    def counts_by_priority(self) -> Dict[int, int]:
        """Active (pending/running/paused) item counts grouped by priority (Plan 08)."""
        with self._conn() as conn:
            cur = conn.execute(
                """
                SELECT priority, COUNT(*) AS c FROM translation_queue
                WHERE kind = 'translation' AND status IN ('pending','running','paused_daily_limit')
                GROUP BY priority
                """
            )
            return {row["priority"]: row["c"] for row in cur.fetchall()}

    def completions_by_day(self, days: int = 14) -> List[Dict]:
        """Completed-translation counts per UTC day, most recent first (Plan 08)."""
        if days <= 0:
            return []
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT substr(completed_at, 1, 10) AS d, COUNT(*) AS c
                FROM translation_queue
                WHERE kind = 'translation' AND status = 'completed' AND completed_at IS NOT NULL
                  AND completed_at >= ?
                GROUP BY d ORDER BY d DESC LIMIT ?
                """,
                (cutoff, days),
            ).fetchall()
            if len(rows) < days:
                rows = conn.execute(
                    """
                    SELECT substr(completed_at, 1, 10) AS d, COUNT(*) AS c
                    FROM translation_queue
                    WHERE kind = 'translation' AND status = 'completed' AND completed_at IS NOT NULL
                    GROUP BY d ORDER BY d DESC LIMIT ?
                    """,
                    (days,),
                ).fetchall()
            return [{"date": row["d"], "count": row["c"]} for row in rows]

    def reset_orphaned_running(self) -> int:
        """Reset items stuck in 'running' (e.g. after a crash/restart) back to 'pending'.

        The worker is the only thing that sets 'running'; if the process died or a
        task was hard-cancelled, those rows would otherwise never be picked up again.
        Call once on startup before the worker begins claiming.
        """
        with self._conn() as conn:
            # An agent's claim lives outside this process (its workspace on disk), so a
            # restart must not hand that episode to someone else; stale claims are
            # released by the agent service's TTL instead.
            cursor = conn.execute(
                "UPDATE translation_queue SET status = 'pending', started_at = NULL WHERE status = 'running' "
                f"AND {_json_opt('agent_task_id')} = ''"
            )
            conn.commit()
            self._changed("reset_orphaned_running")
            return cursor.rowcount

    def requeue_interrupted_item(self, item_id: str, logs: Any = _UNSET) -> bool:
        """Atomically return one interrupted model-worker item to 'pending', decrementing attempts in SQL.

        Guards ``status = 'running'`` and ``options.agent_task_id == ''`` so user cancellations,
        completions, and active agent claims are never clobbered and repeated calls never
        double-decrement ``attempts``.
        """
        set_parts = [
            "status = 'pending'",
            "started_at = NULL",
            "attempts = MAX(0, attempts - 1)",
        ]
        params: List[Any] = []
        if logs is not _UNSET:
            set_parts.append("logs = ?")
            params.append(json.dumps(logs, ensure_ascii=False) if logs is not None else None)
        params.append(str(item_id))
        with self._conn() as conn:
            cursor = conn.execute(
                f"UPDATE translation_queue SET {', '.join(set_parts)} "
                f"WHERE id = ? AND status = 'running' AND {_json_opt('agent_task_id')} = ''",
                params,
            )
            conn.commit()
            changed = cursor.rowcount > 0
        if changed:
            self._changed("requeue_interrupted")
        return changed

    def requeue_interrupted_running(self, item_ids: Optional[Sequence[str]] = None) -> int:
        """Atomically requeue interrupted non-agent 'running' items, decrementing attempts in SQL.

        Used during clean shutdown as an idempotent safety net for model-worker items whose
        tasks did not finish graceful cancellation before the shutdown deadline. Agent claims
        (rows carrying ``options.agent_task_id``) are left untouched so the agent runner resumes
        them automatically on the next startup.
        """
        with self._conn() as conn:
            if item_ids is not None:
                unique_ids = list(dict.fromkeys(str(i) for i in item_ids if i is not None and str(i)))
                if not unique_ids:
                    return 0
                requeued = 0
                for start in range(0, len(unique_ids), 500):
                    chunk = unique_ids[start:start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    cursor = conn.execute(
                        "UPDATE translation_queue "
                        "SET status = 'pending', started_at = NULL, attempts = MAX(0, attempts - 1) "
                        f"WHERE id IN ({placeholders}) AND status = 'running' "
                        f"AND {_json_opt('agent_task_id')} = ''",
                        chunk,
                    )
                    requeued += cursor.rowcount
            else:
                cursor = conn.execute(
                    "UPDATE translation_queue "
                    "SET status = 'pending', started_at = NULL, attempts = MAX(0, attempts - 1) "
                    f"WHERE status = 'running' AND {_json_opt('agent_task_id')} = ''"
                )
                requeued = cursor.rowcount
            conn.commit()
        if requeued > 0:
            self._changed("requeue_interrupted_running")
        return requeued

    def close(self) -> None:
        """Best-effort WAL checkpoint and thread-local connection close on clean shutdown."""
        try:
            with self._conn() as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            pass
        finally:
            self._close_thread_connections()

    def update_project_priority(self, project_name: str, tier: str) -> Dict[str, int]:
        """Dynamically update priority or cancel queued translation/extraction items when a project's priority tier changes."""
        tier = (tier or "normal").lower().strip()
        now_str = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            if tier == "ignored":
                cursor = conn.execute(
                    """
                    UPDATE translation_queue
                    SET status = 'cancelled', completed_at = ?, last_error = 'Project set to Ignored'
                    WHERE project_name = ? COLLATE NOCASE
                      AND kind IN ('translation', 'extraction')
                      AND status IN ('pending', 'queued', 'postponed', 'paused_daily_limit')
                    """,
                    (now_str, project_name)
                )
                conn.commit()
                self._changed("update_project_priority", project_name=project_name)
                return {"updated": 0, "cancelled": cursor.rowcount}
            elif tier == "high":
                cursor = conn.execute(
                    """
                    UPDATE translation_queue
                    SET priority = -1
                    WHERE project_name = ? COLLATE NOCASE
                      AND kind IN ('translation', 'extraction')
                      AND status IN ('pending', 'queued', 'postponed', 'paused_daily_limit')
                      AND priority NOT IN (1, 10)
                    """,
                    (project_name,)
                )
                conn.commit()
                self._changed("update_project_priority", project_name=project_name)
                return {"updated": cursor.rowcount, "cancelled": 0}
            elif tier == "low":
                cursor = conn.execute(
                    """
                    UPDATE translation_queue
                    SET priority = 5
                    WHERE project_name = ? COLLATE NOCASE
                      AND kind IN ('translation', 'extraction')
                      AND status IN ('pending', 'queued', 'postponed', 'paused_daily_limit')
                      AND priority NOT IN (1, 10)
                    """,
                    (project_name,)
                )
                conn.commit()
                self._changed("update_project_priority", project_name=project_name)
                return {"updated": cursor.rowcount, "cancelled": 0}
            else:  # normal
                cursor = conn.execute(
                    """
                    UPDATE translation_queue
                    SET priority = COALESCE(
                        CAST(json_extract(CASE WHEN json_valid(options) THEN options END, '$.base_priority') AS INTEGER),
                        2
                    )
                    WHERE project_name = ? COLLATE NOCASE
                      AND kind IN ('translation', 'extraction')
                      AND status IN ('pending', 'queued', 'postponed', 'paused_daily_limit')
                      AND priority IN (-1, 5)
                    """,
                    (project_name,)
                )
                conn.commit()
                self._changed("update_project_priority", project_name=project_name)
                return {"updated": cursor.rowcount, "cancelled": 0}


def get_translation_queue() -> TranslationQueue:
    """Return a TranslationQueue singleton/instance."""
    return TranslationQueue()
