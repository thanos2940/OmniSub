"""Regression, migration, equivalence, cycle-protection, and fallback tests for
SQLite-backed hierarchy and playback lookups on projects_index."""

import json
import shutil
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from integrations.media_sync_engine import MediaSyncEngine
from routers import glossary_context
from services import playback
from utils import metadata_index, storage
from utils.character_profiles import CharacterProfile, CharacterProfileManager
from utils.storage_modules import atomic_io, project_store


@pytest.fixture
def isolated_workspace(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    db_file = tmp_path / "projects_index_lookups.db"
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(metadata_index, "DB_FILE", db_file)
    metadata_index._init()
    storage.invalidate_arr_library_cache()
    yield tmp_path, projects_dir, db_file
    storage.invalidate_arr_library_cache()


def test_legacy_projects_index_upgrades_via_alter_table_without_losing_rows(
    tmp_path, monkeypatch
):
    """Existing databases without playback provider columns upgrade cleanly on _init()."""
    db_file = tmp_path / "legacy.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            """
            CREATE TABLE projects_index (
                projects_root TEXT NOT NULL,
                name TEXT NOT NULL,
                show_name TEXT,
                type TEXT,
                arr_source,
                arr_media_type TEXT,
                target_language TEXT,
                parent_project TEXT,
                arr_last_sync TEXT,
                translation_priority TEXT,
                arr_disabled INTEGER DEFAULT 0,
                arr_total_episodes INTEGER,
                arr_translated_episodes INTEGER,
                PRIMARY KEY (projects_root, name)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO projects_index (
                projects_root, name, show_name, type, arr_source, arr_media_type,
                target_language, parent_project, arr_last_sync, translation_priority,
                arr_disabled, arr_total_episodes, arr_translated_episodes
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "/legacy/root",
                "ExistingShow",
                "Existing Show",
                "show",
                "sonarr",
                "series",
                "Greek",
                "LegacyUniverse",
                None,
                "normal",
                0,
                12,
                6,
            ),
        )
        conn.commit()

    monkeypatch.setattr(metadata_index, "DB_FILE", db_file)
    metadata_index._init()

    with sqlite3.connect(db_file) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(projects_index)")}
        assert {"arr_tvdb_id", "arr_tmdb_id", "arr_imdb_id", "arr_year"}.issubset(cols)

        indexes = {r[1] for r in conn.execute("PRAGMA index_list(projects_index)")}
        assert "idx_pi_root_parent" in indexes

        plan = " ".join(
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT name FROM projects_index "
                "WHERE projects_root = ? AND parent_project = ? ORDER BY name",
                ("/legacy/root", "LegacyUniverse"),
            )
        )
        assert "idx_pi_root_parent" in plan

    # Existing row is preserved with NULL provider columns
    rows = metadata_index.list_projects_index("/legacy/root")
    assert rows is not None and len(rows) == 1
    assert rows[0]["name"] == "ExistingShow"
    assert rows[0]["parent_project"] == "LegacyUniverse"
    assert rows[0]["arr_tvdb_id"] is None
    assert rows[0]["arr_tmdb_id"] is None
    assert rows[0]["arr_imdb_id"] is None
    assert rows[0]["arr_year"] is None


def _seed_hierarchy_and_unrelated():
    storage.create_project("UniverseRoot", {"show_name": "Universe Root", "type": "parent"})
    storage.create_project(
        "ChildB",
        {
            "show_name": "Child B",
            "type": "show",
            "parent_project": "UniverseRoot",
            "glossary": {
                "terms": [
                    {"term": "Excalibur", "translation": "Εξκάλιμπερ B", "type": "item"},
                    {"term": "UniqueB", "translation": "Μοναδικό B", "type": "misc"},
                ]
            },
        },
    )
    storage.create_project(
        "ChildA",
        {
            "show_name": "Child A",
            "type": "show",
            "parent_project": "UniverseRoot",
            "glossary": {
                "terms": [
                    {"term": "Excalibur", "translation": "Εξκάλιμπερ A", "type": "item"},
                ]
            },
        },
    )
    storage.create_project(
        "GrandchildA1",
        {"show_name": "Grandchild A1", "type": "show", "parent_project": "ChildA"},
    )
    storage.create_project(
        "GrandchildB1",
        {"show_name": "Grandchild B1", "type": "show", "parent_project": "ChildB"},
    )
    storage.create_project(
        "GreatGrandchildA1",
        {"show_name": "Great Grandchild A1", "type": "show", "parent_project": "GrandchildA1"},
    )
    for i in range(10):
        storage.create_project(
            f"UnrelatedShow{i:02d}",
            {
                "show_name": f"Unrelated Show {i}",
                "type": "show",
                "arr_media_type": "series",
                "arr_tvdb_id": str(9000 + i),
            },
        )

    # Add character profiles on ChildA and ChildB with a conflict
    CharacterProfileManager("ChildA").save_all(
        {"Arthur": CharacterProfile(name="Arthur", gender="male", formality="formal")}
    )
    CharacterProfileManager("ChildB").save_all(
        {"Arthur": CharacterProfile(name="Arthur", gender="male", formality="casual")}
    )


