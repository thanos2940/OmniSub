"""Autopilot service (services/autopilot/service.py): loops, health alerts, digest, event wiring.

Offline: fakes for the watcher, pipeline, notifier, agent runner and Plex client; a movable
clock; the real (isolated) store.
"""

import asyncio
import types
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from services import plex_refresh
from services.autopilot import service as service_module
from services.autopilot.service import AutopilotService
from services.autopilot.store import AutopilotStore, iso_utc
from utils import storage

T0 = datetime(2026, 10, 14, 6, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, start=T0):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


class FakeWatcher:
    def __init__(self):
        self.polls = self.reconciles = 0
        self.fail = None
        self._health = {"sonarr": {"configured": True, "ok": True, "since": None, "error": None, "cursor": None},
                        "radarr": {"configured": False, "ok": None, "since": None, "error": None, "cursor": None}}

    async def poll_once(self):
        if self.fail:
            raise RuntimeError(self.fail)
        self.polls += 1
        return {"sonarr": {"ok": True}}

    async def reconcile_once(self):
        self.reconciles += 1
        return {"created": 0}

    def health(self):
        return {k: dict(v) for k, v in self._health.items()}

    def set_sonarr(self, ok, since=None, error=None):
        self._health["sonarr"].update(ok=ok, since=iso_utc(since) if since else None, error=error)

    def _cancel_queue_rows(self, item):
        self.cancelled = item["id"]


class FakePipeline:
    def __init__(self):
        self.due = self.tracked = 0

    async def process_due(self, limit=10):
        self.due += 1
        return 0

    async def track_active(self):
        self.tracked += 1
        return 0


class FakeRunner:
    def __init__(self):
        self.state = {"status": "stopped", "running": False, "message": ""}

    def info(self):
        return dict(self.state)


class FakePlex:
    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok
        self.last_error = None if ok else "Plex answered HTTP 401"

    def refresh_paths(self, paths):
        self.calls.extend(paths)
        return self.ok


@pytest.fixture(autouse=True)
def fresh_singleton():
    service_module.reset_service()
    yield
    service_module.reset_service()


@pytest.fixture
def env(tmp_path):
    e = types.SimpleNamespace()
    e.clock = Clock()
    e.store = AutopilotStore(tmp_path / "ap.db", clock=e.clock)
    e.watcher, e.pipeline, e.runner = FakeWatcher(), FakePipeline(), FakeRunner()
    e.notifier = MagicMock()
    e.plex = FakePlex()
    e.plex_enabled = True
    plex_refresh.set_refresher(
        plex_refresh.PlexRefresher(delay=0, client_factory=lambda cfg: e.plex if e.plex_enabled else None))
    e.svc = AutopilotService(store=e.store, watcher=e.watcher, pipeline=e.pipeline, notifier=e.notifier,
                             clock=e.clock, runner_provider=lambda: e.runner)
    storage.save_global_config({"autopilot_enabled": True, "autopilot_enabled_at": iso_utc(T0),
                                "autopilot_digest_hour": -1})
    e.n = 0

    def item(state="waiting", **kw):
        e.n += 1
        it, _ = e.store.upsert_detection(
            source="sonarr", kind="episode", arr_item_id=e.n, arr_parent_id=1, arr_file_id=1000 + e.n,
            media_path=f"/tv/Show.S01E{e.n:02d}.mkv", project_name="Show", episode_name=f"S01E{e.n:02d}",
            title="Show", season=1, episode=e.n, detected_at=e.clock(), grace_seconds=300)
        if state != "waiting":
            it = e.store.transition(it["id"], state, **kw)
        return it

    e.item = item
    yield e
    e.store.close()


