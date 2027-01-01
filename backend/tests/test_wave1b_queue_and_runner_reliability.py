"""Wave 1B regression tests for Pillar 1 Queue & Agent Runner reliability:
- P1-10: _init_db legacy migrations preserving updated_at, _claim_specific attempts increment,
         log() I/O outside runner.lock, bounded antigravity_quota timeout with process kill.
- P1-5:  SQLite queue_meta + triggers bumping get_queue_state_version() on raw SQL updates,
         _changed() on enqueue/enqueue_many/release_agent_items/unpause_daily_limit_items,
         enqueue() never overwriting a running row.
- P1-1:  Head-of-line starvation fix when one show has >=250 pending episodes at per_show cap
         while preserving Run Now priority ordering.
- P1-4:  agent_cli._call_model_once stdin feeder thread avoiding Windows pipe deadlocks.
- P1-6:  AgentRunner._register_proc / _unregister_proc eliminating stop/cancel/Popen orphan races.
"""

from __future__ import annotations

import builtins
import json
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from main import app
from services import agent_cli, agent_runner
from services.agent_runner import AgentRunner, BOOTSTRAP_STATE
from services.agent_task_service import AgentTaskService
from utils import storage
from utils.translation_queue import (
    KIND_TRANSLATION,
    PRIORITY_BACKLOG,
    PRIORITY_MANUAL,
    PRIORITY_RUN_NOW,
    QUEUE_STATUS_RUNNING,
    TranslationQueue,
    get_queue_state_version,
)


def _fresh_queue(db_path: Path) -> TranslationQueue:
    TranslationQueue._initialized_dbs.discard(str(db_path.resolve()))
    return TranslationQueue(db_path=db_path)


# ===========================================================================
# 1. P1-10: Legacy DB migration preserving updated_at & triggers
# ===========================================================================

class TestLegacySchemaMigration:

    def test_upgrade_legacy_schema_without_lang_kind_or_updated_at(self, tmp_path: Path):
        db = tmp_path / "legacy_v1.db"
        conn = sqlite3.connect(db)
        conn.execute("""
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
                UNIQUE(project_name, episode_name)
            )
        """)
        conn.execute(
            "INSERT INTO translation_queue "
            "(id, project_name, episode_name, priority, status, attempts, created_at) "
            "VALUES ('legacy-1', 'OldShow', 'S01E01', 1, 'pending', 0, '2025-01-01T00:00:00+00:00')"
        )
        conn.commit()
        conn.close()

        q = _fresh_queue(db)
        with q._conn() as c:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(translation_queue)").fetchall()}
            assert {"lang", "kind", "review_count", "updated_at", "options", "logs"}.issubset(cols)
            triggers = {
                r["name"]
                for r in c.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'translation_queue'"
                ).fetchall()
            }
            assert {
                "trg_tq_state_version_ins",
                "trg_tq_state_version_upd",
                "trg_tq_state_version_del",
            }.issubset(triggers)

        # All updated_at-touching operations must succeed cleanly on the upgraded DB.
        assert q.postpone_item("legacy-1") is True
        row = q.get_item("legacy-1")
        assert row["status"] == "postponed"
        assert row["updated_at"] is not None

        assert q.continue_item("legacy-1", boost_priority=True) is True
        row = q.get_item("legacy-1")
        assert row["status"] == "queued"
        assert row["priority"] == PRIORITY_RUN_NOW

        assert q.stop_item("legacy-1") is True
        assert q.get_item("legacy-1")["status"] == "cancelled"

        # Triggers survive the rebuild and bump version on raw SQL update.
        v_before = get_queue_state_version(db)
        with q._conn() as c:
            c.execute("UPDATE translation_queue SET status = 'pending' WHERE id = 'legacy-1'")
            c.commit()
        assert get_queue_state_version(db) > v_before

    def test_upgrade_lang_schema_without_kind_in_unique_preserves_updated_at(self, tmp_path: Path):
        db = tmp_path / "legacy_v2_kindmig.db"
        conn = sqlite3.connect(db)
        conn.execute("""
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
                updated_at TEXT,
                UNIQUE(project_name, episode_name, lang)
            )
        """)
        conn.execute(
            "INSERT INTO translation_queue "
            "(id, project_name, episode_name, priority, status, attempts, created_at, review_count, updated_at) "
            "VALUES ('legacy-2', 'MidShow', 'S01E02', 2, 'pending', 1, '2025-02-01T00:00:00+00:00', 7, '2025-02-02T12:00:00+00:00')"
        )
        conn.commit()
        conn.close()

        q = _fresh_queue(db)
        row = q.get_item("legacy-2")
        assert row is not None
        assert row["review_count"] == 7
        assert row["updated_at"] == "2025-02-02T12:00:00+00:00"
        assert q.postpone_item("legacy-2") is True


