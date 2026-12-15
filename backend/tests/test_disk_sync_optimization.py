"""Tests verifying DiskSyncService scan snapshot reuse, stat filtering/caching,
lazy cue loading, batched active-queue checks, and single metadata_index upserts.
"""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from services.disk_sync_service import DiskSyncService
from services.agent_task_service import agent_task_service
from utils import metadata_index, storage
from utils.subtitle_naming import plan_directory
from utils.translation_queue import TranslationQueue, KIND_TRANSLATION


SAMPLE_EN_SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello world\n"
SAMPLE_EL_SRT = "1\n00:00:01,000 --> 00:00:02,000\nΓεια σου κόσμε\n"


def _make_completed_project(tmp_path: Path, project_name: str, num_episodes: int = 5, arr_disabled: bool = False):
    media_dir = tmp_path / "media" / project_name / "Season 01"
    media_dir.mkdir(parents=True, exist_ok=True)
    storage.create_project(project_name, {
        "show_name": project_name,
        "target_language": "Greek",
        "path": str(media_dir.parent),
        "arr_disabled": arr_disabled,
    })

    for i in range(1, num_episodes + 1):
        ep = f"S01E{i:02d}"
        video = media_dir / f"{project_name} - {ep}.mkv"
        en_sub = media_dir / f"{project_name} - {ep}.en.srt"
        el_sub = media_dir / f"{project_name} - {ep}.el.srt"
        video.write_bytes(b"video")
        en_sub.write_text(SAMPLE_EN_SRT, encoding="utf-8")
        el_sub.write_text(SAMPLE_EL_SRT, encoding="utf-8")

        cues = [{
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:02,000",
            "original": "Hello world",
            "translated": "Γεια σου κόσμε",
            "translations": {"el": "Γεια σου κόσμε"},
        }]
        meta = {
            "episode_name": ep,
            "line_count": 1,
            "arr_media_path": str(video),
            "arr_sub_path": str(en_sub),
            "arr_target_path": str(el_sub),
            "has_source_sub": True,
            "arr_has_target": True,
            "translated": True,
            "translation_status": "completed",
        }
        storage.save_episode(project_name, ep, cues, meta, update_stats=False)

    return media_dir


