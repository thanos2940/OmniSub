"""Regression and event-loop heartbeat tests for backup upload I/O offloading.

Verifies that ``inspect_backup`` and ``import_backup`` offload archive spooling,
temporary file cleanup, and config store disk/lock I/O to worker threads so the
FastAPI asyncio event loop stays responsive during large backup uploads and
under ``storage._config_lock`` contention.
"""

import ast
import asyncio
import io
import json
import tempfile
import threading
import time
from pathlib import Path

import pytest
from fastapi import UploadFile

from routers import backup as backup_router
from utils import storage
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
    if isinstance(func, ast.Name) and func.id in ("_spool_upload_to_temp", "_unlink_temp_file"):
        return f"{func.id}()"
    if isinstance(func, ast.Attribute):
        if isinstance(func.value, ast.Name):
            if func.value.id == "tempfile" and func.attr == "NamedTemporaryFile":
                return "tempfile.NamedTemporaryFile()"
            if func.value.id == "shutil" and func.attr == "copyfileobj":
                return "shutil.copyfileobj()"
            if func.value.id == "storage" and func.attr in (
                "load_global_config",
                "save_global_config",
                "load_config_and_state",
            ):
                return f"storage.{func.attr}()"
        if func.attr == "unlink":
            return "*.unlink()"
    return None


def test_no_direct_blocking_io_calls_in_backup_upload_handlers():
    rel_path = "routers/backup.py"
    source = (BACKEND_ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel_path)

    target_handlers = {"inspect_backup", "import_backup"}
    found_handlers = set()
    violations = []

    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name in target_handlers:
            found_handlers.add(node.name)
            for call in _iter_async_body_calls(node):
                reason = _is_forbidden_direct_call(call)
                if reason:
                    violations.append(f"{rel_path}:{node.name} line {call.lineno}: {reason}")

    assert found_handlers == target_handlers
    assert not violations, "Direct blocking calls found in backup upload handlers:\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# Heartbeat & Contention Helpers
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


def _hold_config_lock_in_thread(duration_s: float = 0.15) -> threading.Thread:
    """Acquire ``storage._config_lock`` in a background thread and hold it for ``duration_s``."""
    acquired = threading.Event()

    def _holder():
        with storage._config_lock:
            acquired.set()
            time.sleep(duration_s)

    thread = threading.Thread(target=_holder, daemon=True)
    thread.start()
    assert acquired.wait(timeout=2.0), "Background thread failed to acquire storage._config_lock"
    return thread


