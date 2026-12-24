"""
Tests for decoupled project_lock cache invalidation, non-blocking async invalidation,
bounded background remote cache deletion, per-delete timeouts, and shutdown draining.
"""

import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from utils import storage
from utils.cache_manager import (
    REMOTE_DELETE_MAX_WORKERS,
    drain_background_cache_deletes,
    extract_and_clear_cache_metadata,
    invalidate_cache_async,
    invalidate_project_cache,
    invalidate_project_cache_async,
    invalidate_project_tree_async,
)
from speed import stall_limit_ms


def _seed_project(
    project_name: str,
    cache_names,
    *,
    parent_project=None,
):
    expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    slots = {
        f"model_{idx}::Greek::true": {
            "name": name,
            "fingerprint": f"fp_{idx}",
            "expiry": expiry,
            "last_used": expiry,
        }
        for idx, name in enumerate(cache_names)
    }
    return storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Initial context guide.",
            "parent_project": parent_project,
            "context_cache_name": cache_names[0] if cache_names else None,
            "context_cache_fingerprint": "fp_0" if cache_names else None,
            "context_cache_expiry": expiry if cache_names else None,
            "context_cache_slots": slots,
        },
    )


def test_extract_and_clear_cache_metadata_deduplicates_without_remote_calls(monkeypatch):
    mock_client = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    meta = {
        "context_cache_name": "cachedContents/shared",
        "context_cache_fingerprint": "fp_shared",
        "context_cache_expiry": "2099-01-01T00:00:00+00:00",
        "context_cache_slots": {
            "s1": {"name": "cachedContents/shared"},
            "s2": {"name": "cachedContents/slot_2"},
            "s3": {"name": None},
        },
    }

    extracted = extract_and_clear_cache_metadata(meta)

    assert extracted == ["cachedContents/shared", "cachedContents/slot_2"]
    assert meta["context_cache_name"] is None
    assert meta["context_cache_fingerprint"] is None
    assert meta["context_cache_expiry"] is None
    assert meta["context_cache_slots"] == {}
    mock_client.caches.delete.assert_not_called()


@pytest.mark.timing
def test_invalidate_project_cache_releases_project_lock_before_remote_delete(monkeypatch):
    """Verify storage.get_project_lock is released before _delete_remote_cache executes."""
    project_name = "LockReleaseShow"
    _seed_project(project_name, ["cachedContents/lock_c1", "cachedContents/lock_c2"])

    delete_started = threading.Event()
    allow_delete_finish = threading.Event()
    deleted = []

    mock_client = MagicMock()

    def slow_delete(name):
        deleted.append(name)
        delete_started.set()
        allow_delete_finish.wait(timeout=2.0)

    mock_client.caches.delete.side_effect = slow_delete
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    worker_error = []

    def run_invalidation():
        try:
            invalidate_project_cache(project_name)
        except Exception as exc:
            worker_error.append(exc)

    t = threading.Thread(target=run_invalidation)
    t.start()

    try:
        assert delete_started.wait(timeout=2.0), "Remote delete did not start"

        # While the remote delete is blocked, a second thread must immediately acquire
        # project_lock and read the already-cleared metadata from disk.
        t0 = time.perf_counter()
        acquired = storage.get_project_lock(project_name).acquire(timeout=0.05)
        lock_wait_ms = (time.perf_counter() - t0) * 1000.0
        assert acquired, "project_lock was still held during _delete_remote_cache!"
        try:
            reloaded = storage.load_project_metadata(project_name)
            assert reloaded["context_cache_name"] is None
            assert reloaded["context_cache_slots"] == {}
        finally:
            storage.get_project_lock(project_name).release()

        assert lock_wait_ms < 50.0, f"Expected immediate lock acquisition, waited {lock_wait_ms:.1f}ms"
    finally:
        allow_delete_finish.set()
        t.join(timeout=3.0)

    assert not worker_error
    assert set(deleted) == {"cachedContents/lock_c1", "cachedContents/lock_c2"}


