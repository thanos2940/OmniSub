import asyncio
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from integrations import embedded_subs
from integrations.embedded_subs import SubtitleTrack
from routers.embedded import _extract_batch
from services.embedded_extractor import (
    auto_extract_embedded_subs_for_episodes,
    extract_embedded_for_episode,
)
from utils import media_probe_cache, storage
from utils.jobs_manager import create_job, jobs


_SAMPLE_ASS = (
    "[Script Info]\n"
    "Title: Test\n"
    "ScriptType: v4.00+\n"
    "PlayResX: 1920\n"
    "PlayResY: 1080\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
    "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
    "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
    "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello Offloaded World\n"
)


async def _run_with_nas_stat_probe(coro, nas_dir: Path, delay_s: float = 0.06, interval_s: float = 0.01):
    """Run ``coro`` with simulated NAS ``os.stat`` latency and a concurrent asyncio heartbeat."""
    main_tid = threading.get_ident()
    main_thread_stats = 0
    worker_thread_stats = 0
    real_stat = os.stat
    nas_prefix = os.path.normcase(os.path.normpath(str(nas_dir)))

    def slow_stat(path, *args, **kwargs):
        nonlocal main_thread_stats, worker_thread_stats
        try:
            p_str = os.fspath(path)
        except TypeError:
            p_str = ""
        if isinstance(p_str, str) and os.path.normcase(os.path.normpath(p_str)).startswith(nas_prefix):
            if threading.get_ident() == main_tid:
                main_thread_stats += 1
            else:
                worker_thread_stats += 1
            time.sleep(delay_s)
        return real_stat(path, *args, **kwargs)

    max_stall_ms = 0.0
    stop = asyncio.Event()

    async def _heartbeat():
        nonlocal max_stall_ms
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(interval_s)
            now = time.perf_counter()
            stall_ms = max(0.0, (now - last - interval_s) * 1000.0)
            if stall_ms > max_stall_ms:
                max_stall_ms = stall_ms
            last = now

    hb_task = asyncio.create_task(_heartbeat())
    await asyncio.sleep(0)
    try:
        with patch("os.stat", side_effect=slow_stat):
            result = await coro
    finally:
        stop.set()
        await hb_task

    return result, max_stall_ms, main_thread_stats, worker_thread_stats


@pytest.mark.asyncio
async def test_auto_extract_embedded_subs_pipeline(tmp_path, monkeypatch):
    """Test auto_extract_embedded_subs_for_episodes probes and extracts missing subs."""
    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    project_name = "AutoExtractShow"
    storage.create_project(project_name, {"target_language": "Greek"})

    # Episode 1 has media file but no source subtitle
    ep1_name = "S01E01"
    video_file = tmp_path / "S01E01.mkv"
    video_file.write_text("fake video container")
    
    storage.save_episode(
        project_name,
        ep1_name,
        [],
        {
            "arr_media_path": str(video_file),
            "has_source_sub": False,
            "line_count": 0,
        }
    )

    # Mock extraction function
    extracted_eps = []

    async def fake_extract(project_name, episode_name, **kwargs):
        extracted_eps.append(episode_name)
        storage.save_episode(
            project_name,
            episode_name,
            [{"id": "1", "timecode": "00:00:01,000 --> 00:00:03,000", "original": "Hello"}],
            {"has_source_sub": True, "line_count": 1, "arr_media_path": str(video_file)}
        )
        return {"status": "success", "episode_name": episode_name, "line_count": 1}

    monkeypatch.setattr("services.embedded_extractor.extract_embedded_for_episode", fake_extract)


    count = await auto_extract_embedded_subs_for_episodes(project_name, [ep1_name])
    assert count == 1
    assert ep1_name in extracted_eps

    ep_meta = storage.load_episode_metadata(project_name, ep1_name)
    assert ep_meta["has_source_sub"] is True
    assert ep_meta["line_count"] == 1


