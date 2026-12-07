"""
Two engines: the agent CLI and the Gemini API together (services/engine_policy.py)
==================================================================================
Offline: the agent CLI is ``fake_agent_cli.py`` and the Gemini API never answers. They pin:

* who takes the queue for each first engine and ``second_engine`` (off / refused / standby / both), and the
  hand-overs (``options.engine``) each engine takes even when it does not take the queue;
* the worker's claims and the runner's, the runner giving an episode it gave up on to the Gemini API, and the
  worker giving an episode stuck on the daily limit to the agent CLI;
* lines the Gemini API left out going to the agent CLI in one request;
* the settings endpoint: the value is checked and a change brings the runner in line.
"""

import pytest
from fastapi.testclient import TestClient

from test_agent_runner import (  # noqa: F401  (fixtures are picked up by name)
    LINES, _cues, _log, _prompts, _run, _runner, _show,
    empty_queue, fake_env, gemini_api, no_bootstrap,
)
from services import agent_runner, agy_llm, engine_policy
from utils import storage
from utils.translation_queue import KIND_TRANSLATION, PRIORITY_MANUAL, TranslationQueue


def _enqueue(project, episode, **options):
    return TranslationQueue().enqueue(project_name=project, episode_name=episode, priority=PRIORITY_MANUAL,
                                      kind=KIND_TRANSLATION, options=options or None)


@pytest.fixture
def able(monkeypatch):
    """Whether each engine can translate right now, set by the test."""
    state = {"agent": True, "model": True}
    monkeypatch.setattr(engine_policy, "agent_available", lambda: state["agent"])
    monkeypatch.setattr(engine_policy, "model_available", lambda cfg=None: state["model"])
    return state


# ------------------------------------------------------------------ the policy

class TestPolicy:

    @pytest.mark.parametrize("first,mode,agent,model", [
        ("agent", "off", True, False),
        ("agent", "refused", True, False),
        ("agent", "both", True, True),
        ("model", "refused", False, True),
        ("model", "both", True, True),
    ])
    def test_who_takes_the_queue(self, able, first, mode, agent, model):
        cfg = {"translation_engine": first, "second_engine": mode}
        assert engine_policy.takes_queue("agent", cfg) is agent
        assert engine_policy.takes_queue("model", cfg) is model

    def test_standby_takes_the_queue_only_while_the_first_cannot(self, able):
        cfg = {"translation_engine": "agent", "second_engine": "standby"}
        assert not engine_policy.takes_queue("model", cfg)
        able["agent"] = False   # every model paused for quota, runner stopped, CLI signed out
        assert engine_policy.takes_queue("model", cfg)

    def test_the_runner_runs_when_the_agent_cli_may_take_episodes(self):
        assert engine_policy.runner_needed({"translation_engine": "agent", "second_engine": "off"})
        assert not engine_policy.runner_needed({"translation_engine": "model", "second_engine": "refused"})
        assert engine_policy.runner_needed({"translation_engine": "model", "second_engine": "standby"})

    def test_unknown_values_fall_back_to_the_defaults(self):
        cfg = {"translation_engine": "notepad", "second_engine": "sometimes"}
        assert engine_policy.first(cfg) == "agent" and engine_policy.second_mode(cfg) == "refused"

    def test_a_handover_needs_a_willing_and_able_engine(self, able):
        cfg = {"translation_engine": "model", "second_engine": "refused"}
        assert engine_policy.handover_target("model", cfg) is None   # refused lines only
        cfg["second_engine"] = "standby"
        assert engine_policy.handover_target("model", cfg) == "agent"
        able["agent"] = False
        assert engine_policy.handover_target("model", cfg) is None


# ------------------------------------------------------------------ the worker's claims

