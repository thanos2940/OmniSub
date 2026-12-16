"""Tests for gating post-sync metadata_index backfill on an unpopulated index."""

import asyncio
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import main
from routers import integrations as integrations_router
from utils import metadata_index, storage
from utils.jobs_manager import create_job, jobs


SAMPLE_SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello World\n"


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    db_file = tmp_path / "test_index.db"
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(metadata_index, "DB_FILE", db_file)
    metadata_index._init()
    return tmp_path, projects_dir, db_file


def _seed_library(project: str = "PopulatedShow", episodes: int = 2) -> None:
    storage.create_project(project, {"show_name": project, "target_language": "Greek"})
    for idx in range(1, episodes + 1):
        ep = f"S01E{idx:02d}"
        storage.save_episode(
            project,
            ep,
            [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}],
            {"translated": False, "arr_has_target": False},
        )
        storage.save_original_subtitle(project, ep, SAMPLE_SRT, filename=f"{ep}.en.srt")


def _clear_episodes_index(db_file) -> None:
    conn = sqlite3.connect(db_file)
    conn.execute("DELETE FROM episodes_index")
    conn.commit()
    conn.close()


def _fetch_index_rows(db_file) -> list[dict]:
    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM episodes_index ORDER BY project, episode").fetchall()]
    conn.close()
    return rows


class _FakeSyncResult:
    def __init__(self, new_projects=0, new_episodes=0, updated_episodes=0, disabled_projects=0, errors=None):
        self.new_projects = new_projects
        self.new_episodes = new_episodes
        self.updated_episodes = updated_episodes
        self.disabled_projects = disabled_projects
        self.errors = errors or []

    def to_dict(self):
        return {
            "new_projects": self.new_projects,
            "new_episodes": self.new_episodes,
            "updated_episodes": self.updated_episodes,
            "disabled_projects": self.disabled_projects,
            "errors": self.errors,
        }


# ---------------------------------------------------------------------------
# 1. ensure_populated() helper and MetadataIndex wrapper
# ---------------------------------------------------------------------------


def test_ensure_populated_skips_backfill_when_populated(isolated_env, monkeypatch):
    _seed_library("ShowA", episodes=2)
    assert metadata_index.is_populated() is True

    backfill_mock = MagicMock(side_effect=AssertionError("metadata_index.backfill must not be called"))
    monkeypatch.setattr(metadata_index, "backfill", backfill_mock)

    assert metadata_index.ensure_populated() == 0
    assert metadata_index.get_metadata_index().ensure_populated() == 0
    assert not backfill_mock.called


def test_ensure_populated_runs_backfill_when_empty(isolated_env, monkeypatch):
    _, _, db_file = isolated_env
    _seed_library("ShowB", episodes=3)
    _clear_episodes_index(db_file)
    assert metadata_index.is_populated() is False

    backfill_calls = []
    orig_backfill = metadata_index.backfill

    def tracked_backfill():
        backfill_calls.append(True)
        return orig_backfill()

    monkeypatch.setattr(metadata_index, "backfill", tracked_backfill)

    restored = metadata_index.ensure_populated()
    assert restored == 3
    assert len(backfill_calls) == 1
    assert metadata_index.is_populated() is True
    assert len(_fetch_index_rows(db_file)) == 3

    # Subsequent call via MetadataIndex wrapper is a no-op.
    assert metadata_index.get_metadata_index().ensure_populated() == 0
    assert len(backfill_calls) == 1


# ---------------------------------------------------------------------------
# 2. Regression: _run_arr_sync & _scheduled_arr_sync_loop skip backfill when populated
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_arr_sync_skips_backfill_when_index_populated(isolated_env, monkeypatch):
    _seed_library("ManualSyncShow", episodes=2)
    assert metadata_index.is_populated() is True

    class FakeEngine:
        sonarr = object()
        radarr = object()

        async def full_sync(self, progress_callback=None):
            return _FakeSyncResult()

    monkeypatch.setattr(storage, "load_global_config", lambda: {})
    monkeypatch.setattr(integrations_router, "_build_arr_engine", lambda *a, **k: FakeEngine())

    backfill_mock = MagicMock(side_effect=AssertionError("metadata_index.backfill must not be called"))
    monkeypatch.setattr(metadata_index, "backfill", backfill_mock)

    caller_thread = threading.get_ident()
    ensure_threads = []
    orig_ensure = metadata_index.ensure_populated

    def tracked_ensure():
        ensure_threads.append(threading.get_ident())
        return orig_ensure()

    monkeypatch.setattr(metadata_index, "ensure_populated", tracked_ensure)

    job_id = create_job("arr_sync")
    await integrations_router._run_arr_sync(job_id, source="both")

    assert jobs[job_id].status == "completed"
    assert not backfill_mock.called
    assert len(ensure_threads) == 1
    assert ensure_threads[0] != caller_thread  # ran via asyncio.to_thread


