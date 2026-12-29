"""Tests for batched missing-line recovery with structured JSON and merged context windows."""

import json
import re
from unittest.mock import MagicMock

import pytest

from services import agy_llm
from services.translation import atomic_runner, line_recovery
from services.translation.line_recovery import (
    MISSING_LINE_BATCH_SIZE,
    _build_merged_context_windows,
    _translate_missing_lines_with_context,
    translate_project_missing_lines,
)
from utils import storage
from utils.jobs_manager import create_job, jobs
from utils.rate_limiter import DailyLimitExhausted
from utils.structured_output import SceneTranslationResponse


def _make_episode(total_lines: int, missing_indices: set, lang_code: str = "el"):
    cues = []
    for i in range(total_lines):
        cue = {
            "index": i + 1,
            "start": f"00:00:{i // 60:02d},{i % 60:02d}0",
            "end": f"00:00:{i // 60:02d},{i % 60:02d}9",
            "original": f"English line {i + 1}",
            "translations": {},
        }
        if i not in missing_indices:
            text = f"Existing {lang_code} {i + 1}"
            cue["translations"][lang_code] = text
            if lang_code == "el":
                cue["translated"] = text
        cues.append(cue)
    return cues


def test_build_merged_context_windows_deduplicates_overlapping_neighbors():
    parsed_srt = [{"original": f"Line {i}"} for i in range(30)]
    # Missing at 2, 4, 6 (overlapping +/-2 windows -> [0, 8]) and 20 (separate -> [18, 22])
    windows = _build_merged_context_windows(parsed_srt, [6, 2, 4, 20, 4], radius=2)
    assert windows == [(0, 8), (18, 22)]

    # Verify zero overlap across all windows
    seen = []
    for start, end in windows:
        seen.extend(range(start, end + 1))
    assert len(seen) == len(set(seen))


