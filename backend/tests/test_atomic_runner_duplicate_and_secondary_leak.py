"""Regression tests for scene_mapped deduplication and secondary fallback guard.

Covers:
  1. Duplicate indices in initial scene response still trigger localized sub-chunk repair.
  2. Duplicate indices in localized sub-chunk repair do not overcount repaired_count.
  3. Secondary-language recovery invokes context fallback without leaking primary text.
  4. Secondary-language recovery invokes agent CLI fallback without leaking primary text.
  5. Severe secondary drops (>20%) trigger the atomic failure guard (returns False)
     without leaking primary text, including when repair writes whitespace-only text.
  6. Primary-language fallback read of legacy `translated` remains intact while
     whitespace-only repair outputs are rejected.
"""

import asyncio
import pytest

import utils.storage as storage
import utils.metadata_index as metadata_index
from utils.rate_limiter import no_op_rate_limiter
from utils.jobs_manager import jobs, JobStatus
from services import agy_llm, translation_service
import services.translation.atomic_runner as atomic_runner


BASE_CONFIG = {
    "tm_enabled": False,
    "episode_summaries_enabled": False,
    "intra_episode_reconcile_enabled": False,
    "conformance_enabled": False,
    "condense_enabled": False,
    "enable_reviewer": False,
    "character_profiles_enabled": False,
    "glossary_enforce_enabled": False,
    "repair_pass_enabled": True,
    "new_terms_suggest_enabled": False,
    "source_clean_enabled": False,
    "context_cache_enabled": False,
    "script_guard_enabled": False,
    "episode_request_mode": "scenes",
    "max_lines_per_scene": 50,
    "whole_episode_max_cues": 1200,
    "scene_lookahead_lines": 0,
    "incremental_save_throttle_seconds": 0,
    "sequential_scenes": False,
    "translation_engine": "model",
    "second_engine": "off",
}


def _make_rows(n, with_primary_greek=False):
    rows = []
    for i in range(n):
        row = {
            "id": str(i + 1),
            "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},500",
            "original": f"Hello number {i + 1}",
            "translated": f"Ελληνικά {i + 1}" if with_primary_greek else "",
            "translations": {"el": f"Ελληνικά {i + 1}"} if with_primary_greek else {},
        }
        rows.append(row)
    return rows


def _setup(tmp_path, monkeypatch, n_lines, *, with_primary_greek=False, job_id="itest_dup_sec"):
    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)

    storage.create_project("TP", {
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-flash-lite-latest"},
    })
    storage.save_episode(
        "TP",
        "E01",
        _make_rows(n_lines, with_primary_greek=with_primary_greek),
        {"arr_media_path": None},
    )

    jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])
    return job_id


async def _run(job_id, target_lang, config):
    return await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP",
        episode_name="E01",
        target_lang=target_lang,
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=config,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-flash-lite-latest",
    )


@pytest.mark.asyncio
async def test_duplicate_scene_indices_trigger_localized_repair(tmp_path, monkeypatch):
    """Duplicate indices in a scene response must not inflate len(scene_mapped)
    and mask dropped cues from localized sub-chunk repair."""
    job_id = _setup(tmp_path, monkeypatch, n_lines=4, job_id="itest_dup_scene")
    calls = []

    async def scripted_generate(model_name, prompt, **kwargs):
        calls.append({"role": kwargs.get("role"), "prompt": prompt})
        if len(calls) == 1:
            # 4 items returned for 4 lines, but index 2 is duplicated and index 4 is dropped.
            return "1| ΜΕΤ 1\n2| ΜΕΤ 2α\n2| ΜΕΤ 2β\n3| ΜΕΤ 3"
        # Localized sub-chunk repair for the single dropped cue (line 4).
        return "1| ΜΕΤ 4"

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
    cfg = {**BASE_CONFIG, "repair_pass_enabled": False}

    ok = await _run(job_id, "Greek", cfg)

    assert ok is True
    assert len(calls) == 2
    assert calls[1]["role"] == "repair"
    assert "Hello number 4" in calls[1]["prompt"]

    data = storage.load_episode("TP", "E01")["data"]
    assert [row["translations"]["el"] for row in data] == ["ΜΕΤ 1", "ΜΕΤ 2β", "ΜΕΤ 3", "ΜΕΤ 4"]
    assert not any(row.get("needs_review") for row in data)
    assert any("Localized sub-chunk repair recovered 1/1 cues." in log for log in jobs[job_id].logs)


