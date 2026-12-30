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
    clear_model_alias_cache,
    compute_fingerprint,
    get_or_create_cache,
    get_or_create_cache_async,
    invalidate_cache,
    invalidate_project_cache,
    persist_cache_metadata,
    persist_cache_metadata_async,
)


_CACHEABLE_SYS = "System instruction. " * 250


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
        meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True
    )
    assert c1 == "cachedContents/c1"
    fp1 = meta["context_cache_fingerprint"]
    assert mock_client.caches.create.call_count == 1

    # Same language + structured=True -> reuses cache
    c1_reuse, meta = get_or_create_cache(
        meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True
    )
    assert c1_reuse == "cachedContents/c1"
    assert mock_client.caches.create.call_count == 1

    # Change target_language -> distinct slot & fingerprint; keeps c1 alive without deleting
    c2, meta = get_or_create_cache(
        meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Spanish", structured=True
    )
    assert c2 == "cachedContents/c2"
    fp2 = meta["context_cache_fingerprint"]
    assert fp2 != fp1
    assert deleted_names == []
    assert mock_client.caches.create.call_count == 2

    # Change structured mode -> distinct slot & fingerprint; keeps c1 and c2 alive
    c3, meta = get_or_create_cache(
        meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Spanish", structured=False
    )
    assert c3 == "cachedContents/c3"
    fp3 = meta["context_cache_fingerprint"]
    assert fp3 not in {fp1, fp2}
    assert deleted_names == []
    assert mock_client.caches.create.call_count == 3
    assert len(meta["context_cache_slots"]) == 3

    # Returning to Greek + structured=True reuses c1 without recreating
    c1_again, meta = get_or_create_cache(
        meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True
    )
    assert c1_again == "cachedContents/c1"
    assert meta["context_cache_name"] == "cachedContents/c1"
    assert mock_client.caches.create.call_count == 3
    assert deleted_names == []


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

    # Remote deletes run in the background since #178; wait for them before asserting.
    from utils.cache_manager import drain_background_cache_deletes
    await drain_background_cache_deletes(timeout=5.0)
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

    # Remote deletes run in the background since #178; wait for them before asserting.
    from utils.cache_manager import drain_background_cache_deletes
    await drain_background_cache_deletes(timeout=5.0)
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
# 6. Negative caching, multi-slot isolation, LRU eviction, and rule injection
# ============================================================================

def test_negative_cache_skips_rate_limiter_and_clears_on_fingerprint_change(monkeypatch):
    clear_model_alias_cache()
    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    mock_limiter = MagicMock()
    mock_client = MagicMock()
    mock_client.models.get.return_value = SimpleNamespace(
        name="models/gemini-2.5-flash-lite-preview-06-17"
    )
    mock_client.caches.create.side_effect = RuntimeError(
        "400 INVALID_ARGUMENT: Cached content is too small (below minimum token count)"
    )

    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)

    meta = {
        "show_name": "NegCacheShow",
        "target_language": "Greek",
        "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
        "context_guide": "Short guide",
    }

    try:
        # First call fails and records non-retryable negative-cache metadata
        c1, meta = get_or_create_cache(
            meta, "gemini-flash-lite-latest", _CACHEABLE_SYS, target_language="Greek", structured=True
        )
        assert c1 is None
        assert mock_limiter.acquire_sync.call_count == 1
        assert mock_client.caches.create.call_count == 1
        slots = meta["context_cache_slots"]
        assert len(slots) == 1
        slot = next(iter(slots.values()))
        assert slot["failed_fingerprint"] == meta["context_cache_fingerprint"]
        assert slot["failed_model"] == "gemini-2.5-flash-lite-preview-06-17"
        assert slot["non_retryable"] is True
        assert slot["retry_after"] is not None

        # Second call with same fingerprint skips rate limiter and caches.create completely
        c2, meta = get_or_create_cache(
            meta, "gemini-flash-lite-latest", _CACHEABLE_SYS, target_language="Greek", structured=True
        )
        assert c2 is None
        assert mock_limiter.acquire_sync.call_count == 1
        assert mock_client.caches.create.call_count == 1

        # Even if retry_after is in the past, non_retryable stays blocked for the same fingerprint
        slot["retry_after"] = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
        c3, meta = get_or_create_cache(
            meta, "gemini-flash-lite-latest", _CACHEABLE_SYS, target_language="Greek", structured=True
        )
        assert c3 is None
        assert mock_limiter.acquire_sync.call_count == 1
        assert mock_client.caches.create.call_count == 1

        # Editing glossary/context changes fingerprint -> clears block and allows creation to succeed
        mock_cache = MagicMock()
        mock_cache.name = "cachedContents/eligible_now"
        mock_cache.expire_time = future_expiry
        mock_client.caches.create.side_effect = None
        mock_client.caches.create.return_value = mock_cache

        meta["context_guide"] = "Expanded context guide with many more tokens."
        c4, meta = get_or_create_cache(
            meta, "gemini-flash-lite-latest", _CACHEABLE_SYS + " expanded", target_language="Greek", structured=True
        )
        assert c4 == "cachedContents/eligible_now"
        assert mock_limiter.acquire_sync.call_count == 2
        assert mock_client.caches.create.call_count == 2
        updated_slot = next(iter(meta["context_cache_slots"].values()))
        assert updated_slot["name"] == "cachedContents/eligible_now"
        assert updated_slot["failed_fingerprint"] is None
        assert updated_slot["non_retryable"] is False
    finally:
        clear_model_alias_cache()