@pytest.mark.asyncio
async def test_scheduled_arr_sync_loop_skips_backfill_when_index_populated(isolated_env, monkeypatch):
    _seed_library("ScheduledSyncShow", episodes=2)
    assert metadata_index.is_populated() is True

    sync_calls = 0

    class FakeEngine:
        async def full_sync(self):
            nonlocal sync_calls
            sync_calls += 1
            return SimpleNamespace(new_projects=0, new_episodes=0)

    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"arr_sync_interval": 1, "sonarr_enabled": True, "sonarr_api_key": "test-key"},
    )
    monkeypatch.setattr(integrations_router, "_build_arr_engine", lambda *a, **k: FakeEngine())

    backfill_mock = MagicMock(side_effect=AssertionError("metadata_index.backfill must not be called"))
    monkeypatch.setattr(metadata_index, "backfill", backfill_mock)

    caller_thread = threading.get_ident()
    ensure_threads = []
    orig_ensure = metadata_index.ensure_populated

    def tracked_ensure():
        ensure_threads.append(threading.get_ident())
        return orig_ensure()

    monkeypatch.setattr(metadata_index, "ensure_populated", tracked_ensure)

    real_sleep = asyncio.sleep

    async def fast_sleep(_seconds, *a, **k):
        await real_sleep(0)

    monkeypatch.setattr(main.asyncio, "sleep", fast_sleep)

    task = asyncio.create_task(main._scheduled_arr_sync_loop())
    try:
        for _ in range(200):
            if len(ensure_threads) >= 1:
                break
            await real_sleep(0.01)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert sync_calls >= 1
    assert len(ensure_threads) >= 1
    assert all(tid != caller_thread for tid in ensure_threads)
    assert not backfill_mock.called


@pytest.mark.asyncio
async def test_post_sync_index_error_is_swallowed(isolated_env, monkeypatch):
    _seed_library("ErrorSwallowShow", episodes=1)

    class FakeEngine:
        sonarr = object()
        radarr = object()

        async def full_sync(self, progress_callback=None):
            return _FakeSyncResult()

    monkeypatch.setattr(storage, "load_global_config", lambda: {})
    monkeypatch.setattr(integrations_router, "_build_arr_engine", lambda *a, **k: FakeEngine())
    monkeypatch.setattr(metadata_index, "ensure_populated", MagicMock(side_effect=RuntimeError("sqlite locked")))

    job_id = create_job("arr_sync")
    await integrations_router._run_arr_sync(job_id, source="both")

    assert jobs[job_id].status == "completed"


# ---------------------------------------------------------------------------
# 3. Recovery: cleared episodes_index triggers backfill after sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_arr_sync_recovers_empty_index(isolated_env, monkeypatch):
    _, _, db_file = isolated_env
    _seed_library("RecoverManualShow", episodes=3)
    _clear_episodes_index(db_file)
    assert metadata_index.is_populated() is False

    class FakeEngine:
        sonarr = object()
        radarr = object()

        async def full_sync(self, progress_callback=None):
            return _FakeSyncResult()

    monkeypatch.setattr(storage, "load_global_config", lambda: {})
    monkeypatch.setattr(integrations_router, "_build_arr_engine", lambda *a, **k: FakeEngine())

    backfill_calls = []
    orig_backfill = metadata_index.backfill

    def tracked_backfill():
        backfill_calls.append(True)
        return orig_backfill()

    monkeypatch.setattr(metadata_index, "backfill", tracked_backfill)

    job_id = create_job("arr_sync")
    await integrations_router._run_arr_sync(job_id, source="both")

    assert jobs[job_id].status == "completed"
    assert len(backfill_calls) == 1
    assert metadata_index.is_populated() is True
    rows = _fetch_index_rows(db_file)
    assert [(r["project"], r["episode"]) for r in rows] == [
        ("RecoverManualShow", "S01E01"),
        ("RecoverManualShow", "S01E02"),
        ("RecoverManualShow", "S01E03"),
    ]


