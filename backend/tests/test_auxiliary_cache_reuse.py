"""Tests for reusing active translation caches across auxiliary roles
(repair, reconciliation, review, and agent runner API review)."""

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from adk_agents.reviewer_agent import _build_glossary_ref, build_reviewer_instruction
from utils.structured_output import ReviewResponse
from services import agent_cli, agent_prompts as ap, agent_workspace as aw
from services.agent_runner import AgentRunner
from services.translation import atomic_runner, line_recovery
from services.translation.line_recovery import (
    _retranslate_minority_lines,
    _translate_missing_lines_with_context,
)
from utils import storage
from utils.jobs_manager import create_job, jobs
from utils.model_resolver import _DEFAULT_ROLE_MODELS, resolve_model
from utils.qc_funnel import run_repair_pass
from utils.review_pipeline import run_review
from utils.structured_output import SceneTranslationResponse


# ============================================================================
# 1. Model resolver inheritance for unset auxiliary roles
# ============================================================================


def test_resolve_model_auxiliary_roles_inherit_translation_model(monkeypatch):
    """repair, reconciliation, and review inherit translation_model when unset,
    honor explicit per-role overrides, and fall back to _DEFAULT_ROLE_MODELS."""
    monkeypatch.setattr(storage, "load_global_config", lambda: {})

    # Empty metadata -> _DEFAULT_ROLE_MODELS
    for role in ("repair", "reconciliation", "review"):
        assert resolve_model(role, {}, check_exhaustion=False) == _DEFAULT_ROLE_MODELS[role]

    # translation_model configured -> auxiliary roles inherit it
    meta = {"settings": {"translation_model": "gemini-2.5-flash"}}
    assert resolve_model("repair", meta, check_exhaustion=False) == "gemini-2.5-flash"
    assert resolve_model("reconciliation", meta, check_exhaustion=False) == "gemini-2.5-flash"
    assert resolve_model("review", meta, check_exhaustion=False) == "gemini-2.5-flash"

    # Explicit per-role override takes precedence over translation_model
    meta_override = {
        "settings": {
            "translation_model": "gemini-2.5-flash",
            "review_model": "gemini-2.5-pro",
        }
    }
    assert resolve_model("review", meta_override, check_exhaustion=False) == "gemini-2.5-pro"
    assert resolve_model("repair", meta_override, check_exhaustion=False) == "gemini-2.5-flash"
    assert resolve_model("reconciliation", meta_override, check_exhaustion=False) == "gemini-2.5-flash"


# ============================================================================
# 2. Repair, reconciliation, and missing-line recovery cache forwarding
# ============================================================================


@pytest.mark.asyncio
async def test_run_repair_pass_forwards_cache_name_request_rules_and_callback(monkeypatch):
    captured = {}

    async def fake_generate(**kwargs):
        captured.update(kwargs)
        return "1| Διορθωμένη γραμμή"

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    cb = MagicMock()
    parsed_srt = [{"index": 1, "original": "Hello world", "translated": "Hello world"}]
    tickets = [{"index": 0, "issues": ["untranslated"]}]

    fixed = await run_repair_pass(
        parsed_srt=parsed_srt,
        tickets=tickets,
        target_lang_code="el",
        target_lang_name="Greek",
        primary_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        cache_name="cachedContents/trans_1",
        on_cache_invalidated=cb,
    )

    assert fixed == 1
    assert captured["role"] == "repair"
    assert captured["cache_name"] == "cachedContents/trans_1"
    assert captured["on_cache_invalidated"] is cb
    assert "subtitle corrector" in captured["request_rules"]
    assert "subtitle corrector" in captured["system_instruction"]


@pytest.mark.asyncio
async def test_retranslate_minority_lines_forwards_cache_name_and_request_rules(monkeypatch):
    captured = {}

    async def fake_generate(**kwargs):
        captured.update(kwargs)
        return "1| Συνεπής απόδοση"

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr(storage, "load_project_metadata", lambda _p: {"target_language": "Greek"})

    cb = MagicMock()
    parsed_srt = [{"index": 1, "original": "Guild", "translated": "Παλιά απόδοση"}]
    drift_findings = [
        {
            "term": "Guild",
            "canonical": "Συντεχνία",
            "minority_lines": [{"index": 0, "rendering": "Παλιά απόδοση"}],
        }
    ]

    count = await _retranslate_minority_lines(
        project_name="TestProj",
        parsed_srt=parsed_srt,
        drift_findings=drift_findings,
        target_lang_code="el",
        target_lang_name="Greek",
        job_id="job_reconcile_cache",
        rate_limiter=MagicMock(),
        cache_name="cachedContents/trans_2",
        on_cache_invalidated=cb,
    )

    assert count == 1
    assert captured["role"] == "reconciliation"
    assert captured["cache_name"] == "cachedContents/trans_2"
    assert captured["on_cache_invalidated"] is cb
    assert "term-consistency enforcer" in captured["request_rules"]
    assert "term-consistency enforcer" in captured["system_instruction"]


