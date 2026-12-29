import asyncio
import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest

import routers.embedded as embedded_router
import services.embedded_extractor as embedded_extractor
from integrations import embedded_subs
from integrations.embedded_subs import SubtitleTrack
from integrations.subtitle_scanner import SubtitleScannerService
from routers.embedded import _extract_batch
from services.embedded_extractor import auto_extract_embedded_subs_for_episodes
from utils import media_probe_cache, storage
from utils.jobs_manager import create_job, jobs

_SAMPLE_ASS = (
    "[Script Info]\n"
    "Title: Concurrency Test\n"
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
    "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello Concurrent World\n"
)


def _setup_project_with_episodes(
    isolate_test_data_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    project_name: str,
    count: int,
):
    test_db = isolate_test_data_dir / "omnisub_test.db"
    monkeypatch.setattr("utils.translation_queue.DB_FILE", test_db)
    monkeypatch.setattr("utils.jobs_manager.DB_FILE", test_db)
    jobs.clear()

    season_dir = tmp_path / "nas" / project_name / "Season 01"
    season_dir.mkdir(parents=True, exist_ok=True)

    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "type": "show",
            "series_type": "anime",
            "settings": {"prefer_ass_format": "auto"},
        },
    )

    ep_names = [f"S01E{i:02d}" for i in range(1, count + 1)]
    for ep in ep_names:
        mkv = season_dir / f"{project_name}.{ep}.mkv"
        mkv.write_bytes(b"fake mkv container")
        storage.save_episode(
            project_name,
            ep,
            [],
            metadata={"arr_media_path": str(mkv), "has_source_sub": False, "line_count": 0},
            update_stats=False,
        )

    return season_dir, ep_names


@pytest.mark.asyncio
async def test_extract_batch_bounded_concurrency_and_limit_clamping(isolate_test_data_dir, tmp_path, monkeypatch):
    """_extract_batch overlaps episodes up to BATCH_EXTRACT_CONCURRENCY and clamps invalid/low values to >= 1."""
    project_name = "ConcurrentBatchShow"
    _, ep_names = _setup_project_with_episodes(isolate_test_data_dir, tmp_path, monkeypatch, project_name, 8)
    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **k: fake_tracks)

    async def _run_with_limit(limit: int) -> int:
        active = 0
        peak = 0

        async def slow_extract(*args, **kwargs):
            nonlocal active, peak
            active += 1
            if active > peak:
                peak = active
            await asyncio.sleep(0.04)
            active -= 1
            return _SAMPLE_ASS

        monkeypatch.setattr(embedded_router, "BATCH_EXTRACT_CONCURRENCY", limit)
        monkeypatch.setattr(embedded_subs, "extract_track", slow_extract)
        job_id = create_job("batch_extract_embedded", project_name=project_name)
        await _extract_batch(job_id, project_name, ep_names, force=True, migrate_srt=False, prefer=None, translate_after=False)
        assert jobs[job_id].status == "completed"
        assert jobs[job_id].result["extracted"] == len(ep_names)
        return peak

    assert embedded_router.BATCH_EXTRACT_CONCURRENCY == 4
    peak_default = await _run_with_limit(4)
    assert peak_default == 4, f"Expected peak concurrency 4, got {peak_default}"

    peak_two = await _run_with_limit(2)
    assert peak_two == 2, f"Expected peak concurrency 2, got {peak_two}"

    peak_clamped = await _run_with_limit(0)
    assert peak_clamped == 1, f"Expected clamped peak concurrency 1, got {peak_clamped}"
    jobs.clear()


