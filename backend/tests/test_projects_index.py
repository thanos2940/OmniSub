"""Regression tests for the SQLite projects_index summary table, episodes_index
count fast path, per-project library cache updates, and dashboard aggregation."""

import json
import shutil
import sqlite3
from unittest.mock import MagicMock

import pytest

from routers import dashboard
from utils import metadata_index, storage
from utils.storage_modules import atomic_io, episode_store, project_store, stats_and_index


BIG_GLOSSARY = {
    "terms": [{"term": f"Term{i}", "translation": f"Μετάφραση{i}"} for i in range(200)]
}


@pytest.fixture
def isolated_index(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    db_file = tmp_path / "projects_index_test.db"
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(metadata_index, "DB_FILE", db_file)
    metadata_index._init()
    storage.invalidate_arr_library_cache()
    yield tmp_path, projects_dir, db_file
    storage.invalidate_arr_library_cache()


def _seed_sample_library():
    storage.create_project(
        "UniverseHub",
        {
            "show_name": "Star Saga",
            "type": "parent",
            "target_language": "Greek",
            "glossary": BIG_GLOSSARY,
            "arr_total_episodes": 0,
            "arr_translated_episodes": 0,
        },
    )
    storage.create_project(
        "ShowAlpha",
        {
            "show_name": "Alpha",
            "type": "show",
            "arr_source": "sonarr",
            "arr_media_type": "series",
            "target_language": "Greek",
            "parent_project": "UniverseHub",
            "arr_last_sync": "2026-10-30T10:00:00",
            "arr_total_episodes": 10,
            "arr_translated_episodes": 4,
            "glossary": BIG_GLOSSARY,
        },
    )
    storage.create_project(
        "MovieBeta",
        {
            "show_name": "Beta Movie",
            "type": "movie",
            "arr_source": "radarr",
            "arr_media_type": "movie",
            "target_language": "Greek",
            "parent_project": "UniverseHub",
            "arr_last_sync": "2026-10-31T09:00:00",
            "arr_total_episodes": 1,
            "arr_translated_episodes": 1,
            "glossary": BIG_GLOSSARY,
        },
    )
    storage.create_project(
        "IgnoredArr",
        {
            "show_name": "Old Arr Show",
            "type": "show",
            "arr_source": "sonarr",
            "arr_media_type": "series",
            "translation_priority": "ignored",
            "arr_total_episodes": 5,
            "arr_translated_episodes": 0,
        },
    )
    storage.create_project(
        "CustomManual",
        {
            "show_name": "Manual Videos",
            "type": "show",
            "arr_total_episodes": 3,
            "arr_translated_episodes": 2,
        },
    )
    storage.create_project(
        "IgnoredManual",
        {
            "show_name": "Skipped Manual",
            "type": "show",
            "translation_priority": "ignored",
            "arr_total_episodes": 0,
            "arr_translated_episodes": 0,
        },
    )


def test_cold_get_library_uses_projects_index_with_zero_load_project_metadata_calls(
    isolated_index, monkeypatch
):
    _seed_sample_library()
    expected = storage.get_library()

    # Clear in-memory caches to force a cold load.
    storage.invalidate_arr_library_cache()

    load_spy = MagicMock(
        side_effect=AssertionError("load_project_metadata must not be called on projects_index fast path")
    )
    monkeypatch.setattr(project_store, "load_project_metadata", load_spy)
    monkeypatch.setattr(storage, "load_project_metadata", load_spy)

    cold = storage.get_library()
    assert not load_spy.called
    assert cold == expected
    assert cold["universes"][0]["members_count"] == 2
    assert cold["last_sync"] == "2026-10-31T09:00:00"
    assert cold["totals"] == {
        "series": 1,
        "movies": 1,
        "universes": 1,
        "other": 1,
        "ignored": 2,
    }


def test_get_library_falls_back_when_projects_index_empty_or_sqlite_error(
    isolated_index, monkeypatch
):
    _, _, db_file = isolated_index
    _seed_sample_library()
    expected = storage.get_library()

    # Case A: projects_index is empty -> falls back to disk scan and repopulates SQLite.
    with sqlite3.connect(db_file) as conn:
        conn.execute("DELETE FROM projects_index")
        conn.commit()
    storage.invalidate_arr_library_cache()

    rebuilt = storage.get_library()
    assert rebuilt == expected

    # Confirm projects_index was repopulated so the next cold load skips project.json.
    storage.invalidate_arr_library_cache()
    with monkeypatch.context() as mp:
        load_spy = MagicMock(side_effect=AssertionError("should read repopulated projects_index"))
        mp.setattr(project_store, "load_project_metadata", load_spy)
        assert storage.get_library() == expected
        assert not load_spy.called

    # Case B: list_projects_index raises a SQLite error -> falls back cleanly.
    storage.invalidate_arr_library_cache()
    monkeypatch.setattr(
        metadata_index,
        "list_projects_index",
        MagicMock(side_effect=sqlite3.OperationalError("database is locked")),
    )
    assert storage.get_library() == expected


def test_get_library_detects_mismatched_disk_projects_and_heals_index(isolated_index):
    _, projects_dir, _ = isolated_index
    _seed_sample_library()
    storage.invalidate_arr_library_cache()
    lib_before = storage.get_library()
    assert lib_before["totals"]["other"] == 1

    # Manually create a project.json on disk without calling save_project_metadata.
    manual_dir = projects_dir / "ManualOnDisk"
    manual_dir.mkdir(parents=True)
    (manual_dir / "project.json").write_text(
        json.dumps(
            {
                "show_name": "Manual On Disk",
                "type": "show",
                "arr_total_episodes": 2,
                "arr_translated_episodes": 1,
            }
        ),
        encoding="utf-8",
    )
    storage.invalidate_arr_library_cache()
    lib_after_add = storage.get_library()
    assert lib_after_add["totals"]["other"] == 2
    assert any(e["name"] == "ManualOnDisk" for e in lib_after_add["other"])

    # Manually delete a project directory on disk without calling delete_project.
    shutil.rmtree(manual_dir)
    storage.invalidate_arr_library_cache()
    lib_after_del = storage.get_library()
    assert lib_after_del["totals"]["other"] == 1
    assert all(e["name"] != "ManualOnDisk" for e in lib_after_del["other"])


def test_projects_index_is_scoped_by_resolved_projects_root(isolated_index, tmp_path, monkeypatch):
    _, projects_dir_a, _ = isolated_index
    storage.create_project(
        "OnlyInA",
        {"show_name": "Only In A", "arr_total_episodes": 5, "arr_translated_episodes": 2},
    )
    storage.invalidate_arr_library_cache()
    lib_a = storage.get_library()
    assert [e["name"] for e in lib_a["other"]] == ["OnlyInA"]

    # Switch PROJECTS_DIR without changing metadata_index.DB_FILE.
    projects_dir_b = tmp_path / "projects_b"
    projects_dir_b.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir_b)

    storage.create_project(
        "OnlyInB",
        {"show_name": "Only In B", "arr_total_episodes": 1, "arr_translated_episodes": 1},
    )
    storage.invalidate_arr_library_cache()
    lib_b = storage.get_library()
    assert [e["name"] for e in lib_b["other"]] == ["OnlyInB"]

    # Switching back to A still sees only A's rows.
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir_a)
    storage.invalidate_arr_library_cache()
    lib_a_again = storage.get_library()
    assert [e["name"] for e in lib_a_again["other"]] == ["OnlyInA"]


