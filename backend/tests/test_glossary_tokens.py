"""A long glossary is not repeated in full in every Gemini API request: the translator's instruction keeps up to
SYSTEM_GLOSSARY_LIMIT terms, and past that each batch carries the terms its own lines use."""
from adk_agents.translator_agent import SYSTEM_GLOSSARY_LIMIT, _build_glossary_context, build_translator_instruction
from adk_agents.translation_pipeline import create_translation_pipeline
from utils.translation_memory import build_priority_glossary_block, filter_glossary_for_chunk


def _glossary(n):
    return {"terms": [{"term": f"Name{i}", "translation": f"Όνομα{i}", "type": "character"} for i in range(n)]}


def test_a_short_glossary_stays_in_the_instruction():
    agent = create_translation_pipeline("Show", "Greek", _glossary(10), skip_glossary_step=True)
    assert "Name9|Όνομα9" in agent.instruction


def test_a_long_one_is_left_to_each_batch():
    big = _glossary(SYSTEM_GLOSSARY_LIMIT + 40)
    agent = create_translation_pipeline("Show", "Greek", big, skip_glossary_step=True)
    assert "Name0|" not in agent.instruction and "Priority glossary for this scene" in agent.instruction
    assert len(_build_glossary_context(big, SYSTEM_GLOSSARY_LIMIT)) < len(_build_glossary_context(big)) / 5
    block = build_priority_glossary_block(filter_glossary_for_chunk(big, ["Name7 and Name70 are here."]))
    assert "Name7 -> Όνομα7" in block and "Name70 -> Όνομα70" in block and "Name8 " not in block


def test_the_cached_instruction_keeps_everything():
    # context caching on: the instruction is cached once, and the prompt then names the terms only
    assert "Name99|" in build_translator_instruction("Greek", _glossary(100))
    assert _build_glossary_context(_glossary(100)).count("\n") == 100


def test_build_translator_instruction_glossary_limit_and_positional_compat():
    g60 = _glossary(60)
    g61 = _glossary(61)
    g150 = _glossary(150)

    # Positional args remain backward compatible and default to uncapped
    assert "Name149|Όνομα149" in build_translator_instruction("Greek", g150, "Guide", True)

    # Explicit glossary_limit caps >60 terms to placeholder while keeping <=60 in full
    instr_60 = build_translator_instruction("Greek", g60, "Guide", True, glossary_limit=SYSTEM_GLOSSARY_LIMIT)
    assert "Name59|Όνομα59" in instr_60
    assert "Priority glossary for this scene" not in instr_60

    for g in (g61, _glossary(80), g150):
        instr = build_translator_instruction("Greek", g, "Guide", True, glossary_limit=SYSTEM_GLOSSARY_LIMIT)
        assert "Name0|" not in instr
        assert "Priority glossary for this scene" in instr


def test_compile_bible_boundaries_and_explicit_cache():
    from unittest.mock import patch
    from services.prompt_assembler import compile_bible

    with patch("utils.storage.load_resolved_project_metadata", return_value=None):
        # Uncached: <=60 embeds full glossary; 61, 80, 150 emit placeholder
        b60 = compile_bible("Show", {"glossary": _glossary(60), "target_language": "Greek"}, "gemini-2.5-flash")
        assert b60.glossary_in_system is True
        assert "Name59|Όνομα59" in b60.system_instruction
        assert "Priority glossary for this scene" not in b60.system_instruction

        for n in (61, 80, 150):
            b_uncached = compile_bible(
                "Show", {"glossary": _glossary(n), "target_language": "Greek"}, "gemini-2.5-flash", explicit_cache=False
            )
            assert b_uncached.glossary_in_system is False
            assert "Name0|" not in b_uncached.system_instruction
            assert "Priority glossary for this scene" in b_uncached.system_instruction

            b_cached = compile_bible(
                "Show", {"glossary": _glossary(n), "target_language": "Greek"}, "gemini-2.5-flash", explicit_cache=True
            )
            assert b_cached.glossary_in_system is True
            assert f"Name{n - 1}|Όνομα{n - 1}" in b_cached.system_instruction
            assert "Priority glossary for this scene" not in b_cached.system_instruction

        # Fingerprint remains deterministic across glossary order permutations
        terms_150 = _glossary(150)["terms"]
        b_fwd = compile_bible("Show", {"glossary": {"terms": terms_150}, "target_language": "Greek"}, "gemini-2.5-flash")
        b_rev = compile_bible("Show", {"glossary": {"terms": list(reversed(terms_150))}, "target_language": "Greek"}, "gemini-2.5-flash")
        assert b_fwd.fingerprint == b_rev.fingerprint


