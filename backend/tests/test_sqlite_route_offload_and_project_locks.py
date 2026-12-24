"""Regression, heartbeat, and concurrency tests for SQLite route offloading and per-project locks.

Verifies:
1. AST regression: translate_episode, retranslate_episode, cancel_all_queue_items,
   clear_queue, delete_queue_item, and check_daily_limit do not invoke blocking
   TranslationQueue methods or acquire _pipeline_thread_lock around SQLite I/O
   directly on the event loop.
2. Event-loop heartbeat: under a simulated 250 ms SQLite write lock, event-loop lag
   stays below 15 ms during translate_episode, retranslate_episode,
   cancel_all_queue_items, clear_queue, delete_queue_item, and check_daily_limit.
3. Per-project async locks: start_pipeline for an unrelated project completes
   immediately while batch_translate runs enqueue_translations for another project,
   while same-project (case-insensitive) requests still serialize atomically and
   event-loop entries are weakly referenced.
"""

import ast
import asyncio
import gc
import sqlite3
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import BackgroundTasks

from routers.schemas import BatchTranslateRequest, PipelineRequest, TranslateRequest
from utils import storage
from utils.jobs_manager import jobs
from utils.translation_queue import KIND_TRANSLATION, TranslationQueue
from speed import stall_limit_ms

BACKEND_ROOT = Path(__file__).resolve().parent.parent

SQLITE_BLOCKING_CALL_NAMES = {
    "TranslationQueue",
    "_conn",
    "find_items_by_episodes",
    "cancel_all",
    "clear",
    "delete_item",
    "unpause_daily_limit_items",
    "enqueue",
    "enqueue_many",
    "enqueue_translation",
    "enqueue_translations",
    "load_project_metadata",
    "load_global_config",
    "validate_api_key",
}


def _find_top_level_func(tree: ast.AST, func_name: str):
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            return node
    return None


def _call_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def _with_context_names(func_node: ast.AST) -> list[str]:
    names: list[str] = []
    for node in ast.walk(func_node):
        if isinstance(node, ast.With):
            for item in node.items:
                expr = item.context_expr
                if isinstance(expr, ast.Name):
                    names.append(expr.id)
                elif isinstance(expr, ast.Attribute):
                    names.append(expr.attr)
    return names


# ---------------------------------------------------------------------------
# 1. AST Regression Check
# ---------------------------------------------------------------------------


def test_ast_sqlite_routes_offloaded_and_no_pipeline_thread_lock_around_sqlite():
    targets = [
        ("routers/pipeline.py", "translate_episode"),
        ("routers/episodes.py", "retranslate_episode"),
        ("routers/queue.py", "cancel_all_queue_items"),
        ("routers/queue.py", "clear_queue"),
        ("routers/queue.py", "delete_queue_item"),
        ("routers/queue.py", "check_daily_limit"),
    ]

    for rel_path, fn_name in targets:
        source = (BACKEND_ROOT / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_path)
        node = _find_top_level_func(tree, fn_name)
        assert isinstance(node, ast.AsyncFunctionDef), f"{rel_path}:{fn_name} must be async def"
        awaits = [n for n in ast.walk(node) if isinstance(n, ast.Await)]
        assert awaits, f"{rel_path}:{fn_name} must await offloaded work"

        violations = [
            f"{_call_name(n)} (line {n.lineno})"
            for n in ast.walk(node)
            if isinstance(n, ast.Call) and _call_name(n) in SQLITE_BLOCKING_CALL_NAMES
        ]
        assert not violations, f"{rel_path}:{fn_name} calls blocking SQLite/storage on event loop: {violations}"

        lock_names = _with_context_names(node)
        assert "_pipeline_thread_lock" not in lock_names, (
            f"{rel_path}:{fn_name} must not acquire _pipeline_thread_lock on the event loop"
        )

    # Verify episode dedup helpers use dedicated _episode_enqueue_lock, not _pipeline_thread_lock.
    for rel_path, helper_name in [
        ("routers/pipeline.py", "_translate_episode_sync"),
        ("routers/episodes.py", "_retranslate_episode_sync"),
    ]:
        source = (BACKEND_ROOT / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_path)
        helper_node = _find_top_level_func(tree, helper_name)
        assert isinstance(helper_node, ast.FunctionDef), f"{rel_path}:{helper_name} must be sync def"
        lock_names = _with_context_names(helper_node)
        assert "_episode_enqueue_lock" in lock_names, (
            f"{rel_path}:{helper_name} must guard SQLite dedup with _episode_enqueue_lock"
        )
        assert "_pipeline_thread_lock" not in lock_names, (
            f"{rel_path}:{helper_name} must not hold _pipeline_thread_lock across SQLite I/O"
        )


