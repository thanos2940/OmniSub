"""Tests for routing targeted and comparison retranslation through PromptAssembler and context caching."""

import inspect
from copy import deepcopy
from unittest.mock import MagicMock

import pytest


def _make_glossary(n_terms: int):
    return {
        "terms": [
            {"term": f"Term{i}", "translation": f"Όρος{i}", "type": "character"}
            for i in range(n_terms)
        ]
    }


def _make_cues(n: int, *, pause_every: int = 20, pause_ms: int = 4000):
    rows = []
    t_ms = 0
    for i in range(n):
        if i > 0 and i % pause_every == 0:
            t_ms += pause_ms
        start_ms = t_ms
        end_ms = t_ms + 1500
        t_ms = end_ms + 200
        sh, rem = divmod(start_ms // 1000, 3600)
        sm, ss = divmod(rem, 60)
        eh, erem = divmod(end_ms // 1000, 3600)
        em, es = divmod(erem, 60)
        rows.append({
            "index": i + 1,
            "timecode": f"{sh:02d}:{sm:02d}:{ss:02d},{start_ms % 1000:03d} --> {eh:02d}:{em:02d}:{es:02d},{end_ms % 1000:03d}",
            "original": f"Dialogue line {i + 1}.",
            "translated": f"Παλιά γραμμή {i + 1}.",
            "translations": {"el": f"Παλιά γραμμή {i + 1}."},
        })
    return rows


@pytest.mark.asyncio
async def test_targeted_retranslation_uses_prompt_assembler_context_cache_single_load_and_tm_writeback(monkeypatch):
    """Targeted retranslation compiles bible once, reuses explicit cache across scenes/episodes,
    loads each episode once, skips passthrough/blank cues, and writes back to TM."""
    from services.translation import batch_runner
    from utils import storage
    from utils.jobs_manager import jobs

    proj_meta = {
        "show_name": "WesternDrama",
        "origin_country": "US",
        "original_language": "en",
        "target_language": "Greek",
        "glossary": _make_glossary(70),
        "context_guide": "A gritty western drama.",
        "settings": {"temperature": 0.2},
    }

    ep1_cues = [
        {"index": 1, "original": "{\\an8}SIGN TITLE", "translated": "{\\an8}SIGN TITLE",
         "timecode": "00:00:01,000 --> 00:00:02,000", "_ass": {"translatable": False, "style": "Signs"}},
        {"index": 2, "original": "   ", "translated": "",
         "timecode": "00:00:02,100 --> 00:00:02,500"},
        {"index": 3, "original": "Look out for Term5!", "translated": "Πρόσεχε τον Παλιό!",
         "translations": {"el": "Πρόσεχε τον Παλιό!"}, "from_tm": True,
         "timecode": "00:00:03,000 --> 00:00:04,000"},
    ]
    ep2_cues = [
        {"index": 1, "original": "Term5 rides again.", "translated": "Ο Παλιός επιστρέφει.",
         "translations": {"el": "Ο Παλιός επιστρέφει."},
         "timecode": "00:00:01,000 --> 00:00:02,000"},
    ]
    ep_store = {"S01E01": deepcopy(ep1_cues), "S01E02": deepcopy(ep2_cues)}
    load_counts = {"S01E01": 0, "S01E02": 0}
    saved_episodes = {}

    def fake_load_episode(project, ep_name):
        load_counts[ep_name] += 1
        return {"data": ep_store[ep_name]}

    def fake_save_episode(project, ep_name, data, meta=None):
        saved_episodes[ep_name] = deepcopy(data)

    cache_create_calls = []

    async def fake_get_or_create_cache_async(meta, model_name, instruction, **kwargs):
        cache_create_calls.append({"model": model_name, "instruction": instruction, "kwargs": kwargs})
        return "cachedContents/retrans-123", {**meta, "context_cache_name": "cachedContents/retrans-123"}

    async def fake_persist_cache_metadata_async(project, meta):
        return None

    generate_calls = []

    async def fake_generate(**kwargs):
        generate_calls.append(kwargs)
        return '{"lines": [{"i": 1, "t": "Νέα μετάφραση Όρος5"}]}'

    vocab_calls = []

    def fake_project_vocabulary(project_name):
        vocab_calls.append(project_name)
        return {"term5"}

    filter_vocab_seen = []
    filter_matchers_seen = []
    orig_filter = batch_runner.filter_glossary_for_chunk

    def spy_filter(glossary, lines, vocab=None, matcher=None):
        filter_vocab_seen.append(vocab)
        filter_matchers_seen.append(matcher)
        return orig_filter(glossary, lines, vocab=vocab, matcher=matcher)

    writeback_calls = []

    def fake_writeback(cues, **kwargs):
        writeback_calls.append((deepcopy(cues), kwargs))
        return MagicMock(error=None, stored_count=1, candidate_count=1, total_cues=len(cues))

    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "list_episodes", lambda p: ["S01E01", "S01E02"])
    monkeypatch.setattr(storage, "load_episode", fake_load_episode)
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", fake_save_episode)
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"context_cache_enabled": True, "character_profiles_enabled": False, "tm_enabled": True},
    )
    monkeypatch.setattr("utils.cache_manager.get_or_create_cache_async", fake_get_or_create_cache_async)
    monkeypatch.setattr("utils.cache_manager.persist_cache_metadata_async", fake_persist_cache_metadata_async)
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr("utils.glossary_judgment.project_vocabulary", fake_project_vocabulary)
    monkeypatch.setattr(batch_runner, "filter_glossary_for_chunk", spy_filter)
    monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", lambda *a, **k: None)
    monkeypatch.setattr("services.tm_policy.writeback_filtered_translations", fake_writeback)

    jobs["j_tgt_cache"] = MagicMock(cancelled=False)
    try:
        await batch_runner._process_targeted_retranslation("j_tgt_cache", "WesternDrama", ["Term5"], "gemini-2.5-flash")
    finally:
        jobs.pop("j_tgt_cache", None)

    # 1. Each episode loaded exactly once
    assert load_counts == {"S01E01": 1, "S01E02": 1}

    # 2. Explicit context cache created once and reused across both episodes
    assert len(cache_create_calls) == 1
    assert cache_create_calls[0]["kwargs"]["japanese_work"] is False
    assert "honorific" not in cache_create_calls[0]["instruction"].lower()
    assert len(generate_calls) == 2
    assert all(c["cache_name"] == "cachedContents/retrans-123" for c in generate_calls)
    assert all(c["role"] == "translation" for c in generate_calls)

    # 3. Non-Japanese work omits honorific rules in system_instruction
    assert all("honorific" not in (c["system_instruction"] or "").lower() for c in generate_calls)

    # 4. project_vocabulary and Matcher loaded/built once and reused across filter_glossary_for_chunk calls
    assert vocab_calls == ["WesternDrama"]
    assert filter_vocab_seen == [{"term5"}, {"term5"}]
    assert len(filter_matchers_seen) == 2
    assert filter_matchers_seen[0] is not None
    assert filter_matchers_seen[0] is filter_matchers_seen[1]

    # 5. ASS passthrough and blank cues excluded from prompt and untouched on save
    assert "SIGN TITLE" not in generate_calls[0]["prompt"]
    assert "1| Look out for Term5!" in generate_calls[0]["prompt"]
    assert "2| " not in generate_calls[0]["prompt"]
    assert saved_episodes["S01E01"][0]["original"] == ep1_cues[0]["original"]
    assert saved_episodes["S01E01"][0]["translated"] == ep1_cues[0]["translated"]
    assert saved_episodes["S01E01"][0]["_ass"] == ep1_cues[0]["_ass"]
    assert "translations" not in saved_episodes["S01E01"][0]
    assert saved_episodes["S01E01"][1]["original"] == ep1_cues[1]["original"]
    assert saved_episodes["S01E01"][1]["translated"] == ep1_cues[1]["translated"]
    assert saved_episodes["S01E01"][2]["translated"] == "Νέα μετάφραση Όρος5"
    assert "from_tm" not in saved_episodes["S01E01"][2]

    # 6. TM writeback called once per affected episode
    assert len(writeback_calls) == 2
    assert [kw["episode_name"] for _, kw in writeback_calls] == ["S01E01", "S01E02"]


