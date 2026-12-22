"""
Regression tests for composite/partial SQLite indexes and consolidated queue queries.

Verifies:
1. Idempotent creation of all five indexes on both fresh and existing databases without
   modifying existing rows.
2. EXPLAIN QUERY PLAN uses indexes (no full-table SCAN translation_queue) on all hot
   queue, activity, dashboard, worker, runner, and on-demand queries.
3. Exact return schemas, counts, and status/priority ordering for get_summary, get_all,
   dequeue_next, peek, and on_demand._ahead / _live_state.
4. _live_state invokes _ahead once per waiting episode and derives queue_position from it.
"""
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services import on_demand
from utils.translation_queue import (
    KIND_EXPORT_RETRY,
    KIND_EXTRACTION,
    KIND_TRANSLATION,
    PRIORITY_BACKLOG,
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PRIORITY_MANUAL,
    PRIORITY_RUN_NOW,
    PRIORITY_SYNC,
    PRIORITY_WEBHOOK,
    TranslationQueue,
)

EXPECTED_INDEXES = {
    "idx_tq_kind_status_priority_created",
    "idx_tq_status_priority_created",
    "idx_tq_running_started",
    "idx_tq_completed_at",
    "idx_tq_pending_next_retry",
    "idx_tq_active_kind_project",
    "idx_tq_active3_kind_project_status",
    "idx_tq_active3_kind_project_nocase_status",
}


@pytest.fixture
def temp_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db_path = Path(path)
    yield db_path
    TranslationQueue._initialized_dbs.discard(str(db_path.resolve()))
    for ext in ("", "-wal", "-shm"):
        p = path + ext
        if os.path.exists(p):
            try:
                os.unlink(p)
            except OSError:
                pass


def _index_names(conn: sqlite3.Connection) -> set:
    rows = conn.execute("PRAGMA index_list(translation_queue)").fetchall()
    return {row["name"] for row in rows}


def _assert_uses_index(conn: sqlite3.Connection, sql: str, params=(), label: str = ""):
    plan = [row["detail"] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]
    assert plan, f"Empty query plan for {label}"
    for line in plan:
        # Bare full-table scan looks like: "SCAN translation_queue" (with optional alias)
        # without "USING INDEX" or "USING COVERING INDEX".
        if re.search(r"\bSCAN\s+translation_queue\b", line) and "USING" not in line:
            pytest.fail(f"Full-table SCAN detected for {label}: {plan}")
    assert any(
        "USING INDEX" in line or "USING COVERING INDEX" in line or "USING PRIMARY KEY" in line
        for line in plan
    ), f"No index usage found for {label}: {plan}"


def _assert_index_search_no_temp_sort(
    conn: sqlite3.Connection,
    sql: str,
    params=(),
    label: str = "",
    *,
    expect_index: str = None,
    expect_covering: bool = False,
    forbid_temp_group_by: bool = False,
):
    plan = [row["detail"] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]
    assert plan, f"Empty query plan for {label}"
    for line in plan:
        if re.search(r"\bSCAN\s+translation_queue\b", line):
            pytest.fail(f"SCAN translation_queue detected for {label}: {plan}")
        if "USE TEMP B-TREE FOR ORDER BY" in line:
            pytest.fail(f"USE TEMP B-TREE FOR ORDER BY detected for {label}: {plan}")
        if forbid_temp_group_by and "USE TEMP B-TREE FOR GROUP BY" in line:
            pytest.fail(f"USE TEMP B-TREE FOR GROUP BY detected for {label}: {plan}")
    assert any(
        re.search(r"\bSEARCH\s+translation_queue\b", line)
        for line in plan
    ), f"Expected index SEARCH for {label}: {plan}"
    if expect_index:
        assert any(expect_index in line for line in plan), (
            f"Expected index {expect_index} for {label}, got: {plan}"
        )
    if expect_covering:
        assert any("USING COVERING INDEX" in line for line in plan), (
            f"Expected USING COVERING INDEX for {label}, got: {plan}"
        )


def test_indexes_created_idempotently_on_fresh_and_existing_db(temp_db):
    # Pre-seed an existing DB with the pre-index schema and rows
    conn = sqlite3.connect(temp_db)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE translation_queue (
            id TEXT PRIMARY KEY,
            project_name TEXT NOT NULL,
            episode_name TEXT NOT NULL,
            priority INTEGER NOT NULL,
            status TEXT NOT NULL,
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
            UNIQUE(project_name, episode_name, lang, kind)
        )
        """
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO translation_queue
        (id, project_name, episode_name, priority, status, created_at, completed_at, kind, lang)
        VALUES ('existing-1', 'ShowA', 'S01E01', 1, 'completed', ?, ?, 'translation', '')
        """,
        (now_iso, now_iso),
    )
    conn.commit()
    assert not (EXPECTED_INDEXES & _index_names(conn))
    conn.close()

    # Initialize TranslationQueue against the existing DB
    TranslationQueue._initialized_dbs.discard(str(temp_db.resolve()))
    q = TranslationQueue(temp_db)
    with q._conn() as qconn:
        assert EXPECTED_INDEXES.issubset(_index_names(qconn))
        assert "idx_translation_queue_nocase" in _index_names(qconn)
        row = qconn.execute("SELECT * FROM translation_queue WHERE id = 'existing-1'").fetchone()
        assert row is not None
        assert row["project_name"] == "ShowA"
        assert row["status"] == "completed"

    # Re-running _init_db must be idempotent and leave rows untouched
    q._init_db()
    with q._conn() as qconn:
        assert EXPECTED_INDEXES.issubset(_index_names(qconn))
        assert qconn.execute("SELECT COUNT(*) FROM translation_queue").fetchone()[0] == 1