def test_targeted_per_project_cache_updates_avoid_rescanning_other_projects(
    isolated_index, monkeypatch
):
    _seed_sample_library()

    # Warm both caches.
    lib = storage.get_library()
    arr_lib = storage.get_arr_library()
    assert lib["series"][0]["translated_count"] == 4
    assert arr_lib["series"][0]["translated_count"] == 4

    loaded_projects = []
    orig_load = project_store.load_project_metadata

    def tracked_load(name):
        loaded_projects.append(name)
        return orig_load(name)

    monkeypatch.setattr(project_store, "load_project_metadata", tracked_load)

    # Save an episode for ShowAlpha -> updates ShowAlpha stats, projects_index, and caches in place.
    storage.save_episode(
        "ShowAlpha",
        "S01E01",
        [{"id": "1", "original": "Hello", "translated": "Γεια"}],
        {"translated": True, "arr_has_target": True},
    )

    # Next reads must reflect updated counts immediately without scanning any other project.
    lib_after = storage.get_library()
    arr_after = storage.get_arr_library()
    assert lib_after["series"][0]["translated_count"] == 1
    assert arr_after["series"][0]["translated_count"] == 1
    assert all(p == "ShowAlpha" for p in loaded_projects)

    # Deleting MovieBeta removes it from caches and updates UniverseHub members_count.
    loaded_projects.clear()
    assert storage.delete_project("MovieBeta") is True
    lib_after_del = storage.get_library()
    assert lib_after_del["totals"]["movies"] == 0
    assert lib_after_del["universes"][0]["members_count"] == 1


