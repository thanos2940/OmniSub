import asyncio
import json
import sqlite3
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import BackgroundTasks

from routers import pipeline as pipeline_router
from routers import queue as queue_router
from routers.schemas import BatchTranslateRequest
from services import queue_service
from utils import metadata_index, skip_marker, storage
from utils.translation_queue import (
    KIND_TRANSLATION,
    PRIORITY_BACKLOG,
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PRIORITY_MANUAL,
    PRIORITY_RUN_NOW,
    PRIORITY_SYNC,
    QUEUE_STATUS_PENDING,
    QUEUE_STATUS_POSTPONED,
    QUEUE_STATUS_QUEUED,
    TranslationQueue,
)

SAMPLE_SRT = "1\n00:00:01,000 --> 00:00:02,500\nHello world.\n"


@pytest.fixture
def temp_queue(tmp_path: Path):
    return TranslationQueue(tmp_path / "batch_queue.db")


# ---------------------------------------------------------------------------
# 1. TranslationQueue.enqueue_many parity & single-commit tests
# ---------------------------------------------------------------------------


def test_enqueue_many_fresh_inserts_and_single_commit(temp_queue: TranslationQueue):
    commits = []
    conn = temp_queue._get_connection()
    conn.set_trace_callback(lambda sql: commits.append(sql) if sql.strip().upper() == "COMMIT" else None)
    try:
        items = [
            {
                "project_name": "ShowA",
                "episode_name": f"S01E{i:02d}",
                "priority": PRIORITY_BACKLOG,
                "options": {"model": "gemini-2.5-flash"},
            }
            for i in range(1, 21)
        ]
        ids = temp_queue.enqueue_many(items)
    finally:
        conn.set_trace_callback(None)

    assert len(ids) == 20
    assert len(set(ids)) == 20
    assert len(commits) == 1

    for idx, item_id in enumerate(ids, start=1):
        row = temp_queue.get_item(item_id)
        assert row is not None
        assert row["project_name"] == "ShowA"
        assert row["episode_name"] == f"S01E{idx:02d}"
        assert row["priority"] == PRIORITY_BACKLOG
        assert row["status"] == QUEUE_STATUS_PENDING
        assert json.loads(row["options"]) == {"model": "gemini-2.5-flash"}


def test_enqueue_many_empty_returns_empty_without_commit(temp_queue: TranslationQueue):
    commits = []
    conn = temp_queue._get_connection()
    conn.set_trace_callback(lambda sql: commits.append(sql) if sql.strip().upper() == "COMMIT" else None)
    try:
        assert temp_queue.enqueue_many([]) == []
    finally:
        conn.set_trace_callback(None)
    assert commits == []


