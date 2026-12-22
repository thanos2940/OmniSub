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

    async def fake_persist_cache_metadata_async(project, meta):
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
    """Multi-scene comparison retranslation with >60 glossary terms constructs Matcher only once."""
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

    assert matcher_inits == 1