def test_descendants_equivalence_and_zero_project_json_reads(isolated_workspace, monkeypatch):
    _, _, db_file = isolated_workspace
    _seed_hierarchy_and_unrelated()

    # 1. Warm SQLite path must perform zero load_project_metadata calls
    with monkeypatch.context() as mp:
        load_spy = MagicMock(side_effect=AssertionError("load_project_metadata must not be called"))
        mp.setattr(project_store, "load_project_metadata", load_spy)
        mp.setattr(storage, "load_project_metadata", load_spy)

        indexed_result = storage.get_descendant_projects("UniverseRoot")
        assert not load_spy.called
        assert indexed_result == [
            "ChildA",
            "GrandchildA1",
            "GreatGrandchildA1",
            "ChildB",
            "GrandchildB1",
        ]

    # 2. Disk fallback path (forced by empty projects_index) returns identical order and backfills
    with sqlite3.connect(db_file) as conn:
        conn.execute("DELETE FROM projects_index")
        conn.commit()

    fallback_result = storage.get_descendant_projects("UniverseRoot")
    assert fallback_result == indexed_result

    # 3. After backfill, next call again uses SQLite with zero project.json reads
    load_spy_after = MagicMock(side_effect=AssertionError("index should be repopulated"))
    monkeypatch.setattr(project_store, "load_project_metadata", load_spy_after)
    assert storage.get_descendant_projects("UniverseRoot") == indexed_result
    assert not load_spy_after.called


def test_delete_project_unlinks_only_direct_children_without_reading_unrelated(
    isolated_workspace, monkeypatch
):
    _seed_hierarchy_and_unrelated()

    loaded = []
    orig_load = project_store.load_project_metadata

    def tracked_load(name):
        loaded.append(name)
        return orig_load(name)

    monkeypatch.setattr(project_store, "load_project_metadata", tracked_load)

    assert storage.delete_project("UniverseRoot") is True

    # Only direct children (ChildA, ChildB) were loaded; unrelated & grandchildren were untouched
    assert set(loaded) == {"ChildA", "ChildB"}
    assert orig_load("ChildA")["parent_project"] is None
    assert orig_load("ChildB")["parent_project"] is None
    assert orig_load("GrandchildA1")["parent_project"] == "ChildA"
    assert orig_load("GrandchildB1")["parent_project"] == "ChildB"


def test_get_sync_candidates_equivalence_and_only_loads_direct_children(
    isolated_workspace, monkeypatch
):
    _, _, db_file = isolated_workspace
    _seed_hierarchy_and_unrelated()

    loaded = []
    orig_load = storage.load_project_metadata

    def tracked_load(name):
        loaded.append(name)
        return orig_load(name)

    monkeypatch.setattr(storage, "load_project_metadata", tracked_load)
    monkeypatch.setattr(project_store, "load_project_metadata", tracked_load)

    indexed_payload = glossary_context.get_sync_candidates("UniverseRoot")
    # Only UniverseRoot (parent) and its direct children (ChildA, ChildB) should be loaded
    assert set(loaded) == {"UniverseRoot", "ChildA", "ChildB"}

    # Compare with disk fallback when projects_index is unavailable
    monkeypatch.setattr(
        metadata_index,
        "list_project_names_index",
        MagicMock(side_effect=sqlite3.OperationalError("locked")),
    )
    fallback_payload = glossary_context.get_sync_candidates("UniverseRoot")
    assert indexed_payload == fallback_payload

    excalibur = next(t for t in indexed_payload["glossary"] if t["term"] == "Excalibur")
    assert excalibur["has_conflict"] is True
    assert excalibur["projects"] == ["ChildA", "ChildB"]

    arthur = next(c for c in indexed_payload["characters"] if c["name"] == "Arthur")
    assert arthur["has_conflict"] is True
    assert arthur["projects"] == ["ChildA", "ChildB"]