@pytest.mark.asyncio
async def test_comparison_retranslation_whole_episode_and_scene_fallback_with_passthrough_and_no_tm(monkeypatch):
    """Comparison retranslation uses whole-episode mode within whole_episode_max_cues,
    falls back to scene mode above the cap, filters passthrough/blank cues, writes only
    to comparison_key, and never writes to TM."""
    from services.translation import batch_runner
    from utils import storage
    from utils.jobs_manager import jobs

    proj_meta = {
        "show_name": "CompShow",
        "origin_country": "US",
        "original_language": "en",
        "target_language": "Greek",
        "glossary": _make_glossary(65),
        "context_guide": "Show guide",
    }

    cues = [
        {"index": 1, "original": "{\\pos(100,50)}LOGO", "translated": "{\\pos(100,50)}LOGO",
         "timecode": "00:00:01,000 --> 00:00:02,000", "_ass": {"translatable": False}},
        {"index": 2, "original": "", "translated": "",
         "timecode": "00:00:02,500 --> 00:00:03,000"},
        {"index": 3, "original": "Hello Term5!", "translated": "Existing 1",
         "translations": {"el": "Existing 1"}, "timecode": "00:00:03,100 --> 00:00:04,000"},
        {"index": 4, "original": "Goodbye Term5!", "translated": "Existing 2",
         "translations": {"el": "Existing 2"}, "timecode": "00:00:10,000 --> 00:00:11,000"},
    ]

    saved_data = {}
    generate_calls = []
    writeback_called = False

    def fake_writeback(*args, **kwargs):
        nonlocal writeback_called
        writeback_called = True
        return MagicMock(error=None, stored_count=0)

    async def fake_generate(**kwargs):
        generate_calls.append(kwargs)
        # Return translations for all numbered cues in prompt
        if "2| Goodbye Term5!" in kwargs["prompt"]:
            return '{"lines": [{"i": 1, "t": "Γεια Όρος5!"}, {"i": 2, "t": "Αντίο Όρος5!"}]}'
        return '{"lines": [{"i": 1, "t": "Σκηνή Όρος5"}]}'

    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": deepcopy(cues)})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda p, e, d, m=None: saved_data.setdefault("whole", deepcopy(d)))
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"context_cache_enabled": False, "character_profiles_enabled": False, "whole_episode_max_cues": 10},
    )
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr("services.tm_policy.writeback_filtered_translations", fake_writeback)

    jobs["j_cmp_whole"] = MagicMock(cancelled=False)
    try:
        await batch_runner._process_retranslation_for_comparison(
            "j_cmp_whole", "CompShow", "S01E01", "Greek", "gemini-2.5-flash", "cmp_model_b"
        )
    finally:
        jobs.pop("j_cmp_whole", None)

    # Whole-episode mode: 1 LLM call for 2 translatable cues (passthrough + blank excluded)
    assert len(generate_calls) == 1
    assert "LOGO" not in generate_calls[0]["prompt"]
    assert "1| Hello Term5!" in generate_calls[0]["prompt"]
    assert "2| Goodbye Term5!" in generate_calls[0]["prompt"]
    # Uncached fallback with >60 terms includes full priority glossary block
    assert "Priority glossary for this scene:" in generate_calls[0]["prompt"]
    assert "Term5 -> Όρος5" in generate_calls[0]["prompt"]
    # Non-Japanese work omits honorifics
    assert "honorific" not in (generate_calls[0]["system_instruction"] or "").lower()
    # Passthrough and blank rows untouched; primary translated untouched; only comparison_key written
    res = saved_data["whole"]
    assert res[0] == cues[0]
    assert res[1] == cues[1]
    assert res[2]["translated"] == "Existing 1"
    assert res[2]["comparisons"]["cmp_model_b"] == "Γεια Όρος5!"
    assert res[3]["translated"] == "Existing 2"
    assert res[3]["comparisons"]["cmp_model_b"] == "Αντίο Όρος5!"
    # Never pollutes TM
    assert writeback_called is False

    # Now verify scene fallback when translatable cues exceed whole_episode_max_cues
    generate_calls.clear()
    multi_scene_cues = _make_cues(24, pause_every=12, pause_ms=4000)
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": deepcopy(multi_scene_cues)})
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {
            "context_cache_enabled": False,
            "character_profiles_enabled": False,
            "whole_episode_max_cues": 10,
            "max_lines_per_scene": 12,
            "macro_chunking": False,
        },
    )
    jobs["j_cmp_scenes"] = MagicMock(cancelled=False)
    try:
        await batch_runner._process_retranslation_for_comparison(
            "j_cmp_scenes", "CompShow", "S01E01", "Greek", "gemini-2.5-flash", "cmp_scenes"
        )
    finally:
        jobs.pop("j_cmp_scenes", None)

    # 24 cues (> whole_episode_max_cues=10) split into 2 scenes -> 2 scene calls
    assert len(generate_calls) == 2


