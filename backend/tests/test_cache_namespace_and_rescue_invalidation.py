"""Tests for prompt-family cache slot namespacing, system_instruction fingerprinting,
and single-fallback rescue cache invalidation."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from adk_agents.translator_agent import build_translator_instruction
from services import agent_prompts as ap, agent_workspace as aw
from services.prompt_assembler import compile_bible
from services.runner.requests import RequestsMixin
from utils import storage
from utils.cache_manager import (
    _make_slot_key,
    compute_fingerprint,
    get_or_create_cache,
    get_or_create_cache_async,
    invalidate_cache_slot,
)


# ============================================================================
# 1. Slot key namespacing and translator-vs-rescue isolation
# ============================================================================


def test_make_slot_key_backward_compatible_and_namespaces_non_default_family():
    base = _make_slot_key("gemini-2.5-flash", "Greek", False)
    assert base == "gemini-2.5-flash::Greek::false"
    assert _make_slot_key("gemini-2.5-flash", "Greek", False, prompt_family=None) == base
    assert _make_slot_key("gemini-2.5-flash", "Greek", False, prompt_family="") == base
    assert _make_slot_key("gemini-2.5-flash", "Greek", False, prompt_family="default") == base
    assert _make_slot_key("gemini-2.5-flash", "Greek", False, prompt_family="rescue") == (
        "gemini-2.5-flash::Greek::false::rescue"
    )


def test_translator_and_rescue_unstructured_caches_occupy_distinct_slots_and_remote_handles(monkeypatch):
    """Unstructured translator and rescue callers never reuse each other's cache slots or handles."""
    created_instructions = []
    counter = {"n": 0}
    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)

    mock_client = MagicMock()

    def fake_create(model, config):
        counter["n"] += 1
        created_instructions.append(config.system_instruction)
        return SimpleNamespace(name=f"cachedContents/cache_{counter['n']}", expire_time=future_expiry)

    mock_client.caches.create.side_effect = fake_create
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr(
        "utils.rate_limiter.per_model_rate_limiter.get_limiter",
        lambda _m: MagicMock(),
    )

    glossary = {"terms": [{"term": "Hero", "translation": "Ήρωας"}]}
    context_guide = "Show universe context."
    metadata = {
        "show_name": "IsolationShow",
        "target_language": "Greek",
        "glossary": glossary,
        "context_guide": context_guide,
    }

    translator_inst = build_translator_instruction(
        target_language="Greek",
        glossary=glossary,
        context_guide=context_guide,
        structured=False,
    )
    rescue_inst = ap.static_part(
        "Greek",
        context_guide,
        "",
    )

    trans_cache, metadata = get_or_create_cache(
        metadata,
        "gemini-2.5-flash",
        translator_inst,
        target_language="Greek",
        structured=False,
        min_tokens=0,
    )
    rescue_cache, metadata = get_or_create_cache(
        metadata,
        "gemini-2.5-flash",
        rescue_inst,
        target_language="Greek",
        structured=False,
        min_tokens=0,
        prompt_family="rescue",
    )

    assert trans_cache == "cachedContents/cache_1"
    assert rescue_cache == "cachedContents/cache_2"
    assert trans_cache != rescue_cache
    assert mock_client.caches.create.call_count == 2
    assert created_instructions == [translator_inst, rescue_inst]

    slots = metadata["context_cache_slots"]
    trans_slot = _make_slot_key("gemini-2.5-flash", "Greek", False)
    rescue_slot = _make_slot_key("gemini-2.5-flash", "Greek", False, prompt_family="rescue")
    assert trans_slot in slots
    assert rescue_slot in slots
    assert slots[trans_slot]["name"] == "cachedContents/cache_1"
    assert slots[rescue_slot]["name"] == "cachedContents/cache_2"

    # Subsequent calls hit their own slots without extra remote creates
    trans_again, metadata = get_or_create_cache(
        metadata,
        "gemini-2.5-flash",
        translator_inst,
        target_language="Greek",
        structured=False,
        min_tokens=0,
    )
    rescue_again, metadata = get_or_create_cache(
        metadata,
        "gemini-2.5-flash",
        rescue_inst,
        target_language="Greek",
        structured=False,
        min_tokens=0,
        prompt_family="rescue",
    )
    assert trans_again == "cachedContents/cache_1"
    assert rescue_again == "cachedContents/cache_2"
    assert mock_client.caches.create.call_count == 2

    # Invalidating the rescue slot must not clear the translator slot
    invalidate_cache_slot(
        metadata,
        "gemini-2.5-flash",
        target_language="Greek",
        structured=False,
        stale_cache_name="cachedContents/cache_2",
        prompt_family="rescue",
    )
    assert metadata["context_cache_slots"][rescue_slot]["name"] is None
    assert metadata["context_cache_slots"][trans_slot]["name"] == "cachedContents/cache_1"