def test_negative_cache_transient_cooldown_blocks_then_retries_after_expiry(monkeypatch):
    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    mock_limiter = MagicMock()
    mock_client = MagicMock()
    mock_client.caches.create.side_effect = RuntimeError("503 UNAVAILABLE: temporary backend hiccup")

    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)
    monkeypatch.setattr("utils.api_call_wrapper.time.sleep", lambda _: None)

    meta = {
        "show_name": "TransientShow",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "context_guide": "Guide",
    }

    c1, meta = get_or_create_cache(meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True)
    assert c1 is None
    # rate_limited_call_sync retries 503 UNAVAILABLE up to max_retries=3 (4 total attempts)
    assert mock_limiter.acquire_sync.call_count == 4
    assert mock_client.caches.create.call_count == 4
    slot = next(iter(meta["context_cache_slots"].values()))
    assert slot["non_retryable"] is False
    assert slot["retry_after"] is not None

    # During cooldown window -> skips rate limiter and RPC
    c2, meta = get_or_create_cache(meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True)
    assert c2 is None
    assert mock_limiter.acquire_sync.call_count == 4
    assert mock_client.caches.create.call_count == 4

    # Once cooldown expires -> retries and succeeds
    slot["retry_after"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    mock_cache = MagicMock()
    mock_cache.name = "cachedContents/recovered"
    mock_cache.expire_time = future_expiry
    mock_client.caches.create.side_effect = None
    mock_client.caches.create.return_value = mock_cache

    c3, meta = get_or_create_cache(meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True)
    assert c3 == "cachedContents/recovered"
    assert mock_limiter.acquire_sync.call_count == 5
    assert mock_client.caches.create.call_count == 5


def test_multi_slot_alternating_models_and_languages_and_full_invalidation(monkeypatch):
    clear_model_alias_cache()
    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    created_names = [
        "cachedContents/flash_el",
        "cachedContents/lite_el",
        "cachedContents/flash_es",
    ]
    deleted_names = []
    mock_client = MagicMock()
    mock_client.models.get.return_value = SimpleNamespace(
        name="models/gemini-2.5-flash-lite-preview-06-17"
    )

    def fake_create(**kwargs):
        obj = MagicMock()
        obj.name = created_names.pop(0)
        obj.expire_time = future_expiry
        return obj

    mock_client.caches.create.side_effect = fake_create
    mock_client.caches.delete.side_effect = lambda name: deleted_names.append(name)

    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: MagicMock())

    project_name = "MultiSlotShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Guide",
        },
    )
    meta = storage.load_project_metadata(project_name)

    try:
        c_flash_el, meta = get_or_create_cache(meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True)
        c_lite_el, meta = get_or_create_cache(meta, "gemini-flash-lite-latest", _CACHEABLE_SYS, target_language="Greek", structured=True)
        c_flash_es, meta = get_or_create_cache(meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Spanish", structured=True)

        assert (c_flash_el, c_lite_el, c_flash_es) == (
            "cachedContents/flash_el",
            "cachedContents/lite_el",
            "cachedContents/flash_es",
        )
        assert deleted_names == []
        assert mock_client.caches.create.call_count == 3

        # Alternating reuse hits every slot without creating or deleting anything
        assert get_or_create_cache(meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True)[0] == "cachedContents/flash_el"
        assert get_or_create_cache(meta, "gemini-flash-lite-latest", _CACHEABLE_SYS, target_language="Greek", structured=True)[0] == "cachedContents/lite_el"
        assert get_or_create_cache(meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Spanish", structured=True)[0] == "cachedContents/flash_es"
        assert mock_client.caches.create.call_count == 3
        assert deleted_names == []

        # Persist slots and verify invalidate_project_cache deletes all 3 remote caches and clears all keys
        persist_cache_metadata(project_name, meta)
        invalidate_project_cache(project_name)

        assert set(deleted_names) == {
            "cachedContents/flash_el",
            "cachedContents/lite_el",
            "cachedContents/flash_es",
        }
        reloaded = storage.load_project_metadata(project_name)
        assert reloaded["context_cache_slots"] == {}
        assert reloaded["context_cache_name"] is None
        assert reloaded["context_cache_fingerprint"] is None
    finally:
        clear_model_alias_cache()
    assert reloaded["context_cache_expiry"] is None


def test_lru_eviction_bounds_slots_and_deletes_evicted_remote_cache(monkeypatch):
    from utils.cache_manager import DEFAULT_MAX_CACHE_SLOTS

    assert DEFAULT_MAX_CACHE_SLOTS == 8

    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    counter = {"n": 0}
    deleted_names = []
    mock_client = MagicMock()

    def fake_create(**kwargs):
        counter["n"] += 1
        obj = MagicMock()
        obj.name = f"cachedContents/slot_{counter['n']}"
        obj.expire_time = future_expiry
        return obj

    mock_client.caches.create.side_effect = fake_create
    mock_client.caches.delete.side_effect = lambda name: deleted_names.append(name)

    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: MagicMock())

    meta = {"show_name": "LruShow", "target_language": "Greek", "glossary": {"terms": []}, "context_guide": "G"}

    # Create 2 slots with max_slots=2
    c1, meta = get_or_create_cache(meta, "gemini-2.5-flash-m1", _CACHEABLE_SYS, target_language="Greek", structured=True, max_slots=2)
    c2, meta = get_or_create_cache(meta, "gemini-2.5-flash-m2", _CACHEABLE_SYS, target_language="Greek", structured=True, max_slots=2)
    assert (c1, c2) == ("cachedContents/slot_1", "cachedContents/slot_2")
    assert deleted_names == []

    # Reuse m1 so m2 becomes the least-recently-used slot
    assert get_or_create_cache(meta, "gemini-2.5-flash-m1", _CACHEABLE_SYS, target_language="Greek", structured=True, max_slots=2)[0] == c1

    # Creating m3 evicts m2 (LRU) and deletes its remote cache, keeping m1 and m3
    c3, meta = get_or_create_cache(meta, "gemini-2.5-flash-m3", _CACHEABLE_SYS, target_language="Greek", structured=True, max_slots=2)
    assert c3 == "cachedContents/slot_3"
    assert deleted_names == ["cachedContents/slot_2"]
    assert len(meta["context_cache_slots"]) == 2
    remaining_names = {slot["name"] for slot in meta["context_cache_slots"].values()}
    assert remaining_names == {"cachedContents/slot_1", "cachedContents/slot_3"}


@pytest.mark.asyncio
async def test_generate_cached_injects_request_rules_before_cues_without_system_instruction(monkeypatch):
    from services.cached_translator import generate_cached
    from services.prompt_assembler import _NEW_TERMS_RULE, _SOURCE_ECHO_RULE

    captured = {}

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            captured["model"] = model
            captured["contents"] = contents
            captured["config"] = config
            resp = MagicMock()
            resp.text = '{"lines": [{"i": 1, "s": "Hello world", "t": "Γεια κόσμε"}], "new_terms": []}'
            resp.usage_metadata = None
            resp.model_version = model
            return resp

    fake_client = SimpleNamespace(models=FakeModels())
    monkeypatch.setattr("services.cached_translator._get_client", lambda api_key=None: fake_client)

    async def fake_rate_limited_call(coro_factory, rate_limiter=None):
        return await coro_factory()

    monkeypatch.setattr("utils.api_call_wrapper.rate_limited_call", fake_rate_limited_call)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: MagicMock())

    user_prompt = "Translate to Greek:\n\nEpisode Context\n\n1| Hello world\n2| Second line"
    rules = _SOURCE_ECHO_RULE + _NEW_TERMS_RULE

    out = await generate_cached(
        model="gemini-2.5-flash",
        user_prompt=user_prompt,
        cache_name="cachedContents/active_1",
        system_instruction="Should NOT be sent when cached",
        request_rules=rules,
        role="translation",
    )
    assert "Γεια κόσμε" in out
    cfg = captured["config"]
    assert cfg.cached_content == "cachedContents/active_1"
    assert cfg.system_instruction is None
    contents = captured["contents"]
    assert _SOURCE_ECHO_RULE.strip() in contents
    assert _NEW_TERMS_RULE.strip() in contents
    assert contents.index(_SOURCE_ECHO_RULE.strip()) < contents.index("1| Hello world")
    assert contents.index(_NEW_TERMS_RULE.strip()) < contents.index("1| Hello world")

    # Uncached call leaves user_prompt byte-identical and sends system_instruction
    captured.clear()
    await generate_cached(
        model="gemini-2.5-flash",
        user_prompt=user_prompt,
        cache_name=None,
        system_instruction="Full system instruction",
        request_rules=rules,
        role="translation",
    )
    assert captured["contents"] == user_prompt
    assert captured["config"].cached_content is None
    assert captured["config"].system_instruction == "Full system instruction"