def test_playback_find_project_equivalence_and_zero_project_json_reads(
    isolated_workspace, monkeypatch
):
    _, _, db_file = isolated_workspace
    storage.create_project(
        "ShowTVDB",
        {
            "show_name": "Harbour Lights",
            "type": "show",
            "arr_media_type": "series",
            "arr_tvdb_id": "4242",
        },
    )
    storage.create_project(
        "ShowKindTV",
        {
            "show_name": "Night Watch",
            "type": "tv",
        },
    )
    storage.create_project(
        "Movie2016",
        {
            "show_name": "Arrival",
            "type": "movie",
            "arr_media_type": "movie",
            "arr_tmdb_id": "329865",
            "arr_imdb_id": "tt2543164",
            "arr_year": 2016,
        },
    )
    storage.create_project(
        "Movie1996",
        {
            "show_name": "Arrival",
            "type": "movie",
            "arr_media_type": "movie",
            "arr_year": 1996,
        },
    )
    for i in range(15):
        storage.create_project(
            f"OtherShow{i:02d}",
            {"show_name": f"Other Show {i}", "type": "show", "arr_media_type": "series"},
        )

    cases = [
        # TVDB provider match overrides different title
        ({"kind": "episode", "show": "Harbour Lights (UK)", "ids": {"tvdb": "4242"}, "year": None}, "ShowTVDB"),
        # Kind "tv" matches episode event by normalized title
        ({"kind": "episode", "show": "Night-Watch! (2020)", "ids": {}, "year": None}, "ShowKindTV"),
        # TMDB match for movie
        ({"kind": "movie", "title": "Different Name", "ids": {"tmdb": "329865"}, "year": 2016}, "Movie2016"),
        # IMDB match for movie
        ({"kind": "movie", "title": "Different Name", "ids": {"imdb": "tt2543164"}, "year": None}, "Movie2016"),
        # Year filtering disambiguates same-title movies
        ({"kind": "movie", "title": "Arrival", "ids": {}, "year": 1996}, "Movie1996"),
        ({"kind": "movie", "title": "Arrival", "ids": {}, "year": 2016}, "Movie2016"),
        # Movie event must not match a series project
        ({"kind": "movie", "title": "Harbour Lights", "ids": {}, "year": None}, None),
    ]

    # 1. Warm SQLite path: zero load_project_metadata calls
    with monkeypatch.context() as mp:
        load_spy = MagicMock(side_effect=AssertionError("load_project_metadata must not be called"))
        mp.setattr(project_store, "load_project_metadata", load_spy)
        mp.setattr(storage, "load_project_metadata", load_spy)

        for event, expected in cases:
            assert playback.find_project(event) == expected
        assert not load_spy.called

    # 2. Disk fallback path (forced by SQLite error): exact same results
    monkeypatch.setattr(
        metadata_index,
        "list_playback_candidates",
        MagicMock(side_effect=sqlite3.OperationalError("db locked")),
    )
    for event, expected in cases:
        assert playback.find_project(event) == expected


def test_playback_falls_back_and_backfills_when_provider_columns_unpopulated(
    isolated_workspace, monkeypatch
):
    """Upgraded DBs with NULL provider columns trigger disk fallback and backfill."""
    _, _, db_file = isolated_workspace
    storage.create_project(
        "Harbour Lights",
        {
            "show_name": "Harbour Lights",
            "type": "show",
            "arr_media_type": "series",
            "arr_tvdb_id": "4242",
        },
    )

    # Simulate pre-migration rows where the 4 new columns are NULL
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "UPDATE projects_index SET arr_tvdb_id=NULL, arr_tmdb_id=NULL, arr_imdb_id=NULL, arr_year=NULL"
        )
        conn.commit()

    event = {"kind": "episode", "show": "Harbour Lights (UK)", "ids": {"tvdb": "4242"}, "year": None}
    assert playback.find_project(event) == "Harbour Lights"

    # Backfill should have populated arr_tvdb_id so the next call hits SQLite with zero file reads
    load_spy = MagicMock(side_effect=AssertionError("should use backfilled projects_index"))
    monkeypatch.setattr(project_store, "load_project_metadata", load_spy)
    monkeypatch.setattr(storage, "load_project_metadata", load_spy)
    assert playback.find_project(event) == "Harbour Lights"
    assert not load_spy.called