# ---------------------------------------------------------------------------
# 2. Heartbeat Latency Under 250 ms SQLite Write Lock
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated_sqlite_env(isolate_test_data_dir, monkeypatch):
    test_db = isolate_test_data_dir / "sqlite_lock_test.db"
    monkeypatch.setattr("utils.translation_queue.DB_FILE", test_db)
    monkeypatch.setattr("utils.jobs_manager.DB_FILE", test_db)
    monkeypatch.setattr("utils.paths.DB_FILE", test_db)

    projects_dir = isolate_test_data_dir / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("utils.storage_modules.atomic_io.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr("utils.storage_modules.episode_store.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr("utils.storage_modules.project_store.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr("utils.paths.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr("utils.storage.PROJECTS_DIR", projects_dir)

    from routers.pipeline import _batch_target_episodes

    jobs.clear()
    _batch_target_episodes.clear()
    TranslationQueue().clear("all")
    yield test_db
    TranslationQueue().clear("all")
    jobs.clear()
    _batch_target_episodes.clear()


def _hold_sqlite_write_lock(db_path: Path, duration_s: float) -> tuple[threading.Event, threading.Thread]:
    """Acquire a SQLite IMMEDIATE write lock on a separate connection for duration_s."""
    acquired = threading.Event()

    def _locker():
        conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            acquired.set()
            time.sleep(duration_s)
            conn.execute("ROLLBACK")
        finally:
            conn.close()

    t = threading.Thread(target=_locker, daemon=True)
    t.start()
    assert acquired.wait(timeout=5.0), "Failed to acquire SQLite write lock for test"
    return acquired, t


async def _measure_max_event_loop_lag_ms(coro, interval_s: float = 0.01) -> tuple[object, float]:
    lags_ms: list[float] = []
    stop = asyncio.Event()

    async def _heartbeat():
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(interval_s)
            now = time.perf_counter()
            lag_ms = max(0.0, (now - last - interval_s) * 1000.0)
            lags_ms.append(lag_ms)
            last = now

    hb_task = asyncio.create_task(_heartbeat())
    try:
        await asyncio.sleep(interval_s * 1.5)
        result = await coro
        await asyncio.sleep(interval_s * 1.5)
        return result, max(lags_ms) if lags_ms else 0.0
    finally:
        stop.set()
        await hb_task


@pytest.mark.asyncio
@pytest.mark.timing
async def test_sqlite_write_lock_250ms_keeps_heartbeat_running(isolated_sqlite_env, monkeypatch):
    from routers.episodes import retranslate_episode
    from routers.pipeline import translate_episode
    from routers.queue import (
        CancelAllRequest,
        cancel_all_queue_items,
        check_daily_limit,
        clear_queue,
        delete_queue_item,
    )

    db_path = isolated_sqlite_env
    proj = "LockBenchShow"
    storage.create_project(
        proj,
        {
            "show_name": proj,
            "target_language": "Greek",
            "settings": {"translation_model": "gemini-2.5-flash"},
        },
    )

    # Avoid spawning background worker threads or real API calls during benchmark.
    monkeypatch.setattr("routers.pipeline.validate_api_key", lambda *a, **k: None)
    monkeypatch.setattr("routers.episodes.validate_api_key", lambda *a, **k: None)
    monkeypatch.setattr("services.queue_service._wake_worker", lambda: None)
    monkeypatch.setattr("services.queue_service._wake_runner", lambda: None)
    monkeypatch.setattr("routers.queue._stop_running_work", lambda: None)

    # 1. translate_episode under 250 ms SQLite write lock
    _, locker = _hold_sqlite_write_lock(db_path, 0.25)
    t0 = time.perf_counter()
    res, max_lag = await _measure_max_event_loop_lag_ms(
        translate_episode(proj, "S01E01", TranslateRequest())
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    locker.join(timeout=5.0)
    assert res["item_id"]
    assert elapsed_ms >= 200.0, f"Expected translate_episode to wait on SQLite lock, elapsed={elapsed_ms:.1f}ms"
    assert max_lag < stall_limit_ms(15.0), f"translate_episode stalled event loop: max_lag={max_lag:.2f}ms"

    # 2. retranslate_episode under 250 ms SQLite write lock
    _, locker = _hold_sqlite_write_lock(db_path, 0.25)
    t0 = time.perf_counter()
    res, max_lag = await _measure_max_event_loop_lag_ms(
        retranslate_episode(proj, "S01E02", TranslateRequest())
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    locker.join(timeout=5.0)
    assert res["item_id"]
    assert elapsed_ms >= 200.0, f"Expected retranslate_episode to wait on SQLite lock, elapsed={elapsed_ms:.1f}ms"
    assert max_lag < stall_limit_ms(15.0), f"retranslate_episode stalled event loop: max_lag={max_lag:.2f}ms"

    # 3. cancel_all_queue_items under 250 ms SQLite write lock
    _, locker = _hold_sqlite_write_lock(db_path, 0.25)
    t0 = time.perf_counter()
    res, max_lag = await _measure_max_event_loop_lag_ms(
        cancel_all_queue_items(request=CancelAllRequest(status="active"))
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    locker.join(timeout=5.0)
    assert res["status"] == "success"
    assert res["cancelled_count"] >= 2
    assert elapsed_ms >= 200.0, f"Expected cancel_all to wait on SQLite lock, elapsed={elapsed_ms:.1f}ms"
    assert max_lag < stall_limit_ms(15.0), f"cancel_all_queue_items stalled event loop: max_lag={max_lag:.2f}ms"

    # 4. delete_queue_item under 250 ms SQLite write lock
    tq = TranslationQueue()
    del_id = tq.enqueue(proj, "S01E03", priority=1, options={}, lang="", kind=KIND_TRANSLATION)
    _, locker = _hold_sqlite_write_lock(db_path, 0.25)
    t0 = time.perf_counter()
    res, max_lag = await _measure_max_event_loop_lag_ms(delete_queue_item(del_id))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    locker.join(timeout=5.0)
    assert res == {"status": "success", "deleted": True}
    assert elapsed_ms >= 200.0, f"Expected delete_queue_item to wait on SQLite lock, elapsed={elapsed_ms:.1f}ms"
    assert max_lag < stall_limit_ms(15.0), f"delete_queue_item stalled event loop: max_lag={max_lag:.2f}ms"

    # 5. clear_queue under 250 ms SQLite write lock
    _, locker = _hold_sqlite_write_lock(db_path, 0.25)
    t0 = time.perf_counter()
    res, max_lag = await _measure_max_event_loop_lag_ms(clear_queue(status="history"))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    locker.join(timeout=5.0)
    assert res["status"] == "success"
    assert elapsed_ms >= 200.0, f"Expected clear_queue to wait on SQLite lock, elapsed={elapsed_ms:.1f}ms"
    assert max_lag < stall_limit_ms(15.0), f"clear_queue stalled event loop: max_lag={max_lag:.2f}ms"

    # 6. check_daily_limit under 250 ms SQLite write lock
    paused_id = tq.enqueue(proj, "S01E04", priority=1, options={"model": "gemini-2.5-flash"}, lang="", kind=KIND_TRANSLATION)
    tq.update_status(paused_id, status="paused_daily_limit")

    async def fake_recheck_daily_limits(force=False):
        return {"cleared": ["gemini-2.5-flash"], "results": [{"model": "gemini-2.5-flash", "ok": True}]}

    monkeypatch.setattr("utils.daily_limit_probe.recheck_daily_limits", fake_recheck_daily_limits)
    with patch("services.background_worker.worker.trigger"):
        _, locker = _hold_sqlite_write_lock(db_path, 0.25)
        t0 = time.perf_counter()
        res, max_lag = await _measure_max_event_loop_lag_ms(check_daily_limit())
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        locker.join(timeout=5.0)
    assert res["status"] == "success"
    assert res["cleared"] == ["gemini-2.5-flash"]
    assert elapsed_ms >= 200.0, f"Expected check_daily_limit to wait on SQLite lock, elapsed={elapsed_ms:.1f}ms"
    assert max_lag < stall_limit_ms(15.0), f"check_daily_limit stalled event loop: max_lag={max_lag:.2f}ms"


# ---------------------------------------------------------------------------
# 3. Per-Project Async Lock Concurrency & Weak-Ref Cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.timing
async def test_unrelated_project_start_does_not_wait_for_batch_translate(isolated_sqlite_env, monkeypatch):
    from routers.pipeline import batch_translate, start_pipeline

    proj_a = "ProjectAlpha"
    proj_b = "ProjectBeta"
    for proj in (proj_a, proj_b):
        storage.create_project(
            proj,
            {
                "show_name": proj,
                "target_language": "Greek",
                "settings": {"translation_model": "gemini-2.5-flash"},
            },
        )

    monkeypatch.setattr("routers.pipeline.validate_api_key", lambda *a, **k: None)

    entered_enqueue = threading.Event()
    release_enqueue = threading.Event()

    def slow_enqueue_translations(items, **kwargs):
        entered_enqueue.set()
        assert release_enqueue.wait(timeout=5.0), "Timed out waiting to release enqueue_translations"
        return [f"item_{i}" for i in range(len(items))]

    monkeypatch.setattr("services.queue_service.enqueue_translations", slow_enqueue_translations)

    bg_a = BackgroundTasks()
    bg_b = BackgroundTasks()
    batch_task = asyncio.create_task(
        batch_translate(
            proj_a,
            bg_a,
            BatchTranslateRequest(episode_names=[f"S01E{i:03d}" for i in range(1, 301)]),
        )
    )

    # Wait until ProjectA is actively inside enqueue_translations holding its project lock
    await asyncio.to_thread(entered_enqueue.wait, 5.0)
    assert entered_enqueue.is_set()

    # ProjectB must complete immediately without waiting for release_enqueue
    t0 = time.perf_counter()
    res_b = await asyncio.wait_for(
        start_pipeline(proj_b, bg_b, PipelineRequest(mode="auto")),
        timeout=1.0,
    )
    wait_ms = (time.perf_counter() - t0) * 1000.0
    assert res_b["job_id"].startswith("pipeline_")
    assert not batch_task.done(), "ProjectB should have finished while ProjectA is still enqueueing"
    assert wait_ms < 50.0, f"Unrelated project start took too long: {wait_ms:.2f}ms"

    # Same-project start_pipeline and case-insensitive duplicate batch_translate MUST wait until ProjectA releases its lock
    bg_a2 = BackgroundTasks()
    bg_a3 = BackgroundTasks()
    same_proj_pipeline_task = asyncio.create_task(
        start_pipeline(proj_a, bg_a2, PipelineRequest(mode="auto"))
    )
    same_proj_dup_batch_task = asyncio.create_task(
        batch_translate(
            proj_a.lower(),
            bg_a3,
            BatchTranslateRequest(episode_names=[f"S01E{i:03d}" for i in range(1, 301)]),
        )
    )
    await asyncio.sleep(0.03)
    assert not same_proj_pipeline_task.done(), "Same-project start_pipeline must wait for ProjectA's lock"
    assert not same_proj_dup_batch_task.done(), "Case-insensitive same-project batch_translate must wait for ProjectA's lock"

    # Release ProjectA's enqueue_translations and confirm all tasks finish cleanly with dedup preserved
    release_enqueue.set()
    res_a, res_a2, res_a3 = await asyncio.gather(
        batch_task,
        same_proj_pipeline_task,
        same_proj_dup_batch_task,
    )
    assert res_a["job_id"].startswith("batch_translate_")
    assert len(res_a["item_ids"]) == 300
    assert res_a2["job_id"].startswith("pipeline_")
    assert res_a3["job_id"] == res_a["job_id"]
    assert res_a3["item_ids"] == res_a["item_ids"]


def test_pipeline_async_locks_uses_weak_references_to_event_loops():
    from routers.pipeline import _get_pipeline_async_lock, _pipeline_async_locks

    async def _acquire_locks():
        lock_a1 = _get_pipeline_async_lock("ShowA")
        lock_a2 = _get_pipeline_async_lock("showa")
        lock_b = _get_pipeline_async_lock("ShowB")
        assert lock_a1 is lock_a2
        assert lock_a1 is not lock_b
        return id(asyncio.get_running_loop())

    loop = asyncio.new_event_loop()
    try:
        loop_id = loop.run_until_complete(_acquire_locks())
        assert any(id(k) == loop_id for k in list(_pipeline_async_locks.keys()))
    finally:
        loop.close()

    del loop
    gc.collect()
    assert not any(id(k) == loop_id for k in list(_pipeline_async_locks.keys()))
