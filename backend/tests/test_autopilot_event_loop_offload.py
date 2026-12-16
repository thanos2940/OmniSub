"""Regression and event-loop heartbeat tests for autopilot blocking I/O offloading.

Verifies that ``AutopilotPipeline``, ``ArrWatcher``, and ``ArrMediaInfo`` offload
synchronous ``AutopilotStore``, ``TranslationQueue``, config, and disk calls to worker
threads so the FastAPI asyncio event loop stays responsive under SQLite lock contention
and bulk Sonarr/Radarr imports.
"""

import ast
import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from integrations import radarr as radarr_api
from integrations import sonarr as sonarr_api
from services.autopilot.pipeline import AutopilotPipeline
from services.autopilot.store import AutopilotStore, iso_utc
from services.autopilot.watcher import ArrMediaInfo, ArrWatcher

BACKEND_ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 10, 14, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 1. AST Regression Check
# ---------------------------------------------------------------------------

def _iter_async_body_calls(async_fn: ast.AsyncFunctionDef):
    """Yield all ast.Call nodes executed directly in ``async_fn`` (skipping nested sync defs)."""
    stack = list(async_fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Call):
            yield node
        stack.extend(ast.iter_child_nodes(node))


def _is_forbidden_direct_call(call: ast.Call) -> str | None:
    func = call.func
    # Direct TranslationQueue()
    if isinstance(func, ast.Name) and func.id == "TranslationQueue":
        return "TranslationQueue()"
    if isinstance(func, ast.Attribute):
        # self.store.<method>(...)
        if (
            isinstance(func.value, ast.Attribute)
            and isinstance(func.value.value, ast.Name)
            and func.value.value.id == "self"
            and func.value.attr == "store"
        ):
            return f"self.store.{func.attr}()"
        # storage.load_project_metadata(...) / storage.load_global_config(...)
        if (
            isinstance(func.value, ast.Name)
            and func.value.id == "storage"
            and func.attr in ("load_project_metadata", "load_global_config")
        ):
            return f"storage.{func.attr}()"
        # self._cfg() / self._engine_factory() / self._is_project_ignored() / ...
        if (
            isinstance(func.value, ast.Name)
            and func.value.id == "self"
            and func.attr in (
                "_cfg",
                "_engine_factory",
                "_is_project_ignored",
                "_upsert_detection_and_cancel",
                "_mark_gone",
            )
        ):
            return f"self.{func.attr}()"
    return None


@pytest.mark.parametrize(
    "rel_path",
    [
        "services/autopilot/pipeline.py",
        "services/autopilot/watcher.py",
    ],
)
def test_no_direct_blocking_store_config_or_queue_calls_in_async_methods(rel_path: str):
    source = (BACKEND_ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel_path)

    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            for call in _iter_async_body_calls(node):
                reason = _is_forbidden_direct_call(call)
                if reason:
                    violations.append(f"{rel_path}:{node.name} line {call.lineno}: {reason}")

    assert not violations, "Direct blocking calls found in async def methods:\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# Heartbeat & Lock-Hold Helpers
# ---------------------------------------------------------------------------

async def _measure_max_loop_lag_ms(coro, interval: float = 0.005) -> tuple[object, float]:
    """Run ``coro`` while sampling event-loop scheduling lag at ``interval`` seconds."""
    max_lag_ms = 0.0
    stop = asyncio.Event()

    async def _heartbeat():
        nonlocal max_lag_ms
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(interval)
            now = time.perf_counter()
            lag_ms = max(0.0, (now - last - interval) * 1000.0)
            if lag_ms > max_lag_ms:
                max_lag_ms = lag_ms
            last = now

    hb_task = asyncio.create_task(_heartbeat())
    try:
        await asyncio.sleep(interval * 2)
        result = await coro
        await asyncio.sleep(interval * 2)
        return result, max_lag_ms
    finally:
        stop.set()
        await hb_task


def _hold_store_lock_in_thread(store: AutopilotStore, duration_s: float = 0.15):
    """Acquire ``store._lock`` in a background thread and hold it for ``duration_s``."""
    acquired = threading.Event()

    def _holder():
        with store._lock:
            acquired.set()
            time.sleep(duration_s)

    thread = threading.Thread(target=_holder, daemon=True)
    thread.start()
    assert acquired.wait(timeout=2.0), "Background thread failed to acquire store._lock"
    return thread


# ---------------------------------------------------------------------------
# 2. Event-Loop Responsiveness Under AutopilotStore._lock Contention
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_process_due_does_not_stall_event_loop_under_store_lock_hold(tmp_path):
    store = AutopilotStore(tmp_path / "ap.db", clock=lambda: T0)
    media = tmp_path / "Show.S01E01.mkv"
    store.upsert_detection(
        source="sonarr",
        kind="episode",
        arr_item_id=101,
        arr_parent_id=7,
        arr_file_id=201,
        media_path=str(media),
        project_name="Show",
        episode_name="S01E01",
        title="Show",
        season=1,
        episode=1,
        detected_at=T0 - timedelta(minutes=10),
        grace_seconds=0,
    )
    pipeline = AutopilotPipeline(
        store,
        clock=lambda: T0,
        config_provider=lambda: {"default_target_language": "Greek", "arr_source_language": "en"},
        media_info=lambda item: {},
    )

    holder = _hold_store_lock_in_thread(store, duration_s=0.15)
    try:
        handled, max_lag_ms = await _measure_max_loop_lag_ms(pipeline.process_due())
    finally:
        holder.join(timeout=2.0)

    assert handled == 1
    assert max_lag_ms < 30.0, f"process_due stalled event loop by {max_lag_ms:.2f} ms under 150 ms lock hold"


