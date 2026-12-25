"""Regression tests for _store_project_stats equality guard, sync_project_disk
zero-mutation gating, and overview_cache consistency when counts are unchanged.
"""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from services import universe as uv
from services.disk_sync_service import DiskSyncService
from utils import metadata_index, storage
from utils.storage_modules import project_store, stats_and_index


SAMPLE_EN_SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello world\n"
SAMPLE_EL_SRT = "1\n00:00:01,000 --> 00:00:02,000\nΓεια σου κόσμε\n"

SAMPLE_TRANSLATED_CUES = [
    {
        "id": "1",
        "timecode": "00:00:01,000 --> 00:00:02,000",
        "original": "Hello world",
        "translated": "Γεια σου κόσμε",
        "translations": {"el": "Γεια σου κόσμε"},
    }
]


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    db_file = tmp_path / "test_stats_guard.db"
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(metadata_index, "DB_FILE", db_file)
    metadata_index._init()
    stats_and_index.invalidate_arr_library_cache()
    uv.invalidate_overview_cache()
    return tmp_path, projects_dir, db_file


def _make_synced_project(
    tmp_path: Path,
    project_name: str,
    num_episodes: int = 3,
    translated_count: int = 3,
    project_type: str = "series",
):
    media_dir = tmp_path / "media" / project_name / "Season 01"
    media_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "show_name": project_name,
        "target_language": "Greek",
        "path": str(media_dir.parent),
    }
    if project_type == "movie":
        meta["type"] = "movie"
    storage.create_project(project_name, meta)

    for i in range(1, num_episodes + 1):
        ep = f"S01E{i:02d}"
        video = media_dir / f"{project_name} - {ep}.mkv"
        en_sub = media_dir / f"{project_name} - {ep}.en.srt"
        el_sub = media_dir / f"{project_name} - {ep}.el.srt"
        video.write_bytes(b"video")
        en_sub.write_text(SAMPLE_EN_SRT, encoding="utf-8")
        is_translated = i <= translated_count
        if is_translated:
            el_sub.write_text(SAMPLE_EL_SRT, encoding="utf-8")

        cues = (
            SAMPLE_TRANSLATED_CUES
            if is_translated
            else [
                {
                    "id": "1",
                    "timecode": "00:00:01,000 --> 00:00:02,000",
                    "original": "Hello world",
                    "translated": "",
                }
            ]
        )
        ep_meta = {
            "episode_name": ep,
            "line_count": 1,
            "arr_media_path": str(video),
            "arr_sub_path": str(en_sub),
            "arr_target_path": str(el_sub) if is_translated else None,
            "has_source_sub": True,
            "arr_has_target": is_translated,
            "translated": is_translated,
            "translation_status": "completed" if is_translated else "untranslated",
        }
        storage.save_episode(project_name, ep, cues, ep_meta, update_stats=False)

    stats_and_index.update_project_stats_on_change(project_name)
    return media_dir


def _instrument_write_counters(monkeypatch):
    counters = {
        "stats_calls": 0,
        "save_project_metadata": 0,
        "fsync": 0,
        "upsert_project": 0,
        "cache_sorts": 0,
    }

    orig_stats = stats_and_index.update_project_stats_on_change
    orig_save_meta = project_store.save_project_metadata
    orig_fsync = os.fsync
    orig_upsert_project = metadata_index.upsert_project
    orig_finalize_lib = stats_and_index._finalize_library
    orig_finalize_arr = stats_and_index._finalize_arr_library

    def wrapped_stats(*args, **kwargs):
        counters["stats_calls"] += 1
        return orig_stats(*args, **kwargs)

    def wrapped_save_meta(*args, **kwargs):
        counters["save_project_metadata"] += 1
        return orig_save_meta(*args, **kwargs)

    def wrapped_fsync(*args, **kwargs):
        counters["fsync"] += 1
        return orig_fsync(*args, **kwargs)

    def wrapped_upsert_project(*args, **kwargs):
        counters["upsert_project"] += 1
        return orig_upsert_project(*args, **kwargs)

    def wrapped_finalize_lib(*args, **kwargs):
        counters["cache_sorts"] += 1
        return orig_finalize_lib(*args, **kwargs)

    def wrapped_finalize_arr(*args, **kwargs):
        counters["cache_sorts"] += 1
        return orig_finalize_arr(*args, **kwargs)

    monkeypatch.setattr(stats_and_index, "update_project_stats_on_change", wrapped_stats)
    monkeypatch.setattr(storage, "update_project_stats_on_change", wrapped_stats)
    monkeypatch.setattr(project_store, "save_project_metadata", wrapped_save_meta)
    monkeypatch.setattr(os, "fsync", wrapped_fsync)
    monkeypatch.setattr(metadata_index, "upsert_project", wrapped_upsert_project)
    monkeypatch.setattr(stats_and_index, "_finalize_library", wrapped_finalize_lib)
    monkeypatch.setattr(stats_and_index, "_finalize_arr_library", wrapped_finalize_arr)

    return counters