@pytest.mark.asyncio
async def test_embedded_extraction_offloads_nas_io_from_event_loop(isolate_test_data_dir, tmp_path, monkeypatch):
    """Regression test: NAS os.stat and metadata I/O stay off the event loop across single, auto, and batch extraction."""
    test_db = isolate_test_data_dir / "omnisub_test.db"
    monkeypatch.setattr("utils.translation_queue.DB_FILE", test_db)
    monkeypatch.setattr("utils.jobs_manager.DB_FILE", test_db)
    jobs.clear()

    nas_dir = tmp_path / "nas" / "OffloadShow"
    nas_dir.mkdir(parents=True)

    project_name = "OffloadShow"
    storage.create_project(
        project_name,
        {
            "show_name": "Offload Show",
            "target_language": "Greek",
            "type": "show",
            "series_type": "anime",
            "settings": {"prefer_ass_format": "auto"},
        },
    )

    ep_names = ["S01E01", "S01E02"]
    for ep in ep_names:
        mkv = nas_dir / f"OffloadShow.{ep}.mkv"
        mkv.write_bytes(b"fake mkv container")
        storage.save_episode(
            project_name,
            ep,
            [],
            metadata={"arr_media_path": str(mkv), "has_source_sub": False, "line_count": 0},
        )

    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]

    async def fake_extract(*args, **kwargs):
        await asyncio.sleep(0.001)
        return _SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **k: fake_tracks)
    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    delay_s = 0.06
    delay_ms = delay_s * 1000.0

    # 1. Single-episode extraction
    res, max_stall, main_stats, worker_stats = await _run_with_nas_stat_probe(
        extract_embedded_for_episode(project_name, "S01E01", force=True),
        nas_dir,
        delay_s=delay_s,
    )
    assert res["status"] == "success"
    assert main_stats == 0, f"extract_embedded_for_episode ran {main_stats} NAS os.stat calls on main thread"
    assert worker_stats > 0
    assert max_stall < delay_ms, f"extract_embedded_for_episode stalled event loop for {max_stall:.1f}ms (>= {delay_ms}ms)"

    # Reset state for auto_extract (extract path)
    for ep in ep_names:
        mkv = nas_dir / f"OffloadShow.{ep}.mkv"
        storage.save_episode(
            project_name,
            ep,
            [],
            metadata={"arr_media_path": str(mkv), "has_source_sub": False, "line_count": 0},
        )
    for sc in nas_dir.glob("*.ass"):
        sc.unlink()

    # 2. auto_extract_embedded_subs_for_episodes (extract path)
    extracted_count, max_stall, main_stats, worker_stats = await _run_with_nas_stat_probe(
        auto_extract_embedded_subs_for_episodes(project_name, ep_names),
        nas_dir,
        delay_s=delay_s,
    )
    assert extracted_count == len(ep_names)
    assert main_stats == 0, f"auto_extract (extract) ran {main_stats} NAS os.stat calls on main thread"
    assert worker_stats > 0
    assert max_stall < delay_ms, f"auto_extract (extract) stalled event loop for {max_stall:.1f}ms (>= {delay_ms}ms)"

    # 3. auto_extract_embedded_subs_for_episodes (skip path)
    skipped_count, max_stall, main_stats, worker_stats = await _run_with_nas_stat_probe(
        auto_extract_embedded_subs_for_episodes(project_name, ep_names),
        nas_dir,
        delay_s=delay_s,
    )
    assert skipped_count == 0
    assert main_stats == 0, f"auto_extract (skip) ran {main_stats} NAS os.stat calls on main thread"
    assert worker_stats == 0, f"auto_extract (skip) should not stat NAS media, got {worker_stats}"
    assert max_stall < delay_ms, f"auto_extract (skip) stalled event loop for {max_stall:.1f}ms (>= {delay_ms}ms)"

    # 4. _extract_batch (extract path)
    job_extract = create_job("batch_extract_embedded", project_name=project_name)
    _, max_stall, main_stats, worker_stats = await _run_with_nas_stat_probe(
        _extract_batch(job_extract, project_name, ep_names, force=True, migrate_srt=False, prefer=None, translate_after=False),
        nas_dir,
        delay_s=delay_s,
    )
    assert jobs[job_extract].status == "completed"
    assert jobs[job_extract].result["extracted"] == len(ep_names)
    assert main_stats == 0, f"_extract_batch (extract) ran {main_stats} NAS os.stat calls on main thread"
    assert worker_stats > 0
    assert max_stall < delay_ms, f"_extract_batch (extract) stalled event loop for {max_stall:.1f}ms (>= {delay_ms}ms)"

    # 5. _extract_batch (skip path)
    job_skip = create_job("batch_extract_embedded", project_name=project_name)
    _, max_stall, main_stats, worker_stats = await _run_with_nas_stat_probe(
        _extract_batch(job_skip, project_name, ep_names, force=False, migrate_srt=False, prefer=None, translate_after=False),
        nas_dir,
        delay_s=delay_s,
    )
    assert jobs[job_skip].status == "completed"
    assert jobs[job_skip].result["skipped"] == len(ep_names)
    assert main_stats == 0, f"_extract_batch (skip) ran {main_stats} NAS os.stat calls on main thread"
    assert worker_stats == 0, f"_extract_batch (skip) should not stat NAS media, got {worker_stats}"
    assert max_stall < delay_ms, f"_extract_batch (skip) stalled event loop for {max_stall:.1f}ms (>= {delay_ms}ms)"
    jobs.clear()


