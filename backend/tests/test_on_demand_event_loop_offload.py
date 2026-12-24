"""Regression and event-loop heartbeat tests for on-demand subtitle handler offloading.

Verifies that ``services/on_demand.py`` and ``routers/on_demand.py`` offload
synchronous filesystem, NAS path resolution, metadata, queue, and SQLite calls
to worker threads so the FastAPI asyncio event loop stays responsive during
on-demand lookups, season requests, timing shifts, and translate-missing runs.
"""

import ast
import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from integrations import embedded_subs, path_resolver
from routers import on_demand as on_demand_router
from services import on_demand
import services.queue_service as queue_service
from utils import paths, storage
from utils.translation_queue import TranslationQueue
from speed import stall_limit_ms

BACKEND_ROOT = Path(__file__).resolve().parent.parent

SAMPLE_SRT = """1
00:00:01,000 --> 00:00:04,000
Hello, Mark.
"""


# ---------------------------------------------------------------------------
# 1. AST Regression Checks
# ---------------------------------------------------------------------------

def _iter_async_body_calls(async_fn: ast.AsyncFunctionDef):
    """Yield all ast.Call nodes executed directly in ``async_fn`` (skipping nested defs)."""
    stack = list(async_fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Call):
            yield node
        stack.extend(ast.iter_child_nodes(node))


_FORBIDDEN_SERVICE_NAMES = frozenset({
    "TranslationQueue",
    "_build_render_snapshot",
    "_live_state",
    "_origin",
    "enqueue_translation",
    "translation_options_for",
    "render",
})

_FORBIDDEN_STORAGE_ATTRS = frozenset({
    "load_global_config",
    "load_episode_metadata",
    "load_project_metadata",
    "original_subtitle_exists",
    "list_projects",
    "save_episode_metadata",
    "save_project_metadata",
})

_FORBIDDEN_STORE_ATTRS = frozenset({
    "create",
    "get",
    "list_recent",
    "mark_cancelled",
})

_FORBIDDEN_ROUTER_ON_DEMAND_ATTRS = frozenset({
    "capabilities",
    "list_requests",
    "get_request",
    "cancel_request",
})


def _is_forbidden_service_call(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name) and func.id in _FORBIDDEN_SERVICE_NAMES:
        return f"{func.id}()"
    if isinstance(func, ast.Attribute):
        if isinstance(func.value, ast.Name) and func.value.id == "storage" and func.attr in _FORBIDDEN_STORAGE_ATTRS:
            return f"storage.{func.attr}()"
        if isinstance(func.value, ast.Name) and func.value.id == "on_demand_store" and func.attr in _FORBIDDEN_STORE_ATTRS:
            return f"on_demand_store.{func.attr}()"
        if (
            isinstance(func.value, ast.Attribute)
            and func.value.attr == "resolver"
            and func.attr == "resolve"
        ):
            return "resolver.resolve()"
    return None


def _is_forbidden_router_call(call: ast.Call) -> str | None:
    func = call.func
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "on_demand"
        and func.attr in _FORBIDDEN_ROUTER_ON_DEMAND_ATTRS
    ):
        return f"on_demand.{func.attr}()"
    return None


def test_no_direct_blocking_calls_in_on_demand_service_async_functions():
    rel_path = "services/on_demand.py"
    source = (BACKEND_ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel_path)

    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            for call in _iter_async_body_calls(node):
                reason = _is_forbidden_service_call(call)
                if reason:
                    violations.append(f"{rel_path}:{node.name} line {call.lineno}: {reason}")

    assert not violations, "Direct blocking calls found in async def functions:\n" + "\n".join(violations)


def test_no_direct_blocking_calls_in_on_demand_router_async_routes():
    rel_path = "routers/on_demand.py"
    source = (BACKEND_ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel_path)

    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            for call in _iter_async_body_calls(node):
                reason = _is_forbidden_router_call(call)
                if reason:
                    violations.append(f"{rel_path}:{node.name} line {call.lineno}: {reason}")

    assert not violations, "Direct blocking calls found in async router handlers:\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# Heartbeat & Fixture Helpers
# ---------------------------------------------------------------------------

async def _measure_max_loop_lag_ms(coro, interval: float = 0.01) -> tuple[object, float]:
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


