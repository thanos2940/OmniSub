"""Unit and regression tests for batched episode sync-state prefetch, mock-storage
fallback, concurrent Sonarr/Radarr sync with monotonic progress and failure isolation,
bounded startup load_meta concurrency, and zero extra project reads in disable/re-enable.
"""

import asyncio
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from integrations.media_sync_engine import MediaSyncEngine, SyncResult
from integrations.path_resolver import PathResolver
from integrations.radarr import RadarrConfig
from integrations.sonarr import SonarrConfig
from utils import storage
from utils.srt_parser import parse_srt


SAMPLE_EN_SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello world\n"
SAMPLE_EL_SRT = "1\n00:00:01,000 --> 00:00:02,000\nΓεια σου κόσμε\n"
SAMPLE_ASS = (
    "[Script Info]\nTitle: Test\nScriptType: v4.00+\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
    "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
    "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
    "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello\n"
)


def _make_engine(sonarr_enabled: bool = True, radarr_enabled: bool = True) -> MediaSyncEngine:
    sonarr = (
        SonarrConfig(base_url="http://sonarr.local", api_key="key", enabled=sonarr_enabled)
        if sonarr_enabled
        else None
    )
    radarr = (
        RadarrConfig(base_url="http://radarr.local", api_key="key", enabled=radarr_enabled)
        if radarr_enabled
        else None
    )
    return MediaSyncEngine(
        sonarr_config=sonarr,
        radarr_config=radarr,
        resolver=PathResolver([]),
        source_lang_code="en",
        target_lang_code="el",
        target_language="Greek",
    )


def _seed_series(tmp_path: Path, title: str, series_id: int, num_episodes: int = 3, with_subs: bool = True):
    season_dir = tmp_path / "media" / title / "Season 01"
    season_dir.mkdir(parents=True, exist_ok=True)
    episodes = []
    episode_files = []
    for i in range(1, num_episodes + 1):
        video = season_dir / f"{title} - S01E{i:02d}.mkv"
        video.write_bytes(b"video")
        if with_subs:
            sub = season_dir / f"{title} - S01E{i:02d}.en.srt"
            sub.write_text(SAMPLE_EN_SRT, encoding="utf-8")
        ep_id = series_id * 1000 + i
        file_id = series_id * 10000 + i
        episodes.append({
            "id": ep_id,
            "seasonNumber": 1,
            "episodeNumber": i,
            "title": f"Episode {i}",
            "hasFile": True,
            "episodeFileId": file_id,
        })
        episode_files.append({"id": file_id, "path": str(video)})
    series_data = {
        "id": series_id,
        "title": title,
        "seriesType": "standard",
        "path": str(season_dir.parent),
    }
    return series_data, episodes, episode_files


def _seed_movie(tmp_path: Path, title: str, year: int, radarr_id: int):
    movie_dir = tmp_path / "movies" / f"{title} ({year})"
    movie_dir.mkdir(parents=True, exist_ok=True)
    video = movie_dir / f"{title} ({year}).mkv"
    sub = movie_dir / f"{title} ({year}).en.srt"
    video.write_bytes(b"video")
    sub.write_text(SAMPLE_EN_SRT, encoding="utf-8")
    return {
        "id": radarr_id,
        "title": title,
        "year": year,
        "movieFile": {"path": str(video)},
    }


