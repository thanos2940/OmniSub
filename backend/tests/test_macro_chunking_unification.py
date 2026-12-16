"""Tests for unified macro-chunking, whole_episode_max_cues default, and telemetry lanes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


def _make_episode_cues(n_cues: int = 500, pause_every: int = 22, pause_ms: int = 4000, term_every: int = 0):
    rows = []
    t_ms = 0
    for i in range(n_cues):
        if i > 0 and i % pause_every == 0:
            t_ms += pause_ms
        start_ms = t_ms
        end_ms = t_ms + 1500
        t_ms = end_ms + 200
        sh, rem = divmod(start_ms // 1000, 3600)
        sm, ss = divmod(rem, 60)
        eh, erem = divmod(end_ms // 1000, 3600)
        em, es = divmod(erem, 60)
        text = f"SpecialTerm line {i + 1}." if (term_every and i % term_every == 0) else f"Dialogue line {i + 1}."
        rows.append({
            "index": i + 1,
            "timecode": f"{sh:02d}:{sm:02d}:{ss:02d},{start_ms % 1000:03d} --> {eh:02d}:{em:02d}:{es:02d},{end_ms % 1000:03d}",
            "original": text,
            "translated": f"Old {i + 1}",
            "translations": {"el": f"Old {i + 1}"},
        })
    return rows


def test_build_macro_chunks_shared_and_reexported():
    from utils.srt_parser import build_macro_chunks as shared_fn
    from services.translation.atomic_runner import build_macro_chunks as reexported_fn

    assert shared_fn is reexported_fn
    cues = _make_episode_cues(500, pause_every=22, pause_ms=4000)
    chunks = shared_fn(cues, max_lines_per_chunk=450)
    assert len(chunks) == 2
    assert sum(len(c["lines"]) for c in chunks) == 500


@pytest.mark.asyncio
async def test_atomic_runner_defaults_whole_episode_max_cues_to_1200(monkeypatch, tmp_path):
    """When whole_episode_max_cues is omitted from config, a 500-cue episode uses whole-episode mode (1 call)."""
    from services.translation.atomic_runner import _translate_episode_atomic
    from utils import storage
    from utils.jobs_manager import jobs

    cues = [
        {
            "index": i + 1,
            "original": f"Line {i + 1}",
            "timecode": f"00:00:{i % 60:02d},000 --> 00:00:{i % 60:02d},500",
        }
        for i in range(500)
    ]
    proj_meta = {
        "show_name": "DefaultCapShow",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "context_guide": "Guide",
    }

    generate_calls = []

    async def fake_generate(**kwargs):
        generate_calls.append(kwargs)
        lines_json = ",".join(f'{{"i": {i + 1}, "t": "Γραμμή {i + 1}"}}' for i in range(500))
        return f'{{"lines": [{lines_json}]}}'

    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": cues})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(storage, "episode_dir", lambda p, e: tmp_path)
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    limiter = MagicMock()
    limiter.acquire = AsyncMock()
    job_id = "job_default_cap_500"
    jobs[job_id] = MagicMock(cancelled=False, scene_status={})
    try:
        # Deliberately omit whole_episode_max_cues from global_config
        ok = await _translate_episode_atomic(
            job_id=job_id,
            project_name="DefaultCapShow",
            episode_name="S01E01",
            target_lang="Greek",
            shared_agent=None,
            rate_limiter=limiter,
            global_config={
                "context_cache_enabled": False,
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
    translation_calls = [c for c in generate_calls if c.get("role") == "translation"]
    assert len(translation_calls) == 1
    assert "500| Line 500" in translation_calls[0]["prompt"]


@pytest.mark.asyncio
async def test_comparison_runners_use_macro_chunks_and_comparison_lane(monkeypatch):
    """batch_runner and batch_ops use build_macro_chunks for 500-cue comparisons and tag usage_ctx lane='comparison'."""
    from services.translation import batch_runner, batch_ops
    from utils import storage
    from utils.jobs_manager import jobs
    from utils.telemetry import usage_ctx

    proj_meta = {
        "show_name": "CompShow",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "context_guide": "Guide",
    }

    observed_calls = []

    class FakeRunner:
        def __init__(self, **kwargs):
            pass

        async def run_async(self, user_id, session_id, new_message):
            observed_calls.append(dict(usage_ctx.get() or {}))
            part = SimpleNamespace(text='{"lines": [{"i": 1, "t": "Νέα γραμμή"}]}')
            yield SimpleNamespace(content=SimpleNamespace(parts=[part]))

    fake_sess = MagicMock()
    fake_sess.create_session = AsyncMock()

    async def fake_rate_limited(fn, **kw):
        return await fn()

    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(
        storage,
        "load_episode",
        lambda p, e: {"data": _make_episode_cues(500, pause_every=22, pause_ms=4000)},
    )
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"character_profiles_enabled": False, "macro_chunking": True},
    )

    for mod in (batch_runner, batch_ops):
        monkeypatch.setattr(mod, "_Runner", FakeRunner)
        monkeypatch.setattr(mod, "get_ephemeral_session_service", lambda: fake_sess)
        monkeypatch.setattr(mod, "rate_limited_call", fake_rate_limited)
        monkeypatch.setattr(mod, "create_translation_pipeline", lambda **kw: MagicMock())
    monkeypatch.setattr(batch_ops, "auto_export_translated_subtitle", lambda *a, **k: None)

    jobs["j_cmp_runner"] = MagicMock(cancelled=False)
    jobs["j_cmp_ops"] = MagicMock(cancelled=False)
    try:
        observed_calls.clear()
        await batch_runner._process_retranslation_for_comparison(
            "j_cmp_runner", "CompShow", "S01E01", "Greek", "gemini-2.5-flash", "cmp1"
        )
        runner_calls = list(observed_calls)

        observed_calls.clear()
        await batch_ops._process_retranslation_for_comparison(
            "j_cmp_ops", "CompShow", "S01E02", "Greek", "gemini-2.5-flash", "cmp2"
        )
        ops_calls = list(observed_calls)
    finally:
        jobs.pop("j_cmp_runner", None)
        jobs.pop("j_cmp_ops", None)

    # 500 cues with 4s pauses every 22 lines -> build_scene_ast would emit 23 scenes,
    # while build_macro_chunks emits at most 2 chunks.
    assert 1 <= len(runner_calls) <= 2
    assert all(c == {"project": "CompShow", "episode": "S01E01", "lane": "comparison"} for c in runner_calls)

    assert 1 <= len(ops_calls) <= 2
    assert all(c == {"project": "CompShow", "episode": "S01E02", "lane": "comparison"} for c in ops_calls)


@pytest.mark.asyncio
async def test_targeted_retranslation_merges_adjacent_affected_scenes_and_sets_targeted_lane(monkeypatch):
    """_process_targeted_retranslation merges adjacent affected scenes up to max_lines and tags lane='targeted'."""
    from services.translation import batch_runner
    from utils import storage
    from utils.jobs_manager import jobs
    from utils.telemetry import usage_ctx

    # 100 cues split into 5 scenes of 20 cues (4s pause every 20 cues).
    # Put SpecialTerm in scenes 0, 1, 2 (adjacent) and scene 4 (non-adjacent, scene 3 untouched).
    cues = _make_episode_cues(100, pause_every=20, pause_ms=4000)
    for idx in (0, 20, 40, 80):
        cues[idx]["original"] = f"SpecialTerm appears at {idx}."

    proj_meta = {
        "show_name": "TargetShow",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "context_guide": "Guide",
    }

    observed_calls = []

    class FakeRunner:
        def __init__(self, **kwargs):
            pass

        async def run_async(self, user_id, session_id, new_message):
            observed_calls.append((dict(usage_ctx.get() or {}), new_message.parts[0].text))
            part = SimpleNamespace(text='{"lines": [{"i": 1, "t": "Ενημερωμένο"}]}')
            yield SimpleNamespace(content=SimpleNamespace(parts=[part]))

    fake_sess = MagicMock()
    fake_sess.create_session = AsyncMock()

    async def fake_rate_limited(fn, **kw):
        return await fn()

    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "list_episodes", lambda p: ["S01E01"])
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": cues})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda *a, **k: None)
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"character_profiles_enabled": False, "max_lines_per_scene": 200},
    )
    monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", lambda *a, **k: None)
    monkeypatch.setattr(batch_runner, "_Runner", FakeRunner)
    monkeypatch.setattr(batch_runner, "get_ephemeral_session_service", lambda: fake_sess)
    monkeypatch.setattr(batch_runner, "rate_limited_call", fake_rate_limited)
    monkeypatch.setattr(batch_runner, "create_translation_pipeline", lambda **kw: MagicMock())

    jobs["j_targeted_merge"] = MagicMock(cancelled=False)
    try:
        await batch_runner._process_targeted_retranslation(
            "j_targeted_merge", "TargetShow", ["SpecialTerm"], "gemini-2.5-flash"
        )
    finally:
        jobs.pop("j_targeted_merge", None)

    # Scenes 0+1+2 (60 lines) merged into 1 chunk + Scene 4 (20 lines) = 2 runner calls instead of 4
    assert len(observed_calls) == 2
    for ctx, _ in observed_calls:
        assert ctx == {"project": "TargetShow", "episode": "S01E01", "lane": "targeted"}
    prompts = [p for _, p in observed_calls]
    assert any("60| " in p for p in prompts)
    assert any("20| " in p and "21| " not in p for p in prompts)
