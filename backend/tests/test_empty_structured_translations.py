"""Regression tests for empty/whitespace-only structured translations across runners.

Covers:
  1. Whole-episode mode in atomic_runner.py treats empty/whitespace JSON items as omitted,
     triggering low-coverage force_echo retry and recovering all cues.
  2. Whole-episode write loop in atomic_runner.py guards against empty text even if
     parse_structured were to return a blank item.
  3. Scene mode in atomic_runner.py excludes empty/post-sanitization-empty items from
     scene_mapped and triggers localized sub-chunk repair.
  4. batch_runner._process_targeted_retranslation preserves existing valid translations
     and deduplicated followers when the model returns empty/whitespace text.
  5. batch_runner._process_retranslation_for_comparison (whole-episode & scene,
     apply_in_place=True & False) skips storing/applying empty translations.
"""

import asyncio
import json
import pytest

import utils.storage as storage
import utils.metadata_index as metadata_index
from utils.rate_limiter import no_op_rate_limiter
from utils.jobs_manager import jobs, JobStatus
from services import translation_service
import services.translation.atomic_runner as atomic_runner
import services.translation.batch_runner as batch_runner


BASE_ATOMIC_CONFIG = {
    "tm_enabled": False,
    "episode_summaries_enabled": False,
    "intra_episode_reconcile_enabled": False,
    "conformance_enabled": False,
    "condense_enabled": False,
    "enable_reviewer": False,
    "character_profiles_enabled": False,
    "glossary_enforce_enabled": False,
    "repair_pass_enabled": False,
    "new_terms_suggest_enabled": False,
    "source_clean_enabled": False,
    "context_cache_enabled": False,
    "script_guard_enabled": False,
    "episode_request_mode": "whole",
    "max_lines_per_scene": 50,
    "whole_episode_max_cues": 1200,
    "scene_lookahead_lines": 0,
    "incremental_save_throttle_seconds": 0,
    "sequential_scenes": False,
    "translation_engine": "model",
    "second_engine": "off",
}


def _make_rows(n, *, with_existing_greek=False, duplicate_last=False):
    rows = []
    for i in range(n):
        orig = f"Hello number {i + 1}"
        if duplicate_last and i == n - 1 and n >= 2:
            orig = "Hello number 2"
        row = {
            "index": i + 1,
            "id": str(i + 1),
            "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},500",
            "original": orig,
            "translated": f"Υπάρχον {i + 1}" if with_existing_greek else "",
            "translations": {"el": f"Υπάρχον {i + 1}"} if with_existing_greek else {},
        }
        rows.append(row)
    return rows


def _setup_project(
    tmp_path,
    monkeypatch,
    n_lines,
    *,
    with_existing_greek=False,
    duplicate_last=False,
    job_id="itest_empty_trans",
):
    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)

    storage.create_project(
        "TP",
        {
            "target_language": "Greek",
            "target_languages": ["Greek"],
            "settings": {"translation_model": "gemini-flash-lite-latest"},
        },
    )
    storage.save_episode(
        "TP",
        "E01",
        _make_rows(
            n_lines,
            with_existing_greek=with_existing_greek,
            duplicate_last=duplicate_last,
        ),
        {"arr_media_path": None, "translated": with_existing_greek},
    )

    jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])
    return job_id


