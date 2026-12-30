"""Tests for GET /api/backup/estimate router TTL cache, weak ETags, single-flight
locking, import invalidation, lightweight projects scan, and translation_memory
early-exit.
"""

import asyncio
import json
import os
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import backup as backup_router
from services import backup_service
from services.backup_service import (
    _estimate_projects,
    _scan_projects,
    create_migration_bundle,
    get_backup_estimate,
)
from utils import paths


@pytest.fixture(autouse=True)
def reset_estimate_cache():
    backup_router.invalidate_estimate_cache()
    yield
    backup_router.invalidate_estimate_cache()


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(backup_router.router)
    return TestClient(app)


def _populate_library(base_dir: Path, num_projects: int = 2, eps_per_project: int = 2) -> None:
    projects_dir = base_dir / "projects"
    for p_idx in range(num_projects):
        proj_dir = projects_dir / f"Show_{p_idx}"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "project.json").write_text(
            json.dumps({"title": f"Show {p_idx}"}), encoding="utf-8"
        )
        (proj_dir / "ignored.BAK").write_text("backup junk", encoding="utf-8")
        # Project-level original.* is NOT inside an episode folder so it belongs in compact too
        (proj_dir / "original.txt").write_text("project-level file", encoding="utf-8")

        for e_idx in range(eps_per_project):
            ep_dir = proj_dir / "episodes" / f"S01E{e_idx + 1:02d}"
            ep_dir.mkdir(parents=True, exist_ok=True)
            (ep_dir / "metadata.json").write_text(
                json.dumps({"ep": e_idx + 1}), encoding="utf-8"
            )
            (ep_dir / "translated.el.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")
            (ep_dir / "original.srt").write_text("source subtitle content", encoding="utf-8")
            (ep_dir / "Original_Backup.ass").write_text("source backup subtitle", encoding="utf-8")
            (ep_dir / "draft.bak").write_text("ignored bak file", encoding="utf-8")

            nested_backup = ep_dir / "backups"
            nested_backup.mkdir(exist_ok=True)
            # Nested original.srt inside a subfolder of an episode is NOT episode root
            (nested_backup / "original.srt").write_text("nested backup copy", encoding="utf-8")

            ws = ep_dir / "agent_workspace"
            ws.mkdir(exist_ok=True)
            (ws / "scratch.json").write_text("ignored workspace", encoding="utf-8")

    (base_dir / "config.json").write_text(json.dumps({"queue_worker_paused": False}), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Lightweight _estimate_projects parity with _scan_projects
# ---------------------------------------------------------------------------

def test_estimate_projects_matches_scan_projects_counts_and_sizes(tmp_path: Path):
    """_estimate_projects produces identical counts and byte totals as _scan_projects."""
    _populate_library(tmp_path, num_projects=3, eps_per_project=2)
    # Add an empty project and a project with an agent_workspace at project root
    (tmp_path / "projects" / "EmptyShow").mkdir(parents=True)
    ws_root = tmp_path / "projects" / "Show_0" / "agent_workspace"
    ws_root.mkdir(parents=True)
    (ws_root / "scratch.txt").write_text("should be pruned", encoding="utf-8")

    projects_dir = tmp_path / "projects"

    scan_proj_count, scan_ep_count, scan_files = _scan_projects(projects_dir)
    scan_full = sum(fp.stat().st_size for fp, _ in scan_files)
    scan_compact = sum(fp.stat().st_size for fp, is_src in scan_files if not is_src)

    est_proj_count, est_ep_count, est_compact, est_full = _estimate_projects(projects_dir)

    assert est_proj_count == scan_proj_count == 4
    assert est_ep_count == scan_ep_count == 6
    assert est_full == scan_full
    assert est_compact == scan_compact
    assert est_full > est_compact  # original.* / original_backup.* excluded from compact


# ---------------------------------------------------------------------------
# 2. translation_memory/ early-exit when include_tm=False
# ---------------------------------------------------------------------------

def test_get_backup_estimate_tm_early_exit_stops_after_first_file(tmp_path: Path, monkeypatch):
    """With include_tm=False, os.walk on translation_memory/ stops as soon as one file is seen."""
    _populate_library(tmp_path, num_projects=1, eps_per_project=1)
    tm_dir = tmp_path / "translation_memory"
    for idx in range(25):
        sub = tm_dir / f"table_{idx:02d}.lance" / "data"
        sub.mkdir(parents=True)
        for f_idx in range(10):
            (sub / f"part_{f_idx}.lance").write_bytes(b"x" * 64)

    tm_dirs_yielded = 0
    real_walk = os.walk

    def spy_walk(top, *args, **kwargs):
        nonlocal tm_dirs_yielded
        is_tm = Path(top) == tm_dir
        gen = real_walk(top, *args, **kwargs)
        if not is_tm:
            yield from gen
            return
        for entry in gen:
            tm_dirs_yielded += 1
            yield entry

    monkeypatch.setattr(backup_service.os, "walk", spy_walk)

    est = get_backup_estimate(data_dir=tmp_path, include_tm=False)
    assert est["has_translation_memory"] is True
    # Total directories in tm_dir is 1 + 25*2 = 51; early exit must stop on the first directory with files (<= 4)
    assert tm_dirs_yielded <= 4, f"Expected early exit in translation_memory/, walked {tm_dirs_yielded} dirs"

    # With include_tm=True, all subdirectories must still be walked and summed
    tm_dirs_yielded = 0
    est_with_tm = get_backup_estimate(data_dir=tmp_path, include_tm=True)
    assert est_with_tm["has_translation_memory"] is True
    assert tm_dirs_yielded == 51
    assert est_with_tm["full_size_bytes"] == est["full_size_bytes"] + (25 * 10 * 64)
    assert est_with_tm["compact_size_bytes"] == est["compact_size_bytes"] + (25 * 10 * 64)


def test_get_backup_estimate_empty_tm_dir_sets_has_tm_false(tmp_path: Path):
    """An empty translation_memory/ tree (even with empty subdirs) reports has_translation_memory=False."""
    _populate_library(tmp_path, num_projects=1, eps_per_project=1)
    (tmp_path / "translation_memory" / "empty_sub").mkdir(parents=True)

    est = get_backup_estimate(data_dir=tmp_path, include_tm=False)
    assert est["has_translation_memory"] is False


# ---------------------------------------------------------------------------
# 3. Router TTL cache, payload parity, weak ETag / 304, and TTL expiry
# ---------------------------------------------------------------------------

def test_router_estimate_caches_within_ttl_and_returns_weak_etag_304(tmp_path: Path, monkeypatch):
    """GET /api/backup/estimate caches for 30s, returns identical payloads, and supports weak ETag 304."""
    _populate_library(tmp_path, num_projects=2, eps_per_project=2)
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)

    scan_calls = 0
    real_estimate = backup_service.get_backup_estimate

    def spy_estimate(*args, **kwargs):
        nonlocal scan_calls
        scan_calls += 1
        return real_estimate(*args, **kwargs)

    monkeypatch.setattr(backup_router, "get_backup_estimate", spy_estimate)

    client = _make_client()

    # 1. Cold cache miss -> 200 + weak ETag
    r1 = client.get("/api/backup/estimate")
    assert r1.status_code == 200
    etag = r1.headers.get("etag")
    assert etag and etag.startswith('W/"') and etag.endswith('"')
    payload1 = r1.json()
    assert payload1["project_count"] == 2
    assert payload1["episode_count"] == 4
    assert scan_calls == 1

    # 2. Warm cache hit without If-None-Match -> 200 with identical payload and ETag, no rescan
    r2 = client.get("/api/backup/estimate")
    assert r2.status_code == 200
    assert r2.headers.get("etag") == etag
    assert r2.json() == payload1
    assert scan_calls == 1

    # 3. Warm cache hit with matching If-None-Match -> 304 with empty body, no rescan
    r3 = client.get("/api/backup/estimate", headers={"If-None-Match": etag})
    assert r3.status_code == 304
    assert not r3.content
    assert r3.headers.get("etag") == etag
    assert scan_calls == 1

    # 4. Warm cache hit with stale If-None-Match -> 200 with fresh ETag, still no rescan
    r4 = client.get("/api/backup/estimate", headers={"If-None-Match": 'W/"stale-tag"'})
    assert r4.status_code == 200
    assert r4.headers.get("etag") == etag
    assert r4.json() == payload1
    assert scan_calls == 1

    # 5. After TTL expiry (> 30s), cache misses and runs a fresh scan
    backup_router._estimate_cache["ts"] -= backup_router._ESTIMATE_TTL + 1.0
    r5 = client.get("/api/backup/estimate")
    assert r5.status_code == 200
    assert r5.json() == payload1
    assert scan_calls == 2


