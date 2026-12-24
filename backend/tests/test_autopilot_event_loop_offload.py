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
from speed import stall_limit_ms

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
                "_resolve_path",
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
@pytest.mark.timing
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
    assert max_lag_ms < stall_limit_ms(30.0), f"process_due stalled event loop by {max_lag_ms:.2f} ms under 150 ms lock hold"


@pytest.mark.asyncio
@pytest.mark.timing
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
    assert max_lag_ms < stall_limit_ms(30.0), f"track_active stalled event loop by {max_lag_ms:.2f} ms under 150 ms lock hold"


@pytest.mark.asyncio
@pytest.mark.timing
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
    assert max_lag_ms < stall_limit_ms(30.0), f"poll_once stalled event loop by {max_lag_ms:.2f} ms under 150 ms lock hold"


# ---------------------------------------------------------------------------
# 3. 200-Record Bulk Import Event-Loop Responsiveness
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.timing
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
    assert max_lag_ms < stall_limit_ms(40.0), f"200-record poll_once stalled event loop by {max_lag_ms:.2f} ms"


# ---------------------------------------------------------------------------
# 4. ArrMediaInfo Config Provider Offloading
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.timing
async def test_arr_media_info_offloads_blocking_config_provider():
    def slow_cfg():
        time.sleep(0.12)
        return {"sonarr_enabled": False}

    info = ArrMediaInfo(config_provider=slow_cfg)
    result, max_lag_ms = await _measure_max_loop_lag_ms(info({"source": "sonarr", "arr_item_id": 1}))

    assert result == {}
    assert max_lag_ms < stall_limit_ms(30.0), f"ArrMediaInfo.__call__ stalled event loop by {max_lag_ms:.2f} ms"