def test_parent_cycles_terminate_safely_in_sqlite_and_disk_fallback(
    isolated_workspace, monkeypatch
):
    """Corrupted self-parent and multi-node cycles terminate without infinite recursion."""
    _, _, db_file = isolated_workspace

    # Cycle A -> B -> C -> A, plus self-parent SelfLoop -> SelfLoop
    storage.create_project("NodeA", {"show_name": "A", "parent_project": "NodeC"})
    storage.create_project("NodeB", {"show_name": "B", "parent_project": "NodeA"})
    storage.create_project("NodeC", {"show_name": "C", "parent_project": "NodeB"})
    storage.create_project("SelfLoop", {"show_name": "Self", "parent_project": "SelfLoop"})

    # SQLite path
    assert storage.get_descendant_projects("NodeA") == ["NodeB", "NodeC"]
    assert storage.get_descendant_projects("SelfLoop") == []

    # Disk fallback path
    with sqlite3.connect(db_file) as conn:
        conn.execute("DELETE FROM projects_index")
        conn.commit()

    assert storage.get_descendant_projects("NodeA") == ["NodeB", "NodeC"]
    assert storage.get_descendant_projects("SelfLoop") == []


def test_stale_or_missing_index_rows_trigger_automatic_disk_fallback(isolated_workspace):
    """Manually added or deleted project directories on disk invalidate index completeness."""
    _, projects_dir, _ = isolated_workspace
    storage.create_project("ParentHub", {"show_name": "Parent Hub", "type": "parent"})
    storage.create_project("IndexedChild", {"show_name": "Indexed Child", "parent_project": "ParentHub"})

    assert storage.list_direct_child_projects("ParentHub") == ["IndexedChild"]

    # Manually add a child on disk bypassing save_project_metadata
    manual_dir = projects_dir / "ManualDiskChild"
    manual_dir.mkdir(parents=True)
    (manual_dir / "project.json").write_text(
        json.dumps({"show_name": "Manual Disk Child", "type": "show", "parent_project": "ParentHub"}),
        encoding="utf-8",
    )

    assert storage.list_direct_child_projects("ParentHub") == ["IndexedChild", "ManualDiskChild"]
    assert storage.get_descendant_projects("ParentHub") == ["IndexedChild", "ManualDiskChild"]

    # Manually remove the directory on disk bypassing delete_project
    shutil.rmtree(manual_dir)
    assert storage.list_direct_child_projects("ParentHub") == ["IndexedChild"]
    assert storage.get_descendant_projects("ParentHub") == ["IndexedChild"]

    # Index is healed in SQLite
    projects_root = str(atomic_io._get_resolved_projects_dir())
    assert metadata_index.list_direct_children(projects_root, "ParentHub") == ["IndexedChild"]


