"""
Tests for project metadata cache persistence, invalidation, singleton client,
extended fingerprinting, and translator instruction resolution.
"""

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
    invalidate_cache,
    invalidate_project_cache,
    persist_cache_metadata,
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
