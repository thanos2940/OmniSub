"""Tests for local pre-flight cache gates, process-level unsupported-model refusal set,
per-slot metadata merge under concurrency, and targeted single-slot invalidation."""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from adk_agents.translator_agent import build_translator_instruction
from utils import storage
from utils.cache_manager import (
    DEFAULT_MAX_CACHE_SLOTS,
    DEFAULT_MIN_CACHE_TOKENS,
    PRO_MIN_CACHE_TOKENS,
    _make_slot_key,
    clear_unsupported_cache_models,
    extract_and_clear_cache_metadata,
    get_min_cache_tokens,
    get_or_create_cache,
    get_or_create_cache_async,
    invalidate_cache_slot,
    is_model_cache_supported,
    persist_cache_metadata,
    persist_cache_metadata_async,
)
from utils.token_helper import estimate_tokens


@pytest.fixture(autouse=True)
def _reset_unsupported_models():
    clear_unsupported_cache_models()
    yield
    clear_unsupported_cache_models()


def _make_fake_cache(name: str):
    return SimpleNamespace(
        name=name,
        expire_time=datetime.now(timezone.utc) + timedelta(hours=1),
    )


def _make_project_meta(show_name: str, target_language: str = "English") -> dict:
    return {
        "show_name": show_name,
        "target_language": target_language,
        "glossary": {"terms": []},
        "context_guide": "",
    }


# ============================================================================
# 1. Pre-flight token-floor & model-eligibility gates (sync & async)
# ============================================================================


@pytest.mark.parametrize(
    "model_name,instruction_builder",
    [
        (
            "gemini-2.5-flash",
            lambda: build_translator_instruction(
                target_language="English", glossary=None, context_guide="", structured=True
            ),
        ),
        ("gemma-3-27b-it", lambda: "Large instruction. " * 400),
        ("local/llama3", lambda: "Large instruction. " * 400),
        ("ollama/qwen2.5", lambda: "Large instruction. " * 400),
        ("gpt-4o-mini", lambda: "Large instruction. " * 400),
    ],
)
def test_preflight_gate_sync_skips_rpc_and_rate_limiter(monkeypatch, model_name, instruction_builder):
    instruction = instruction_builder()
    if model_name == "gemini-2.5-flash":
        assert estimate_tokens(instruction) == 603

    mock_client = MagicMock()
    mock_limiter = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)

    meta = _make_project_meta("PreflightSyncShow", "English")
    cache_name, updated = get_or_create_cache(
        meta,
        model_name,
        instruction,
        target_language="English",
        structured=True,
    )

    assert cache_name is None
    assert updated is meta
    assert mock_client.caches.create.call_count == 0
    assert mock_limiter.acquire_sync.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_name,instruction_builder",
    [
        (
            "gemini-2.5-flash",
            lambda: build_translator_instruction(
                target_language="English", glossary=None, context_guide="", structured=True
            ),
        ),
        ("gemma-3-27b-it", lambda: "Large instruction. " * 400),
        ("local/llama3", lambda: "Large instruction. " * 400),
        ("ollama/qwen2.5", lambda: "Large instruction. " * 400),
    ],
)
async def test_preflight_gate_async_skips_rpc_and_rate_limiter(monkeypatch, model_name, instruction_builder):
    instruction = instruction_builder()
    mock_client = MagicMock()
    mock_limiter = MagicMock()
    mock_limiter.acquire = AsyncMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)

    meta = _make_project_meta("PreflightAsyncShow", "English")
    cache_name, updated = await get_or_create_cache_async(
        meta,
        model_name,
        instruction,
        target_language="English",
        structured=True,
    )

    assert cache_name is None
    assert updated is meta
    assert mock_client.caches.create.call_count == 0
    assert mock_limiter.acquire.await_count == 0


def test_model_aware_token_thresholds_and_min_tokens_override(monkeypatch):
    assert get_min_cache_tokens("gemini-2.5-flash") == DEFAULT_MIN_CACHE_TOKENS
    assert get_min_cache_tokens("gemini-flash-lite-latest") == DEFAULT_MIN_CACHE_TOKENS
    assert get_min_cache_tokens("gemini-2.5-pro") == PRO_MIN_CACHE_TOKENS
    assert get_min_cache_tokens("models/gemini-pro-latest") == PRO_MIN_CACHE_TOKENS

    # ~1200 estimated tokens: above Flash floor (900), below Pro floor (1800)
    medium_instruction = "x" * 4800
    assert DEFAULT_MIN_CACHE_TOKENS <= estimate_tokens(medium_instruction) < PRO_MIN_CACHE_TOKENS

    mock_client = MagicMock()
    mock_client.caches.create.return_value = _make_fake_cache("cachedContents/med")
    mock_limiter = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)

    # Blocked on Pro
    meta_pro = _make_project_meta("ProThresholdShow", "English")
    pro_name, _ = get_or_create_cache(
        meta_pro, "gemini-2.5-pro", medium_instruction, target_language="English", structured=True
    )
    assert pro_name is None
    assert mock_client.caches.create.call_count == 0

    # Allowed on Flash
    meta_flash = _make_project_meta("FlashThresholdShow", "English")
    flash_name, _ = get_or_create_cache(
        meta_flash, "gemini-2.5-flash", medium_instruction, target_language="English", structured=True
    )
    assert flash_name == "cachedContents/med"
    assert mock_client.caches.create.call_count == 1

    # Explicit min_tokens=0 allows short synthetic instructions on Gemini models
    meta_override = _make_project_meta("OverrideThresholdShow", "English")
    override_name, _ = get_or_create_cache(
        meta_override, "gemini-2.5-pro", "short", target_language="English", structured=True, min_tokens=0
    )
    assert override_name == "cachedContents/med"
    assert mock_client.caches.create.call_count == 2