@pytest.mark.asyncio
async def test_retranslation_stale_cache_invalidation_falls_back_to_uncached(monkeypatch):
    """When context cache expires mid-job, on_cache_invalidated invalidates the slot and retries uncached."""
    from services.translation import batch_runner
    from utils import storage
    from utils.jobs_manager import jobs

    proj_meta = {
        "show_name": "StaleCacheShow",
        "target_language": "Greek",
        "glossary": _make_glossary(65),
        "context_guide": "Guide",
    }
    cues = [
        {"index": 1, "original": "Hello Term5!", "translated": "Old", "timecode": "00:00:01,000 --> 00:00:02,000"},
    ]

    invalidated_slots = []
    generate_calls = []

    async def fake_get_or_create_cache_async(meta, model_name, instruction, **kwargs):
        return "cachedContents/expired-1", {**meta, "context_cache_name": "cachedContents/expired-1"}

    async def fake_persist_cache_metadata_async(project, meta, **_kwargs):
        return None

    def fake_invalidate_cache_slot(meta, model_name, **kwargs):
        invalidated_slots.append((model_name, kwargs.get("stale_cache_name")))

    async def fake_generate(**kwargs):
        generate_calls.append(kwargs)
        if kwargs.get("cache_name"):
            raise RuntimeError("404 NOT_FOUND: CachedContent cachedContents/expired-1 not found")
        return '{"lines": [{"i": 1, "t": "Γεια Όρος5!"}]}'

    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": deepcopy(cues)})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"context_cache_enabled": True, "character_profiles_enabled": False},
    )
    monkeypatch.setattr("utils.cache_manager.get_or_create_cache_async", fake_get_or_create_cache_async)
    monkeypatch.setattr("utils.cache_manager.persist_cache_metadata_async", fake_persist_cache_metadata_async)
    monkeypatch.setattr("utils.cache_manager.invalidate_cache_slot", fake_invalidate_cache_slot)
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    jobs["j_stale"] = MagicMock(cancelled=False)
    try:
        await batch_runner._process_retranslation_for_comparison(
            "j_stale", "StaleCacheShow", "S01E01", "Greek", "gemini-2.5-flash", "cmp_stale"
        )
    finally:
        jobs.pop("j_stale", None)

    assert len(generate_calls) == 2
    assert generate_calls[0]["cache_name"] == "cachedContents/expired-1"
    assert generate_calls[1]["cache_name"] is None
    assert invalidated_slots == [("gemini-2.5-flash", "cachedContents/expired-1")]
    # Initial cached call sent reminder-only priority block; stale-cache retry rebuilt full definitions
    assert "Term5 -> Όρος5" not in generate_calls[0]["prompt"]
    assert "Priority glossary for this scene:" in generate_calls[1]["prompt"]
    assert "Term5 -> Όρος5" in generate_calls[1]["prompt"]


