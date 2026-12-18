"""Tests for routing ADK operations and routers through run_adk_agent_rate_limited."""

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import google.api_core.exceptions
import pytest

from adk_agents import operations
from adk_agents.llm_factory import RETRY_CONFIG
from utils.rate_limiter import DailyLimitExhausted


class _StubLimiter:
    """Minimal RateLimiter stub that tracks acquire, backoff, and daily-limit signals."""

    def __init__(self):
        self.acquire_calls = 0
        self.rate_limit_delays = []
        self.daily_limit_triggers = []
        self.daily_limit_clears = 0
        self._daily_count = 0
        self.daily_limit = 1500
        self._daily_reset = None

    async def acquire(self):
        self.acquire_calls += 1

    def report_rate_limit(self, delay: float):
        self.rate_limit_delays.append(delay)

    def trigger_daily_limit(self, reset_time=None):
        self.daily_limit_triggers.append(reset_time)

    def clear_daily_exhausted_latch(self):
        self.daily_limit_clears += 1

    def get_stats(self):
        # Return False so rate_limited_call sleeps (which tests patch to no-op)
        return {"is_backing_off": False}


def _make_event(text: str):
    return SimpleNamespace(
        content=SimpleNamespace(parts=[SimpleNamespace(text=text)])
    )


class _StubRunner:
    """Fake ADK Runner whose run_async executes a scripted sequence of responses/errors."""

    def __init__(self, script, session_log):
        self._script = script
        self._session_log = session_log

    async def run_async(self, *, user_id, session_id, new_message):
        self._session_log.append((session_id, user_id))
        outcome = self._script.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        for chunk in outcome:
            yield _make_event(chunk)


def _patch_limiter_and_sleep(monkeypatch, limiter_map=None):
    """Patch per_model_rate_limiter.get_limiter and asyncio.sleep for fast deterministic tests."""
    limiters = limiter_map if limiter_map is not None else {}
    requested_models = []

    def _get_limiter(model_name):
        requested_models.append(model_name)
        if model_name not in limiters:
            limiters[model_name] = _StubLimiter()
        return limiters[model_name]

    monkeypatch.setattr(
        "utils.rate_limiter.per_model_rate_limiter.get_limiter",
        _get_limiter,
    )
    monkeypatch.setattr("utils.api_call_wrapper.asyncio.sleep", AsyncMock())
    return limiters, requested_models


def _patch_session_factory(monkeypatch, script):
    """Patch _create_session_and_runner to record every session created and return _StubRunner."""
    created_sessions = []
    run_sessions = []
    counter = {"n": 0}

    async def _fake_create_session_and_runner(agent, prefix, user_id="default_user"):
        counter["n"] += 1
        sid = f"{prefix}_session_{counter['n']}"
        created_sessions.append((sid, user_id, agent))
        return _StubRunner(script, run_sessions), sid

    monkeypatch.setattr(
        operations, "_create_session_and_runner", _fake_create_session_and_runner
    )
    return created_sessions, run_sessions


# ---------------------------------------------------------------------------
# 1. Core helper: run_adk_agent_rate_limited
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_helper_retries_429_with_fresh_session_and_reports_backoff(monkeypatch):
    limiters, requested = _patch_limiter_and_sleep(monkeypatch)
    script = [
        google.api_core.exceptions.ResourceExhausted(
            "429 per minute quota exceeded; retry after 3 seconds"
        ),
        ["Hello ", "world"],
    ]
    created_sessions, run_sessions = _patch_session_factory(monkeypatch, script)

    text = await operations.run_adk_agent_rate_limited(
        agent=object(),
        prompt="Say hi",
        model_name="gemini-2.5-flash",
        prefix="unit",
        user_id="custom_user",
        base_delay=1.0,
    )

    assert text == "Hello world"
    assert requested == ["gemini-2.5-flash"]
    lim = limiters["gemini-2.5-flash"]
    assert lim.acquire_calls == 2
    assert len(lim.rate_limit_delays) == 1
    assert lim.rate_limit_delays[0] >= 3.0
    assert lim.daily_limit_triggers == []
    # Fresh ephemeral session created on each retry attempt
    assert [s[0] for s in created_sessions] == ["unit_session_1", "unit_session_2"]
    assert [s[1] for s in created_sessions] == ["custom_user", "custom_user"]
    assert run_sessions == [
        ("unit_session_1", "custom_user"),
        ("unit_session_2", "custom_user"),
    ]


