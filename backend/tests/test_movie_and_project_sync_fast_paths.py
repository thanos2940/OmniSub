"""Regression tests for _sync_movie fast paths and sync_project preloaded_meta forwarding."""

import asyncio
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from integrations.media_sync_engine import MediaSyncEngine, SyncResult
from integrations.path_resolver import PathResolver
from integrations.radarr import RadarrConfig
from integrations.sonarr import SonarrConfig
from integrations.subtitle_scanner import DirectoryScanResult
from utils import media_probe_cache, metadata_index, storage
from utils.srt_parser import parse_srt


SAMPLE_SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello World\n"
SAMPLE_ASS = (
    "[Script Info]\nTitle: Test\nScriptType: v4.00+\n\n"
    "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
    "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
    "Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
    "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
    "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello World\n"
)


@pytest.fixture
def isolated_storage(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    return projects_dir


def _make_engine(resolver: PathResolver, *, sonarr: bool = False, radarr: bool = True) -> MediaSyncEngine:
    return MediaSyncEngine(
        sonarr_config=SonarrConfig(base_url="http://sonarr.local", api_key="k", enabled=True) if sonarr else None,
        radarr_config=RadarrConfig(base_url="http://radarr.local", api_key="k", enabled=True) if radarr else None,
        resolver=resolver,
        source_lang_code="en",
        target_lang_code="el",
        target_language="Greek",
    )


@pytest.mark.asyncio
async def test_movie_sync_steady_state_single_format_uses_fast_paths(
    isolated_storage, tmp_path, monkeypatch
):
    movie_dir = tmp_path / "Movies" / "Inception (2010)"
    movie_dir.mkdir(parents=True)
    (movie_dir / "Inception.2010.mkv").write_text("video")
    (movie_dir / "Inception.2010.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    project_name = "Inception (2010)"
    storage.create_project(project_name, {
        "show_name": "Inception",
        "target_language": "Greek",
        "type": "movie",
        "arr_source": True,
        "arr_media_type": "movie",
        "arr_radarr_id": 42,
        "arr_last_sync": "2020-01-01T00:00:00",
    })

    resolver = PathResolver([{"remote": "/remote/movies", "local": str(tmp_path / "Movies")}])
    engine = _make_engine(resolver)
    movie_data = {
        "id": 42,
        "title": "Inception",
        "year": 2010,
        "movieFile": {"path": "/remote/movies/Inception (2010)/Inception.2010.mkv"},
    }

    # Initial sync seeds storage to steady state
    await engine._sync_movie(movie_data, project_name, SyncResult(), storage, parse_srt, {project_name})

    # Re-pin arr_last_sync so we verify steady-state sync updates SQLite + cache without rewriting project.json
    storage.update_project_metadata(project_name, {"arr_last_sync": "2020-01-01T00:00:00"})
    preloaded = storage.load_project_metadata(project_name)
    assert storage.get_library()["last_sync"] == "2020-01-01T00:00:00"
    assert storage.get_arr_library()["last_sync"] == "2020-01-01T00:00:00"

    resolve_calls = []
    monkeypatch.setattr(resolver, "resolve", lambda p: (resolve_calls.append(p), p)[1])

    mkv_exists_calls = []
    real_exists = os.path.exists

    def tracked_exists(p):
        if str(p).endswith(".mkv"):
            mkv_exists_calls.append(str(p))
        return real_exists(p)

    monkeypatch.setattr(os.path, "exists", tracked_exists)

    fp_calls = []
    real_fp = MediaSyncEngine._fingerprint

    def tracked_fp(path, dir_entry=None):
        fp_calls.append((path, dir_entry))
        return real_fp(path, dir_entry)

    monkeypatch.setattr(engine, "_fingerprint", tracked_fp)

    loop = asyncio.get_running_loop()
    orig_run_in_executor = loop.run_in_executor
    executor_funcs = []

    def tracking_run_in_executor(executor, func, *args):
        executor_funcs.append(func)
        return orig_run_in_executor(executor, func, *args)

    monkeypatch.setattr(loop, "run_in_executor", tracking_run_in_executor)

    with (
        patch.object(engine, "_sync_secondary_formats", wraps=engine._sync_secondary_formats) as mock_secondary,
        patch.object(storage, "load_episode_metadata", wraps=storage.load_episode_metadata) as mock_load_ep,
    ):
        res = SyncResult()
        await engine._sync_movie(
            movie_data,
            project_name,
            res,
            storage,
            parse_srt,
            {project_name},
            preloaded_meta=preloaded,
        )

    assert res.errors == []
    assert res.new_episodes == 0
    assert res.updated_episodes == 0
    assert res.unreachable_paths == []
    assert resolve_calls == [], f"Expected 0 resolver.resolve calls, got {resolve_calls}"
    assert mkv_exists_calls == [], f"Expected 0 os.path.exists calls on .mkv, got {mkv_exists_calls}"
    assert engine.scanner.scan_media_file not in executor_funcs
    assert len(fp_calls) == 1
    assert isinstance(fp_calls[0][1], os.DirEntry)
    assert mock_secondary.call_count == 0
    assert mock_load_ep.call_count == 1
    # Unchanged substantive fields skip rewriting project.json, while SQLite + library caches get the fresh timestamp
    assert storage.load_project_metadata(project_name)["arr_last_sync"] == "2020-01-01T00:00:00"
    indexed = {r["name"]: r for r in metadata_index.list_projects_index(str(isolated_storage.resolve()))}
    assert indexed[project_name]["arr_last_sync"] != "2020-01-01T00:00:00"
    lib = storage.get_library()
    arr_lib = storage.get_arr_library()
    assert lib["last_sync"] != "2020-01-01T00:00:00"
    assert arr_lib["last_sync"] != "2020-01-01T00:00:00"
    assert next(e for e in lib["movies"] if e["name"] == project_name)["arr_last_sync"] != "2020-01-01T00:00:00"

    # Non-indexed DirectoryScanResult with files=None must fall back to loop.run_in_executor
    executor_funcs.clear()
    monkeypatch.setattr(
        engine.scanner,
        "scan_directory",
        lambda _path: DirectoryScanResult(accessible=True, files=None, index={}),
    )
    await engine._sync_movie(
        movie_data,
        project_name,
        SyncResult(),
        storage,
        parse_srt,
        {project_name},
        preloaded_meta=storage.load_project_metadata(project_name),
    )
    assert engine.scanner.scan_media_file in executor_funcs


@pytest.mark.asyncio
async def test_movie_sync_steady_state_dual_format_reuses_entries_and_base_meta(
    isolated_storage, tmp_path, monkeypatch
):
    movie_dir = tmp_path / "Movies" / "DualMovie (2022)"
    movie_dir.mkdir(parents=True)
    (movie_dir / "DualMovie.2022.mkv").write_text("video")
    (movie_dir / "DualMovie.2022.en.ass").write_text(SAMPLE_ASS, encoding="utf-8")
    (movie_dir / "DualMovie.2022.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    project_name = "DualMovie (2022)"
    storage.create_project(project_name, {
        "show_name": "DualMovie",
        "target_language": "Greek",
        "type": "movie",
        "settings": {"translate_all_source_formats": True},
    })

    resolver = PathResolver([{"remote": "/remote/movies", "local": str(tmp_path / "Movies")}])
    engine = _make_engine(resolver)
    movie_data = {
        "id": 43,
        "title": "DualMovie",
        "year": 2022,
        "movieFile": {"path": "/remote/movies/DualMovie (2022)/DualMovie.2022.mkv"},
    }

    # Initial sync imports primary .ass and sibling .srt
    await engine._sync_movie(movie_data, project_name, SyncResult(), storage, parse_srt, {project_name})
    eps = storage.list_episodes(project_name)
    assert project_name in eps
    assert f"{project_name} [srt]" in eps

    resolve_calls = []
    monkeypatch.setattr(resolver, "resolve", lambda p: (resolve_calls.append(p), p)[1])

    fp_calls = []
    real_fp = MediaSyncEngine._fingerprint

    def tracked_fp(path, dir_entry=None):
        fp_calls.append((path, dir_entry))
        return real_fp(path, dir_entry)

    monkeypatch.setattr(engine, "_fingerprint", tracked_fp)

    preloaded = storage.load_project_metadata(project_name)
    with patch.object(storage, "load_episode_metadata", wraps=storage.load_episode_metadata) as mock_load_ep:
        res = SyncResult()
        await engine._sync_movie(
            movie_data,
            project_name,
            res,
            storage,
            parse_srt,
            {project_name},
            preloaded_meta=preloaded,
        )

    assert res.errors == []
    assert resolve_calls == []
    assert len(fp_calls) == 2
    assert all(isinstance(entry, os.DirEntry) for _, entry in fp_calls)
    # Primary episode metadata loaded once in _sync_movie, reused inside _sync_secondary_formats
    base_loads = [c.args for c in mock_load_ep.call_args_list if c.args == (project_name, project_name)]
    assert len(base_loads) == 1


@pytest.mark.asyncio
async def test_movie_sync_missing_mapped_file_falls_back_to_resolver_resolve(
    isolated_storage, tmp_path, monkeypatch
):
    mapped_dir = tmp_path / "Movies" / "Moved (2023)"
    mapped_dir.mkdir(parents=True)
    # File is missing from mapped_dir; present only in fallback_dir
    fallback_dir = tmp_path / "FallbackMovies" / "Moved (2023)"
    fallback_dir.mkdir(parents=True)
    fallback_mkv = fallback_dir / "Moved.2023.mkv"
    fallback_mkv.write_text("video")
    (fallback_dir / "Moved.2023.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    project_name = "Moved (2023)"
    storage.create_project(project_name, {"show_name": "Moved", "target_language": "Greek", "type": "movie"})

    resolver = PathResolver([{"remote": "/remote/movies", "local": str(tmp_path / "Movies")}])
    loop_thread_id = threading.get_ident()
    resolve_calls = []

    def custom_resolve(p):
        resolve_calls.append((p, threading.get_ident()))
        return str(fallback_mkv)

    monkeypatch.setattr(resolver, "resolve", custom_resolve)

    engine = _make_engine(resolver)
    scan_dirs = []
    real_scan_dir = engine.scanner.scan_directory

    def tracked_scan_dir(d):
        scan_dirs.append(d)
        return real_scan_dir(d)

    monkeypatch.setattr(engine.scanner, "scan_directory", tracked_scan_dir)

    res = SyncResult()
    await engine._sync_movie(
        {"id": 44, "title": "Moved", "year": 2023, "movieFile": {"path": "/remote/movies/Moved (2023)/Moved.2023.mkv"}},
        project_name,
        res,
        storage,
        parse_srt,
        {project_name},
    )

    assert len(resolve_calls) == 1
    assert resolve_calls[0][1] != loop_thread_id
    assert scan_dirs == [str(mapped_dir), str(fallback_dir)]
    assert project_name in storage.list_episodes(project_name)
    assert res.unreachable_paths == []


@pytest.mark.asyncio
async def test_movie_sync_unreachable_mapped_dir_fallback_and_no_redundant_rescan(
    isolated_storage, tmp_path, monkeypatch
):
    local_dir = tmp_path / "LocalDrive" / "Movies" / "UncMovie (2024)"
    local_dir.mkdir(parents=True)
    local_mkv = local_dir / "UncMovie.2024.mkv"
    local_mkv.write_text("video")
    (local_dir / "UncMovie.2024.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    # 1. Unreachable mapped UNC share falls back to local copy -> succeeds, no unreachable_paths
    resolver = PathResolver([{"remote": "/remote/movies", "local": r"\\OfflineNAS\movies"}])
    monkeypatch.setattr(resolver, "resolve", lambda _p: str(local_mkv))
    engine = _make_engine(resolver)

    res_ok = SyncResult()
    await engine._sync_movie(
        {"id": 45, "title": "UncMovie", "year": 2024, "movieFile": {"path": "/remote/movies/UncMovie (2024)/UncMovie.2024.mkv"}},
        "UncMovie (2024)",
        res_ok,
        storage,
        parse_srt,
        set(),
    )
    assert "UncMovie (2024)" in storage.list_episodes("UncMovie (2024)")
    assert res_ok.unreachable_paths == []

    # 2. Unreachable mapped dir where fallback returns the same parent dir -> scanned only once & recorded unreachable
    missing_dir = tmp_path / "StillOffline" / "Lost (2024)"
    resolver2 = PathResolver([{"remote": "/remote/lost", "local": str(tmp_path / "StillOffline")}])
    monkeypatch.setattr(resolver2, "resolve", lambda _p: str(missing_dir / "Lost.2024.mkv"))
    engine2 = _make_engine(resolver2)

    scan_dirs = []
    real_scan_dir = engine2.scanner.scan_directory
    monkeypatch.setattr(engine2.scanner, "scan_directory", lambda d: (scan_dirs.append(d), real_scan_dir(d))[1])

    res_offline = SyncResult()
    await engine2._sync_movie(
        {"id": 46, "title": "Lost", "year": 2024, "movieFile": {"path": "/remote/lost/Lost (2024)/Lost.2024.mkv"}},
        "Lost (2024)",
        res_offline,
        storage,
        parse_srt,
        set(),
    )
    assert scan_dirs == [str(missing_dir)]
    assert str(missing_dir) in res_offline.unreachable_paths


@pytest.mark.asyncio
async def test_movie_sync_clears_stale_arr_alt_formats_when_secondary_removed(
    isolated_storage, tmp_path, monkeypatch
):
    movie_dir = tmp_path / "Movies" / "DropAlt (2021)"
    movie_dir.mkdir(parents=True)
    (movie_dir / "DropAlt.2021.mkv").write_text("video")
    (movie_dir / "DropAlt.2021.en.ass").write_text(SAMPLE_ASS, encoding="utf-8")
    sec_srt = movie_dir / "DropAlt.2021.en.srt"
    sec_srt.write_text(SAMPLE_SRT, encoding="utf-8")

    project_name = "DropAlt (2021)"
    storage.create_project(project_name, {
        "show_name": "DropAlt",
        "target_language": "Greek",
        "type": "movie",
        "settings": {"translate_all_source_formats": True},
    })

    resolver = PathResolver([{"remote": "/remote/movies", "local": str(tmp_path / "Movies")}])
    engine = _make_engine(resolver)
    movie_data = {
        "id": 47,
        "title": "DropAlt",
        "year": 2021,
        "movieFile": {"path": "/remote/movies/DropAlt (2021)/DropAlt.2021.mkv"},
    }

    # Initial sync sets arr_alt_formats=["srt"] and creates sibling episode
    await engine._sync_movie(movie_data, project_name, SyncResult(), storage, parse_srt, {project_name})
    assert storage.load_episode_metadata(project_name, project_name)["arr_alt_formats"] == ["srt"]
    assert f"{project_name} [srt]" in storage.list_episodes(project_name)

    # Remove secondary .srt from disk
    sec_srt.unlink()

    preloaded = storage.load_project_metadata(project_name)
    with (
        patch.object(engine, "_sync_secondary_formats", wraps=engine._sync_secondary_formats) as mock_secondary,
        patch.object(storage, "load_episode_metadata", wraps=storage.load_episode_metadata) as mock_load_ep,
    ):
        res = SyncResult()
        await engine._sync_movie(
            movie_data,
            project_name,
            res,
            storage,
            parse_srt,
            {project_name},
            preloaded_meta=preloaded,
        )

    assert res.errors == []
    assert mock_secondary.call_count == 1
    assert storage.load_episode_metadata(project_name, project_name)["arr_alt_formats"] == []
    assert f"{project_name} [srt]" not in storage.list_episodes(project_name)
    base_loads = [c.args for c in mock_load_ep.call_args_list if c.args == (project_name, project_name)]
    assert len(base_loads) == 1


@pytest.mark.asyncio
async def test_movie_sync_embedded_probes_reuse_project_meta_and_short_circuit_disabled_or_ignored(
    isolated_storage, tmp_path, monkeypatch
):
    from integrations.embedded_subs import SubtitleTrack

    movie_dir = tmp_path / "Movies" / "EmbeddedMovie (2025)"
    movie_dir.mkdir(parents=True)
    (movie_dir / "EmbeddedMovie.2025.mkv").write_text("video")

    project_name = "EmbeddedMovie (2025)"
    storage.create_project(project_name, {
        "show_name": "EmbeddedMovie",
        "target_language": "Greek",
        "type": "movie",
        "arr_source": True,
        "arr_media_type": "movie",
        "arr_radarr_id": 48,
        "arr_disabled": False,
    })

    resolver = PathResolver([{"remote": "/remote/movies", "local": str(tmp_path / "Movies")}])
    engine = _make_engine(resolver)
    engine.embedded_extraction = True

    fake_track = SubtitleTrack(
        index=2,
        codec="ass",
        language="eng",
        title="English",
        default=True,
        forced=False,
        frames=100,
    )
    enqueued = []
    monkeypatch.setattr(engine, "_get_embedded_tools", lambda: SimpleNamespace(ffmpeg="ffmpeg", ffprobe="ffprobe"))
    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **kw: [fake_track])
    monkeypatch.setattr(
        "services.queue_service.enqueue_extraction",
        lambda proj, ep, prio, opts: enqueued.append((proj, ep)),
    )

    movie_data = {
        "id": 48,
        "title": "EmbeddedMovie",
        "year": 2025,
        "movieFile": {"path": "/remote/movies/EmbeddedMovie (2025)/EmbeddedMovie.2025.mkv"},
    }

    # 1. Active movie: probes and enqueues with 0 load_project_metadata calls
    preloaded = storage.load_project_metadata(project_name)
    with patch.object(storage, "load_project_metadata", wraps=storage.load_project_metadata) as mock_load_proj:
        await engine._sync_movie(
            movie_data, project_name, SyncResult(), storage, parse_srt, {project_name}, preloaded_meta=preloaded
        )
    assert enqueued == [(project_name, project_name)]
    assert mock_load_proj.call_count == 0

    # 2. Ignored movie: short-circuits before spawning _probe_and_enqueue_extraction
    enqueued.clear()
    ignored_meta = dict(preloaded, translation_priority="ignored")
    with (
        patch.object(engine, "_probe_and_enqueue_extraction", wraps=engine._probe_and_enqueue_extraction) as mock_probe,
        patch.object(storage, "load_project_metadata", wraps=storage.load_project_metadata) as mock_load_proj,
    ):
        await engine._sync_movie(
            movie_data, project_name, SyncResult(), storage, parse_srt, {project_name}, preloaded_meta=ignored_meta
        )
    assert enqueued == []
    assert mock_probe.call_count == 0
    assert mock_load_proj.call_count == 0

    # 3. Disabled movie: short-circuits before spawning _probe_and_enqueue_extraction
    disabled_meta = dict(preloaded, arr_disabled=True)
    with (
        patch.object(engine, "_probe_and_enqueue_extraction", wraps=engine._probe_and_enqueue_extraction) as mock_probe,
        patch.object(storage, "load_project_metadata", wraps=storage.load_project_metadata) as mock_load_proj,
    ):
        await engine._sync_movie(
            movie_data, project_name, SyncResult(), storage, parse_srt, {project_name}, preloaded_meta=disabled_meta
        )
    assert enqueued == []
    assert mock_probe.call_count == 0
    assert mock_load_proj.call_count == 0


@pytest.mark.asyncio
async def test_sync_project_forwards_preloaded_meta_for_movie_and_series(
    isolated_storage, tmp_path, monkeypatch
):
    # --- Movie project ---
    movie_dir = tmp_path / "Movies" / "SingleProjMovie (2024)"
    movie_dir.mkdir(parents=True)
    (movie_dir / "SingleProjMovie.2024.mkv").write_text("video")
    (movie_dir / "SingleProjMovie.2024.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    movie_proj = "SingleProjMovie (2024)"
    storage.create_project(movie_proj, {
        "show_name": "SingleProjMovie",
        "target_language": "Greek",
        "type": "movie",
        "arr_source": True,
        "arr_media_type": "movie",
        "arr_radarr_id": 501,
    })
    movie_payload = {
        "id": 501,
        "title": "SingleProjMovie",
        "year": 2024,
        "movieFile": {"path": "/remote/movies/SingleProjMovie (2024)/SingleProjMovie.2024.mkv"},
    }

    # --- Series project ---
    season_dir = tmp_path / "Shows" / "SingleProjShow" / "Season 1"
    season_dir.mkdir(parents=True)
    (season_dir / "SingleProjShow.S01E01.mkv").write_text("video")
    (season_dir / "SingleProjShow.S01E01.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    series_proj = "SingleProjShow"
    storage.create_project(series_proj, {
        "show_name": "SingleProjShow",
        "target_language": "Greek",
        "type": "series",
        "arr_source": True,
        "arr_media_type": "series",
        "arr_sonarr_id": 601,
    })
    series_payload = {"id": 601, "title": "SingleProjShow", "seriesType": "standard", "path": "/remote/shows/SingleProjShow"}
    ep_payload = [{"id": 701, "seasonNumber": 1, "episodeNumber": 1, "title": "Pilot", "hasFile": True, "episodeFileId": 801}]
    ep_file_payload = [{"id": 801, "path": "/remote/shows/SingleProjShow/Season 1/SingleProjShow.S01E01.mkv"}]

    resolver = PathResolver([
        {"remote": "/remote/movies", "local": str(tmp_path / "Movies")},
        {"remote": "/remote/shows", "local": str(tmp_path / "Shows")},
    ])
    engine = _make_engine(resolver, sonarr=True, radarr=True)

    monkeypatch.setattr("integrations.radarr.get_movie", AsyncMock(return_value=movie_payload))
    monkeypatch.setattr("integrations.sonarr.get_series", AsyncMock(return_value=series_payload))
    monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=ep_payload))
    monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=ep_file_payload))

    # Seed steady state for both projects
    await engine.sync_project(movie_proj)
    await engine.sync_project(series_proj)

    # Steady-state sync_project for movie: 1 load_project_metadata + 1 load_episode_metadata
    with (
        patch.object(storage, "load_project_metadata", wraps=storage.load_project_metadata) as mock_load_proj,
        patch.object(storage, "load_episode_metadata", wraps=storage.load_episode_metadata) as mock_load_ep,
    ):
        res_movie = await engine.sync_project(movie_proj)

    assert res_movie.errors == []
    assert mock_load_proj.call_count == 1
    assert mock_load_ep.call_count == 1

    # Steady-state sync_project for series: 1 load_project_metadata
    with patch.object(storage, "load_project_metadata", wraps=storage.load_project_metadata) as mock_load_proj:
        res_series = await engine.sync_project(series_proj)

    assert res_series.errors == []
    assert mock_load_proj.call_count == 1