def test_radarr_id_legacy_migration_explain_plan_and_one_time_backfill(
    tmp_path, monkeypatch
):
    """Upgrading a pre-arr_radarr_id DB adds the column & covering index and triggers
    a one-time backfill on the first Radarr lookup without losing existing rows."""
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    db_file = tmp_path / "legacy_radarr.db"
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(metadata_index, "DB_FILE", db_file)

    # Create a real movie project on disk before the upgrade
    movie_dir = projects_dir / "LegacyMovie"
    movie_dir.mkdir(parents=True)
    (movie_dir / "project.json").write_text(
        json.dumps(
            {
                "show_name": "Legacy Movie",
                "type": "movie",
                "arr_media_type": "movie",
                "arr_radarr_id": 777,
            }
        ),
        encoding="utf-8",
    )
    projects_root = str(atomic_io._get_resolved_projects_dir())

    # Build a legacy 17-column projects_index (no arr_radarr_id column) containing LegacyMovie
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            """
            CREATE TABLE projects_index (
                projects_root TEXT NOT NULL,
                name TEXT NOT NULL,
                show_name TEXT,
                type TEXT,
                arr_source,
                arr_media_type TEXT,
                target_language TEXT,
                parent_project TEXT,
                arr_last_sync TEXT,
                translation_priority TEXT,
                arr_disabled INTEGER DEFAULT 0,
                arr_total_episodes INTEGER,
                arr_translated_episodes INTEGER,
                arr_tvdb_id TEXT,
                arr_tmdb_id TEXT,
                arr_imdb_id TEXT,
                arr_year INTEGER,
                PRIMARY KEY (projects_root, name)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO projects_index (
                projects_root, name, show_name, type, arr_source, arr_media_type,
                target_language, parent_project, arr_last_sync, translation_priority,
                arr_disabled, arr_total_episodes, arr_translated_episodes,
                arr_tvdb_id, arr_tmdb_id, arr_imdb_id, arr_year
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                projects_root,
                "LegacyMovie",
                "Legacy Movie",
                "movie",
                "radarr",
                "movie",
                "Greek",
                None,
                None,
                "normal",
                0,
                1,
                0,
                None,
                None,
                None,
                2020,
            ),
        )
        conn.commit()

    metadata_index._init()

    with sqlite3.connect(db_file) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(projects_index)")}
        assert "arr_radarr_id" in cols

        indexes = {r[1] for r in conn.execute("PRAGMA index_list(projects_index)")}
        assert "idx_pi_root_radarr" in indexes

        plan = " ".join(
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT name FROM projects_index "
                "WHERE projects_root = ? AND arr_radarr_id = ? ORDER BY name LIMIT 1",
                (projects_root, "777"),
            )
        )
        assert "idx_pi_root_radarr" in plan

    # Root is marked stale after ALTER TABLE so the first lookup backfills rather than false-missing
    assert metadata_index.is_radarr_index_stale(projects_root) is True
    assert storage.find_project_by_radarr_id(777) == "LegacyMovie"
    assert metadata_index.is_radarr_index_stale(projects_root) is False

    # Subsequent hits and misses use SQLite with zero load_project_metadata calls
    load_spy = MagicMock(side_effect=AssertionError("load_project_metadata must not be called"))
    monkeypatch.setattr(project_store, "load_project_metadata", load_spy)
    monkeypatch.setattr(storage, "load_project_metadata", load_spy)
    assert storage.find_project_by_radarr_id(777) == "LegacyMovie"
    assert storage.find_project_by_radarr_id("777") == "LegacyMovie"
    assert storage.find_project_by_radarr_id(999999) is None
    assert not load_spy.called


def test_radarr_id_indexed_lookup_types_and_zero_project_json_reads(
    isolated_workspace, monkeypatch
):
    """Integer/string ID normalization works identically and indexed hits/misses do zero file reads."""
    storage.create_project(
        "MovieIntId",
        {"show_name": "Movie Int", "type": "movie", "arr_media_type": "movie", "arr_radarr_id": 42},
    )
    storage.create_project(
        "MovieStrId",
        {"show_name": "Movie Str", "type": "movie", "arr_media_type": "movie", "arr_radarr_id": " 108 "},
    )
    storage.create_project(
        "MovieZeroId",
        {"show_name": "Movie Zero", "type": "movie", "arr_media_type": "movie", "arr_radarr_id": 0},
    )
    for i in range(15):
        storage.create_project(
            f"UnrelatedShow{i:02d}",
            {"show_name": f"Unrelated Show {i}", "type": "show", "arr_media_type": "series"},
        )

    # Confirm MetadataIndex class wrapper exposes find_project_by_radarr_id
    projects_root = str(atomic_io._get_resolved_projects_dir())
    idx = metadata_index.get_metadata_index()
    assert idx.find_project_by_radarr_id(projects_root, 42) == "MovieIntId"
    assert idx.find_project_by_radarr_id(projects_root, "42") == "MovieIntId"

    with monkeypatch.context() as mp:
        load_spy = MagicMock(side_effect=AssertionError("load_project_metadata must not be called"))
        mp.setattr(project_store, "load_project_metadata", load_spy)
        mp.setattr(storage, "load_project_metadata", load_spy)

        assert MediaSyncEngine._find_project_by_radarr_id(storage, 42) == "MovieIntId"
        assert MediaSyncEngine._find_project_by_radarr_id(storage, "42") == "MovieIntId"
        assert MediaSyncEngine._find_project_by_radarr_id(storage, " 42 ") == "MovieIntId"
        assert MediaSyncEngine._find_project_by_radarr_id(storage, 108) == "MovieStrId"
        assert MediaSyncEngine._find_project_by_radarr_id(storage, "108") == "MovieStrId"
        assert MediaSyncEngine._find_project_by_radarr_id(storage, 0) == "MovieZeroId"
        assert MediaSyncEngine._find_project_by_radarr_id(storage, "0") == "MovieZeroId"
        assert MediaSyncEngine._find_project_by_radarr_id(storage, 9999) is None
        assert MediaSyncEngine._find_project_by_radarr_id(storage, None) is None
        assert MediaSyncEngine._find_project_by_radarr_id(storage, "") is None
        assert MediaSyncEngine._find_project_by_radarr_id(storage, True) is None
        assert not load_spy.called

    # Updating arr_radarr_id via update_project_metadata updates the index immediately
    storage.update_project_metadata("MovieIntId", {"arr_radarr_id": 420})
    with monkeypatch.context() as mp:
        load_spy = MagicMock(side_effect=AssertionError("load_project_metadata must not be called"))
        mp.setattr(project_store, "load_project_metadata", load_spy)
        mp.setattr(storage, "load_project_metadata", load_spy)
        assert MediaSyncEngine._find_project_by_radarr_id(storage, 42) is None
        assert MediaSyncEngine._find_project_by_radarr_id(storage, 420) == "MovieIntId"
        assert not load_spy.called


def test_radarr_id_fallback_on_sqlite_error_and_disk_drift(isolated_workspace, monkeypatch):
    """Falls back to disk on SQLite errors, unindexed directories, and deleted directories."""
    _, projects_dir, _ = isolated_workspace
    storage.create_project(
        "IndexedMovie",
        {"show_name": "Indexed Movie", "type": "movie", "arr_media_type": "movie", "arr_radarr_id": 501},
    )

    # 1. SQLite error triggers disk fallback
    with monkeypatch.context() as mp:
        mp.setattr(
            metadata_index,
            "find_project_by_radarr_id",
            MagicMock(side_effect=sqlite3.OperationalError("db locked")),
        )
        assert MediaSyncEngine._find_project_by_radarr_id(storage, 501) == "IndexedMovie"
        assert MediaSyncEngine._find_project_by_radarr_id(storage, 999) is None

    # 2. Manually added directory on disk (bypassing save_project_metadata) triggers backfill on miss
    manual_dir = projects_dir / "ManualMovie"
    manual_dir.mkdir(parents=True)
    (manual_dir / "project.json").write_text(
        json.dumps({"show_name": "Manual Movie", "type": "movie", "arr_radarr_id": 502}),
        encoding="utf-8",
    )
    assert MediaSyncEngine._find_project_by_radarr_id(storage, 502) == "ManualMovie"

    # After backfill, subsequent lookup uses SQLite with zero file reads
    with monkeypatch.context() as mp:
        load_spy = MagicMock(side_effect=AssertionError("index should be backfilled"))
        mp.setattr(project_store, "load_project_metadata", load_spy)
        mp.setattr(storage, "load_project_metadata", load_spy)
        assert MediaSyncEngine._find_project_by_radarr_id(storage, 502) == "ManualMovie"
        assert not load_spy.called

    # 3. Manually deleted directory on disk (stale hit) does not return ghost project and heals index
    shutil.rmtree(manual_dir)
    assert MediaSyncEngine._find_project_by_radarr_id(storage, 502) is None
    projects_root = str(atomic_io._get_resolved_projects_dir())
    assert metadata_index.find_project_by_radarr_id(projects_root, 502) is None


def test_media_sync_engine_find_project_by_radarr_id_test_double_fallback():
    """MediaSyncEngine._find_project_by_radarr_id falls back cleanly for test doubles
    lacking find_project_by_radarr_id, unconfigured MagicMocks, or failing indexed lookups."""
    metas = {
        "Alpha": {"arr_radarr_id": 10},
        "Beta": {"arr_radarr_id": "20"},
    }

    # Test double without find_project_by_radarr_id
    simple_storage = SimpleNamespace(
        list_projects=lambda: list(metas.keys()),
        load_project_metadata=lambda name: metas.get(name),
    )
    assert MediaSyncEngine._find_project_by_radarr_id(simple_storage, 20) == "Beta"
    assert MediaSyncEngine._find_project_by_radarr_id(simple_storage, "10") == "Alpha"
    assert MediaSyncEngine._find_project_by_radarr_id(simple_storage, 999) is None

    # Unconfigured MagicMock storage (auto-created find_project_by_radarr_id returns a MagicMock)
    mock_storage = MagicMock()
    mock_storage.list_projects.return_value = list(metas.keys())
    mock_storage.load_project_metadata.side_effect = lambda name: metas.get(name)
    assert MediaSyncEngine._find_project_by_radarr_id(mock_storage, 10) == "Alpha"

    # Storage whose find_project_by_radarr_id raises an error falls back to scan
    failing_storage = SimpleNamespace(
        find_project_by_radarr_id=MagicMock(side_effect=RuntimeError("boom")),
        list_projects=lambda: list(metas.keys()),
        load_project_metadata=lambda name: metas.get(name),
    )
    assert MediaSyncEngine._find_project_by_radarr_id(failing_storage, 20) == "Beta"