# ===========================================================================
# 2. P1-5: Triggers, queue state version, _changed(), and running-row safety
# ===========================================================================

class TestQueueVersioningAndUpsert:

    def test_raw_sql_updates_bump_version_and_invalidate_etag_even_with_constant_ntfs_stat(
        self, tmp_path: Path, monkeypatch
    ):
        db = tmp_path / "ntfs_etag.db"
        monkeypatch.setattr("utils.translation_queue.DB_FILE", db)
        q = _fresh_queue(db)
        item_id = q.enqueue("NtfsShow", "S01E01", priority=PRIORITY_MANUAL)

        # Freeze _stat_path in routers.queue to simulate Windows NTFS WAL reuse where
        # st_mtime_ns and st_size stay unchanged after a write.
        from routers import queue as queue_router
        monkeypatch.setattr(queue_router, "_stat_path", lambda _p: (123456789, 4096))

        client = TestClient(app)
        r1 = client.get("/api/queue")
        assert r1.status_code == 200
        etag1 = r1.headers["etag"]

        # Same state -> 304
        assert client.get("/api/queue", headers={"If-None-Match": etag1}).status_code == 304

        # Raw SQL mutation (bypassing TranslationQueue._changed) MUST bump DB trigger version -> 200!
        v_before = get_queue_state_version(db)
        with q._conn() as conn:
            conn.execute("UPDATE translation_queue SET status = 'completed' WHERE id = ?", (item_id,))
            conn.commit()
        assert get_queue_state_version(db) > v_before

        r2 = client.get("/api/queue", headers={"If-None-Match": etag1})
        assert r2.status_code == 200
        assert r2.headers["etag"] != etag1

    def test_version_moves_in_the_transaction_that_changes_the_rows(self, tmp_path: Path):
        """The bump and the rows are one commit: written together, undone together - for raw SQL (one statement over
        several rows too) and for enqueue_many's multi-row INSERT."""
        db = tmp_path / "same_transaction.db"
        q = _fresh_queue(db)
        q.enqueue_many([{"project_name": "ShowT", "episode_name": f"S01E{i:02d}"} for i in range(1, 6)])
        outside = sqlite3.connect(db, isolation_level=None)   # another program: knows nothing of TranslationQueue
        watcher = sqlite3.connect(db, isolation_level=None)

        def version(conn) -> int:
            return conn.execute("SELECT value FROM queue_meta WHERE key = 'state_version'").fetchone()[0]

        try:
            start = version(watcher)
            assert start >= 5
            for end in ("ROLLBACK", "COMMIT"):
                outside.execute("BEGIN IMMEDIATE")
                changed = outside.execute("UPDATE translation_queue SET status = 'failed' WHERE project_name = 'ShowT'")
                assert changed.rowcount == 5
                assert version(outside) > start
                assert version(watcher) == start
                outside.execute(end)
                assert (version(watcher) > start) == (end == "COMMIT")

            before = version(watcher)
            outside.execute("DELETE FROM translation_queue WHERE episode_name = 'S01E05'")
            assert version(watcher) > before
        finally:
            outside.close()
            watcher.close()

    def test_mutation_methods_call_changed_and_bump_version(self, tmp_path: Path, monkeypatch):
        db = tmp_path / "changed_methods.db"
        q = _fresh_queue(db)
        reasons = []
        orig_changed = q._changed

        def spy_changed(reason: str, **scope) -> None:
            reasons.append(reason)
            orig_changed(reason, **scope)

        monkeypatch.setattr(q, "_changed", spy_changed)

        v0 = get_queue_state_version(db)
        id1 = q.enqueue("ShowM", "S01E01", priority=PRIORITY_MANUAL, options={"engine": "agent"})
        v1 = get_queue_state_version(db)
        assert v1 > v0 and "enqueue" in reasons

        ids = q.enqueue_many([
            {"project_name": "ShowM", "episode_name": "S01E02", "priority": PRIORITY_BACKLOG},
        ])
        v2 = get_queue_state_version(db)
        assert v2 > v1 and "enqueue_many" in reasons

        released = q.release_agent_items()
        v3 = get_queue_state_version(db)
        assert released == 1 and v3 > v2 and "release_agent_items" in reasons

        q.update_status(ids[0], status="paused_daily_limit")
        reasons.clear()
        v4 = get_queue_state_version(db)
        q.unpause_daily_limit_items(None)
        v5 = get_queue_state_version(db)
        assert v5 > v4 and "unpause_daily_limit_items" in reasons
        assert q.get_item(ids[0])["status"] == "pending"

    def test_enqueue_never_overwrites_running_row(self, tmp_path: Path):
        db = tmp_path / "running_guard.db"
        q = _fresh_queue(db)
        item_id = q.enqueue("RunShow", "S01E01", priority=PRIORITY_BACKLOG, options={"model": "orig"})
        claimed = q.claim_next()
        assert claimed is not None and claimed["id"] == item_id
        assert claimed["status"] == QUEUE_STATUS_RUNNING
        orig_started = claimed["started_at"]

        # Re-enqueue with explicit RUN_NOW + force=True must NOT clobber the running row.
        returned_id = q.enqueue(
            "runshow",
            "s01e01",
            priority=PRIORITY_RUN_NOW,
            options={"model": "override", "force": True},
        )
        assert returned_id == item_id
        row = q.get_item(item_id)
        assert row["status"] == QUEUE_STATUS_RUNNING
        assert row["attempts"] == 1
        assert row["started_at"] == orig_started
        assert json.loads(row["options"]) == {"model": "orig"}

        # Same guarantee for enqueue_many.
        batch_ids = q.enqueue_many([{
            "project_name": "RUNSHOW",
            "episode_name": "S01E01",
            "priority": PRIORITY_RUN_NOW,
            "options": {"model": "override2", "force": True},
        }])
        assert batch_ids == [item_id]
        row2 = q.get_item(item_id)
        assert row2["status"] == QUEUE_STATUS_RUNNING
        assert row2["attempts"] == 1
        assert json.loads(row2["options"]) == {"model": "orig"}


