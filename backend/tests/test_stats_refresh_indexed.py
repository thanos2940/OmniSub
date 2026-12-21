"""Regression tests for indexed project stats refresh in update_project_stats_on_change."""

from unittest.mock import MagicMock

import pytest

from utils import metadata_index, storage
from utils.storage_modules import episode_store, stats_and_index


SAMPLE_ROWS = [
    {
        "id": "1",
        "timecode": "00:00:01,000 --> 00:00:02,000",
        "original": "Hello",
        "translated": "Γεια",
    }
]


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    db_file = tmp_path / "test_stats_index.db"
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(metadata_index, "DB_FILE", db_file)
    metadata_index._init()
    return tmp_path, projects_dir, db_file


def test_update_project_stats_uses_count_project_episodes_without_disk_scan(isolated_env, monkeypatch):
    proj = "DualFormatShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})

    # Two primary episodes (one translated, one untranslated) + one dual-format sibling.
    storage.save_episode(proj, "S01E01", SAMPLE_ROWS, {"translated": True, "arr_has_target": True})
    storage.save_episode(proj, "S01E01 [SRT]", SAMPLE_ROWS, {"translated": True, "arr_secondary_of": "S01E01"})
    storage.save_episode(proj, "S01E02", SAMPLE_ROWS, {"translated": False, "arr_has_target": False})

    # Verify index has the expected counts.
    assert metadata_index.count_project_episodes(proj) == (2, 1)

    list_eps_mock = MagicMock(side_effect=AssertionError("list_episodes must not be called on indexed path"))
    load_meta_mock = MagicMock(side_effect=AssertionError("load_episode_metadata must not be called on indexed path"))
    count_translated_mock = MagicMock(side_effect=AssertionError("count_translated must not be called"))
    monkeypatch.setattr(episode_store, "list_episodes", list_eps_mock)
    monkeypatch.setattr(episode_store, "load_episode_metadata", load_meta_mock)
    monkeypatch.setattr(metadata_index, "count_translated", count_translated_mock)

    stats_and_index.update_project_stats_on_change(proj)

    meta = storage.load_project_metadata(proj)
    assert meta["arr_total_episodes"] == 2
    assert meta["arr_translated_episodes"] == 1
    assert not list_eps_mock.called
    assert not load_meta_mock.called
    assert not count_translated_mock.called


def test_update_project_stats_preserves_higher_total_and_movie_clamping_on_indexed_path(isolated_env, monkeypatch):
    # Series with higher pre-existing arr_total_episodes from Sonarr.
    series = "HighTotalSeries"
    storage.create_project(series, {"show_name": series, "target_language": "Greek", "arr_total_episodes": 24})
    storage.save_episode(series, "S01E01", SAMPLE_ROWS, {"translated": True})

    # Movie project with multiple files/tracks should clamp total and translated to 1.
    movie = "SampleMovie"
    storage.create_project(movie, {"show_name": movie, "type": "movie", "target_language": "Greek"})
    storage.save_episode(movie, "Main", SAMPLE_ROWS, {"translated": True})
    storage.save_episode(movie, "Alt", SAMPLE_ROWS, {"translated": True})

    list_eps_mock = MagicMock(side_effect=AssertionError("list_episodes must not be called"))
    load_meta_mock = MagicMock(side_effect=AssertionError("load_episode_metadata must not be called"))
    monkeypatch.setattr(episode_store, "list_episodes", list_eps_mock)
    monkeypatch.setattr(episode_store, "load_episode_metadata", load_meta_mock)

    stats_and_index.update_project_stats_on_change(series)
    series_meta = storage.load_project_metadata(series)
    assert series_meta["arr_total_episodes"] == 24
    assert series_meta["arr_translated_episodes"] == 1

    stats_and_index.update_project_stats_on_change(movie)
    movie_meta = storage.load_project_metadata(movie)
    assert movie_meta["arr_total_episodes"] == 1
    assert movie_meta["arr_translated_episodes"] == 1
    assert not list_eps_mock.called
    assert not load_meta_mock.called


def test_update_project_stats_falls_back_when_count_project_episodes_returns_none(isolated_env, monkeypatch):
    proj = "UnindexedShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    storage.save_episode(proj, "S01E01", SAMPLE_ROWS, {"translated": True})
    storage.save_episode(proj, "S01E01 [SRT]", SAMPLE_ROWS, {"translated": True, "arr_secondary_of": "S01E01"})
    storage.save_episode(proj, "S01E02", SAMPLE_ROWS, {"translated": False, "arr_has_target": True})
    storage.save_episode(proj, "S01E03", SAMPLE_ROWS, {"translated": False, "arr_has_target": False})

    # Reset stored stats and simulate an unindexed project (count_project_episodes returns None).
    meta = storage.load_project_metadata(proj)
    meta["arr_total_episodes"] = None
    meta["arr_translated_episodes"] = None
    storage.save_project_metadata(proj, meta)

    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)

    stats_and_index.update_project_stats_on_change(proj)

    updated = storage.load_project_metadata(proj)
    assert updated["arr_total_episodes"] == 3
    assert updated["arr_translated_episodes"] == 2


def test_update_project_stats_falls_back_when_count_project_episodes_raises(isolated_env, monkeypatch):
    proj = "ErrorFallbackShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    storage.save_episode(proj, "S01E01", SAMPLE_ROWS, {"translated": True})
    storage.save_episode(proj, "S01E02", SAMPLE_ROWS, {"translated": False})

    meta = storage.load_project_metadata(proj)
    meta["arr_total_episodes"] = None
    meta["arr_translated_episodes"] = None
    storage.save_project_metadata(proj, meta)

    monkeypatch.setattr(
        metadata_index,
        "count_project_episodes",
        MagicMock(side_effect=RuntimeError("sqlite locked")),
    )

    stats_and_index.update_project_stats_on_change(proj)

    updated = storage.load_project_metadata(proj)
    assert updated["arr_total_episodes"] == 2
    assert updated["arr_translated_episodes"] == 1


def test_deleting_final_episode_falls_back_and_resets_counts(isolated_env):
    # Series project: deleting final episode removes last index row -> count_project_episodes returns None -> fallback sees 0.
    series = "DeleteLastSeries"
    storage.create_project(series, {"show_name": series, "target_language": "Greek"})
    storage.save_episode(series, "S01E01", SAMPLE_ROWS, {"translated": True})
    assert metadata_index.count_project_episodes(series) == (1, 1)

    assert storage.delete_episode(series, "S01E01") is True
    assert metadata_index.count_project_episodes(series) is None

    series_meta = storage.load_project_metadata(series)
    assert series_meta["arr_translated_episodes"] == 0
    # Series preserves max(current_total, 0) = 1.
    assert series_meta["arr_total_episodes"] == 1

    # Movie project: deleting final episode resets both total and translated to 0.
    movie = "DeleteLastMovie"
    storage.create_project(movie, {"show_name": movie, "type": "movie", "target_language": "Greek"})
    storage.save_episode(movie, "Main", SAMPLE_ROWS, {"translated": True})
    assert metadata_index.count_project_episodes(movie) == (1, 1)

    assert storage.delete_episode(movie, "Main") is True
    assert metadata_index.count_project_episodes(movie) is None

    movie_meta = storage.load_project_metadata(movie)
    assert movie_meta["arr_total_episodes"] == 0
    assert movie_meta["arr_translated_episodes"] == 0