def test_enqueue_many_preserves_all_conflict_rules(temp_queue: TranslationQueue):
    # 1. Pending row: higher-rank priority upgrades; lower-rank does not downgrade.
    id_upgrade = temp_queue.enqueue("ShowC", "EpUpgrade", priority=PRIORITY_BACKLOG, options={"model": "m1"})
    id_keep = temp_queue.enqueue("ShowC", "EpKeep", priority=PRIORITY_MANUAL, options={"model": "m1"})

    # 2. Queued (Run Now) row: preserves status & priority 10, updates options only when provided.
    id_queued_upd = temp_queue.enqueue("ShowC", "EpQueuedUpd", priority=PRIORITY_BACKLOG, options={"model": "old"})
    assert temp_queue.continue_item(id_queued_upd, boost_priority=True)
    id_queued_keep = temp_queue.enqueue("ShowC", "EpQueuedKeep", priority=PRIORITY_BACKLOG, options={"model": "keep"})
    assert temp_queue.continue_item(id_queued_keep, boost_priority=True)

    # 3. Postponed rows: protected from automatic priorities, revived by explicit or force=True.
    id_post_auto = temp_queue.enqueue("ShowC", "EpPostAuto", priority=PRIORITY_SYNC)
    assert temp_queue.postpone_item(id_post_auto)
    id_post_manual = temp_queue.enqueue("ShowC", "EpPostManual", priority=PRIORITY_SYNC)
    assert temp_queue.postpone_item(id_post_manual)
    id_post_force = temp_queue.enqueue("ShowC", "EpPostForce", priority=PRIORITY_SYNC)
    assert temp_queue.postpone_item(id_post_force)

    # 4. Completed row: resets back to pending with new priority and coalesced options.
    id_done = temp_queue.enqueue("ShowC", "EpDone", priority=PRIORITY_HIGH, options={"model": "orig"})
    temp_queue.update_status(id_done, status="completed", attempts=3, error="old err")

    # 5. Running row: untouched.
    id_running = temp_queue.enqueue("ShowC", "EpRunning", priority=PRIORITY_MANUAL)
    temp_queue.update_status(id_running, status="running", attempts=1)

    batch = [
        # COLLATE NOCASE match + pending priority upgrade (BACKLOG -> MANUAL)
        {"project_name": "showc", "episode_name": "epupgrade", "priority": PRIORITY_MANUAL, "options": {"model": "m2"}},
        # COLLATE NOCASE match + pending no-downgrade (MANUAL stays MANUAL) + options coalesce (None keeps m1)
        {"project_name": "SHOWC", "episode_name": "EPKEEP", "priority": PRIORITY_BACKLOG, "options": None},
        # Queued row with new options
        {"project_name": "ShowC", "episode_name": "EpQueuedUpd", "priority": PRIORITY_BACKLOG, "options": {"model": "new"}},
        # Queued row with None options
        {"project_name": "ShowC", "episode_name": "EpQueuedKeep", "priority": PRIORITY_BACKLOG, "options": None},
        # Postponed + automatic priority -> stays postponed
        {"project_name": "ShowC", "episode_name": "EpPostAuto", "priority": PRIORITY_BACKLOG},
        # Postponed + explicit PRIORITY_MANUAL -> revived to pending
        {"project_name": "ShowC", "episode_name": "EpPostManual", "priority": PRIORITY_MANUAL},
        # Postponed + automatic priority with force=True -> revived to pending
        {"project_name": "ShowC", "episode_name": "EpPostForce", "priority": PRIORITY_BACKLOG, "options": {"force": True}},
        # Completed -> reset to pending with PRIORITY_LOW, attempts=0, options coalesced (None keeps orig)
        {"project_name": "ShowC", "episode_name": "EpDone", "priority": PRIORITY_LOW, "options": None},
        # Running -> stays running
        {"project_name": "ShowC", "episode_name": "EpRunning", "priority": PRIORITY_BACKLOG},
        # Intra-batch COLLATE NOCASE duplicate: fresh insert then immediate upgrade in same transaction
        {"project_name": "ShowC", "episode_name": "EpIntra", "priority": PRIORITY_BACKLOG, "options": {"a": 1}},
        {"project_name": "showc", "episode_name": "epintra", "priority": PRIORITY_RUN_NOW, "options": {"a": 2}},
    ]

    commits = []
    conn = temp_queue._get_connection()
    conn.set_trace_callback(lambda sql: commits.append(sql) if sql.strip().upper() == "COMMIT" else None)
    try:
        ids = temp_queue.enqueue_many(batch)
    finally:
        conn.set_trace_callback(None)

    assert len(commits) == 1
    assert ids[0] == id_upgrade
    assert ids[1] == id_keep
    assert ids[2] == id_queued_upd
    assert ids[3] == id_queued_keep
    assert ids[4] == id_post_auto
    assert ids[5] == id_post_manual
    assert ids[6] == id_post_force
    assert ids[7] == id_done
    assert ids[8] == id_running
    assert ids[9] == ids[10]

    # Verify resulting DB rows
    row_up = temp_queue.get_item(id_upgrade)
    assert row_up["priority"] == PRIORITY_MANUAL
    assert json.loads(row_up["options"]) == {"model": "m2"}

    row_keep = temp_queue.get_item(id_keep)
    assert row_keep["priority"] == PRIORITY_MANUAL
    assert json.loads(row_keep["options"]) == {"model": "m1"}

    row_qu = temp_queue.get_item(id_queued_upd)
    assert row_qu["status"] == QUEUE_STATUS_QUEUED
    assert row_qu["priority"] == PRIORITY_RUN_NOW
    assert json.loads(row_qu["options"]) == {"model": "new"}

    row_qk = temp_queue.get_item(id_queued_keep)
    assert row_qk["status"] == QUEUE_STATUS_QUEUED
    assert row_qk["priority"] == PRIORITY_RUN_NOW
    assert json.loads(row_qk["options"]) == {"model": "keep"}

    assert temp_queue.get_item(id_post_auto)["status"] == QUEUE_STATUS_POSTPONED
    assert temp_queue.get_item(id_post_manual)["status"] == QUEUE_STATUS_PENDING
    assert temp_queue.get_item(id_post_manual)["priority"] == PRIORITY_MANUAL
    assert temp_queue.get_item(id_post_force)["status"] == QUEUE_STATUS_PENDING
    assert temp_queue.get_item(id_post_force)["priority"] == PRIORITY_BACKLOG

    row_done = temp_queue.get_item(id_done)
    assert row_done["status"] == QUEUE_STATUS_PENDING
    assert row_done["priority"] == PRIORITY_LOW
    assert row_done["attempts"] == 0
    assert row_done["last_error"] is None
    assert json.loads(row_done["options"]) == {"model": "orig"}

    assert temp_queue.get_item(id_running)["status"] == "running"

    row_intra = temp_queue.get_item(ids[9])
    assert row_intra["priority"] == PRIORITY_RUN_NOW
    assert json.loads(row_intra["options"]) == {"a": 2}


