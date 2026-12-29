"""Regression tests for final Pillar 1 Reliability & Lifecycle fixes:
- P1-2:  Bounded clean async shutdown (main.py, background_worker.py, translation_item_worker.py,
         agent_runner.py, translation_queue.py):
         * Atomic SQL attempts decrement (MAX(0, attempts - 1)), never from stale in-memory value
         * Agent claims preserved across shutdown; runner enabled state NOT flipped to False
         * Lane threads joined cleanly and active CLI children killed with no orphans
         * Ordered teardown awaits background/worker tasks before closing clients/executors
         * Bounded deadline prevents hangs; updater exit code 42 remains intact
- P1-8b: Safe delete_project() under per-project lock with atomic hidden tombstone rename
         before shutil.rmtree (+ fallback to locked rmtree on OSError)
- P1-10: Offloaded storage.load_resolved_project_metadata in translation_item_worker.py and
         race-free _register_proc / _unregister_proc in services/runner/review.py
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main as app_main
from services import agent_cli, agent_runner, background_worker, work_hold
from services.agent_runner import AgentRunner
from services.agent_task_service import AgentTaskService
from services.background_worker import BackgroundTranslationWorker
from services.worker.translation_item_worker import process_translation_item
from speed import stall_limit_ms
from utils import paths, storage
from utils.storage_modules import project_store
from utils.translation_queue import (
    KIND_TRANSLATION,
    PRIORITY_MANUAL,
    TranslationQueue,
)

FAKE_CLI = [sys.executable, str(Path(__file__).with_name("fake_agent_cli.py"))]


def _fresh_queue(db_path: Path) -> TranslationQueue:
    TranslationQueue._initialized_dbs.discard(str(db_path.resolve()))
    return TranslationQueue(db_path=db_path)


def _cues(lines):
    out = []
    t = 1000
    for i, text in enumerate(lines, 1):
        out.append({
            "index": i,
            "start": f"00:00:{t // 1000:02d},{t % 1000:03d}",
            "end": f"00:00:{(t + 1500) // 1000:02d},{(t + 1500) % 1000:03d}",
            "original": text,
        })
        t += 2000
    return out


# ===========================================================================
# 1. P1-2: Atomic SQL requeue (attempts = MAX(0, attempts - 1), preserves agent claims)
# ===========================================================================

class TestSqlInterruptedRequeue:

    def test_requeue_interrupted_item_decrements_in_sql_not_stale_memory(self, tmp_path: Path):
        db = tmp_path / "sql_requeue.db"
        q = _fresh_queue(db)
        item_id = q.enqueue("SqlShow", "S01E01", priority=PRIORITY_MANUAL)
        claimed = q.claim_next()
        assert claimed is not None and claimed["attempts"] == 1

        # Simulate DB attempts advancing while caller still holds stale attempts=1 in memory.
        with q._conn() as conn:
            conn.execute("UPDATE translation_queue SET attempts = 4 WHERE id = ?", (item_id,))
            conn.commit()

        assert q.requeue_interrupted_item(item_id, logs=["shutdown interrupted"]) is True
        row = q.get_item(item_id)
        assert row["status"] == "pending"
        assert row["started_at"] is None
        assert row["attempts"] == 3  # 4 - 1 in SQL, NOT stale 1 - 1 = 0
        assert json.loads(row["logs"]) == ["shutdown interrupted"]

        # Second call is a strict no-op (row is no longer 'running' -> no double decrement).
        assert q.requeue_interrupted_item(item_id) is False
        assert q.requeue_interrupted_running([item_id]) == 0
        assert q.get_item(item_id)["attempts"] == 3

    def test_requeue_interrupted_running_preserves_agent_claims_and_cancellations(self, tmp_path: Path):
        db = tmp_path / "sql_requeue_batch.db"
        q = _fresh_queue(db)
        model_id = q.enqueue("ShowM", "S01E01", priority=PRIORITY_MANUAL)
        zero_attempt_id = q.enqueue("ShowM", "S01E02", priority=PRIORITY_MANUAL)
        agent_id = q.enqueue("ShowM", "S01E03", priority=PRIORITY_MANUAL)
        cancelled_id = q.enqueue("ShowM", "S01E04", priority=PRIORITY_MANUAL)

        with q._conn() as conn:
            conn.execute(
                "UPDATE translation_queue SET status = 'running', started_at = '2026-01-01T00:00:00Z', attempts = 2 WHERE id = ?",
                (model_id,),
            )
            conn.execute(
                "UPDATE translation_queue SET status = 'running', started_at = '2026-01-01T00:00:00Z', attempts = 0 WHERE id = ?",
                (zero_attempt_id,),
            )
            conn.execute(
                "UPDATE translation_queue SET status = 'running', started_at = '2026-01-01T00:00:00Z', attempts = 1, "
                "options = ? WHERE id = ?",
                (json.dumps({"agent_task_id": "task_preserve_me"}), agent_id),
            )
            conn.execute(
                "UPDATE translation_queue SET status = 'cancelled', attempts = 1 WHERE id = ?",
                (cancelled_id,),
            )
            conn.commit()

        count = q.requeue_interrupted_running()
        assert count == 2

        model_row = q.get_item(model_id)
        assert (model_row["status"], model_row["started_at"], model_row["attempts"]) == ("pending", None, 1)

        zero_row = q.get_item(zero_attempt_id)
        assert (zero_row["status"], zero_row["started_at"], zero_row["attempts"]) == ("pending", None, 0)

        agent_row = q.get_item(agent_id)
        assert agent_row["status"] == "running"
        assert agent_row["attempts"] == 1
        assert json.loads(agent_row["options"])["agent_task_id"] == "task_preserve_me"

        cancelled_row = q.get_item(cancelled_id)
        assert cancelled_row["status"] == "cancelled"
        assert cancelled_row["attempts"] == 1


# ===========================================================================
# 2. P1-2: BackgroundTranslationWorker.stop_async() & translation_item_worker
# ===========================================================================

class TestWorkerStopAsync:

    @pytest.mark.asyncio
    async def test_stop_async_awaits_graceful_requeue_with_sql_decrement(self, tmp_path: Path, monkeypatch):
        from services import project_bootstrap

        db = tmp_path / "worker_shutdown.db"
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr("utils.translation_queue.DB_FILE", db)
        monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)

        storage.create_project("ShutdownShow", {"show_name": "ShutdownShow", "target_language": "Greek"})
        storage.save_episode(
            "ShutdownShow",
            "S01E01",
            _cues(["Hello world."]),
            {"line_count": 1, "has_source_sub": True},
        )

        q = _fresh_queue(db)
        item_id = q.enqueue("ShutdownShow", "S01E01", priority=PRIORITY_MANUAL)
        claimed = q.claim_next()
        assert claimed is not None and claimed["attempts"] == 1

        entered = asyncio.Event()

        async def _hang(*args, **kwargs):
            entered.set()
            await asyncio.sleep(3600)

        monkeypatch.setattr(project_bootstrap, "ensure_project_context", _hang)

        w = BackgroundTranslationWorker()
        w.queue = q
        monkeypatch.setattr(background_worker, "worker", w)

        task = asyncio.create_task(process_translation_item(q, claimed, {}))
        w.active_tasks[item_id] = task
        await asyncio.wait_for(entered.wait(), timeout=10.0)

        # Bump DB attempts while task is in flight to prove graceful shutdown decrements in SQL.
        with q._conn() as conn:
            conn.execute("UPDATE translation_queue SET attempts = 5 WHERE id = ?", (item_id,))
            conn.commit()

        stopped = await w.stop_async(timeout=5.0)
        assert stopped is True
        assert task.done()

        row = q.get_item(item_id)
        assert row["status"] == "pending"
        assert row["started_at"] is None
        assert row["attempts"] == 4  # 5 - 1 in SQL, not stale 1 - 1 = 0

    @pytest.mark.asyncio
    async def test_stop_async_enforces_deadline_and_fallback_requeues_in_sql(self, tmp_path: Path, monkeypatch):
        db = tmp_path / "worker_timeout.db"
        q = _fresh_queue(db)
        item_id = q.enqueue("HangShow", "S01E01", priority=PRIORITY_MANUAL)
        claimed = q.claim_next()
        assert claimed is not None and claimed["attempts"] == 1

        release_cleanup = asyncio.Event()
        entered = asyncio.Event()

        async def _stuck_task():
            try:
                entered.set()
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                # Simulate cleanup blocked past stop_async's timeout; even after it finishes
                # later, requeue_interrupted_item must not double-decrement attempts.
                await release_cleanup.wait()
                await asyncio.to_thread(q.requeue_interrupted_item, item_id)
                raise

        w = BackgroundTranslationWorker()
        w.queue = q
        task = asyncio.create_task(_stuck_task())
        w.active_tasks[item_id] = task
        await asyncio.wait_for(entered.wait(), timeout=5.0)

        t0 = time.monotonic()
        stopped = await w.stop_async(timeout=0.25)
        elapsed = time.monotonic() - t0
        try:
            assert stopped is False
            assert elapsed < 2.0, f"stop_async did not respect bounded timeout ({elapsed:.2f}s)"
            # Fallback SQL requeue ran immediately after deadline.
            row = q.get_item(item_id)
            assert row["status"] == "pending"
            assert row["started_at"] is None
            assert row["attempts"] == 0
        finally:
            release_cleanup.set()
            await asyncio.gather(task, return_exceptions=True)

        # Still attempts == 0 after stuck task unwinds (idempotent SQL guard).
        assert q.get_item(item_id)["attempts"] == 0


# ===========================================================================
# 3. P1-2: AgentRunner.shutdown() / shutdown_all() preserves enabled & claims
# ===========================================================================

class TestAgentRunnerShutdown:

    def test_shutdown_all_kills_cli_joins_threads_preserves_enabled_and_agent_claim(
        self, tmp_path: Path, monkeypatch
    ):
        db = tmp_path / "runner_shutdown.db"
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr("utils.translation_queue.DB_FILE", db)
        monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
        monkeypatch.setenv("FAKE_AGY_SLEEP", "30")
        monkeypatch.setenv("FAKE_AGY_LOG", str(tmp_path / "calls"))
        monkeypatch.setitem(agent_runner.DEFAULT_CONFIG, "bootstrap", False)
        monkeypatch.setattr(storage, "load_global_config", lambda: {"tm_enabled": False})

        storage.create_project("RunnerShow", {"show_name": "RunnerShow", "target_language": "Greek"})
        storage.save_episode("RunnerShow", "S01E01", _cues(["Where are you?", "At the station."]))
        q = _fresh_queue(db)
        queue_id = q.enqueue("RunnerShow", "S01E01", priority=PRIORITY_MANUAL, kind=KIND_TRANSLATION)

        svc = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")
        state_dir = tmp_path / "runner_state"
        r = AgentRunner(service=svc, exe_override={"antigravity": FAKE_CLI}, state_dir=state_dir)
        monkeypatch.setattr(agent_runner, "_runner", r)

        try:
            r.start({"lanes": 1, "fallback_models": [], "watch": True})
            deadline = time.time() + 20.0
            while time.time() < deadline and 0 not in r.procs:
                time.sleep(0.05)
            assert 0 in r.procs, "lane never spawned CLI child"
            child_proc = r.procs[0]

            # Guard against accidental call to user-facing stop()
            def _forbid_stop(*args, **kwargs):
                raise AssertionError("Process shutdown must NOT call user-facing AgentRunner.stop()!")

            monkeypatch.setattr(r, "stop", _forbid_stop)

            t0 = time.monotonic()
            joined = agent_runner.shutdown_all(timeout=10.0)
            elapsed = time.monotonic() - t0

            assert joined is True
            assert elapsed < 8.0
            assert not r.running()
            assert all(not t.is_alive() for t in r.threads)
            assert r.procs == {}
            assert child_proc.poll() is not None, "CLI child process was left orphaned"

            # CRITICAL OPUS RULE: enabled stays True in memory and on disk so runner resumes after restart!
            assert r.enabled is True
            persisted = json.loads((state_dir / "agent_runner.json").read_text(encoding="utf-8"))
            assert persisted["enabled"] is True

            # Agent claim stays in place for next startup resume (requeue_interrupted_running leaves it alone).
            assert q.requeue_interrupted_running() == 0
            row = q.get_item(queue_id)
            assert row["status"] == "running"
            assert json.loads(row["options"] or "{}").get("agent_task_id")
        finally:
            r.stop_event.set()
            for t in list(r.threads):
                t.join(timeout=10.0)


# ===========================================================================
# 4. P1-2: main._run_clean_shutdown() ordering, bounded deadline & exit code 42
# ===========================================================================

class TestCleanShutdownOrchestration:

    @pytest.mark.asyncio
    async def test_clean_shutdown_awaits_tasks_and_threads_before_closing_clients_and_executors(
        self, monkeypatch
    ):
        events = []

        async def _bg_loop():
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)
                events.append("bg_task_finished")
                raise

        bg_task = asyncio.create_task(_bg_loop())
        monkeypatch.setattr(app_main, "_scheduled_sync_task", bg_task)
        monkeypatch.setattr(app_main, "_maintenance_task", None)
        monkeypatch.setattr(app_main, "_batch_task", None)
        monkeypatch.setattr(app_main, "_auto_update_task", None)
        monkeypatch.setattr(app_main, "_review_warm_task", None)

        class _FakeAutopilot:
            async def stop(self):
                assert work_hold.reason() is not None
                events.append("autopilot_stopped")

        async def _fake_worker_stop_async(timeout=5.0):
            await asyncio.sleep(0.05)
            events.append("worker_stopped")
            return True

        def _fake_runner_shutdown_all(timeout=5.0):
            time.sleep(0.05)
            events.append("runner_shutdown_all")
            return True

        def _fake_requeue_running(self):
            events.append("sql_requeue")
            return 1

        def _fake_queue_close(self):
            events.append("queue_closed")

        async def _fake_drain_cache(timeout=2.0, shutdown_executor=True):
            events.append("cache_drained")

        async def _fake_close_gemini(timeout=2.0):
            events.append("gemini_closed")

        async def _fake_close_sonarr():
            events.append("sonarr_closed")

        async def _fake_close_radarr():
            events.append("radarr_closed")

        def _fake_shutdown_executors(wait=False, cancel_futures=True):
            events.append("executors_shutdown")

        monkeypatch.setattr("services.autopilot.service.get_service", lambda: _FakeAutopilot())
        monkeypatch.setattr("services.update_service.update_service.shutdown", lambda: events.append("update_shutdown"))
        monkeypatch.setattr(background_worker.worker, "stop_async", _fake_worker_stop_async)
        monkeypatch.setattr(agent_runner, "shutdown_all", _fake_runner_shutdown_all)
        monkeypatch.setattr(TranslationQueue, "requeue_interrupted_running", _fake_requeue_running)
        monkeypatch.setattr(TranslationQueue, "close", _fake_queue_close)
        monkeypatch.setattr("utils.cache_manager.drain_background_cache_deletes", _fake_drain_cache)
        monkeypatch.setattr("utils.gemini_clients.close_shared_clients", _fake_close_gemini)
        monkeypatch.setattr("integrations.sonarr.close_client", _fake_close_sonarr)
        monkeypatch.setattr("integrations.radarr.close_client", _fake_close_radarr)
        monkeypatch.setattr("utils.executors.shutdown_executors", _fake_shutdown_executors)

        summary = await app_main._run_clean_shutdown(deadline_seconds=5.0)
        assert summary == {
            "bg_tasks_stopped": True,
            "worker_stopped": True,
            "runner_stopped": True,
            "requeued_items": 1,
        }
        assert work_hold.reason() is None  # released cleanly in finally

        # Ordering invariants:
        # 1. Intake stopped first
        assert events.index("update_shutdown") < events.index("sql_requeue")
        assert events.index("autopilot_stopped") < events.index("sql_requeue")
        # 2. All bg/worker/runner tasks finished BEFORE sql_requeue, store close, client close, executors
        for done_ev in ("bg_task_finished", "worker_stopped", "runner_shutdown_all"):
            assert events.index(done_ev) < events.index("sql_requeue")
            assert events.index(done_ev) < events.index("queue_closed")
            assert events.index(done_ev) < events.index("gemini_closed")
            assert events.index(done_ev) < events.index("sonarr_closed")
            assert events.index(done_ev) < events.index("radarr_closed")
            assert events.index(done_ev) < events.index("executors_shutdown")
        # 3. Requeue happens before store close and client/executor teardown
        assert events.index("sql_requeue") < events.index("queue_closed")
        assert events.index("queue_closed") < events.index("gemini_closed")
        assert events.index("gemini_closed") < events.index("executors_shutdown")

    @pytest.mark.asyncio
    async def test_clean_shutdown_respects_bounded_deadline_on_hung_task(self, monkeypatch):
        release = asyncio.Event()

        async def _stubborn_loop():
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                await release.wait()

        hung_task = asyncio.create_task(_stubborn_loop())
        monkeypatch.setattr(app_main, "_scheduled_sync_task", hung_task)
        monkeypatch.setattr(app_main, "_maintenance_task", None)
        monkeypatch.setattr(app_main, "_batch_task", None)
        monkeypatch.setattr(app_main, "_auto_update_task", None)
        monkeypatch.setattr(app_main, "_review_warm_task", None)

        class _NoopAutopilot:
            async def stop(self):
                return None

        executors_called = []
        monkeypatch.setattr("services.autopilot.service.get_service", lambda: _NoopAutopilot())
        monkeypatch.setattr("services.update_service.update_service.shutdown", lambda: None)
        monkeypatch.setattr(background_worker.worker, "stop_async", AsyncMock(return_value=True))
        monkeypatch.setattr(agent_runner, "shutdown_all", lambda timeout=5.0: True)
        monkeypatch.setattr(TranslationQueue, "requeue_interrupted_running", lambda self: 0)
        monkeypatch.setattr(TranslationQueue, "close", lambda self: None)
        monkeypatch.setattr("utils.cache_manager.drain_background_cache_deletes", AsyncMock())
        monkeypatch.setattr("utils.gemini_clients.close_shared_clients", AsyncMock())
        monkeypatch.setattr("integrations.sonarr.close_client", AsyncMock())
        monkeypatch.setattr("integrations.radarr.close_client", AsyncMock())
        monkeypatch.setattr(
            "utils.executors.shutdown_executors",
            lambda wait=False, cancel_futures=True: executors_called.append((wait, cancel_futures)),
        )

        t0 = time.monotonic()
        try:
            summary = await app_main._run_clean_shutdown(deadline_seconds=0.4)
            elapsed = time.monotonic() - t0
            assert summary["bg_tasks_stopped"] is False
            assert elapsed < 2.0, f"Shutdown exceeded bounded deadline: {elapsed:.2f}s"
            assert executors_called == [(False, True)]
            assert work_hold.reason() is None
        finally:
            release.set()
            await asyncio.gather(hung_task, return_exceptions=True)

    def test_updater_restart_exit_code_42_intact(self, monkeypatch):
        from services import update_service as us_mod

        scheduled = []

        class _FakeTimer:
            def __init__(self, delay, fn):
                self.delay = delay
                self.fn = fn

            def start(self):
                scheduled.append((self.delay, self.fn))

        exit_codes = []
        monkeypatch.setattr(us_mod, "env", lambda key, default="": "tray" if key == "SUPERVISOR" else default)
        monkeypatch.setattr(us_mod.threading, "Timer", _FakeTimer)
        monkeypatch.setattr(us_mod.os, "_exit", lambda code: exit_codes.append(code))

        svc = us_mod.UpdateService()
        assert svc.trigger_restart() is True
        assert len(scheduled) == 1
        scheduled[0][1]()
        assert exit_codes == [42]


# ===========================================================================
# 5. P1-8b: Safe delete_project under project lock + hidden tombstone rename
# ===========================================================================

class TestSafeDeleteProject:

    @pytest.fixture
    def isolated_projects(self, tmp_path: Path, monkeypatch):
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(paths, "DATA_DIR", tmp_path)
        monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
        return projects_dir

    def test_delete_project_renames_to_tombstone_under_lock_before_rmtree(
        self, isolated_projects: Path, monkeypatch
    ):
        name = "TombstoneShow"
        storage.create_project(name, {"show_name": name, "target_language": "Greek"})
        storage.save_episode(name, "S01E01", _cues(["Hi"]))
        project_dir = isolated_projects / name
        assert project_dir.is_dir()

        observed = {"rename_locked": None, "tombstone": None, "rmtree_target": None, "dir_gone_before_rmtree": None}
        real_rename = os.rename
        real_rmtree = shutil.rmtree

        def _spy_rename(src, dst):
            # Probe per-project lock from a second thread: must be held by delete_project!
            lock = project_store._get_project_lock(name)
            probe = {}

            def _try_acquire():
                got = lock.acquire(blocking=False)
                probe["acquired"] = got
                if got:
                    lock.release()

            t = threading.Thread(target=_try_acquire)
            t.start()
            t.join(timeout=5.0)
            observed["rename_locked"] = not probe["acquired"]
            observed["tombstone"] = Path(dst)
            return real_rename(src, dst)

        def _spy_rmtree(path, *args, **kwargs):
            observed["rmtree_target"] = Path(path)
            observed["dir_gone_before_rmtree"] = not project_dir.exists()
            # Hidden tombstone must not show up in list_projects or _scan_disk_project_dirs
            assert observed["rmtree_target"].name not in project_store.list_projects()
            assert observed["rmtree_target"].name not in project_store._scan_disk_project_dirs(isolated_projects)
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(project_store.os, "rename", _spy_rename)
        monkeypatch.setattr(project_store.shutil, "rmtree", _spy_rmtree)

        assert project_store.delete_project(name) is True
        assert observed["rename_locked"] is True
        assert observed["tombstone"] is not None
        assert observed["tombstone"].name.startswith(f".deleting_{name}_")
        assert observed["rmtree_target"] == observed["tombstone"]
        assert observed["dir_gone_before_rmtree"] is True
        assert not project_dir.exists()
        assert not observed["tombstone"].exists()
        assert list(isolated_projects.iterdir()) == []

    def test_delete_project_concurrent_readers_never_observe_partial_directory(
        self, isolated_projects: Path, monkeypatch
    ):
        name = "ConcurrentDeleteShow"
        storage.create_project(name, {"show_name": name, "target_language": "Greek"})
        for i in range(1, 8):
            storage.save_episode(name, f"S01E{i:02d}", _cues([f"Line {i}"]))

        real_rmtree = shutil.rmtree
        in_rmtree = threading.Event()

        def _slow_rmtree(path, *args, **kwargs):
            in_rmtree.set()
            time.sleep(0.08)
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(project_store.shutil, "rmtree", _slow_rmtree)

        stop_readers = threading.Event()
        errors = []
        seen_states = []

        def _reader():
            while not stop_readers.is_set():
                try:
                    meta = project_store.load_project_metadata(name)
                    if meta is not None:
                        assert meta["show_name"] == name
                        seen_states.append("present")
                    else:
                        seen_states.append("gone")
                except Exception as exc:
                    errors.append(exc)

        readers = [threading.Thread(target=_reader, daemon=True) for _ in range(4)]
        for r in readers:
            r.start()
        time.sleep(0.02)
        try:
            assert project_store.delete_project(name) is True
            assert in_rmtree.is_set()
        finally:
            stop_readers.set()
            for r in readers:
                r.join(timeout=5.0)

        assert errors == [], f"Concurrent readers observed errors: {errors}"
        assert "gone" in seen_states

    def test_delete_project_falls_back_to_locked_rmtree_when_rename_fails(
        self, isolated_projects: Path, monkeypatch
    ):
        name = "CrossMountShow"
        storage.create_project(name, {"show_name": name, "target_language": "Greek"})
        project_dir = isolated_projects / name

        rmtree_locked = {}
        real_rmtree = shutil.rmtree

        def _fail_rename(src, dst):
            raise OSError("EXDEV cross-device link")

        def _spy_rmtree(path, *args, **kwargs):
            lock = project_store._get_project_lock(name)
            probe = {}

            def _try_acquire():
                got = lock.acquire(blocking=False)
                probe["acquired"] = got
                if got:
                    lock.release()

            t = threading.Thread(target=_try_acquire)
            t.start()
            t.join(timeout=5.0)
            rmtree_locked["held"] = not probe["acquired"]
            rmtree_locked["path"] = Path(path)
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(project_store.os, "rename", _fail_rename)
        monkeypatch.setattr(project_store.shutil, "rmtree", _spy_rmtree)

        assert project_store.delete_project(name) is True
        assert rmtree_locked["held"] is True
        assert rmtree_locked["path"] == project_dir
        assert not project_dir.exists()


# ===========================================================================
# 6. P1-10 Remaining 2 Items: load_resolved_project_metadata offload & review.py _register_proc
# ===========================================================================

class TestP110OffloadAndReviewProc:

    @pytest.mark.asyncio
    @pytest.mark.timing
    async def test_translation_item_worker_offloads_load_resolved_project_metadata(
        self, tmp_path: Path, monkeypatch
    ):
        db = tmp_path / "p1_10_offload.db"
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr("utils.translation_queue.DB_FILE", db)
        monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)

        storage.create_project("OffloadMetaShow", {"show_name": "OffloadMetaShow", "target_language": "Greek"})
        storage.save_original_subtitle(
            "OffloadMetaShow",
            "S01E01",
            "1\n00:00:01,000 --> 00:00:02,000\nHello world\n",
        )
        storage.save_episode(
            "OffloadMetaShow",
            "S01E01",
            [{"index": 1, "start": "00:00:01,000", "end": "00:00:02,000", "original": "Hello world"}],
            {"has_source_sub": True, "line_count": 1},
        )

        q = _fresh_queue(db)
        item_id = q.enqueue(
            "OffloadMetaShow",
            "S01E01",
            priority=PRIORITY_MANUAL,
            options={"translation_type": "original", "enhance_glossary": True},
        )
        item = q.claim_next()
        assert item is not None

        main_thread_ident = threading.get_ident()
        call_threads = []
        orig_load_resolved = storage.load_resolved_project_metadata

        def _slow_load_resolved(project_name, *args, **kwargs):
            call_threads.append(threading.get_ident())
            time.sleep(0.12)
            return orig_load_resolved(project_name, *args, **kwargs)

        exported_file = tmp_path / "OffloadMetaShow.el.srt"

        async def _fake_translate(**kwargs):
            return True

        async def _fake_context(*args, **kwargs):
            return {"terms": []}, ""

        async def _fake_harvest(*args, **kwargs):
            return []

        def _fake_export(project_name, episode_name, data, ep_meta, **kwargs):
            exported_file.write_text("1\n00:00:01,000 --> 00:00:02,000\nΓεια\n", encoding="utf-8")
            return str(exported_file)

        stalls_ms = []
        done = False

        async def _heartbeat():
            last = time.perf_counter()
            while not done:
                await asyncio.sleep(0.01)
                now = time.perf_counter()
                stalls_ms.append(max(0.0, (now - last - 0.01) * 1000.0))
                last = now

        hb = asyncio.create_task(_heartbeat())
        try:
            with patch.object(storage, "load_resolved_project_metadata", side_effect=_slow_load_resolved), \
                 patch("services.worker.translation_item_worker.translate_episode_atomic", side_effect=_fake_translate), \
                 patch("services.worker.translation_item_worker.create_translation_pipeline", return_value=object()), \
                 patch("services.translation.export_formatter.auto_export_translated_subtitle", side_effect=_fake_export), \
                 patch("services.project_bootstrap.ensure_project_context", side_effect=_fake_context), \
                 patch("services.term_harvester.harvest_terms_for_episode", side_effect=_fake_harvest), \
                 patch("services.autopilot.media_inspect.should_bypass_embedded_target", return_value=True):
                await process_translation_item(
                    q,
                    item,
                    {"arr_source_language": "en", "new_terms_suggest_enabled": True},
                )
        finally:
            done = True
            await hb

        assert call_threads, "load_resolved_project_metadata was never called"
        assert all(tid != main_thread_ident for tid in call_threads), (
            "storage.load_resolved_project_metadata ran synchronously on the event loop thread!"
        )
        max_stall = max(stalls_ms) if stalls_ms else 0.0
        assert max_stall < stall_limit_ms(20.0), f"Event loop stalled for {max_stall:.2f}ms"
        assert q.get_item(item_id)["status"] == "completed"

    def test_review_request_wires_register_and_unregister_proc_and_kills_on_stop_race(
        self, tmp_path: Path, monkeypatch
    ):
        svc = AgentTaskService(tasks_dir=tmp_path / "tasks")
        r = AgentRunner(service=svc, exe_override={"antigravity": FAKE_CLI}, state_dir=tmp_path / "state")
        r.lanes[0] = {"state": "reviewing", "task": "task_rev_1"}

        calls = []
        orig_register = r._register_proc
        orig_unregister = r._unregister_proc

        def _spy_register(lane, proc):
            calls.append(("register", lane, proc))
            return orig_register(lane, proc)

        def _spy_unregister(lane, proc=None):
            calls.append(("unregister", lane, proc))
            return orig_unregister(lane, proc)

        monkeypatch.setattr(r, "_register_proc", _spy_register)
        monkeypatch.setattr(r, "_unregister_proc", _spy_unregister)

        fake_proc = MagicMock(name="review_proc")

        def _fake_call_model(engine, exe, model, prompt, cwd, stop_event, on_proc=None):
            if on_proc:
                on_proc(fake_proc)
            assert r.procs.get(0) is fake_proc
            return agent_cli.Reply(text="1| Γεια", tokens_in=10, tokens_out=5, seconds=0.1)

        monkeypatch.setattr(agent_cli, "call_model", _fake_call_model)
        reply = r._review_request(0, "gemini-3.8-flash-low", "prompt", "Show", "S01E01")
        assert reply.text == "1| Γεια"
        assert calls == [("register", 0, fake_proc), ("unregister", 0, fake_proc)]
        assert 0 not in r.procs

        # Race check: if stop_event is already set when on_proc fires, kill immediately & leave no orphan.
        killed = []
        monkeypatch.setattr(agent_cli, "kill_process", lambda p: killed.append(p))
        r.stop_event.set()
        race_proc = MagicMock(name="race_review_proc")

        def _fake_call_model_race(engine, exe, model, prompt, cwd, stop_event, on_proc=None):
            if on_proc:
                on_proc(race_proc)
            assert 0 not in r.procs
            return agent_cli.Reply(failure="stopped", seconds=0.05)

        monkeypatch.setattr(agent_cli, "call_model", _fake_call_model_race)
        reply2 = r._review_request(0, "gemini-3.8-flash-low", "prompt", "Show", "S01E01")
        assert reply2.failure == "stopped"
        assert killed == [race_proc]
        assert 0 not in r.procs