@pytest.mark.asyncio
async def test_duplicate_sub_repair_indices_do_not_overcount_repaired_count(tmp_path, monkeypatch):
    """Duplicate indices returned by localized sub-chunk repair must not overcount
    repaired_count or clear the missing status of unrecovered lines."""
    job_id = _setup(tmp_path, monkeypatch, n_lines=6, job_id="itest_dup_sub_repair")
    calls = []

    async def scripted_generate(model_name, prompt, **kwargs):
        calls.append({"role": kwargs.get("role"), "prompt": prompt})
        if len(calls) == 1:
            # Drop lines 5 and 6 (2 missing cues out of 6).
            return "1| ΜΕΤ 1\n2| ΜΕΤ 2\n3| ΜΕΤ 3\n4| ΜΕΤ 4"
        # Sub-repair returns duplicate index 1 twice and omits index 2 (line 6).
        return "1| ΜΕΤ 5α\n1| ΜΕΤ 5β"

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
    cfg = {**BASE_CONFIG, "repair_pass_enabled": False}

    ok = await _run(job_id, "Greek", cfg)

    assert ok is True  # 1/6 missing (16.7%) <= 20% threshold
    assert any("Localized sub-chunk repair recovered 1/2 cues." in log for log in jobs[job_id].logs)
    data = storage.load_episode("TP", "E01")["data"]
    assert data[4]["translations"]["el"] == "ΜΕΤ 5β"
    assert data[5]["translations"]["el"] == ""
    assert data[5].get("needs_review") is True


@pytest.mark.asyncio
async def test_secondary_failed_repair_invokes_context_fallback_without_primary_leak(tmp_path, monkeypatch):
    """On a secondary-language run, failed batched repair must NOT copy primary
    `translated` text; it must proceed to context fallback instead."""
    job_id = _setup(tmp_path, monkeypatch, n_lines=6, with_primary_greek=True, job_id="itest_sec_ctx")
    context_calls = []

    async def scripted_generate(model_name, prompt, **kwargs):
        if kwargs.get("role") == "repair":
            # Localized sub-chunk repair fails to recover line 6.
            return ""
        # Initial scene call drops line 6.
        return "1| Hola 1\n2| Hola 2\n3| Hola 3\n4| Hola 4\n5| Hola 5"

    async def noop_repair_pass(**kwargs):
        # Batched repair fails to populate translations["es"] for line 6.
        return 0

    async def fake_context_fallback(**kwargs):
        context_calls.append(kwargs["line_idx"])
        return "Hola 6 contexto"

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
    monkeypatch.setattr("utils.qc_funnel.run_repair_pass", noop_repair_pass)
    monkeypatch.setattr(atomic_runner, "_translate_missing_line_with_context", fake_context_fallback)

    ok = await _run(job_id, "Spanish", {**BASE_CONFIG, "repair_pass_enabled": True})

    assert ok is True
    assert context_calls == [5]
    data = storage.load_episode("TP", "E01")["data"]
    assert data[5]["translations"]["es"] == "Hola 6 contexto"
    assert data[5]["translated"] == "Ελληνικά 6"  # Primary track preserved
    assert not any("Ελληνικά" in (row.get("translations", {}).get("es") or "") for row in data)


@pytest.mark.asyncio
async def test_secondary_failed_repair_and_context_invokes_cli_fallback_without_primary_leak(tmp_path, monkeypatch):
    """When batched repair and context fallback both fail on a secondary track,
    agent CLI fallback must be invoked without leaking primary text."""
    job_id = _setup(tmp_path, monkeypatch, n_lines=6, with_primary_greek=True, job_id="itest_sec_cli")
    cli_calls = []

    async def scripted_generate(model_name, prompt, **kwargs):
        if kwargs.get("role") == "repair":
            return ""
        # Initial scene drops line 6.
        return "1| Hola 1\n2| Hola 2\n3| Hola 3\n4| Hola 4\n5| Hola 5"

    async def noop_repair_pass(**kwargs):
        return 0

    async def empty_context_fallback(**kwargs):
        return ""

    async def fake_cli_translate(project_name, episode_name, parsed_srt, indices, lang_code, is_primary):
        cli_calls.append((list(indices), lang_code, is_primary))
        return {idx: f"Hola {idx + 1} cli" for idx in indices}

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
    monkeypatch.setattr("utils.qc_funnel.run_repair_pass", noop_repair_pass)
    monkeypatch.setattr(atomic_runner, "_translate_missing_line_with_context", empty_context_fallback)
    monkeypatch.setattr(agy_llm, "cli_ready", lambda: True)
    monkeypatch.setattr(agy_llm, "atranslate_lines", fake_cli_translate)

    cfg = {**BASE_CONFIG, "repair_pass_enabled": True, "translation_engine": "model", "second_engine": "refused"}
    ok = await _run(job_id, "Spanish", cfg)

    assert ok is True
    assert cli_calls == [([5], "es", False)]
    data = storage.load_episode("TP", "E01")["data"]
    assert data[5]["translations"]["es"] == "Hola 6 cli"
    assert data[5]["translated"] == "Ελληνικά 6"
    assert not any("Ελληνικά" in (row.get("translations", {}).get("es") or "") for row in data)


