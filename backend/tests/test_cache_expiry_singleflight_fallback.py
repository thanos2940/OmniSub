"""Tests for cache expiry safety margin, configured TTL, per-slot singleflight,
stale CachedContent uncached fallback, and resolved child-project metadata."""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from utils import storage
from utils.cache_manager import (
    DEFAULT_MAX_CACHE_SLOTS,
    _cache_steps,
    _create_remote_cache,
    _make_slot_key,
    compute_fingerprint,
    get_or_create_cache_async,
)
from utils.gemini_models import forget_refusals, is_stale_cache_error


# ============================================================================
# 1. Expiry safety margin in _cache_steps
# ============================================================================


def test_cache_steps_rejects_handle_expiring_in_5_seconds_and_requests_fresh_creation(monkeypatch):
    """A handle expiring in 5 seconds is inside the 300s safety margin and must be replaced."""
    monkeypatch.setattr(storage, "load_global_config", lambda: {"context_cache_ttl_seconds": 3600})

    glossary = {"terms": [{"term": "Hero", "translation": "Ήρωας"}]}
    context_guide = "Show guide."
    model_name = "gemini-2.5-flash"
    fp = compute_fingerprint(
        glossary,
        context_guide,
        model_name=model_name,
        target_language="Greek",
        structured=True,
    )
    meta = {
        "show_name": "ExpiryMarginShow",
        "target_language": "Greek",
        "glossary": glossary,
        "context_guide": context_guide,
        "context_cache_name": "cachedContents/expiring-in-5s",
        "context_cache_fingerprint": fp,
        "context_cache_expiry": (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat(),
    }

    gen = _cache_steps(meta, model_name, "Greek", True, DEFAULT_MAX_CACHE_SLOTS)
    ops = []
    reply = None
    while True:
        try:
            op, arg = gen.send(reply)
        except StopIteration as done:
            cache_name, updated = done.value
            break
        ops.append((op, arg))
        if op == "create":
            reply = SimpleNamespace(
                name="cachedContents/fresh-handle",
                expire_time=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        else:
            reply = None

    assert ("delete", "cachedContents/expiring-in-5s") in ops
    assert ("create", None) in ops
    assert ("acquire", None) not in ops
    assert cache_name == "cachedContents/fresh-handle"
    assert updated["context_cache_name"] == "cachedContents/fresh-handle"


def test_cache_steps_clamps_expiry_margin_to_half_of_configured_ttl(monkeypatch):
    """Safety margin (default 300s) is clamped to at most half of the configured TTL."""
    glossary = {"terms": []}
    context_guide = "Short TTL show."
    model_name = "gemini-2.5-flash"
    fp = compute_fingerprint(
        glossary,
        context_guide,
        model_name=model_name,
        target_language="Greek",
        structured=True,
    )

    # Configured TTL = 120s -> margin clamped to 60s.
    # Handle with 75s left (> 60s) should be reused without creating a new handle.
    meta_valid = {
        "show_name": "ShortTTLValid",
        "target_language": "Greek",
        "glossary": glossary,
        "context_guide": context_guide,
        "context_cache_name": "cachedContents/still-safe",
        "context_cache_fingerprint": fp,
        "context_cache_expiry": (datetime.now(timezone.utc) + timedelta(seconds=75)).isoformat(),
    }
    gen = _cache_steps(meta_valid, model_name, "Greek", True, DEFAULT_MAX_CACHE_SLOTS, ttl_seconds=120)
    with pytest.raises(StopIteration) as done:
        next(gen)
    assert done.value.value[0] == "cachedContents/still-safe"

    # Handle with 45s left (<= 60s) should be rejected and replaced.
    meta_near = {
        "show_name": "ShortTTLNear",
        "target_language": "Greek",
        "glossary": glossary,
        "context_guide": context_guide,
        "context_cache_name": "cachedContents/too-close",
        "context_cache_fingerprint": fp,
        "context_cache_expiry": (datetime.now(timezone.utc) + timedelta(seconds=45)).isoformat(),
    }
    gen2 = _cache_steps(meta_near, model_name, "Greek", True, DEFAULT_MAX_CACHE_SLOTS, ttl_seconds=120)
    first_op = next(gen2)
    assert first_op == ("delete", "cachedContents/too-close")


# ============================================================================
# 2. _create_remote_cache honors context_cache_ttl_seconds from global config
# ============================================================================


def test_create_remote_cache_formats_ttl_from_global_config_and_clamps(monkeypatch):
    """_create_remote_cache formats ttl from context_cache_ttl_seconds instead of hardcoding 3600s."""
    captured_ttls = []
    mock_client = MagicMock()

    def fake_create(model, config):
        captured_ttls.append(config.ttl)
        return SimpleNamespace(name="cachedContents/ttl-test", expire_time=None)

    mock_client.caches.create.side_effect = fake_create
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    # Configured value from global config (not 3600)
    monkeypatch.setattr(storage, "load_global_config", lambda: {"context_cache_ttl_seconds": 1800})
    _create_remote_cache({"show_name": "TTLShow"}, "gemini-2.5-flash", "sys")
    assert captured_ttls[-1] == "1800s"

    # Below minimum -> clamped to 60s
    monkeypatch.setattr(storage, "load_global_config", lambda: {"context_cache_ttl_seconds": 5})
    _create_remote_cache({"show_name": "TTLShow"}, "gemini-2.5-flash", "sys")
    assert captured_ttls[-1] == "60s"

    # Above maximum -> clamped to 86400s
    monkeypatch.setattr(storage, "load_global_config", lambda: {"context_cache_ttl_seconds": 500000})
    _create_remote_cache({"show_name": "TTLShow"}, "gemini-2.5-flash", "sys")
    assert captured_ttls[-1] == "86400s"


# ============================================================================
# 3. Async per-project-and-slot singleflight locking
# ============================================================================


@pytest.mark.asyncio
async def test_get_or_create_cache_async_singleflight_creates_once_for_concurrent_episodes(monkeypatch):
    """Two concurrent get_or_create_cache_async calls for the same project+slot call caches.create once."""
    project_name = "SingleflightShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Captain", "translation": "Λοχαγός"}]},
            "context_guide": "Shared series guide.",
        },
    )

    create_calls = 0

    def slow_create(model, config):
        nonlocal create_calls
        create_calls += 1
        time.sleep(0.08)
        return SimpleNamespace(
            name=f"cachedContents/shared-{create_calls}",
            expire_time=datetime.now(timezone.utc) + timedelta(hours=1),
        )

    mock_client = MagicMock()
    mock_client.caches.create.side_effect = slow_create
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    class _NoopLimiter:
        async def acquire(self):
            return None

    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: _NoopLimiter())

    meta_ep1 = storage.load_project_metadata(project_name)
    meta_ep2 = storage.load_project_metadata(project_name)

    cacheable_instruction = "Full system instruction. " * 200
    res1, res2 = await asyncio.gather(
        get_or_create_cache_async(
            meta_ep1,
            "gemini-2.5-flash",
            cacheable_instruction,
            target_language="Greek",
            structured=True,
            project_name=project_name,
        ),
        get_or_create_cache_async(
            meta_ep2,
            "gemini-2.5-flash",
            cacheable_instruction,
            target_language="Greek",
            structured=True,
            project_name=project_name,
        ),
    )

    assert create_calls == 1
    assert res1[0] == "cachedContents/shared-1"
    assert res2[0] == "cachedContents/shared-1"


