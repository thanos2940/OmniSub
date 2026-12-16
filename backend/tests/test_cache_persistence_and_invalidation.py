"""
Tests for project metadata cache persistence, invalidation, singleton client,
extended fingerprinting, and translator instruction resolution.
"""

import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from utils import storage
from utils.cache_manager import (
    _get_client,
    clear_client_cache,
    compute_fingerprint,
    get_or_create_cache,
    get_or_create_cache_async,
    invalidate_cache,
    invalidate_project_cache,
    persist_cache_metadata,
    persist_cache_metadata_async,
)


def _create_project_with_cache(
    project_name: str,
    cache_name: str = "cachedContents/old_cache",
    parent_project: str = None,
):
    meta = storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Initial context guide.",
            "parent_project": parent_project,
            "context_cache_name": cache_name,
            "context_cache_fingerprint": "fp_initial_123456",
            "context_cache_expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        },
    )
    return meta


# ============================================================================
# 1. Singleton client with GOOGLE_API_KEY / GEMINI_API_KEY fallback
# ============================================================================

def test_cache_manager_client_gemini_api_key_fallback_and_singleton(monkeypatch):
    clear_client_cache()
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-only-secret-key")

    created = []

    class FakeClient:
        def __init__(self, api_key=None):
            self.api_key = api_key
            created.append(self)

    monkeypatch.setattr("utils.cache_manager.genai.Client", FakeClient)

    c1 = _get_client()
    c2 = _get_client()

    assert c1 is c2
    assert len(created) == 1
    assert c1.api_key == "gemini-only-secret-key"

    # Explicit different key yields a distinct cached client
    c3 = _get_client(api_key="other-key")
    assert c3 is not c1
    assert c3.api_key == "other-key"
    assert len(created) == 2

    clear_client_cache()


# ============================================================================
# 2. Fingerprint separation by target_language and structured mode
# ============================================================================

def test_get_or_create_cache_fingerprint_separates_language_and_structured(monkeypatch):
    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    created_names = ["cachedContents/c1", "cachedContents/c2", "cachedContents/c3"]
    deleted_names = []

    mock_client = MagicMock()

    def fake_create(**kwargs):
        obj = MagicMock()
        obj.name = created_names.pop(0)
        obj.expire_time = future_expiry
        return obj

    mock_client.caches.create.side_effect = fake_create
    mock_client.caches.delete.side_effect = lambda name: deleted_names.append(name)

    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: MagicMock())

    meta = {
        "show_name": "TestShow",
        "target_language": "Greek",
        "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
        "context_guide": "Guide",
    }

    # Initial creation for Greek + structured=True
    c1, meta = get_or_create_cache(
        meta, "gemini-2.5-flash", "sys", target_language="Greek", structured=True
    )
    assert c1 == "cachedContents/c1"
    fp1 = meta["context_cache_fingerprint"]
    assert mock_client.caches.create.call_count == 1

    # Same language + structured=True -> reuses cache
    c1_reuse, meta = get_or_create_cache(
        meta, "gemini-2.5-flash", "sys", target_language="Greek", structured=True
    )
    assert c1_reuse == "cachedContents/c1"
    assert mock_client.caches.create.call_count == 1

    # Change target_language -> distinct fingerprint + recreates cache
    c2, meta = get_or_create_cache(
        meta, "gemini-2.5-flash", "sys", target_language="Spanish", structured=True
    )
    assert c2 == "cachedContents/c2"
    fp2 = meta["context_cache_fingerprint"]
    assert fp2 != fp1
    assert "cachedContents/c1" in deleted_names
    assert mock_client.caches.create.call_count == 2

    # Change structured mode -> distinct fingerprint + recreates cache
    c3, meta = get_or_create_cache(
        meta, "gemini-2.5-flash", "sys", target_language="Spanish", structured=False
    )
    assert c3 == "cachedContents/c3"
    fp3 = meta["context_cache_fingerprint"]
    assert fp3 not in {fp1, fp2}
    assert "cachedContents/c2" in deleted_names
    assert mock_client.caches.create.call_count == 3


# ============================================================================
# 3. Locked read-modify-write persistence & cross-episode reuse
# ============================================================================

