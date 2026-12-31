"""Regression and event-loop heartbeat tests for embedded and integrations router offloading.

Verifies that ``routers/embedded.py`` and ``routers/integrations.py`` offload
synchronous NAS stat checks, DNS lookups, config reads, metadata writes, and
SQLite queue commits to worker threads so the FastAPI asyncio event loop stays
responsive under slow I/O.
"""

import ast
import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from integrations import embedded_subs
from integrations.embedded_subs import SubtitleTrack
from main import app
from routers import embedded as embedded_router
from routers import integrations as integrations_router
from routers.schemas import ArrTestRequest, ExtractEmbeddedRequest
from services import embedded_extractor
import services.queue_service as queue_service
from speed import stall_limit_ms
from utils import media_roots, storage
from utils.translation_queue import TranslationQueue

BACKEND_ROOT = Path(__file__).resolve().parent.parent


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


_FORBIDDEN_DIRECT_NAMES = frozenset({
    "validate_runtime_path_in_roots",
    "runtime_roots",
    "enqueue_translation",
    "validate_outbound_url",
    "_resolve_test_target",
    "_verify_webhook_token",
    "_autopilot_enabled",
})

_FORBIDDEN_STORAGE_ATTRS = frozenset({
    "load_global_config",
    "load_project_metadata",
    "save_project_metadata",
})

_FORBIDDEN_ATTR_NAMES = frozenset({
    "update_project_priority",
})


def _is_forbidden_async_call(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name) and func.id in _FORBIDDEN_DIRECT_NAMES:
        return f"{func.id}()"
    if isinstance(func, ast.Attribute):
        if (
            isinstance(func.value, ast.Name)
            and func.value.id == "storage"
            and func.attr in _FORBIDDEN_STORAGE_ATTRS
        ):
            return f"storage.{func.attr}()"
        if func.attr in _FORBIDDEN_ATTR_NAMES:
            return f"{func.attr}()"
    return None


def _find_blocking_calls_in_source(source: str, filename: str) -> list[str]:
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            for call in _iter_async_body_calls(node):
                reason = _is_forbidden_async_call(call)
                if reason:
                    violations.append(f"{filename}:{node.name} line {call.lineno}: {reason}")
    return violations


@pytest.mark.parametrize("rel_path", ["routers/embedded.py", "routers/integrations.py"])
def test_no_direct_blocking_calls_in_router_async_functions(rel_path: str):
    source = (BACKEND_ROOT / rel_path).read_text(encoding="utf-8")
    violations = _find_blocking_calls_in_source(source, rel_path)
    assert not violations, "Direct blocking calls found in async def functions:\n" + "\n".join(violations)


@pytest.mark.parametrize(
    ("call_expr", "expected"),
    [
        ("validate_runtime_path_in_roots(p, roots)", "validate_runtime_path_in_roots()"),
        ("runtime_roots(cfg)", "runtime_roots()"),
        ("enqueue_translation(proj, ep, 1)", "enqueue_translation()"),
        ("validate_outbound_url(url)", "validate_outbound_url()"),
        ("_resolve_test_target(u, k, su, sk)", "_resolve_test_target()"),
        ("_verify_webhook_token(t, h)", "_verify_webhook_token()"),
        ("_autopilot_enabled()", "_autopilot_enabled()"),
        ("storage.load_global_config()", "storage.load_global_config()"),
        ("storage.load_project_metadata(proj)", "storage.load_project_metadata()"),
        ("storage.save_project_metadata(proj, meta)", "storage.save_project_metadata()"),
        ("get_translation_queue().update_project_priority(proj, 'ignored')", "update_project_priority()"),
    ],
)
def test_ast_guard_detects_direct_blocking_call(call_expr: str, expected: str):
    snippet = f"async def bad_handler():\n    return {call_expr}\n"
    violations = _find_blocking_calls_in_source(snippet, "synthetic.py")
    assert len(violations) == 1
    assert expected in violations[0]

    # Wrapping in asyncio.to_thread must be permitted.
    safe_snippet = (
        "import asyncio\n"
        "async def good_handler():\n"
        "    return await asyncio.to_thread(storage.load_global_config)\n"
    )
    assert _find_blocking_calls_in_source(safe_snippet, "synthetic_safe.py") == []


# ---------------------------------------------------------------------------
# 2. Heartbeat Helpers & Event-Loop Responsiveness Tests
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


