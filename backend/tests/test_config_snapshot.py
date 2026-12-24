"""Tests for lock-free cached config snapshots with separated write lock."""

import asyncio
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from utils import storage
from utils.storage_modules import config_store
from speed import stall_limit_ms


def test_sequential_loads_hit_snapshot_cache_with_at_most_one_json_read(tmp_path, monkeypatch):
    """1,000 sequential load_global_config calls perform at most 1 JSON file read when unchanged."""
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"target_language": "Greek", "custom_flag": True}), encoding="utf-8")
    monkeypatch.setattr(storage, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(config_store, "_config_snapshot", None)

    json_load_calls = 0
    real_json_load = json.load

    def counting_json_load(*args, **kwargs):
        nonlocal json_load_calls
        json_load_calls += 1
        return real_json_load(*args, **kwargs)

    monkeypatch.setattr(config_store.json, "load", counting_json_load)

    for _ in range(1000):
        cfg = storage.load_global_config()
        assert cfg["target_language"] == "Greek"
        assert cfg["custom_flag"] is True

    assert json_load_calls == 1
    snap = config_store._config_snapshot
    assert snap is not None
    assert isinstance(snap, tuple)
    assert snap.stat is not None
    assert len(snap.stat) == 3


def test_load_returns_fresh_copy_preserving_snapshot(tmp_path, monkeypatch):
    """Mutating the dict returned by load_global_config does not mutate the cached snapshot."""
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"target_language": "Greek"}), encoding="utf-8")
    monkeypatch.setattr(storage, "CONFIG_FILE", cfg_file)

    first = storage.load_global_config()
    first["target_language"] = "MUTATED"
    first["injected_key"] = "should_not_persist"

    second = storage.load_global_config()
    assert second["target_language"] == "Greek"
    assert "injected_key" not in second


def test_external_disk_overwrite_and_config_file_monkeypatch_invalidate_snapshot(tmp_path, monkeypatch):
    """Direct disk overwrites or redirecting storage.CONFIG_FILE immediately reload on next read."""
    cfg_a = tmp_path / "config_a.json"
    cfg_b = tmp_path / "config_b.json"
    cfg_a.write_text(json.dumps({"sonarr_url": "http://a:8989"}), encoding="utf-8")
    cfg_b.write_text(json.dumps({"sonarr_url": "http://b:8989"}), encoding="utf-8")

    monkeypatch.setattr(storage, "CONFIG_FILE", cfg_a)
    assert storage.load_global_config()["sonarr_url"] == "http://a:8989"

    # Overwrite cfg_a directly on disk with different content/size/mtime
    cfg_a.write_text(json.dumps({"sonarr_url": "http://a-updated:8989", "extra": 123}), encoding="utf-8")
    updated = storage.load_global_config()
    assert updated["sonarr_url"] == "http://a-updated:8989"
    assert updated["extra"] == 123

    # Redirect CONFIG_FILE to cfg_b
    monkeypatch.setattr(storage, "CONFIG_FILE", cfg_b)
    assert storage.load_global_config()["sonarr_url"] == "http://b:8989"