# ============================================================================
# 4. generate_cached stale CachedContent fallback (404 NOT_FOUND & 400 INVALID_ARGUMENT)
# ============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_exc",
    [
        RuntimeError("404 NOT_FOUND: CachedContent 'cachedContents/expired-1' not found."),
        RuntimeError("400 INVALID_ARGUMENT: CachedContent is expired."),
    ],
)
async def test_generate_cached_recovers_from_stale_cached_content_error(monkeypatch, error_exc):
    """generate_cached catches 404/400 CachedContent errors, strips cached_content, restores system_instruction, and retries once."""
    from services.cached_translator import generate_cached

    forget_refusals()
    assert is_stale_cache_error(error_exc) is True

    observed_calls = []
    invalidated_names = []

    class _FakeModels:
        def generate_content(self, model, contents, config):
            observed_calls.append(
                {
                    "contents": contents,
                    "cached_content": config.cached_content,
                    "system_instruction": config.system_instruction,
                }
            )
            if len(observed_calls) == 1:
                raise error_exc
            return SimpleNamespace(text='[{"i": 1, "t": "Γεια"}]', model_version=model)

    fake_client = SimpleNamespace(models=_FakeModels())
    monkeypatch.setattr("services.cached_translator._get_client", lambda api_key=None: fake_client)

    async def fake_rate_limited_call(fn, rate_limiter=None):
        return await fn()

    monkeypatch.setattr("utils.api_call_wrapper.rate_limited_call", fake_rate_limited_call)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: MagicMock())

    async def on_invalidated(name):
        invalidated_names.append(name)

    meta_out = {}
    text = await generate_cached(
        model="gemini-2.5-flash",
        user_prompt="1| Hello",
        cache_name="cachedContents/expired-1",
        system_instruction="Full Greek translator instruction.",
        request_rules="Output JSON.",
        role="translation",
        meta=meta_out,
        on_cache_invalidated=on_invalidated,
    )

    assert text == '[{"i": 1, "t": "Γεια"}]'
    assert len(observed_calls) == 2
    # First call used cached_content with no system_instruction
    assert observed_calls[0]["cached_content"] == "cachedContents/expired-1"
    assert observed_calls[0]["system_instruction"] is None
    assert "Output JSON." in observed_calls[0]["contents"]
    # Second call stripped cached_content, restored system_instruction, and restored original prompt
    assert observed_calls[1]["cached_content"] is None
    assert observed_calls[1]["system_instruction"] == "Full Greek translator instruction."
    assert observed_calls[1]["contents"] == "1| Hello"
    assert invalidated_names == ["cachedContents/expired-1"]
    assert meta_out["cache_invalidated"] == "cachedContents/expired-1"