@pytest.mark.asyncio
async def test_helper_retries_503_with_fresh_session(monkeypatch):
    limiters, _ = _patch_limiter_and_sleep(monkeypatch)
    script = [
        google.api_core.exceptions.ServiceUnavailable("503 model overloaded"),
        ["Recovered"],
    ]
    created_sessions, _ = _patch_session_factory(monkeypatch, script)

    text = await operations.run_adk_agent_rate_limited(
        agent=object(),
        prompt="Ping",
        model_name="gemini-flash-lite-latest",
        prefix="retry503",
    )

    assert text == "Recovered"
    assert limiters["gemini-flash-lite-latest"].acquire_calls == 2
    assert len({s[0] for s in created_sessions}) == 2


@pytest.mark.asyncio
async def test_helper_daily_quota_429_triggers_daily_limit_and_stops_immediately(monkeypatch):
    limiters, _ = _patch_limiter_and_sleep(monkeypatch)
    script = [
        google.api_core.exceptions.ResourceExhausted(
            "429 GenerateRequestsPerDayPerProjectPerModel quota exceeded"
        ),
        ["Should never be reached"],
    ]
    created_sessions, _ = _patch_session_factory(monkeypatch, script)

    with pytest.raises(DailyLimitExhausted):
        await operations.run_adk_agent_rate_limited(
            agent=object(),
            prompt="Ping",
            model_name="gemini-2.5-pro",
            prefix="daily",
        )

    lim = limiters["gemini-2.5-pro"]
    assert lim.acquire_calls == 1
    assert len(lim.daily_limit_triggers) == 1
    assert lim.rate_limit_delays == []
    assert len(created_sessions) == 1
    assert len(script) == 1  # second scripted item was never consumed


# ---------------------------------------------------------------------------
# 2. All four operations in backend/adk_agents/operations.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_glossary_adk_retries_429_and_returns_parsed_glossary(monkeypatch):
    limiters, requested = _patch_limiter_and_sleep(monkeypatch)
    monkeypatch.setattr(operations, "create_cartographer_agent", lambda **kw: object())
    payload = json.dumps(
        {"terms": [{"term": "Goku", "translation": "Γκόκου", "type": "person"}]}
    )
    script = [
        google.api_core.exceptions.ResourceExhausted("429 per minute limit; retry after 1s"),
        [payload],
    ]
    created_sessions, _ = _patch_session_factory(monkeypatch, script)

    glossary, debug = await operations.generate_glossary_adk(
        ["Hello Goku!"], "Dragon Ball", "Greek", model_name="gemini-2.5-flash"
    )

    assert glossary["terms"] and glossary["terms"][0]["term"] == "Goku"
    assert debug["model"] == "gemini-2.5-flash"
    assert requested == ["gemini-2.5-flash"]
    lim = limiters["gemini-2.5-flash"]
    assert lim.acquire_calls == 2
    assert len(lim.rate_limit_delays) == 1
    assert len({s[0] for s in created_sessions}) == 2


@pytest.mark.asyncio
async def test_research_project_adk_retries_429_and_returns_findings(monkeypatch):
    limiters, requested = _patch_limiter_and_sleep(monkeypatch)
    monkeypatch.setattr(operations, "create_research_agent", lambda **kw: object())
    script = [
        google.api_core.exceptions.ResourceExhausted("429 per minute limit; retry after 1s"),
        ["<research_findings>## Characters\n- Eren</research_findings>"],
    ]
    created_sessions, _ = _patch_session_factory(monkeypatch, script)

    data, debug = await operations.research_project_adk(
        "Attack on Titan", ["Fight!"], "Greek", model_name="gemini-2.5-flash"
    )

    assert "Eren" in data["findings"]
    assert debug["model"] == "gemini-2.5-flash"
    assert requested == ["gemini-2.5-flash"]
    assert limiters["gemini-2.5-flash"].acquire_calls == 2
    assert len(limiters["gemini-2.5-flash"].rate_limit_delays) == 1
    assert len({s[0] for s in created_sessions}) == 2


