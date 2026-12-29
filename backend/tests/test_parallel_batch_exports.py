"""Tests for parallelized batch exports, batch ZIP downloads, and review resolve-all.

Verifies:
1. Shared context caching: project metadata, global config, and media directory scans
   run once per batch in ``batch_export_to_path`` and ``resolve_all_review_items``.
2. ``batch_download`` loads ``storage.load_episode_metadata`` once per episode (not twice)
   and preserves exact ZIP member order and byte content even when workers finish out of order.
3. ``resolve_all_review_items`` cancels pending ``_export_tasks`` first, dispatches exports
   through ``run_in_export_executor`` (``omnisub-export`` threads), preserves
   ``delivered_episodes`` order, and isolates single-episode failures.
4. Byte-identical outputs vs sequential baseline and bounded concurrency
   (<= ``DEFAULT_EXPORT_MAX_WORKERS``).
5. Backward compatibility of single-episode helpers without optional cache arguments.
"""

import asyncio
import os
import threading
import time
import zipfile
from io import BytesIO
from pathlib import Path

import pytest

from routers import episodes as episodes_router
from routers import review as review_router
from routers.schemas import BatchDownloadRequest
from services.translation import export_formatter
from utils import storage
from utils.executors import DEFAULT_EXPORT_MAX_WORKERS


def _seed_season(
    tmp_path: Path,
    project_name: str,
    num_episodes: int = 8,
    *,
    stale_media: bool = False,
    needs_review: bool = False,
):
    """Create a multi-episode project with media files and source subtitles."""
    media_root = tmp_path / f"media_{project_name}"
    season_dir = media_root / "Season 01"
    season_dir.mkdir(parents=True, exist_ok=True)

    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "arr_path": str(media_root),
        },
    )

    ep_names = []
    media_files = {}
    for i in range(1, num_episodes + 1):
        ep = f"S01E{i:02d}"
        ep_names.append(ep)
        actual_media = season_dir / f"{project_name}.{ep}.mkv"
        actual_media.write_bytes(b"fake-video")
        media_files[ep] = actual_media

        # If stale_media is True, point arr_media_path at a non-existent path so
        # resolve_cross_share_media must fall back to scanning proj_meta["arr_path"].
        stored_media_path = (
            str(tmp_path / "stale_share" / "Season 01" / f"{project_name}.{ep}.mkv")
            if stale_media
            else str(actual_media)
        )

        line = {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": f"Hello episode {i}",
            "translated": f"Γεια επεισόδιο {i}",
            "translations": {"el": f"Γεια επεισόδιο {i}"},
        }
        if needs_review:
            line["needs_review"] = True
            line["review_issues"] = ["check"]

        storage.save_episode(
            project_name,
            ep,
            [line],
            {
                "arr_media_path": stored_media_path,
                "original_filename": f"{project_name}.{ep}.en.srt",
                "original_extension": ".srt",
            },
        )
        storage.save_original_subtitle(
            project_name,
            ep,
            f"1\n00:00:01,000 --> 00:00:03,000\nHello episode {i}\n",
            f"{project_name}.{ep}.en.srt",
        )

    return media_root, season_dir, ep_names, media_files