def test_explain_query_plan_no_full_table_scans(temp_db):
    q = TranslationQueue(temp_db)
    now = datetime.now(timezone.utc)
    # Seed a realistic mix of rows so SQLite exercises all indexes
    with q._conn() as conn:
        rows = []
        for i in range(200):
            ts = (now - timedelta(days=i % 10, minutes=i)).isoformat()
            rows.append((
                f"c-{i}", f"Show{i % 5}", f"S01E{i:03d}", PRIORITY_BACKLOG, "completed",
                1, None, ts, ts, ts, None, None, None, KIND_TRANSLATION, 0, ""
            ))
        for i in range(5):
            ts = (now - timedelta(minutes=i)).isoformat()
            retry = (now + timedelta(minutes=5 + i)).isoformat() if i == 4 else None
            rows.append((
                f"p-{i}", f"Show{i}", f"S02E{i:03d}", PRIORITY_MANUAL, "pending",
                0, None, ts, None, None, retry, None, None, KIND_TRANSLATION, 0, ""
            ))
        rows.append((
            "r-0", "Show0", "S03E01", PRIORITY_MANUAL, "running",
            1, None, now.isoformat(), now.isoformat(), None, None, None, None, KIND_TRANSLATION, 0, ""
        ))
        conn.executemany(
            """
            INSERT INTO translation_queue
            (id, project_name, episode_name, priority, status, attempts, last_error,
             created_at, started_at, completed_at, next_retry_at, options, logs, kind, review_count, lang)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()

        now_iso = now.isoformat()
        today = now.date().isoformat()

        # 1. dequeue_next
        _assert_uses_index(
            conn,
            """
            SELECT * FROM translation_queue
            WHERE status IN ('queued', 'pending')
              AND (next_retry_at IS NULL OR next_retry_at <= ?)
              AND kind IN (?)
            ORDER BY CASE WHEN priority = 10 THEN -3 WHEN priority = 1 THEN -2 ELSE priority END ASC, created_at ASC
            LIMIT 1
            """,
            (now_iso, KIND_TRANSLATION),
            "dequeue_next",
        )
        # 2. peek
        _assert_uses_index(
            conn,
            """
            SELECT * FROM translation_queue
            WHERE status IN ('pending', 'queued') AND kind = ?
              AND (next_retry_at IS NULL OR next_retry_at <= ?)
            ORDER BY CASE WHEN priority = 10 THEN -3 WHEN priority = 1 THEN -2 ELSE priority END ASC, created_at ASC
            LIMIT 1
            """,
            (KIND_TRANSLATION, now_iso),
            "peek",
        )
        # 3. claim_backlog_window
        _assert_uses_index(
            conn,
            """
            SELECT * FROM translation_queue
            WHERE status = 'pending' AND kind = 'translation' AND priority = ?
              AND (next_retry_at IS NULL OR next_retry_at <= ?)
            ORDER BY created_at ASC LIMIT 200
            """,
            (PRIORITY_BACKLOG, now_iso),
            "claim_backlog_window",
        )
        # 4. get_summary (grouped + completed_today)
        _assert_uses_index(
            conn,
            "SELECT kind, status, COUNT(*) as cnt FROM translation_queue GROUP BY kind, status",
            (),
            "get_summary_grouped",
        )
        _assert_uses_index(
            conn,
            "SELECT COUNT(*) as cnt FROM translation_queue "
            "WHERE kind = 'translation' AND status = 'completed' AND completed_at IS NOT NULL AND completed_at >= ?",
            (today,),
            "get_summary_completed_today",
        )
        # 5. get_all (distinct kinds, pending/queued group, single-status priority bucket, project filter)
        _assert_uses_index(
            conn,
            "SELECT DISTINCT kind FROM translation_queue",
            (),
            "get_all_distinct_kinds",
        )
        _assert_uses_index(
            conn,
            "SELECT * FROM translation_queue WHERE kind IN (?) AND status IN ('pending', 'queued') "
            "ORDER BY CASE WHEN priority = 10 THEN -3 WHEN priority = 1 THEN -2 ELSE priority END ASC, created_at DESC LIMIT 100",
            (KIND_TRANSLATION,),
            "get_all_pending_queued",
        )
        _assert_uses_index(
            conn,
            "SELECT * FROM translation_queue WHERE kind = ? AND status = 'completed' AND priority = ? "
            "ORDER BY created_at DESC LIMIT 100",
            (KIND_TRANSLATION, PRIORITY_BACKLOG),
            "get_all_completed_bucket",
        )
        _assert_uses_index(
            conn,
            "SELECT * FROM translation_queue WHERE status = 'pending' AND project_name = ? COLLATE NOCASE "
            "ORDER BY CASE WHEN priority = 10 THEN -3 WHEN priority = 1 THEN -2 ELSE priority END ASC, created_at DESC LIMIT 100",
            ("Show0",),
            "get_all_project_filter",
        )
        # 6. _ahead
        rank = "CASE WHEN priority = 10 THEN -3 WHEN priority = 1 THEN -2 ELSE priority END"
        _assert_uses_index(
            conn,
            f"SELECT COUNT(*) FROM translation_queue WHERE kind = ? AND status IN ('pending', 'queued') AND id != ? "
            f"AND ({rank} < ? OR ({rank} = ? AND created_at < ?))",
            (KIND_TRANSLATION, "p-2", -2, -2, now_iso),
            "_ahead",
        )
        # 7. _queue_part
        _assert_uses_index(
            conn,
            "SELECT id, project_name, episode_name, kind, status, options, started_at "
            "FROM translation_queue WHERE status = 'running' ORDER BY started_at",
            (),
            "_queue_part",
        )
        # 8. _by_project (activity.py and queue.py)
        _assert_uses_index(
            conn,
            "SELECT project_name, status = 'running' AS running, COUNT(*) AS n FROM translation_queue "
            "WHERE kind IN ('translation', 'extraction') AND status IN ('pending', 'queued', 'running', 'paused_daily_limit') "
            "GROUP BY project_name, status = 'running'",
            (),
            "_by_project_activity",
        )
        _assert_uses_index(
            conn,
            "SELECT project_name, status, COUNT(*) as cnt FROM translation_queue "
            "WHERE kind = 'translation' AND status IN ('pending', 'queued', 'running') "
            "GROUP BY project_name, status",
            (),
            "_by_project_queue",
        )
        # 9. completions_by_day & counts_by_priority
        _assert_uses_index(
            conn,
            "SELECT substr(completed_at, 1, 10) AS d, COUNT(*) AS c FROM translation_queue "
            "WHERE kind = 'translation' AND status = 'completed' AND completed_at IS NOT NULL "
            "GROUP BY d ORDER BY d DESC LIMIT 14",
            (),
            "completions_by_day",
        )
        _assert_uses_index(
            conn,
            "SELECT priority, COUNT(*) AS c FROM translation_queue "
            "WHERE kind = 'translation' AND status IN ('pending','running','paused_daily_limit') GROUP BY priority",
            (),
            "counts_by_priority",
        )
        # 10. MIN(next_retry_at)
        _assert_uses_index(
            conn,
            "SELECT MIN(next_retry_at) as earliest FROM translation_queue "
            "WHERE status = 'pending' AND next_retry_at IS NOT NULL",
            (),
            "min_next_retry_at",
        )
        # 11. reset_orphaned_running
        _assert_uses_index(
            conn,
            "UPDATE translation_queue SET status = 'pending', started_at = NULL WHERE status = 'running'",
            (),
            "reset_orphaned_running",
        )
        # 12. runner claims (_pending_items and _pending_count)
        _assert_uses_index(
            conn,
            "SELECT id, project_name, episode_name FROM translation_queue "
            "WHERE status IN ('pending', 'queued') AND kind = ? "
            "AND (next_retry_at IS NULL OR next_retry_at <= ?) "
            "ORDER BY CASE WHEN priority = 10 THEN -2 ELSE priority END ASC, created_at ASC",
            (KIND_TRANSLATION, now_iso),
            "claims_pending_items",
        )
        _assert_uses_index(
            conn,
            "SELECT COUNT(*) FROM translation_queue WHERE status IN ('pending', 'queued') AND kind = ?",
            (KIND_TRANSLATION,),
            "claims_pending_count",
        )


def test_get_summary_consolidated_matches_expected_schema_and_counts(temp_db):
    q = TranslationQueue(temp_db)
    now = datetime.now(timezone.utc)
    today_ts = now.isoformat()
    yesterday_ts = (now - timedelta(days=2)).isoformat()

    # Translation rows across every status
    id_pending = q.enqueue("S", "E1", PRIORITY_MANUAL)
    id_queued = q.enqueue("S", "E2", PRIORITY_MANUAL)
    q.continue_item(id_queued)
    id_running = q.enqueue("S", "E3", PRIORITY_MANUAL)
    q.update_status(id_running, status="running")
    id_comp_today = q.enqueue("S", "E4", PRIORITY_MANUAL)
    q.update_status(id_comp_today, status="completed", completed_at=today_ts)
    id_comp_old = q.enqueue("S", "E5", PRIORITY_MANUAL)
    q.update_status(id_comp_old, status="completed", completed_at=yesterday_ts)
    id_failed = q.enqueue("S", "E6", PRIORITY_MANUAL)
    q.update_status(id_failed, status="failed")
    id_paused = q.enqueue("S", "E7", PRIORITY_MANUAL)
    q.update_status(id_paused, status="paused_daily_limit")
    id_cancelled = q.enqueue("S", "E8", PRIORITY_MANUAL)
    q.update_status(id_cancelled, status="cancelled")
    id_postponed_tr = q.enqueue("S", "E9", PRIORITY_MANUAL)
    q.update_status(id_postponed_tr, status="postponed")

    # Extraction rows (active + completed + postponed)
    q.enqueue("S", "X1", PRIORITY_MANUAL, kind=KIND_EXTRACTION)
    id_ex_run = q.enqueue("S", "X2", PRIORITY_MANUAL, kind=KIND_EXTRACTION)
    q.update_status(id_ex_run, status="running")
    id_ex_done = q.enqueue("S", "X3", PRIORITY_MANUAL, kind=KIND_EXTRACTION)
    q.update_status(id_ex_done, status="completed", completed_at=today_ts)
    id_ex_post = q.enqueue("S", "X4", PRIORITY_MANUAL, kind=KIND_EXTRACTION)
    q.update_status(id_ex_post, status="postponed")

    # Export retry rows (active + completed)
    q.enqueue("S", "R1", PRIORITY_MANUAL, kind=KIND_EXPORT_RETRY)
    id_er_done = q.enqueue("S", "R2", PRIORITY_MANUAL, kind=KIND_EXPORT_RETRY)
    q.update_status(id_er_done, status="completed", completed_at=today_ts)

    assert id_pending  # silence unused lint
    summary = q.get_summary()
    assert summary == {
        "pending": 2,             # pending (1) + queued (1)
        "queued": 1,
        "running": 1,
        "completed": 2,
        "completed_today": 1,     # only today's translation completion
        "failed": 1,
        "paused_daily_limit": 1,
        "cancelled": 1,
        "postponed": 2,           # across translation + extraction
        "postponed_count": 2,
        "extraction_count": 2,    # pending + running
        "export_retry_count": 1,  # pending
    }


def test_get_all_preserves_display_order_priority_and_filters(temp_db):
    q = TranslationQueue(temp_db)
    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    def _insert(rid, project, status, priority, offset_sec, kind=KIND_TRANSLATION):
        ts = (base + timedelta(seconds=offset_sec)).isoformat()
        with q._conn() as conn:
            conn.execute(
                """
                INSERT INTO translation_queue
                (id, project_name, episode_name, priority, status, created_at, kind, lang)
                VALUES (?, ?, ?, ?, ?, ?, ?, '')
                """,
                (rid, project, rid, priority, status, ts, kind),
            )
            conn.commit()

    # Running (group 1)
    _insert("run-1", "ShowA", "running", PRIORITY_BACKLOG, 1)
    # Pending & queued interleaved by priority (group 2):
    # RUN_NOW (10 -> -3) > MANUAL (1 -> -2) > HIGH (-1) > WEBHOOK (0) > SYNC (2) > BACKLOG (3) > LOW (5)
    _insert("p-low", "ShowA", "pending", PRIORITY_LOW, 10)
    _insert("p-backlog", "ShowA", "pending", PRIORITY_BACKLOG, 11)
    _insert("p-manual-old", "ShowA", "pending", PRIORITY_MANUAL, 12)
    _insert("p-manual-new", "ShowA", "pending", PRIORITY_MANUAL, 13)
    _insert("q-run-now", "ShowA", "queued", PRIORITY_RUN_NOW, 5)
    _insert("p-high", "ShowB", "pending", PRIORITY_HIGH, 14)
    _insert("p-webhook", "ShowB", "pending", PRIORITY_WEBHOOK, 15)
    # Later groups
    _insert("paused-1", "ShowA", "paused_daily_limit", PRIORITY_MANUAL, 20)
    _insert("post-1", "ShowA", "postponed", PRIORITY_MANUAL, 21)
    _insert("fail-1", "ShowA", "failed", PRIORITY_MANUAL, 22)
    _insert("comp-old", "ShowA", "completed", PRIORITY_BACKLOG, 1)
    _insert("comp-new", "ShowA", "completed", PRIORITY_BACKLOG, 50)
    _insert("comp-manual", "ShowB", "completed", PRIORITY_MANUAL, 2)
    _insert("canc-1", "ShowA", "cancelled", PRIORITY_MANUAL, 25)
    _insert("custom-1", "ShowA", "weird_status", PRIORITY_MANUAL, 26)
    # Extraction item
    _insert("ext-1", "ShowA", "completed", PRIORITY_MANUAL, 60, kind=KIND_EXTRACTION)

    ids = [r["id"] for r in q.get_all(limit=100)]
    assert ids == [
        "run-1",
        "q-run-now",
        "p-manual-new",
        "p-manual-old",
        "p-high",
        "p-webhook",
        "p-backlog",
        "p-low",
        "paused-1",
        "post-1",
        "fail-1",
        "comp-manual",
        "comp-new",
        "comp-old",
        "canc-1",
        "custom-1",
    ]
    assert all(r["work_type"] == KIND_TRANSLATION for r in q.get_all(limit=100))

    # Limit stops early without scanning later groups
    assert [r["id"] for r in q.get_all(limit=3)] == ["run-1", "q-run-now", "p-manual-new"]
    assert q.get_all(limit=0) == []

    # include_all_kinds=True merges extraction into completed bucket at right priority/created_at
    all_kinds_ids = [r["id"] for r in q.get_all(limit=100, include_all_kinds=True)]
    assert all_kinds_ids.index("ext-1") < all_kinds_ids.index("comp-manual")
    assert all_kinds_ids.index("comp-manual") < all_kinds_ids.index("comp-new")

    # Project filter (case-insensitive)
    show_b_ids = [r["id"] for r in q.get_all(limit=100, project="showb")]
    assert show_b_ids == ["p-high", "p-webhook", "comp-manual"]


def test_exact_priority_ordering_across_dequeue_peek_and_ahead(temp_db):
    q = TranslationQueue(temp_db)
    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    ordered_specs = [
        ("run_now_1", PRIORITY_RUN_NOW, "queued", 10),
        ("run_now_2", PRIORITY_RUN_NOW, "queued", 20),
        ("manual_1", PRIORITY_MANUAL, "pending", 10),
        ("manual_2", PRIORITY_MANUAL, "pending", 20),
        ("high_1", PRIORITY_HIGH, "pending", 1),
        ("webhook_1", PRIORITY_WEBHOOK, "pending", 1),
        ("sync_1", PRIORITY_SYNC, "pending", 1),
        ("backlog_1", PRIORITY_BACKLOG, "pending", 1),
        ("low_1", PRIORITY_LOW, "pending", 1),
    ]
    with q._conn() as conn:
        for rid, prio, st, sec in reversed(ordered_specs):
            conn.execute(
                """
                INSERT INTO translation_queue
                (id, project_name, episode_name, priority, status, created_at, kind, lang)
                VALUES (?, 'Show', ?, ?, ?, ?, 'translation', '')
                """,
                (rid, rid, prio, st, (base + timedelta(seconds=sec)).isoformat()),
            )
        conn.commit()

    # _ahead must agree with exact dequeue order for every item
    for expected_ahead, (rid, _, _, _) in enumerate(ordered_specs):
        row = q.get_item(rid)
        assert on_demand._ahead(q, row) == expected_ahead, f"Wrong _ahead for {rid}"

    # peek + dequeue_next must drain in exact order
    for expected_id, _, _, _ in ordered_specs:
        peeked = q.peek()
        assert peeked is not None and peeked["id"] == expected_id
        claimed = q.dequeue_next(work_types=(KIND_TRANSLATION,))
        assert claimed is not None and claimed["id"] == expected_id
    assert q.peek() is None
    assert q.dequeue_next(work_types=(KIND_TRANSLATION,)) is None


def test_on_demand_live_state_calls_ahead_once_and_derives_queue_position(temp_db, monkeypatch):
    q = TranslationQueue(temp_db)
    q.enqueue("Show", "S01E01", PRIORITY_MANUAL)
    q.enqueue("Show", "S01E02", PRIORITY_MANUAL)

    calls = []
    real_ahead = on_demand._ahead

    def spy_ahead(queue, row):
        calls.append(row["id"])
        return real_ahead(queue, row)

    monkeypatch.setattr(on_demand, "_ahead", spy_ahead)
    monkeypatch.setattr(on_demand.storage, "load_episode_metadata", lambda p, e: {})

    live = on_demand._live_state(q, "Show", {"episode_name": "S01E02", "initial_state": "queued"}, "")
    assert live["state"] == "queued"
    assert live["ahead"] == 1
    assert live["queue_position"] == 2
    assert len(calls) == 1

    # When _ahead returns None, queue_position must also be None
    monkeypatch.setattr(on_demand, "_ahead", lambda queue, row: None)
    live_none = on_demand._live_state(q, "Show", {"episode_name": "S01E02", "initial_state": "queued"}, "")
    assert live_none["ahead"] is None
    assert live_none["queue_position"] is None


def test_on_demand_ahead_breaks_equal_timestamps_by_insertion_order(temp_db):
    """On coarse clocks (Windows) two enqueues can share created_at: claim order and the reported position must
    still agree, both falling back to insertion order."""
    q = TranslationQueue(temp_db)
    q.enqueue("Show", "S01E01", PRIORITY_MANUAL)
    q.enqueue("Show", "S01E02", PRIORITY_MANUAL)
    with q._conn() as conn:
        conn.execute("UPDATE translation_queue SET created_at = '2026-01-01 00:00:00'")
        rows = {r["episode_name"]: dict(r) for r in conn.execute("SELECT * FROM translation_queue")}

    assert on_demand._ahead(q, rows["S01E01"]) == 0
    assert on_demand._ahead(q, rows["S01E02"]) == 1
    claimed = q.claim_next()
    assert claimed["episode_name"] == "S01E01"


def test_get_all_and_get_extractions_project_summary_columns_and_engine(temp_db):
    q = TranslationQueue(temp_db)
    big_logs = json.dumps([f"log line {i}" for i in range(200)])
    now = datetime(2026, 2, 1, 12, 0, 0, tzinfo=timezone.utc)

    specs = [
        ("tr-agent", "ShowA", "S01E01", "running", json.dumps({"engine": "agent", "mode": "gaps"}), KIND_TRANSLATION),
        ("tr-model", "ShowA", "S01E02", "pending", json.dumps({"engine": "model"}), KIND_TRANSLATION),
        ("tr-empty-eng", "ShowA", "S01E03", "queued", json.dumps({"engine": ""}), KIND_TRANSLATION),
        ("tr-null-eng", "ShowA", "S01E04", "completed", json.dumps({"engine": None}), KIND_TRANSLATION),
        ("tr-no-eng", "ShowB", "S01E05", "completed", json.dumps({"model": "gemini-flash"}), KIND_TRANSLATION),
        ("tr-null-opts", "ShowB", "S01E06", "failed", None, KIND_TRANSLATION),
        ("tr-bad-json", "ShowB", "S01E07", "cancelled", "{not-valid-json", KIND_TRANSLATION),
        ("tr-list-json", "ShowB", "S01E08", "weird_status", "[1, 2, 3]", KIND_TRANSLATION),
        ("ext-1", "ShowA", "S01E09", "pending", json.dumps({"translate_after": {"lang": ""}}), KIND_EXTRACTION),
    ]
    with q._conn() as conn:
        for idx, (rid, proj, ep, status, opts, kind) in enumerate(specs):
            conn.execute(
                """
                INSERT INTO translation_queue
                (id, project_name, episode_name, priority, status, created_at, options, logs, kind, lang)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '')
                """,
                (rid, proj, ep, PRIORITY_MANUAL, status, (now + timedelta(seconds=idx)).isoformat(), opts, big_logs, kind),
            )
        conn.commit()

    # Global get_all (exercises single-kind, multi-kind, pending/queued, and unknown-status SQL paths)
    rows = {r["id"]: r for r in q.get_all(limit=100, include_all_kinds=True)}
    assert set(rows) == {s[0] for s in specs}
    for row in rows.values():
        assert "logs" not in row
        assert "options" not in row
        assert "engine" in row
        assert row["work_type"] == row["kind"]

    assert rows["tr-agent"]["engine"] == "agent"
    for rid in ("tr-model", "tr-empty-eng", "tr-null-eng", "tr-no-eng", "tr-null-opts", "tr-bad-json", "tr-list-json"):
        assert rows[rid]["engine"] == "model", f"Unexpected engine for {rid}: {rows[rid]['engine']}"

    # Project-scoped get_all (exercises WHERE project_name = ? path)
    show_a_rows = {r["id"]: r for r in q.get_all(limit=100, project="showa")}
    assert "tr-agent" in show_a_rows
    assert show_a_rows["tr-agent"]["engine"] == "agent"
    assert all("logs" not in r and "options" not in r for r in show_a_rows.values())

    # Opt-in include_logs and include_options
    with_opts = {r["id"]: r for r in q.get_all(limit=100, include_options=True)}
    assert "options" in with_opts["tr-agent"]
    assert "logs" not in with_opts["tr-agent"]
    assert "engine" not in with_opts["tr-agent"]

    with_logs = {r["id"]: r for r in q.get_all(limit=100, include_logs=True)}
    assert with_logs["tr-agent"]["logs"] == big_logs
    assert "options" not in with_logs["tr-agent"]
    assert with_logs["tr-agent"]["engine"] == "agent"

    # get_extractions omits logs and options by default, and supports opt-in flags
    exts = q.get_extractions(limit=50)
    assert len(exts) == 1
    assert exts[0]["id"] == "ext-1"
    assert "logs" not in exts[0]
    assert "options" not in exts[0]

    exts_full = q.get_extractions(limit=50, include_logs=True, include_options=True)
    assert exts_full[0]["logs"] == big_logs
    assert json.loads(exts_full[0]["options"]) == {"translate_after": {"lang": ""}}


def test_queue_endpoint_omits_logs_and_options_and_keeps_logs_endpoint(temp_db, monkeypatch):
    from fastapi.testclient import TestClient
    from main import app

    monkeypatch.setattr("utils.translation_queue.DB_FILE", temp_db)
    q = TranslationQueue(temp_db)
    agent_id = q.enqueue("Show", "S01E01", PRIORITY_MANUAL, options={"engine": "agent"})
    model_id = q.enqueue("Show", "S01E02", PRIORITY_MANUAL, options={"model": "gemini-flash"})
    ext_id = q.enqueue("Show", "S01E03", PRIORITY_MANUAL, options={"translate_after": {"lang": ""}}, kind=KIND_EXTRACTION)
    with q._conn() as conn:
        conn.execute(
            "UPDATE translation_queue SET logs = ? WHERE id IN (?, ?, ?)",
            (json.dumps(["line one", "line two"]), agent_id, model_id, ext_id),
        )
        conn.commit()

    client = TestClient(app)
    resp = client.get("/api/queue")
    assert resp.status_code == 200
    body = resp.json()

    items_by_id = {it["id"]: it for it in body["items"]}
    assert items_by_id[agent_id]["engine"] == "agent"
    assert items_by_id[model_id]["engine"] == "model"
    for it in body["items"]:
        assert "logs" not in it
        assert "options" not in it
    for ext in body["extractions"]:
        assert "logs" not in ext
        assert "options" not in ext

    # On-demand log endpoint still returns full persisted logs
    logs_resp = client.get(f"/api/queue/{agent_id}/logs")
    assert logs_resp.status_code == 200
    assert logs_resp.json()["logs"] == ["line one", "line two"]


@pytest.mark.asyncio
async def test_retranslate_episode_deduplicates_targeted_without_full_scan(temp_db, monkeypatch):
    from routers.episodes import retranslate_episode
    from routers.schemas import TranslateRequest
    from utils import storage

    monkeypatch.setattr("utils.translation_queue.DB_FILE", temp_db)
    monkeypatch.setattr("routers.episodes.validate_api_key", lambda: None)

    project_name = "DedupeShow"
    storage.create_project(project_name, {
        "show_name": project_name,
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-2.5-pro"},
    })

    q = TranslationQueue(temp_db)
    active_id = q.enqueue(
        project_name,
        "S01E01",
        PRIORITY_MANUAL,
        options={"comparison_mode": True, "comparison_key": "compare_existing_key"},
    )

    # Guard against regressing back to a 500-row get_all scan
    monkeypatch.setattr(
        TranslationQueue,
        "get_all",
        lambda *a, **kw: pytest.fail("retranslate_episode must not call get_all()"),
    )

    enqueued = []
    monkeypatch.setattr(
        "services.queue_service.enqueue_translation",
        lambda *a, **kw: enqueued.append((a, kw)) or "new_item_id",
    )

    req = TranslateRequest(model="gemini-2.5-pro", enhance_glossary=False)

    # Case-insensitive deduplication with string-encoded JSON options
    res = await retranslate_episode("dedupeshow", "s01e01", req)
    assert res["already_active"] is True
    assert res["item_id"] == active_id
    assert res["job_id"] == f"bg_{active_id}"
    assert res["comparison_key"] == "compare_existing_key"
    assert enqueued == []

    # Malformed JSON in options does not raise AttributeError and falls back to new comparison_key
    with q._conn() as conn:
        conn.execute("UPDATE translation_queue SET options = '{bad-json' WHERE id = ?", (active_id,))
        conn.commit()
    res_bad_json = await retranslate_episode(project_name, "S01E01", req)
    assert res_bad_json["already_active"] is True
    assert res_bad_json["item_id"] == active_id
    assert res_bad_json["comparison_key"].startswith("compare_")
    assert enqueued == []

    # Once completed (not active), retranslate_episode enqueues a fresh comparison
    q.update_status(active_id, status="completed")
    res_fresh = await retranslate_episode(project_name, "S01E01", req)
    assert "already_active" not in res_fresh
    assert res_fresh["item_id"] == "new_item_id"
    assert len(enqueued) == 1


def test_explain_query_plan_eight_hot_paths_no_scan_or_temp_sort(temp_db):
    """Guard all eight hot queue query paths against full-table scans, full index scans, and temp B-tree sorts."""
    q = TranslationQueue(temp_db)
    now = datetime.now(timezone.utc)
    with q._conn() as conn:
        rows = []
        for i in range(300):
            ts = (now - timedelta(days=i % 30, minutes=i)).isoformat()
            rows.append((
                f"c-{i}", f"Show{i % 10}", f"S01E{i:03d}", PRIORITY_BACKLOG, "completed",
                1, None, ts, ts, ts, None, None, None, KIND_TRANSLATION, 0, ""
            ))
        for i in range(40):
            ts = (now - timedelta(minutes=i)).isoformat()
            st = "queued" if i % 5 == 0 else "pending"
            prio = (PRIORITY_RUN_NOW, PRIORITY_MANUAL, PRIORITY_HIGH, PRIORITY_WEBHOOK, PRIORITY_BACKLOG)[i % 5]
            rows.append((
                f"p-{i}", f"Show{i % 5}", f"S02E{i:03d}", prio, st,
                0, None, ts, None, None, None, None, None, KIND_TRANSLATION, 0, ""
            ))
        for i in range(40):
            ts = (now - timedelta(minutes=i)).isoformat()
            st = "running" if i < 2 else ("pending" if i < 6 else ("failed" if i < 10 else "completed"))
            rows.append((
                f"e-{i}", f"Show{i % 5}", f"S03E{i:03d}", PRIORITY_MANUAL, st,
                0, None, ts, None, ts if st == "completed" else None, None, None, None, KIND_EXTRACTION, 0, ""
            ))
        conn.executemany(
            """
            INSERT INTO translation_queue
            (id, project_name, episode_name, priority, status, attempts, last_error,
             created_at, started_at, completed_at, next_retry_at, options, logs, kind, review_count, lang)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()

        now_iso = now.isoformat()
        cutoff = (now - timedelta(days=14)).strftime("%Y-%m-%d")

        # 1. dequeue_next bucket probe
        _assert_index_search_no_temp_sort(
            conn,
            "SELECT rowid AS _rowid, * FROM translation_queue "
            "WHERE kind = ? AND status = ? AND priority = ? "
            "AND (next_retry_at IS NULL OR next_retry_at <= ?) "
            "ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (KIND_TRANSLATION, "pending", PRIORITY_MANUAL, now_iso),
            "dequeue_next_bucket",
            expect_index="idx_tq_kind_status_priority_created",
        )
        # 2. peek bucket probe
        _assert_index_search_no_temp_sort(
            conn,
            "SELECT rowid AS _rowid, * FROM translation_queue "
            "WHERE kind = ? AND status = ? AND priority = ? "
            "AND (next_retry_at IS NULL OR next_retry_at <= ?) "
            "ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (KIND_TRANSLATION, "queued", PRIORITY_RUN_NOW, now_iso),
            "peek_bucket",
            expect_index="idx_tq_kind_status_priority_created",
        )
        # 3. ClaimsMixin._pending_items bounded bucket probe
        _assert_index_search_no_temp_sort(
            conn,
            "SELECT rowid AS _rowid, id, project_name, episode_name, created_at FROM translation_queue "
            "WHERE kind = ? AND status = ? AND priority = ? "
            "AND (next_retry_at IS NULL OR next_retry_at <= ?) "
            "ORDER BY created_at ASC, rowid ASC LIMIT 200",
            (KIND_TRANSLATION, "pending", PRIORITY_HIGH, now_iso),
            "claims_pending_items_bucket",
            expect_index="idx_tq_kind_status_priority_created",
        )
        # 4. WorkspacesMixin._claim_from_queue bucket probe
        _assert_index_search_no_temp_sort(
            conn,
            "SELECT rowid AS _rowid, * FROM translation_queue "
            "WHERE kind = ? AND status = ? AND priority = ? "
            "AND (next_retry_at IS NULL OR next_retry_at <= ?) "
            "ORDER BY created_at ASC, rowid ASC LIMIT 50",
            (KIND_TRANSLATION, "pending", PRIORITY_WEBHOOK, now_iso),
            "workspaces_claim_from_queue_bucket",
            expect_index="idx_tq_kind_status_priority_created",
        )
        # 5. AgentTaskService.list_pending_tasks bucket probe
        _assert_index_search_no_temp_sort(
            conn,
            "SELECT rowid AS _rowid, id, project_name, episode_name, priority, status, created_at, lang, options "
            "FROM translation_queue "
            "WHERE kind = ? AND status = ? AND priority = ? "
            "ORDER BY created_at ASC, rowid ASC",
            (KIND_TRANSLATION, "pending", PRIORITY_MANUAL),
            "list_pending_tasks_bucket",
            expect_index="idx_tq_kind_status_priority_created",
        )
        # 6. get_extractions status-group bucket probe
        _assert_index_search_no_temp_sort(
            conn,
            "SELECT rowid AS _rowid, * FROM translation_queue "
            "WHERE kind = ? AND status = ? AND priority = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 50",
            (KIND_EXTRACTION, "completed", PRIORITY_MANUAL),
            "get_extractions_bucket",
            expect_index="idx_tq_kind_status_priority_created",
        )
        # 7. by_project (routers/queue.py) — covering index SEARCH with no temp GROUP BY
        _assert_index_search_no_temp_sort(
            conn,
            "SELECT project_name, status, COUNT(*) as cnt FROM translation_queue "
            "WHERE kind = 'translation' AND status IN ('pending', 'queued', 'running') "
            "GROUP BY project_name, status",
            (),
            "by_project_queue",
            expect_index="idx_tq_active3_kind_project_status",
            expect_covering=True,
            forbid_temp_group_by=True,
        )
        # 8a. completions_by_day — bounded covering-index SEARCH on idx_tq_completed_at
        _assert_index_search_no_temp_sort(
            conn,
            "SELECT substr(completed_at, 1, 10) AS d, COUNT(*) AS c FROM translation_queue "
            "WHERE kind = 'translation' AND status = 'completed' AND completed_at IS NOT NULL "
            "AND completed_at >= ? GROUP BY d ORDER BY d DESC LIMIT 14",
            (cutoff,),
            "completions_by_day_bounded",
            expect_index="idx_tq_completed_at",
            expect_covering=True,
        )
        # 8b. has_other_active_project_items (with and without exclude_item_id)
        _assert_index_search_no_temp_sort(
            conn,
            "SELECT 1 FROM translation_queue "
            "WHERE project_name = ? COLLATE NOCASE AND kind = ? "
            "AND status IN ('pending', 'queued', 'running') AND id != ? LIMIT 1",
            ("show0", KIND_TRANSLATION, "p-0"),
            "has_other_active_project_items_excl",
            expect_index="idx_tq_active3_kind_project_nocase_status",
        )
        _assert_index_search_no_temp_sort(
            conn,
            "SELECT 1 FROM translation_queue "
            "WHERE project_name = ? COLLATE NOCASE AND kind = ? "
            "AND status IN ('pending', 'queued', 'running') LIMIT 1",
            ("show0", KIND_TRANSLATION),
            "has_other_active_project_items",
            expect_index="idx_tq_active3_kind_project_nocase_status",
            expect_covering=True,
        )