@pytest.mark.asyncio
async def test_translate_batch_adk_retries_429_and_returns_translations(monkeypatch):
    limiters, requested = _patch_limiter_and_sleep(monkeypatch)
    monkeypatch.setattr(operations, "create_translator_agent", lambda **kw: object())
    script = [
        google.api_core.exceptions.ResourceExhausted("429 per minute limit; retry after 1s"),
        ["1| Γεια σου\n2| Καλημέρα"],
    ]
    created_sessions, _ = _patch_session_factory(monkeypatch, script)

    lines, debug = await operations.translate_batch_adk(
        ["Hello", "Good morning"],
        {"terms": []},
        "Greek",
        model_name="gemini-2.5-flash",
    )

    assert lines == ["Γεια σου", "Καλημέρα"]
    assert debug["model"] == "gemini-2.5-flash"
    assert requested == ["gemini-2.5-flash"]
    assert limiters["gemini-2.5-flash"].acquire_calls == 2
    assert len(limiters["gemini-2.5-flash"].rate_limit_delays) == 1
    assert len({s[0] for s in created_sessions}) == 2


@pytest.mark.asyncio
async def test_enhance_context_guide_adk_retries_429_and_returns_guide(monkeypatch):
    limiters, requested = _patch_limiter_and_sleep(monkeypatch)
    monkeypatch.setattr(operations, "create_model", lambda *a, **kw: "gemini-2.5-flash")
    monkeypatch.setattr(operations, "Agent", lambda **kw: object())
    script = [
        google.api_core.exceptions.ResourceExhausted("429 per minute limit; retry after 1s"),
        ["TONE: Dramatic and tense."],
    ]
    created_sessions, _ = _patch_session_factory(monkeypatch, script)

    guide, debug = await operations.enhance_context_guide_adk(
        "Research notes", "Dark", "Greek", model_name="gemini-2.5-flash"
    )

    assert guide == "TONE: Dramatic and tense."
    assert debug["model"] == "gemini-2.5-flash"
    assert requested == ["gemini-2.5-flash"]
    assert limiters["gemini-2.5-flash"].acquire_calls == 2
    assert len(limiters["gemini-2.5-flash"].rate_limit_delays) == 1
    assert len({s[0] for s in created_sessions}) == 2


@pytest.mark.asyncio
async def test_operations_preserve_fallback_shapes_on_daily_quota(monkeypatch):
    limiters, _ = _patch_limiter_and_sleep(monkeypatch)
    monkeypatch.setattr(operations, "create_cartographer_agent", lambda **kw: object())
    monkeypatch.setattr(operations, "create_research_agent", lambda **kw: object())
    monkeypatch.setattr(operations, "create_translator_agent", lambda **kw: object())
    monkeypatch.setattr(operations, "create_model", lambda *a, **kw: "gemini-2.5-flash")
    monkeypatch.setattr(operations, "Agent", lambda **kw: object())

    daily_err = lambda: google.api_core.exceptions.ResourceExhausted(
        "429 GenerateRequestsPerDayPerProjectPerModel exceeded"
    )
    script = [daily_err(), daily_err(), daily_err(), daily_err()]
    _patch_session_factory(monkeypatch, script)

    glossary, g_dbg = await operations.generate_glossary_adk(
        ["Hi"], "Show", "Greek", model_name="gemini-2.5-flash"
    )
    assert glossary == {"terms": []}
    assert "error" in g_dbg

    research, r_dbg = await operations.research_project_adk(
        "Show", ["Hi"], "Greek", model_name="gemini-2.5-flash"
    )
    assert research["findings"] == ""
    assert "error" in research and "error" in r_dbg

    translated, t_dbg = await operations.translate_batch_adk(
        ["Hello"], {"terms": []}, "Greek", model_name="gemini-2.5-flash"
    )
    assert translated == ["Hello"]
    assert "error" in t_dbg

    guide, c_dbg = await operations.enhance_context_guide_adk(
        "Research", "Show", "Greek", model_name="gemini-2.5-flash"
    )
    assert guide == ""
    assert "error" in c_dbg

    lim = limiters["gemini-2.5-flash"]
    # Each of the 4 calls stopped immediately on daily quota (no retries)
    assert lim.acquire_calls == 4
    assert len(lim.daily_limit_triggers) == 4


