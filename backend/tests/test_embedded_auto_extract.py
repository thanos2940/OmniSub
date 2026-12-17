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
    assert worker_stats > 0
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
    assert worker_stats > 0
    assert max_stall < delay_ms, f"_extract_batch (skip) stalled event loop for {max_stall:.1f}ms (>= {delay_ms}ms)"
    jobs.clear()