class TestLoadEpisodesSyncState:
    def test_exported_in_storage_facade(self):
        assert hasattr(storage, "load_episodes_sync_state")
        assert "load_episodes_sync_state" in storage.__all__
        assert hasattr(storage, "EpisodeSyncState")
        assert "EpisodeSyncState" in storage.__all__

    def test_missing_project_returns_empty_dict(self):
        assert storage.load_episodes_sync_state("DoesNotExist") == {}

    def test_scans_mixed_episodes_in_single_pass(self):
        proj = "BatchStateShow"
        storage.create_project(proj, {"show_name": proj, "arr_source": True})

        # 1. Episode with SRT cues, data.json, and original.srt
        storage.save_episode(
            proj,
            "S01E01",
            [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}],
            {"line_count": 1, "original_extension": "srt", "arr_sub_fingerprint": "fp1"},
            update_stats=False,
        )
        storage.save_original_subtitle(proj, "S01E01", SAMPLE_EN_SRT, filename="ep1.en.srt", update_stats=False, write_metadata=False)

        # 2. Episode with ASS original but line_count == 0 (normalization sets has_source_sub=True)
        storage.save_episode(
            proj,
            "S01E02",
            [],
            {"line_count": 0, "has_source_sub": False, "original_extension": "ass"},
            update_stats=False,
        )
        storage.save_original_subtitle(proj, "S01E02", SAMPLE_ASS, filename="ep2.en.ass", update_stats=False, write_metadata=False)

        # 3. Subtitle-less placeholder (data.json exists, no original.<ext>)
        storage.save_episode(
            proj,
            "S01E03",
            [],
            {"line_count": 0, "has_source_sub": False},
            update_stats=False,
        )

        # 4. Metadata-only episode without data.json
        storage.save_episode_metadata(
            proj,
            "S01E04",
            {"line_count": 0, "has_source_sub": False, "arr_sub_fingerprint": "fp4"},
            update_stats=False,
        )

        state = storage.load_episodes_sync_state(proj)
        assert set(state.keys()) == {"S01E01", "S01E02", "S01E03", "S01E04"}

        s1 = state["S01E01"]
        assert s1.meta["arr_sub_fingerprint"] == "fp1"
        assert s1.meta["has_source_sub"] is True
        assert s1.has_data is True
        assert s1.has_original is True

        s2 = state["S01E02"]
        assert s2.meta["has_source_sub"] is True
        assert s2.has_data is True
        assert s2.has_original is True

        s3 = state["S01E03"]
        assert s3.meta["has_source_sub"] is False
        assert s3.has_data is True
        assert s3.has_original is False

        s4 = state["S01E04"]
        assert s4.meta["arr_sub_fingerprint"] == "fp4"
        assert s4.has_data is False
        assert s4.has_original is False

    def test_rejects_escaping_symlink_directory(self, tmp_path):
        proj = "SymlinkEscapeShow"
        storage.create_project(proj, {"show_name": proj})
        ep_root = storage.project_dir(proj) / "episodes"
        ep_root.mkdir(parents=True, exist_ok=True)

        outside = tmp_path / "outside_dir"
        outside.mkdir()
        (outside / "metadata.json").write_text('{"line_count": 1}', encoding="utf-8")

        link = ep_root / "S01E01"
        try:
            os.symlink(outside, link, target_is_directory=True)
        except OSError:
            pytest.skip("Symlinks not permitted in this environment")

        with pytest.raises(ValueError, match="escapes projects directory"):
            storage.load_episodes_sync_state(proj)


class TestSeriesBatchPrefetchAndFallback:
    @pytest.mark.asyncio
    async def test_sync_series_uses_single_batch_prefetch_and_no_event_loop_episode_dir(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)
        s_data, eps, ep_files = _seed_series(tmp_path, "PrefetchSeries", 101, num_episodes=5, with_subs=True)
        # Also make episode 5 subtitle-less to exercise both branches
        (Path(ep_files[4]["path"]).parent / "PrefetchSeries - S01E05.en.srt").unlink()

        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=eps))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=ep_files))

        # Initial import
        res1 = SyncResult()
        await engine._sync_series(s_data, "PrefetchSeries", res1, storage, parse_srt, set())
        assert res1.errors == []
        assert res1.new_episodes == 5

        # Steady-state sync: must call load_episodes_sync_state once and 0 per-episode calls
        preloaded = storage.load_project_metadata("PrefetchSeries")
        main_thread_id = threading.get_ident()
        event_loop_ep_dir_calls = []
        orig_episode_dir = storage.episode_dir

        def spy_episode_dir(*args, **kwargs):
            if threading.get_ident() == main_thread_id:
                event_loop_ep_dir_calls.append(args)
            return orig_episode_dir(*args, **kwargs)

        with (
            patch.object(storage, "load_episodes_sync_state", wraps=storage.load_episodes_sync_state) as mock_batch,
            patch.object(storage, "load_episode_metadata", wraps=storage.load_episode_metadata) as mock_load_ep,
            patch.object(storage, "original_subtitle_exists", wraps=storage.original_subtitle_exists) as mock_orig_exists,
            patch.object(storage, "episode_dir", side_effect=spy_episode_dir),
        ):
            res2 = SyncResult()
            await engine._sync_series(
                s_data,
                "PrefetchSeries",
                res2,
                storage,
                parse_srt,
                {"PrefetchSeries"},
                preloaded_meta=preloaded,
            )

        assert res2.errors == []
        assert mock_batch.call_count == 1
        assert mock_load_ep.call_count == 0
        assert mock_orig_exists.call_count == 0
        assert event_loop_ep_dir_calls == []

    @pytest.mark.asyncio
    async def test_sync_series_fallback_when_mock_storage_lacks_batch_helper(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=False)
        s_data, eps, ep_files = _seed_series(tmp_path, "MockFallbackSeries", 102, num_episodes=2, with_subs=True)
        # Make episode 2 subtitle-less
        (Path(ep_files[1]["path"]).parent / "MockFallbackSeries - S01E02.en.srt").unlink()

        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=eps))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=ep_files))

        # Initial import on real storage so files exist
        await engine._sync_series(s_data, "MockFallbackSeries", SyncResult(), storage, parse_srt, set())

        # Build a mock storage object WITHOUT load_episodes_sync_state
        load_ep_calls = []
        orig_exists_calls = []
        ep_dir_threads = []
        main_thread_id = threading.get_ident()

        def mock_load_ep(proj, ep):
            load_ep_calls.append((proj, ep))
            meta = storage.load_episode_metadata(proj, ep)
            if ep == "S01E02" and meta is not None:
                # Force original_subtitle_exists fallback check
                meta["has_source_sub"] = None
            return meta

        def mock_orig_exists(proj, ep):
            orig_exists_calls.append((proj, ep))
            return storage.original_subtitle_exists(proj, ep)

        def mock_ep_dir(proj, ep):
            ep_dir_threads.append(threading.get_ident())
            return storage.episode_dir(proj, ep)

        mock_storage = SimpleNamespace(
            load_project_metadata=storage.load_project_metadata,
            save_project_metadata=storage.save_project_metadata,
            update_project_metadata=storage.update_project_metadata,
            load_episode_metadata=mock_load_ep,
            save_episode_metadata=storage.save_episode_metadata,
            save_episode=storage.save_episode,
            episode_dir=mock_ep_dir,
            original_subtitle_exists=mock_orig_exists,
            list_episodes=storage.list_episodes,
            delete_episode=storage.delete_episode,
        )
        assert not hasattr(mock_storage, "load_episodes_sync_state")

        res = SyncResult()
        preloaded = storage.load_project_metadata("MockFallbackSeries")
        await engine._sync_series(
            s_data,
            "MockFallbackSeries",
            res,
            mock_storage,
            parse_srt,
            {"MockFallbackSeries"},
            preloaded_meta=preloaded,
        )

        assert res.errors == []
        assert ("MockFallbackSeries", "S01E01") in load_ep_calls
        assert ("MockFallbackSeries", "S01E02") in load_ep_calls
        assert ("MockFallbackSeries", "S01E02") in orig_exists_calls
        # Even in fallback mode, episode_dir must be called off the event-loop thread
        assert ep_dir_threads
        assert all(tid != main_thread_id for tid in ep_dir_threads)