# --- loops ---------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_loops_do_nothing_while_disabled_and_start_when_enabled(env, monkeypatch):
    monkeypatch.setattr(service_module, "IDLE_SECONDS", 0.02)
    monkeypatch.setattr(service_module, "PIPELINE_SECONDS", 0.02)
    monkeypatch.setattr(service_module, "RECONCILE_FIRST_DELAY", 0.02)
    storage.save_global_config({"autopilot_enabled": False})
    await env.svc.start()
    try:
        assert env.svc.running
        await asyncio.sleep(0.3)
        assert (env.watcher.polls, env.watcher.reconciles, env.pipeline.due, env.pipeline.tracked) == (0, 0, 0, 0)
        assert env.svc.status()["loops"]["poll"]["last_run"] is None

        storage.save_global_config({"autopilot_enabled": True})
        for _ in range(100):
            if env.watcher.polls and env.pipeline.tracked and env.watcher.reconciles:
                break
            await asyncio.sleep(0.05)
        assert env.watcher.polls == 1 and env.watcher.reconciles == 1  # poll/reconcile intervals are long
        assert env.pipeline.due >= 1 and env.pipeline.tracked >= 1
        loops = env.svc.status()["loops"]
        assert loops["poll"]["last_ok"] is True and loops["poll"]["last_run"]
    finally:
        await env.svc.stop()
    assert not env.svc.running
    polls = env.watcher.polls
    await asyncio.sleep(0.1)
    assert env.watcher.polls == polls


@pytest.mark.asyncio
async def test_a_failing_tick_is_recorded_and_the_next_one_recovers(env):
    env.watcher.fail = "sonarr exploded"
    assert await env.svc.run_loop_once("poll") is False
    loop = env.svc.status()["loops"]["poll"]
    assert loop["last_ok"] is False and "sonarr exploded" in loop["last_error"]
    env.watcher.fail = None
    assert await env.svc.run_loop_once("poll") is True
    loop = env.svc.status()["loops"]["poll"]
    assert loop["last_ok"] is True and loop["last_error"] is None


@pytest.mark.asyncio
async def test_start_recovers_items_interrupted_while_checking(env):
    it = env.item(state="checking")
    await env.svc.start()
    try:
        assert env.store.get(it["id"])["state"] == "waiting"
    finally:
        await env.svc.stop()


@pytest.mark.asyncio
async def test_enabled_at_is_set_once_when_the_autopilot_is_switched_on(env):
    storage.save_global_config({"autopilot_enabled_at": ""})
    stamp = env.svc._ensure_enabled_at()
    assert stamp == iso_utc(T0) and storage.load_global_config()["autopilot_enabled_at"] == stamp
    env.clock.advance(days=1)
    assert env.svc._ensure_enabled_at() == stamp
    storage.save_global_config({"autopilot_enabled": False, "autopilot_enabled_at": ""})
    assert env.svc._ensure_enabled_at() is None  # off: nothing is recorded
    assert not storage.load_global_config().get("autopilot_enabled_at")


# --- arr outage ----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_arr_outage_alerts_once_after_ten_minutes_and_announces_recovery(env):
    env.watcher.set_sonarr(False, since=env.clock(), error="connection refused")
    await env.svc.run_loop_once("health")
    env.clock.advance(minutes=9)
    await env.svc.run_loop_once("health")
    env.notifier.arr_unreachable.assert_not_called()
    env.clock.advance(minutes=2)
    await env.svc.run_loop_once("health")
    env.notifier.arr_unreachable.assert_called_once_with("sonarr", "connection refused", iso_utc(T0))
    env.clock.advance(minutes=30)
    await env.svc.run_loop_once("health")
    assert env.notifier.arr_unreachable.call_count == 1
    env.notifier.arr_recovered.assert_not_called()

    env.watcher.set_sonarr(True, since=env.clock())
    await env.svc.run_loop_once("health")
    env.notifier.arr_recovered.assert_called_once_with("sonarr")
    await env.svc.run_loop_once("health")
    assert env.notifier.arr_recovered.call_count == 1


@pytest.mark.asyncio
async def test_a_short_outage_is_never_announced(env):
    env.watcher.set_sonarr(False, since=env.clock(), error="timeout")
    await env.svc.run_loop_once("health")
    env.clock.advance(minutes=3)
    env.watcher.set_sonarr(True, since=env.clock())
    await env.svc.run_loop_once("health")
    env.notifier.arr_unreachable.assert_not_called()
    env.notifier.arr_recovered.assert_not_called()


