"""Regression tests for full_sync preloaded metadata reuse, O(1) sibling inheritance,
re-enable filtering, and coalesced atomic project metadata updates.
"""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from integrations.media_sync_engine import MediaSyncEngine, SyncResult
from integrations.path_resolver import PathResolver
from integrations.radarr import RadarrConfig
from integrations.sonarr import SonarrConfig
from utils import metadata_index, storage
from utils.srt_parser import parse_srt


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


def _seed_series_on_disk(tmp_path: Path, title: str, series_id: int, translated: bool = False):
    series_dir = tmp_path / "media" / title / "Season 01"
    series_dir.mkdir(parents=True, exist_ok=True)
    video = series_dir / f"{title} - S01E01.mkv"
    en_sub = series_dir / f"{title} - S01E01.en.srt"
    video.write_bytes(b"video")
    en_sub.write_text(SAMPLE_EN_SRT, encoding="utf-8")
    if translated:
        el_sub = series_dir / f"{title} - S01E01.el.srt"
        el_sub.write_text(SAMPLE_EL_SRT, encoding="utf-8")
    series_data = {
        "id": series_id,
        "title": title,
        "seriesType": "standard",
        "path": str(series_dir.parent),
    }
    episodes = [{"id": series_id * 100 + 1, "seasonNumber": 1, "episodeNumber": 1, "title": "Pilot", "hasFile": True, "episodeFileId": series_id * 1000 + 1}]
    episode_files = [{"id": series_id * 1000 + 1, "path": str(video)}]
    return series_data, episodes, episode_files


def _seed_movie_on_disk(tmp_path: Path, title: str, year: int, radarr_id: int, with_file: bool = True, translated: bool = False):
    movie_data = {
        "id": radarr_id,
        "title": title,
        "year": year,
    }
    if with_file:
        movie_dir = tmp_path / "movies" / f"{title} ({year})"
        movie_dir.mkdir(parents=True, exist_ok=True)
        video = movie_dir / f"{title} ({year}).mkv"
        en_sub = movie_dir / f"{title} ({year}).en.srt"
        video.write_bytes(b"video")
        en_sub.write_text(SAMPLE_EN_SRT, encoding="utf-8")
        if translated:
            el_sub = movie_dir / f"{title} ({year}).el.srt"
            el_sub.write_text(SAMPLE_EL_SRT, encoding="utf-8")
        movie_data["movieFile"] = {"path": str(video)}
    return movie_data


class TestUpdateProjectMetadata:
    def test_exported_in_storage_facade(self):
        assert hasattr(storage, "update_project_metadata")
        assert "update_project_metadata" in storage.__all__

    def test_returns_none_when_project_json_missing(self):
        assert storage.update_project_metadata("NonExistentProject", {"arr_last_sync": "2026-01-01"}) is None

    def test_merges_updates_preserves_unrelated_fields_and_syncs_priority(self):
        storage.create_project("MergeShow", {
            "show_name": "MergeShow",
            "arr_source": True,
            "arr_media_type": "series",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "settings": {"prefer_ass_format": "always"},
            "translation_priority": "high",
        })

        # Warm the library cache before updating
        lib_before = storage.get_library()
        assert any(p["name"] == "MergeShow" for p in lib_before["series"])

        with patch.object(metadata_index, "set_project_disabled", wraps=metadata_index.set_project_disabled) as mock_set_disabled:
            updated = storage.update_project_metadata("MergeShow", {
                "arr_last_sync": "2026-12-16T00:00:00",
                "arr_total_episodes": 12,
                "arr_translated_episodes": 4,
            })
            assert updated is not None
            assert updated["glossary"]["terms"][0]["term"] == "Hero"
            assert updated["settings"]["prefer_ass_format"] == "always"
            assert updated["translation_priority"] == "high"
            assert updated["arr_total_episodes"] == 12
            assert updated["arr_translated_episodes"] == 4
            assert mock_set_disabled.call_count == 0

            # Flipping arr_disabled triggers _sync_priority_fields and set_project_disabled
            disabled = storage.update_project_metadata("MergeShow", {"arr_disabled": True})
            assert disabled is not None
            assert disabled["arr_disabled"] is True
            assert disabled["translation_priority"] == "ignored"
            assert disabled["priority_before_ignore"] == "high"
            mock_set_disabled.assert_called_once_with("MergeShow", True)

        lib_after = storage.get_library()
        assert any(p["name"] == "MergeShow" for p in lib_after["ignored"])