class TestStoreProjectStatsEqualityGuard:
    def test_skips_save_when_series_and_movie_counts_match(self, isolated_env, monkeypatch):
        tmp_path, _, _ = isolated_env
        _make_synced_project(tmp_path, "UnchangedSeries", num_episodes=3, translated_count=2)
        _make_synced_project(tmp_path, "UnchangedMovie", num_episodes=2, translated_count=1, project_type="movie")

        # Warm both library caches so any save_project_metadata would trigger cache resorts.
        stats_and_index.get_library()
        stats_and_index.get_arr_library()

        counters = _instrument_write_counters(monkeypatch)

        stats_and_index.update_project_stats_on_change("UnchangedSeries")
        stats_and_index.update_project_stats_on_change("UnchangedMovie")

        assert counters["stats_calls"] == 2
        assert counters["save_project_metadata"] == 0
        assert counters["fsync"] == 0
        assert counters["upsert_project"] == 0
        assert counters["cache_sorts"] == 0

    def test_persists_when_counts_differ(self, isolated_env, monkeypatch):
        tmp_path, _, _ = isolated_env
        _make_synced_project(tmp_path, "ChangedCountsShow", num_episodes=2, translated_count=1)

        # Mark episode 2 translated directly in episode metadata without updating project stats yet.
        ep2_meta = storage.load_episode_metadata("ChangedCountsShow", "S01E02")
        ep2_meta["translated"] = True
        ep2_meta["arr_has_target"] = True
        storage.save_episode_metadata("ChangedCountsShow", "S01E02", ep2_meta, update_stats=False)

        counters = _instrument_write_counters(monkeypatch)
        stats_and_index.update_project_stats_on_change("ChangedCountsShow")

        assert counters["save_project_metadata"] == 1
        meta = storage.load_project_metadata("ChangedCountsShow")
        assert meta["arr_total_episodes"] == 2
        assert meta["arr_translated_episodes"] == 2

    @pytest.mark.parametrize(
        "stored_total,stored_translated",
        [
            (None, 1),
            (1, None),
            (None, None),
            (True, 1),
            (1, True),
            (False, 0),
        ],
    )
    def test_repairs_none_and_boolean_counts(
        self, isolated_env, monkeypatch, stored_total, stored_translated
    ):
        tmp_path, _, _ = isolated_env
        num_eps = 1 if stored_total is not False else 0
        translated = 1 if stored_translated not in (0, False) else 0
        proj = f"RepairShow_{stored_total}_{stored_translated}"
        if num_eps > 0:
            _make_synced_project(tmp_path, proj, num_episodes=num_eps, translated_count=translated)
        else:
            storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})

        meta = storage.load_project_metadata(proj)
        meta["arr_total_episodes"] = stored_total
        meta["arr_translated_episodes"] = stored_translated
        storage.save_project_metadata(proj, meta)

        counters = _instrument_write_counters(monkeypatch)
        stats_and_index.update_project_stats_on_change(proj)

        assert counters["save_project_metadata"] == 1
        repaired = storage.load_project_metadata(proj)
        assert type(repaired["arr_total_episodes"]) is int
        assert type(repaired["arr_translated_episodes"]) is int
        assert repaired["arr_total_episodes"] == num_eps
        assert repaired["arr_translated_episodes"] == translated