# ===========================================================================
# 3. P1-10: _claim_specific increments returned attempts
# ===========================================================================

class TestClaimSpecificAttempts:

    def test_claim_specific_increments_attempts_in_returned_dict(self, tmp_path: Path, monkeypatch):
        db = tmp_path / "claim_attempts.db"
        monkeypatch.setattr("utils.translation_queue.DB_FILE", db)
        q = _fresh_queue(db)
        svc = AgentTaskService(tasks_dir=tmp_path / "tasks")

        item_id = q.enqueue("AttemptShow", "S01E01", priority=PRIORITY_MANUAL)
        first = svc._claim_specific(item_id)
        assert first is not None
        assert first["attempts"] == 1
        assert q.get_item(item_id)["attempts"] == 1

        svc._release(item_id, "retry")
        second = svc._claim_specific(item_id)
        assert second is not None
        assert second["attempts"] == 2
        assert q.get_item(item_id)["attempts"] == 2


# ===========================================================================
# 4. P1-1: Head-of-line starvation fix preserving Run Now ordering
# ===========================================================================

class TestHeadOfLineStarvation:

    def test_250_pending_in_show_a_does_not_starve_show_b_and_keeps_run_now_order(
        self, tmp_path: Path, monkeypatch
    ):
        db = tmp_path / "hol_starvation.db"
        monkeypatch.setattr("utils.translation_queue.DB_FILE", db)
        q = _fresh_queue(db)
        svc = AgentTaskService(tasks_dir=tmp_path / "tasks")
        runner = AgentRunner(service=svc, state_dir=tmp_path / "state")
        runner.config["per_show"] = 2

        # Queue 250 pending episodes in Show A, then 1 in Show B, then 1 Run Now in Show C.
        show_a_items = [
            {"project_name": "Show A", "episode_name": f"S01E{i:03d}", "priority": PRIORITY_MANUAL}
            for i in range(1, 251)
        ]
        q.enqueue_many(show_a_items)
        show_b_id = q.enqueue("Show B", "S01E01", priority=PRIORITY_MANUAL)
        show_c_id = q.enqueue("Show C", "S01E01", priority=PRIORITY_BACKLOG)
        assert q.continue_item(show_c_id, boost_priority=True) is True  # Run Now (priority=10, status='queued')

        # Simulate lanes 1 and 2 already holding Show A at per_show=2 capacity.
        runner.held = {"task_a1": "Show A", "task_a2": "Show A"}

        # Stub build_claimed_workspace so _next_task focuses purely on claim selection.
        claimed_ids = []

        def fake_build(item):
            claimed_ids.append(item["id"])
            folder = tmp_path / "tasks" / f"task_{item['id']}"
            folder.mkdir(parents=True, exist_ok=True)
            svc._write_manifest(folder, {"task_id": f"task_{item['id']}", "status": "prepared"})
            return {
                "status": "claimed",
                "task_id": f"task_{item['id']}",
                "queue_id": item["id"],
                "project_name": item["project_name"],
                "episode_name": item["episode_name"],
                "workspace_dir": str(folder),
            }

        monkeypatch.setattr(svc, "build_claimed_workspace", fake_build)
        monkeypatch.setattr(runner, "_runner_tasks", lambda: [])

        # Lane 3 must skip saturated Show A in SQL and claim Run Now Show C first!
        task3 = runner._next_task(lane=2)
        assert task3 is not None
        assert task3["project_name"] == "Show C"
        assert task3["queue_id"] == show_c_id

        # Lane 4 must immediately claim Show B despite 250 Show A rows ahead of it!
        task4 = runner._next_task(lane=3)
        assert task4 is not None
        assert task4["project_name"] == "Show B"
        assert task4["queue_id"] == show_b_id
        assert claimed_ids == [show_c_id, show_b_id]


