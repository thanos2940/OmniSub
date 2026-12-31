"""TranslationQueue.update_status tells the UI when a finished translation changed the lines to review
(the top bar's Review badge listens to ``review_updated``, not to every ``queue_updated``)."""
import pytest

from utils import event_broadcaster
from utils.translation_queue import TranslationQueue


@pytest.fixture
def queue(tmp_path):
    return TranslationQueue(db_path=tmp_path / "queue.db")


@pytest.fixture
def item_id(queue):
    return queue.enqueue("Show", "S01E01")


@pytest.fixture
def review_events(monkeypatch, item_id):
    sent = []

    def record(event_type, data=None):
        if event_type == "review_updated":
            sent.append(data)
        return {}

    monkeypatch.setattr(event_broadcaster, "broadcast_event", record)
    return sent


@pytest.mark.parametrize("count", [4, 0])
def test_completion_with_a_review_count_sends_one_event(queue, item_id, review_events, count):
    queue.update_status(item_id, status="completed", review_count=count)
    assert review_events == [{"reason": "translation_completed", "queue_id": item_id, "review_count": count}]


@pytest.mark.parametrize("status", ["running", "pending", "failed", "cancelled"])
def test_other_statuses_stay_silent(queue, item_id, review_events, status):
    queue.update_status(item_id, status=status, review_count=2)
    assert review_events == []


def test_completion_without_a_review_count_stays_silent(queue, item_id, review_events):
    queue.update_status(item_id, status="completed")
    assert review_events == []


def test_a_failing_broadcast_never_fails_the_status_write(queue, item_id, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("no loop")

    monkeypatch.setattr(event_broadcaster, "broadcast_event", broken)
    queue.update_status(item_id, status="completed", review_count=1)
    row = queue.get_item(item_id)
    assert row["status"] == "completed" and row["review_count"] == 1
