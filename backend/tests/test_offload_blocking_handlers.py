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
import os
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
from speed import stall_limit_ms

BACKEND_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. AST Regression Check
# ---------------------------------------------------------------------------

BLOCKING_CALL_NAMES = {
    "load_episode",
    "load_episode_metadata",
    "load_project_metadata",
    "load_resolved_project_metadata",
    "load_global_config",
    "list_episodes",
    "list_translated_episodes",
    "get_arr_library",
    "save_episode",
    "save_episode_metadata",
    "auto_export_translated_subtitle",
    "auto_export_fn",
    "_prepare_srt_content",
    "fix_subtitles_with_se",
    "_run_se_cli",
    "build_report",
    "claim_backlog_window",
    "_plan_item",
    "_apply_scene",
    "_finalize_item",
    "_write_target",
    "update_status",
    "repend",
    "_over_budget",
    "_record_user_edits",
    "mark_task_completed",
    "import_and_clean_srt",
    "enqueue_translation",
    "validate_llm_access",
    "stat",
    "exists",
    "unlink",
}

BLOCKING_QUALIFIED_CALL_NAMES = {
    "blacklist.for_project",
    "blacklist.add",
    "blacklist.clear",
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


def _qualified_call_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
        return f"{call.func.value.id}.{call.func.attr}"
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
            qual_name = _qualified_call_name(node)
            if name in BLOCKING_CALL_NAMES:
                violations.append(f"{name} (line {node.lineno})")
            elif qual_name in BLOCKING_QUALIFIED_CALL_NAMES:
                violations.append(f"{qual_name} (line {node.lineno})")
    return violations


def test_ast_target_async_functions_have_await_and_no_direct_blocking_calls():
    targets = [
        ("routers/episodes.py", None, "export_episode_to_path"),
        ("routers/episodes.py", None, "batch_export_to_path"),
        ("routers/episodes.py", None, "download_single_episode"),
        ("routers/episodes.py", None, "batch_download"),
        ("routers/episodes.py", None, "merge_episode_translation"),
        ("routers/episodes.py", None, "upload_episode"),
        ("routers/episodes.py", None, "retranslate_episode"),
        ("routers/episodes.py", None, "retranslate_single_line"),
        ("routers/pipeline.py", None, "translate_episode"),
        ("routers/queue.py", None, "cancel_all_queue_items"),
        ("routers/queue.py", None, "clear_queue"),
        ("routers/queue.py", None, "delete_queue_item"),
        ("routers/queue.py", None, "check_daily_limit"),
        ("routers/review.py", None, "resolve_review_item"),
        ("routers/review.py", None, "save_review_line"),
        ("routers/blacklist.py", None, "get_blacklist"),
        ("routers/blacklist.py", None, "add_blacklist"),
        ("routers/blacklist.py", None, "blacklist_and_retry"),
        ("routers/blacklist.py", None, "clear_blacklist"),
        ("routers/source_subs.py", None, "upload_source"),
        ("routers/dashboard.py", None, "get_dashboard"),
        ("routers/consistency.py", None, "get_consistency"),
        ("services/worker/export_retry_worker.py", None, "process_export_retry_item"),
        ("services/batch_translator.py", "BatchTranslator", "run_once"),
        ("services/translation/line_recovery.py", None, "translate_project_missing_lines"),
        ("services/translation/batch_runner.py", None, "_process_targeted_retranslation"),
        ("services/translation/batch_runner.py", None, "_process_retranslation_for_comparison"),
        ("services/translation/batch_runner.py", None, "_setup_retranslation_bible_and_cache"),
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
@pytest.mark.timing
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
    # Each gap includes the 10ms heartbeat sleep itself, which Windows rounds up to its
    # ~15.6ms timer tick, so a single tick of jitter there already exceeds 25ms.
    p95_limit = 40.0 if os.name == "nt" else 25.0
    assert p95_gap < p95_limit, f"p95 heartbeat gap too high: {p95_gap:.2f}ms"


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
@pytest.mark.timing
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
    monkeypatch.setattr(episodes, "_run_se_cli", lambda srt: srt)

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


# ---------------------------------------------------------------------------
# 5. AST ratchet guard for zero-await router handlers & 4-route heartbeat test
# ---------------------------------------------------------------------------

ROUTE_DECORATOR_METHODS = frozenset(
    {"get", "post", "put", "delete", "patch", "options", "head", "api_route", "trace"}
)

SYNC_CONVERTED_ZERO_AWAIT_ROUTES = (
    ("projects.py", "check_missing_translations"),
    ("pipeline.py", "estimate_batch"),
    ("embedded.py", "get_project_embedded_status"),
    ("glossary_context.py", "get_sync_candidates"),
    ("episodes.py", "get_episode"),
    ("review.py", "get_feedback_suggestions"),
    ("jobs.py", "get_job"),
    ("jobs.py", "cancel_job"),
    ("projects.py", "bulk_update_project_priority"),
    ("projects.py", "delete_project"),
    ("queue.py", "retry_queue_item"),
    ("queue.py", "prioritize_queue_item"),
    ("queue.py", "get_queue_item_logs"),
    ("queue.py", "postpone_queue_item"),
    ("queue.py", "continue_queue_item"),
    ("embedded.py", "batch_extract_embedded_endpoint"),
    ("integrations.py", "arr_disable_entry"),
    ("integrations.py", "arr_enable_entry"),
    ("integrations.py", "arr_status"),
    ("integrations.py", "arr_sync_all"),
    ("integrations.py", "radarr_sync"),
    ("integrations.py", "sonarr_sync"),
    ("integrations.py", "webhook_urls"),
)

# Explicit ratchet allowlist of the 53 remaining pre-existing zero-await `async def` route
# handlers across backend/routers/*.py. Do NOT add new entries here; only remove entries as
# handlers are converted to synchronous `def` or given real `await` boundaries.
ZERO_AWAIT_ROUTE_ALLOWLIST = frozenset({
    ("agent.py", "start_library_audit"),
    ("auth.py", "auth_status"),
    ("auth.py", "disable_auth"),
    ("auth.py", "set_local_bypass"),
    ("backup.py", "export_link"),
    ("characters.py", "delete_character_profile"),
    ("characters.py", "generate_character_profiles"),
    ("characters.py", "get_character_profiles"),
    ("characters.py", "update_character_profile"),
    ("consistency.py", "fix_consistency"),
    ("episodes.py", "batch_apply_fixes"),
    ("episodes.py", "retranslate_episode"),
    ("glossary_context.py", "create_context"),
    ("glossary_context.py", "create_glossary"),
    ("glossary_context.py", "enhance_context"),
    ("glossary_context.py", "enhance_glossary"),
    ("on_demand.py", "on_demand_status"),
    ("pipeline.py", "continue_pipeline"),
    ("pipeline.py", "scan_episode"),
    ("pipeline.py", "start_full_ingest_pipeline"),
    ("pipeline.py", "translate_episode"),
    ("projects.py", "create_project"),
    ("projects.py", "get_project_token_summary"),
    ("projects.py", "import_project_data"),
    ("projects.py", "revert_terms_batch"),
    ("projects.py", "set_project_arr_disabled_endpoint"),
    ("projects.py", "suppress_terms_batch"),
    ("projects.py", "sync_project"),
    ("projects.py", "translate_project_missing_endpoint"),
    ("projects.py", "update_project_priority_endpoint"),
    ("queue.py", "pause_queue"),
    ("queue.py", "resume_queue"),
    ("review.py", "accept_feedback_suggestion"),
    ("review.py", "measure_conformance"),
    ("review.py", "script_guard_repair"),
    ("settings.py", "configure_rate_limit"),
    ("settings.py", "delete_api_key"),
    ("settings.py", "get_api_key_status"),
    ("settings.py", "get_rate_limit_stats"),
    ("settings.py", "get_settings"),
    ("settings.py", "list_all_models"),
    ("settings.py", "set_api_key"),
    ("setup.py", "setup_status"),
    ("source_subs.py", "search_source"),
    ("summaries.py", "delete_episode_summary"),
    ("summaries.py", "generate_summary_for_episode"),
    ("summaries.py", "get_episode_summaries"),
    ("summaries.py", "update_episode_summary"),
    ("system.py", "cancel_pending_update"),
    ("system.py", "get_auto_update_config"),
    ("system.py", "list_log_files"),
    ("system.py", "restart_server"),
    ("system.py", "set_auto_update_config"),
})


def _is_route_decorator(dec: ast.expr) -> bool:
    return (
        isinstance(dec, ast.Call)
        and isinstance(dec.func, ast.Attribute)
        and dec.func.attr in ROUTE_DECORATOR_METHODS
    )


def _discover_zero_await_router_handlers() -> set[tuple[str, str]]:
    routers_dir = BACKEND_ROOT / "routers"
    discovered: set[tuple[str, str]] = set()
    for py_file in sorted(routers_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in tree.body:
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            if not any(_is_route_decorator(dec) for dec in node.decorator_list):
                continue
            has_await = any(
                isinstance(n, (ast.Await, ast.AsyncFor, ast.AsyncWith))
                for n in ast.walk(node)
            )
            if not has_await:
                discovered.add((py_file.name, node.name))
    return discovered


def test_ast_zero_await_router_handlers_ratchet():
    """Fail if any fixed or newly added router handler uses `async def` without `await`."""
    assert len(ZERO_AWAIT_ROUTE_ALLOWLIST) == 53

    # Fixed routes must stay out of the allowlist and remain synchronous `def`.
    for filename, fn_name in SYNC_CONVERTED_ZERO_AWAIT_ROUTES:
        assert (filename, fn_name) not in ZERO_AWAIT_ROUTE_ALLOWLIST
        tree = ast.parse(
            (BACKEND_ROOT / "routers" / filename).read_text(encoding="utf-8"),
            filename=filename,
        )
        node = _find_func_node(tree, fn_name)
        assert isinstance(node, ast.FunctionDef), (
            f"routers/{filename}:{fn_name} must be a synchronous `def` handler so FastAPI "
            f"dispatches it to AnyIO's worker threadpool"
        )

    discovered = _discover_zero_await_router_handlers()
    unexpected = sorted(discovered - ZERO_AWAIT_ROUTE_ALLOWLIST)
    assert not unexpected, (
        "Found zero-await `async def` FastAPI route handler(s) outside the ratchet allowlist. "
        "Convert blocking handlers to synchronous `def` or add real `await` boundaries: "
        f"{unexpected}"
    )


@pytest.mark.asyncio
@pytest.mark.timing
async def test_sync_converted_routes_heartbeat_under_25ms(tmp_path, monkeypatch):
    """Concurrent calls to the four sync-converted routes keep event-loop stalls far below the blocking cost.

    Note: synchronous `def` handlers share AnyIO's default 40-thread worker pool, so slow
    NAS `stat()` calls remain serial inside one worker thread per request while keeping the
    main asyncio event loop responsive for concurrent health checks and WebSockets.
    """
    import httpx
    from main import app
    from utils.character_profiles import CharacterProfileManager

    series_name = "SyncBenchSeries"
    parent_name = "SyncBenchParent"
    num_episodes = 150
    nas_dir = tmp_path / "nas_media"
    nas_dir.mkdir(parents=True, exist_ok=True)
    nas_prefix = str(nas_dir)

    storage.create_project(series_name, {"show_name": series_name, "target_language": "Greek"})
    episode_names = []
    for idx in range(num_episodes):
        ep_name = f"S01E{idx + 1:03d}"
        episode_names.append(ep_name)
        media_file = nas_dir / f"{series_name}.{ep_name}.mkv"
        media_file.write_bytes(b"v")
        storage.save_episode(
            series_name,
            ep_name,
            [
                {
                    "id": "1",
                    "timecode": "00:00:01,000 --> 00:00:02,000",
                    "original": f"Line one of episode {idx + 1}",
                    "translated": "Μετάφραση",
                    "translations": {"el": "Μετάφραση"},
                },
                {
                    "id": "2",
                    "timecode": "00:00:03,000 --> 00:00:04,000",
                    "original": f"Missing line of episode {idx + 1}",
                    "translated": "",
                    "translations": {},
                },
            ],
            {
                "arr_media_path": str(media_file),
                "original_format": "srt",
                "translated": False,
            },
        )

    # Parent + child universe fixture for get_sync_candidates
    storage.create_project(
        parent_name,
        {"show_name": parent_name, "target_language": "Greek", "type": "parent", "glossary": {"terms": []}},
    )
    for c_idx in range(25):
        child_name = f"SyncBenchChild_{c_idx:02d}"
        storage.create_project(
            child_name,
            {
                "show_name": child_name,
                "target_language": "Greek",
                "parent_project": parent_name,
                "glossary": {
                    "terms": [
                        {
                            "term": f"Relic_{c_idx}",
                            "translation": f"Κειμήλιο_{c_idx}",
                            "type": "item",
                        }
                    ]
                },
            },
        )
        CharacterProfileManager(child_name).update_profile(
            f"Hero_{c_idx}",
            {"gender": "masculine", "formality": "informal"},
        )

    main_tid = threading.current_thread().ident
    route_threads: dict[str, set[int]] = {
        "check_missing": set(),
        "estimate_batch": set(),
        "embedded_status": set(),
        "sync_candidates": set(),
    }

    # Spy on each route's distinctive storage/filesystem call to verify off-loop execution
    # and simulate 3ms NAS stat() latency on media files (150 * 3ms = 450ms serial I/O).
    orig_list_episodes = storage.list_episodes
    orig_load_ep_meta = storage.load_episode_metadata
    orig_list_projects = storage.list_projects
    orig_path_exists = Path.exists
    orig_scandir = os.scandir

    def spy_list_episodes(proj_name, *args, **kwargs):
        if proj_name == series_name:
            route_threads["check_missing"].add(threading.current_thread().ident)
        return orig_list_episodes(proj_name, *args, **kwargs)

    def spy_load_ep_meta(proj_name, ep_name, *args, **kwargs):
        if proj_name == series_name:
            route_threads["estimate_batch"].add(threading.current_thread().ident)
        return orig_load_ep_meta(proj_name, ep_name, *args, **kwargs)

    def spy_list_projects(*args, **kwargs):
        route_threads["sync_candidates"].add(threading.current_thread().ident)
        return orig_list_projects(*args, **kwargs)

    def slow_nas_exists(self: Path) -> bool:
        if str(self).startswith(nas_prefix):
            route_threads["embedded_status"].add(threading.current_thread().ident)
            time.sleep(0.003)
        return orig_path_exists(self)

    def slow_nas_scandir(path=".", *args, **kwargs):
        if str(path).startswith(nas_prefix):
            route_threads["embedded_status"].add(threading.current_thread().ident)
            time.sleep(0.05)
        return orig_scandir(path, *args, **kwargs)

    monkeypatch.setattr(storage, "list_episodes", spy_list_episodes)
    monkeypatch.setattr(storage, "load_episode_metadata", spy_load_ep_meta)
    monkeypatch.setattr(storage, "list_projects", spy_list_projects)
    monkeypatch.setattr(Path, "exists", slow_nas_exists)
    monkeypatch.setattr(os, "scandir", slow_nas_scandir)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Warm up Starlette's one-time lazy middleware stack construction before timing.
        warm = await client.get("/api/health")
        assert warm.status_code == 200

        async def _run_all_four():
            return await asyncio.gather(
                client.get(f"/projects/{series_name}/check-missing"),
                client.post(
                    f"/projects/{series_name}/batch-translate/estimate",
                    json={"episode_names": episode_names},
                ),
                client.get(f"/projects/{series_name}/embedded/status"),
                client.get(f"/projects/{parent_name}/sync-candidates"),
            )

        responses, gaps_ms = await _measure_heartbeat_gaps_ms(_run_all_four(), interval=0.01)
    resp_missing, resp_estimate, resp_embedded, resp_sync = responses

    assert resp_missing.status_code == 200
    assert resp_missing.json()["total_missing"] == num_episodes

    assert resp_estimate.status_code == 200
    assert resp_estimate.json()["total_episodes"] == num_episodes

    assert resp_embedded.status_code == 200
    embedded_body = resp_embedded.json()
    assert embedded_body["total_episodes"] == num_episodes
    assert embedded_body["episodes_with_media"] == num_episodes

    assert resp_sync.status_code == 200
    sync_body = resp_sync.json()
    assert len(sync_body["glossary"]) == 25
    assert len(sync_body["characters"]) == 25

    for route_key, tids in route_threads.items():
        assert tids, f"Expected thread observation for {route_key}"
        assert main_tid not in tids, f"{route_key} executed on the main event-loop thread!"

    assert gaps_ms, "Expected heartbeat samples during concurrent route calls"
    max_gap = max(gaps_ms)
    # A blocked loop would stall for the serial NAS stats: 150 x 3 ms = 450 ms (about 2.3 s on Windows, whose
    # ~15.6 ms timer tick stretches every sleep). The bound stays well under that, but above the ~100 ms worst
    # gaps a busy Windows CI runner shows with four handler threads sharing the GIL with the loop.
    assert max_gap < stall_limit_ms(200.0), f"Max event-loop heartbeat gap too high: {max_gap:.2f}ms"


# ---------------------------------------------------------------------------
# 6. Hot routes heartbeat regression & hybrid async route offloading tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.timing
async def test_hot_offloaded_routes_heartbeat_under_25ms(tmp_path, monkeypatch):
    """Concurrent calls to get_episode, save_review_line, merge_episode_translation,
    bulk_update_project_priority, and get_job stay off the event loop with <25ms p95 heartbeat gaps."""
    import httpx
    from main import app
    from routers import episodes as episodes_router
    from routers import review as review_router
    from utils.translation_queue import TranslationQueue

    proj = "HotRouteShow"
    ep_get = "S01E01"
    ep_review = "S01E02"
    ep_merge = "S01E03"

    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    bulk_projects = []
    for i in range(6):
        bp = f"HotBulkShow_{i:02d}"
        bulk_projects.append(bp)
        storage.create_project(bp, {"show_name": bp, "target_language": "Greek"})

    sample_lines = [
        {
            "id": str(i + 1),
            "timecode": f"00:00:{i + 1:02d},000 --> 00:00:{i + 2:02d},000",
            "original": f"Line {i + 1}",
            "translated": f"Γραμμή {i + 1}",
            "translations": {"el": f"Γραμμή {i + 1}"},
            "needs_review": (i == 0),
        }
        for i in range(5)
    ]
    for ep_name in (ep_get, ep_review, ep_merge):
        storage.save_episode(proj, ep_name, [dict(x, translations=dict(x["translations"])) for x in sample_lines], {"translated": True})

    # Seed a queue item so get_job hits the SQLite fallback path
    q = TranslationQueue()
    q_item_id = q.enqueue(proj, ep_get, priority=5)

    main_tid = threading.current_thread().ident
    observed_threads: dict[str, list[tuple[int, str]]] = {
        "get_episode": [],
        "save_review_line": [],
        "merge_export": [],
        "bulk_priority": [],
        "get_job": [],
    }

    orig_load_episode = storage.load_episode
    orig_save_project_meta = storage.save_project_metadata
    orig_get_item = TranslationQueue.get_item

    def slow_load_episode(project_name, episode_name, *args, **kwargs):
        if project_name == proj and episode_name == ep_get:
            observed_threads["get_episode"].append((threading.current_thread().ident, threading.current_thread().name))
            time.sleep(0.08)
        return orig_load_episode(project_name, episode_name, *args, **kwargs)

    def slow_record_edits(project_name, episode_name, old_lines, new_lines, lang="el"):
        observed_threads["save_review_line"].append((threading.current_thread().ident, threading.current_thread().name))
        time.sleep(0.08)

    def slow_merge_export(project_name, episode_name, lines, metadata, force=False):
        observed_threads["merge_export"].append((threading.current_thread().ident, threading.current_thread().name))
        time.sleep(0.10)
        return str(tmp_path / f"{episode_name}.el.srt")

    def slow_save_project_meta(project_name, meta, *args, **kwargs):
        if project_name in bulk_projects:
            observed_threads["bulk_priority"].append((threading.current_thread().ident, threading.current_thread().name))
            time.sleep(0.015)
        return orig_save_project_meta(project_name, meta, *args, **kwargs)

    def slow_get_item(self, item_id, *args, **kwargs):
        if str(item_id) == str(q_item_id):
            observed_threads["get_job"].append((threading.current_thread().ident, threading.current_thread().name))
            time.sleep(0.08)
        return orig_get_item(self, item_id, *args, **kwargs)

    monkeypatch.setattr(storage, "load_episode", slow_load_episode)
    monkeypatch.setattr("services.translation.helpers._record_user_edits", slow_record_edits)
    monkeypatch.setattr(episodes_router, "auto_export_translated_subtitle", slow_merge_export)
    monkeypatch.setattr(storage, "save_project_metadata", slow_save_project_meta)
    monkeypatch.setattr(TranslationQueue, "get_item", slow_get_item)

    debounce_threads: list[int] = []
    orig_schedule_debounce = review_router._schedule_debounced_review_export

    def spy_schedule_debounce(project_name, episode_name, delay=2.5):
        debounce_threads.append(threading.current_thread().ident)
        return orig_schedule_debounce(project_name, episode_name, delay=delay)

    monkeypatch.setattr(review_router, "_schedule_debounced_review_export", spy_schedule_debounce)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        warm = await client.get("/api/health")
        assert warm.status_code == 200

        async def _run_concurrent_hot_routes():
            return await asyncio.gather(
                client.get(f"/projects/{proj}/episodes/{ep_get}"),
                client.post(
                    f"/projects/{proj}/review-queue/save-line",
                    params={"episode_name": ep_review, "line_index": 0, "translated_text": "Νέα γραμμή"},
                ),
                client.post(
                    f"/projects/{proj}/episodes/{ep_merge}/merge",
                    json={"selected_lines": {"0": "Συγχωνευμένη γραμμή"}},
                ),
                client.post(
                    "/api/projects/bulk-priority",
                    json={"projects": bulk_projects, "priority": "high"},
                ),
                client.get(f"/jobs/bg_{q_item_id}"),
            )

        responses, gaps_ms = await _measure_heartbeat_gaps_ms(_run_concurrent_hot_routes(), interval=0.01)

        resp_ep, resp_review, resp_merge, resp_bulk, resp_job = responses

        # Verify HTTP contracts and ETag / 304 behavior
        assert resp_ep.status_code == 200
        etag = resp_ep.headers.get("etag")
        assert etag and etag.startswith('W/"')
        resp_304 = await client.get(f"/projects/{proj}/episodes/{ep_get}", headers={"If-None-Match": etag})
        assert resp_304.status_code == 304

        assert resp_review.status_code == 200
        assert resp_review.json() == {"status": "saved", "episode": ep_review, "index": 0}
        # Debounced export must be scheduled on the event-loop thread
        assert debounce_threads == [main_tid]
        # Clean up pending debounce task
        pending_task = review_router._export_tasks.pop((proj, ep_review), None)
        if pending_task and not pending_task.done():
            pending_task.cancel()

        assert resp_merge.status_code == 200
        assert resp_merge.json() == {"status": "merged"}

        assert resp_bulk.status_code == 200
        assert resp_bulk.json()["updated_projects"] == len(bulk_projects)
        assert resp_bulk.json()["translation_priority"] == "high"

        assert resp_job.status_code == 200
        assert resp_job.json()["id"] == f"bg_{q_item_id}"

    # Verify all blocking work ran off the event loop, and merge export used the bounded export executor
    for route_key, calls in observed_threads.items():
        assert calls, f"Expected thread observation for {route_key}"
        for tid, _tname in calls:
            assert tid != main_tid, f"{route_key} executed on the main event-loop thread!"
    assert all(tname.startswith("omnisub-export") for _tid, tname in observed_threads["merge_export"])

    assert gaps_ms, "Expected heartbeat samples during concurrent hot route calls"
    median_gap = statistics.median(gaps_ms)
    p95_gap = _percentile(gaps_ms, 95)
    assert median_gap < 25.0, f"Median heartbeat gap too high: {median_gap:.2f}ms"
    p95_limit = 40.0 if os.name == "nt" else 25.0  # Windows ~15.6ms timer tick, see above
    assert p95_gap < p95_limit, f"p95 heartbeat gap too high: {p95_gap:.2f}ms"


@pytest.mark.asyncio
async def test_hybrid_async_routes_offload_blocking_io_and_preserve_contracts(tmp_path, monkeypatch):
    """Verify upload_episode, retranslate_single_line, and upload_source offload blocking work."""
    import httpx
    from main import app

    proj = "HybridOffloadShow"
    ep = "S01E01"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    storage.save_episode(
        proj,
        ep,
        [
            {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:02,000",
                "original": "Hello world",
                "translated": "Γεια σου κόσμε",
                "translations": {"el": "Γεια σου κόσμε"},
            }
        ],
        {"translated": True},
    )

    main_tid = threading.current_thread().ident
    import_threads: list[int] = []
    retranslate_save_threads: list[int] = []
    retranslate_export_threads: list[tuple[int, str]] = []
    enqueue_threads: list[int] = []

    from utils import source_clean
    orig_import = source_clean.import_and_clean_srt
    orig_save_ep = storage.save_episode

    def spy_import(*args, **kwargs):
        import_threads.append(threading.current_thread().ident)
        return orig_import(*args, **kwargs)

    def spy_save_ep(*args, **kwargs):
        retranslate_save_threads.append(threading.current_thread().ident)
        return orig_save_ep(*args, **kwargs)

    def spy_auto_export(*args, **kwargs):
        retranslate_export_threads.append((threading.current_thread().ident, threading.current_thread().name))
        return str(tmp_path / "exported.el.srt")

    def spy_enqueue(*args, **kwargs):
        enqueue_threads.append(threading.current_thread().ident)
        return "fake-queue-id"

    monkeypatch.setattr(source_clean, "import_and_clean_srt", spy_import)
    monkeypatch.setattr(storage, "save_episode", spy_save_ep)
    monkeypatch.setattr("services.translation_service.auto_export_translated_subtitle", spy_auto_export)
    monkeypatch.setattr("services.queue_service.enqueue_translation", spy_enqueue)
    monkeypatch.setattr("routers.episodes.validate_llm_access", lambda *a, **k: None)

    srt_bytes = b"1\n00:00:01,000 --> 00:00:02,000\nHello world\n"

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. upload_episode
        up_resp = await client.post(
            f"/projects/{proj}/episodes/S01E02/upload",
            files={"file": ("S01E02.en.srt", srt_bytes, "text/plain")},
        )
        assert up_resp.status_code == 200
        assert up_resp.json()["status"] == "success"
        assert up_resp.json()["line_count"] == 1

        # 2. retranslate_single_line: ETag 409 conflict & success path
        conflict_resp = await client.post(
            f"/projects/{proj}/episodes/{ep}/retranslate-line",
            json={"line_index": 0, "new_text": "Νέο"},
            headers={"If-Match": 'W/"mismatch"'},
        )
        assert conflict_resp.status_code == 409

        ok_resp = await client.post(
            f"/projects/{proj}/episodes/{ep}/retranslate-line",
            json={"line_index": 0, "new_text": "Καλημέρα κόσμε"},
        )
        assert ok_resp.status_code == 200
        ok_body = ok_resp.json()
        assert ok_body["status"] == "success"
        assert ok_body["translated"] == "Καλημέρα κόσμε"
        assert ok_body["previous_translated"] == "Γεια σου κόσμε"
        assert ok_body["etag"] and ok_resp.headers.get("etag") == ok_body["etag"]

        # 3. upload_source: unlinks checkpoint.json and enqueues off-loop
        cp_file = storage.episode_dir(proj, ep) / "checkpoint.json"
        cp_file.write_text("{}", encoding="utf-8")
        src_resp = await client.post(
            f"/projects/{proj}/episodes/{ep}/source/upload",
            files={"file": ("S01E01.en.srt", srt_bytes, "text/plain")},
        )
        assert src_resp.status_code == 200
        assert src_resp.json() == {"status": "success", "line_count": 1, "job_id": "bg_fake-queue-id"}
        assert not cp_file.exists()

    assert len(import_threads) == 2 and all(tid != main_tid for tid in import_threads)
    assert retranslate_save_threads and all(tid != main_tid for tid in retranslate_save_threads)
    assert len(retranslate_export_threads) == 1
    assert retranslate_export_threads[0][0] != main_tid
    assert retranslate_export_threads[0][1].startswith("omnisub-export")
    assert enqueue_threads == [enqueue_threads[0]] and enqueue_threads[0] != main_tid


@pytest.mark.asyncio
@pytest.mark.real_auth
@pytest.mark.timing
async def test_auth_login_and_credentials_offload_pbkdf2_and_config_writes(monkeypatch):
    """Verify /api/auth/login and /api/auth/credentials offload PBKDF2 and config writes off the event loop."""
    import httpx
    from main import app
    from routers import auth as auth_router
    from utils.auth import generate_api_key, hash_password

    auth_router._login_failures.clear()
    try:
        api_key = generate_api_key()
        initial_password = "initial-secret-password"
        updated_password = "updated-secret-password"
        storage.save_global_config({
            "auth_enabled": True,
            "auth_username": "admin",
            "auth_password_hash": hash_password(initial_password),
            "api_key": api_key,
        })

        main_tid = threading.current_thread().ident
        observed_threads: dict[str, list[int]] = {
            "verify_password": [],
            "hash_password": [],
            "save_global_config": [],
        }

        orig_verify = auth_router.verify_password
        orig_hash = auth_router.hash_password
        orig_save_config = storage.save_global_config

        def spy_verify(password: str, stored: str) -> bool:
            observed_threads["verify_password"].append(threading.current_thread().ident)
            return orig_verify(password, stored)

        def spy_hash(password: str) -> str:
            observed_threads["hash_password"].append(threading.current_thread().ident)
            return orig_hash(password)

        def spy_save_config(updates: dict, *args, **kwargs):
            observed_threads["save_global_config"].append(threading.current_thread().ident)
            return orig_save_config(updates, *args, **kwargs)

        monkeypatch.setattr(auth_router, "verify_password", spy_verify)
        monkeypatch.setattr(auth_router, "hash_password", spy_hash)
        monkeypatch.setattr(storage, "save_global_config", spy_save_config)

        async def _run_with_health_polling(client, request_coro):
            health_latencies_ms: list[float] = []
            stop_health = asyncio.Event()

            async def _poll_health():
                while not stop_health.is_set():
                    t0 = time.perf_counter()
                    resp = await client.get("/api/health")
                    assert resp.status_code == 200
                    health_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    await asyncio.sleep(0.01)

            poller = asyncio.create_task(_poll_health())
            try:
                resp = await request_coro
            finally:
                stop_health.set()
                await poller
            return resp, health_latencies_ms

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            warm = await client.get("/api/health")
            assert warm.status_code == 200

            (login_resp, login_health_ms), login_gaps_ms = await _measure_heartbeat_gaps_ms(
                _run_with_health_polling(
                    client,
                    client.post(
                        "/api/auth/login",
                        json={"username": "admin", "password": initial_password},
                    ),
                ),
                interval=0.01,
            )
            assert login_resp.status_code == 200
            assert login_resp.json() == {"api_key": api_key}

            (creds_resp, creds_health_ms), creds_gaps_ms = await _measure_heartbeat_gaps_ms(
                _run_with_health_polling(
                    client,
                    client.post(
                        "/api/auth/credentials",
                        json={
                            "username": "admin",
                            "password": updated_password,
                            "current_password": initial_password,
                        },
                        headers={"X-Api-Key": api_key},
                    ),
                ),
                interval=0.01,
            )
            assert creds_resp.status_code == 200
            assert creds_resp.json() == {"status": "success", "api_key": api_key}

            # Verify updated credentials work for subsequent login
            relogin_resp = await client.post(
                "/api/auth/login",
                json={"username": "admin", "password": updated_password},
            )
            assert relogin_resp.status_code == 200
            assert relogin_resp.json() == {"api_key": api_key}

        for fn_name, tids in observed_threads.items():
            assert tids, f"Expected thread observation for {fn_name}"
            assert main_tid not in tids, f"{fn_name} executed on the main event-loop thread!"

        # Blocking 600k-iteration PBKDF2 stalls the event loop for ~500ms (login) to ~1000ms (set_credentials).
        # Keep bounds well below blocking PBKDF2 while tolerating busy CI runner jitter.
        for label, gaps_ms, health_ms in (
            ("login", login_gaps_ms, login_health_ms),
            ("set_credentials", creds_gaps_ms, creds_health_ms),
        ):
            assert gaps_ms, f"Expected heartbeat samples during {label}"
            assert health_ms, f"Expected /api/health samples during {label}"
            median_gap = statistics.median(gaps_ms)
            max_gap = max(gaps_ms)
            max_health = max(health_ms)
            assert median_gap < 30.0, f"{label} median heartbeat gap too high: {median_gap:.2f}ms"
            assert max_gap < stall_limit_ms(200.0), f"{label} max heartbeat gap too high: {max_gap:.2f}ms"
            assert max_health < 200.0, f"{label} max /api/health latency too high: {max_health:.2f}ms"
    finally:
        auth_router._login_failures.clear()


# ---------------------------------------------------------------------------
# 7. Review resolve & blacklist routes offloading, single-save, and heartbeat
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.timing
async def test_resolve_review_item_offloads_single_save_and_heartbeat_under_25ms(tmp_path, monkeypatch):
    """resolve_review_item runs disk/TM I/O off the event loop, saves once on final approval,
    keeps _export_tasks on the event loop, preserves 404/400 errors, and keeps 10ms heartbeat < 25ms."""
    from fastapi import HTTPException
    from routers import review as review_router

    proj = "ResolveBenchShow"
    ep = "S01E01"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    cues = [
        {
            "id": str(i + 1),
            "timecode": f"00:00:{i % 60:02d},000 --> 00:00:{(i + 1) % 60:02d},000",
            "original": f"Line {i + 1}",
            "translated": f"Γραμμή {i + 1}",
            "translations": {"el": f"Γραμμή {i + 1}"},
            **({"needs_review": True, "review_issues": "check"} if i == 0 else {}),
        }
        for i in range(1000)
    ]
    storage.save_episode(proj, ep, cues, {"translated": True})

    main_tid = threading.current_thread().ident
    observed_threads: dict[str, list[int]] = {
        "load_episode": [],
        "record_edits": [],
        "save_episode": [],
        "auto_export": [],
    }
    save_calls: list[dict] = []

    orig_load_ep = storage.load_episode
    orig_save_ep = storage.save_episode

    def spy_load_ep(project_name, episode_name, *args, **kwargs):
        observed_threads["load_episode"].append(threading.current_thread().ident)
        return orig_load_ep(project_name, episode_name, *args, **kwargs)

    def slow_record_edits(project_name, episode_name, old_lines, new_lines, lang="el"):
        observed_threads["record_edits"].append(threading.current_thread().ident)
        time.sleep(0.08)

    def spy_save_ep(project_name, episode_name, data, metadata, *args, **kwargs):
        observed_threads["save_episode"].append(threading.current_thread().ident)
        save_calls.append(dict(metadata))
        return orig_save_ep(project_name, episode_name, data, metadata, *args, **kwargs)

    def slow_auto_export(project_name, episode_name, lines, metadata, force=False):
        observed_threads["auto_export"].append(threading.current_thread().ident)
        time.sleep(0.08)
        return str(tmp_path / f"{episode_name}.el.srt")

    monkeypatch.setattr(storage, "load_episode", spy_load_ep)
    monkeypatch.setattr("services.translation.helpers._record_user_edits", slow_record_edits)
    monkeypatch.setattr(storage, "save_episode", spy_save_ep)
    monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", slow_auto_export)

    # Seed a pending debounce task to verify it is cancelled on the event-loop thread
    dummy_task = asyncio.create_task(asyncio.sleep(60))
    review_router._export_tasks[(proj, ep)] = dummy_task
    try:
        res, gaps_ms = await _measure_heartbeat_gaps_ms(
            review_router.resolve_review_item(proj, ep, 0, "Νέα γραμμή"),
            interval=0.01,
        )
    finally:
        pending = review_router._export_tasks.pop((proj, ep), None)
        if pending and not pending.done():
            pending.cancel()
        if not dummy_task.done():
            dummy_task.cancel()

    assert res["status"] == "resolved"
    assert res["all_resolved"] is True
    assert res["delivered"] is True
    assert res["output_path"] == str(tmp_path / f"{ep}.el.srt")
    assert dummy_task.cancelled()

    # Single save on final approval with review_status already set to "approved"
    assert len(save_calls) == 1, f"Expected 1 save_episode call on final approval, got {len(save_calls)}"
    assert save_calls[0].get("review_status") == "approved"
    assert (storage.load_episode_metadata(proj, ep) or {}).get("review_status") == "approved"

    for fn_name, tids in observed_threads.items():
        assert tids, f"Expected thread observation for {fn_name}"
        assert main_tid not in tids, f"{fn_name} executed on the main event-loop thread!"

    max_limit = 40.0 if os.name == "nt" else 25.0
    max_gap = max(gaps_ms)
    assert max_gap < max_limit, f"resolve_review_item max heartbeat gap too high: {max_gap:.2f}ms"

    # Preserve HTTPException 404 and 400 raised inside _resolve_review_item_sync
    with pytest.raises(HTTPException) as exc_404:
        await review_router.resolve_review_item(proj, "MissingEp", 0)
    assert exc_404.value.status_code == 404

    with pytest.raises(HTTPException) as exc_400:
        await review_router.resolve_review_item(proj, ep, 99999)
    assert exc_400.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.timing
async def test_blacklist_routes_offload_and_heartbeat_under_25ms(tmp_path, monkeypatch):
    """blacklist_and_retry and sibling blacklist routes offload SQLite, episode I/O, and
    subtitle export off the event loop, preserve export error handling, and keep heartbeat < 25ms."""
    from routers import blacklist as bl_router
    from routers.blacklist import BlacklistAdd
    from utils import blacklist as bl_utils

    proj = "BlacklistBenchShow"
    ep = "S01E01"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    cues = [
        {
            "id": str(i + 1),
            "timecode": f"00:00:{i % 60:02d},000 --> 00:00:{(i + 1) % 60:02d},000",
            "original": f"Line {i + 1}",
            "translated": f"Γραμμή {i + 1}",
            "translations": {"el": f"Γραμμή {i + 1}"},
            **({"needs_review": True, "review_issues": "check", "review_scores": {"x": 1}} if i == 0 else {}),
        }
        for i in range(1000)
    ]
    storage.save_episode(proj, ep, cues, {"translated": True})

    main_tid = threading.current_thread().ident
    observed_threads: dict[str, list[int]] = {
        "bl_add": [],
        "bl_for_project": [],
        "bl_clear": [],
        "load_episode": [],
        "save_episode": [],
        "auto_export": [],
    }

    orig_add = bl_utils.add
    orig_for_project = bl_utils.for_project
    orig_clear = bl_utils.clear
    orig_load_ep = storage.load_episode
    orig_save_ep = storage.save_episode

    def spy_add(*args, **kwargs):
        observed_threads["bl_add"].append(threading.current_thread().ident)
        return orig_add(*args, **kwargs)

    def spy_for_project(*args, **kwargs):
        observed_threads["bl_for_project"].append(threading.current_thread().ident)
        return orig_for_project(*args, **kwargs)

    def spy_clear(*args, **kwargs):
        observed_threads["bl_clear"].append(threading.current_thread().ident)
        return orig_clear(*args, **kwargs)

    def spy_load_ep(*args, **kwargs):
        observed_threads["load_episode"].append(threading.current_thread().ident)
        return orig_load_ep(*args, **kwargs)

    def spy_save_ep(*args, **kwargs):
        observed_threads["save_episode"].append(threading.current_thread().ident)
        return orig_save_ep(*args, **kwargs)

    def slow_auto_export(*args, **kwargs):
        observed_threads["auto_export"].append(threading.current_thread().ident)
        time.sleep(0.25)
        return str(tmp_path / f"{ep}.el.srt")

    async def fake_retranslate(project_name, episode_name, payload):
        return {"status": "success", "translated": "Νέα μετάφραση"}

    monkeypatch.setattr(bl_utils, "add", spy_add)
    monkeypatch.setattr(bl_utils, "for_project", spy_for_project)
    monkeypatch.setattr(bl_utils, "clear", spy_clear)
    monkeypatch.setattr(storage, "load_episode", spy_load_ep)
    monkeypatch.setattr(storage, "save_episode", spy_save_ep)
    monkeypatch.setattr("services.translation_service.auto_export_translated_subtitle", slow_auto_export)
    monkeypatch.setattr("routers.episodes.retranslate_single_line", fake_retranslate)

    body = BlacklistAdd(line_index=0, bad_target="Γραμμή 1", reason="awkward", source_text="Line 1")
    res, gaps_ms = await _measure_heartbeat_gaps_ms(
        bl_router.blacklist_and_retry(proj, ep, body),
        interval=0.01,
    )
    assert res == {"status": "success", "translated": "Νέα μετάφραση"}

    # Review flags cleared on disk
    reloaded = orig_load_ep(proj, ep)
    assert "needs_review" not in reloaded["data"][0]
    assert "review_issues" not in reloaded["data"][0]
    assert "review_scores" not in reloaded["data"][0]

    max_limit = 40.0 if os.name == "nt" else 25.0
    max_gap = max(gaps_ms)
    assert max_gap < max_limit, f"blacklist_and_retry max heartbeat gap too high: {max_gap:.2f}ms"

    # Sibling routes: add_blacklist, get_blacklist, clear_blacklist
    add_res = await bl_router.add_blacklist(proj, ep, BlacklistAdd(line_index=1, bad_target="Γραμμή 2", reason="r", source_text="Line 2"))
    assert add_res == {"status": "success"}
    get_res = await bl_router.get_blacklist(proj)
    assert len(get_res["items"]) >= 2
    clear_res = await bl_router.clear_blacklist(proj, ep)
    assert clear_res["status"] == "success"
    assert clear_res["removed"] >= 2

    for fn_name, tids in observed_threads.items():
        assert tids, f"Expected thread observation for {fn_name}"
        assert main_tid not in tids, f"{fn_name} executed on the main event-loop thread!"

    # Export exception must not fail blacklist_and_retry
    reloaded["data"][0]["needs_review"] = True
    orig_save_ep(proj, ep, reloaded["data"], {"translated": True})

    def failing_export(*args, **kwargs):
        raise RuntimeError("NAS offline")

    monkeypatch.setattr("services.translation_service.auto_export_translated_subtitle", failing_export)
    res_err = await bl_router.blacklist_and_retry(proj, ep, body)
    assert res_err == {"status": "success", "translated": "Νέα μετάφραση"}
    assert "needs_review" not in orig_load_ep(proj, ep)["data"][0]


# ---------------------------------------------------------------------------
# 7. Recovery & retranslation offloading and 10ms heartbeat tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.timing
async def test_translate_project_missing_lines_heartbeat_and_export_executor(tmp_path, monkeypatch):
    """translate_project_missing_lines offloads scans/saves to threads and exports to omnisub-export."""
    import json
    from services.translation import line_recovery
    from utils.jobs_manager import create_job, jobs

    proj = "RecoveryHeartbeatShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})

    for ep_idx in range(1, 11):
        ep_name = f"S01E{ep_idx:02d}"
        cues = [
            {
                "index": 1,
                "start": "00:00:01,000",
                "end": "00:00:02,000",
                "timecode": "00:00:01,000 --> 00:00:02,000",
                "original": f"Hello from episode {ep_idx}",
                "translated": f"Γεια από επεισόδιο {ep_idx}",
                "translations": {"el": f"Γεια από επεισόδιο {ep_idx}"},
            },
            {
                "index": 2,
                "start": "00:00:03,000",
                "end": "00:00:04,000",
                "timecode": "00:00:03,000 --> 00:00:04,000",
                "original": f"Missing cue in episode {ep_idx}",
                "translated": "" if ep_idx == 1 else f"Μετάφραση {ep_idx}",
                "translations": {} if ep_idx == 1 else {"el": f"Μετάφραση {ep_idx}"},
            },
        ]
        storage.save_episode(proj, ep_name, cues, {"translated": True})

    main_tid = threading.current_thread().ident
    storage_threads: list[int] = []
    export_threads: list[tuple[int, str]] = []

    orig_load_ep = storage.load_episode
    orig_save_ep = storage.save_episode

    def spy_load_ep(project_name, ep_name, *args, **kwargs):
        if project_name == proj:
            storage_threads.append(threading.current_thread().ident)
        return orig_load_ep(project_name, ep_name, *args, **kwargs)

    def spy_save_ep(project_name, ep_name, *args, **kwargs):
        if project_name == proj:
            storage_threads.append(threading.current_thread().ident)
        return orig_save_ep(project_name, ep_name, *args, **kwargs)

    def slow_export(project_name, ep_name, parsed_srt, metadata, *args, **kwargs):
        export_threads.append((threading.current_thread().ident, threading.current_thread().name))
        time.sleep(0.25)
        return str(tmp_path / f"{ep_name}.el.srt")

    async def fake_generate(model_name, prompt, **kwargs):
        return json.dumps({"lines": [{"i": 1, "t": "Ανακτημένη γραμμή"}]})

    monkeypatch.setattr(storage, "load_episode", spy_load_ep)
    monkeypatch.setattr(storage, "save_episode", spy_save_ep)
    monkeypatch.setattr(line_recovery, "auto_export_translated_subtitle", slow_export)
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = create_job("translate_missing", project_name=proj)
    _, gaps_ms = await _measure_heartbeat_gaps_ms(
        line_recovery.translate_project_missing_lines(job_id, proj),
        interval=0.01,
    )

    assert jobs[job_id].status == "completed"
    assert storage_threads and all(tid != main_tid for tid in storage_threads)
    assert len(export_threads) == 1
    assert export_threads[0][0] != main_tid
    assert export_threads[0][1].startswith("omnisub-export")

    assert gaps_ms, "Expected heartbeat samples during missing-line recovery"
    median_gap = statistics.median(gaps_ms)
    p95_gap = _percentile(gaps_ms, 95)
    assert median_gap < 25.0, f"Median heartbeat gap too high: {median_gap:.2f}ms"
    p95_limit = 40.0 if os.name == "nt" else 25.0
    assert p95_gap < p95_limit, f"p95 heartbeat gap too high: {p95_gap:.2f}ms"


@pytest.mark.asyncio
@pytest.mark.timing
async def test_targeted_retranslation_heartbeat_and_export_executor(tmp_path, monkeypatch):
    """_process_targeted_retranslation offloads episode scans/saves and exports to omnisub-export."""
    from services.translation import batch_runner
    from utils.jobs_manager import create_job, jobs

    proj = "TargetedHeartbeatShow"
    storage.create_project(
        proj,
        {
            "show_name": proj,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Starship", "translation": "Αστρόπλοιο"}]},
        },
    )

    for ep_idx in range(1, 11):
        ep_name = f"S01E{ep_idx:02d}"
        text = "Launch the Starship now." if ep_idx == 1 else f"Ordinary line {ep_idx}."
        cues = [
            {
                "index": 1,
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:02,000",
                "original": text,
                "translated": "Παλιά μετάφραση",
                "translations": {"el": "Παλιά μετάφραση"},
            }
        ]
        storage.save_episode(proj, ep_name, cues, {"translated": True})

    main_tid = threading.current_thread().ident
    storage_threads: list[int] = []
    export_threads: list[tuple[int, str]] = []

    orig_list_translated = storage.list_translated_episodes
    orig_load_ep = storage.load_episode
    orig_save_ep = storage.save_episode

    def spy_list_translated(project_name, *args, **kwargs):
        if project_name == proj:
            storage_threads.append(threading.current_thread().ident)
        return orig_list_translated(project_name, *args, **kwargs)

    def spy_load_ep(project_name, ep_name, *args, **kwargs):
        if project_name == proj:
            storage_threads.append(threading.current_thread().ident)
        return orig_load_ep(project_name, ep_name, *args, **kwargs)

    def spy_save_ep(project_name, ep_name, *args, **kwargs):
        if project_name == proj:
            storage_threads.append(threading.current_thread().ident)
        return orig_save_ep(project_name, ep_name, *args, **kwargs)

    def slow_export(project_name, ep_name, parsed_srt, metadata, *args, **kwargs):
        export_threads.append((threading.current_thread().ident, threading.current_thread().name))
        time.sleep(0.25)
        return str(tmp_path / f"{ep_name}.el.srt")

    async def fake_generate(**kwargs):
        return '[{"index": 1, "text": "Εκτοξεύστε το Αστρόπλοιο τώρα."}]'

    monkeypatch.setattr(storage, "load_global_config", lambda: {"context_cache_enabled": False})
    monkeypatch.setattr(storage, "list_translated_episodes", spy_list_translated)
    monkeypatch.setattr(storage, "load_episode", spy_load_ep)
    monkeypatch.setattr(storage, "save_episode", spy_save_ep)
    monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", slow_export)
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = create_job("targeted_retranslation", project_name=proj)
    _, gaps_ms = await _measure_heartbeat_gaps_ms(
        batch_runner._process_targeted_retranslation(job_id, proj, ["Starship"], "gemini-2.5-flash"),
        interval=0.01,
    )

    assert jobs[job_id].status == "completed"
    assert storage_threads and all(tid != main_tid for tid in storage_threads)
    assert len(export_threads) == 1
    assert export_threads[0][0] != main_tid
    assert export_threads[0][1].startswith("omnisub-export")

    assert gaps_ms, "Expected heartbeat samples during targeted retranslation"
    median_gap = statistics.median(gaps_ms)
    p95_gap = _percentile(gaps_ms, 95)
    assert median_gap < 25.0, f"Median heartbeat gap too high: {median_gap:.2f}ms"
    p95_limit = 40.0 if os.name == "nt" else 25.0
    assert p95_gap < p95_limit, f"p95 heartbeat gap too high: {p95_gap:.2f}ms"


@pytest.mark.asyncio
@pytest.mark.timing
async def test_retranslation_for_comparison_heartbeat_sync_and_async_export(tmp_path, monkeypatch):
    """_process_retranslation_for_comparison offloads I/O and routes sync auto_export_fn to omnisub-export while supporting async callbacks."""
    from services.translation import batch_runner
    from utils.jobs_manager import create_job, jobs

    proj = "ComparisonHeartbeatShow"
    ep = "S01E01"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek", "glossary": {"terms": []}})
    storage.save_episode(
        proj,
        ep,
        [
            {
                "index": 1,
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:02,000",
                "original": "Good morning.",
                "translated": "Καλημέρα.",
                "translations": {"el": "Καλημέρα."},
            }
        ],
        {"translated": True},
    )

    main_tid = threading.current_thread().ident
    storage_threads: list[int] = []
    sync_export_threads: list[tuple[int, str]] = []
    async_export_calls: list[tuple[str, str, bool]] = []

    orig_load_ep = storage.load_episode
    orig_save_ep = storage.save_episode
    orig_load_resolved = storage.load_resolved_project_metadata

    def spy_load_ep(project_name, episode_name, *args, **kwargs):
        if project_name == proj:
            storage_threads.append(threading.current_thread().ident)
        return orig_load_ep(project_name, episode_name, *args, **kwargs)

    def spy_save_ep(project_name, episode_name, *args, **kwargs):
        if project_name == proj:
            storage_threads.append(threading.current_thread().ident)
        return orig_save_ep(project_name, episode_name, *args, **kwargs)

    def spy_load_resolved(project_name, *args, **kwargs):
        if project_name == proj:
            storage_threads.append(threading.current_thread().ident)
        return orig_load_resolved(project_name, *args, **kwargs)

    def slow_sync_export(project_name, episode_name, parsed_srt, ep_meta, force=True):
        sync_export_threads.append((threading.current_thread().ident, threading.current_thread().name))
        time.sleep(0.25)
        return str(tmp_path / f"{episode_name}.el.srt")

    async def async_export_cb(project_name, episode_name, parsed_srt, ep_meta, force=True):
        await asyncio.sleep(0.01)
        async_export_calls.append((project_name, episode_name, force))
        return str(tmp_path / f"{episode_name}.async.el.srt")

    async def fake_generate(**kwargs):
        return '[{"index": 1, "text": "Καλημέρα σας."}]'

    monkeypatch.setattr(storage, "load_global_config", lambda: {"context_cache_enabled": False})
    monkeypatch.setattr(storage, "load_episode", spy_load_ep)
    monkeypatch.setattr(storage, "save_episode", spy_save_ep)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", spy_load_resolved)
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    # 1. Sync auto_export_fn with 250ms delay -> runs on omnisub-export thread, keeps heartbeat < 25ms
    job_sync = create_job("comparison_sync", project_name=proj)
    _, gaps_ms = await _measure_heartbeat_gaps_ms(
        batch_runner._process_retranslation_for_comparison(
            job_id=job_sync,
            project_name=proj,
            episode_name=ep,
            target_lang="Greek",
            model_name="gemini-2.5-flash",
            comparison_key="cmp_sync",
            apply_in_place=True,
            auto_export_fn=slow_sync_export,
        ),
        interval=0.01,
    )

    assert jobs[job_sync].status == "completed"
    assert storage_threads and all(tid != main_tid for tid in storage_threads)
    assert len(sync_export_threads) == 1
    assert sync_export_threads[0][0] != main_tid
    assert sync_export_threads[0][1].startswith("omnisub-export")

    assert gaps_ms, "Expected heartbeat samples during comparison retranslation"
    median_gap = statistics.median(gaps_ms)
    p95_gap = _percentile(gaps_ms, 95)
    assert median_gap < 25.0, f"Median heartbeat gap too high: {median_gap:.2f}ms"
    p95_limit = 40.0 if os.name == "nt" else 25.0
    assert p95_gap < p95_limit, f"p95 heartbeat gap too high: {p95_gap:.2f}ms"

    # 2. Async auto_export_fn callback -> awaited directly
    job_async = create_job("comparison_async", project_name=proj)
    await batch_runner._process_retranslation_for_comparison(
        job_id=job_async,
        project_name=proj,
        episode_name=ep,
        target_lang="Greek",
        model_name="gemini-2.5-flash",
        comparison_key="cmp_async",
        apply_in_place=True,
        auto_export_fn=async_export_cb,
    )
    assert jobs[job_async].status == "completed"
    assert async_export_calls == [(proj, ep, True)]
