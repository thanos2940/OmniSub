"""Regression and event-loop heartbeat tests for _gather_project_text offloading.

Verifies that ``_gather_project_text`` in ``services.translation.helpers`` offloads
synchronous episode listing, JSON loading, and raw SRT fallback cleaning to a worker
thread via ``asyncio.to_thread`` so the FastAPI asyncio event loop stays responsive
during multi-episode context, glossary, and pipeline jobs.
"""

import ast
import asyncio
import json
import logging
import threading
import time
from pathlib import Path

import pytest

from services import translation_service
from services.translation import helpers as translation_helpers
from utils import source_clean, storage
from speed import stall_limit_ms

BACKEND_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. AST Regression Check
# ---------------------------------------------------------------------------

def _iter_async_body_calls(async_fn: ast.AsyncFunctionDef):
    """Yield all ast.Call nodes executed directly in ``async_fn`` (skipping nested defs)."""
    stack = list(async_fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Call):
            yield node
        stack.extend(ast.iter_child_nodes(node))


def _is_forbidden_direct_call(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name) and func.id in (
        "import_and_clean_srt",
        "_gather_project_text_sync",
    ):
        return f"{func.id}()"
    if isinstance(func, ast.Attribute):
        if isinstance(func.value, ast.Name) and func.value.id == "storage" and func.attr in (
            "list_episodes",
            "load_episode",
            "original_subtitle_exists",
            "load_original_subtitle",
        ):
            return f"storage.{func.attr}()"
    return None


def test_gather_project_text_has_no_direct_blocking_storage_or_clean_calls():
    rel_path = "services/translation/helpers.py"
    source = (BACKEND_ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel_path)

    target_fn = None
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_gather_project_text":
            target_fn = node
            break

    assert target_fn is not None, "_gather_project_text must be an async def in services/translation/helpers.py"

    violations = []
    has_to_thread_call = False
    for call in _iter_async_body_calls(target_fn):
        reason = _is_forbidden_direct_call(call)
        if reason:
            violations.append(f"{rel_path}:_gather_project_text line {call.lineno}: {reason}")
        if (
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "asyncio"
            and call.func.attr == "to_thread"
        ):
            has_to_thread_call = True

    assert not violations, "Direct blocking calls found in _gather_project_text:\n" + "\n".join(violations)
    assert has_to_thread_call, "_gather_project_text must offload work via asyncio.to_thread"


# ---------------------------------------------------------------------------
# Heartbeat Helper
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


# ---------------------------------------------------------------------------
# 2. Unit & Worker-Thread Offload Tests
# ---------------------------------------------------------------------------

def test_translation_service_reexports_gather_project_text():
    assert translation_service._gather_project_text is translation_helpers._gather_project_text


@pytest.mark.asyncio
@pytest.mark.parametrize("project_name", ["", "   ", "\t\n", None])
async def test_gather_project_text_empty_project_returns_immediately_without_thread(
    monkeypatch, project_name
):
    async def fail_to_thread(*args, **kwargs):
        raise AssertionError("asyncio.to_thread should not be called for empty/whitespace project_name")

    monkeypatch.setattr(asyncio, "to_thread", fail_to_thread)

    result = await translation_helpers._gather_project_text(project_name)
    assert result == []


@pytest.mark.asyncio
async def test_gather_project_text_executes_storage_calls_on_worker_thread(monkeypatch):
    loop_thread_id = threading.get_ident()
    observed_threads: dict[str, list[int]] = {"list_episodes": [], "load_episode": []}

    def fake_list_episodes(project_name: str):
        observed_threads["list_episodes"].append(threading.get_ident())
        return ["  S01E01  ", "", "S01E02"]

    def fake_load_episode(project_name: str, ep_name: str):
        observed_threads["load_episode"].append(threading.get_ident())
        return {
            "data": [
                {"original": f"{ep_name} line 1"},
                {"original": f"{ep_name} line 2"},
            ]
        }

    monkeypatch.setattr(storage, "list_episodes", fake_list_episodes)
    monkeypatch.setattr(storage, "load_episode", fake_load_episode)

    lines = await translation_helpers._gather_project_text("DemoShow")

    assert lines == ["S01E01 line 1", "S01E01 line 2", "S01E02 line 1", "S01E02 line 2"]
    assert len(observed_threads["list_episodes"]) == 1
    assert len(observed_threads["load_episode"]) == 2
    assert all(tid != loop_thread_id for tid in observed_threads["list_episodes"])
    assert all(tid != loop_thread_id for tid in observed_threads["load_episode"])