class TestWorkerClaims:

    def _claim(self, cfg):
        from services.background_worker import BackgroundTranslationWorker
        return BackgroundTranslationWorker()._claim_translation(cfg, None)

    def test_first_engine_takes_everything_but_what_is_handed_to_a_working_runner(self, able):
        plain = _enqueue("Show", "S01E01")
        handed = _enqueue("Show", "S01E02", engine="agent")
        cfg = {"translation_engine": "model", "second_engine": "standby"}
        assert self._claim(cfg)["id"] == plain
        assert self._claim(cfg) is None            # S01E02 waits for the runner
        able["agent"] = False                      # ... unless the runner cannot take it
        assert self._claim(cfg)["id"] == handed

    def test_second_engine_takes_only_what_was_handed_to_it(self, able):
        _enqueue("Show", "S01E01")
        handed = _enqueue("Show", "S01E02", engine="model")
        cfg = {"translation_engine": "agent", "second_engine": "refused"}
        assert self._claim(cfg)["id"] == handed
        assert self._claim(cfg) is None

    def test_standby_takes_the_queue_while_the_runner_cannot(self, able):
        plain = _enqueue("Show", "S01E01")
        cfg = {"translation_engine": "agent", "second_engine": "standby"}
        assert self._claim(cfg) is None
        able["agent"] = False
        assert self._claim(cfg)["id"] == plain

    def test_no_claim_while_the_api_cannot_translate_and_the_runner_can(self, able):
        _enqueue("Show", "S01E01")
        able["model"] = False                      # daily limit used up
        assert self._claim({"translation_engine": "model", "second_engine": "both"}) is None
        assert self._claim({"translation_engine": "model", "second_engine": "off"}) is not None  # nobody else would


# ------------------------------------------------------------------ hand-overs

class TestHandovers:

    def test_hand_over_marks_the_engine_and_puts_it_back(self):
        qid = _enqueue("Show", "S01E01", agent_task_id="t1")
        q = TranslationQueue()
        q.update_status(qid, status="paused_daily_limit")
        assert q.hand_over(qid, "agent", "Daily limit used up; the agent CLI takes it.")
        row = q.get_item(qid)
        assert row["status"] == "pending" and '"engine": "agent"' in row["options"]
        assert "agent_task_id" not in row["options"] and "agent CLI takes it" in row["last_error"]

    def test_episodes_waiting_for_the_daily_limit_go_to_a_willing_runner(self, able, monkeypatch):
        from services.worker.daily_probe import hand_paused_to_runner
        q = TranslationQueue()
        qid = _enqueue("Show", "S01E01")
        q.update_status(qid, status="paused_daily_limit")
        storage.save_global_config({"translation_engine": "model", "second_engine": "refused"})
        assert hand_paused_to_runner(q) == 0
        storage.save_global_config({"second_engine": "standby"})
        assert hand_paused_to_runner(q) == 1
        assert q.get_item(qid)["status"] == "pending"

    def test_a_daily_limit_in_the_worker_hands_the_episode_over(self, able):
        from services.worker.translation_item_worker import _hand_to_runner
        qid = _enqueue("Show", "S01E01")
        TranslationQueue().update_status(qid, status="running")
        storage.save_global_config({"translation_engine": "model", "second_engine": "off"})
        assert not _hand_to_runner(TranslationQueue(), qid, "Daily limit")
        storage.save_global_config({"second_engine": "both"})
        assert _hand_to_runner(TranslationQueue(), qid, "Daily limit")
        assert '"engine": "agent"' in TranslationQueue().get_item(qid)["options"]


# ------------------------------------------------------------------ the runner's side

class TestRunner:

    def test_the_runner_leaves_the_queue_to_the_api_when_it_is_second(self, tmp_path, monkeypatch, able):
        storage.save_global_config({"translation_engine": "model", "second_engine": "refused"})
        _show()                                     # a plain episode: the Gemini API's
        runner = _run(tmp_path)
        assert runner.session["episodes"] == 0 and _prompts(tmp_path) == []

    def test_the_runner_takes_what_was_handed_to_it(self, tmp_path, able):
        storage.save_global_config({"translation_engine": "model", "second_engine": "refused"})
        storage.create_project("Runner Show", {"show_name": "Runner Show", "target_language": "Greek"})
        storage.save_episode("Runner Show", "S01E01", _cues(LINES))
        qid = _enqueue("Runner Show", "S01E01", engine="agent")
        runner = _run(tmp_path)
        assert runner.session["episodes"] == 1
        assert TranslationQueue().get_item(qid)["status"] == "completed"

    def test_an_episode_the_runner_gives_up_on_goes_to_the_api(self, tmp_path, able):
        storage.save_global_config({"translation_engine": "agent", "second_engine": "standby"})
        (qid,) = _show()
        runner = _runner(tmp_path)
        task = {"task_id": "t-1", "queue_id": qid, "project_name": "Runner Show", "episode_name": "S01E01"}
        for _ in range(agent_runner.MAX_FAILURES - 1):
            assert runner._put_back(task, "the CLI kept failing") == "put back in the queue"
        outcome = runner._put_back(task, "the CLI kept failing")
        assert outcome.startswith("handed to the Gemini API")
        row = TranslationQueue().get_item(qid)
        assert row["status"] == "pending" and '"engine": "model"' in row["options"] and runner.gave_up == 0

    def test_without_a_willing_api_it_is_marked_failed_as_before(self, tmp_path, able):
        storage.save_global_config({"translation_engine": "agent", "second_engine": "refused"})
        (qid,) = _show()
        runner = _runner(tmp_path)
        task = {"task_id": "t-1", "queue_id": qid, "project_name": "Runner Show", "episode_name": "S01E01"}
        for _ in range(agent_runner.MAX_FAILURES):
            outcome = runner._put_back(task, "the CLI kept failing")
        assert outcome.startswith("marked failed")
        assert TranslationQueue().get_item(qid)["status"] == "failed"


