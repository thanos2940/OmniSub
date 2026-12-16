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

    def test_steady_state_100_episodes_constant_os_stat_calls(self, tmp_path, monkeypatch):
        """Steady-state 100-episode sync should issue O(unique folders) os.stat calls on the media tree."""
        project = "Steady100Show"
        media_dir = _make_completed_project(tmp_path, project, num_episodes=100)
        nas_prefix = str(tmp_path / "media")

        orig_os_stat = os.stat
        media_stat_calls = []

        def counting_os_stat(path, *args, **kwargs):
            if str(path).startswith(nas_prefix):
                media_stat_calls.append(str(path))
            return orig_os_stat(path, *args, **kwargs)

        service = DiskSyncService()
        monkeypatch.setattr(os, "stat", counting_os_stat)

        with patch.object(DiskSyncService, "_dir_reachable", wraps=DiskSyncService._dir_reachable) as mock_reach:
            res = service.sync_project_disk(project)

        assert res["success"] is True
        assert res["scanned_episodes"] == 100
        # Folder was scanned without OSError so dir_files proves visibility without _dir_reachable
        assert mock_reach.call_count == 0
        # Constant per-folder probes (< 20) instead of 504-604 per-episode os.stat calls
        assert len(media_stat_calls) < 20, f"Too many media os.stat calls ({len(media_stat_calls)}): {media_stat_calls[:10]}"

    def test_remote_mapped_100_episodes_constant_os_stat_and_no_cross_share_storm(self, tmp_path, monkeypatch):
        """Remote-mapped 100-episode sync should cache parent mappings and resolve media from scandir snapshot."""
        from services.translation import export_formatter

        project = "RemoteMapped100Show"
        remote_root = "/remote_nas/tv"
        local_root = tmp_path / "local_nas" / "tv"
        season_dir = local_root / project / "Season 01"
        season_dir.mkdir(parents=True, exist_ok=True)

        storage.save_global_config({
            "arr_path_mappings": [{"remote": remote_root, "local": str(local_root)}],
        })
        storage.create_project(project, {
            "show_name": project,
            "target_language": "Greek",
            "path": f"{remote_root}/{project}",
        })

        for i in range(1, 101):
            ep = f"S01E{i:02d}"
            (season_dir / f"{project} - {ep}.mkv").write_bytes(b"video")
            (season_dir / f"{project} - {ep}.en.srt").write_text(SAMPLE_EN_SRT, encoding="utf-8")
            (season_dir / f"{project} - {ep}.el.srt").write_text(SAMPLE_EL_SRT, encoding="utf-8")
            cues = [{
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:02,000",
                "original": "Hello world",
                "translated": "Γεια σου κόσμε",
                "translations": {"el": "Γεια σου κόσμε"},
            }]
            storage.save_episode(project, ep, cues, {
                "episode_name": ep,
                "line_count": 1,
                "arr_media_path": f"{remote_root}/{project}/Season 01/{project} - {ep}.mkv",
                "arr_sub_path": f"{remote_root}/{project}/Season 01/{project} - {ep}.en.srt",
                "arr_target_path": f"{remote_root}/{project}/Season 01/{project} - {ep}.el.srt",
                "has_source_sub": True,
                "arr_has_target": True,
                "translated": True,
                "translation_status": "completed",
            }, update_stats=False)

        orig_os_stat = os.stat
        stat_calls = []
        prefixes = (str(local_root), remote_root)

        def counting_os_stat(path, *args, **kwargs):
            s = str(path)
            if s.startswith(prefixes):
                stat_calls.append(s)
            return orig_os_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", counting_os_stat)
        service = DiskSyncService()

        with patch(
            "services.translation.export_formatter.resolve_cross_share_media",
            wraps=export_formatter.resolve_cross_share_media,
        ) as mock_cross:
            res = service.sync_project_disk(project)

        assert res["success"] is True
        assert res["scanned_episodes"] == 100
        assert mock_cross.call_count == 0
        assert len(stat_calls) < 20, f"Too many remote/local os.stat calls ({len(stat_calls)}): {stat_calls[:10]}"
        meta_ep1 = storage.load_episode_metadata(project, "S01E01")
        assert Path(meta_ep1["arr_media_path"]) == season_dir / f"{project} - S01E01.mkv"

    def test_stale_paths_single_pass_cross_share_and_cached_root_listing(self, tmp_path, monkeypatch):
        """Stale episodes invoke resolve_cross_share_media at most once each and reuse one root scandir."""
        from services.translation import export_formatter

        project = "Stale10Show"
        new_root = tmp_path / "new_share" / project
        new_season = new_root / "Season 01"
        new_season.mkdir(parents=True, exist_ok=True)
        # First 5 episodes exist on the new share; episodes 6-10 are misses (None)
        for i in range(1, 6):
            (new_season / f"{project} - S01E{i:02d}.mkv").write_bytes(b"video")

        storage.save_global_config({
            "arr_path_mappings": [{"remote": "/old_share", "local": str(tmp_path / "new_share")}],
        })
        storage.create_project(project, {
            "show_name": project,
            "target_language": "Greek",
            "arr_path": str(new_root),
        })
        for i in range(1, 11):
            ep = f"S01E{i:02d}"
            storage.save_episode_metadata(project, ep, {
                "episode_name": ep,
                "arr_media_path": f"/stale_mount/{project}/Season 01/{project} - {ep}.mkv",
            }, update_stats=False)

        orig_scandir = os.scandir
        in_cross_share = False
        cross_share_scandirs = []

        def counting_scandir(path="."):
            if in_cross_share:
                cross_share_scandirs.append(str(path).lower())
            return orig_scandir(path)

        orig_resolve = export_formatter.resolve_cross_share_media
        resolve_calls = 0

        def wrapped_resolve(*args, **kwargs):
            nonlocal in_cross_share, resolve_calls
            resolve_calls += 1
            in_cross_share = True
            try:
                return orig_resolve(*args, **kwargs)
            finally:
                in_cross_share = False

        monkeypatch.setattr(os, "scandir", counting_scandir)
        monkeypatch.setattr(export_formatter, "resolve_cross_share_media", wrapped_resolve)

        service = DiskSyncService()
        res = service.sync_project_disk(project, auto_add_new_episodes=False)

        assert res["success"] is True
        # At most once per unique stale episode (10 calls instead of 20)
        assert resolve_calls == 10
        # Root folder and its Season 01 subdir scanned once each inside resolve_cross_share_media
        assert cross_share_scandirs.count(str(new_root).lower()) == 1
        assert cross_share_scandirs.count(str(new_season).lower()) == 1
        # Hits are persisted to metadata; misses remain unchanged without a second lookup
        for i in range(1, 6):
            m = storage.load_episode_metadata(project, f"S01E{i:02d}")
            assert Path(m["arr_media_path"]) == new_season / f"{project} - S01E{i:02d}.mkv"
        for i in range(6, 11):
            m = storage.load_episode_metadata(project, f"S01E{i:02d}")
            assert m["arr_media_path"].startswith("/stale_mount/")

    def test_sync_all_projects_disk_shares_single_path_resolver(self, tmp_path, monkeypatch):
        """sync_all_projects_disk across 5 projects instantiates PathResolver exactly once."""
        from integrations.path_resolver import PathResolver

        for idx in range(1, 6):
            _make_completed_project(tmp_path, f"MultiProj{idx}", num_episodes=2)

        init_count = 0
        orig_init = PathResolver.__init__

        def counting_init(self, *args, **kwargs):
            nonlocal init_count
            init_count += 1
            return orig_init(self, *args, **kwargs)

        monkeypatch.setattr(PathResolver, "__init__", counting_init)
        service = DiskSyncService()
        res = service.sync_all_projects_disk()

        assert res["success"] is True
        assert res["total_projects"] == 5
        assert init_count == 1

    def test_dir_reachable_memoized_and_offline_share_preserves_metadata(self, tmp_path, monkeypatch):
        """When a NAS folder fails os.scandir with OSError, _dir_reachable is memoized and metadata is preserved."""
        project = "OfflineShareShow"
        media_dir = _make_completed_project(tmp_path, project, num_episodes=5)

        orig_scandir = os.scandir
        target_key = str(media_dir).lower()

        def failing_scandir(path="."):
            if str(Path(path)).lower() == target_key:
                raise OSError("Simulated NAS disconnect")
            return orig_scandir(path)

        monkeypatch.setattr(os, "scandir", failing_scandir)
        service = DiskSyncService()

        with patch.object(DiskSyncService, "_dir_reachable", wraps=DiskSyncService._dir_reachable) as mock_reach:
            res = service.sync_project_disk(project)

        assert res["success"] is True
        assert res["translations_removed"] == 0
        # _dir_reachable memoized across all 5 episodes for the same failed directory
        assert mock_reach.call_count <= 1
        # Offline share safety: arr_has_target and arr_sub_path must remain intact
        for i in range(1, 6):
            meta = storage.load_episode_metadata(project, f"S01E{i:02d}")
            assert meta["arr_has_target"] is True
            assert meta["arr_target_path"] is not None
            assert meta["arr_sub_path"] is not None