@pytest.mark.asyncio
async def test_gather_project_text_explicit_episodes_preserve_order_and_strip_whitespace(monkeypatch):
    def fail_list_episodes(project_name: str):
        raise AssertionError("list_episodes should not be called when episode_names is provided")

    loaded_order: list[str] = []

    def fake_load_episode(project_name: str, ep_name: str):
        loaded_order.append(ep_name)
        return {"data": [{"original": f"text-{ep_name}"}]}

    monkeypatch.setattr(storage, "list_episodes", fail_list_episodes)
    monkeypatch.setattr(storage, "load_episode", fake_load_episode)

    lines = await translation_helpers._gather_project_text(
        "DemoShow", ["  S01E03 ", "", "   ", None, "S01E01"]
    )

    assert loaded_order == ["S01E03", "S01E01"]
    assert lines == ["text-S01E03", "text-S01E01"]


@pytest.mark.asyncio
async def test_gather_project_text_skips_failing_episode_with_warning(monkeypatch, caplog):
    def fake_load_episode(project_name: str, ep_name: str):
        if ep_name == "S01E02":
            raise RuntimeError("corrupt json")
        return {"data": [{"original": f"ok-{ep_name}"}]}

    monkeypatch.setattr(storage, "load_episode", fake_load_episode)

    with caplog.at_level(logging.WARNING, logger="services.translation.helpers"):
        lines = await translation_helpers._gather_project_text(
            "DemoShow", ["S01E01", "S01E02", "S01E03"]
        )

    assert lines == ["ok-S01E01", "ok-S01E03"]
    assert any(
        "Failed to load episode 'S01E02' in _gather_project_text: corrupt json" in rec.message
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_gather_project_text_raw_srt_fallback_runs_off_event_loop(monkeypatch):
    loop_thread_id = threading.get_ident()
    observed_threads: list[tuple[str, int]] = []
    clean_calls: list[tuple[str, str, str, str]] = []

    def fake_load_episode(project_name: str, ep_name: str):
        observed_threads.append(("load_episode", threading.get_ident()))
        return None

    def fake_original_exists(project_name: str, ep_name: str):
        observed_threads.append(("original_subtitle_exists", threading.get_ident()))
        return True

    def fake_load_original(project_name: str, ep_name: str):
        observed_threads.append(("load_original_subtitle", threading.get_ident()))
        return "1\n00:00:01,000 --> 00:00:02,000\nHello raw\n", "srt"

    def fake_import_and_clean(project_name: str, ep_name: str, content: str, filename: str = None):
        observed_threads.append(("import_and_clean_srt", threading.get_ident()))
        clean_calls.append((project_name, ep_name, content, filename))
        return {"data": [{"original": "Hello raw"}]}

    monkeypatch.setattr(storage, "load_episode", fake_load_episode)
    monkeypatch.setattr(storage, "original_subtitle_exists", fake_original_exists)
    monkeypatch.setattr(storage, "load_original_subtitle", fake_load_original)
    monkeypatch.setattr(source_clean, "import_and_clean_srt", fake_import_and_clean)

    lines = await translation_helpers._gather_project_text("DemoShow", ["S01E01"])

    assert lines == ["Hello raw"]
    assert len(clean_calls) == 1
    assert clean_calls[0][0] == "DemoShow"
    assert clean_calls[0][1] == "S01E01"
    assert clean_calls[0][3] == "S01E01.srt"
    assert len(observed_threads) == 4
    assert all(tid != loop_thread_id for _, tid in observed_threads)


# ---------------------------------------------------------------------------
# 3. Event-Loop Heartbeat Regression Tests
# ---------------------------------------------------------------------------

def _create_parsed_fixture(projects_dir: Path, project_name: str, num_episodes: int, cues_per_ep: int):
    proj_dir = projects_dir / project_name
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "project.json").write_text(
        json.dumps({"target_language": "Greek"}), encoding="utf-8"
    )
    for ep_idx in range(1, num_episodes + 1):
        ep_name = f"S01E{ep_idx:03d}"
        ep_dir = proj_dir / "episodes" / ep_name
        ep_dir.mkdir(parents=True, exist_ok=True)
        cues = [
            {
                "index": i + 1,
                "timecode": f"00:{(i // 60) % 60:02d}:{i % 60:02d},000 --> 00:{(i // 60) % 60:02d}:{i % 60:02d},900",
                "original": f"Episode {ep_idx} line {i + 1}: Sample subtitle dialogue.",
                "translated": "",
                "translations": {},
                "src_hash": f"{ep_idx:04x}{i:012x}",
            }
            for i in range(cues_per_ep)
        ]
        (ep_dir / "data.json").write_text(json.dumps({"data": cues}), encoding="utf-8")