@pytest.mark.asyncio
async def test_batch_export_to_path_reuses_caches_bounds_workers_and_matches_baseline(
    tmp_path, monkeypatch
):
    # 1. Sequential baseline project
    _, base_season_dir, base_eps, _ = _seed_season(tmp_path, "BaselineExport", num_episodes=6)
    baseline_bytes = {}
    for ep in base_eps:
        ep_data = storage.load_episode("BaselineExport", ep)
        ep_meta = storage.load_episode_metadata("BaselineExport", ep) or {}
        out = export_formatter.auto_export_translated_subtitle(
            "BaselineExport", ep, ep_data["data"], ep_meta, force=True
        )
        assert out is not None
        baseline_bytes[ep] = Path(out).read_bytes()

    # 2. Parallel batch project with stale media paths (forces _scan_root_2level_cached)
    media_root, par_season_dir, ep_names, _ = _seed_season(
        tmp_path, "ParallelExport", num_episodes=8, stale_media=True
    )
    # Include one episode without translation and one missing episode to verify failed ordering
    storage.save_episode(
        "ParallelExport",
        "S01E09",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Untranslated", "translated": ""}],
        {"arr_media_path": str(par_season_dir / "ParallelExport.S01E09.mkv")},
    )
    request_eps = ep_names[:4] + ["S01E09", "S01E99"] + ep_names[4:]

    proj_meta_calls = 0
    global_cfg_calls = 0
    root_scandir_calls = 0
    active = 0
    peak_active = 0
    count_lock = threading.Lock()

    orig_load_proj = storage.load_project_metadata
    orig_load_cfg = storage.load_global_config
    orig_scandir = os.scandir
    orig_auto_export = episodes_router.auto_export_translated_subtitle

    def spy_load_proj(name):
        nonlocal proj_meta_calls
        if name == "ParallelExport":
            with count_lock:
                proj_meta_calls += 1
        return orig_load_proj(name)

    def spy_load_cfg():
        nonlocal global_cfg_calls
        with count_lock:
            global_cfg_calls += 1
        return orig_load_cfg()

    def spy_scandir(path="."):
        nonlocal root_scandir_calls
        if Path(path) == media_root:
            with count_lock:
                root_scandir_calls += 1
            time.sleep(0.03)
        return orig_scandir(path)

    def staggered_export(project_name, episode_name, parsed_srt, ep_meta, **kwargs):
        nonlocal active, peak_active
        with count_lock:
            active += 1
            if active > peak_active:
                peak_active = active
        try:
            # Earlier episodes sleep longer so workers finish out of order
            ep_num = int(episode_name[-2:])
            time.sleep(max(0.0, (10 - ep_num) * 0.008))
            return orig_auto_export(project_name, episode_name, parsed_srt, ep_meta, **kwargs)
        finally:
            with count_lock:
                active -= 1

    monkeypatch.setattr(storage, "load_project_metadata", spy_load_proj)
    monkeypatch.setattr(storage, "load_global_config", spy_load_cfg)
    monkeypatch.setattr(os, "scandir", spy_scandir)
    monkeypatch.setattr(episodes_router, "auto_export_translated_subtitle", staggered_export)

    res = await episodes_router.batch_export_to_path(
        "ParallelExport", BatchDownloadRequest(episodes=request_eps)
    )

    assert res["total"] == len(request_eps)
    assert res["exported"] == ep_names
    assert [f["name"] for f in res["failed"]] == ["S01E09", "S01E99"]
    assert res["failed"][0]["reason"] == "no translation"
    assert res["failed"][1]["reason"] == "not found"

    # Cache reuse assertions: N -> 1
    assert proj_meta_calls == 1
    assert global_cfg_calls == 1
    assert root_scandir_calls == 1

    # Concurrency ran in parallel and stayed bounded by DEFAULT_EXPORT_MAX_WORKERS
    assert 2 <= peak_active <= DEFAULT_EXPORT_MAX_WORKERS

    # Byte-identical subtitle output vs sequential baseline
    for ep in base_eps:
        par_file = par_season_dir / f"ParallelExport.{ep}.el.srt"
        assert par_file.exists()
        assert par_file.read_bytes() == baseline_bytes[ep]


@pytest.mark.asyncio
async def test_resolve_all_review_items_caches_export_executor_order_and_failure_isolation(
    tmp_path, monkeypatch, caplog
):
    media_root, season_dir, ep_names, _ = _seed_season(
        tmp_path, "ReviewBatch", num_episodes=8, stale_media=True, needs_review=True
    )

    # Seed pending debounced export tasks that must be cancelled up front
    cancelled_flags = {}

    async def _pending_task(ep):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled_flags[ep] = True
            raise

    for ep in ep_names[:3]:
        review_router._export_tasks[("ReviewBatch", ep)] = asyncio.create_task(_pending_task(ep))

    proj_meta_calls = 0
    global_cfg_calls = 0
    root_scandir_calls = 0
    observed_threads = []
    count_lock = threading.Lock()

    orig_load_proj = storage.load_project_metadata
    orig_load_cfg = storage.load_global_config
    orig_scandir = os.scandir
    orig_auto_export = export_formatter.auto_export_translated_subtitle

    def spy_load_proj(name):
        nonlocal proj_meta_calls
        if name == "ReviewBatch":
            with count_lock:
                proj_meta_calls += 1
        return orig_load_proj(name)

    def spy_load_cfg():
        nonlocal global_cfg_calls
        with count_lock:
            global_cfg_calls += 1
        return orig_load_cfg()

    def spy_scandir(path="."):
        nonlocal root_scandir_calls
        if Path(path) == media_root:
            with count_lock:
                root_scandir_calls += 1
            time.sleep(0.03)
        return orig_scandir(path)

    def wrapped_export(project_name, episode_name, parsed_srt, metadata, **kwargs):
        with count_lock:
            observed_threads.append(threading.current_thread().name)
        # Verify pending tasks were already popped/cancelled before export starts
        assert ("ReviewBatch", episode_name) not in review_router._export_tasks
        ep_num = int(episode_name[-2:])
        time.sleep(max(0.0, (10 - ep_num) * 0.008))
        if episode_name == "S01E04":
            raise RuntimeError("simulated disk error on S01E04")
        return orig_auto_export(project_name, episode_name, parsed_srt, metadata, **kwargs)

    monkeypatch.setattr(storage, "load_project_metadata", spy_load_proj)
    monkeypatch.setattr(storage, "load_global_config", spy_load_cfg)
    monkeypatch.setattr(os, "scandir", spy_scandir)
    monkeypatch.setattr(export_formatter, "auto_export_translated_subtitle", wrapped_export)

    res = await review_router.resolve_all_review_items("ReviewBatch")
    # Let cancelled tasks observe CancelledError
    await asyncio.sleep(0)

    assert res["status"] == "resolved"
    assert res["count"] == len(ep_names)
    expected_delivered = [ep for ep in ep_names if ep != "S01E04"]
    assert res["delivered_episodes"] == expected_delivered

    # Pending tasks were cancelled
    for ep in ep_names[:3]:
        assert ("ReviewBatch", ep) not in review_router._export_tasks
        assert cancelled_flags.get(ep) is True

    # Dispatched through export_executor
    assert len(observed_threads) == len(ep_names)
    assert all(t.startswith("omnisub-export") for t in observed_threads)

    # Shared caches: loaded/scanned once
    assert proj_meta_calls == 1
    assert global_cfg_calls == 1
    assert root_scandir_calls == 1

    # Single-episode failure was logged without aborting the batch
    assert "Failed to deliver approved subtitle S01E04" in caplog.text

    # All non-failing episodes produced valid subtitle files
    for ep in expected_delivered:
        assert (season_dir / f"ReviewBatch.{ep}.el.srt").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("se_enabled", [False, True])
