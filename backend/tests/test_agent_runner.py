"""
Direct agent runner
===================
The runner translates queued episodes through an agent CLI with one prompt per episode (or
part), all context inline, and submits through the normal agent path. These tests drive it
with ``fake_agent_cli.py`` (a stand-in for Antigravity's ``agy``: no network, no quota) and
pin the behaviour that makes it safe to leave running: replies that lose their place are put
back in order, quota stops switch to the fallback model, safety refusals go to another model
family, and only one Omnisub process runs the queue at a time.
"""

import json
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from utils import event_broadcaster, glossary_judgment, storage
from utils.translation_queue import TranslationQueue, KIND_EXTRACTION, KIND_TRANSLATION, PRIORITY_MANUAL
from services.agent_task_service import AgentTaskService
from services import agent_cli, agent_prompts as ap, agent_runner, agent_workspace as aw
from services.agent_runner import AgentRunner, clean_config

FAKE = [sys.executable, str(Path(__file__).with_name("fake_agent_cli.py"))]

LINES = [
    "Where were you last night?", "I was at the station, waiting for Johnny.", "He never came.",
    "That's not like him at all.", "I know. I called him three times.", "Did he answer?",
    "No. His phone was off.", "We should go to his place.", "It's late. Let's wait until morning.",
    "Fine, but I'm not sleeping.", "Neither am I.", "Look! There's someone at the door.",
]


@pytest.fixture(autouse=True)
def empty_queue():
    def wipe():
        with TranslationQueue()._conn() as conn:
            conn.execute("DELETE FROM translation_queue")
            conn.commit()
    wipe()
    yield
    wipe()


@pytest.fixture(autouse=True)
def no_bootstrap(monkeypatch):
    """The show-context request before a first episode is its own test class; elsewhere it would add a prompt
    to every count (``bootstrap=True`` turns it on for a run)."""
    monkeypatch.setitem(agent_runner.DEFAULT_CONFIG, "bootstrap", False)