# --- engine / runner -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_engine_missing_when_items_wait_and_nothing_can_serve_them(env):
    env.item(state="translating")
    env.item(state="extracting")
    storage.save_global_config({"queue_worker_paused": True})
    await env.svc.run_loop_once("health")
    env.notifier.engine_missing.assert_called_once_with(2)
    status = env.svc.status()["engine"]
    assert status["ok"] is False and status["worker_paused"] is True and "waiting" in status["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("runner_status,paused,agent_mode,unserved", [
    ("running", True, False, 1),    # the runner translates, but extraction needs the (paused) worker
    ("waiting", False, True, 0),
    ("idle", False, True, 0),
    ("stopped", False, False, 0),   # the Gemini worker is unpaused
    ("stopped", False, True, 1),    # agent mode: the Gemini worker does not translate
    ("stopped", True, False, 2),
])
async def test_engine_missing_matrix(env, runner_status, paused, agent_mode, unserved):
    env.item(state="translating")
    env.item(state="extracting")
    env.runner.state = {"status": runner_status, "running": runner_status != "stopped", "message": ""}
    storage.save_global_config({"queue_worker_paused": paused,
                                "translation_engine": "agent" if agent_mode else "model"})
    await env.svc.run_loop_once("health")
    if unserved:
        env.notifier.engine_missing.assert_called_once_with(unserved)
    else:
        env.notifier.engine_missing.assert_not_called()


@pytest.mark.asyncio
async def test_no_engine_alert_without_routed_items(env):
    storage.save_global_config({"queue_worker_paused": True})
    env.item()  # only a waiting item: not routed yet
    await env.svc.run_loop_once("health")
    env.notifier.engine_missing.assert_not_called()


@pytest.mark.asyncio
async def test_runner_error_is_forwarded(env):
    env.runner.state = {"status": "error", "running": False, "message": "sign-in expired"}
    await env.svc.run_loop_once("health")
    env.notifier.runner_problem.assert_called_once_with("error", "sign-in expired")
    assert env.svc.status()["engine"]["ok"] is False


@pytest.mark.asyncio
async def test_runner_waiting_longer_than_six_hours_is_forwarded(env):
    env.runner.state = {"status": "waiting", "running": True, "message": "paused for quota"}
    await env.svc.run_loop_once("health")
    env.clock.advance(hours=5, minutes=59)
    await env.svc.run_loop_once("health")
    env.notifier.runner_problem.assert_not_called()
    env.clock.advance(minutes=2)
    await env.svc.run_loop_once("health")
    env.notifier.runner_problem.assert_called_once_with("waiting", "paused for quota")
    # running again resets the clock
    env.runner.state = {"status": "running", "running": True, "message": ""}
    await env.svc.run_loop_once("health")
    env.runner.state = {"status": "waiting", "running": True, "message": "again"}
    env.notifier.runner_problem.reset_mock()
    env.clock.advance(hours=1)
    await env.svc.run_loop_once("health")
    env.notifier.runner_problem.assert_not_called()


# --- digest / prune ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_daily_digest_at_the_configured_local_hour_once_a_day(env):
    local_hour = T0.astimezone().hour
    storage.save_global_config({"autopilot_digest_hour": (local_hour + 1) % 24})
    await env.svc.run_loop_once("health")
    env.notifier.daily_digest.assert_not_called()

    env.item(state="done")
    env.item(state="has_greek")
    env.item(state="failed", detail="boom")
    old = env.item(state="done")
    env.store._conn.execute("UPDATE items SET updated_at = ? WHERE id = ?",
                            (iso_utc(T0 - timedelta(days=3)), old["id"]))
    storage.save_global_config({"autopilot_digest_hour": local_hour})
    await env.svc.run_loop_once("health")
    env.notifier.daily_digest.assert_called_once()
    stats = env.notifier.daily_digest.call_args.args[0]
    assert (stats["done"], stats["has_greek"], stats["failed"], stats["no_source"], stats["skipped"]) == (1, 1, 1, 0, 0)
    assert len(stats["attention"]) == 1 and "boom" in stats["attention"][0] and "Show S01E03" in stats["attention"][0]

    env.clock.advance(minutes=20)
    await env.svc.run_loop_once("health")
    assert env.notifier.daily_digest.call_count == 1  # not twice the same day
    env.clock.advance(days=1)
    await env.svc.run_loop_once("health")
    assert env.notifier.daily_digest.call_count == 2


@pytest.mark.asyncio
async def test_digest_can_be_switched_off(env):
    storage.save_global_config({"autopilot_digest_hour": -1})
    await env.svc.run_loop_once("health")
    env.notifier.daily_digest.assert_not_called()