# ---------------------------------------------------------------------------
# 5. UNC-Mapped reconcile_once: Single PathResolver Reuse, Deferred & Offloaded Probes
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.timing
async def test_reconcile_once_unc_mapped_reuses_resolver_and_keeps_exists_off_event_loop(tmp_path, monkeypatch):
    import os
    from integrations.path_resolver import PathResolver
    from utils import storage

    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    storage.save_project_metadata("Ignored Show", {"translation_priority": "ignored"})

    media_root = tmp_path / "media"
    media_root.mkdir(parents=True, exist_ok=True)
    unc_prefix = r"\\NAS\tv"

    # Build a library with:
    # - 1 ignored series (10 episodes) -> must skip path resolution completely
    # - 1 tracked series with 30 'done' episodes -> must skip path resolution completely
    # - 1 tracked 'no_source' episode with an external .en.srt -> must resolve off-loop and requeue
    # - 2 new episodes (added >= enabled_at) -> must resolve off-loop and create
    # - 20 older backlog episodes with daily quota = 2 -> only top-2 inspected within quota
    series_list = [
        {"id": 1, "title": "Ignored Show", "monitored": True, "statistics": {"episodeFileCount": 10}},
        {"id": 2, "title": "Main Show", "monitored": True, "statistics": {"episodeFileCount": 53}},
    ]
    episodes_by_series = {1: [], 2: []}
    files_by_series = {1: [], 2: []}

    for i in range(1, 11):
        fid = 1000 + i
        episodes_by_series[1].append({
            "id": 1000 + i, "seriesId": 1, "seasonNumber": 1, "episodeNumber": i,
            "episodeFileId": fid, "monitored": True,
        })
        files_by_series[1].append({
            "id": fid, "path": f"/data/tv/Ignored Show/S01E{i:02d}.mkv",
            "dateAdded": "2026-10-14T11:00:00Z",
        })

    store = AutopilotStore(tmp_path / "ap.db", clock=lambda: T0)
    enabled_at = T0 - timedelta(days=1)

    # 30 already-tracked 'done' episodes
    for i in range(1, 31):
        fid = 2000 + i
        episodes_by_series[2].append({
            "id": 2000 + i, "seriesId": 2, "seasonNumber": 1, "episodeNumber": i,
            "episodeFileId": fid, "monitored": True,
        })
        files_by_series[2].append({
            "id": fid, "path": f"/data/tv/Main Show/S01E{i:02d}.mkv",
            "dateAdded": "2026-10-14T10:00:00Z",
        })
        it, _ = store.upsert_detection(
            source="sonarr", kind="episode", arr_item_id=2000 + i, arr_parent_id=2, arr_file_id=fid,
            media_path=f"{unc_prefix}\\Main Show\\S01E{i:02d}.mkv",
            project_name="Main Show", episode_name=f"S01E{i:02d}", title="Main Show",
            season=1, episode=i, detected_at=T0, grace_seconds=0,
        )
        store.transition(it["id"], "done")

    # 1 tracked 'no_source' episode with newly arrived external subtitle
    ns_dir = media_root / "Main Show" / "Season 02"
    ns_dir.mkdir(parents=True, exist_ok=True)
    ns_local = ns_dir / "S02E01.mkv"
    ns_local.write_text("video")
    (ns_dir / "S02E01.en.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n")
    episodes_by_series[2].append({
        "id": 3001, "seriesId": 2, "seasonNumber": 2, "episodeNumber": 1,
        "episodeFileId": 3001, "monitored": True,
    })
    files_by_series[2].append({
        "id": 3001, "path": "/data/tv/Main Show/Season 02/S02E01.mkv",
        "dateAdded": "2026-10-14T10:00:00Z",
    })
    ns_item, _ = store.upsert_detection(
        source="sonarr", kind="episode", arr_item_id=3001, arr_parent_id=2, arr_file_id=3001,
        media_path=str(ns_local), project_name="Main Show", episode_name="S02E01",
        title="Main Show", season=2, episode=1, detected_at=T0, grace_seconds=0,
    )
    store.transition(ns_item["id"], "no_source")

    # 2 new episodes
    new_dir = media_root / "Main Show" / "Season 03"
    new_dir.mkdir(parents=True, exist_ok=True)
    for i in (1, 2):
        (new_dir / f"S03E0{i}.mkv").write_text("video")
        episodes_by_series[2].append({
            "id": 4000 + i, "seriesId": 2, "seasonNumber": 3, "episodeNumber": i,
            "episodeFileId": 4000 + i, "monitored": True,
        })
        files_by_series[2].append({
            "id": 4000 + i, "path": f"/data/tv/Main Show/Season 03/S03E0{i}.mkv",
            "dateAdded": "2026-10-14T11:30:00Z",
        })

    # 20 older backlog episodes (daily quota = 2)
    bl_dir = media_root / "Main Show" / "Season 04"
    bl_dir.mkdir(parents=True, exist_ok=True)
    for i in range(1, 21):
        (bl_dir / f"S04E{i:02d}.mkv").write_text("video")
        episodes_by_series[2].append({
            "id": 5000 + i, "seriesId": 2, "seasonNumber": 4, "episodeNumber": i,
            "episodeFileId": 5000 + i, "monitored": True,
        })
        files_by_series[2].append({
            "id": 5000 + i, "path": f"/data/tv/Main Show/Season 04/S04E{i:02d}.mkv",
            "dateAdded": f"2026-09-{i:02d}T10:00:00Z",
        })

    async def fake_all_series(arr):
        return series_list

    async def fake_episodes(arr, sid):
        return episodes_by_series[sid]

    async def fake_files(arr, sid):
        return files_by_series[sid]

    monkeypatch.setattr(sonarr_api, "get_all_series", fake_all_series)
    monkeypatch.setattr(sonarr_api, "get_episodes", fake_episodes)
    monkeypatch.setattr(sonarr_api, "get_episode_files", fake_files)

    # Track PathResolver instantiations and map UNC paths to tmp_path media_root for existence/scanning
    resolver_inits = 0
    orig_init = PathResolver.__init__
    orig_resolve = PathResolver.resolve

    def spy_init(self, *args, **kwargs):
        nonlocal resolver_inits
        resolver_inits += 1
        return orig_init(self, *args, **kwargs)

    def unc_to_local_resolve(self, remote_path):
        resolved = orig_resolve(self, remote_path)
        if resolved.startswith(unc_prefix + "\\"):
            rel = resolved[len(unc_prefix) + 1:].replace("\\", "/")
            return str(media_root / rel)
        return resolved

    monkeypatch.setattr(PathResolver, "__init__", spy_init)
    monkeypatch.setattr(PathResolver, "resolve", unc_to_local_resolve)

    # Track os.path.exists calls and simulate SMB latency
    loop_thread_id = threading.get_ident()
    event_loop_exists_calls = []
    worker_exists_calls = []
    real_exists = os.path.exists

    def tracking_exists(path):
        p_str = str(path)
        if p_str.startswith(unc_prefix):
            time.sleep(0.005)
            if threading.get_ident() == loop_thread_id:
                event_loop_exists_calls.append(p_str)
            else:
                worker_exists_calls.append(p_str)
            return True
        if threading.get_ident() == loop_thread_id:
            event_loop_exists_calls.append(p_str)
        return real_exists(path)

    monkeypatch.setattr(os.path, "exists", tracking_exists)

    watcher = ArrWatcher(
        store,
        clock=lambda: T0,
        config_provider=lambda: {
            "sonarr_enabled": True,
            "sonarr_url": "http://sonarr",
            "sonarr_api_key": "key",
            "radarr_enabled": False,
            "autopilot_enabled_at": iso_utc(enabled_at),
            "autopilot_backlog_mode": "newest",
            "autopilot_backlog_daily_limit": 2,
            "arr_path_mappings": [{"remote": "/data/tv", "local": unc_prefix}],
        },
    )

    summary, max_lag_ms = await _measure_max_loop_lag_ms(watcher.reconcile_once())

    assert summary["sonarr"]["ok"] is True
    assert summary["requeued"] == 1
    assert summary["created"] == 2
    assert summary["backlog"] == 2
    assert resolver_inits == 1, f"Expected 1 pass-scoped PathResolver, got {resolver_inits}"
    assert event_loop_exists_calls == [], (
        f"os.path.exists ran on the event loop thread: {event_loop_exists_calls}"
    )
    # 1 root check (cached across all 5 resolved items) + 5 file checks = 6 UNC stat calls
    # (vs 126 stat calls if all 63 items were resolved with a fresh PathResolver per call)
    assert len(worker_exists_calls) == 6, (
        f"Expected 1 cached root check + 5 deferred file checks, got {len(worker_exists_calls)}: {worker_exists_calls}"
    )
    assert max_lag_ms < stall_limit_ms(40.0), f"UNC-mapped reconcile_once stalled event loop by {max_lag_ms:.2f} ms"