def _setup_series_env(
    tmp_path,
    monkeypatch,
    *,
    show_name: str = "LagShow",
    episode_count: int = 12,
    target_count: int = 6,
):
    db = paths.DB_FILE
    monkeypatch.setattr(queue_service, "TranslationQueue", lambda *a, **k: TranslationQueue(db))
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)

    media_root = tmp_path / "media"
    season = media_root / show_name / "Season 01"
    season.mkdir(parents=True)

    storage.save_global_config({
        "sonarr_enabled": True, "sonarr_api_key": "k", "sonarr_url": "http://sonarr",
        "radarr_enabled": True, "radarr_api_key": "k", "radarr_url": "http://radarr",
        "default_target_language": "Greek",
        "arr_source_language": "en",
        "embedded_extraction_enabled": False,
        "on_demand_max_episodes": 50,
        "arr_path_mappings": [{"remote": "/remote", "local": str(media_root)}],
    })

    episodes = []
    files = []
    for n in range(1, episode_count + 1):
        stem = f"{show_name}.S01E{n:02d}"
        (season / f"{stem}.mkv").write_bytes(b"\x1aE\xdf\xa3")
        if n <= target_count:
            (season / f"{stem}.el.srt").write_text(SAMPLE_SRT, encoding="utf-8")
        else:
            (season / f"{stem}.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")
        episodes.append({
            "id": 1000 + n, "seriesId": 7, "seasonNumber": 1, "episodeNumber": n,
            "title": f"Episode {n}", "hasFile": True, "episodeFileId": 2000 + n,
        })
        files.append({"id": 2000 + n, "path": f"/remote/{show_name}/Season 01/{stem}.mkv"})

    series = {
        "id": 7, "title": show_name, "year": 2025, "tvdbId": 77777,
        "path": f"/remote/{show_name}", "seriesType": "standard",
    }
    monkeypatch.setattr("integrations.sonarr.find_series_by_tvdb", AsyncMock(return_value=series))
    monkeypatch.setattr("integrations.sonarr.get_series", AsyncMock(return_value=series))
    for target in ("integrations.sonarr", "integrations.media_sync_engine"):
        monkeypatch.setattr(f"{target}.get_episodes", AsyncMock(return_value=episodes))
        monkeypatch.setattr(f"{target}.get_episode_files", AsyncMock(return_value=files))

    monkeypatch.setattr("utils.media_probe_cache.get", lambda *a, **k: [])
    monkeypatch.setattr("utils.media_probe_cache.put", lambda *a, **k: None)
    monkeypatch.setattr(
        embedded_subs, "resolve_tools",
        lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"),
    )
    return season


# ---------------------------------------------------------------------------
# 2. Event-Loop Responsiveness Under Simulated Blocking I/O
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.timing
async def test_lookup_keeps_event_loop_responsive_under_blocking_io(tmp_path, monkeypatch):
    _setup_series_env(tmp_path, monkeypatch, show_name="LookupShow", episode_count=16, target_count=8)
    storage.create_project("LookupShow", {"show_name": "LookupShow", "target_language": "Greek"})

    orig_cfg = storage.load_global_config
    orig_snapshot = on_demand._build_render_snapshot
    orig_live = on_demand._live_state
    orig_resolve = path_resolver.PathResolver.resolve
    orig_load_ep = storage.load_episode_metadata
    orig_origin = on_demand._origin

    def slow_cfg():
        time.sleep(0.10)
        return orig_cfg()

    def slow_snapshot(*a, **k):
        time.sleep(0.10)
        return orig_snapshot(*a, **k)

    def slow_live(*a, **k):
        time.sleep(0.015)
        return orig_live(*a, **k)

    def slow_resolve(self, p):
        time.sleep(0.02)
        return orig_resolve(self, p)

    def slow_load_ep(proj, ep):
        time.sleep(0.015)
        if ep == "S01E01":
            raise ValueError("corrupt metadata")
        return orig_load_ep(proj, ep)

    def slow_origin(*a, **k):
        time.sleep(0.02)
        return orig_origin(*a, **k)

    monkeypatch.setattr(storage, "load_global_config", slow_cfg)
    monkeypatch.setattr(on_demand, "_build_render_snapshot", slow_snapshot)
    monkeypatch.setattr(on_demand, "_live_state", slow_live)
    monkeypatch.setattr(path_resolver.PathResolver, "resolve", slow_resolve)
    monkeypatch.setattr(storage, "load_episode_metadata", slow_load_ep)
    monkeypatch.setattr(on_demand, "_origin", slow_origin)

    result, max_lag_ms = await _measure_max_loop_lag_ms(
        on_demand.lookup(on_demand.MediaQuery(media_type="series", tvdb_id=77777, season=1)),
        interval=0.01,
    )

    assert len(result["episodes"]) == 16
    assert result["summary"]["available"] == 8
    assert result["summary"]["requestable"] == 8
    ep1 = next(e for e in result["episodes"] if e["episode_name"] == "S01E01")
    assert ep1["state"] == "available"
    assert ep1["origin"] == "other"
    assert max_lag_ms < stall_limit_ms(50.0), f"lookup stalled event loop by {max_lag_ms:.2f} ms"


