"""Regression tests for tracking `has_translated_cues` in episode metadata
and skipping redundant `storage.load_episode` calls in
`MediaSyncEngine._reuse_and_export_existing_translation`.
"""

import json
from unittest.mock import MagicMock

import pytest

from integrations.media_sync_engine import MediaSyncEngine, SyncResult
from integrations.sonarr import SonarrConfig
from utils import storage
from utils.srt_parser import parse_srt


@pytest.fixture
def isolated_project(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    _real_load_cfg = storage.load_global_config
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {**_real_load_cfg(), "arr_path_mappings": [{"remote": "/media", "local": str(tmp_path)}]},
    )
    name = "TestShow"
    storage.create_project(name, {"show_name": name, "target_language": "Greek"})
    return name


def _untranslated_cues():
    return [
        {
            "id": 1,
            "index": 1,
            "timecode": "00:00:01,000 --> 00:00:02,000",
            "original": "Hello",
            "translated": "",
            "translations": {},
        },
        {
            "id": 2,
            "index": 2,
            "timecode": "00:00:03,000 --> 00:00:04,000",
            "original": "World",
            "translated": "",
            "translations": {"el": ""},
        },
    ]


def _translated_cues():
    return [
        {
            "id": 1,
            "index": 1,
            "timecode": "00:00:01,000 --> 00:00:02,000",
            "original": "Hello",
            "translated": "Γεια",
            "translations": {"el": "Γεια"},
        },
        {
            "id": 2,
            "index": 2,
            "timecode": "00:00:03,000 --> 00:00:04,000",
            "original": "World",
            "translated": "Κόσμε",
            "translations": {"el": "Κόσμε"},
        },
    ]


def _engine():
    return MediaSyncEngine(
        sonarr_config=SonarrConfig(base_url="http://localhost:8989", api_key="test", enabled=True),
        radarr_config=None,
        target_lang_code="el",
        target_language="Greek",
    )


def test_untranslated_episode_skips_load_episode(isolated_project, tmp_path, monkeypatch):
    """Untranslated episode saved via save_episode sets has_translated_cues=False
    and makes zero calls to storage.load_episode during reuse checks."""
    storage.save_episode(
        isolated_project,
        "S01E01",
        _untranslated_cues(),
        {"arr_source": True, "line_count": 2, "translated": False},
    )

    meta = storage.load_episode_metadata(isolated_project, "S01E01")
    assert meta["has_translated_cues"] is False

    load_calls = []
    real_load = storage.load_episode

    def tracked_load(*args, **kwargs):
        load_calls.append((args, kwargs))
        return real_load(*args, **kwargs)

    monkeypatch.setattr(storage, "load_episode", tracked_load)

    media_file = tmp_path / "Show.S01E01.mkv"
    media_file.write_text("video")
    scan = MagicMock(has_target_sub=False)

    reused = _engine()._reuse_and_export_existing_translation(
        isolated_project, "S01E01", str(media_file), scan, storage, meta
    )

    assert reused is False
    assert len(load_calls) == 0


def test_save_episode_metadata_none_updates_flag_and_enables_reuse(isolated_project, tmp_path):
    """Calling save_episode(project, episode, translated_cues) with metadata=None
    updates has_translated_cues=True in existing metadata.json so reuse exports."""
    storage.save_episode(
        isolated_project,
        "S01E01",
        _untranslated_cues(),
        {"arr_source": True, "line_count": 2, "translated": False},
    )
    assert storage.load_episode_metadata(isolated_project, "S01E01")["has_translated_cues"] is False

    # Caller (like disk_sync_service) saves translated cues with metadata=None
    storage.save_episode(isolated_project, "S01E01", _translated_cues())

    meta = storage.load_episode_metadata(isolated_project, "S01E01")
    assert meta["has_translated_cues"] is True

    media_dir = tmp_path / "Show" / "Season 1"
    media_dir.mkdir(parents=True, exist_ok=True)
    media_file = media_dir / "Show.S01E01.1080p.mkv"
    media_file.write_text("video")
    scan = MagicMock(has_target_sub=False, target_sub_path=None)

    reused = _engine()._reuse_and_export_existing_translation(
        isolated_project, "S01E01", str(media_file), scan, storage, meta
    )

    assert reused is True
    expected_target = media_dir / "Show.S01E01.1080p.el.srt"
    assert expected_target.exists()
    assert "Γεια" in expected_target.read_text(encoding="utf-8-sig")

    # Reverting back to untranslated cues with metadata=None flips flag back to False
    storage.save_episode(isolated_project, "S01E01", _untranslated_cues())
    assert storage.load_episode_metadata(isolated_project, "S01E01")["has_translated_cues"] is False