class TestDiskSyncOptimizations:

    def test_single_directory_discovery_and_scandir_per_sync(self, tmp_path, monkeypatch):
        project = "SingleScanShow"
        media_dir = _make_completed_project(tmp_path, project, num_episodes=4)
        service = DiskSyncService()

        dir_discovery_calls = 0
        # Wrap _get_project_directories so we measure the file-scan phase of sync_project_disk
        # separately from project-tree discovery (which may inspect season dirs for nested Subs/).
        in_discovery = False
        orig_get_dirs = service._get_project_directories

        def counting_get_dirs(*args, **kwargs):
            nonlocal dir_discovery_calls, in_discovery
            dir_discovery_calls += 1
            in_discovery = True
            try:
                return orig_get_dirs(*args, **kwargs)
            finally:
                in_discovery = False

        scandir_counts = {}
        orig_scandir = os.scandir

        def counting_scandir(path="."):
            if not in_discovery:
                key = str(Path(path)).lower()
                scandir_counts[key] = scandir_counts.get(key, 0) + 1
            return orig_scandir(path)

        monkeypatch.setattr(service, "_get_project_directories", counting_get_dirs)
        monkeypatch.setattr(os, "scandir", counting_scandir)

        res = service.sync_project_disk(project)
        assert res["success"] is True
        assert dir_discovery_calls == 1
        assert scandir_counts.get(str(media_dir).lower(), 0) == 1

    def test_rename_updates_snapshot_in_place_without_rescanning(self, tmp_path, monkeypatch):
        project = "RenameSnapshotShow"
        media_dir = tmp_path / "media" / project / "Season 01"
        media_dir.mkdir(parents=True, exist_ok=True)
        storage.create_project(project, {
            "show_name": project,
            "target_language": "Greek",
            "path": str(media_dir.parent),
        })

        # Video upgraded from AAC to Opus, subtitle still has old AAC name
        new_video = media_dir / "Show - S01E01 Opus.mkv"
        old_el = media_dir / "Show - S01E01 AAC.el.srt"
        new_video.write_bytes(b"video")
        old_el.write_text(SAMPLE_EL_SRT, encoding="utf-8")

        storage.save_episode_metadata(project, "S01E01", {
            "episode_name": "S01E01",
            "arr_media_path": str(new_video),
            "arr_target_path": str(old_el),
            "translated": False,
        }, update_stats=False)

        service = DiskSyncService()
        in_discovery = False
        orig_get_dirs = service._get_project_directories

        def wrapped_get_dirs(*args, **kwargs):
            nonlocal in_discovery
            in_discovery = True
            try:
                return orig_get_dirs(*args, **kwargs)
            finally:
                in_discovery = False

        scandir_counts = {}
        orig_scandir = os.scandir

        def counting_scandir(path="."):
            if not in_discovery:
                key = str(Path(path)).lower()
                scandir_counts[key] = scandir_counts.get(key, 0) + 1
            return orig_scandir(path)

        monkeypatch.setattr(service, "_get_project_directories", wrapped_get_dirs)
        monkeypatch.setattr(os, "scandir", counting_scandir)

        res = service.sync_project_disk(project)
        assert res["success"] is True
        assert res["subtitles_renamed"] == 1
        assert scandir_counts.get(str(media_dir).lower(), 0) == 1
        expected_new_el = media_dir / "Show - S01E01 Opus.el.srt"
        assert expected_new_el.is_file()
        meta = storage.load_episode_metadata(project, "S01E01")
        assert Path(meta["arr_target_path"]) == expected_new_el
        assert meta["arr_has_target"] is True

    def test_no_stat_on_non_matching_subtitles(self, tmp_path, monkeypatch):
        project = "StatFilterShow"
        media_dir = _make_completed_project(tmp_path, project, num_episodes=3)
        # Add many unrelated/non-matching subtitle files in the same folder
        non_matching = []
        for idx in range(20):
            f = media_dir / f"OtherShow - S09E{idx + 1:02d}.el.srt"
            f.write_text(SAMPLE_EL_SRT, encoding="utf-8")
            non_matching.append(str(f).lower())
            f2 = media_dir / f"BonusFeature_{idx + 1:02d}.fr.srt"
            f2.write_text(SAMPLE_EN_SRT, encoding="utf-8")
            non_matching.append(str(f2).lower())

        stat_paths = []
        orig_path_stat = Path.stat
        orig_scandir = os.scandir

        class TrackingDirEntry:
            def __init__(self, entry):
                self._entry = entry
                self.path = entry.path
                self.name = entry.name

            def is_file(self, *args, **kwargs):
                return self._entry.is_file(*args, **kwargs)

            def is_dir(self, *args, **kwargs):
                return self._entry.is_dir(*args, **kwargs)

            def stat(self, *args, **kwargs):
                stat_paths.append(str(self._entry.path).lower())
                return self._entry.stat(*args, **kwargs)

        class TrackingScandir:
            def __init__(self, it):
                self._it = it

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self._it.__exit__(*args)

            def __iter__(self):
                for e in self._it:
                    yield TrackingDirEntry(e)

        def tracking_path_stat(self, *args, **kwargs):
            stat_paths.append(str(self).lower())
            return orig_path_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", tracking_path_stat)
        monkeypatch.setattr(os, "scandir", lambda p=".": TrackingScandir(orig_scandir(p)))

        service = DiskSyncService()
        res = service.sync_project_disk(project)
        assert res["success"] is True

        non_matching_set = set(non_matching)
        stat_on_non_matching = [p for p in stat_paths if p in non_matching_set]
        assert stat_on_non_matching == [], f"Unexpected stat() calls on non-matching files: {stat_on_non_matching}"

        # Each matched subtitle file should be stat'd at most once via cache
        for i in range(1, 4):
            en_key = str(media_dir / f"{project} - S01E{i:02d}.en.srt").lower()
            el_key = str(media_dir / f"{project} - S01E{i:02d}.el.srt").lower()
            assert stat_paths.count(en_key) <= 1
            assert stat_paths.count(el_key) <= 1

    def test_lazy_load_episode_data_skipped_for_completed_and_import_cues_false(self, tmp_path):
        project = "LazyCueShow"
        _make_completed_project(tmp_path, project, num_episodes=3)
        service = DiskSyncService()

        with patch.object(storage, "load_episode_data", wraps=storage.load_episode_data) as mock_load:
            res1 = service.sync_project_disk(project, import_cues=True)
            assert res1["success"] is True
            assert mock_load.call_count == 0

            res2 = service.sync_project_disk(project, import_cues=False)
            assert res2["success"] is True
            assert mock_load.call_count == 0

    def test_import_cues_reads_data_json_once_not_twice(self, tmp_path):
        project = "SingleCueReadShow"
        media_dir = tmp_path / "media" / project / "Season 01"
        media_dir.mkdir(parents=True, exist_ok=True)
        storage.create_project(project, {
            "show_name": project,
            "target_language": "Greek",
            "path": str(media_dir.parent),
        })
        video = media_dir / f"{project} - S01E01.mkv"
        en_sub = media_dir / f"{project} - S01E01.en.srt"
        el_sub = media_dir / f"{project} - S01E01.el.srt"
        video.write_bytes(b"video")
        en_sub.write_text(SAMPLE_EN_SRT, encoding="utf-8")
        el_sub.write_text(SAMPLE_EL_SRT, encoding="utf-8")

        storage.save_episode(
            project,
            "S01E01",
            [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello world", "translated": ""}],
            {
                "episode_name": "S01E01",
                "line_count": 1,
                "arr_media_path": str(video),
                "arr_sub_path": str(en_sub),
                "has_source_sub": True,
                "arr_has_target": False,
                "translated": False,
                "translation_status": "untranslated",
            },
            update_stats=False,
        )

        service = DiskSyncService()
        with patch.object(storage, "load_episode_data", wraps=storage.load_episode_data) as mock_load:
            res = service.sync_project_disk(project, import_cues=True)
            assert res["success"] is True
            assert res["translations_found"] == 1
            assert res["cues_imported"] == 1
            assert mock_load.call_count == 1

    def test_batch_active_queue_skips_mark_task_completed_when_inactive(self, tmp_path):
        project = "QueueBatchShow"
        _make_completed_project(tmp_path, project, num_episodes=3)
        service = DiskSyncService()

        with patch.object(agent_task_service, "mark_task_completed", wraps=agent_task_service.mark_task_completed) as mock_mark:
            res = service.sync_project_disk(project)
            assert res["success"] is True
            assert mock_mark.call_count == 0

            # Enqueue one episode and verify only that episode triggers mark_task_completed
            q = TranslationQueue()
            q.enqueue(project, "S01E02", kind=KIND_TRANSLATION)

            res2 = service.sync_project_disk(project)
            assert res2["success"] is True
            assert res2["queue_completed"] == 1
            assert mock_mark.call_count == 1
            assert mock_mark.call_args[0] == (project, "S01E02")

    def test_metadata_index_upserted_once_with_true_original_exists_and_disabled(self, tmp_path):
        project = "DisabledIndexShow"
        media_dir = tmp_path / "media" / project / "Season 01"
        media_dir.mkdir(parents=True, exist_ok=True)
        storage.create_project(project, {
            "show_name": project,
            "target_language": "Greek",
            "path": str(media_dir.parent),
            "arr_disabled": True,
        })
        video = media_dir / f"{project} - S01E01.mkv"
        el_sub = media_dir / f"{project} - S01E01.el.srt"
        video.write_bytes(b"video")
        el_sub.write_text(SAMPLE_EL_SRT, encoding="utf-8")

        # Save metadata without original.srt so original_exists must be False
        storage.save_episode_metadata(project, "S01E01", {
            "episode_name": "S01E01",
            "arr_media_path": str(video),
            "arr_has_target": False,
            "translated": False,
            "translation_status": "untranslated",
        }, update_stats=False)

        service = DiskSyncService()
        with patch.object(metadata_index, "upsert", wraps=metadata_index.upsert) as mock_upsert:
            res = service.sync_project_disk(project, import_cues=False)
            assert res["success"] is True
            assert res["translations_found"] == 1
            assert mock_upsert.call_count == 1
            _, _, _, orig_exists, disabled = mock_upsert.call_args[0]
            assert orig_exists is False
            assert disabled is True

    def test_plan_directory_accepts_prelisted_files_and_backwards_compat(self, tmp_path):
        v = tmp_path / "Show - S01E01 Opus.mkv"
        s = tmp_path / "Show - S01E01 AAC.el.srt"
        v.write_bytes(b"v")
        s.write_text(SAMPLE_EL_SRT, encoding="utf-8")

        plan_default = plan_directory(tmp_path)
        plan_prelisted = plan_directory(tmp_path, files=[v, s])
        assert plan_default == plan_prelisted
        assert len(plan_prelisted) == 1
        assert plan_prelisted[0]["status"] == "rename"