@pytest.mark.parametrize("count", [1, 40, 100])
def test_enqueue_many_sends_one_insert_however_many_items(temp_queue: TranslationQueue, count: int):
    sent = []
    conn = temp_queue._get_connection()
    # A row trigger's run is reported as another copy of the statement that fired it: count each statement once.
    conn.set_trace_callback(lambda sql: sent.append(sql) if not sent or sent[-1] != sql else None)
    try:
        ids = temp_queue.enqueue_many([
            {"project_name": "ShowS", "episode_name": f"S01E{i:03d}", "priority": PRIORITY_BACKLOG} for i in range(count)
        ])
    finally:
        conn.set_trace_callback(None)
    assert len(set(ids)) == count
    assert [s.split()[0] for s in sent] == ["BEGIN", "INSERT", "COMMIT"]


def test_enqueue_many_matches_one_by_one_enqueue_across_chunks(tmp_path: Path):
    """260 items (three INSERTs) with rows already queued in every state and episodes listed twice: the same rows,
    in the same order, as calling enqueue() for each item."""
    batch_queue = TranslationQueue(tmp_path / "batch.db")
    single_queue = TranslationQueue(tmp_path / "single.db")
    statuses = ("pending", "queued", "running", "completed", "failed", "cancelled", "postponed", "paused_daily_limit")
    for q in (batch_queue, single_queue):
        for n, i in enumerate(range(0, 240, 5)):
            item_id = q.enqueue("ShowP", f"Ep{i:03d}", priority=PRIORITY_SYNC, options={"old": i})
            q.update_status(item_id, status=statuses[n % len(statuses)], attempts=2, error="old error")

    priorities = (PRIORITY_BACKLOG, PRIORITY_MANUAL, PRIORITY_HIGH, PRIORITY_LOW, PRIORITY_RUN_NOW)
    options = (None, {"model": "m"}, {"force": True})
    items = [
        {
            "project_name": "showp" if i % 3 else "ShowP",
            "episode_name": f"ep{i:03d}" if i % 2 else f"Ep{i:03d}",
            "priority": priorities[i % len(priorities)],
            "options": options[i % len(options)],
            "lang": "fr" if i % 11 == 0 else "",
        }
        for i in range(250)
    ]
    items += [dict(items[i], priority=PRIORITY_MANUAL, options={"again": i}) for i in range(0, 250, 25)]

    batch_ids = batch_queue.enqueue_many(items)
    single_ids = [single_queue.enqueue(dict(item)) for item in items]
    assert len(batch_ids) == len(items) == 260

    def rows(q: TranslationQueue, ids):
        found = []
        for item_id in ids:
            row = q.get_item(item_id)
            found.append({k: v for k, v in row.items() if k not in ("id", "created_at")})
        return found

    assert rows(batch_queue, batch_ids) == rows(single_queue, single_ids)

    def queue_order(q: TranslationQueue):
        with q._conn() as conn:
            return [tuple(r) for r in conn.execute(
                "SELECT project_name, episode_name, lang FROM translation_queue ORDER BY rowid").fetchall()]

    assert queue_order(batch_queue) == queue_order(single_queue)