@pytest.mark.asyncio
@pytest.mark.timing
async def test_create_request_keeps_event_loop_responsive_under_blocking_io(tmp_path, monkeypatch):
    from integrations.media_sync_engine import MediaSyncEngine

    _setup_series_env(tmp_path, monkeypatch, show_name="CreateShow", episode_count=8, target_count=0)
    monkeypatch.setattr(MediaSyncEngine, "_create_alt_formats", lambda *a, **k: False)

    orig_cfg = storage.load_global_config
    orig_enqueue = queue_service.enqueue_translation
    orig_create = on_demand.on_demand_store.create
    orig_render = on_demand.render

    def slow_cfg():
        time.sleep(0.10)
        return orig_cfg()

    def slow_enqueue(*a, **k):
        time.sleep(0.04)
        return orig_enqueue(*a, **k)

    def slow_create(*a, **k):
        time.sleep(0.10)
        return orig_create(*a, **k)

    def slow_render(*a, **k):
        time.sleep(0.10)
        return orig_render(*a, **k)

    monkeypatch.setattr(storage, "load_global_config", slow_cfg)
    monkeypatch.setattr(queue_service, "enqueue_translation", slow_enqueue)
    monkeypatch.setattr(on_demand.on_demand_store, "create", slow_create)
    monkeypatch.setattr(on_demand, "render", slow_render)

    result, max_lag_ms = await _measure_max_loop_lag_ms(
        on_demand.create_request(
            on_demand.MediaQuery(media_type="series", tvdb_id=77777, season=1),
            requested_by="tester",
        ),
        interval=0.01,
    )

    assert len(result["episodes"]) == 8
    assert all(e["state"] == "queued" for e in result["episodes"])
    assert max_lag_ms < stall_limit_ms(50.0), f"create_request stalled event loop by {max_lag_ms:.2f} ms"


@pytest.mark.asyncio
@pytest.mark.timing
async def test_shift_subtitles_offloads_blocking_io_and_propagates_on_demand_error(tmp_path, monkeypatch):
    season = _setup_series_env(tmp_path, monkeypatch, show_name="ShiftShow", episode_count=1, target_count=1)
    # Remove the video file to also verify OnDemandError propagation from the worker thread.
    (season / "ShiftShow.S01E01.mkv").unlink()

    orig_cfg = storage.load_global_config
    orig_resolve = path_resolver.PathResolver.resolve

    def slow_cfg():
        time.sleep(0.10)
        return orig_cfg()

    def slow_resolve(self, p):
        time.sleep(0.10)
        return orig_resolve(self, p)

    monkeypatch.setattr(storage, "load_global_config", slow_cfg)
    monkeypatch.setattr(path_resolver.PathResolver, "resolve", slow_resolve)

    async def _run_expecting_error():
        with pytest.raises(on_demand.OnDemandError) as exc:
            await on_demand.shift_subtitles(
                on_demand.MediaQuery(media_type="series", tvdb_id=77777, season=1, episodes=[1]),
                offset_ms=500,
            )
        return exc.value

    err, max_lag_ms = await _measure_max_loop_lag_ms(_run_expecting_error(), interval=0.01)

    assert err.status_code == 503
    assert err.code == "media_unreachable"
    assert max_lag_ms < stall_limit_ms(50.0), f"shift_subtitles stalled event loop by {max_lag_ms:.2f} ms"


@pytest.mark.asyncio
@pytest.mark.timing
async def test_translate_missing_keeps_event_loop_responsive_under_blocking_io(tmp_path, monkeypatch):
    from integrations.media_sync_engine import MediaSyncEngine

    _setup_series_env(tmp_path, monkeypatch, show_name="TranslateShow", episode_count=4, target_count=0)
    monkeypatch.setattr(MediaSyncEngine, "_create_alt_formats", lambda *a, **k: False)
    storage.create_project("TranslateShow", {
        "show_name": "TranslateShow",
        "target_language": "Greek",
        "arr_source": True,
        "arr_media_type": "series",
        "arr_sonarr_id": 7,
    })

    orig_cfg = storage.load_global_config
    orig_opts = queue_service.translation_options_for
    orig_enqueue = queue_service.enqueue_translation

    def slow_cfg():
        time.sleep(0.10)
        return orig_cfg()

    def slow_opts(*a, **k):
        time.sleep(0.10)
        return orig_opts(*a, **k)

    def slow_enqueue(*a, **k):
        time.sleep(0.04)
        return orig_enqueue(*a, **k)

    monkeypatch.setattr(storage, "load_global_config", slow_cfg)
    monkeypatch.setattr(queue_service, "translation_options_for", slow_opts)
    monkeypatch.setattr(queue_service, "enqueue_translation", slow_enqueue)

    report, max_lag_ms = await _measure_max_loop_lag_ms(
        on_demand.translate_missing("TranslateShow"),
        interval=0.01,
    )

    assert report["status"] == "success"
    assert report["queued_for_translation"] == 4
    assert max_lag_ms < stall_limit_ms(50.0), f"translate_missing stalled event loop by {max_lag_ms:.2f} ms"


@pytest.mark.asyncio
@pytest.mark.timing
async def test_on_demand_status_route_offloads_capabilities(monkeypatch):
    def slow_capabilities():
        time.sleep(0.12)
        return {"sonarr": True, "radarr": False}

    monkeypatch.setattr(on_demand, "capabilities", slow_capabilities)

    payload, max_lag_ms = await _measure_max_loop_lag_ms(
        on_demand_router.on_demand_status(),
        interval=0.01,
    )

    assert payload == {"sonarr": True, "radarr": False}
    assert max_lag_ms < stall_limit_ms(50.0), f"on_demand_status stalled event loop by {max_lag_ms:.2f} ms"