@pytest.mark.parametrize(
    "language,compact_instruction",
    [
        # 2,400 chars (< 3,600): uniform len//4 = 600 (< 900), script-aware = 1,000 (>= 900)
        ("Greek", ("Translate to Greek: " * 40) + ("Μετάφραση υποτίτλων " * 80)),
        # 2,000 chars (< 3,600): uniform len//4 = 500 (< 900), script-aware >= 1,000 (>= 900)
        ("Japanese", ("Translate to Japanese: " * 20) + ("字幕翻訳ガイドライン用語集。" * 110)),
    ],
)
def test_preflight_gate_allows_compact_non_ascii_instruction_below_3600_chars_on_flash(
    monkeypatch, language, compact_instruction
):
    assert len(compact_instruction) < 3600
    assert len(compact_instruction) // 4 < DEFAULT_MIN_CACHE_TOKENS
    assert estimate_tokens(compact_instruction) >= DEFAULT_MIN_CACHE_TOKENS

    mock_client = MagicMock()
    mock_client.caches.create.return_value = _make_fake_cache(f"cachedContents/{language.lower()}")
    mock_limiter = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)

    meta = _make_project_meta(f"Compact{language}Show", language)
    cache_name, _ = get_or_create_cache(
        meta,
        "gemini-2.5-flash",
        compact_instruction,
        target_language=language,
        structured=True,
    )

    assert cache_name == f"cachedContents/{language.lower()}"
    assert mock_client.caches.create.call_count == 1
    assert mock_limiter.acquire_sync.call_count == 1


# ============================================================================
# 2. Glossary edit invalidation & process-level unsupported-model refusal set
# ============================================================================


@pytest.mark.asyncio
async def test_glossary_edit_clear_metadata_does_not_retrigger_rpcs_for_small_or_unsupported(monkeypatch):
    mock_client = MagicMock()
    mock_limiter = MagicMock()
    mock_limiter.acquire = AsyncMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)

    small_en_instruction = build_translator_instruction(
        target_language="English", glossary=None, context_guide="", structured=True
    )
    large_instruction = "Large instruction. " * 400

    meta = _make_project_meta("GlossaryEditNoRpcShow", "English")
    # Simulate glossary edit clearing metadata
    meta["glossary"]["terms"].append({"term": "Hero", "translation": "Hero"})
    extract_and_clear_cache_metadata(meta)

    for model_name, instr in (
        ("gemini-2.5-flash", small_en_instruction),
        ("gemma-3-27b-it", large_instruction),
        ("local/llama3", large_instruction),
    ):
        name, _ = await get_or_create_cache_async(
            meta, model_name, instr, target_language="English", structured=True
        )
        assert name is None

    assert mock_client.caches.create.call_count == 0
    assert mock_limiter.acquire.await_count == 0


@pytest.mark.asyncio
async def test_api_model_unsupported_error_persists_across_extract_and_clear_cache_metadata(monkeypatch):
    large_instruction = "Large instruction. " * 400
    model_name = "gemini-experimental-nocache"
    assert is_model_cache_supported(model_name) is True

    mock_client = MagicMock()
    mock_client.caches.create.side_effect = RuntimeError(
        "400 INVALID_ARGUMENT: Context caching is not supported for this model"
    )
    mock_limiter = MagicMock()
    mock_limiter.acquire = AsyncMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)

    meta = _make_project_meta("ApiRefusalShow", "Greek")

    # First call hits API, receives model-unsupported error, records model in process refusal set
    c1, meta = await get_or_create_cache_async(
        meta, model_name, large_instruction, target_language="Greek", structured=True
    )
    assert c1 is None
    assert mock_client.caches.create.call_count == 1
    assert is_model_cache_supported(model_name) is False

    # Glossary edit wipes per-project slot metadata
    meta["glossary"]["terms"].append({"term": "Sword", "translation": "Σπαθί"})
    extract_and_clear_cache_metadata(meta)
    assert meta["context_cache_slots"] == {}

    # Second call after glossary edit must still make ZERO RPCs and ZERO rate-limiter acquisitions
    c2, meta = await get_or_create_cache_async(
        meta, model_name, large_instruction, target_language="Greek", structured=True
    )
    assert c2 is None
    assert mock_client.caches.create.call_count == 1
    assert mock_limiter.acquire.await_count == 1


@pytest.mark.asyncio
async def test_token_too_small_api_error_does_not_blacklist_gemini_model(monkeypatch):
    large_instruction = "Large instruction. " * 400
    model_name = "gemini-2.5-flash"

    mock_client = MagicMock()
    mock_client.caches.create.side_effect = RuntimeError(
        "400 INVALID_ARGUMENT: Cached content is too small (min_total_token_count=1024)"
    )
    mock_limiter = MagicMock()
    mock_limiter.acquire = AsyncMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)

    meta = _make_project_meta("TokenErrorNotBlacklistShow", "Greek")
    c1, meta = await get_or_create_cache_async(
        meta, model_name, large_instruction, target_language="Greek", structured=True
    )
    assert c1 is None
    assert is_model_cache_supported(model_name) is True

    # After glossary grows, model is still eligible and succeeds
    meta["glossary"]["terms"].append({"term": "Kingdom", "translation": "Βασίλειο"})
    extract_and_clear_cache_metadata(meta)
    mock_client.caches.create.side_effect = None
    mock_client.caches.create.return_value = _make_fake_cache("cachedContents/now_large_enough")

    c2, _ = await get_or_create_cache_async(
        meta, model_name, large_instruction, target_language="Greek", structured=True
    )
    assert c2 == "cachedContents/now_large_enough"