class TestFullSyncMetadataReuseAndCoalescing:
    @pytest.mark.asyncio
    async def test_existing_projects_read_twice_and_fsync_once(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=True)

        series_list = []
        ep_map = {}
        ep_file_map = {}
        for idx in range(1, 4):
            s_data, eps, ep_files = _seed_series_on_disk(tmp_path, f"ExistingShow{idx}", idx, translated=(idx == 1))
            series_list.append(s_data)
            ep_map[idx] = eps
            ep_file_map[idx] = ep_files

        movie_list = [
            _seed_movie_on_disk(tmp_path, f"ExistingMovie{idx}", 2020 + idx, 100 + idx, translated=(idx == 1))
            for idx in range(1, 3)
        ]

        monkeypatch.setattr("integrations.media_sync_engine.get_all_series", AsyncMock(return_value=series_list))
        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(side_effect=lambda _cfg, sid: ep_map[sid]))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(side_effect=lambda _cfg, sid: ep_file_map[sid]))
        monkeypatch.setattr("integrations.media_sync_engine.get_all_movies", AsyncMock(return_value=movie_list))

        # First sync creates all 5 projects and imports their episodes
        first = await engine.full_sync()
        assert first.new_projects == 5

        # Pin arr_last_sync and warm library caches to verify steady-state sync updates SQLite + caches without disk writes
        pinned_ts = "2020-01-01T00:00:00"
        for p_name in storage.list_projects():
            storage.update_project_metadata(p_name, {"arr_last_sync": pinned_ts})
        assert storage.get_library()["last_sync"] == pinned_ts
        assert storage.get_arr_library()["last_sync"] == pinned_ts

        # Second sync is a steady-state no-op sync over 5 existing projects
        fsync_calls = 0
        orig_fsync = os.fsync

        def counting_fsync(fd):
            nonlocal fsync_calls
            fsync_calls += 1
            return orig_fsync(fd)

        monkeypatch.setattr(os, "fsync", counting_fsync)

        with (
            patch.object(storage, "load_project_metadata", wraps=storage.load_project_metadata) as mock_load,
            patch.object(storage, "save_project_metadata", wraps=storage.save_project_metadata) as mock_save,
            patch.object(storage, "update_project_metadata", wraps=storage.update_project_metadata) as mock_update,
        ):
            second = await engine.full_sync()

        assert second.errors == []
        assert second.new_projects == 0
        # 5 existing projects: 1 preload each, 0 reloads in _sync_series/_sync_movie/re_enable_project
        assert mock_load.call_count == 5
        # Substantive fields unchanged -> 0 project.json writes (no-op write contract)
        assert mock_update.call_count == 0
        assert mock_save.call_count == 0
        assert fsync_calls == 0

        # project.json stays untouched while SQLite projects_index and warm library caches get fresh timestamps
        projects_root = str(Path(storage.PROJECTS_DIR).resolve())
        indexed = {r["name"]: r for r in metadata_index.list_projects_index(projects_root)}
        assert len(indexed) == 5
        for p_name, row in indexed.items():
            assert row["arr_last_sync"] != pinned_ts
            assert storage.load_project_metadata(p_name)["arr_last_sync"] == pinned_ts

        lib = storage.get_library()
        arr_lib = storage.get_arr_library()
        assert lib["last_sync"] != pinned_ts
        assert arr_lib["last_sync"] != pinned_ts
        for entry in lib["series"] + lib["movies"]:
            assert entry["arr_last_sync"] != pinned_ts
        for entry in arr_lib["series"] + arr_lib["movies"]:
            assert entry["arr_last_sync"] != pinned_ts

    @pytest.mark.asyncio
    async def test_o1_sibling_inheritance_avoids_quadratic_scans(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)

        # Pre-seed 15 existing projects, including two siblings with same show_name (sorted order test)
        for idx in range(1, 14):
            storage.create_project(f"Unrelated_{idx:02d}", {
                "show_name": f"Unrelated {idx}",
                "arr_source": True,
                "arr_media_type": "series",
            })
        storage.create_project("Alpha Sibling", {
            "show_name": "Shared Saga",
            "glossary": {"terms": [{"term": "Blade", "translation": "Λεπίδα"}]},
            "context_guide": "Alpha context guide",
        })
        storage.create_project("Zeta Sibling", {
            "show_name": "Shared Saga",
            "glossary": {"terms": [{"term": "Other", "translation": "Άλλο"}]},
            "context_guide": "Zeta context guide",
        })

        # Add 5 brand new series, one matching "Shared Saga" (different case)
        new_series = [
            {"id": 501, "title": "shared saga", "seriesType": "anime", "path": str(tmp_path / "media" / "shared saga")},
            {"id": 502, "title": "Brand New One", "seriesType": "standard", "path": str(tmp_path / "media" / "Brand New One")},
            {"id": 503, "title": "Brand New Two", "seriesType": "standard", "path": str(tmp_path / "media" / "Brand New Two")},
            {"id": 504, "title": "Brand New Three", "seriesType": "standard", "path": str(tmp_path / "media" / "Brand New Three")},
            {"id": 505, "title": "Brand New Four", "seriesType": "standard", "path": str(tmp_path / "media" / "Brand New Four")},
        ]

        monkeypatch.setattr("integrations.media_sync_engine.get_all_series", AsyncMock(return_value=new_series))
        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=[]))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=[]))

        existing_count = len(storage.list_projects())
        assert existing_count == 15

        with patch.object(storage, "load_project_metadata", wraps=storage.load_project_metadata) as mock_load:
            res = await engine.full_sync()

        assert res.new_projects == 5
        # Only the 15 preloaded projects should be read via load_project_metadata (0 quadratic inheritance scans)
        assert mock_load.call_count == existing_count

        created_meta = storage.load_project_metadata("shared saga")
        assert created_meta is not None
        assert created_meta["glossary"]["terms"] == [{"term": "Blade", "translation": "Λεπίδα"}]
        assert created_meta["context_guide"] == "Alpha context guide"

    @pytest.mark.asyncio
    async def test_direct_sync_series_fallback_inheritance_without_index(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)
        storage.create_project("Manual Sibling", {
            "show_name": "Fallback Show",
            "glossary": {"terms": [{"term": "Guild", "translation": "Συντεχνία"}]},
            "context_guide": "Fallback context",
        })

        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=[]))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=[]))

        existing = set(storage.list_projects())
        await engine._sync_series(
            {"id": 99, "title": "Fallback Show", "seriesType": "standard", "path": str(tmp_path / "fb")},
            "Fallback Show",
            SyncResult(),
            storage,
            parse_srt,
            existing,
        )

        meta = storage.load_project_metadata("Fallback Show")
        assert meta["glossary"]["terms"] == [{"term": "Guild", "translation": "Συντεχνία"}]
        assert meta["context_guide"] == "Fallback context"

    @pytest.mark.asyncio
    async def test_re_enable_filters_to_sync_disabled_projects_only(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)

        # 1. Normal enabled project
        storage.create_project("EnabledShow", {
            "show_name": "EnabledShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 1,
            "arr_disabled": False,
        })
        # 2. Sync-disabled project (should be re-enabled)
        storage.create_project("SyncDisabledShow", {
            "show_name": "SyncDisabledShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 2,
            "arr_disabled": True,
        })
        # 3. User-ignored project (must NOT be re-enabled or reloaded in re_enable_project)
        storage.create_project("UserIgnoredShow", {
            "show_name": "UserIgnoredShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 3,
            "translation_priority": "ignored",
            "arr_disabled": True,
            "ignored_by_user": True,
        })

        series_list = [
            {"id": 1, "title": "EnabledShow", "seriesType": "standard", "path": str(tmp_path / "s1")},
            {"id": 2, "title": "SyncDisabledShow", "seriesType": "standard", "path": str(tmp_path / "s2")},
            {"id": 3, "title": "UserIgnoredShow", "seriesType": "standard", "path": str(tmp_path / "s3")},
        ]
        monkeypatch.setattr("integrations.media_sync_engine.get_all_series", AsyncMock(return_value=series_list))
        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=[]))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=[]))

        with patch.object(storage, "load_project_metadata", wraps=storage.load_project_metadata) as mock_load:
            res = await engine.full_sync()

        assert res.re_enabled_projects == 1
        # 3 preloads + 0 reloads in re_enable_project (reuses existing_project_meta)
        assert mock_load.call_count == 3
        assert storage.load_project_metadata("SyncDisabledShow")["arr_disabled"] is False
        assert storage.load_project_metadata("UserIgnoredShow")["arr_disabled"] is True
        assert storage.load_project_metadata("UserIgnoredShow")["ignored_by_user"] is True

    @pytest.mark.asyncio
    async def test_concurrent_api_writes_preserved_during_full_sync(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)
        s_data, eps, ep_files = _seed_series_on_disk(tmp_path, "ConcurrentShow", 10, translated=True)

        storage.create_project("ConcurrentShow", {
            "show_name": "ConcurrentShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 10,
            "series_type": "standard",
            "glossary": {"terms": []},
        })

        async def fake_get_episodes(_cfg, _sid):
            # Simulate a concurrent API request modifying glossary, settings, and priority mid-sync
            storage.update_project_metadata("ConcurrentShow", {
                "glossary": {"terms": [{"term": "Mana", "translation": "Μάνα"}]},
                "settings": {"prefer_ass_format": "always", "inherit_glossary": True, "inherit_context": True, "inherit_characters": True},
                "translation_priority": "high",
            })
            return eps

        s_data["seriesType"] = "anime"
        monkeypatch.setattr("integrations.media_sync_engine.get_all_series", AsyncMock(return_value=[s_data]))
        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", fake_get_episodes)
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=ep_files))

        res = await engine.full_sync()
        assert res.errors == []

        meta = storage.load_project_metadata("ConcurrentShow")
        # Concurrent API edits must survive
        assert meta["glossary"]["terms"] == [{"term": "Mana", "translation": "Μάνα"}]
        assert meta["settings"]["prefer_ass_format"] == "always"
        assert meta["translation_priority"] == "high"
        # Sync updates must also be persisted
        assert meta["series_type"] == "anime"
        assert meta["arr_total_episodes"] == 1
        assert meta["arr_translated_episodes"] == 1

    @pytest.mark.asyncio
    async def test_episode_filter_persists_header_without_overwriting_series_counts(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)
        s_data, eps, ep_files = _seed_series_on_disk(tmp_path, "FilteredShow", 20, translated=False)
        s_data["seriesType"] = "anime"

        storage.create_project("FilteredShow", {
            "show_name": "FilteredShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 20,
            "series_type": "standard",
            "arr_total_episodes": 24,
            "arr_translated_episodes": 10,
        })

        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=eps))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=ep_files))

        preloaded = storage.load_project_metadata("FilteredShow")
        await engine._sync_series(
            s_data,
            "FilteredShow",
            SyncResult(),
            storage,
            parse_srt,
            {"FilteredShow"},
            episode_filter={"S01E99"},  # matches no episodes -> episodes_changed=False
            preloaded_meta=preloaded,
        )

        meta = storage.load_project_metadata("FilteredShow")
        assert meta["series_type"] == "anime"
        assert meta["arr_total_episodes"] == 24
        assert meta["arr_translated_episodes"] == 10

    @pytest.mark.asyncio
    async def test_no_file_movie_persists_header_updates_before_early_return(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=False, radarr_enabled=True)

        storage.create_project("Unreleased (2026)", {
            "show_name": "Unreleased",
            "arr_source": True,
            "arr_media_type": "movie",
            "arr_radarr_id": 777,
            "arr_last_sync": "2020-01-01T00:00:00",
        })

        existing_movie = _seed_movie_on_disk(tmp_path, "Unreleased", 2026, 777, with_file=False)
        existing_movie["genres"] = ["Sci-Fi"]
        new_movie = _seed_movie_on_disk(tmp_path, "BrandNewNoFile", 2027, 778, with_file=False)

        monkeypatch.setattr("integrations.media_sync_engine.get_all_movies", AsyncMock(return_value=[existing_movie, new_movie]))

        fsync_calls = 0
        orig_fsync = os.fsync

        def counting_fsync(fd):
            nonlocal fsync_calls
            fsync_calls += 1
            return orig_fsync(fd)

        monkeypatch.setattr(os, "fsync", counting_fsync)

        res = await engine.full_sync()
        assert res.errors == []
        assert res.new_projects == 1
        assert res.skipped_no_subs == 2
        # 1 fsync for existing no-file movie (header update) + 1 fsync for new no-file movie (create_project)
        assert fsync_calls == 2

        existing_meta = storage.load_project_metadata("Unreleased (2026)")
        assert existing_meta["arr_last_sync"] != "2020-01-01T00:00:00"
        assert existing_meta.get("arr_genres") == ["Sci-Fi"]

    def test_update_project_metadata_helper_fallback_for_mock_storage(self):
        saved = {}
        mock_storage = SimpleNamespace(
            load_project_metadata=lambda name: {"show_name": name} if name == "Exists" else None,
            save_project_metadata=lambda name, meta: saved.update({name: dict(meta)}),
        )

        res = MediaSyncEngine._update_project_metadata(mock_storage, "Exists", {"arr_total_episodes": 5})
        assert res == {"show_name": "Exists", "arr_total_episodes": 5}
        assert saved["Exists"]["arr_total_episodes"] == 5

        assert MediaSyncEngine._update_project_metadata(mock_storage, "Missing", {"arr_total_episodes": 5}) is None