@pytest.mark.asyncio
async def test_50_missing_lines_trigger_two_repair_calls_without_duplicate_neighbors(tmp_path, monkeypatch):
    """50 missing lines in one episode trigger 2 generate() calls with role='repair'
    and no duplicated neighbor context lines within a batch."""
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(line_recovery, "auto_export_translated_subtitle", lambda *a, **k: None)

    project_name = "Batch50Proj"
    storage.create_project(project_name, {"show_name": project_name, "target_language": "Greek"})
    # 70 total lines; 50 missing lines (indices 5..54) so neighbors overlap heavily
    missing_indices = set(range(5, 55))
    cues = _make_episode(70, missing_indices, lang_code="el")
    storage.save_episode(project_name, "S01E01", cues, {"translated": True})

    generate_calls = []

    async def fake_generate(model_name, prompt, **kwargs):
        generate_calls.append({"model_name": model_name, "prompt": prompt, "kwargs": kwargs})
        # Extract every English line number in prompt and verify uniqueness (no duplicated neighbors)
        line_nums = [int(m) for m in re.findall(r"^\[(?:TARGET \d+|CONTEXT)\]\s+EN: English line (\d+)\b", prompt, re.MULTILINE)]
        assert len(line_nums) == len(set(line_nums)), f"Duplicated context lines in prompt: {line_nums}"

        targets = [
            (int(t_num), int(ep_num))
            for t_num, ep_num in re.findall(
                r"^\[TARGET (\d+)\]\s+EN: English line (\d+)\s*\|\s*Greek:\s*\[MISSING\]$",
                prompt,
                re.MULTILINE,
            )
        ]
        assert [t for t, _ in targets] == list(range(1, MISSING_LINE_BATCH_SIZE + 1))
        missing_ep_nums = [ep for _, ep in targets]
        # Verify +/-2 neighbors of first and last missing cues in batch are present as read-only context
        assert (missing_ep_nums[0] - 2) in line_nums
        assert (missing_ep_nums[0] - 1) in line_nums
        assert (missing_ep_nums[-1] + 1) in line_nums
        assert (missing_ep_nums[-1] + 2) in line_nums

        return json.dumps({
            "lines": [{"i": t_num, "t": f"Μετάφραση {ep_num}"} for t_num, ep_num in targets]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = create_job("translate_missing", project_name=project_name)
    await translate_project_missing_lines(job_id, project_name)

    assert jobs[job_id].status == "completed"
    assert len(generate_calls) == 2
    for call in generate_calls:
        assert call["kwargs"]["role"] == "repair"
        assert call["kwargs"]["response_schema"] is SceneTranslationResponse

    saved = storage.load_episode(project_name, "S01E01")["data"]
    for idx in missing_indices:
        assert saved[idx]["translations"]["el"] == f"Μετάφραση {idx + 1}"
        assert saved[idx]["translated"] == f"Μετάφραση {idx + 1}"
        assert saved[idx]["needs_review"] is True
        assert "context-aware fallback" in saved[idx]["review_issues"]


@pytest.mark.asyncio
async def test_metadata_loaded_once_and_translated_map_built_once_for_greek_job(tmp_path, monkeypatch):
    """storage.load_project_metadata is called once during a multi-line Greek recovery job,
    translated_map is built once per episode/language and updated in place across batches,
    and Japanese-origin Greek tonos normalization is applied."""
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(line_recovery, "auto_export_translated_subtitle", lambda *a, **k: None)

    project_name = "AnimeGreekProj"
    storage.create_project(
        project_name,
        {"show_name": project_name, "target_language": "Greek", "is_anime": True},
    )
    # 30 contiguous missing lines (indices 2..31) -> 2 batches (25 + 5).
    # Line 27 (index 26, cue 27) is the last line of batch 1; batch 2 starts at cue 28
    # and should see cue 27's recovered translation in its +/-2 context window!
    missing_indices = set(range(2, 32))
    cues = _make_episode(35, missing_indices, lang_code="el")
    storage.save_episode(project_name, "S01E01", cues, {"translated": True})

    real_load_meta = storage.load_project_metadata
    meta_calls = 0

    def counting_load_meta(proj):
        nonlocal meta_calls
        meta_calls += 1
        return real_load_meta(proj)

    monkeypatch.setattr(storage, "load_project_metadata", counting_load_meta)

    real_build_map = line_recovery._build_translated_map
    map_build_calls = 0

    def counting_build_map(*args, **kwargs):
        nonlocal map_build_calls
        map_build_calls += 1
        return real_build_map(*args, **kwargs)

    monkeypatch.setattr(line_recovery, "_build_translated_map", counting_build_map)

    tonos_calls = []

    def spy_tonos(text):
        tonos_calls.append(text)
        return text.replace("Σακουρα", "Σάκουρα")

    monkeypatch.setattr("utils.text_normalize.fix_japanese_name_greek_tonos", spy_tonos)

    prompts_seen = []

    async def fake_generate(model_name, prompt, **kwargs):
        prompts_seen.append(prompt)
        targets = [
            (int(t_num), int(ep_num))
            for t_num, ep_num in re.findall(
                r"^\[TARGET (\d+)\]\s+EN: English line (\d+)\s*\|\s*Greek:\s*\[MISSING\]$",
                prompt,
                re.MULTILINE,
            )
        ]
        return json.dumps({
            "lines": [{"i": t_num, "t": f"Σακουρα γραμμή {ep_num}"} for t_num, ep_num in targets]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = create_job("translate_missing", project_name=project_name)
    await translate_project_missing_lines(job_id, project_name)

    assert jobs[job_id].status == "completed"
    assert meta_calls == 1
    assert map_build_calls == 1
    assert len(prompts_seen) == 2
    assert len(tonos_calls) == 30

    # Batch 2 must see Batch 1's recovered translation for cue 27 in its earlier context!
    assert "[CONTEXT] EN: English line 27 | Greek: Σάκουρα γραμμή 27" in prompts_seen[1]

    saved = storage.load_episode(project_name, "S01E01")["data"]
    assert saved[2]["translations"]["el"] == "Σάκουρα γραμμή 3"
    assert saved[31]["translations"]["el"] == "Σάκουρα γραμμή 32"


@pytest.mark.asyncio
async def test_partial_structured_json_response_applies_returned_and_leaves_omitted_unmodified(monkeypatch):
    """Partial structured JSON responses apply all returned indices and leave omitted indices unmapped."""
    parsed_srt = _make_episode(10, {2, 5, 8}, lang_code="el")
    translated_map = {i: parsed_srt[i]["translations"]["el"] for i in range(10) if i not in {2, 5, 8}}

    async def partial_generate(model_name, prompt, **kwargs):
        assert kwargs["role"] == "repair"
        assert kwargs["response_schema"] is SceneTranslationResponse
        # Omit target 2 (episode index 5, 1-based cue 6)
        return json.dumps({
            "lines": [
                {"i": 1, "t": "Κείμενο 3"},
                {"i": 3, "t": "Κείμενο 9"},
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", partial_generate)

    recovered = await _translate_missing_lines_with_context(
        project_name="PartialProj",
        episode_name="S01E01",
        line_indices=[2, 5, 8],
        parsed_srt=parsed_srt,
        translated_map=translated_map,
        target_lang_name="Greek",
        target_lang_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        is_japanese=False,
    )

    assert recovered == {2: "Κείμενο 3", 8: "Κείμενο 9"}
    assert 5 not in recovered
    # Original parsed_srt entries untouched by helper itself
    assert parsed_srt[5]["translations"] == {}


@pytest.mark.asyncio
async def test_structured_output_disabled_falls_back_to_numbered_text_parsing(monkeypatch):
    """When structured output is disabled for the model, response_schema is None and
    parse_translations_from_text parses numbered output."""
    parsed_srt = _make_episode(8, {1, 4}, lang_code="es")
    translated_map = {i: parsed_srt[i]["translations"]["es"] for i in range(8) if i not in {1, 4}}

    monkeypatch.setattr("utils.structured_output.use_structured_output", lambda _m: False)

    captured_kwargs = {}

    async def text_generate(model_name, prompt, **kwargs):
        captured_kwargs.update(kwargs)
        return "1| Hola línea 2\n2| Hola línea 5"

    monkeypatch.setattr("adk_agents.llm_factory.generate", text_generate)

    recovered = await _translate_missing_lines_with_context(
        project_name="TextFallbackProj",
        episode_name="S01E01",
        line_indices=[1, 4],
        parsed_srt=parsed_srt,
        translated_map=translated_map,
        target_lang_name="Spanish",
        target_lang_code="es",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        is_japanese=False,
    )

    assert captured_kwargs["role"] == "repair"
    assert captured_kwargs["response_schema"] is None
    assert recovered == {1: "Hola línea 2", 4: "Hola línea 5"}


@pytest.mark.asyncio
async def test_daily_limit_exhausted_propagates_without_swallowing(monkeypatch):
    """DailyLimitExhausted must propagate from _translate_missing_lines_with_context."""
    parsed_srt = _make_episode(6, {2, 3}, lang_code="el")

    async def quota_generate(*args, **kwargs):
        raise DailyLimitExhausted("gemini-2.5-flash", "quota exceeded")

    monkeypatch.setattr("adk_agents.llm_factory.generate", quota_generate)

    with pytest.raises(DailyLimitExhausted):
        await _translate_missing_lines_with_context(
            project_name="QuotaProj",
            episode_name="S01E01",
            line_indices=[2, 3],
            parsed_srt=parsed_srt,
            translated_map={},
            target_lang_name="Greek",
            target_lang_code="el",
            model_name="gemini-2.5-flash",
            rate_limiter=MagicMock(),
            is_japanese=False,
        )


@pytest.mark.asyncio
async def test_translate_project_missing_lines_checks_cancellation_before_each_batch(tmp_path, monkeypatch):
    """Cancelling the job during batch 1 prevents batch 2 from running."""
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(line_recovery, "auto_export_translated_subtitle", lambda *a, **k: None)

    project_name = "CancelProj"
    storage.create_project(project_name, {"show_name": project_name, "target_language": "Greek"})
    cues = _make_episode(60, set(range(5, 55)), lang_code="el")
    storage.save_episode(project_name, "S01E01", cues, {"translated": True})

    job_id = create_job("translate_missing", project_name=project_name)
    calls = 0

    async def cancelling_generate(model_name, prompt, **kwargs):
        nonlocal calls
        calls += 1
        # User cancels while batch 1 is executing
        jobs[job_id].cancelled = True
        missing_nums = [
            int(m) for m in re.findall(r"^\[TARGET (\d+)\]\s+EN:.*\|\s+Greek:\s+\[MISSING\]$", prompt, re.MULTILINE)
        ]
        return json.dumps({"lines": [{"i": n, "t": f"Γραμμή {n}"} for n in missing_nums]})

    monkeypatch.setattr("adk_agents.llm_factory.generate", cancelling_generate)

    await translate_project_missing_lines(job_id, project_name)

    assert calls == 1
    assert jobs[job_id].status == "cancelled"


@pytest.mark.asyncio
async def test_atomic_runner_issues_at_most_one_batched_fallback_for_25_still_missing_lines(tmp_path, monkeypatch):
    """atomic_runner issues 1 batched context fallback call for up to 25 still_missing lines
    and forwards only unrecovered lines to the agent CLI fallback."""
    import asyncio
    import utils.metadata_index as metadata_index
    from utils.rate_limiter import no_op_rate_limiter

    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)
    monkeypatch.setattr(
        "services.translation.export_formatter.auto_export_translated_subtitle",
        lambda *a, **k: None,
    )

    project_name = "AtomicBatchProj"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "settings": {"translation_model": "gemini-flash-lite-latest"},
        },
    )
    # 150 lines; initial translation drops 25 lines (indices 10..34, <20% atomic threshold).
    total_lines = 150
    dropped_indices = set(range(10, 35))
    cues = [
        {
            "id": str(i + 1),
            "timecode": f"00:{i // 60:02d}:{i % 60:02d},000 --> 00:{i // 60:02d}:{i % 60:02d},500",
            "original": f"Line {i + 1}",
            "translated": "",
            "translations": {},
        }
        for i in range(total_lines)
    ]
    storage.save_episode(project_name, "E01", cues, {"arr_media_path": None})

    repair_context_calls = []

    async def scripted_generate(model_name, prompt, **kwargs):
        role = kwargs.get("role")
        if role == "repair" and "[MISSING]" in prompt:
            repair_context_calls.append({"prompt": prompt, "kwargs": kwargs})
            targets = [
                (int(t_num), int(ep_num))
                for t_num, ep_num in re.findall(
                    r"^\[TARGET (\d+)\]\s+EN: Line (\d+)\s*\|\s*Greek:\s*\[MISSING\]$",
                    prompt,
                    re.MULTILINE,
                )
            ]
            # Return 23 of the 25 lines, intentionally omitting targets 1 and 2 (cues 11 and 12, indices 10 and 11)
            return json.dumps({
                "lines": [
                    {"i": t_num, "t": f"Επισκευή {ep_num}"}
                    for t_num, ep_num in targets
                    if ep_num not in (11, 12)
                ]
            })
        if role == "repair":
            # Localized sub-chunk repair fails to recover dropped lines
            return ""
        # Initial translation returns all lines except dropped_indices
        return "\n".join(
            f"{i + 1}| Αρχική {i + 1}"
            for i in range(total_lines)
            if i not in dropped_indices
        )

    async def noop_repair_pass(**kwargs):
        return 0

    cli_calls = []

    async def fake_cli_translate(proj, ep, parsed_srt, indices, lang_code, is_primary):
        cli_calls.append(list(indices))
        return {idx: f"CLI {idx + 1}" for idx in indices}

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
    monkeypatch.setattr("utils.qc_funnel.run_repair_pass", noop_repair_pass)
    monkeypatch.setattr(agy_llm, "cli_ready", lambda: True)
    monkeypatch.setattr(agy_llm, "atranslate_lines", fake_cli_translate)

    job_id = create_job("batch_translate", project_name=project_name)
    cfg = {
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
        "max_lines_per_scene": 200,
        "whole_episode_max_cues": 1200,
        "scene_lookahead_lines": 0,
        "incremental_save_throttle_seconds": 0,
        "sequential_scenes": False,
        "translation_engine": "model",
        "second_engine": "refused",
        "structured_output_enabled": True,
    }
    monkeypatch.setattr(storage, "load_global_config", lambda: cfg)

    ok = await atomic_runner._translate_episode_atomic(
        job_id=job_id,
        project_name=project_name,
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-flash-lite-latest",
    )

    assert ok is True
    # Exactly 1 batched context fallback call for all 25 still_missing lines!
    assert len(repair_context_calls) == 1
    assert repair_context_calls[0]["kwargs"]["role"] == "repair"
    assert repair_context_calls[0]["kwargs"]["response_schema"] is SceneTranslationResponse

    # Only the 2 unrecovered lines (indices 10, 11) were forwarded to agent CLI fallback!
    assert cli_calls == [[10, 11]]

    saved = storage.load_episode(project_name, "E01")["data"]
    assert saved[10]["translations"]["el"] == "CLI 11"
    assert saved[11]["translations"]["el"] == "CLI 12"
    for idx in range(12, 35):
        assert saved[idx]["translations"]["el"] == f"Επισκευή {idx + 1}"
        assert saved[idx]["translated"] == f"Επισκευή {idx + 1}"
        assert saved[idx]["needs_review"] is True
        assert "context fallback" in saved[idx]["review_issues"]


@pytest.mark.asyncio
async def test_translate_project_missing_lines_skips_ass_passthrough_only_episode(tmp_path, monkeypatch):
    """Episodes with only translated dialogue and non-translatable ASS drawing/karaoke cues
    must trigger zero model calls, zero exports, and leave passthrough cues untouched."""
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)

    export_calls = []
    monkeypatch.setattr(
        line_recovery,
        "auto_export_translated_subtitle",
        lambda *a, **k: export_calls.append((a, k)),
    )

    project_name = "AssPassthroughOnlyProj"
    storage.create_project(project_name, {"show_name": project_name, "target_language": "Greek"})
    cues = [
        {
            "index": 1,
            "start": "00:00:01,000",
            "end": "00:00:03,000",
            "original": "Hello there.",
            "translated": "Γεια σου.",
            "translations": {"el": "Γεια σου."},
            "_ass": {"kind": "dialogue", "translatable": True},
        },
        {
            "index": 2,
            "start": "00:00:03,000",
            "end": "00:00:05,000",
            "original": "m 0 0 l 100 0 100 100 0 100",
            "translated": "",
            "translations": {},
            "_ass": {"kind": "drawing", "translatable": False},
        },
        {
            "index": 3,
            "start": "00:00:05,000",
            "end": "00:00:08,000",
            "original": "{\\k20}La {\\k20}la {\\k30}la",
            "translated": "",
            "translations": {},
            "_ass": {"kind": "karaoke", "translatable": False},
        },
    ]
    storage.save_episode(project_name, "S01E01", cues, {"translated": True})

    generate_calls = []

    async def fail_if_called(*args, **kwargs):
        generate_calls.append((args, kwargs))
        raise AssertionError("generate() should not be called for non-translatable ASS cues")

    monkeypatch.setattr("adk_agents.llm_factory.generate", fail_if_called)

    job_id = create_job("translate_missing", project_name=project_name)
    await translate_project_missing_lines(job_id, project_name)

    assert jobs[job_id].status == "completed"
    assert jobs[job_id].message == "No missing lines found."
    assert generate_calls == []
    assert export_calls == []

    saved = storage.load_episode(project_name, "S01E01")["data"]
    assert saved[1]["translated"] == ""
    assert saved[1]["translations"] == {}
    assert "needs_review" not in saved[1]
    assert saved[2]["translated"] == ""
    assert saved[2]["translations"] == {}
    assert "needs_review" not in saved[2]


@pytest.mark.asyncio
async def test_translate_project_missing_lines_mixed_ass_episode_only_recovers_dialogue(tmp_path, monkeypatch):
    """In a mixed episode with a missing dialogue cue and neighboring non-translatable ASS cues,
    only translatable missing cues (including _ass=None/non-dict) are recovered and flagged,
    while neighboring passthrough cues remain untouched and appear safely in context windows."""
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)

    export_calls = []
    monkeypatch.setattr(
        line_recovery,
        "auto_export_translated_subtitle",
        lambda *a, **k: export_calls.append((a, k)),
    )

    project_name = "AssMixedProj"
    storage.create_project(project_name, {"show_name": project_name, "target_language": "Greek"})
    cues = [
        {
            "index": 1,
            "start": "00:00:01,000",
            "end": "00:00:02,000",
            "original": "m 0 0 l 50 50",
            "translated": "",
            "translations": {},
            "_ass": {"kind": "drawing", "translatable": False},
        },
        {
            "index": 2,
            "start": "00:00:02,000",
            "end": "00:00:04,000",
            "original": "Missing dialogue line.",
            "translated": "",
            "translations": {},
            "_ass": {"kind": "dialogue", "translatable": True},
        },
        {
            "index": 3,
            "start": "00:00:04,000",
            "end": "00:00:06,000",
            "original": "{\\k30}Karaoke lyric",
            "translated": "",
            "translations": {},
            "_ass": {"kind": "karaoke", "translatable": False},
        },
        {
            "index": 4,
            "start": "00:00:06,000",
            "end": "00:00:08,000",
            "original": "Dialogue with null ass metadata.",
            "translated": "",
            "translations": {},
            "_ass": None,
        },
        {
            "index": 5,
            "start": "00:00:08,000",
            "end": "00:00:10,000",
            "original": "Dialogue with non-dict ass metadata.",
            "translated": "",
            "translations": {},
            "_ass": "unexpected",
        },
    ]
    storage.save_episode(project_name, "S01E01", cues, {"translated": True})

    prompts_seen = []

    async def fake_generate(model_name, prompt, **kwargs):
        prompts_seen.append(prompt)
        target_nums = [
            int(m) for m in re.findall(r"^\[TARGET (\d+)\]\s+EN:.*\|\s+Greek:\s+\[MISSING\]$", prompt, re.MULTILINE)
        ]
        assert target_nums == [1, 2, 3]
        # Neighboring passthrough cues appear in read-only context with their original text preserved
        assert "[CONTEXT] EN: m 0 0 l 50 50 | Greek: m 0 0 l 50 50" in prompt
        assert "[CONTEXT] EN: {\\k30}Karaoke lyric | Greek: {\\k30}Karaoke lyric" in prompt
        return json.dumps({
            "lines": [
                {"i": 1, "t": "Χαμένη γραμμή διαλόγου."},
                {"i": 2, "t": "Διάλογος με κενό ass."},
                {"i": 3, "t": "Διάλογος με μη-dict ass."},
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = create_job("translate_missing", project_name=project_name)
    await translate_project_missing_lines(job_id, project_name)

    assert jobs[job_id].status == "completed"
    assert len(prompts_seen) == 1
    assert len(export_calls) == 1

    saved = storage.load_episode(project_name, "S01E01")["data"]
    # Passthrough ASS cues untouched
    assert saved[0]["translated"] == ""
    assert saved[0]["translations"] == {}
    assert "needs_review" not in saved[0]
    assert saved[2]["translated"] == ""
    assert saved[2]["translations"] == {}
    assert "needs_review" not in saved[2]

    # Translatable missing dialogue cues recovered and flagged
    assert saved[1]["translations"]["el"] == "Χαμένη γραμμή διαλόγου."
    assert saved[1]["translated"] == "Χαμένη γραμμή διαλόγου."
    assert saved[1]["needs_review"] is True
    assert saved[3]["translations"]["el"] == "Διάλογος με κενό ass."
    assert saved[3]["needs_review"] is True
    assert saved[4]["translations"]["el"] == "Διάλογος με μη-dict ass."
    assert saved[4]["needs_review"] is True


@pytest.mark.asyncio
async def test_translate_missing_lines_with_context_filters_non_translatable_indices(monkeypatch):
    """Direct callers passing non-translatable ASS or blank cue indices to
    _translate_missing_lines_with_context must not send them to the model."""
    parsed_srt = [
        {
            "index": 1,
            "original": "m 0 0 l 10 10",
            "translations": {},
            "_ass": {"kind": "drawing", "translatable": False},
        },
        {
            "index": 2,
            "original": "   ",
            "translations": {},
        },
        {
            "index": 3,
            "original": "Actual dialogue.",
            "translations": {},
        },
    ]

    generate_calls = []

    async def fake_generate(model_name, prompt, **kwargs):
        generate_calls.append(prompt)
        target_nums = [
            int(m) for m in re.findall(r"^\[TARGET (\d+)\]\s+EN:.*\|\s+Greek:\s+\[MISSING\]$", prompt, re.MULTILINE)
        ]
        assert target_nums == [1]
        assert "[TARGET 1] EN: Actual dialogue. | Greek: [MISSING]" in prompt
        return json.dumps({"lines": [{"i": 1, "t": "Πραγματικός διάλογος."}]})

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    # All non-translatable -> zero LLM calls
    recovered_none = await _translate_missing_lines_with_context(
        project_name="DirectFilterProj",
        episode_name="S01E01",
        line_indices=[0, 1],
        parsed_srt=parsed_srt,
        translated_map={0: "m 0 0 l 10 10", 1: ""},
        target_lang_name="Greek",
        target_lang_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        is_japanese=False,
        primary_lang_code="el",
    )
    assert recovered_none == {}
    assert generate_calls == []

    # Mixed -> only index 2 (1-based cue 3) sent to model
    recovered_mixed = await _translate_missing_lines_with_context(
        project_name="DirectFilterProj",
        episode_name="S01E01",
        line_indices=[0, 1, 2],
        parsed_srt=parsed_srt,
        translated_map={0: "m 0 0 l 10 10", 1: ""},
        target_lang_name="Greek",
        target_lang_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        is_japanese=False,
        primary_lang_code="el",
    )
    assert recovered_mixed == {2: "Πραγματικός διάλογος."}
    assert len(generate_calls) == 1



@pytest.mark.asyncio
async def test_context_recovery_injects_matched_glossary_terms_preserving_structured_json(monkeypatch):
    """_translate_missing_lines_with_context injects only batch-matched glossary terms
    (respecting vocab) while keeping SceneTranslationResponse structured JSON parsing intact."""
    from utils.glossary_judgment import vocabulary

    parsed_srt = _make_episode(8, {3}, lang_code="el")
    # Neighbor cue (index 2) mentions Citadel; missing cue (index 3) mentions Guild and pillar.
    parsed_srt[2]["original"] = "The Citadel stands tall."
    parsed_srt[3]["original"] = "Welcome to the Guild beside the pillar."
    translated_map = {i: parsed_srt[i]["translations"]["el"] for i in range(8) if i != 3}

    glossary = {
        "terms": [
            {"term": "Guild", "translation": "Συντεχνία"},
            {"term": "Pillar", "translation": "Πυλώνας"},
            {"term": "Citadel", "translation": "Ακρόπολη"},
        ]
    }
    project_vocab = vocabulary(["the pillar fell", "behind the pillar", "a stone pillar"])

    captured = []

    async def fake_generate(model_name, prompt, **kwargs):
        captured.append({"prompt": prompt, "kwargs": kwargs})
        return json.dumps({
            "lines": [{"i": 1, "t": "Καλώς ήρθες στη Συντεχνία δίπλα στην κολόνα."}]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    recovered = await _translate_missing_lines_with_context(
        project_name="GlossaryCtxProj",
        episode_name="S01E01",
        line_indices=[3],
        parsed_srt=parsed_srt,
        translated_map=translated_map,
        target_lang_name="Greek",
        target_lang_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        is_japanese=False,
        glossary=glossary,
        vocab=project_vocab,
    )

    assert len(captured) == 1
    prompt = captured[0]["prompt"]
    assert captured[0]["kwargs"]["role"] == "repair"
    assert captured[0]["kwargs"]["response_schema"] is SceneTranslationResponse
    assert "Required glossary terms" in prompt
    assert "'Guild' -> 'Συντεχνία'" in prompt
    # Citadel only appears in a non-missing neighbor line; Pillar is suppressed by vocab.
    assert "'Citadel'" not in prompt
    assert "Ακρόπολη" not in prompt
    assert "'Pillar'" not in prompt
    assert "Πυλώνας" not in prompt
    assert recovered == {3: "Καλώς ήρθες στη Συντεχνία δίπλα στην κολόνα."}


@pytest.mark.asyncio
async def test_context_recovery_injects_matched_glossary_terms_with_text_fallback(monkeypatch):
    """When structured output is disabled, matched glossary terms are still injected
    and numbered text fallback parsing remains intact."""
    parsed_srt = _make_episode(6, {2}, lang_code="el")
    parsed_srt[2]["original"] = "Report to the Guild immediately."
    translated_map = {i: parsed_srt[i]["translations"]["el"] for i in range(6) if i != 2}
    glossary = {
        "terms": [
            {"term": "Guild", "translation": "Συντεχνία"},
            {"term": "Citadel", "translation": "Ακρόπολη"},
        ]
    }

    monkeypatch.setattr("utils.structured_output.use_structured_output", lambda _m: False)

    captured = []

    async def text_generate(model_name, prompt, **kwargs):
        captured.append({"prompt": prompt, "kwargs": kwargs})
        return "1| Παρουσιάσου στη Συντεχνία αμέσως."

    monkeypatch.setattr("adk_agents.llm_factory.generate", text_generate)

    recovered = await _translate_missing_lines_with_context(
        project_name="GlossaryTextProj",
        episode_name="S01E01",
        line_indices=[2],
        parsed_srt=parsed_srt,
        translated_map=translated_map,
        target_lang_name="Greek",
        target_lang_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        is_japanese=False,
        glossary=glossary,
    )

    assert len(captured) == 1
    assert captured[0]["kwargs"]["response_schema"] is None
    assert "'Guild' -> 'Συντεχνία'" in captured[0]["prompt"]
    assert "Ακρόπολη" not in captured[0]["prompt"]
    assert recovered == {2: "Παρουσιάσου στη Συντεχνία αμέσως."}


@pytest.mark.asyncio
async def test_atomic_runner_stage1_repair_forwards_glossary_and_vocab_without_stage4_rerepair(tmp_path, monkeypatch):
    """Stage 1 whole-episode missing-line repair forwards both glossary and _glossary_vocab,
    injects matched glossary terms into the repair prompt, avoids scene fallback, and triggers
    zero redundant Stage 4 glossary re-repairs."""
    import asyncio
    import utils.metadata_index as metadata_index
    from utils.glossary_judgment import vocabulary
    from utils.qc_funnel import run_repair_pass as real_run_repair_pass
    from utils.rate_limiter import no_op_rate_limiter

    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)
    monkeypatch.setattr(
        "services.translation.export_formatter.auto_export_translated_subtitle",
        lambda *a, **k: None,
    )

    project_name = "Stage1GlossaryProj"
    glossary = {
        "terms": [
            {"term": "Guild", "translation": "Συντεχνία"},
            {"term": "Pillar", "translation": "Πυλώνας"},
            {"term": "Citadel", "translation": "Ακρόπολη"},
        ]
    }
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "settings": {"translation_model": "gemini-2.5-flash"},
            "glossary": glossary,
        },
    )
    project_vocab = vocabulary(["the pillar fell", "behind the pillar", "a stone pillar"])
    monkeypatch.setattr("utils.glossary_judgment.project_vocabulary", lambda _p: project_vocab)

    total_lines = 20
    cues = [
        {
            "id": str(i + 1),
            "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},500",
            "original": (
                "Welcome to the Guild beside the pillar."
                if i == 10
                else f"Ordinary dialogue line {i + 1}."
            ),
            "translated": "",
            "translations": {},
        }
        for i in range(total_lines)
    ]
    storage.save_episode(project_name, "E01", cues, {"arr_media_path": None})

    repair_calls = []
    generate_roles = []

    async def spy_run_repair_pass(*args, **kwargs):
        repair_calls.append({"args": args, "kwargs": kwargs})
        return await real_run_repair_pass(*args, **kwargs)

    async def scripted_generate(model_name, prompt, **kwargs):
        role = kwargs.get("role")
        generate_roles.append(role)
        if role == "translation":
            # Whole-episode pass drops cue 11 (index 10) -> 19/20 = 95% >= 90%
            return json.dumps({
                "lines": [
                    {"i": i + 1, "t": f"Κανονικός διάλογος {i + 1}."}
                    for i in range(total_lines)
                    if i != 10
                ]
            })
        if role == "repair":
            # Both prompts must contain the matched Guild term and omit Pillar/Citadel
            assert "'Guild' -> 'Συντεχνία'" in prompt
            assert "Πυλώνας" not in prompt
            assert "Ακρόπολη" not in prompt
            if "[MISSING]" in prompt:
                return json.dumps({"lines": []})   # context recovery comes first and finds nothing
            return "1| Καλώς ήρθες στη Συντεχνία δίπλα στην κολόνα."
        raise AssertionError(f"Unexpected generate call with role={role}")

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
    monkeypatch.setattr("utils.qc_funnel.run_repair_pass", spy_run_repair_pass)

    job_id = create_job("batch_translate", project_name=project_name)
    cfg = {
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
        "episode_request_mode": "whole_episode",
        "whole_episode_max_cues": 1200,
        "max_lines_per_scene": 200,
        "scene_lookahead_lines": 0,
        "incremental_save_throttle_seconds": 0,
        "sequential_scenes": False,
        "translation_engine": "model",
        "second_engine": "none",
        "structured_output_enabled": True,
    }
    monkeypatch.setattr(storage, "load_global_config", lambda: cfg)

    ok = await atomic_runner._translate_episode_atomic(
        job_id=job_id,
        project_name=project_name,
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    # 1 translation call (no scene fallback), 1 context recovery, 1 repair call (no Stage 4 re-repair)
    assert generate_roles == ["translation", "repair", "repair"]
    assert len(repair_calls) == 1
    assert repair_calls[0]["kwargs"]["vocab"] == project_vocab
    assert [t["term"] for t in repair_calls[0]["kwargs"]["glossary"]["terms"]] == ["Guild", "Pillar", "Citadel"]

    saved = storage.load_episode(project_name, "E01")["data"]
    assert saved[10]["translations"]["el"] == "Καλώς ήρθες στη Συντεχνία δίπλα στην κολόνα."
    assert not saved[10].get("needs_review")


@pytest.mark.asyncio
async def test_atomic_runner_stage3_repair_and_context_forward_glossary_and_vocab_without_stage4_rerepair(tmp_path, monkeypatch):
    """Stage 3 run_repair_pass (including daily-limit failover retry) and
    _translate_missing_lines_with_context forward glossary and _glossary_vocab and
    avoid triggering redundant Stage 4 glossary re-repairs."""
    import asyncio
    import utils.metadata_index as metadata_index
    from utils.glossary_judgment import vocabulary
    from utils.qc_funnel import run_repair_pass as real_run_repair_pass
    from utils.rate_limiter import no_op_rate_limiter

    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)
    monkeypatch.setattr(
        "services.translation.export_formatter.auto_export_translated_subtitle",
        lambda *a, **k: None,
    )

    project_name = "Stage3GlossaryProj"
    glossary = {
        "terms": [
            {"term": "Guild", "translation": "Συντεχνία"},
            {"term": "Survey Corps", "translation": "Σώμα Αναγνώρισης"},
            {"term": "Pillar", "translation": "Πυλώνας"},
            {"term": "Citadel", "translation": "Ακρόπολη"},
        ]
    }
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "settings": {"translation_model": "gemini-flash-lite-latest"},
            "glossary": glossary,
        },
    )
    project_vocab = vocabulary(["the pillar fell", "behind the pillar", "a stone pillar"])
    monkeypatch.setattr("utils.glossary_judgment.project_vocabulary", lambda _p: project_vocab)

    total_lines = 20
    cues = [
        {
            "id": str(i + 1),
            "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},500",
            "original": (
                "Welcome to the Guild beside the pillar."
                if i == 5
                else (
                    "Join the Survey Corps today."
                    if i == 12
                    else f"Ordinary dialogue line {i + 1}."
                )
            ),
            "translated": "",
            "translations": {},
        }
        for i in range(total_lines)
    ]
    storage.save_episode(project_name, "E01", cues, {"arr_media_path": None})

    repair_pass_calls = []
    ctx_calls = []
    stage3_repair_attempts = 0
    real_ctx_recovery = line_recovery._translate_missing_lines_with_context

    async def spy_run_repair_pass(*args, **kwargs):
        nonlocal stage3_repair_attempts
        repair_pass_calls.append({"args": args, "kwargs": kwargs})
        stage3_repair_attempts += 1
        if stage3_repair_attempts == 1:
            # Trigger daily-limit failover retry in Stage 3
            raise DailyLimitExhausted("gemini-flash-lite-latest", "daily quota")
        return await real_run_repair_pass(*args, **kwargs)

    async def spy_ctx_recovery(*args, **kwargs):
        ctx_calls.append({"args": args, "kwargs": kwargs})
        return await real_ctx_recovery(*args, **kwargs)

    async def scripted_generate(model_name, prompt, **kwargs):
        role = kwargs.get("role")
        if role == "repair" and "[MISSING]" in prompt:
            # Stage 3 context recovery gets both lines first and returns cue 13 (index 12 -> sequential target 2)
            assert "'Guild' -> 'Συντεχνία'" in prompt
            assert "'Survey Corps' -> 'Σώμα Αναγνώρισης'" in prompt
            assert "Ακρόπολη" not in prompt
            return json.dumps({
                "lines": [{"i": 2, "t": "Μπες στο Σώμα Αναγνώρισης σήμερα."}]
            })
        if role == "repair" and "ISSUES:" in prompt:
            # Stage 3 run_repair_pass retry: only the line context left behind (index 5)
            assert "'Guild' -> 'Συντεχνία'" in prompt
            assert "Survey Corps" not in prompt
            assert "Πυλώνας" not in prompt
            assert "Ακρόπολη" not in prompt
            return "1| Καλώς ήρθες στη Συντεχνία δίπλα στην κολόνα."
        if role == "repair":
            # Stage 2 localized sub-chunk repair leaves both missing lines unrecovered
            return ""
        # Initial scene translation drops indices 5 and 12
        return "\n".join(
            f"{i + 1}| Κανονικός διάλογος {i + 1}."
            for i in range(total_lines)
            if i not in (5, 12)
        )

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
    monkeypatch.setattr("utils.qc_funnel.run_repair_pass", spy_run_repair_pass)
    monkeypatch.setattr(atomic_runner, "_translate_missing_lines_with_context", spy_ctx_recovery)

    job_id = create_job("batch_translate", project_name=project_name)
    cfg = {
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
        "max_lines_per_scene": 200,
        "whole_episode_max_cues": 1200,
        "scene_lookahead_lines": 0,
        "incremental_save_throttle_seconds": 0,
        "sequential_scenes": False,
        "translation_engine": "model",
        "second_engine": "none",
        "structured_output_enabled": True,
        "daily_limit_policy": "auto_fallback",
        "fallback_models": ["gemini-2.5-flash"],
    }
    monkeypatch.setattr(storage, "load_global_config", lambda: cfg)

    ok = await atomic_runner._translate_episode_atomic(
        job_id=job_id,
        project_name=project_name,
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-flash-lite-latest",
    )

    assert ok is True
    # 2 run_repair_pass calls in Stage 3 (initial + daily-limit failover retry), 0 in Stage 4!
    assert len(repair_pass_calls) == 2
    for call in repair_pass_calls:
        assert call["kwargs"]["vocab"] == project_vocab
        assert [t["term"] for t in call["kwargs"]["glossary"]["terms"]] == [
            "Guild", "Survey Corps", "Pillar", "Citadel"
        ]
    # 1 context fallback call in Stage 3 with glossary and vocab forwarded
    assert len(ctx_calls) == 1
    assert ctx_calls[0]["kwargs"]["vocab"] == project_vocab
    assert [t["term"] for t in ctx_calls[0]["kwargs"]["glossary"]["terms"]] == [
        "Guild", "Survey Corps", "Pillar", "Citadel"
    ]

    saved = storage.load_episode(project_name, "E01")["data"]
    assert saved[5]["translations"]["el"] == "Καλώς ήρθες στη Συντεχνία δίπλα στην κολόνα."
    assert saved[12]["translations"]["el"] == "Μπες στο Σώμα Αναγνώρισης σήμερα."


@pytest.mark.asyncio
async def test_sparse_missing_cues_map_sequential_batch_indices_without_collision(monkeypatch):
    """Sparse episode cues [0, 2, 4] are labelled [TARGET 1..3] with read-only [CONTEXT]
    neighbors, mapping a sequential 1, 2, 3 response accurately to indices 0, 2, 4 while
    ignoring out-of-range and duplicate indices (both structured JSON and text fallback)."""
    parsed_srt = _make_episode(6, {0, 2, 4}, lang_code="el")
    translated_map = {i: parsed_srt[i]["translations"]["el"] for i in range(6) if i not in {0, 2, 4}}

    prompts_seen = []

    async def structured_generate(model_name, prompt, **kwargs):
        prompts_seen.append(prompt)
        # Sequential target markers 1..3 and read-only context markers without competing cue numbers
        assert "[TARGET 1] EN: English line 1 | Greek: [MISSING]" in prompt
        assert "[CONTEXT] EN: English line 2 | Greek: Existing el 2" in prompt
        assert "[TARGET 2] EN: English line 3 | Greek: [MISSING]" in prompt
        assert "[CONTEXT] EN: English line 4 | Greek: Existing el 4" in prompt
        assert "[TARGET 3] EN: English line 5 | Greek: [MISSING]" in prompt
        assert "[CONTEXT] EN: English line 6 | Greek: Existing el 6" in prompt
        assert not re.search(r"^\[\d+\]\s+EN:", prompt, re.MULTILINE)
        # Include out-of-range indices (0, 4) and a duplicate index (2) to verify they are ignored
        return json.dumps({
            "lines": [
                {"i": 0, "t": "Out of range low"},
                {"i": 1, "t": "Ανάκτηση 1"},
                {"i": 2, "t": "Ανάκτηση 3"},
                {"i": 2, "t": "Διπλότυπη 3"},
                {"i": 3, "t": "Ανάκτηση 5"},
                {"i": 4, "t": "Out of range high"},
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", structured_generate)

    recovered = await _translate_missing_lines_with_context(
        project_name="SparseProj",
        episode_name="S01E01",
        line_indices=[0, 2, 4],
        parsed_srt=parsed_srt,
        translated_map=translated_map,
        target_lang_name="Greek",
        target_lang_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        is_japanese=False,
        primary_lang_code="el",
    )

    assert len(prompts_seen) == 1
    assert recovered == {0: "Ανάκτηση 1", 2: "Ανάκτηση 3", 4: "Ανάκτηση 5"}

    # Verify numbered text fallback mode also maps sequential 1, 2, 3 -> [0, 2, 4]
    monkeypatch.setattr("utils.structured_output.use_structured_output", lambda _m: False)

    async def text_generate(model_name, prompt, **kwargs):
        return "0| Εκτός ορίων χαμηλό\n1| Κείμενο 1\n2| Κείμενο 3\n3| Κείμενο 5\n5| Εκτός ορίων"

    monkeypatch.setattr("adk_agents.llm_factory.generate", text_generate)

    recovered_text = await _translate_missing_lines_with_context(
        project_name="SparseProj",
        episode_name="S01E01",
        line_indices=[0, 2, 4],
        parsed_srt=parsed_srt,
        translated_map=translated_map,
        target_lang_name="Greek",
        target_lang_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        is_japanese=False,
        primary_lang_code="el",
    )
    assert recovered_text == {0: "Κείμενο 1", 2: "Κείμενο 3", 4: "Κείμενο 5"}


@pytest.mark.asyncio
async def test_atomic_runner_dispatches_all_30_still_missing_cues_in_two_chunks(tmp_path, monkeypatch):
    """atomic_runner dispatches all 30 still_missing cues to _translate_missing_lines_with_context
    in two chunks (25 + 5) instead of dropping 5 cues past index 25."""
    import asyncio
    import utils.metadata_index as metadata_index
    from utils.rate_limiter import no_op_rate_limiter

    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)
    monkeypatch.setattr(
        "services.translation.export_formatter.auto_export_translated_subtitle",
        lambda *a, **k: None,
    )

    project_name = "AtomicBatch30Proj"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "settings": {"translation_model": "gemini-flash-lite-latest"},
        },
    )
    # 200 lines; initial translation drops 30 lines (indices 10..39, 15% < 20% threshold).
    total_lines = 200
    dropped_indices = set(range(10, 40))
    cues = [
        {
            "id": str(i + 1),
            "timecode": f"00:{i // 60:02d}:{i % 60:02d},000 --> 00:{i // 60:02d}:{i % 60:02d},500",
            "original": f"Line {i + 1}",
            "translated": "",
            "translations": {},
        }
        for i in range(total_lines)
    ]
    storage.save_episode(project_name, "E01", cues, {"arr_media_path": None})

    repair_chunk_sizes = []

    async def scripted_generate(model_name, prompt, **kwargs):
        role = kwargs.get("role")
        if role == "repair" and "[MISSING]" in prompt:
            targets = [
                (int(t_num), int(ep_num))
                for t_num, ep_num in re.findall(
                    r"^\[TARGET (\d+)\]\s+EN: Line (\d+)\s*\|\s*Greek:\s*\[MISSING\]$",
                    prompt,
                    re.MULTILINE,
                )
            ]
            repair_chunk_sizes.append(len(targets))
            return json.dumps({
                "lines": [
                    {"i": t_num, "t": f"Επισκευή {ep_num}"}
                    for t_num, ep_num in targets
                ]
            })
        if role == "repair":
            return ""
        return "\n".join(
            f"{i + 1}| Αρχική {i + 1}"
            for i in range(total_lines)
            if i not in dropped_indices
        )

    async def noop_repair_pass(**kwargs):
        return 0

    cli_calls = []

    async def fake_cli_translate(proj, ep, parsed_srt, indices, lang_code, is_primary):
        cli_calls.append(list(indices))
        return {idx: f"CLI {idx + 1}" for idx in indices}

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
    monkeypatch.setattr("utils.qc_funnel.run_repair_pass", noop_repair_pass)
    monkeypatch.setattr(agy_llm, "cli_ready", lambda: True)
    monkeypatch.setattr(agy_llm, "atranslate_lines", fake_cli_translate)

    job_id = create_job("batch_translate", project_name=project_name)
    cfg = {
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
        "max_lines_per_scene": 250,
        "whole_episode_max_cues": 1200,
        "scene_lookahead_lines": 0,
        "incremental_save_throttle_seconds": 0,
        "sequential_scenes": False,
        "translation_engine": "model",
        "second_engine": "refused",
        "structured_output_enabled": True,
    }
    monkeypatch.setattr(storage, "load_global_config", lambda: cfg)

    ok = await atomic_runner._translate_episode_atomic(
        job_id=job_id,
        project_name=project_name,
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-flash-lite-latest",
    )

    assert ok is True
    # All 30 still_missing cues dispatched in two chunks: 25 + 5
    assert repair_chunk_sizes == [25, 5]
    assert cli_calls == []

    saved = storage.load_episode(project_name, "E01")["data"]
    for idx in sorted(dropped_indices):
        assert saved[idx]["translations"]["el"] == f"Επισκευή {idx + 1}"
        assert saved[idx]["translated"] == f"Επισκευή {idx + 1}"


@pytest.mark.asyncio
async def test_is_translatable_cue_excludes_symbols_and_numbers_matching_cue_dedup(monkeypatch):
    """line_recovery._is_translatable_cue delegates to cue_dedup.is_translatable_cue,
    excluding symbol-only and number-only cues from recovery dispatch."""
    from services.translation import cue_dedup

    untranslatable_samples = ["♪", "...", "—", "123", "♪ ~ ♪"]
    for sample in untranslatable_samples:
        cue = {"original": sample, "translations": {}}
        assert cue_dedup.is_translatable_cue(cue) is False
        assert line_recovery._is_translatable_cue(cue) is False

    dialogue_cue = {"original": "Hello there!", "translations": {}}
    assert cue_dedup.is_translatable_cue(dialogue_cue) is True
    assert line_recovery._is_translatable_cue(dialogue_cue) is True

    parsed_srt = [{"index": i + 1, "original": s, "translations": {}} for i, s in enumerate(untranslatable_samples)]
    generate_calls = []

    async def fail_if_called(*args, **kwargs):
        generate_calls.append((args, kwargs))
        raise AssertionError("generate() must not be called for symbol/number-only cues")

    monkeypatch.setattr("adk_agents.llm_factory.generate", fail_if_called)

    recovered = await _translate_missing_lines_with_context(
        project_name="SymbolFilterProj",
        episode_name="S01E01",
        line_indices=list(range(len(parsed_srt))),
        parsed_srt=parsed_srt,
        translated_map={},
        target_lang_name="Greek",
        target_lang_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        is_japanese=False,
        primary_lang_code="el",
    )
    assert recovered == {}
    assert generate_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("structured_mode", [True, False])
async def test_missing_line_recovery_threads_source_map_and_language_context(monkeypatch, structured_mode):
    """_translate_missing_lines_with_context passes a sequential 1-based batch source map and target language
    to both parse_structured and parse_translations_from_text across all four sanitization cases."""
    monkeypatch.setattr("utils.structured_output.use_structured_output", lambda _m: structured_mode)

    # 1. Greek target: '?' converts to ';' and legitimate source arrow 'Route A -> Διαδρομή Β' is preserved
    greek_srt = _make_episode(8, {1, 4}, lang_code="el")
    greek_srt[1]["original"] = "How are you?"
    greek_srt[4]["original"] = "Route A -> Route B"
    greek_tmap = {i: greek_srt[i]["translations"]["el"] for i in range(8) if i not in {1, 4}}

    async def fake_greek_generate(model_name, prompt, **kwargs):
        if structured_mode:
            return json.dumps({
                "lines": [
                    {"i": 1, "t": "Πώς είσαι?"},
                    {"i": 2, "t": "Route A -> Διαδρομή Β"},
                ]
            })
        return "1| Πώς είσαι?\n2| Route A -> Διαδρομή Β"

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_greek_generate)

    recovered_el = await _translate_missing_lines_with_context(
        project_name="SanitizeGreekProj",
        episode_name="S01E01",
        line_indices=[1, 4],
        parsed_srt=greek_srt,
        translated_map=greek_tmap,
        target_lang_name="Greek",
        target_lang_code="el",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        is_japanese=False,
        primary_lang_code="el",
    )
    assert recovered_el == {
        1: "Πώς είσαι;",
        4: "Route A -> Διαδρομή Β",
    }

    # 2. Spanish target: 'ES:' prefix is stripped, while 'EL:' is preserved
    spanish_srt = _make_episode(8, {2, 6}, lang_code="es")
    spanish_srt[2]["original"] = "Hello world"
    spanish_srt[6]["original"] = "Sector 7"
    spanish_tmap = {i: spanish_srt[i]["translations"]["es"] for i in range(8) if i not in {2, 6}}

    async def fake_spanish_generate(model_name, prompt, **kwargs):
        if structured_mode:
            return json.dumps({
                "lines": [
                    {"i": 1, "t": "ES: Hola mundo"},
                    {"i": 2, "t": "EL: sector 7"},
                ]
            })
        return "1| ES: Hola mundo\n2| EL: sector 7"

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_spanish_generate)

    recovered_es = await _translate_missing_lines_with_context(
        project_name="SanitizeSpanishProj",
        episode_name="S01E01",
        line_indices=[2, 6],
        parsed_srt=spanish_srt,
        translated_map=spanish_tmap,
        target_lang_name="Spanish",
        target_lang_code="es",
        model_name="gemini-2.5-flash",
        rate_limiter=MagicMock(),
        is_japanese=False,
        primary_lang_code="es",
    )
    assert recovered_es == {
        2: "Hola mundo",
        6: "EL: sector 7",
    }