@pytest.mark.asyncio
async def test_scheduled_arr_sync_loop_recovers_empty_index(isolated_env, monkeypatch):
    _, _, db_file = isolated_env
    _seed_library("RecoverScheduledShow", episodes=2)
    _clear_episodes_index(db_file)
    assert metadata_index.is_populated() is False

    class FakeEngine:
        async def full_sync(self):
            return SimpleNamespace(new_projects=0, new_episodes=0)

    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"arr_sync_interval": 1, "radarr_enabled": True, "radarr_api_key": "test-key"},
    )
    monkeypatch.setattr(integrations_router, "_build_arr_engine", lambda *a, **k: FakeEngine())

    backfill_calls = []
    orig_backfill = metadata_index.backfill

    def tracked_backfill():
        backfill_calls.append(True)
        return orig_backfill()

    monkeypatch.setattr(metadata_index, "backfill", tracked_backfill)

    real_sleep = asyncio.sleep

    async def fast_sleep(_seconds, *a, **k):
        await real_sleep(0)

    monkeypatch.setattr(main.asyncio, "sleep", fast_sleep)

    task = asyncio.create_task(main._scheduled_arr_sync_loop())
    try:
        for _ in range(200):
            if metadata_index.is_populated():
                break
            await real_sleep(0.01)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert len(backfill_calls) == 1
    rows = _fetch_index_rows(db_file)
    assert [(r["project"], r["episode"]) for r in rows] == [
        ("RecoverScheduledShow", "S01E01"),
        ("RecoverScheduledShow", "S01E02"),
    ]


# ---------------------------------------------------------------------------
# 4. Incremental integrity: storage helpers keep episodes_index accurate without backfill
# ---------------------------------------------------------------------------


def test_incremental_sync_mutations_keep_index_accurate_without_backfill(isolated_env, monkeypatch):
    _, _, db_file = isolated_env

    backfill_mock = MagicMock(side_effect=AssertionError("metadata_index.backfill must not be called"))
    monkeypatch.setattr(metadata_index, "backfill", backfill_mock)

    proj = "IncrementalShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})

    # 1. New episodes added during sync
    for ep in ("S01E01", "S01E02"):
        storage.save_episode(
            proj,
            ep,
            [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}],
            {"translated": False, "arr_has_target": False, "arr_sub_fingerprint": "fp-v1"},
        )
        storage.save_original_subtitle(proj, ep, SAMPLE_SRT, filename=f"{ep}.en.srt")

    assert metadata_index.is_populated() is True
    assert metadata_index.ensure_populated() == 0
    assert sorted(metadata_index.list_untranslated(proj)) == [(proj, "S01E01"), (proj, "S01E02")]
    assert metadata_index.count_translated(proj) == 0

    # 2. Updated episode (translated / target detected during sync)
    meta_ep1 = storage.load_episode_metadata(proj, "S01E01")
    meta_ep1.update(
        {
            "translated": True,
            "arr_has_target": True,
            "arr_sub_fingerprint": "fp-v1",
            "arr_translated_from_fingerprint": "fp-v1",
        }
    )
    storage.save_episode_metadata(proj, "S01E01", meta_ep1)

    assert metadata_index.list_untranslated(proj) == [(proj, "S01E02")]
    assert metadata_index.count_translated(proj) == 1

    # 2b. Updated episode with stale source fingerprint -> flagged untranslated again
    meta_ep1["arr_sub_fingerprint"] = "fp-v2"
    storage.save_episode_metadata(proj, "S01E01", meta_ep1)
    assert sorted(metadata_index.list_untranslated(proj)) == [(proj, "S01E01"), (proj, "S01E02")]

    # 3. Deleted episode pruned during sync
    assert storage.delete_episode(proj, "S01E02") is True
    assert metadata_index.list_untranslated(proj) == [(proj, "S01E01")]
    rows = _fetch_index_rows(db_file)
    assert [r["episode"] for r in rows] == ["S01E01"]

    # 4. Disabled project during sync
    pmeta = storage.load_project_metadata(proj)
    pmeta["arr_disabled"] = True
    storage.save_project_metadata(proj, pmeta)
    assert metadata_index.list_untranslated(proj) == []
    rows = _fetch_index_rows(db_file)
    assert rows[0]["disabled"] == 1

    # 4b. Re-enabled project during sync
    pmeta["arr_disabled"] = False
    storage.save_project_metadata(proj, pmeta)
    assert metadata_index.list_untranslated(proj) == [(proj, "S01E01")]
    rows = _fetch_index_rows(db_file)
    assert rows[0]["disabled"] == 0

    assert not backfill_mock.called