def test_title_counts_queries_episodes_index_without_load_episode(isolated_index, monkeypatch):
    proj = "ManualNoCounts"
    storage.create_project(proj, {"show_name": proj, "type": "show"})
    storage.save_episode(
        proj,
        "S01E01",
        [{"id": "1", "original": "Hi", "translated": "Γεια"}],
        {"translated": True, "arr_has_target": False},
        update_stats=False,
    )
    storage.save_episode(
        proj,
        "S01E02",
        [{"id": "1", "original": "Bye", "translated": ""}],
        {"translated": False, "arr_has_target": False},
        update_stats=False,
    )
    storage.save_episode(
        proj,
        "S01E01 [srt]",
        [{"id": "1", "original": "Hi", "translated": ""}],
        {"translated": False, "arr_has_target": False, "arr_secondary_of": "S01E01"},
        update_stats=False,
    )

    # Ensure project.json has no stored counts so _title_counts must query episodes_index.
    meta = storage.load_project_metadata(proj)
    meta.pop("arr_total_episodes", None)
    meta.pop("arr_translated_episodes", None)
    storage.save_project_metadata(proj, meta)
    storage.invalidate_arr_library_cache()

    load_ep_spy = MagicMock(side_effect=AssertionError("load_episode must not be called"))
    list_eps_spy = MagicMock(side_effect=AssertionError("list_episodes must not be called"))
    monkeypatch.setattr(episode_store, "load_episode", load_ep_spy)
    monkeypatch.setattr(episode_store, "list_episodes", list_eps_spy)

    lib = storage.get_library()
    entry = lib["other"][0]
    assert entry["name"] == proj
    assert entry["episode_count"] == 2
    assert entry["translated_count"] == 1
    assert not load_ep_spy.called
    assert not list_eps_spy.called


def test_build_dashboard_uses_lean_library_and_matches_arr_metrics(isolated_index, monkeypatch):
    _seed_sample_library()
    storage.invalidate_arr_library_cache()

    arr_spy = MagicMock(side_effect=AssertionError("get_arr_library must not be called by _build_dashboard"))
    monkeypatch.setattr(storage, "get_arr_library", arr_spy)

    dash = dashboard._build_dashboard()
    assert not arr_spy.called
    assert dash["library"] == {
        "shows": 1,
        "movies": 1,
        "disabled": 1,  # Only IgnoredArr, NOT IgnoredManual
        "total_episodes": 11,
        "translated_episodes": 5,
        "missing_episodes": 6,
        "progress_pct": round(5 / 11 * 100, 1),
        "last_sync": "2026-10-31T09:00:00",
    }


def test_backfill_populates_projects_index(isolated_index):
    _, _, db_file = isolated_index
    _seed_sample_library()

    with sqlite3.connect(db_file) as conn:
        conn.execute("DELETE FROM projects_index")
        conn.commit()

    projects_root = str(atomic_io._get_resolved_projects_dir())
    assert metadata_index.list_projects_index(projects_root) == []

    metadata_index.backfill()
    rows = metadata_index.list_projects_index(projects_root)
    assert rows is not None
    assert len(rows) == 6
    names = {r["name"] for r in rows}
    assert names == {
        "UniverseHub",
        "ShowAlpha",
        "MovieBeta",
        "IgnoredArr",
        "CustomManual",
        "IgnoredManual",
    }


EXCLUDED_BLOB_FIELDS = (
    "glossary",
    "context_guide",
    "song_lyrics_memory",
    "context_cache_slots",
    "settings",
)