@pytest.mark.asyncio
async def test_track_active_does_not_stall_event_loop_under_store_lock_hold(tmp_path):
    store = AutopilotStore(tmp_path / "ap.db", clock=lambda: T0)
    item, _ = store.upsert_detection(
        source="sonarr",
        kind="episode",
        arr_item_id=102,
        arr_parent_id=7,
        arr_file_id=202,
        media_path=str(tmp_path / "Show.S01E02.mkv"),
        project_name="Show",
        episode_name="S01E02",
        title="Show",
        season=1,
        episode=2,
        detected_at=T0 - timedelta(minutes=10),
        grace_seconds=0,
    )
    store.transition(item["id"], "translating", message="queued", routed_at=T0)

    pipeline = AutopilotPipeline(
        store,
        clock=lambda: T0,
        config_provider=lambda: {"default_target_language": "Greek", "arr_source_language": "en"},
        media_info=lambda item: {},
    )

    holder = _hold_store_lock_in_thread(store, duration_s=0.15)
    try:
        changed, max_lag_ms = await _measure_max_loop_lag_ms(pipeline.track_active())
    finally:
        holder.join(timeout=2.0)

    assert changed == 0
    assert max_lag_ms < 30.0, f"track_active stalled event loop by {max_lag_ms:.2f} ms under 150 ms lock hold"


@pytest.mark.asyncio
async def test_poll_once_does_not_stall_event_loop_under_store_lock_hold(tmp_path, monkeypatch):
    store = AutopilotStore(tmp_path / "ap.db", clock=lambda: T0)
    store.set_cursor("sonarr", {"date": iso_utc(T0 - timedelta(minutes=5)), "ids": []})

    async def fake_history(cfg, since, event_type):
        return []

    monkeypatch.setattr(sonarr_api, "get_history_since", fake_history)
    monkeypatch.setattr(radarr_api, "get_history_since", fake_history)

    watcher = ArrWatcher(
        store,
        clock=lambda: T0,
        config_provider=lambda: {
            "sonarr_enabled": True,
            "sonarr_url": "http://sonarr",
            "sonarr_api_key": "key",
            "radarr_enabled": False,
        },
    )

    holder = _hold_store_lock_in_thread(store, duration_s=0.15)
    try:
        summary, max_lag_ms = await _measure_max_loop_lag_ms(watcher.poll_once())
    finally:
        holder.join(timeout=2.0)

    assert summary["sonarr"]["ok"] is True
    assert max_lag_ms < 30.0, f"poll_once stalled event loop by {max_lag_ms:.2f} ms under 150 ms lock hold"


# ---------------------------------------------------------------------------
# 3. 200-Record Bulk Import Event-Loop Responsiveness
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_poll_once_200_record_bulk_import_keeps_event_loop_responsive(tmp_path, monkeypatch):
    store = AutopilotStore(tmp_path / "ap.db", clock=lambda: T0)
    store.set_cursor("sonarr", {"date": iso_utc(T0 - timedelta(hours=1)), "ids": []})

    records = []
    for i in range(1, 201):
        when = T0 - timedelta(seconds=201 - i)
        records.append({
            "id": i,
            "eventType": "downloadFolderImported",
            "date": iso_utc(when),
            "episodeId": 1000 + i,
            "seriesId": 7,
            "series": {"id": 7, "title": "Bulk Show"},
            "episode": {
                "id": 1000 + i,
                "seriesId": 7,
                "seasonNumber": 1,
                "episodeNumber": i,
                "episodeFileId": 2000 + i,
                "episodeFile": {
                    "id": 2000 + i,
                    "path": str(tmp_path / f"Bulk.Show.S01E{i:03d}.mkv"),
                },
            },
        })

    async def fake_history(cfg, since, event_type):
        return records if event_type == "downloadFolderImported" else []

    monkeypatch.setattr(sonarr_api, "get_history_since", fake_history)

    watcher = ArrWatcher(
        store,
        clock=lambda: T0,
        config_provider=lambda: {
            "sonarr_enabled": True,
            "sonarr_url": "http://sonarr",
            "sonarr_api_key": "key",
            "radarr_enabled": False,
        },
    )

    summary, max_lag_ms = await _measure_max_loop_lag_ms(watcher.poll_once())

    assert summary["sonarr"]["ok"] is True
    assert summary["sonarr"]["created"] == 200
    assert max_lag_ms < 40.0, f"200-record poll_once stalled event loop by {max_lag_ms:.2f} ms"


# ---------------------------------------------------------------------------
# 4. ArrMediaInfo Config Provider Offloading
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_arr_media_info_offloads_blocking_config_provider():
    def slow_cfg():
        time.sleep(0.12)
        return {"sonarr_enabled": False}

    info = ArrMediaInfo(config_provider=slow_cfg)
    result, max_lag_ms = await _measure_max_loop_lag_ms(info({"source": "sonarr", "arr_item_id": 1}))

    assert result == {}
    assert max_lag_ms < 30.0, f"ArrMediaInfo.__call__ stalled event loop by {max_lag_ms:.2f} ms"