@pytest.mark.asyncio
async def test_missing_line_recovery_preserves_structured_output_and_clears_stale_cache_across_batches(
    monkeypatch,
):
    """_translate_missing_lines_with_context keeps SceneTranslationResponse/parse_structured
    and stops sending a stale cache handle in batch 2 after batch 1 invalidates it."""
    calls = []
    invalidated_names = []

    async def fake_on_invalidated(stale_name):
        invalidated_names.append(stale_name)

    async def fake_generate(**kwargs):
        calls.append(dict(kwargs))
        # Simulate stale cache invalidation during batch 1
        if len(calls) == 1 and kwargs.get("on_cache_invalidated"):
            await kwargs["on_cache_invalidated"](kwargs["cache_name"])
        return json.dumps({"lines": [{"i": 1, "t": f"Ανάκτηση {len(calls)}"}]})

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr("utils.structured_output.use_structured_output", lambda _m: True)

    parsed_srt = [
        {"index": i + 1, "original": f"Line {i + 1}", "translations": {}}
        for i in range(4)
    ]
    translated_map = {0: "Γραμμή 1", 3: "Γραμμή 4"}

    recovered = await _translate_missing_lines_with_context(
        project_name="TestProj",
        episode_name="S01E01",
        line_indices=[1, 2],
        parsed_srt=parsed_srt,
        translated_map=translated_map,
        target_lang_name="Greek",
        target_lang_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        is_japanese=False,
        batch_size=1,
        primary_lang_code="el",
        cache_name="cachedContents/trans_3",
        on_cache_invalidated=fake_on_invalidated,
    )

    assert recovered == {1: "Ανάκτηση 1", 2: "Ανάκτηση 2"}
    assert len(calls) == 2
    # Batch 1 sent cache_name + request_rules + SceneTranslationResponse
    assert calls[0]["cache_name"] == "cachedContents/trans_3"
    assert calls[0]["response_schema"] is SceneTranslationResponse
    assert "repairing missing lines" in calls[0]["request_rules"]
    assert invalidated_names == ["cachedContents/trans_3"]
    # Batch 2 dropped cache_name after batch 1 invalidated it
    assert "cache_name" not in calls[1]
    assert "request_rules" not in calls[1]
    assert calls[1]["response_schema"] is SceneTranslationResponse


# ============================================================================
# 3. Stale-cache fallback through generate_cached (no system_instruction + cache)
# ============================================================================


@pytest.mark.asyncio
async def test_stale_cache_retry_in_auxiliary_call_restores_system_instruction(monkeypatch):
    """When cache_name expires during an auxiliary call, generate_cached retries once
    uncached with the fallback system_instruction and invokes on_cache_invalidated."""
    from services.cached_translator import clear_client_cache

    clear_client_cache()
    recorded_calls = []
    invalidated = []

    class FakeModels:
        def generate_content(self, model, contents, config):
            recorded_calls.append(
                {
                    "model": model,
                    "contents": contents,
                    "cached_content": config.cached_content,
                    "system_instruction": config.system_instruction,
                }
            )
            if len(recorded_calls) == 1:
                raise RuntimeError("404 NOT_FOUND: CachedContent cachedContents/expired_1 not found")
            return SimpleNamespace(text="1| Διορθωμένο", model_version=model, usage_metadata=None)

    fake_client = SimpleNamespace(models=FakeModels())
    monkeypatch.setattr("services.cached_translator._get_client", lambda api_key=None: fake_client)

    async def fake_rate_limited_call(fn, rate_limiter=None):
        return await fn()

    monkeypatch.setattr("utils.api_call_wrapper.rate_limited_call", fake_rate_limited_call)

    parsed_srt = [{"index": 1, "original": "Hello", "translated": "Hello"}]
    tickets = [{"index": 0, "issues": ["untranslated"]}]

    fixed = await run_repair_pass(
        parsed_srt=parsed_srt,
        tickets=tickets,
        target_lang_code="el",
        target_lang_name="Greek",
        primary_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        cache_name="cachedContents/expired_1",
        on_cache_invalidated=lambda name: invalidated.append(name),
    )

    assert fixed == 1
    assert len(recorded_calls) == 2
    # Attempt 1: cached_content set, system_instruction MUST be None, request_rules injected
    assert recorded_calls[0]["cached_content"] == "cachedContents/expired_1"
    assert recorded_calls[0]["system_instruction"] is None
    assert "subtitle corrector" in recorded_calls[0]["contents"]
    # Attempt 2: uncached retry with fallback system_instruction restored
    assert recorded_calls[1]["cached_content"] is None
    assert "subtitle corrector" in (recorded_calls[1]["system_instruction"] or "")
    assert invalidated == ["cachedContents/expired_1"]