def _seed_rich_arr_projects():
    storage.create_project(
        "ShowAlpha",
        {
            "show_name": "Alpha",
            "type": "show",
            "arr_source": "sonarr",
            "arr_media_type": "series",
            "target_language": "Greek",
            "arr_last_sync": "2026-10-30T10:00:00",
            "arr_total_episodes": 10,
            "arr_translated_episodes": 4,
            "arr_tvdb_id": "12345",
            "arr_imdb_id": "tt0123456",
            "arr_year": 2024,
            "glossary": BIG_GLOSSARY,
            "context_guide": "Detailed show guide " * 100,
            "song_lyrics_memory": {"op": "lyrics"},
            "context_cache_slots": {"default": {"id": "c1"}},
            "settings": {"inherit_glossary": True},
        },
    )
    storage.create_project(
        "MovieBeta",
        {
            "show_name": "Beta Movie",
            "type": "movie",
            "arr_source": "radarr",
            "arr_media_type": "movie",
            "target_language": "Greek",
            "arr_last_sync": "2026-10-31T09:00:00",
            "arr_total_episodes": 1,
            "arr_translated_episodes": 1,
            "arr_tmdb_id": "67890",
            "arr_radarr_id": "42",
            "arr_year": 2025,
            "glossary": BIG_GLOSSARY,
            "context_guide": "Movie guide " * 100,
            "song_lyrics_memory": {"ed": "ending"},
            "context_cache_slots": {"default": {"id": "c2"}},
            "settings": {"inherit_context": False},
        },
    )
    storage.create_project(
        "ManualProject",
        {
            "show_name": "Manual Show",
            "type": "show",
            "target_language": "English",
            "glossary": BIG_GLOSSARY,
            "context_guide": "Manual guide " * 50,
            "settings": {"inherit_glossary": False},
        },
    )


def test_cold_projects_list_and_arr_library_use_projects_index_without_disk_metadata_reads(
    isolated_index, monkeypatch
):
    from routers import projects as projects_router

    _seed_rich_arr_projects()
    storage.invalidate_arr_library_cache()

    load_spy = MagicMock(
        side_effect=AssertionError("load_project_metadata must not be called on projects_index fast path")
    )
    monkeypatch.setattr(project_store, "load_project_metadata", load_spy)
    monkeypatch.setattr(storage, "load_project_metadata", load_spy)

    summaries = projects_router._get_projects_list()
    arr_lib = storage.get_arr_library()

    assert not load_spy.called
    assert [s["name"] for s in summaries] == ["ManualProject", "MovieBeta", "ShowAlpha"]
    for s in summaries:
        for field in EXCLUDED_BLOB_FIELDS:
            assert field not in s

    alpha_summary = next(s for s in summaries if s["name"] == "ShowAlpha")
    assert alpha_summary["show_name"] == "Alpha"
    assert alpha_summary["arr_tvdb_id"] == "12345"
    assert alpha_summary["arr_imdb_id"] == "tt0123456"
    assert alpha_summary["arr_year"] == 2024
    assert alpha_summary["translation_priority"] == "normal"
    assert alpha_summary["arr_disabled"] is False

    beta_summary = next(s for s in summaries if s["name"] == "MovieBeta")
    assert beta_summary["arr_tmdb_id"] == "67890"
    assert beta_summary["arr_radarr_id"] == "42"

    assert arr_lib["totals"] == {"series": 1, "movies": 1, "disabled": 0}
    assert arr_lib["last_sync"] == "2026-10-31T09:00:00"
    alpha_arr = arr_lib["series"][0]
    assert alpha_arr["name"] == "ShowAlpha"
    assert alpha_arr["episode_count"] == 10
    assert alpha_arr["translated_count"] == 4
    assert alpha_arr["arr_tvdb_id"] == "12345"
    for group in ("series", "movies", "disabled"):
        for entry in arr_lib[group]:
            for field in EXCLUDED_BLOB_FIELDS:
                assert field not in entry
        for cached_entry in stats_and_index._arr_library_cache[group]:
            for field in EXCLUDED_BLOB_FIELDS:
                assert field not in cached_entry