def test_get_extractions_preserves_status_priority_and_filters(temp_db):
    q = TranslationQueue(temp_db)
    base = datetime(2026, 2, 1, 12, 0, 0, tzinfo=timezone.utc)

    def _ins(rid, project, status, priority, offset_sec, kind=KIND_EXTRACTION):
        ts = (base + timedelta(seconds=offset_sec)).isoformat()
        with q._conn() as conn:
            conn.execute(
                """
                INSERT INTO translation_queue
                (id, project_name, episode_name, priority, status, created_at, kind, lang)
                VALUES (?, ?, ?, ?, ?, ?, ?, '')
                """,
                (rid, project, rid, priority, status, ts, kind),
            )
            conn.commit()

    _ins("tr-ignore", "ShowA", "running", PRIORITY_HIGH, 99, kind=KIND_TRANSLATION)
    _ins("run-1", "ShowA", "running", PRIORITY_MANUAL, 10)
    _ins("pend-hi", "ShowA", "pending", PRIORITY_HIGH, 10)
    _ins("que-man-new", "ShowB", "queued", PRIORITY_MANUAL, 20)
    _ins("pend-man-old", "ShowA", "pending", PRIORITY_MANUAL, 15)
    _ins("fail-1", "ShowB", "failed", PRIORITY_MANUAL, 30)
    _ins("comp-new", "ShowA", "completed", PRIORITY_BACKLOG, 50)
    _ins("comp-old", "ShowA", "completed", PRIORITY_BACKLOG, 5)
    _ins("other-1", "ShowA", "cancelled", PRIORITY_MANUAL, 40)

    assert [r["id"] for r in q.get_extractions(limit=50)] == [
        "run-1",
        "pend-hi",
        "que-man-new",
        "pend-man-old",
        "fail-1",
        "comp-new",
        "comp-old",
        "other-1",
    ]
    assert [r["id"] for r in q.get_extractions(limit=3)] == ["run-1", "pend-hi", "que-man-new"]
    assert [r["id"] for r in q.get_extractions(limit=50, active_only=True)] == [
        "run-1",
        "pend-hi",
        "que-man-new",
        "pend-man-old",
    ]
    assert [r["id"] for r in q.get_extractions(limit=50, project="showb")] == ["que-man-new", "fail-1"]
    assert q.get_extractions(limit=0) == []


