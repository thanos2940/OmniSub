import sqlite3
import time
from pathlib import Path

import pytest

from routers import review as review_router
from services import queue_service
from services.agent_task_service import AgentTaskService
from utils import metadata_index, skip_marker, storage
from utils.translation_queue import PRIORITY_BACKLOG, PRIORITY_MANUAL, TranslationQueue

SAMPLE_SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello world.\n"


# ---------------------------------------------------------------------------
# 1. AgentTaskService.enqueue_target_project batching & index resolution
# ---------------------------------------------------------------------------


def test_enqueue_target_project_100_episodes_single_commit_single_meta_single_wakeup(
    tmp_path: Path, monkeypatch
):
    project_name = "AgentBatch100"
    storage.create_project(project_name, {"show_name": project_name, "target_language": "Greek"})
    season_dir = tmp_path / "media" / project_name / "Season 01"
    season_dir.mkdir(parents=True)

    # 100 untranslated episodes + 5 translated episodes
    for i in range(1, 106):
        ep_name = f"S01E{i:03d}"
        is_translated = i > 100
        storage.save_episode(
            project_name,
            ep_name,
            [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": "Γεια" if is_translated else ""}],
            {
                "translated": is_translated,
                "arr_has_target": is_translated,
                "arr_media_path": str(season_dir / f"{ep_name}.mkv"),
            },
        )
        storage.save_original_subtitle(project_name, ep_name, SAMPLE_SRT, filename=f"{ep_name}.en.srt")

    svc = AgentTaskService()
    monkeypatch.setattr(svc, "_broadcast", lambda *a, **k: None)

    q = TranslationQueue()
    conn = q._get_connection()
    commits = []
    conn.set_trace_callback(lambda sql: commits.append(sql) if sql.strip().upper() == "COMMIT" else None)

    proj_reads = []
    orig_load_proj = storage.load_project_metadata
    monkeypatch.setattr(
        storage,
        "load_project_metadata",
        lambda name: proj_reads.append(name) or orig_load_proj(name),
    )

    ep_reads = []
    orig_load_ep = storage.load_episode_metadata
    monkeypatch.setattr(
        storage,
        "load_episode_metadata",
        lambda proj, ep: ep_reads.append((proj, ep)) or orig_load_ep(proj, ep),
    )

    wakes = {"worker": 0, "runner": 0}
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: wakes.__setitem__("worker", wakes["worker"] + 1))
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: wakes.__setitem__("runner", wakes["runner"] + 1))

    try:
        res = svc.enqueue_target_project(project_name, priority=PRIORITY_MANUAL)
    finally:
        conn.set_trace_callback(None)

    assert res["success"] is True
    assert res["is_batch"] is True
    assert res["project_name"] == project_name
    assert res["enqueued_count"] == 100
    assert len(res["episodes"]) == 100
    assert len(res["queue_ids"]) == 100
    assert all(f"S01E{i:03d}" not in res["episodes"] for i in range(101, 106))

    # Acceptance criteria: 1 SQLite COMMIT, 1 load_project_metadata, 0 load_episode_metadata, 1 wakeup pair
    assert len(commits) == 1
    assert proj_reads == [project_name]
    assert ep_reads == []
    assert wakes == {"worker": 1, "runner": 1}


def test_enqueue_target_project_falls_back_when_index_empty_and_honors_enqueue_translation_monkeypatch(
    monkeypatch,
):
    project_name = "AgentFallbackShow"
    storage.create_project(project_name, {"show_name": project_name, "target_language": "Greek"})
    storage.save_episode(project_name, "S01E01", [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "A", "translated": ""}], {"translated": False})
    storage.save_episode(project_name, "S01E02", [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "B", "translated": "Β"}], {"translated": True})

    svc = AgentTaskService()
    monkeypatch.setattr(svc, "_broadcast", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "is_populated", lambda: False)

    ep_reads = []
    orig_load_ep = storage.load_episode_metadata
    monkeypatch.setattr(
        storage,
        "load_episode_metadata",
        lambda proj, ep: ep_reads.append((proj, ep)) or orig_load_ep(proj, ep),
    )

    captured = []

    def fake_enqueue_translation(proj, ep, priority=PRIORITY_MANUAL, options=None, *args, **kwargs):
        captured.append((proj, ep, priority, options))
        return f"fake-{ep}"

    monkeypatch.setattr(queue_service, "enqueue_translation", fake_enqueue_translation)

    res = svc.enqueue_target_project(project_name, priority=PRIORITY_MANUAL, full=True, overwrite=True)
    assert res["success"] is True
    assert res["enqueued_count"] == 1
    assert res["episodes"] == ["S01E01"]
    assert res["queue_ids"] == ["fake-S01E01"]
    assert len(ep_reads) == 2
    assert captured == [
        (project_name, "S01E01", PRIORITY_MANUAL, {"engine": "agent", "mode": "full", "overwrite": True})
    ]