@pytest.mark.asyncio
async def test_atomic_runner_cached_collect_terms_and_force_echo_forward_request_rules(monkeypatch):
    from services.prompt_assembler import _NEW_TERMS_RULE, _SOURCE_ECHO_RULE
    from services.translation.atomic_runner import _translate_episode_atomic

    project_name = "CachedRulesShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Fantasy series.",
        },
    )
    storage.save_episode(
        project_name,
        "S01E01",
        [
            {"index": 1, "original": "Hello Hero", "timecode": "00:00:01,000 --> 00:00:02,000"},
            {"index": 2, "original": "Goodbye Hero", "timecode": "00:00:03,000 --> 00:00:04,000"},
        ],
        metadata={"translated": False},
    )

    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    mock_client = MagicMock()
    mock_cache = MagicMock()
    mock_cache.name = "cachedContents/rules_cache_1"
    mock_cache.expire_time = future_expiry
    mock_client.caches.create.return_value = mock_cache

    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: MagicMock())
    monkeypatch.setattr("services.translation.atomic_runner.get_ephemeral_session_service", lambda: MagicMock())

    captured_calls = []

    async def fake_generate(**kwargs):
        captured_calls.append(kwargs)
        if len(captured_calls) == 1:
            # Return only 1 of 2 lines to trigger line-count mismatch -> force_echo=True retry
            return '{"lines": [{"i": 1, "t": "Γεια Ήρωα"}], "new_terms": []}'
        return (
            '{"lines": ['
            '{"i": 1, "s": "Hello Hero", "t": "Γεια Ήρωα"},'
            '{"i": 2, "s": "Goodbye Hero", "t": "Αντίο Ήρωα"}'
            ']}'
        )

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    shared_agent = MagicMock()
    shared_agent.instruction = "Full translator system instruction"

    ok = await _translate_episode_atomic(
        job_id="job_cached_rules",
        project_name=project_name,
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=shared_agent,
        rate_limiter=MagicMock(),
        model_name="gemini-2.5-flash",
        global_config={
            "context_cache_enabled": True,
            "new_terms_suggest_enabled": True,
            "episode_request_mode": "whole",
            "whole_episode_max_cues": 100,
            "character_profiles_enabled": False,
            "tm_enabled": False,
            "episode_summaries_enabled": False,
        },
    )

    assert ok is True
    translation_calls = [c for c in captured_calls if c.get("role") == "translation"]
    assert len(translation_calls) == 2
    # Attempt 1: active cache + collect_terms enabled -> _NEW_TERMS_RULE forwarded
    assert translation_calls[0]["cache_name"] == "cachedContents/rules_cache_1"
    assert _NEW_TERMS_RULE.strip() in translation_calls[0]["request_rules"]
    # Attempt 2: alignment/line-count retry -> active cache kept + _SOURCE_ECHO_RULE forwarded
    assert translation_calls[1]["cache_name"] == "cachedContents/rules_cache_1"
    assert _SOURCE_ECHO_RULE.strip() in translation_calls[1]["request_rules"]