@pytest.mark.asyncio
async def test_retranslate_minority_lines_requests_inflection_and_skips_noops(monkeypatch):
    """Reconciliation prompt asks for natural grammatical inflection (not verbatim nominative paste)
    and skips writing/counting lines whose returned text is identical to CURRENT."""
    from services.translation.line_recovery import _retranslate_minority_lines

    parsed_srt = [
        {
            "id": "1",
            "original": "There are still Anomaly crystals at the hospital.",
            "translated": "Υπάρχουν ακόμα κρύσταλλοι της Ανωμαλίας στο νοσοκομείο.",
            "translations": {"el": "Υπάρχουν ακόμα κρύσταλλοι της Ανωμαλίας στο νοσοκομείο."},
        },
        {
            "id": "2",
            "original": "If you knew the Faceless Queen, you'd understand!",
            "translated": "Αν γνώριζες τη Βασίλισσα χωρίς Πρόσωπο, θα καταλάβαινες!",
            "translations": {"el": "Αν γνώριζες τη Βασίλισσα χωρίς Πρόσωπο, θα καταλάβαινες!"},
        },
    ]
    drift_findings = [
        {"term": "Anomaly", "canonical": "Ανωμαλία", "minority_lines": [{"index": 0}]},
        {"term": "Faceless Queen", "canonical": "Η Βασίλισσα των Απροσώπων", "minority_lines": [{"index": 1}]},
    ]

    captured_prompts = []
    job_logs = []

    async def fake_generate(model_name, prompt, **kwargs):
        captured_prompts.append(prompt)
        return (
            "1| Υπάρχουν ακόμα κρύσταλλοι της Ανωμαλίας στο νοσοκομείο.\n"
            "2| Αν γνώριζες τη Βασίλισσα των Απροσώπων, θα καταλάβαινες!"
        )

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr("utils.storage.load_project_metadata", lambda _p: {"target_language": "Greek"})
    monkeypatch.setattr("services.translation.line_recovery.update_job", lambda _j, log="": job_logs.append(log))

    count = await _retranslate_minority_lines(
        project_name="Avatar Seven Havens",
        parsed_srt=parsed_srt,
        drift_findings=drift_findings,
        target_lang_code="el",
        target_lang_name="Greek",
        job_id="job-reconcile-test",
        rate_limiter=MagicMock(),
    )

    assert len(captured_prompts) == 1
    assert "inflecting them naturally" in captured_prompts[0]
    assert "EXACTLY" not in captured_prompts[0]
    # Line 1 was unchanged (no-op) so only line 2 counts and logs as reconciled
    assert count == 1
    assert parsed_srt[1]["translated"] == "Αν γνώριζες τη Βασίλισσα των Απροσώπων, θα καταλάβαινες!"
    assert len(job_logs) == 1
    assert "Line 2 reconciled:" in job_logs[0]