def test_completions_by_day_bounded_and_sparse_fallback(temp_db):
    q = TranslationQueue(temp_db)
    now = datetime.now(timezone.utc)

    # Sparse history strictly older than 14 days must still be returned via fallback
    with q._conn() as conn:
        for idx, days_ago in enumerate((60, 60, 45, 30)):
            ts = (now - timedelta(days=days_ago, minutes=idx)).isoformat()
            conn.execute(
                """
                INSERT INTO translation_queue
                (id, project_name, episode_name, priority, status, created_at, completed_at, kind, lang)
                VALUES (?, 'ShowA', ?, 1, 'completed', ?, ?, 'translation', '')
                """,
                (f"old-{idx}", f"E{idx}", ts, ts),
            )
        conn.commit()

    sparse = q.completions_by_day(14)
    assert len(sparse) == 3
    assert [d["count"] for d in sparse] == [1, 1, 2]
    assert q.completions_by_day(0) == []

    # Dense recent history (15 consecutive days) should return the 14 most recent days
    with q._conn() as conn:
        for d in range(15):
            ts = (now - timedelta(days=d)).isoformat()
            conn.execute(
                """
                INSERT INTO translation_queue
                (id, project_name, episode_name, priority, status, created_at, completed_at, kind, lang)
                VALUES (?, 'ShowB', ?, 1, 'completed', ?, ?, 'translation', '')
                """,
                (f"recent-{d}", f"R{d}", ts, ts),
            )
        conn.commit()

    dense = q.completions_by_day(14)
    assert len(dense) == 14
    expected_dates = [(now - timedelta(days=d)).strftime("%Y-%m-%d") for d in range(14)]
    assert [d["date"] for d in dense] == expected_dates
    assert all(d["count"] == 1 for d in dense)