@pytest.mark.asyncio
async def test_old_finished_items_are_pruned_once_a_day(env):
    old = env.item(state="done")
    keep = env.item(state="done")
    env.store._conn.execute("UPDATE items SET updated_at = ? WHERE id = ?",
                            (iso_utc(T0 - timedelta(days=120)), old["id"]))
    await env.svc.run_loop_once("health")
    assert env.store.get(old["id"]) is None and env.store.get(keep["id"]) is not None
    stale = env.item(state="done")
    env.store._conn.execute("UPDATE items SET updated_at = ? WHERE id = ?",
                            (iso_utc(T0 - timedelta(days=120)), stale["id"]))
    env.clock.advance(hours=2)
    await env.svc.run_loop_once("health")
    assert env.store.get(stale["id"]) is not None  # not yet: pruning runs once a day
    env.clock.advance(days=1)
    await env.svc.run_loop_once("health")
    assert env.store.get(stale["id"]) is None


# --- pipeline events -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_done_refreshes_plex_with_the_outputs_folder_and_notifies(env):
    storage.save_global_config({"plex_refresh_enabled": True, "plex_token": "tok"})
    it = env.item()
    await env.svc.on_event("done", it, outputs=["/tv/Show/S01/Show.S01E01.el.ass", "/tv/Show/S01/Show.S01E01.el.srt"])
    assert len(env.plex.calls) == 1 and env.plex.calls[0].replace("\\", "/") == "/tv/Show/S01"
    env.notifier.item_done.assert_called_once_with(it)
    assert env.svc.status()["plex"] == {"enabled": True, "ok": True, "error": None}


@pytest.mark.asyncio
async def test_plex_failure_is_reported_in_the_status_not_raised(env):
    storage.save_global_config({"plex_refresh_enabled": True, "plex_token": "tok"})
    env.plex.ok = False
    env.plex.last_error = "Plex answered HTTP 401"
    await env.svc.on_event("done", env.item(), outputs=["/tv/a/x.el.srt"])
    assert env.svc.status()["plex"] == {"enabled": True, "ok": False, "error": "Plex answered HTTP 401"}
    env.notifier.item_done.assert_called_once()


@pytest.mark.asyncio
async def test_no_plex_client_means_no_refresh(env):
    env.plex_enabled = False
    await env.svc.on_event("done", env.item(), outputs=["/tv/a/x.el.srt"])
    assert env.plex.calls == []
    assert env.svc.status()["plex"]["enabled"] is False


@pytest.mark.asyncio
async def test_foreign_repaired_refreshes_plex_notifies_and_forgets_the_files(env, monkeypatch):
    forgotten = []
    monkeypatch.setattr("services.autopilot.ownership.forget", lambda p: forgotten.append(p))
    it = env.item()
    await env.svc.on_event("foreign_repaired", it, paths=["/tv/s/x.el.srt", "/tv/s/x.gre.srt"])
    assert len(env.plex.calls) == 1
    assert [c.args for c in env.notifier.foreign_repaired.call_args_list] == [
        (it, "/tv/s/x.el.srt"), (it, "/tv/s/x.gre.srt")]
    assert forgotten == ["/tv/s/x.el.srt", "/tv/s/x.gre.srt"]


@pytest.mark.asyncio
async def test_no_source_failed_and_other_events(env):
    it = env.item()
    await env.svc.on_event("no_source", it, reason="image_only")
    env.notifier.no_source.assert_called_once_with(it)
    await env.svc.on_event("failed", it, error="x")
    env.notifier.item_failed.assert_called_once_with(it)
    await env.svc.on_event("skipped", it, reason="skip_tag")
    await env.svc.on_event("has_greek", it)
    assert env.plex.calls == [] and env.notifier.item_done.call_count == 0


def test_the_service_wires_its_own_pipeline_to_on_event(tmp_path):
    svc = AutopilotService(store=AutopilotStore(tmp_path / "x.db"))
    assert svc.pipeline._on_event == svc.on_event
    assert svc.watcher.store is svc.store


# --- status --------------------------------------------------------------------------------

