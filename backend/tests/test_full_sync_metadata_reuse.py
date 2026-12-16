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
        # 1 coalesced update_project_metadata per existing project, 0 direct save_project_metadata
        assert mock_update.call_count == 5
        assert mock_save.call_count == 0
        # Exactly 1 os.fsync per existing project (down from 2)
        assert fsync_calls == 5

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
        # 3 preloads + 1 reload in re_enable_project ONLY for SyncDisabledShow
        assert mock_load.call_count == 4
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