def test_persist_cache_metadata_preserves_concurrent_glossary_edits():
    project_name = "ConcurrentEditShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "OldTerm", "translation": "Παλιός"}]},
            "context_guide": "Original guide",
        },
    )

    # Simulate a concurrent glossary edit written to disk while cache creation ran
    disk_meta = storage.load_project_metadata(project_name)
    disk_meta["glossary"]["terms"].append({"term": "NewTerm", "translation": "Νέος"})
    storage.save_project_metadata(project_name, disk_meta)

    # Now persist stale-glossary cache metadata — only context_cache_* should be merged
    stale_cache_meta = {
        "glossary": {"terms": [{"term": "OldTerm", "translation": "Παλιός"}]},
        "context_cache_name": "cachedContents/ep1",
        "context_cache_fingerprint": "abcdef1234567890",
        "context_cache_expiry": "2099-01-01T00:00:00+00:00",
    }
    persist_cache_metadata(project_name, stale_cache_meta)

    reloaded = storage.load_project_metadata(project_name)
    assert reloaded["context_cache_name"] == "cachedContents/ep1"
    assert reloaded["context_cache_fingerprint"] == "abcdef1234567890"
    assert reloaded["context_cache_expiry"] == "2099-01-01T00:00:00+00:00"
    # Concurrent glossary edit must still be intact!
    terms = [t["term"] for t in reloaded["glossary"]["terms"]]
    assert "NewTerm" in terms
    assert "OldTerm" in terms


@pytest.mark.asyncio
async def test_consecutive_episodes_persist_and_reuse_context_cache(monkeypatch):
    from services.translation.atomic_runner import _translate_episode_atomic

    project_name = "SeasonCacheShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Epic fantasy show.",
        },
    )

    for ep in ("S01E01", "S01E02"):
        storage.save_episode(
            project_name,
            ep,
            [{"index": 1, "original": f"Hello from {ep}", "timecode": "00:00:01,000 --> 00:00:02,000"}],
            metadata={"translated": False},
        )

    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    mock_client = MagicMock()
    mock_cache = MagicMock()
    mock_cache.name = "cachedContents/season_cache_1"
    mock_cache.expire_time = future_expiry
    mock_client.caches.create.return_value = mock_cache

    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: MagicMock())

    gen_mock = AsyncMock(return_value='{"lines": [{"i": 1, "t": "Γεια"}]}')
    monkeypatch.setattr("adk_agents.llm_factory.generate", gen_mock)
    monkeypatch.setattr("services.translation.atomic_runner.get_ephemeral_session_service", lambda: MagicMock())

    shared_agent = MagicMock()
    shared_agent.instruction = "Full translator system instruction"

    cfg = {
        "context_cache_enabled": True,
        "episode_request_mode": "whole",
        "whole_episode_max_cues": 100,
        "character_profiles_enabled": False,
        "tm_enabled": False,
        "episode_summaries_enabled": False,
    }

    # Episode 1 creates and persists cache
    ok1 = await _translate_episode_atomic(
        job_id="job_ep1",
        project_name=project_name,
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=shared_agent,
        rate_limiter=MagicMock(),
        model_name="gemini-2.5-flash",
        global_config=cfg,
    )
    assert ok1 is True
    assert mock_client.caches.create.call_count == 1
    persisted = storage.load_project_metadata(project_name)
    assert persisted["context_cache_name"] == "cachedContents/season_cache_1"
    assert persisted["context_cache_fingerprint"] is not None
    assert persisted["context_cache_expiry"] is not None

    # Episode 2 loads persisted cache and reuses it without calling caches.create again
    ok2 = await _translate_episode_atomic(
        job_id="job_ep2",
        project_name=project_name,
        episode_name="S01E02",
        target_lang="Greek",
        shared_agent=shared_agent,
        rate_limiter=MagicMock(),
        model_name="gemini-2.5-flash",
        global_config=cfg,
    )
    assert ok2 is True
    assert mock_client.caches.create.call_count == 1
    assert gen_mock.call_args_list[-1].kwargs["cache_name"] == "cachedContents/season_cache_1"