def test_enqueue_many_retries_on_busy_lock(temp_queue: TranslationQueue, monkeypatch):
    real_conn = temp_queue._get_connection()
    attempts = {"count": 0}

    class FlakyConnProxy:
        def __init__(self, inner):
            self._inner = inner

        @property
        def in_transaction(self):
            return self._inner.in_transaction

        def execute(self, sql, *args):
            if sql == "BEGIN IMMEDIATE":
                attempts["count"] += 1
                if attempts["count"] == 1:
                    raise sqlite3.OperationalError("database is locked")
            return self._inner.execute(sql, *args)

        def commit(self):
            return self._inner.commit()

        def rollback(self):
            return self._inner.rollback()

    from contextlib import contextmanager

    @contextmanager
    def flaky_conn():
        yield FlakyConnProxy(real_conn)

    monkeypatch.setattr(temp_queue, "_conn", flaky_conn)
    monkeypatch.setattr("utils.translation_queue.time.sleep", lambda _s: None)

    ids = temp_queue.enqueue_many([
        {"project_name": "BusyShow", "episode_name": "S01E01", "priority": PRIORITY_MANUAL},
        {"project_name": "BusyShow", "episode_name": "S01E02", "priority": PRIORITY_MANUAL},
    ])
    assert attempts["count"] == 2
    assert len(ids) == 2
    assert temp_queue.get_item(ids[0]) is not None
    assert temp_queue.get_item(ids[1]) is not None


# ---------------------------------------------------------------------------
# 2. skip_marker directory cache tests
# ---------------------------------------------------------------------------


def test_skip_marker_directory_cache_deduplicates_stats_and_is_call_scoped(tmp_path: Path, monkeypatch):
    season_dir = tmp_path / "MediaRoot" / "MyShow" / "Season 01"
    season_dir.mkdir(parents=True)
    episodes = [str(season_dir / f"MyShow - S01E{i:02d}.mkv") for i in range(1, 25)]

    orig_exists = Path.exists
    exists_calls = []

    def counting_exists(self: Path) -> bool:
        if self.name == skip_marker.MARKER:
            exists_calls.append(str(self.parent))
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", counting_exists)

    cache = {}
    for ep_path in episodes:
        assert skip_marker.is_skipped(ep_path, cache=cache) is False

    # 3 ancestor levels checked once total across all 24 episodes
    assert len(exists_calls) == skip_marker.LEVELS
    assert len(set(exists_calls)) == skip_marker.LEVELS

    # Adding a marker file is immediately visible on a new batch with a fresh cache
    marker_file = season_dir / skip_marker.MARKER
    marker_file.write_text("", encoding="utf-8")

    exists_calls.clear()
    fresh_cache = {}
    for ep_path in episodes:
        assert skip_marker.marked_folder(ep_path, cache=fresh_cache) == str(season_dir)
    assert len(exists_calls) == 1

    # Removing the marker is immediately visible on the next batch
    marker_file.unlink()
    exists_calls.clear()
    next_cache = {}
    assert skip_marker.episode_skipped({"arr_media_path": episodes[0]}, cache=next_cache) is False
    assert len(exists_calls) == skip_marker.LEVELS


# ---------------------------------------------------------------------------
# 3. queue_service.enqueue_translations tests
# ---------------------------------------------------------------------------