# ============================================================================
# 4. Cached live review & canonical glossary ordering
# ============================================================================


def test_reviewer_glossary_ref_uses_canonical_sort_order():
    terms_a = [
        {"term": "Zelda", "translation": "Ζέλντα", "type": "person", "gender": "female"},
        {"term": "Arthas", "translation": "Άρθας", "type": "person", "gender": "male"},
        {"term": "Sword", "translation": "Σπαθί", "type": "item"},
        {"term": "Amulet", "translation": "Φυλαχτό", "type": "item"},
    ]
    terms_b = list(reversed(terms_a))

    ref_a = _build_glossary_ref({"terms": terms_a})
    ref_b = _build_glossary_ref({"terms": terms_b})
    assert ref_a == ref_b

    lines = ref_a.splitlines()
    # Persons first in canonical order, then others in canonical order
    assert lines[0].startswith("- Arthas ->")
    assert lines[1].startswith("- Zelda ->")
    assert lines[2].startswith("- Amulet ->")
    assert lines[3].startswith("- Sword ->")


@pytest.mark.asyncio
async def test_run_review_routes_cached_calls_through_generate(monkeypatch):
    captured = {}

    async def fake_generate(**kwargs):
        captured.update(kwargs)
        return json.dumps(
            [
                {
                    "index": 1,
                    "scores": {"glossary": 0.5, "naturalness": 0.6},
                    "issues": "Wrong term",
                    "suggestion": "Σωστή μετάφραση",
                }
            ]
        )

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    def fail_if_adk_called(*args, **kwargs):
        raise AssertionError("Uncached ADK path should not be called when cache_name is set")

    monkeypatch.setattr("adk_agents.operations.run_adk_agent_rate_limited", fail_if_adk_called)

    cb = MagicMock()
    parsed_srt = [{"original": "Hello", "translated": "Χαίρετε", "translations": {"el": "Χαίρετε"}}]
    glossary = {"terms": [{"term": "Hello", "translation": "Γεια", "type": "other"}]}

    results = await run_review(
        parsed_srt=parsed_srt,
        line_indices=[0],
        glossary=glossary,
        target_language="Greek",
        model_name="gemini-2.5-flash",
        cache_name="cachedContents/review_1",
        on_cache_invalidated=cb,
    )

    assert len(results) == 1
    assert results[0].line_index == 0
    assert results[0].suggestion == "Σωστή μετάφραση"
    assert captured["role"] == "review"
    assert captured["cache_name"] == "cachedContents/review_1"
    assert captured["on_cache_invalidated"] is cb
    assert captured["response_schema"] is ReviewResponse
    assert '{"items": [...]}' in captured["request_rules"]
    assert "Glossary reference:" not in captured["request_rules"]
    assert "Glossary reference:" in captured["system_instruction"]
    assert build_reviewer_instruction("Greek", include_glossary=False, structured=True) == captured["request_rules"]