# ============================================================================
# 4. Invalidation callers persist cleared cache metadata
# ============================================================================

@pytest.mark.asyncio
async def test_review_accept_suggestion_invalidates_and_persists(monkeypatch):
    from routers.review import AcceptSuggestionRequest, accept_feedback_suggestion

    project_name = "ReviewInvalidateShow"
    _create_project_with_cache(project_name, cache_name="cachedContents/review_old")

    mock_client = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    req = AcceptSuggestionRequest(term="Villain", translation="Κακός", type="person", gender="masculine")
    res = await accept_feedback_suggestion(project_name, req)
    assert res["status"] == "success"

    mock_client.caches.delete.assert_called_once_with(name="cachedContents/review_old")
    reloaded = storage.load_project_metadata(project_name)
    assert reloaded["context_cache_name"] is None
    assert reloaded["context_cache_fingerprint"] is None
    assert reloaded["context_cache_expiry"] is None
    assert any(t["term"] == "Villain" for t in reloaded["glossary"]["terms"])


def test_universe_invalidate_persists_cleared_cache(monkeypatch):
    from services import universe

    parent = "UniParent"
    child = "UniChild"
    _create_project_with_cache(parent, cache_name="cachedContents/parent_c")
    _create_project_with_cache(child, cache_name="cachedContents/child_c")

    mock_client = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    universe.link(parent, [child])

    assert storage.load_project_metadata(parent)["context_cache_name"] is None
    assert storage.load_project_metadata(child)["context_cache_name"] is None
    deleted = {call.kwargs["name"] for call in mock_client.caches.delete.call_args_list}
    assert deleted == {"cachedContents/parent_c", "cachedContents/child_c"}


@pytest.mark.asyncio
async def test_projects_and_glossary_context_descendant_invalidation_persists(monkeypatch):
    from fastapi import BackgroundTasks
    from routers.projects import update_project
    from routers.glossary_context import SyncImportRequest, sync_import

    parent = "CascadeParent"
    child = "CascadeChild"
    _create_project_with_cache(parent, cache_name="cachedContents/p1")
    _create_project_with_cache(child, cache_name="cachedContents/c1", parent_project=parent)

    mock_client = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("routers.projects.adk_session_manager.update_glossary", AsyncMock())
    monkeypatch.setattr("routers.glossary_context.adk_session_manager.update_glossary", AsyncMock())

    # 1. update_project cascades invalidation to child and persists it
    await update_project(
        parent,
        {"context_guide": "Updated parent context"},
        BackgroundTasks(),
    )
    assert storage.load_project_metadata(parent)["context_cache_name"] is None
    assert storage.load_project_metadata(child)["context_cache_name"] is None

    # Re-seed child cache and test sync_import cascade
    child_meta = storage.load_project_metadata(child)
    child_meta["context_cache_name"] = "cachedContents/c2"
    storage.save_project_metadata(child, child_meta)

    await sync_import(
        parent,
        SyncImportRequest(terms=[{"term": "Artifact", "translation": "Τεχνούργημα"}], characters=[]),
    )
    assert storage.load_project_metadata(child)["context_cache_name"] is None


@pytest.mark.asyncio
async def test_project_bootstrap_invalidates_and_persists(monkeypatch):
    from services.project_bootstrap import ensure_project_context

    project_name = "BootstrapShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": []},
            "context_guide": "",
            "context_cache_name": "cachedContents/boot_old",
            "context_cache_fingerprint": "fp_boot",
            "context_cache_expiry": "2099-01-01T00:00:00+00:00",
        },
    )

    mock_client = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("adk_agents.operations.research_project_adk", AsyncMock(return_value=({"findings": "info"}, {})))
    monkeypatch.setattr("adk_agents.operations.enhance_context_guide_adk", AsyncMock(return_value=("Generated guide", {})))
    monkeypatch.setattr(
        "adk_agents.operations.generate_glossary_adk",
        AsyncMock(return_value=({"terms": [{"term": "Sword", "translation": "Σπαθί"}]}, {})),
    )
    monkeypatch.setattr("adk_config.adk_session_manager.update_context", AsyncMock())
    monkeypatch.setattr("adk_config.adk_session_manager.update_glossary", AsyncMock())

    await ensure_project_context(project_name, "S01E01", "Greek", want_context=True)

    mock_client.caches.delete.assert_called_once_with(name="cachedContents/boot_old")
    reloaded = storage.load_project_metadata(project_name)
    assert reloaded["context_cache_name"] is None
    assert reloaded["context_guide"] == "Generated guide"