async def test_batch_download_metadata_once_per_episode_and_zip_order_preserved(
    tmp_path, monkeypatch, se_enabled
):
    proj = f"ZipBatch_{'SE' if se_enabled else 'NoSE'}"
    _, _, ep_names, _ = _seed_season(tmp_path, proj, num_episodes=8)

    # Build sequential baseline bytes
    global_cfg = {"apply_subtitle_edit_fixes": se_enabled}
    monkeypatch.setattr(storage, "load_global_config", lambda: global_cfg)
    if se_enabled:
        monkeypatch.setattr(
            episodes_router,
            "_run_se_cli",
            lambda srt, lang=None: srt + "\n",
        )

    baseline_members = []
    for ep in ep_names:
        ep_data = storage.load_episode(proj, ep)
        ep_meta = storage.load_episode_metadata(proj, ep) or {}
        fname = f"{proj}.{ep}.el.srt"
        content = episodes_router._prepare_srt_content(proj, ep, ep_data, global_cfg, "el")
        baseline_members.append((fname, content.encode("utf-8-sig")))

    ep_meta_calls = 0
    observed_threads = []
    active = 0
    peak_active = 0
    lock = threading.Lock()

    orig_load_ep_meta = storage.load_episode_metadata
    orig_prepare = episodes_router._prepare_srt_content

    def spy_load_ep_meta(p, e):
        nonlocal ep_meta_calls
        if p == proj:
            with lock:
                ep_meta_calls += 1
        return orig_load_ep_meta(p, e)

    def staggered_prepare(project_name, episode_name, ep_data, gc, lang_code, ep_meta=None):
        nonlocal active, peak_active
        with lock:
            observed_threads.append(threading.current_thread().name)
            active += 1
            if active > peak_active:
                peak_active = active
        try:
            ep_num = int(episode_name[-2:])
            # Reverse delay so later episodes finish first
            time.sleep(max(0.0, (10 - ep_num) * 0.008))
            return orig_prepare(project_name, episode_name, ep_data, gc, lang_code, ep_meta=ep_meta)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(storage, "load_episode_metadata", spy_load_ep_meta)
    monkeypatch.setattr(episodes_router, "_prepare_srt_content", staggered_prepare)

    resp = await episodes_router.batch_download(proj, BatchDownloadRequest(episodes=ep_names))
    assert resp.media_type == "application/zip"
    chunks = [chunk async for chunk in resp.body_iterator]

    with zipfile.ZipFile(BytesIO(b"".join(chunks))) as zf:
        actual_names = zf.namelist()
        assert actual_names == [name for name, _ in baseline_members]
        for name, expected_bytes in baseline_members:
            assert zf.read(name) == expected_bytes

    # Episode metadata loaded exactly once per episode (N, not 2N)
    assert ep_meta_calls == len(ep_names)

    # Concurrency ran in parallel and stayed bounded
    assert 2 <= peak_active <= DEFAULT_EXPORT_MAX_WORKERS

    # Thread pool routing contract preserved
    if se_enabled:
        assert all(t.startswith("omnisub-export") for t in observed_threads)
    else:
        assert all(not t.startswith("omnisub-export") for t in observed_threads)


