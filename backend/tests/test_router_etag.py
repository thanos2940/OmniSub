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
from utils.jobs_manager import JobStatus, create_job, jobs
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

    def test_etag_from_payload_supports_dotted_exclude_keys_without_mutating(self):
        a = {
            "ts": 100.0,
            "runner": {
                "status": "running",
                "pending": 4,
                "throughput": {"lines_per_min": 42.1, "episodes_per_hour": 6.5, "active_minutes": 1.234},
                "eta_minutes": 15.2,
            },
        }
        b = {
            "ts": 200.0,
            "runner": {
                "status": "running",
                "pending": 4,
                "throughput": {"lines_per_min": 41.8, "episodes_per_hour": 6.42, "active_minutes": 1.312},
                "eta_minutes": 15.5,
            },
        }
        excludes = ("ts", "runner.throughput", "runner.eta_minutes")
        tag_a = etag_from_payload(a, exclude_keys=excludes)
        tag_b = etag_from_payload(b, exclude_keys=excludes)
        assert tag_a == tag_b
        # Original nested dicts remain untouched for HTTP 200 responses.
        assert "ts" in a
        assert a["runner"]["throughput"]["active_minutes"] == 1.234
        assert a["runner"]["eta_minutes"] == 15.2

        # Non-excluded nested field changes still change the ETag.
        c = {**a, "runner": {**a["runner"], "pending": 3}}
        assert etag_from_payload(c, exclude_keys=excludes) != tag_a

        # Missing, None, or non-dict intermediate values do not raise.
        assert etag_from_payload({"ts": 1.0, "runner": None}, exclude_keys=excludes).startswith('W/"')
        assert etag_from_payload({"ts": 1.0}, exclude_keys=excludes).startswith('W/"')
        assert etag_from_payload({"ts": 1.0, "runner": "idle"}, exclude_keys=excludes).startswith('W/"')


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

    def test_busy_runner_throughput_drift_keeps_activity_etag_stable(self, client, monkeypatch):
        from services import agent_runner

        state = {
            "status": "running",
            "running": True,
            "paused": False,
            "message": "Working",
            "lanes": [{"lane": 0, "state": "translating", "progress": 25}],
            "config": {},
            "pending": 5,
            "throughput": {"lines_per_min": 50.0, "episodes_per_hour": 6.0, "active_minutes": 1.001},
            "eta_minutes": 12.0,
        }

        class BusyRunner:
            def info(self, log_since=0, quota=False):
                return {**state, "throughput": dict(state["throughput"])}

        monkeypatch.setattr(agent_runner, "get_runner", lambda: BusyRunner())

        first = client.get("/api/activity?force=true")
        assert first.status_code == 200
        etag = first.headers["etag"]
        assert first.json()["runner"]["throughput"] == state["throughput"]
        assert first.json()["runner"]["eta_minutes"] == 12.0

        # Simulate wall-clock active_minutes/rate/ETA drift while busy.
        state["throughput"] = {"lines_per_min": 49.2, "episodes_per_hour": 5.88, "active_minutes": 1.084}
        state["eta_minutes"] = 12.4
        activity._cache.update(at=0.0, body=None)

        second = client.get("/api/activity?force=true", headers={"If-None-Match": etag})
        assert second.status_code == 304
        assert not second.content

        # Real lane progress change invalidates the ETag and delivers fresh throughput/ETA.
        state["lanes"] = [{"lane": 0, "state": "translating", "progress": 50}]
        activity._cache.update(at=0.0, body=None)

        third = client.get("/api/activity?force=true", headers={"If-None-Match": etag})
        assert third.status_code == 200
        assert third.headers["etag"] != etag
        assert third.json()["runner"]["lanes"][0]["progress"] == 50
        assert third.json()["runner"]["throughput"]["active_minutes"] == 1.084
        assert third.json()["runner"]["eta_minutes"] == 12.4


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

        # The tag covers the database files' timestamps, which may still move once right after the first request
        # (Windows writes them late). A client that keeps polling an unchanged queue must then get its 304.
        for _ in range(3):
            again = client.get(path, headers={"If-None-Match": etag})
            if again.status_code == 304:
                break
            assert again.json()["items"] == first.json()["items"]
            assert again.headers["etag"] != etag
            etag = again.headers["etag"]
        assert again.status_code == 304
        assert not again.content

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

    def test_busy_runner_throughput_drift_returns_304_until_real_state_changes(self, client, monkeypatch):
        from services import agent_runner

        state = {
            "enabled": True,
            "running": True,
            "status": "running",
            "message": "Translating",
            "paused": False,
            "config": {},
            "lanes": [{"lane": 0, "state": "translating", "progress": 10}],
            "log": [{"seq": 1, "text": "started"}],
            "log_seq": 1,
            "quota": None,
            "pending": 3,
            "throughput": {"lines_per_min": 40.0, "episodes_per_hour": 4.5, "active_minutes": 0.501},
            "eta_minutes": 18.0,
        }

        class BusyRunner:
            def info(self, log_since=0, quota=False):
                return {
                    **state,
                    "throughput": dict(state["throughput"]),
                    "log": [e for e in state["log"] if e["seq"] > log_since],
                }

        monkeypatch.setattr(agent_runner, "get_runner", lambda: BusyRunner())

        first = client.get("/api/agent/runner?since=0&quota=false")
        assert first.status_code == 200
        etag = first.headers["etag"]
        assert first.json()["throughput"] == state["throughput"]
        assert first.json()["eta_minutes"] == 18.0

        # Throughput and ETA drift on the next poll must still return 304.
        state["throughput"] = {"lines_per_min": 39.4, "episodes_per_hour": 4.41, "active_minutes": 0.551}
        state["eta_minutes"] = 18.5
        second = client.get("/api/agent/runner?since=0&quota=false", headers={"If-None-Match": etag})
        assert second.status_code == 304
        assert not second.content

        # Real state change (new log entry) returns 200 with a new ETag and latest throughput/ETA.
        state["log"].append({"seq": 2, "text": "chunk 1 done"})
        state["log_seq"] = 2
        third = client.get("/api/agent/runner?since=0&quota=false", headers={"If-None-Match": etag})
        assert third.status_code == 200
        assert third.headers["etag"] != etag
        assert third.json()["log_seq"] == 2
        assert third.json()["throughput"]["active_minutes"] == 0.551
        assert third.json()["eta_minutes"] == 18.5


    def test_quiet_poll_after_a_log_burst_returns_304_and_a_new_line_returns_200(self, client, monkeypatch):
        from services import agent_runner

        lines = [{"seq": 1, "text": "started"}]

        class LoggingRunner:
            def info(self, log_since=0, quota=False):
                return {"running": True, "status": "running", "lanes": [], "log_seq": lines[-1]["seq"],
                        "log": [e for e in lines if e["seq"] > log_since]}

        monkeypatch.setattr(agent_runner, "get_runner", lambda: LoggingRunner())
        since, etag = 0, None
        for seq in range(2, 6):
            lines.append({"seq": seq, "text": f"chunk {seq} done"})
            burst = client.get(f"/api/agent/runner?since={since}", headers={"If-None-Match": etag} if etag else {})
            assert burst.status_code == 200
            assert burst.json()["log"] == [e for e in lines if e["seq"] > since]
            since, etag = burst.json()["log_seq"], burst.headers["etag"]

            quiet = client.get(f"/api/agent/runner?since={since}", headers={"If-None-Match": etag})
            assert quiet.status_code == 304
            assert not quiet.content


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