@pytest.mark.asyncio
async def test_get_or_create_cache_async_isolates_prompt_families(monkeypatch):
    """Async cache resolution also namespaces slots by prompt_family."""
    counter = {"n": 0}
    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    mock_client = MagicMock()

    def fake_create(model, config):
        counter["n"] += 1
        return SimpleNamespace(name=f"cachedContents/async_{counter['n']}", expire_time=future_expiry)

    mock_client.caches.create.side_effect = fake_create
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)

    from utils.rate_limiter import RateLimiter

    limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda _m: limiter)

    meta = {
        "show_name": "AsyncIsolationShow",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "context_guide": "Guide",
    }

    c1, meta = await get_or_create_cache_async(
        meta, "gemini-2.5-flash", "translator prompt", target_language="Greek", structured=False, min_tokens=0
    )
    c2, meta = await get_or_create_cache_async(
        meta,
        "gemini-2.5-flash",
        "rescue prompt",
        target_language="Greek",
        structured=False,
        min_tokens=0,
        prompt_family="rescue",
    )
    assert c1 == "cachedContents/async_1"
    assert c2 == "cachedContents/async_2"
    assert set(meta["context_cache_slots"].keys()) == {
        "gemini-2.5-flash::Greek::false",
        "gemini-2.5-flash::Greek::false::rescue",
    }


# ============================================================================
# 2. system_instruction fingerprinting & invalidation on rule edits
# ============================================================================


def test_compute_fingerprint_backward_compatible_and_sensitive_to_system_instruction(monkeypatch):
    """Omitting system_instruction preserves legacy bible_fp; editing system_instruction changes fingerprint and recreates cache."""
    glossary = {"terms": [{"term": "Hero", "translation": "Ήρωας"}]}
    context_guide = "Unchanged context guide."

    fp_legacy = compute_fingerprint(glossary, context_guide)
    fp_none = compute_fingerprint(glossary, context_guide, system_instruction=None)
    assert fp_legacy == fp_none

    fp_v1 = compute_fingerprint(
        glossary,
        context_guide,
        model_name="gemini-2.5-flash",
        target_language="Greek",
        structured=False,
        system_instruction="Rule v1: keep single line.",
    )
    fp_v2 = compute_fingerprint(
        glossary,
        context_guide,
        model_name="gemini-2.5-flash",
        target_language="Greek",
        structured=False,
        system_instruction="Rule v2: allow subtle emphasis.",
    )
    assert fp_v1 != fp_v2
    assert fp_v1 != compute_fingerprint(
        glossary,
        context_guide,
        model_name="gemini-2.5-flash",
        target_language="Greek",
        structured=False,
    )

    # Verify get_or_create_cache deletes old remote cache and creates a new one on system_instruction edit
    deleted = []
    counter = {"n": 0}
    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    mock_client = MagicMock()
    mock_client.caches.delete.side_effect = lambda name: deleted.append(name)

    def fake_create(model, config):
        counter["n"] += 1
        return SimpleNamespace(name=f"cachedContents/rule_{counter['n']}", expire_time=future_expiry)

    mock_client.caches.create.side_effect = fake_create
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr(
        "utils.rate_limiter.per_model_rate_limiter.get_limiter",
        lambda _m: MagicMock(),
    )

    meta = {
        "show_name": "RuleEditShow",
        "target_language": "Greek",
        "glossary": glossary,
        "context_guide": context_guide,
    }
    c1, meta = get_or_create_cache(
        meta,
        "gemini-2.5-flash",
        "Rule v1: keep single line.",
        target_language="Greek",
        structured=False,
        min_tokens=0,
    )
    c2, meta = get_or_create_cache(
        meta,
        "gemini-2.5-flash",
        "Rule v2: allow subtle emphasis.",
        target_language="Greek",
        structured=False,
        min_tokens=0,
    )
    assert c1 == "cachedContents/rule_1"
    assert c2 == "cachedContents/rule_2"
    assert deleted == ["cachedContents/rule_1"]
    assert meta["context_cache_fingerprint"] == fp_v2