def test_has_other_active_project_items_uses_nocase_and_excludes_inactive(temp_db):
    q = TranslationQueue(temp_db)
    id_active = q.enqueue("MyShow", "S01E01", PRIORITY_MANUAL)
    id_done = q.enqueue("MyShow", "S01E02", PRIORITY_MANUAL)
    q.update_status(id_done, status="completed", completed_at=datetime.now(timezone.utc).isoformat())
    id_paused = q.enqueue("MyShow", "S01E03", PRIORITY_MANUAL)
    q.update_status(id_paused, status="paused_daily_limit")

    assert q.has_other_active_project_items("myshow") is True
    assert q.has_other_active_project_items("myshow", exclude_item_id=id_active) is False

    id_second = q.enqueue("MYSHOW", "S01E04", PRIORITY_BACKLOG)
    assert q.has_other_active_project_items("myshow", exclude_item_id=id_active) is True
    assert q.has_other_active_project_items("myshow", exclude_item_id=id_active, kind=KIND_EXTRACTION) is False
    assert id_second


def test_dequeue_next_respects_max_priority_and_rowid_across_statuses(temp_db):
    q = TranslationQueue(temp_db)
    ts = "2026-03-01T12:00:00+00:00"
    with q._conn() as conn:
        # Insert pending before queued with identical priority and created_at
        conn.execute(
            """
            INSERT INTO translation_queue
            (id, project_name, episode_name, priority, status, created_at, kind, lang)
            VALUES ('first-pending', 'Show', 'E1', ?, 'pending', ?, 'translation', '')
            """,
            (PRIORITY_MANUAL, ts),
        )
        conn.execute(
            """
            INSERT INTO translation_queue
            (id, project_name, episode_name, priority, status, created_at, kind, lang)
            VALUES ('second-queued', 'Show', 'E2', ?, 'queued', ?, 'translation', '')
            """,
            (PRIORITY_MANUAL, ts),
        )
        conn.execute(
            """
            INSERT INTO translation_queue
            (id, project_name, episode_name, priority, status, created_at, kind, lang)
            VALUES ('run-now', 'Show', 'E3', ?, 'queued', ?, 'translation', '')
            """,
            (PRIORITY_RUN_NOW, ts),
        )
        conn.commit()

    # max_priority=2 excludes PRIORITY_RUN_NOW (10), and picks 'first-pending' by rowid
    peeked = q.peek(max_priority=2)
    assert peeked is not None and peeked["id"] == "first-pending"
    assert "_rowid" not in peeked

    claimed = q.dequeue_next(work_types=(KIND_TRANSLATION,), max_priority=2)
    assert claimed is not None and claimed["id"] == "first-pending"
    assert "_rowid" not in claimed

    # Without max_priority, RUN_NOW wins over remaining MANUAL item
    claimed2 = q.dequeue_next(work_types=(KIND_TRANSLATION,))
    assert claimed2 is not None and claimed2["id"] == "run-now"