def test_partial_translation_with_non_completed_status_still_reuses(isolated_project, tmp_path):
    """Incremental saves (like atomic_runner) with translated=False and
    translation_status='translating' still mark has_translated_cues=True and reuse."""
    partial_cues = [
        {
            "id": 1,
            "index": 1,
            "timecode": "00:00:01,000 --> 00:00:02,000",
            "original": "Hello",
            "translated": "",
            "translations": {"el": "Γεια"},
        },
        {
            "id": 2,
            "index": 2,
            "timecode": "00:00:03,000 --> 00:00:04,000",
            "original": "World",
            "translated": "",
            "translations": {},
        },
    ]
    storage.save_episode(
        isolated_project,
        "S01E01",
        partial_cues,
        {"arr_source": True, "line_count": 2, "translated": False, "translation_status": "translating"},
        update_stats=False,
    )
    meta = storage.load_episode_metadata(isolated_project, "S01E01")
    assert meta["has_translated_cues"] is True

    media_dir = tmp_path / "PartialShow"
    media_dir.mkdir(parents=True, exist_ok=True)
    media_file = media_dir / "PartialShow.S01E01.mkv"
    media_file.write_text("video")
    scan = MagicMock(has_target_sub=False, target_sub_path=None)

    reused = _engine()._reuse_and_export_existing_translation(
        isolated_project, "S01E01", str(media_file), scan, storage, meta
    )
    assert reused is True
    assert (media_dir / "PartialShow.S01E01.el.srt").exists()


def test_legacy_untranslated_episode_lazy_backfill(isolated_project, tmp_path, monkeypatch):
    """A legacy untranslated episode missing has_translated_cues loads data.json once,
    backfills has_translated_cues=False, and makes zero load_episode calls on the next check."""
    storage.save_episode(
        isolated_project,
        "S01E01",
        _untranslated_cues(),
        {"arr_source": True, "line_count": 2, "translated": False},
    )
    # Simulate legacy metadata.json without has_translated_cues
    meta_path = storage.episode_dir(isolated_project, "S01E01") / "metadata.json"
    raw_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    raw_meta.pop("has_translated_cues", None)
    meta_path.write_text(json.dumps(raw_meta), encoding="utf-8")

    load_calls = []
    real_load = storage.load_episode

    def tracked_load(*args, **kwargs):
        load_calls.append((args, kwargs))
        return real_load(*args, **kwargs)

    monkeypatch.setattr(storage, "load_episode", tracked_load)

    media_file = tmp_path / "Legacy.S01E01.mkv"
    media_file.write_text("video")
    scan = MagicMock(has_target_sub=False)
    engine = _engine()

    # First check: falls back once to load_episode and backfills metadata.json
    first_meta = storage.load_episode_metadata(isolated_project, "S01E01")
    assert "has_translated_cues" not in first_meta
    assert engine._reuse_and_export_existing_translation(
        isolated_project, "S01E01", str(media_file), scan, storage, first_meta
    ) is False
    assert len(load_calls) == 1

    persisted_meta = storage.load_episode_metadata(isolated_project, "S01E01")
    assert persisted_meta["has_translated_cues"] is False

    # Second check: short-circuits with zero load_episode calls
    assert engine._reuse_and_export_existing_translation(
        isolated_project, "S01E01", str(media_file), scan, storage, persisted_meta
    ) is False
    assert len(load_calls) == 1