# ===========================================================================
# 5. P1-4: Stdin feeder thread prevents large-prompt pipe deadlock
# ===========================================================================

class TestStdinFeederThread:

    def test_large_prompt_with_noisy_child_output_does_not_deadlock(self, tmp_path: Path):
        # Child emits 160 KB to stdout/stderr BEFORE reading stdin (which is >200 KB),
        # then prints a valid Antigravity result event. Without a concurrent stdin feeder
        # thread, Windows pipe buffers (4-64 KB) deadlock here until IDLE_TIMEOUT.
        script = tmp_path / "noisy_cli.py"
        script.write_text(
            "import json, sys\n"
            "for i in range(400):\n"
            "    sys.stderr.write(f'startup diagnostic line {i:04d} ' + ('x' * 380) + '\\n')\n"
            "    sys.stderr.flush()\n"
            "data = sys.stdin.read()\n"
            "payload = json.loads(data)\n"
            "n = len(payload['message']['content'])\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': f'1| ok {n}'}}), flush=True)\n",
            encoding="utf-8",
        )
        big_prompt = "Line content " + ("A" * 220_000)
        stop = threading.Event()
        started = time.time()
        reply = agent_cli._call_model_once(
            "antigravity",
            [sys.executable, str(script)],
            "",
            big_prompt,
            tmp_path,
            stop,
        )
        elapsed = time.time() - started
        assert reply.failure == "", f"unexpected failure: {reply}"
        assert f"1| ok {len(big_prompt)}" in reply.text
        assert elapsed < 15.0

    def test_child_exiting_early_closes_stdin_cleanly(self, tmp_path: Path):
        script = tmp_path / "early_exit_cli.py"
        script.write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
        big_prompt = "B" * 200_000
        reply = agent_cli._call_model_once(
            "claude",
            [sys.executable, str(script)],
            "",
            big_prompt,
            tmp_path,
            threading.Event(),
        )
        assert reply.failure == "error"


# ===========================================================================
# 6. P1-6: _register_proc / _unregister_proc & stop_all synchronization
# ===========================================================================