@pytest.mark.asyncio
async def test_targeted_retranslation_stale_cache_retry_rebuilds_full_glossary_definitions(monkeypatch):
    """Targeted retranslation stale-cache retry rebuilds priority_block with full definitions on >60-term shows."""
    from services.translation import batch_runner
    from utils import storage
    from utils.jobs_manager import jobs

    proj_meta = {
        "show_name": "StaleTargetedShow",
        "origin_country": "US",
        "original_language": "en",
        "target_language": "Greek",
        "glossary": _make_glossary(65),
        "context_guide": "Guide",
    }
    cues = [
        {"index": 1, "original": "Hello Term5!", "translated": "Old", "timecode": "00:00:01,000 --> 00:00:02,000"},
    ]

    generate_calls = []

    async def fake_get_or_create_cache_async(meta, model_name, instruction, **kwargs):
        return "cachedContents/expired-tgt", {**meta, "context_cache_name": "cachedContents/expired-tgt"}

    async def fake_persist_cache_metadata_async(project, meta):
        return None

    async def fake_generate(**kwargs):
        generate_calls.append(kwargs)
        if kwargs.get("cache_name"):
            raise RuntimeError("404 NOT_FOUND: CachedContent cachedContents/expired-tgt not found")
        return '{"lines": [{"i": 1, "t": "Γεια Όρος5!"}]}'

    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "list_translated_episodes", lambda p: ["S01E01"])
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": deepcopy(cues)})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"context_cache_enabled": True, "character_profiles_enabled": False, "tm_enabled": False},
    )
    monkeypatch.setattr("utils.cache_manager.get_or_create_cache_async", fake_get_or_create_cache_async)
    monkeypatch.setattr("utils.cache_manager.persist_cache_metadata_async", fake_persist_cache_metadata_async)
    monkeypatch.setattr("utils.cache_manager.invalidate_cache_slot", lambda *a, **k: None)
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", lambda *a, **k: None)

    jobs["j_tgt_stale"] = MagicMock(cancelled=False)
    try:
        await batch_runner._process_targeted_retranslation("j_tgt_stale", "StaleTargetedShow", ["Term5"], "gemini-2.5-flash")
    finally:
        jobs.pop("j_tgt_stale", None)

    assert len(generate_calls) == 2
    assert generate_calls[0]["cache_name"] == "cachedContents/expired-tgt"
    assert "Term5 -> Όρος5" not in generate_calls[0]["prompt"]
    assert generate_calls[1]["cache_name"] is None
    assert "Priority glossary for this scene:" in generate_calls[1]["prompt"]
    assert "Term5 -> Όρος5" in generate_calls[1]["prompt"]


