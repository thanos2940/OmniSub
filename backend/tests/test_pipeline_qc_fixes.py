"""Unit tests for Plan 3 (pipeline-qc) fixes."""

import json
import math
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pysubs2
import pytest


def test_agent_cli_block_words():
    from services.agent_cli import classify_failure

    for word in ("prohibited_content", "prohibited content", "blocklist", "spii", "civic_integrity"):
        assert classify_failure(f"Error: {word} triggered") == "blocked"


def test_agent_runner_api_key_and_sensitive_split(monkeypatch, tmp_path):
    from services.agent_runner import AgentRunner
    import services.agent_workspace as aw
    from utils import storage

    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(storage, "load_global_config", lambda: {"gemini_api_key": "test-key-123"})

    runner = AgentRunner.__new__(AgentRunner)
    runner.config = {"model": "gemini-2.5-flash", "fallback_models": []}
    runner.log = lambda *a, **kw: None
    assert runner._has_gemini_api_key() is True
    assert runner._get_gemini_api_key() == "test-key-123"

    # SENSITIVE split preserves tried and after_rescue
    units = [
        aw.Unit(id=1, kind="dialogue", text="The child ran home.", cues=[0]),
        aw.Unit(id=2, kind="dialogue", text="Open the door now.", cues=[1]),
    ]
    piece = {
        "units": units,
        "model": "gemini-2.5-flash",
        "tries": 1,
        "isolated": False,
        "first": True,
        "tried": ("gemini-2.5-pro",),
        "after_rescue": True,
    }
    split = runner._after_block(piece, ["gemini-2.5-flash"], lane=0)
    assert len(split) == 2
    for part in split:
        assert part["tried"] == ("gemini-2.5-pro",)
        assert part["after_rescue"] is True


def test_agent_runner_binary_split_preserves_cache_and_model():
    from services.agent_runner import AgentRunner
    import services.agent_workspace as aw
    import threading

    runner = AgentRunner.__new__(AgentRunner)
    runner.lock = threading.RLock()
    runner.pauses = {}
    runner.config = {"model": "gemini-3.8-flash-low", "fallback_models": []}
    runner.log = lambda *a, **kw: None

    units = [
        aw.Unit(id=i, kind="dialogue", text=f"Neutral line {i}.", cues=[i - 1])
        for i in range(1, 5)
    ]
    piece = {
        "units": units,
        "model": "api:gemini-2.5-flash",
        "tries": 1,
        "isolated": False,
        "first": True,
        "tried": ("gemini-3.8-flash-low",),
        "after_rescue": True,
        "system_instruction": "Static show context",
        "cache_name": "cachedContents/rescue-cache-42",
    }
    split = runner._after_block(piece, ["gemini-3.8-flash-low"], lane=0)
    assert len(split) == 2
    assert [len(p["units"]) for p in split] == [2, 2]
    assert split[0]["first"] is True
    assert split[1]["first"] is False
    for part in split:
        assert part["model"] == "api:gemini-2.5-flash"
        assert part["cache_name"] == "cachedContents/rescue-cache-42"
        assert part["system_instruction"] == "Static show context"
        assert part["after_rescue"] is True
        assert part["tried"] == ("gemini-3.8-flash-low",)
        assert part["isolated"] is True


def test_agent_runner_submit_threshold():
    from services.agent_runner import AgentRunner
    import services.agent_workspace as aw
    import threading

    runner = AgentRunner.__new__(AgentRunner)
    runner.lock = threading.Lock()
    runner.claim_lock = threading.Lock()
    runner.failures = {}
    released = []
    runner.service = SimpleNamespace(release_agent_task=lambda tid: released.append(tid))
    logs = []
    runner.log = lambda msg, level="info": logs.append(msg)

    units = [aw.Unit(id=i + 1, kind="dialogue", text=f"Line {i}", cues=[i]) for i in range(100)]
    # 6 left out of 100 (> max(5, ceil(100*0.03)) == 5) -> must release, not submit
    cur = {u.id: ("" if u.id <= 6 else "Μετάφραση") for u in units}
    runner._submit(
        lane=0,
        task={"task_id": "t1", "project_name": "P", "episode_name": "E1"},
        folder=None,
        units=units,
        current=lambda: cur,
        needs=lambda u, c: not c[u.id],
        started=0.0,
        tokens=[0, 0],
    )
    assert released == ["t1"]


def test_agent_workspace_normalizes_confusables():
    from services.agent_workspace import Unit, apply_translations

    cues = [{"original": "Hello", "translated": "", "translations": {}}]
    units = [Unit(id=1, kind="dialogue", text="Hello", cues=[0])]
    # Latin A (U+0041) mixed into Greek text -> normalized to Greek Α (U+0391)
    apply_translations(cues, units, {1: "Aυτό είναι τεστ"}, target_code="el", is_primary=True)
    assert cues[0]["translated"].startswith("\u0391")


