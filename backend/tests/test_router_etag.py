"""
Tests for shared weak ETag utilities (backend/utils/http_etag.py) and
conditional GET / HTTP 304 handling across the four high-traffic polled routers:
  - GET /api/activity
  - GET /api/queue (and /queue alias)
  - GET /api/agent/runner
  - GET /projects/review-queue/count
"""
import pytest
from fastapi.testclient import TestClient

from main import app
from routers import activity
from utils import metadata_index
from utils.http_etag import conditional_json_response, etag_from_payload, etag_matches, make_weak_etag
from utils.jobs_manager import create_job, jobs
from utils.translation_queue import KIND_TRANSLATION, PRIORITY_MANUAL, TranslationQueue


@pytest.fixture(autouse=True)
def clean_state():
    jobs.clear()
    activity._cache.update(at=0.0, body=None)

    def wipe_queue():
        with TranslationQueue()._conn() as conn:
            conn.execute("DELETE FROM translation_queue")
            conn.commit()

    wipe_queue()
    yield
    wipe_queue()
    jobs.clear()
    activity._cache.update(at=0.0, body=None)


@pytest.fixture
def client():
    return TestClient(app)


# ---------------------------------------------------------------------------
# Unit tests for backend/utils/http_etag.py
# ---------------------------------------------------------------------------

class TestHttpEtagUtils:

    def test_make_weak_etag(self):
        assert make_weak_etag("count-7") == 'W/"count-7"'

    def test_etag_from_payload_is_deterministic_and_excludes_keys(self):
        a = {"ts": 100.0, "jobs": [], "summary": {"pending": 0, "running": 0}}
        b = {"summary": {"running": 0, "pending": 0}, "jobs": [], "ts": 999.9}
        tag_a = etag_from_payload(a, exclude_keys=("ts",))
        tag_b = etag_from_payload(b, exclude_keys=("ts",))
        assert tag_a.startswith('W/"') and tag_a.endswith('"')
        assert tag_a == tag_b

        c = {**a, "jobs": [{"id": "j1"}]}
        assert etag_from_payload(c, exclude_keys=("ts",)) != tag_a

    def test_etag_matches_supports_weak_strong_lists_and_wildcard(self):
        tag = 'W/"abc123"'
        assert etag_matches('W/"abc123"', tag) is True
        assert etag_matches('"abc123"', tag) is True
        assert etag_matches('W/"other", W/"abc123", "third"', tag) is True
        assert etag_matches("*", tag) is True
        assert etag_matches('W/"different"', tag) is False
        assert etag_matches("", tag) is False
        assert etag_matches(None, tag) is False

    def test_conditional_json_response_returns_payload_when_request_is_none(self):
        payload = {"count": 3, "items": []}
        assert conditional_json_response(None, payload) is payload


# ---------------------------------------------------------------------------
# GET /api/activity
# ---------------------------------------------------------------------------

class TestActivityEtag:

    def test_first_get_returns_weak_etag_and_preserves_ts(self, client):
        resp = client.get("/api/activity")
        assert resp.status_code == 200
        etag = resp.headers.get("etag")
        assert etag and etag.startswith('W/"')
        body = resp.json()
        assert "ts" in body
        assert set(body) >= {"ts", "jobs", "queue", "runner", "worker", "summary", "by_project", "translation_engine", "engines"}

    def test_matching_etag_returns_304_even_after_cache_expiry(self, client):
        first = client.get("/api/activity")
        etag = first.headers["etag"]

        # Simulate cache expiry and force recompute (new volatile ts, same semantic state).
        activity._cache.update(at=0.0, body=None)
        second = client.get("/api/activity?force=true", headers={"If-None-Match": etag})
        assert second.status_code == 304
        assert not second.content

    def test_stale_etag_returns_fresh_200(self, client):
        resp = client.get("/api/activity", headers={"If-None-Match": 'W/"stale-activity"'})
        assert resp.status_code == 200
        assert "ts" in resp.json()
        assert resp.headers.get("etag")

    def test_etag_changes_after_state_mutation(self, client):
        first = client.get("/api/activity")
        etag = first.headers["etag"]

        create_job("create_context", "Etag Show")
        activity._cache.update(at=0.0, body=None)

        second = client.get("/api/activity?force=true", headers={"If-None-Match": etag})
        assert second.status_code == 200
        assert second.headers["etag"] != etag
        assert len(second.json()["jobs"]) == 1


# ---------------------------------------------------------------------------
# GET /api/queue and GET /queue
# ---------------------------------------------------------------------------