class TestDiskSyncZeroMutationGate:
    def test_noop_sync_skips_stats_writes_fsync_upsert_and_cache_sorts(self, isolated_env, monkeypatch):
        tmp_path, _, _ = isolated_env
        _make_synced_project(tmp_path, "NoopShow", num_episodes=4, translated_count=4)

        # Warm both library caches.
        stats_and_index.get_library()
        stats_and_index.get_arr_library()

        counters = _instrument_write_counters(monkeypatch)
        service = DiskSyncService()
        res = service.sync_project_disk("NoopShow")

        assert res["success"] is True
        assert res["translations_found"] == 0
        assert res["translations_removed"] == 0
        assert res["cues_imported"] == 0
        assert res["new_episodes_added"] == 0
        assert res["subtitles_renamed"] == 0
        assert counters["stats_calls"] == 0
        assert counters["save_project_metadata"] == 0
        assert counters["fsync"] == 0
        assert counters["upsert_project"] == 0
        assert counters["cache_sorts"] == 0

    @pytest.mark.parametrize(
        "stored_total,stored_translated",
        [
            (None, 2),
            (2, None),
            (None, None),
            (True, 1),
            (1, True),
        ],
    )
    def test_noop_sync_repairs_missing_or_bool_counts(
        self, isolated_env, monkeypatch, stored_total, stored_translated
    ):
        tmp_path, _, _ = isolated_env
        num_eps = 1 if stored_total is True or stored_translated is True else 2
        proj = f"MissingStatsShow_{stored_total}_{stored_translated}"
        _make_synced_project(tmp_path, proj, num_episodes=num_eps, translated_count=num_eps)

        meta = storage.load_project_metadata(proj)
        meta["arr_total_episodes"] = stored_total
        meta["arr_translated_episodes"] = stored_translated
        storage.save_project_metadata(proj, meta)

        counters = _instrument_write_counters(monkeypatch)
        service = DiskSyncService()
        res = service.sync_project_disk(proj)

        assert res["success"] is True
        assert counters["stats_calls"] == 1
        assert counters["save_project_metadata"] == 1
        repaired = storage.load_project_metadata(proj)
        assert type(repaired["arr_total_episodes"]) is int
        assert type(repaired["arr_translated_episodes"]) is int
        assert repaired["arr_total_episodes"] == num_eps
        assert repaired["arr_translated_episodes"] == num_eps

    def test_sync_with_translation_found_and_removed_updates_stats_once(self, isolated_env, monkeypatch):
        tmp_path, _, _ = isolated_env
        media_dir = _make_synced_project(tmp_path, "TranslateMutateShow", num_episodes=2, translated_count=1)
        service = DiskSyncService()

        # Add target subtitle for S01E02 -> translation found
        el_sub_2 = media_dir / "TranslateMutateShow - S01E02.el.srt"
        el_sub_2.write_text(SAMPLE_EL_SRT, encoding="utf-8")

        counters = _instrument_write_counters(monkeypatch)
        res = service.sync_project_disk("TranslateMutateShow")
        assert res["success"] is True
        assert res["translations_found"] == 1
        assert counters["stats_calls"] == 1
        assert counters["save_project_metadata"] == 1
        assert storage.load_project_metadata("TranslateMutateShow")["arr_translated_episodes"] == 2

        # Remove target subtitle for S01E02 -> translation removed.
        # Because S01E02 still has translated=True in metadata, computed counts stay (2, 2),
        # so sync calls update_project_stats_on_change once and _store_project_stats skips project.json write.
        el_sub_2.unlink()
        counters2 = _instrument_write_counters(monkeypatch)
        res2 = service.sync_project_disk("TranslateMutateShow")
        assert res2["success"] is True
        assert res2["translations_removed"] == 1
        assert counters2["stats_calls"] == 1
        assert counters2["save_project_metadata"] == 0
        assert storage.load_project_metadata("TranslateMutateShow")["arr_translated_episodes"] == 2

        # When an episode only had arr_has_target=True (translated=False), removing its target sub
        # drops translated_count from 2 to 1 and persists project.json.
        el_sub_2.write_text(SAMPLE_EL_SRT, encoding="utf-8")
        ep2_meta = storage.load_episode_metadata("TranslateMutateShow", "S01E02")
        ep2_meta["arr_has_target"] = True
        ep2_meta["arr_target_path"] = str(el_sub_2)
        ep2_meta["translated"] = False
        storage.save_episode_metadata("TranslateMutateShow", "S01E02", ep2_meta, update_stats=True)
        el_sub_2.unlink()

        counters3 = _instrument_write_counters(monkeypatch)
        res3 = service.sync_project_disk("TranslateMutateShow")
        assert res3["success"] is True
        assert res3["translations_removed"] == 1
        assert counters3["stats_calls"] == 1
        assert counters3["save_project_metadata"] == 1
        assert storage.load_project_metadata("TranslateMutateShow")["arr_translated_episodes"] == 1

    def test_sync_with_new_episode_updates_stats_once(self, isolated_env, monkeypatch):
        tmp_path, _, _ = isolated_env
        media_dir = _make_synced_project(tmp_path, "NewEpShow", num_episodes=2, translated_count=2)
        (media_dir / "NewEpShow - S01E03.mkv").write_bytes(b"video")
        (media_dir / "NewEpShow - S01E03.en.srt").write_text(SAMPLE_EN_SRT, encoding="utf-8")

        counters = _instrument_write_counters(monkeypatch)
        service = DiskSyncService()
        res = service.sync_project_disk("NewEpShow")

        assert res["success"] is True
        assert res["new_episodes_added"] == 1
        assert counters["stats_calls"] == 1
        assert counters["save_project_metadata"] >= 1
        meta = storage.load_project_metadata("NewEpShow")
        assert meta["arr_total_episodes"] == 3
        assert meta["arr_translated_episodes"] == 2

    def test_sync_with_rename_or_path_update_calls_stats_once_and_skips_project_write_when_counts_unchanged(
        self, isolated_env, monkeypatch
    ):
        tmp_path, _, _ = isolated_env
        media_dir = tmp_path / "media" / "RenameNoCountChange" / "Season 01"
        media_dir.mkdir(parents=True, exist_ok=True)
        storage.create_project(
            "RenameNoCountChange",
            {
                "show_name": "RenameNoCountChange",
                "target_language": "Greek",
                "path": str(media_dir.parent),
            },
        )
        new_video = media_dir / "Show - S01E01 Opus.mkv"
        old_el = media_dir / "Show - S01E01 AAC.el.srt"
        new_video.write_bytes(b"video")
        old_el.write_text(SAMPLE_EL_SRT, encoding="utf-8")

        storage.save_episode(
            "RenameNoCountChange",
            "S01E01",
            SAMPLE_TRANSLATED_CUES,
            {
                "episode_name": "S01E01",
                "line_count": 1,
                "arr_media_path": str(new_video),
                "arr_target_path": str(old_el),
                "arr_has_target": True,
                "translated": True,
                "translation_status": "completed",
            },
            update_stats=True,
        )

        counters = _instrument_write_counters(monkeypatch)
        service = DiskSyncService()
        res = service.sync_project_disk("RenameNoCountChange")

        assert res["success"] is True
        assert res["subtitles_renamed"] == 1
        assert counters["stats_calls"] == 1
        # Counts stayed (1, 1), so _store_project_stats skips rewriting project.json
        assert counters["save_project_metadata"] == 0