def test_agent_pending_items_bounded_and_preserves_agent_priority_order(temp_db, monkeypatch):
    """Agent claims rank RUN_NOW (-2) > HIGH (-1) > WEBHOOK (0) > MANUAL (1) > SYNC (2) > BACKLOG (3) > LOW (5)
    and ClaimsMixin._pending_items respects its limit bound."""
    import utils.translation_queue as tq_mod
    from services import engine_policy
    from services.runner.claims import ClaimsMixin

    monkeypatch.setattr(tq_mod, "DB_FILE", temp_db)
    monkeypatch.setattr(engine_policy, "takes_queue", lambda eng: True)

    q = TranslationQueue(temp_db)
    base = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
    expected_order = [
        ("rn-1", PRIORITY_RUN_NOW, "queued", 10),
        ("hi-1", PRIORITY_HIGH, "pending", 5),
        ("wh-1", PRIORITY_WEBHOOK, "pending", 5),
        ("man-1", PRIORITY_MANUAL, "pending", 1),
        ("sync-1", PRIORITY_SYNC, "pending", 1),
        ("bl-1", PRIORITY_BACKLOG, "pending", 1),
        ("lo-1", PRIORITY_LOW, "pending", 1),
    ]
    with q._conn() as conn:
        for rid, prio, st, sec in reversed(expected_order):
            conn.execute(
                """
                INSERT INTO translation_queue
                (id, project_name, episode_name, priority, status, created_at, kind, lang)
                VALUES (?, 'Show', ?, ?, ?, ?, 'translation', '')
                """,
                (rid, rid, prio, st, (base + timedelta(seconds=sec)).isoformat()),
            )
        conn.commit()

    mixin = ClaimsMixin()
    all_items = mixin._pending_items(limit=200)
    assert [i["id"] for i in all_items] == [rid for rid, _, _, _ in expected_order]

    bounded = mixin._pending_items(limit=3)
    assert [i["id"] for i in bounded] == ["rn-1", "hi-1", "wh-1"]