@pytest.mark.asyncio
async def test_retranslate_single_line_uses_prompt_assembler_usage_ctx_active_cache_and_japanese_gating(
    monkeypatch, tmp_path
):
    """retranslate_single_line routes through compile_bible, assemble_scene_request, and llm_factory.generate,
    sets/resets usage_ctx with lane='retranslate_line', omits priority_block for <=60 terms, respects japanese_work=False,
    and reuses an existing active cache without creating a cold cache."""
    import json
    from datetime import datetime, timedelta, timezone
    from adk_agents.translator_agent import build_translator_instruction
    from routers import episodes
    from services import prompt_assembler
    from utils.cache_manager import compute_fingerprint
    from utils.structured_output import SceneTranslationResponse, use_structured_output
    from utils.telemetry import usage_ctx
    from utils.translation_rules import _japanese_names_greek_rule

    glossary = _make_glossary(10)
    model_name = "gemini-2.5-flash"
    structured = use_structured_output(model_name)
    fp = compute_fingerprint(
        glossary,
        "Western crime drama.",
        model_name=model_name,
        target_language="Greek",
        structured=structured,
        japanese_work=False,
        system_instruction=build_translator_instruction(
            "Greek", glossary, "Western crime drama.", structured=structured, japanese_work=False,
        ),
    )
    future_expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    proj_meta = {
        "show_name": "WesternLineShow",
        "origin_country": "US",
        "original_language": "en",
        "target_language": "Greek",
        "glossary": glossary,
        "context_guide": "Western crime drama.",
        "context_cache_slots": {
            f"{model_name}::Greek::{'true' if structured else 'false'}": {
                "name": "cachedContents/existing-warm-1",
                "fingerprint": fp,
                "expiry": future_expiry,
            }
        },
    }

    ep_dir = tmp_path / "S01E01"
    ep_dir.mkdir()
    cues = [
        {"original": "Watch out for Term5!", "translated": "Παλιά γραμμή"},
    ]

    compile_calls = []
    assemble_calls = []
    generate_calls = []
    observed_ctx = []

    orig_compile = prompt_assembler.compile_bible
    orig_assemble = prompt_assembler.assemble_scene_request

    def spy_compile(*args, **kwargs):
        compile_calls.append((args, kwargs))
        return orig_compile(*args, **kwargs)

    def spy_assemble(*args, **kwargs):
        assemble_calls.append((args, kwargs))
        return orig_assemble(*args, **kwargs)

    async def fake_generate(**kwargs):
        observed_ctx.append(usage_ctx.get())
        generate_calls.append(kwargs)
        return '<think>reasoning</think>{"lines": [{"i": 1, "t": "Πρόσεχε τον Όρος5!"}]}'

    def fail_cold_cache(*args, **kwargs):
        raise AssertionError("retranslate_single_line must never create a cold cache")

    monkeypatch.setattr(episodes, "validate_llm_access", lambda: None)
    monkeypatch.setattr("services.agy_llm.agent_mode", lambda: False)
    monkeypatch.setattr(episodes.storage, "episode_dir", lambda p, e: ep_dir)
    monkeypatch.setattr(episodes.storage, "load_episode", lambda p, e: {"data": deepcopy(cues)})
    monkeypatch.setattr(episodes.storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(episodes.storage, "load_resolved_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(episodes.storage, "load_global_config", lambda: {"context_cache_enabled": True})
    monkeypatch.setattr(episodes.storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(episodes.storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(prompt_assembler, "compile_bible", spy_compile)
    monkeypatch.setattr(prompt_assembler, "assemble_scene_request", spy_assemble)
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr("utils.cache_manager.get_or_create_cache", fail_cold_cache)
    monkeypatch.setattr("utils.cache_manager.get_or_create_cache_async", fail_cold_cache)

    assert usage_ctx.get() is None
    resp = await episodes.retranslate_single_line(
        "WesternLineShow",
        "S01E01",
        {"line_index": 0, "model": model_name},
    )
    body = json.loads(resp.body.decode("utf-8"))

    assert body["status"] == "success"
    assert body["translated"] == "Πρόσεχε τον Όρος5!"
    assert len(compile_calls) == 1
    assert compile_calls[0][1]["explicit_cache"] is True
    assert len(assemble_calls) == 1
    assert len(generate_calls) == 1
    assert generate_calls[0]["cache_name"] == "cachedContents/existing-warm-1"
    assert generate_calls[0]["response_schema"] is SceneTranslationResponse
    assert "Priority glossary" not in generate_calls[0]["prompt"]
    assert _japanese_names_greek_rule("Greek") not in generate_calls[0]["system_instruction"]
    assert observed_ctx == [{"project": "WesternLineShow", "episode": "S01E01", "lane": "retranslate_line"}]
    # usage_ctx must be reset after the call
    assert usage_ctx.get() is None

    # Also verify cold-cache creation is skipped when no active cache exists, and usage_ctx resets on error
    uncached_meta = {k: v for k, v in proj_meta.items() if k != "context_cache_slots"}
    monkeypatch.setattr(episodes.storage, "load_project_metadata", lambda p: uncached_meta)
    monkeypatch.setattr(episodes.storage, "load_resolved_project_metadata", lambda p: uncached_meta)

    async def failing_generate(**kwargs):
        assert usage_ctx.get() == {"project": "WesternLineShow", "episode": "S01E01", "lane": "retranslate_line"}
        assert kwargs["cache_name"] is None
        raise RuntimeError("boom")

    monkeypatch.setattr("adk_agents.llm_factory.generate", failing_generate)
    with pytest.raises(RuntimeError, match="boom"):
        await episodes.retranslate_single_line("WesternLineShow", "S01E01", {"line_index": 0, "model": model_name})
    assert usage_ctx.get() is None


@pytest.mark.asyncio
async def test_batch_runner_and_worker_pass_japanese_work_false_and_cached_uncached_match(monkeypatch, tmp_path):
    """batch_runner, translation_item_worker, and _resolve_translator_instruction align japanese_work=False
    so cached and uncached prompts match byte-for-byte and omit _japanese_names_greek_rule."""
    from types import SimpleNamespace
    from adk_agents.translation_pipeline import create_translation_pipeline
    from adk_agents.translator_agent import build_translator_instruction
    from services.translation import batch_runner
    from services.translation.atomic_runner import _resolve_translator_instruction
    from services.worker import translation_item_worker as worker_mod
    from utils import storage
    from utils.jobs_manager import jobs
    from utils.translation_rules import _japanese_names_greek_rule

    jp_rule = _japanese_names_greek_rule("Greek")
    assert jp_rule

    # 1. _resolve_translator_instruction strips Japanese-name rule when japanese_work=False
    #    and matches cached build_translator_instruction(..., japanese_work=False) byte-for-byte.
    glossary = _make_glossary(10)
    stale_jp_agent = create_translation_pipeline(
        project_name="WesternShow",
        target_language="Greek",
        glossary=glossary,
        context_guide="Western drama.",
        translator_model="gemini-2.5-flash",
        skip_glossary_step=True,
        japanese_work=True,
    )
    assert jp_rule in stale_jp_agent.instruction

    uncached_resolved = _resolve_translator_instruction(
        stale_jp_agent,
        target_language="Greek",
        glossary=glossary,
        context_guide="Western drama.",
        model_name="gemini-2.5-flash",
        japanese_work=False,
    )
    cached_instruction = build_translator_instruction(
        target_language="Greek",
        glossary=glossary,
        context_guide="Western drama.",
        structured=True,
        japanese_work=False,
    )
    assert jp_rule not in uncached_resolved
    assert uncached_resolved == cached_instruction

    # 2. batch_runner._process_batch_translation passes japanese_work=False for non-Japanese metadata
    non_jp_meta = {
        "show_name": "BreakingShow",
        "origin_country": "US",
        "original_language": "en",
        "target_language": "Greek",
        "glossary": glossary,
        "context_guide": "US drama.",
    }
    pipeline_calls = []

    def spy_pipeline(**kwargs):
        pipeline_calls.append(kwargs)
        return SimpleNamespace(instruction="stub")

    monkeypatch.setattr(storage, "load_project_metadata", lambda p: non_jp_meta)
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "episode_has_target", lambda m: False)
    monkeypatch.setattr(storage, "load_global_config", lambda: {"concurrent_scenes": 1})
    monkeypatch.setattr(batch_runner, "create_translation_pipeline", spy_pipeline)

    async def fake_translate_atomic(**kwargs):
        return True

    monkeypatch.setattr(batch_runner, "_translate_episode_atomic", fake_translate_atomic)

    jobs["j_batch_nonjp"] = MagicMock(cancelled=False)
    try:
        await batch_runner._process_batch_translation(
            "j_batch_nonjp", "BreakingShow", ["S01E01"], "gemini-2.5-flash", enhance_glossary_flag=False
        )
    finally:
        jobs.pop("j_batch_nonjp", None)

    assert len(pipeline_calls) >= 1
    assert all(call.get("japanese_work") is False for call in pipeline_calls)

    # 3. translation_item_worker.process_translation_item passes japanese_work=False to create_translation_pipeline
    from services import queue_service
    from utils.translation_queue import TranslationQueue

    storage.create_project("WorkerWesternShow", deepcopy(non_jp_meta))
    media_file = tmp_path / "WorkerWesternShow - S01E01.mkv"
    media_file.write_bytes(b"fake-mkv")
    src_srt = tmp_path / "WorkerWesternShow - S01E01.en.srt"
    src_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello world\n", encoding="utf-8")
    ep_meta = {
        "arr_media_path": str(media_file),
        "arr_source_path": str(src_srt),
        "has_source_sub": True,
        "line_count": 1,
        "translated": False,
    }
    storage.save_episode(
        "WorkerWesternShow",
        "S01E01",
        [{"index": 1, "original": "Hello world", "timecode": "00:00:01,000 --> 00:00:02,000"}],
        metadata=ep_meta,
    )
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: deepcopy(non_jp_meta))
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: deepcopy(non_jp_meta))
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: deepcopy(ep_meta))

    worker_pipeline_calls = []

    class _StopAtWorkerPipeline(RuntimeError):
        pass

    def spy_worker_pipeline(**kwargs):
        worker_pipeline_calls.append(kwargs)
        raise _StopAtWorkerPipeline("captured")

    async def fake_ensure_context(*args, **kwargs):
        return glossary, "US drama."

    monkeypatch.setattr(worker_mod, "create_translation_pipeline", spy_worker_pipeline)
    monkeypatch.setattr("services.project_bootstrap.ensure_project_context", fake_ensure_context)

    item_id = queue_service.enqueue_translation(
        "WorkerWesternShow", "S01E01", options={"force_new": True, "model": "gemini-2.5-flash"}
    )
    q = TranslationQueue()
    item = q.get_item(item_id)
    try:
        await worker_mod.process_translation_item(q, item, global_config={"concurrent_scenes": 1})
    except _StopAtWorkerPipeline:
        pass
    assert len(worker_pipeline_calls) == 1
    assert worker_pipeline_calls[0]["japanese_work"] is False