@pytest.mark.asyncio
async def test_cached_review_sends_terms_of_a_glossary_too_large_for_the_cache(monkeypatch):
    """Explicit caches embed the full glossary without SYSTEM_GLOSSARY_LIMIT, so cached review
    omits inline glossary blocks from request_rules while keeping filtered terms in system_instruction."""
    from adk_agents.translator_agent import SYSTEM_GLOSSARY_LIMIT

    captured = {}

    async def fake_generate(**kwargs):
        captured.update(kwargs)
        return '{"items": []}'

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    terms = [{"term": f"Filler{i}word", "translation": f"Λέξη{i}", "type": "other"} for i in range(SYSTEM_GLOSSARY_LIMIT)]
    terms.append({"term": "Tanjiro", "translation": "Τάντζιρο", "type": "person"})

    await run_review(
        parsed_srt=[{"original": "Tanjiro ran", "translated": "Έτρεξε", "translations": {"el": "Έτρεξε"}}],
        line_indices=[0],
        glossary={"terms": terms},
        target_language="Greek",
        model_name="gemini-2.5-flash",
        cache_name="cachedContents/review_1",
    )

    assert "Glossary reference:" not in captured["request_rules"]
    assert "- Tanjiro -> Τάντζιρο" not in captured["request_rules"]
    assert "Filler1word" not in captured["request_rules"]
    assert captured["request_rules"] == build_reviewer_instruction(
        "Greek", include_glossary=False, structured=True
    )
    assert "Glossary reference:" in captured["system_instruction"]
    assert "- Tanjiro -> Τάντζιρο" in captured["system_instruction"]
    assert "Filler1word" not in captured["system_instruction"]


@pytest.mark.asyncio
async def test_cached_repair_pass_uses_compact_reminder_and_restores_full_glossary_on_stale_cache_retry(
    monkeypatch,
):
    """Cached run_repair_pass sends only a compact names-only reminder in the prompt/request_rules,
    attaches full matched mappings to system_instruction, and delivers them on a stale-cache 404 retry."""
    from services.cached_translator import clear_client_cache

    clear_client_cache()
    recorded_calls = []
    invalidated = []

    class FakeModels:
        def generate_content(self, model, contents, config):
            recorded_calls.append(
                {
                    "model": model,
                    "contents": contents,
                    "cached_content": config.cached_content,
                    "system_instruction": config.system_instruction,
                }
            )
            if len(recorded_calls) == 1:
                raise RuntimeError("404 NOT_FOUND: CachedContent cachedContents/expired_repair not found")
            return SimpleNamespace(
                text="1| Καλώς ήρθες στη Συντεχνία.\n2| Το Σώμα Αναγνώρισης έφτασε.",
                model_version=model,
                usage_metadata=None,
            )

    fake_client = SimpleNamespace(models=FakeModels())
    monkeypatch.setattr("services.cached_translator._get_client", lambda api_key=None: fake_client)

    async def fake_rate_limited_call(fn, rate_limiter=None):
        return await fn()

    monkeypatch.setattr("utils.api_call_wrapper.rate_limited_call", fake_rate_limited_call)

    glossary = {
        "terms": [
            {"term": "Guild", "translation": "Συντεχνία"},
            {"term": "Survey Corps", "translation": "Σώμα Αναγνώρισης"},
            {"term": "Citadel", "translation": "Ακρόπολη"},
        ]
    }
    parsed_srt = [
        {"index": 1, "original": "Welcome to the Guild.", "translated": "Welcome to the Guild.", "translations": {"el": "Welcome to the Guild."}},
        {"index": 2, "original": "The Survey Corps arrived.", "translated": "The Survey Corps arrived.", "translations": {"el": "The Survey Corps arrived."}},
    ]
    tickets = [
        {"index": 0, "issues": ["untranslated"]},
        {"index": 1, "issues": ["untranslated"]},
    ]

    fixed = await run_repair_pass(
        parsed_srt=parsed_srt,
        tickets=tickets,
        target_lang_code="el",
        target_lang_name="Greek",
        primary_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        glossary=glossary,
        cache_name="cachedContents/expired_repair",
        on_cache_invalidated=lambda name: invalidated.append(name),
    )

    assert fixed == 2
    assert len(recorded_calls) == 2
    assert invalidated == ["cachedContents/expired_repair"]

    # Attempt 1 (cached): compact names-only reminder, no target mappings in prompt or request_rules
    assert recorded_calls[0]["cached_content"] == "cachedContents/expired_repair"
    assert recorded_calls[0]["system_instruction"] is None
    assert "Glossary terms in this batch:" in recorded_calls[0]["contents"]
    assert "Guild" in recorded_calls[0]["contents"]
    assert "Survey Corps" in recorded_calls[0]["contents"]
    assert "Συντεχνία" not in recorded_calls[0]["contents"]
    assert "Σώμα Αναγνώρισης" not in recorded_calls[0]["contents"]
    assert "Required glossary terms" not in recorded_calls[0]["contents"]
    assert "Citadel" not in recorded_calls[0]["contents"]

    # Attempt 2 (stale-cache uncached retry): full matched mappings restored via system_instruction
    assert recorded_calls[1]["cached_content"] is None
    sys_inst = recorded_calls[1]["system_instruction"] or ""
    assert "Required glossary terms" in sys_inst
    assert "'Guild' -> 'Συντεχνία'" in sys_inst
    assert "'Survey Corps' -> 'Σώμα Αναγνώρισης'" in sys_inst
    assert "Citadel" not in sys_inst