# ---------------------------------------------------------------------------
# GET /api/system/updates/status and GET /api/system/version
# ---------------------------------------------------------------------------

class TestSystemUpdateStatusEtag:

    @pytest.mark.parametrize("path", ["/api/system/updates/status", "/api/system/version"])
    def test_emits_weak_etag_304_and_updates_on_status_and_config_mutations(self, client, monkeypatch, path):
        import routers.system as system_router
        from services import update_service as us
        from utils import storage

        svc = us.UpdateService()
        cfg = {"auto_update_enabled": False, "auto_update_interval_hours": 6, "update_channel": "main"}
        status_state = {
            "checked": True,
            "checked_at": 9_999_999_999.0,
            "channel": "main",
            "update_available": False,
            "release_mode": "commits",
            "release_status": "up_to_date",
            "latest_release": None,
            "installed_release": {"tag_name": "v1.0.0", "commit_sha": "a" * 40, "installed_at": ""},
            "commits_behind": 0,
            "behind": 0,
            "ahead": 0,
            "commits": [],
            "changelog": [],
            "current_commit": "aaaaaaa",
            "current_commit_full": "a" * 40,
            "current_message": "init",
            "current_date": "2026-10-01",
            "latest_commit": "aaaaaaa",
            "latest_commit_full": "a" * 40,
            "latest_message": "",
            "latest_author": "",
            "latest_date": "",
            "branch": "main",
            "last_checked": "2026-10-01 00:00:00",
        }
        monkeypatch.setattr(system_router, "update_service", svc)
        monkeypatch.setattr(storage, "load_global_config", lambda: dict(cfg))
        monkeypatch.setattr(svc, "cached_status", lambda: dict(status_state))
        monkeypatch.setattr(svc, "get_installed_release", lambda: dict(status_state["installed_release"]))
        monkeypatch.setattr(svc, "schedule_refresh", lambda status=None: False)

        # 1. Initial GET returns 200 with weak ETag and full payload
        first = client.get(path)
        assert first.status_code == 200
        etag1 = first.headers.get("etag")
        assert etag1 and etag1.startswith('W/"')
        body = first.json()
        assert body["update_available"] is False
        assert body["auto_update_enabled"] is False
        assert body["tag_name"] == "v1.0.0"

        # 2. Matching If-None-Match returns 304 with empty body
        second = client.get(path, headers={"If-None-Match": etag1})
        assert second.status_code == 304
        assert not second.content
        assert second.headers.get("etag") == etag1

        # 3. Status mutation produces HTTP 200 with a new ETag
        status_state["update_available"] = True
        status_state["behind"] = 2
        status_state["commits_behind"] = 2
        third = client.get(path, headers={"If-None-Match": etag1})
        assert third.status_code == 200
        etag2 = third.headers.get("etag")
        assert etag2 and etag2 != etag1
        assert third.json()["update_available"] is True

        # 4. Config mutation produces HTTP 200 with a new ETag
        cfg["auto_update_enabled"] = True
        fourth = client.get(path, headers={"If-None-Match": etag2})
        assert fourth.status_code == 200
        etag3 = fourth.headers.get("etag")
        assert etag3 and etag3 != etag2
        assert fourth.json()["auto_update_enabled"] is True

    @pytest.mark.asyncio
    async def test_direct_python_call_without_request_returns_dict(self, monkeypatch):
        import routers.system as system_router
        from services import update_service as us

        svc = us.UpdateService()
        monkeypatch.setattr(system_router, "update_service", svc)
        monkeypatch.setattr(svc, "schedule_refresh", lambda status=None: False)
        result = await system_router.get_version_and_update_status()
        assert isinstance(result, dict)
        assert "update_available" in result
        assert "stale" in result