# ---------------------------------------------------------------------------
# 6. AutopilotService.on_event Media Refresh Offloading
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["done", "foreign_repaired"])
@pytest.mark.timing
async def test_autopilot_service_on_event_offloads_refresh_plex(tmp_path, monkeypatch, kind):
    from unittest.mock import MagicMock
    from services.autopilot.service import AutopilotService

    loop_thread_id = threading.get_ident()
    refresh_threads = []
    refresh_paths = []

    def slow_refresh(path):
        refresh_threads.append(threading.get_ident())
        refresh_paths.append(path)
        time.sleep(0.12)

    store = AutopilotStore(tmp_path / "ap.db", clock=lambda: T0)
    try:
        svc = AutopilotService(
            store=store,
            watcher=MagicMock(),
            pipeline=MagicMock(),
            notifier=MagicMock(),
            clock=lambda: T0,
            runner_provider=lambda: MagicMock(),
        )
        monkeypatch.setattr(svc, "_refresh_plex", slow_refresh)
        monkeypatch.setattr(svc, "_forget", lambda path: None)

        item = {"id": "it-1", "media_path": "/media/tv/Show/S01/ep.mkv"}
        kwargs = (
            {"outputs": ["/media/tv/Show/S01/ep.el.srt"]}
            if kind == "done"
            else {"paths": ["/media/tv/Show/S01/ep.el.srt"]}
        )
        _, max_lag_ms = await _measure_max_loop_lag_ms(svc.on_event(kind, item, **kwargs))

        assert [p.replace("\\", "/") for p in refresh_paths] == ["/media/tv/Show/S01"]
        assert refresh_threads and all(tid != loop_thread_id for tid in refresh_threads)
        assert max_lag_ms < stall_limit_ms(30.0), f"on_event({kind!r}) stalled event loop by {max_lag_ms:.2f} ms"
    finally:
        store.close()

