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


# ============================================================================
# 8. Sliding-window TTL renewal (sync & async) and failure handling
# ============================================================================


@pytest.mark.asyncio
async def test_sliding_window_ttl_renewal_below_half_ttl_updates_and_persists(monkeypatch):
    """Cache hit with remaining TTL < half of effective_ttl invokes caches.update, persists new expire_time, and does not recreate."""
    from utils.cache_manager import get_or_create_cache

    project_name = "SlidingWindowRenewShow"
    model_name = "gemini-2.5-flash"
    glossary = {"terms": [{"term": "Hero", "translation": "Ήρωας"}]}
    context_guide = "Long multi-episode series guide."
    instruction = "Full system instruction. " * 250
    fp = compute_fingerprint(
        glossary,
        context_guide,
        model_name=model_name,
        target_language="Greek",
        structured=True,
        japanese_work=False,
        system_instruction=instruction,
    )
    slot_key = _make_slot_key(model_name, "Greek", True)
    # 1000s left: above 300s margin, below half of 3600s (1800s) -> must renew
    expiring_soon = (datetime.now(timezone.utc) + timedelta(seconds=1000)).isoformat()
    renewed_dt = datetime.now(timezone.utc) + timedelta(seconds=3600)

    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": glossary,
            "context_guide": context_guide,
            "context_cache_name": "cachedContents/active-1",
            "context_cache_fingerprint": fp,
            "context_cache_expiry": expiring_soon,
            "context_cache_slots": {
                slot_key: {
                    "name": "cachedContents/active-1",
                    "fingerprint": fp,
                    "expiry": expiring_soon,
                    "last_used": datetime.now(timezone.utc).isoformat(),
                    "failed_fingerprint": None,
                    "retry_after": None,
                    "non_retryable": False,
                    "last_error": None,
                }
            },
        },
    )

    update_calls = []
    mock_client = MagicMock()

    def fake_update(name, config):
        update_calls.append((name, config.ttl))
        return SimpleNamespace(name=name, expire_time=renewed_dt)

    mock_client.caches.update.side_effect = fake_update
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    class _NoopLimiter:
        def acquire_sync(self):
            return None

        async def acquire(self):
            return None

    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: _NoopLimiter())

    # Async path renews and persists to disk
    meta_async = storage.load_project_metadata(project_name)
    cache_name, updated = await get_or_create_cache_async(
        meta_async,
        model_name,
        instruction,
        target_language="Greek",
        structured=True,
        japanese_work=False,
        ttl_seconds=3600,
        project_name=project_name,
    )
    assert cache_name == "cachedContents/active-1"
    assert update_calls == [("cachedContents/active-1", "3600s")]
    assert mock_client.caches.create.call_count == 0
    assert updated["context_cache_expiry"] == renewed_dt.isoformat()
    assert updated["context_cache_slots"][slot_key]["expiry"] == renewed_dt.isoformat()

    persisted = storage.load_project_metadata(project_name)
    assert persisted["context_cache_expiry"] == renewed_dt.isoformat()
    assert persisted["context_cache_slots"][slot_key]["expiry"] == renewed_dt.isoformat()

    # Sync path also renews when remaining < half TTL
    update_calls.clear()
    meta_sync = {
        "show_name": project_name,
        "target_language": "Greek",
        "glossary": glossary,
        "context_guide": context_guide,
        "context_cache_name": "cachedContents/active-sync",
        "context_cache_fingerprint": fp,
        "context_cache_expiry": expiring_soon,
    }
    sync_name, sync_updated = get_or_create_cache(
        meta_sync,
        model_name,
        instruction,
        target_language="Greek",
        structured=True,
        japanese_work=False,
        ttl_seconds=3600,
    )
    assert sync_name == "cachedContents/active-sync"
    assert update_calls == [("cachedContents/active-sync", "3600s")]
    assert mock_client.caches.create.call_count == 0
    assert sync_updated["context_cache_expiry"] == renewed_dt.isoformat()