def test_compile_bible_fingerprint_changes_when_instruction_changes(monkeypatch):
    meta = {
        "target_language": "Greek",
        "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
        "context_guide": "Guide",
    }
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda _p: meta)
    monkeypatch.setattr("services.prompt_assembler.build_translator_instruction", lambda *a, **k: "Instruction A")
    bible_a = compile_bible("ProjA", meta, "gemini-2.5-flash", target_language="Greek")

    monkeypatch.setattr("services.prompt_assembler.build_translator_instruction", lambda *a, **k: "Instruction B")
    bible_b = compile_bible("ProjA", meta, "gemini-2.5-flash", target_language="Greek")

    assert bible_a.fingerprint != bible_b.fingerprint


# ============================================================================
# 3. RequestsMixin._api_call and _rescue stale-cache invalidation
# ============================================================================


def test_requests_mixin_api_call_forwards_on_cache_invalidated(monkeypatch):
    captured = {}

    async def fake_generate(model, prompt, **kwargs):
        captured["model"] = model
        captured["prompt"] = prompt
        captured.update(kwargs)
        return "1| Γεια"

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    mixin = RequestsMixin()
    monkeypatch.setattr(mixin, "_get_gemini_api_key", lambda: "test-key")
    callback = MagicMock()

    reply = mixin._api_call(
        "gemini-2.5-flash",
        "1| Hello",
        "ShowA",
        "S01E01",
        system_instruction="Static rescue instructions",
        cache_name="cachedContents/rescue-1",
        on_cache_invalidated=callback,
    )

    assert not reply.failure
    assert captured["on_cache_invalidated"] is callback