@pytest.mark.asyncio
async def test_translate_batch_adk_sends_context_guide_only_in_system_instruction(monkeypatch):
    """translate_batch_adk sends context_guide only in system instructions, never duplicates it in user prompt,
    and forwards glossary_limit=SYSTEM_GLOSSARY_LIMIT and japanese_work."""
    from adk_agents import operations
    from adk_agents.translator_agent import SYSTEM_GLOSSARY_LIMIT
    from utils.translation_rules import _japanese_names_greek_rule

    created_agents = []
    sent_prompts = []

    orig_create = operations.create_translator_agent

    def spy_create(**kwargs):
        agent = orig_create(**kwargs)
        created_agents.append((kwargs, agent))
        return agent

    async def fake_run_adk(agent, prompt, **kwargs):
        sent_prompts.append(prompt)
        return "1| Γεια σου"

    monkeypatch.setattr(operations, "create_translator_agent", spy_create)
    monkeypatch.setattr(operations, "run_adk_agent_rate_limited", fake_run_adk)

    guide = "UNIQUE_CONTEXT_GUIDE_MARKER_XYZ"
    lines, debug = await operations.translate_batch_adk(
        ["Hello"],
        _make_glossary(5),
        "Greek",
        context_guide=guide,
        model_name="gemini-2.5-flash",
        japanese_work=False,
    )

    assert lines == ["Γεια σου"]
    assert len(created_agents) == 1
    kwargs, agent = created_agents[0]
    assert kwargs["glossary_limit"] == SYSTEM_GLOSSARY_LIMIT
    assert kwargs["japanese_work"] is False
    assert kwargs["context_guide"] == guide
    assert guide in agent.instruction
    assert _japanese_names_greek_rule("Greek") not in agent.instruction
    assert len(sent_prompts) == 1
    assert guide not in sent_prompts[0]
    assert "Additional Context" not in sent_prompts[0]
    assert guide not in debug["prompt"]