def test_fingerprint_mismatch_deletes_only_matching_slot_remote_cache(monkeypatch):
    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    created_names = [
        "cachedContents/greek_v1",
        "cachedContents/spanish_v1",
        "cachedContents/greek_v2",
    ]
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
        "show_name": "SlotScopedDeleteShow",
        "target_language": "Greek",
        "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
        "context_guide": "v1",
    }

    c_el_1, meta = get_or_create_cache(meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True)
    c_es_1, meta = get_or_create_cache(meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Spanish", structured=True)
    assert (c_el_1, c_es_1) == ("cachedContents/greek_v1", "cachedContents/spanish_v1")
    assert deleted_names == []

    # Change context_guide and refresh ONLY the Greek slot -> deletes greek_v1, keeps spanish_v1 intact
    meta["context_guide"] = "v2"
    c_el_2, meta = get_or_create_cache(meta, "gemini-2.5-flash", _CACHEABLE_SYS + " v2", target_language="Greek", structured=True)
    assert c_el_2 == "cachedContents/greek_v2"
    assert deleted_names == ["cachedContents/greek_v1"]
    slot_names = {slot["name"] for slot in meta["context_cache_slots"].values()}
    assert slot_names == {"cachedContents/greek_v2", "cachedContents/spanish_v1"}


@pytest.mark.asyncio
async def test_llm_factory_generate_forwards_request_rules_to_generate_cached():
    from adk_agents.llm_factory import generate
    from services.prompt_assembler import _SOURCE_ECHO_RULE

    with patch("services.cached_translator.generate_cached", new_callable=AsyncMock) as mock_gen:
        mock_gen.return_value = '{"lines": [{"i": 1, "s": "Hello", "t": "Γεια"}]}'
        await generate(
            model_name="gemini-2.5-flash",
            prompt="1| Hello",
            cache_name="cachedContents/c1",
            request_rules=_SOURCE_ECHO_RULE,
            role="translation",
        )
        mock_gen.assert_called_once()
        assert mock_gen.call_args.kwargs["cache_name"] == "cachedContents/c1"
        assert mock_gen.call_args.kwargs["request_rules"] == _SOURCE_ECHO_RULE


def test_persist_cache_metadata_merges_context_cache_slots_and_preserves_glossary():
    project_name = "SlotsPersistShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Old", "translation": "Παλιό"}]},
            "context_guide": "Guide",
        },
    )
    disk_meta = storage.load_project_metadata(project_name)
    disk_meta["glossary"]["terms"].append({"term": "Concurrent", "translation": "Ταυτόχρονο"})
    storage.save_project_metadata(project_name, disk_meta)

    slots_payload = {
        "gemini-2.5-flash::Greek::true": {
            "name": "cachedContents/slot_persist_1",
            "fingerprint": "fp_persist_1234",
            "expiry": "2099-01-01T00:00:00+00:00",
            "last_used": "2026-12-16T00:00:00+00:00",
            "failed_fingerprint": None,
            "retry_after": None,
            "non_retryable": False,
            "last_error": None,
        }
    }
    persist_cache_metadata(
        project_name,
        {
            "glossary": {"terms": [{"term": "Old", "translation": "Παλιό"}]},
            "context_cache_name": "cachedContents/slot_persist_1",
            "context_cache_fingerprint": "fp_persist_1234",
            "context_cache_expiry": "2099-01-01T00:00:00+00:00",
            "context_cache_slots": slots_payload,
        },
    )

    reloaded = storage.load_project_metadata(project_name)
    assert reloaded["context_cache_slots"] == slots_payload
    assert reloaded["context_cache_name"] == "cachedContents/slot_persist_1"
    terms = [t["term"] for t in reloaded["glossary"]["terms"]]
    assert "Concurrent" in terms