class TestSystemUpdateStatusSubprocessAndEventLoop:

    @pytest.mark.asyncio
    async def test_steady_state_spawns_zero_git_subprocesses_and_zero_on_event_loop(self, tmp_path, monkeypatch):
        import asyncio
        import subprocess
        import threading
        import routers.system as system_router
        from services import update_service as us
        from utils import storage

        fake_root = tmp_path / "repo"
        git_dir = fake_root / ".git"
        (git_dir / "refs" / "tags").mkdir(parents=True)
        (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (git_dir / "packed-refs").write_text("", encoding="utf-8")

        svc = us.UpdateService()
        svc.RELEASE_VERSION_FILE = tmp_path / "release_version.json"
        svc.CHECK_CACHE_FILE = tmp_path / "update_check.json"

        monkeypatch.setattr(us, "ROOT_DIR", fake_root)
        monkeypatch.setattr(system_router, "update_service", svc)
        monkeypatch.setattr(storage, "load_global_config", lambda: {"update_channel": "auto"})

        loop_thread_id = threading.get_ident()
        git_calls = []

        def fake_run_git(args, timeout=15.0):
            git_calls.append((list(args), threading.get_ident() == loop_thread_id))
            cmd = " ".join(args)
            if cmd == "rev-parse HEAD":
                out = "a" * 40 + "\n"
            elif cmd == "rev-parse --abbrev-ref HEAD":
                out = "main\n"
            elif args[0] == "log":
                out = "Initial commit|Author|2026-10-01\n"
            elif cmd == "tag --list":
                out = ""
            else:
                return subprocess.CompletedProcess(["git"] + args, 1, "", "no tags")
            return subprocess.CompletedProcess(["git"] + args, 0, out, "")

        monkeypatch.setattr(svc, "_run_git", fake_run_git)

        async def noop_check(force=False, release_only=None):
            return svc.cached_status()

        monkeypatch.setattr(svc, "check_for_updates", noop_check)

        # Warmup call (uncached): git runs strictly off the event loop thread.
        first = await system_router.get_version_and_update_status()
        assert first["current_commit_full"] == "a" * 40
        assert len(git_calls) > 0
        assert all(not on_loop for _, on_loop in git_calls)

        if svc._refresh_task is not None:
            await svc._refresh_task
            svc._refresh_task = None

        # Reset _last_attempt so schedule_refresh evaluates is_stale(status) on the event loop.
        svc._last_attempt = 0.0
        git_calls.clear()

        # Steady-state call: 0 git subprocesses total, 0 on event loop.
        second = await system_router.get_version_and_update_status()
        assert second["current_commit_full"] == "a" * 40
        assert git_calls == []

        if svc._refresh_task is not None:
            await svc._refresh_task
            svc._refresh_task = None

    def test_local_metadata_cache_invalidates_on_git_head_and_release_version_changes(self, tmp_path, monkeypatch):
        import os
        import subprocess
        from services import update_service as us
        from utils import storage

        fake_root = tmp_path / "repo"
        git_dir = fake_root / ".git"
        (git_dir / "refs" / "tags").mkdir(parents=True)
        head_file = git_dir / "HEAD"
        head_file.write_text("ref: refs/heads/main\n", encoding="utf-8")
        (git_dir / "packed-refs").write_text("", encoding="utf-8")

        rel_file = tmp_path / "release_version.json"
        svc = us.UpdateService()
        svc.RELEASE_VERSION_FILE = rel_file
        svc.CHECK_CACHE_FILE = tmp_path / "update_check.json"

        monkeypatch.setattr(us, "ROOT_DIR", fake_root)
        monkeypatch.setattr(storage, "load_global_config", lambda: {"update_channel": "auto"})

        current_sha = {"val": "1" * 40}
        calls = []

        def fake_run_git(args, timeout=15.0):
            calls.append(list(args))
            cmd = " ".join(args)
            if cmd == "rev-parse HEAD":
                return subprocess.CompletedProcess(["git"] + args, 0, current_sha["val"] + "\n", "")
            if cmd == "rev-parse --abbrev-ref HEAD":
                return subprocess.CompletedProcess(["git"] + args, 0, "main\n", "")
            if args[0] == "log":
                return subprocess.CompletedProcess(["git"] + args, 0, "msg|auth|2026-10-01\n", "")
            if cmd == "tag --list":
                return subprocess.CompletedProcess(["git"] + args, 0, "", "")
            return subprocess.CompletedProcess(["git"] + args, 1, "", "")

        monkeypatch.setattr(svc, "_run_git", fake_run_git)

        # Initial reads populate cache
        assert svc.get_current_version_info()["commit_hash"] == "1" * 40
        assert svc.get_installed_release()["tag_name"] == "untagged"
        assert svc.resolve_channel() == "main"
        calls.clear()

        # Repeated reads hit cache -> 0 git calls
        assert svc.get_current_version_info()["commit_hash"] == "1" * 40
        assert svc.get_installed_release()["tag_name"] == "untagged"
        assert svc.resolve_channel() == "main"
        assert calls == []

        # Mutating .git/HEAD invalidates cache
        current_sha["val"] = "2" * 40
        head_file.write_text("ref: refs/heads/release\n", encoding="utf-8")
        st = head_file.stat()
        os.utime(head_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        assert svc.get_current_version_info()["commit_hash"] == "2" * 40
        assert len(calls) > 0
        calls.clear()

        # Writing release_version.json invalidates installed_release cache
        rel_file.write_text('{"tag_name": "v2.5.0", "commit_sha": "' + "2" * 40 + '"}', encoding="utf-8")
        assert svc.get_installed_release()["tag_name"] == "v2.5.0"
        assert calls == []  # read from release_version.json without spawning git

        # Modifying release_version.json invalidates cache again
        rel_file.write_text('{"tag_name": "v2.6.0", "commit_sha": "' + "2" * 40 + '"}', encoding="utf-8")
        st_rel = rel_file.stat()
        os.utime(rel_file, ns=(st_rel.st_atime_ns, st_rel.st_mtime_ns + 1_000_000))
        assert svc.get_installed_release()["tag_name"] == "v2.6.0"

        # Explicit clear_local_metadata_cache() forces re-read
        current_sha["val"] = "3" * 40
        svc.clear_local_metadata_cache()
        assert svc.get_current_version_info()["commit_hash"] == "3" * 40
        assert len(calls) > 0


# ---------------------------------------------------------------------------
# Project detail endpoints:
#   - GET /projects/{project_name} and /api/projects/{project_name}
#   - GET /projects/{project_name}/token-summary
#   - GET /projects/{project_name}/episodes
#   - GET /api/projects/{project_name}/universe
# ---------------------------------------------------------------------------

class TestProjectDetailEtag:

    @pytest.mark.parametrize("path", ["/projects/EtagShow", "/api/projects/EtagShow"])
    def test_get_project_etag_304_invalidation_and_aliases(self, client, monkeypatch, path):
        from routers import projects as projects_router
        from services import universe as uv
        from utils import storage

        meta_state = {
            "name": "EtagShow",
            "type": "show",
            "target_language": "English",
            "translation_priority": "normal",
            "glossary": {"terms": []},
        }
        skip_state = {"folder": None}

        monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda name: dict(meta_state) if name == "EtagShow" else None)
        monkeypatch.setattr(projects_router, "_skip_marker_folder", lambda m: skip_state["folder"])
        monkeypatch.setattr(uv, "membership", lambda name: {"universe": None, "is_universe": False, "universe_show_name": None})

        first = client.get(path)
        assert first.status_code == 200
        etag1 = first.headers.get("etag")
        assert etag1 and etag1.startswith('W/"')
        assert first.json()["name"] == "EtagShow"
        assert first.json()["skip_marker_folder"] is None

        second = client.get(path, headers={"If-None-Match": etag1})
        assert second.status_code == 304
        assert not second.content
        assert second.headers.get("etag") == etag1

        stale = client.get(path, headers={"If-None-Match": 'W/"stale-project"'})
        assert stale.status_code == 200
        assert stale.headers.get("etag") == etag1

        # Disk skip-marker change invalidates ETag
        skip_state["folder"] = "/media/shows/EtagShow"
        marker_resp = client.get(path, headers={"If-None-Match": etag1})
        assert marker_resp.status_code == 200
        etag2 = marker_resp.headers.get("etag")
        assert etag2 and etag2 != etag1
        assert marker_resp.json()["skip_marker_folder"] == "/media/shows/EtagShow"

        # Metadata mutation invalidates ETag
        meta_state["translation_priority"] = "high"
        mutated = client.get(path, headers={"If-None-Match": etag2})
        assert mutated.status_code == 200
        assert mutated.headers.get("etag") != etag2
        assert mutated.json()["translation_priority"] == "high"

    def test_get_project_token_summary_etag_304_and_invalidation(self, client, monkeypatch):
        from utils import storage

        meta_state = {
            "name": "EtagShow",
            "target_language": "English",
            "context_guide": "Initial context",
            "glossary": {"terms": [{"original": "A", "translation": "B"}]},
        }
        monkeypatch.setattr(storage, "load_project_metadata", lambda name: dict(meta_state) if name == "EtagShow" else None)

        first = client.get("/projects/EtagShow/token-summary")
        assert first.status_code == 200
        etag1 = first.headers.get("etag")
        assert etag1 and etag1.startswith('W/"')
        assert "total_static_tokens" in first.json()

        second = client.get("/projects/EtagShow/token-summary", headers={"If-None-Match": etag1})
        assert second.status_code == 304
        assert not second.content
        assert second.headers.get("etag") == etag1

        stale = client.get("/projects/EtagShow/token-summary", headers={"If-None-Match": 'W/"stale-tokens"'})
        assert stale.status_code == 200

        meta_state["context_guide"] = "Much longer updated context guide with new details"
        mutated = client.get("/projects/EtagShow/token-summary", headers={"If-None-Match": etag1})
        assert mutated.status_code == 200
        assert mutated.headers.get("etag") != etag1

    def test_list_episodes_etag_304_and_invalidation(self, client, monkeypatch):
        from utils import storage

        episodes_state = [
            {"name": "S01E01", "translated": False, "line_count": 100},
            {"name": "S01E02", "translated": True, "line_count": 120},
        ]
        monkeypatch.setattr(storage, "list_episodes_with_metadata", lambda name: [dict(e) for e in episodes_state])

        first = client.get("/projects/EtagShow/episodes")
        assert first.status_code == 200
        etag1 = first.headers.get("etag")
        assert etag1 and etag1.startswith('W/"')
        assert len(first.json()) == 2

        second = client.get("/projects/EtagShow/episodes", headers={"If-None-Match": etag1})
        assert second.status_code == 304
        assert not second.content
        assert second.headers.get("etag") == etag1

        stale = client.get("/projects/EtagShow/episodes", headers={"If-None-Match": 'W/"stale-episodes"'})
        assert stale.status_code == 200
        assert len(stale.json()) == 2

        episodes_state[0]["translated"] = True
        mutated = client.get("/projects/EtagShow/episodes", headers={"If-None-Match": etag1})
        assert mutated.status_code == 200
        assert mutated.headers.get("etag") != etag1
        assert mutated.json()[0]["translated"] is True

    def test_universe_overview_etag_304_and_invalidation(self, client, monkeypatch):
        from services import universe as uv

        overview_state = {
            "name": "EtagUni",
            "universe": "EtagUni",
            "is_universe": True,
            "members": [{"name": "SpinOff"}],
            "candidates": [],
            "conflicts": [],
        }
        membership_state = {
            "name": "EtagUni",
            "universe": "EtagUni",
            "is_universe": True,
            "universe_show_name": "EtagUni",
        }
        monkeypatch.setattr(uv, "overview", lambda name: dict(overview_state))
        monkeypatch.setattr(uv, "membership", lambda name: dict(membership_state))

        first = client.get("/api/projects/EtagUni/universe")
        assert first.status_code == 200
        etag1 = first.headers.get("etag")
        assert etag1 and etag1.startswith('W/"')
        assert first.json()["members"] == [{"name": "SpinOff"}]

        second = client.get("/api/projects/EtagUni/universe", headers={"If-None-Match": etag1})
        assert second.status_code == 304
        assert not second.content
        assert second.headers.get("etag") == etag1

        # lightweight=true returns a distinct payload & ETag
        light = client.get("/api/projects/EtagUni/universe?lightweight=true", headers={"If-None-Match": etag1})
        assert light.status_code == 200
        light_etag = light.headers.get("etag")
        assert light_etag and light_etag != etag1
        light_304 = client.get("/api/projects/EtagUni/universe?lightweight=true", headers={"If-None-Match": light_etag})
        assert light_304.status_code == 304
        assert not light_304.content

        # Stale ETag refreshes cleanly
        stale = client.get("/api/projects/EtagUni/universe", headers={"If-None-Match": 'W/"stale-uni"'})
        assert stale.status_code == 200

        # Mutation invalidates ETag
        overview_state["members"] = [{"name": "SpinOff"}, {"name": "Sequel"}]
        mutated = client.get("/api/projects/EtagUni/universe", headers={"If-None-Match": etag1})
        assert mutated.status_code == 200
        assert mutated.headers.get("etag") != etag1
        assert len(mutated.json()["members"]) == 2

    @pytest.mark.asyncio
    async def test_direct_python_calls_without_request_return_raw_payloads(self, monkeypatch):
        from routers import episodes as episodes_router
        from routers import projects as projects_router
        from routers import universes as universes_router
        from services import universe as uv
        from utils import storage

        meta = {"name": "DirectShow", "type": "show", "target_language": "English", "glossary": {"terms": []}, "context_guide": ""}
        monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda name: dict(meta))
        monkeypatch.setattr(storage, "load_project_metadata", lambda name: dict(meta))
        monkeypatch.setattr(projects_router, "_skip_marker_folder", lambda m: None)
        monkeypatch.setattr(storage, "list_episodes_with_metadata", lambda name: [{"name": "S01E01"}])
        monkeypatch.setattr(uv, "membership", lambda name: {"universe": None, "is_universe": False, "universe_show_name": None})
        monkeypatch.setattr(uv, "overview", lambda name: {"name": name, "universe": None, "is_universe": False, "members": []})

        proj = await projects_router.get_project("DirectShow")
        assert isinstance(proj, dict) and proj["name"] == "DirectShow"

        tok = await projects_router.get_project_token_summary("DirectShow")
        assert isinstance(tok, dict) and "total_static_tokens" in tok

        eps = await episodes_router.list_episodes("DirectShow")
        assert isinstance(eps, list) and eps == [{"name": "S01E01"}]

        uni = await universes_router.universe_overview("DirectShow")
        assert isinstance(uni, dict) and uni["name"] == "DirectShow"