def test_batch_ops_delegates_without_duplicated_loop():
    """batch_ops.py delegates comparison retranslation to batch_runner with zero duplicated loop logic."""
    from services.translation import batch_ops

    src = inspect.getsource(batch_ops)
    assert "_Runner" not in src
    assert "create_translation_pipeline" not in src
    assert "build_macro_chunks" not in src
    assert "build_scene_ast" not in src
    assert "_shared_process_retranslation_for_comparison" in src


@pytest.mark.asyncio
async def test_glossary_matcher_reused_across_scenes_in_batch_runner(monkeypatch):
    """Multi-scene comparison retranslation with >60 glossary terms shares one Matcher across its scenes; the final
    pass over the whole episode builds its own two (enforcement, validation) once, not per scene."""
    from services.translation import batch_runner
    from utils import storage
    from utils.glossary_judgment import Matcher
    from utils.jobs_manager import jobs

    proj_meta = {
        "show_name": "MatcherReuseShow",
        "origin_country": "US",
        "original_language": "en",
        "target_language": "Greek",
        "glossary": _make_glossary(75),
        "context_guide": "Show guide",
    }
    multi_scene_cues = _make_cues(36, pause_every=12, pause_ms=4000)
    multi_scene_cues[0]["original"] = "Term5 enters the room."
    multi_scene_cues[12]["original"] = "Term10 answers back."
    multi_scene_cues[24]["original"] = "Term20 leaves the stage."

    matcher_inits = 0
    orig_init = Matcher.__init__

    def spy_init(self, *args, **kwargs):
        nonlocal matcher_inits
        matcher_inits += 1
        return orig_init(self, *args, **kwargs)

    async def fake_generate(**kwargs):
        return '{"lines": [{"i": 1, "t": "Μετάφραση"}]}'

    monkeypatch.setattr(Matcher, "__init__", spy_init)
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": deepcopy(multi_scene_cues)})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {
            "context_cache_enabled": False,
            "character_profiles_enabled": False,
            "whole_episode_max_cues": 10,
            "max_lines_per_scene": 12,
            "macro_chunking": False,
        },
    )
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    jobs["j_matcher_reuse"] = MagicMock(cancelled=False)
    try:
        await batch_runner._process_retranslation_for_comparison(
            "j_matcher_reuse", "MatcherReuseShow", "S01E01", "Greek", "gemini-2.5-flash", "cmp_matcher"
        )
    finally:
        jobs.pop("j_matcher_reuse", None)

    assert matcher_inits == 3