def test_invalidate_cache_backward_compatible_for_dict(monkeypatch):
    mock_client = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    meta = {
        "context_cache_name": "cachedContents/direct_1",
        "context_cache_fingerprint": "fp_1",
        "context_cache_expiry": "2099-01-01T00:00:00+00:00",
    }
    res = invalidate_cache(meta)
    assert res is meta
    assert meta["context_cache_name"] is None
    assert meta["context_cache_fingerprint"] is None
    assert meta["context_cache_expiry"] is None
    mock_client.caches.delete.assert_called_once_with(name="cachedContents/direct_1")


# ============================================================================
# 5. Instruction resolution for SequentialAgent, None, and failover
# ============================================================================

def test_resolve_translator_instruction_for_agent_sequential_and_none():
    from services.translation.atomic_runner import _resolve_translator_instruction

    glossary = {"terms": [{"term": "Hero", "translation": "Ήρωας"}]}

    # Direct Agent
    direct_agent = SimpleNamespace(name="TranslatorAgent", instruction="Direct translator instruction")
    assert _resolve_translator_instruction(direct_agent, "Greek", glossary, "Guide", "gemini-2.5-flash") == "Direct translator instruction"

    # SequentialAgent wrapping [CartographerAgent, TranslatorAgent]
    cartographer = SimpleNamespace(name="CartographerAgent", instruction="Cartographer instruction")
    translator = SimpleNamespace(name="TranslatorAgent", instruction="Nested translator instruction")
    seq_agent = SimpleNamespace(name="TranslationPipeline_Show", sub_agents=[cartographer, translator])
    assert _resolve_translator_instruction(seq_agent, "Greek", glossary, "Guide", "gemini-2.5-flash") == "Nested translator instruction"

    # None -> falls back to build_translator_instruction
    fallback = _resolve_translator_instruction(None, "Greek", glossary, "Guide", "gemini-2.5-flash")
    assert isinstance(fallback, str) and len(fallback.strip()) > 0
    assert "Greek" in fallback
    assert "Hero" in fallback