# ---------------------------------------------------------------------------
# GET /api/library
# ---------------------------------------------------------------------------

class TestLibraryEtag:

    def test_emits_weak_etag_304_stale_and_updates_on_project_and_episode_mutations(
        self, client, tmp_path, monkeypatch
    ):
        from utils import storage

        monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path)
        storage.invalidate_arr_library_cache()

        try:
            # 1. Initial GET returns 200 with weak ETag
            first = client.get("/api/library")
            assert first.status_code == 200
            etag1 = first.headers.get("etag")
            assert etag1 and etag1.startswith('W/"')
            assert first.json()["totals"] == {
                "series": 0,
                "movies": 0,
                "universes": 0,
                "other": 0,
                "ignored": 0,
            }

            # 2. Matching If-None-Match returns 304 with empty body and matching ETag
            second = client.get("/api/library", headers={"If-None-Match": etag1})
            assert second.status_code == 304
            assert not second.content
            assert second.headers.get("etag") == etag1

            # 3. Stale If-None-Match returns 200 with payload and current ETag
            stale = client.get("/api/library", headers={"If-None-Match": 'W/"stale-library"'})
            assert stale.status_code == 200
            assert stale.headers.get("etag") == etag1

            # 4. Creating a project updates the cached ETag and returns 200
            storage.create_project(
                "EtagTestShow",
                {
                    "show_name": "Etag Test Show",
                    "target_language": "Greek",
                    "type": "show",
                    "translation_priority": "normal",
                },
            )
            after_create = client.get("/api/library", headers={"If-None-Match": etag1})
            assert after_create.status_code == 200
            etag2 = after_create.headers.get("etag")
            assert etag2 and etag2 != etag1
            assert len(after_create.json()["other"]) == 1
            assert after_create.json()["other"][0]["episode_count"] == 0

            # Warm 304 with the new ETag
            warm_304 = client.get("/api/library", headers={"If-None-Match": etag2})
            assert warm_304.status_code == 304
            assert not warm_304.content

            # 5. Episode mutation updates counts and changes the ETag
            storage.save_episode(
                "EtagTestShow",
                "S01E01",
                [{"index": 1, "original": "Hello", "translation": "Γεια"}],
                metadata={"status": "completed", "translated_lines": 1, "total_lines": 1},
            )
            after_episode = client.get("/api/library", headers={"If-None-Match": etag2})
            assert after_episode.status_code == 200
            etag3 = after_episode.headers.get("etag")
            assert etag3 and etag3 != etag2
            assert after_episode.json()["other"][0]["episode_count"] == 1

            # 6. Project metadata mutation updates the ETag
            meta = storage.load_project_metadata("EtagTestShow")
            meta["show_name"] = "Etag Test Show Updated"
            storage.save_project_metadata("EtagTestShow", meta)
            after_meta = client.get("/api/library", headers={"If-None-Match": etag3})
            assert after_meta.status_code == 200
            etag4 = after_meta.headers.get("etag")
            assert etag4 and etag4 != etag3
            assert after_meta.json()["other"][0]["show_name"] == "Etag Test Show Updated"

            # 7. Deleting the project updates the ETag again
            storage.delete_project("EtagTestShow")
            after_delete = client.get("/api/library", headers={"If-None-Match": etag4})
            assert after_delete.status_code == 200
            etag5 = after_delete.headers.get("etag")
            assert etag5 and etag5 != etag4
            assert after_delete.json()["other"] == []
        finally:
            storage.invalidate_arr_library_cache()

    @pytest.mark.asyncio
    async def test_direct_python_call_without_request_returns_dict(self, tmp_path, monkeypatch):
        from routers import projects as projects_router
        from utils import storage

        monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path)
        storage.invalidate_arr_library_cache()
        try:
            result = await projects_router.library()
            assert isinstance(result, dict)
            assert set(result) >= {"series", "movies", "universes", "other", "ignored", "totals"}
        finally:
            storage.invalidate_arr_library_cache()