@pytest.mark.asyncio
@pytest.mark.timing
async def test_cascading_invalidation_heartbeat_stall_and_foreground_latency(monkeypatch):
    """
    Regression test: 4-project cascading invalidation with 500ms simulated delete latency
    must keep max event loop stall < 50ms, return promptly, and execute all remote deletes.
    """
    parent = "BenchParent"
    children = ["BenchChild1", "BenchChild2", "BenchGrandchild"]
    _seed_project(parent, ["cachedContents/p_1", "cachedContents/p_2"])
    _seed_project(children[0], ["cachedContents/c1_1", "cachedContents/c1_2"], parent_project=parent)
    _seed_project(children[1], ["cachedContents/c2_1", "cachedContents/c2_2"], parent_project=parent)
    _seed_project(children[2], ["cachedContents/g1_1", "cachedContents/g1_2"], parent_project=children[0])

    deleted = []
    deleted_lock = threading.Lock()
    mock_client = MagicMock()

    def slow_delete(name):
        time.sleep(0.5)
        with deleted_lock:
            deleted.append(name)

    mock_client.caches.delete.side_effect = slow_delete
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    stop_heartbeat = False
    max_stall_ms = 0.0

    async def heartbeat():
        nonlocal max_stall_ms
        interval = 0.005
        last = time.perf_counter()
        while not stop_heartbeat:
            await asyncio.sleep(interval)
            now = time.perf_counter()
            stall_ms = max(0.0, (now - last - interval) * 1000.0)
            if stall_ms > max_stall_ms:
                max_stall_ms = stall_ms
            last = now

    hb_task = asyncio.create_task(heartbeat())
    try:
        t0 = time.perf_counter()
        invalidated_desc = await invalidate_project_tree_async(parent)
        fg_ms = (time.perf_counter() - t0) * 1000.0
    finally:
        stop_heartbeat = True
        await hb_task

    assert set(invalidated_desc) == set(children)
    assert max_stall_ms < stall_limit_ms(50.0), f"Event loop stalled for {max_stall_ms:.1f}ms (limit 50ms)"
    assert fg_ms < 400.0, f"Foreground cascading invalidation took {fg_ms:.1f}ms: it waited for a remote delete (500ms)"

    # Local metadata on all 4 projects must already be cleared on disk
    for name in [parent, *children]:
        reloaded = storage.load_project_metadata(name)
        assert reloaded["context_cache_name"] is None
        assert reloaded["context_cache_slots"] == {}

    # Wait for background deletes to finish and confirm all 8 remote deletes executed
    await drain_background_cache_deletes(timeout=3.0)
    assert set(deleted) == {
        "cachedContents/p_1",
        "cachedContents/p_2",
        "cachedContents/c1_1",
        "cachedContents/c1_2",
        "cachedContents/c2_1",
        "cachedContents/c2_2",
        "cachedContents/g1_1",
        "cachedContents/g1_2",
    }


@pytest.mark.asyncio
@pytest.mark.timing
async def test_update_project_cascade_does_not_stall_event_loop(monkeypatch):
    """Verify routers.projects.update_project awaits async tree invalidation without stalling."""
    from fastapi import BackgroundTasks
    from routers.projects import update_project

    parent = "RouterCascadeParent"
    child1 = "RouterCascadeChild1"
    child2 = "RouterCascadeChild2"
    _seed_project(parent, ["cachedContents/rp_1"])
    _seed_project(child1, ["cachedContents/rc1_1"], parent_project=parent)
    _seed_project(child2, ["cachedContents/rc2_1"], parent_project=parent)

    deleted = []
    deleted_lock = threading.Lock()
    mock_client = MagicMock()

    def slow_delete(name):
        time.sleep(0.5)
        with deleted_lock:
            deleted.append(name)

    mock_client.caches.delete.side_effect = slow_delete
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("routers.projects.adk_session_manager.update_glossary", AsyncMock())

    stop_hb = False
    max_stall_ms = 0.0

    async def heartbeat():
        nonlocal max_stall_ms
        interval = 0.005
        last = time.perf_counter()
        while not stop_hb:
            await asyncio.sleep(interval)
            now = time.perf_counter()
            stall_ms = max(0.0, (now - last - interval) * 1000.0)
            if stall_ms > max_stall_ms:
                max_stall_ms = stall_ms
            last = now

    hb_task = asyncio.create_task(heartbeat())
    try:
        t0 = time.perf_counter()
        await update_project(
            parent,
            {"context_guide": "Updated universe context guide"},
            BackgroundTasks(),
        )
        fg_ms = (time.perf_counter() - t0) * 1000.0
    finally:
        stop_hb = True
        await hb_task

    assert max_stall_ms < stall_limit_ms(50.0), f"update_project stalled event loop for {max_stall_ms:.1f}ms"
    assert fg_ms < 400.0, f"update_project took {fg_ms:.1f}ms: it waited for a remote delete (500ms)"

    await drain_background_cache_deletes(timeout=3.0)
    assert set(deleted) == {
        "cachedContents/rp_1",
        "cachedContents/rc1_1",
        "cachedContents/rc2_1",
    }