@pytest.mark.asyncio
async def test_cached_missing_line_recovery_compact_reminder_stale_retry_and_batch2_full_inline(
    monkeypatch,
):
    """_translate_missing_lines_with_context sends a compact reminder when cached, restores full
    matched mappings in system_instruction on a 404 retry, and emits full inline mappings on batch 2."""
    from services.cached_translator import clear_client_cache

    clear_client_cache()
    recorded_calls = []
    invalidated = []

    class FakeModels:
        def generate_content(self, model, contents, config):
            recorded_calls.append(
                {
                    "model": model,
                    "contents": contents,
                    "cached_content": config.cached_content,
                    "system_instruction": config.system_instruction,
                }
            )
            if len(recorded_calls) == 1:
                raise RuntimeError("404 NOT_FOUND: CachedContent cachedContents/expired_rec not found")
            if len(recorded_calls) == 2:
                return SimpleNamespace(
                    text=json.dumps({"lines": [{"i": 1, "t": "Καλώς ήρθες στη Συντεχνία."}]}),
                    model_version=model,
                    usage_metadata=None,
                )
            return SimpleNamespace(
                text=json.dumps({"lines": [{"i": 1, "t": "Το Σώμα Αναγνώρισης περιμένει."}]}),
                model_version=model,
                usage_metadata=None,
            )

    fake_client = SimpleNamespace(models=FakeModels())
    monkeypatch.setattr("services.cached_translator._get_client", lambda api_key=None: fake_client)

    async def fake_rate_limited_call(fn, rate_limiter=None):
        return await fn()

    monkeypatch.setattr("utils.api_call_wrapper.rate_limited_call", fake_rate_limited_call)
    monkeypatch.setattr("utils.structured_output.use_structured_output", lambda _m: True)

    glossary = {
        "terms": [
            {"term": "Guild", "translation": "Συντεχνία"},
            {"term": "Survey Corps", "translation": "Σώμα Αναγνώρισης"},
            {"term": "Citadel", "translation": "Ακρόπολη"},
        ]
    }
    parsed_srt = [
        {"index": 1, "original": "Hello there.", "translations": {"el": "Γεια σου."}},
        {"index": 2, "original": "Welcome to the Guild.", "translations": {}},
        {"index": 3, "original": "The Survey Corps is waiting.", "translations": {}},
        {"index": 4, "original": "See you soon.", "translations": {"el": "Τα λέμε σύντομα."}},
    ]
    translated_map = {0: "Γεια σου.", 3: "Τα λέμε σύντομα."}

    recovered = await _translate_missing_lines_with_context(
        project_name="TestProj",
        episode_name="S01E01",
        line_indices=[1, 2],
        parsed_srt=parsed_srt,
        translated_map=translated_map,
        target_lang_name="Greek",
        target_lang_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        is_japanese=False,
        batch_size=1,
        primary_lang_code="el",
        glossary=glossary,
        cache_name="cachedContents/expired_rec",
        on_cache_invalidated=lambda name: invalidated.append(name),
    )

    assert recovered == {
        1: "Καλώς ήρθες στη Συντεχνία.",
        2: "Το Σώμα Αναγνώρισης περιμένει.",
    }
    assert invalidated == ["cachedContents/expired_rec"]
    assert len(recorded_calls) == 3

    # Batch 1 attempt 1 (cached): compact reminder only, no target translation in contents
    assert recorded_calls[0]["cached_content"] == "cachedContents/expired_rec"
    assert recorded_calls[0]["system_instruction"] is None
    assert "Glossary terms in this batch:" in recorded_calls[0]["contents"]
    assert "Guild" in recorded_calls[0]["contents"]
    assert "Συντεχνία" not in recorded_calls[0]["contents"]
    assert "Required glossary terms" not in recorded_calls[0]["contents"]

    # Batch 1 attempt 2 (stale-cache 404 retry): full matched mappings restored in system_instruction
    assert recorded_calls[1]["cached_content"] is None
    b1_sys = recorded_calls[1]["system_instruction"] or ""
    assert "Required glossary terms" in b1_sys
    assert "'Guild' -> 'Συντεχνία'" in b1_sys
    assert "Survey Corps" not in b1_sys

    # Batch 2 (uncached after invalidation): full inline mappings in prompt, no cache_name
    assert recorded_calls[2]["cached_content"] is None
    assert "Required glossary terms" in recorded_calls[2]["contents"]
    assert "'Survey Corps' -> 'Σώμα Αναγνώρισης'" in recorded_calls[2]["contents"]
    assert "Glossary terms in this batch:" not in recorded_calls[2]["contents"]
    assert "Required glossary terms" not in (recorded_calls[2]["system_instruction"] or "")