def test_status_shape(env):
    storage.save_global_config({"plex_refresh_enabled": True, "plex_token": "secret-token"})
    for n in range(7):
        env.clock.advance(minutes=1)
        env.item()
    env.item(state="done")
    status = env.svc.status()
    assert set(status) == {"enabled", "running", "language", "settings", "loops", "arr", "engine", "plex", "counts",
                           "next_due"}
    assert status["language"] == {"code": "el", "name": "Greek"}   # what "already has ..." means here
    assert status["enabled"] is True and status["running"] is False
    assert status["settings"]["plex_token"] == "***" and status["settings"]["grace_minutes"] == 5.0
    assert set(status["loops"]) == {"poll", "pipeline", "reconcile", "health"}
    assert set(status["loops"]["poll"]) == {"last_run", "last_ok", "last_error"}
    assert set(status["arr"]) == {"sonarr", "radarr"}
    assert set(status["engine"]) == {"runner_status", "runner_running", "worker_paused", "ok", "message"}
    assert set(status["plex"]) == {"enabled", "ok", "error"} and status["plex"]["enabled"] is True
    assert status["counts"]["waiting"] == 7 and status["counts"]["done"] == 1
    due = [i["due_at"] for i in status["next_due"]]
    assert len(due) == 5 and due == sorted(due)
    assert "secret-token" not in str(status)


# --- config offloading & stat caching ------------------------------------------------------

@pytest.mark.asyncio
async def test_loop_offloads_config_reads_and_caches_unchanged_config_file(tmp_path, monkeypatch):
    import threading

    monkeypatch.setattr(service_module, "IDLE_SECONDS", 0.02)
    monkeypatch.setattr(service_module, "PIPELINE_SECONDS", 0.02)
    monkeypatch.setattr(service_module, "RECONCILE_FIRST_DELAY", 0.02)
    storage.save_global_config({"autopilot_enabled": False, "autopilot_enabled_at": iso_utc(T0)})

    loop_thread = threading.get_ident()
    load_threads = []
    orig_load = storage.load_global_config

    def spy_load():
        load_threads.append(threading.get_ident())
        return orig_load()

    monkeypatch.setattr(storage, "load_global_config", spy_load)

    store = AutopilotStore(tmp_path / "cfg_cache.db", clock=Clock())
    watcher, pipeline = FakeWatcher(), FakePipeline()
    svc = AutopilotService(store=store, watcher=watcher, pipeline=pipeline, notifier=MagicMock(),
                           clock=Clock(), runner_provider=lambda: FakeRunner())
    await svc.start()
    try:
        # Let all 4 idle loops tick multiple times with an unchanged config.json.
        await asyncio.sleep(0.18)
        assert len(load_threads) == 1
        assert all(tid != loop_thread for tid in load_threads)

        # Updating config.json changes its stat fingerprint and is picked up immediately.
        storage.save_global_config({"autopilot_enabled": True})
        for _ in range(100):
            if watcher.polls and pipeline.tracked:
                break
            await asyncio.sleep(0.02)
        assert watcher.polls >= 1 and pipeline.tracked >= 1
        assert len(load_threads) >= 2
        assert all(tid != loop_thread for tid in load_threads)
    finally:
        await svc.stop()
        store.close()


def test_custom_config_provider_is_preserved_without_stat_caching(tmp_path):
    state = {"autopilot_enabled": False, "calls": 0}

    def custom_provider():
        state["calls"] += 1
        return {"autopilot_enabled": state["autopilot_enabled"]}

    store = AutopilotStore(tmp_path / "custom_cfg.db", clock=Clock())
    try:
        svc = AutopilotService(store=store, config_provider=custom_provider)
        assert svc._cfg()["autopilot_enabled"] is False
        state["autopilot_enabled"] = True
        assert svc._cfg()["autopilot_enabled"] is True
        assert state["calls"] == 2
    finally:
        store.close()


# --- concurrent _pipeline_tick -------------------------------------------------------------

@pytest.mark.asyncio
async def test_pipeline_tick_runs_track_active_without_waiting_for_blocked_process_due(env):
    release_due = asyncio.Event()
    order = []

    async def blocked_process_due():
        order.append("due_start")
        await release_due.wait()
        order.append("due_done")
        return 1

    async def fast_track_active():
        order.append("track_start")
        await asyncio.sleep(0)
        order.append("track_done")
        release_due.set()
        return 1

    env.pipeline.process_due = blocked_process_due
    env.pipeline.track_active = fast_track_active

    ok = await asyncio.wait_for(env.svc.run_loop_once("pipeline"), timeout=2.0)
    assert ok is True
    assert order.index("track_done") < order.index("due_done")
    loop = env.svc.status()["loops"]["pipeline"]
    assert loop["last_ok"] is True and loop["last_error"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["process_due", "track_active"])