# ============================================================================
# 5. atomic_runner clears failover_state["context_cache_name"], invalidates slot
#    without cooldown, and sends non-empty system_instruction to subsequent scenes & repairs
# ============================================================================


@pytest.mark.asyncio
async def test_atomic_runner_whole_episode_stale_cache_clears_handle_for_scene_and_repair_calls(
    tmp_path, monkeypatch
):
    """After a stale-cache error in whole-episode mode, scene and sub-chunk repair calls run uncached with non-empty system_instruction."""
    from services.translation.atomic_runner import _translate_episode_atomic
    from utils.jobs_manager import JobStatus, jobs
    from utils.structured_output import use_structured_output

    project_name = "StaleFallbackShow"
    model_name = "gemini-2.5-flash"
    structured = use_structured_output(model_name)
    slot_key = _make_slot_key(model_name, "Greek", structured)
    glossary = {"terms": [{"term": "Hero", "translation": "Ήρωας"}]}
    fp = compute_fingerprint(
        glossary,
        "Initial context guide.",
        model_name=model_name,
        target_language="Greek",
        structured=structured,
    )
    expiry_iso = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": glossary,
            "context_guide": "Initial context guide.",
            "context_cache_name": "cachedContents/stale-ep",
            "context_cache_fingerprint": fp,
            "context_cache_expiry": expiry_iso,
            "context_cache_slots": {
                slot_key: {
                    "name": "cachedContents/stale-ep",
                    "fingerprint": fp,
                    "expiry": expiry_iso,
                    "last_used": datetime.now(timezone.utc).isoformat(),
                    "failed_fingerprint": None,
                    "retry_after": None,
                    "non_retryable": False,
                    "last_error": None,
                }
            },
        },
    )

    # Simulate a concurrent user glossary edit on disk that must NOT be overwritten on invalidation
    disk_meta = storage.load_project_metadata(project_name)
    disk_meta["glossary"]["terms"].append({"term": "UserEdit", "translation": "Επεξεργασία"})
    storage.save_project_metadata(project_name, disk_meta)

    # Re-pin the old cache metadata on disk while keeping the user edit
    disk_meta = storage.load_project_metadata(project_name)
    disk_meta["context_cache_name"] = "cachedContents/stale-ep"
    storage.save_project_metadata(project_name, disk_meta)

    monkeypatch.setattr(
        "utils.cache_manager.get_or_create_cache",
        MagicMock(
            return_value=(
                "cachedContents/stale-ep",
                {
                    "context_cache_name": "cachedContents/stale-ep",
                    "context_cache_fingerprint": fp,
                    "context_cache_expiry": expiry_iso,
                    "context_cache_slots": {
                        slot_key: {
                            "name": "cachedContents/stale-ep",
                            "fingerprint": fp,
                            "expiry": expiry_iso,
                            "last_used": datetime.now(timezone.utc).isoformat(),
                            "failed_fingerprint": None,
                            "retry_after": None,
                            "non_retryable": False,
                            "last_error": None,
                        }
                    },
                },
            )
        ),
    )

    # Two explicit scenes: Scene 1 (2 lines, drops line 2 -> triggers sub-chunk repair) and Scene 2 (1 line)
    parsed_srt = [
        {"index": 1, "original": "Hello hero.", "start": "00:00:01,000", "end": "00:00:02,000"},
        {"index": 2, "original": "Watch out!", "start": "00:00:02,100", "end": "00:00:03,000"},
        {"index": 3, "original": "Next scene line.", "start": "00:00:10,000", "end": "00:00:12,000"},
    ]
    monkeypatch.setattr(
        "services.translation.atomic_runner.build_scene_ast",
        lambda data, **kw: [
            {"scene_id": 1, "start_index": 0, "lines": data[:2]},
            {"scene_id": 2, "start_index": 2, "lines": data[2:]},
        ],
    )

    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": parsed_srt})
    monkeypatch.setattr(storage, "episode_dir", lambda p, e: tmp_path)
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(storage, "load_episode_metadata", lambda *a, **k: {})
    monkeypatch.setattr("services.translation.atomic_runner.get_ephemeral_session_service", lambda: MagicMock())

    calls = []

    async def fake_generate(model_name, prompt, **kwargs):
        calls.append(
            {
                "role": kwargs.get("role"),
                "cache_name": kwargs.get("cache_name"),
                "system_instruction": kwargs.get("system_instruction"),
            }
        )
        # Call 1: whole-episode fails with 404 CachedContent error
        if len(calls) == 1:
            raise RuntimeError("404 NOT_FOUND: CachedContent 'cachedContents/stale-ep' not found")
        # Call 2: Scene 1 drops line 2 to trigger localized sub-chunk repair
        if len(calls) == 2:
            return '{"lines": [{"i": 1, "t": "Γεια ήρωα."}]}'
        # Call 3: Localized sub-chunk repair for dropped line 2
        if kwargs.get("role") == "repair":
            return '{"lines": [{"i": 1, "t": "Πρόσεχε!"}]}'
        # Call 4: Scene 2
        return '{"lines": [{"i": 1, "t": "Επόμενη σκηνή."}]}'

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = "job_stale_whole"
    jobs[job_id] = JobStatus(id=job_id, status="running", scene_status={})

    ok = await _translate_episode_atomic(
        job_id=job_id,
        project_name=project_name,
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=MagicMock(),
        model_name=model_name,
        global_config={
            "context_cache_enabled": True,
            "episode_request_mode": "whole",
            "whole_episode_max_cues": 100,
            "macro_chunking": False,
            "character_profiles_enabled": False,
            "tm_enabled": False,
            "episode_summaries_enabled": False,
            "repair_pass_enabled": False,
            "enable_reviewer": False,
            "sequential_scenes": True,
        },
    )

    assert ok is True
    # Call 1 = whole-episode (had stale cache_name)
    assert calls[0]["cache_name"] == "cachedContents/stale-ep"
    # Subsequent scene and sub-chunk repair calls MUST all run uncached with non-empty system_instruction
    subsequent = [c for c in calls[1:] if c["role"] in ("translation", "repair")]
    repair_calls = [c for c in subsequent if c["role"] == "repair"]
    scene_calls = [c for c in subsequent if c["role"] == "translation"]
    assert len(scene_calls) == 2
    assert len(repair_calls) == 1
    for c in subsequent:
        assert c["cache_name"] is None
        assert isinstance(c["system_instruction"], str) and len(c["system_instruction"].strip()) > 0

    # Persisted metadata cleared the stale handle without recording a negative-cache cooldown
    persisted = storage.load_project_metadata(project_name)
    assert persisted["context_cache_name"] is None
    assert persisted["context_cache_expiry"] is None
    persisted_slot = persisted["context_cache_slots"][slot_key]
    assert persisted_slot["name"] is None
    assert persisted_slot["expiry"] is None
    assert persisted_slot["failed_fingerprint"] is None
    assert persisted_slot["retry_after"] is None
    assert persisted_slot["non_retryable"] is False
    # Concurrent user glossary edit was NOT overwritten
    term_names = {t["term"] for t in persisted["glossary"]["terms"]}
    assert "UserEdit" in term_names