# ---------------------------------------------------------------------------
# 2. metadata_index.set_review_counts_batch & _seed_review_index (500 episodes)
# ---------------------------------------------------------------------------


def test_seed_review_index_500_episodes_batches_commits_and_preserves_throttle(monkeypatch):
    project_name = "ReviewSeed500"
    storage.create_project(project_name, {"show_name": project_name, "target_language": "Greek"})

    # Seed 500 translated rows directly into metadata_index and stub storage.load_episode
    # so the test exercises exact 500-episode batching quickly without writing 1,000 JSON files.
    with metadata_index._conn() as c:
        c.executemany(
            "INSERT INTO episodes_index (project, episode, has_target, translated, original_exists, disabled, needs_review) "
            "VALUES (?, ?, 1, 1, 1, 0, 0)",
            [(project_name, f"S01E{i:03d}") for i in range(1, 501)],
        )
        c.commit()

    def fake_load_episode(proj: str, ep_name: str):
        idx = int(ep_name.replace("S01E", ""))
        flagged_cnt = idx % 4  # 0, 1, 2, or 3 flagged lines
        return {
            "data": [{"needs_review": True} for _ in range(flagged_cnt)] + [{"needs_review": False}]
        }

    monkeypatch.setattr(storage, "load_episode", fake_load_episode)

    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda sec: sleeps.append(sec))

    commits = []
    with metadata_index._conn() as c:
        c.set_trace_callback(lambda sql: commits.append(sql) if sql.strip().upper() == "COMMIT" else None)
        try:
            seeded = review_router._seed_review_index()
        finally:
            c.set_trace_callback(None)

    assert seeded == 500
    # 500 episodes with default batch size 100 -> 5 commits (not 500!)
    assert len(commits) == 500 // review_router._REVIEW_SEED_BATCH_SIZE
    assert len(commits) < 20
    # Gentle disk-read sleep throttle preserved (every 3 episodes)
    assert len(sleeps) == 500 // 3
    assert all(s == pytest.approx(0.1) for s in sleeps)

    # Verify exact needs_review counts written
    expected_total = sum(i % 4 for i in range(1, 501))
    assert metadata_index.count_review(project_name) == expected_total
    flagged_pairs = metadata_index.list_with_review(project_name)
    assert len(flagged_pairs) == sum(1 for i in range(1, 501) if (i % 4) > 0)

    # Single-episode set_review_count remains intact
    metadata_index.set_review_count(project_name, "S01E001", 9)
    assert metadata_index.count_review(project_name) == expected_total - (1 % 4) + 9

    # Empty batch is a no-op with 0 commits
    commits.clear()
    with metadata_index._conn() as c:
        c.set_trace_callback(lambda sql: commits.append(sql) if sql.strip().upper() == "COMMIT" else None)
        try:
            assert metadata_index.set_review_counts_batch([]) == 0
        finally:
            c.set_trace_callback(None)
    assert commits == []


# ---------------------------------------------------------------------------
# 3. metadata_index.list_untranslated UNION ALL & EXPLAIN QUERY PLAN
# ---------------------------------------------------------------------------