class TestProcRegistrationRace:

    def test_register_proc_kills_immediately_if_already_stopped(self, tmp_path: Path, monkeypatch):
        runner = AgentRunner(service=AgentTaskService(tasks_dir=tmp_path / "tasks"), state_dir=tmp_path / "state")
        killed = []
        monkeypatch.setattr(agent_cli, "kill_process", lambda p: killed.append(p))

        runner.stop_event.set()
        fake_proc = MagicMock(spec=subprocess.Popen)
        assert runner._register_proc(0, fake_proc) is False
        assert killed == [fake_proc]
        assert 0 not in runner.procs

    def test_register_proc_kills_if_task_cancelled_but_not_during_bootstrap(self, tmp_path: Path, monkeypatch):
        runner = AgentRunner(service=AgentTaskService(tasks_dir=tmp_path / "tasks"), state_dir=tmp_path / "state")
        killed = []
        monkeypatch.setattr(agent_cli, "kill_process", lambda p: killed.append(p))

        runner.lanes[0] = {"state": "working", "task": "task_xyz"}
        runner.cancel_task("task_xyz")

        p1 = MagicMock(spec=subprocess.Popen)
        assert runner._register_proc(0, p1) is False
        assert killed == [p1]
        assert 0 not in runner.procs

        # During bootstrap, cancel_task leaves the context build alone.
        runner.lanes[0] = {"state": BOOTSTRAP_STATE, "task": "task_xyz"}
        p2 = MagicMock(spec=subprocess.Popen)
        assert runner._register_proc(0, p2) is True
        assert runner.procs[0] is p2
        runner._unregister_proc(0, p2)
        assert 0 not in runner.procs

    def test_stop_all_protects_procs_and_prevents_late_registration(self, tmp_path: Path, monkeypatch):
        runner = AgentRunner(service=AgentTaskService(tasks_dir=tmp_path / "tasks"), state_dir=tmp_path / "state")
        killed = []
        monkeypatch.setattr(agent_cli, "kill_process", lambda p: killed.append(p))
        monkeypatch.setattr(agent_runner, "_runner", runner)

        p1 = MagicMock(spec=subprocess.Popen)
        assert runner._register_proc(0, p1) is True
        agent_runner.stop_all()
        assert p1 in killed
        assert runner.procs == {}
        assert runner.stop_event.is_set()

        # A late Popen callback after stop_all() is killed immediately.
        p2 = MagicMock(spec=subprocess.Popen)
        assert runner._register_proc(1, p2) is False
        assert p2 in killed
        assert runner.procs == {}


# ===========================================================================
# 7. P1-10: Log I/O outside runner.lock & bounded quota probe timeout
# ===========================================================================

class TestRunnerLocksAndQuotaTimeout:

    def test_log_file_io_does_not_hold_runner_lock(self, tmp_path: Path, monkeypatch):
        runner = AgentRunner(service=AgentTaskService(tasks_dir=tmp_path / "tasks"), state_dir=tmp_path / "state")
        entered_open = threading.Event()
        release_open = threading.Event()
        real_open = builtins.open

        def slow_open(file, *args, **kwargs):
            if str(file).endswith("agent_runner.log"):
                entered_open.set()
                release_open.wait(timeout=5.0)
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", slow_open)
        t = threading.Thread(target=runner.log, args=("slow disk write",))
        t.start()
        assert entered_open.wait(timeout=3.0)

        # runner.lock must be free while log() is performing file I/O.
        acquired = runner.lock.acquire(blocking=False)
        try:
            assert acquired is True, "runner.lock was held during log file I/O"
        finally:
            if acquired:
                runner.lock.release()
            release_open.set()
            t.join(timeout=5.0)

    def test_antigravity_quota_kills_hanging_process_on_timeout(self):
        started = time.time()
        res = agent_cli.antigravity_quota(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            timeout=0.5,
        )
        elapsed = time.time() - started
        assert res is None
        assert elapsed < 10.0

    def test_quota_status_coalesces_concurrent_probes_without_holding_locks(self, tmp_path: Path, monkeypatch):
        runner = AgentRunner(
            service=AgentTaskService(tasks_dir=tmp_path / "tasks"),
            exe_override={"antigravity": ["fake-agy"]},
            state_dir=tmp_path / "state",
        )
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def slow_quota(exe):
            calls.append(exe)
            entered.set()
            release.wait(timeout=5.0)
            return [{"name": "Gemini Models", "buckets": [{"window": "5h", "remaining_fraction": 0.9}]}]

        monkeypatch.setattr(agent_cli, "antigravity_quota", slow_quota)

        results = []

        def worker():
            results.append(runner.quota_status(force=True))

        t1 = threading.Thread(target=worker)
        t1.start()
        assert entered.wait(timeout=3.0)

        # Both runner.lock and quota_lock must be free while probing.
        got_main = runner.lock.acquire(blocking=False)
        got_quota = runner.quota_lock.acquire(blocking=False)
        try:
            assert got_main is True
            assert got_quota is True
        finally:
            if got_quota:
                runner.quota_lock.release()
            if got_main:
                runner.lock.release()

        # Concurrent second caller shares the in-flight probe rather than launching a second subprocess.
        t2 = threading.Thread(target=worker)
        t2.start()
        time.sleep(0.1)
        release.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert len(calls) == 1
        assert len(results) == 2
        assert all(r is not None and r["groups"][0]["name"] == "Gemini Models" for r in results)


