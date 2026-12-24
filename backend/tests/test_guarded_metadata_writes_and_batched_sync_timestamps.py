"""Regression tests for guarded project metadata writes and batched SQLite sync timestamps."""

import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from integrations.media_sync_engine import MediaSyncEngine, SyncResult
from integrations.path_resolver import PathResolver
from integrations.radarr import RadarrConfig
from integrations.sonarr import SonarrConfig
from routers.dashboard import _build_dashboard
from utils import metadata_index, storage
from utils.srt_parser import parse_srt
from utils.storage_modules import stats_and_index


SAMPLE_EN_SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello world\n"
SAMPLE_EL_SRT = "1\n00:00:01,000 --> 00:00:02,000\nΓεια σου κόσμε\n"


def _make_engine(sonarr_enabled: bool = True, radarr_enabled: bool = True) -> MediaSyncEngine:
    sonarr = SonarrConfig(base_url="http://sonarr.local", api_key="key", enabled=sonarr_enabled) if sonarr_enabled else None
    radarr = RadarrConfig(base_url="http://radarr.local", api_key="key", enabled=radarr_enabled) if radarr_enabled else None
    return MediaSyncEngine(
        sonarr_config=sonarr,
        radarr_config=radarr,
        resolver=PathResolver([]),
        source_lang_code="en",
        target_lang_code="el",
        target_language="Greek",
    )


def _seed_series(tmp_path: Path, title: str, series_id: int, translated: bool = False):
    series_dir = tmp_path / "media" / title / "Season 01"
    series_dir.mkdir(parents=True, exist_ok=True)
    video = series_dir / f"{title} - S01E01.mkv"
    en_sub = series_dir / f"{title} - S01E01.en.srt"
    video.write_bytes(b"video")
    en_sub.write_text(SAMPLE_EN_SRT, encoding="utf-8")
    if translated:
        (series_dir / f"{title} - S01E01.el.srt").write_text(SAMPLE_EL_SRT, encoding="utf-8")
    series_data = {
        "id": series_id,
        "title": title,
        "seriesType": "standard",
        "path": str(series_dir.parent),
    }
    episodes = [
        {
            "id": series_id * 100 + 1,
            "seasonNumber": 1,
            "episodeNumber": 1,
            "title": "Pilot",
            "hasFile": True,
            "episodeFileId": series_id * 1000 + 1,
        }
    ]
    episode_files = [{"id": series_id * 1000 + 1, "path": str(video)}]
    return series_data, episodes, episode_files


def _seed_movie(tmp_path: Path, title: str, year: int, radarr_id: int, with_file: bool = True, translated: bool = False):
    movie_data = {"id": radarr_id, "title": title, "year": year}
    if with_file:
        movie_dir = tmp_path / "movies" / f"{title} ({year})"
        movie_dir.mkdir(parents=True, exist_ok=True)
        video = movie_dir / f"{title} ({year}).mkv"
        en_sub = movie_dir / f"{title} ({year}).en.srt"
        video.write_bytes(b"video")
        en_sub.write_text(SAMPLE_EN_SRT, encoding="utf-8")
        if translated:
            (movie_dir / f"{title} ({year}).el.srt").write_text(SAMPLE_EL_SRT, encoding="utf-8")
        movie_data["movieFile"] = {"path": str(video)}
    return movie_data


class TestUpdateProjectMetadataNoOpGuard:
    def test_identical_update_skips_fsync_sqlite_and_cache_rebuild(self, monkeypatch):
        storage.create_project("NoOpShow", {
            "show_name": "NoOpShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 10,
            "series_type": "standard",
            "arr_total_episodes": 3,
            "arr_translated_episodes": 1,
        })
        storage.get_library()
        storage.get_arr_library()
        before = storage.load_project_metadata("NoOpShow")

        fsync_calls = 0
        orig_fsync = os.fsync

        def counting_fsync(fd):
            nonlocal fsync_calls
            fsync_calls += 1
            return orig_fsync(fd)

        monkeypatch.setattr(os, "fsync", counting_fsync)

        with (
            patch.object(metadata_index, "upsert_project", wraps=metadata_index.upsert_project) as mock_upsert,
            patch.object(
                stats_and_index,
                "update_library_cache_for_project",
                wraps=stats_and_index.update_library_cache_for_project,
            ) as mock_cache_update,
        ):
            returned = storage.update_project_metadata("NoOpShow", {
                "series_type": "standard",
                "arr_total_episodes": 3,
                "arr_translated_episodes": 1,
            })

        assert returned == before
        assert fsync_calls == 0
        assert mock_upsert.call_count == 0
        assert mock_cache_update.call_count == 0