def test_enqueue_translations_loads_project_once_applies_rules_and_wakes_once(tmp_path: Path, monkeypatch):
    storage.create_project("HighShow", {"show_name": "HighShow", "translation_priority": "high"})
    storage.create_project("IgnoredShow", {"show_name": "IgnoredShow", "translation_priority": "ignored"})

    proj_reads = []
    orig_load = storage.load_project_metadata

    def spy_load(name: str):
        proj_reads.append(name)
        return orig_load(name)

    wakes = {"worker": 0, "runner": 0}
    monkeypatch.setattr(storage, "load_project_metadata", spy_load)
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: wakes.__setitem__("worker", wakes["worker"] + 1))
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: wakes.__setitem__("runner", wakes["runner"] + 1))

    q = TranslationQueue(tmp_path / "svc_batch.db")
    items = [
        {"project_name": "HighShow", "episode_name": f"S01E{i:02d}", "priority": PRIORITY_BACKLOG}
        for i in range(1, 6)
    ] + [
        {"project_name": "IgnoredShow", "episode_name": "S01E01", "priority": PRIORITY_BACKLOG},
        {"project_name": "IgnoredShow", "episode_name": "S01E02", "priority": PRIORITY_MANUAL},
    ]

    ids = queue_service.enqueue_translations(items, queue=q)
    assert len(ids) == 6  # 5 HighShow + 1 IgnoredShow explicit manual; automatic ignored item skipped
    assert proj_reads.count("HighShow") == 1
    assert proj_reads.count("IgnoredShow") == 1
    assert wakes == {"worker": 1, "runner": 1}

    for item_id in ids[:5]:
        row = q.get_item(item_id)
        assert row["priority"] == PRIORITY_HIGH
        assert json.loads(row["options"])["base_priority"] == PRIORITY_BACKLOG

    row_explicit = q.get_item(ids[5])
    assert row_explicit["project_name"] == "IgnoredShow"
    assert row_explicit["episode_name"] == "S01E02"
    assert row_explicit["priority"] == PRIORITY_MANUAL

    # All-ignored batch triggers 0 wakeups
    wakes["worker"] = 0
    wakes["runner"] = 0
    empty_ids = queue_service.enqueue_translations(
        [{"project_name": "IgnoredShow", "episode_name": "S01E99", "priority": PRIORITY_BACKLOG}],
        queue=q,
    )
    assert empty_ids == []
    assert wakes == {"worker": 0, "runner": 0}


# ---------------------------------------------------------------------------
# 4. enqueue_missing_for_library multi-project regression test
# ---------------------------------------------------------------------------


def test_enqueue_missing_for_library_single_commit_single_index_query_cached_skips_and_single_wakeup(
    tmp_path: Path, monkeypatch
):
    media_root = tmp_path / "media"
    # Create 4 enabled single-language projects (6 episodes each), 1 project with a
    # .omnisub-skip season, and 1 disabled project.
    for p_idx in range(4):
        pname = f"Show{p_idx}"
        storage.create_project(pname, {"show_name": pname, "target_language": "Greek"})
        season_dir = media_root / pname / "Season 01"
        season_dir.mkdir(parents=True)
        for ep_idx in range(1, 7):
            ep_name = f"S01E{ep_idx:02d}"
            storage.save_episode(
                pname,
                ep_name,
                [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}],
                {
                    "translated": False,
                    "arr_has_target": False,
                    "arr_media_path": str(season_dir / f"{pname} - {ep_name}.mkv"),
                },
            )
            storage.save_original_subtitle(pname, ep_name, SAMPLE_SRT, filename=f"{ep_name}.en.srt")

    # Mark Show3/Season 01 with .omnisub-skip
    (media_root / "Show3" / "Season 01" / skip_marker.MARKER).write_text("", encoding="utf-8")

    # Disabled project
    storage.create_project("DisabledShow", {"show_name": "DisabledShow", "target_language": "Greek", "arr_disabled": True})

    # Spy on commits, project.json reads, metadata_index calls, skip marker stats, and wakeups
    q = TranslationQueue()
    conn = q._get_connection()
    commits = []
    conn.set_trace_callback(lambda sql: commits.append(sql) if sql.strip().upper() == "COMMIT" else None)

    proj_reads = []
    orig_load_proj = storage.load_project_metadata
    monkeypatch.setattr(storage, "load_project_metadata", lambda name: proj_reads.append(name) or orig_load_proj(name))

    index_calls = {"is_populated": 0, "list_untranslated": []}
    orig_is_pop = metadata_index.is_populated
    orig_list_untrans = metadata_index.list_untranslated
    monkeypatch.setattr(
        metadata_index,
        "is_populated",
        lambda: index_calls.__setitem__("is_populated", index_calls["is_populated"] + 1) or orig_is_pop(),
    )

    def spy_list_untrans(project=None):
        index_calls["list_untranslated"].append(project)
        return orig_list_untrans(project)

    monkeypatch.setattr(metadata_index, "list_untranslated", spy_list_untrans)

    orig_exists = Path.exists
    skip_stats = []

    def spy_exists(self: Path) -> bool:
        if self.name == skip_marker.MARKER:
            skip_stats.append(str(self.parent))
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", spy_exists)

    wakes = {"worker": 0, "runner": 0}
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: wakes.__setitem__("worker", wakes["worker"] + 1))
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: wakes.__setitem__("runner", wakes["runner"] + 1))

    try:
        results = queue_service.enqueue_missing_for_library(PRIORITY_BACKLOG)
    finally:
        conn.set_trace_callback(None)

    # 3 unskipped enabled projects x 6 episodes = 18 queued items; Show3 skipped; DisabledShow ignored
    assert set(results.keys()) == {"Show0", "Show1", "Show2"}
    assert all(len(ids) == 6 for ids in results.values())

    # 1 SQLite commit for the entire library batch
    assert len(commits) == 1
    # 1 project.json read per project (5 projects total)
    assert len(proj_reads) == 5
    assert len(set(proj_reads)) == 5
    # 1 is_populated() + 1 list_untranslated(None)
    assert index_calls["is_populated"] == 1
    assert index_calls["list_untranslated"] == [None]
    # Directory-cached skip checks: far fewer than 24 * 3 = 72 uncached stats
    # Show0..Show2 each check Season 01 + ShowN + shared media_root (once); Show3 hits marker at Season 01 (1 stat)
    assert len(skip_stats) == len(set(skip_stats))
    assert len(skip_stats) <= 8
    # 1 wakeup pair
    assert wakes == {"worker": 1, "runner": 1}