class TestQueueEventProjectScope:
    """#608: every project-scoped queue mutation names its project; bulk ones stay global."""

    @pytest.fixture
    def scoped(self, tmp_path: Path, monkeypatch):
        from utils import event_broadcaster
        q = _fresh_queue(tmp_path / "scope.db")
        calls = []
        monkeypatch.setattr(
            event_broadcaster, "queue_changed",
            lambda reason, project_name=None, project_names=None: calls.append(
                (reason, sorted({*(project_names or ()), *([project_name] if project_name else [])}))),
        )
        return q, calls

    def test_item_mutations_name_the_project_of_the_item(self, scoped):
        q, calls = scoped
        item = q.enqueue("Show A", "S01E01", priority=PRIORITY_MANUAL)
        assert calls == [("enqueue", ["Show A"])]
        mutations = {
            "update_status": lambda: q.update_status(item, status="pending"),
            "claimed": lambda: q.claim_next(),
            "repend": lambda: q.repend(item),
            "postpone_item": lambda: q.postpone_item(item),
            "continue_item": lambda: q.continue_item(item),
            "prioritize": lambda: q.prioritize(item),
            "hand_over": lambda: q.hand_over(item, "agent", "note"),
            "stop_item": lambda: q.stop_item(item),
            "retry_now": lambda: q.retry_now(item),
            "cancel": lambda: q.cancel(item),
            "update_project_priority": lambda: q.update_project_priority("Show A", "high"),
            "delete_item": lambda: q.delete_item(item),
        }
        for reason, mutate in mutations.items():
            calls.clear()
            mutate()
            assert calls == [(reason, ["Show A"])], reason
        assert q.get_item(item) is None

    def test_cancel_many_without_returning_in_sqlite_reports_every_project(self, scoped, monkeypatch):
        import types
        from utils import translation_queue as tq
        q, calls = scoped
        ids = [q.enqueue(show, "S01E01", priority=PRIORITY_MANUAL) for show in ("Show A", "Show B")]
        calls.clear()
        old = types.SimpleNamespace(**{**vars(tq.sqlite3), "sqlite_version_info": (3, 31, 1)})
        monkeypatch.setattr(tq, "sqlite3", old)
        assert q.cancel_many(ids) == 2
        assert calls == [("cancel", [])]
        assert all(q.get_item(i)["status"] == "cancelled" for i in ids)

    def test_continue_without_boost_names_the_project(self, scoped):
        q, calls = scoped
        item = q.enqueue("Show A", "S01E01", priority=PRIORITY_BACKLOG)
        calls.clear()
        assert q.continue_item(item, boost_priority=False) is True
        assert calls == [("continue_item", ["Show A"])]
        assert q.get_item(item)["priority"] == PRIORITY_BACKLOG

    def test_batch_mutations_name_every_project(self, scoped):
        q, calls = scoped
        ids = q.enqueue_many([
            {"project_name": "Show B", "episode_name": "S01E01", "priority": PRIORITY_BACKLOG},
            {"project_name": "Show A", "episode_name": "S01E01", "priority": PRIORITY_BACKLOG},
            {"project_name": "Show A", "episode_name": "S01E02", "priority": PRIORITY_BACKLOG},
        ])
        assert len(q.claim_backlog_window()) == 3
        assert q.cancel_many(ids) == 3
        assert calls == [(reason, ["Show A", "Show B"]) for reason in ("enqueue_many", "claim_backlog_window", "cancel")]
        calls.clear()
        assert q.claim_backlog_window() == []   # nothing claimed, nothing changed
        assert calls == []

    def test_bulk_mutations_stay_global(self, scoped):
        q, calls = scoped
        q.enqueue("Show A", "S01E01", priority=PRIORITY_MANUAL, options={"engine": "agent"})
        calls.clear()
        q.release_agent_items()
        q.unpause_daily_limit_items()
        q.reset_orphaned_running()
        q.cancel_all()
        q.clear()
        assert calls == [(reason, []) for reason in (
            "release_agent_items", "unpause_daily_limit_items", "reset_orphaned_running", "cancel_all", "clear")]

    def test_an_unknown_id_is_global_and_a_log_write_sends_nothing(self, scoped):
        q, calls = scoped
        assert q.cancel("nope") is False
        assert calls == [("cancel", [])]
        item = q.enqueue("Show A", "S01E01", priority=PRIORITY_MANUAL)
        calls.clear()
        q.update_status(item, logs=["line"])
        assert calls == []
        assert q.get_logs(item) == ["line"]
