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
from integrations.path_resolver import PathResolver
from integrations.subtitle_scanner import SubtitleScannerService
from services import work_hold
from services.background_worker import BackgroundTranslationWorker
from services.worker.export_retry_worker import dispatch_export_retries
from services.worker.extraction_worker import dispatch_extractions, process_extraction_item
from services.worker.translation_item_worker import process_translation_item
from utils import metadata_index, paths, storage
from utils.translation_queue import (
    KIND_EXPORT_RETRY,
    KIND_EXTRACTION,
    TranslationQueue,
)
from speed import stall_limit_ms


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
@pytest.mark.timing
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

    assert max_stall_ms < stall_limit_ms(20.0), f"Event loop stalled for {max_stall_ms:.2f}ms under 150ms SQLite write lock"


@pytest.mark.asyncio
@pytest.mark.timing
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
    assert max_stall_ms < stall_limit_ms(20.0), f"Event loop stalled for {max_stall_ms:.2f}ms under 100ms NAS stat latency"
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


@pytest.mark.asyncio
@pytest.mark.timing
async def test_process_translation_item_no_event_loop_stall_and_reuses_scan(
    isolated_worker_env, monkeypatch
):
    """process_translation_item keeps event-loop stalls < 20ms under 100ms NAS latency
    and a 150ms SQLite write lock, and calls scanner.scan_media_file only once."""
    queue, db_file, tmp_path = isolated_worker_env
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)

    storage.create_project("TransNasShow", {"target_language": "Greek"})
    media_dir = tmp_path / "nas_media"
    media_dir.mkdir(parents=True, exist_ok=True)
    media_file = media_dir / "TransNasShow - S01E01.mkv"
    media_file.write_bytes(b"video-data")
    target_srt = media_dir / "TransNasShow - S01E01.el.srt"

    storage.save_original_subtitle(
        "TransNasShow",
        "S01E01",
        "1\n00:00:01,000 --> 00:00:02,000\nHello NAS\n",
    )
    storage.save_episode(
        "TransNasShow",
        "S01E01",
        [{"id": "1", "start": "00:00:01,000", "end": "00:00:02,000", "original": "Hello NAS"}],
        {"arr_media_path": str(media_file), "has_source_sub": True, "line_count": 1},
    )

    item_id = queue.enqueue(
        "TransNasShow",
        "S01E01",
        priority=1,
        options={"enhance_glossary": False},
    )
    item = queue.claim_next()
    assert item is not None

    orig_find = PathResolver.find_media_file
    orig_scan = SubtitleScannerService.scan_media_file
    orig_exists = Path.exists
    calls = {"find": 0, "scan": 0, "target_exists": 0}

    def _slow_find(self, media_path, episode_name=None):
        calls["find"] += 1
        time.sleep(0.10)
        return orig_find(self, media_path, episode_name=episode_name)

    def _slow_scan(self, media_path):
        calls["scan"] += 1
        time.sleep(0.10)
        return orig_scan(self, media_path)

    def _slow_exists(self):
        if self == target_srt:
            calls["target_exists"] += 1
            time.sleep(0.10)
        return orig_exists(self)

    lock_acquired = threading.Event()
    lock_thread = None

    def _hold_write_lock():
        conn = sqlite3.connect(str(db_file), timeout=30.0)
        conn.isolation_level = None
        conn.execute("BEGIN EXCLUSIVE")
        lock_acquired.set()
        time.sleep(0.15)
        conn.execute("COMMIT")
        conn.close()

    async def _fake_translate(**kwargs):
        nonlocal lock_thread
        lock_thread = threading.Thread(target=_hold_write_lock, daemon=True)
        lock_thread.start()
        assert lock_acquired.wait(timeout=5.0)
        return True

    def _fake_export(project_name, episode_name, data, ep_meta, **kwargs):
        target_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nΓεια NAS\n", encoding="utf-8")
        return str(target_srt)

    async def _fake_context(*args, **kwargs):
        return {}, ""

    with patch.object(PathResolver, "find_media_file", _slow_find), \
         patch.object(SubtitleScannerService, "scan_media_file", _slow_scan), \
         patch.object(Path, "exists", _slow_exists), \
         patch("services.worker.translation_item_worker.translate_episode_atomic", side_effect=_fake_translate), \
         patch("services.worker.translation_item_worker.create_translation_pipeline", return_value=object()), \
         patch("services.translation.export_formatter.auto_export_translated_subtitle", side_effect=_fake_export), \
         patch("services.project_bootstrap.ensure_project_context", side_effect=_fake_context), \
         patch("services.autopilot.media_inspect.should_bypass_embedded_target", return_value=True):
        max_stall_ms = await _measure_max_stall_ms(
            process_translation_item(queue, item, {"arr_source_language": "en"}),
            tick_seconds=0.01,
        )

    if lock_thread is not None:
        lock_thread.join(timeout=5.0)

    assert calls["find"] == 1
    assert calls["scan"] == 1, f"Expected scan_media_file to run once, got {calls['scan']}"
    assert calls["target_exists"] == 1
    assert max_stall_ms < stall_limit_ms(20.0), (
        f"Event loop stalled for {max_stall_ms:.2f}ms under 100ms NAS latency and 150ms SQLite write lock"
    )
    assert queue.get_item(item_id)["status"] == "completed"


@pytest.mark.asyncio
async def test_process_translation_item_invalidates_scan_when_auto_extract_sets_media_path(
    isolated_worker_env, monkeypatch
):
    """If auto-extraction populates media_path, the second check runs an offloaded scan on the new path."""
    queue, _, tmp_path = isolated_worker_env
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)

    storage.create_project("AutoExtractScanShow", {"target_language": "Greek"})
    media_dir = tmp_path / "nas_auto"
    media_dir.mkdir(parents=True, exist_ok=True)
    new_media_file = media_dir / "AutoExtractScanShow - S01E01.mkv"
    new_media_file.write_bytes(b"video-data")
    target_srt = media_dir / "AutoExtractScanShow - S01E01.el.srt"
    target_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nΥπάρχει ήδη\n", encoding="utf-8")

    # Episode starts with no media_path and no source sub
    storage.save_episode(
        "AutoExtractScanShow",
        "S01E01",
        [],
        {"has_source_sub": False, "line_count": 0},
    )

    item_id = queue.enqueue("AutoExtractScanShow", "S01E01", priority=1)
    item = queue.claim_next()
    assert item is not None

    scan_paths = []
    orig_scan = SubtitleScannerService.scan_media_file

    def _spy_scan(self, media_path):
        scan_paths.append(media_path)
        return orig_scan(self, media_path)

    async def _fake_auto_extract(project_name, episode_name, **kwargs):
        storage.save_original_subtitle(
            project_name, episode_name, "1\n00:00:01,000 --> 00:00:02,000\nExtracted\n"
        )
        storage.save_episode(
            project_name,
            episode_name,
            [{"id": "1", "start": "00:00:01,000", "end": "00:00:02,000", "original": "Extracted"}],
            {"arr_media_path": str(new_media_file), "has_source_sub": True, "line_count": 1},
        )

    with patch.object(SubtitleScannerService, "scan_media_file", _spy_scan), \
         patch("services.embedded_extractor.extract_embedded_for_episode", side_effect=_fake_auto_extract), \
         patch("services.autopilot.media_inspect.should_bypass_embedded_target", return_value=True):
        await process_translation_item(queue, item, {"arr_source_language": "en"})

    assert scan_paths == [str(new_media_file)]
    assert queue.get_item(item_id)["status"] == "completed"