# ============================================================================
# 5. atomic_runner cache propagation & model-mismatch / local guardrails
# ============================================================================


@pytest.mark.asyncio
async def test_atomic_runner_propagates_cache_to_auxiliary_roles_only_when_model_matches(
    tmp_path, monkeypatch
):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(storage, "load_global_config", lambda: {})

    proj = "AuxCachePropagationProj"
    ep = "S01E01"
    storage.create_project(proj)
    storage.save_project_metadata(
        proj,
        {
            "show_name": proj,
            "target_language": "Greek",
            "glossary": {"terms": []},
            "context_guide": "Guide",
            "settings": {
                "translation_model": "gemini-2.5-flash",
            },
        },
    )
    cues = [
        {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello"},
        {"id": "2", "timecode": "00:00:03,000 --> 00:00:04,000", "original": "World"},
        {"id": "3", "timecode": "00:00:05,000 --> 00:00:06,000", "original": "Again"},
        {"id": "4", "timecode": "00:00:07,000 --> 00:00:08,000", "original": "Goodbye now"},
    ]
    storage.save_episode(proj, ep, cues, {})
    job_id = create_job("translate", f"Translating {ep}")

    monkeypatch.setattr(
        "utils.cache_manager.get_or_create_cache_async",
        AsyncMock(return_value=("cachedContents/ep_cache_1", {"context_cache_name": "cachedContents/ep_cache_1"})),
    )

    async def fake_generate(**kwargs):
        if kwargs.get("role") == "translation":
            # Omit lines 3 and 4: context recovery gets line 3, the repair pass line 4
            return json.dumps({"lines": [{"i": 1, "t": "Γεια"}, {"i": 2, "t": "Κόσμε"}]})
        # Sub-chunk repair returns empty so line 3 stays missing for Stage 3
        return json.dumps({"lines": []})

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    repair_calls = []
    ctx_calls = []
    reconcile_calls = []
    review_calls = []

    async def spy_repair(*args, **kwargs):
        repair_calls.append(kwargs)
        for ticket in kwargs.get("tickets", ()):
            kwargs["parsed_srt"][ticket["index"]]["translated"] = "Αντίο τώρα"
        return 0

    async def spy_ctx(*args, **kwargs):
        ctx_calls.append(kwargs)
        return {2: "Ξανά"}

    async def spy_reconcile(*args, **kwargs):
        reconcile_calls.append(kwargs)
        return 0

    async def spy_review(*args, **kwargs):
        review_calls.append(kwargs)
        return []

    monkeypatch.setattr("utils.qc_funnel.run_repair_pass", spy_repair)
    monkeypatch.setattr(atomic_runner, "_translate_missing_lines_with_context", spy_ctx)
    monkeypatch.setattr(atomic_runner, "_retranslate_minority_lines", spy_reconcile)
    monkeypatch.setattr("utils.review_pipeline.run_review", spy_review)
    monkeypatch.setattr("utils.review_pipeline.select_lines_for_review", lambda *a, **k: [0])
    monkeypatch.setattr("utils.consistency._select_ledger_candidates", lambda *a, **k: ["Hello"])
    monkeypatch.setattr(
        "utils.consistency.build_intra_episode_ledger",
        AsyncMock(return_value=[{"term": "Hello", "canonical": "Γεια", "minority_lines": [{"index": 0}]}]),
    )

    ok = await atomic_runner._translate_episode_atomic(
        job_id=job_id,
        project_name=proj,
        episode_name=ep,
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=MagicMock(),
        model_name="gemini-2.5-flash",
        global_config={
            "context_cache_enabled": True,
            "episode_request_mode": "scenes",
            "sequential_scenes": True,
            "tm_enabled": False,
            "character_profiles_enabled": False,
            "episode_summaries_enabled": False,
            "repair_pass_enabled": True,
            "intra_episode_reconcile_enabled": True,
            "intra_episode_reconcile_strict": True,
            "enable_reviewer": True,
            "review_episode_sample_pct": 1.0,
        },
        disable_tm=True,
    )

    assert ok is True
    assert repair_calls and all(c.get("cache_name") == "cachedContents/ep_cache_1" for c in repair_calls)
    assert all(callable(c.get("on_cache_invalidated")) for c in repair_calls)
    assert len(ctx_calls) == 1
    assert ctx_calls[0]["cache_name"] == "cachedContents/ep_cache_1"
    assert callable(ctx_calls[0]["on_cache_invalidated"])
    assert len(reconcile_calls) == 1
    assert reconcile_calls[0]["cache_name"] == "cachedContents/ep_cache_1"
    assert callable(reconcile_calls[0]["on_cache_invalidated"])
    assert len(review_calls) == 1
    assert review_calls[0]["cache_name"] == "cachedContents/ep_cache_1"
    assert callable(review_calls[0]["on_cache_invalidated"])

    # Now configure a different review_model and verify review does NOT attach the translation cache
    storage.save_project_metadata(
        proj,
        {
            "show_name": proj,
            "target_language": "Greek",
            "glossary": {"terms": []},
            "context_guide": "Guide",
            "settings": {
                "translation_model": "gemini-2.5-flash",
                "review_model": "gemini-2.5-pro",
            },
        },
    )
    storage.save_episode(proj, ep, cues, {})
    review_calls.clear()
    job_id_2 = create_job("translate", f"Translating {ep} (diff review model)")

    ok2 = await atomic_runner._translate_episode_atomic(
        job_id=job_id_2,
        project_name=proj,
        episode_name=ep,
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=MagicMock(),
        model_name="gemini-2.5-flash",
        global_config={
            "context_cache_enabled": True,
            "episode_request_mode": "whole",
            "whole_episode_max_cues": 100,
            "tm_enabled": False,
            "character_profiles_enabled": False,
            "episode_summaries_enabled": False,
            "repair_pass_enabled": True,
            "intra_episode_reconcile_enabled": False,
            "enable_reviewer": True,
            "review_episode_sample_pct": 1.0,
        },
        disable_tm=True,
    )

    assert ok2 is True
    assert len(review_calls) == 1
    assert "cache_name" not in review_calls[0]


# ============================================================================
# 6. Agent runner API review cache reuse vs CLI review preservation
# ============================================================================


def test_runner_review_api_model_splits_static_resolves_cache_and_passes_review_role(
    tmp_path, monkeypatch
):
    runner = AgentRunner()
    runner.config = {
        "engine": "gemini",
        "review": "fix",
        "review_max_pct": 1.0,
        "review_episode_sample_pct": 1.0,
        "chunk_lines": 1,
    }
    runner.stop_event = threading.Event()
    runner.lock = threading.Lock()
    runner.session = {"calls": 0, "tokens_in": 0, "tokens_out": 0}
    runner.procs = {}

    monkeypatch.setattr(runner, "_touch_pid", lambda: None)
    monkeypatch.setattr(runner, "_still_mine", lambda folder, lane, title: True)
    monkeypatch.setattr(runner, "_lane_set", lambda lane, **kw: None)
    monkeypatch.setattr(runner, "_characters", lambda project, glossary, texts: "")
    monkeypatch.setattr(runner, "log", lambda msg, level="info": None)
    monkeypatch.setattr(runner, "_chunks", lambda selected, _size: [[u] for u in selected])

    resolve_calls = []

    def fake_resolve_rescue_cache(project, api_model, system_instruction):
        resolve_calls.append((project, api_model, system_instruction))
        return "cachedContents/rescue_1"

    monkeypatch.setattr(runner, "_resolve_rescue_cache", fake_resolve_rescue_cache)

    api_calls = []

    def fake_api_call(model, prompt, project, episode, **kwargs):
        api_calls.append({"model": model, "prompt": prompt, "project": project, "episode": episode, **kwargs})
        # Invalidate cache during part 1 to verify part 2 drops cache_name
        if len(api_calls) == 1 and kwargs.get("on_cache_invalidated"):
            kwargs["on_cache_invalidated"](kwargs["cache_name"])
        return agent_cli.Reply(text="OK", seconds=0.1, tokens_in=10, tokens_out=5)

    monkeypatch.setattr(runner, "_api_call", fake_api_call)

    folder = tmp_path / "ep_work"
    folder.mkdir()
    (folder / aw.WORK_FILE).write_text("1| Γεια\n2| Κόσμε\n", encoding="utf-8")

    units = [
        aw.Unit(id=1, start_ms=0, end_ms=1000, text="Hello", kind="dialogue", speaker=""),
        aw.Unit(id=2, start_ms=2000, end_ms=3000, text="World", kind="dialogue", speaker=""),
    ]
    static_text = "STATIC PROJECT BIBLE AND RULES"
    matcher = MagicMock()
    matcher.find_all.return_value = []
    ctx = {"static": static_text, "matcher": matcher, "glossary": {"terms": []}}

    ok = runner._review(
        lane=0,
        model="api:gemini-2.5-flash",
        folder=folder,
        title="S01E01",
        ctx=ctx,
        units=units,
        code="el",
        needs=lambda u, cur: False,
        current=lambda: {1: "Γεια", 2: "Κόσμε"},
        tokens=[0, 0],
        project="TestProj",
        episode="S01E01",
    )

    assert ok is True
    assert resolve_calls == [("TestProj", "gemini-2.5-flash", static_text)]
    assert len(api_calls) == 2

    # Part 1: static stripped from prompt, system_instruction + cache_name + role="review" passed
    assert api_calls[0]["model"] == "gemini-2.5-flash"
    assert api_calls[0]["system_instruction"] == static_text
    assert api_calls[0]["cache_name"] == "cachedContents/rescue_1"
    assert api_calls[0]["role"] == "review"
    assert callable(api_calls[0]["on_cache_invalidated"])
    assert not api_calls[0]["prompt"].startswith(static_text)
    assert "## Now reviewing" in api_calls[0]["prompt"]

    # Part 2: after invalidation in part 1, cache_name is cleared
    assert api_calls[1]["system_instruction"] == static_text
    assert api_calls[1]["cache_name"] is None
    assert api_calls[1]["role"] == "review"


def test_runner_review_cli_model_keeps_cli_prompt_unchanged(tmp_path, monkeypatch):
    runner = AgentRunner()
    runner.config = {
        "engine": "gemini",
        "review": "fix",
        "review_max_pct": 1.0,
        "review_episode_sample_pct": 1.0,
    }
    runner.stop_event = threading.Event()
    runner.lock = threading.Lock()
    runner.session = {"calls": 0, "tokens_in": 0, "tokens_out": 0}
    runner.procs = {}

    monkeypatch.setattr(runner, "_touch_pid", lambda: None)
    monkeypatch.setattr(runner, "_still_mine", lambda folder, lane, title: True)
    monkeypatch.setattr(runner, "_lane_set", lambda lane, **kw: None)
    monkeypatch.setattr(runner, "_characters", lambda project, glossary, texts: "")
    monkeypatch.setattr(runner, "_exe", lambda: "gemini")
    monkeypatch.setattr(runner, "_usage", lambda *a, **k: None)
    monkeypatch.setattr(runner, "log", lambda msg, level="info": None)

    def fail_resolve(*args, **kwargs):
        raise AssertionError("_resolve_rescue_cache should not be called for CLI review models")

    monkeypatch.setattr(runner, "_resolve_rescue_cache", fail_resolve)

    cli_prompts = []

    def fake_call_model(engine, exe, model, prompt, cwd, stop_event, on_proc=None):
        cli_prompts.append(prompt)
        return agent_cli.Reply(text="OK", seconds=0.1, tokens_in=10, tokens_out=5)

    monkeypatch.setattr(agent_cli, "call_model", fake_call_model)

    folder = tmp_path / "ep_cli"
    folder.mkdir()
    (folder / aw.WORK_FILE).write_text("1| Γεια\n", encoding="utf-8")

    units = [aw.Unit(id=1, start_ms=0, end_ms=1000, text="Hello", kind="dialogue", speaker="")]
    static_text = "STATIC PROJECT BIBLE AND RULES"
    matcher = MagicMock()
    matcher.find_all.return_value = []
    ctx = {"static": static_text, "matcher": matcher, "glossary": {"terms": []}}

    ok = runner._review(
        lane=0,
        model="gemini-2.5-flash",
        folder=folder,
        title="S01E01",
        ctx=ctx,
        units=units,
        code="el",
        needs=lambda u, cur: False,
        current=lambda: {1: "Γεια"},
        tokens=[0, 0],
        project="TestProj",
        episode="S01E01",
    )

    assert ok is True
    assert len(cli_prompts) == 1
    assert cli_prompts[0].startswith(static_text)