@pytest.mark.asyncio
async def test_atomic_runner_scene_mode_stale_cache_recovers_and_clears_subsequent_calls(
    tmp_path, monkeypatch
):
    """After a stale-cache error in scene 1, scene 1 retries uncached and scene 2 runs uncached with non-empty system_instruction."""
    from services.translation.atomic_runner import _translate_episode_atomic
    from utils.jobs_manager import JobStatus, jobs

    project_name = "StaleSceneShow"
    model_name = "gemini-2.5-flash"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Scene mode guide.",
        },
    )

    monkeypatch.setattr(
        "utils.cache_manager.get_or_create_cache",
        MagicMock(return_value=("cachedContents/stale-scene", {"context_cache_name": "cachedContents/stale-scene"})),
    )

    parsed_srt = [
        {"index": 1, "original": "Scene one.", "start": "00:00:01,000", "end": "00:00:02,000"},
        {"index": 2, "original": "Scene two.", "start": "00:00:10,000", "end": "00:00:12,000"},
    ]
    monkeypatch.setattr(
        "services.translation.atomic_runner.build_scene_ast",
        lambda data, **kw: [
            {"scene_id": 1, "start_index": 0, "lines": data[:1]},
            {"scene_id": 2, "start_index": 1, "lines": data[1:]},
        ],
    )
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": parsed_srt})
    monkeypatch.setattr(storage, "episode_dir", lambda p, e: tmp_path)
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(storage, "load_episode_metadata", lambda *a, **k: {})
    monkeypatch.setattr("services.translation.atomic_runner.get_ephemeral_session_service", lambda: MagicMock())

    calls = []

    async def fake_generate(model_name, prompt, **kwargs):
        calls.append(
            {
                "role": kwargs.get("role"),
                "cache_name": kwargs.get("cache_name"),
                "system_instruction": kwargs.get("system_instruction"),
            }
        )
        if len(calls) == 1:
            # Simulate generate_cached invoking on_cache_invalidated and retrying uncached
            cb = kwargs.get("on_cache_invalidated")
            assert cb is not None
            await cb("cachedContents/stale-scene")
            return '{"lines": [{"i": 1, "t": "Σκηνή ένα."}]}'
        return '{"lines": [{"i": 1, "t": "Σκηνή δύο."}]}'

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = "job_stale_scene"
    jobs[job_id] = JobStatus(id=job_id, status="running", scene_status={})

    ok = await _translate_episode_atomic(
        job_id=job_id,
        project_name=project_name,
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=MagicMock(),
        model_name=model_name,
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

    assert ok is True
    translation_calls = [c for c in calls if c["role"] == "translation"]
    assert len(translation_calls) == 2
    # Scene 1 received non-empty system_instruction even while cache_name was set (so retry can restore it)
    assert translation_calls[0]["cache_name"] == "cachedContents/stale-scene"
    assert isinstance(translation_calls[0]["system_instruction"], str) and len(translation_calls[0]["system_instruction"].strip()) > 0
    # Scene 2 saw failover_state["context_cache_name"] == None and passed non-empty system_instruction
    assert translation_calls[1]["cache_name"] is None
    assert isinstance(translation_calls[1]["system_instruction"], str) and len(translation_calls[1]["system_instruction"].strip()) > 0


# ============================================================================
# 6. Child project inherits parent glossary & context guide in cached instruction & fingerprint
# ============================================================================


@pytest.mark.asyncio
async def test_atomic_runner_child_project_uses_inherited_parent_glossary_and_context_for_cache(
    tmp_path, monkeypatch
):
    """Child project builds full_cache_instruction and cache fingerprint using inherited parent glossary & context guide."""
    from services.translation.atomic_runner import _translate_episode_atomic
    from utils.jobs_manager import JobStatus, jobs
    from utils.structured_output import use_structured_output

    parent_name = "ParentUniverseShow"
    child_name = "ChildSpinoffShow"
    model_name = "gemini-2.5-flash"

    storage.create_project(
        parent_name,
        {
            "show_name": parent_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Starfleet", "translation": "Αστροστόλος"}]},
            "context_guide": "Parent universe lore about Starfleet.",
        },
    )
    storage.create_project(
        child_name,
        {
            "show_name": child_name,
            "parent_project": parent_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Cadet", "translation": "Δόκιμος"}]},
            "context_guide": "Child spin-off academy notes.",
            "settings": {"inherit_glossary": True, "inherit_context": True},
        },
    )

    captured_cache_args = {}

    def fake_get_or_create_cache(meta, model, inst, target_language=None, structured=None, **_kwargs):
        captured_cache_args["meta"] = meta
        captured_cache_args["model"] = model
        captured_cache_args["inst"] = inst
        captured_cache_args["fingerprint"] = compute_fingerprint(
            meta.get("glossary", {"terms": []}),
            meta.get("context_guide", ""),
            model_name=model,
            target_language=target_language or "",
            structured=structured,
        )
        return ("cachedContents/child-cache", {"context_cache_name": "cachedContents/child-cache"})

    monkeypatch.setattr("utils.cache_manager.get_or_create_cache", fake_get_or_create_cache)

    parsed_srt = [
        {"index": 1, "original": "Welcome to Starfleet, Cadet.", "start": "00:00:01,000", "end": "00:00:03,000"},
    ]
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": parsed_srt})
    monkeypatch.setattr(storage, "episode_dir", lambda p, e: tmp_path)
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(storage, "load_episode_metadata", lambda *a, **k: {})
    monkeypatch.setattr("services.translation.atomic_runner.get_ephemeral_session_service", lambda: MagicMock())

    async def fake_generate(model_name, prompt, **kwargs):
        return '{"lines": [{"i": 1, "t": "Καλώς ήρθες στον Αστροστόλο, Δόκιμε."}]}'

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = "job_child_cache"
    jobs[job_id] = JobStatus(id=job_id, status="running", scene_status={})

    ok = await _translate_episode_atomic(
        job_id=job_id,
        project_name=child_name,
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=MagicMock(),
        model_name=model_name,
        global_config={
            "context_cache_enabled": True,
            "episode_request_mode": "whole",
            "whole_episode_max_cues": 100,
            "character_profiles_enabled": False,
            "tm_enabled": False,
            "episode_summaries_enabled": False,
            "sequential_scenes": True,
        },
    )

    assert ok is True
    # full_cache_instruction includes BOTH parent and child glossary terms and context guides
    assert "Starfleet" in captured_cache_args["inst"]
    assert "Αστροστόλος" in captured_cache_args["inst"]
    assert "Cadet" in captured_cache_args["inst"]
    assert "Δόκιμος" in captured_cache_args["inst"]
    assert "Parent universe lore about Starfleet." in captured_cache_args["inst"]
    assert "Child spin-off academy notes." in captured_cache_args["inst"]

    # Cache fingerprint matches resolved metadata (and differs from raw unresolved child metadata)
    resolved_meta = storage.load_resolved_project_metadata(child_name)
    raw_meta = storage.load_project_metadata(child_name)
    structured = use_structured_output(model_name)
    expected_resolved_fp = compute_fingerprint(
        resolved_meta["glossary"],
        resolved_meta["context_guide"],
        model_name=model_name,
        target_language="Greek",
        structured=structured,
    )
    raw_fp = compute_fingerprint(
        raw_meta["glossary"],
        raw_meta["context_guide"],
        model_name=model_name,
        target_language="Greek",
        structured=structured,
    )
    assert captured_cache_args["fingerprint"] == expected_resolved_fp
    assert captured_cache_args["fingerprint"] != raw_fp


# ============================================================================
# 7. Scene-mode stale-cache fallback with >SYSTEM_GLOSSARY_LIMIT (65-term) glossary
# ============================================================================


@pytest.mark.asyncio
async def test_atomic_runner_scene_mode_stale_cache_65_term_glossary_preserves_targets_and_switches_to_priority_block(
    tmp_path, monkeypatch
):
    """With >60 glossary terms, scene 1's in-place stale-cache retry receives canonical target
    translations in cfg.system_instruction, and scene 2 switches to build_priority_glossary_block
    with the compact 60-term-limited system instruction."""
    from adk_agents.translator_agent import SYSTEM_GLOSSARY_LIMIT
    from services.translation.atomic_runner import _translate_episode_atomic
    from utils.jobs_manager import JobStatus, jobs

    forget_refusals()
    project_name = "StaleScene65Glossary"
    model_name = "gemini-2.5-flash"
    terms_65 = [{"term": f"Term{i}", "translation": f"Όρος{i}", "type": "other"} for i in range(65)]
    assert len(terms_65) > SYSTEM_GLOSSARY_LIMIT

    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": terms_65},
            "context_guide": "Large glossary show guide.",
        },
    )

    monkeypatch.setattr(
        "utils.cache_manager.get_or_create_cache",
        MagicMock(return_value=("cachedContents/stale-65", {"context_cache_name": "cachedContents/stale-65"})),
    )

    parsed_srt = [
        {"index": 1, "original": "Term0 meets Term64.", "start": "00:00:01,000", "end": "00:00:02,000"},
        {"index": 2, "original": "Term64 returns alone.", "start": "00:00:10,000", "end": "00:00:12,000"},
    ]
    monkeypatch.setattr(
        "services.translation.atomic_runner.build_scene_ast",
        lambda data, **kw: [
            {"scene_id": 1, "start_index": 0, "lines": data[:1]},
            {"scene_id": 2, "start_index": 1, "lines": data[1:]},
        ],
    )
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": parsed_srt})
    monkeypatch.setattr(storage, "episode_dir", lambda p, e: tmp_path)
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(storage, "load_episode_metadata", lambda *a, **k: {})
    monkeypatch.setattr("services.translation.atomic_runner.get_ephemeral_session_service", lambda: MagicMock())

    observed_calls = []

    class _FakeModels:
        def generate_content(self, model, contents, config):
            observed_calls.append(
                {
                    "contents": contents,
                    "cached_content": config.cached_content,
                    "system_instruction": config.system_instruction,
                }
            )
            if len(observed_calls) == 1:
                raise RuntimeError("404 NOT_FOUND: CachedContent 'cachedContents/stale-65' not found.")
            if len(observed_calls) == 2:
                return SimpleNamespace(text='{"lines": [{"i": 1, "t": "Ο Όρος0 συναντά τον Όρος64."}]}', model_version=model)
            return SimpleNamespace(text='{"lines": [{"i": 1, "t": "Ο Όρος64 επιστρέφει μόνος."}]}', model_version=model)

    fake_client = SimpleNamespace(models=_FakeModels())
    monkeypatch.setattr("services.cached_translator._get_client", lambda api_key=None: fake_client)

    async def fake_rate_limited_call(fn, rate_limiter=None):
        return await fn()

    monkeypatch.setattr("utils.api_call_wrapper.rate_limited_call", fake_rate_limited_call)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: MagicMock())

    job_id = "job_stale_scene_65"
    jobs[job_id] = JobStatus(id=job_id, status="running", scene_status={})

    try:
        ok = await _translate_episode_atomic(
            job_id=job_id,
            project_name=project_name,
            episode_name="S01E01",
            target_lang="Greek",
            shared_agent=None,
            rate_limiter=MagicMock(),
            model_name=model_name,
            global_config={
                "context_cache_enabled": True,
                "episode_request_mode": "scenes",
                "macro_chunking": False,
                "character_profiles_enabled": False,
                "tm_enabled": False,
                "episode_summaries_enabled": False,
                "repair_pass_enabled": False,
                "enable_reviewer": False,
                "intra_episode_reconcile_enabled": False,
                "sequential_scenes": True,
            },
        )
    finally:
        jobs.pop(job_id, None)

    assert ok is True
    assert len(observed_calls) == 3

    # Call 1: Scene 1 cached attempt sends reminder-only glossary block in prompt and cached_content handle
    assert observed_calls[0]["cached_content"] == "cachedContents/stale-65"
    assert observed_calls[0]["system_instruction"] is None
    assert "Glossary terms in this chunk:" in observed_calls[0]["contents"]
    assert "Όρος0" not in observed_calls[0]["contents"]
    assert "Όρος64" not in observed_calls[0]["contents"]

    # Call 2: Scene 1 in-place stale-cache retry restores full_cache_instruction with canonical target translations
    assert observed_calls[1]["cached_content"] is None
    retry_sys = observed_calls[1]["system_instruction"] or ""
    assert "Term0|Όρος0" in retry_sys
    assert "Term64|Όρος64" in retry_sys
    assert "Priority glossary for this scene" not in retry_sys

    # Call 3: Scene 2 runs uncached with compact 60-term-limited system_instruction and chunk-filtered priority block
    assert observed_calls[2]["cached_content"] is None
    scene2_sys = observed_calls[2]["system_instruction"] or ""
    assert "Priority glossary for this scene" in scene2_sys
    assert "Term0|Όρος0" not in scene2_sys
    assert "Term64|Όρος64" not in scene2_sys
    assert "Priority glossary for this scene:" in observed_calls[2]["contents"]
    assert "Term64 -> Όρος64" in observed_calls[2]["contents"]
    assert "Term0 -> Όρος0" not in observed_calls[2]["contents"]


