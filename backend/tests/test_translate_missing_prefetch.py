"""Tests for bulk Arr catalog prefetching, ContextVar scan reuse, and batched subtitle checks."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from integrations.media_sync_engine import MediaSyncEngine
from services import on_demand
from utils import storage
from utils.jobs_manager import jobs


SAMPLE_SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello\n"


@pytest.fixture(autouse=True)
def reset_library_job(monkeypatch):
    monkeypatch.setattr(on_demand, "_library_job_id", None)


def test_missing_original_subtitles_batches_disk_checks_without_episode_metadata(monkeypatch):
    from utils.storage_modules import episode_store

    storage.create_project("TestShow", {"show_name": "TestShow"})
    for ep, ext in (("S01E01", "srt"), ("S01E02", "ass"), ("S01E03", "ssa")):
        ep_dir = storage.episode_dir("TestShow", ep)
        ep_dir.mkdir(parents=True, exist_ok=True)
        (ep_dir / f"original.{ext}").write_text(SAMPLE_SRT, encoding="utf-8")

    # Ensure missing_original_subtitles never touches episode metadata.
    monkeypatch.setattr(
        episode_store,
        "load_episode_metadata",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("load_episode_metadata must not be called")),
    )

    missing = storage.missing_original_subtitles(
        "TestShow", ["S01E01", "S01E02", "S01E03", "S01E04", "S01E05"]
    )
    assert missing == {"S01E04", "S01E05"}
    assert storage.missing_original_subtitles("TestShow", []) == set()

    storage.create_project("EmptyShow", {"show_name": "EmptyShow"})
    assert storage.missing_original_subtitles("EmptyShow", ["S01E01", "S01E02"]) == {"S01E01", "S01E02"}


@pytest.mark.asyncio
async def test_single_movie_translate_missing_skips_find_project_by_radarr_id(monkeypatch):
    storage.save_global_config({
        "radarr_enabled": True,
        "radarr_api_key": "k",
        "radarr_url": "http://radarr",
        "default_target_language": "Greek",
    })
    storage.create_project("Arrival (2016)", {
        "show_name": "Arrival",
        "target_language": "Greek",
        "arr_source": True,
        "arr_media_type": "movie",
        "type": "movie",
        "arr_radarr_id": 55,
    })
    ep_dir = storage.episode_dir("Arrival (2016)", "Arrival (2016)")
    ep_dir.mkdir(parents=True, exist_ok=True)
    (ep_dir / "original.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    movie = {
        "id": 55,
        "title": "Arrival",
        "year": 2016,
        "hasFile": True,
        "movieFile": {"path": "/media/Movies/Arrival (2016)/Arrival.2016.mkv"},
    }
    monkeypatch.setattr("integrations.radarr.get_movie", AsyncMock(return_value=movie))
    monkeypatch.setattr(
        MediaSyncEngine,
        "_find_project_by_radarr_id",
        staticmethod(lambda *a, **k: (_ for _ in ()).throw(AssertionError("_find_project_by_radarr_id must not be called"))),
    )

    report = await on_demand.translate_missing("Arrival (2016)", include_imported=False)
    assert report["status"] == "success"
    assert "error" not in report
    assert report["enqueued_count"] == 0


@pytest.mark.asyncio
async def test_library_scan_prefetches_catalogs_once_and_respects_complexity_bounds(monkeypatch):
    storage.save_global_config({
        "radarr_enabled": True,
        "radarr_api_key": "k",
        "radarr_url": "http://radarr",
        "sonarr_enabled": True,
        "sonarr_api_key": "k",
        "sonarr_url": "http://sonarr",
        "default_target_language": "Greek",
    })

    num_movies = 8
    num_series = 4
    eps_per_series = 5

    movies_catalog = []
    for i in range(1, num_movies + 1):
        pname = f"Movie {i:02d} (2020)"
        storage.create_project(pname, {
            "show_name": f"Movie {i:02d}",
            "target_language": "Greek",
            "arr_source": True,
            "arr_media_type": "movie",
            "type": "movie",
            "arr_radarr_id": i,
        })
        ep_dir = storage.episode_dir(pname, pname)
        ep_dir.mkdir(parents=True, exist_ok=True)
        (ep_dir / "original.srt").write_text(SAMPLE_SRT, encoding="utf-8")
        movies_catalog.append({
            "id": i,
            "title": f"Movie {i:02d}",
            "year": 2020,
            "hasFile": True,
            "movieFile": {"path": f"/media/movies/Movie {i:02d}.mkv"},
        })

    series_catalog = []
    episodes_by_series = {}
    files_by_series = {}
    for i in range(1, num_series + 1):
        sid = 100 + i
        pname = f"Series {i:02d}"
        storage.create_project(pname, {
            "show_name": pname,
            "target_language": "Greek",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": sid,
        })
        eps = []
        efiles = []
        for e in range(1, eps_per_series + 1):
            ep_name = f"S01E{e:02d}"
            ep_dir = storage.episode_dir(pname, ep_name)
            ep_dir.mkdir(parents=True, exist_ok=True)
            (ep_dir / "original.srt").write_text(SAMPLE_SRT, encoding="utf-8")
            fid = sid * 100 + e
            eps.append({
                "id": fid,
                "seriesId": sid,
                "seasonNumber": 1,
                "episodeNumber": e,
                "title": f"Episode {e}",
                "hasFile": True,
                "episodeFileId": fid,
            })
            efiles.append({"id": fid, "path": f"/media/tv/{pname}/{ep_name}.mkv"})
        series_catalog.append({"id": sid, "title": pname, "year": 2021, "path": f"/media/tv/{pname}"})
        episodes_by_series[sid] = eps
        files_by_series[sid] = efiles

    # Add a manual project and a disabled Arr project to ensure P includes them.
    storage.create_project("Manual Project", {"show_name": "Manual Project"})
    storage.create_project("Disabled Show", {"show_name": "Disabled Show", "arr_source": True, "arr_sonarr_id": 999})
    disabled_meta = storage.load_project_metadata("Disabled Show")
    disabled_meta["arr_disabled"] = True
    storage.save_project_metadata("Disabled Show", disabled_meta)

    total_projects = num_movies + num_series + 2
    active_titles = num_movies + num_series

    counts = {
        "load_project_metadata": 0,
        "list_projects": 0,
        "get_all_movies": 0,
        "get_all_series": 0,
        "sub_exists_executors": 0,
        "single_original_exists_executors": 0,
    }

    orig_load_meta = storage.load_project_metadata
    orig_list_projects = storage.list_projects

    def counting_load_meta(name):
        counts["load_project_metadata"] += 1
        return orig_load_meta(name)

    def counting_list_projects():
        counts["list_projects"] += 1
        return orig_list_projects()

    monkeypatch.setattr(storage, "load_project_metadata", counting_load_meta)
    monkeypatch.setattr(storage, "list_projects", counting_list_projects)

    async def fake_get_all_movies(cfg):
        counts["get_all_movies"] += 1
        return movies_catalog

    async def fake_get_all_series(cfg):
        counts["get_all_series"] += 1
        return series_catalog

    async def forbidden_per_item(*a, **k):
        raise AssertionError("Per-item get_movie/get_series must not be called during bulk library scan")

    monkeypatch.setattr("integrations.radarr.get_all_movies", fake_get_all_movies)
    monkeypatch.setattr("integrations.sonarr.get_all_series", fake_get_all_series)
    monkeypatch.setattr("integrations.radarr.get_movie", forbidden_per_item)
    monkeypatch.setattr("integrations.sonarr.get_series", forbidden_per_item)
    monkeypatch.setattr(
        "integrations.sonarr.get_episodes",
        AsyncMock(side_effect=lambda cfg, sid: episodes_by_series[int(sid)]),
    )
    monkeypatch.setattr(
        "integrations.sonarr.get_episode_files",
        AsyncMock(side_effect=lambda cfg, sid: files_by_series[int(sid)]),
    )
    monkeypatch.setattr(
        MediaSyncEngine,
        "_find_project_by_radarr_id",
        staticmethod(lambda *a, **k: (_ for _ in ()).throw(AssertionError("_find_project_by_radarr_id must not be called"))),
    )

    loop = asyncio.get_running_loop()
    orig_run_in_executor = loop.run_in_executor

    def counting_run_in_executor(executor, func, *args):
        if func is storage.missing_original_subtitles:
            counts["sub_exists_executors"] += 1
        elif func is storage.original_subtitle_exists:
            counts["single_original_exists_executors"] += 1
            counts["sub_exists_executors"] += 1
        return orig_run_in_executor(executor, func, *args)

    monkeypatch.setattr(loop, "run_in_executor", counting_run_in_executor)

    job_id = on_demand.start_library_job()
    totals = await on_demand.translate_missing_library(job_id)

    assert totals == {
        "titles": active_titles,
        "queued_for_translation": 0,
        "queued_for_extraction": 0,
        "no_usable_source": 0,
        "errors": 0,
    }
    assert counts["get_all_movies"] == 1
    assert counts["get_all_series"] == 1
    assert counts["load_project_metadata"] <= total_projects
    assert counts["list_projects"] == 1
    assert counts["sub_exists_executors"] <= active_titles
    assert counts["single_original_exists_executors"] == 0
    assert jobs[job_id].status == "completed"
    assert jobs[job_id].progress == 100.0


@pytest.mark.asyncio
async def test_library_scan_radarr_outage_isolates_errors_to_movies(monkeypatch):
    storage.save_global_config({
        "radarr_enabled": True,
        "radarr_api_key": "k",
        "radarr_url": "http://radarr",
        "sonarr_enabled": True,
        "sonarr_api_key": "k",
        "sonarr_url": "http://sonarr",
        "default_target_language": "Greek",
    })

    for i in (1, 2):
        pname = f"Movie {i}"
        storage.create_project(pname, {
            "show_name": pname,
            "target_language": "Greek",
            "arr_source": True,
            "arr_media_type": "movie",
            "type": "movie",
            "arr_radarr_id": i,
        })

    series_catalog = []
    episodes_by_series = {}
    files_by_series = {}
    for i in (1, 2):
        sid = 200 + i
        pname = f"Show {i}"
        storage.create_project(pname, {
            "show_name": pname,
            "target_language": "Greek",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": sid,
        })
        ep_dir = storage.episode_dir(pname, "S01E01")
        ep_dir.mkdir(parents=True, exist_ok=True)
        (ep_dir / "original.srt").write_text(SAMPLE_SRT, encoding="utf-8")
        series_catalog.append({"id": sid, "title": pname, "year": 2022, "path": f"/media/tv/{pname}"})
        episodes_by_series[sid] = [{
            "id": sid * 10 + 1,
            "seriesId": sid,
            "seasonNumber": 1,
            "episodeNumber": 1,
            "title": "Pilot",
            "hasFile": True,
            "episodeFileId": sid * 10 + 1,
        }]
        files_by_series[sid] = [{"id": sid * 10 + 1, "path": f"/media/tv/{pname}/S01E01.mkv"}]

    radarr_prefetch_calls = 0
    sonarr_episode_calls = []

    async def failing_get_all_movies(cfg):
        nonlocal radarr_prefetch_calls
        radarr_prefetch_calls += 1
        raise RuntimeError("Radarr offline")

    async def fake_get_episodes(cfg, sid):
        sonarr_episode_calls.append(int(sid))
        return episodes_by_series[int(sid)]

    monkeypatch.setattr("integrations.radarr.get_all_movies", failing_get_all_movies)
    monkeypatch.setattr("integrations.sonarr.get_all_series", AsyncMock(return_value=series_catalog))
    monkeypatch.setattr("integrations.sonarr.get_episodes", fake_get_episodes)
    monkeypatch.setattr(
        "integrations.sonarr.get_episode_files",
        AsyncMock(side_effect=lambda cfg, sid: files_by_series[int(sid)]),
    )

    job_id = on_demand.start_library_job()
    totals = await on_demand.translate_missing_library(job_id)

    assert totals["titles"] == 4
    assert totals["errors"] == 2
    assert radarr_prefetch_calls == 1
    assert sorted(sonarr_episode_calls) == [201, 202]
    job = jobs[job_id]
    assert job.status == "completed" and job.progress == 100.0
    assert sum("Radarr offline" in line for line in job.logs) == 2


@pytest.mark.asyncio
async def test_series_units_fetches_episodes_and_files_concurrently_and_handles_none_files(monkeypatch):
    storage.save_global_config({
        "sonarr_enabled": True,
        "sonarr_api_key": "k",
        "sonarr_url": "http://sonarr",
    })
    engine = on_demand._engine(storage.load_global_config())
    series = {"id": 7, "title": "Severance", "year": 2022}
    monkeypatch.setattr("integrations.sonarr.get_series", AsyncMock(return_value=series))

    both_started = asyncio.Event()
    started = 0

    async def concurrent_get_episodes(cfg, sid):
        nonlocal started
        started += 1
        if started == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=1.0)
        return [{
            "id": 101,
            "seriesId": sid,
            "seasonNumber": 1,
            "episodeNumber": 1,
            "title": "Ep 1",
            "hasFile": True,
            "episodeFileId": 201,
            "episodeFile": {"path": "/media/Severance/S01E01.mkv"},
        }]

    async def concurrent_get_episode_files(cfg, sid):
        nonlocal started
        started += 1
        if started == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=1.0)
        return None  # Verify None fallback -> files = {}

    monkeypatch.setattr("integrations.sonarr.get_episodes", concurrent_get_episodes)
    monkeypatch.setattr("integrations.sonarr.get_episode_files", concurrent_get_episode_files)

    q = on_demand.MediaQuery(media_type="series", sonarr_id=7, title="Severance")
    _, project_name, units, _, raw_files = await on_demand._series_units(engine, q, require_selection=False)
    assert project_name == "Severance"
    assert len(units) == 1
    assert units[0].raw_media_path == "/media/Severance/S01E01.mkv"
    assert raw_files is None

    # Also verify empty episodes still raises OnDemandError(502, "arr_error", ...).
    monkeypatch.setattr("integrations.sonarr.get_episodes", AsyncMock(return_value=[]))
    monkeypatch.setattr("integrations.sonarr.get_episode_files", AsyncMock(return_value=None))
    with pytest.raises(on_demand.OnDemandError) as exc:
        await on_demand._series_units(engine, q, require_selection=False)
    assert exc.value.status_code == 502
    assert exc.value.code == "arr_error"