@pytest.mark.asyncio
async def test_atomic_runner_failover_and_none_agent_send_non_empty_instruction(monkeypatch):
    from services.translation.atomic_runner import _translate_episode_atomic
    from utils.rate_limiter import DailyLimitExhausted

    project_name = "FailoverInstructionShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Action series",
            "settings": {"daily_limit_policy": "auto_fallback"},
        },
    )
    storage.save_episode(
        project_name,
        "S01E01",
        [{"index": 1, "original": "Hello Hero", "timecode": "00:00:01,000 --> 00:00:02,000"}],
        metadata={"translated": False},
    )

    captured_calls = []

    async def fake_generate(**kwargs):
        captured_calls.append(kwargs)
        if len(captured_calls) == 1:
            raise DailyLimitExhausted(1500, 1500)
        return '{"lines": [{"i": 1, "t": "Γεια Ήρωα"}]}'

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr("services.translation.atomic_runner.get_ephemeral_session_service", lambda: MagicMock())
    monkeypatch.setattr(
        "utils.cache_manager.get_or_create_cache",
        lambda meta, model, inst, **kw: ("cachedContents/primary_cache", {"context_cache_name": "cachedContents/primary_cache"}),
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
    # Force pipeline recreation to fail during failover so shared_agent becomes None
    monkeypatch.setattr(
        "adk_agents.translation_pipeline.create_translation_pipeline",
        MagicMock(side_effect=RuntimeError("boom")),
    )

    ok = await _translate_episode_atomic(
        job_id="job_failover",
        project_name=project_name,
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=primary_limiter,
        model_name="gemini-2.5-flash",
        global_config={
            "context_cache_enabled": True,
            "episode_request_mode": "scenes",
            "character_profiles_enabled": False,
            "tm_enabled": False,
            "episode_summaries_enabled": False,
        },
    )

    assert ok is True
    assert len(captured_calls) == 2
    # First call used primary cache
    assert captured_calls[0]["cache_name"] == "cachedContents/primary_cache"
    # Second call after failover cleared cache_name and sent a non-empty system_instruction
    assert captured_calls[1]["cache_name"] is None
    assert isinstance(captured_calls[1]["system_instruction"], str)
    assert len(captured_calls[1]["system_instruction"].strip()) > 0
    assert "Greek" in captured_calls[1]["system_instruction"]


@pytest.mark.asyncio
async def test_worker_term_harvesting_invalidates_and_persists_cache(tmp_path, monkeypatch):
    from services.worker.translation_item_worker import process_translation_item

    project_name = "WorkerHarvestShow"
    _create_project_with_cache(project_name, cache_name="cachedContents/worker_old")

    media_file = tmp_path / "Show.S01E01.mkv"
    media_file.touch()
    storage.save_original_subtitle(
        project_name,
        "S01E01",
        "1\n00:00:01,000 --> 00:00:02,000\nHello\n",
        filename="Show.S01E01.en.srt",
    )
    storage.save_episode(
        project_name,
        "S01E01",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": ""}],
        {"arr_media_path": str(media_file), "arr_source": True, "has_source_sub": True, "line_count": 1},
    )

    async def fake_translate(*args, **kwargs):
        storage.save_episode(
            project_name,
            "S01E01",
            [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": "Γεια", "translations": {"el": "Γεια"}}],
            {"arr_media_path": str(media_file), "arr_source": True, "has_source_sub": True, "line_count": 1, "translated": True},
        )
        return True

    mock_client = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("services.worker.translation_item_worker.translate_episode_atomic", fake_translate)
    monkeypatch.setattr("services.project_bootstrap.ensure_project_context", AsyncMock(return_value=({}, "")))
    monkeypatch.setattr(
        "services.term_harvester.harvest_terms_for_episode",
        AsyncMock(return_value=[{"term": "Excalibur", "translation": "Εξκάλιμπερ", "type": "object"}]),
    )
    monkeypatch.setattr("adk_config.adk_session_manager.update_glossary", AsyncMock())

    item = {
        "id": 99,
        "project_name": project_name,
        "episode_name": "S01E01",
        "attempts": 0,
        "options": {"enhance_glossary": True},
    }
    await process_translation_item(queue=MagicMock(), item=item, global_config={})

    mock_client.caches.delete.assert_called_once_with(name="cachedContents/worker_old")
    reloaded = storage.load_project_metadata(project_name)
    assert reloaded["context_cache_name"] is None
    assert reloaded["context_cache_fingerprint"] is None
    assert reloaded["context_cache_expiry"] is None
    assert any(t["term"] == "Excalibur" for t in reloaded["glossary"]["terms"])


# ============================================================================
# 6. Async cache setup: non-blocking rate limiting, heartbeat, cancellation, offload
# ============================================================================

@pytest.mark.asyncio
async def test_atomic_runner_cache_429_backoff_keeps_event_loop_heartbeat_responsive(monkeypatch):
    """During a 0.3s 429 backoff in cache creation, a 0.02s event-loop heartbeat keeps ticking."""
    from services.translation.atomic_runner import _translate_episode_atomic
    from utils.rate_limiter import RateLimiter

    project_name = "HeartbeatBackoffShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Sci-fi drama.",
        },
    )
    storage.save_episode(
        project_name,
        "S01E01",
        [{"index": 1, "original": "Hello world", "timecode": "00:00:01,000 --> 00:00:02,000"}],
        metadata={"translated": False},
    )

    real_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")
    real_limiter.report_rate_limit(retry_after=0.3)

    acquire_calls = 0
    orig_acquire = real_limiter.acquire

    async def tracked_acquire():
        nonlocal acquire_calls
        acquire_calls += 1
        return await orig_acquire()

    def forbid_acquire_sync():
        raise AssertionError("acquire_sync must not be called on the async translation path")

    real_limiter.acquire = tracked_acquire
    real_limiter.acquire_sync = forbid_acquire_sync

    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    mock_client = MagicMock()
    mock_cache = MagicMock()
    mock_cache.name = "cachedContents/heartbeat_cache"
    mock_cache.expire_time = future_expiry
    mock_client.caches.create.return_value = mock_cache

    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: real_limiter)
    monkeypatch.setattr("adk_agents.llm_factory.generate", AsyncMock(return_value='{"lines": [{"i": 1, "t": "Γεια"}]}'))
    monkeypatch.setattr("services.translation.atomic_runner.get_ephemeral_session_service", lambda: MagicMock())

    shared_agent = MagicMock()
    shared_agent.instruction = "Full translator system instruction"

    ticks = []
    stop_heartbeat = asyncio.Event()

    async def heartbeat():
        while not stop_heartbeat.is_set():
            ticks.append(time.monotonic())
            await asyncio.sleep(0.02)

    hb_task = asyncio.create_task(heartbeat())
    try:
        ok = await _translate_episode_atomic(
            job_id="job_heartbeat",
            project_name=project_name,
            episode_name="S01E01",
            target_lang="Greek",
            shared_agent=shared_agent,
            rate_limiter=MagicMock(acquire=AsyncMock()),
            model_name="gemini-2.5-flash",
            global_config={
                "context_cache_enabled": True,
                "episode_request_mode": "whole",
                "whole_episode_max_cues": 100,
                "character_profiles_enabled": False,
                "tm_enabled": False,
                "episode_summaries_enabled": False,
            },
        )
    finally:
        stop_heartbeat.set()
        await hb_task

    assert ok is True
    assert acquire_calls == 1
    assert mock_client.caches.create.call_count == 1
    # 0.3s backoff at 0.02s cadence yields ~15 ticks (vs 0 ticks when blocked in time.sleep)
    assert len(ticks) >= 8, f"Expected responsive heartbeat ticks during backoff, got {len(ticks)}"
    max_gap = max((b - a for a, b in zip(ticks, ticks[1:])), default=0.0)
    assert max_gap < 0.15, f"Event loop stalled for {max_gap:.3f}s during cache 429 backoff"


