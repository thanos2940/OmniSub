"""
Regression tests for offloading blocking SQLite and NAS I/O in background workers.
"""

import asyncio
import sqlite3
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from integrations.media_sync_engine import MediaSyncEngine
from services import work_hold
from services.background_worker import BackgroundTranslationWorker
from services.worker.export_retry_worker import dispatch_export_retries
from services.worker.extraction_worker import dispatch_extractions, process_extraction_item
from utils import metadata_index, paths, storage
from utils.translation_queue import (
    KIND_EXPORT_RETRY,
    KIND_EXTRACTION,
    TranslationQueue,
)


@pytest.fixture
def isolated_worker_env(tmp_path, monkeypatch):
    """Set up isolated SQLite DB and storage directory."""
    db_file = tmp_path / "worker_offload.db"
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(paths, "DB_FILE", db_file)
    monkeypatch.setattr(paths, "DATA_DIR", data_dir)
    monkeypatch.setattr(metadata_index, "DB_FILE", db_file)
    monkeypatch.setattr("utils.translation_queue.DB_FILE", db_file)
    metadata_index._init()
    queue = TranslationQueue(db_file)
    return queue, db_file, tmp_path


async def _measure_max_stall_ms(coro, tick_seconds: float = 0.01) -> float:
    """Run ``coro`` alongside a 10ms asyncio heartbeat and return peak event-loop stall in ms."""
    stalls_ms = []
    done = False

    async def _heartbeat():
        last = time.perf_counter()
        while not done:
            await asyncio.sleep(tick_seconds)
            now = time.perf_counter()
            stalls_ms.append(max(0.0, (now - last - tick_seconds) * 1000.0))
            last = now

    hb = asyncio.create_task(_heartbeat())
    try:
        await coro
    finally:
        done = True
        await hb

    return max(stalls_ms) if stalls_ms else 0.0


@pytest.mark.asyncio
async def test_run_loop_no_event_loop_stall_under_sqlite_write_lock(isolated_worker_env):
    """A 150ms SQLite write lock must not stall the shared asyncio event loop beyond 20ms."""
    queue, db_file, _ = isolated_worker_env
    queue.enqueue(
        "LockShow", "S01E01", priority=1, kind=KIND_EXTRACTION,
        options={"media_path": "/nonexistent/ep1.mkv", "stream_index": 0},
    )
    queue.enqueue("LockShow", "S01E02", priority=1, kind=KIND_EXPORT_RETRY)

    worker = BackgroundTranslationWorker()
    worker.queue = queue

    lock_acquired = threading.Event()

    def _hold_write_lock():
        conn = sqlite3.connect(str(db_file), timeout=30.0)
        conn.isolation_level = None
        conn.execute("BEGIN EXCLUSIVE")
        lock_acquired.set()
        time.sleep(0.15)
        conn.execute("COMMIT")
        conn.close()

    cfg = {
        "embedded_extraction_enabled": True,
        "embedded_extraction_concurrency": 1,
        "export_retry_concurrency": 1,
        "queue_worker_paused": False,
        "adaptive_concurrency_enabled": False,
    }

    async def _noop_recheck(force=False):
        return None

    async def _noop_ext(q, item, gcfg):
        await asyncio.sleep(0.05)

    async def _noop_exp(q, item, gcfg):
        await asyncio.sleep(0.05)

    with patch.object(storage, "load_global_config", return_value=cfg), \
         patch("utils.daily_limit_probe.recheck_daily_limits", side_effect=_noop_recheck), \
         patch("services.worker.extraction_worker.process_extraction_item", side_effect=_noop_ext), \
         patch("services.worker.export_retry_worker.process_export_retry_item", side_effect=_noop_exp):

        async def _exercise():
            t = threading.Thread(target=_hold_write_lock, daemon=True)
            t.start()
            assert lock_acquired.wait(timeout=5.0)
            worker.start()
            try:
                await asyncio.sleep(0.35)
            finally:
                worker.stop()
                await asyncio.gather(worker.running_task, return_exceptions=True)
            t.join(timeout=5.0)

        max_stall_ms = await _measure_max_stall_ms(_exercise(), tick_seconds=0.01)

    assert max_stall_ms < 20.0, f"Event loop stalled for {max_stall_ms:.2f}ms under 150ms SQLite write lock"