# ============================================================================
# 3. Concurrent per-slot merge & LRU bounds in persist_cache_metadata
# ============================================================================


@pytest.mark.asyncio
async def test_concurrent_get_or_create_cache_async_preserves_both_language_slots(monkeypatch):
    project_name = "ConcurrentMultiLangShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Spanish",
            "glossary": {"terms": [{"term": "Hero", "translation": "Héroe"}]},
            "context_guide": "Shared drama guide.",
        },
    )

    def slow_create(model, config):
        # Sleep briefly so Spanish and French creations overlap in flight
        time.sleep(0.05)
        if "Spanish" in config.system_instruction:
            return _make_fake_cache("cachedContents/es-handle")
        return _make_fake_cache("cachedContents/fr-handle")

    mock_client = MagicMock()
    mock_client.caches.create.side_effect = slow_create
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    class _NoopLimiter:
        async def acquire(self):
            return None

    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: _NoopLimiter())

    meta_es = storage.load_project_metadata(project_name)
    meta_fr = storage.load_project_metadata(project_name)
    instr_es = "Spanish system instruction. " * 200
    instr_fr = "French system instruction. " * 200

    (name_es, _), (name_fr, _) = await asyncio.gather(
        get_or_create_cache_async(
            meta_es,
            "gemini-2.5-flash",
            instr_es,
            target_language="Spanish",
            structured=True,
            project_name=project_name,
        ),
        get_or_create_cache_async(
            meta_fr,
            "gemini-2.5-flash",
            instr_fr,
            target_language="French",
            structured=True,
            project_name=project_name,
        ),
    )

    assert name_es == "cachedContents/es-handle"
    assert name_fr == "cachedContents/fr-handle"

    reloaded = storage.load_project_metadata(project_name)
    slots = reloaded["context_cache_slots"]
    es_key = _make_slot_key("gemini-2.5-flash", "Spanish", True)
    fr_key = _make_slot_key("gemini-2.5-flash", "French", True)
    assert es_key in slots and slots[es_key]["name"] == "cachedContents/es-handle"
    assert fr_key in slots and slots[fr_key]["name"] == "cachedContents/fr-handle"


def test_concurrent_persist_cache_metadata_preserves_sibling_slots_and_enforces_lru():
    project_name = "ConcurrentPersistSlotsShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Spanish",
            "glossary": {"terms": []},
            "context_guide": "Guide.",
        },
    )

    now = datetime.now(timezone.utc)
    es_key = _make_slot_key("gemini-2.5-flash", "Spanish", True)
    fr_key = _make_slot_key("gemini-2.5-flash", "French", True)

    meta_es = {
        "context_cache_name": "cachedContents/es",
        "context_cache_fingerprint": "fp-es",
        "context_cache_expiry": (now + timedelta(hours=1)).isoformat(),
        "context_cache_slots": {
            es_key: {
                "name": "cachedContents/es",
                "fingerprint": "fp-es",
                "expiry": (now + timedelta(hours=1)).isoformat(),
                "last_used": now.isoformat(),
                "failed_fingerprint": None,
                "retry_after": None,
                "non_retryable": False,
                "last_error": None,
            }
        },
    }
    meta_fr = {
        "context_cache_name": "cachedContents/fr",
        "context_cache_fingerprint": "fp-fr",
        "context_cache_expiry": (now + timedelta(hours=1)).isoformat(),
        "context_cache_slots": {
            fr_key: {
                "name": "cachedContents/fr",
                "fingerprint": "fp-fr",
                "expiry": (now + timedelta(hours=1)).isoformat(),
                "last_used": (now + timedelta(seconds=1)).isoformat(),
                "failed_fingerprint": None,
                "retry_after": None,
                "non_retryable": False,
                "last_error": None,
            }
        },
    }

    # Concurrent persist_cache_metadata calls without slot_key still merge per slot
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(persist_cache_metadata, project_name, meta_es)
        f2 = pool.submit(persist_cache_metadata, project_name, meta_fr)
        f1.result()
        f2.result()

    reloaded = storage.load_project_metadata(project_name)
    assert set(reloaded["context_cache_slots"].keys()) == {es_key, fr_key}

    # Exceeding DEFAULT_MAX_CACHE_SLOTS evicts the oldest slots via LRU
    for idx in range(DEFAULT_MAX_CACHE_SLOTS + 2):
        lang = f"Lang{idx}"
        key = _make_slot_key("gemini-2.5-flash", lang, True)
        ts = (now + timedelta(seconds=10 + idx)).isoformat()
        persist_cache_metadata(
            project_name,
            {
                "context_cache_name": f"cachedContents/lang-{idx}",
                "context_cache_fingerprint": f"fp-{idx}",
                "context_cache_expiry": (now + timedelta(hours=1)).isoformat(),
                "context_cache_slots": {
                    key: {
                        "name": f"cachedContents/lang-{idx}",
                        "fingerprint": f"fp-{idx}",
                        "expiry": (now + timedelta(hours=1)).isoformat(),
                        "last_used": ts,
                        "failed_fingerprint": None,
                        "retry_after": None,
                        "non_retryable": False,
                        "last_error": None,
                    }
                },
            },
            slot_key=key,
        )

    bounded = storage.load_project_metadata(project_name)
    assert len(bounded["context_cache_slots"]) == DEFAULT_MAX_CACHE_SLOTS
    # Most recent slot must be retained
    newest_key = _make_slot_key("gemini-2.5-flash", f"Lang{DEFAULT_MAX_CACHE_SLOTS + 1}", True)
    assert newest_key in bounded["context_cache_slots"]