def test_single_episode_helpers_remain_backward_compatible(tmp_path):
    _, season_dir, ep_names, media_files = _seed_season(tmp_path, "SingleCompat", num_episodes=1)
    ep = ep_names[0]
    ep_data = storage.load_episode("SingleCompat", ep)
    ep_meta = storage.load_episode_metadata("SingleCompat", ep) or {}
    gc = storage.load_global_config() or {}

    # _current_media_file without new optional params
    media = export_formatter._current_media_file(ep, ep_meta, gc, project_name="SingleCompat")
    assert media == media_files[ep]

    # auto_export_translated_subtitle without new optional params
    out = export_formatter.auto_export_translated_subtitle(
        "SingleCompat", ep, ep_data["data"], ep_meta, force=True
    )
    assert out == str(season_dir / f"SingleCompat.{ep}.el.srt")
    assert Path(out).exists()

    # _prepare_srt_content without ep_meta
    srt = episodes_router._prepare_srt_content("SingleCompat", ep, ep_data, gc, "el")
    assert "Γεια επεισόδιο 1" in srt


@pytest.mark.asyncio
async def test_parallel_batch_export_serializes_colliding_output_paths(tmp_path, monkeypatch):
    """Concurrent writes to the same normalized output path are serialized without colliding."""
    proj = "CollidingPathShow"
    _, season_dir, ep_names, media_files = _seed_season(tmp_path, proj, num_episodes=4)
    # Point all 4 episodes at the exact same media file (with varied path formatting) so they collide
    shared_media = media_files[ep_names[0]]
    for idx, ep in enumerate(ep_names):
        ep_meta = storage.load_episode_metadata(proj, ep) or {}
        if idx % 2 == 0:
            ep_meta["arr_media_path"] = str(shared_media)
        else:
            # Same normalized destination path using non-normalized relative segment
            ep_meta["arr_media_path"] = str(shared_media.parent / "." / shared_media.name)
        storage.save_episode_metadata(proj, ep, ep_meta)

    expected_out = season_dir / f"{shared_media.stem}.el.srt"
    expected_key = export_formatter._normalize_output_lock_key(expected_out)
    active_writes = 0
    peak_writes = 0
    target_writes = 0
    guard = threading.Lock()
    orig_replace = export_formatter.os.replace

    def slow_replace(src, dst):
        nonlocal active_writes, peak_writes, target_writes
        is_target = export_formatter._normalize_output_lock_key(Path(dst)) == expected_key
        if not is_target:
            return orig_replace(src, dst)
        with guard:
            active_writes += 1
            target_writes += 1
            peak_writes = max(peak_writes, active_writes)
        try:
            time.sleep(0.02)
            return orig_replace(src, dst)
        finally:
            with guard:
                active_writes -= 1

    monkeypatch.setattr(export_formatter.os, "replace", slow_replace)

    resp = await episodes_router.batch_export_to_path(proj, BatchDownloadRequest(episodes=ep_names))
    assert resp["exported"] == ep_names
    assert resp["failed"] == []
    assert target_writes == 4
    assert peak_writes == 1
    assert expected_out.exists()


@pytest.mark.asyncio
async def test_resolve_all_review_items_episode_scope_and_broadcast(tmp_path, monkeypatch):
    """resolve_all_review_items preserves optional episode scoping and broadcasts review_updated."""
    proj = "ReviewScopeBroadcast"
    _, season_dir, ep_names, _ = _seed_season(tmp_path, proj, num_episodes=2, needs_review=True)

    events = []
    monkeypatch.setattr(
        review_router,
        "_broadcast_review_updated",
        lambda **kwargs: events.append(kwargs),
    )

    resp = await review_router.resolve_all_review_items(proj, episode=ep_names[0])
    assert resp["status"] == "resolved"
    assert resp["count"] == 1
    assert resp["episode"] == ep_names[0]
    assert resp["delivered_episodes"] == [ep_names[0]]
    assert (season_dir / f"{proj}.{ep_names[0]}.el.srt").exists()
    assert not (season_dir / f"{proj}.{ep_names[1]}.el.srt").exists()
    assert len(events) == 1
    assert events[0]["project_name"] == proj
    assert events[0]["action"] == "resolve_all"
    assert events[0]["episode"] == ep_names[0]