@pytest.mark.asyncio
async def test_batch_extract_skip_all_avoids_nas_and_metadata_reloads(isolate_test_data_dir, tmp_path, monkeypatch):
    """Skipping 100 episodes in _extract_batch triggers 0 NAS os.stat/Path.exists/find_media_file calls
    and 0 per-episode storage.load_episode_metadata calls, while falling back for unknown episode names."""
    from integrations.path_resolver import PathResolver

    test_db = isolate_test_data_dir / "omnisub_test.db"
    monkeypatch.setattr("utils.translation_queue.DB_FILE", test_db)
    monkeypatch.setattr("utils.jobs_manager.DB_FILE", test_db)
    jobs.clear()

    nas_dir = tmp_path / "nas" / "SkipBatchShow"
    nas_dir.mkdir(parents=True)
    nas_prefix = os.path.normcase(os.path.normpath(str(nas_dir)))

    project_name = "SkipBatchShow"
    storage.create_project(
        project_name,
        {
            "show_name": "Skip Batch Show",
            "target_language": "Greek",
            "type": "show",
            "series_type": "anime",
            "settings": {"prefer_ass_format": "auto"},
        },
    )

    dummy_cues = [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": ""}]
    for i in range(1, 101):
        ep = f"S01E{i:03d}"
        mkv = nas_dir / f"SkipBatchShow.{ep}.mkv"
        mkv.write_bytes(b"mkv")
        storage.save_episode(
            project_name,
            ep,
            dummy_cues,
            metadata={
                "arr_media_path": str(mkv),
                "has_source_sub": True,
                "line_count": 1,
                "original_format": "ass",
            },
            update_stats=False,
        )

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))

    real_stat = os.stat
    real_exists = Path.exists
    real_find = PathResolver.find_media_file
    real_load_ep_meta = storage.load_episode_metadata
    real_update_stats = storage.update_project_stats_on_change

    nas_stat_calls = 0
    nas_exists_calls = 0
    find_calls = 0
    load_meta_calls = []
    stats_calls = 0

    def spy_stat(path, *args, **kwargs):
        nonlocal nas_stat_calls
        try:
            p_str = os.fspath(path)
        except TypeError:
            p_str = ""
        if isinstance(p_str, str) and os.path.normcase(os.path.normpath(p_str)).startswith(nas_prefix):
            nas_stat_calls += 1
        return real_stat(path, *args, **kwargs)

    def spy_exists(self: Path) -> bool:
        nonlocal nas_exists_calls
        if os.path.normcase(os.path.normpath(str(self))).startswith(nas_prefix):
            nas_exists_calls += 1
        return real_exists(self)

    def spy_find(self, *args, **kwargs):
        nonlocal find_calls
        find_calls += 1
        return real_find(self, *args, **kwargs)

    def spy_load_ep_meta(pn, en):
        load_meta_calls.append((pn, en))
        return real_load_ep_meta(pn, en)

    def spy_update_stats(pn):
        nonlocal stats_calls
        stats_calls += 1
        return real_update_stats(pn)

    monkeypatch.setattr(Path, "exists", spy_exists)
    monkeypatch.setattr(PathResolver, "find_media_file", spy_find)
    monkeypatch.setattr(storage, "load_episode_metadata", spy_load_ep_meta)
    monkeypatch.setattr(storage, "update_project_stats_on_change", spy_update_stats)

    job_id = create_job("batch_extract_embedded", project_name=project_name)
    with patch("os.stat", side_effect=spy_stat):
        await _extract_batch(job_id, project_name, None, force=False, migrate_srt=False, prefer=None, translate_after=False)

    assert jobs[job_id].status == "completed"
    assert jobs[job_id].result["skipped"] == 100
    assert jobs[job_id].result["extracted"] == 0
    assert nas_stat_calls == 0
    assert nas_exists_calls == 0
    assert find_calls == 0
    assert load_meta_calls == []
    assert stats_calls == 0

    # Explicit episode absent from preloaded map falls back to storage.load_episode_metadata
    job_fallback = create_job("batch_extract_embedded", project_name=project_name)
    with patch("os.stat", side_effect=spy_stat):
        await _extract_batch(
            job_fallback, project_name, ["S01E999"], force=False, migrate_srt=False, prefer=None, translate_after=False
        )

    assert jobs[job_fallback].status == "completed"
    assert jobs[job_fallback].result["skipped"] == 1
    assert load_meta_calls == [(project_name, "S01E999")]
    jobs.clear()