@pytest.mark.asyncio
async def test_auto_extract_bounded_concurrency_and_single_tools_init(isolate_test_data_dir, tmp_path, monkeypatch):
    """auto_extract_embedded_subs_for_episodes overlaps episodes up to BATCH_EXTRACT_CONCURRENCY
    and resolves ffmpeg/ffprobe only once under concurrent lazy initialization."""
    project_name = "ConcurrentAutoShow"
    season_dir, ep_names = _setup_project_with_episodes(isolate_test_data_dir, tmp_path, monkeypatch, project_name, 8)
    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]

    resolve_calls = 0

    def slow_resolve_tools(*args, **kwargs):
        nonlocal resolve_calls
        time.sleep(0.02)
        resolve_calls += 1
        return embedded_subs.EmbeddedTools("ffmpeg", "ffprobe")

    active = 0
    peak = 0

    async def slow_extract(*args, **kwargs):
        nonlocal active, peak
        active += 1
        if active > peak:
            peak = active
        await asyncio.sleep(0.04)
        active -= 1
        return _SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "resolve_tools", slow_resolve_tools)
    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **k: fake_tracks)
    monkeypatch.setattr(embedded_subs, "extract_track", slow_extract)

    assert embedded_extractor.BATCH_EXTRACT_CONCURRENCY == 4
    extracted = await auto_extract_embedded_subs_for_episodes(project_name, ep_names, force=True)
    assert extracted == len(ep_names)
    assert peak == 4, f"Expected peak concurrency 4 in auto_extract, got {peak}"
    assert resolve_calls == 1, f"Expected 1 lazy resolve_tools call across 8 concurrent episodes, got {resolve_calls}"

    # Verify custom limit of 2 is respected (remove sidecars from run 1 so embedded extraction runs again)
    for sc in season_dir.glob("*.ass"):
        sc.unlink()
    active = 0
    peak = 0
    monkeypatch.setattr(embedded_extractor, "BATCH_EXTRACT_CONCURRENCY", 2)
    extracted2 = await auto_extract_embedded_subs_for_episodes(project_name, ep_names, force=True)
    assert extracted2 == len(ep_names)
    assert peak == 2, f"Expected peak concurrency 2 in auto_extract, got {peak}"
    jobs.clear()


@pytest.mark.asyncio
async def test_shared_season_dir_single_iterdir_and_immutable_snapshots(isolate_test_data_dir, tmp_path, monkeypatch):
    """Concurrent episodes in one season folder list the directory once and pass immutable tuple snapshots."""
    project_name = "CacheDedupShow"
    season_dir, ep_names = _setup_project_with_episodes(isolate_test_data_dir, tmp_path, monkeypatch, project_name, 6)
    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]

    async def fast_extract(*args, **kwargs):
        await asyncio.sleep(0.02)
        return _SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **k: fake_tracks)
    monkeypatch.setattr(embedded_subs, "extract_track", fast_extract)

    orig_iterdir = Path.iterdir
    orig_scandir = os.scandir
    orig_scan_file = SubtitleScannerService.scan_media_file
    iterdir_calls = 0
    scandir_calls = 0
    dir_files_types = []

    def spy_iterdir(self: Path):
        nonlocal iterdir_calls
        if self == season_dir:
            iterdir_calls += 1
        return orig_iterdir(self)

    def spy_scandir(path=".", *args, **kwargs):
        nonlocal scandir_calls
        if Path(path) == season_dir:
            scandir_calls += 1
            time.sleep(0.03)
        return orig_scandir(path, *args, **kwargs)

    def spy_scan_file(self, media_path, dir_index=None, dir_files=None):
        if dir_files is not None:
            dir_files_types.append(type(dir_files))
        return orig_scan_file(self, media_path, dir_index=dir_index, dir_files=dir_files)

    monkeypatch.setattr(Path, "iterdir", spy_iterdir)
    monkeypatch.setattr(os, "scandir", spy_scandir)
    monkeypatch.setattr(SubtitleScannerService, "scan_media_file", spy_scan_file)

    # 1. _extract_batch
    job_id = create_job("batch_extract_embedded", project_name=project_name)
    await _extract_batch(job_id, project_name, ep_names, force=True, migrate_srt=False, prefer=None, translate_after=False)
    assert jobs[job_id].status == "completed"
    assert jobs[job_id].result["extracted"] == len(ep_names)
    assert iterdir_calls == 0, f"Expected 0 iterdir() calls for season_dir in _extract_batch, got {iterdir_calls}"
    assert scandir_calls == 1, f"Expected 1 scandir() for season_dir in _extract_batch, got {scandir_calls}"
    assert dir_files_types and all(t is tuple for t in dir_files_types), (
        f"Expected immutable tuple dir_files snapshots in _extract_batch, got {dir_files_types}"
    )

    # 2. auto_extract_embedded_subs_for_episodes
    for sc in season_dir.glob("*.ass"):
        sc.unlink()
    iterdir_calls = 0
    scandir_calls = 0
    dir_files_types.clear()
    extracted = await auto_extract_embedded_subs_for_episodes(project_name, ep_names, force=True)
    assert extracted == len(ep_names)
    assert iterdir_calls == 0, f"Expected 0 iterdir() calls for season_dir in auto_extract, got {iterdir_calls}"
    assert scandir_calls == 1, f"Expected 1 scandir() for season_dir in auto_extract, got {scandir_calls}"
    assert dir_files_types and all(t is tuple for t in dir_files_types), (
        f"Expected immutable tuple dir_files snapshots in auto_extract, got {dir_files_types}"
    )
    jobs.clear()