# ============================================================================
# 4. Explicit single-slot invalidation preserves sibling slots on disk
# ============================================================================


@pytest.mark.asyncio
async def test_invalidate_cache_slot_clears_only_targeted_slot_and_preserves_sibling_on_disk():
    project_name = "SingleSlotInvalidationShow"
    now = datetime.now(timezone.utc)
    es_key = _make_slot_key("gemini-2.5-flash", "Spanish", True)
    fr_key = _make_slot_key("gemini-2.5-flash", "French", True)

    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Spanish",
            "glossary": {"terms": []},
            "context_guide": "Guide.",
            "context_cache_name": "cachedContents/fr-healthy",
            "context_cache_fingerprint": "fp-fr",
            "context_cache_expiry": (now + timedelta(hours=1)).isoformat(),
            "context_cache_slots": {
                es_key: {
                    "name": "cachedContents/es-stale",
                    "fingerprint": "fp-es",
                    "expiry": (now + timedelta(hours=1)).isoformat(),
                    "last_used": now.isoformat(),
                    "failed_fingerprint": None,
                    "retry_after": None,
                    "non_retryable": False,
                    "last_error": None,
                },
                fr_key: {
                    "name": "cachedContents/fr-healthy",
                    "fingerprint": "fp-fr",
                    "expiry": (now + timedelta(hours=1)).isoformat(),
                    "last_used": (now + timedelta(seconds=5)).isoformat(),
                    "failed_fingerprint": None,
                    "retry_after": None,
                    "non_retryable": False,
                    "last_error": None,
                },
            },
        },
    )

    # Simulate Spanish worker holding a stale in-memory snapshot without French
    stale_es_snapshot = {
        "show_name": project_name,
        "target_language": "Spanish",
        "context_cache_name": "cachedContents/es-stale",
        "context_cache_fingerprint": "fp-es",
        "context_cache_expiry": (now + timedelta(hours=1)).isoformat(),
        "context_cache_slots": {
            es_key: {
                "name": "cachedContents/es-stale",
                "fingerprint": "fp-es",
                "expiry": (now + timedelta(hours=1)).isoformat(),
                "last_used": now.isoformat(),
                "failed_fingerprint": None,
                "retry_after": None,
                "non_retryable": False,
                "last_error": None,
            }
        },
    }

    invalidate_cache_slot(
        stale_es_snapshot,
        "gemini-2.5-flash",
        target_language="Spanish",
        structured=True,
        stale_cache_name="cachedContents/es-stale",
    )
    await persist_cache_metadata_async(project_name, stale_es_snapshot, slot_key=es_key)

    reloaded = storage.load_project_metadata(project_name)
    slots = reloaded["context_cache_slots"]
    assert slots[es_key]["name"] is None
    assert slots[es_key]["expiry"] is None
    assert slots[fr_key]["name"] == "cachedContents/fr-healthy"
    assert slots[fr_key]["expiry"] is not None
    # Healthy French legacy pointer on disk must not be clobbered by Spanish invalidation
    assert reloaded["context_cache_name"] == "cachedContents/fr-healthy"


# ============================================================================
# 5. Remote deletion of LRU-evicted and overwritten caches after lock release
# ============================================================================


def _make_slot_entry(name: str, fp: str, now: datetime, offset_seconds: int = 0) -> dict:
    return {
        "name": name,
        "fingerprint": fp,
        "expiry": (now + timedelta(hours=1)).isoformat(),
        "last_used": (now + timedelta(seconds=offset_seconds)).isoformat(),
        "failed_fingerprint": None,
        "retry_after": None,
        "non_retryable": False,
        "last_error": None,
    }


