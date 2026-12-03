"""Queue concurrency guards: Continue/Run Now never re-queues a running item, duplicate
enqueues respect queued/postponed/running rows, and sync prune spares episodes with work
in flight."""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from utils import storage
from utils.translation_queue import (
    TranslationQueue,
    KIND_TRANSLATION,
    PRIORITY_MANUAL,
    PRIORITY_SYNC,
    PRIORITY_BACKLOG,
    PRIORITY_RUN_NOW,
)
from integrations.media_sync_engine import MediaSyncEngine, SyncResult


@pytest.fixture
def q(tmp_path, monkeypatch):
    db_file = tmp_path / "queue.db"
    monkeypatch.setattr("utils.paths.DB_FILE", db_file)
    monkeypatch.setattr("utils.translation_queue.DB_FILE", db_file)
    return TranslationQueue(db_file)


# --- Task 1: continue_item ---------------------------------------------------------

def test_continue_does_not_requeue_running_item(q):
    item_id = q.enqueue("Show", "S01E01", priority=PRIORITY_MANUAL)
    claimed = q.claim_next()
    assert claimed and claimed["id"] == item_id

    assert q.continue_item(item_id, boost_priority=True) is False
    row = q.get_item(item_id)
    assert row["status"] == "running"
    assert row["priority"] == PRIORITY_MANUAL
    assert q.claim_next() is None


def test_continue_does_not_touch_completed_item(q):
    item_id = q.enqueue("Show", "S01E01")
    q.update_status(item_id, status="completed")
    assert q.continue_item(item_id) is False
    assert q.get_item(item_id)["status"] == "completed"


@pytest.mark.parametrize("status", ["pending", "queued", "postponed", "failed", "paused_daily_limit", "cancelled"])
def test_continue_moves_waiting_or_unsuccessful_items(q, status):
    item_id = q.enqueue("Show", "S01E01", priority=PRIORITY_BACKLOG)
    q.update_status(item_id, status=status)
    assert q.continue_item(item_id, boost_priority=True) is True
    row = q.get_item(item_id)
    assert row["status"] == "queued" and row["priority"] == PRIORITY_RUN_NOW


def test_continue_router_answers_409_for_running_and_404_for_unknown(q, monkeypatch):
    import services.queue_service as queue_service
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)
    monkeypatch.setattr(queue_service, "get_queue", lambda: q)
    from routers.queue import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    item_id = q.enqueue("Show", "S01E01")
    q.claim_next()
    res = client.post(f"/api/queue/{item_id}/continue")
    assert res.status_code == 409
    assert res.json()["detail"] == "This item is already running"

    assert client.post("/api/queue/no-such-id/continue").status_code == 404

    other = q.enqueue("Show", "S01E02")
    q.postpone_item(other)
    res = client.post(f"/api/queue/{other}/continue")
    assert res.status_code == 200 and res.json()["status"] == "success"


# --- Task 2: duplicate enqueue -------------------------------------------------------

def test_duplicate_enqueue_keeps_run_now_row_and_merges_options(q):
    item_id = q.enqueue("Show", "S01E01", priority=PRIORITY_BACKLOG)
    assert q.continue_item(item_id, boost_priority=True)

    again = q.enqueue("Show", "S01E01", priority=PRIORITY_SYNC, options={"mode": "full"})
    assert again == item_id
    row = q.get_item(item_id)
    assert row["status"] == "queued"
    assert row["priority"] == PRIORITY_RUN_NOW
    assert json.loads(row["options"]) == {"mode": "full"}

    # Still ordered first.
    q.enqueue("Show", "S01E02", priority=PRIORITY_MANUAL)
    assert q.claim_next()["id"] == item_id


def test_duplicate_automatic_enqueue_leaves_postponed_row(q):
    item_id = q.enqueue("Show", "S01E01", priority=PRIORITY_MANUAL)
    q.postpone_item(item_id)
    for prio in (PRIORITY_SYNC, PRIORITY_BACKLOG):
        q.enqueue("Show", "S01E01", priority=prio)
        assert q.get_item(item_id)["status"] == "postponed"
    assert q.claim_next() is None


def test_duplicate_explicit_enqueue_revives_postponed_row(q):
    item_id = q.enqueue("Show", "S01E01", priority=PRIORITY_BACKLOG)
    q.postpone_item(item_id)
    q.enqueue("Show", "S01E01", priority=PRIORITY_MANUAL)
    row = q.get_item(item_id)
    assert row["status"] == "pending" and row["priority"] == PRIORITY_MANUAL


def test_duplicate_enqueue_leaves_running_row(q):
    item_id = q.enqueue("Show", "S01E01", priority=PRIORITY_MANUAL)
    q.claim_next()
    q.enqueue("Show", "S01E01", priority=PRIORITY_MANUAL, options={"force": True})
    row = q.get_item(item_id)
    assert row["status"] == "running"
    assert row["options"] is None
    assert q.claim_next() is None


# --- Task 3: prune spares episodes with work in flight -------------------------------

def _rows():
    return [{"index": 1, "original": "Hello", "translated": "", "translations": {}}]


@pytest.fixture
def proj(tmp_path, monkeypatch, q):
    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    storage.PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    storage.create_project("Show", {"show_name": "Show", "target_language": "Greek"})
    return "Show"


def test_has_active_row(q):
    assert not q.has_active_row("Show", "S01E01")
    item_id = q.enqueue("Show", "S01E01")
    assert q.has_active_row("show", "s01e01")  # case-insensitive
    q.update_status(item_id, status="completed")
    assert not q.has_active_row("Show", "S01E01")


def test_prune_skips_episode_with_running_row(proj, q):
    storage.save_episode(proj, "S01E01", _rows(), {"arr_source": True})
    storage.save_episode(proj, "S01E02", _rows(), {"arr_source": True})
    storage.save_episode(proj, "S01E03", _rows(), {"arr_source": True})
    q.enqueue(proj, "S01E02")
    q.claim_next()
    assert q.find_item(proj, "S01E02")["status"] == "running"

    eng = MediaSyncEngine.__new__(MediaSyncEngine)
    removed = eng._prune_removed_episodes(proj, {"S01E01"}, SyncResult())

    assert removed == 1
    eps = storage.list_episodes(proj)
    assert "S01E02" in eps          # running work: left for the next sync
    assert "S01E03" not in eps      # nothing queued: pruned as before
    assert storage.load_episode_metadata(proj, "S01E02")["arr_source"] is True