def test_projects_list_and_arr_library_fallback_and_backfill_on_empty_or_sqlite_error(
    isolated_index, monkeypatch
):
    from routers import projects as projects_router

    _, _, db_file = isolated_index
    _seed_rich_arr_projects()
    expected_projects = projects_router._get_projects_list()
    expected_arr = storage.get_arr_library()

    # Empty projects_index -> fallback to disk scan + backfill.
    with sqlite3.connect(db_file) as conn:
        conn.execute("DELETE FROM projects_index")
        conn.commit()
    storage.invalidate_arr_library_cache()

    assert projects_router._get_projects_list() == expected_projects

    # Backfill should now satisfy cold get_arr_library with zero load_project_metadata calls.
    storage.invalidate_arr_library_cache()
    with monkeypatch.context() as mp:
        load_spy = MagicMock(side_effect=AssertionError("should read repopulated projects_index"))
        mp.setattr(project_store, "load_project_metadata", load_spy)
        assert storage.get_arr_library() == expected_arr
        assert not load_spy.called

    # SQLite error -> both endpoints still fall back cleanly and omit blob fields.
    storage.invalidate_arr_library_cache()
    monkeypatch.setattr(
        metadata_index,
        "list_projects_index",
        MagicMock(side_effect=sqlite3.OperationalError("database is locked")),
    )
    fallback_projects = projects_router._get_projects_list()
    fallback_arr = storage.get_arr_library()
    assert fallback_projects == expected_projects
    assert fallback_arr == expected_arr


def test_update_library_cache_keeps_arr_library_entries_projected(isolated_index):
    _seed_rich_arr_projects()
    # Warm _arr_library_cache
    arr_before = storage.get_arr_library()
    assert arr_before["series"][0]["translated_count"] == 4

    meta = storage.load_project_metadata("ShowAlpha")
    meta["arr_translated_episodes"] = 9
    meta["glossary"] = BIG_GLOSSARY
    meta["context_guide"] = "Updated huge guide " * 200
    storage.save_project_metadata("ShowAlpha", meta)

    arr_after = storage.get_arr_library()
    entry = arr_after["series"][0]
    assert entry["translated_count"] == 9
    for field in EXCLUDED_BLOB_FIELDS:
        assert field not in entry


def test_list_project_summaries_backfills_once_when_radarr_index_stale(isolated_index, monkeypatch):
    _, projects_dir, db_file = isolated_index
    _seed_rich_arr_projects()
    projects_root = str(projects_dir.resolve())

    # Simulate legacy DB migrated before arr_radarr_id was added.
    with sqlite3.connect(db_file) as conn:
        conn.execute("UPDATE projects_index SET arr_radarr_id = NULL WHERE projects_root = ?", (projects_root,))
        conn.execute(
            "INSERT OR REPLACE INTO projects_index_radarr_stale (projects_root) VALUES (?)",
            (projects_root,),
        )
        conn.commit()
    assert metadata_index.is_radarr_index_stale(projects_root) is True

    reads = []
    orig_load = project_store.load_project_metadata

    def spy_load(name):
        reads.append(name)
        return orig_load(name)

    monkeypatch.setattr(project_store, "load_project_metadata", spy_load)

    summaries = storage.list_project_summaries()
    assert len(reads) == 3
    assert metadata_index.is_radarr_index_stale(projects_root) is False
    beta = next(s for s in summaries if s["name"] == "MovieBeta")
    assert str(beta["arr_radarr_id"]) == "42"

    # Subsequent call uses the backfilled SQLite index with zero disk reads.
    reads.clear()
    summaries_warm = storage.list_project_summaries()
    assert reads == []
    beta_warm = next(s for s in summaries_warm if s["name"] == "MovieBeta")
    assert beta_warm["arr_radarr_id"] == "42"

    # Exception from is_radarr_index_stale is treated as stale and falls back cleanly.
    monkeypatch.setattr(
        metadata_index,
        "is_radarr_index_stale",
        MagicMock(side_effect=sqlite3.OperationalError("database is locked")),
    )
    summaries_err = storage.list_project_summaries()
    assert len(reads) == 3
    assert str(next(s for s in summaries_err if s["name"] == "MovieBeta")["arr_radarr_id"]) == "42"