@pytest.mark.asyncio
@pytest.mark.timing
async def test_probe_episode_embedded_keeps_event_loop_responsive_under_nas_latency(tmp_path, monkeypatch):
    media_root = tmp_path / "media"
    media_root.mkdir(parents=True)
    media_file = media_root / "LagProbe.S01E01.mkv"
    media_file.write_bytes(b"dummy video container")

    storage.save_global_config({
        "arr_path_mappings": [{"remote": "/remote", "local": str(media_root)}],
        "arr_source_language": "en",
    })
    storage.create_project("LagProbe", {"show_name": "LagProbe", "target_language": "Greek"})
    storage.save_episode(
        "LagProbe",
        "S01E01",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}],
        metadata={"arr_media_path": str(media_file), "original_format": "srt"},
    )

    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="Full Dialogue", frames=500)]
    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: fake_tracks)

    orig_runtime_roots = media_roots.runtime_roots
    orig_validate = media_roots.validate_runtime_path_in_roots

    def slow_runtime_roots(*a, **k):
        time.sleep(0.09)
        return orig_runtime_roots(*a, **k)

    def slow_validate(*a, **k):
        time.sleep(0.09)
        return orig_validate(*a, **k)

    monkeypatch.setattr(media_roots, "runtime_roots", slow_runtime_roots)
    monkeypatch.setattr(media_roots, "validate_runtime_path_in_roots", slow_validate)

    result, max_lag_ms = await _measure_max_loop_lag_ms(
        embedded_router.probe_episode_embedded("LagProbe", "S01E01"),
        interval=0.01,
    )

    assert result["has_media"] is True
    assert result["recommended_stream_index"] == 2
    assert max_lag_ms < stall_limit_ms(25.0), (
        f"probe_episode_embedded stalled event loop by {max_lag_ms:.2f} ms"
    )


@pytest.mark.asyncio
@pytest.mark.timing
async def test_extract_episode_embedded_keeps_event_loop_responsive_under_sqlite_latency(monkeypatch):
    async def fake_extract(**kwargs):
        return {"status": "success", "stream_index": 2}

    enqueued = []

    def slow_enqueue(project_name, episode_name, priority):
        time.sleep(0.09)
        enqueued.append((project_name, episode_name, priority))
        return 1

    monkeypatch.setattr(embedded_extractor, "extract_embedded_for_episode", fake_extract)
    monkeypatch.setattr(queue_service, "enqueue_translation", slow_enqueue)

    req = ExtractEmbeddedRequest(stream_index=2, force=True, migrate_srt=True, auto_translate=True)
    result, max_lag_ms = await _measure_max_loop_lag_ms(
        embedded_router.extract_episode_embedded("LagExtract", "S01E01", req),
        interval=0.01,
    )

    assert result["status"] == "success"
    assert len(enqueued) == 1
    assert max_lag_ms < stall_limit_ms(25.0), (
        f"extract_episode_embedded stalled event loop by {max_lag_ms:.2f} ms"
    )


@pytest.mark.asyncio
@pytest.mark.timing
async def test_sonarr_test_keeps_event_loop_responsive_under_dns_and_config_latency(monkeypatch):
    storage.save_global_config({
        "sonarr_url": "http://127.0.0.1:8989",
        "sonarr_api_key": "test-sonarr-key",
    })

    orig_cfg = storage.load_global_config
    orig_validate_url = integrations_router.validate_outbound_url

    def slow_cfg():
        time.sleep(0.09)
        return orig_cfg()

    def slow_validate_url(*a, **k):
        time.sleep(0.09)
        return orig_validate_url(*a, **k)

    monkeypatch.setattr(storage, "load_global_config", slow_cfg)
    monkeypatch.setattr(integrations_router, "validate_outbound_url", slow_validate_url)
    monkeypatch.setattr(
        integrations_router,
        "sonarr_test_connection",
        AsyncMock(return_value={"connected": True, "version": "4.0.0"}),
    )

    result, max_lag_ms = await _measure_max_loop_lag_ms(
        integrations_router.sonarr_test(ArrTestRequest()),
        interval=0.01,
    )

    assert result["connected"] is True
    assert result["success"] is True
    assert max_lag_ms < stall_limit_ms(25.0), (
        f"sonarr_test stalled event loop by {max_lag_ms:.2f} ms"
    )


@pytest.mark.asyncio
@pytest.mark.timing
async def test_arr_disable_entry_keeps_event_loop_responsive_under_disk_and_sqlite_latency(monkeypatch):
    proj_name = "LagDisableShow"
    storage.create_project(
        proj_name,
        {
            "show_name": proj_name,
            "target_language": "Greek",
            "arr_source": True,
            "arr_disabled": False,
        },
    )

    orig_save_meta = storage.save_project_metadata
    orig_update_priority = TranslationQueue.update_project_priority

    def slow_save_meta(*a, **k):
        time.sleep(0.09)
        return orig_save_meta(*a, **k)

    def slow_update_priority(self, *a, **k):
        time.sleep(0.09)
        return orig_update_priority(self, *a, **k)

    monkeypatch.setattr(storage, "save_project_metadata", slow_save_meta)
    monkeypatch.setattr(TranslationQueue, "update_project_priority", slow_update_priority)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Warm up lazy middleware stack before measuring event-loop lag.
        warm = await client.get("/api/health")
        assert warm.status_code == 200

        resp, max_lag_ms = await _measure_max_loop_lag_ms(
            client.post(f"/integrations/arr/library/{proj_name}/disable"),
            interval=0.01,
        )

    assert resp.status_code == 200
    assert resp.json() == {"status": "disabled", "project": proj_name}
    assert max_lag_ms < stall_limit_ms(25.0), (
        f"arr_disable_entry stalled event loop by {max_lag_ms:.2f} ms"
    )