def test_requests_mixin_rescue_single_fallback_across_chunks_and_after_block_splits(monkeypatch, tmp_path):
    """A stale rescue cache on chunk 1 invalidates once, persists the cleared rescue slot,
    and runs all remaining chunks and _after_block split pieces uncached."""
    project_name = "RescueStaleFallbackShow"
    model_name = "gemini-2.5-flash"
    future_expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    translator_slot = _make_slot_key(model_name, "Greek", False)
    rescue_slot = _make_slot_key(model_name, "Greek", False, prompt_family="rescue")
    static_inst = "Static rescue instructions"
    rescue_fp = compute_fingerprint(
        {"terms": []},
        "Guide",
        model_name=model_name,
        target_language="Greek",
        structured=False,
        system_instruction=static_inst,
    )

    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": []},
            "context_guide": "Guide",
            "context_cache_name": "cachedContents/rescue-expired",
            "context_cache_fingerprint": rescue_fp,
            "context_cache_expiry": future_expiry,
            "context_cache_slots": {
                translator_slot: {
                    "name": "cachedContents/translator-untouched",
                    "fingerprint": "trans_fp",
                    "expiry": future_expiry,
                    "last_used": datetime.now(timezone.utc).isoformat(),
                    "failed_fingerprint": None,
                    "retry_after": None,
                    "non_retryable": False,
                    "last_error": None,
                },
                rescue_slot: {
                    "name": "cachedContents/rescue-expired",
                    "fingerprint": rescue_fp,
                    "expiry": future_expiry,
                    "last_used": datetime.now(timezone.utc).isoformat(),
                    "failed_fingerprint": None,
                    "retry_after": None,
                    "non_retryable": False,
                    "last_error": None,
                },
            },
        },
    )
    monkeypatch.setattr(storage, "load_global_config", lambda: {"context_cache_enabled": True})

    generate_calls = []
    invalidations = []

    async def fake_generate(model, prompt, **kwargs):
        call_idx = len(generate_calls)
        generate_calls.append(
            {
                "model": model,
                "cache_name": kwargs.get("cache_name"),
                "system_instruction": kwargs.get("system_instruction"),
                "has_callback": kwargs.get("on_cache_invalidated") is not None,
            }
        )
        # Call 0 (chunk 1): simulate generate_cached hitting a stale cache error, invoking
        # on_cache_invalidated once, and then returning blocked (empty text + on_blocked)
        # so _after_block splits chunk 1 into rest + risky pieces!
        if call_idx == 0:
            cb = kwargs.get("on_cache_invalidated")
            assert cb is not None
            cb(kwargs["cache_name"])
            invalidations.append(kwargs["cache_name"])
            on_blocked = kwargs.get("on_blocked")
            if on_blocked:
                on_blocked("SAFETY")
            return ""
        # Subsequent calls (split pieces of chunk 1 + chunk 2) succeed uncached
        lines = []
        for line in prompt.splitlines():
            if "|" in line:
                num = line.split("|", 1)[0].strip()
                if num.isdigit():
                    lines.append(f"{num}| Μετάφραση {num}")
        return "\n".join(lines) or "1| Μετάφραση"

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    import threading

    class DummyRescueRunner(RequestsMixin):
        def __init__(self):
            self.config = {"engine": "claude", "chunk_lines": 2}
            self.stop_event = threading.Event()
            self.lock = threading.Lock()
            self.session = {"calls": 0, "tokens_in": 0, "tokens_out": 0}
            self.procs = {}
            self.consecutive_errors = 0

        def log(self, *a, **k):
            pass

        def _exe(self):
            return "claude"

        def _models(self):
            return []

        def _available(self, _m):
            return False

        def _touch_pid(self):
            pass

        def _still_mine(self, *a, **k):
            return True

        def _recovered(self, *a, **k):
            pass

        def _get_gemini_api_key(self):
            return "test-key"

        def _rescue_target(self, project, model):
            return f"api:{model_name}"

        def _summary(self, folder):
            return ""

        def _chunks(self, todo, size):
            return [todo[:2], todo[2:]]

        def _chunk(self, lane, target, folder, title, ctx, units, by_id, chunk, code, needs, current, **kwargs):
            def build(piece_units, _first):
                body = "\n".join(f"{u.id}| {u.text}" for u in piece_units)
                return f"{ctx['static']}\n\n{body}"

            res = self._ask(
                lane,
                target,
                build,
                chunk,
                folder,
                title,
                kwargs["project"],
                kwargs["episode"],
                kwargs["tokens"],
                start=kwargs.get("start"),
            )
            return res is not None

    # Chunk 1 has a safe line + a sensitive line (trips SENSITIVE split in _after_block);
    # Chunk 2 has a third line.
    u1 = aw.Unit(id=1, cues=[0], kind="dialogue", start_ms=1000, end_ms=2000, text="Hello friend", speaker="")
    u2 = aw.Unit(id=2, cues=[1], kind="dialogue", start_ms=2000, end_ms=3000, text="I will kill the beast", speaker="")
    u3 = aw.Unit(id=3, cues=[2], kind="dialogue", start_ms=3000, end_ms=4000, text="Good morning", speaker="")
    units = [u1, u2, u3]

    runner = DummyRescueRunner()
    ok = runner._rescue(
        lane=0,
        model="cli-model",
        folder=Path(tmp_path),
        title=f"{project_name} — S01E01",
        ctx={"whole": False, "static": static_inst},
        units=units,
        by_id={u.id: u for u in units},
        refused={1, 2, 3},
        code="el",
        needs=lambda u, cur: True,
        current=lambda: {},
        tokens=[0, 0],
        project=project_name,
        episode="S01E01",
    )

    assert ok is True
    # Call 0: chunk 1 with expired rescue cache -> triggers invalidation once, then splits via _after_block
    # Call 1: split piece 1 (rest) -> uncached
    # Call 2: split piece 2 (risky) -> uncached
    # Call 3: chunk 2 -> uncached
    assert len(generate_calls) == 4
    assert invalidations == ["cachedContents/rescue-expired"]

    assert generate_calls[0]["cache_name"] == "cachedContents/rescue-expired"
    assert generate_calls[0]["has_callback"] is True
    for call in generate_calls[1:]:
        assert call["cache_name"] is None
        assert call["system_instruction"] == static_inst
        assert call["has_callback"] is False

    # Persisted project metadata has the rescue slot cleared and the translator slot untouched
    persisted = storage.load_project_metadata(project_name)
    assert persisted["context_cache_slots"][rescue_slot]["name"] is None
    assert persisted["context_cache_slots"][rescue_slot]["expiry"] is None
    assert persisted["context_cache_slots"][translator_slot]["name"] == "cachedContents/translator-untouched"