def test_persist_cache_metadata_deletes_evicted_and_overwritten_caches_after_releasing_lock(monkeypatch):
    import threading
    from utils import cache_manager

    project_name = "PersistSyncOrphanDeleteShow"
    now = datetime.now(timezone.utc)
    key_es = _make_slot_key("gemini-2.5-flash", "Spanish", True)
    key_fr = _make_slot_key("gemini-2.5-flash", "French", True)
    key_de = _make_slot_key("gemini-2.5-flash", "German", True)

    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Spanish",
            "glossary": {"terms": []},
            "context_guide": "Guide.",
            "context_cache_name": "cachedContents/de-keep",
            "context_cache_fingerprint": "fp-de",
            "context_cache_expiry": (now + timedelta(hours=1)).isoformat(),
            "context_cache_slots": {
                key_es: _make_slot_entry("cachedContents/es-old", "fp-es-old", now, offset_seconds=1),
                key_fr: _make_slot_entry("cachedContents/fr-lru", "fp-fr", now, offset_seconds=2),
                key_de: _make_slot_entry("cachedContents/de-keep", "fp-de", now, offset_seconds=10),
            },
        },
    )

    deleted = []
    lock_free_during_delete = []

    def fake_delete(name: str):
        deleted.append(name)
        # Check from another thread that storage.get_project_lock is NOT held.
        acquired_in_other_thread = []

        def probe():
            lock = storage.get_project_lock(project_name)
            got = lock.acquire(timeout=0.05)
            if got:
                lock.release()
            acquired_in_other_thread.append(got)

        t = threading.Thread(target=probe)
        t.start()
        t.join(timeout=1.0)
        lock_free_during_delete.append(bool(acquired_in_other_thread and acquired_in_other_thread[0]))
        if name == "cachedContents/fr-lru":
            raise RuntimeError("429 RESOURCE_EXHAUSTED: rate limited")

    monkeypatch.setattr(cache_manager, "_delete_remote_cache", fake_delete)

    # Overwrite key_es (es-old -> es-new) and enforce max_slots=2 so key_fr (fr-lru) is evicted.
    merged = persist_cache_metadata(
        project_name,
        {
            "context_cache_name": "cachedContents/es-new",
            "context_cache_fingerprint": "fp-es-new",
            "context_cache_expiry": (now + timedelta(hours=1)).isoformat(),
            "context_cache_slots": {
                key_es: _make_slot_entry("cachedContents/es-new", "fp-es-new", now, offset_seconds=20),
            },
        },
        slot_key=key_es,
        max_slots=2,
    )

    assert merged is not None
    assert set(merged["context_cache_slots"].keys()) == {key_es, key_de}
    assert merged["context_cache_slots"][key_es]["name"] == "cachedContents/es-new"
    assert set(deleted) == {"cachedContents/es-old", "cachedContents/fr-lru"}
    assert all(lock_free_during_delete), "storage.get_project_lock was held during _delete_remote_cache"


def test_persist_cache_metadata_does_not_delete_name_still_referenced_by_surviving_slot(monkeypatch):
    from utils import cache_manager

    project_name = "PersistSkipSurvivingNameShow"
    now = datetime.now(timezone.utc)
    key_es = _make_slot_key("gemini-2.5-flash", "Spanish", True)
    key_fr = _make_slot_key("gemini-2.5-flash", "French", True)

    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Spanish",
            "glossary": {"terms": []},
            "context_guide": "Guide.",
            "context_cache_name": "cachedContents/shared-handle",
            "context_cache_slots": {
                key_es: _make_slot_entry("cachedContents/shared-handle", "fp-1", now, offset_seconds=1),
                key_fr: _make_slot_entry("cachedContents/shared-handle", "fp-2", now, offset_seconds=5),
            },
        },
    )

    deleted = []
    monkeypatch.setattr(cache_manager, "_delete_remote_cache", lambda name: deleted.append(name))

    persist_cache_metadata(
        project_name,
        {
            "context_cache_name": "cachedContents/es-new",
            "context_cache_slots": {
                key_es: _make_slot_entry("cachedContents/es-new", "fp-es-new", now, offset_seconds=10),
            },
        },
        slot_key=key_es,
        max_slots=2,
    )

    assert deleted == []


@pytest.mark.asyncio
async def test_persist_cache_metadata_async_deletes_evicted_and_overwritten_caches_after_releasing_lock(monkeypatch):
    import threading
    from utils import cache_manager

    project_name = "PersistAsyncOrphanDeleteShow"
    now = datetime.now(timezone.utc)
    key_es = _make_slot_key("gemini-2.5-flash", "Spanish", True)
    key_fr = _make_slot_key("gemini-2.5-flash", "French", True)
    key_de = _make_slot_key("gemini-2.5-flash", "German", True)

    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Spanish",
            "glossary": {"terms": []},
            "context_guide": "Guide.",
            "context_cache_name": "cachedContents/de-keep",
            "context_cache_fingerprint": "fp-de",
            "context_cache_expiry": (now + timedelta(hours=1)).isoformat(),
            "context_cache_slots": {
                key_es: _make_slot_entry("cachedContents/es-old", "fp-es-old", now, offset_seconds=1),
                key_fr: _make_slot_entry("cachedContents/fr-lru", "fp-fr", now, offset_seconds=2),
                key_de: _make_slot_entry("cachedContents/de-keep", "fp-de", now, offset_seconds=10),
            },
        },
    )

    deleted = []
    lock_free_during_delete = []

    def fake_delete(name: str):
        deleted.append(name)
        acquired_in_other_thread = []

        def probe():
            lock = storage.get_project_lock(project_name)
            got = lock.acquire(timeout=0.05)
            if got:
                lock.release()
            acquired_in_other_thread.append(got)

        t = threading.Thread(target=probe)
        t.start()
        t.join(timeout=1.0)
        lock_free_during_delete.append(bool(acquired_in_other_thread and acquired_in_other_thread[0]))

    monkeypatch.setattr(cache_manager, "_delete_remote_cache", fake_delete)

    merged = await persist_cache_metadata_async(
        project_name,
        {
            "context_cache_name": "cachedContents/es-new",
            "context_cache_fingerprint": "fp-es-new",
            "context_cache_expiry": (now + timedelta(hours=1)).isoformat(),
            "context_cache_slots": {
                key_es: _make_slot_entry("cachedContents/es-new", "fp-es-new", now, offset_seconds=20),
            },
        },
        slot_key=key_es,
        max_slots=2,
    )
    await cache_manager.drain_background_cache_deletes(timeout=2.0)

    assert merged is not None
    assert set(merged["context_cache_slots"].keys()) == {key_es, key_de}
    assert set(deleted) == {"cachedContents/es-old", "cachedContents/fr-lru"}
    assert all(lock_free_during_delete), "storage.get_project_lock was held during async _delete_remote_cache"