@pytest.mark.asyncio
async def test_get_or_create_cache_async_valid_hit_avoids_thread_pool_hop(monkeypatch):
    """Valid in-memory cache hits return immediately without calling asyncio.to_thread."""
    meta = {
        "show_name": "FastHitShow",
        "target_language": "Greek",
        "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
        "context_guide": "Guide",
    }
    fp = compute_fingerprint(
        meta["glossary"],
        meta["context_guide"],
        model_name="gemini-2.5-flash",
        target_language="Greek",
        structured=True,
    )
    meta["context_cache_name"] = "cachedContents/fast_hit"
    meta["context_cache_fingerprint"] = fp
    meta["context_cache_expiry"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    async def forbid_to_thread(*args, **kwargs):
        raise AssertionError("Valid in-memory cache hit must not hop to a worker thread")

    monkeypatch.setattr("utils.cache_manager.asyncio.to_thread", forbid_to_thread)

    cache_name, updated = await get_or_create_cache_async(
        meta, "gemini-2.5-flash", "sys", target_language="Greek", structured=True
    )
    assert cache_name == "cachedContents/fast_hit"
    assert updated["context_cache_name"] == "cachedContents/fast_hit"


@pytest.mark.asyncio
async def test_get_or_create_cache_async_cancellation_during_429_backoff_is_prompt(monkeypatch):
    """Cancelling during a 429 backoff raises CancelledError immediately without blocking a thread."""
    from utils.rate_limiter import RateLimiter

    real_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")
    real_limiter.report_rate_limit(retry_after=10.0)

    mock_client = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: real_limiter)

    meta = {
        "show_name": "CancelShow",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "context_guide": "Guide",
    }

    start = time.monotonic()
    task = asyncio.create_task(
        get_or_create_cache_async(meta, "gemini-2.5-flash", "sys", target_language="Greek", structured=True)
    )
    await asyncio.sleep(0.03)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    elapsed = time.monotonic() - start
    assert elapsed < 0.5, f"Cancellation took too long ({elapsed:.3f}s); likely blocked in sleep"
    assert mock_client.caches.create.call_count == 0