class _SlowUploadStream:
    """File-like stream that emits a large payload with deterministic blocking read latency."""

    def __init__(self, total_bytes: int, chunk_sleep_s: float = 0.04, sleeps: int = 4):
        self._remaining = total_bytes
        self._sleep_interval = max(1, total_bytes // sleeps)
        self._bytes_since_sleep = 0
        self._chunk_sleep_s = chunk_sleep_s
        self._sleeps_left = sleeps

    def read(self, size: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        n = self._remaining if size is None or size < 0 else min(size, self._remaining)
        if self._sleeps_left > 0 and self._bytes_since_sleep == 0:
            time.sleep(self._chunk_sleep_s)
            self._sleeps_left -= 1
        self._remaining -= n
        self._bytes_since_sleep += n
        if self._bytes_since_sleep >= self._sleep_interval:
            self._bytes_since_sleep = 0
        return b"\xab" * n


# ---------------------------------------------------------------------------
# 2. Event-Loop Responsiveness Under Large Upload Staging & Config Lock Hold
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.timing
async def test_inspect_backup_does_not_stall_event_loop_during_large_upload(monkeypatch):
    seen_paths: list[Path] = []
    seen_sizes: list[int] = []

    def fake_inspect(path: Path):
        seen_paths.append(path)
        seen_sizes.append(path.stat().st_size)
        return {"valid": True, "manifest": {"project_count": 0}}

    monkeypatch.setattr(backup_router, "inspect_migration_bundle", fake_inspect)

    # 32 MiB payload with 4 x 40ms blocking reads -> >=160ms stall if run on the event loop
    payload_size = 32 * 1024 * 1024
    upload = UploadFile(file=_SlowUploadStream(payload_size, chunk_sleep_s=0.04, sleeps=4), filename="large.zip")

    result, max_lag_ms = await _measure_max_loop_lag_ms(backup_router.inspect_backup(file=upload))

    assert result["valid"] is True
    assert seen_sizes == [payload_size]
    assert len(seen_paths) == 1 and not seen_paths[0].exists()
    assert max_lag_ms < stall_limit_ms(30.0), f"inspect_backup stalled event loop by {max_lag_ms:.2f} ms"


@pytest.mark.asyncio
@pytest.mark.timing
async def test_import_backup_does_not_stall_event_loop_during_upload_and_config_lock_hold(
    tmp_path: Path, monkeypatch
):
    from services.update_service import update_service

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"queue_worker_paused": False}), encoding="utf-8")
    monkeypatch.setattr(storage, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(update_service, "has_active_jobs", lambda: False)
    restarts = []
    monkeypatch.setattr(update_service, "trigger_restart", lambda delay_seconds=1.0: restarts.append(delay_seconds))

    seen_paths: list[Path] = []

    def fake_import(zip_path: Path, remap_unc_to_local: bool, path_replacements: list):
        seen_paths.append(zip_path)
        assert zip_path.is_file()
        return {"status": "success", "projects_restored": 1}

    monkeypatch.setattr(backup_router, "import_migration_bundle", fake_import)

    # 16 MiB throttled upload (~120ms blocking copy) + 150ms _config_lock contention
    upload = UploadFile(file=_SlowUploadStream(16 * 1024 * 1024, chunk_sleep_s=0.03, sleeps=4), filename="large.zip")

    holder = _hold_config_lock_in_thread(duration_s=0.15)
    try:
        result, max_lag_ms = await _measure_max_loop_lag_ms(
            backup_router.import_backup(
                file=upload,
                remap_unc_to_local=True,
                convert_unc_paths=None,
                path_replacements_json="[]",
            )
        )
    finally:
        holder.join(timeout=2.0)

    assert result["status"] == "success"
    assert restarts == [1.5]
    assert len(seen_paths) == 1 and not seen_paths[0].exists()
    saved_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert saved_cfg["queue_worker_paused"] is False
    assert max_lag_ms < stall_limit_ms(30.0), f"import_backup stalled event loop by {max_lag_ms:.2f} ms"


# ---------------------------------------------------------------------------
# 3. Error-Handling & Cleanup Edge Cases
# ---------------------------------------------------------------------------

def test_spool_upload_to_temp_unlinks_partial_file_on_copy_error(monkeypatch):
    created_paths: list[Path] = []
    real_ntf = tempfile.NamedTemporaryFile

    def tracking_ntf(*args, **kwargs):
        f = real_ntf(*args, **kwargs)
        created_paths.append(Path(f.name))
        return f

    monkeypatch.setattr(backup_router.tempfile, "NamedTemporaryFile", tracking_ntf)

    class _FailingStream:
        def __init__(self):
            self._calls = 0

        def read(self, size: int = -1) -> bytes:
            self._calls += 1
            if self._calls == 1:
                return b"partial-data"
            raise OSError("simulated disk read failure")

    with pytest.raises(OSError, match="simulated disk read failure"):
        backup_router._spool_upload_to_temp(_FailingStream(), ".zip")

    assert len(created_paths) == 1
    assert not created_paths[0].exists(), "Partial temp file must be removed when copy fails"


@pytest.mark.asyncio
async def test_import_backup_unlinks_temp_and_skips_restore_when_pause_fails(monkeypatch):
    from services.update_service import update_service

    monkeypatch.setattr(update_service, "has_active_jobs", lambda: False)

    created_paths: list[Path] = []
    real_spool = backup_router._spool_upload_to_temp

    def tracking_spool(file_obj, suffix: str) -> Path:
        p = real_spool(file_obj, suffix)
        created_paths.append(p)
        return p

    monkeypatch.setattr(backup_router, "_spool_upload_to_temp", tracking_spool)
    monkeypatch.setattr(storage, "load_global_config", lambda: {"queue_worker_paused": False})

    save_calls = []

    def failing_save(new_cfg):
        save_calls.append(new_cfg)
        raise RuntimeError("config write failed")

    monkeypatch.setattr(storage, "save_global_config", failing_save)

    upload = UploadFile(file=io.BytesIO(b"zip-bytes"), filename="bundle.zip")

    with pytest.raises(RuntimeError, match="config write failed"):
        await backup_router.import_backup(
            file=upload,
            remap_unc_to_local=True,
            convert_unc_paths=None,
            path_replacements_json="[]",
        )

    assert save_calls == [{"queue_worker_paused": True}], "Should not attempt to restore was_paused if pausing failed"
    assert len(created_paths) == 1
    assert not created_paths[0].exists(), "Spooled temp file must still be unlinked when pausing fails"