class TestSeriesSyncOptimizations:
    @pytest.mark.asyncio
    async def test_sonarr_episodes_and_files_fetched_concurrently(self, tmp_path, monkeypatch):
        import asyncio

        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)
        s_data, eps, ep_files = _seed_series_on_disk(tmp_path, "ConcurrentFetchShow", 301)

        both_started = asyncio.Event()
        started = {"episodes": False, "files": False}

        async def slow_get_episodes(_cfg, _sid):
            started["episodes"] = True
            if started["files"]:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1.0)
            return eps

        async def slow_get_episode_files(_cfg, _sid):
            started["files"] = True
            if started["episodes"]:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1.0)
            return ep_files

        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", slow_get_episodes)
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", slow_get_episode_files)

        res = SyncResult()
        await engine._sync_series(
            s_data, "ConcurrentFetchShow", res, storage, parse_srt, set()
        )
        assert both_started.is_set()
        assert res.errors == []
        assert res.new_episodes == 1

    @pytest.mark.asyncio
    async def test_directory_index_scan_runs_inline_and_non_indexed_falls_back_to_executor(
        self, tmp_path, monkeypatch
    ):
        import asyncio
        from integrations.subtitle_scanner import DirectoryScanResult

        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)
        s_data, eps, ep_files = _seed_series_on_disk(tmp_path, "InlineScanShow", 302)

        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=eps))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=ep_files))

        loop = asyncio.get_running_loop()
        orig_run_in_executor = loop.run_in_executor
        executor_funcs = []

        def tracking_run_in_executor(executor, func, *args):
            executor_funcs.append(func)
            return orig_run_in_executor(executor, func, *args)

        # 1. Pre-indexed directory (_DirectoryIndex) -> scan_media_file runs inline (not via executor)
        monkeypatch.setattr(loop, "run_in_executor", tracking_run_in_executor)
        await engine._sync_series(s_data, "InlineScanShow", SyncResult(), storage, parse_srt, set())
        assert engine.scanner.scan_media_file not in executor_funcs

        # 2. Custom non-indexed result with dir_files=None -> falls back to run_in_executor
        executor_funcs.clear()
        monkeypatch.setattr(
            engine.scanner,
            "scan_directory",
            lambda _path: DirectoryScanResult(accessible=True, files=None, index={}),
        )
        await engine._sync_series(
            s_data,
            "InlineScanShow",
            SyncResult(),
            storage,
            parse_srt,
            {"InlineScanShow"},
            preloaded_meta=storage.load_project_metadata("InlineScanShow"),
        )
        assert engine.scanner.scan_media_file in executor_funcs

    @pytest.mark.asyncio
    async def test_single_format_episode_skips_secondary_formats_and_avoids_metadata_reload(
        self, tmp_path, monkeypatch
    ):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)
        s_data, eps, ep_files = _seed_series_on_disk(tmp_path, "SingleFormatShow", 303)

        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=eps))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=ep_files))

        # Initial import
        await engine._sync_series(s_data, "SingleFormatShow", SyncResult(), storage, parse_srt, set())

        # Steady-state sync: unchanged single-format episode should skip _sync_secondary_formats
        # and load episode metadata only once (Step 3).
        preloaded = storage.load_project_metadata("SingleFormatShow")
        with (
            patch.object(
                engine, "_sync_secondary_formats", wraps=engine._sync_secondary_formats
            ) as mock_secondary,
            patch.object(
                storage, "load_episode_metadata", wraps=storage.load_episode_metadata
            ) as mock_load_ep,
        ):
            res = SyncResult()
            await engine._sync_series(
                s_data,
                "SingleFormatShow",
                res,
                storage,
                parse_srt,
                {"SingleFormatShow"},
                preloaded_meta=preloaded,
            )

        assert res.errors == []
        assert mock_secondary.call_count == 0
        # Batch prefetch loads episode sync state once per series (0 per-episode load_episode_metadata calls)
        ep_loads = [c.args for c in mock_load_ep.call_args_list if c.args == ("SingleFormatShow", "S01E01")]
        assert len(ep_loads) == 0

    @pytest.mark.asyncio
    async def test_stale_arr_alt_formats_cleared_without_reloading_base_metadata(
        self, tmp_path, monkeypatch
    ):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)
        s_data, eps, ep_files = _seed_series_on_disk(tmp_path, "DualDropShow", 304)
        series_dir = Path(ep_files[0]["path"]).parent
        ass_sub = series_dir / "DualDropShow - S01E01.en.ass"
        ass_sub.write_text(
            "[Script Info]\nTitle: Test\nScriptType: v4.00+\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello\n",
            encoding="utf-8",
        )
        s_data["seriesType"] = "anime"

        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=eps))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=ep_files))

        # Initial sync imports primary .ass and sibling .srt, setting arr_alt_formats=["srt"]
        await engine._sync_series(s_data, "DualDropShow", SyncResult(), storage, parse_srt, set())
        meta_before = storage.load_episode_metadata("DualDropShow", "S01E01")
        assert meta_before["arr_alt_formats"] == ["srt"]

        # Remove the secondary .srt from disk so episode drops back to single-format (.ass only)
        (series_dir / "DualDropShow - S01E01.en.srt").unlink()

        preloaded = storage.load_project_metadata("DualDropShow")
        with (
            patch.object(
                engine, "_sync_secondary_formats", wraps=engine._sync_secondary_formats
            ) as mock_secondary,
            patch.object(
                storage, "load_episode_metadata", wraps=storage.load_episode_metadata
            ) as mock_load_ep,
        ):
            res = SyncResult()
            await engine._sync_series(
                s_data,
                "DualDropShow",
                res,
                storage,
                parse_srt,
                {"DualDropShow"},
                preloaded_meta=preloaded,
            )

        assert res.errors == []
        # _sync_secondary_formats MUST still run to clear stale arr_alt_formats
        assert mock_secondary.call_count == 1
        meta_after = storage.load_episode_metadata("DualDropShow", "S01E01")
        assert meta_after["arr_alt_formats"] == []
        # Batch prefetch loads episode sync state once per series and reuses it inside _sync_secondary_formats
        base_loads = [c.args for c in mock_load_ep.call_args_list if c.args == ("DualDropShow", "S01E01")]
        assert len(base_loads) == 0

    @pytest.mark.asyncio
    async def test_embedded_probes_reuse_project_meta_and_short_circuit_ignored(
        self, tmp_path, monkeypatch
    ):
        from integrations.embedded_subs import SubtitleTrack
        from utils import media_probe_cache

        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)
        engine.embedded_extraction = True
        series_dir = tmp_path / "media" / "EmbeddedShow" / "Season 01"
        series_dir.mkdir(parents=True, exist_ok=True)
        ep_list = []
        ep_files = []
        for idx in (1, 2):
            vid = series_dir / f"EmbeddedShow - S01E0{idx}.mkv"
            vid.write_bytes(b"video")
            ep_list.append({
                "id": 400 + idx,
                "seasonNumber": 1,
                "episodeNumber": idx,
                "title": f"Ep {idx}",
                "hasFile": True,
                "episodeFileId": 4000 + idx,
            })
            ep_files.append({"id": 4000 + idx, "path": str(vid)})

        s_data = {
            "id": 305,
            "title": "EmbeddedShow",
            "seriesType": "standard",
            "path": str(series_dir.parent),
        }
        storage.create_project("EmbeddedShow", {
            "show_name": "EmbeddedShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 305,
            "arr_disabled": False,
        })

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

        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=ep_list))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=ep_files))
        monkeypatch.setattr(engine, "_get_embedded_tools", lambda: SimpleNamespace(ffmpeg="ffmpeg", ffprobe="ffprobe"))
        monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **kw: [fake_track])
        monkeypatch.setattr(
            "services.queue_service.enqueue_extraction",
            lambda project_name, ep_name, priority, opts: enqueued.append((project_name, ep_name)),
        )

        # 1. Active project: probes run and enqueue jobs with 0 load_project_metadata calls
        preloaded = storage.load_project_metadata("EmbeddedShow")
        with patch.object(storage, "load_project_metadata", wraps=storage.load_project_metadata) as mock_load_proj:
            await engine._sync_series(
                s_data,
                "EmbeddedShow",
                SyncResult(),
                storage,
                parse_srt,
                {"EmbeddedShow"},
                preloaded_meta=preloaded,
            )

        assert set(enqueued) == {("EmbeddedShow", "S01E01"), ("EmbeddedShow", "S01E02")}
        assert mock_load_proj.call_count == 0

        # 2. Ignored project: _run_embedded_probes short-circuits before spawning any probe tasks
        enqueued.clear()
        ignored_meta = dict(preloaded, translation_priority="ignored")
        with (
            patch.object(engine, "_probe_and_enqueue_extraction", wraps=engine._probe_and_enqueue_extraction) as mock_probe,
            patch.object(storage, "load_project_metadata", wraps=storage.load_project_metadata) as mock_load_proj,
        ):
            await engine._sync_series(
                s_data,
                "EmbeddedShow",
                SyncResult(),
                storage,
                parse_srt,
                {"EmbeddedShow"},
                preloaded_meta=ignored_meta,
            )

        assert enqueued == []
        assert mock_probe.call_count == 0
        assert mock_load_proj.call_count == 0

    @pytest.mark.asyncio
    async def test_dual_format_steady_state_zero_sibling_disk_reads_and_indexed_lookup(
        self, tmp_path, monkeypatch
    ):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)
        series_dir = tmp_path / "media" / "DualFastShow" / "Season 01"
        series_dir.mkdir(parents=True, exist_ok=True)
        ass_text = (
            "[Script Info]\nTitle: Test\nScriptType: v4.00+\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello\n"
        )
        ep_list = []
        ep_files = []
        for idx in range(1, 6):
            stem = f"DualFastShow - S01E{idx:02d}"
            vid = series_dir / f"{stem}.mkv"
            vid.write_bytes(b"video")
            (series_dir / f"{stem}.en.ass").write_text(ass_text, encoding="utf-8")
            (series_dir / f"{stem}.en.srt").write_text(SAMPLE_EN_SRT, encoding="utf-8")
            (series_dir / f"{stem}.el.ass").write_text(ass_text, encoding="utf-8")
            (series_dir / f"{stem}.el.srt").write_text(SAMPLE_EL_SRT, encoding="utf-8")
            ep_list.append({
                "id": 500 + idx,
                "seasonNumber": 1,
                "episodeNumber": idx,
                "title": f"Ep {idx}",
                "hasFile": True,
                "episodeFileId": 5000 + idx,
            })
            ep_files.append({"id": 5000 + idx, "path": str(vid)})

        s_data = {
            "id": 306,
            "title": "DualFastShow",
            "seriesType": "anime",
            "path": str(series_dir.parent),
        }
        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=ep_list))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=ep_files))

        # Initial sync imports all 5 base (.ass) and 5 sibling (.srt) episodes
        first = SyncResult()
        await engine._sync_series(s_data, "DualFastShow", first, storage, parse_srt, set())
        assert first.errors == []
        assert first.new_episodes == 10

        # Steady-state sync: 0 load_episode_metadata calls, 0 episode_dir calls,
        # 0 media.parent.iterdir() calls, and indexed dir_index passed to same_format_target
        preloaded = storage.load_project_metadata("DualFastShow")
        media_iterdir_calls = []
        orig_iterdir = Path.iterdir

        def tracking_iterdir(path_self):
            if path_self == series_dir:
                media_iterdir_calls.append(path_self)
            return orig_iterdir(path_self)

        monkeypatch.setattr(Path, "iterdir", tracking_iterdir)
        with (
            patch.object(storage, "load_episode_metadata", wraps=storage.load_episode_metadata) as mock_load_ep,
            patch.object(storage, "episode_dir", wraps=storage.episode_dir) as mock_ep_dir,
            patch.object(engine.scanner, "same_format_target", wraps=engine.scanner.same_format_target) as mock_same_fmt,
        ):
            second = SyncResult()
            await engine._sync_series(
                s_data,
                "DualFastShow",
                second,
                storage,
                parse_srt,
                {"DualFastShow"},
                preloaded_meta=preloaded,
            )

        assert second.errors == []
        assert second.new_episodes == 0
        assert second.updated_episodes == 0
        assert second.removed_episodes == 0
        assert mock_load_ep.call_count == 0
        assert mock_ep_dir.call_count == 0
        assert media_iterdir_calls == []
        assert mock_same_fmt.call_count == 5
        for call in mock_same_fmt.call_args_list:
            dir_index = call.kwargs.get("dir_index")
            assert isinstance(getattr(dir_index, "subs_by_stem", None), dict)