def test_list_untranslated_union_all_results_and_full_index_seeks():
    with metadata_index._conn() as c:
        c.execute("DELETE FROM episodes_index")
        rows = [
            # ShowA: missing, stale, fresh, no-original, missing-with-different-fps (must not duplicate)
            ("ShowA", "S01E01", 0, 0, "fp_new", "fp_old", 1, 0),
            ("ShowA", "S01E02", 1, 1, "fp_new", "fp_old", 1, 0),
            ("ShowA", "S01E03", 1, 1, "fp_same", "fp_same", 1, 0),
            ("ShowA", "S01E04", 0, 0, "fp_new", None, 0, 0),
            ("ShowA", "S01E05", 1, 1, None, "fp_old", 1, 0),
            # ShowB: missing + stale
            ("ShowB", "S01E01", 0, 0, "fp1", None, 1, 0),
            ("ShowB", "S01E02", 1, 1, "fp2", "fp1", 1, 0),
            # DisabledShow: must be excluded
            ("DisabledShow", "S01E01", 0, 0, "fp1", None, 1, 1),
            ("DisabledShow", "S01E02", 1, 1, "fp2", "fp1", 1, 1),
        ]
        c.executemany(
            "INSERT INTO episodes_index (project, episode, has_target, translated, src_fp, translated_fp, original_exists, disabled) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        c.commit()

    lib_res = metadata_index.list_untranslated(None)
    assert sorted(lib_res) == [
        ("ShowA", "S01E01"),
        ("ShowA", "S01E02"),
        ("ShowB", "S01E01"),
        ("ShowB", "S01E02"),
    ]
    assert len(lib_res) == len(set(lib_res))

    proj_res = metadata_index.list_untranslated("ShowA")
    assert sorted(proj_res) == [("ShowA", "S01E01"), ("ShowA", "S01E02")]
    assert len(proj_res) == len(set(proj_res))

    # Verify EXPLAIN QUERY PLAN for both library-wide and per-project queries
    sql_lib = (
        "SELECT project, episode FROM episodes_index "
        "WHERE disabled=0 AND original_exists=1 AND has_target=0 "
        "UNION ALL "
        "SELECT project, episode FROM episodes_index "
        "WHERE disabled=0 AND original_exists=1 AND has_target=1 "
        "AND translated_fp IS NOT NULL AND src_fp IS NOT NULL AND translated_fp <> src_fp"
    )
    sql_proj = (
        "SELECT project, episode FROM episodes_index "
        "WHERE project=? AND disabled=0 AND original_exists=1 AND has_target=0 "
        "UNION ALL "
        "SELECT project, episode FROM episodes_index "
        "WHERE project=? AND disabled=0 AND original_exists=1 AND has_target=1 "
        "AND translated_fp IS NOT NULL AND src_fp IS NOT NULL AND translated_fp <> src_fp"
    )

    with metadata_index._conn() as c:
        lib_plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql_lib).fetchall()]
        proj_plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql_proj, ("ShowA", "ShowA")).fetchall()]

    lib_searches = [line for line in lib_plan if "SEARCH episodes_index" in line]
    proj_searches = [line for line in proj_plan if "SEARCH episodes_index" in line]
    assert not any("SCAN episodes_index" in line for line in lib_plan), f"Unexpected scan in lib plan: {lib_plan}"
    assert not any("SCAN episodes_index" in line for line in proj_plan), f"Unexpected scan in proj plan: {proj_plan}"
    assert len(lib_searches) == 2, f"Expected 2 index seeks in lib plan: {lib_plan}"
    assert len(proj_searches) == 2, f"Expected 2 index seeks in proj plan: {proj_plan}"
    assert any("idx_ei_untranslated (disabled=? AND has_target=? AND original_exists=?)" in line for line in lib_searches)
    assert any("idx_ei_stale" in line for line in lib_searches)
    assert any("idx_ei_project_untranslated (project=? AND disabled=? AND original_exists=? AND has_target=?)" in line for line in proj_searches)
    assert any("idx_ei_stale" in line for line in proj_searches)


# ---------------------------------------------------------------------------
# 4. episodes_index.media_path migration, precedence, backfill & zero-read sweeps
# ---------------------------------------------------------------------------


