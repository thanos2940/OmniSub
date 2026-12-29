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


class TestSubtitleIndexEquivalenceAndScaling:
    """Verify pre-indexed subtitle matching is behaviorally identical to linear scanning
    and scales linearly with episode count on multi-season projects.
    """

    @staticmethod
    def _assert_matches_linear(
        service: DiskSyncService,
        ep_name: str,
        ep_meta: dict,
        all_files: list,
        *,
        target_code: str = "el",
        source_code: str = "en",
        extra_files: list | None = None,
    ):
        linear_files = list(all_files) + list(extra_files or [])
        idx = service._build_subtitle_index(all_files, target_code=target_code, source_code=source_code)

        linear_src = service._find_matching_source_sub(
            ep_name, ep_meta, linear_files,
            target_code=target_code, source_code=source_code,
        )
        indexed_src = service._find_matching_source_sub(
            ep_name, ep_meta, all_files,
            target_code=target_code, source_code=source_code,
            subtitle_index=idx, extra_files=extra_files,
        )
        assert indexed_src == linear_src

        linear_tgt = service._find_matching_target_sub(
            ep_name, ep_meta, linear_files, target_code,
        )
        indexed_tgt = service._find_matching_target_sub(
            ep_name, ep_meta, all_files, target_code,
            subtitle_index=idx, extra_files=extra_files,
        )
        assert indexed_tgt == linear_tgt
        return indexed_src, indexed_tgt

    def test_ass_over_srt_upgrade_and_arr_fallback_precedence(self, tmp_path):
        service = DiskSyncService()
        video = tmp_path / "Show.S01E01.mkv"
        en_srt = tmp_path / "Show.S01E01.en.srt"
        en_ass = tmp_path / "Show.S01E01.en.ass"
        el_srt = tmp_path / "Show.S01E01.el.srt"
        el_ass = tmp_path / "Show.S01E01.el.ass"
        for p in (video, en_srt, en_ass, el_srt, el_ass):
            p.write_text(SAMPLE_EN_SRT, encoding="utf-8")

        # 1. Direct match prefers .ass over .srt; existing .srt in metadata upgrades to .ass
        src, tgt = self._assert_matches_linear(
            service,
            "S01E01",
            {
                "arr_media_path": str(video),
                "arr_sub_path": str(en_srt),
                "arr_target_path": str(el_srt),
            },
            [video, en_srt, en_ass, el_srt, el_ass],
        )
        assert src == en_ass
        assert tgt == el_ass

        # 2. Existing .ass in metadata is kept over .srt candidate
        src2, tgt2 = self._assert_matches_linear(
            service,
            "S01E01",
            {
                "arr_media_path": str(video),
                "arr_sub_path": str(en_ass),
                "arr_target_path": str(el_ass),
            },
            [video, en_srt, el_srt],
        )
        assert src2 == en_ass
        assert tgt2 == el_ass

        # 3. Fallback to arr_sub_path / arr_target_path when no candidate matches
        other_src = tmp_path / "Legacy.en.srt"
        other_tgt = tmp_path / "Legacy.el.srt"
        other_src.write_text(SAMPLE_EN_SRT, encoding="utf-8")
        other_tgt.write_text(SAMPLE_EL_SRT, encoding="utf-8")
        src3, tgt3 = self._assert_matches_linear(
            service,
            "S01E09",
            {
                "arr_media_path": str(tmp_path / "Show.S01E09.mkv"),
                "arr_sub_path": str(other_src),
                "arr_target_path": str(other_tgt),
            },
            [video, en_srt, el_srt],
        )
        assert src3 == other_src
        assert tgt3 == other_tgt

    def test_bare_subtitles_and_neutral_tags(self, tmp_path):
        service = DiskSyncService()
        video = tmp_path / "Show.S01E01.mkv"
        bare_sub = tmp_path / "Show.S01E01.srt"
        el_default = tmp_path / "Show.S01E01.el.default.srt"
        video.write_bytes(b"v")
        bare_sub.write_text(SAMPLE_EN_SRT, encoding="utf-8")
        el_default.write_text(SAMPLE_EL_SRT, encoding="utf-8")

        # Bare source subtitle + neutral-tagged target subtitle (.el.default.srt)
        src, tgt = self._assert_matches_linear(
            service,
            "S01E01",
            {"arr_media_path": str(video)},
            [video, bare_sub, el_default],
            target_code="el",
            source_code="en",
        )
        assert src == bare_sub
        assert tgt == el_default

        # Bare target subtitle when target_code == "en"
        _, tgt_en = self._assert_matches_linear(
            service,
            "S01E01",
            {"arr_media_path": str(video)},
            [video, bare_sub],
            target_code="en",
            source_code="ja",
        )
        assert tgt_en == bare_sub

        # Neutral-tagged source subtitle (.en.hi.srt) and .greek.cc.ass target
        en_hi = tmp_path / "Show.S01E02.en.hi.srt"
        gr_cc = tmp_path / "Show.S01E02.greek.cc.ass"
        vid2 = tmp_path / "Show.S01E02.mkv"
        for p in (vid2, en_hi, gr_cc):
            p.write_text(SAMPLE_EN_SRT, encoding="utf-8")

        src2, tgt2 = self._assert_matches_linear(
            service,
            "S01E02",
            {"arr_media_path": str(vid2)},
            [vid2, en_hi, gr_cc],
            target_code="el",
            source_code="en",
        )
        assert src2 == en_hi
        assert tgt2 == gr_cc

    def test_double_episode_and_seasonless_tags(self, tmp_path):
        service = DiskSyncService()
        double_en = tmp_path / "Show.S01E01-S01E02.en.srt"
        double_el = tmp_path / "Show.S01E01-S01E02.el.srt"
        compact_el = tmp_path / "Anime.S01E03E04.el.srt"
        for p in (double_en, double_el, compact_el):
            p.write_text(SAMPLE_EN_SRT, encoding="utf-8")

        files = [double_en, double_el, compact_el]

        # Both S01E01 and S01E02 match the double-episode file
        src1, tgt1 = self._assert_matches_linear(service, "S01E01", {}, files)
        assert src1 == double_en
        assert tgt1 == double_el

        src2, tgt2 = self._assert_matches_linear(service, "S01E02", {}, files)
        assert src2 == double_en
        assert tgt2 == double_el

        # Seasonless E04 matches S01E03E04
        _, tgt4 = self._assert_matches_linear(service, "E04", {}, files)
        assert tgt4 == compact_el

    def test_untagged_movie_and_priority2_fallback_and_ep_dir_extras(self, tmp_path):
        service = DiskSyncService()
        movie_mkv = tmp_path / "The Great Movie (2024).mkv"
        movie_en = tmp_path / "The Great Movie (2024).en.srt"
        movie_el = tmp_path / "The Great Movie (2024).el.srt"
        tagged_pilot = tmp_path / "Show.S01E01.Pilot.el.srt"
        for p in (movie_mkv, movie_en, movie_el, tagged_pilot):
            p.write_text(SAMPLE_EN_SRT, encoding="utf-8")

        files = [movie_mkv, movie_en, movie_el, tagged_pilot]

        # Untagged movie matches via by_stem / untagged
        src_m, tgt_m = self._assert_matches_linear(
            service,
            "The Great Movie (2024)",
            {"arr_media_path": str(movie_mkv)},
            files,
        )
        assert src_m == movie_en
        assert tgt_m == movie_el

        # Untagged episode name ("Pilot") with no media path falls back to Priority 2 on tagged file
        _, tgt_pilot = self._assert_matches_linear(
            service,
            "Pilot",
            {},
            files,
        )
        assert tgt_pilot == tagged_pilot

        # ep_dir-local subtitle passed via extra_files
        ep_dir = tmp_path / "internal_ep"
        ep_dir.mkdir()
        local_el = ep_dir / "Show.S01E05.el.ass"
        local_el.write_text(SAMPLE_EL_SRT, encoding="utf-8")
        _, tgt_extra = self._assert_matches_linear(
            service,
            "S01E05",
            {},
            files,
            extra_files=[local_el],
        )
        assert tgt_extra == local_el

    def test_deterministic_tie_breaking_by_original_order(self, tmp_path):
        service = DiskSyncService()
        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        first = dir_a / "Show.S01E01.el.srt"
        second = dir_b / "Show.S01E01.el.srt"
        first.write_text(SAMPLE_EL_SRT, encoding="utf-8")
        second.write_text(SAMPLE_EL_SRT, encoding="utf-8")

        _, tgt_ab = self._assert_matches_linear(service, "S01E01", {}, [first, second])
        assert tgt_ab == first

        _, tgt_ba = self._assert_matches_linear(service, "S01E01", {}, [second, first])
        assert tgt_ba == second

    def test_multi_season_scaling_is_linear_not_quadratic(self, tmp_path, monkeypatch):
        """Assert candidate evaluations and matches_language calls scale O(M) instead of O(M * F)."""
        import services.disk_sync_service as dss

        project = "MultiSeasonScalingShow"
        show_root = tmp_path / "media" / project
        num_seasons = 4
        eps_per_season = 25
        total_eps = num_seasons * eps_per_season  # 100 episodes, 300 files

        storage.create_project(project, {
            "show_name": project,
            "target_language": "Greek",
            "path": str(show_root),
        })

        for season in range(1, num_seasons + 1):
            s_dir = show_root / f"Season {season:02d}"
            s_dir.mkdir(parents=True, exist_ok=True)
            for ep_num in range(1, eps_per_season + 1):
                ep = f"S{season:02d}E{ep_num:02d}"
                video = s_dir / f"{project} - {ep}.mkv"
                # Mix bare source subtitles (even episodes) and tagged .en.srt (odd episodes)
                en_sub = s_dir / (f"{project} - {ep}.srt" if ep_num % 2 == 0 else f"{project} - {ep}.en.srt")
                el_sub = s_dir / f"{project} - {ep}.el.srt"
                video.write_bytes(b"v")
                en_sub.write_text(SAMPLE_EN_SRT, encoding="utf-8")
                el_sub.write_text(SAMPLE_EL_SRT, encoding="utf-8")
                storage.save_episode(
                    project,
                    ep,
                    [{
                        "id": "1",
                        "timecode": "00:00:01,000 --> 00:00:02,000",
                        "original": "Hello world",
                        "translated": "Γεια σου κόσμε",
                        "translations": {"el": "Γεια σου κόσμε"},
                    }],
                    {
                        "episode_name": ep,
                        "line_count": 1,
                        "arr_media_path": str(video),
                        "arr_sub_path": str(en_sub),
                        "arr_target_path": str(el_sub),
                        "has_source_sub": True,
                        "arr_has_target": True,
                        "translated": True,
                        "translation_status": "completed",
                    },
                    update_stats=False,
                )

        service = DiskSyncService()
        gathered_total = 0
        ml_calls = 0
        orig_gather = service._gather_indexed_candidates
        orig_ml = dss.matches_language

        def counting_gather(*args, **kwargs):
            nonlocal gathered_total
            candidates, seen_orders = orig_gather(*args, **kwargs)
            gathered_total += len(candidates)
            return candidates, seen_orders

        def counting_ml(*args, **kwargs):
            nonlocal ml_calls
            ml_calls += 1
            return orig_ml(*args, **kwargs)

        monkeypatch.setattr(service, "_gather_indexed_candidates", counting_gather)
        monkeypatch.setattr(dss, "matches_language", counting_ml)

        res = service.sync_project_disk(project, import_cues=False, auto_rename_matching_media=False)
        assert res["success"] is True
        assert res["scanned_episodes"] == total_eps

        # Quadratic scan would evaluate 2 * M * F = 60,000 candidates and ~30,000 matches_language calls.
        # Indexed matching evaluates only ~2 candidates per episode (1 source + 1 target) and O(M) matches_language calls.
        assert gathered_total <= total_eps * 4, f"Expected linear candidate evaluations, got {gathered_total}"
        assert ml_calls <= total_eps * 2, f"Expected linear matches_language calls, got {ml_calls}"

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