# ---------------------------------------------------------------------------
# GET /api/events and GET /api/events/poll
# ---------------------------------------------------------------------------

class TestEventsPollEtag:

    @pytest.mark.parametrize("path", ["/api/events", "/api/events/poll"])
    def test_emits_weak_etag_304_without_scanning_history_and_invalidates_on_broadcast(
        self, client, monkeypatch, path
    ):
        from utils import event_broadcaster
        from utils.event_broadcaster import EventBroadcaster

        eb = EventBroadcaster()
        eb.broadcast_event("queue_updated", {"reason": "seed"})
        monkeypatch.setattr(event_broadcaster, "broadcaster", eb)

        # 1. Initial GET returns 200 with weak ETag and expected payload
        first = client.get(f"{path}?since=0&limit=50")
        assert first.status_code == 200
        etag1 = first.headers.get("etag")
        assert etag1 == f'W/"events-0-50-{eb.latest_id}"'
        body1 = first.json()
        assert body1["latest_id"] == 1
        assert len(body1["events"]) == 1
        assert body1["events"][0]["type"] == "queue_updated"

        # 2. Matching If-None-Match short-circuits to 304 without scanning _history
        def fail_scan(*args, **kwargs):
            raise AssertionError("_history should not be scanned on HTTP 304")

        with monkeypatch.context() as mp:
            mp.setattr(eb, "get_events", fail_scan)
            mp.setattr(eb, "get_events_snapshot", fail_scan)
            second = client.get(f"{path}?since=0&limit=50", headers={"If-None-Match": etag1})
            assert second.status_code == 304
            assert not second.content
            assert second.headers.get("etag") == etag1

        # 3. Query parameter (since / limit) isolation produces distinct ETags and 200 responses
        diff_since = client.get(f"{path}?since=1&limit=50", headers={"If-None-Match": etag1})
        assert diff_since.status_code == 200
        assert diff_since.headers.get("etag") == f'W/"events-1-50-{eb.latest_id}"'
        assert diff_since.headers.get("etag") != etag1
        assert diff_since.json()["events"] == []

        diff_limit = client.get(f"{path}?since=0&limit=10", headers={"If-None-Match": etag1})
        assert diff_limit.status_code == 200
        assert diff_limit.headers.get("etag") == f'W/"events-0-10-{eb.latest_id}"'
        assert diff_limit.headers.get("etag") != etag1

        # 4. Broadcasting a new event invalidates the previous ETag
        eb.broadcast_event("sync_completed", {"added": 2})
        after_broadcast = client.get(f"{path}?since=0&limit=50", headers={"If-None-Match": etag1})
        assert after_broadcast.status_code == 200
        etag2 = after_broadcast.headers.get("etag")
        assert etag2 == f'W/"events-0-50-{eb.latest_id}"'
        assert etag2 != etag1
        body2 = after_broadcast.json()
        assert body2["latest_id"] == 2
        assert [e["type"] for e in body2["events"]] == ["queue_updated", "sync_completed"]

    @pytest.mark.asyncio
    async def test_direct_python_call_without_request_returns_plain_dict(self, monkeypatch):
        import main as main_module
        from utils import event_broadcaster
        from utils.event_broadcaster import EventBroadcaster

        eb = EventBroadcaster()
        eb.broadcast_event("job_updated", {"id": "j1", "status": "completed"})
        monkeypatch.setattr(event_broadcaster, "broadcaster", eb)

        result = await main_module.poll_events(since=0, limit=50)
        assert isinstance(result, dict)
        assert result["latest_id"] == 1
        assert len(result["events"]) == 1
        assert result["events"][0]["type"] == "job_updated"


