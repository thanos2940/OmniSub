"""Runner settings: model names per engine, and the state file under concurrent saves."""
import json
import threading

from services import agent_runner
from services.agent_runner import DEFAULT_CONFIG, AgentRunner, RunnerConfig


def test_antigravity_keeps_its_default_models():
    cfg = RunnerConfig({**DEFAULT_CONFIG})
    assert cfg["model"] == DEFAULT_CONFIG["model"]
    assert cfg["fallback_models"] == DEFAULT_CONFIG["fallback_models"]


def test_another_engine_does_not_inherit_antigravity_model_names():
    """`claude --model gemini-3.8-flash-low` fails: those names only exist in Antigravity."""
    for engine in ("claude", "gemini"):
        cfg = RunnerConfig({**DEFAULT_CONFIG, "engine": engine})
        assert cfg["model"] == "", engine
        assert cfg["fallback_models"] == [], engine


def test_a_chosen_model_is_kept_for_another_engine():
    cfg = RunnerConfig({**DEFAULT_CONFIG, "engine": "claude", "model": "claude-opus-5-5",
                        "fallback_models": ["claude-haiku-5-5"]})
    assert cfg["model"] == "claude-opus-5-5"
    assert cfg["fallback_models"] == ["claude-haiku-5-5"]


def test_concurrent_saves_leave_a_valid_state_file_and_no_temp_files(tmp_path, monkeypatch, caplog):
    state = tmp_path / "agent_runner.json"
    runner = AgentRunner.__new__(AgentRunner)
    runner.lock = threading.RLock()
    runner.enabled = True
    runner.config = RunnerConfig({**DEFAULT_CONFIG})
    runner.pauses = {}
    runner.status = "running"
    runner.message = ""
    monkeypatch.setattr(AgentRunner, "_state_file", lambda self: state)

    def worker(n):
        for i in range(40):
            with runner.lock:
                runner.pauses[f"model-{n}-{i % 5}"] = {"until": "x"}
            runner._save()

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    data = json.loads(state.read_text(encoding="utf-8"))
    assert data["status"] == "running" and len(data["pauses"]) == 30
    assert [p.name for p in tmp_path.iterdir() if p.is_file()] == ["agent_runner.json"]
    assert "Could not save the runner state" not in caplog.text   # no save was dropped