def test_media_path_migration_precedence_and_backfill(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "legacy_media_path.db"
    monkeypatch.setattr(metadata_index, "DB_FILE", db_path)
    metadata_index._close_thread_connection()

    legacy = sqlite3.connect(db_path)
    legacy.execute(
        """
        CREATE TABLE episodes_index (
            project TEXT NOT NULL,
            episode TEXT NOT NULL,
            has_target INTEGER DEFAULT 0,
            translated INTEGER DEFAULT 0,
            src_fp TEXT,
            translated_fp TEXT,
            original_exists INTEGER DEFAULT 0,
            disabled INTEGER DEFAULT 0,
            needs_review INTEGER DEFAULT 0,
            arr_secondary_of TEXT,
            line_count INTEGER,
            PRIMARY KEY (project, episode)
        )
        """
    )
    legacy.execute(
        "INSERT INTO episodes_index (project, episode, has_target, original_exists, disabled) VALUES (?, ?, 0, 1, 0)",
        ("LegacyShow", "S01E01"),
    )
    legacy.commit()
    legacy.close()

    # _init() adds nullable media_path via ALTER TABLE without losing legacy rows
    metadata_index._init()
    legacy_row = metadata_index.get_episodes_batch([("LegacyShow", "S01E01")])[("LegacyShow", "S01E01")]
    assert legacy_row["media_path"] is None

    # Precedence in upsert: arr_media_path > media_path > video_path > ""
    metadata_index.upsert("PrecShow", "E1", {"arr_media_path": "/arr.mkv", "media_path": "/m.mkv", "video_path": "/v.mkv"}, True, False)
    metadata_index.upsert("PrecShow", "E2", {"media_path": "/m.mkv", "video_path": "/v.mkv"}, True, False)
    metadata_index.upsert("PrecShow", "E3", {"video_path": "/v.mkv"}, True, False)
    metadata_index.upsert("PrecShow", "E4", {}, True, False)

    got = metadata_index.get_episodes_batch([("PrecShow", f"E{i}") for i in range(1, 5)])
    assert got[("PrecShow", "E1")]["media_path"] == "/arr.mkv"
    assert got[("PrecShow", "E2")]["media_path"] == "/m.mkv"
    assert got[("PrecShow", "E3")]["media_path"] == "/v.mkv"
    assert got[("PrecShow", "E4")]["media_path"] == ""

    metadata_index._close_thread_connection()


def test_single_language_sweeps_make_zero_metadata_reads_and_respect_skip_markers_and_null_fallback(
    tmp_path: Path, monkeypatch
):
    media_root = tmp_path / "media"

    # Project 1: 100 episodes (50 in Season 01 unskipped, 50 in Season 02 with .omnisub-skip)
    p1 = "IndexedSweepShow"
    storage.create_project(p1, {"show_name": p1, "target_language": "Greek"})
    s1_dir = media_root / p1 / "Season 01"
    s2_dir = media_root / p1 / "Season 02"
    s1_dir.mkdir(parents=True)
    s2_dir.mkdir(parents=True)
    (s2_dir / skip_marker.MARKER).write_text("", encoding="utf-8")

    for i in range(1, 51):
        ep = f"S01E{i:02d}"
        storage.save_episode(p1, ep, [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}],
                             {"translated": False, "arr_has_target": False, "arr_media_path": str(s1_dir / f"{ep}.mkv")})
        storage.save_original_subtitle(p1, ep, SAMPLE_SRT, filename=f"{ep}.en.srt")
    for i in range(1, 51):
        ep = f"S02E{i:02d}"
        storage.save_episode(p1, ep, [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}],
                             {"translated": False, "arr_has_target": False, "video_path": str(s2_dir / f"{ep}.mkv")})
        storage.save_original_subtitle(p1, ep, SAMPLE_SRT, filename=f"{ep}.en.srt")

    # Project 2: 5 episodes with no media path at all (indexed as "")
    p2 = "NoMediaPathShow"
    storage.create_project(p2, {"show_name": p2, "target_language": "Greek"})
    for i in range(1, 6):
        ep = f"S01E{i:02d}"
        storage.save_episode(p2, ep, [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}],
                             {"translated": False, "arr_has_target": False})
        storage.save_original_subtitle(p2, ep, SAMPLE_SRT, filename=f"{ep}.en.srt")

    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)

    ep_reads = []
    orig_load_ep = storage.load_episode_metadata
    monkeypatch.setattr(
        storage,
        "load_episode_metadata",
        lambda proj, ep: ep_reads.append((proj, ep)) or orig_load_ep(proj, ep),
    )

    # enqueue_missing_for_project: 0 metadata.json reads, Season 02 skipped
    ids_p1 = queue_service.enqueue_missing_for_project(p1, PRIORITY_BACKLOG)
    assert len(ids_p1) == 50
    assert ep_reads == []

    # enqueue_missing_for_library: 0 metadata.json reads across both projects
    lib_ids = queue_service.enqueue_missing_for_library(PRIORITY_BACKLOG)
    assert len(lib_ids[p1]) == 50
    assert len(lib_ids[p2]) == 5
    assert ep_reads == []

    # Simulate one legacy unbackfilled row (media_path IS NULL) for a skipped episode
    with metadata_index._conn() as c:
        c.execute(
            "UPDATE episodes_index SET media_path = NULL WHERE project=? AND episode=?",
            (p1, "S02E01"),
        )
        c.commit()

    ids_p1_fallback = queue_service.enqueue_missing_for_project(p1, PRIORITY_BACKLOG)
    assert len(ids_p1_fallback) == 50
    # Only the single unbackfilled NULL row fell back to load_episode_metadata
    assert ep_reads == [(p1, "S02E01")]

    # Backfill restores media_path so subsequent sweeps make 0 reads again
    ep_reads.clear()
    monkeypatch.setattr(storage, "load_episode_metadata", orig_load_ep)
    metadata_index.backfill()
    monkeypatch.setattr(
        storage,
        "load_episode_metadata",
        lambda proj, ep: ep_reads.append((proj, ep)) or orig_load_ep(proj, ep),
    )
    ids_after_backfill = queue_service.enqueue_missing_for_project(p1, PRIORITY_BACKLOG)
    assert len(ids_after_backfill) == 50
    assert ep_reads == []