@pytest.mark.asyncio
async def test_auto_extract_skip_all_avoids_nas_and_ep_dir_iterdir(isolate_test_data_dir, tmp_path, monkeypatch):
    """Skipping episodes in auto_extract_embedded_subs_for_episodes performs 0 NAS os.stat/Path.exists
    calls and 0 ep_dir.iterdir() scans."""
    nas_dir = tmp_path / "nas" / "AutoSkipShow"
    nas_dir.mkdir(parents=True)
    nas_prefix = os.path.normcase(os.path.normpath(str(nas_dir)))

    project_name = "AutoSkipShow"
    storage.create_project(
        project_name,
        {
            "show_name": "Auto Skip Show",
            "target_language": "Greek",
            "type": "show",
            "series_type": "anime",
            "settings": {"prefer_ass_format": "auto"},
        },
    )

    dummy_cues = [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": ""}]
    for i in range(1, 21):
        ep = f"S01E{i:02d}"
        meta = {
            "has_source_sub": True,
            "line_count": 1,
            "original_format": "ass",
            "has_ass": True,
        }
        if i <= 10:
            mkv = nas_dir / f"AutoSkipShow.{ep}.mkv"
            mkv.write_bytes(b"mkv")
            meta["arr_media_path"] = str(mkv)
        # Episodes 11..20 intentionally omit arr_media_path to verify ep_dir.iterdir() is not called.
        storage.save_episode(project_name, ep, dummy_cues, metadata=meta, update_stats=False)

    # Warm episodes list cache so only preflight I/O is measured
    storage.list_episodes_with_metadata(project_name)

    real_stat = os.stat
    real_exists = Path.exists
    real_iterdir = Path.iterdir
    episodes_root = os.path.normcase(os.path.normpath(str(storage.PROJECTS_DIR / project_name / "episodes")))

    nas_stat_calls = 0
    nas_exists_calls = 0
    ep_iterdir_calls = 0

    def spy_stat(path, *args, **kwargs):
        nonlocal nas_stat_calls
        try:
            p_str = os.fspath(path)
        except TypeError:
            p_str = ""
        if isinstance(p_str, str) and os.path.normcase(os.path.normpath(p_str)).startswith(nas_prefix):
            nas_stat_calls += 1
        return real_stat(path, *args, **kwargs)

    def spy_exists(self: Path) -> bool:
        nonlocal nas_exists_calls
        if os.path.normcase(os.path.normpath(str(self))).startswith(nas_prefix):
            nas_exists_calls += 1
        return real_exists(self)

    def spy_iterdir(self: Path):
        nonlocal ep_iterdir_calls
        if os.path.normcase(os.path.normpath(str(self))).startswith(episodes_root):
            ep_iterdir_calls += 1
        return real_iterdir(self)

    monkeypatch.setattr(Path, "exists", spy_exists)
    monkeypatch.setattr(Path, "iterdir", spy_iterdir)

    with patch("os.stat", side_effect=spy_stat):
        extracted = await auto_extract_embedded_subs_for_episodes(project_name)

    assert extracted == 0
    assert nas_stat_calls == 0
    assert nas_exists_calls == 0
    assert ep_iterdir_calls == 0


@pytest.mark.asyncio
async def test_batch_extract_fresh_defers_stats_and_reuses_global_config(isolate_test_data_dir, tmp_path, monkeypatch):
    """Fresh batch extraction passes update_stats=False and global_config to import_and_clean_srt,
    loads global_config only once during setup, and updates project stats once at batch end."""
    import routers.embedded as embedded_router

    test_db = isolate_test_data_dir / "omnisub_test.db"
    monkeypatch.setattr("utils.translation_queue.DB_FILE", test_db)
    monkeypatch.setattr("utils.jobs_manager.DB_FILE", test_db)
    jobs.clear()

    nas_dir = tmp_path / "nas" / "FreshBatchShow"
    nas_dir.mkdir(parents=True)

    project_name = "FreshBatchShow"
    storage.create_project(
        project_name,
        {
            "show_name": "Fresh Batch Show",
            "target_language": "Greek",
            "type": "show",
            "series_type": "anime",
            "settings": {"prefer_ass_format": "auto"},
        },
    )

    ep_names = [f"S01E{i:02d}" for i in range(1, 6)]
    for ep in ep_names:
        mkv = nas_dir / f"FreshBatchShow.{ep}.mkv"
        mkv.write_bytes(b"mkv")
        storage.save_episode(
            project_name,
            ep,
            [],
            metadata={"arr_media_path": str(mkv), "has_source_sub": False, "line_count": 0},
            update_stats=False,
        )

    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]

    async def fake_extract(*args, **kwargs):
        return _SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **k: fake_tracks)
    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    real_import = embedded_router.import_and_clean_srt
    real_load_cfg = storage.load_global_config
    real_update_stats = storage.update_project_stats_on_change

    import_kwargs_seen = []
    load_cfg_calls = 0
    stats_calls = 0

    def spy_import(*args, **kwargs):
        import_kwargs_seen.append((kwargs.get("update_stats"), kwargs.get("global_config") is not None))
        return real_import(*args, **kwargs)

    def spy_load_cfg():
        nonlocal load_cfg_calls
        load_cfg_calls += 1
        return real_load_cfg()

    def spy_update_stats(pn):
        nonlocal stats_calls
        stats_calls += 1
        return real_update_stats(pn)

    monkeypatch.setattr(embedded_router, "import_and_clean_srt", spy_import)
    monkeypatch.setattr(storage, "load_global_config", spy_load_cfg)
    monkeypatch.setattr(storage, "update_project_stats_on_change", spy_update_stats)

    job_id = create_job("batch_extract_embedded", project_name=project_name)
    await _extract_batch(job_id, project_name, None, force=False, migrate_srt=False, prefer=None, translate_after=False)

    assert jobs[job_id].status == "completed"
    assert jobs[job_id].result["extracted"] == 5
    assert import_kwargs_seen == [(False, True)] * 5
    assert load_cfg_calls == 1, f"Expected 1 global_config load (setup only), got {load_cfg_calls}"
    assert stats_calls == 1, f"Expected 1 deferred stats update, got {stats_calls}"
    proj_meta = storage.load_project_metadata(project_name)
    assert proj_meta["arr_total_episodes"] == 5
    jobs.clear()