# ---------------------------------------------------------------------------
# GET /api/agent/library-audit
# ---------------------------------------------------------------------------

class TestLibraryAuditEtag:

    def test_emits_weak_etag_304_stale_and_disk_reset(self, client):
        import json
        from services import library_audit_job
        from utils import paths

        library_audit_job.wait(30)
        library_audit_job.reset()
        state_file = paths.DATA_DIR / library_audit_job.STATE_FILE
        if state_file.exists():
            state_file.unlink()

        try:
            # 1. Idle GET returns 200 with weak ETag
            first = client.get("/api/agent/library-audit")
            assert first.status_code == 200
            idle_etag = first.headers.get("etag")
            assert idle_etag and idle_etag.startswith('W/"')
            assert first.json()["status"] == "idle"

            # 2. Matching If-None-Match returns 304 with empty body
            second = client.get("/api/agent/library-audit", headers={"If-None-Match": idle_etag})
            assert second.status_code == 304
            assert not second.content
            assert second.headers.get("etag") == idle_etag

            # 3. Stale ETag refreshes cleanly with 200
            stale = client.get("/api/agent/library-audit", headers={"If-None-Match": 'W/"stale-audit"'})
            assert stale.status_code == 200
            assert stale.headers.get("etag") == idle_etag

            # 4. Disk-backed finished state produces a distinct ETag and serves 304 on match
            saved = {
                "status": "done",
                "started_at": "2026-10-01T10:00:00+00:00",
                "finished_at": "2026-10-01T10:01:00+00:00",
                "options": {"repair": False, "requeue": False, "misplaced": True},
                "progress": {"done": 1, "total": 1, "project": "Show"},
                "result": {"success": True, "projects": [], "totals": {"projects": 1}},
                "error": None,
            }
            state_file.write_text(json.dumps(saved), encoding="utf-8")
            disk_resp = client.get("/api/agent/library-audit", headers={"If-None-Match": idle_etag})
            assert disk_resp.status_code == 200
            disk_etag = disk_resp.headers.get("etag")
            assert disk_etag and disk_etag != idle_etag
            assert disk_resp.json()["status"] == "done"

            disk_304 = client.get("/api/agent/library-audit", headers={"If-None-Match": disk_etag})
            assert disk_304.status_code == 304
            assert not disk_304.content
        finally:
            library_audit_job.reset()
            if state_file.exists():
                state_file.unlink()