def test_status_led_index_query_plans_and_behavior(temp_db):
    """Verify idx_tq_status_priority_created is used for unpause_daily_limit_items, clear, cancel_all, and get_all(include_all_kinds=True)."""
    q = TranslationQueue(temp_db)
    base = datetime(2026, 4, 1, 12, 0, 0, tzinfo=timezone.utc)

    with q._conn() as conn:
        rows = []
        for i in range(120):
            ts = (base + timedelta(seconds=i)).isoformat()
            kind = KIND_EXTRACTION if i % 10 == 0 else KIND_TRANSLATION
            prio = PRIORITY_MANUAL if i % 15 == 0 else PRIORITY_BACKLOG
            rows.append((
                f"comp-{i}", f"Show{i % 5}", f"S01E{i:03d}", prio, "completed",
                1, None, ts, ts, ts, None, None, None, kind, 0, ""
            ))
        for i in range(5):
            ts = (base + timedelta(seconds=200 + i)).isoformat()
            rows.append((
                f"paused-{i}", "Show0", f"S02E{i:03d}", PRIORITY_MANUAL, "paused_daily_limit",
                1, None, ts, None, None, None, json.dumps({"model": "gemini-2.5-flash"}), None, KIND_TRANSLATION, 0, ""
            ))
        for i in range(4):
            ts = (base + timedelta(seconds=300 + i)).isoformat()
            rows.append((
                f"fail-{i}", "Show1", f"S03E{i:03d}", PRIORITY_BACKLOG, "failed",
                2, "err", ts, None, None, None, None, None, KIND_TRANSLATION, 0, ""
            ))
        rows.append((
            "pend-1", "Show0", "S04E01", PRIORITY_MANUAL, "pending",
            0, None, (base + timedelta(seconds=400)).isoformat(), None, None, None, None, None, KIND_TRANSLATION, 0, ""
        ))
        rows.append((
            "que-1", "Show0", "S04E02", PRIORITY_RUN_NOW, "queued",
            0, None, (base + timedelta(seconds=401)).isoformat(), None, None, None, None, None, KIND_EXTRACTION, 0, ""
        ))
        rows.append((
            "run-1", "Show0", "S04E03", PRIORITY_HIGH, "running",
            1, None, (base + timedelta(seconds=402)).isoformat(), (base + timedelta(seconds=402)).isoformat(),
            None, None, None, None, KIND_TRANSLATION, 0, ""
        ))
        conn.executemany(
            """
            INSERT INTO translation_queue
            (id, project_name, episode_name, priority, status, attempts, last_error,
             created_at, started_at, completed_at, next_retry_at, options, logs, kind, review_count, lang)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()

        # 1. unpause_daily_limit_items (both direct UPDATE and filtered SELECT paths)
        _assert_index_search_no_temp_sort(
            conn,
            "UPDATE translation_queue SET status = 'pending', next_retry_at = NULL WHERE status = 'paused_daily_limit'",
            (),
            "unpause_daily_limit_items_update",
            expect_index="idx_tq_status_priority_created",
        )
        _assert_index_search_no_temp_sort(
            conn,
            "SELECT id, options FROM translation_queue WHERE status = 'paused_daily_limit'",
            (),
            "unpause_daily_limit_items_select",
            expect_index="idx_tq_status_priority_created",
        )

        # 2. clear (history, active, pending, failed, completed, postponed, cancelled)
        for label, sql, params in (
            ("clear_history", "DELETE FROM translation_queue WHERE status IN ('completed', 'cancelled', 'failed')", ()),
            ("clear_active", "DELETE FROM translation_queue WHERE status IN ('pending', 'queued', 'running', 'paused', 'paused_daily_limit', 'postponed')", ()),
            ("clear_pending", "DELETE FROM translation_queue WHERE status IN ('pending', 'queued')", ()),
            ("clear_failed", "DELETE FROM translation_queue WHERE status = 'failed'", ()),
            ("clear_completed", "DELETE FROM translation_queue WHERE status = 'completed'", ()),
            ("clear_postponed", "DELETE FROM translation_queue WHERE status = 'postponed'", ()),
            ("clear_cancelled", "DELETE FROM translation_queue WHERE status = 'cancelled'", ()),
            ("clear_param", "DELETE FROM translation_queue WHERE status = ?", ("failed",)),
        ):
            _assert_index_search_no_temp_sort(
                conn,
                sql,
                params,
                label,
                expect_index="idx_tq_status_priority_created",
            )

        # 3. cancel_all (active, pending, running, specific status)
        for label, sql, params in (
            ("cancel_all_active", "UPDATE translation_queue SET status = 'cancelled' WHERE status IN ('pending', 'queued', 'running', 'paused_daily_limit', 'paused', 'postponed')", ()),
            ("cancel_all_pending", "UPDATE translation_queue SET status = 'cancelled' WHERE status IN ('pending', 'queued')", ()),
            ("cancel_all_running", "UPDATE translation_queue SET status = 'cancelled' WHERE status = 'running'", ()),
            ("cancel_all_param", "UPDATE translation_queue SET status = 'cancelled' WHERE status = ?", ("paused_daily_limit",)),
        ):
            _assert_index_search_no_temp_sort(
                conn,
                sql,
                params,
                label,
                expect_index="idx_tq_status_priority_created",
            )

        # 4. get_all(include_all_kinds=True) status-led bucket queries
        _assert_index_search_no_temp_sort(
            conn,
            "SELECT DISTINCT priority FROM translation_queue WHERE status = ?",
            ("completed",),
            "get_all_all_kinds_distinct_priority",
            expect_index="idx_tq_status_priority_created",
            expect_covering=True,
        )
        _assert_index_search_no_temp_sort(
            conn,
            "SELECT id, project_name, episode_name, kind, status, priority, created_at "
            "FROM translation_queue WHERE status = ? AND priority = ? ORDER BY created_at DESC LIMIT ?",
            ("completed", PRIORITY_BACKLOG, 100),
            "get_all_all_kinds_status_priority_bucket",
            expect_index="idx_tq_status_priority_created",
        )
        plan_pq = [
            row["detail"]
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM translation_queue "
                "WHERE status IN ('pending', 'queued') "
                "ORDER BY CASE WHEN priority = 10 THEN -3 WHEN priority = 1 THEN -2 ELSE priority END ASC, created_at DESC LIMIT ?",
                (100,),
            ).fetchall()
        ]
        assert any("SEARCH translation_queue USING INDEX idx_tq_status_priority_created" in line for line in plan_pq), (
            f"Expected idx_tq_status_priority_created SEARCH for pending/queued, got: {plan_pq}"
        )

    # Trace actual SQL emitted by get_all(include_all_kinds=True, limit=100)
    traced_sql = []
    real_conn_ctx = q._conn

    class _TracingConnCtx:
        def __enter__(self_inner):
            self_inner._ctx = real_conn_ctx()
            c = self_inner._ctx.__enter__()
            c.set_trace_callback(traced_sql.append)
            return c

        def __exit__(self_inner, exc_type, exc_val, exc_tb):
            try:
                self_inner._ctx.__exit__(exc_type, exc_val, exc_tb)
            finally:
                pass

    q._conn = lambda: _TracingConnCtx()
    try:
        items = q.get_all(include_all_kinds=True, limit=100)
    finally:
        q._conn = real_conn_ctx

    assert len(items) == 100
    assert not any("SELECT DISTINCT kind FROM translation_queue" in s for s in traced_sql), (
        f"get_all(include_all_kinds=True) must not execute SELECT DISTINCT kind: {traced_sql}"
    )

    # Every traced SELECT on translation_queue must use idx_tq_status_priority_created
    with q._conn() as conn:
        for stmt in traced_sql:
            if "FROM translation_queue" in stmt:
                plan = [row["detail"] for row in conn.execute(f"EXPLAIN QUERY PLAN {stmt}").fetchall()]
                assert any(
                    "SEARCH translation_queue" in line and "idx_tq_status_priority_created" in line
                    for line in plan
                ), f"Expected idx_tq_status_priority_created SEARCH for traced SQL:\n{stmt}\nPlan: {plan}"

    # Verify exact ordering: running -> pending/queued (RUN_NOW before MANUAL) -> paused_daily_limit -> failed -> completed (MANUAL before BACKLOG, newest first)
    ids = [r["id"] for r in items]
    assert ids[0] == "run-1"
    assert ids[1:3] == ["que-1", "pend-1"]
    assert ids[3:8] == [f"paused-{i}" for i in range(4, -1, -1)]
    assert ids[8:12] == [f"fail-{i}" for i in range(3, -1, -1)]
    # Completed MANUAL rows (i = 105, 90, 75, 60, 45, 30, 15, 0) come before completed BACKLOG rows
    expected_manual_comp = [f"comp-{i}" for i in range(105, -1, -15)]
    assert ids[12:12 + len(expected_manual_comp)] == expected_manual_comp
    # Next item is the newest completed BACKLOG row (comp-119)
    assert ids[12 + len(expected_manual_comp)] == "comp-119"


@pytest.mark.asyncio
async def test_translate_episode_dedup_uses_nocase_unique_index(temp_db, monkeypatch):
    """Verify routers.pipeline.translate_episode executes a COLLATE NOCASE dedup query that uses idx_translation_queue_nocase."""
    from routers.pipeline import translate_episode
    from routers.schemas import TranslateRequest
    from utils import storage

    monkeypatch.setattr("utils.translation_queue.DB_FILE", temp_db)
    monkeypatch.setattr("routers.pipeline.validate_api_key", lambda: None)

    project_name = "NocaseDedupShow"
    storage.create_project(project_name, {
        "show_name": project_name,
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-2.5-flash"},
    })

    q = TranslationQueue(temp_db)
    existing_id = q.enqueue(project_name, "S01E01", PRIORITY_MANUAL)

    traced_sql = []
    real_conn = TranslationQueue._conn

    class _TracingConnCtx:
        def __init__(self_inner, tq_self):
            self_inner._tq_self = tq_self

        def __enter__(self_inner):
            self_inner._ctx = real_conn(self_inner._tq_self)
            c = self_inner._ctx.__enter__()
            c.set_trace_callback(traced_sql.append)
            return c

        def __exit__(self_inner, exc_type, exc_val, exc_tb):
            return self_inner._ctx.__exit__(exc_type, exc_val, exc_tb)

    monkeypatch.setattr(TranslationQueue, "_conn", lambda self: _TracingConnCtx(self))

    req = TranslateRequest()
    res = await translate_episode(project_name.lower(), "s01e01", req)
    assert res["item_id"] == existing_id
    assert res["job_id"] == f"bg_{existing_id}"

    dedup_queries = [
        s for s in traced_sql
        if "SELECT id FROM translation_queue" in s and "status IN ('pending', 'running')" in s
    ]
    assert dedup_queries, f"Expected translate_episode dedup SELECT in traced SQL: {traced_sql}"

    # Verify the actual executed SQL uses idx_translation_queue_nocase with no temp B-tree sort
    with real_conn(q) as conn:
        for sql in dedup_queries:
            _assert_index_search_no_temp_sort(
                conn,
                sql,
                (),
                "translate_episode_dedup",
                expect_index="idx_translation_queue_nocase",
            )