def _create_raw_srt_fixture(projects_dir: Path, project_name: str, num_episodes: int, cues_per_ep: int):
    proj_dir = projects_dir / project_name
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "project.json").write_text(
        json.dumps({"target_language": "Greek"}), encoding="utf-8"
    )
    for ep_idx in range(1, num_episodes + 1):
        ep_name = f"S01E{ep_idx:03d}"
        blocks = []
        for i in range(cues_per_ep):
            mm = (i // 60) % 60
            ss = i % 60
            blocks.append(
                f"{i + 1}\n"
                f"00:{mm:02d}:{ss:02d},000 --> 00:{mm:02d}:{ss:02d},900\n"
                f"Episode {ep_idx} raw line {i + 1}: Sample raw SRT subtitle.\n"
            )
        storage.save_original_subtitle(
            project_name,
            ep_name,
            "\n".join(blocks),
            filename=f"{ep_name}.srt",
            write_metadata=False,
        )


@pytest.mark.asyncio
@pytest.mark.timing
async def test_gather_project_text_parsed_episodes_heartbeat_lag_stays_low(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)

    _create_parsed_fixture(projects_dir, "parsed_5", num_episodes=5, cues_per_ep=50)

    # Inject deterministic GIL-releasing blocking latency (5 x 50ms = 250ms total)
    # around real disk reads so an un-offloaded regression reliably stalls >=250ms
    # without triggering heavy pure-Python GIL/GC pauses on shared CI runners.
    real_load_episode = storage.load_episode

    def slow_load_episode(project_name: str, ep_name: str):
        time.sleep(0.05)
        return real_load_episode(project_name, ep_name)

    monkeypatch.setattr(storage, "load_episode", slow_load_episode)

    lines, max_lag_ms = await _measure_max_loop_lag_ms(
        translation_helpers._gather_project_text("parsed_5"),
        interval=0.005,
    )

    assert len(lines) == 5 * 50
    assert lines[0] == "Episode 1 line 1: Sample subtitle dialogue."
    assert lines[-1] == "Episode 5 line 50: Sample subtitle dialogue."
    assert max_lag_ms < stall_limit_ms(50.0), f"_gather_project_text stalled event loop by {max_lag_ms:.2f} ms on parsed episodes"


@pytest.mark.asyncio
@pytest.mark.timing
async def test_gather_project_text_raw_srt_fallback_heartbeat_lag_stays_low(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)

    _create_raw_srt_fixture(projects_dir, "raw_4", num_episodes=4, cues_per_ep=50)

    # Inject deterministic GIL-releasing blocking latency (4 x 60ms = 240ms total)
    # around real import_and_clean_srt calls so an un-offloaded regression reliably
    # stalls >=240ms without saturating the GIL/GC during full-suite CI runs.
    real_import_and_clean = source_clean.import_and_clean_srt

    def slow_import_and_clean(*args, **kwargs):
        time.sleep(0.06)
        return real_import_and_clean(*args, **kwargs)

    monkeypatch.setattr(source_clean, "import_and_clean_srt", slow_import_and_clean)

    result, max_lag_ms = await _measure_max_loop_lag_ms(
        translation_helpers._gather_project_text("raw_4"),
        interval=0.005,
    )

    assert isinstance(result, list)
    # Confirm raw SRT fallback ran import_and_clean_srt and persisted data.json off-loop
    assert (projects_dir / "raw_4" / "episodes" / "S01E001" / "data.json").exists()
    assert (projects_dir / "raw_4" / "episodes" / "S01E004" / "data.json").exists()
    assert max_lag_ms < stall_limit_ms(50.0), f"_gather_project_text stalled event loop by {max_lag_ms:.2f} ms on raw SRT episodes"