def test_missing_and_corrupt_config_return_defaults_with_none_stat(tmp_path, monkeypatch):
    """Missing or unparseable config.json returns defaults without crashing and records None stat."""
    cfg_file = tmp_path / "missing_config.json"
    monkeypatch.setattr(storage, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(config_store, "_config_snapshot", None)

    cfg = storage.load_global_config()
    assert isinstance(cfg, dict)
    assert "default_target_language" in cfg
    assert config_store._config_snapshot is not None
    assert config_store._config_snapshot.stat is None

    # Corrupt JSON
    cfg_file.write_text("{not valid json", encoding="utf-8")
    cfg_corrupt = storage.load_global_config()
    assert isinstance(cfg_corrupt, dict)
    assert "default_target_language" in cfg_corrupt
    assert config_store._config_snapshot.stat is None

    # Non-dict JSON
    cfg_file.write_text("[1, 2, 3]", encoding="utf-8")
    cfg_list = storage.load_global_config()
    assert isinstance(cfg_list, dict)
    assert config_store._config_snapshot.stat is None

    # Recover once valid JSON is written
    cfg_file.write_text(json.dumps({"sonarr_url": "http://recovered:8989"}), encoding="utf-8")
    cfg_ok = storage.load_global_config()
    assert cfg_ok["sonarr_url"] == "http://recovered:8989"
    assert config_store._config_snapshot.stat is not None


def test_writers_and_load_config_and_state_refresh_snapshot_and_global_config(tmp_path, monkeypatch):
    """save_global_config, delete_api_key, apply_config_migrations, and load_config_and_state keep snapshot in sync."""
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr(storage, "CONFIG_FILE", cfg_file)
    global_ref = config_store.GLOBAL_CONFIG

    # 1. save_global_config updates snapshot and GLOBAL_CONFIG in place
    storage.save_global_config({"api_key_obfuscated": "dGVzdA==", "sonarr_url": "http://s:8989"})
    assert config_store.GLOBAL_CONFIG is global_ref
    assert config_store.GLOBAL_CONFIG["api_key_obfuscated"] == "dGVzdA=="
    assert config_store._config_snapshot is not None
    assert config_store._config_snapshot.raw["api_key_obfuscated"] == "dGVzdA=="
    assert storage.load_global_config()["api_key_obfuscated"] == "dGVzdA=="

    # 2. delete_api_key uses shared writer helper and updates snapshot
    import routers.settings as settings_router

    app = FastAPI()
    app.include_router(settings_router.router)
    client = TestClient(app)
    resp = client.delete("/api/config/api-key")
    assert resp.status_code == 200
    assert "api_key_obfuscated" not in config_store.GLOBAL_CONFIG
    assert "api_key_obfuscated" not in config_store._config_snapshot.raw
    assert storage.load_global_config().get("api_key_obfuscated") in (None, "")
    assert storage.load_global_config()["sonarr_url"] == "http://s:8989"

    # 3. apply_config_migrations uses shared writer helper and updates snapshot
    from services import agent_cli
    from utils.config_migrations import apply_config_migrations

    monkeypatch.setattr(agent_cli, "engine_command", lambda e: ["agy"] if e == "antigravity" else None)
    cfg_file.write_text(json.dumps({"update_channel": "releases", "translation_engine": "model"}), encoding="utf-8")
    changes = apply_config_migrations()
    assert changes
    assert config_store.GLOBAL_CONFIG is global_ref
    assert config_store.GLOBAL_CONFIG["update_channel"] == "auto"
    assert config_store._config_snapshot.raw["update_channel"] == "auto"
    assert storage.load_global_config()["update_channel"] == "auto"

    # 4. load_config_and_state refreshes snapshot after backup restore replaces config.json
    cfg_file.write_text(json.dumps({"sonarr_url": "http://restored:8989"}), encoding="utf-8")
    config_store.load_config_and_state()
    assert config_store.GLOBAL_CONFIG is global_ref
    assert config_store.GLOBAL_CONFIG["sonarr_url"] == "http://restored:8989"
    assert config_store._config_snapshot.raw["sonarr_url"] == "http://restored:8989"
    assert storage.load_global_config()["sonarr_url"] == "http://restored:8989"


def test_concurrent_writers_persist_all_keys_without_data_loss(tmp_path, monkeypatch):
    """Eight threads running concurrent save_global_config merges persist all keys."""
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr(storage, "CONFIG_FILE", cfg_file)

    def worker(idx: int):
        for step in range(5):
            storage.save_global_config({f"k_{idx}_{step}": f"v_{idx}_{step}"})

    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = [ex.submit(worker, i) for i in range(8)]
        for f in futures:
            f.result()

    cfg = storage.load_global_config()
    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    for idx in range(8):
        for step in range(5):
            assert cfg[f"k_{idx}_{step}"] == f"v_{idx}_{step}"
            assert raw[f"k_{idx}_{step}"] == f"v_{idx}_{step}"


@pytest.mark.asyncio
@pytest.mark.timing
async def test_readers_and_event_loop_do_not_stall_during_slow_fsync(tmp_path, monkeypatch):
    """A 150 ms os.fsync delay in save_global_config causes zero lock wait in load_global_config
    and keeps event-loop heartbeat ticks far below the 150 ms delay."""
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"sonarr_url": "http://initial:8989"}), encoding="utf-8")
    monkeypatch.setattr(storage, "CONFIG_FILE", cfg_file)

    # Warm snapshot
    assert storage.load_global_config()["sonarr_url"] == "http://initial:8989"

    fsync_entered = threading.Event()
    real_fsync = os.fsync

    def slow_fsync(fd):
        fsync_entered.set()
        time.sleep(0.15)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", slow_fsync)

    max_tick_ms = 0.0
    read_latencies_ms = []
    stop_heartbeat = False

    async def heartbeat():
        nonlocal max_tick_ms
        last = time.perf_counter()
        while not stop_heartbeat:
            await asyncio.sleep(0.002)
            now = time.perf_counter()
            delta_ms = (now - last - 0.002) * 1000.0
            if delta_ms > max_tick_ms:
                max_tick_ms = delta_ms
            last = now

    async def reader_loop():
        while not stop_heartbeat:
            t0 = time.perf_counter()
            cfg = storage.load_global_config()
            read_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            assert cfg["sonarr_url"] in ("http://initial:8989", "http://updated:8989")
            await asyncio.sleep(0.001)

    hb_task = asyncio.create_task(heartbeat())
    rd_task = asyncio.create_task(reader_loop())

    try:
        save_task = asyncio.create_task(
            asyncio.to_thread(storage.save_global_config, {"sonarr_url": "http://updated:8989"})
        )
        # Wait until writer is actually inside slow os.fsync holding _config_lock
        while not fsync_entered.is_set():
            await asyncio.sleep(0.001)

        # Perform direct synchronous reads on the event loop while _config_lock is held
        for _ in range(20):
            t0 = time.perf_counter()
            cfg = storage.load_global_config()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            read_latencies_ms.append(elapsed_ms)
            assert cfg["sonarr_url"] == "http://initial:8989"
            assert elapsed_ms < 10.0
            await asyncio.sleep(0.002)

        await save_task
    finally:
        stop_heartbeat = True
        await asyncio.gather(hb_task, rd_task)

    # The save sleeps 150 ms in fsync: a blocked loop would show a gap of that size. The bound stays well under it
    # but above Windows' ~15.6 ms timer tick, which rounds every asyncio.sleep(0.002) up on its own.
    assert max_tick_ms < stall_limit_ms(50.0), f"Event loop heartbeat stalled for {max_tick_ms:.2f} ms"
    assert max(read_latencies_ms) < 10.0, f"Reader stalled for {max(read_latencies_ms):.2f} ms"
    # After save completes, reader immediately sees the updated value
    assert storage.load_global_config()["sonarr_url"] == "http://updated:8989"