# ============================================================================
# 6. Unversioned -latest alias deferral, lockout recovery, and version-scoped refusals
# ============================================================================


@pytest.mark.asyncio
async def test_cold_start_unresolved_alias_defers_cache_create_without_lockout(monkeypatch):
    """Cold start with unresolved -latest alias skips caches.create without latching refusal or non_retryable."""
    from utils.cache_manager import (
        _unsupported_cache_models,
        clear_model_alias_cache,
        record_model_alias_version,
    )

    clear_model_alias_cache()
    try:
        alias = "gemini-flash-lite-latest"
        concrete = "gemini-2.5-flash-lite-preview-06-17"
        instruction = "Large instruction. " * 400

        mock_client = MagicMock()
        # Gemini Developer API returns -latest name and numeric version "001" -> unresolvable
        mock_client.models.get.return_value = SimpleNamespace(
            name="models/gemini-flash-lite-latest",
            version="001",
        )
        mock_client.caches.create.return_value = _make_fake_cache("cachedContents/after-resolve")
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()
        monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
        monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)

        meta = _make_project_meta("ColdStartAliasShow", "Greek")
        c1, meta = await get_or_create_cache_async(
            meta, alias, instruction, target_language="Greek", structured=True
        )
        assert c1 is None
        assert mock_client.caches.create.call_count == 0
        assert alias not in _unsupported_cache_models
        assert is_model_cache_supported(alias) is True
        slot_key = _make_slot_key(alias, "Greek", True)
        assert slot_key not in meta.get("context_cache_slots", {})

        # After first uncached generation records resp.model_version, next call creates cache on concrete version
        record_model_alias_version(alias, concrete)
        c2, meta = await get_or_create_cache_async(
            meta, alias, instruction, target_language="Greek", structured=True
        )
        assert c2 == "cachedContents/after-resolve"
        assert mock_client.caches.create.call_count == 1
        assert mock_client.caches.create.call_args.kwargs["model"] == concrete
    finally:
        clear_model_alias_cache()


@pytest.mark.asyncio
async def test_record_model_alias_version_clears_alias_refusal_and_warnings(monkeypatch):
    """record_model_alias_version clears process-level alias refusal and warnings so caching resumes."""
    from utils.cache_manager import (
        _emitted_disablement_warnings,
        _log_cache_disablement_warning,
        _unsupported_cache_models,
        clear_model_alias_cache,
        mark_model_cache_unsupported,
        record_model_alias_version,
    )

    clear_model_alias_cache()
    try:
        alias = "gemini-flash-lite-latest"
        concrete = "gemini-2.5-flash-lite-preview-06-17"
        instruction = "Large instruction. " * 400

        # Simulate prior process-level refusal and disablement warning on the raw alias
        mark_model_cache_unsupported(alias)
        _log_cache_disablement_warning(
            alias, _make_slot_key(alias, "Greek", True), "fp-old", "not supported", model_unsupported=True
        )
        assert is_model_cache_supported(alias) is False
        assert alias in _unsupported_cache_models
        assert any(entry[0] == alias for entry in _emitted_disablement_warnings)

        # Recording concrete model version clears the alias lockout and warnings
        record_model_alias_version(alias, concrete)
        assert alias not in _unsupported_cache_models
        assert not any(entry[0] == alias for entry in _emitted_disablement_warnings)
        assert is_model_cache_supported(alias) is True

        mock_client = MagicMock()
        mock_client.caches.create.return_value = _make_fake_cache("cachedContents/recovered-alias")
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()
        monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
        monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)

        meta = _make_project_meta("AliasRefusalRecoveryShow", "Greek")
        cache_name, _ = await get_or_create_cache_async(
            meta, alias, instruction, target_language="Greek", structured=True
        )
        assert cache_name == "cachedContents/recovered-alias"
        assert mock_client.caches.create.call_count == 1
        assert mock_client.caches.create.call_args.kwargs["model"] == concrete
    finally:
        clear_model_alias_cache()