# --- P1-7: Single-flight full_sync() & priority-safe disable/re-enable merge ---


class TestFullSyncSingleFlightAndAtomicDisableReenable:
    @pytest.mark.asyncio
    async def test_concurrent_full_sync_serializes_without_blocking_filtered_sync(self, tmp_path, monkeypatch):
        import asyncio

        engine1 = _make_engine(sonarr_enabled=True, radarr_enabled=False)
        engine2 = _make_engine(sonarr_enabled=True, radarr_enabled=False)
        s_data, eps, ep_files = _seed_series_on_disk(tmp_path, "SingleFlightShow", 901)

        in_flight = 0
        max_in_flight = 0
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        call_num = 0

        async def slow_get_all_series(_cfg):
            nonlocal in_flight, max_in_flight, call_num
            call_num += 1
            my_call = call_num
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                if my_call == 1:
                    first_entered.set()
                    await asyncio.wait_for(release_first.wait(), timeout=3.0)
                return [s_data]
            finally:
                in_flight -= 1

        monkeypatch.setattr("integrations.media_sync_engine.get_all_series", slow_get_all_series)
        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=eps))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=ep_files))

        task1 = asyncio.create_task(engine1.full_sync())
        await asyncio.wait_for(first_entered.wait(), timeout=2.0)

        # Start a second full_sync while task1 holds the single-flight lock
        task2 = asyncio.create_task(engine2.full_sync())
        await asyncio.sleep(0.02)
        assert in_flight == 1  # task2 must wait for task1

        # Filtered on-demand _sync_series MUST NOT block on full_sync's lock
        on_demand_res = SyncResult()
        await asyncio.wait_for(
            engine2._sync_series(
                s_data,
                "SingleFlightShow",
                on_demand_res,
                storage,
                parse_srt,
                set(storage.list_projects()),
                episode_filter={"S01E01"},
            ),
            timeout=1.5,
        )
        assert on_demand_res.errors == []

        # Now let task1 finish; task2 runs immediately after with max_in_flight == 1
        release_first.set()
        res1, res2 = await asyncio.gather(task1, task2)
        assert res1.errors == [] and res2.errors == []
        assert max_in_flight == 1
        assert call_num == 2

    @pytest.mark.asyncio
    async def test_disable_and_reenable_preserve_concurrent_edits_and_user_ignore(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)

        # Project A: will disappear from Sonarr -> disabled at end of sync, while user edits glossary & priority mid-sync.
        storage.create_project("LeavingShow", {
            "show_name": "LeavingShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 11,
            "arr_disabled": False,
            "glossary": {"terms": []},
            "context_guide": "initial",
        })
        # Project B: sync-disabled at sync start, returns in Sonarr -> re-enabled, preserving mid-sync glossary edit
        # and restoring its priority_before_ignore ("high").
        storage.create_project("ReturningShow", {
            "show_name": "ReturningShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 12,
            "translation_priority": "high",
        })
        storage.update_project_metadata("ReturningShow", {"arr_disabled": True})

        # Project C: sync-disabled at sync start, returns in Sonarr, BUT user marks it Ignored mid-sync!
        # Sync MUST NOT un-ignore it!
        storage.create_project("MidSyncUserIgnoredShow", {
            "show_name": "MidSyncUserIgnoredShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 13,
            "arr_disabled": True,
        })

        # Project D: already user-ignored at sync start, returns in Sonarr -> MUST stay ignored.
        storage.create_project("PreIgnoredShow", {
            "show_name": "PreIgnoredShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 14,
            "translation_priority": "ignored",
            "arr_disabled": True,
            "ignored_by_user": True,
        })

        series_list = [
            {"id": 12, "title": "ReturningShow", "seriesType": "standard", "path": str(tmp_path / "ret")},
            {"id": 13, "title": "MidSyncUserIgnoredShow", "seriesType": "standard", "path": str(tmp_path / "ign")},
            {"id": 14, "title": "PreIgnoredShow", "seriesType": "standard", "path": str(tmp_path / "pre")},
        ]

        async def fake_get_all_series(_cfg):
            # Simulate user edits happening AFTER full_sync snapshotted existing_project_meta
            storage.update_project_metadata("LeavingShow", {
                "glossary": {"terms": [{"term": "Sword", "translation": "Σπαθί"}]},
                "context_guide": "updated mid-sync",
                "translation_priority": "high",
            })
            storage.update_project_metadata("ReturningShow", {
                "glossary": {"terms": [{"term": "Shield", "translation": "Ασπίδα"}]},
                "context_guide": "returning edit",
            })
            # User explicitly sets MidSyncUserIgnoredShow to Ignored while sync is in flight
            storage.update_project_metadata("MidSyncUserIgnoredShow", {
                "translation_priority": "ignored",
                "ignored_by_user": True,
            })
            return series_list

        monkeypatch.setattr("integrations.media_sync_engine.get_all_series", fake_get_all_series)
        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=[]))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=[]))

        res = await engine.full_sync()
        assert res.errors == []
        assert res.disabled_projects == 1
        assert res.re_enabled_projects == 1

        # LeavingShow is disabled AND retained all mid-sync user edits + recorded priority_before_ignore="high"
        leaving = storage.load_project_metadata("LeavingShow")
        assert leaving["arr_disabled"] is True
        assert leaving["translation_priority"] == "ignored"
        assert leaving["priority_before_ignore"] == "high"
        assert not leaving.get("ignored_by_user")
        assert leaving["glossary"]["terms"] == [{"term": "Sword", "translation": "Σπαθί"}]
        assert leaving["context_guide"] == "updated mid-sync"

        # ReturningShow is re-enabled, restored "high" priority, AND kept mid-sync glossary/context edits
        returning = storage.load_project_metadata("ReturningShow")
        assert returning["arr_disabled"] is False
        assert returning["translation_priority"] == "high"
        assert returning["glossary"]["terms"] == [{"term": "Shield", "translation": "Ασπίδα"}]
        assert returning["context_guide"] == "returning edit"

        # MidSyncUserIgnoredShow and PreIgnoredShow MUST remain user-ignored!
        mid_ignored = storage.load_project_metadata("MidSyncUserIgnoredShow")
        assert mid_ignored["arr_disabled"] is True
        assert mid_ignored["translation_priority"] == "ignored"
        assert mid_ignored["ignored_by_user"] is True

        pre_ignored = storage.load_project_metadata("PreIgnoredShow")
        assert pre_ignored["arr_disabled"] is True
        assert pre_ignored["translation_priority"] == "ignored"
        assert pre_ignored["ignored_by_user"] is True

    @pytest.mark.asyncio
    async def test_duplicate_arr_sync_route_coalesces_in_flight_job(self, monkeypatch):
        import asyncio
        from routers import integrations as integrations_router
        from utils.jobs_manager import create_job, jobs

        sync_started = asyncio.Event()
        release_sync = asyncio.Event()

        async def blocked_full_sync(self, progress_callback=None):
            sync_started.set()
            await asyncio.wait_for(release_sync.wait(), timeout=3.0)
            return SyncResult()

        monkeypatch.setattr(MediaSyncEngine, "full_sync", blocked_full_sync)

        job_id = create_job("arr_sync", project_name="Arr Integration")
        runner = asyncio.create_task(integrations_router._run_arr_sync(job_id, "both", None))
        await asyncio.wait_for(sync_started.wait(), timeout=2.0)

        try:
            key = integrations_router._sync_key("both", None)
            assert integrations_router._find_coalesced_sync_job(key) == job_id
            # Different source does not coalesce with "both"
            assert integrations_router._find_coalesced_sync_job(
                integrations_router._sync_key("sonarr", None)
            ) is None
        finally:
            release_sync.set()
            await runner

        assert jobs[job_id].status == "completed"
        assert integrations_router._find_coalesced_sync_job(integrations_router._sync_key("both", None)) is None



