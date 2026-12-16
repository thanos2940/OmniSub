"""
Regression tests for TranslationQueue.get_items_by_ids and offloaded Stage 3 monitor poll ticks.

Verifies:
1. TranslationQueue.get_items_by_ids handles empty lists, duplicates, missing IDs, arbitrary
   list sizes (>999 IDs), chunking, explicit column projection, and SQLite primary-key index usage.
2. Thread-local SQLite connections remain isolated per worker thread.
3. _monitor_stage3_queue_progress never invokes queue.get_all, executes queue lookups and
   storage.load_episode_metadata off the asyncio event-loop thread via asyncio.to_thread,
   caches cue counts across ticks, and falls back to queue.get_item on a worker thread for
   test doubles lacking get_items_by_ids.
"""

import asyncio
import os
import re
import sqlite3
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from routers.pipeline import _monitor_stage3_queue_progress
from utils import storage
from utils.jobs_manager import JobStatus, create_job, jobs
from utils.translation_queue import (
    KIND_TRANSLATION,
    PRIORITY_MANUAL,
    TranslationQueue,
)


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


def _seed_rows(queue: TranslationQueue, count: int, prefix: str = "item") -> list[str]:
    now_iso = datetime.now(timezone.utc).isoformat()
    ids = [f"{prefix}-{i}" for i in range(count)]
    rows = [
        (
            item_id,
            f"Proj{i % 5}",
            f"S01E{i:04d}",
            PRIORITY_MANUAL,
            "pending" if i % 2 == 0 else "completed",
            0,
            None,
            now_iso,
            None,
            None,
            None,
            '{"model": "gemini-2.5-flash"}',
            '["log1"]',
            KIND_TRANSLATION,
            0,
            "",
        )
        for i, item_id in enumerate(ids)
    ]
    with queue._conn() as conn:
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
    return ids


class TestGetItemsByIds:
    def test_empty_ids_returns_empty_dict_without_querying(self, temp_db):
        queue = TranslationQueue(db_path=temp_db)
        with patch.object(queue, "_conn", side_effect=AssertionError("Should not open connection for empty list")):
            assert queue.get_items_by_ids([]) == {}

    def test_returns_matching_rows_with_default_monitor_columns(self, temp_db):
        queue = TranslationQueue(db_path=temp_db)
        ids = _seed_rows(queue, 10)

        # Include duplicates and non-existent IDs
        requested = [ids[0], ids[5], ids[0], "nonexistent-id", ids[9]]
        result = queue.get_items_by_ids(requested)

        assert set(result.keys()) == {ids[0], ids[5], ids[9]}
        for iid in (ids[0], ids[5], ids[9]):
            assert set(result[iid].keys()) == {"id", "status", "episode_name", "project_name"}
            assert result[iid]["id"] == iid

    def test_explicit_columns_and_all_columns_and_validation(self, temp_db):
        queue = TranslationQueue(db_path=temp_db)
        ids = _seed_rows(queue, 3)

        # Explicit column list without 'id' still keys by 'id'
        partial = queue.get_items_by_ids([ids[0]], columns=("status", "priority"))
        assert set(partial[ids[0]].keys()) == {"id", "status", "priority"}
        assert partial[ids[0]]["priority"] == PRIORITY_MANUAL

        # columns=None selects full row
        full = queue.get_items_by_ids([ids[0]], columns=None)
        assert "options" in full[ids[0]]
        assert "logs" in full[ids[0]]

        # Invalid column raises ValueError
        with pytest.raises(ValueError, match="Invalid translation_queue column"):
            queue.get_items_by_ids([ids[0]], columns=("id", "status; DROP TABLE translation_queue"))

        # Non-positive chunk_size raises ValueError
        with pytest.raises(ValueError, match="chunk_size"):
            queue.get_items_by_ids([ids[0]], chunk_size=0)

    def test_chunks_large_id_lists_above_sqlite_variable_limit(self, temp_db):
        queue = TranslationQueue(db_path=temp_db)
        ids = _seed_rows(queue, 1250)

        # Default chunk_size=500 handles >999 IDs cleanly across 3 chunks
        result = queue.get_items_by_ids(ids)
        assert len(result) == 1250
        assert result[ids[0]]["episode_name"] == "S01E0000"
        assert result[ids[-1]]["episode_name"] == "S01E1249"

        # Verify custom small chunk_size executes the expected number of queries
        executed_queries = []
        with queue._conn() as real_conn:
            class CountingConn:
                def execute(self, sql, params=()):
                    executed_queries.append((sql, list(params)))
                    return real_conn.execute(sql, params)

            with patch.object(queue, "_conn") as mock_conn_cm:
                mock_conn_cm.return_value.__enter__.return_value = CountingConn()
                mock_conn_cm.return_value.__exit__.return_value = False
                subset = ids[:25]
                chunked = queue.get_items_by_ids(subset, chunk_size=10)

        assert len(chunked) == 25
        assert len(executed_queries) == 3
        assert [len(params) for _, params in executed_queries] == [10, 10, 5]

    def test_explain_query_plan_uses_primary_key_index(self, temp_db):
        queue = TranslationQueue(db_path=temp_db)
        ids = _seed_rows(queue, 200)

        with queue._conn() as conn:
            plan = [
                row["detail"]
                for row in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT id, status, episode_name, project_name "
                    "FROM translation_queue WHERE id IN (?, ?, ?)",
                    ids[:3],
                ).fetchall()
            ]
        assert plan
        for line in plan:
            if re.search(r"\bSCAN\s+translation_queue\b", line) and "USING" not in line:
                pytest.fail(f"Full-table SCAN detected for get_items_by_ids: {plan}")
        assert any("USING INDEX" in line or "USING PRIMARY KEY" in line for line in plan), plan

    def test_thread_local_connections_isolated_across_worker_threads(self, temp_db):
        queue = TranslationQueue(db_path=temp_db)
        ids = _seed_rows(queue, 10)
        barrier = threading.Barrier(3)

        def worker(_idx: int):
            barrier.wait()
            res = queue.get_items_by_ids(ids[:3])
            conn_id = id(queue._get_connection())
            return threading.get_ident(), conn_id, len(res)

        with ThreadPoolExecutor(max_workers=3) as pool:
            outcomes = list(pool.map(worker, range(3)))

        thread_ids = {t for t, _, _ in outcomes}
        conn_ids = {c for _, c, _ in outcomes}
        assert len(thread_ids) == 3
        assert len(conn_ids) == 3
        assert all(count == 3 for _, _, count in outcomes)