@pytest.mark.asyncio
async def test_legacy_non_retryable_slot_recovers_after_alias_resolves(monkeypatch):
    """A pre-existing project.json slot with non_retryable=True and no failed_model recovers once alias resolves."""
    from utils.cache_manager import (
        clear_model_alias_cache,
        compute_fingerprint,
        record_model_alias_version,
    )

    clear_model_alias_cache()
    try:
        alias = "gemini-flash-lite-latest"
        concrete = "gemini-2.5-flash-lite-preview-06-17"
        instruction = "Large instruction. " * 400
        meta = _make_project_meta("LegacyLockedProjectShow", "Greek")
        fp = compute_fingerprint(
            meta["glossary"],
            meta["context_guide"],
            model_name=alias,
            target_language="Greek",
            structured=True,
            japanese_work=False,
            system_instruction=instruction,
        )
        slot_key = _make_slot_key(alias, "Greek", True)
        now = datetime.now(timezone.utc)
        # Legacy slot persisted before failed_model existed, with 24h retry_after in the future
        meta["context_cache_slots"] = {
            slot_key: {
                "name": None,
                "fingerprint": fp,
                "expiry": None,
                "last_used": now.isoformat(),
                "failed_fingerprint": fp,
                "retry_after": (now + timedelta(hours=24)).isoformat(),
                "non_retryable": True,
                "last_error": "400 INVALID_ARGUMENT: model not supported",
            }
        }

        mock_client = MagicMock()
        mock_client.caches.create.return_value = _make_fake_cache("cachedContents/legacy-recovered")
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()
        monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
        monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)

        # Before alias resolution, legacy lockout still skips without hitting API
        c_before, _ = await get_or_create_cache_async(
            meta, alias, instruction, target_language="Greek", structured=True
        )
        assert c_before is None
        assert mock_client.caches.create.call_count == 0

        # Once generate_cached records resp.model_version, legacy slot recovers and creates cache
        record_model_alias_version(alias, concrete)
        c_after, updated = await get_or_create_cache_async(
            meta, alias, instruction, target_language="Greek", structured=True
        )
        assert c_after == "cachedContents/legacy-recovered"
        assert mock_client.caches.create.call_count == 1
        assert mock_client.caches.create.call_args.kwargs["model"] == concrete
        assert updated["context_cache_slots"][slot_key]["non_retryable"] is False
        assert updated["context_cache_slots"][slot_key]["failed_model"] is None
    finally:
        clear_model_alias_cache()


@pytest.mark.asyncio
async def test_resolved_concrete_model_unsupported_scoped_to_version_and_retries_on_newer_version(monkeypatch):
    """Unsupported error marks only the concrete version; resolving alias to a newer version retries."""
    from utils.cache_manager import (
        _unsupported_cache_models,
        clear_model_alias_cache,
        record_model_alias_version,
    )

    clear_model_alias_cache()
    try:
        alias = "gemini-flash-lite-latest"
        v1 = "gemini-2.5-flash-lite-preview-01-01"
        v2 = "gemini-2.5-flash-lite-preview-06-17"
        instruction = "Large instruction. " * 400

        mock_client = MagicMock()
        mock_client.caches.create.side_effect = RuntimeError(
            "400 INVALID_ARGUMENT: Context caching is not supported for this model"
        )
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()
        monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
        monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)

        record_model_alias_version(alias, v1)
        meta = _make_project_meta("VersionScopedRefusalShow", "Greek")

        # v1 genuinely rejects caching -> only v1 is added to _unsupported_cache_models
        c1, meta = await get_or_create_cache_async(
            meta, alias, instruction, target_language="Greek", structured=True
        )
        assert c1 is None
        assert mock_client.caches.create.call_count == 1
        assert v1 in _unsupported_cache_models
        assert alias not in _unsupported_cache_models
        assert is_model_cache_supported(v1) is False
        assert is_model_cache_supported(alias) is False
        slot_key = _make_slot_key(alias, "Greek", True)
        assert meta["context_cache_slots"][slot_key]["failed_model"] == v1
        assert meta["context_cache_slots"][slot_key]["non_retryable"] is True

        # While alias still points to v1, retries are skipped without hitting API
        c2, _ = await get_or_create_cache_async(
            meta, alias, instruction, target_language="Greek", structured=True
        )
        assert c2 is None
        assert mock_client.caches.create.call_count == 1

        # Alias moves to newer concrete version v2 -> v1 stays unsupported, alias retries and succeeds on v2
        record_model_alias_version(alias, v2)
        assert is_model_cache_supported(v1) is False
        assert is_model_cache_supported(v2) is True
        assert is_model_cache_supported(alias) is True

        mock_client.caches.create.side_effect = None
        mock_client.caches.create.return_value = _make_fake_cache("cachedContents/v2-ok")
        c3, updated = await get_or_create_cache_async(
            meta, alias, instruction, target_language="Greek", structured=True
        )
        assert c3 == "cachedContents/v2-ok"
        assert mock_client.caches.create.call_count == 2
        assert mock_client.caches.create.call_args.kwargs["model"] == v2
        assert updated["context_cache_slots"][slot_key]["resolved_model"] == v2
    finally:
        clear_model_alias_cache()


@pytest.mark.asyncio
async def test_resolved_alias_token_too_small_remains_non_retryable_for_same_version(monkeypatch):
    """token_too_small on a resolved alias stays non_retryable while mapped to the same concrete version."""
    from utils.cache_manager import (
        clear_model_alias_cache,
        record_model_alias_version,
    )

    clear_model_alias_cache()
    try:
        alias = "gemini-flash-lite-latest"
        v1 = "gemini-2.5-flash-lite-preview-06-17"
        instruction = "Large instruction. " * 400

        mock_client = MagicMock()
        mock_client.caches.create.side_effect = RuntimeError(
            "400 INVALID_ARGUMENT: Cached content is too small (min_total_token_count=1024)"
        )
        mock_limiter = MagicMock()
        mock_limiter.acquire = AsyncMock()
        monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
        monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: mock_limiter)

        record_model_alias_version(alias, v1)
        meta = _make_project_meta("ResolvedAliasTooSmallShow", "Greek")

        c1, meta = await get_or_create_cache_async(
            meta, alias, instruction, target_language="Greek", structured=True
        )
        assert c1 is None
        assert mock_client.caches.create.call_count == 1
        assert is_model_cache_supported(alias) is True
        assert is_model_cache_supported(v1) is True

        # Same resolved version and same fingerprint -> remains blocked by non_retryable slot
        c2, _ = await get_or_create_cache_async(
            meta, alias, instruction, target_language="Greek", structured=True
        )
        assert c2 is None
        assert mock_client.caches.create.call_count == 1
    finally:
        clear_model_alias_cache()