# ============================================================================
# 7. Async cache setup: non-blocking rate limiting, heartbeat, cancellation, offload
# ============================================================================

@pytest.mark.asyncio
@pytest.mark.timing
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
        system_instruction="sys",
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
@pytest.mark.timing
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
        get_or_create_cache_async(meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True)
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
        meta["glossary"],
        meta["context_guide"],
        model_name="gemini-2.5-flash",
        target_language="Greek",
        structured=True,
        system_instruction=_CACHEABLE_SYS,
    )
    meta["context_cache_name"] = "cachedContents/existing_no_expiry"
    meta["context_cache_fingerprint"] = fp
    meta["context_cache_expiry"] = None

    c_name, meta = await get_or_create_cache_async(
        meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True
    )
    assert c_name == "cachedContents/existing_no_expiry"
    assert observed_threads["get"] != loop_thread_id

    # 2. Fingerprint mismatch -> offloads client.caches.delete and client.caches.create
    meta["context_guide"] = "Updated guide"
    c_new, meta = await get_or_create_cache_async(
        meta, "gemini-2.5-flash", _CACHEABLE_SYS + " v2", target_language="Greek", structured=True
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
        meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True
    )
    assert cache_name is None
    assert updated["context_cache_name"] is None
    assert updated["context_cache_expiry"] is None
    assert updated["context_cache_fingerprint"] is not None