@pytest.mark.asyncio
async def test_get_or_create_cache_async_offloads_sdk_and_persist_to_worker_threads(monkeypatch):
    """SDK get/delete/create and persist_cache_metadata_async all execute off the event loop thread."""
    from utils.rate_limiter import RateLimiter

    loop_thread_id = threading.get_ident()
    observed_threads = {}

    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    mock_client = MagicMock()

    def fake_get(name):
        observed_threads["get"] = threading.get_ident()
        return MagicMock(name=name)

    def fake_delete(name):
        observed_threads["delete"] = threading.get_ident()

    def fake_create(**kwargs):
        observed_threads["create"] = threading.get_ident()
        obj = MagicMock()
        obj.name = "cachedContents/recreated_async"
        obj.expire_time = future_expiry
        return obj

    mock_client.caches.get.side_effect = fake_get
    mock_client.caches.delete.side_effect = fake_delete
    mock_client.caches.create.side_effect = fake_create

    real_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")
    real_limiter.acquire_sync = lambda: (_ for _ in ()).throw(AssertionError("acquire_sync called"))

    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: real_limiter)

    # 1. Missing expiry -> offloads client.caches.get
    meta = {
        "show_name": "ThreadOffloadShow",
        "target_language": "Greek",
        "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
        "context_guide": "Guide",
    }
    fp = compute_fingerprint(
        meta["glossary"], meta["context_guide"], model_name="gemini-2.5-flash", target_language="Greek", structured=True
    )
    meta["context_cache_name"] = "cachedContents/existing_no_expiry"
    meta["context_cache_fingerprint"] = fp
    meta["context_cache_expiry"] = None

    c_name, meta = await get_or_create_cache_async(
        meta, "gemini-2.5-flash", "sys", target_language="Greek", structured=True
    )
    assert c_name == "cachedContents/existing_no_expiry"
    assert observed_threads["get"] != loop_thread_id

    # 2. Fingerprint mismatch -> offloads client.caches.delete and client.caches.create
    meta["context_guide"] = "Updated guide"
    c_new, meta = await get_or_create_cache_async(
        meta, "gemini-2.5-flash", "sys2", target_language="Greek", structured=True
    )
    assert c_new == "cachedContents/recreated_async"
    assert observed_threads["delete"] != loop_thread_id
    assert observed_threads["create"] != loop_thread_id

    # 3. persist_cache_metadata_async offloads locked disk write to worker thread
    project_name = "AsyncPersistShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "KeepMe", "translation": "Κράτα"}]},
            "context_guide": "Guide",
        },
    )
    orig_save = storage.save_project_metadata

    def tracked_save(proj, data):
        observed_threads["persist"] = threading.get_ident()
        return orig_save(proj, data)

    monkeypatch.setattr(storage, "save_project_metadata", tracked_save)
    await persist_cache_metadata_async(project_name, meta)
    assert observed_threads["persist"] != loop_thread_id
    reloaded = storage.load_project_metadata(project_name)
    assert reloaded["context_cache_name"] == "cachedContents/recreated_async"
    assert reloaded["glossary"]["terms"][0]["term"] == "KeepMe"


@pytest.mark.asyncio
async def test_get_or_create_cache_async_error_fallback_returns_none(monkeypatch):
    """Cache creation errors fall back to (None, metadata) identically to sync get_or_create_cache."""
    mock_client = MagicMock()
    mock_client.caches.create.side_effect = RuntimeError("network error")
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: MagicMock(acquire=AsyncMock()))

    meta = {
        "show_name": "ErrorFallbackShow",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "context_guide": "Guide",
    }
    cache_name, updated = await get_or_create_cache_async(
        meta, "gemini-2.5-flash", "sys", target_language="Greek", structured=True
    )
    assert cache_name is None
    assert updated["context_cache_name"] is None
    assert updated["context_cache_expiry"] is None
    assert updated["context_cache_fingerprint"] is not None