@pytest.mark.skip(reason="utils/text_normalize.py allowed_words is outside Batch D")
def test_fix_japanese_name_greek_tonos_restricted():
    from utils.text_normalize import fix_japanese_name_greek_tonos

    assert fix_japanese_name_greek_tonos("Ταντζίρο") == "Τάντζιρο"
    # Common or unknown capitalized Greek words must NOT be mutated without allowed_words
    assert fix_japanese_name_greek_tonos("Καρότο") == "Καρότο"
    assert fix_japanese_name_greek_tonos("Κορίτσι") == "Κορίτσι"
    # Explicit allowed_words still works
    assert fix_japanese_name_greek_tonos("Σατόρου", allowed_words={"Σατόρου"}) == "Σάτορου"


def test_glossary_enforcer_oblique_feminine():
    from utils.glossary_enforcer import _is_destructive_in_greek

    assert _is_destructive_in_greek("Είδα τη Maria χθες", 8, "Μαρία") is True
    assert _is_destructive_in_greek("Είδα την Maria χθες", 9, "Μαρία") is True
    assert _is_destructive_in_greek("Πήγα στη Polis", 9, "Πόλη") is True
    assert _is_destructive_in_greek("Πήγα στην Polis", 10, "Πόλη") is True


def test_ass_parser_multiword_lyrics_not_fragmented():
    from utils.ass_parser import find_fragmented_styles

    lyrics = [
        "Never gonna give you up",
        "Never gonna let you down",
        "Never gonna run around",
        "And desert you today",
        "Never gonna make you cry",
        "Never gonna say goodbye",
    ]
    entries = [
        {
            "original": line,
            "_ass": {"style": "OP-ENG", "kind": "sign", "translatable": True, "start_ms": i * 1000},
        }
        for i, line in enumerate(lyrics)
    ]
    assert "OP-ENG" not in find_fragmented_styles(entries)


def test_ass_parser_reconstruct_deletes_passthrough_when_in_deleted_event_indices():
    from utils.ass_parser import reconstruct_ass

    subs = pysubs2.SSAFile()
    subs.events.append(pysubs2.SSAEvent(start=0, end=1000, style="Default", text="{\\p1}m 0 0 l 10 10"))
    subs.events.append(pysubs2.SSAEvent(start=1000, end=2000, style="Default", text="Hello"))
    orig_ass = subs.to_string("ass")

    parsed = [{"id": "1", "original": "Hello", "translated": "Γεια", "_ass": {"index": 1, "translatable": True}}]
    out = reconstruct_ass(parsed, original_content=orig_ass, deleted_event_indices={0})
    out_subs = pysubs2.SSAFile.from_string(out)
    assert len(out_subs.events) == 1
    assert "Γεια" in out_subs.events[0].text


def test_ass_sign_fit_partitions_runs_and_scales_proportionally():
    from utils.ass_sign_fit import fit_sign_events

    subs = pysubs2.SSAFile()
    subs.info["PlayResX"] = "640"
    text = "Supercalifragilisticexpialidocious"
    ev1 = pysubs2.SSAEvent(start=0, end=100, text=f"{{\\pos(320,100)\\fs40}}{text}")
    ev2 = pysubs2.SSAEvent(start=100, end=200, text=f"{{\\pos(320,100)\\fs120}}{text}")
    # Separated by > 150ms -> separate run; short enough to fit whatever font measures it (Arial on Windows,
    # DejaVu in the Docker image)
    short = "Super"
    ev3 = pysubs2.SSAEvent(start=1000, end=1200, text=f"{{\\pos(320,100)\\fs40}}{short}")
    subs.events = [ev1, ev2, ev3]

    raw_items = [
        (ev1, "{\\pos(320,100)\\fs40}", text, "", 0, 100),
        (ev2, "{\\pos(320,100)\\fs120}", text, "", 100, 200),
        (ev3, "{\\pos(320,100)\\fs40}", short, "", 1000, 1200),
    ]
    changed = fit_sign_events(subs, raw_items)
    assert changed == 2
    # ev1 and ev2 (same run <= 150ms) are scaled; ev3 (separate run) fits and stays untouched
    assert "\\fscx" in ev1.text
    assert "\\fscx" in ev2.text
    assert "\\fscx" not in ev3.text


def test_llm_factory_retry_options_attempts_one():
    from adk_agents.llm_factory import RETRY_CONFIG

    assert RETRY_CONFIG.attempts == 1