class TestSteadyStateFullSyncBatchedTimestamps:
    @pytest.mark.asyncio
    async def test_steady_state_full_sync_zero_fsync_one_sqlite_commit_and_one_cache_patch(
        self, tmp_path, monkeypatch
    ):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=True)

        series_list = []
        ep_map = {}
        ep_file_map = {}
        for idx in range(1, 4):
            s_data, eps, ep_files = _seed_series(tmp_path, f"SteadyShow{idx}", idx, translated=(idx == 1))
            series_list.append(s_data)
            ep_map[idx] = eps
            ep_file_map[idx] = ep_files

        movie_list = [
            _seed_movie(tmp_path, "SteadyMovie1", 2021, 101, with_file=True, translated=True),
            _seed_movie(tmp_path, "SteadyMovie2", 2022, 102, with_file=True, translated=False),
            _seed_movie(tmp_path, "UnreleasedMovie", 2027, 103, with_file=False),
        ]

        monkeypatch.setattr("integrations.media_sync_engine.get_all_series", AsyncMock(return_value=series_list))
        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(side_effect=lambda _cfg, sid: ep_map[sid]))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(side_effect=lambda _cfg, sid: ep_file_map[sid]))
        monkeypatch.setattr("integrations.media_sync_engine.get_all_movies", AsyncMock(return_value=movie_list))

        first = await engine.full_sync()
        assert first.errors == []
        assert first.new_projects == 6

        pinned_ts = "2020-01-01T00:00:00"
        for p_name in storage.list_projects():
            storage.update_project_metadata(p_name, {"arr_last_sync": pinned_ts})

        lib_before, etag_before = storage.get_library_with_etag()
        arr_before = storage.get_arr_library()
        assert lib_before["last_sync"] == pinned_ts
        assert arr_before["last_sync"] == pinned_ts

        fsync_calls = 0
        orig_fsync = os.fsync

        def counting_fsync(fd):
            nonlocal fsync_calls
            fsync_calls += 1
            return orig_fsync(fd)

        monkeypatch.setattr(os, "fsync", counting_fsync)

        with (
            patch.object(metadata_index, "upsert_project", wraps=metadata_index.upsert_project) as mock_upsert,
            patch.object(
                metadata_index,
                "batch_update_arr_last_sync",
                wraps=metadata_index.batch_update_arr_last_sync,
            ) as mock_batch_sql,
            patch.object(
                stats_and_index,
                "update_library_cache_for_project",
                wraps=stats_and_index.update_library_cache_for_project,
            ) as mock_per_title_cache,
            patch.object(
                stats_and_index,
                "batch_update_library_cache_sync_timestamps",
                wraps=stats_and_index.batch_update_library_cache_sync_timestamps,
            ) as mock_batch_cache,
            patch.object(stats_and_index, "_finalize_library", wraps=stats_and_index._finalize_library) as mock_finalize_lib,
        ):
            second = await engine.full_sync()

        assert second.errors == []
        assert second.new_projects == 0
        assert fsync_calls == 0
        assert mock_upsert.call_count == 0
        assert mock_batch_sql.call_count == 1
        assert len(mock_batch_sql.call_args.args[1]) == 6
        assert mock_per_title_cache.call_count == 0
        assert mock_batch_cache.call_count == 1
        assert mock_finalize_lib.call_count == 0

        # Warm caches, ETag, SQLite index, and dashboard overview all reflect the fresh sync timestamp
        lib_after, etag_after = storage.get_library_with_etag()
        arr_after = storage.get_arr_library()
        assert etag_after != etag_before
        assert lib_after["last_sync"] != pinned_ts
        assert arr_after["last_sync"] != pinned_ts
        for entry in lib_after["series"] + lib_after["movies"]:
            assert entry["arr_last_sync"] != pinned_ts
        for entry in arr_after["series"] + arr_after["movies"]:
            assert entry["arr_last_sync"] != pinned_ts

        overview = _build_dashboard()
        assert overview["library"]["last_sync"] == lib_after["last_sync"]
        assert overview["library"]["last_sync"] != pinned_ts

        projects_root = str(Path(storage.PROJECTS_DIR).resolve())
        indexed = {r["name"]: r for r in metadata_index.list_projects_index(projects_root)}
        assert len(indexed) == 6
        for name, row in indexed.items():
            assert row["arr_last_sync"] != pinned_ts
            assert storage.load_project_metadata(name)["arr_last_sync"] == pinned_ts

    @pytest.mark.asyncio
    async def test_substantive_changes_write_disk_while_unchanged_titles_batch(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=True)

        s1, eps1, files1 = _seed_series(tmp_path, "ChangedShow", 1)
        s2, eps2, files2 = _seed_series(tmp_path, "UnchangedShow", 2)
        m1 = _seed_movie(tmp_path, "ChangedNoFile", 2026, 201, with_file=False)
        m2 = _seed_movie(tmp_path, "UnchangedNoFile", 2026, 202, with_file=False)

        ep_map = {1: eps1, 2: eps2}
        file_map = {1: files1, 2: files2}

        monkeypatch.setattr("integrations.media_sync_engine.get_all_series", AsyncMock(return_value=[s1, s2]))
        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(side_effect=lambda _cfg, sid: ep_map[sid]))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(side_effect=lambda _cfg, sid: file_map[sid]))
        monkeypatch.setattr("integrations.media_sync_engine.get_all_movies", AsyncMock(return_value=[m1, m2]))

        await engine.full_sync()

        pinned_ts = "2020-01-01T00:00:00"
        for p_name in storage.list_projects():
            storage.update_project_metadata(p_name, {"arr_last_sync": pinned_ts})

        # Mutate substantive metadata on 1 series and 1 no-file movie
        s1["seriesType"] = "anime"
        m1["genres"] = ["Thriller"]

        fsync_calls = 0
        orig_fsync = os.fsync

        def counting_fsync(fd):
            nonlocal fsync_calls
            fsync_calls += 1
            return orig_fsync(fd)

        monkeypatch.setattr(os, "fsync", counting_fsync)

        with patch.object(
            metadata_index,
            "batch_update_arr_last_sync",
            wraps=metadata_index.batch_update_arr_last_sync,
        ) as mock_batch_sql:
            res = await engine.full_sync()

        assert res.errors == []
        # Exactly 2 fsyncs: ChangedShow + ChangedNoFile
        assert fsync_calls == 2
        # UnchangedShow + UnchangedNoFile took the single batched SQLite path
        assert mock_batch_sql.call_count == 1
        batched_names = {name for name, _ts in mock_batch_sql.call_args.args[1]}
        assert batched_names == {"UnchangedShow", "UnchangedNoFile (2026)"}

        # Changed titles persisted on disk including arr_last_sync
        changed_s = storage.load_project_metadata("ChangedShow")
        assert changed_s["series_type"] == "anime"
        assert changed_s["arr_last_sync"] != pinned_ts

        changed_m = storage.load_project_metadata("ChangedNoFile (2026)")
        assert changed_m["arr_genres"] == ["Thriller"]
        assert changed_m["arr_last_sync"] != pinned_ts

        # Unchanged titles kept disk untouched but updated SQLite
        assert storage.load_project_metadata("UnchangedShow")["arr_last_sync"] == pinned_ts
        assert storage.load_project_metadata("UnchangedNoFile (2026)")["arr_last_sync"] == pinned_ts
        projects_root = str(Path(storage.PROJECTS_DIR).resolve())
        indexed = {r["name"]: r for r in metadata_index.list_projects_index(projects_root)}
        assert indexed["UnchangedShow"]["arr_last_sync"] != pinned_ts
        assert indexed["UnchangedNoFile (2026)"]["arr_last_sync"] != pinned_ts

    @pytest.mark.asyncio
    async def test_direct_single_title_sync_updates_sqlite_and_cache_without_batch_collector(
        self, tmp_path, monkeypatch
    ):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=True)
        s_data, eps, files = _seed_series(tmp_path, "DirectSeries", 301)

        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=eps))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=files))

        # Initial seed
        await engine._sync_series(s_data, "DirectSeries", SyncResult(), storage, parse_srt, set())
        pinned_ts = "2020-01-01T00:00:00"
        storage.update_project_metadata("DirectSeries", {"arr_last_sync": pinned_ts})
        storage.get_library()
        storage.get_arr_library()

        preloaded = storage.load_project_metadata("DirectSeries")

        fsync_calls = 0
        orig_fsync = os.fsync

        def counting_fsync(fd):
            nonlocal fsync_calls
            fsync_calls += 1
            return orig_fsync(fd)

        monkeypatch.setattr(os, "fsync", counting_fsync)

        # Direct call with preloaded_meta and no pending_sync_timestamps collector
        await engine._sync_series(
            s_data,
            "DirectSeries",
            SyncResult(),
            storage,
            parse_srt,
            {"DirectSeries"},
            preloaded_meta=preloaded,
        )

        assert fsync_calls == 0
        assert storage.load_project_metadata("DirectSeries")["arr_last_sync"] == pinned_ts
        projects_root = str(Path(storage.PROJECTS_DIR).resolve())
        indexed = {r["name"]: r for r in metadata_index.list_projects_index(projects_root)}
        assert indexed["DirectSeries"]["arr_last_sync"] != pinned_ts
        assert storage.get_library()["last_sync"] != pinned_ts
        assert storage.get_arr_library()["last_sync"] != pinned_ts

        # Direct call without preloaded_meta falls back to full _update_project_metadata write
        await engine._sync_series(
            s_data,
            "DirectSeries",
            SyncResult(),
            storage,
            parse_srt,
            {"DirectSeries"},
            preloaded_meta=None,
        )
        assert fsync_calls == 1
        assert storage.load_project_metadata("DirectSeries")["arr_last_sync"] != pinned_ts