# ============================================================================
# 7. Refcounted active-batch cache pinning defers orphan deletion until unpin
# ============================================================================


def test_pinned_cache_is_not_deleted_on_eviction_or_overwrite_until_unpinned(monkeypatch):
    from utils import cache_manager

    cache_manager.clear_pinned_cache_names()
    try:
        project_name = "PinnedSyncOrphanShow"
        now = datetime.now(timezone.utc)
        key_es = _make_slot_key("gemini-2.5-flash", "Spanish", True)
        key_fr = _make_slot_key("gemini-2.5-flash", "French", True)
        key_it = _make_slot_key("gemini-2.5-flash", "Italian", True)
        key_de = _make_slot_key("gemini-2.5-flash", "German", True)

        storage.create_project(
            project_name,
            {
                "show_name": project_name,
                "target_language": "Spanish",
                "glossary": {"terms": []},
                "context_guide": "Guide.",
                "context_cache_name": "cachedContents/de-keep",
                "context_cache_slots": {
                    key_es: _make_slot_entry("cachedContents/es-pinned", "fp-es-old", now, offset_seconds=1),
                    key_fr: _make_slot_entry("cachedContents/fr-pinned-lru", "fp-fr", now, offset_seconds=2),
                    key_it: _make_slot_entry("cachedContents/it-unpinned-lru", "fp-it", now, offset_seconds=3),
                    key_de: _make_slot_entry("cachedContents/de-keep", "fp-de", now, offset_seconds=10),
                },
            },
        )

        deleted = []
        monkeypatch.setattr(cache_manager, "_delete_remote_cache", lambda name: deleted.append(name))

        with cache_manager.pin_cache_names(["cachedContents/es-pinned", "cachedContents/fr-pinned-lru"]):
            assert cache_manager.is_cache_pinned("cachedContents/es-pinned") is True
            assert cache_manager.is_cache_pinned("cachedContents/fr-pinned-lru") is True
            with cache_manager.pin_cache_names(["cachedContents/es-pinned"]):
                # Overwrite key_es and evict key_fr + key_it under max_slots=2.
                persist_cache_metadata(
                    project_name,
                    {
                        "context_cache_name": "cachedContents/es-new",
                        "context_cache_slots": {
                            key_es: _make_slot_entry("cachedContents/es-new", "fp-es-new", now, offset_seconds=20),
                        },
                    },
                    slot_key=key_es,
                    max_slots=2,
                )
                # Unpinned evicted handle is deleted immediately; pinned handles are NOT deleted yet.
                assert deleted == ["cachedContents/it-unpinned-lru"]

            # Inner pin released, outer pin still holds es-pinned (refcount=1) and fr-pinned-lru (refcount=1).
            assert cache_manager.is_cache_pinned("cachedContents/es-pinned") is True
            assert deleted == ["cachedContents/it-unpinned-lru"]

        # Outer pin exited -> refcount hit 0 -> deferred pinned orphans are now deleted.
        assert cache_manager.is_cache_pinned("cachedContents/es-pinned") is False
        assert cache_manager.is_cache_pinned("cachedContents/fr-pinned-lru") is False
        assert set(deleted) == {
            "cachedContents/it-unpinned-lru",
            "cachedContents/es-pinned",
            "cachedContents/fr-pinned-lru",
        }
    finally:
        cache_manager.clear_pinned_cache_names()


@pytest.mark.asyncio
async def test_pinned_cache_async_persist_defers_delete_until_unpin(monkeypatch):
    from utils import cache_manager

    cache_manager.clear_pinned_cache_names()
    try:
        project_name = "PinnedAsyncOrphanShow"
        now = datetime.now(timezone.utc)
        key_es = _make_slot_key("gemini-2.5-flash", "Spanish", True)
        key_de = _make_slot_key("gemini-2.5-flash", "German", True)

        storage.create_project(
            project_name,
            {
                "show_name": project_name,
                "target_language": "Spanish",
                "glossary": {"terms": []},
                "context_guide": "Guide.",
                "context_cache_name": "cachedContents/es-pinned-async",
                "context_cache_slots": {
                    key_es: _make_slot_entry("cachedContents/es-pinned-async", "fp-es-old", now, offset_seconds=1),
                    key_de: _make_slot_entry("cachedContents/de-keep", "fp-de", now, offset_seconds=10),
                },
            },
        )

        deleted = []
        monkeypatch.setattr(cache_manager, "_delete_remote_cache", lambda name: deleted.append(name))

        with cache_manager.pin_cache_names(["cachedContents/es-pinned-async"]):
            await persist_cache_metadata_async(
                project_name,
                {
                    "context_cache_name": "cachedContents/es-new-async",
                    "context_cache_slots": {
                        key_es: _make_slot_entry("cachedContents/es-new-async", "fp-es-new", now, offset_seconds=20),
                    },
                },
                slot_key=key_es,
                max_slots=2,
            )
            await cache_manager.drain_background_cache_deletes(timeout=2.0)
            assert deleted == []

        await cache_manager.drain_background_cache_deletes(timeout=2.0)
        assert deleted == ["cachedContents/es-pinned-async"]
    finally:
        cache_manager.clear_pinned_cache_names()