@pytest.mark.asyncio
async def test_atomic_runner_scene_mode_concurrent_stale_cache_65_term_glossary(
    tmp_path, monkeypatch
):
    """In-flight concurrent scenes that both hit a stale cache both receive canonical target
    glossary translations in their in-place retry system_instruction."""
    import threading
    from services.translation.atomic_runner import _translate_episode_atomic
    from utils.jobs_manager import JobStatus, jobs

    forget_refusals()
    project_name = "ConcurrentStale65Show"
    model_name = "gemini-2.5-flash"
    terms_65 = [{"term": f"Term{i}", "translation": f"Όρος{i}", "type": "other"} for i in range(65)]

    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": terms_65},
            "context_guide": "Concurrent scene guide.",
        },
    )

    monkeypatch.setattr(
        "utils.cache_manager.get_or_create_cache",
        MagicMock(
            return_value=("cachedContents/stale-concurrent", {"context_cache_name": "cachedContents/stale-concurrent"})
        ),
    )

    parsed_srt = [
        {"index": 1, "original": "Term0 speaks.", "start": "00:00:01,000", "end": "00:00:02,000"},
        {"index": 2, "original": "Term64 answers.", "start": "00:00:10,000", "end": "00:00:12,000"},
    ]
    monkeypatch.setattr(
        "services.translation.atomic_runner.build_scene_ast",
        lambda data, **kw: [
            {"scene_id": 1, "start_index": 0, "lines": data[:1]},
            {"scene_id": 2, "start_index": 1, "lines": data[1:]},
        ],
    )
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": parsed_srt})
    monkeypatch.setattr(storage, "episode_dir", lambda p, e: tmp_path)
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(storage, "load_episode_metadata", lambda *a, **k: {})
    monkeypatch.setattr("services.translation.atomic_runner.get_ephemeral_session_service", lambda: MagicMock())

    observed_calls = []
    barrier = threading.Barrier(2)

    class _FakeModels:
        def generate_content(self, model, contents, config):
            call_record = {
                "contents": contents,
                "cached_content": config.cached_content,
                "system_instruction": config.system_instruction,
            }
            observed_calls.append(call_record)
            if config.cached_content is not None:
                # Hold both cached calls until both are in-flight simultaneously
                barrier.wait(timeout=5)
                raise RuntimeError("404 NOT_FOUND: CachedContent 'cachedContents/stale-concurrent' not found.")
            if "Term0 speaks." in contents:
                return SimpleNamespace(text='{"lines": [{"i": 1, "t": "Ο Όρος0 μιλάει."}]}', model_version=model)
            return SimpleNamespace(text='{"lines": [{"i": 1, "t": "Ο Όρος64 απαντάει."}]}', model_version=model)

    fake_client = SimpleNamespace(models=_FakeModels())
    monkeypatch.setattr("services.cached_translator._get_client", lambda api_key=None: fake_client)

    async def fake_rate_limited_call(fn, rate_limiter=None):
        return await fn()

    monkeypatch.setattr("utils.api_call_wrapper.rate_limited_call", fake_rate_limited_call)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: MagicMock())

    job_id = "job_concurrent_stale_65"
    jobs[job_id] = JobStatus(id=job_id, status="running", scene_status={})

    try:
        ok = await _translate_episode_atomic(
            job_id=job_id,
            project_name=project_name,
            episode_name="S01E01",
            target_lang="Greek",
            shared_agent=None,
            rate_limiter=MagicMock(),
            semaphore=asyncio.Semaphore(2),
            model_name=model_name,
            global_config={
                "context_cache_enabled": True,
                "episode_request_mode": "scenes",
                "macro_chunking": False,
                "character_profiles_enabled": False,
                "tm_enabled": False,
                "episode_summaries_enabled": False,
                "repair_pass_enabled": False,
                "enable_reviewer": False,
                "intra_episode_reconcile_enabled": False,
                "sequential_scenes": False,
            },
        )
    finally:
        jobs.pop(job_id, None)

    assert ok is True
    cached_attempts = [c for c in observed_calls if c["cached_content"] == "cachedContents/stale-concurrent"]
    retry_attempts = [c for c in observed_calls if c["cached_content"] is None]
    assert len(cached_attempts) == 2
    assert len(retry_attempts) == 2
    for retry in retry_attempts:
        sys_inst = retry["system_instruction"] or ""
        assert "Term0|Όρος0" in sys_inst
        assert "Term64|Όρος64" in sys_inst
        assert "Priority glossary for this scene" not in sys_inst