@pytest.mark.asyncio
@pytest.mark.timing
async def test_background_delete_failures_and_timeouts_do_not_raise_or_block(monkeypatch):
    """Delete exceptions and per-delete timeouts must be swallowed and never block callers."""
    import utils.cache_manager as cm

    release_hang = threading.Event()
    mock_client = MagicMock()

    def flaky_delete(name):
        if name == "cachedContents/err":
            raise RuntimeError("Simulated 500 error")
        if name == "cachedContents/hang":
            release_hang.wait(timeout=2.0)

    mock_client.caches.delete.side_effect = flaky_delete
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr(cm, "REMOTE_DELETE_TIMEOUT_SECONDS", 0.5)

    meta = {
        "context_cache_name": "cachedContents/err",
        "context_cache_slots": {
            "s1": {"name": "cachedContents/err"},
            "s2": {"name": "cachedContents/hang"},
        },
    }

    try:
        t0 = time.perf_counter()
        res = await invalidate_cache_async(meta)
        fg_ms = (time.perf_counter() - t0) * 1000.0

        assert res is meta
        assert meta["context_cache_name"] is None
        assert meta["context_cache_slots"] == {}
        assert fg_ms < 400.0, f"Foreground call blocked for {fg_ms:.1f}ms"

        # Drain waits for the 500ms timeout task to complete cleanly without raising
        await drain_background_cache_deletes(timeout=2.0)
    finally:
        release_hang.set()


@pytest.mark.asyncio
async def test_background_delete_concurrency_is_bounded(monkeypatch):
    """Peak concurrent remote delete calls must never exceed REMOTE_DELETE_MAX_WORKERS."""
    in_flight = 0
    peak_in_flight = 0
    counter_lock = threading.Lock()
    mock_client = MagicMock()

    def tracked_delete(name):
        nonlocal in_flight, peak_in_flight
        with counter_lock:
            in_flight += 1
            if in_flight > peak_in_flight:
                peak_in_flight = in_flight
        try:
            time.sleep(0.04)
        finally:
            with counter_lock:
                in_flight -= 1

    mock_client.caches.delete.side_effect = tracked_delete
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    total = REMOTE_DELETE_MAX_WORKERS * 2 + 2
    meta = {
        "context_cache_slots": {
            f"slot_{i}": {"name": f"cachedContents/conc_{i}"} for i in range(total)
        }
    }

    await invalidate_cache_async(meta)
    await drain_background_cache_deletes(timeout=3.0)

    assert mock_client.caches.delete.call_count == total
    assert 1 <= peak_in_flight <= REMOTE_DELETE_MAX_WORKERS


@pytest.mark.asyncio
async def test_project_bootstrap_does_not_hold_project_lock_during_slow_delete(monkeypatch):
    """ensure_project_context must release its per-project asyncio.Lock before remote deletes."""
    from services import project_bootstrap

    project_name = "BootstrapLockShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": []},
            "context_guide": "",
            "context_cache_name": "cachedContents/boot_slow",
            "context_cache_fingerprint": "fp_boot",
            "context_cache_expiry": "2099-01-01T00:00:00+00:00",
        },
    )

    delete_started = threading.Event()
    allow_finish = threading.Event()
    lock_was_free = {"value": False}
    mock_client = MagicMock()

    def slow_delete(name):
        delete_started.set()
        allow_finish.wait(timeout=2.0)

    mock_client.caches.delete.side_effect = slow_delete
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr(
        "adk_agents.operations.research_project_adk",
        AsyncMock(return_value=({"findings": "info"}, {})),
    )
    monkeypatch.setattr(
        "adk_agents.operations.enhance_context_guide_adk",
        AsyncMock(return_value=("Generated guide", {})),
    )
    monkeypatch.setattr(
        "adk_agents.operations.generate_glossary_adk",
        AsyncMock(return_value=({"terms": [{"term": "Sword", "translation": "Σπαθί"}]}, {})),
    )
    monkeypatch.setattr("adk_config.adk_session_manager.update_context", AsyncMock())
    monkeypatch.setattr("adk_config.adk_session_manager.update_glossary", AsyncMock())

    try:
        await project_bootstrap.ensure_project_context(
            project_name, "S01E01", "Greek", want_context=True
        )
        assert delete_started.wait(timeout=1.0)
        # While the remote delete is still running in the background, _project_lock must be unlocked
        lock_was_free["value"] = not project_bootstrap._project_lock(project_name).locked()
        assert lock_was_free["value"] is True
    finally:
        allow_finish.set()
        await drain_background_cache_deletes(timeout=2.0)


@pytest.mark.asyncio
@pytest.mark.timing
async def test_drain_background_cache_deletes_cancels_stragglers_within_timeout(monkeypatch):
    """Shutdown drain must wait briefly and cancel hung tasks cleanly within timeout."""
    release_hang = threading.Event()
    mock_client = MagicMock()
    mock_client.caches.delete.side_effect = lambda name: release_hang.wait(timeout=5.0)
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    project_name = "DrainStragglerShow"
    _seed_project(project_name, ["cachedContents/straggler_1"])

    try:
        await invalidate_project_cache_async(project_name)
        t0 = time.perf_counter()
        await drain_background_cache_deletes(timeout=0.05)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 1500.0, f"Drain took {elapsed_ms:.1f}ms: it waited for the hung delete (5s)"
    finally:
        release_hang.set()