@pytest.mark.asyncio
async def test_batch_extract_cancelled_mid_batch_still_updates_stats_once(isolate_test_data_dir, tmp_path, monkeypatch):
    """When _extract_batch is cancelled after extracting at least one episode, its finally block
    still invalidates the episodes cache and calls update_project_stats_on_change once."""
    test_db = isolate_test_data_dir / "omnisub_test.db"
    monkeypatch.setattr("utils.translation_queue.DB_FILE", test_db)
    monkeypatch.setattr("utils.jobs_manager.DB_FILE", test_db)
    jobs.clear()

    nas_dir = tmp_path / "nas" / "CancelStatsShow"
    nas_dir.mkdir(parents=True)

    project_name = "CancelStatsShow"
    storage.create_project(
        project_name,
        {
            "show_name": "Cancel Stats Show",
            "target_language": "Greek",
            "type": "show",
            "series_type": "anime",
            "settings": {"prefer_ass_format": "auto"},
        },
    )

    ep_names = ["S01E01", "S01E02", "S01E03"]
    for ep in ep_names:
        mkv = nas_dir / f"CancelStatsShow.{ep}.mkv"
        mkv.write_bytes(b"mkv")
        storage.save_episode(
            project_name,
            ep,
            [],
            metadata={"arr_media_path": str(mkv), "has_source_sub": False, "line_count": 0},
            update_stats=False,
        )

    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]
    job_id = create_job("batch_extract_embedded", project_name=project_name)
    extract_calls = 0

    async def fake_extract(*args, **kwargs):
        nonlocal extract_calls
        extract_calls += 1
        if extract_calls == 1:
            jobs[job_id].cancelled = True
            jobs[job_id].status = "cancelled"
        return _SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **k: fake_tracks)
    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    real_update_stats = storage.update_project_stats_on_change
    real_invalidate = storage._invalidate_episodes_list_cache
    stats_calls = 0
    invalidate_calls = 0

    def spy_update_stats(pn):
        nonlocal stats_calls
        stats_calls += 1
        return real_update_stats(pn)

    def spy_invalidate(pn):
        nonlocal invalidate_calls
        invalidate_calls += 1
        return real_invalidate(pn)

    monkeypatch.setattr(storage, "update_project_stats_on_change", spy_update_stats)
    monkeypatch.setattr(storage, "_invalidate_episodes_list_cache", spy_invalidate)

    await _extract_batch(job_id, project_name, ep_names, force=False, migrate_srt=False, prefer=None, translate_after=False)

    assert extract_calls == 1
    assert jobs[job_id].status == "cancelled"
    assert stats_calls == 1
    assert invalidate_calls >= 1
    jobs.clear()