def test_line_count_zero_short_circuits_without_flag(isolated_project, tmp_path, monkeypatch):
    """Legacy episode with line_count == 0 and no has_translated_cues skips load_episode."""
    storage.save_episode(
        isolated_project,
        "S01E01",
        [],
        {"arr_source": True, "line_count": 0, "translated": False},
    )
    meta_path = storage.episode_dir(isolated_project, "S01E01") / "metadata.json"
    raw_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    raw_meta.pop("has_translated_cues", None)
    meta_path.write_text(json.dumps(raw_meta), encoding="utf-8")

    load_calls = []
    monkeypatch.setattr(storage, "load_episode", lambda *a, **kw: load_calls.append(a))

    media_file = tmp_path / "Empty.S01E01.mkv"
    media_file.write_text("video")
    scan = MagicMock(has_target_sub=False)

    meta = storage.load_episode_metadata(isolated_project, "S01E01")
    assert _engine()._reuse_and_export_existing_translation(
        isolated_project, "S01E01", str(media_file), scan, storage, meta
    ) is False
    assert len(load_calls) == 0


@pytest.mark.asyncio
async def test_sync_series_zero_load_episode_calls_on_unchanged_untranslated_episodes(
    isolated_project, tmp_path, monkeypatch
):
    """Regression test: _sync_series on unchanged untranslated episodes makes zero
    calls to storage.load_episode (fails if the metadata guard is reverted)."""
    series_dir = tmp_path / "TestShow" / "Season 1"
    series_dir.mkdir(parents=True, exist_ok=True)

    episodes = []
    episode_files = []
    for i in range(1, 6):
        ep_code = f"S01E{i:02d}"
        video = series_dir / f"TestShow.{ep_code}.mkv"
        video.write_text("fake video")
        sub = series_dir / f"TestShow.{ep_code}.en.srt"
        sub.write_text(
            f"1\n00:00:01,000 --> 00:00:02,000\nLine {i} hello\n\n"
            f"2\n00:00:03,000 --> 00:00:04,000\nLine {i} world\n",
            encoding="utf-8",
        )
        episodes.append({
            "id": i,
            "seasonNumber": 1,
            "episodeNumber": i,
            "title": f"Ep {i}",
            "hasFile": True,
            "episodeFileId": 100 + i,
        })
        episode_files.append({"id": 100 + i, "path": str(video)})

    async def mock_get_episodes(cfg, series_id):
        return episodes

    async def mock_get_episode_files(cfg, series_id):
        return episode_files

    monkeypatch.setattr("integrations.media_sync_engine.get_episodes", mock_get_episodes)
    monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", mock_get_episode_files)

    engine = _engine()
    series_obj = {"id": 1, "title": isolated_project, "path": str(series_dir.parent)}

    # Initial sync imports all 5 untranslated episodes
    await engine._sync_series(series_obj, isolated_project, SyncResult(), storage, parse_srt, {isolated_project})

    for i in range(1, 6):
        meta = storage.load_episode_metadata(isolated_project, f"S01E{i:02d}")
        assert meta["has_translated_cues"] is False

    # Track load_episode calls during an unchanged second sync
    load_calls = []
    real_load = storage.load_episode

    def tracked_load(*args, **kwargs):
        load_calls.append((args, kwargs))
        return real_load(*args, **kwargs)

    monkeypatch.setattr(storage, "load_episode", tracked_load)

    await engine._sync_series(series_obj, isolated_project, SyncResult(), storage, parse_srt, {isolated_project})

    assert len(load_calls) == 0, f"Expected 0 load_episode calls on unchanged untranslated sync, got {len(load_calls)}"