@pytest.mark.asyncio
async def test_worker_skips_harvest_when_in_band_terms_collected_and_normalizes_japanese_terms(tmp_path, monkeypatch):
    from services.worker.translation_item_worker import process_translation_item
    from utils.jobs_manager import jobs, update_job

    project_name = "AnimeInBandShow"
    _create_project_with_cache(project_name, cache_name="cachedContents/anime_old")
    meta = storage.load_project_metadata(project_name)
    meta["target_language"] = "Greek"
    meta["original_language"] = "ja"
    storage.save_project_metadata(project_name, meta)

    media_file = tmp_path / "Anime.S01E01.mkv"
    media_file.touch()
    storage.save_original_subtitle(
        project_name,
        "S01E01",
        "1\n00:00:01,000 --> 00:00:02,000\nTanjiro is here!\n",
        filename="Anime.S01E01.en.srt",
    )
    storage.save_episode(
        project_name,
        "S01E01",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Tanjiro is here!", "translated": ""}],
        {"arr_media_path": str(media_file), "arr_source": True, "has_source_sub": True, "line_count": 1},
    )

    async def fake_translate(*args, **kwargs):
        job_id = kwargs["job_id"]
        storage.save_episode(
            project_name,
            "S01E01",
            [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Tanjiro is here!", "translated": "Ο Ταντζίρο είναι εδώ!", "translations": {"el": "Ο Ταντζίρο είναι εδώ!"}}],
            {"arr_media_path": str(media_file), "arr_source": True, "has_source_sub": True, "line_count": 1, "translated": True},
        )
        res = dict(jobs[job_id].result or {})
        res["in_band_terms_collected"] = True
        res["in_band_new_terms"] = [{"term": "Tanjiro", "translation": "Ταντζίρο", "type": "person"}]
        update_job(job_id, result=res)
        return True

    mock_client = MagicMock()
    mock_harvest = AsyncMock(return_value=[{"term": "ShouldNotRun", "translation": "Όχι"}])
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("services.worker.translation_item_worker.translate_episode_atomic", fake_translate)
    monkeypatch.setattr("services.project_bootstrap.ensure_project_context", AsyncMock(return_value=({}, "")))
    monkeypatch.setattr("services.term_harvester.harvest_terms_for_episode", mock_harvest)
    monkeypatch.setattr("adk_config.adk_session_manager.update_glossary", AsyncMock())

    item = {
        "id": 101,
        "project_name": project_name,
        "episode_name": "S01E01",
        "attempts": 0,
        "options": {"enhance_glossary": True},
    }
    await process_translation_item(queue=MagicMock(), item=item, global_config={"new_terms_suggest_enabled": True})

    # Post-episode harvest LLM call must be skipped when in-band extraction ran
    mock_harvest.assert_not_awaited()
    # Single queued episode still flushes in-band terms immediately and invalidates cache once
    mock_client.caches.delete.assert_called_once_with(name="cachedContents/anime_old")
    reloaded = storage.load_project_metadata(project_name)
    assert reloaded["context_cache_name"] is None
    tanjiro = next((t for t in reloaded["glossary"]["terms"] if t["term"] == "Tanjiro"), None)
    assert tanjiro is not None
    # Greek Japanese-name accent normalization applied to staged in-band term
    assert tanjiro["translation"] == "Τάντζιρο"


@pytest.mark.asyncio
async def test_worker_defers_cache_invalidation_across_multi_episode_queue(tmp_path, monkeypatch):
    from services.worker.translation_item_worker import process_translation_item
    from utils.translation_queue import TranslationQueue

    project_name = "MultiEpQueueShow"
    _create_project_with_cache(project_name, cache_name="cachedContents/season_cache")

    queue = TranslationQueue(db_path=tmp_path / "queue.db")
    for ep in ("S01E01", "S01E02"):
        media_file = tmp_path / f"Show.{ep}.mkv"
        media_file.touch()
        storage.save_original_subtitle(
            project_name,
            ep,
            "1\n00:00:01,000 --> 00:00:02,000\nHello\n",
            filename=f"Show.{ep}.en.srt",
        )
        storage.save_episode(
            project_name,
            ep,
            [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": ""}],
            {"arr_media_path": str(media_file), "arr_source": True, "has_source_sub": True, "line_count": 1},
        )
        queue.enqueue(project_name, ep, options={"enhance_glossary": True})

    async def fake_translate(*args, **kwargs):
        ep_name = kwargs["episode_name"]
        ep_meta = storage.load_episode_metadata(project_name, ep_name) or {}
        ep_meta["translated"] = True
        storage.save_episode(
            project_name,
            ep_name,
            [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": "Γεια", "translations": {"el": "Γεια"}}],
            ep_meta,
        )
        return True

    harvest_calls = []

    async def fake_harvest(proj, ep, model_name=None):
        harvest_calls.append((proj, ep, model_name))
        if ep == "S01E01":
            return [{"term": "Gondor", "translation": "Γκόντορ", "type": "location"}]
        return []  # Episode 2 finds 0 new terms, but must still flush Episode 1's staged term

    mock_client = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("services.worker.translation_item_worker.translate_episode_atomic", fake_translate)
    monkeypatch.setattr("services.project_bootstrap.ensure_project_context", AsyncMock(return_value=({}, "")))
    monkeypatch.setattr("services.term_harvester.harvest_terms_for_episode", fake_harvest)
    monkeypatch.setattr("adk_config.adk_session_manager.update_glossary", AsyncMock())

    # Process Episode 1 while Episode 2 is still pending in the queue
    item1 = queue.claim_next()
    assert item1 is not None
    await process_translation_item(queue=queue, item=item1, global_config={})

    # Fallback harvest must NOT pass translation model_name override
    assert harvest_calls == [(project_name, "S01E01", None)]
    # Cache must remain intact after Episode 1
    mock_client.caches.delete.assert_not_called()
    mid_meta = storage.load_project_metadata(project_name)
    assert mid_meta["context_cache_name"] == "cachedContents/season_cache"
    assert not any(t["term"] == "Gondor" for t in mid_meta["glossary"]["terms"])

    # Process Episode 2 -> drains the project queue -> flushes staged terms and invalidates cache once
    item2 = queue.claim_next()
    assert item2 is not None
    await process_translation_item(queue=queue, item=item2, global_config={})

    assert harvest_calls == [(project_name, "S01E01", None), (project_name, "S01E02", None)]
    mock_client.caches.delete.assert_called_once_with(name="cachedContents/season_cache")
    final_meta = storage.load_project_metadata(project_name)
    assert final_meta["context_cache_name"] is None
    assert any(t["term"] == "Gondor" for t in final_meta["glossary"]["terms"])


@pytest.mark.asyncio
async def test_worker_flushes_staged_terms_when_batch_threshold_reached(tmp_path, monkeypatch):
    from services.worker.translation_item_worker import process_translation_item
    from utils.translation_queue import TranslationQueue

    project_name = "ThresholdFlushShow"
    _create_project_with_cache(project_name, cache_name="cachedContents/threshold_cache")

    queue = TranslationQueue(db_path=tmp_path / "threshold_queue.db")
    for ep in ("S01E01", "S01E02"):
        media_file = tmp_path / f"Show.{ep}.mkv"
        media_file.touch()
        storage.save_original_subtitle(
            project_name,
            ep,
            "1\n00:00:01,000 --> 00:00:02,000\nHello\n",
            filename=f"Show.{ep}.en.srt",
        )
        storage.save_episode(
            project_name,
            ep,
            [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": ""}],
            {"arr_media_path": str(media_file), "arr_source": True, "has_source_sub": True, "line_count": 1},
        )
        queue.enqueue(project_name, ep, options={"enhance_glossary": True})

    async def fake_translate(*args, **kwargs):
        ep_name = kwargs["episode_name"]
        ep_meta = storage.load_episode_metadata(project_name, ep_name) or {}
        ep_meta["translated"] = True
        storage.save_episode(
            project_name,
            ep_name,
            [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": "Γεια", "translations": {"el": "Γεια"}}],
            ep_meta,
        )
        return True

    mock_client = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("services.worker.translation_item_worker.translate_episode_atomic", fake_translate)
    monkeypatch.setattr("services.project_bootstrap.ensure_project_context", AsyncMock(return_value=({}, "")))
    monkeypatch.setattr(
        "services.term_harvester.harvest_terms_for_episode",
        AsyncMock(return_value=[
            {"term": "Rohan", "translation": "Ρόχαν", "type": "location"},
            {"term": "Isengard", "translation": "Άιζενγκαρντ", "type": "location"},
        ]),
    )
    monkeypatch.setattr("adk_config.adk_session_manager.update_glossary", AsyncMock())

    # Batch threshold = 2: Episode 1 stages 2 terms -> flushes immediately even while Episode 2 is pending
    item1 = queue.claim_next()
    await process_translation_item(
        queue=queue,
        item=item1,
        global_config={"glossary_stage_batch_threshold": 2},
    )

    mock_client.caches.delete.assert_called_once_with(name="cachedContents/threshold_cache")
    reloaded = storage.load_project_metadata(project_name)
    assert reloaded["context_cache_name"] is None
    terms = {t["term"] for t in reloaded["glossary"]["terms"]}
    assert {"Rohan", "Isengard"}.issubset(terms)


def test_compute_fingerprint_canonicalizes_provenance_keys_for_standalone_projects():
    project_name = "StandaloneFingerprintParityShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {
                "terms": [
                    {"term": "Hero", "translation": "Ήρωας", "type": "character", "description": "Lead"},
                    {"term": "Sword", "translation": "Σπαθί", "type": "item"},
                ]
            },
            "context_guide": "Standalone show context guide.",
        },
    )

    raw_meta = storage.load_project_metadata(project_name)
    resolved_meta = storage.load_resolved_project_metadata(project_name)

    # Resolved metadata injects inherited=False on standalone terms while raw does not.
    assert "inherited" not in raw_meta["glossary"]["terms"][0]
    assert resolved_meta["glossary"]["terms"][0]["inherited"] is False

    fp_raw = compute_fingerprint(
        raw_meta["glossary"],
        raw_meta["context_guide"],
        model_name="gemini-2.5-flash",
        target_language="Greek",
        structured=True,
        japanese_work=False,
        system_instruction="SYS",
    )
    fp_resolved = compute_fingerprint(
        resolved_meta["glossary"],
        resolved_meta["context_guide"],
        model_name="gemini-2.5-flash",
        target_language="Greek",
        structured=True,
        japanese_work=False,
        system_instruction="SYS",
    )
    assert fp_raw == fp_resolved

    # Stripping all five resolution-only provenance keys preserves hash parity without mutating input dicts.
    annotated_term = {
        "term": "Hero",
        "translation": "Ήρωας",
        "type": "character",
        "description": "Lead",
        "inherited": False,
        "is_override": True,
        "upstream_modified": True,
        "inherited_from": "ParentUniverse",
        "parent_term": {"term": "Hero", "translation": "Παλιός"},
    }
    annotated_glossary = {
        "terms": [
            annotated_term,
            {"term": "Sword", "translation": "Σπαθί", "type": "item", "inherited": True, "inherited_from": "ParentUniverse"},
        ]
    }
    fp_annotated = compute_fingerprint(
        annotated_glossary,
        raw_meta["context_guide"],
        model_name="gemini-2.5-flash",
        target_language="Greek",
        structured=True,
        japanese_work=False,
        system_instruction="SYS",
    )
    assert fp_annotated == fp_raw
    # Input dict must not be mutated.
    assert annotated_term["inherited_from"] == "ParentUniverse"
    assert "parent_term" in annotated_term

    # Semantic changes still alter the fingerprint.
    changed_glossary = {
        "terms": [
            {"term": "Hero", "translation": "Πρωταγωνιστής", "type": "character", "description": "Lead"},
            {"term": "Sword", "translation": "Σπαθί", "type": "item"},
        ]
    }
    fp_changed = compute_fingerprint(
        changed_glossary,
        raw_meta["context_guide"],
        model_name="gemini-2.5-flash",
        target_language="Greek",
        structured=True,
        japanese_work=False,
        system_instruction="SYS",
    )
    assert fp_changed != fp_raw