# ---------------------------------------------------------------------------
# 3. Four affected routers (all 5 direct runner.run_async call sites)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_glossary_context_router_uses_rate_limited_helper(monkeypatch):
    from routers import glossary_context as gc

    limiters, requested = _patch_limiter_and_sleep(monkeypatch)
    monkeypatch.setattr("services.agy_llm.agent_mode", lambda: False)
    monkeypatch.setattr(
        gc.storage,
        "load_project_metadata",
        lambda name: {
            "show_name": "My Show",
            "target_language": "Greek",
            "glossary": {"terms": []},
        },
    )
    monkeypatch.setattr(gc, "_gather_project_text", AsyncMock(return_value=["Line 1"]))
    monkeypatch.setattr(gc, "create_research_agent", lambda **kw: object())
    monkeypatch.setattr(gc, "create_cartographer_agent", lambda **kw: object())

    updates = []
    monkeypatch.setattr(gc, "update_job", lambda jid, **kw: updates.append(kw))

    glossary_json = json.dumps(
        {"terms": [{"term": "Zelda", "translation": "Ζέλντα", "type": "person"}]}
    )
    script = [
        google.api_core.exceptions.ResourceExhausted("429 per minute; retry after 1s"),
        ["Research notes on Zelda"],
        google.api_core.exceptions.ResourceExhausted("429 per minute; retry after 1s"),
        [glossary_json],
    ]
    created_sessions, _ = _patch_session_factory(monkeypatch, script)

    await gc._process_enhance_glossary(
        "job-1", "My Show", ["ep1"], "gemini-2.5-flash", enable_research=True
    )

    final = updates[-1]
    assert final["status"] == "completed"
    assert final["result"]["terms"][0]["term"] == "Zelda"
    assert requested == ["gemini-2.5-flash", "gemini-2.5-flash"]
    lim = limiters["gemini-2.5-flash"]
    assert lim.acquire_calls == 4
    assert len(lim.rate_limit_delays) == 2
    assert len({s[0] for s in created_sessions}) == 4


@pytest.mark.asyncio
async def test_pipeline_scan_episode_uses_rate_limited_helper(monkeypatch):
    from routers import pipeline

    limiters, requested = _patch_limiter_and_sleep(monkeypatch)
    saved_meta = {}
    monkeypatch.setattr(
        pipeline.storage,
        "load_project_metadata",
        lambda name: {"target_language": "Greek", "glossary": {"terms": []}},
    )
    monkeypatch.setattr(
        pipeline.storage,
        "load_episode",
        lambda p, e: {"data": [{"original": "Hello Link"}]},
    )
    monkeypatch.setattr(
        pipeline.storage,
        "save_project_metadata",
        lambda p, m: saved_meta.update(m),
    )
    monkeypatch.setattr(pipeline.adk_session_manager, "update_glossary", AsyncMock())
    monkeypatch.setattr(pipeline, "_invalidate_translation_cache", lambda m: None)
    monkeypatch.setattr(pipeline, "create_cartographer_agent", lambda **kw: object())

    updates = []
    monkeypatch.setattr(pipeline, "update_job", lambda jid, **kw: updates.append(kw))

    glossary_json = json.dumps(
        {"terms": [{"term": "Link", "translation": "Λινκ", "type": "person"}]}
    )
    script = [
        google.api_core.exceptions.ResourceExhausted("429 per minute; retry after 1s"),
        [glossary_json],
    ]
    created_sessions, _ = _patch_session_factory(monkeypatch, script)

    await pipeline._process_scan_episode("job-2", "My Show", "ep1", "gemini-2.5-flash")

    assert updates[-1]["status"] == "completed"
    assert saved_meta["glossary"]["terms"][0]["term"] == "Link"
    assert requested == ["gemini-2.5-flash"]
    assert limiters["gemini-2.5-flash"].acquire_calls == 2
    assert len(limiters["gemini-2.5-flash"].rate_limit_delays) == 1
    assert len({s[0] for s in created_sessions}) == 2