@pytest.mark.asyncio
async def test_batch_extract_preserves_dual_format_force_and_path_resolver_healing(isolate_test_data_dir, tmp_path, monkeypatch):
    """Non-skipped episodes (e.g. SRT in anime project with prefer=None, or force=True) still heal
    stale arr_media_path via PathResolver and extract, while prefer='srt' skips SRT without touching NAS."""
    test_db = isolate_test_data_dir / "omnisub_test.db"
    monkeypatch.setattr("utils.translation_queue.DB_FILE", test_db)
    monkeypatch.setattr("utils.jobs_manager.DB_FILE", test_db)
    jobs.clear()

    real_dir = tmp_path / "real_nas" / "HealShow"
    real_dir.mkdir(parents=True)
    real_mkv = real_dir / "HealShow.S01E01.mkv"
    real_mkv.write_bytes(b"mkv")

    remote_prefix = "/remote_nas"
    stale_path = f"{remote_prefix}/HealShow/HealShow.S01E01.mkv"

    cfg = storage.load_global_config()
    cfg["arr_path_mappings"] = [{"remote": remote_prefix, "local": str(tmp_path / "real_nas")}]
    storage.save_global_config(cfg)

    project_name = "HealShow"
    storage.create_project(
        project_name,
        {
            "show_name": "Heal Show",
            "target_language": "Greek",
            "type": "show",
            "series_type": "anime",
            "settings": {"prefer_ass_format": "auto"},
        },
    )
    storage.save_episode(
        project_name,
        "S01E01",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Old SRT", "translated": ""}],
        metadata={
            "arr_media_path": stale_path,
            "has_source_sub": True,
            "line_count": 1,
            "original_format": "srt",
        },
    )

    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]

    async def fake_extract(*args, **kwargs):
        return _SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **k: fake_tracks)
    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    # 1. prefer='srt' keeps existing SRT without touching NAS or healing path
    job_srt = create_job("batch_extract_embedded", project_name=project_name)
    await _extract_batch(job_srt, project_name, ["S01E01"], force=False, migrate_srt=False, prefer="srt", translate_after=False)
    assert jobs[job_srt].status == "completed"
    assert jobs[job_srt].result["skipped"] == 1
    assert storage.load_episode_metadata(project_name, "S01E01")["arr_media_path"] == stale_path

    # 2. prefer=None on anime project replaces SRT with ASS and heals arr_media_path via PathResolver
    job_ass = create_job("batch_extract_embedded", project_name=project_name)
    await _extract_batch(job_ass, project_name, ["S01E01"], force=False, migrate_srt=False, prefer=None, translate_after=False)
    assert jobs[job_ass].status == "completed"
    assert jobs[job_ass].result["extracted"] == 1
    healed_meta = storage.load_episode_metadata(project_name, "S01E01")
    assert Path(healed_meta["arr_media_path"]) == real_mkv
    assert healed_meta["original_format"] == "ass"

    # 3. force=True re-extracts even when episode already has ASS
    job_force = create_job("batch_extract_embedded", project_name=project_name)
    await _extract_batch(job_force, project_name, ["S01E01"], force=True, migrate_srt=False, prefer=None, translate_after=False)
    assert jobs[job_force].status == "completed"
    assert jobs[job_force].result["extracted"] == 1
    jobs.clear()