class TestStage3MonitorOffloading:
    @pytest.mark.asyncio
    async def test_monitor_never_calls_get_all_and_offloads_sqlite_and_metadata_reads(
        self, temp_db, monkeypatch
    ):
        queue = TranslationQueue(db_path=temp_db)
        item1 = queue.enqueue("OffloadShow", "S01E01", priority=PRIORITY_MANUAL)
        item2 = queue.enqueue("OffloadShow", "S01E02", priority=PRIORITY_MANUAL)
        queue.update_status(item1, status="running")

        loop_thread_id = threading.get_ident()
        lookup_threads: list[int] = []
        metadata_threads: list[int] = []
        metadata_calls: list[tuple[str, str]] = []

        orig_get_items_by_ids = queue.get_items_by_ids

        def tracked_get_items_by_ids(item_ids, *args, **kwargs):
            lookup_threads.append(threading.get_ident())
            return orig_get_items_by_ids(item_ids, *args, **kwargs)

        def forbidden_get_all(*args, **kwargs):
            raise AssertionError("queue.get_all must NOT be called by _monitor_stage3_queue_progress")

        def tracked_load_metadata(proj, ep):
            metadata_threads.append(threading.get_ident())
            metadata_calls.append((proj, ep))
            return {"line_count": 250}

        monkeypatch.setattr(queue, "get_items_by_ids", tracked_get_items_by_ids)
        monkeypatch.setattr(queue, "get_all", forbidden_get_all)
        monkeypatch.setattr(storage, "load_episode_metadata", tracked_load_metadata)

        parent_id = create_job("test_offload_stage3", "OffloadShow")
        jobs[f"bg_{item1}"] = JobStatus(
            id=f"bg_{item1}",
            status="running",
            progress=50.0,
            scene_status={"Scene 1": "completed", "Scene 2": "running"},
        )

        with patch("utils.translation_queue.TranslationQueue", return_value=queue):
            monitor_task = asyncio.create_task(
                _monitor_stage3_queue_progress(
                    parent_id,
                    [item1, item2],
                    base_progress=50.0,
                    poll_interval=0.03,
                )
            )

            await asyncio.sleep(0.08)
            parent = jobs[parent_id]
            assert parent.status == "running"
            assert parent.cues_total == 500
            assert parent.scenes_done == 1
            assert parent.scenes_total == 2

            # Complete both items on a second tick to verify metadata caching
            queue.update_status(item1, status="completed")
            queue.update_status(item2, status="completed")
            await asyncio.wait_for(monitor_task, timeout=2.0)

        assert jobs[parent_id].status == "completed"
        assert jobs[parent_id].cues_translated == 500
        assert jobs[parent_id].cues_total == 500

        # Every DB lookup and metadata read MUST have run off the event-loop thread
        assert lookup_threads, "Expected at least one batch lookup"
        assert all(tid != loop_thread_id for tid in lookup_threads), (
            f"SQLite lookup ran on event-loop thread {loop_thread_id}: {lookup_threads}"
        )
        assert metadata_threads, "Expected metadata reads for uncached episodes"
        assert all(tid != loop_thread_id for tid in metadata_threads), (
            f"Metadata read ran on event-loop thread {loop_thread_id}: {metadata_threads}"
        )
        # Each episode's metadata should be read only once and cached across subsequent ticks
        assert sorted(metadata_calls) == [("OffloadShow", "S01E01"), ("OffloadShow", "S01E02")]

    @pytest.mark.asyncio
    async def test_monitor_fallback_to_get_item_for_test_double_runs_on_worker_thread(self):
        loop_thread_id = threading.get_ident()
        get_item_threads: list[int] = []

        class LegacyTestDoubleQueue:
            def get_all(self, limit=1000):
                raise AssertionError("get_all must not be called even for test doubles")

            def get_item(self, iid):
                get_item_threads.append(threading.get_ident())
                return {"id": iid, "status": "completed", "episode_name": "S01E01"}

        parent_id = create_job("test_legacy_double", "LegacyProj")
        with patch("utils.translation_queue.TranslationQueue", return_value=LegacyTestDoubleQueue()):
            await _monitor_stage3_queue_progress(
                parent_id,
                ["legacy_1"],
                base_progress=0.0,
                poll_interval=0.02,
            )

        assert jobs[parent_id].status == "completed"
        assert get_item_threads
        assert all(tid != loop_thread_id for tid in get_item_threads)