@pytest.mark.asyncio
async def test_episodes_retranslate_single_line_uses_rate_limited_helper(monkeypatch, tmp_path):
    from routers import episodes

    limiters, requested = _patch_limiter_and_sleep(monkeypatch)
    monkeypatch.setattr(episodes, "validate_llm_access", lambda: None)
    monkeypatch.setattr("services.agy_llm.agent_mode", lambda: False)
    ep_dir = tmp_path / "ep1"
    ep_dir.mkdir()
    monkeypatch.setattr(episodes.storage, "episode_dir", lambda p, e: ep_dir)
    monkeypatch.setattr(
        episodes.storage,
        "load_episode",
        lambda p, e: {"data": [{"original": "Hello world", "translated": "Old"}]},
    )
    monkeypatch.setattr(
        episodes.storage,
        "load_project_metadata",
        lambda p: {"target_language": "Greek", "glossary": {"terms": []}},
    )
    monkeypatch.setattr(episodes.storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(episodes.storage, "save_episode", lambda *a, **kw: None)
    monkeypatch.setattr("adk_agents.create_translation_pipeline", lambda **kw: object())

    script = [
        google.api_core.exceptions.ResourceExhausted("429 per minute; retry after 1s"),
        ['<line index="1">Γεια σου κόσμε</line>'],
    ]
    created_sessions, _ = _patch_session_factory(monkeypatch, script)

    resp = await episodes.retranslate_single_line(
        "My Show",
        "ep1",
        {"line_index": 0, "model": "gemini-2.5-flash"},
    )
    body = json.loads(resp.body.decode())

    assert body["status"] == "success"
    assert body["translated"] == "Γεια σου κόσμε"
    assert requested == ["gemini-2.5-flash"]
    assert limiters["gemini-2.5-flash"].acquire_calls == 2
    assert len(limiters["gemini-2.5-flash"].rate_limit_delays) == 1
    assert len({s[0] for s in created_sessions}) == 2


@pytest.mark.asyncio
async def test_projects_test_translation_uses_rate_limited_helper(monkeypatch):
    from routers import projects
    from routers.schemas import TestTranslationRequest

    limiters, requested = _patch_limiter_and_sleep(monkeypatch)
    monkeypatch.setattr(projects, "validate_api_key", lambda: None)
    monkeypatch.setattr(
        projects.storage,
        "load_project_metadata",
        lambda name: {"target_language": "Greek", "glossary": {"terms": []}},
    )
    monkeypatch.setattr("adk_agents.translator_agent.create_translator_agent", lambda **kw: object())

    script = [
        google.api_core.exceptions.ResourceExhausted("429 per minute; retry after 1s"),
        ['<line index="1">Καλημέρα</line>'],
    ]
    created_sessions, run_sessions = _patch_session_factory(monkeypatch, script)

    req = TestTranslationRequest(lines=["Good morning"], model_name="gemini-2.5-flash")
    result = await projects.test_project_translation("My Show", req)

    assert result["translations"] == [{"index": 1, "text": "Καλημέρα"}]
    assert requested == ["gemini-2.5-flash"]
    assert limiters["gemini-2.5-flash"].acquire_calls == 2
    assert len(limiters["gemini-2.5-flash"].rate_limit_delays) == 1
    assert len({s[0] for s in created_sessions}) == 2
    assert all(uid == "test_user" for _, uid in run_sessions)


# ---------------------------------------------------------------------------
# 4. No double-wrapping for existing rate_limited_call callers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_review_pipeline_does_not_double_acquire_rate_limiter(monkeypatch):
    from utils import review_pipeline

    limiter = _StubLimiter()
    monkeypatch.setattr("adk_agents.reviewer_agent.create_reviewer_agent", lambda **kw: object())

    script = [
        [
            json.dumps(
                [
                    {
                        "index": 1,
                        "scores": {
                            "accuracy": 0.9,
                            "fluency": 0.9,
                            "terminology": 0.9,
                            "tone": 0.9,
                        },
                        "issues": [],
                    }
                ]
            )
        ]
    ]
    _patch_session_factory(monkeypatch, script)

    # Ensure per_model_rate_limiter is NOT called by review_lines (it uses its own rate_limiter arg)
    pml_mock = MagicMock(side_effect=AssertionError("should not double-wrap via per_model_rate_limiter"))
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", pml_mock)

    results = await review_pipeline.run_review(
        parsed_srt=[{"original": "Hello", "translated": "Γεια"}],
        line_indices=[0],
        glossary={"terms": []},
        target_language="Greek",
        rate_limiter=limiter,
    )

    assert len(results) == 1
    assert limiter.acquire_calls == 1


@pytest.mark.asyncio
async def test_characters_router_does_not_double_acquire_rate_limiter(monkeypatch):
    from routers import characters

    limiter = _StubLimiter()
    monkeypatch.setattr(characters, "translation_rate_limiter", limiter)
    monkeypatch.setattr(
        characters.storage,
        "load_project_metadata",
        lambda name: {
            "show_name": "My Show",
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Alice", "type": "person"}]},
        },
    )
    monkeypatch.setattr(characters.storage, "list_episodes", lambda p: ["ep1"])
    monkeypatch.setattr(
        characters.storage,
        "load_episode",
        lambda p, e: {"data": [{"original": "Alice said hi"}]},
    )
    monkeypatch.setattr("adk_agents.profile_agent.create_profile_agent", lambda **kw: object())
    monkeypatch.setattr(characters, "CharacterProfileManager", lambda p: MagicMock(load_all=lambda: {}, save_all=lambda x: None))

    updates = []
    monkeypatch.setattr(characters, "update_job", lambda jid, **kw: updates.append(kw))

    script = [[json.dumps([{"name": "Alice", "gender": "feminine"}])]]
    _patch_session_factory(monkeypatch, script)

    pml_mock = MagicMock(side_effect=AssertionError("should not double-wrap via per_model_rate_limiter"))
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", pml_mock)

    await characters._process_profile_generation("job-char", "My Show", "gemini-2.5-flash")

    assert updates[-1]["status"] == "completed"
    assert limiter.acquire_calls == 1


# ---------------------------------------------------------------------------
# 5. Static guardrails: zero unwrapped calls & RETRY_CONFIG preserved
# ---------------------------------------------------------------------------


def test_no_unwrapped_run_async_or_collect_response_text_in_target_modules():
    backend_dir = Path(__file__).resolve().parent.parent

    # 1. None of the four affected routers should call .run_async() directly
    for rel in (
        "routers/glossary_context.py",
        "routers/pipeline.py",
        "routers/episodes.py",
        "routers/projects.py",
    ):
        tree = ast.parse((backend_dir / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "run_async":
                pytest.fail(f"Found direct .run_async usage in {rel}:{node.lineno}")

    # 2. In operations.py, run_async only lives inside _collect_response_text,
    #    and _collect_response_text is only called inside run_adk_agent_rate_limited.
    ops_tree = ast.parse((backend_dir / "adk_agents/operations.py").read_text(encoding="utf-8"))
    for func in ops_tree.body:
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(func):
            if isinstance(node, ast.Attribute) and node.attr == "run_async":
                assert func.name == "_collect_response_text", (
                    f"Unexpected run_async in operations.{func.name}"
                )
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_collect_response_text"
            ):
                assert func.name == "run_adk_agent_rate_limited", (
                    f"Unexpected unwrapped _collect_response_text call in operations.{func.name}"
                )

    # 3. RETRY_CONFIG remains attempts=1 so rate_limited_call owns backoff & daily quota detection
    assert RETRY_CONFIG.attempts == 1
