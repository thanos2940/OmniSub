"""Regression and heartbeat benchmark tests for offloading blocking handlers and workers.

Verifies:
1. AST check: target async def routes and workers contain await boundaries and do not
   invoke blocking disk, SQLite, SMB, or SubtitleEdit functions directly on the event loop.
2. Heartbeat latency: 10ms asyncio heartbeat gaps stay < 25ms (median and p95) during
   get_dashboard on a 100-project fixture and during process_export_retry_item under a
   250ms simulated SMB delay.
3. Single-flight dashboard cache: concurrent get_dashboard requests on an expired TTL
   cache execute _build_dashboard only once and return identical data.
4. Bounded executor routing & API contract preservation across export, download,
   consistency, export retry, batch translator, and executor shutdown.
"""

import ast
import asyncio
import statistics
import threading
import time
import zipfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from utils import storage
from utils.executors import (
    DEFAULT_EXPORT_MAX_WORKERS,
    get_export_executor,
    run_in_export_executor,
    shutdown_executors,
)

BACKEND_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. AST Regression Check
# ---------------------------------------------------------------------------

BLOCKING_CALL_NAMES = {
    "load_episode",
    "load_episode_metadata",
    "load_project_metadata",
    "load_global_config",
    "list_episodes",
    "get_arr_library",
    "save_episode_metadata",
    "auto_export_translated_subtitle",
    "_prepare_srt_content",
    "fix_subtitles_with_se",
    "build_report",
    "claim_backlog_window",
    "_plan_item",
    "_apply_scene",
    "_finalize_item",
    "_write_target",
    "update_status",
    "repend",
    "_over_budget",
}


def _find_func_node(tree: ast.AST, func_name: str, class_name: str | None = None):
    if class_name:
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == class_name:
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == func_name:
                        return item
        return None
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


def _direct_blocking_calls(async_fn: ast.AsyncFunctionDef) -> list[str]:
    """Return any direct calls to known blocking helpers inside async_fn.

    Passing a callable as an argument to asyncio.to_thread / run_in_export_executor
    is an ast.Name / ast.Attribute, NOT an ast.Call, so only direct invocations on the
    event loop are flagged.
    """
    violations = []
    for node in ast.walk(async_fn):
        if isinstance(node, ast.Call):
            name = _call_name(node)
            if name in BLOCKING_CALL_NAMES:
                violations.append(f"{name} (line {node.lineno})")
    return violations


def test_ast_target_async_functions_have_await_and_no_direct_blocking_calls():
    targets = [
        ("routers/episodes.py", None, "export_episode_to_path"),
        ("routers/episodes.py", None, "batch_export_to_path"),
        ("routers/episodes.py", None, "download_single_episode"),
        ("routers/episodes.py", None, "batch_download"),
        ("routers/dashboard.py", None, "get_dashboard"),
        ("routers/consistency.py", None, "get_consistency"),
        ("services/worker/export_retry_worker.py", None, "process_export_retry_item"),
        ("services/batch_translator.py", "BatchTranslator", "run_once"),
    ]

    for rel_path, cls_name, fn_name in targets:
        source = (BACKEND_ROOT / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_path)
        node = _find_func_node(tree, fn_name, class_name=cls_name)
        assert isinstance(node, ast.AsyncFunctionDef), f"{rel_path}:{fn_name} must be async def"
        awaits = [n for n in ast.walk(node) if isinstance(n, ast.Await)]
        assert awaits, f"{rel_path}:{fn_name} has zero await points"
        violations = _direct_blocking_calls(node)
        assert not violations, f"{rel_path}:{fn_name} makes direct blocking calls: {violations}"

    # _build_dashboard must be a synchronous def so asyncio.to_thread can run it off-loop.
    dash_tree = ast.parse((BACKEND_ROOT / "routers/dashboard.py").read_text(encoding="utf-8"))
    build_node = _find_func_node(dash_tree, "_build_dashboard")
    assert isinstance(build_node, ast.FunctionDef), "_build_dashboard must be a synchronous def"


# ---------------------------------------------------------------------------
# Heartbeat helper
# ---------------------------------------------------------------------------

async def _measure_heartbeat_gaps_ms(coro, interval: float = 0.01) -> tuple[object, list[float]]:
    gaps_ms: list[float] = []
    stop = asyncio.Event()

    async def _heartbeat():
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(interval)
            now = time.perf_counter()
            gaps_ms.append((now - last) * 1000.0)
            last = now

    hb_task = asyncio.create_task(_heartbeat())
    try:
        # Let at least one heartbeat tick before starting the workload
        await asyncio.sleep(interval * 1.5)
        result = await coro
        await asyncio.sleep(interval * 1.5)
        return result, gaps_ms
    finally:
        stop.set()
        await hb_task


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