@pytest.mark.asyncio
async def test_sliding_window_ttl_renewal_skipped_when_remaining_above_half_ttl(monkeypatch):
    """Cache hit with remaining TTL >= half of effective_ttl does not invoke caches.update."""
    from utils.cache_manager import get_or_create_cache

    model_name = "gemini-2.5-flash"
    glossary = {"terms": [{"term": "Hero", "translation": "Ήρωας"}]}
    context_guide = "Plenty of TTL left."
    instruction = "Full system instruction. " * 250
    fp = compute_fingerprint(
        glossary,
        context_guide,
        model_name=model_name,
        target_language="Greek",
        structured=True,
        japanese_work=False,
        system_instruction=instruction,
    )
    # 2400s left (> 1800s half of 3600s) -> must NOT renew
    plenty_left = (datetime.now(timezone.utc) + timedelta(seconds=2400)).isoformat()

    mock_client = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: MagicMock())

    meta = {
        "show_name": "NoRenewShow",
        "target_language": "Greek",
        "glossary": glossary,
        "context_guide": context_guide,
        "context_cache_name": "cachedContents/plenty-left",
        "context_cache_fingerprint": fp,
        "context_cache_expiry": plenty_left,
    }
    c_sync, _ = get_or_create_cache(
        meta,
        model_name,
        instruction,
        target_language="Greek",
        structured=True,
        japanese_work=False,
        ttl_seconds=3600,
    )
    assert c_sync == "cachedContents/plenty-left"
    assert mock_client.caches.update.call_count == 0
    assert mock_client.caches.create.call_count == 0

    c_async, _ = await get_or_create_cache_async(
        meta,
        model_name,
        instruction,
        target_language="Greek",
        structured=True,
        japanese_work=False,
        ttl_seconds=3600,
    )
    assert c_async == "cachedContents/plenty-left"
    assert mock_client.caches.update.call_count == 0
    assert mock_client.caches.create.call_count == 0


@pytest.mark.asyncio
async def test_sliding_window_ttl_renewal_handles_stale_transient_and_daily_limit_errors(monkeypatch, caplog):
    """404/400 on caches.update recreates cache; transient error logs WARNING and keeps existing handle; DailyLimitExhausted propagates."""
    import logging
    from utils.rate_limiter import DailyLimitExhausted

    model_name = "gemini-2.5-flash"
    glossary = {"terms": [{"term": "Hero", "translation": "Ήρωας"}]}
    context_guide = "Renewal failure handling."
    instruction = "Full system instruction. " * 250
    fp = compute_fingerprint(
        glossary,
        context_guide,
        model_name=model_name,
        target_language="Greek",
        structured=True,
        japanese_work=False,
        system_instruction=instruction,
    )
    expiring_soon = (datetime.now(timezone.utc) + timedelta(seconds=900)).isoformat()

    class _NoopLimiter:
        async def acquire(self):
            return None

    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: _NoopLimiter())

    # 1) Stale 404 -> falls through to caches.create
    mock_client = MagicMock()
    mock_client.caches.update.side_effect = RuntimeError("404 NOT_FOUND: CachedContent not found")
    mock_client.caches.create.return_value = SimpleNamespace(
        name="cachedContents/recreated-after-404",
        expire_time=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    meta_stale = {
        "show_name": "RenewStaleShow",
        "target_language": "Greek",
        "glossary": glossary,
        "context_guide": context_guide,
        "context_cache_name": "cachedContents/gone-remotely",
        "context_cache_fingerprint": fp,
        "context_cache_expiry": expiring_soon,
    }
    c_recreated, _ = await get_or_create_cache_async(
        meta_stale,
        model_name,
        instruction,
        target_language="Greek",
        structured=True,
        japanese_work=False,
        ttl_seconds=3600,
    )
    assert c_recreated == "cachedContents/recreated-after-404"
    assert mock_client.caches.update.call_count == 1
    assert mock_client.caches.create.call_count == 1

    # 2) Transient 503 -> logs WARNING and keeps using existing non-expired handle
    mock_client2 = MagicMock()
    mock_client2.caches.update.side_effect = RuntimeError("503 UNAVAILABLE: backend timeout")
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client2)

    async def passthrough_rate_limited_call(fn, rate_limiter=None):
        return await fn()

    monkeypatch.setattr("utils.api_call_wrapper.rate_limited_call", passthrough_rate_limited_call)

    meta_transient = {
        "show_name": "RenewTransientShow",
        "target_language": "Greek",
        "glossary": glossary,
        "context_guide": context_guide,
        "context_cache_name": "cachedContents/still-usable",
        "context_cache_fingerprint": fp,
        "context_cache_expiry": expiring_soon,
    }
    with caplog.at_level(logging.WARNING, logger="utils.cache_manager"):
        c_kept, _ = await get_or_create_cache_async(
            meta_transient,
            model_name,
            instruction,
            target_language="Greek",
            structured=True,
            japanese_work=False,
            ttl_seconds=3600,
        )
    assert c_kept == "cachedContents/still-usable"
    assert mock_client2.caches.create.call_count == 0
    assert any("Failed to renew TTL" in rec.message for rec in caplog.records if rec.levelno == logging.WARNING)

    # 3) DailyLimitExhausted propagates
    mock_client3 = MagicMock()
    mock_client3.caches.update.side_effect = DailyLimitExhausted(100, 100)
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client3)

    meta_daily = {
        "show_name": "RenewDailyShow",
        "target_language": "Greek",
        "glossary": glossary,
        "context_guide": context_guide,
        "context_cache_name": "cachedContents/daily-limit",
        "context_cache_fingerprint": fp,
        "context_cache_expiry": expiring_soon,
    }
    with pytest.raises(DailyLimitExhausted):
        await get_or_create_cache_async(
            meta_daily,
            model_name,
            instruction,
            target_language="Greek",
            structured=True,
            japanese_work=False,
            ttl_seconds=3600,
        )