async def test_pipeline_tick_reports_errors_through_run_loop_once_after_both_finish(env, failing):
    sibling_finished = False

    async def run_due():
        nonlocal sibling_finished
        if failing == "process_due":
            raise RuntimeError("due boom")
        await asyncio.sleep(0.01)
        sibling_finished = True
        return 0

    async def run_track():
        nonlocal sibling_finished
        if failing == "track_active":
            raise RuntimeError("track boom")
        await asyncio.sleep(0.01)
        sibling_finished = True
        return 0

    env.pipeline.process_due = run_due
    env.pipeline.track_active = run_track

    ok = await env.svc.run_loop_once("pipeline")
    assert ok is False
    assert sibling_finished is True
    loop = env.svc.status()["loops"]["pipeline"]
    assert loop["last_ok"] is False
    expected_msg = "due boom" if failing == "process_due" else "track boom"
    assert expected_msg in loop["last_error"]


@pytest.mark.asyncio
async def test_pipeline_tick_reraises_cancelled_error(env):
    async def cancelled_due():
        raise asyncio.CancelledError()

    async def ok_track():
        return 0

    env.pipeline.process_due = cancelled_due
    env.pipeline.track_active = ok_track

    with pytest.raises(asyncio.CancelledError):
        await env.svc.run_loop_once("pipeline")


# --- SQLite pushdown: status(), digest_stats(), list_items() -------------------------------