class TestQueueEtag:

    @pytest.mark.parametrize("path", ["/api/queue", "/queue"])
    def test_first_get_and_304_on_both_aliases(self, client, path):
        first = client.get(path)
        assert first.status_code == 200
        etag = first.headers.get("etag")
        assert etag and etag.startswith('W/"')

        second = client.get(path, headers={"If-None-Match": etag})
        assert second.status_code == 304
        assert not second.content

    def test_refilling_rate_limiter_keeps_etag_stable(self, client, monkeypatch):
        """Token refill and backoff countdowns between two polls must not change the ETag."""
        from routers import queue as queue_router

        ticks = iter(range(1000))

        def refilling_stats():
            n = next(ticks)
            return {"gemini-2.5-flash": {
                "daily_count": 3, "daily_limit": 1500, "daily_exhausted": False, "next_probe_in": None,
                "tokens_available": 12.1 + n * 0.01, "is_backing_off": True, "backoff_remaining": 4.9 - n * 0.1,
            }}

        monkeypatch.setattr(queue_router.per_model_rate_limiter, "get_all_stats", refilling_stats)
        first = client.get("/api/queue")
        etag = first.headers["etag"]
        second = client.get("/api/queue", headers={"If-None-Match": etag})
        third = client.get("/api/queue", headers={"If-None-Match": etag})
        assert 304 in (second.status_code, third.status_code)

    def test_stale_etag_returns_200(self, client):
        resp = client.get("/api/queue", headers={"If-None-Match": 'W/"stale-queue"'})
        assert resp.status_code == 200
        assert "items" in resp.json()

    def test_etag_changes_after_queue_mutation(self, client):
        first = client.get("/api/queue")
        etag = first.headers["etag"]

        q = TranslationQueue()
        q.enqueue(project_name="Queue Etag Show", episode_name="S01E01", priority=PRIORITY_MANUAL, kind=KIND_TRANSLATION)

        second = client.get("/api/queue", headers={"If-None-Match": etag})
        assert second.status_code == 200
        assert second.headers["etag"] != etag
        assert len(second.json()["items"]) == 1


# ---------------------------------------------------------------------------
# GET /api/agent/runner
# ---------------------------------------------------------------------------

class TestAgentRunnerEtag:

    def test_first_get_and_304_with_since_and_quota(self, client, monkeypatch):
        from services import agent_runner

        state = {
            "enabled": True,
            "running": False,
            "status": "stopped",
            "message": "",
            "paused": False,
            "config": {},
            "lanes": [],
            "log": [{"seq": 1, "text": "boot"}],
            "log_seq": 1,
            "quota": None,
        }

        class FakeRunner:
            def info(self, log_since=0, quota=False):
                return {
                    **state,
                    "log": [e for e in state["log"] if e["seq"] > log_since],
                    "quota": [{"name": "pro"}] if quota else state["quota"],
                }

        monkeypatch.setattr(agent_runner, "get_runner", lambda: FakeRunner())

        first = client.get("/api/agent/runner?since=0&quota=false")
        assert first.status_code == 200
        etag = first.headers.get("etag")
        assert etag and etag.startswith('W/"')

        second = client.get("/api/agent/runner?since=0&quota=false", headers={"If-None-Match": etag})
        assert second.status_code == 304
        assert not second.content

        # Different query parameter (quota=true) changes payload and ETag.
        quota_resp = client.get("/api/agent/runner?since=0&quota=true", headers={"If-None-Match": etag})
        assert quota_resp.status_code == 200
        assert quota_resp.headers["etag"] != etag
        assert quota_resp.json()["quota"] == [{"name": "pro"}]

        # Stale ETag refreshes cleanly.
        stale = client.get("/api/agent/runner?since=0&quota=false", headers={"If-None-Match": 'W/"stale-runner"'})
        assert stale.status_code == 200

        # Mutating runner log changes ETag and returns 200.
        state["log"].append({"seq": 2, "text": "translated line 1"})
        state["log_seq"] = 2
        updated = client.get("/api/agent/runner?since=0&quota=false", headers={"If-None-Match": etag})
        assert updated.status_code == 200
        assert updated.headers["etag"] != etag
        assert updated.json()["log_seq"] == 2


# ---------------------------------------------------------------------------
# GET /projects/review-queue/count
# ---------------------------------------------------------------------------

class TestReviewCountEtag:

    def test_emits_count_etag_304_stale_and_mutation(self, client, monkeypatch):
        current = {"count": 4}
        monkeypatch.setattr(metadata_index, "count_review", lambda project=None: current["count"])

        first = client.get("/projects/review-queue/count")
        assert first.status_code == 200
        assert first.json() == {"count": 4}
        assert first.headers.get("etag") == 'W/"count-4"'

        second = client.get("/projects/review-queue/count", headers={"If-None-Match": 'W/"count-4"'})
        assert second.status_code == 304
        assert not second.content

        # Comma-separated If-None-Match also matches.
        multi = client.get(
            "/projects/review-queue/count",
            headers={"If-None-Match": 'W/"count-1", W/"count-4"'},
        )
        assert multi.status_code == 304
        assert not multi.content

        # Stale ETag returns 200.
        stale = client.get("/projects/review-queue/count", headers={"If-None-Match": 'W/"count-0"'})
        assert stale.status_code == 200
        assert stale.json() == {"count": 4}

        # State mutation updates ETag and returns 200.
        current["count"] = 5
        mutated = client.get("/projects/review-queue/count", headers={"If-None-Match": 'W/"count-4"'})
        assert mutated.status_code == 200
        assert mutated.json() == {"count": 5}
        assert mutated.headers.get("etag") == 'W/"count-5"'