@pytest.mark.asyncio
async def test_process_extraction_item_no_event_loop_stall_under_nas_stat_latency(isolated_worker_env):
    """100ms simulated NAS stat latency in process_extraction_item must keep event-loop stall < 20ms."""
    queue, _, tmp_path = isolated_worker_env
    storage.create_project("NasShow", {"target_language": "Greek"})

    media_dir = tmp_path / "nas_share"
    media_dir.mkdir(parents=True, exist_ok=True)
    media_file = media_dir / "NasShow - S01E01.mkv"
    media_file.write_bytes(b"video-data")
    sidecar_file = media_dir / "NasShow - S01E01.en.srt"
    sidecar_file.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello NAS\n", encoding="utf-8")

    item_id = queue.enqueue(
        "NasShow",
        "S01E01",
        priority=1,
        kind=KIND_EXTRACTION,
        options={
            "media_path": str(media_file),
            "stream_index": 0,
            "source_lang_code": "en",
            "output_format": "srt",
        },
    )
    item = queue.claim_next_extraction()
    assert item is not None

    orig_exists = Path.exists
    orig_fp = MediaSyncEngine._fingerprint
    stat_calls = {"exists": 0, "fingerprint": 0}

    def _slow_exists(self):
        if str(self).startswith(str(media_dir)):
            stat_calls["exists"] += 1
            time.sleep(0.10)
        return orig_exists(self)

    def _slow_fp(path_str):
        stat_calls["fingerprint"] += 1
        time.sleep(0.10)
        return orig_fp(path_str)

    with patch.object(Path, "exists", _slow_exists), \
         patch.object(MediaSyncEngine, "_fingerprint", staticmethod(_slow_fp)):
        max_stall_ms = await _measure_max_stall_ms(
            process_extraction_item(queue, item, {}),
            tick_seconds=0.01,
        )

    assert stat_calls["exists"] >= 2
    assert stat_calls["fingerprint"] == 1
    assert max_stall_ms < 20.0, f"Event loop stalled for {max_stall_ms:.2f}ms under 100ms NAS stat latency"
    assert queue.get_item(item_id)["status"] == "completed"


@pytest.mark.asyncio
async def test_work_hold_before_and_during_extraction_claim_starts_no_tasks(isolated_worker_env):
    """Activating work_hold before or mid-claim starts zero extraction tasks and leaves item pending."""
    queue, _, _ = isolated_worker_env
    item_id = queue.enqueue(
        "HoldShow", "S01E01", priority=1, kind=KIND_EXTRACTION,
        options={"media_path": "/fake/ep1.mkv", "stream_index": 0},
    )
    cfg = {"embedded_extraction_enabled": True, "embedded_extraction_concurrency": 1}
    tasks = set()

    # 1. Hold active before dispatch
    token = work_hold.hold("updating")
    try:
        await dispatch_extractions(queue, tasks, cfg, max_priority=None, trigger_fn=lambda: None)
    finally:
        work_hold.release(token)

    assert len(tasks) == 0
    row = queue.get_item(item_id)
    assert row["status"] == "pending"
    assert row["started_at"] is None

    # 2. Hold activated mid-claim (while claim_next_extraction runs in worker thread)
    orig_claim = queue.claim_next_extraction
    mid_claim_token = None

    def _claim_with_mid_hold(*args, **kwargs):
        nonlocal mid_claim_token
        claimed = orig_claim(*args, **kwargs)
        mid_claim_token = work_hold.hold("updating mid-claim")
        return claimed

    try:
        with patch.object(queue, "claim_next_extraction", side_effect=_claim_with_mid_hold):
            await dispatch_extractions(queue, tasks, cfg, max_priority=None, trigger_fn=lambda: None)
    finally:
        if mid_claim_token is not None:
            work_hold.release(mid_claim_token)

    assert len(tasks) == 0
    row = queue.get_item(item_id)
    assert row["status"] == "pending"
    assert row["started_at"] is None


@pytest.mark.asyncio
async def test_work_hold_before_and_during_export_retry_claim_starts_no_tasks(isolated_worker_env):
    """Activating work_hold before or mid-claim starts zero export retry tasks and leaves item pending."""
    queue, _, _ = isolated_worker_env
    item_id = queue.enqueue("HoldShow", "S01E02", priority=1, kind=KIND_EXPORT_RETRY)
    cfg = {"export_retry_concurrency": 2}
    tasks = set()

    # 1. Hold active before dispatch
    token = work_hold.hold("updating")
    try:
        await dispatch_export_retries(queue, tasks, cfg, trigger_fn=lambda: None)
    finally:
        work_hold.release(token)

    assert len(tasks) == 0
    row = queue.get_item(item_id)
    assert row["status"] == "pending"
    assert row["started_at"] is None

    # 2. Hold activated mid-claim (while claim_next_export_retry runs in worker thread)
    orig_claim = queue.claim_next_export_retry
    mid_claim_token = None

    def _claim_with_mid_hold(*args, **kwargs):
        nonlocal mid_claim_token
        claimed = orig_claim(*args, **kwargs)
        mid_claim_token = work_hold.hold("updating mid-claim")
        return claimed

    try:
        with patch.object(queue, "claim_next_export_retry", side_effect=_claim_with_mid_hold):
            await dispatch_export_retries(queue, tasks, cfg, trigger_fn=lambda: None)
    finally:
        if mid_claim_token is not None:
            work_hold.release(mid_claim_token)

    assert len(tasks) == 0
    row = queue.get_item(item_id)
    assert row["status"] == "pending"
    assert row["started_at"] is None