def test_should_omit_priority_glossary_boundaries():
    from services.prompt_assembler import Bible, _should_omit_priority_glossary

    def _mk(n, glossary_in_system=True):
        return Bible(
            project_name="Show",
            target_language="Greek",
            system_instruction="SYS",
            fingerprint="fp",
            glossary=_glossary(n),
            structured=True,
            model_name="gemini-2.5-flash",
            glossary_in_system=glossary_in_system,
        )

    assert _should_omit_priority_glossary(_mk(0, True)) is False
    assert _should_omit_priority_glossary(_mk(1, True)) is True
    assert _should_omit_priority_glossary(_mk(60, True)) is True
    # Explicitly false glossary_in_system never drops priority_glossary
    assert _should_omit_priority_glossary(_mk(60, False)) is False
    assert _should_omit_priority_glossary(_mk(10, False)) is False

    # 61, 80, 150 keep priority_glossary (full block when uncached, compact reminders when cached)
    for n in (61, 80, 150):
        assert _should_omit_priority_glossary(_mk(n, False)) is False
        assert _should_omit_priority_glossary(_mk(n, True)) is False


import pytest


@pytest.mark.asyncio
async def test_atomic_runner_explicit_cache_70_terms_caches_full_and_sends_reminders(monkeypatch, tmp_path):
    """61-80 term dead zone: explicit cache stores uncapped glossary and requests carry compact reminders."""
    from unittest.mock import MagicMock, AsyncMock
    from services.translation.atomic_runner import _translate_episode_atomic
    from adk_agents.translation_pipeline import create_translation_pipeline
    from utils import storage
    from utils.jobs_manager import jobs

    project_name = "DeadZoneShow70"
    g70 = _glossary(70)
    proj_meta = {
        "show_name": project_name,
        "target_language": "Greek",
        "glossary": g70,
        "context_guide": "Fantasy series",
    }
    ep_rows = [
        {"index": 1, "original": "Hello Name5 and Name69!", "timecode": "00:00:01,000 --> 00:00:02,000"},
    ]
    shared_agent = create_translation_pipeline(project_name, "Greek", g70, "Fantasy series", skip_glossary_step=True)
    # Confirm shared_agent itself is capped at 60 terms
    assert "Name69|" not in shared_agent.instruction

    cached_instructions = []
    generate_calls = []

    def fake_get_or_create_cache(meta, model, inst, **kw):
        cached_instructions.append(inst)
        return ("cachedContents/show70", {"context_cache_name": "cachedContents/show70"})

    async def fake_generate(**kwargs):
        generate_calls.append(kwargs)
        return '{"lines": [{"i": 1, "t": "Γεια Όνομα5 και Όνομα69!"}]}'

    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": ep_rows})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(storage, "episode_dir", lambda p, e: tmp_path)
    monkeypatch.setattr("utils.cache_manager.get_or_create_cache", fake_get_or_create_cache)
    monkeypatch.setattr("utils.cache_manager.persist_cache_metadata", lambda *a, **k: None)
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    limiter = MagicMock()
    limiter.acquire = AsyncMock()
    jobs["job_dz70"] = MagicMock(cancelled=False, scene_status={})
    try:
        ok = await _translate_episode_atomic(
            job_id="job_dz70",
            project_name=project_name,
            episode_name="S01E01",
            target_lang="Greek",
            shared_agent=shared_agent,
            rate_limiter=limiter,
            global_config={
                "context_cache_enabled": True,
                "episode_request_mode": "whole",
                "tm_enabled": False,
                "character_profiles_enabled": False,
                "episode_summaries_enabled": False,
                "qc_enabled": False,
                "repair_pass_enabled": False,
            },
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )
    finally:
        jobs.pop("job_dz70", None)

    assert ok is True
    # Explicit cache received the FULL uncapped glossary table
    assert len(cached_instructions) == 1
    assert "Name0|Όνομα0" in cached_instructions[0]
    assert "Name69|Όνομα69" in cached_instructions[0]
    # Whole-episode call used the cache and kept compact term reminders (never dropped!)
    assert len(generate_calls) == 1
    assert generate_calls[0]["cache_name"] == "cachedContents/show70"
    assert "Glossary terms in this chunk:" in generate_calls[0]["prompt"]
    assert "Name5" in generate_calls[0]["prompt"] and "Name69" in generate_calls[0]["prompt"]