class TestOverviewCacheConsistencyWithUnchangedCounts:
    def test_overview_cache_invalidates_when_save_and_delete_episode_keep_counts_unchanged(
        self, isolated_env, monkeypatch
    ):
        storage.create_project("Test Universe", {"show_name": "Test Universe", "type": "parent"})
        storage.create_project(
            "Member Show",
            {
                "show_name": "Member Show",
                "parent_project": "Test Universe",
                "target_language": "Greek",
                "arr_total_episodes": 10,
                "arr_translated_episodes": 0,
            },
        )

        # Warm overview cache.
        uv.overview("Test Universe")
        assert len(uv._overview_cache) == 1

        counters = _instrument_write_counters(monkeypatch)
        # Save an untranslated episode with update_stats=True: computed counts remain (10, 0).
        storage.save_episode(
            "Member Show",
            "S01E01",
            [{"id": "1", "original": "Hi", "translated": ""}],
            {"translated": False, "arr_has_target": False},
            update_stats=True,
        )
        assert counters["save_project_metadata"] == 0
        assert len(uv._overview_cache) == 0

        # Re-warm overview cache, then delete the untranslated episode: counts still remain (10, 0).
        uv.overview("Test Universe")
        assert len(uv._overview_cache) == 1
        assert storage.delete_episode("Member Show", "S01E01") is True
        assert counters["save_project_metadata"] == 0
        assert len(uv._overview_cache) == 0
