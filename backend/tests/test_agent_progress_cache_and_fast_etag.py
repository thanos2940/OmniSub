"""
Regression tests for:
- Stat-keyed, bounded, thread-safe progress caching in AgentTaskService._progress()
- Optional progress skipping for runner-owned tasks in /api/activity, /api/queue, and ClaimsMixin._runner_tasks()
- Fast weak-ETag 304 short-circuiting and invalidation on GET /api/queue during active agent translations
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading

import pytest
from fastapi.testclient import TestClient

from main import app
from routers import activity as activity_router
from routers import queue as queue_router
from services import agent_runner
from services import agent_workspace as aw
from services.agent_task_service import AgentTaskService, agent_task_service
from services.runner.claims import ClaimsMixin
from utils.jobs_manager import jobs
from utils.storage_modules import episode_store
from utils.translation_queue import KIND_TRANSLATION, PRIORITY_MANUAL, TranslationQueue


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    db = tmp_path / "queue_agent_cache.db"
    tasks_dir = tmp_path / "agent_tasks"
    tasks_dir.mkdir()

    monkeypatch.setattr("utils.translation_queue.DB_FILE", db)
    monkeypatch.setattr(agent_task_service, "tasks_dir", tasks_dir)
    monkeypatch.setattr(agent_task_service, "_candidate_dirs", lambda: [tasks_dir.resolve()])
    with agent_task_service._progress_cache_lock:
        agent_task_service._progress_cache.clear()
    with queue_router._completed_keys_lock:
        queue_router._completed_keys_by_scope.clear()
    jobs.clear()
    with episode_store._episode_metadata_cache_lock:
        episode_store._episode_metadata_cache.clear()
    # Prevent housekeeping from releasing claims during tests
    monkeypatch.setattr(queue_router, "_last_queue_reconcile_at", 1e18)

    q = TranslationQueue(db_path=db)
    yield q, tasks_dir

    with agent_task_service._progress_cache_lock:
        agent_task_service._progress_cache.clear()
    with queue_router._completed_keys_lock:
        queue_router._completed_keys_by_scope.clear()
    jobs.clear()


def _create_workspace(
    queue: TranslationQueue,
    tasks_dir: Path,
    *,
    task_id: str,
    project: str = "CacheShow",
    episode: str = "S01E01",
    total_units: int = 10,
    done_units: int = 3,
    runner: bool = False,
    target_language: str = "Greek",
    target_code: str = "el",
):
    item_id = queue.enqueue(
        project,
        episode,
        PRIORITY_MANUAL,
        {"engine": "agent", "agent_task_id": task_id},
        kind=KIND_TRANSLATION,
    )
    queue.update_status(item_id, status="running")
    folder = tasks_dir / task_id
    folder.mkdir(parents=True, exist_ok=True)
    manifest = {
        "task_id": task_id,
        "queue_id": item_id,
        "project_name": project,
        "episode_name": episode,
        "target_language": target_language,
        "target_code": target_code,
        "runner": runner,
    }
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    units = [
        {
            "id": i,
            "kind": "dialogue",
            "text": f"English line {i}",
            "cues": [i],
            "start_ms": i * 1000,
            "end_ms": i * 1000 + 800,
            "speaker": "",
        }
        for i in range(1, total_units + 1)
    ]
    (folder / aw.PLAN_FILE).write_text(json.dumps({"version": 2, "units": units}), encoding="utf-8")
    work_lines = [
        f"{i}| Ελληνική γραμμή {i}" if i <= done_units else f"{i}| English line {i}"
        for i in range(1, total_units + 1)
    ]
    (folder / aw.WORK_FILE).write_text("\n".join(work_lines), encoding="utf-8")
    return item_id, folder


def _bump_mtime(path: Path, delta_ns: int = 2_000_000_000):
    st = path.stat()
    new_ns = st.st_mtime_ns + delta_ns
    os.utime(path, ns=(new_ns, new_ns))


class TestProgressStatCache:
    def test_list_active_tasks_parses_only_once_when_unchanged(self, isolated_env, monkeypatch):
        q, tasks_dir = isolated_env
        _create_workspace(q, tasks_dir, task_id="task_once", total_units=12, done_units=4)

        parse_calls = 0
        orig_parse = aw.parse_work_file

        def spy_parse(text):
            nonlocal parse_calls
            parse_calls += 1
            return orig_parse(text)

        monkeypatch.setattr(aw, "parse_work_file", spy_parse)

        first = agent_task_service.list_active_tasks()
        assert len(first) == 1
        assert first[0]["units"] == 12
        assert first[0]["units_done"] == 4
        assert parse_calls == 1

        # Mutate returned dict to ensure cache returns an isolated copy
        first[0]["units_done"] = 999

        second = agent_task_service.list_active_tasks()
        assert len(second) == 1
        assert second[0]["units"] == 12
        assert second[0]["units_done"] == 4
        assert parse_calls == 1

    def test_cache_invalidates_on_work_plan_and_manifest_changes(self, isolated_env, monkeypatch):
        q, tasks_dir = isolated_env
        _, folder = _create_workspace(q, tasks_dir, task_id="task_inv", total_units=6, done_units=2)

        parse_calls = 0
        orig_parse = aw.parse_work_file

        def spy_parse(text):
            nonlocal parse_calls
            parse_calls += 1
            return orig_parse(text)

        monkeypatch.setattr(aw, "parse_work_file", spy_parse)

        r1 = agent_task_service.list_active_tasks()[0]
        assert (r1["units"], r1["units_done"]) == (6, 2)
        assert parse_calls == 1

        # 1. Modify translation.txt
        work_path = folder / aw.WORK_FILE
        lines = [f"{i}| Ελληνική γραμμή {i}" if i <= 5 else f"{i}| English line {i}" for i in range(1, 7)]
        work_path.write_text("\n".join(lines), encoding="utf-8")
        _bump_mtime(work_path)

        r2 = agent_task_service.list_active_tasks()[0]
        assert (r2["units"], r2["units_done"]) == (6, 5)
        assert r2["last_activity"] != r1["last_activity"]
        assert parse_calls == 2

        # 2. Modify plan.json (add 2 more units)
        plan_path = folder / aw.PLAN_FILE
        units = [
            {
                "id": i,
                "kind": "dialogue",
                "text": f"English line {i}",
                "cues": [i],
                "start_ms": i * 1000,
                "end_ms": i * 1000 + 800,
                "speaker": "",
            }
            for i in range(1, 9)
        ]
        plan_path.write_text(json.dumps({"version": 2, "units": units}), encoding="utf-8")
        _bump_mtime(plan_path)

        r3 = agent_task_service.list_active_tasks()[0]
        assert (r3["units"], r3["units_done"]) == (8, 5)
        assert parse_calls == 3

        # 3. Modify manifest.json (touch mtime + change metadata)
        manifest_path = folder / "manifest.json"
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
        m["updated"] = True
        manifest_path.write_text(json.dumps(m), encoding="utf-8")
        _bump_mtime(manifest_path)

        r4 = agent_task_service.list_active_tasks()[0]
        assert (r4["units"], r4["units_done"]) == (8, 5)
        assert parse_calls == 4

    def test_cache_prunes_inactive_and_bounds_size(self, isolated_env, tmp_path):
        q, tasks_dir = isolated_env
        item_id, folder = _create_workspace(q, tasks_dir, task_id="task_prune", total_units=4, done_units=1)

        agent_task_service.list_active_tasks()
        assert str(folder.resolve()) in agent_task_service._progress_cache

        # Completing the item removes it from active tasks and prunes its cache entry
        q.update_status(item_id, status="completed")
        assert agent_task_service.list_active_tasks() == []
        assert len(agent_task_service._progress_cache) == 0

        # Verify bounded size on a dedicated service instance
        svc = AgentTaskService(tasks_dir=tmp_path / "bounded")
        svc._PROGRESS_CACHE_MAX_ENTRIES = 3
        for idx in range(5):
            f = svc.tasks_dir / f"w_{idx}"
            f.mkdir()
            (f / "manifest.json").write_text(json.dumps({"target_code": "el"}), encoding="utf-8")
            (f / aw.PLAN_FILE).write_text(
                json.dumps({"version": 2, "units": [{"id": 1, "kind": "dialogue", "text": "Hi", "cues": [1]}]}),
                encoding="utf-8",
            )
            (f / aw.WORK_FILE).write_text("1| Γεια", encoding="utf-8")
            svc._progress(f)
        assert len(svc._progress_cache) == 3


class TestRunnerLaneSkipAndClaims:
    def test_activity_and_queue_skip_progress_for_runner_lanes(self, isolated_env, monkeypatch):
        q, tasks_dir = isolated_env
        item_id, folder = _create_workspace(
            q, tasks_dir, task_id="task_lane", total_units=20, done_units=2, runner=True
        )
        expected_last_activity = datetime.fromtimestamp(
            (folder / aw.WORK_FILE).stat().st_mtime, timezone.utc
        ).isoformat()

        progress_calls = []
        orig_progress = agent_task_service._progress

        def spy_progress(f):
            progress_calls.append(f)
            return orig_progress(f)

        monkeypatch.setattr(agent_task_service, "_progress", spy_progress)

        runner = type(
            "FakeRunner",
            (),
            {
                "lock": threading.Lock(),
                "lanes": {
                    0: {
                        "lane": 0,
                        "task": "task_lane",
                        "state": "translating 14 line(s)",
                        "model": "claude",
                        "units_done": 14,
                        "units_total": 20,
                    }
                },
            },
        )()
        monkeypatch.setattr(agent_runner, "current_runner", lambda: runner)

        # 1. activity._queue_part skips _progress and reports lane counts
        runner_info = {"running": True, "lanes": list(runner.lanes.values()), "preparing": []}
        act_rows = activity_router._queue_part(runner_info, worker_alive=True)
        assert len(act_rows) == 1
        assert act_rows[0]["units_total"] == 20
        assert act_rows[0]["units_done"] == 14
        assert act_rows[0]["progress"] == 70.0
        assert progress_calls == []

        # 2. queue._queue_status skips _progress and preserves last_activity, state, units, progress
        q_body = queue_router._queue_status(project=None, active_only=True)
        row = next(it for it in q_body["items"] if it["id"] == item_id)
        assert row["progress"] == 70.0
        assert row["agent"]["task_id"] == "task_lane"
        assert row["agent"]["units"] == 20
        assert row["agent"]["units_done"] == 14
        assert row["agent"]["state"] == "translating 14 line(s)"
        assert row["agent"]["last_activity"] == expected_last_activity
        assert row["agent"]["workspace_dir"] == str(folder.resolve())
        assert progress_calls == []

    def test_claims_runner_tasks_skips_progress(self, isolated_env, monkeypatch):
        q, tasks_dir = isolated_env
        _create_workspace(q, tasks_dir, task_id="task_runner_owned", runner=True)
        _create_workspace(q, tasks_dir, task_id="task_external", episode="S01E02", runner=False)

        def fail_progress(folder):
            raise AssertionError("_progress() must not be called by ClaimsMixin._runner_tasks()")

        monkeypatch.setattr(agent_task_service, "_progress", fail_progress)

        class DummyRunner(ClaimsMixin):
            def __init__(self, service):
                self.service = service

        tasks = DummyRunner(agent_task_service)._runner_tasks()
        assert [t["task_id"] for t in tasks] == ["task_runner_owned"]
        assert "units" not in tasks[0]


class TestFastQueueEtagForActiveAgents:
    def test_queue_returns_304_during_active_external_agent_and_invalidates_on_edit(
        self, isolated_env, client, monkeypatch
    ):
        q, tasks_dir = isolated_env
        _, folder = _create_workspace(q, tasks_dir, task_id="task_ext_etag", total_units=10, done_units=2)
        monkeypatch.setattr(agent_runner, "current_runner", lambda: None)

        r1 = client.get("/api/queue")
        assert r1.status_code == 200
        etag1 = r1.headers["etag"]
        assert r1.json()["items"][0]["progress"] == 20.0

        # Ensure _queue_status is NOT called on unchanged poll
        status_calls = 0
        orig_queue_status = queue_router._queue_status

        def spy_queue_status(*args, **kwargs):
            nonlocal status_calls
            status_calls += 1
            return orig_queue_status(*args, **kwargs)

        monkeypatch.setattr(queue_router, "_queue_status", spy_queue_status)

        r2 = client.get("/api/queue", headers={"If-None-Match": etag1})
        assert r2.status_code == 304
        assert r2.headers["etag"] == etag1
        assert status_calls == 0

        # Edit translation.txt -> ETag changes, returns 200 with updated progress
        work_path = folder / aw.WORK_FILE
        lines = [f"{i}| Ελληνική γραμμή {i}" if i <= 7 else f"{i}| English line {i}" for i in range(1, 11)]
        work_path.write_text("\n".join(lines), encoding="utf-8")
        _bump_mtime(work_path)

        r3 = client.get("/api/queue", headers={"If-None-Match": etag1})
        assert r3.status_code == 200
        etag3 = r3.headers["etag"]
        assert etag3 != etag1
        assert r3.json()["items"][0]["progress"] == 70.0
        assert status_calls == 1

        # Next unchanged poll returns 304 with new ETag
        r4 = client.get("/api/queue", headers={"If-None-Match": etag3})
        assert r4.status_code == 304
        assert status_calls == 1

    def test_queue_returns_304_during_runner_lane_and_invalidates_on_lane_progress(
        self, isolated_env, client, monkeypatch
    ):
        q, tasks_dir = isolated_env
        _create_workspace(q, tasks_dir, task_id="task_lane_etag", total_units=20, done_units=0, runner=True)

        lane = {
            "lane": 0,
            "task": "task_lane_etag",
            "state": "translating 5 line(s)",
            "units_done": 5,
            "units_total": 20,
        }
        runner = type("FakeRunner", (), {"lock": threading.Lock(), "lanes": {0: lane}})()
        monkeypatch.setattr(agent_runner, "current_runner", lambda: runner)

        r1 = client.get("/api/queue", params={"active_only": "true"})
        assert r1.status_code == 200
        etag1 = r1.headers["etag"]
        assert r1.json()["items"][0]["progress"] == 25.0

        status_calls = 0
        orig_queue_status = queue_router._queue_status

        def spy_queue_status(*args, **kwargs):
            nonlocal status_calls
            status_calls += 1
            return orig_queue_status(*args, **kwargs)

        monkeypatch.setattr(queue_router, "_queue_status", spy_queue_status)

        r2 = client.get("/api/queue", params={"active_only": "true"}, headers={"If-None-Match": etag1})
        assert r2.status_code == 304
        assert status_calls == 0

        # Advance lane progress -> 200 with new ETag
        lane["units_done"] = 15
        r3 = client.get("/api/queue", params={"active_only": "true"}, headers={"If-None-Match": etag1})
        assert r3.status_code == 200
        assert r3.headers["etag"] != etag1
        assert r3.json()["items"][0]["progress"] == 75.0
        assert status_calls == 1

    def test_queue_fast_etag_falls_back_when_monkeypatched_or_unstatable(
        self, isolated_env, client, monkeypatch
    ):
        q, tasks_dir = isolated_env
        item_id, folder = _create_workspace(q, tasks_dir, task_id="task_fallback", total_units=5, done_units=1)
        monkeypatch.setattr(agent_runner, "current_runner", lambda: None)

        # 1. Missing translation.txt -> fast ETag returns None (falls back to full payload hashing)
        (folder / aw.WORK_FILE).unlink()
        etag, can_short, _ = queue_router._compute_fast_queue_etag(project=None, active_only=True)
        assert etag is None and can_short is False

        r = client.get("/api/queue", params={"active_only": "true"})
        assert r.status_code == 200

        # 2. Monkeypatched list_active_tasks -> fast ETag returns None
        (folder / aw.WORK_FILE).write_text("1| Γεια", encoding="utf-8")
        monkeypatch.setattr(
            agent_task_service,
            "list_active_tasks",
            lambda: [{"queue_id": item_id, "task_id": "task_fallback", "units": 5, "units_done": 1}],
        )
        etag2, can_short2, _ = queue_router._compute_fast_queue_etag(project=None, active_only=True)
        assert etag2 is None and can_short2 is False

    def test_agent_active_endpoint_returns_cached_progress(self, isolated_env, client, monkeypatch):
        q, tasks_dir = isolated_env
        _create_workspace(q, tasks_dir, task_id="task_api_active", total_units=8, done_units=3)

        parse_calls = 0
        orig_parse = aw.parse_work_file

        def spy_parse(text):
            nonlocal parse_calls
            parse_calls += 1
            return orig_parse(text)

        monkeypatch.setattr(aw, "parse_work_file", spy_parse)

        r1 = client.get("/api/agent/tasks/active")
        assert r1.status_code == 200
        assert r1.json()["count"] == 1
        assert r1.json()["tasks"][0]["units"] == 8
        assert r1.json()["tasks"][0]["units_done"] == 3
        assert parse_calls == 1

        r2 = client.get("/api/agent/tasks/active")
        assert r2.status_code == 200
        assert r2.json()["tasks"][0]["units_done"] == 3
        assert parse_calls == 1