# ------------------------------------------------------------------ lines the Gemini API left out

class TestLinesToTheCli:

    @pytest.fixture
    def agy(self, tmp_path, monkeypatch):
        runner = _runner(tmp_path)
        monkeypatch.setattr(agent_runner, "_runner", runner)
        return runner

    def test_the_cli_translates_them_in_one_request_with_their_surroundings(self, agy, tmp_path):
        storage.create_project("Runner Show", {"show_name": "Runner Show", "target_language": "Greek"})
        cues = _cues(LINES)
        for i, cue in enumerate(cues):
            if i not in (3, 6):
                cue["translations"] = {"el": f"ΜΤΦ {i}"}
                cue["translated"] = f"ΜΤΦ {i}"
        out = agy_llm.translate_lines("Runner Show", "S01E01", cues, [3, 6], "el")
        assert out == {3: f"Ελ: {LINES[3]}", 6: f"Ελ: {LINES[6]}"}
        prompts = _prompts(tmp_path)
        assert len(prompts) == 1
        assert "ΜΤΦ 2" in prompts[0] and "## Lines to translate (2)" in prompts[0]

    def test_a_refusal_there_never_goes_back_to_the_api(self, agy, monkeypatch, gemini_api):
        monkeypatch.setenv("FAKE_AGY_BLOCK_MODELS", "gemini,claude")
        monkeypatch.setenv("FAKE_AGY_BLOCK_WORD", "phone")
        gemini_api["answer"] = True
        storage.create_project("Runner Show", {"show_name": "Runner Show", "target_language": "Greek"})
        with pytest.raises(agy_llm.AgyError):
            agy_llm.translate_lines("Runner Show", "S01E01", _cues(LINES), [6], "el")
        assert gemini_api["calls"] == []


# ------------------------------------------------------------------ the setting

class TestSetting:

    def test_bad_values_are_refused_and_a_change_brings_the_runner_in_line(self, monkeypatch):
        from main import app
        calls = []
        monkeypatch.setattr("services.engine_switch.apply", lambda before, after: calls.append((before, after)) or {})
        storage.save_global_config({"translation_engine": "model", "second_engine": "refused"})
        client = TestClient(app)
        assert client.post("/api/settings", json={"second_engine": "sometimes"}).status_code == 422
        res = client.post("/api/settings", json={"second_engine": "both"})
        assert res.status_code == 200 and "engine_change" in res.json()
        assert calls[-1][1] == {"translation_engine": "model", "second_engine": "both"}
        client.post("/api/settings", json={"default_translation_model": "gemini-flash-lite-latest"})
        assert len(calls) == 1   # nothing about the engines changed

    def test_the_switch_starts_and_stops_the_runner(self, monkeypatch):
        from services import engine_switch
        started, stopped = [], []

        class FakeRunner:
            def running(self):
                return True

            def stop(self, reason=""):
                stopped.append(reason)

        monkeypatch.setattr(agent_runner, "autostart", lambda: started.append(1) or True)
        monkeypatch.setattr(agent_runner, "get_runner", lambda: FakeRunner())
        res = engine_switch.apply({"translation_engine": "model", "second_engine": "refused"},
                                  {"translation_engine": "model", "second_engine": "standby"})
        assert res["runner_started"] and started
        res = engine_switch.apply({"translation_engine": "model", "second_engine": "both"},
                                  {"translation_engine": "model", "second_engine": "off"})
        assert res["runner_stopping"] and stopped