# ---------------------------------------------------------------------------
# GET /jobs/{id}, /api/queue/{id}/logs and /api/dashboard (#636)
# ---------------------------------------------------------------------------

def _revalidate(client, path, times=9):
    """First GET plus ``times`` conditional repeats, all of which must be an empty 304."""
    first = client.get(path)
    assert first.status_code == 200
    etag = first.headers["etag"]
    assert etag.startswith('W/"')
    for _ in range(times):
        again = client.get(path, headers={"If-None-Match": etag})
        assert again.status_code == 304 and again.content == b"" and again.headers["etag"] == etag
    return first, etag


def _queue_item(**kwargs):
    return TranslationQueue().enqueue(project_name="EtagShow", episode_name="S01E01", priority=PRIORITY_MANUAL,
                                      kind=KIND_TRANSLATION, **kwargs)


class TestJobEtag:

    def test_in_memory_job_304_until_it_changes(self, client):
        jobs["etag-job"] = JobStatus(id="etag-job", status="running", project_name="EtagShow")
        jobs["etag-job"].logs.extend(f"line {i}" for i in range(200))
        first, etag = _revalidate(client, "/jobs/etag-job")
        assert first.json()["id"] == "etag-job" and len(first.json()["logs"]) == 200

        jobs["etag-job"].logs.append("one more")
        changed = client.get("/jobs/etag-job", headers={"If-None-Match": etag})
        assert changed.status_code == 200 and changed.headers["etag"] != etag
        assert changed.json()["logs"][-1] == "one more"

    def test_queue_row_fallback_304_until_the_row_changes(self, client):
        item = _queue_item()
        first, etag = _revalidate(client, f"/jobs/bg_{item}")
        assert first.json()["status"] == "pending"
        TranslationQueue().update_status(item, status="completed", logs=["done"])
        changed = client.get(f"/jobs/bg_{item}", headers={"If-None-Match": etag})
        assert changed.status_code == 200
        assert changed.json()["status"] == "completed" and changed.json()["logs"] == ["done"]

    def test_removed_queue_row_and_unknown_job(self, client):
        first, _ = _revalidate(client, "/jobs/bg_gone", times=1)
        assert first.json()["status"] == "cancelled"
        assert client.get("/jobs/unknown", headers={"If-None-Match": "*"}).status_code == 404

    def test_direct_call_returns_the_job(self):
        from routers.jobs import get_job
        jobs["etag-direct"] = JobStatus(id="etag-direct", status="running", project_name="EtagShow")
        assert get_job("etag-direct") is jobs["etag-direct"]
        assert get_job("bg_gone")["status"] == "cancelled"