async def _run_atomic(job_id, config):
    return await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP",
        episode_name="E01",
        target_lang="Greek",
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
async def test_atomic_whole_episode_empty_outputs_trigger_low_coverage_retry(tmp_path, monkeypatch):
    """5 of 10 empty/whitespace JSON translations must drop coverage to 50% and trigger force_echo retry."""
    job_id = _setup_project(tmp_path, monkeypatch, n_lines=10, job_id="itest_whole_empty")
    calls = []

    async def scripted_generate(model_name, prompt, **kwargs):
        calls.append({"role": kwargs.get("role"), "prompt": prompt})
        if len(calls) == 1:
            # First pass: 5 valid lines, 5 empty/whitespace lines -> 50% coverage (< 90%).
            lines = []
            for i in range(1, 11):
                if i <= 5:
                    lines.append({"i": i, "t": f"Μετάφραση {i}"})
                elif i % 2 == 0:
                    lines.append({"i": i, "t": ""})
                else:
                    lines.append({"i": i, "t": "   \t"})
            return json.dumps({"lines": lines})
        # Second pass (force_echo retry): all 10 cues with valid source echo and text.
        return json.dumps({
            "lines": [
                {"i": i, "s": f"Hello number {i}", "t": f"Ανακτημένη {i}"}
                for i in range(1, 11)
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)

    ok = await _run_atomic(job_id, {**BASE_ATOMIC_CONFIG, "episode_request_mode": "whole"})

    assert ok is True
    assert len(calls) == 2
    assert any("low coverage (5/10)" in log for log in jobs[job_id].logs)
    data = storage.load_episode("TP", "E01")["data"]
    assert [row["translations"]["el"] for row in data] == [f"Ανακτημένη {i}" for i in range(1, 11)]


@pytest.mark.asyncio
async def test_atomic_scene_mode_empty_outputs_trigger_localized_repair(tmp_path, monkeypatch):
    """Empty/whitespace or sanitizer-wiped scene outputs must be excluded from scene_mapped and repaired."""
    job_id = _setup_project(tmp_path, monkeypatch, n_lines=6, job_id="itest_scene_empty")
    calls = []

    async def scripted_generate(model_name, prompt, **kwargs):
        calls.append({"role": kwargs.get("role"), "prompt": prompt})
        if len(calls) == 1:
            # Lines 4 and 6 are empty/whitespace in JSON.
            return json.dumps({
                "lines": [
                    {"i": 1, "t": "Σκηνή 1"},
                    {"i": 2, "t": "Σκηνή 2"},
                    {"i": 3, "t": "Σκηνή 3"},
                    {"i": 4, "t": ""},
                    {"i": 5, "t": "Σκηνή 5"},
                    {"i": 6, "t": "   "},
                ]
            })
        # Localized sub-chunk repair for the 2 dropped cues (lines 4 and 6).
        return json.dumps({
            "lines": [
                {"i": 1, "t": "Επισκευή 4"},
                {"i": 2, "t": "Επισκευή 6"},
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)

    ok = await _run_atomic(job_id, {**BASE_ATOMIC_CONFIG, "episode_request_mode": "scenes"})

    assert ok is True
    assert len(calls) == 2
    assert calls[1]["role"] == "repair"
    assert "Hello number 4" in calls[1]["prompt"]
    assert "Hello number 6" in calls[1]["prompt"]
    data = storage.load_episode("TP", "E01")["data"]
    assert [row["translations"]["el"] for row in data] == [
        "Σκηνή 1",
        "Σκηνή 2",
        "Σκηνή 3",
        "Επισκευή 4",
        "Σκηνή 5",
        "Επισκευή 6",
    ]


@pytest.mark.asyncio
async def test_atomic_scene_mode_post_sanitization_empty_triggers_localized_repair(tmp_path, monkeypatch):
    """Even if parse_structured returns whitespace-only text, scene write loop skips it and triggers repair."""
    job_id = _setup_project(tmp_path, monkeypatch, n_lines=4, job_id="itest_scene_guard")
    calls = []

    async def scripted_generate(model_name, prompt, **kwargs):
        calls.append({"role": kwargs.get("role"), "prompt": prompt})
        if len(calls) == 1:
            return "scene_pass"
        return "repair_pass"

    def fake_parse_structured(text, **kwargs):
        if text == "scene_pass":
            # Simulate a bypass returning whitespace-only text for line 3.
            return [
                {"index": 1, "text": "Γραμμή 1"},
                {"index": 2, "text": "Γραμμή 2"},
                {"index": 3, "text": "   "},
                {"index": 4, "text": "Γραμμή 4"},
            ]
        return [{"index": 1, "text": "Επισκευασμένη 3"}]

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
    monkeypatch.setattr(atomic_runner, "parse_structured", fake_parse_structured)

    ok = await _run_atomic(job_id, {**BASE_ATOMIC_CONFIG, "episode_request_mode": "scenes"})

    assert ok is True
    assert len(calls) == 2
    assert calls[1]["role"] == "repair"
    data = storage.load_episode("TP", "E01")["data"]
    assert [row["translations"]["el"] for row in data] == [
        "Γραμμή 1",
        "Γραμμή 2",
        "Επισκευασμένη 3",
        "Γραμμή 4",
    ]


@pytest.mark.asyncio
async def test_targeted_retranslation_preserves_existing_subtitles_on_empty_output(tmp_path, monkeypatch):
    """_process_targeted_retranslation must not overwrite existing translations or followers with empty strings."""
    job_id = _setup_project(
        tmp_path,
        monkeypatch,
        n_lines=3,
        with_existing_greek=True,
        duplicate_last=True,  # line 3 has same original as line 2 -> follower of line 2
        job_id="itest_targeted_empty",
    )

    # Mock LLM to return valid update for line 1 and empty text for line 2 (which has follower line 3).
    async def fake_generate(**kwargs):
        return json.dumps({
            "lines": [
                {"i": 1, "t": "Ενημερωμένο 1"},
                {"i": 2, "t": "   "},
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr(
        "services.translation.export_formatter.auto_export_translated_subtitle",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"context_cache_enabled": False, "character_profiles_enabled": False, "tm_enabled": False},
    )

    await batch_runner._process_targeted_retranslation(
        job_id=job_id,
        project_name="TP",
        affected_terms=["Hello"],
        model="gemini-flash-lite-latest",
    )

    assert jobs[job_id].status == "completed"
    data = storage.load_episode("TP", "E01")["data"]
    assert data[0]["translated"] == "Ενημερωμένο 1"
    assert data[0]["translations"]["el"] == "Ενημερωμένο 1"
    # Line 2 and its deduplicated follower line 3 must preserve their existing valid translations.
    assert data[1]["translated"] == "Υπάρχον 2"
    assert data[1]["translations"]["el"] == "Υπάρχον 2"
    assert data[2]["translated"] == "Υπάρχον 3"
    assert data[2]["translations"]["el"] == "Υπάρχον 3"


@pytest.mark.asyncio
@pytest.mark.parametrize("episode_mode", ["whole", "scenes"])
async def test_comparison_retranslation_skips_empty_outputs_in_place_and_comparisons(
    tmp_path, monkeypatch, episode_mode
):
    """_process_retranslation_for_comparison must not store empty strings in comparisons or overwrite existing rows."""
    job_id = _setup_project(
        tmp_path,
        monkeypatch,
        n_lines=3,
        with_existing_greek=True,
        duplicate_last=True,  # line 3 is follower of line 2
        job_id=f"itest_cmp_empty_{episode_mode}",
    )

    async def fake_generate(**kwargs):
        return json.dumps({
            "lines": [
                {"i": 1, "t": "Νέα σύγκριση 1"},
                {"i": 2, "t": ""},
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {
            "context_cache_enabled": False,
            "character_profiles_enabled": False,
            "episode_request_mode": episode_mode,
        },
    )

    await batch_runner._process_retranslation_for_comparison(
        job_id=job_id,
        project_name="TP",
        episode_name="E01",
        target_lang="Greek",
        model_name="gemini-flash-lite-latest",
        comparison_key="cmp_empty_test",
        apply_in_place=True,
    )

    assert jobs[job_id].status == "completed"
    data = storage.load_episode("TP", "E01")["data"]

    # Line 1 updated in place and recorded in comparisons.
    assert data[0]["translated"] == "Νέα σύγκριση 1"
    assert data[0]["previous_translated"] == "Υπάρχον 1"
    assert data[0]["comparisons"]["cmp_empty_test"] == "Νέα σύγκριση 1"

    # Line 2 and follower line 3 received empty output -> existing valid translations preserved,
    # and no empty string written to comparisons.
    assert data[1]["translated"] == "Υπάρχον 2"
    assert data[1]["translations"]["el"] == "Υπάρχον 2"
    assert "cmp_empty_test" not in (data[1].get("comparisons") or {})
    assert data[1].get("previous_translated") is None

    assert data[2]["translated"] == "Υπάρχον 3"
    assert data[2]["translations"]["el"] == "Υπάρχον 3"
    assert "cmp_empty_test" not in (data[2].get("comparisons") or {})
    assert data[2].get("previous_translated") is None