# ============================================================================
# 9. Unversioned -latest alias resolution and generate_cached model binding
# ============================================================================


@pytest.mark.asyncio
async def test_unversioned_alias_resolves_for_caches_create_and_binds_generate_cached(monkeypatch):
    """gemini-flash-lite-latest resolves via models.get for caches.create and generate_cached sends the matching versioned model."""
    from services.cached_translator import generate_cached
    from utils.cache_manager import (
        clear_model_alias_cache,
        get_cache_bound_model,
        get_cached_model_alias_version,
    )

    clear_model_alias_cache()
    forget_refusals()
    try:
        alias = "gemini-flash-lite-latest"
        concrete = "gemini-2.5-flash-lite-001"
        instruction = "Full system instruction. " * 250

        created_models = []
        generated_calls = []
        telemetry_models = []

        mock_cache_client = MagicMock()
        mock_cache_client.models.get.return_value = SimpleNamespace(name=f"models/{concrete}")

        def fake_create(model, config):
            created_models.append(model)
            return SimpleNamespace(
                name="cachedContents/alias-bound-1",
                model=f"models/{model}",
                expire_time=datetime.now(timezone.utc) + timedelta(hours=1),
            )

        mock_cache_client.caches.create.side_effect = fake_create
        monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_cache_client)

        class _NoopLimiter:
            async def acquire(self):
                return None

        monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: _NoopLimiter())

        meta = {
            "show_name": "AliasResolveShow",
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Alias test guide.",
        }
        cache_name, updated = await get_or_create_cache_async(
            meta,
            alias,
            instruction,
            target_language="Greek",
            structured=True,
        )

        assert cache_name == "cachedContents/alias-bound-1"
        assert created_models == [concrete]
        assert mock_cache_client.models.get.call_count == 1
        assert get_cached_model_alias_version(alias) == concrete
        assert get_cache_bound_model(cache_name) == concrete
        slot_key = _make_slot_key(alias, "Greek", True)
        assert updated["context_cache_slots"][slot_key]["resolved_model"] == concrete

        # Now invoke generate_cached with the unversioned alias + cache_name
        class _FakeModels:
            def generate_content(self, model, contents, config):
                generated_calls.append({"model": model, "cached_content": config.cached_content})
                return SimpleNamespace(text='{"lines": [{"i": 1, "t": "Γεια"}]}', model_version=concrete)

        monkeypatch.setattr(
            "services.cached_translator._get_client",
            lambda api_key=None: SimpleNamespace(models=_FakeModels()),
        )

        async def passthrough_rl(fn, rate_limiter=None):
            return await fn()

        monkeypatch.setattr("utils.api_call_wrapper.rate_limited_call", passthrough_rl)
        monkeypatch.setattr("utils.telemetry.record_usage", lambda m, r, u: telemetry_models.append(m))

        text = await generate_cached(
            model=alias,
            user_prompt="1| Hello",
            cache_name=cache_name,
            system_instruction=instruction,
            role="translation",
        )
        assert text == '{"lines": [{"i": 1, "t": "Γεια"}]}'
        assert generated_calls == [{"model": concrete, "cached_content": cache_name}]
        # Telemetry stays attributed to the configured alias
        assert telemetry_models == [alias]

        # Also verify resp.model_version populates the alias map for another alias without models.get
        flash_alias = "gemini-flash-latest"
        flash_concrete = "gemini-2.5-flash-001"

        class _FakeFlashModels:
            def generate_content(self, model, contents, config):
                return SimpleNamespace(text="ok", model_version=flash_concrete)

        monkeypatch.setattr(
            "services.cached_translator._get_client",
            lambda api_key=None: SimpleNamespace(models=_FakeFlashModels()),
        )
        await generate_cached(model=flash_alias, user_prompt="hi", system_instruction="sys", role="translation")
        assert get_cached_model_alias_version(flash_alias) == flash_concrete

        mock_cache_client.models.get.reset_mock()
        created_models.clear()
        meta2 = {
            "show_name": "FlashAliasFromRespShow",
            "target_language": "Greek",
            "glossary": {"terms": []},
            "context_guide": "Guide.",
        }
        c2, _ = await get_or_create_cache_async(
            meta2,
            flash_alias,
            instruction,
            target_language="Greek",
            structured=True,
        )
        assert c2 == "cachedContents/alias-bound-1"
        assert created_models == [flash_concrete]
        assert mock_cache_client.models.get.call_count == 0
    finally:
        clear_model_alias_cache()