@pytest.mark.asyncio
async def test_retranslate_single_line_hits_warm_cache_for_universe_child_project(monkeypatch):
    """retranslate_single_line hits an active warm cache created by atomic_runner/BatchTranslator
    for a Universe child project without creating or deleting any remote cache.
    """
    from datetime import datetime, timedelta, timezone

    from routers import episodes
    from services import agy_llm
    from services.prompt_assembler import compile_bible
    from utils import storage
    from utils.cache_manager import get_or_create_cache_async
    from utils.work_origin import is_japanese_work

    model = "gemini-2.5-flash"
    long_guide = "Shared universe context guide for single-line cache parity. " * 250
    parent_name = "UniverseParentSingleLine"
    child_name = "UniverseChildSingleLine"

    storage.create_project(
        parent_name,
        {
            "show_name": parent_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "ParentLord", "translation": "Άρχοντας", "type": "character"}]},
            "context_guide": long_guide,
        },
    )
    storage.create_project(
        child_name,
        {
            "show_name": child_name,
            "parent_project": parent_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "ChildKnight", "translation": "Ιππότης", "type": "character"}]},
            "context_guide": "Child season notes.",
        },
    )
    storage.save_episode(
        child_name,
        "S01E01",
        [
            {
                "id": "1",
                "start": "00:00:01,000",
                "end": "00:00:02,000",
                "start_ms": 1000,
                "end_ms": 2000,
                "original": "ParentLord commands ChildKnight.",
                "translated": "",
                "translations": {},
            }
        ],
        {},
    )

    future_expiry = datetime.now(timezone.utc) + timedelta(hours=2)
    mock_client = MagicMock()
    created_obj = MagicMock()
    created_obj.name = "cachedContents/universe_child_warm"
    created_obj.expire_time = future_expiry
    mock_client.caches.create.return_value = created_obj

    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: MagicMock())
    monkeypatch.setattr(agy_llm, "agent_mode", lambda: False)
    monkeypatch.setattr(storage, "load_global_config", lambda: {"context_cache_enabled": True})

    # Warm the cache using resolved metadata (as atomic_runner and BatchTranslator do).
    resolved = storage.load_resolved_project_metadata(child_name)
    bible = compile_bible(child_name, resolved, model, target_language="Greek", explicit_cache=True)
    warm_name, _ = await get_or_create_cache_async(
        dict(resolved),
        model,
        bible.system_instruction,
        target_language="Greek",
        structured=bible.structured,
        japanese_work=is_japanese_work(resolved),
        ttl_seconds=7200,
        project_name=child_name,
    )
    assert warm_name == "cachedContents/universe_child_warm"
    assert mock_client.caches.create.call_count == 1

    captured = {}

    async def fake_generate(**kwargs):
        captured.update(kwargs)
        return '{"lines": [{"i": 1, "t": "Ο Άρχοντας διατάζει τον Ιππότη."}]}'

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    resp = await episodes.retranslate_single_line(
        child_name,
        "S01E01",
        {"line_index": 0, "model": model},
    )

    import json
    body = json.loads(resp.body) if hasattr(resp, "body") else resp
    assert body["translated"] == "Ο Άρχοντας διατάζει τον Ιππότη."
    assert captured.get("cache_name") == warm_name
    assert mock_client.caches.create.call_count == 1
    assert mock_client.caches.delete.call_count == 0


@pytest.mark.asyncio
async def test_process_batch_translation_passes_inherited_universe_context_to_shared_agent(monkeypatch):
    """_process_batch_translation loads resolved metadata so create_translation_pipeline
    receives inherited parent Universe glossary terms and context_guide.
    """
    from services.translation import batch_runner
    from utils import storage
    from utils.jobs_manager import jobs

    parent_name = "UniverseParentFallbackADK"
    child_name = "UniverseChildFallbackADK"

    storage.create_project(
        parent_name,
        {
            "show_name": parent_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Shogun", "translation": "Σόγκουν", "type": "title"}]},
            "context_guide": "Parent feudal Japan universe guide.",
        },
    )
    storage.create_project(
        child_name,
        {
            "show_name": child_name,
            "parent_project": parent_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Ronin", "translation": "Ρόνιν", "type": "character"}]},
            "context_guide": "Child arc notes.",
        },
    )
    storage.save_episode(
        child_name,
        "S01E01",
        [{"id": "1", "original": "Shogun and Ronin.", "translated": "", "translations": {}}],
        {},
    )

    captured_pipeline_kwargs = {}

    def fake_create_pipeline(**kwargs):
        captured_pipeline_kwargs.update(kwargs)
        return MagicMock()

    async def fake_translate_atomic(**kwargs):
        return True

    monkeypatch.setattr(batch_runner, "create_translation_pipeline", fake_create_pipeline)
    monkeypatch.setattr(batch_runner, "_translate_episode_atomic", fake_translate_atomic)
    monkeypatch.setattr(storage, "load_global_config", lambda: {})

    job_id = "job_universe_adk_fallback"
    jobs[job_id] = MagicMock(cancelled=False)
    try:
        await batch_runner._process_batch_translation(
            job_id=job_id,
            project_name=child_name,
            episode_names=["S01E01"],
            model="gemini-2.5-flash",
            enhance_glossary_flag=False,
            force=True,
        )
    finally:
        jobs.pop(job_id, None)

    term_names = {t["term"] for t in captured_pipeline_kwargs["glossary"]["terms"]}
    assert {"Shogun", "Ronin"}.issubset(term_names)
    assert "Parent feudal Japan universe guide." in captured_pipeline_kwargs["context_guide"]
    assert "Child arc notes." in captured_pipeline_kwargs["context_guide"]