@pytest.fixture(autouse=True)
def fake_env(monkeypatch, tmp_path):
    for var in ("FAKE_AGY_SKIP_AT", "FAKE_AGY_QUOTA_MODELS", "FAKE_AGY_BLOCK_MODELS", "FAKE_AGY_BLOCK_WORD",
                "FAKE_AGY_CUT", "FAKE_AGY_LINGER", "FAKE_AGY_STALL", "FAKE_AGY_REVIEW"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("FAKE_AGY_LOG", str(tmp_path / "calls"))
    storage.save_global_config({"tm_enabled": False})  # no embedding model in these tests


def _api_answers(prompt):
    """What the Gemini API would answer: like the fake CLI, ``N| Ελ: English`` per line asked."""
    out, inside = [], False
    for line in prompt.splitlines():
        if line.startswith("## "):
            inside = (line.startswith("## Lines to translate") or line.startswith("## Lines to fix")
                      or line.startswith("## Line to translate"))
            continue
        m = re.match(r"^(\d+)\| (.*)$", line) if inside else None
        if m:
            out.append(f"{m.group(1)}| Ελ: {m.group(2)}")
    return "\n".join(out)


@pytest.fixture(autouse=True)
def gemini_api(monkeypatch):
    """The refused-lines rescue never reaches the real Gemini API: by default it answers like an API
    that cannot be reached; ``gemini_api["answer"] = True`` makes it translate. Calls are recorded."""
    state = {"answer": False, "calls": []}

    def fake(self, model, prompt, project, episode):
        state["calls"].append({"model": model, "prompt": prompt})
        if not state["answer"]:
            return agent_cli.Reply(failure="error", message="no Gemini API in tests")
        return agent_cli.Reply(text=_api_answers(prompt), seconds=0.01)

    monkeypatch.setattr(AgentRunner, "_api_call", fake)
    return state


def _cues(lines, start=1000):
    cues, t = [], start
    for i, text in enumerate(lines):
        a, b = t, t + 1800
        cues.append({"index": i + 1, "start": f"00:{a // 60000:02d}:{a // 1000 % 60:02d},{a % 1000:03d}",
                     "end": f"00:{b // 60000:02d}:{b // 1000 % 60:02d},{b % 1000:03d}", "original": text})
        t = b + 300
    return cues


def _show(name="Runner Show", episodes=("S01E01",), lines=LINES):
    storage.create_project(name, {"show_name": name, "target_language": "Greek"})
    ids = []
    for ep in episodes:
        storage.save_episode(name, ep, _cues(lines))
        ids.append(TranslationQueue().enqueue(project_name=name, episode_name=ep, priority=PRIORITY_MANUAL,
                                              kind=KIND_TRANSLATION))
    return ids


def _run(tmp_path, **config):
    service = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")
    runner = AgentRunner(service=service, exe_override={"antigravity": FAKE}, state_dir=tmp_path / "state")
    runner.start({"lanes": 1, **config})
    for t in list(runner.threads):
        t.join(timeout=120)
    assert not runner.running(), "the runner did not finish"
    return runner


def _greek(project="Runner Show", episode="S01E01"):
    return [(c["original"], (c.get("translations") or {}).get("el")) for c in storage.load_episode_data(project, episode)]


def _log(runner):
    return "\n".join(e["text"] for e in runner.info()["log"])


def _prompts(tmp_path):
    return [p.read_text(encoding="utf-8") for p in sorted((tmp_path / "calls").glob("call_*.txt"))]


def _runner(tmp_path):
    return AgentRunner(service=AgentTaskService(tasks_dir=tmp_path / "agent_tasks"),
                       exe_override={"antigravity": FAKE}, state_dir=tmp_path / "state")


def _join(runner, timeout=60):
    for t in list(runner.threads):
        t.join(timeout=timeout)
    assert not runner.running(), "the runner did not finish"


def _wait(condition, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.05)
    return False


def _record_events(monkeypatch):
    """Everything the runner and the service broadcast, as (type, data)."""
    events = []
    monkeypatch.setattr(event_broadcaster, "broadcast_event", lambda kind, data=None: events.append((kind, dict(data or {}))))
    return events


def _status_events(events):
    return [(d["status"], d["message"]) for kind, d in events if kind == "agent_runner"]


# ===========================================================================
# 1. Prompts and replies
# ===========================================================================

class TestReplies:

    def test_parse_reply_reads_answers_summary_guide_and_terms(self):
        reply = "\n".join([
            "Here you go:", "```", "1| Πού ήσουν;", "2| Στον σταθμό.", "7| stray", "```",
            "S| Ο Τζόνι χάνεται.", "S| Τον ψάχνουν.", "G| Δράμα.",
            "+ Johnny | Τζόνι | character | masculine", "+ Load | Φόρτωση | other | feminine | the menu command",
        ])
        parsed = ap.parse_reply(reply, allowed={1, 2})
        assert parsed["answers"] == {1: "Πού ήσουν;", 2: "Στον σταθμό."}
        assert parsed["extra"] == 1
        assert parsed["summary"] == "Ο Τζόνι χάνεται. Τον ψάχνουν."
        assert parsed["guide"] == "Δράμα."
        assert parsed["terms"][0] == {"term": "Johnny", "translation": "Τζόνι", "type": "character", "gender": "masculine"}
        assert parsed["terms"][1]["sense"] == "the menu command"

    def test_two_line_cue_answered_on_two_lines_keeps_its_second_line(self):
        reply = "3| - Έρχεσαι;\n- Όχι.\n4| Καλά.\nThanks for reading!"
        parsed = ap.parse_reply(reply, allowed={3, 4}, two_line={3})
        assert parsed["answers"] == {3: "- Έρχεσαι;\n- Όχι.", 4: "Καλά."}

    def test_parse_reply_rejects_chatter_on_two_line_cues_and_keeps_three_line_sign_cards(self):
        # Unprefixed English chatter after a two-line cue (even if model emitted 1 line) must be rejected
        reply_chatter = "3| Γεια σου.\nDone."
        assert ap.parse_reply(reply_chatter, allowed={3}, two_line={3})["answers"] == {3: "Γεια σου."}

        reply_chatter_2 = "3| - Έρχεσαι;\n- Όχι.\nDone."
        assert ap.parse_reply(reply_chatter_2, allowed={3}, two_line={3})["answers"] == {3: "- Έρχεσαι;\n- Όχι."}

        # Genuine 3-line sign card keeps all 3 lines when line_counts={5: 3} and drops any 4th line / chatter
        sign_reply = "5| ΚΕΦΑΛΑΙΟ 1\nΤΟ ΤΑΞΙΔΙ\nΑΡΧΙΖΕΙ\nDone."
        parsed = ap.parse_reply(sign_reply, allowed={5}, line_counts={5: 3})
        assert parsed["answers"] == {5: "ΚΕΦΑΛΑΙΟ 1\nΤΟ ΤΑΞΙΔΙ\nΑΡΧΙΖΕΙ"}

    def test_parse_review_splits_compact_hash_notes_and_protects_source_hashes(self):
        # Missing space after/before ## must not leak reviewer notes into subtitle text
        parsed = ap.parse_review(
            "12| Γεια σου ##wrong gender\n13?| Πρόταση##unclear\n14| Καλώς ##",
            allowed={12, 13, 14},
        )
        assert parsed["fixes"] == {12: ("Γεια σου", "wrong gender"), 14: ("Καλώς", "")}
        assert parsed["flags"] == {13: ("Πρόταση", "unclear")}

        # When the source cue itself contains ##, preserve it and only split an extra trailing " ## " reason
        with_src = ap.parse_review(
            "12| Κωδικός ##42\n13| Κωδικός ##99 ## wrong code",
            allowed={12, 13},
            sources={12: "Code ##42", 13: "Code ##99"},
        )
        assert with_src["fixes"] == {
            12: ("Κωδικός ##42", ""),
            13: ("Κωδικός ##99", "wrong code"),
        }

    def test_review_prompt_uses_split_prompt_sections_with_on_screen_header(self):
        units = [
            aw.Unit(id=1, kind="dialogue", text="First line.", start_ms=1000, end_ms=2000),
            aw.Unit(id=2, kind="sign", text="CHAPTER ONE", start_ms=2500, end_ms=3500),
            aw.Unit(id=3, kind="dialogue", text="Second line.", start_ms=4000, end_ms=5000),
        ]
        cur = {1: "Πρώτη γραμμή.", 2: "ΚΕΦΑΛΑΙΟ ΕΝΑ", 3: "Δεύτερη γραμμή."}
        prompt = ap.review_prompt(
            "STATIC", title="Show — S01E01", glossary_lines=[], glossary_note="",
            characters="", units=units, current=cur,
        )
        assert "# On-screen text (1) — signs, titles, captions" in prompt
        body = prompt.split(ap.REVIEW_MARK, 1)[1]
        assert body.index("   EN: First line.") < body.index("   EN: Second line.")
        assert body.index("   EN: Second line.") < body.index("# On-screen text (1)")
        assert body.index("# On-screen text (1)") < body.index("   EN: CHAPTER ONE")

    def test_escaped_line_breaks_round_trip(self):
        assert ap.unescape(ap.escape("- Ready?\n- Yes.")) == "- Ready?\n- Yes."
        assert ap.parse_reply("1| Έτοιμος;\\nΝαι.", allowed={1})["answers"][1] == "Έτοιμος;\nΝαι."

    def test_write_answers_replaces_entries_and_can_clear(self):
        content = "# head\n1| Hello\nthere\n2| Bye\n"
        out = aw.write_answers(content, {1: "Γεια\nσου"})
        assert aw.parse_work_file(out)[0] == {1: "Γεια\nσου", 2: "Bye"}
        cleared = aw.write_answers(out, {2: ""}, clear=True)
        assert aw.parse_work_file(cleared)[0] == {1: "Γεια\nσου", 2: ""}

    def test_long_episodes_split_at_scene_changes(self):
        units = []
        t = 0
        for i in range(1, 101):
            gap = 8000 if i in (35, 70) else 500
            t += gap
            units.append(aw.Unit(id=i, kind="dialogue", text=f"line {i}", start_ms=t, end_ms=t + 1000))
            t += 1000
        units.append(aw.Unit(id=101, kind="sign", text="CHAPTER ONE"))
        chunks = AgentRunner._chunks(units, 40)
        assert [len(c) for c in chunks] == [34, 35, 32]
        assert chunks[-1][-1].kind == "sign"
        assert [u.id for c in chunks for u in c] == list(range(1, 102))

    def test_clean_config_bounds_and_types(self):
        cfg = clean_config({"lanes": "20", "fallback_models": "a, b,", "watch": "true", "nonsense": 1, "fix_rounds": -3})
        assert cfg == {"lanes": 8, "fallback_models": ["a", "b"], "watch": True, "fix_rounds": 0}
        with pytest.raises(ValueError):
            clean_config({"engine": "notepad"})

    def test_rescue_settings_are_cleaned(self):
        # whether refused lines go to the Gemini API is the global second_engine now; the runner keeps the model
        assert clean_config({"api_rescue": "false", "rescue_model": " gemini-x "}) == {"rescue_model": "gemini-x"}

    def test_every_prompt_says_what_the_job_is(self):
        static = ap.static_part("Greek", "", "")
        assert ap.JOB_CONTEXT in static
        assert static.index(ap.JOB_CONTEXT) < static.index("## Answer format")

    def test_set_aside_lines_get_the_translated_lines_around_them(self):
        units = [aw.Unit(id=i, kind="dialogue", text=f"line {i}", start_ms=i * 1000, end_ms=i * 1000 + 500)
                 for i in range(1, 7)]
        cur = {1: "γραμμή 1", 2: "γραμμή 2", 3: "", 4: "γραμμή 4", 5: "", 6: "γραμμή 6"}

        def needs(u, c):
            return not c.get(u.id)

        around = AgentRunner._around_done(units, [units[2], units[4]], cur, needs)
        assert around[3] == ([("line 1", "γραμμή 1"), ("line 2", "γραμμή 2")], [("line 4", "γραμμή 4")])
        assert around[5] == ([("line 2", "γραμμή 2"), ("line 4", "γραμμή 4")], [("line 6", "γραμμή 6")])

    def test_model_aware_default_chunk_lines_and_480_line_split(self, tmp_path, monkeypatch):
        from adk_agents import llm_factory

        assert agent_runner.recommended_chunk_lines("gemini-3.8-flash-low") == 450
        assert agent_runner.recommended_chunk_lines("api:gemini-2.5-flash") == 450
        assert agent_runner.recommended_chunk_lines("gemini-3.8-pro") == 300
        assert agent_runner.recommended_chunk_lines("claude-sonnet-5-5-low") == 300
        assert agent_runner.recommended_chunk_lines("ollama/llama3") == 70

        monkeypatch.setattr(llm_factory, "get_recommended_chunk_size", lambda _m: 10)
        assert agent_runner.recommended_chunk_lines("tiny-model") == 40
        monkeypatch.setattr(llm_factory, "get_recommended_chunk_size", lambda _m: 999)
        assert agent_runner.recommended_chunk_lines("huge-model") == 600
        monkeypatch.undo()

        # 480-line episode with scene breaks every 80 lines
        units = []
        t = 0
        for i in range(1, 481):
            t += 10000 if (i > 1 and (i - 1) % 80 == 0) else 500
            units.append(aw.Unit(id=i, kind="dialogue", text=f"Line {i}", start_ms=t, end_ms=t + 1000))
            t += 1000

        runner = _runner(tmp_path)
        assert runner.config["model"] == "gemini-3.8-flash-low"
        assert runner.config["chunk_lines"] is None
        assert runner._chunk_lines("gemini-3.8-flash-low") == 450
        assert [len(c) for c in runner._chunks(units, runner._chunk_lines("gemini-3.8-flash-low"))] == [320, 160]

        # Explicit chunk_lines overrides the model default
        runner.config["chunk_lines"] = 250
        assert runner._chunk_lines("gemini-3.8-flash-low") == 250
        assert [len(c) for c in runner._chunks(units, runner._chunk_lines("gemini-3.8-flash-low"))] == [160, 160, 160]

    def test_failures_are_classified(self):
        assert agent_cli.classify_failure('AGY_ERROR: {"status": "RESOURCE_EXHAUSTED", "error_code": 429, '
                                          '"message": "quota exhausted"}') == "quota"
        assert agent_cli.classify_failure("blocked by the content safety filter") == "blocked"
        assert agent_cli.classify_failure("Please run /login") == "auth"
        assert agent_cli.classify_failure("HTTP 503 overloaded") == "rate"
        assert agent_cli.parse_wait("Your quota will reset after 1h2m3s.") == 3723


# ===========================================================================
# 2. Running the queue
# ===========================================================================

class TestRunner:

    def test_translates_submits_and_keeps_summary_guide_and_terms(self, tmp_path):
        (qid,) = _show()
        runner = _run(tmp_path)
        assert runner.status == "done"
        assert all(t == f"Ελ: {s}" for s, t in _greek())
        assert TranslationQueue().get_item(qid)["status"] == "completed"
        from utils.episode_summaries import EpisodeSummaryManager
        assert "Τζόνι" in EpisodeSummaryManager("Runner Show").get_summary("S01E01")
        meta = storage.load_project_metadata("Runner Show")
        assert [t["term"] for t in meta["glossary"]["terms"]] == ["Johnny"]
        assert meta["context_guide"].startswith("Μια ήσυχη")
        assert runner.session["episodes"] == 1 and runner.session["lines"] == len(LINES)
        assert len(_prompts(tmp_path)) == 1  # one prompt for the whole episode

    def test_reply_that_skipped_a_line_is_put_back_in_order(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_AGY_SKIP_AT", "4")
        _show()
        runner = _run(tmp_path)
        assert all(t == f"Ελ: {s}" for s, t in _greek())  # every answer on its own line
        assert "lost its place at line 4" in _log(runner)
        prompts = _prompts(tmp_path)
        assert len(prompts) == 2 and "## Lines to fix" in prompts[1]

    def test_used_up_quota_pauses_the_group_and_uses_the_fallback(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_AGY_QUOTA_MODELS", "gemini")
        _show()
        runner = _run(tmp_path)
        assert all(t == f"Ελ: {s}" for s, t in _greek())
        assert "gemini-3.8-flash-low" in runner.pauses
        assert all(p.startswith("model: claude-sonnet-5-5-low") for p in _prompts(tmp_path))
        saved = json.loads((tmp_path / "state" / "agent_runner.json").read_text(encoding="utf-8"))
        assert "gemini-3.8-flash-low" in saved["pauses"]  # pauses survive a restart

    def test_quota_error_without_a_report_still_switches_models(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_AGY_QUOTA_MODELS", "gemini")
        monkeypatch.setattr(agent_cli, "antigravity_quota", lambda exe: None)  # no quota report available
        _show()
        runner = _run(tmp_path)
        assert all(t == f"Ελ: {s}" for s, t in _greek())
        assert runner.session["quota_hits"] == 1
        assert "reset time from the error" in _log(runner)

    def test_safety_refusal_goes_to_another_model_family(self, tmp_path, monkeypatch, gemini_api):
        monkeypatch.setenv("FAKE_AGY_BLOCK_MODELS", "gemini")
        monkeypatch.setenv("FAKE_AGY_BLOCK_WORD", "phone")
        _show()
        runner = _run(tmp_path)
        assert all(t == f"Ελ: {s}" for s, t in _greek())
        log = _log(runner)
        assert len(gemini_api["calls"]) == 1 and "the Gemini API did not translate" in log  # tried first
        assert "trying claude-sonnet-5-5-low" in log

    def test_refused_part_is_set_aside_and_sent_to_the_gemini_api_at_the_end(self, tmp_path, monkeypatch, gemini_api):
        monkeypatch.setenv("FAKE_AGY_BLOCK_MODELS", "gemini")
        monkeypatch.setenv("FAKE_AGY_BLOCK_WORD", "phone")
        gemini_api["answer"] = True
        (qid,) = _show()
        runner = _run(tmp_path, rescue_model="gemini-test-model")
        assert all(t == f"Ελ: {s}" for s, t in _greek())
        assert TranslationQueue().get_item(qid)["status"] == "completed"
        log = _log(runner)
        assert "set aside" in log and f"sending the {len(LINES)} refused line(s)" in log
        assert "retrying once" not in log and "splitting" not in log  # no crawl through the refusal
        assert len(_prompts(tmp_path)) == 1  # the CLI saw the episode once; the API took the refused part
        (call,) = gemini_api["calls"]
        assert call["model"] == "gemini-test-model"
        assert f"## Lines to translate ({len(LINES)})" in call["prompt"] and "## About this job" in call["prompt"]

    def test_lines_that_came_through_before_the_filter_cut_in_are_kept(self, tmp_path, monkeypatch, gemini_api):
        monkeypatch.setenv("FAKE_AGY_BLOCK_MODELS", "gemini")
        monkeypatch.setenv("FAKE_AGY_BLOCK_WORD", "phone")
        monkeypatch.setenv("FAKE_AGY_CUT", "1")
        gemini_api["answer"] = True
        _show()
        runner = _run(tmp_path)
        assert all(t == f"Ελ: {s}" for s, t in _greek())
        assert "cut the reply off after 6 line(s); keeping the first 5" in _log(runner)
        (call,) = gemini_api["calls"]
        assert "## Lines to translate (7)" in call["prompt"]  # line 6 (perhaps cut mid-line) to 12

    def test_without_a_gemini_api_key_refused_lines_go_to_the_other_family_at_the_end(self, tmp_path, monkeypatch,
                                                                                      gemini_api):
        monkeypatch.setenv("FAKE_AGY_BLOCK_MODELS", "gemini")
        monkeypatch.setenv("FAKE_AGY_BLOCK_WORD", "phone")
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        _show()
        runner = _run(tmp_path)
        assert all(t == f"Ελ: {s}" for s, t in _greek())
        assert gemini_api["calls"] == []
        assert f"sending the {len(LINES)} refused line(s) of Runner Show — S01E01 to claude-sonnet-5-5-low" in _log(runner)
        assert [p.splitlines()[0] for p in _prompts(tmp_path)] == ["model: gemini-3.8-flash-low",
                                                                   "model: claude-sonnet-5-5-low"]

    def test_rescue_switched_off_narrows_the_refusal_down_on_the_spot(self, tmp_path, monkeypatch, gemini_api):
        monkeypatch.setenv("FAKE_AGY_BLOCK_MODELS", "gemini")
        monkeypatch.setenv("FAKE_AGY_BLOCK_WORD", "phone")
        _show()
        storage.save_global_config({"second_engine": "off"})
        runner = _run(tmp_path, fallback_models=[])
        assert gemini_api["calls"] == [] and "set aside" not in _log(runner)
        greek = dict(_greek())
        assert greek["No. His phone was off."] is None
        assert all(t == f"Ελ: {s}" for s, t in greek.items() if "phone" not in s)

    def test_refused_line_without_a_fallback_stays_a_gap(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_AGY_BLOCK_MODELS", "gemini")
        monkeypatch.setenv("FAKE_AGY_BLOCK_WORD", "phone")
        (qid,) = _show()
        runner = _run(tmp_path, fallback_models=[])
        greek = dict(_greek())
        assert greek["No. His phone was off."] is None  # never saved as English
        assert all(t == f"Ελ: {s}" for s, t in greek.items() if "phone" not in s)
        assert TranslationQueue().get_item(qid)["status"] == "completed"
        meta = storage.load_episode_metadata("Runner Show", "S01E01")
        assert meta["translation_gaps"]["dialogue"] == 1  # the audit will find it
        assert "stays untranslated" in _log(runner)

    def test_stops_after_the_requested_number_of_episodes(self, tmp_path):
        first, second = _show(episodes=("S01E01", "S01E02"))
        runner = _run(tmp_path, max_episodes=1)
        assert runner.status == "stopped" and "requested 1" in runner.message
        assert TranslationQueue().get_item(first)["status"] == "completed"
        assert TranslationQueue().get_item(second)["status"] == "pending"

    def test_episode_continues_with_story_so_far_and_gap_context(self, tmp_path):
        _show(episodes=("S01E01",))
        _run(tmp_path)
        # S01E02 is already translated except two lines: they get the translated lines around them
        cues = _cues(LINES)
        for i, c in enumerate(cues):
            if i not in (3, 8):
                c["translations"] = {"el": f"Ελ: {c['original']}"}
                c["translated"] = c["translations"]["el"]
        storage.save_episode("Runner Show", "S01E02", cues)
        TranslationQueue().enqueue(project_name="Runner Show", episode_name="S01E02", priority=PRIORITY_MANUAL,
                                   kind=KIND_TRANSLATION)
        _run(tmp_path)
        prompt = _prompts(tmp_path)[-1]
        assert "## Previous episodes" in prompt and "S01E01" in prompt
        assert "Around 1:" in prompt and "He never came. → Ελ: He never came." in prompt
        assert "## Lines to translate (2)" in prompt
        assert "S| " not in prompt.split("## After the lines")[-1]  # no summary from two lines
        assert all(t == f"Ελ: {s}" for s, t in _greek(episode="S01E02"))

    def test_resumes_its_own_half_done_episode_first(self, tmp_path):
        _show()
        service = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")
        claimed = service.prepare_task_workspace(None)
        folder = Path(claimed["workspace_dir"])
        manifest = service._read_manifest(folder)
        manifest["runner"] = {"engine": "antigravity"}
        service._write_manifest(folder, manifest)
        work = folder / aw.WORK_FILE
        work.write_text(aw.write_answers(work.read_text(encoding="utf-8"), {1: "Πού ήσουν χθες βράδυ;"}),
                        encoding="utf-8")
        runner = AgentRunner(service=service, exe_override={"antigravity": FAKE}, state_dir=tmp_path / "state")
        runner.start({"lanes": 1})
        for t in list(runner.threads):
            t.join(timeout=120)
        greek = _greek()
        assert greek[0][1] == "Πού ήσουν χθες βράδυ;"  # kept, not asked again
        assert "## Lines to translate (11)" in _prompts(tmp_path)[0]
        assert "(resumed)" in _log(runner)

    def test_only_one_process_runs_the_queue(self, tmp_path):
        state = tmp_path / "state"
        state.mkdir()
        (state / "agent_runner.pid").write_text(json.dumps({"pid": os.getppid()}), encoding="utf-8")
        runner = AgentRunner(service=AgentTaskService(tasks_dir=tmp_path / "agent_tasks"),
                             exe_override={"antigravity": FAKE}, state_dir=state)
        with pytest.raises(RuntimeError, match="another Omnisub process"):
            runner.start({"lanes": 1})
        assert not runner.running()

    def test_empty_queue_finishes_and_disables(self, tmp_path):
        runner = _run(tmp_path)
        assert runner.status == "done" and "queue is empty" in runner.message
        assert runner.enabled is False
        assert not (tmp_path / "state" / "agent_runner.pid").exists()

    def test_api_reports_and_validates(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        from main import app
        from services import agent_runner
        runner = AgentRunner(service=AgentTaskService(tasks_dir=tmp_path / "agent_tasks"),
                             exe_override={"antigravity": FAKE}, state_dir=tmp_path / "state")
        monkeypatch.setattr(agent_runner, "_runner", runner)
        client = TestClient(app)
        info = client.get("/api/agent/runner").json()
        assert info["status"] == "stopped" and info["config"]["engine"] == "antigravity"
        assert client.post("/api/agent/runner/start", json={"engine": "notepad"}).status_code == 400
        res = client.post("/api/agent/runner/start", json={"lanes": 1}).json()
        for t in list(runner.threads):
            t.join(timeout=60)
        assert res["config"]["lanes"] == 1
        assert client.get("/api/agent/runner").json()["status"] == "done"


# ===========================================================================
# 3. Claiming, progress numbers and status events
# ===========================================================================

class TestClaiming:

    def test_pending_items_come_in_claim_order_without_reading_episodes(self, tmp_path, monkeypatch):
        ids = _show("Order Show", episodes=("E1", "E2", "E3", "E4", "E5", "E6"))
        order = [  # (priority, created_at): the lowest priority number first, then the oldest
            (3, "2026-01-01T00:00:01+00:00"), (1, "2026-01-01T00:00:05+00:00"), (0, "2026-01-01T00:00:09+00:00"),
            (1, "2026-01-01T00:00:03+00:00"), (0, "2026-01-01T00:00:02+00:00"), (2, "2026-01-01T00:00:00+00:00"),
        ]
        q = TranslationQueue()
        with q._conn() as conn:
            for item_id, (priority, created) in zip(ids, order):
                conn.execute("UPDATE translation_queue SET priority = ?, created_at = ? WHERE id = ?",
                             (priority, created, item_id))
            conn.execute("UPDATE translation_queue SET status = 'running' WHERE id = ?", (ids[5],))  # E6 is claimed
            conn.commit()
        q.enqueue("Order Show", "E7", priority=0, kind=KIND_EXTRACTION)  # other kinds of work are not translations
        service = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")
        runner = AgentRunner(service=service, exe_override={"antigravity": FAKE}, state_dir=tmp_path / "state")
        heavy = [(i["id"], i["project_name"], i["episode_name"]) for i in service.list_pending_tasks()]
        monkeypatch.setattr(storage, "load_episode_metadata", lambda *a, **k: pytest.fail("episode metadata was read"))
        light = [(i["id"], i["project_name"], i["episode_name"]) for i in runner._pending_items()]
        assert light == heavy
        assert [episode for _, _, episode in light] == ["E5", "E3", "E4", "E2", "E1"]

    def test_run_now_item_is_claimed_before_everything_else(self, tmp_path):
        """Continue / Run Now leaves an item 'queued' at priority 10; the runner takes it first."""
        first, _, third = _show(episodes=("S01E01", "S01E02", "S01E03"))
        q = TranslationQueue()
        assert q.continue_item(third)
        assert q.get_item(third)["status"] == "queued"
        _run(tmp_path, max_episodes=1)
        assert q.get_item(third)["status"] == "completed"
        assert q.get_item(first)["status"] == "pending"

    def test_ignored_show_keeps_only_explicit_requests(self, tmp_path):
        manual, automatic = _show("Ignored Show", episodes=("E1", "E2"))
        q = TranslationQueue()
        with q._conn() as conn:  # a webhook item that was queued before the show was ignored
            conn.execute("UPDATE translation_queue SET priority = 0 WHERE id = ?", (automatic,))
            conn.commit()
        meta = storage.load_project_metadata("Ignored Show")
        meta["translation_priority"] = "ignored"
        storage.save_project_metadata("Ignored Show", meta)
        service = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")
        assert [i["id"] for i in service.list_pending_tasks()] == [manual]
        assert service._claim_from_queue()["id"] == manual
        assert q.get_item(automatic)["status"] == "cancelled"

    def test_claiming_does_not_list_every_pending_episode(self, tmp_path, monkeypatch):
        def boom(self):
            raise AssertionError("list_pending_tasks loads the metadata of every pending episode")
        monkeypatch.setattr(AgentTaskService, "list_pending_tasks", boom)
        first, second = _show(episodes=("S01E01", "S01E02"))
        runner = _run(tmp_path, per_show=1)
        assert runner.status == "done"
        assert TranslationQueue().get_item(first)["status"] == "completed"
        assert TranslationQueue().get_item(second)["status"] == "completed"

    def test_abandoned_claims_are_released_at_most_once_a_minute(self, tmp_path, monkeypatch):
        runner = _runner(tmp_path)
        calls = []
        monkeypatch.setattr(runner.service, "housekeeping", lambda: calls.append(1) or [])
        for _ in range(3):
            assert runner._next_task() is None  # nothing is queued
        assert len(calls) == 1
        runner._swept -= agent_runner.HOUSEKEEPING_SECONDS + 1
        assert runner._next_task() is None
        assert len(calls) == 2

    def test_a_shows_context_is_reused_until_its_glossary_or_guide_changes(self, tmp_path, monkeypatch):
        built = []

        class Counting(glossary_judgment.Matcher):
            def __init__(self, *args, **kwargs):
                built.append(1)
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(glossary_judgment, "Matcher", Counting)
        _show(episodes=("S01E01", "S01E02"))
        runner = _runner(tmp_path)

        def context(episode="S01E01", language="Greek"):
            return runner._context("Runner Show", episode, language, [], True, "el", True)

        first, second = context("S01E01"), context("S01E02")
        assert first["matcher"] is second["matcher"] and first["static"] == second["static"]
        assert len(built) == 1
        assert first["story"] == "" and second["whole"] is True  # the per-episode parts are still per episode

        meta = storage.load_project_metadata("Runner Show")  # a new glossary term
        meta["glossary"] = {"terms": [{"term": "Johnny", "translation": "Τζόνι", "type": "character"}]}
        storage.save_project_metadata("Runner Show", meta)
        with_term = context()
        assert with_term["matcher"] is not first["matcher"] and len(built) == 2
        assert [t["term"] for t in with_term["matcher"].find("Where is Johnny?")] == ["Johnny"]
        assert context()["matcher"] is with_term["matcher"] and len(built) == 2

        meta["context_guide"] = "A quiet drama about two friends."  # a context guide
        storage.save_project_metadata("Runner Show", meta)
        with_guide = context()
        assert with_guide["has_guide"] and "A quiet drama about two friends." in with_guide["static"]
        assert not with_term["has_guide"] and "A quiet drama" not in with_term["static"]
        assert len(built) == 3

        french = context(language="French")  # another target language is not served the Greek prompt
        assert "into French" in french["static"] and "into Greek" in with_guide["static"]
        assert len(built) == 4

        runner._shared[("Runner Show", "Greek")]["at"] -= agent_runner.CONTEXT_CACHE_SECONDS + 1
        assert context()["matcher"] is not with_guide["matcher"]  # and it is rebuilt after a few minutes
        assert len(built) == 5


class TestProgress:

    def test_info_reports_queue_length_throughput_and_eta_after_a_run(self, tmp_path):
        _show(episodes=("S01E01", "S01E02", "S01E03"))
        runner = _run(tmp_path, max_episodes=1)
        info = runner.info()
        assert info["pending"] == 2  # the other two are still queued
        assert info["session"]["episodes"] == 1 and info["session"]["lines"] == len(LINES)
        rates = info["throughput"]
        assert rates["active_minutes"] > 0 and rates["lines_per_min"] > 0 and rates["episodes_per_hour"] > 0
        # active_minutes is rounded to 3 decimals: for a run of a fraction of a second that alone is off by more
        # than 25%, so the tolerance grows with the rounding error.
        rel = 0.25 + 0.0005 / rates["active_minutes"]
        assert rates["lines_per_min"] == pytest.approx(len(LINES) / rates["active_minutes"], rel=rel)
        assert rates["episodes_per_hour"] == pytest.approx(60 / rates["active_minutes"], rel=rel)
        assert info["eta_minutes"] == pytest.approx(2 * rates["active_minutes"], abs=0.1)
        for lane in info["lanes"]:  # nothing in hand any more
            assert (lane["progress"], lane["units_done"], lane["units_total"]) == (None, 0, 0)

    def test_api_exposes_the_progress_numbers(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        from main import app
        _show(episodes=("S01E01", "S01E02"))
        runner = _runner(tmp_path)
        monkeypatch.setattr(agent_runner, "_runner", runner)
        client = TestClient(app)
        assert client.post("/api/agent/runner/start", json={"lanes": 1, "max_episodes": 1}).status_code == 200
        _join(runner, 120)
        body = client.get("/api/agent/runner").json()
        assert body["pending"] == 1
        assert set(body["throughput"]) == {"lines_per_min", "episodes_per_hour", "active_minutes"}
        assert body["throughput"]["lines_per_min"] > 0 and body["eta_minutes"] is not None
        assert body["lanes"] and all({"progress", "units_done", "units_total"} <= set(lane) for lane in body["lanes"])
        assert {"session", "started", "log_seq", "quota", "pauses"} <= set(body)  # what was there stays there

    def test_no_rates_before_the_first_episode_is_done(self, tmp_path):
        _show()
        info = _runner(tmp_path).info()
        assert info["pending"] == 1
        assert info["throughput"] == {"lines_per_min": None, "episodes_per_hour": None, "active_minutes": 0.0}
        assert info["eta_minutes"] is None

    def test_pending_count_is_read_every_few_seconds_and_after_the_runner_changes_the_queue(self, tmp_path):
        _show(episodes=("S01E01",))
        runner = _runner(tmp_path)
        assert runner.info()["pending"] == 1
        storage.save_episode("Runner Show", "S01E02", _cues(LINES))
        TranslationQueue().enqueue(project_name="Runner Show", episode_name="S01E02", priority=PRIORITY_MANUAL,
                                   kind=KIND_TRANSLATION)
        assert runner.info()["pending"] == 1  # cached
        runner._queue_changed()
        assert runner.info()["pending"] == 2

    def test_throughput_and_eta_are_per_active_minute(self, tmp_path):
        runner = _runner(tmp_path)
        runner.session.update(episodes=4, lines=1000)
        runner._active = 600.0  # ten minutes with a lane at work
        rates, eta = runner._rates(time.time(), pending=8)
        assert rates == {"lines_per_min": 100.0, "episodes_per_hour": 24.0, "active_minutes": 10.0}
        assert eta == 20.0  # 8 episodes of 250 lines at 100 lines a minute
        assert runner._rates(time.time(), pending=0)[1] == 0.0

    def test_only_time_with_a_lane_at_work_counts(self, tmp_path, monkeypatch):
        runner = _runner(tmp_path)
        clock = [1000.0]
        monkeypatch.setattr(agent_runner, "time", SimpleNamespace(time=lambda: clock[0]))
        runner.session.update(episodes=2, lines=400)
        runner._work_begin()  # lane 1 starts an episode at t=0
        clock[0] += 10
        runner._work_begin()  # lane 2 joins at t=10: the overlap counts once
        clock[0] += 20
        runner._work_end()    # lane 1 is done at t=30
        clock[0] += 10
        runner._work_end()    # lane 2 is done at t=40
        clock[0] += 3600      # an hour waiting for quota is not work
        rates, _ = runner._rates(clock[0], pending=0)
        assert rates == {"lines_per_min": 600.0, "episodes_per_hour": 180.0, "active_minutes": 0.667}
        runner._work_begin()  # an episode in hand counts as time spent so far
        clock[0] += 20
        assert runner._rates(clock[0], pending=0)[0]["active_minutes"] == 1.0

    def test_a_lane_reports_units_done_and_total_while_it_works(self, tmp_path, monkeypatch):
        _show()
        seen = {}
        real_chunk, real_submit = AgentRunner._chunk, AgentRunner._submit

        def chunk(self, *args, **kwargs):
            seen.setdefault("first_chunk", self.info()["lanes"][0])
            return real_chunk(self, *args, **kwargs)

        def submit(self, *args, **kwargs):
            seen["submit"] = self.info()["lanes"][0]
            return real_submit(self, *args, **kwargs)

        monkeypatch.setattr(AgentRunner, "_chunk", chunk)
        monkeypatch.setattr(AgentRunner, "_submit", submit)
        _run(tmp_path)
        n = len(LINES)
        start, end = seen["first_chunk"], seen["submit"]
        assert (start["units_done"], start["units_total"], start["progress"]) == (0, n, f"0/{n}")
        assert (end["units_done"], end["units_total"], end["progress"]) == (n, n, f"{n}/{n}")
        assert end["episode"] == "S01E01" and end["project"] == "Runner Show"

    def test_progress_advances_part_by_part(self, tmp_path, monkeypatch):
        _show(lines=[f"Line number {i} of one long scene." for i in range(1, 121)])
        seen = []
        real_chunk = AgentRunner._chunk

        def chunk(self, *args, **kwargs):
            lane = self.info()["lanes"][0]
            seen.append((lane["units_done"], lane["units_total"], lane["progress"]))
            return real_chunk(self, *args, **kwargs)

        monkeypatch.setattr(AgentRunner, "_chunk", chunk)
        _run(tmp_path, chunk_lines=40)  # parts of 50, 50 and 20 lines
        assert seen == [(0, 120, "0/120"), (50, 120, "50/120"), (100, 120, "100/120")]

    def test_a_resumed_episode_starts_with_its_finished_lines_counted(self, tmp_path, monkeypatch):
        _show()
        service = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")
        claimed = service.prepare_task_workspace(None)
        folder = Path(claimed["workspace_dir"])
        manifest = service._read_manifest(folder)
        manifest["runner"] = {"engine": "antigravity"}
        service._write_manifest(folder, manifest)
        work = folder / aw.WORK_FILE
        work.write_text(aw.write_answers(work.read_text(encoding="utf-8"),
                                         {1: "Πού ήσουν χθες βράδυ;", 2: "Στον σταθμό."}), encoding="utf-8")
        seen = []
        real_chunk = AgentRunner._chunk

        def chunk(self, *args, **kwargs):
            seen.append(self.info()["lanes"][0])
            return real_chunk(self, *args, **kwargs)

        monkeypatch.setattr(AgentRunner, "_chunk", chunk)
        runner = AgentRunner(service=service, exe_override={"antigravity": FAKE}, state_dir=tmp_path / "state")
        runner.start({"lanes": 1})
        _join(runner, 120)
        assert (seen[0]["units_done"], seen[0]["units_total"], seen[0]["progress"]) == (2, len(LINES), f"2/{len(LINES)}")


class TestStatusEvents:

    def test_a_finished_run_announces_running_then_done_once_each(self, tmp_path, monkeypatch):
        events = _record_events(monkeypatch)
        _show()
        _run(tmp_path)
        assert _status_events(events) == [("running", ""), ("done", "The queue is empty. Runner stopped.")]
        submitted = [d for kind, d in events if kind == "agent_runner_submitted"]
        assert [d["episode_name"] for d in submitted] == ["S01E01"]  # a submit is not a status change

    def test_reaching_the_episode_limit_announces_stopped(self, tmp_path, monkeypatch):
        events = _record_events(monkeypatch)
        _show(episodes=("S01E01", "S01E02"))
        _run(tmp_path, max_episodes=1)
        assert _status_events(events) == [("running", ""), ("stopped", "Finished the requested 1 episode(s).")]

    def test_waiting_for_quota_and_a_graceful_stop_are_announced(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_AGY_QUOTA_MODELS", "gemini")
        events = _record_events(monkeypatch)
        _show()
        runner = _runner(tmp_path)
        runner.start({"lanes": 2, "fallback_models": []})
        assert _wait(lambda: runner.status == "waiting"), runner.message
        assert "All models are paused" in runner.message
        runner.stop()
        _join(runner)
        statuses = _status_events(events)
        assert [s for s, _ in statuses] == ["running", "waiting", "stopping", "stopped"]
        assert "All models are paused" in statuses[1][1]
        assert statuses[2][1] == "Finishing the episodes in hand, then stopping."
        assert statuses[3][1] == "Stopped after finishing the episodes in hand."

    def test_a_watching_runner_announces_idle_and_running_again(self, tmp_path, monkeypatch):
        monkeypatch.setattr(agent_runner, "WATCH_SECONDS", 0.2)
        events = _record_events(monkeypatch)
        runner = _runner(tmp_path)
        runner.start({"lanes": 1, "watch": True})
        assert _wait(lambda: runner.status == "idle")
        _show()  # an episode arrives while it watches
        assert _wait(lambda: runner.session["episodes"] == 1 and runner.status == "idle")
        runner.stop(now=True)
        _join(runner)
        statuses = _status_events(events)
        assert [s for s, _ in statuses] == ["running", "idle", "running", "idle", "stopped"]
        assert statuses[1][1] == "The queue is empty — watching for new episodes."

    def test_starting_again_during_a_graceful_stop_announces_running(self, tmp_path, monkeypatch):
        # an idle lane that does not leave by itself while draining, so "start" meets a live runner
        monkeypatch.setattr(AgentRunner, "_sleep", lambda self, seconds: self.stop_event.wait(seconds))
        events = _record_events(monkeypatch)
        runner = _runner(tmp_path)
        runner.start({"lanes": 1, "watch": True})
        assert _wait(lambda: runner.status == "idle")
        runner.stop()
        assert runner.status == "stopping"
        runner.start()  # changed my mind: keep going
        assert runner.status == "running" and runner.enabled
        runner.stop(now=True)
        _join(runner)
        assert [s for s, _ in _status_events(events)] == ["running", "idle", "stopping", "running", "stopped"]

    def test_an_error_is_announced_once_even_when_two_lanes_fail(self, tmp_path, monkeypatch):
        events = _record_events(monkeypatch)
        monkeypatch.setattr(agent_cli, "call_model",
                            lambda *args, **kwargs: agent_cli.Reply(failure="auth", message="Please run /login"))
        _show(episodes=("S01E01", "S01E02"))
        runner = _run(tmp_path, lanes=2, per_show=2)
        assert runner.status == "error"
        statuses = _status_events(events)
        assert [s for s, _ in statuses] == ["running", "error"]
        assert "not signed in" in statuses[1][1]

    def test_stopping_an_idle_runner_still_answers_with_one_event(self, tmp_path, monkeypatch):
        events = _record_events(monkeypatch)
        runner = _runner(tmp_path)
        runner.stop()
        assert _status_events(events) == [("stopped", "Stopped.")]

    def test_lane_status_updates_are_sent_only_when_they_change_and_never_over_a_final_state(self, tmp_path, monkeypatch):
        events = _record_events(monkeypatch)
        runner = _runner(tmp_path)
        for message in ("back at 10:05", "back at 10:05", "back at 10:20"):
            runner._set_status("waiting", message)
        assert _status_events(events) == [("waiting", "back at 10:05"), ("waiting", "back at 10:20")]
        runner._finish("error", "broken", "error")
        runner._set_status("running", "")
        assert runner.status == "error"
        assert _status_events(events)[2:] == [("error", "broken")]


class TestNudge:
    """A watching runner sleeps a minute on an empty queue; a newly queued translation wakes it."""

    def test_nudge_ends_the_idle_wait(self, tmp_path):
        import threading
        runner = _runner(tmp_path)
        threading.Timer(0.2, runner.nudge).start()
        t0 = time.time()
        runner._idle_sleep(30)
        assert time.time() - t0 < 5

    def test_nudge_does_not_cut_a_quota_pause(self, tmp_path):
        import threading
        runner = _runner(tmp_path)
        threading.Timer(0.1, runner.nudge).start()
        t0 = time.time()
        runner._sleep(1.5)
        assert time.time() - t0 >= 1.4

    def test_enqueue_translation_nudges_a_running_runner(self, monkeypatch):
        from services import queue_service
        calls = []
        monkeypatch.setattr(agent_runner, "_runner", SimpleNamespace(enabled=True, nudge=lambda: calls.append(1)))
        queue_service.enqueue_translation("Nudge Show", "S01E01", PRIORITY_MANUAL, {})
        assert calls == [1]
        monkeypatch.setattr(agent_runner, "_runner", SimpleNamespace(enabled=False, nudge=lambda: calls.append(1)))
        queue_service.enqueue_translation("Nudge Show", "S01E02", PRIORITY_MANUAL, {})
        assert calls == [1]  # a stopped runner is left alone

    def test_enqueue_without_a_runner_does_not_create_one(self, monkeypatch):
        from services import queue_service
        monkeypatch.setattr(agent_runner, "_runner", None)
        queue_service.enqueue_translation("Nudge Show", "S01E03", PRIORITY_MANUAL, {})
        assert agent_runner._runner is None


def test_stored_retired_fallback_model_is_upgraded(tmp_path):
    """Antigravity dropped claude-sonnet-4-6; a runner saved with it uses Sonnet 5.5 instead."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "agent_runner.json").write_text(json.dumps(
        {"config": {"engine": "antigravity", "fallback_models": ["claude-sonnet-4-6", "gemini-3.8-flash-high"]}}),
        encoding="utf-8")
    runner = AgentRunner(service=AgentTaskService(tasks_dir=tmp_path / "t"), exe_override={"antigravity": FAKE},
                         state_dir=state)
    assert runner.config["fallback_models"] == ["claude-sonnet-5-5-low", "gemini-3.8-flash-high"]


def test_quota_is_not_asked_again_when_agy_has_no_quota_command(tmp_path, monkeypatch):
    """A CLI that runs /quota as a prompt spends a request each time: ask once, then stop."""
    calls = []
    monkeypatch.setattr(agent_cli, "antigravity_quota", lambda exe: calls.append(exe) or [])
    runner = AgentRunner(service=AgentTaskService(tasks_dir=tmp_path / "t"), exe_override={"antigravity": FAKE},
                         state_dir=tmp_path / "state")
    assert runner.quota_status(force=True) is None
    assert runner.quota_status(force=True) is None
    assert len(calls) == 1 and runner.quota_unsupported


def test_antigravity_quota_recognises_a_prompt_reply(monkeypatch):
    reply = '{"conversation_id":"x","status":"SUCCESS","response":"","usage":{"total_tokens":29728}}'
    monkeypatch.setattr(agent_cli.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=reply + "\n"))
    assert agent_cli.antigravity_quota(["agy"]) == []


def test_idle_lanes_do_not_stop_the_runner_while_another_lane_starts_an_episode(tmp_path, monkeypatch):
    """One episode, three lanes. The lane that claims it spends a moment on the show's bootstrap before it
    starts translating; the two idle lanes must not take that moment for an empty queue and stop the runner
    (which left the episode claimed and 'running' with nobody working on it)."""
    _show()
    real_bootstrap = AgentRunner._bootstrap

    def slow_bootstrap(self, *args, **kwargs):
        time.sleep(0.5)
        return real_bootstrap(self, *args, **kwargs)

    monkeypatch.setattr(AgentRunner, "_bootstrap", slow_bootstrap)
    runner = _run(tmp_path, lanes=3, fallback_models=[])
    assert all(el for _, el in _greek()), _log(runner)
    assert [i["status"] for i in TranslationQueue().get_all()] == ["completed"]


# ===========================================================================
# Crashes inside one episode
# ===========================================================================

class TestCrashes:
    """One episode going wrong (an episode that changed under its claim, an exception in the lane) is given
    back and counted; the other lanes and episodes carry on. Only a run of crashes stops the runner."""

    def _claim_for_runner(self, tmp_path, project, episode):
        service = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")
        prep = service.prepare_task_workspace(queue_item_id=TranslationQueue().get_all(limit=10)[0]["id"])
        assert prep["status"] == "claimed"
        folder = Path(prep["workspace_dir"])
        manifest = service._read_manifest(folder)
        manifest["runner"] = {"engine": "antigravity", "claimed_at": "2026-10-25T08:07:44"}
        service._write_manifest(folder, manifest)
        return prep

    def test_a_workspace_whose_episode_shrank_is_planned_again_not_crashed(self, tmp_path):
        _show(lines=LINES[:8])
        prep = self._claim_for_runner(tmp_path, "Runner Show", "S01E01")
        # The lazy ASS compaction / a re-import: fewer cues than the plan addresses.
        storage.save_episode("Runner Show", "S01E01", _cues(LINES[:3]))
        runner = _run(tmp_path)
        log = _log(runner)
        assert "changed since it was claimed" in log
        assert "unexpected error" not in log
        assert runner.status == "done"
        assert all(t == f"Ελ: {s}" for s, t in _greek()) and len(_greek()) == 3
        assert AgentTaskService(tasks_dir=tmp_path / "agent_tasks")._read_manifest(
            Path(prep["workspace_dir"])).get("status") == "released"

    def test_an_exception_in_one_episode_leaves_the_others_running(self, tmp_path, monkeypatch):
        _show(episodes=("S01E01", "S01E02"))
        original = AgentRunner._context

        def broken(self, project, episode, *args, **kwargs):
            if episode == "S01E01":
                raise RuntimeError("boom")
            return original(self, project, episode, *args, **kwargs)

        monkeypatch.setattr(AgentRunner, "_context", broken)
        runner = _run(tmp_path)
        assert runner.status == "done", runner.message
        assert all(t == f"Ελ: {s}" for s, t in _greek(episode="S01E02"))
        assert all(t is None for _, t in _greek(episode="S01E01"))
        log = _log(runner)
        assert "failed with an unexpected error (RuntimeError: boom)" in log
        assert "put back in the queue" in log   # the first attempt
        assert f"marked failed after {agent_runner.MAX_FAILURES} attempts" in log
        rows = {r["episode_name"]: r for r in TranslationQueue().get_all(limit=10)}
        # Given up visibly: failed with the reason (History shows it with a Retry), not pending for nobody.
        assert rows["S01E01"]["status"] == "failed"
        assert "gave up after 2 attempts" in rows["S01E01"]["last_error"] and "boom" in rows["S01E01"]["last_error"]
        assert rows["S01E02"]["status"] == "completed"
        assert runner.gave_up == 1 and runner.failures == {}   # a Retry starts counting again
        assert "1 episode(s) failed 2 times and are marked failed" in runner.message

    def test_a_run_of_crashes_stops_the_runner(self, tmp_path, monkeypatch):
        _show(episodes=tuple(f"S01E{n:02d}" for n in range(1, 7)))
        monkeypatch.setattr(AgentRunner, "_context", lambda self, *a, **k: (_ for _ in ()).throw(RuntimeError("always")))
        runner = _run(tmp_path)
        assert runner.status == "error"
        assert f"{agent_runner.MAX_CRASHES} unexpected errors in a row" in runner.message
        assert all(r["status"] == "pending" for r in TranslationQueue().get_all(limit=10))

    def test_a_restart_after_an_error_keeps_the_failure_counts(self, tmp_path):
        runner = _runner(tmp_path)
        runner.failures = {"q1": 2}
        runner.start({"lanes": 1}, resumed=True)
        _join(runner)
        assert runner.failures.get("q1") == 2
        runner.failures = {"q1": 2}
        runner.start({"lanes": 1})
        _join(runner)
        assert runner.failures == {}


class TestQuotaGroups:

    def test_group_of_prefers_the_specific_group_then_the_generic_one(self):
        argon = {"name": "Gemini 4 Argon", "description": "Gemini 4 Argon", "buckets": []}
        generic = {"name": "Gemini Models", "description": "Gemini models", "buckets": []}
        claude = {"name": "Claude and GPT models", "description": "", "buckets": []}
        for order in ([argon, generic, claude], [generic, argon, claude]):
            assert agent_cli.group_of("gemini-3.8-flash-low", order) is generic
            assert agent_cli.group_of("gemini-4-argon-high", order) is argon
            assert agent_cli.group_of("claude-sonnet-5-5-low", order) is claude
            assert agent_cli.group_of("gpt-5-mini", order) is claude
        assert agent_cli.group_of("gemini-3.8-flash-low", [argon]) is argon  # the only Gemini group there is
        assert agent_cli.group_of("llama-3", [argon, generic, claude]) is None


class TestHungCli:
    """A CLI that answered but never exits, or goes silent mid-answer, must not hold a lane until the
    30-minute hard timeout (2026-10-26: three agy processes finished their answers and never exited)."""

    def test_call_model_returns_once_the_result_arrives(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_AGY_LINGER", "60")
        monkeypatch.setattr(agent_cli, "EXIT_GRACE", 0.5)
        prompt = "## Lines to translate (1)\n1| Hello there.\n"
        started = time.time()
        reply = agent_cli.call_model("antigravity", FAKE, "gemini-3.8-flash-low", prompt, tmp_path,
                                     __import__("threading").Event())
        assert time.time() - started < 15
        assert reply.failure == "" and "1| Ελ: Hello there." in reply.text

    def test_a_cli_that_never_exits_does_not_hold_the_lane(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_AGY_LINGER", "60")
        monkeypatch.setattr(agent_cli, "EXIT_GRACE", 0.5)
        _show()
        started = time.time()
        runner = _run(tmp_path)
        assert time.time() - started < 60
        assert all(t == f"Ελ: {s}" for s, t in _greek())
        assert runner.status == "done"

    def test_a_silent_cli_is_stopped_and_its_streamed_answer_kept(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_AGY_STALL", "60")
        monkeypatch.setattr(agent_cli, "IDLE_TIMEOUT", 1)
        prompt = "## Lines to translate (2)\n1| Hello there.\n2| Bye.\n"
        started = time.time()
        reply = agent_cli.call_model("antigravity", FAKE, "gemini-3.8-flash-low", prompt, tmp_path,
                                     __import__("threading").Event())
        assert time.time() - started < 20
        assert reply.failure == ""
        assert "2| Ελ: Bye." in reply.text and "answer it had streamed is used" in reply.message



class TestReview:
    """The second pass (services/runner/review.py): a reviewer request per part; sure corrections replace the
    translation, unsure ones and every finding in "flag" mode go to the Review page; a failed review never
    holds the episode up."""

    def _review_prompts(self, tmp_path):
        return [p for p in _prompts(tmp_path) if "## The translation to check" in p]

    def test_off_sends_no_review(self, tmp_path):
        _show()
        _run(tmp_path, review="off")
        assert self._review_prompts(tmp_path) == []

    def test_a_clean_review_changes_nothing(self, tmp_path):
        _show()
        _run(tmp_path, review="fix")
        (prompt,) = self._review_prompts(tmp_path)
        assert "Where were you last night?" in prompt and "TR: Ελ: Where were you last night?" in prompt
        assert all(t == f"Ελ: {s}" for s, t in _greek())

    def test_sure_corrections_are_applied_and_noted(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_AGY_REVIEW", "fix:2,flag:5,english:7")
        _show()
        runner = _run(tmp_path, review="fix", review_max_pct=1.0)
        cues = storage.load_episode_data("Runner Show", "S01E01")
        assert cues[1]["translations"]["el"] == "Διορθωμένη γραμμή 2"
        assert "the speaker is a woman" in cues[1]["review_note"] and "Ελ: I was at the station" in cues[1]["review_note"]
        assert cues[4]["translations"]["el"] == f"Ελ: {LINES[4]}" and cues[4]["needs_review"]       # unsure: flagged
        assert "Ίσως γραμμή 5" in cues[4]["review_issues"]
        assert cues[6]["translations"]["el"] == f"Ελ: {LINES[6]}"                                     # English: ignored
        assert "suggested" not in (cues[6].get("review_issues") or "")
        assert "1 line(s) corrected, 1 flagged" in _log(runner)

    def test_flag_mode_changes_nothing_and_flags_everything(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_AGY_REVIEW", "fix:2,flag:5")
        _show()
        _run(tmp_path, review="flag", review_max_pct=1.0)
        cues = storage.load_episode_data("Runner Show", "S01E01")
        assert all(c["translations"]["el"] == f"Ελ: {c['original']}" for c in cues)
        # The rest carry the final checks' own finding: these stand-in translations are still English.
        assert [i for i, c in enumerate(cues) if "suggested" in (c.get("review_issues") or "")] == [1, 4]

    def test_a_correction_that_breaks_the_line_is_only_flagged(self, tmp_path, monkeypatch):
        """P2-1: the reviewer's rewrite is checked before it replaces anything."""
        from services.runner import review as review_module
        real = review_module.new_validator_issues
        checked = []

        def spy(source, before, after, code, **kwargs):
            checked.append(after)
            return ["lost formatting tags"] if "γραμμή 2" in after else real(source, before, after, code, **kwargs)

        monkeypatch.setattr(review_module, "new_validator_issues", spy)
        monkeypatch.setenv("FAKE_AGY_REVIEW", "fix:2,fix:4")
        _show()
        runner = _run(tmp_path, review="fix", review_max_pct=1.0)
        cues = storage.load_episode_data("Runner Show", "S01E01")
        assert len(checked) == 2
        assert cues[1]["translations"]["el"] == f"Ελ: {LINES[1]}" and "review_note" not in cues[1]
        assert "not applied: lost formatting tags" in cues[1]["review_issues"] and "Διορθωμένη γραμμή 2" in cues[1]["review_issues"]
        assert cues[3]["translations"]["el"] == "Διορθωμένη γραμμή 4"
        assert "1 line(s) corrected, 1 flagged" in _log(runner)

    def test_a_failed_review_still_submits(self, tmp_path, monkeypatch):
        calls = {"n": 0}
        real = agent_cli.call_model

        def fail_reviews(engine, exe, model, prompt, *a, **k):
            if "## The translation to check" in prompt:
                calls["n"] += 1
                return agent_cli.Reply(failure="error", message="the reviewer is down")
            return real(engine, exe, model, prompt, *a, **k)

        monkeypatch.setattr(agent_cli, "call_model", fail_reviews)
        _show()
        runner = _run(tmp_path, review="fix")
        assert calls["n"] == 1
        assert all(t == f"Ελ: {s}" for s, t in _greek())
        assert "did not run (the reviewer is down)" in _log(runner) and "submitted" in _log(runner)

    def test_the_setting_is_validated(self):
        assert clean_config({"review": "FLAG"})["review"] == "flag"
        assert clean_config({"review": "sometimes"})["review"] == agent_runner.DEFAULT_CONFIG["review"]
        assert clean_config({"review_max_pct": 1.5})["review_max_pct"] == 1.0
        assert clean_config({"review_max_pct": -0.2})["review_max_pct"] == 0.0
        assert clean_config({"review_max_pct": "bad"})["review_max_pct"] == 0.25
        assert clean_config({"review_max_pct": True})["review_max_pct"] == 0.25
        assert clean_config({"review_max_pct": float("nan")})["review_max_pct"] == 0.25
        assert clean_config({"review_episode_sample_pct": 0.4})["review_episode_sample_pct"] == 0.4
        assert clean_config({"review_episode_sample_pct": 2.0})["review_episode_sample_pct"] == 1.0
        assert clean_config({"review_episode_sample_pct": -1})["review_episode_sample_pct"] == 0.0
        assert clean_config({"review_episode_sample_pct": "nope"})["review_episode_sample_pct"] == 1.0

    def test_heuristic_selection_signals_and_determinism(self):
        from services.runner.review import ReviewMixin

        units = [
            aw.Unit(id=1, cues=[0], start_ms=0, end_ms=1000, text="Ready?", kind="dialogue"),              # boundary +1, ? +1 => 2
            aw.Unit(id=2, cues=[1], start_ms=1200, end_ms=2200, text="Plain line here.", kind="dialogue"), # 0
            aw.Unit(id=3, cues=[2], start_ms=2400, end_ms=3400, text="Tell Johnny now.", kind="dialogue"), # person +3
            aw.Unit(id=4, cues=[3], start_ms=3600, end_ms=4600, text="Short line.", kind="dialogue"),      # expansion +2
            aw.Unit(id=5, cues=[4], start_ms=4800, end_ms=5800, text="Normal line.", kind="dialogue"),     # latin ratio +3 (non-Latin only)
            aw.Unit(id=6, cues=[5], start_ms=6000, end_ms=7000, text="Another plain.", kind="dialogue"),   # 0
            aw.Unit(id=7, cues=[6], start_ms=7200, end_ms=8200, text="Goodbye.", kind="dialogue"),         # boundary +1 only => 1
        ]
        cur = {
            1: "Έτοιμος;",
            2: "Απλή γραμμή εδώ.",
            3: "Πες στον Τζόνι.",
            4: "Μια πάρα πολύ μακριά μετάφραση για μια τόσο μικρή γραμμή.",
            5: "Ελ: Normal.",
            6: "Άλλη μια απλή.",
            7: "Αντίο.",
        }
        glossary = {"terms": [{"term": "Johnny", "translation": "Τζόνι", "type": "character"}]}

        # Greek (non-Latin): lines 1 (2), 3 (3), 4 (2), 5 (3) qualify; cap at 50% (int(7*0.5)=3) -> top 3 are 3, 5, 1
        picked_a = ReviewMixin._select_review_units(units, cur, glossary, "el", 0.5)
        picked_b = ReviewMixin._select_review_units(units, cur, glossary, "el", 0.5)
        assert [u.id for u in picked_a] == [1, 3, 5]
        assert [u.id for u in picked_a] == [u.id for u in picked_b]  # deterministic

        # Spanish (Latin script): line 5 does NOT get the non-Latin penalty
        picked_es = ReviewMixin._select_review_units(units, cur, glossary, "es", 0.99)
        assert [u.id for u in picked_es] == [1, 3, 4]

        # Full-episode review (1.0) returns all units; 0.0 returns none
        assert [u.id for u in ReviewMixin._select_review_units(units, cur, glossary, "el", 1.0)] == [1, 2, 3, 4, 5, 6, 7]
        assert ReviewMixin._select_review_units(units, cur, glossary, "el", 0.0) == []

    def test_heuristic_selection_glossary_edge_cases_and_non_latin_cleanup(self):
        from services.runner.review import ReviewMixin

        units = [
            aw.Unit(id=1, cues=[0], start_ms=0, end_ms=1000, text="Plain start.", kind="dialogue"),
            aw.Unit(id=2, cues=[1], start_ms=1200, end_ms=2200, text="Tell Johnny now.", kind="dialogue"),
            aw.Unit(id=3, cues=[2], start_ms=2400, end_ms=3400, text="Ask Annabelle later.", kind="dialogue"),
            aw.Unit(id=4, cues=[3], start_ms=3600, end_ms=4600, text="Jordan met Annual.", kind="dialogue"),
            aw.Unit(id=5, cues=[4], start_ms=4800, end_ms=5800, text="Numbers and punctuation only.", kind="dialogue"),
            aw.Unit(id=6, cues=[5], start_ms=6000, end_ms=7000, text="Mixed letters and punctuation.", kind="dialogue"),
            aw.Unit(id=7, cues=[6], start_ms=7200, end_ms=8200, text="Plain end.", kind="dialogue"),
        ]
        cur = {
            1: "Απλή αρχή.",
            2: "Πες στον Τζόνι.",
            3: "Ρώτα την Άνναμπελ.",
            4: "Απλή πρόταση.",
            5: "12345 !!! --- ... ΑΒΓΔΕ",
            6: "12345 !!! --- ... ΑΒΓΔ abcd",
            7: "Απλό τέλος.",
        }
        # Duplicate case variants, prefix shadowing (Jo/Johnny, Ann/Annabelle),
        # mixed-case/padded types, non-person terms, and malformed non-dict entries.
        glossary = {
            "terms": [
                None,
                "not-a-dict",
                {"term": "Jo", "translation": "Τζο", "type": " person "},
                {"term": "Johnny", "translation": "Τζόνι", "type": "CHARACTER"},
                {"term": "johnny", "translation": "Τζόνι", "type": "person"},
                {"term": "Ann", "translation": "Αν", "type": "character"},
                {"term": "Annabelle", "translation": "Άνναμπελ", "type": "person"},
                {"term": "Jordan", "translation": "Τζόρνταν", "type": "place"},
                {"term": "   ", "translation": "", "type": "person"},
            ]
        }

        # Line 2 (Johnny +3), line 3 (Annabelle +3), line 6 (50% Latin after stripping digits/punct +3)
        # Line 4 must NOT match Jo/Ann prefixes or non-person Jordan; line 5 has 0% Latin after cleanup.
        picked_el = ReviewMixin._select_review_units(units, cur, glossary, "el", 0.99)
        assert [u.id for u in picked_el] == [2, 3, 6]

        # Latin-script target skips the non-Latin ratio check (line 6 excluded)
        picked_es = ReviewMixin._select_review_units(units, cur, glossary, "es", 0.99)
        assert [u.id for u in picked_es] == [2, 3]

        # Empty, None, or non-person-only glossaries safely return only non-person high-risk lines
        for empty_glossary in (None, {}, {"terms": []}, {"terms": [{"term": "Johnny", "type": "place"}]}):
            picked_empty = ReviewMixin._select_review_units(units, cur, empty_glossary, "el", 0.99)
            assert [u.id for u in picked_empty] == [6]

    def test_heuristic_selection_delegates_to_compile_person_pattern_and_matches_review_pipeline(self, monkeypatch):
        from services.runner import review as runner_review
        from services.runner.review import ReviewMixin
        from utils.review_pipeline import _compile_person_pattern, select_lines_for_review

        seen_glossaries = []

        def spy_compile(glossary):
            seen_glossaries.append(glossary)
            return _compile_person_pattern(glossary)

        monkeypatch.setattr(runner_review, "_compile_person_pattern", spy_compile)

        units = [
            aw.Unit(id=1, cues=[0], start_ms=0, end_ms=1000, text="Ready?", kind="dialogue"),
            aw.Unit(id=2, cues=[1], start_ms=1200, end_ms=2200, text="Plain line here.", kind="dialogue"),
            aw.Unit(id=3, cues=[2], start_ms=2400, end_ms=3400, text="Tell Johnny and Annabelle!", kind="dialogue"),
            aw.Unit(id=4, cues=[3], start_ms=3600, end_ms=4600, text="Short line.", kind="dialogue"),
            aw.Unit(id=5, cues=[4], start_ms=4800, end_ms=5800, text="Signal check.", kind="dialogue"),
            aw.Unit(id=6, cues=[5], start_ms=6000, end_ms=7000, text="Another plain.", kind="dialogue"),
            aw.Unit(id=7, cues=[6], start_ms=7200, end_ms=8200, text="Goodbye!", kind="dialogue"),
        ]
        cur = {
            1: "Έτοιμος;",
            2: "Απλή γραμμή εδώ.",
            3: "Πες στον Τζόνι και την Άνναμπελ!",
            4: "Μια πάρα πολύ μακριά μετάφραση για μια τόσο μικρή γραμμή.",
            5: "99! ΑΒΓΔ Signal",
            6: "Άλλη μια απλή.",
            7: "Αντίο!",
        }
        glossary = {
            "terms": [
                {"term": "Jo", "translation": "Τζο", "type": "person"},
                {"term": "Johnny", "translation": "Τζόνι", "type": "character"},
                {"term": "johnny", "translation": "Τζόνι", "type": "person"},
                {"term": "Annabelle", "translation": "Άνναμπελ", "type": "character"},
            ]
        }

        picked = ReviewMixin._select_review_units(units, cur, glossary, "el", 0.5)
        assert seen_glossaries == [glossary]

        parsed_srt = [
            {"original": u.text, "translated": cur[u.id], "translations": {"el": cur[u.id]}}
            for u in units
        ]
        pipeline_indices = select_lines_for_review(
            parsed_srt,
            glossary,
            max_review_pct=0.5,
            target_lang_code="el",
            primary_code="el",
        )
        assert [u.id - 1 for u in picked] == sorted(pipeline_indices)

    def test_250_line_episode_caps_review_at_default_25_pct_with_context(self, tmp_path):
        lines = [f"Dialogue line {i}?" for i in range(1, 251)]
        _show(lines=lines)
        _run(tmp_path, review="fix", chunk_lines=250)
        (prompt,) = self._review_prompts(tmp_path)
        m = re.search(r"## The translation to check \((\d+) lines:", prompt)
        assert m is not None
        reviewed_count = int(m.group(1))
        assert 1 <= reviewed_count <= 62  # at most 25% of 250 lines
        assert "## Around these lines (already translated, for context only — do not review or answer these)" in prompt

    def test_full_episode_review_at_max_pct_1_0_reviews_all_lines_without_around_block(self, tmp_path):
        lines = [f"Dialogue line {i}." for i in range(1, 51)]
        _show(lines=lines)
        _run(tmp_path, review="fix", review_max_pct=1.0, review_episode_sample_pct=1.0, chunk_lines=250)
        (prompt,) = self._review_prompts(tmp_path)
        m = re.search(r"## The translation to check \((\d+) lines:", prompt)
        assert m is not None and int(m.group(1)) == 50
        assert "## Around these lines" not in prompt

    def test_zero_candidates_skips_review_llm_call(self, tmp_path, monkeypatch):
        real = agent_cli.call_model

        def pure_greek_translate(engine, exe, model, prompt, *a, **k):
            if "## Lines to translate" in prompt:
                out = []
                for m in re.finditer(r"^(\d+)\| ", prompt, re.M):
                    out.append(f"{m.group(1)}| Απλή γραμμή {m.group(1)}.")
                return agent_cli.Reply(text="\n".join(out), seconds=0.01)
            return real(engine, exe, model, prompt, *a, **k)

        monkeypatch.setattr(agent_cli, "call_model", pure_greek_translate)
        lines = [f"Plain sentence number {i}." for i in range(1, 21)]
        _show(lines=lines)
        runner = _run(tmp_path, review="fix", review_max_pct=0.25)
        assert self._review_prompts(tmp_path) == []
        assert "skipped review" in _log(runner) and "no high-risk candidate lines" in _log(runner)
        assert "submitted" in _log(runner)

    def test_episode_sampling_excludes_episode_and_skips_llm_call(self, tmp_path):
        _show()
        runner = _run(tmp_path, review="fix", review_episode_sample_pct=0.0)
        assert self._review_prompts(tmp_path) == []
        assert "skipped review" in _log(runner) and "not in episode sample" in _log(runner)
        assert "submitted" in _log(runner)
        assert all(t == f"Ελ: {s}" for s, t in _greek())

    @pytest.mark.parametrize("failure_kind", ["quota", "rate", "auth"])
    def test_review_quota_rate_auth_failure_calls_failure_and_stops_remaining_chunks(self, tmp_path, monkeypatch, failure_kind):
        review_calls = {"n": 0}
        real = agent_cli.call_model

        def fail_first_review(engine, exe, model, prompt, *a, **k):
            if "## The translation to check" in prompt:
                review_calls["n"] += 1
                return agent_cli.Reply(failure=failure_kind, message=f"simulated {failure_kind} error", wait=120)
            return real(engine, exe, model, prompt, *a, **k)

        monkeypatch.setattr(agent_cli, "call_model", fail_first_review)
        # 100 lines with chunk_lines=40 and review_max_pct=1.0 -> multi-chunk review (>= 2 chunks)
        lines = [f"Dialogue line {i}?" for i in range(1, 101)]
        _show(lines=lines)
        runner = _run(tmp_path, review="fix", review_max_pct=1.0, chunk_lines=40)

        assert review_calls["n"] == 1  # chunk 2+ were NOT sent
        assert "submitted" in _log(runner)  # episode still submitted cleanly
        if failure_kind in ("quota", "rate"):
            model_key = runner.config["model"] or "default"
            assert runner.pauses.get(model_key, 0) > time.time()
            if failure_kind == "quota":
                assert runner.session["quota_hits"] >= 1
        else:
            assert runner.status == "error"

    def test_filtered_review_context_deduplicates_excludes_targets_and_covers_past_index_80(self):
        units = [
            aw.Unit(id=i, kind="dialogue", text=f"English line {i}", start_ms=i * 2000, end_ms=i * 2000 + 1500)
            for i in range(1, 481)
        ]
        cur = {u.id: f"Ελληνική γραμμή {u.id}" for u in units}

        def needs(u, c):
            return not c.get(u.id)

        # 20 clusters of 6 consecutive lines = 120 selected lines across a 480-line episode
        selected = []
        for cluster_start in range(10, 470, 23):
            selected.extend(units[cluster_start:cluster_start + 6])
        assert len(selected) == 120
        selected_ids = {u.id for u in selected}

        around = AgentRunner._review_around_done(units, selected, cur, needs)
        around_ids = [uid for uid, _, _ in around]

        # Strict chronological order, zero duplicates, zero target IDs
        assert around_ids == sorted(around_ids)
        assert len(around_ids) == len(set(around_ids))
        assert not (set(around_ids) & selected_ids)

        # Selected lines past index 80 (e.g. last cluster) still receive immediate neighbor context
        last_cluster_first = selected[-6].id
        last_cluster_last = selected[-1].id
        assert (last_cluster_first - 1) in around_ids
        assert (last_cluster_last + 1) in around_ids

        static = ap.static_part("Greek", "Show guide.", "Style rules.")
        prompt = ap.review_prompt(
            static, title="Show — S01E01", glossary_lines=[], glossary_note="",
            characters="", units=selected, current=cur, around=around,
        )
        assert prompt.startswith(static)
        marker = "## Around these lines (already translated, for context only — do not review or answer these)\n"
        assert marker in prompt
        ctx_section = prompt.split(marker, 1)[1].split("\n\n## ", 1)[0]
        assert "Around " not in ctx_section
        assert not re.search(r"^- \(\d+:", ctx_section, re.M)

        emitted_lines = [line for line in ctx_section.splitlines() if line.strip()]
        assert len(emitted_lines) == len(set(emitted_lines))
        emitted_ids = [int(m.group(1)) for line in emitted_lines for m in [re.match(r"^- (\d+): ", line)] if m]
        assert emitted_ids == around_ids
        assert not (set(emitted_ids) & selected_ids)

        # Review output parsing contract stays unchanged
        parsed = ap.parse_review(f"{selected[0].id}| Διόρθωση ## wrong tense\n{selected[1].id}?| Πρόταση ## unclear",
                                 allowed=selected_ids)
        assert parsed["fixes"] == {selected[0].id: ("Διόρθωση", "wrong tense")}
        assert parsed["flags"] == {selected[1].id: ("Πρόταση", "unclear")}

    def test_filtered_review_context_respects_unique_neighbor_budget(self):
        units = [
            aw.Unit(id=i, kind="dialogue", text=f"Line {i}", start_ms=i * 2000, end_ms=i * 2000 + 1000)
            for i in range(1, 501)
        ]
        cur = {u.id: f"Γραμμή {u.id}" for u in units}
        # Sparse selection (every 5th line = 100 selected lines -> up to 300 unique neighbors)
        selected = [u for u in units if u.id % 5 == 3]
        around_small = AgentRunner._review_around_done(units, selected, cur, lambda u, c: False, max_lines=30)
        assert len(around_small) == 30
        around_default = AgentRunner._review_around_done(units, selected, cur, lambda u, c: False)
        assert len(around_default) == agent_runner.MAX_REVIEW_AROUND_LINES

    def test_default_flash_runner_translates_480_line_episode_in_two_chunks(self, tmp_path):
        cues = []
        t = 1000
        for i in range(1, 481):
            if i > 1 and (i - 1) % 80 == 0:
                t += 10000  # scene break every 80 lines
            a, b = t, t + 1500
            cues.append({
                "index": i,
                "start": f"00:{a // 60000:02d}:{a // 1000 % 60:02d},{a % 1000:03d}",
                "end": f"00:{b // 60000:02d}:{b // 1000 % 60:02d},{b % 1000:03d}",
                "original": f"Dialogue line {i}.",
            })
            t = b + 300
        storage.create_project("Chunk Show", {"show_name": "Chunk Show", "target_language": "Greek"})
        storage.save_episode("Chunk Show", "S01E01", cues)
        TranslationQueue().enqueue(project_name="Chunk Show", episode_name="S01E01",
                                   priority=PRIORITY_MANUAL, kind=KIND_TRANSLATION)
        runner = _run(tmp_path, review="off")
        assert runner.status == "done"
        prompts = _prompts(tmp_path)
        assert len(prompts) == 2
        counts = [int(re.search(r"## Lines to translate \((\d+)\)", p).group(1)) for p in prompts]
        assert counts == [320, 160]


class TestWaitingForExtractions:
    """A runner that does not watch the queue still waits for episodes whose subtitle is being extracted for a
    translation someone asked for, instead of stopping on a queue that is empty only for now."""

    def test_it_waits_while_work_is_coming_and_stops_after_it(self, tmp_path, monkeypatch):
        coming = {"n": 1}
        monkeypatch.setattr(agent_runner, "work_coming", lambda: coming["n"])
        runner = _runner(tmp_path)
        runner.start({"lanes": 1})
        assert _wait(lambda: runner.status == "idle"), runner.message
        assert runner.message.startswith("Waiting for 1 subtitle extraction(s) to finish")
        _show()                 # the extraction is done and its episode is queued
        coming["n"] = 0
        runner.nudge()
        _join(runner, 120)
        assert runner.status == "done" and runner.session["episodes"] == 1

    def test_queued_extractions_count_when_they_chain_into_a_translation_and_can_run_now(self, monkeypatch):
        chained = {"translate_after": {"options": {}}}
        q = TranslationQueue()
        q.enqueue("Show", "S01E01", PRIORITY_MANUAL, chained, "", KIND_EXTRACTION)
        q.enqueue("Show", "S01E02", PRIORITY_MANUAL, {}, "", KIND_EXTRACTION)       # extraction only
        q.enqueue("Show", "S01E03", 3, chained, "", KIND_EXTRACTION)                 # "Translate missing": backlog
        later = q.enqueue("Show", "S01E04", PRIORITY_MANUAL, chained, "", KIND_EXTRACTION)
        q.update_status(later, status="pending", next_retry_at="2999-01-01T00:00:00+00:00")   # failed; retries later
        assert q.chained_extractions() == 2
        assert q.chained_extractions(max_priority=1) == 1      # outside the off-peak window: backlog waits
        monkeypatch.setattr(storage, "load_global_config", lambda: {"embedded_extraction_enabled": False})
        assert agent_runner.work_coming() == 0          # the lane is off: those rows never run
        with agent_runner.expecting_translations():
            assert agent_runner.work_coming() == 1      # a batch extraction that queues as it goes
        assert agent_runner.work_coming() == 0
        monkeypatch.setattr(storage, "load_global_config", lambda: {"embedded_extraction_enabled": True})
        assert agent_runner.work_coming() == 2

    def test_ensure_running_starts_a_stopped_runner_only_for_the_agent_engine(self, tmp_path, monkeypatch):
        runner = _runner(tmp_path)
        monkeypatch.setattr(agent_runner, "_runner", runner)
        monkeypatch.setattr(storage, "load_global_config", lambda: {"translation_engine": "model"})
        assert agent_runner.ensure_running("for a test") == "the Gemini API translates the queue"
        assert not runner.running()
        monkeypatch.setattr(storage, "load_global_config", lambda: {"translation_engine": "agent"})
        assert agent_runner.ensure_running("Started for a test.") is None
        assert runner.running() or runner.status == "done"
        _join(runner, 60)
        assert any("Started for a test." in (e.get("text") or e.get("message") or "") for e in runner.info()["log"])


class TestSlipFixRounds:
    """Slip recovery with trailing blank markers and dropped-slot clearing during fix rounds."""

    def test_trailing_blank_marker_still_triggers_slip_recovery(self, tmp_path, monkeypatch):
        from tests.test_line_alignment import LINES as ALIGN_LINES

        prompts = []

        def fake_call(engine, exe, model, prompt, *a, **k):
            prompts.append(prompt)
            if len(prompts) == 1:
                # Skip line 6, shift lines 6..23 -> 7..24, and echo a blank trailing "24|" marker
                out = [f"{n}| Ελ: {ALIGN_LINES[n - 1]}" for n in range(1, 6)]
                out += [f"{n}| Ελ: {ALIGN_LINES[n]}" for n in range(6, len(ALIGN_LINES))]
                out.append(f"{len(ALIGN_LINES)}|")
                return agent_cli.Reply(text="\n".join(out), seconds=0.01)
            return agent_cli.Reply(text=_api_answers(prompt), seconds=0.01)

        monkeypatch.setattr(agent_cli, "call_model", fake_call)
        _show(lines=ALIGN_LINES)
        runner = _run(tmp_path)
        assert all(t == f"Ελ: {s}" for s, t in _greek())
        assert "lost its place at line 6" in _log(runner)
        assert len(prompts) == 2 and "## Lines to fix" in prompts[1]
        assert "6| " in prompts[1] and "not translated yet" in prompts[1]

    def test_fix_round_dropped_slots_are_cleared_and_reasked(self, tmp_path, monkeypatch):
        from tests.test_line_alignment import LINES as ALIGN_LINES
        from utils import line_alignment as la

        prompts = []
        work_after_drop = {}

        def fake_call(engine, exe, model, prompt, *a, **k):
            prompts.append(prompt)
            if len(prompts) == 1:
                # Round 0: all 24 slots answered, but lines 9..18 carry shifted text (so misplaced_lines flags them)
                out = []
                for idx, src in enumerate(ALIGN_LINES, 1):
                    shifted = ALIGN_LINES[idx] if 9 <= idx <= 18 else src
                    out.append(f"{idx}| Ελ: {shifted}")
                return agent_cli.Reply(text="\n".join(out), seconds=0.01)
            if len(prompts) == 2:
                # Fix round 1: 9..14 fixed, 15..17 slipped (gap=1, line 18 omitted)
                out = [f"{n}| Ελ: {ALIGN_LINES[n - 1]}" for n in range(9, 15)]
                out += [f"{n}| Ελ: {ALIGN_LINES[n]}" for n in range(15, 18)]
                return agent_cli.Reply(text="\n".join(out), seconds=0.01)
            # Capture work file before fix round 2 answers
            for wf in (tmp_path / "agent_tasks").rglob(aw.WORK_FILE):
                work_after_drop["parsed"] = aw.parse_work_file(wf.read_text(encoding="utf-8"))[0]
            return agent_cli.Reply(text=_api_answers(prompt), seconds=0.01)

        real_realign = la.realign

        def intermediate_realign(*a, **k):
            res = real_realign(*a, **k)
            if len(prompts) == 2:
                return {"slipped": {15: 16, 16: 17, 17: 18}, "unsure": [], "evidence": 12.0}
            return res

        monkeypatch.setattr(agent_cli, "call_model", fake_call)
        monkeypatch.setattr(la, "realign", intermediate_realign)
        _show(lines=ALIGN_LINES)
        runner = _run(tmp_path, fix_rounds=2)

        assert len(prompts) == 3
        # Dropped lines 15, 16, 17 were cleared to empty on disk after fix round 1
        for n in (15, 16, 17):
            assert work_after_drop["parsed"][n] == ""
            assert f"{n}| " in prompts[2]
        assert "not translated yet" in prompts[2]
        cues = storage.load_episode_data("Runner Show", "S01E01")
        for n in range(9, 18):
            assert cues[n - 1]["translations"]["el"] == f"Ελ: {ALIGN_LINES[n - 1]}"
        assert "3 answer(s) are asked again" in _log(runner)

    def test_exhausted_fix_rounds_leave_dropped_slots_blank_on_disk(self, tmp_path, monkeypatch):
        from tests.test_line_alignment import LINES as ALIGN_LINES
        from utils import line_alignment as la

        prompts = []

        def fake_call(engine, exe, model, prompt, *a, **k):
            prompts.append(prompt)
            if len(prompts) == 1:
                out = []
                for idx, src in enumerate(ALIGN_LINES, 1):
                    shifted = ALIGN_LINES[idx] if 9 <= idx <= 18 else src
                    out.append(f"{idx}| Ελ: {shifted}")
                return agent_cli.Reply(text="\n".join(out), seconds=0.01)
            # Fix round 1 (the only fix round): reply for 9..17 (gap=1) with intermediate evidence drop on 15..17
            out = [f"{n}| Ελ: {ALIGN_LINES[n - 1]}" for n in range(9, 15)]
            out += [f"{n}| Ελ: {ALIGN_LINES[n]}" for n in range(15, 18)]
            return agent_cli.Reply(text="\n".join(out), seconds=0.01)

        monkeypatch.setattr(agent_cli, "call_model", fake_call)
        monkeypatch.setattr(
            la,
            "realign",
            lambda *a, **k: {"slipped": {15: 16, 16: 17, 17: 18}, "unsure": [], "evidence": 12.0},
        )
        _show(lines=ALIGN_LINES)
        _run(tmp_path, fix_rounds=1)

        assert len(prompts) == 2
        cues = storage.load_episode_data("Runner Show", "S01E01")
        # Dropped lines 15, 16, 17 stay blank (untranslated) instead of shipping stale shifted text
        for idx in (15, 16, 17):
            assert not (cues[idx - 1].get("translations") or {}).get("el")
        # Lines 9..14 were properly fixed
        for idx in range(9, 15):
            assert cues[idx - 1]["translations"]["el"] == f"Ελ: {ALIGN_LINES[idx - 1]}"

    def test_unchanged_non_slipped_answer_is_still_accepted(self, tmp_path, monkeypatch):
        prompts = []

        def fake_call(engine, exe, model, prompt, *a, **k):
            prompts.append(prompt)
            return agent_cli.Reply(text=_api_answers(prompt), seconds=0.01)

        # Simulate a false-positive misplaced flag on line 5; model returns the exact same non-slipped text
        monkeypatch.setattr(
            aw,
            "misplaced_lines",
            lambda chunk, cur, code: [{"id": 5, "belongs_to": 6, "evidence": 35.0}],
        )
        monkeypatch.setattr(agent_cli, "call_model", fake_call)
        _show()
        _run(tmp_path, fix_rounds=3)

        # Round 0 + 1 fix round only: unchanged non-slipped answer on line 5 is accepted via flagged_before == cur
        assert len(prompts) == 2
        assert all(t == f"Ελ: {s}" for s, t in _greek())

    @staticmethod
    def _save_mixed_episode(specs):
        cues = []
        t = 1000
        for idx, (kind, text) in enumerate(specs, 1):
            a, b = t, t + 1800
            cue = {
                "index": idx,
                "start": f"00:{a // 60000:02d}:{a // 1000 % 60:02d},{a % 1000:03d}",
                "end": f"00:{b // 60000:02d}:{b // 1000 % 60:02d},{b % 1000:03d}",
                "original": text,
            }
            if kind == "sign":
                cue["_ass"] = {"kind": "sign", "translatable": True}
            cues.append(cue)
            t = b + 300
        storage.create_project("Runner Show", {"show_name": "Runner Show", "target_language": "Greek"})
        storage.save_episode("Runner Show", "S01E01", cues)
        TranslationQueue().enqueue(
            project_name="Runner Show",
            episode_name="S01E01",
            priority=PRIORITY_MANUAL,
            kind=KIND_TRANSLATION,
        )

    @staticmethod
    def _parse_prompt_sections(prompt):
        dialogue_rows, sign_rows = [], []
        inside = False
        in_signs = False
        for line in prompt.splitlines():
            if line.startswith("## "):
                inside = line.startswith("## Lines to translate") or line.startswith("## Lines to fix")
                in_signs = False
                continue
            if not inside:
                continue
            if line.startswith("# On-screen text"):
                in_signs = True
                continue
            m = re.match(r"^(\d+)\| (.*)$", line)
            if m:
                row = (int(m.group(1)), m.group(2))
                (sign_rows if in_signs else dialogue_rows).append(row)
        return dialogue_rows, sign_rows

    def test_mixed_chunk_cross_section_slip_recovers_in_prompt_order(self, tmp_path, monkeypatch):
        specs = [
            ("dialogue", "Where were you last night?"),
            ("sign", "{\\an8}CHAPTER 1"),
            ("dialogue", "I was at the station, waiting for Johnny."),
            ("dialogue", "He never came!"),
            ("sign", "{\\an8}TOKYO CENTRAL STATION — PLATFORM 9"),
            ("dialogue", "Did he answer your 3 calls?"),
            ("dialogue", "No."),
            ("dialogue", "Your friend Johnny Walker is in the hospital on Route 66."),
            ("sign", "{\\an8}CITY HOSPITAL"),
            ("dialogue", "Is he alive?"),
        ]
        prompts = []
        skipped_id = []

        def fake_call(engine, exe, model, prompt, *a, **k):
            prompts.append(prompt)
            if len(prompts) == 1:
                dialogue_rows, sign_rows = self._parse_prompt_sections(prompt)
                rows = dialogue_rows + sign_rows
                skipped_id.append(rows[1][0])
                out = [f"{rows[0][0]}| Ελ: {rows[0][1]}"]
                for pos in range(1, len(rows) - 1):
                    out.append(f"{rows[pos][0]}| Ελ: {rows[pos + 1][1]}")
                return agent_cli.Reply(text="\n".join(out), seconds=0.01)
            return agent_cli.Reply(text=_api_answers(prompt), seconds=0.01)

        monkeypatch.setattr(agent_cli, "call_model", fake_call)
        self._save_mixed_episode(specs)
        runner = _run(tmp_path)

        assert all(t == f"Ελ: {s}" for s, t in _greek())
        assert f"lost its place at line {skipped_id[0]}" in _log(runner)
        assert len(prompts) == 2 and "## Lines to fix" in prompts[1]
        assert f"{skipped_id[0]}| " in prompts[1] and "not translated yet" in prompts[1]

    def test_mixed_chunk_dialogue_only_slip_repairs_dialogue_and_keeps_signs_intact(self, tmp_path, monkeypatch):
        specs = [
            ("dialogue", "Where were you last night?"),
            ("sign", "{\\an8}CHAPTER 1"),
            ("dialogue", "I was at the station, waiting for Johnny."),
            ("dialogue", "He never came!"),
            ("sign", "{\\an8}TOKYO CENTRAL STATION — PLATFORM 9"),
            ("dialogue", "Did he answer your 3 calls?"),
            ("dialogue", "No."),
            ("dialogue", "Your friend Johnny Walker is in the hospital on Route 66."),
            ("sign", "{\\an8}CITY HOSPITAL"),
            ("dialogue", "Is he alive?"),
        ]
        prompts = []
        skipped_id = []

        def fake_call(engine, exe, model, prompt, *a, **k):
            prompts.append(prompt)
            if len(prompts) == 1:
                dialogue_rows, sign_rows = self._parse_prompt_sections(prompt)
                skipped_id.append(dialogue_rows[1][0])
                out = [f"{dialogue_rows[0][0]}| Ελ: {dialogue_rows[0][1]}"]
                for pos in range(1, len(dialogue_rows) - 1):
                    out.append(f"{dialogue_rows[pos][0]}| Ελ: {dialogue_rows[pos + 1][1]}")
                for uid, text in sign_rows:
                    out.append(f"{uid}| Ελ: {text}")
                return agent_cli.Reply(text="\n".join(out), seconds=0.01)
            return agent_cli.Reply(text=_api_answers(prompt), seconds=0.01)

        monkeypatch.setattr(agent_cli, "call_model", fake_call)
        self._save_mixed_episode(specs)
        runner = _run(tmp_path)

        assert all(t == f"Ελ: {s}" for s, t in _greek())
        assert f"lost its place at line {skipped_id[0]}" in _log(runner)
        assert len(prompts) == 2 and "## Lines to fix" in prompts[1]
        assert f"{skipped_id[0]}| " in prompts[1] and "not translated yet" in prompts[1]
        # Intact signs were untouched and never re-asked in the fix round
        assert "# On-screen text" not in prompts[1]

    def test_mixed_chunk_sign_only_slip_repairs_signs_and_keeps_dialogue_intact(self, tmp_path, monkeypatch):
        specs = [
            ("dialogue", "Where were you last night?"),
            ("sign", "{\\an8}CHAPTER 1: THE ARRIVAL"),
            ("dialogue", "I was at the station, waiting for Johnny."),
            ("sign", "{\\an8}9:00 PM"),
            ("dialogue", "He never came!"),
            ("sign", "{\\an8}TOKYO CENTRAL STATION — PLATFORM 9 EXPRESS!"),
            ("dialogue", "Did he answer your 3 calls?"),
            ("sign", "{\\an8}EXIT 4"),
            ("sign", "{\\an8}EMERGENCY ENTRANCE — ROUTE 66 GENERAL HOSPITAL"),
            ("sign", "{\\an8}ROOM 302?"),
            ("sign", "{\\an8}RESTRICTED AREA: STAFF ONLY!"),
        ]
        prompts = []
        skipped_id = []
        dialogue_ids_seen = []

        def fake_call(engine, exe, model, prompt, *a, **k):
            prompts.append(prompt)
            if len(prompts) == 1:
                dialogue_rows, sign_rows = self._parse_prompt_sections(prompt)
                dialogue_ids_seen.extend(uid for uid, _ in dialogue_rows)
                skipped_id.append(sign_rows[1][0])
                out = [f"{uid}| Ελ: {text}" for uid, text in dialogue_rows]
                out.append(f"{sign_rows[0][0]}| Ελ: {sign_rows[0][1]}")
                for pos in range(1, len(sign_rows) - 1):
                    out.append(f"{sign_rows[pos][0]}| Ελ: {sign_rows[pos + 1][1]}")
                return agent_cli.Reply(text="\n".join(out), seconds=0.01)
            return agent_cli.Reply(text=_api_answers(prompt), seconds=0.01)

        monkeypatch.setattr(agent_cli, "call_model", fake_call)
        self._save_mixed_episode(specs)
        runner = _run(tmp_path)

        assert all(t == f"Ελ: {s}" for s, t in _greek())
        assert f"lost its place at line {skipped_id[0]}" in _log(runner)
        assert len(prompts) == 2 and "## Lines to fix" in prompts[1]
        assert f"{skipped_id[0]}| " in prompts[1] and "not translated yet" in prompts[1]
        for uid in dialogue_ids_seen:
            assert f"\n{uid}| " not in prompts[1]

    def test_mixed_chunk_clean_reply_logs_no_slip(self, tmp_path, monkeypatch):
        specs = [
            ("dialogue", "Where were you last night?"),
            ("sign", "{\\an8}CHAPTER 1"),
            ("dialogue", "I was at the station, waiting for Johnny."),
            ("dialogue", "He never came!"),
            ("sign", "{\\an8}TOKYO CENTRAL STATION — PLATFORM 9"),
            ("dialogue", "Did he answer your 3 calls?"),
            ("dialogue", "No."),
            ("dialogue", "Your friend Johnny Walker is in the hospital on Route 66."),
            ("sign", "{\\an8}CITY HOSPITAL"),
            ("dialogue", "Is he alive?"),
        ]
        prompts = []

        def fake_call(engine, exe, model, prompt, *a, **k):
            prompts.append(prompt)
            return agent_cli.Reply(text=_api_answers(prompt), seconds=0.01)

        monkeypatch.setattr(agent_cli, "call_model", fake_call)
        self._save_mixed_episode(specs)
        runner = _run(tmp_path)

        assert all(t == f"Ελ: {s}" for s, t in _greek())
        assert "lost its place" not in _log(runner)
        assert len(prompts) == 1



class TestZeroProgressAndPartialPersistence:
    """Zero-progress early abort, fix-round early exit, pre-review coverage gating, and partial persistence."""

    def test_zero_progress_432_line_episode_uses_bounded_recovery_per_attempt(self, tmp_path, monkeypatch):
        lines = [f"Dialogue line number {i} in this episode." for i in range(1, 433)]
        _show(lines=lines)
        calls = []

        def _count_prompt_lines(prompt: str) -> int:
            inside = False
            n = 0
            for ln in prompt.splitlines():
                if ln.startswith("## "):
                    inside = ln.startswith("## Lines to translate")
                    continue
                if inside and re.match(r"^\d+\| ", ln):
                    n += 1
            return n

        def empty_reply(engine, exe, model, prompt, *a, **k):
            calls.append((model, _count_prompt_lines(prompt), prompt))
            return agent_cli.Reply(text="Sorry, I cannot output translations right now.", seconds=0.01)

        monkeypatch.setattr(agent_cli, "call_model", empty_reply)
        runner = _run(tmp_path, chunk_lines=250, fix_rounds=2, review="fix")

        # MAX_FAILURES == 2 attempts; each attempt runs bounded inline recovery on chunk 1 only:
        # primary + 1 fallback (rotation pass) + 2 halving levels = 4 calls per attempt,
        # still skipping fix rounds, chunk 2, and _review.
        expected_per_attempt = 2 + agent_runner.ZERO_PROGRESS_MAX_SPLIT_DEPTH
        assert len(calls) == agent_runner.MAX_FAILURES * expected_per_attempt
        prompts = [p for _, _, p in calls]
        assert all("## Lines to translate" in p for p in prompts)
        assert not any("## Lines to fix" in p for p in prompts)
        assert not any("## The translation to check" in p for p in prompts)
        attempt1_models = [m for m, _, _ in calls[:expected_per_attempt]]
        attempt1_sizes = [sz for _, sz, _ in calls[:expected_per_attempt]]
        assert attempt1_models[0] == agent_runner.DEFAULT_CONFIG["model"]
        assert attempt1_models[1] == agent_runner.DEFAULT_CONFIG["fallback_models"][0]
        assert attempt1_sizes[0] == attempt1_sizes[1]
        assert attempt1_sizes[2] == attempt1_sizes[0] // 2
        assert attempt1_sizes[3] == attempt1_sizes[2] // 2
        assert runner.gave_up == 1
        assert all(t is None for _, t in _greek())

    def test_fix_round_stops_early_when_zero_lines_progress(self, tmp_path, monkeypatch):
        lines = [f"Sentence {i} for fix round check." for i in range(1, 13)]
        _show(lines=lines)
        prompts = []

        def partial_then_empty(engine, exe, model, prompt, *a, **k):
            prompts.append(prompt)
            if len(prompts) == 1:
                # Translate 10 of 12 lines (leaving 2 missing, within max_left=5 so episode still submits)
                out = [f"{i}| Ελ: {lines[i - 1]}" for i in range(1, 11)]
                return agent_cli.Reply(text="\n".join(out), seconds=0.01)
            if "## Lines to fix" in prompt:
                # Return zero usable answers for lines 11 and 12
                return agent_cli.Reply(text="", seconds=0.01)
            return agent_cli.Reply(text="OK", seconds=0.01)

        monkeypatch.setattr(agent_cli, "call_model", partial_then_empty)
        runner = _run(tmp_path, fix_rounds=3, review="off")

        # Round 0 + 1 fix round only (fix rounds 2 and 3 must be skipped after zero progress)
        fix_prompts = [p for p in prompts if "## Lines to fix" in p]
        assert len(fix_prompts) == 1
        assert "made no progress" in _log(runner)
        saved = _greek()
        assert sum(1 for _, t in saved if t) == 10

    def test_safety_refusal_routes_to_rescue_instead_of_zero_progress_abort(self, tmp_path, monkeypatch, gemini_api):
        gemini_api["answer"] = True
        monkeypatch.setattr(AgentRunner, "_has_gemini_api_key", lambda self: True)
        monkeypatch.setattr(storage, "load_global_config", lambda: {"tm_enabled": False, "second_engine": "on"})
        _show(lines=LINES[:4])
        cli_prompts = []

        def refuse_all(engine, exe, model, prompt, *a, **k):
            cli_prompts.append(prompt)
            if "## The translation to check" in prompt:
                return agent_cli.Reply(text="OK", seconds=0.01)
            return agent_cli.Reply(failure="blocked", message="blocked by safety filter", seconds=0.01)

        monkeypatch.setattr(agent_cli, "call_model", refuse_all)
        runner = _run(tmp_path, review="off")

        # Refused lines were set aside and rescued via Gemini API rather than aborted as zero progress
        assert len(gemini_api["calls"]) == 1
        assert runner.session["episodes"] == 1
        assert all(t == f"Ελ: {s}" for s, t in _greek())

    def test_675_line_partial_episode_skips_review_persists_373_and_retries_302_in_gaps_mode(self, tmp_path, monkeypatch):
        lines = [f"Blue Period line {i} dialogue text." for i in range(1, 676)]
        storage.create_project("Blue Period", {"show_name": "Blue Period", "target_language": "Greek"})
        storage.save_episode("Blue Period", "S01E05", _cues(lines))
        # Explicitly enqueue with mode="full" to verify retry switches to gaps mode after partial persistence
        queue_id = TranslationQueue().enqueue(
            project_name="Blue Period",
            episode_name="S01E05",
            priority=PRIORITY_MANUAL,
            kind=KIND_TRANSLATION,
            options={"engine": "agent", "mode": "full"},
        )

        prompts = []
        review_prompts = []
        attempt_calls = {"n": 0}

        def partial_model(engine, exe, model, prompt, *a, **k):
            prompts.append(prompt)
            if "## The translation to check" in prompt:
                review_prompts.append(prompt)
                return agent_cli.Reply(text="OK", seconds=0.01)
            attempt_calls["n"] += 1
            # Extract requested unit IDs from prompt
            req = []
            inside = False
            for ln in prompt.splitlines():
                if ln.startswith("## "):
                    inside = ln.startswith("## Lines to translate") or ln.startswith("## Lines to fix")
                    continue
                if inside:
                    m = re.match(r"^(\d+)\| (.*)$", ln)
                    if m:
                        req.append((int(m.group(1)), m.group(2)))
            if "## Lines to fix" in prompt:
                return agent_cli.Reply(text="", seconds=0.01)
            # Chunk 1 (1..250): translate all 250; Chunk 2 (251..500): translate first 123 (total 373);
            # Chunk 3 (501..675): return empty (zero progress on chunk 3).
            out = []
            for uid, txt in req:
                if uid <= 373:
                    out.append(f"{uid}| Ελ: {txt}")
            if out:
                out.append("S| Summary that must not be saved on partial release.")
                out.append("+ Yatora | Γιατόρα | character | masculine")
            return agent_cli.Reply(text="\n".join(out), seconds=0.01)

        monkeypatch.setattr(agent_cli, "call_model", partial_model)
        # Run a single attempt (MAX_FAILURES = 2, stop after first put_back so we inspect released state)
        service = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")
        runner = AgentRunner(service=service, exe_override={"antigravity": FAKE}, state_dir=tmp_path / "state")
        orig_put_back = runner._put_back

        def stop_after_first_put_back(task, why, crash=False):
            res = orig_put_back(task, why, crash=crash)
            runner.stop_event.set()
            return res

        monkeypatch.setattr(runner, "_put_back", stop_after_first_put_back)
        runner.start({"lanes": 1, "chunk_lines": 250, "fix_rounds": 2, "review": "fix"})
        _join(runner, timeout=60)

        # Zero review calls executed before returning to queue
        assert review_prompts == []

        # Exactly 373 valid translated lines persisted; 302 untranslated lines stay empty
        cues = storage.load_episode_data("Blue Period", "S01E05")
        translated_count = sum(1 for c in cues if (c.get("translations") or {}).get("el"))
        assert translated_count == 373
        for idx in range(373):
            assert cues[idx]["translations"]["el"] == f"Ελ: {lines[idx]}"
        for idx in range(373, 675):
            assert not (cues[idx].get("translations") or {}).get("el")

        # Episode NOT marked completed, no glossary or summary written
        ep_meta = storage.load_episode_metadata("Blue Period", "S01E05") or {}
        assert not ep_meta.get("translated")
        assert ep_meta.get("translation_status") != "completed"
        proj_meta = storage.load_project_metadata("Blue Period") or {}
        assert not (proj_meta.get("glossary") or {}).get("terms")

        # Queue item released as pending with partial_progress=True and mode="gaps"
        row = TranslationQueue().get_item(queue_id)
        assert row["status"] == "pending"
        opts = json.loads(row["options"])
        assert opts.get("partial_progress") is True
        assert opts.get("mode") == "gaps"

        # Claiming the released queue item again builds a workspace with ONLY the 302 untranslated lines
        reclaimed = service.prepare_task_workspace(queue_item_id=queue_id)
        assert reclaimed["success"] is True and reclaimed["status"] == "claimed"
        assert reclaimed["mode"] == "gaps"
        assert reclaimed["units"] == 302

    def test_review_gate_skips_review_when_all_chunks_progress_but_exceed_max_left(self, tmp_path, monkeypatch):
        lines = [f"Dialogue line {i} for review gate." for i in range(1, 676)]
        storage.create_project("ReviewGateShow", {"show_name": "ReviewGateShow", "target_language": "Greek"})
        storage.save_episode("ReviewGateShow", "S01E01", _cues(lines))
        queue_id = TranslationQueue().enqueue(
            project_name="ReviewGateShow",
            episode_name="S01E01",
            priority=PRIORITY_MANUAL,
            kind=KIND_TRANSLATION,
            options={"engine": "agent", "mode": "gaps"},
        )

        review_prompts = []
        export_calls = []

        def partial_each_chunk(engine, exe, model, prompt, *a, **k):
            if "## The translation to check" in prompt:
                review_prompts.append(prompt)
                return agent_cli.Reply(text="OK", seconds=0.01)
            if "## Lines to fix" in prompt:
                return agent_cli.Reply(text="", seconds=0.01)
            req = []
            inside = False
            for ln in prompt.splitlines():
                if ln.startswith("## "):
                    inside = ln.startswith("## Lines to translate")
                    continue
                if inside:
                    m = re.match(r"^(\d+)\| (.*)$", ln)
                    if m:
                        req.append((int(m.group(1)), m.group(2)))
            # Translate 200 of chunk 1 (1..200), 100 of chunk 2 (251..350), 73 of chunk 3 (501..573) = 373 total
            out = []
            for uid, txt in req:
                if (1 <= uid <= 200) or (251 <= uid <= 350) or (501 <= uid <= 573):
                    out.append(f"{uid}| Ελ: {txt}")
            return agent_cli.Reply(text="\n".join(out), seconds=0.01)

        monkeypatch.setattr(agent_cli, "call_model", partial_each_chunk)
        service = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")
        monkeypatch.setattr(service, "_export", lambda *a, **k: export_calls.append(a) or None)
        runner = AgentRunner(service=service, exe_override={"antigravity": FAKE}, state_dir=tmp_path / "state")
        orig_put_back = runner._put_back

        def stop_after_first(task, why, crash=False):
            res = orig_put_back(task, why, crash=crash)
            runner.stop_event.set()
            return res

        monkeypatch.setattr(runner, "_put_back", stop_after_first)
        runner.start({"lanes": 1, "chunk_lines": 250, "fix_rounds": 1, "review": "fix"})
        _join(runner, timeout=60)

        assert review_prompts == []
        assert export_calls == []
        cues = storage.load_episode_data("ReviewGateShow", "S01E01")
        assert sum(1 for c in cues if (c.get("translations") or {}).get("el")) == 373
        reclaimed = service.prepare_task_workspace(queue_item_id=queue_id)
        assert reclaimed["status"] == "claimed" and reclaimed["mode"] == "gaps" and reclaimed["units"] == 302

    def test_ask_does_not_mark_model_recovered_or_reset_errors_on_prose_reply(self, tmp_path, monkeypatch):
        runner = _runner(tmp_path)
        model = runner.config["model"]
        runner.consecutive_errors = 2
        runner.recovering[model] = 0
        runner.quota_streak[model] = 3
        recovered_calls = []
        orig_recovered = runner._recovered

        def spy_recovered(m):
            recovered_calls.append(m)
            return orig_recovered(m)

        monkeypatch.setattr(runner, "_recovered", spy_recovered)
        monkeypatch.setattr(runner, "_still_mine", lambda *a, **k: True)
        monkeypatch.setattr(runner, "_usage", lambda *a, **k: None)

        units = [aw.Unit(id=1, kind="dialogue", text="Hello there.", cues=[1], start_ms=1000, end_ms=2000)]
        replies = iter([
            agent_cli.Reply(text="I am happy to help! Let me explain the scene first.", seconds=0.01,
                            tokens_in=50, tokens_out=20),
            agent_cli.Reply(text="1| Γεια σου εκεί.", seconds=0.01, tokens_in=50, tokens_out=10),
        ])
        monkeypatch.setattr(agent_cli, "call_model", lambda *a, **k: next(replies))

        tokens = [0, 0]
        res1 = runner._ask(0, model, lambda u, f: "prompt", units, tmp_path, "Show — S01E01", "Show", "S01E01", tokens)
        assert res1 is not None and res1["answers"] == {}
        assert recovered_calls == []
        assert runner.consecutive_errors == 2
        assert model in runner.recovering
        assert runner.quota_streak[model] == 3
        assert tokens == [50, 20]

        res2 = runner._ask(0, model, lambda u, f: "prompt", units, tmp_path, "Show — S01E01", "Show", "S01E01", tokens)
        assert res2 is not None and res2["answers"] == {1: "Γεια σου εκεί."}
        assert recovered_calls == [model]
        assert runner.consecutive_errors == 0
        assert model not in runner.recovering
        assert runner.quota_streak[model] == 0
        assert tokens == [100, 30]

    def test_zero_progress_rotates_to_fallback_model_and_completes_chunk(self, tmp_path, monkeypatch):
        lines = [f"Fallback rotation dialogue line {i}." for i in range(1, 251)]
        _show(lines=lines)
        called_models = []

        def primary_prose_fallback_ok(engine, exe, model, prompt, *a, **k):
            called_models.append(model)
            if model == "gemini-3.8-flash-low":
                return agent_cli.Reply(text="Here is a summary instead of translations.", seconds=0.01,
                                       tokens_in=100, tokens_out=20)
            return agent_cli.Reply(text=_api_answers(prompt), seconds=0.01, tokens_in=150, tokens_out=300)

        monkeypatch.setattr(agent_cli, "call_model", primary_prose_fallback_ok)
        runner = _run(tmp_path, model="gemini-3.8-flash-low", fallback_models=["claude-sonnet-5-5-low"],
                      chunk_lines=250, fix_rounds=1, review="off")

        assert called_models == ["gemini-3.8-flash-low", "claude-sonnet-5-5-low"]
        assert runner.session["episodes"] == 1
        assert runner.gave_up == 0
        assert runner.session["calls"] == 2
        assert runner.session["tokens_in"] == 250
        assert runner.session["tokens_out"] == 320
        assert all(t == f"Ελ: {s}" for s, t in _greek())

    def test_zero_progress_skips_paused_fallback_and_halves_chunk(self, tmp_path, monkeypatch):
        lines = [f"Paused fallback chunk split line {i}." for i in range(1, 251)]
        _show(lines=lines)
        calls = []

        def extract_units(prompt: str):
            req, inside = [], False
            for ln in prompt.splitlines():
                if ln.startswith("## "):
                    inside = ln.startswith("## Lines to translate")
                    continue
                if inside:
                    m = re.match(r"^(\d+)\| (.*)$", ln)
                    if m:
                        req.append((int(m.group(1)), m.group(2)))
            return req

        def smaller_chunks_succeed(engine, exe, model, prompt, *a, **k):
            req = extract_units(prompt)
            calls.append((model, len(req)))
            if len(req) > 150:
                return agent_cli.Reply(text="Too many lines to translate at once.", seconds=0.01,
                                       tokens_in=80, tokens_out=15)
            return agent_cli.Reply(text="\n".join(f"{uid}| Ελ: {txt}" for uid, txt in req), seconds=0.01,
                                   tokens_in=60, tokens_out=120)

        monkeypatch.setattr(agent_cli, "call_model", smaller_chunks_succeed)
        service = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")
        runner = AgentRunner(service=service, exe_override={"antigravity": FAKE}, state_dir=tmp_path / "state")
        runner.pauses["claude-sonnet-5-5-low"] = time.time() + 3600
        runner.start({"lanes": 1, "model": "gemini-3.8-flash-low", "fallback_models": ["claude-sonnet-5-5-low"],
                      "chunk_lines": 250, "fix_rounds": 1, "review": "off"})
        _join(runner, timeout=60)

        assert all(m == "gemini-3.8-flash-low" for m, _ in calls)
        assert [n for _, n in calls] == [250, 125, 125]
        assert runner.session["episodes"] == 1
        assert runner.gave_up == 0
        assert all(t == f"Ελ: {s}" for s, t in _greek())

    def test_zero_progress_halves_chunk_when_fallback_also_returns_zero_lines(self, tmp_path, monkeypatch):
        lines = [f"Fallback and split line {i}." for i in range(1, 251)]
        _show(lines=lines)
        calls = []

        def extract_units(prompt: str):
            req, inside = [], False
            for ln in prompt.splitlines():
                if ln.startswith("## "):
                    inside = ln.startswith("## Lines to translate")
                    continue
                if inside:
                    m = re.match(r"^(\d+)\| (.*)$", ln)
                    if m:
                        req.append((int(m.group(1)), m.group(2)))
            return req

        def both_fail_large_succeed_small(engine, exe, model, prompt, *a, **k):
            req = extract_units(prompt)
            calls.append((model, len(req)))
            if len(req) > 150:
                return agent_cli.Reply(text="No translated lines here.", seconds=0.01)
            return agent_cli.Reply(text="\n".join(f"{uid}| Ελ: {txt}" for uid, txt in req), seconds=0.01)

        monkeypatch.setattr(agent_cli, "call_model", both_fail_large_succeed_small)
        runner = _run(tmp_path, model="gemini-3.8-flash-low", fallback_models=["claude-sonnet-5-5-low"],
                      chunk_lines=250, fix_rounds=1, review="off")

        assert calls == [
            ("gemini-3.8-flash-low", 250),
            ("claude-sonnet-5-5-low", 250),
            ("gemini-3.8-flash-low", 125),
            ("gemini-3.8-flash-low", 125),
        ]
        assert runner.session["episodes"] == 1
        assert runner.gave_up == 0
        assert all(t == f"Ελ: {s}" for s, t in _greek())

    def test_zero_progress_partial_subchunk_preserved_when_second_half_fails(self, tmp_path, monkeypatch):
        lines = [f"Partial subchunk persistence line {i}." for i in range(1, 251)]
        storage.create_project("SplitPartialShow", {"show_name": "SplitPartialShow", "target_language": "Greek"})
        storage.save_episode("SplitPartialShow", "S01E01", _cues(lines))
        queue_id = TranslationQueue().enqueue(
            project_name="SplitPartialShow",
            episode_name="S01E01",
            priority=PRIORITY_MANUAL,
            kind=KIND_TRANSLATION,
            options={"engine": "agent", "mode": "full"},
        )

        def first_half_only(engine, exe, model, prompt, *a, **k):
            req, inside = [], False
            for ln in prompt.splitlines():
                if ln.startswith("## "):
                    inside = ln.startswith("## Lines to translate")
                    continue
                if inside:
                    m = re.match(r"^(\d+)\| (.*)$", ln)
                    if m:
                        req.append((int(m.group(1)), m.group(2)))
            # Fail full 250-line chunk; succeed on first half (1..125); fail second half (126..250) at all sizes.
            if len(req) <= 125 and all(uid <= 125 for uid, _ in req):
                return agent_cli.Reply(text="\n".join(f"{uid}| Ελ: {txt}" for uid, txt in req), seconds=0.01)
            return agent_cli.Reply(text="Still no translations.", seconds=0.01)

        monkeypatch.setattr(agent_cli, "call_model", first_half_only)
        service = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")
        runner = AgentRunner(service=service, exe_override={"antigravity": FAKE}, state_dir=tmp_path / "state")
        orig_put_back = runner._put_back

        def stop_after_first(task, why, crash=False):
            res = orig_put_back(task, why, crash=crash)
            runner.stop_event.set()
            return res

        monkeypatch.setattr(runner, "_put_back", stop_after_first)
        runner.start({"lanes": 1, "model": "gemini-3.8-flash-low", "fallback_models": [],
                      "chunk_lines": 250, "fix_rounds": 1, "review": "off"})
        _join(runner, timeout=60)

        cues = storage.load_episode_data("SplitPartialShow", "S01E01")
        assert sum(1 for c in cues if (c.get("translations") or {}).get("el")) == 125
        for idx in range(125):
            assert cues[idx]["translations"]["el"] == f"Ελ: {lines[idx]}"
        for idx in range(125, 250):
            assert not (cues[idx].get("translations") or {}).get("el")
        row = TranslationQueue().get_item(queue_id)
        assert row["status"] == "pending"
        opts = json.loads(row["options"])
        assert opts.get("partial_progress") is True
        assert opts.get("mode") == "gaps"

    def test_concurrent_quota_failures_coalesce_single_probe_and_600s_pause(self, tmp_path, monkeypatch):
        import threading

        runner = _runner(tmp_path)
        model = "gemini-3.8-flash-low"
        runner.config["engine"] = "antigravity"
        runner.config["model"] = model
        runner.config["fallback_models"] = ["claude-sonnet-5-5-low"]

        probe_calls = []
        lock_free_during_probe = []

        def slow_quota(exe):
            probe_calls.append(exe)
            # Verify self.lock is NOT held during the subprocess call by acquiring it from a separate thread.
            acquired = []

            def try_lock():
                got = runner.lock.acquire(blocking=False)
                if got:
                    runner.lock.release()
                acquired.append(got)

            t = threading.Thread(target=try_lock)
            t.start()
            t.join(timeout=5)
            lock_free_during_probe.append(acquired == [True])
            time.sleep(0.15)
            return None

        monkeypatch.setattr(agent_cli, "antigravity_quota", slow_quota)

        barrier = threading.Barrier(3)
        errors = []

        def worker(lane):
            try:
                barrier.wait(timeout=5)
                runner._failure(
                    agent_cli.Reply(failure="quota", message="RESOURCE_EXHAUSTED", wait=None),
                    model,
                    lane,
                    "Show — S01E01",
                )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert errors == []
        assert len(probe_calls) == 1
        assert lock_free_during_probe == [True]
        assert runner.session["quota_hits"] == 1
        assert runner.quota_streak[model] == 1
        assert model not in runner._quota_probing
        pause_remaining = runner.pauses[model] - time.time()
        assert 580 <= pause_remaining <= 610

    def test_pick_skips_model_while_quota_probing(self, tmp_path):
        runner = _runner(tmp_path)
        primary = "gemini-3.8-flash-low"
        fallback = "claude-sonnet-5-5-low"
        runner.config["model"] = primary
        runner.config["fallback_models"] = [fallback]

        with runner.lock:
            runner._quota_probing.add(primary)

        assert runner._available(primary) is False
        picked, wait = runner._pick()
        assert picked == fallback
        assert wait == 0.0

        runner.config["fallback_models"] = []
        picked_none, short_wait = runner._pick()
        assert picked_none is None
        assert 0 < short_wait <= 10.0

    def test_quota_probe_exception_clears_probing_guard_and_supports_bare_runner(self, tmp_path, monkeypatch):
        import threading

        runner = _runner(tmp_path)
        model = "gemini-3.8-flash-low"
        runner.config["engine"] = "antigravity"
        runner.config["model"] = model

        def boom(force=False):
            raise RuntimeError("quota probe failed")

        monkeypatch.setattr(runner, "quota_status", boom)

        with pytest.raises(RuntimeError, match="quota probe failed"):
            runner._failure(agent_cli.Reply(failure="quota", message="quota exhausted"), model, 0, "Show — S01E01")

        assert model not in runner._quota_probing
        assert runner._available(model) is True

        # Backward compatibility for runner instances created with AgentRunner.__new__
        bare = AgentRunner.__new__(AgentRunner)
        bare.lock = threading.RLock()
        bare.config = {"engine": "claude", "model": "m1", "fallback_models": []}
        bare.pauses = {}
        bare.recovering = {}
        bare.quota_streak = {}
        bare.session = {"quota_hits": 0}
        bare.log = lambda *a, **k: None
        bare._save = lambda: None

        assert bare._pick() == ("m1", 0.0)
        bare._failure(agent_cli.Reply(failure="quota", message="quota", wait=None), "m1", 0, "Show — S01E01")
        assert bare.session["quota_hits"] == 1
        assert "m1" not in bare._quota_probing
        assert bare.pauses["m1"] > time.time()


class TestSubmissionConcurrency:
    def test_distinct_show_submissions_overlap_during_tm_and_export(self, tmp_path, monkeypatch):
        import threading
        from services.agent_tasks import submission as submission_mod

        _show("ShowAlpha", ("S01E01",))
        _show("ShowBeta", ("S01E01",))

        def fast_model(engine, exe, model, prompt, *a, **k):
            return agent_cli.Reply(text=_api_answers(prompt), seconds=0.01, tokens_in=20, tokens_out=40)

        monkeypatch.setattr(agent_cli, "call_model", fast_model)

        tm_barrier = threading.Barrier(2, timeout=10)
        export_barrier = threading.Barrier(2, timeout=10)
        tm_shows = []
        export_shows = []
        rec_lock = threading.Lock()

        def fake_tm_writeback(cues, *, project_name, **kwargs):
            with rec_lock:
                tm_shows.append(project_name)
            tm_barrier.wait()
            return SimpleNamespace(stored_count=0, error=None)

        monkeypatch.setattr(submission_mod, "writeback_filtered_translations", fake_tm_writeback)

        service = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")

        def fake_export(project_name, episode_name, cues, overwrite=False):
            with rec_lock:
                export_shows.append(project_name)
            export_barrier.wait()
            return str(tmp_path / f"{project_name}_{episode_name}.el.srt")

        monkeypatch.setattr(service, "_export", fake_export)

        runner = AgentRunner(service=service, exe_override={"antigravity": FAKE}, state_dir=tmp_path / "state")
        assert not hasattr(runner, "submit_lock")
        runner.start({"lanes": 2, "review": "off"})
        _join(runner, timeout=30)

        assert runner.session["episodes"] == 2
        assert set(tm_shows) == {"ShowAlpha", "ShowBeta"}
        assert set(export_shows) == {"ShowAlpha", "ShowBeta"}
        assert all(t == f"Ελ: {s}" for s, t in _greek("ShowAlpha", "S01E01"))
        assert all(t == f"Ελ: {s}" for s, t in _greek("ShowBeta", "S01E01"))

    def test_same_show_concurrent_submissions_preserve_metadata_and_summaries(self, tmp_path, monkeypatch):
        import threading
        from utils.episode_summaries import EpisodeSummaryManager

        project = "SharedShow"
        _show(project, ("S01E01", "S01E02"))

        service = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")
        t1 = service.claim()
        t2 = service.claim()
        assert t1["success"] and t2["success"]

        for task in (t1, t2):
            folder = Path(task["workspace_dir"])
            plan = json.loads((folder / aw.PLAN_FILE).read_text(encoding="utf-8"))
            units = aw.units_from_plan(plan)
            answers = {u.id: f"Ελ: {u.text}" for u in units}
            work = folder / aw.WORK_FILE
            work.write_text(aw.write_answers(work.read_text(encoding="utf-8"), answers), encoding="utf-8")

        # Slow down read-modify-write windows so unlocked concurrent writers would drop updates.
        orig_load_all = EpisodeSummaryManager.load_all
        orig_load_meta = storage.load_project_metadata

        def slow_load_all(self):
            res = orig_load_all(self)
            time.sleep(0.03)
            return res

        def slow_load_meta(name):
            res = orig_load_meta(name)
            if name == project:
                time.sleep(0.02)
            return res

        monkeypatch.setattr(EpisodeSummaryManager, "load_all", slow_load_all)
        monkeypatch.setattr(storage, "load_project_metadata", slow_load_meta)

        start_barrier = threading.Barrier(2, timeout=10)
        results = {}
        errors = []

        def submit_one(key, task_id, *, guide, terms, summary):
            try:
                start_barrier.wait()
                results[key] = service.submit_task_result(
                    task_id,
                    context_guide=guide,
                    new_terms=terms,
                    episode_summary=summary,
                )
            except Exception as exc:
                errors.append(exc)

        th1 = threading.Thread(
            target=submit_one,
            args=("e1", t1["task_id"]),
            kwargs={
                "guide": "SharedShow takes place at the coastal station with Inspector Johnny.",
                "terms": [{"term": "Inspector Johnny", "translation": "Επιθεωρητής Τζόνι", "category": "character"}],
                "summary": "Johnny disappears from the coastal station late at night.",
            },
        )
        th2 = threading.Thread(
            target=submit_one,
            args=("e2", t2["task_id"]),
            kwargs={
                "guide": None,
                "terms": [{"term": "Harbor Precinct", "translation": "Λιμενικό Τμήμα", "category": "place"}],
                "summary": "The team searches the Harbor Precinct for clues at dawn.",
            },
        )
        th1.start()
        th2.start()
        th1.join(timeout=30)
        th2.join(timeout=30)

        assert not errors
        assert results["e1"]["success"] and results["e2"]["success"]

        meta = orig_load_meta(project) or {}
        assert "Inspector Johnny" in (meta.get("context_guide") or "")
        saved_terms = {t.get("term"): t.get("translation") for t in (meta.get("glossary") or {}).get("terms", [])}
        assert saved_terms.get("Inspector Johnny") == "Επιθεωρητής Τζόνι"
        assert saved_terms.get("Harbor Precinct") == "Λιμενικό Τμήμα"

        summaries = EpisodeSummaryManager(project).load_all()
        assert summaries.get("S01E01") == "Johnny disappears from the coastal station late at night."
        assert summaries.get("S01E02") == "The team searches the Harbor Precinct for clues at dawn."

    @pytest.mark.timing
    def test_multi_lane_distinct_show_submission_scales_near_o1(self, tmp_path, monkeypatch):
        import threading
        from services.agent_tasks import submission as submission_mod

        shows = [f"BenchShow{i}" for i in range(4)]
        for name in shows:
            _show(name, ("S01E01",))

        def fast_model(engine, exe, model, prompt, *a, **k):
            return agent_cli.Reply(text=_api_answers(prompt), seconds=0.01, tokens_in=20, tokens_out=40)

        monkeypatch.setattr(agent_cli, "call_model", fast_model)

        io_delay = 0.25  # 0.5s per submission (TM + export); serialized 4-lane would be >= 2s
        state = {"active": 0, "peak": 0, "first_enter": None, "last_exit": None}
        state_lock = threading.Lock()

        def enter_io():
            now = time.monotonic()
            with state_lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                if state["first_enter"] is None:
                    state["first_enter"] = now

        def exit_io():
            now = time.monotonic()
            with state_lock:
                state["active"] -= 1
                state["last_exit"] = now

        def slow_tm_writeback(cues, **kwargs):
            enter_io()
            try:
                time.sleep(io_delay)
            finally:
                exit_io()
            return SimpleNamespace(stored_count=0, error=None)

        monkeypatch.setattr(submission_mod, "writeback_filtered_translations", slow_tm_writeback)

        service = AgentTaskService(tasks_dir=tmp_path / "agent_tasks")

        def slow_export(project_name, episode_name, cues, overwrite=False):
            enter_io()
            try:
                time.sleep(io_delay)
            finally:
                exit_io()
            return str(tmp_path / f"{project_name}_{episode_name}.el.srt")

        monkeypatch.setattr(service, "_export", slow_export)

        runner = AgentRunner(service=service, exe_override={"antigravity": FAKE}, state_dir=tmp_path / "state")
        runner.start({"lanes": 4, "review": "off"})
        _join(runner, timeout=30)

        assert runner.session["episodes"] == 4
        assert state["peak"] >= 3
        wall = state["last_exit"] - state["first_enter"]
        # 4 lanes overlapping 0.5s of I/O should finish well under the 2s serialized floor.
        assert wall < 1.5, f"Expected near-O(1) submission overlap across 4 shows, got {wall:.3f}s (peak={state['peak']})"




class TestRunnerEventProjects:
    """#608: ``agent_runner`` events name the shows of the episodes in hand."""

    def test_transition_sends_the_projects_in_hand(self, tmp_path, monkeypatch):
        runner = _runner(tmp_path)
        events = _record_events(monkeypatch)

        runner._transition("idle", "nothing to do")
        runner.held = {"t1": "Show A"}
        runner.lanes = {0: {"task": "t1", "project": "Show A"}, 1: {"task": None, "project": None}}
        runner._transition("running", "")
        runner.lanes[1] = {"task": "t2", "project": "Show B"}
        runner._transition("stopping", "")

        assert [data for kind, data in events if kind == "agent_runner"] == [
            {"status": "idle", "message": "nothing to do", "project_names": []},
            {"status": "running", "message": "", "project_names": ["Show A"], "project_name": "Show A"},
            {"status": "stopping", "message": "", "project_names": ["Show A", "Show B"]},
        ]