@pytest.mark.asyncio
async def test_atomic_runner_cache_failure_falls_back_to_capped_and_full_priority(monkeypatch, tmp_path):
    """When explicit context caching fails, fall back to capped instruction and full priority block."""
    from unittest.mock import MagicMock, AsyncMock
    from services.translation.atomic_runner import _translate_episode_atomic
    from adk_agents.translation_pipeline import create_translation_pipeline
    from utils import storage
    from utils.jobs_manager import jobs

    project_name = "CacheFailShow70"
    g70 = _glossary(70)
    proj_meta = {
        "show_name": project_name,
        "target_language": "Greek",
        "glossary": g70,
        "context_guide": "Fantasy series",
    }
    ep_rows = [
        {"index": 1, "original": "Hello Name5 and Name69!", "timecode": "00:00:01,000 --> 00:00:02,000"},
    ]
    shared_agent = create_translation_pipeline(project_name, "Greek", g70, "Fantasy series", skip_glossary_step=True)
    generate_calls = []

    def failing_cache(*a, **k):
        raise RuntimeError("cache quota exceeded")

    async def fake_generate(**kwargs):
        generate_calls.append(kwargs)
        return '{"lines": [{"i": 1, "t": "Γεια Όνομα5 και Όνομα69!"}]}'

    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": ep_rows})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(storage, "episode_dir", lambda p, e: tmp_path)
    monkeypatch.setattr("utils.cache_manager.get_or_create_cache", failing_cache)
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    limiter = MagicMock()
    limiter.acquire = AsyncMock()
    jobs["job_cf70"] = MagicMock(cancelled=False, scene_status={})
    try:
        ok = await _translate_episode_atomic(
            job_id="job_cf70",
            project_name=project_name,
            episode_name="S01E01",
            target_lang="Greek",
            shared_agent=shared_agent,
            rate_limiter=limiter,
            global_config={
                "context_cache_enabled": True,
                "episode_request_mode": "whole",
                "tm_enabled": False,
                "character_profiles_enabled": False,
                "episode_summaries_enabled": False,
                "qc_enabled": False,
                "repair_pass_enabled": False,
            },
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )
    finally:
        jobs.pop("job_cf70", None)

    assert ok is True
    assert len(generate_calls) == 1
    assert generate_calls[0]["cache_name"] is None
    # Capped system instruction (placeholder, not full 70-term table)
    assert "Name0|" not in generate_calls[0]["system_instruction"]
    assert "Priority glossary for this scene" in generate_calls[0]["system_instruction"]
    # Full priority block with canonical renderings in prompt
    assert "Name5 -> Όνομα5" in generate_calls[0]["prompt"]
    assert "Name69 -> Όνομα69" in generate_calls[0]["prompt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("n_terms,expect_priority", [(60, False), (61, True)])
async def test_atomic_runner_scene_fallback_gates_priority_block(monkeypatch, tmp_path, n_terms, expect_priority):
    """Scene fallback omits priority_block at <=60 terms and includes it at >60 terms."""
    from unittest.mock import MagicMock, AsyncMock
    from services.translation.atomic_runner import _translate_episode_atomic
    from utils import storage
    from utils.jobs_manager import jobs

    project_name = f"SceneGate{n_terms}"
    g = _glossary(n_terms)
    proj_meta = {
        "show_name": project_name,
        "target_language": "Greek",
        "glossary": g,
        "context_guide": "Guide",
    }
    ep_rows = [
        {"index": 1, "original": "Hello Name5!", "timecode": "00:00:01,000 --> 00:00:02,000"},
    ]
    generate_calls = []

    async def fake_generate(**kwargs):
        generate_calls.append(kwargs)
        return '{"lines": [{"i": 1, "t": "Γεια Όνομα5!"}]}'

    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": ep_rows})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(storage, "episode_dir", lambda p, e: tmp_path)
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    limiter = MagicMock()
    limiter.acquire = AsyncMock()
    job_id = f"job_scene_{n_terms}"
    jobs[job_id] = MagicMock(cancelled=False, scene_status={})
    try:
        ok = await _translate_episode_atomic(
            job_id=job_id,
            project_name=project_name,
            episode_name="S01E01",
            target_lang="Greek",
            shared_agent=None,  # forces direct generate() path in _translate_scene_task
            rate_limiter=limiter,
            global_config={
                "context_cache_enabled": False,
                "episode_request_mode": "scenes",
                "tm_enabled": False,
                "character_profiles_enabled": False,
                "episode_summaries_enabled": False,
                "qc_enabled": False,
                "repair_pass_enabled": False,
            },
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )
    finally:
        jobs.pop(job_id, None)

    assert ok is True
    assert len(generate_calls) == 1
    has_priority = "Priority glossary for this scene:" in generate_calls[0]["prompt"]
    assert has_priority is expect_priority
    if expect_priority:
        assert "Name5 -> Όνομα5" in generate_calls[0]["prompt"]
        assert "Name0|" not in generate_calls[0]["system_instruction"]
    else:
        assert "Name5|Όνομα5" in generate_calls[0]["system_instruction"]


@pytest.mark.asyncio
@pytest.mark.parametrize("n_terms,expect_priority", [(60, False), (61, True)])
async def test_targeted_and_comparison_retranslation_gate_priority_block(monkeypatch, n_terms, expect_priority):
    """Targeted retranslation and comparison workflows omit priority_block at <=60 terms and include it at >60 terms."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, AsyncMock
    from services.translation import batch_runner, batch_ops
    from utils import storage
    from utils.jobs_manager import jobs

    g = _glossary(n_terms)
    proj_meta = {"show_name": "GateShow", "target_language": "Greek", "glossary": g, "context_guide": "Guide"}

    def _make_ep():
        return {
            "data": [
                {"index": 1, "original": "Hello Name5!", "translated": "Old", "timecode": "00:00:01,000 --> 00:00:02,000"},
            ]
        }

    captured_prompts = []

    class FakeRunner:
        def __init__(self, **kwargs):
            pass

        async def run_async(self, user_id, session_id, new_message):
            captured_prompts.append(new_message.parts[0].text)
            part = SimpleNamespace(text='{"lines": [{"i": 1, "t": "Γεια Όνομα5!"}]}')
            yield SimpleNamespace(content=SimpleNamespace(parts=[part]))

    fake_sess = MagicMock()
    fake_sess.create_session = AsyncMock()

    async def fake_rate_limited(fn, **kw):
        return await fn()

    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "list_episodes", lambda p: ["S01E01"])
    monkeypatch.setattr(storage, "load_episode", lambda p, e: _make_ep())
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(storage, "load_global_config", lambda: {"character_profiles_enabled": False})
    monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", lambda *a, **k: None)

    for mod in (batch_runner, batch_ops):
        monkeypatch.setattr(mod, "_Runner", FakeRunner)
        monkeypatch.setattr(mod, "get_ephemeral_session_service", lambda: fake_sess)
        monkeypatch.setattr(mod, "rate_limited_call", fake_rate_limited)
        monkeypatch.setattr(mod, "create_translation_pipeline", lambda **kw: MagicMock())
    monkeypatch.setattr(batch_ops, "auto_export_translated_subtitle", lambda *a, **k: None)

    jobs["j_tgt"] = MagicMock(cancelled=False)
    jobs["j_cmp1"] = MagicMock(cancelled=False)
    jobs["j_cmp2"] = MagicMock(cancelled=False)
    try:
        await batch_runner._process_targeted_retranslation("j_tgt", "GateShow", ["Name5"], "gemini-2.5-flash")
        await batch_runner._process_retranslation_for_comparison("j_cmp1", "GateShow", "S01E01", "Greek", "gemini-2.5-flash", "cmp")
        await batch_ops._process_retranslation_for_comparison("j_cmp2", "GateShow", "S01E01", "Greek", "gemini-2.5-flash", "cmp")
    finally:
        for k in ("j_tgt", "j_cmp1", "j_cmp2"):
            jobs.pop(k, None)

    assert len(captured_prompts) == 3
    for prompt in captured_prompts:
        has_priority = "Priority glossary for this scene:" in prompt
        assert has_priority is expect_priority
        if expect_priority:
            assert "Name5 -> Όνομα5" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("episode_mode", ["whole", "scenes"])
async def test_atomic_runner_passes_project_vocabulary_to_priority_glossary(monkeypatch, tmp_path, episode_mode):
    """atomic_runner passes project_vocabulary once per episode so everyday words do not pollute priority prompts."""
    from unittest.mock import MagicMock, AsyncMock
    from services.translation.atomic_runner import _translate_episode_atomic
    from utils import glossary_judgment, storage
    from utils.jobs_manager import jobs

    project_name = f"VocabFilterAtomic_{episode_mode}"
    base_terms = _glossary(SYSTEM_GLOSSARY_LIMIT + 5)["terms"]
    base_terms.extend([
        {"term": "Load", "translation": "Φόρτωση", "type": "other", "sense": "the menu command"},
        {"term": "Pillar", "translation": "Πυλώνας", "type": "title"},
        {"term": "Shadow", "translation": "Σκιά", "type": "organization"},
        {"term": "Demon Slayer", "translation": "Κυνηγός Δαιμόνων", "type": "organization"},
    ])
    proj_meta = {
        "show_name": project_name,
        "target_language": "Greek",
        "glossary": {"terms": base_terms},
        "context_guide": "Action series",
    }
    # Two scenes separated by a >3s gap so scene mode runs multiple scene tasks.
    ep_rows = [
        {
            "index": 1,
            "start_ms": 0,
            "end_ms": 1000,
            "original": "Carry a heavy load past the pillar.",
            "timecode": "00:00:00,000 --> 00:00:01,000",
        },
        {
            "index": 2,
            "start_ms": 10000,
            "end_ms": 11000,
            "original": "Name5 met the Demon Slayer near Shadow HQ.",
            "timecode": "00:00:10,000 --> 00:00:11,000",
        },
    ]

    vocab_calls = []

    def fake_project_vocab(proj):
        vocab_calls.append(proj)
        return glossary_judgment.COMMON_WORDS | {"pillar"}

    generate_calls = []

    async def fake_generate(**kwargs):
        generate_calls.append(kwargs)
        # Return matching number of lines for either whole-episode (2) or scene (1)
        if episode_mode == "whole":
            return '{"lines": [{"i": 1, "t": "Μετέφερε ένα βαρύ φορτίο."}, {"i": 2, "t": "Ο Όνομα5 συνάντησε τον Κυνηγό Δαιμόνων."}]}'
        return '{"lines": [{"i": 1, "t": "Μετάφραση."}]}'

    monkeypatch.setattr(glossary_judgment, "project_vocabulary", fake_project_vocab)
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": ep_rows})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(storage, "episode_dir", lambda p, e: tmp_path)
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    limiter = MagicMock()
    limiter.acquire = AsyncMock()
    job_id = f"job_vocab_{episode_mode}"
    jobs[job_id] = MagicMock(cancelled=False, scene_status={})
    try:
        ok = await _translate_episode_atomic(
            job_id=job_id,
            project_name=project_name,
            episode_name="S01E01",
            target_lang="Greek",
            shared_agent=None,
            rate_limiter=limiter,
            global_config={
                "context_cache_enabled": False,
                "episode_request_mode": episode_mode,
                "tm_enabled": False,
                "character_profiles_enabled": False,
                "episode_summaries_enabled": False,
                "qc_enabled": False,
                "repair_pass_enabled": False,
            },
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )
    finally:
        jobs.pop(job_id, None)

    assert ok is True
    assert vocab_calls == [project_name]  # called once per episode even across multiple scenes
    combined_prompts = "\n".join(c["prompt"] for c in generate_calls)
    assert "Load -> Φόρτωση" not in combined_prompts
    assert "Pillar -> Πυλώνας" not in combined_prompts
    assert "Name5 -> Όνομα5" in combined_prompts
    assert "Demon Slayer -> Κυνηγός Δαιμόνων" in combined_prompts
    assert "Shadow -> Σκιά" in combined_prompts


@pytest.mark.parametrize("episode_mode", ["whole", "scenes"])
def test_batch_translator_passes_project_vocabulary_to_priority_glossary(monkeypatch, episode_mode):
    """BatchTranslator._plan_item passes project_vocabulary once per episode for priority glossary filtering."""
    from services import batch_translator as bt_mod
    from services.batch_translator import BatchTranslator
    from services.prompt_assembler import Bible
    from utils import glossary_judgment

    base_terms = _glossary(SYSTEM_GLOSSARY_LIMIT + 5)["terms"]
    base_terms.extend([
        {"term": "Load", "translation": "Φόρτωση", "type": "other", "sense": "the menu command"},
        {"term": "Pillar", "translation": "Πυλώνας", "type": "title"},
        {"term": "Shadow", "translation": "Σκιά", "type": "organization"},
        {"term": "Demon Slayer", "translation": "Κυνηγός Δαιμόνων", "type": "organization"},
    ])
    glossary = {"terms": base_terms}
    rows = [
        {
            "start": f"00:00:{i:02d},000",
            "end": f"00:00:{i:02d},500",
            "start_ms": i * 1000,
            "end_ms": i * 1000 + 500,
            "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},500",
            "original": "Carry a heavy load past the pillar." if i == 0 else (
                "Name5 met the Demon Slayer near Shadow HQ." if i == 11 else f"Ordinary line {i}."
            ),
            "translated": "",
            "translations": {},
        }
        for i in range(12)
    ]

    vocab_calls = []

    def fake_project_vocab(proj):
        vocab_calls.append(proj)
        return glossary_judgment.COMMON_WORDS | {"pillar"}

    monkeypatch.setattr(glossary_judgment, "project_vocabulary", fake_project_vocab)
    monkeypatch.setattr(bt_mod.storage, "load_episode", lambda p, e: {"data": rows})
    monkeypatch.setattr(
        bt_mod.storage,
        "load_project_metadata",
        lambda p: {"target_language": "Greek", "glossary": glossary},
    )
    bible = Bible(
        project_name="BatchVocabShow",
        target_language="Greek",
        system_instruction="SYS",
        fingerprint="fp_vocab",
        glossary=glossary,
        structured=True,
        model_name="gemini-2.5-flash",
        glossary_in_system=False,
    )
    monkeypatch.setattr(bt_mod, "compile_bible", lambda *a, **kw: bible)

    bt = BatchTranslator()
    item = {"id": "q_vocab", "project_name": "BatchVocabShow", "episode_name": "E01"}
    config = {
        "tm_enabled": False,
        "episode_request_mode": episode_mode,
        "macro_chunking": False,
        "max_lines_per_scene": 10,
    }
    _plan, reqs = bt._plan_item(item, config)

    assert len(reqs) == (1 if episode_mode == "whole" else 2)
    assert vocab_calls == ["BatchVocabShow"]  # called once per episode even across multiple scenes
    combined_prompts = "\n".join(r.prompt for r in reqs)
    assert "Load -> Φόρτωση" not in combined_prompts
    assert "Pillar -> Πυλώνας" not in combined_prompts
    assert "Name5 -> Όνομα5" in combined_prompts
    assert "Demon Slayer -> Κυνηγός Δαιμόνων" in combined_prompts
    assert "Shadow -> Σκιά" in combined_prompts