# ============================================================================
# 10. Prompt-too-small separation, WARNING disablement logs, and borderline token gate
# ============================================================================


@pytest.mark.asyncio
async def test_too_small_error_does_not_mark_model_unsupported_and_emits_deduped_warning(monkeypatch, caplog):
    """A too-small/min_total_token_count error never blacklists the model and emits a deduplicated WARNING."""
    import logging
    from utils.cache_manager import (
        _unsupported_cache_models,
        clear_unsupported_cache_models,
        is_model_cache_supported,
    )

    clear_unsupported_cache_models()
    try:
        model_name = "gemini-2.5-flash"
        instruction = "Large instruction. " * 400
        mock_client = MagicMock()
        # Even if message contains both 'too small' and 'not supported', it must NOT blacklist the model
        mock_client.caches.create.side_effect = RuntimeError(
            "400 INVALID_ARGUMENT: Cached content is too small, not supported (min_total_token_count=1024)"
        )
        monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

        class _NoopLimiter:
            async def acquire(self):
                return None

        monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: _NoopLimiter())

        meta = {
            "show_name": "TooSmallWarnShow",
            "target_language": "Greek",
            "glossary": {"terms": []},
            "context_guide": "Short.",
        }
        with caplog.at_level(logging.WARNING, logger="utils.cache_manager"):
            c1, meta = await get_or_create_cache_async(
                meta, model_name, instruction, target_language="Greek", structured=True
            )
            # Clear slot cooldown on a second project with identical prompt/fingerprint to test dedup
            meta_dup = {
                "show_name": "TooSmallWarnShow2",
                "target_language": "Greek",
                "glossary": {"terms": []},
                "context_guide": "Short.",
            }
            c2, _ = await get_or_create_cache_async(
                meta_dup, model_name, instruction, target_language="Greek", structured=True
            )

        assert c1 is None and c2 is None
        assert is_model_cache_supported(model_name) is True
        assert model_name not in _unsupported_cache_models

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert model_name in warnings[0].message
        assert _make_slot_key(model_name, "Greek", True) in warnings[0].message
        assert "min_total_token_count" in warnings[0].message
    finally:
        clear_unsupported_cache_models()