# ---------------------------------------------------------------------------
# 4. Single-flight locking under concurrent requests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_estimate_single_flight_lock_deduplicates_concurrent_scans(tmp_path: Path, monkeypatch):
    """Concurrent GET /api/backup/estimate requests run only one filesystem scan."""
    _populate_library(tmp_path, num_projects=1, eps_per_project=1)
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)

    scan_calls = 0
    started = threading.Event()
    release = threading.Event()
    real_estimate = backup_service.get_backup_estimate

    def slow_estimate(*args, **kwargs):
        nonlocal scan_calls
        scan_calls += 1
        started.set()
        assert release.wait(timeout=2.0)
        return real_estimate(*args, **kwargs)

    monkeypatch.setattr(backup_router, "get_backup_estimate", slow_estimate)

    t1 = asyncio.create_task(backup_router.estimate_backup())
    await asyncio.to_thread(started.wait, 2.0)
    t2 = asyncio.create_task(backup_router.estimate_backup())
    t3 = asyncio.create_task(backup_router.estimate_backup())
    await asyncio.sleep(0.02)
    release.set()

    res1, res2, res3 = await asyncio.gather(t1, t2, t3)
    assert scan_calls == 1
    assert res1 == res2 == res3
    assert res1["project_count"] == 1


# ---------------------------------------------------------------------------
# 5. Cache invalidation on POST /api/backup/import
# ---------------------------------------------------------------------------