class TestQueueLogsEtag:

    @pytest.mark.parametrize("prefix", ["/api/queue", "/queue"])
    def test_304_until_the_log_grows(self, client, prefix):
        item = _queue_item()
        TranslationQueue().update_status(item, logs=["a", "b"])
        first, etag = _revalidate(client, f"{prefix}/{item}/logs")
        assert first.json() == {"logs": ["a", "b"]}
        TranslationQueue().update_status(item, logs=["a", "b", "c"])
        changed = client.get(f"{prefix}/{item}/logs", headers={"If-None-Match": etag})
        assert changed.status_code == 200 and changed.json() == {"logs": ["a", "b", "c"]}

    def test_direct_call_returns_a_dict(self):
        from routers.queue import get_queue_item_logs
        assert get_queue_item_logs("nope") == {"logs": []}


class TestDashboardEtag:

    @pytest.fixture(autouse=True)
    def fresh_cache(self):
        from routers import dashboard
        dashboard._dashboard_cache.update(ts=0.0, data=None, etag=None)
        yield
        dashboard._dashboard_cache.update(ts=0.0, data=None, etag=None)

    def test_304_from_the_cache_without_hashing_again(self, client, monkeypatch):
        from routers import dashboard
        builds, hashes = [], []
        monkeypatch.setattr(dashboard, "_build_dashboard", lambda: builds.append(1) or {"n": 1})
        real = dashboard.etag_from_payload
        monkeypatch.setattr(dashboard, "etag_from_payload", lambda payload: hashes.append(1) or real(payload))
        first, _ = _revalidate(client, "/api/dashboard")
        assert first.json() == {"n": 1}
        assert len(builds) == 1 and len(hashes) == 1

    def test_recomputed_after_the_ttl(self, client, monkeypatch):
        from routers import dashboard
        value = {"n": 1}
        monkeypatch.setattr(dashboard, "_build_dashboard", lambda: dict(value))
        _, etag = _revalidate(client, "/api/dashboard", times=1)

        dashboard._dashboard_cache["ts"] = 0.0   # the TTL ran out, nothing changed
        assert client.get("/api/dashboard", headers={"If-None-Match": etag}).status_code == 304

        value["n"] = 2
        dashboard._dashboard_cache["ts"] = 0.0
        changed = client.get("/api/dashboard", headers={"If-None-Match": etag})
        assert changed.status_code == 200 and changed.json() == {"n": 2} and changed.headers["etag"] != etag

    @pytest.mark.asyncio
    async def test_direct_call_returns_the_payload(self, monkeypatch):
        from routers import dashboard
        monkeypatch.setattr(dashboard, "_build_dashboard", lambda: {"n": 1})
        assert await dashboard.get_dashboard() == {"n": 1}
        assert await dashboard.get_dashboard() == {"n": 1}