@pytest.mark.asyncio
async def test_model_unsupported_error_emits_warning_log(monkeypatch, caplog):
    """A model-unsupported error adds the model to _unsupported_cache_models and emits a WARNING log."""
    import logging
    from utils.cache_manager import (
        _unsupported_cache_models,
        clear_unsupported_cache_models,
        is_model_cache_supported,
    )

    clear_unsupported_cache_models()
    try:
        model_name = "gemini-experimental-unsupported"
        instruction = "Large instruction. " * 400
        mock_client = MagicMock()
        mock_client.caches.create.side_effect = RuntimeError(
            "400 INVALID_ARGUMENT: Context caching is not supported for this model"
        )
        monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

        class _NoopLimiter:
            async def acquire(self):
                return None

        monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: _NoopLimiter())

        meta = {
            "show_name": "UnsupportedWarnShow",
            "target_language": "Greek",
            "glossary": {"terms": []},
            "context_guide": "Guide.",
        }
        with caplog.at_level(logging.WARNING, logger="utils.cache_manager"):
            c1, _ = await get_or_create_cache_async(
                meta, model_name, instruction, target_language="Greek", structured=True
            )
        assert c1 is None
        assert is_model_cache_supported(model_name) is False
        assert model_name in _unsupported_cache_models

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert model_name in warnings[0].message
        assert _make_slot_key(model_name, "Greek", True) in warnings[0].message
        assert "not supported" in warnings[0].message
    finally:
        clear_unsupported_cache_models()


@pytest.mark.asyncio
async def test_borderline_spanish_and_french_instructions_checked_with_count_tokens(monkeypatch):
    """Borderline Spanish (854 est) and French (852 est) instructions use count_tokens before skipping."""
    from adk_agents.translator_agent import build_translator_instruction
    from utils.cache_manager import clear_token_count_cache

    clear_token_count_cache()
    try:
        model_name = "gemini-2.5-flash"
        es_instruction = build_translator_instruction(
            target_language="Spanish", glossary=None, context_guide="", structured=True
        )
        fr_instruction = build_translator_instruction(
            target_language="French", glossary=None, context_guide="", structured=True
        )

        class _NoopLimiter:
            async def acquire(self):
                return None

        monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: _NoopLimiter())

        # Case 1: count_tokens reports 1100 (>= 1024) -> Spanish creates cache instead of being skipped
        mock_client = MagicMock()
        mock_client.models.count_tokens.return_value = SimpleNamespace(total_tokens=1100)
        mock_client.caches.create.return_value = SimpleNamespace(
            name="cachedContents/es-eligible",
            expire_time=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

        meta_es = {
            "show_name": "BorderlineEsShow",
            "target_language": "Spanish",
            "glossary": {"terms": []},
            "context_guide": "",
        }
        c_es, _ = await get_or_create_cache_async(
            meta_es, model_name, es_instruction, target_language="Spanish", structured=True
        )
        assert c_es == "cachedContents/es-eligible"
        assert mock_client.models.count_tokens.call_count == 1
        assert mock_client.caches.create.call_count == 1

        # Case 2: count_tokens reports 900 (< 1024) -> French skips cleanly without latching cooldown
        mock_client2 = MagicMock()
        mock_client2.models.count_tokens.return_value = SimpleNamespace(total_tokens=900)
        monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client2)

        meta_fr = {
            "show_name": "BorderlineFrShow",
            "target_language": "French",
            "glossary": {"terms": []},
            "context_guide": "",
        }
        c_fr, updated_fr = await get_or_create_cache_async(
            meta_fr, model_name, fr_instruction, target_language="French", structured=True
        )
        assert c_fr is None
        assert mock_client2.models.count_tokens.call_count == 1
        assert mock_client2.caches.create.call_count == 0
        # No 24-hour failure cooldown latched
        assert updated_fr.get("context_cache_slots", {}) == {}
    finally:
        clear_token_count_cache()


