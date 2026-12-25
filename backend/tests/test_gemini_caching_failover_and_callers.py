"""Unit tests for explicit Gemini context caching defaults, failover/stale-cache recovery,
API rescue caching, targeted/comparison retranslation caching, and non-retryable cooldowns."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from routers.schemas import SettingsRequest
from utils import cache_manager, storage
from utils.jobs_manager import JobStatus, jobs


# ---------------------------------------------------------------------------
# 1. Default configuration enables explicit context caching
# ---------------------------------------------------------------------------


def test_settings_schema_defaults_context_cache_enabled_true():
    req = SettingsRequest()
    assert req.context_cache_enabled is True
    assert req.context_cache_ttl_seconds == 3600

    disabled = SettingsRequest(context_cache_enabled=False)
    assert disabled.context_cache_enabled is False


@pytest.mark.asyncio
@pytest.mark.parametrize("cfg_override,expect_cache_call", [({}, True), ({"context_cache_enabled": False}, False)])
async def test_atomic_runner_default_enables_cache_and_respects_opt_out(
    tmp_path, monkeypatch, cfg_override, expect_cache_call
):
    from services.translation.atomic_runner import _translate_episode_atomic

    project_name = f"DefaultCacheShow_{expect_cache_call}"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Show guide.",
        },
    )

    cache_mock = MagicMock(return_value=("cachedContents/default-on", {"context_cache_name": "cachedContents/default-on"}))
    monkeypatch.setattr("utils.cache_manager.get_or_create_cache", cache_mock)

    captured_calls = []

    async def fake_generate(**kwargs):
        captured_calls.append(kwargs)
        return '{"lines": [{"i": 1, "t": "Γεια Ήρωα."}]}'

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr(
        storage,
        "load_episode",
        lambda p, e: {"data": [{"index": 1, "original": "Hello Hero.", "start": "00:00:01,000", "end": "00:00:02,000"}]},
    )
    monkeypatch.setattr(storage, "episode_dir", lambda p, e: tmp_path)
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(storage, "load_episode_metadata", lambda *a, **k: {})
    monkeypatch.setattr("services.translation.atomic_runner.get_ephemeral_session_service", lambda: MagicMock())

    job_id = f"job_default_cache_{expect_cache_call}"
    jobs[job_id] = JobStatus(id=job_id, status="running", scene_status={})
    try:
        global_config = {
            "episode_request_mode": "scenes",
            "macro_chunking": False,
            "character_profiles_enabled": False,
            "tm_enabled": False,
            "episode_summaries_enabled": False,
            "repair_pass_enabled": False,
            "enable_reviewer": False,
            "sequential_scenes": True,
            **cfg_override,
        }
        ok = await _translate_episode_atomic(
            job_id=job_id,
            project_name=project_name,
            episode_name="S01E01",
            target_lang="Greek",
            shared_agent=None,
            rate_limiter=MagicMock(),
            model_name="gemini-flash-lite-latest",
            global_config=global_config,
        )
    finally:
        jobs.pop(job_id, None)

    assert ok is True
    assert len(captured_calls) == 1
    if expect_cache_call:
        assert cache_mock.call_count == 1
        assert captured_calls[0]["cache_name"] == "cachedContents/default-on"
    else:
        assert cache_mock.call_count == 0
        assert captured_calls[0]["cache_name"] is None


# ---------------------------------------------------------------------------
# 2. _handle_daily_limit_failover() recreates cache for fallback_model
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback_cache_fails", [False, True])
async def test_atomic_runner_daily_limit_failover_recreates_cache_or_falls_back_gracefully(
    tmp_path, monkeypatch, fallback_cache_fails
):
    from services.translation.atomic_runner import _translate_episode_atomic
    from utils.rate_limiter import DailyLimitExhausted

    project_name = f"FailoverCacheShow_{fallback_cache_fails}"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Failover series guide.",
            "settings": {"daily_limit_policy": "auto_fallback"},
        },
    )
    storage.save_episode(
        project_name,
        "S01E01",
        [
            {"index": 1, "original": "Line one.", "timecode": "00:00:01,000 --> 00:00:02,000"},
            {"index": 2, "original": "Line two.", "timecode": "00:00:10,000 --> 00:00:12,000"},
        ],
        metadata={"translated": False},
    )

    cache_models_requested = []

    def fake_get_or_create_cache(meta, model, inst, **kw):
        cache_models_requested.append(model)
        if model == "gemini-2.5-flash":
            return ("cachedContents/primary-cache", {"context_cache_name": "cachedContents/primary-cache"})
        if fallback_cache_fails:
            raise RuntimeError("cache creation failed for fallback model")
        return ("cachedContents/fallback-cache", {"context_cache_name": "cachedContents/fallback-cache"})

    monkeypatch.setattr("utils.cache_manager.get_or_create_cache", fake_get_or_create_cache)

    captured_calls = []

    async def fake_generate(**kwargs):
        captured_calls.append(kwargs)
        if len(captured_calls) == 1:
            raise DailyLimitExhausted(1500, 1500)
        return '{"lines": [{"i": 1, "t": "Γραμμή."}]}'

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr("services.translation.atomic_runner.get_ephemeral_session_service", lambda: MagicMock())
    monkeypatch.setattr(
        "services.translation.atomic_runner.build_scene_ast",
        lambda data, **kw: [
            {"scene_id": 1, "start_index": 0, "lines": data[:1]},
            {"scene_id": 2, "start_index": 1, "lines": data[1:]},
        ],
    )

    primary_limiter = MagicMock()
    primary_limiter.acquire = AsyncMock()
    primary_limiter.is_daily_limit_exhausted.return_value = False
    primary_limiter.maybe_reset_daily.return_value = False
    fallback_limiter = MagicMock()
    fallback_limiter.acquire = AsyncMock()
    fallback_limiter.is_daily_limit_exhausted.return_value = False
    fallback_limiter.maybe_reset_daily.return_value = False

    monkeypatch.setattr(
        "utils.rate_limiter.per_model_rate_limiter.get_limiter",
        lambda m: fallback_limiter if m == "gemini-flash-lite-latest" else primary_limiter,
    )
    monkeypatch.setattr(
        "utils.model_resolver.resolve_model",
        lambda role, meta=None, **kw: "gemini-flash-lite-latest" if kw.get("check_exhaustion") else "gemini-2.5-flash",
    )
    monkeypatch.setattr(
        "adk_agents.translation_pipeline.create_translation_pipeline",
        lambda **kw: MagicMock(),
    )

    job_id = f"job_failover_cache_{fallback_cache_fails}"
    jobs[job_id] = JobStatus(id=job_id, status="running", scene_status={})
    try:
        ok = await _translate_episode_atomic(
            job_id=job_id,
            project_name=project_name,
            episode_name="S01E01",
            target_lang="Greek",
            shared_agent=None,
            rate_limiter=primary_limiter,
            model_name="gemini-2.5-flash",
            global_config={
                "context_cache_enabled": True,
                "episode_request_mode": "scenes",
                "macro_chunking": False,
                "character_profiles_enabled": False,
                "tm_enabled": False,
                "episode_summaries_enabled": False,
                "repair_pass_enabled": False,
                "enable_reviewer": False,
                "sequential_scenes": True,
            },
        )
    finally:
        jobs.pop(job_id, None)

    assert ok is True
    assert cache_models_requested == ["gemini-2.5-flash", "gemini-flash-lite-latest"]
    translation_calls = [c for c in captured_calls if c.get("role") == "translation"]
    assert len(translation_calls) == 3
    assert translation_calls[0]["cache_name"] == "cachedContents/primary-cache"
    expected_after_failover = None if fallback_cache_fails else "cachedContents/fallback-cache"
    assert translation_calls[1]["model_name"] == "gemini-flash-lite-latest"
    assert translation_calls[1]["cache_name"] == expected_after_failover
    assert translation_calls[2]["model_name"] == "gemini-flash-lite-latest"
    assert translation_calls[2]["cache_name"] == expected_after_failover


# ---------------------------------------------------------------------------
# 3. _handle_stale_cache() recreates once with single-retry guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("recreate_fails", [False, True])
async def test_atomic_runner_stale_cache_recreates_once_and_guards_repeat(
    tmp_path, monkeypatch, recreate_fails
):
    from services.translation.atomic_runner import _translate_episode_atomic

    project_name = f"StaleRecreateShow_{recreate_fails}"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Stale recovery guide.",
        },
    )

    cache_attempts = []

    def fake_get_or_create_cache(meta, model, inst, **kw):
        cache_attempts.append(model)
        if len(cache_attempts) == 1:
            return ("cachedContents/initial-1", {"context_cache_name": "cachedContents/initial-1"})
        if recreate_fails:
            raise RuntimeError("recreate failed")
        return ("cachedContents/recreated-2", {"context_cache_name": "cachedContents/recreated-2"})

    monkeypatch.setattr("utils.cache_manager.get_or_create_cache", fake_get_or_create_cache)

    parsed_srt = [
        {"index": 1, "original": "Scene 1.", "start": "00:00:01,000", "end": "00:00:02,000"},
        {"index": 2, "original": "Scene 2.", "start": "00:00:10,000", "end": "00:00:12,000"},
        {"index": 3, "original": "Scene 3.", "start": "00:00:20,000", "end": "00:00:22,000"},
    ]
    monkeypatch.setattr(
        "services.translation.atomic_runner.build_scene_ast",
        lambda data, **kw: [
            {"scene_id": 1, "start_index": 0, "lines": data[0:1]},
            {"scene_id": 2, "start_index": 1, "lines": data[1:2]},
            {"scene_id": 3, "start_index": 2, "lines": data[2:3]},
        ],
    )
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": parsed_srt})
    monkeypatch.setattr(storage, "episode_dir", lambda p, e: tmp_path)
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(storage, "load_episode_metadata", lambda *a, **k: {})
    monkeypatch.setattr("services.translation.atomic_runner.get_ephemeral_session_service", lambda: MagicMock())

    calls = []

    async def fake_generate(model_name, prompt, **kwargs):
        calls.append({"cache_name": kwargs.get("cache_name"), "system_instruction": kwargs.get("system_instruction")})
        cb = kwargs.get("on_cache_invalidated")
        if len(calls) == 1:
            # First cache expires on scene 1 -> should trigger single recreation
            await cb("cachedContents/initial-1")
            return '{"lines": [{"i": 1, "t": "Σκηνή 1."}]}'
        if len(calls) == 2 and not recreate_fails:
            # Recreated cache also expires on scene 2 -> single retry guard prevents a 2nd recreation
            await cb("cachedContents/recreated-2")
            return '{"lines": [{"i": 1, "t": "Σκηνή 2."}]}'
        return '{"lines": [{"i": 1, "t": "Σκηνή."}]}'

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = f"job_stale_recreate_{recreate_fails}"
    jobs[job_id] = JobStatus(id=job_id, status="running", scene_status={})
    try:
        ok = await _translate_episode_atomic(
            job_id=job_id,
            project_name=project_name,
            episode_name="S01E01",
            target_lang="Greek",
            shared_agent=None,
            rate_limiter=MagicMock(),
            model_name="gemini-flash-lite-latest",
            global_config={
                "context_cache_enabled": True,
                "episode_request_mode": "scenes",
                "macro_chunking": False,
                "character_profiles_enabled": False,
                "tm_enabled": False,
                "episode_summaries_enabled": False,
                "repair_pass_enabled": False,
                "enable_reviewer": False,
                "sequential_scenes": True,
            },
        )
    finally:
        jobs.pop(job_id, None)

    assert ok is True
    # Initial creation + at most 1 recreation attempt (single retry guard)
    assert len(cache_attempts) == 2
    assert calls[0]["cache_name"] == "cachedContents/initial-1"
    if recreate_fails:
        assert calls[1]["cache_name"] is None
        assert calls[2]["cache_name"] is None
    else:
        assert calls[1]["cache_name"] == "cachedContents/recreated-2"
        # After recreated cache also expired, scene 3 runs uncached (no infinite recreation loop)
        assert calls[2]["cache_name"] is None


# ---------------------------------------------------------------------------
# 4. RequestsMixin._api_call() and _rescue() wire into cache_manager
# ---------------------------------------------------------------------------


def test_requests_mixin_api_call_forwards_cache_name_and_system_instruction(monkeypatch):
    from services.runner.requests import RequestsMixin

    captured = {}

    async def fake_generate(model, prompt, **kwargs):
        captured["model"] = model
        captured["prompt"] = prompt
        captured.update(kwargs)
        return "1| Γεια"

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    mixin = RequestsMixin()
    monkeypatch.setattr(mixin, "_get_gemini_api_key", lambda: "test-key")

    reply = mixin._api_call(
        "gemini-flash-lite-latest",
        "1| Hello",
        "ShowA",
        "S01E01",
        system_instruction="Static show instructions",
        cache_name="cachedContents/rescue-123",
    )

    assert not reply.failure
    assert reply.text == "1| Γεια"
    assert captured["model"] == "gemini-flash-lite-latest"
    assert captured["prompt"] == "1| Hello"
    assert captured["system_instruction"] == "Static show instructions"
    assert captured["cache_name"] == "cachedContents/rescue-123"
    assert captured["role"] == "translation"


@pytest.mark.parametrize("cache_enabled", [True, False])
def test_requests_mixin_rescue_resolves_project_cache_and_passes_to_api_call(monkeypatch, tmp_path, cache_enabled):
    from services import agent_workspace as aw
    from services.runner.requests import RequestsMixin

    project_name = f"RescueCacheShow_{cache_enabled}"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Rescue show guide.",
        },
    )
    monkeypatch.setattr(storage, "load_global_config", lambda: {"context_cache_enabled": cache_enabled})

    cache_calls = []

    def fake_get_or_create_cache(meta, model, inst, **kw):
        cache_calls.append({"model": model, "inst": inst, "structured": kw.get("structured")})
        return ("cachedContents/rescue-cache", {"context_cache_name": "cachedContents/rescue-cache"})

    monkeypatch.setattr("utils.cache_manager.get_or_create_cache", fake_get_or_create_cache)

    captured_start = {}

    class DummyRunner(RequestsMixin):
        config = {"chunk_lines": 250}

        def log(self, *a, **k):
            pass

        def _rescue_target(self, project, model):
            return "api:gemini-flash-lite-latest"

        def _summary(self, folder):
            return ""

        def _chunks(self, todo, size):
            return [todo]

        def _chunk(self, lane, target, folder, title, ctx, units, by_id, chunk, code, needs, current, **kwargs):
            captured_start.update(kwargs.get("start") or {})
            return True

    unit = aw.Unit(id=1, cues=[0], kind="dialogue", start_ms=1000, end_ms=2000, text="Refused line", speaker="")
    runner = DummyRunner()
    ok = runner._rescue(
        lane=0,
        model="cli-model",
        folder=Path(tmp_path),
        title=f"{project_name} — S01E01",
        ctx={"whole": False, "static": "Static show context block"},
        units=[unit],
        by_id={1: unit},
        refused={1},
        code="el",
        needs=lambda u, cur: True,
        current=lambda: {},
        tokens=[0, 0],
        project=project_name,
        episode="S01E01",
    )

    assert ok is True
    assert captured_start["system_instruction"] == "Static show context block"
    if cache_enabled:
        assert len(cache_calls) == 1
        assert cache_calls[0]["model"] == "gemini-flash-lite-latest"
        assert cache_calls[0]["inst"] == "Static show context block"
        assert cache_calls[0]["structured"] is False
        assert captured_start["cache_name"] == "cachedContents/rescue-cache"
    else:
        assert len(cache_calls) == 0
        assert "cache_name" not in captured_start


# ---------------------------------------------------------------------------
# 5. _process_targeted_retranslation() and _process_retranslation_for_comparison()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_targeted_retranslation_shares_project_cache_and_calls_generate(monkeypatch):
    from services.translation import batch_runner

    cues = [
        {"index": 1, "original": "SpecialTerm one.", "translated": "Old 1", "timecode": "00:00:01,000 --> 00:00:02,000"},
        {"index": 2, "original": "Untouched line.", "translated": "Old 2", "timecode": "00:00:10,000 --> 00:00:11,000"},
        {"index": 3, "original": "SpecialTerm two.", "translated": "Old 3", "timecode": "00:00:20,000 --> 00:00:21,000"},
    ]
    proj_meta = {
        "show_name": "TargetCacheShow",
        "target_language": "Greek",
        "glossary": {"terms": [{"term": "SpecialTerm", "translation": "ΕιδικόςΌρος"}]},
        "context_guide": "Targeted retranslation guide.",
    }

    cache_calls = []

    def fake_get_or_create_cache(meta, model, inst, **kw):
        cache_calls.append({"model": model, "inst": inst})
        return ("cachedContents/targeted-shared", {"context_cache_name": "cachedContents/targeted-shared"})

    monkeypatch.setattr("utils.cache_manager.get_or_create_cache", fake_get_or_create_cache)

    gen_calls = []

    async def fake_generate(**kwargs):
        gen_calls.append(kwargs)
        return '{"lines": [{"i": 1, "t": "ΕιδικόςΌρος ενημερωμένο."}]}'

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: dict(proj_meta))
    monkeypatch.setattr(storage, "list_episodes", lambda p: ["S01E01"])
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": [dict(c) for c in cues]})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"context_cache_enabled": True, "character_profiles_enabled": False, "max_lines_per_scene": 200},
    )
    monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", lambda *a, **k: None)
    monkeypatch.setattr(batch_runner, "create_translation_pipeline", lambda **kw: MagicMock())
    monkeypatch.setattr(
        batch_runner,
        "build_scene_ast",
        lambda data, **kw: [
            {"scene_id": 1, "start_index": 0, "end_index": 1, "lines": data[0:1]},
            {"scene_id": 2, "start_index": 1, "end_index": 2, "lines": data[1:2]},
            {"scene_id": 3, "start_index": 2, "end_index": 3, "lines": data[2:3]},
        ],
    )

    jobs["j_tgt_cache"] = JobStatus(id="j_tgt_cache", status="running", scene_status={})
    try:
        await batch_runner._process_targeted_retranslation(
            "j_tgt_cache", "TargetCacheShow", ["SpecialTerm"], "gemini-flash-lite-latest"
        )
    finally:
        jobs.pop("j_tgt_cache", None)

    # Single project cache shared across both affected scenes
    assert len(cache_calls) == 1
    assert len(gen_calls) == 2
    for call in gen_calls:
        assert call["model_name"] == "gemini-flash-lite-latest"
        assert call["cache_name"] == "cachedContents/targeted-shared"
        assert "Targeted retranslation guide." in call["system_instruction"]
        assert "SpecialTerm" in call["system_instruction"]


@pytest.mark.asyncio
async def test_comparison_retranslation_shares_project_cache_and_calls_generate(monkeypatch):
    from services.translation import batch_runner

    cues = [
        {"index": 1, "original": "Scene one line.", "timecode": "00:00:01,000 --> 00:00:02,000"},
        {"index": 2, "original": "Scene two line.", "timecode": "00:00:10,000 --> 00:00:11,000"},
    ]
    proj_meta = {
        "show_name": "CompareCacheShow",
        "target_language": "Greek",
        "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
        "context_guide": "Comparison guide.",
    }

    cache_calls = []

    def fake_get_or_create_cache(meta, model, inst, **kw):
        cache_calls.append({"model": model, "inst": inst})
        return ("cachedContents/compare-shared", {"context_cache_name": "cachedContents/compare-shared"})

    monkeypatch.setattr("utils.cache_manager.get_or_create_cache", fake_get_or_create_cache)

    gen_calls = []

    async def fake_generate(**kwargs):
        gen_calls.append(kwargs)
        return '{"lines": [{"i": 1, "t": "Σύγκριση."}]}'

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: dict(proj_meta))
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": [dict(c) for c in cues]})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"context_cache_enabled": True, "character_profiles_enabled": False, "macro_chunking": False},
    )
    monkeypatch.setattr(batch_runner, "create_translation_pipeline", lambda **kw: MagicMock())
    monkeypatch.setattr(
        batch_runner,
        "build_scene_ast",
        lambda data, **kw: [
            {"scene_id": 1, "start_index": 0, "end_index": 1, "lines": data[0:1]},
            {"scene_id": 2, "start_index": 1, "end_index": 2, "lines": data[1:2]},
        ],
    )

    jobs["j_cmp_cache"] = JobStatus(id="j_cmp_cache", status="running", scene_status={})
    try:
        await batch_runner._process_retranslation_for_comparison(
            "j_cmp_cache", "CompareCacheShow", "S01E01", "Greek", "gemini-flash-lite-latest", "cmp_key"
        )
    finally:
        jobs.pop("j_cmp_cache", None)

    assert len(cache_calls) == 1
    # #198 merges adjacent scenes into shared requests, so both tiny scenes ride one
    # call; every call must still use the shared project cache.
    assert gen_calls
    for call in gen_calls:
        assert call["model_name"] == "gemini-flash-lite-latest"
        assert call["cache_name"] == "cachedContents/compare-shared"
        assert "Comparison guide." in call["system_instruction"]
        assert "Hero" in call["system_instruction"]


# ---------------------------------------------------------------------------
# 6. Non-retryable cache creation errors enter cooldown and proceed uncached
# ---------------------------------------------------------------------------


def test_non_retryable_cache_error_enters_cooldown_and_proceeds_uncached(monkeypatch):
    cache_manager.clear_model_alias_cache()
    create_calls = []

    class FakeCaches:
        def create(self, **kwargs):
            create_calls.append(kwargs)
            raise RuntimeError("400 INVALID_ARGUMENT: Cached content is too small (min_total_token_count=1024)")

    fake_client = SimpleNamespace(
        caches=FakeCaches(),
        models=SimpleNamespace(
            get=lambda model: SimpleNamespace(name="models/gemini-2.5-flash-lite-preview-06-17")
        ),
    )
    monkeypatch.setattr(cache_manager, "_get_client", lambda api_key=None: fake_client)

    fake_limiter = MagicMock()
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: fake_limiter)

    metadata = {
        "show_name": "TinyPromptShow",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "context_guide": "Short.",
    }

    instruction = "System instruction. " * 250
    try:
        name1, meta1 = cache_manager.get_or_create_cache(
            metadata,
            "gemini-flash-lite-latest",
            instruction,
            target_language="Greek",
            structured=True,
        )
        assert name1 is None
        assert len(create_calls) == 1
        slot_key = cache_manager._make_slot_key("gemini-flash-lite-latest", "Greek", True)
        slot = meta1["context_cache_slots"][slot_key]
        assert slot["non_retryable"] is True
        assert slot["failed_fingerprint"] is not None
        assert slot["failed_model"] == "gemini-2.5-flash-lite-preview-06-17"

        # Second call with same fingerprint must honor cooldown and NOT call caches.create again
        name2, _ = cache_manager.get_or_create_cache(
            meta1,
            "gemini-flash-lite-latest",
            instruction,
            target_language="Greek",
            structured=True,
        )
        assert name2 is None
        assert len(create_calls) == 1
    finally:
        cache_manager.clear_model_alias_cache()