@pytest.mark.asyncio
async def test_extract_batch_monotonic_progress_and_input_order_results(isolate_test_data_dir, tmp_path, monkeypatch):
    """Out-of-order episode completions still emit strictly monotonic progress and input-ordered results."""
    project_name = "MonotonicOrderShow"
    _, ep_names = _setup_project_with_episodes(isolate_test_data_dir, tmp_path, monkeypatch, project_name, 6)
    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]

    # Reverse delays so S01E01 finishes last and S01E04/S01E06 finish earlier
    delays = {ep: (len(ep_names) - idx) * 0.025 for idx, ep in enumerate(ep_names)}

    async def staggered_extract(media_path, *args, **kwargs):
        for ep, delay in delays.items():
            if ep in str(media_path):
                await asyncio.sleep(delay)
                break
        return _SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **k: fake_tracks)
    monkeypatch.setattr(embedded_subs, "extract_track", staggered_extract)

    progress_history = []
    orig_update_job = embedded_router.update_job

    def spy_update_job(jid, **kwargs):
        if "progress" in kwargs and kwargs["progress"] is not None:
            progress_history.append(kwargs["progress"])
        return orig_update_job(jid, **kwargs)

    monkeypatch.setattr(embedded_router, "update_job", spy_update_job)

    job_id = create_job("batch_extract_embedded", project_name=project_name)
    await _extract_batch(job_id, project_name, ep_names, force=True, migrate_srt=False, prefer=None, translate_after=False)

    assert jobs[job_id].status == "completed"
    assert progress_history[0] == 0.0
    assert progress_history[-1] == 100.0
    # Strictly non-decreasing across all updates and strictly increasing across episode completions
    for prev, curr in zip(progress_history, progress_history[1:]):
        assert curr >= prev, f"Progress regressed: {prev} -> {curr} in {progress_history}"
    # Unique intermediate steps for 6 episodes (0.0 + 6 completion steps)
    completion_steps = [p for p in progress_history[1:-1]]
    assert len(completion_steps) >= len(ep_names) - 1
    assert completion_steps == sorted(set(completion_steps))

    result_names = [r["name"] for r in jobs[job_id].result["results"]]
    assert result_names == ep_names, f"Expected input order {ep_names}, got {result_names}"
    jobs.clear()


@pytest.mark.asyncio
async def test_extract_batch_cancels_in_flight_extract_track_and_updates_stats_once(
    isolate_test_data_dir, tmp_path, monkeypatch
):
    """Cancelling mid-batch injects CancelledError into active extract_track calls, blocks unstarted episodes,
    leaves status='cancelled' with result=None, and updates project stats once for completed work."""
    project_name = "CancelInFlightShow"
    _, ep_names = _setup_project_with_episodes(isolate_test_data_dir, tmp_path, monkeypatch, project_name, 8)
    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]

    started_eps = []
    cancelled_eps = []
    three_in_flight = asyncio.Event()
    ep1_done = asyncio.Event()

    async def blocking_extract(media_path, *args, **kwargs):
        name = Path(media_path).name
        started_eps.append(name)
        if "S01E01" in name:
            return _SAMPLE_ASS
        if len(started_eps) >= 4:
            three_in_flight.set()
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            cancelled_eps.append(name)
            raise
        return _SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **k: fake_tracks)
    monkeypatch.setattr(embedded_subs, "extract_track", blocking_extract)

    orig_import = embedded_router.import_and_clean_srt

    def spy_import(*args, **kwargs):
        res = orig_import(*args, **kwargs)
        if kwargs.get("episode_name") == "S01E01":
            ep1_done.set()
        return res

    stats_calls = 0
    orig_update_stats = storage.update_project_stats_on_change

    def spy_stats(pn):
        nonlocal stats_calls
        stats_calls += 1
        return orig_update_stats(pn)

    monkeypatch.setattr(embedded_router, "import_and_clean_srt", spy_import)
    monkeypatch.setattr(storage, "update_project_stats_on_change", spy_stats)

    job_id = create_job("batch_extract_embedded", project_name=project_name)
    batch_task = asyncio.create_task(
        _extract_batch(job_id, project_name, ep_names, force=True, migrate_srt=False, prefer=None, translate_after=False)
    )

    await asyncio.wait_for(asyncio.gather(three_in_flight.wait(), ep1_done.wait()), timeout=5.0)
    jobs[job_id].cancelled = True
    jobs[job_id].status = "cancelled"

    await asyncio.wait_for(batch_task, timeout=5.0)

    assert len(cancelled_eps) >= 3, f"Expected in-flight extract_track calls to be cancelled, got {cancelled_eps}"
    assert len(started_eps) <= 5, f"Expected unstarted episodes to be skipped on cancel, started: {started_eps}"
    assert jobs[job_id].status == "cancelled"
    assert jobs[job_id].result is None
    assert stats_calls == 1, f"Expected 1 deferred stats update after 1 completed episode, got {stats_calls}"
    jobs.clear()