def test_status_next_due_does_not_truncate_above_1000_waiting_rows(env):
    rows = []
    for i in range(1100):
        t_upd = iso_utc(T0 + timedelta(seconds=i))
        t_due = iso_utc(T0 + timedelta(hours=1, seconds=i * 10))
        rows.append((
            f"w-{i:04d}", "sonarr", "episode", i + 1, 1, 10000 + i, f"/tv/Show/S01E{i:04d}.mkv",
            "Show", f"S01E{i:04d}", "Show", 1, i + 1, "waiting", None, None,
            t_upd, t_due, t_upd, 0, None, None, None, "[]", "[]",
        ))
    env.store._conn.executemany(
        "INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )

    status = env.svc.status()
    assert status["counts"]["waiting"] == 1100
    assert [i["id"] for i in status["next_due"]] == ["w-0000", "w-0001", "w-0002", "w-0003", "w-0004"]


def test_digest_stats_24h_window_keeps_old_failed_and_skips_json_decode(env, monkeypatch):
    recent_fail = env.item(state="failed", detail="recent_err")
    old_fail = env.item(state="failed", detail="old_err")
    recent_nosrc = env.item(state="no_source", reason="image_only")
    old_nosrc = env.item(state="no_source", reason="no_subtitles")
    recent_done = env.item(state="done")
    old_done = env.item(state="done")

    old_stamp = iso_utc(T0 - timedelta(days=3))
    for it in (old_fail, old_nosrc, old_done):
        env.store._conn.execute("UPDATE items SET updated_at = ? WHERE id = ?", (old_stamp, it["id"]))

    decode_calls = []
    monkeypatch.setattr(env.store, "_decode", lambda r: decode_calls.append(r))

    stats = env.svc.digest_stats()
    assert decode_calls == []
    assert stats["done"] == 1
    assert stats["failed"] == 1
    assert stats["no_source"] == 1
    assert stats["has_greek"] == 0 and stats["skipped"] == 0
    # Both recent and old failed items are in attention; only recent no_source is in attention.
    assert len(stats["attention"]) == 3
    assert "recent_err" in stats["attention"][0] or "old_err" in stats["attention"][0]
    assert any("recent_err" in line for line in stats["attention"])
    assert any("old_err" in line for line in stats["attention"])
    assert any("image_only" in line for line in stats["attention"])
    assert not any("no_subtitles" in line for line in stats["attention"])
    assert recent_fail["id"] != old_fail["id"] and recent_nosrc["id"] != recent_done["id"]


def test_list_items_active_terminal_boundaries_search_and_explicit_state(env):
    w1 = env.item(state="waiting")
    env.clock.advance(minutes=1)
    t1 = env.item(state="translating")
    env.clock.advance(minutes=1)
    d1 = env.item(state="done")
    env.clock.advance(minutes=1)
    d2 = env.item(state="done")

    page1, total1 = env.svc.list_items(state=None, q=None, limit=2, offset=0)
    page2, total2 = env.svc.list_items(state=None, q=None, limit=2, offset=2)
    assert total1 == total2 == 4
    assert [i["id"] for i in page1] == [w1["id"], t1["id"]]
    assert [i["id"] for i in page2] == [d2["id"], d1["id"]]

    # Explicit state filter still delegates to store.list()
    done_only, done_total = env.svc.list_items(state="done", q=None, limit=10, offset=0)
    assert done_total == 2 and [i["id"] for i in done_only] == [d2["id"], d1["id"]]

    # Search filter with None state
    matched, matched_total = env.svc.list_items(state=None, q="S01E03", limit=10, offset=0)
    assert matched_total == 1 and matched[0]["id"] == d1["id"]


def test_5000_row_regression_decoded_row_counts_and_p50_latency(env, monkeypatch):
    import json
    import statistics
    import time

    events_blob = json.dumps([{"t": iso_utc(T0), "state": "waiting", "message": "detected"}] * 8)
    outputs_blob = json.dumps(["/tv/Show/S01E01.el.srt", "/tv/Show/S01E01.el.ass"])
    rows = []
    for i in range(5000):
        t_det = iso_utc(T0 - timedelta(minutes=i))
        t_upd = iso_utc(T0 - timedelta(minutes=i % 2000))
        t_due = iso_utc(T0 + timedelta(seconds=(5000 - i) * 5))
        if i < 1200:
            state = "waiting"
        elif i < 1250:
            state = "translating"
        elif i < 1260:
            state = "failed"
        elif i < 1280:
            state = "no_source"
        else:
            state = "done"
        rows.append((
            f"r-{i:05d}", "sonarr", "episode", i + 1, 1, 50000 + i, f"/tv/Show/S01E{i:04d}.mkv",
            "Show", f"S01E{i:04d}", "Show", 1, i + 1, state,
            "reason" if state in ("failed", "no_source") else None,
            "boom" if state == "failed" else None,
            t_det, t_due, t_upd, 0, None, None, None, outputs_blob, events_blob,
        ))
    env.store._conn.executemany(
        "INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )

    orig_decode = AutopilotStore._decode
    decode_count = [0]

    def counting_decode(row):
        decode_count[0] += 1
        return orig_decode(row)

    monkeypatch.setattr(env.store, "_decode", counting_decode)

    def measure(fn, runs=5):
        times = []
        last_decodes = 0
        for _ in range(runs):
            decode_count[0] = 0
            t0 = time.perf_counter()
            fn()
            times.append((time.perf_counter() - t0) * 1000.0)
            last_decodes = decode_count[0]
        return statistics.median(times), last_decodes

    # Baseline over-fetch for comparison (simulates old 1,000-row store.list() decode path)
    old_p50, old_decodes = measure(lambda: env.store.list(state="waiting", limit=1000))
    assert old_decodes == 1000

    status_p50, status_decodes = measure(env.svc.status)
    digest_p50, digest_decodes = measure(env.svc.digest_stats)
    page_active_p50, page_active_decodes = measure(lambda: env.svc.list_items(None, None, 50, 0))
    page_term_p50, page_term_decodes = measure(lambda: env.svc.list_items(None, None, 50, 1500))

    assert status_decodes == 5
    assert digest_decodes == 0
    assert page_active_decodes == 50
    assert page_term_decodes == 50

    assert status_p50 < old_p50
    assert digest_p50 < old_p50
    assert page_active_p50 < old_p50
    assert page_term_p50 < old_p50


# --- P1-9: WAL close on stop & lazy persistent poll/reconcile locks ------------------------


@pytest.mark.asyncio
async def test_stop_closes_store_off_event_loop_for_wal_checkpoint(tmp_path):
    import sqlite3
    import threading

    store = AutopilotStore(tmp_path / "wal_stop.db", clock=Clock())
    store.upsert_detection(
        source="sonarr", kind="episode", arr_item_id=1, arr_parent_id=1, arr_file_id=101,
        media_path="/tv/Show.S01E01.mkv", project_name="Show", episode_name="S01E01",
        title="Show", season=1, episode=1, detected_at=T0, grace_seconds=0,
    )
    loop_thread = threading.get_ident()
    close_threads = []
    orig_close = store.close

    def spy_close():
        close_threads.append(threading.get_ident())
        return orig_close()

    store.close = spy_close
    svc = AutopilotService(
        store=store, watcher=FakeWatcher(), pipeline=FakePipeline(), notifier=MagicMock(),
        clock=Clock(), runner_provider=lambda: FakeRunner(),
    )
    storage.save_global_config({"autopilot_enabled": False})
    await svc.start()
    await svc.stop()

    assert len(close_threads) == 1
    assert close_threads[0] != loop_thread
    with pytest.raises(sqlite3.ProgrammingError):
        store._conn.execute("SELECT 1")


@pytest.mark.asyncio
async def test_poll_now_and_reconcile_now_lazily_assign_and_share_locks_before_start(env):
    assert env.svc._poll_lock is None
    assert env.svc._reconcile_lock is None

    poll_active = 0
    poll_max = 0
    reconcile_active = 0
    reconcile_max = 0

    async def slow_poll():
        nonlocal poll_active, poll_max
        poll_active += 1
        poll_max = max(poll_max, poll_active)
        try:
            await asyncio.sleep(0.03)
            return {"sonarr": {"ok": True}}
        finally:
            poll_active -= 1

    async def slow_reconcile():
        nonlocal reconcile_active, reconcile_max
        reconcile_active += 1
        reconcile_max = max(reconcile_max, reconcile_active)
        try:
            await asyncio.sleep(0.03)
            return {"created": 0}
        finally:
            reconcile_active -= 1

    env.watcher.poll_once = slow_poll
    env.watcher.reconcile_once = slow_reconcile

    await asyncio.gather(env.svc.poll_now(), env.svc.poll_now())
    await asyncio.gather(env.svc.reconcile_now(), env.svc.reconcile_now())

    assert poll_max == 1
    assert reconcile_max == 1
    poll_lock = env.svc._poll_lock
    reconcile_lock = env.svc._reconcile_lock
    assert isinstance(poll_lock, asyncio.Lock)
    assert isinstance(reconcile_lock, asyncio.Lock)

    # start() preserves already-initialized lazy locks rather than replacing them
    storage.save_global_config({"autopilot_enabled": False})
    await env.svc.start()
    try:
        assert env.svc._poll_lock is poll_lock
        assert env.svc._reconcile_lock is reconcile_lock
    finally:
        await env.svc.stop()






# --- autopilot_updated events (#628) --------------------------------------------------------

@pytest.mark.asyncio
async def test_actions_pipeline_events_and_loop_changes_are_announced(env, monkeypatch):
    from utils import event_broadcaster
    calls = []
    monkeypatch.setattr(event_broadcaster, "autopilot_changed", lambda reason, item_id=None: calls.append((reason, item_id)))

    it = env.item()
    calls.clear()
    env.svc.check_now(it["id"])
    env.svc.skip_item(it["id"])
    env.svc.retry_item(it["id"])
    assert calls == [("waiting", it["id"]), ("skipped", it["id"]), ("waiting", it["id"])]

    calls.clear()
    await env.svc.on_event("no_source", it)
    assert calls == [("no_source", it["id"])]

    calls.clear()
    for _ in range(3):   # an unchanged loop status is not news
        await env.svc.run_loop_once("poll")
    assert calls == [("loop_poll", None)]

    async def boom():
        raise RuntimeError("down")

    monkeypatch.setattr(env.svc, "_poll_tick", boom)
    for _ in range(2):
        assert await env.svc.run_loop_once("poll") is False
    assert calls == [("loop_poll", None)] * 2


def test_store_and_service_events_reach_the_broadcaster_in_one_burst(env, monkeypatch):
    import time
    from utils import event_broadcaster
    monkeypatch.setattr(event_broadcaster, "_AUTOPILOT_EVENT_GAP", 0.3)
    with event_broadcaster._autopilot_lock:
        if event_broadcaster._autopilot_timer is not None:
            event_broadcaster._autopilot_timer.cancel()
            event_broadcaster._autopilot_timer = None
        event_broadcaster._autopilot_last = 0.0
        event_broadcaster._autopilot_items.clear()
        event_broadcaster._autopilot_global = False
    events = []
    monkeypatch.setattr(event_broadcaster, "broadcast_event", lambda kind, data=None: events.append((kind, data)))
    it = env.item()
    for state in ("checking", "extracting", "translating", "done"):
        env.store.transition(it["id"], state)
    deadline = time.time() + 3
    while len(events) < 2 and time.time() < deadline:
        time.sleep(0.01)
    assert events == [("autopilot_updated", {"reason": "detected", "item_id": it["id"]}),
                      ("autopilot_updated", {"reason": "done", "item_id": it["id"]})]