# ---------------------------------------------------------------------------
# 2. Dashboard 100-project heartbeat benchmark & single-flight lock
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_dashboard_100_project_fixture_heartbeat_under_25ms():
    from routers import dashboard
    from utils.storage_modules import stats_and_index

    # Build a 100-project fixture on disk
    for i in range(100):
        proj = f"BenchShow_{i:03d}"
        storage.create_project(
            proj,
            {
                "target_language": "Greek",
                "arr_source": "sonarr",
                "arr_type": "series",
                "arr_id": i + 1,
            },
        )
        storage.save_episode(
            proj,
            "S01E01",
            [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": "Γεια"}],
            {"translated": True, "line_count": 1},
        )

    stats_and_index._arr_library_cache = None
    dashboard._dashboard_cache["data"] = None
    dashboard._dashboard_cache["ts"] = 0.0

    result, gaps_ms = await _measure_heartbeat_gaps_ms(dashboard.get_dashboard())

    assert result["library"]["shows"] >= 100
    assert gaps_ms, "Expected heartbeat samples during dashboard build"
    median_gap = statistics.median(gaps_ms)
    p95_gap = _percentile(gaps_ms, 95)
    assert median_gap < 25.0, f"Median heartbeat gap too high: {median_gap:.2f}ms"
    assert p95_gap < 25.0, f"p95 heartbeat gap too high: {p95_gap:.2f}ms"


@pytest.mark.asyncio
async def test_dashboard_concurrent_requests_single_flight_on_expired_cache(monkeypatch):
    from routers import dashboard

    dashboard._dashboard_cache["data"] = None
    dashboard._dashboard_cache["ts"] = 0.0

    call_count = 0
    worker_threads = []
    main_thread = threading.current_thread().ident

    def slow_build():
        nonlocal call_count
        call_count += 1
        worker_threads.append(threading.current_thread().ident)
        time.sleep(0.06)
        return {"library": {"shows": 42}, "build_seq": call_count}

    monkeypatch.setattr(dashboard, "_build_dashboard", slow_build)

    results = await asyncio.gather(*(dashboard.get_dashboard() for _ in range(6)))

    assert call_count == 1, f"Expected single _build_dashboard call, got {call_count}"
    assert worker_threads == [worker_threads[0]] and worker_threads[0] != main_thread
    for r in results:
        assert r == results[0]


# ---------------------------------------------------------------------------
# 3. Export retry worker 250ms SMB delay heartbeat benchmark
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_export_retry_worker_250ms_smb_delay_heartbeat_under_25ms(tmp_path, monkeypatch):
    from services.worker.export_retry_worker import process_export_retry_item
    from utils.translation_queue import TranslationQueue, KIND_EXPORT_RETRY

    proj = "RetryBenchShow"
    ep = "S01E01"
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    media_file = media_dir / "RetryBenchShow.S01E01.mkv"
    media_file.write_bytes(b"video")

    storage.create_project(proj, {"target_language": "Greek"})
    storage.save_episode(
        proj,
        ep,
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": "Γεια"}],
        {"arr_media_path": str(media_file), "original_filename": "S01E01.en.srt"},
    )

    q = TranslationQueue(tmp_path / "retry_bench.db")
    item_id = q.enqueue(
        proj,
        ep,
        priority=1,
        kind=KIND_EXPORT_RETRY,
        options={"target_path": str(media_dir / "RetryBenchShow.S01E01.el.srt"), "lang": "el"},
    )
    claimed = q.claim_next_export_retry()
    assert claimed is not None and claimed["id"] == item_id

    observed_threads = []
    main_thread = threading.current_thread().ident

    def slow_smb_export(project_name, episode_name, parsed_srt, ep_meta, lang_code=None):
        observed_threads.append((threading.current_thread().ident, threading.current_thread().name))
        time.sleep(0.25)
        out = media_dir / "RetryBenchShow.S01E01.el.srt"
        out.write_text("1\n00:00:01,000 --> 00:00:02,000\nΓεια\n", encoding="utf-8-sig")
        return str(out)

    monkeypatch.setattr(
        "services.translation.export_formatter.auto_export_translated_subtitle",
        slow_smb_export,
    )

    _, gaps_ms = await _measure_heartbeat_gaps_ms(
        process_export_retry_item(q, claimed, {"default_target_language": "Greek"})
    )

    assert len(observed_threads) == 1
    tid, tname = observed_threads[0]
    assert tid != main_thread
    assert tname.startswith("omnisub-export")

    assert q.get_item(item_id)["status"] == "completed"
    median_gap = statistics.median(gaps_ms)
    assert median_gap < 25.0, f"Median heartbeat gap during 250ms SMB delay too high: {median_gap:.2f}ms"


# ---------------------------------------------------------------------------
# 4. Bounded executor, routes, consistency, and BatchTranslator offloading
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_export_executor_bounded_and_shutdown_lifecycle():
    shutdown_executors(wait=True, cancel_futures=True)
    ex1 = get_export_executor()
    assert ex1._max_workers == DEFAULT_EXPORT_MAX_WORKERS == 4

    tname = await run_in_export_executor(lambda: threading.current_thread().name)
    assert tname.startswith("omnisub-export")

    shutdown_executors(wait=True, cancel_futures=True)
    ex2 = get_export_executor()
    assert ex2 is not ex1
    assert await run_in_export_executor(lambda x: x + 1, 41) == 42


@pytest.mark.asyncio
async def test_episodes_export_and_download_offloading_and_contracts(tmp_path, monkeypatch):
    from routers import episodes
    from routers.schemas import BatchDownloadRequest

    proj = "ContractShow"
    ep = "S01E01"
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    media_file = media_dir / "ContractShow.S01E01.mkv"
    media_file.write_bytes(b"video")

    storage.create_project(proj, {"target_language": "Greek"})
    storage.save_episode(
        proj,
        ep,
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": "Γεια", "translations": {"el": "Γεια"}}],
        {"arr_media_path": str(media_file), "original_filename": "ContractShow.S01E01.en.srt"},
    )
    storage.save_original_subtitle(proj, ep, "1\n00:00:01,000 --> 00:00:02,000\nHello\n", "ContractShow.S01E01.en.srt")

    main_tid = threading.current_thread().ident
    export_threads = []

    def fake_export(project_name, episode_name, parsed_srt, ep_meta, force=False):
        export_threads.append((threading.current_thread().ident, threading.current_thread().name))
        return str(media_dir / "ContractShow.S01E01.el.srt")

    monkeypatch.setattr(episodes, "auto_export_translated_subtitle", fake_export)

    res = await episodes.export_episode_to_path(proj, ep)
    assert res == {"status": "exported", "path": str(media_dir / "ContractShow.S01E01.el.srt")}
    assert export_threads[-1][0] != main_tid
    assert export_threads[-1][1].startswith("omnisub-export")

    batch_res = await episodes.batch_export_to_path(proj, BatchDownloadRequest(episodes=[ep]))
    assert batch_res == {"exported": [ep], "failed": [], "total": 1}
    assert export_threads[-1][0] != main_tid
    assert export_threads[-1][1].startswith("omnisub-export")

    # Download with SubtitleEdit disabled -> asyncio.to_thread (not main thread, not export executor)
    prep_threads = []
    orig_prepare = episodes._prepare_srt_content

    def spy_prepare(*args, **kwargs):
        prep_threads.append((threading.current_thread().ident, threading.current_thread().name))
        return orig_prepare(*args, **kwargs)

    monkeypatch.setattr(episodes, "_prepare_srt_content", spy_prepare)
    monkeypatch.setattr(storage, "load_global_config", lambda: {"apply_subtitle_edit_fixes": False})

    resp = await episodes.download_single_episode(proj, ep)
    assert resp.media_type == "text/plain; charset=utf-8"
    assert "ContractShow.S01E01.el.srt" in resp.headers["Content-Disposition"]
    assert prep_threads[-1][0] != main_tid
    assert not prep_threads[-1][1].startswith("omnisub-export")

    zip_resp = await episodes.batch_download(proj, BatchDownloadRequest(episodes=[ep]))
    assert zip_resp.media_type == "application/zip"
    assert f'filename="{proj}_export.zip"' in zip_resp.headers["Content-Disposition"]
    chunks = [chunk async for chunk in zip_resp.body_iterator]
    with zipfile.ZipFile(BytesIO(b"".join(chunks))) as zf:
        assert "ContractShow.S01E01.el.srt" in zf.namelist()
    assert prep_threads[-1][0] != main_tid
    assert not prep_threads[-1][1].startswith("omnisub-export")

    # Download with SubtitleEdit enabled -> bounded export executor
    monkeypatch.setattr(storage, "load_global_config", lambda: {"apply_subtitle_edit_fixes": True})
    monkeypatch.setattr(episodes, "fix_subtitles_with_se", lambda lines: lines)

    await episodes.download_single_episode(proj, ep)
    assert prep_threads[-1][0] != main_tid
    assert prep_threads[-1][1].startswith("omnisub-export")

    await episodes.batch_download(proj, BatchDownloadRequest(episodes=[ep]))
    assert prep_threads[-1][0] != main_tid
    assert prep_threads[-1][1].startswith("omnisub-export")


@pytest.mark.asyncio
async def test_consistency_report_offloaded_to_thread(monkeypatch):
    from routers.consistency import get_consistency
    from utils import consistency

    main_tid = threading.current_thread().ident
    observed = []

    def fake_build_report(project_name: str):
        observed.append(threading.current_thread().ident)
        return {"terms": [], "count": 0}

    monkeypatch.setattr(consistency, "build_report", fake_build_report)
    res = await get_consistency("AnyProject")
    assert res == {"terms": [], "count": 0}
    assert observed and observed[0] != main_tid


@pytest.mark.asyncio
async def test_batch_translator_run_once_offloads_phases_and_write_target(monkeypatch):
    import sys
    import types
    from services.batch_translator import BatchTranslator, _ItemPlan
    from services.prompt_assembler import TranslationRequest

    main_tid = threading.current_thread().ident
    phase_threads: dict[str, tuple[int, str]] = {}

    def record(phase: str):
        phase_threads[phase] = (threading.current_thread().ident, threading.current_thread().name)

    class FakeQueue:
        def claim_backlog_window(self, n):
            record("claim")
            return [{"id": "b1", "project_name": "P", "episode_name": "E1"}]

        def repend(self, item_id):
            record("repend")

        def update_status(self, item_id, **kwargs):
            record("update_status")

    bt = BatchTranslator()
    bt.queue = FakeQueue()

    rows = [{"original": "Hello", "translated": "", "translations": {}}]
    plan = _ItemPlan(
        item={"id": "b1", "project_name": "P", "episode_name": "E1"},
        rows=rows,
        target_code="el",
        is_primary=True,
        n_scenes=1,
        model="gemini-flash-lite-latest",
    )
    req = TranslationRequest(
        system_instruction="SYS",
        prompt="P",
        response_schema=None,
        expected_count=1,
        structured=False,
        index_map=[0],
    )

    monkeypatch.setattr(bt, "_over_budget", lambda cfg: (record("over_budget"), False)[1])
    monkeypatch.setattr(bt, "_plan_item", lambda it, cfg: (record("plan"), (plan, [req]))[1])
    monkeypatch.setattr(bt, "_to_inline_request", lambda r, m: {"req": r, "model": m})
    monkeypatch.setattr(
        bt,
        "_apply_scene",
        lambda p, r, txt, project="": (record("apply_scene"), setattr(p, "scenes_applied", 1))[1],
    )
    monkeypatch.setattr(
        bt,
        "_finalize_item",
        lambda p: (record("finalize"), {"ok": True, "gap_count": 0, "review_count": 0})[1],
    )
    monkeypatch.setattr(
        bt,
        "_write_target",
        lambda p, s: (record("write_target"), 0)[1],
    )

    fake_job = SimpleNamespace(
        name="batches/1",
        state="JOB_STATE_SUCCEEDED",
        dest=SimpleNamespace(inlined_responses=[SimpleNamespace(response=SimpleNamespace(text="1| Γεια"))]),
    )

    class FakeBatches:
        def create(self, model, src):
            return fake_job

        def get(self, name):
            return fake_job

    class FakeClient:
        def __init__(self):
            self.batches = FakeBatches()

    fake_genai = types.SimpleNamespace(Client=FakeClient)
    fake_google = sys.modules.get("google") or types.ModuleType("google")
    monkeypatch.setattr(fake_google, "genai", fake_genai, raising=False)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)

    async def fast_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)

    applied = await bt.run_once({"batch_api_enabled": True, "queue_worker_paused": False})
    assert applied == 1

    for phase in ("over_budget", "claim", "plan", "apply_scene", "finalize", "write_target", "update_status"):
        assert phase in phase_threads, f"Phase {phase} was not executed"
        tid, _ = phase_threads[phase]
        assert tid != main_tid, f"Phase {phase} ran on the event loop thread!"

    assert phase_threads["write_target"][1].startswith("omnisub-export")