def test_import_backup_invalidates_estimate_cache_immediately(tmp_path: Path, monkeypatch):
    """POST /api/backup/import clears the cached estimate so the next GET sees restored counts."""
    from services.update_service import update_service

    live_dir = tmp_path / "live_data"
    live_dir.mkdir()
    _populate_library(live_dir, num_projects=1, eps_per_project=1)

    bundle_src = tmp_path / "bundle_source"
    bundle_src.mkdir()
    _populate_library(bundle_src, num_projects=3, eps_per_project=2)
    bundle_zip = tmp_path / "restore_bundle.zip"
    create_migration_bundle(output_path=bundle_zip, mode="compact", data_dir=bundle_src)

    monkeypatch.setattr(paths, "DATA_DIR", live_dir)
    monkeypatch.setattr(paths, "PROJECTS_DIR", live_dir / "projects")
    monkeypatch.setattr(update_service, "has_active_jobs", lambda: False)
    monkeypatch.setattr(update_service, "trigger_restart", lambda delay_seconds=1.0: None)

    client = _make_client()

    # Populate cache before import
    before = client.get("/api/backup/estimate")
    assert before.status_code == 200
    before_etag = before.headers["etag"]
    assert before.json()["project_count"] == 1
    assert before.json()["episode_count"] == 1

    # Import a bundle with 3 projects and 6 episodes
    import_resp = client.post(
        "/api/backup/import",
        files={"file": ("restore_bundle.zip", bundle_zip.read_bytes(), "application/zip")},
        data={"remap_unc_to_local": "false", "path_replacements_json": "[]"},
    )
    assert import_resp.status_code == 200
    assert import_resp.json()["status"] == "success"

    # Immediately fetch estimate with the old ETag -> must NOT return 304 or stale 1-project data
    after = client.get("/api/backup/estimate", headers={"If-None-Match": before_etag})
    assert after.status_code == 200
    assert after.headers["etag"] != before_etag
    after_data = after.json()
    assert after_data["project_count"] == 3
    assert after_data["episode_count"] == 6


@pytest.mark.asyncio
async def test_invalidation_during_inflight_scan_prevents_stale_cache_write(tmp_path: Path, monkeypatch):
    """If invalidate_estimate_cache() runs while a scan is in flight, the stale result is not cached."""
    _populate_library(tmp_path, num_projects=1, eps_per_project=1)
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)

    scan_calls = 0
    started = threading.Event()
    release = threading.Event()

    def controlled_estimate(*args, **kwargs):
        nonlocal scan_calls
        scan_calls += 1
        if scan_calls == 1:
            started.set()
            assert release.wait(timeout=2.0)
            return {"project_count": 1, "episode_count": 1}
        return {"project_count": 5, "episode_count": 10}

    monkeypatch.setattr(backup_router, "get_backup_estimate", controlled_estimate)

    task = asyncio.create_task(backup_router.estimate_backup())
    await asyncio.to_thread(started.wait, 2.0)
    # Invalidate while the first scan is still running
    backup_router.invalidate_estimate_cache()
    release.set()

    first = await task
    assert first["project_count"] == 1
    assert backup_router._estimate_cache["data"] is None

    second = await backup_router.estimate_backup()
    assert scan_calls == 2
    assert second["project_count"] == 5