class TestConcurrentSourcesAndBoundedStartup:
    @pytest.mark.asyncio
    async def test_full_sync_overlaps_sonarr_and_radarr_with_monotonic_progress(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=True)
        s_data, eps, ep_files = _seed_series(tmp_path, "OverlapShow", 201, num_episodes=1)
        movie = _seed_movie(tmp_path, "OverlapMovie", 2024, 301)

        both_started = asyncio.Event()
        started = {"sonarr": False, "radarr": False}

        async def slow_get_all_series(_cfg):
            started["sonarr"] = True
            if started["radarr"]:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=2.0)
            return [s_data]

        async def slow_get_all_movies(_cfg):
            started["radarr"] = True
            if started["sonarr"]:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=2.0)
            return [movie]

        monkeypatch.setattr("integrations.media_sync_engine.get_all_series", slow_get_all_series)
        monkeypatch.setattr("integrations.media_sync_engine.get_episodes", AsyncMock(return_value=eps))
        monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", AsyncMock(return_value=ep_files))
        monkeypatch.setattr("integrations.media_sync_engine.get_all_movies", slow_get_all_movies)

        progress_events = []

        def on_progress(progress: float, message: str):
            progress_events.append((progress, message))

        res = await engine.full_sync(progress_callback=on_progress)

        assert both_started.is_set(), "Sonarr and Radarr did not overlap concurrently"
        assert res.errors == []
        assert res.new_projects == 2
        assert len(res.synced_series) == 1
        assert len(res.synced_movies) == 1

        # Verify monotonic progress and bounds
        pcts = [p for p, _ in progress_events]
        assert pcts == sorted(pcts), f"Non-monotonic progress: {progress_events}"
        sync_pcts = [p for p, m in progress_events if "Fetching" in m or "Synced" in m]
        assert sync_pcts
        assert all(5.0 <= p <= 90.0 for p in sync_pcts)

    @pytest.mark.asyncio
    async def test_full_sync_failure_isolation_between_sonarr_and_radarr(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=True)
        movie = _seed_movie(tmp_path, "SurvivorMovie", 2025, 302)

        monkeypatch.setattr(
            "integrations.media_sync_engine.get_all_series",
            AsyncMock(side_effect=RuntimeError("Sonarr down")),
        )
        monkeypatch.setattr("integrations.media_sync_engine.get_all_movies", AsyncMock(return_value=[movie]))

        res = await engine.full_sync()
        assert any("Sonarr down" in e for e in res.errors)
        assert len(res.synced_movies) == 1
        assert res.new_projects == 1

    @pytest.mark.asyncio
    async def test_full_sync_bounds_startup_load_meta_concurrency(self, monkeypatch):
        engine = _make_engine(sonarr_enabled=False, radarr_enabled=False)

        total_projects = 40
        for i in range(total_projects):
            storage.create_project(f"StartupProj_{i:02d}", {"show_name": f"StartupProj_{i:02d}", "arr_source": True})

        lock = threading.Lock()
        in_flight = 0
        peak_in_flight = 0
        orig_load = storage.load_project_metadata

        def slow_load_project_metadata(p_name):
            nonlocal in_flight, peak_in_flight
            with lock:
                in_flight += 1
                if in_flight > peak_in_flight:
                    peak_in_flight = in_flight
            try:
                time.sleep(0.01)
                return orig_load(p_name)
            finally:
                with lock:
                    in_flight -= 1

        with patch.object(storage, "load_project_metadata", side_effect=slow_load_project_metadata):
            res = await engine.full_sync()

        assert res.errors == []
        assert 1 <= peak_in_flight <= 16

    @pytest.mark.asyncio
    async def test_disable_and_reenable_issue_zero_extra_project_reads(self, tmp_path, monkeypatch):
        engine = _make_engine(sonarr_enabled=True, radarr_enabled=True)

        # Active series that stays present
        s_keep, eps_keep, ep_files_keep = _seed_series(tmp_path, "KeepShow", 401, num_episodes=1)
        storage.create_project("KeepShow", {
            "show_name": "KeepShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 401,
            "arr_disabled": False,
        })
        # Active movie that gets removed from Radarr -> should be disabled
        storage.create_project("RemovedMovie (2023)", {
            "show_name": "RemovedMovie",
            "arr_source": True,
            "arr_media_type": "movie",
            "arr_radarr_id": 501,
            "arr_disabled": False,
        })
        # Active movie that stays present so Radarr doesn't hit empty-response safeguard
        m_keep = _seed_movie(tmp_path, "KeepMovie", 2024, 502)
        storage.create_project("KeepMovie (2024)", {
            "show_name": "KeepMovie",
            "arr_source": True,
            "arr_media_type": "movie",
            "arr_radarr_id": 502,
            "arr_disabled": False,
        })
        # Sync-disabled series that reappears -> should be re-enabled
        s_restore, eps_restore, ep_files_restore = _seed_series(tmp_path, "RestoreShow", 402, num_episodes=1)
        storage.create_project("RestoreShow", {
            "show_name": "RestoreShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 402,
            "arr_disabled": True,
        })
        # User-ignored series that reappears -> must stay disabled & ignored
        s_ignored, eps_ignored, ep_files_ignored = _seed_series(tmp_path, "IgnoredShow", 403, num_episodes=1)
        storage.create_project("IgnoredShow", {
            "show_name": "IgnoredShow",
            "arr_source": True,
            "arr_media_type": "series",
            "arr_sonarr_id": 403,
            "arr_disabled": True,
            "ignored_by_user": True,
            "translation_priority": "ignored",
        })

        ep_map = {401: eps_keep, 402: eps_restore, 403: eps_ignored}
        ep_file_map = {401: ep_files_keep, 402: ep_files_restore, 403: ep_files_ignored}

        monkeypatch.setattr(
            "integrations.media_sync_engine.get_all_series",
            AsyncMock(return_value=[s_keep, s_restore, s_ignored]),
        )
        monkeypatch.setattr(
            "integrations.media_sync_engine.get_episodes",
            AsyncMock(side_effect=lambda _cfg, sid: ep_map[sid]),
        )
        monkeypatch.setattr(
            "integrations.media_sync_engine.get_episode_files",
            AsyncMock(side_effect=lambda _cfg, sid: ep_file_map[sid]),
        )
        monkeypatch.setattr(
            "integrations.media_sync_engine.get_all_movies",
            AsyncMock(return_value=[m_keep]),
        )

        existing_count = len(storage.list_projects())
        assert existing_count == 5

        with patch.object(storage, "load_project_metadata", wraps=storage.load_project_metadata) as mock_load:
            res = await engine.full_sync()

        assert res.errors == []
        assert res.disabled_projects == 1
        assert res.re_enabled_projects == 1
        # Exactly 1 preload per existing project, 0 reloads in disable_project or re_enable_project
        assert mock_load.call_count == existing_count

        assert storage.load_project_metadata("RemovedMovie (2023)")["arr_disabled"] is True
        assert storage.load_project_metadata("RestoreShow")["arr_disabled"] is False
        assert storage.load_project_metadata("IgnoredShow")["arr_disabled"] is True
        assert storage.load_project_metadata("IgnoredShow")["ignored_by_user"] is True