@pytest.mark.asyncio
async def test_translate_project_missing_lines_passes_glossary_and_vocab_without_extra_metadata_reads(tmp_path, monkeypatch):
    """translate_project_missing_lines reads glossary from proj_meta, loads vocab once per job,
    injects matched glossary terms (suppressing everyday words via vocab), and calls
    storage.load_project_metadata exactly once."""
    from utils.glossary_judgment import vocabulary

    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(line_recovery, "auto_export_translated_subtitle", lambda *a, **k: None)

    project_name = "RecoveryGlossaryProj"
    glossary = {
        "terms": [
            {"term": "Guild", "translation": "Συντεχνία"},
            {"term": "Pillar", "translation": "Πυλώνας"},
            {"term": "Citadel", "translation": "Ακρόπολη"},
        ]
    }
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": glossary,
        },
    )

    # 30 missing lines (2 batches) in S01E01 so we verify vocab & metadata are loaded once across batches.
    missing_indices = set(range(2, 32))
    cues = _make_episode(35, missing_indices, lang_code="el")
    cues[1]["original"] = "The Citadel stands tall."  # translated neighbor only
    cues[2]["original"] = "Welcome to the Guild beside the pillar."  # batch 1 missing cue
    cues[30]["original"] = "Return to the Guild before dawn."  # batch 2 missing cue
    storage.save_episode(project_name, "S01E01", cues, {"translated": True})

    real_load_meta = storage.load_project_metadata
    meta_calls = 0

    def counting_load_meta(proj):
        nonlocal meta_calls
        meta_calls += 1
        return real_load_meta(proj)

    monkeypatch.setattr(storage, "load_project_metadata", counting_load_meta)

    project_vocab = vocabulary(["the pillar fell", "behind the pillar", "a stone pillar"])
    vocab_calls = 0

    def counting_vocab(proj):
        nonlocal vocab_calls
        vocab_calls += 1
        assert proj == project_name
        return project_vocab

    monkeypatch.setattr("utils.glossary_judgment.project_vocabulary", counting_vocab)

    prompts_seen = []

    async def fake_generate(model_name, prompt, **kwargs):
        prompts_seen.append(prompt)
        targets = [
            int(t_num)
            for t_num in re.findall(r"^\[TARGET (\d+)\]\s+EN:.*\|\s+Greek:\s+\[MISSING\]$", prompt, re.MULTILINE)
        ]
        return json.dumps({
            "lines": [{"i": t_num, "t": f"Ανάκτηση {t_num}"} for t_num in targets]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = create_job("translate_missing", project_name=project_name)
    await translate_project_missing_lines(job_id, project_name)

    assert jobs[job_id].status == "completed"
    assert meta_calls == 1
    assert vocab_calls == 1
    assert len(prompts_seen) == 2

    # Both batches have a missing line mentioning Guild; Citadel is neighbor-only and Pillar is suppressed by vocab.
    for prompt in prompts_seen:
        assert "Required glossary terms" in prompt
        assert "'Guild' -> 'Συντεχνία'" in prompt
        assert "'Citadel'" not in prompt
        assert "Ακρόπολη" not in prompt
        assert "'Pillar'" not in prompt
        assert "Πυλώνας" not in prompt


@pytest.mark.asyncio
async def test_translate_project_missing_lines_falls_back_to_vocab_none_on_vocab_error(tmp_path, monkeypatch):
    """If project_vocabulary raises an error, translate_project_missing_lines falls back to vocab=None
    and still injects matching glossary terms without extra metadata reads."""
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(line_recovery, "auto_export_translated_subtitle", lambda *a, **k: None)

    project_name = "RecoveryVocabErrProj"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {
                "terms": [
                    {"term": "Guild", "translation": "Συντεχνία"},
                    {"term": "Citadel", "translation": "Ακρόπολη"},
                ]
            },
        },
    )
    cues = _make_episode(6, {2}, lang_code="el")
    cues[2]["original"] = "Report to the Guild immediately."
    storage.save_episode(project_name, "S01E01", cues, {"translated": True})

    real_load_meta = storage.load_project_metadata
    meta_calls = 0

    def counting_load_meta(proj):
        nonlocal meta_calls
        meta_calls += 1
        return real_load_meta(proj)

    monkeypatch.setattr(storage, "load_project_metadata", counting_load_meta)

    def broken_vocab(_proj):
        raise RuntimeError("vocab cache unreadable")

    monkeypatch.setattr("utils.glossary_judgment.project_vocabulary", broken_vocab)

    prompts_seen = []

    async def fake_generate(model_name, prompt, **kwargs):
        prompts_seen.append(prompt)
        return json.dumps({"lines": [{"i": 1, "t": "Παρουσιάσου στη Συντεχνία αμέσως."}]})

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = create_job("translate_missing", project_name=project_name)
    await translate_project_missing_lines(job_id, project_name)

    assert jobs[job_id].status == "completed"
    assert meta_calls == 1
    assert len(prompts_seen) == 1
    assert "'Guild' -> 'Συντεχνία'" in prompts_seen[0]
    assert "'Citadel'" not in prompts_seen[0]


@pytest.mark.asyncio
async def test_translate_project_missing_lines_skips_vocab_when_glossary_empty(tmp_path, monkeypatch):
    """When proj_meta has no glossary terms, project_vocabulary is not called."""
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(line_recovery, "auto_export_translated_subtitle", lambda *a, **k: None)

    project_name = "RecoveryNoGlossaryProj"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": []},
        },
    )
    cues = _make_episode(6, {2}, lang_code="el")
    storage.save_episode(project_name, "S01E01", cues, {"translated": True})

    def fail_if_called(_proj):
        raise AssertionError("project_vocabulary should not be called when glossary has no terms")

    monkeypatch.setattr("utils.glossary_judgment.project_vocabulary", fail_if_called)

    async def fake_generate(model_name, prompt, **kwargs):
        assert "Required glossary terms" not in prompt
        return json.dumps({"lines": [{"i": 1, "t": "Μετάφραση 3"}]})

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = create_job("translate_missing", project_name=project_name)
    await translate_project_missing_lines(job_id, project_name)

    assert jobs[job_id].status == "completed"