# ---------------------------------------------------------------------------
# 5. Router tests: batch_translate off-event-loop & /api/queue/enqueue batch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_translate_runs_enqueue_off_event_loop_and_deduplicates(monkeypatch):
    project_name = "BatchOffloadShow"
    storage.create_project(project_name, {"show_name": project_name, "target_language": "Greek"})

    monkeypatch.setattr(pipeline_router, "validate_api_key", lambda: None)

    event_loop_tid = threading.get_ident()
    observed_threads = []
    orig_enqueue_translations = queue_service.enqueue_translations

    def spy_enqueue_translations(items, **kwargs):
        observed_threads.append(threading.get_ident())
        return orig_enqueue_translations(items, **kwargs)

    monkeypatch.setattr(queue_service, "enqueue_translations", spy_enqueue_translations)
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)

    req = BatchTranslateRequest(episode_names=["S01E01", "S01E02", "S01E03"])
    bg1 = BackgroundTasks()
    resp1 = await pipeline_router.batch_translate(project_name, bg1, req)

    assert resp1["job_id"].startswith("batch_translate_")
    assert len(resp1["sub_jobs"]) == 3
    assert resp1["item_ids"] == resp1["sub_jobs"]
    assert len(observed_threads) == 1
    assert observed_threads[0] != event_loop_tid

    # Second identical call deduplicates without enqueueing again
    bg2 = BackgroundTasks()
    resp2 = await pipeline_router.batch_translate(project_name, bg2, req)
    assert resp2["job_id"] == resp1["job_id"]
    assert resp2["item_ids"] == resp1["item_ids"]
    assert len(observed_threads) == 1


@pytest.mark.asyncio
async def test_queue_enqueue_explicit_episodes_uses_batched_enqueue_translations(monkeypatch):
    project_name = "ExplicitBatchShow"
    storage.create_project(project_name, {"show_name": project_name, "target_language": "Greek"})

    wakes = {"worker": 0, "runner": 0}
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: wakes.__setitem__("worker", wakes["worker"] + 1))
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: wakes.__setitem__("runner", wakes["runner"] + 1))

    req = queue_router.EnqueueRequest(project=project_name, episodes=["S01E01", "S01E02", "S01E03", "S01E04"])
    resp = await queue_router.enqueue_episodes(req)

    assert resp["status"] == "success"
    assert resp["enqueued_count"] == 4
    assert len(resp["item_ids"]) == 4
    assert wakes == {"worker": 1, "runner": 1}