@pytest.mark.asyncio
@pytest.mark.timing
async def test_24_episode_batch_extraction_speedup_over_sequential(isolate_test_data_dir, tmp_path, monkeypatch):
    """Default concurrency (4) saves most of the extraction waiting time of a sequential (1) run.

    Measured as time saved, not as a ratio: the fixed per-episode work (file writes, SQLite) is the same in
    both runs, and on a slow CI machine it alone pushed the ratio below any useful threshold.
    """
    project_name = "Benchmark24Show"
    season_dir, ep_names = _setup_project_with_episodes(isolate_test_data_dir, tmp_path, monkeypatch, project_name, 24)
    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]

    async def simulated_ffmpeg_extract(*args, **kwargs):
        await asyncio.sleep(latency_s)
        return _SAMPLE_ASS

    latency_s = 0.15
    # 24 waits one after another against 6 rounds of 4; three quarters of that difference must be saved.
    min_saved_s = 0.75 * (24 - 6) * latency_s

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **k: fake_tracks)
    monkeypatch.setattr(embedded_subs, "extract_track", simulated_ffmpeg_extract)

    # 1. _extract_batch: sequential (1) vs concurrent (4)
    monkeypatch.setattr(embedded_router, "BATCH_EXTRACT_CONCURRENCY", 1)
    j_seq = create_job("batch_extract_embedded", project_name=project_name)
    t0 = time.perf_counter()
    await _extract_batch(j_seq, project_name, ep_names, force=True, migrate_srt=False, prefer=None, translate_after=False)
    seq_batch_s = time.perf_counter() - t0
    assert jobs[j_seq].status == "completed"
    assert jobs[j_seq].result["extracted"] == 24

    monkeypatch.setattr(embedded_router, "BATCH_EXTRACT_CONCURRENCY", 4)
    j_conc = create_job("batch_extract_embedded", project_name=project_name)
    t0 = time.perf_counter()
    await _extract_batch(j_conc, project_name, ep_names, force=True, migrate_srt=False, prefer=None, translate_after=False)
    conc_batch_s = time.perf_counter() - t0
    assert jobs[j_conc].status == "completed"
    assert jobs[j_conc].result["extracted"] == 24

    saved_s = seq_batch_s - conc_batch_s
    assert saved_s >= min_saved_s, (
        f"Expected _extract_batch to save at least {min_saved_s:.2f}s on 24 episodes, saved {saved_s:.2f}s "
        f"(seq={seq_batch_s:.3f}s, conc={conc_batch_s:.3f}s)"
    )

    # 2. auto_extract_embedded_subs_for_episodes: sequential (1) vs concurrent (4)
    for sc in season_dir.glob("*.ass"):
        sc.unlink()
    monkeypatch.setattr(embedded_extractor, "BATCH_EXTRACT_CONCURRENCY", 1)
    t0 = time.perf_counter()
    n_seq = await auto_extract_embedded_subs_for_episodes(project_name, ep_names, force=True)
    seq_auto_s = time.perf_counter() - t0
    assert n_seq == 24

    for sc in season_dir.glob("*.ass"):
        sc.unlink()
    monkeypatch.setattr(embedded_extractor, "BATCH_EXTRACT_CONCURRENCY", 4)
    t0 = time.perf_counter()
    n_conc = await auto_extract_embedded_subs_for_episodes(project_name, ep_names, force=True)
    conc_auto_s = time.perf_counter() - t0
    assert n_conc == 24

    saved_s = seq_auto_s - conc_auto_s
    assert saved_s >= min_saved_s, (
        f"Expected auto_extract to save at least {min_saved_s:.2f}s on 24 episodes, saved {saved_s:.2f}s "
        f"(seq={seq_auto_s:.3f}s, conc={conc_auto_s:.3f}s)"
    )
    jobs.clear()