class TestDiskSyncBatchedQueueReconciliation:
    """Verify per-episode SQLite queue reconciliation is batched into O(1) transactions
    while preserving exact semantics for export_retry, mode, agent_task_id, and force rows.
    """

    @staticmethod
    def _trace_sql(conn):
        statements = []
        write_txns = 0
        in_explicit_tx = False

        def _callback(sql: str):
            nonlocal write_txns, in_explicit_tx
            s = sql.strip()
            # sqlite3 reports every run of a row trigger (queue_meta.state_version has them) as another copy of the
            # statement that fired it. SQLite has no per-statement triggers, so those copies grow with the rows of
            # one statement; what must not grow with the episodes is the statements the code sends.
            if not s or (statements and s == statements[-1]):
                return
            statements.append(s)
            upper = s.upper()
            if upper.startswith("BEGIN"):
                in_explicit_tx = True
            elif upper.startswith("COMMIT") or upper.startswith("END"):
                if in_explicit_tx:
                    write_txns += 1
                    in_explicit_tx = False
            elif upper.startswith("ROLLBACK"):
                in_explicit_tx = False
            elif not in_explicit_tx and upper.startswith(("INSERT", "UPDATE", "DELETE")):
                write_txns += 1

        conn.set_trace_callback(_callback)
        return statements, lambda: write_txns

    def test_batched_completion_and_requeue_bounded_sqlite_statements_and_semantics(self, tmp_path):
        from utils.translation_queue import KIND_EXPORT_RETRY
        from utils.jobs_manager import jobs, JobStatus

        project = "BatchedQueueReconcileShow"
        num_episodes = 40
        media_dir = _make_completed_project(tmp_path, project, num_episodes=num_episodes)
        q = TranslationQueue()

        # 1..15: target subtitle exists on disk + active queue rows:
        #   - 1..10: normal pending rows -> MUST be completed
        #   - 11: options.mode='gap_fill' -> MUST remain pending
        #   - 12: options.agent_task_id='task_xyz' -> MUST remain pending
        #   - 13: options.force=True -> MUST remain pending
        #   - 14..15: normal pending rows with in-memory running/pending jobs -> MUST complete jobs
        normal_complete_eps = [f"S01E{i:02d}" for i in range(1, 11)] + ["S01E14", "S01E15"]
        protected_ids = {}
        for i in range(1, 16):
            ep = f"S01E{i:02d}"
            opts = None
            if i == 11:
                opts = {"mode": "gap_fill"}
            elif i == 12:
                opts = {"agent_task_id": "task_xyz"}
            elif i == 13:
                opts = {"force": True}
            item_id = q.enqueue(project, ep, kind=KIND_TRANSLATION, options=opts)
            if opts:
                protected_ids[ep] = item_id

        jobs["job_batch_14"] = JobStatus(
            id="job_batch_14", status="running", progress=10.0, message="Working",
            project_name=project, episode_name="S01E14",
        )
        jobs["job_batch_15"] = JobStatus(
            id="job_batch_15", status="pending", progress=0.0, message="Queued",
            project_name=project, episode_name="S01E15",
        )
        jobs["job_batch_11"] = JobStatus(
            id="job_batch_11", status="running", progress=50.0, message="Gap filling",
            project_name=project, episode_name="S01E11",
        )

        # 16..40: target subtitle removed from disk:
        #   - 16..25: existing completed KIND_TRANSLATION rows -> MUST be reset to pending
        #   - 26..35: no queue row -> MUST be enqueued via enqueue_translations
        #   - 36..40: pending KIND_EXPORT_RETRY (mixed case on 36, 37) -> MUST NOT be marked removed or requeued
        for i in range(16, 41):
            ep = f"S01E{i:02d}"
            (media_dir / f"{project} - {ep}.el.srt").unlink()

        with q._conn() as conn:
            for i in range(16, 26):
                ep = f"S01E{i:02d}"
                conn.execute(
                    "INSERT INTO translation_queue "
                    "(id, project_name, episode_name, status, kind, priority, created_at, completed_at, last_error) "
                    "VALUES (?, ?, ?, 'completed', ?, 2, '2026-01-01T00:00:00Z', '2026-01-01T01:00:00Z', 'old err')",
                    (f"existing_{ep}", project, ep, KIND_TRANSLATION),
                )
            for i in range(36, 41):
                ep = f"s01e{i:02d}" if i in (36, 37) else f"S01E{i:02d}"
                status = "queued" if i == 37 else ("running" if i == 38 else "pending")
                conn.execute(
                    "INSERT INTO translation_queue "
                    "(id, project_name, episode_name, status, kind, priority, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 1, '2026-01-01T00:00:00Z')",
                    (f"retry_{i}", project.lower() if i == 36 else project, ep, status, KIND_EXPORT_RETRY),
                )
            conn.commit()

        service = DiskSyncService()
        try:
            with q._conn() as conn:
                statements, get_write_txns = self._trace_sql(conn)
                res = service.sync_project_disk(
                    project,
                    re_queue_removed=True,
                    import_cues=False,
                    auto_add_new_episodes=False,
                    auto_rename_matching_media=False,
                )
                conn.set_trace_callback(None)
        finally:
            for jid in ("job_batch_14", "job_batch_15", "job_batch_11"):
                jobs.pop(jid, None)

        assert res["success"] is True
        assert res["queue_completed"] == len(normal_complete_eps)  # 12
        assert res["translations_removed"] == 20  # 16..35 (36..40 protected by export_retry)
        assert res["queue_requeued"] == 20  # 10 reset + 10 newly enqueued

        # Bounded SQLite writes: at most 3 write transactions (1 complete + 1 reset + 1 enqueue_many)
        # instead of 12 + 10 + 10 = 32+ per-episode transactions.
        write_txns = get_write_txns()
        assert write_txns <= 3, f"Expected <= 3 SQLite write transactions, got {write_txns}: {statements}"
        # Total SQLite statements should be bounded (pre-loop 2 SELECTs + mark_tasks_completed + reset + enqueue_many)
        # for 40 episodes. One INSERT per new row alone would make it 22.
        assert len(statements) <= 20, f"Expected bounded SQLite statements, got {len(statements)}: {statements}"

        # Functional equivalence checks:
        for ep in normal_complete_eps:
            item = q.find_item(project, ep, "", KIND_TRANSLATION)
            assert item is not None and item["status"] == "completed", f"{ep} should be completed"

        for ep, item_id in protected_ids.items():
            item = q.get_item(item_id)
            assert item is not None and item["status"] == "pending", f"Protected {ep} should remain pending"

        for i in range(16, 26):
            ep = f"S01E{i:02d}"
            item = q.get_item(f"existing_{ep}")
            assert item["status"] == "pending"
            assert item["completed_at"] is None
            assert item["last_error"] is None

        for i in range(26, 36):
            ep = f"S01E{i:02d}"
            item = q.find_item(project, ep, "", KIND_TRANSLATION)
            assert item is not None and item["status"] == "pending", f"Missing {ep} should be enqueued"

        for i in range(36, 41):
            ep = f"S01E{i:02d}"
            meta = storage.load_episode_metadata(project, ep)
            assert meta["arr_has_target"] is True, f"{ep} with export_retry must not be marked removed"

    def test_mark_tasks_completed_updates_in_memory_jobs_once(self, tmp_path):
        from utils.jobs_manager import jobs, JobStatus

        project = "BatchJobsShow"
        _make_completed_project(tmp_path, project, num_episodes=4)
        q = TranslationQueue()
        for i in range(1, 4):
            q.enqueue(project, f"S01E{i:02d}", kind=KIND_TRANSLATION)
        # S01E04 has mode option -> must not complete queue row or job
        q.enqueue(project, "S01E04", kind=KIND_TRANSLATION, options={"mode": "gap_fill"})

        for i in range(1, 5):
            jobs[f"bj_{i}"] = JobStatus(
                id=f"bj_{i}",
                status="running" if i % 2 else "pending",
                progress=25.0,
                message="Translating",
                project_name=project,
                episode_name=f"S01E{i:02d}",
            )

        try:
            done = agent_task_service.mark_tasks_completed(
                project, ["S01E01", "S01E02", "S01E03", "S01E04", "S01E01"]
            )
            assert done == 3
            assert jobs["bj_1"].status == "completed"
            assert jobs["bj_2"].status == "completed"
            assert jobs["bj_3"].status == "completed"
            assert jobs["bj_4"].status == "pending"
        finally:
            for i in range(1, 5):
                jobs.pop(f"bj_{i}", None)

    def test_pending_export_retry_preload_error_falls_back_safely(self, tmp_path, monkeypatch):
        from utils.translation_queue import KIND_EXPORT_RETRY

        project = "ExportRetryFallbackShow"
        media_dir = _make_completed_project(tmp_path, project, num_episodes=2)
        for i in (1, 2):
            (media_dir / f"{project} - S01E{i:02d}.el.srt").unlink()

        q = TranslationQueue()
        with q._conn() as conn:
            conn.execute(
                "INSERT INTO translation_queue (id, project_name, episode_name, status, kind, priority, created_at) "
                "VALUES ('fallback_retry_1', ?, 'S01E01', 'pending', ?, 1, '2026-01-01T00:00:00Z')",
                (project, KIND_EXPORT_RETRY),
            )
            conn.commit()

        def failing_preload(self, project_name):
            raise RuntimeError("simulated preload failure")

        monkeypatch.setattr(TranslationQueue, "get_pending_export_retry_episodes", failing_preload)
        service = DiskSyncService()
        res = service.sync_project_disk(project, re_queue_removed=True, import_cues=False, auto_add_new_episodes=False)
        assert res["success"] is True
        assert res["translations_removed"] == 1
        assert res["queue_requeued"] == 1
        assert storage.load_episode_metadata(project, "S01E01")["arr_has_target"] is True
        assert storage.load_episode_metadata(project, "S01E02")["arr_has_target"] is False