@pytest.mark.asyncio
async def test_secondary_severe_drops_trigger_atomic_failure_guard_no_primary_leak(tmp_path, monkeypatch):
    """Severe drops (>20%) on a secondary track must fail atomically (return False)
    rather than silently copying primary text or accepting whitespace-only repairs."""
    job_id = _setup(tmp_path, monkeypatch, n_lines=4, with_primary_greek=True, job_id="itest_sec_guard")

    async def scripted_generate(model_name, prompt, **kwargs):
        if kwargs.get("role") == "repair":
            return ""
        # Only 1 of 4 lines translated (75% dropped).
        return "1| Hola 1"

    async def whitespace_repair_pass(parsed_srt, tickets, target_lang_code, **kwargs):
        # Simulate a degenerate whitespace-only repair entry for line 2.
        for t in tickets:
            if t["index"] == 1:
                parsed_srt[1].setdefault("translations", {})[target_lang_code] = "   \t  "
        return 0

    async def empty_context_fallback(**kwargs):
        return ""

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
    monkeypatch.setattr("utils.qc_funnel.run_repair_pass", whitespace_repair_pass)
    monkeypatch.setattr(atomic_runner, "_translate_missing_line_with_context", empty_context_fallback)

    ok = await _run(job_id, "Spanish", {**BASE_CONFIG, "repair_pass_enabled": True})

    assert ok is False
    reason = (jobs[job_id].result or {}).get("failure_reason", "")
    assert "3 of 4 lines could not be translated" in reason

    # Ensure primary Greek text was never saved into the Spanish track.
    data = storage.load_episode("TP", "E01")["data"]
    assert not any("Ελληνικά" in (row.get("translations", {}).get("es") or "") for row in data)


@pytest.mark.asyncio
async def test_primary_language_fallback_read_remains_intact_and_rejects_blank(tmp_path, monkeypatch):
    """Lines context recovery cannot translate go to batched repair. Primary-language runs still read
    parsed_srt[i]['translated'] populated by it, while whitespace-only values are ignored."""
    job_id = _setup(tmp_path, monkeypatch, n_lines=6, with_primary_greek=False, job_id="itest_prim_fb")
    context_calls = []

    async def scripted_generate(model_name, prompt, **kwargs):
        if kwargs.get("role") == "repair":
            return ""
        # Drop lines 5 and 6 (indices 4 and 5).
        return "1| ΜΕΤ 1\n2| ΜΕΤ 2\n3| ΜΕΤ 3\n4| ΜΕΤ 4"

    async def legacy_primary_repair_pass(parsed_srt, tickets, target_lang_code, **kwargs):
        if not any(t["index"] == 4 for t in tickets):
            return 0
        # Line 5 gets repaired via legacy `translated` only; line 6 gets whitespace-only.
        parsed_srt[4]["translated"] = "ΜΕΤ 5 επισκευή"
        parsed_srt[5]["translated"] = "   "
        return 1

    async def fake_context_fallback(**kwargs):
        context_calls.append(kwargs["line_idx"])
        return None

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
    monkeypatch.setattr("utils.qc_funnel.run_repair_pass", legacy_primary_repair_pass)
    monkeypatch.setattr(atomic_runner, "_translate_missing_line_with_context", fake_context_fallback)

    ok = await _run(job_id, "Greek", {**BASE_CONFIG, "repair_pass_enabled": True})

    assert ok is True
    assert context_calls == [4, 5]   # context comes first
    data = storage.load_episode("TP", "E01")["data"]
    assert data[4]["translations"]["el"] == "ΜΕΤ 5 επισκευή"
    assert data[4]["translated"] == "ΜΕΤ 5 επισκευή"
    assert data[5]["translations"]["el"] == ""
    assert data[5]["needs_review"] and data[5]["review_issues"] == "Translation missing — API failure"
