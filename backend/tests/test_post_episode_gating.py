"""Integration tests for gating the consistency ledger and skipping redundant episode summaries."""

import asyncio
import json
import re
from unittest.mock import AsyncMock

import pytest

import utils.metadata_index as metadata_index
import utils.storage as storage
from services import translation_service
from utils.episode_summaries import EpisodeSummaryManager
from utils.jobs_manager import JobStatus, jobs
from utils.rate_limiter import no_op_rate_limiter


BASE_CONFIG = {
    "tm_enabled": False,
    "episode_summaries_enabled": True,
    "intra_episode_reconcile_enabled": True,
    "intra_episode_reconcile_strict": False,
    "conformance_enabled": False,
    "condense_enabled": False,
    "enable_reviewer": False,
    "character_profiles_enabled": False,
    "glossary_enforce_enabled": False,
    "repair_pass_enabled": False,
    "new_terms_suggest_enabled": False,
    "source_clean_enabled": False,
    "context_cache_enabled": False,
    "max_lines_per_scene": 10,
    "whole_episode_max_cues": 1200,
    "scene_lookahead_lines": 0,
    "incremental_save_throttle_seconds": 0,
    "sequential_scenes": False,
    "reconcile_min_freq": 2,
    "reconcile_max_terms": 15,
    "reconcile_max_occurrences_per_term": 12,
    "reconcile_prompt_token_budget": 4000,
    "reconcile_max_lines": 30,
}


def _make_rows(originals):
    return [
        {
            "id": str(i + 1),
            "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},500",
            "original": orig,
            "translated": "",
            "translations": {},
        }
        for i, orig in enumerate(originals)
    ]


def _setup_project(tmp_path, monkeypatch, episodes, glossary_terms=None):
    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)

    storage.create_project(
        "TP",
        {
            "target_language": "Greek",
            "show_name": "Test Show",
            "settings": {"translation_model": "gemini-2.5-flash"},
            "glossary": {"terms": glossary_terms or []},
        },
    )
    for ep_name, rows in episodes.items():
        storage.save_episode("TP", ep_name, rows, {"arr_media_path": None})

    job_id = "gating_test"
    jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])
    return job_id


class RoleTrackingFakeLLM:
    """Fake llm_factory.generate that records calls by role and returns valid outputs."""

    def __init__(self, consistency_payload=None, summary_text="A brief plot summary."):
        self.calls = []
        self.consistency_payload = consistency_payload or {"terms": []}
        self.summary_text = summary_text

    async def __call__(self, model_name, prompt, **kwargs):
        role = kwargs.get("role", "other")
        self.calls.append({"role": role, "model": model_name, "prompt": prompt, "kwargs": kwargs})
        if role == "consistency":
            return json.dumps(self.consistency_payload, ensure_ascii=False)
        if role == "summary":
            return self.summary_text
        nums = re.findall(r"^(\d+)\|", prompt, re.M)
        return "\n".join(f"{n}| ΜΕΤ {n}" for n in nums)


@pytest.mark.asyncio
async def test_single_episode_whole_mode_skips_summary_and_consistency_with_repeated_nouns(
    tmp_path, monkeypatch
):
    originals = [
        "Call the Hashira.",
        "The Hashira arrived.",
        "Trust the Hashira.",
        "Catch the morning train.",
        "The train leaves at dawn.",
        "Take him to the hospital.",
        "The hospital is two blocks away.",
        "Ask the doctor for help.",
        "The doctor checked his pulse.",
    ] + ["I don't know what we're gonna do."] * 19
    job_id = _setup_project(
        tmp_path,
        monkeypatch,
        episodes={"Movie": _make_rows(originals)},
        glossary_terms=[{"term": "Hashira", "translation": "Χασίρα"}],
    )
    fake_llm = RoleTrackingFakeLLM()
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_llm)
    summary_spy = AsyncMock(return_value="Should not be called")
    monkeypatch.setattr("adk_agents.operations.generate_episode_summary_adk", summary_spy)

    def _fail_if_called(*args, **kwargs):
        raise AssertionError("_select_ledger_candidates should not be called on whole-episode single-call runs")

    monkeypatch.setattr("utils.consistency._select_ledger_candidates", _fail_if_called)

    cfg = {**BASE_CONFIG, "episode_request_mode": "whole"}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP",
        episode_name="Movie",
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
    # Only the single whole-episode translation call should be issued.
    assert [c["role"] for c in fake_llm.calls] == ["translation"]
    summary_spy.assert_not_awaited()

    logs = "\n".join(jobs[job_id].logs)
    assert "skipping intra-episode consistency ledger (whole-episode single-call run)" in logs
    assert "no cross-episode context needed" in logs

    meta = storage.load_episode_metadata("TP", "Movie")
    assert meta["qc_stages"]["consistency_ledger"] == "skipped (whole-episode single-call)"
    assert meta["qc_stages"]["episode_summary"] == "skipped (single-episode project)"


@pytest.mark.asyncio
async def test_whole_mode_fallback_to_scenes_runs_consistency_ledger(tmp_path, monkeypatch):
    originals = [
        "Call the Hashira.",
        "The Hashira arrived.",
        "Catch the morning train.",
        "The train leaves at dawn.",
        "Take him to the hospital.",
        "The hospital is two blocks away.",
        "Ask the doctor for help.",
        "The doctor checked his pulse.",
    ] + ["I don't know what we're gonna do."] * 16
    job_id = _setup_project(
        tmp_path,
        monkeypatch,
        episodes={"Movie": _make_rows(originals)},
        glossary_terms=[{"term": "Hashira", "translation": "Χασίρα"}],
    )

    class FailWholeThenSucceedLLM(RoleTrackingFakeLLM):
        def __init__(self):
            super().__init__()
            self._failed_first_translation = False

        async def __call__(self, model_name, prompt, **kwargs):
            role = kwargs.get("role", "other")
            if role == "translation" and not self._failed_first_translation:
                self._failed_first_translation = True
                raise RuntimeError("simulated whole-episode failure")
            return await super().__call__(model_name, prompt, **kwargs)

    fake_llm = FailWholeThenSucceedLLM()
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_llm)

    cfg = {**BASE_CONFIG, "episode_request_mode": "whole", "max_lines_per_scene": 10}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP",
        episode_name="Movie",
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
    consistency_calls = [c for c in fake_llm.calls if c["role"] == "consistency"]
    assert len(consistency_calls) == 1
    terms_section = consistency_calls[0]["prompt"].split("Terms:\n", 1)[1]
    assert '"train": [' in terms_section
    assert '"hospital": [' in terms_section
    assert '"doctor": [' in terms_section
    assert '"hashira": [' not in terms_section

    meta = storage.load_episode_metadata("TP", "Movie")
    assert meta["qc_stages"]["consistency_ledger"] == "ok (0 drift)"


@pytest.mark.asyncio
async def test_secondary_language_and_retranslation_reuse_existing_summary(tmp_path, monkeypatch):
    originals = ["I don't know what we're gonna do."] * 10
    job_id = _setup_project(
        tmp_path,
        monkeypatch,
        episodes={
            "S01E01": _make_rows(originals),
            "S01E02": _make_rows(originals),
        },
    )
    mgr = EpisodeSummaryManager("TP")
    mgr.save_summary("S01E01", "Existing canonical English plot summary.")

    fake_llm = RoleTrackingFakeLLM()
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_llm)
    summary_spy = AsyncMock(return_value="Regenerated summary")
    monkeypatch.setattr("adk_agents.operations.generate_episode_summary_adk", summary_spy)

    cfg = {**BASE_CONFIG, "episode_request_mode": "whole"}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP",
        episode_name="S01E01",
        target_lang="Spanish",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=2,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert [c["role"] for c in fake_llm.calls] == ["translation"]
    summary_spy.assert_not_awaited()
    assert mgr.get_summary("S01E01") == "Existing canonical English plot summary."

    logs = "\n".join(jobs[job_id].logs)
    assert "reusing existing summary" in logs
    meta = storage.load_episode_metadata("TP", "S01E01")
    assert meta["qc_stages"]["episode_summary"] == "skipped (existing summary reused)"


@pytest.mark.asyncio
async def test_multi_episode_first_translation_generates_and_saves_summary(tmp_path, monkeypatch):
    originals = ["I don't know what we're gonna do."] * 10
    job_id = _setup_project(
        tmp_path,
        monkeypatch,
        episodes={
            "S01E01": _make_rows(originals),
            "S01E02": _make_rows(originals),
        },
    )
    fake_llm = RoleTrackingFakeLLM(summary_text="The heroes arrive at the citadel.")
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_llm)

    cfg = {**BASE_CONFIG, "episode_request_mode": "whole"}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP",
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=1,  # Single-episode job on a multi-episode series still needs summary
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert [c["role"] for c in fake_llm.calls] == ["translation", "summary"]
    assert EpisodeSummaryManager("TP").get_summary("S01E01") == "The heroes arrive at the citadel."
    meta = storage.load_episode_metadata("TP", "S01E01")
    assert meta["qc_stages"]["episode_summary"] == "ok"


@pytest.mark.asyncio
async def test_multi_chunk_scene_run_reconciles_non_glossary_drift_and_excludes_glossary(
    tmp_path, monkeypatch
):
    originals = [
        "Reach the Citadel now.",
        "Defend the Citadel walls.",
        "Leave the Citadel soon.",
        "Enter the Citadel quietly.",
        "Call the Hashira now.",
        "The Hashira arrived.",
    ] + ["I don't know what we're gonna do."] * 24

    job_id = _setup_project(
        tmp_path,
        monkeypatch,
        episodes={
            "S01E01": _make_rows(originals),
            "S01E02": _make_rows(originals[:5]),
        },
        glossary_terms=[{"term": "Hashira", "translation": "Χασίρα"}],
    )
    EpisodeSummaryManager("TP").save_summary("S01E01", "Already summarized.")

    consistency_payload = {
        "terms": [
            {
                "term": "citadel",
                "occurrences": [
                    {"line_index": 0, "rendering": "Ακρόπολη"},
                    {"line_index": 1, "rendering": "Ακρόπολη"},
                    {"line_index": 2, "rendering": "Ακρόπολη"},
                    {"line_index": 3, "rendering": "Κάστρο"},
                ],
            }
        ]
    }
    fake_llm = RoleTrackingFakeLLM(consistency_payload=consistency_payload)
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_llm)
    retranslate_spy = AsyncMock(return_value=1)
    monkeypatch.setattr(
        "services.translation.atomic_runner._retranslate_minority_lines",
        retranslate_spy,
    )

    cfg = {**BASE_CONFIG, "episode_request_mode": "scenes", "max_lines_per_scene": 10}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP",
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=2,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    consistency_calls = [c for c in fake_llm.calls if c["role"] == "consistency"]
    assert len(consistency_calls) == 1
    # Verified glossary term "hashira" must be excluded from the ledger prompt; "citadel" must be audited.
    terms_section = consistency_calls[0]["prompt"].split("Terms:\n", 1)[1]
    assert '"citadel": [' in terms_section
    assert '"hashira": [' not in terms_section
    assert "Output JSON format:" not in consistency_calls[0]["prompt"]
    retranslate_spy.assert_awaited_once()

    meta = storage.load_episode_metadata("TP", "S01E01")
    assert meta["qc_stages"]["consistency_ledger"] == "ok (1 terms, 1 reconciled)"
    assert meta["qc_stages"]["episode_summary"] == "skipped (existing summary reused)"


@pytest.mark.asyncio
async def test_strict_audit_flag_audits_glossary_terms_in_whole_episode_mode(tmp_path, monkeypatch):
    originals = [
        "Call the Hashira.",
        "The Hashira arrived.",
        "Trust the Hashira.",
    ] + ["I don't know what we're gonna do."] * 25
    job_id = _setup_project(
        tmp_path,
        monkeypatch,
        episodes={"Movie": _make_rows(originals)},
        glossary_terms=[{"term": "Hashira", "translation": "Χασίρα"}],
    )
    fake_llm = RoleTrackingFakeLLM()
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_llm)

    cfg = {
        **BASE_CONFIG,
        "episode_request_mode": "whole",
        "intra_episode_reconcile_strict": True,
    }
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP",
        episode_name="Movie",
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
    assert [c["role"] for c in fake_llm.calls] == ["translation", "consistency"]
    terms_section = fake_llm.calls[1]["prompt"].split("Terms:\n", 1)[1]
    assert '"hashira": [' in terms_section
    meta = storage.load_episode_metadata("TP", "Movie")
    assert meta["qc_stages"]["consistency_ledger"] == "ok (0 drift)"
    assert meta["qc_stages"]["episode_summary"] == "skipped (single-episode project)"


@pytest.mark.asyncio
async def test_explicit_disabled_flags_override_defaults(tmp_path, monkeypatch):
    originals = [
        "Protect Winterfell today.",
        "Return to Winterfell.",
        "Defend Winterfell always.",
    ] + ["I don't know what we're gonna do."] * 25
    job_id = _setup_project(
        tmp_path,
        monkeypatch,
        episodes={
            "S01E01": _make_rows(originals),
            "S01E02": _make_rows(originals[:5]),
        },
    )
    fake_llm = RoleTrackingFakeLLM()
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_llm)

    cfg = {
        **BASE_CONFIG,
        "episode_request_mode": "scenes",
        "intra_episode_reconcile_enabled": False,
        "episode_summaries_enabled": False,
    }
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP",
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=2,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert all(c["role"] == "translation" for c in fake_llm.calls)
    meta = storage.load_episode_metadata("TP", "S01E01")
    assert meta["qc_stages"]["consistency_ledger"] == "skipped (disabled)"
    assert meta["qc_stages"]["episode_summary"] == "skipped (disabled)"


@pytest.mark.asyncio
async def test_multi_episode_whole_mode_persists_in_band_summary_without_extra_call(
    tmp_path, monkeypatch
):
    from utils.structured_output import EpisodeTranslationResponse

    originals = [f"Line {i + 1} of the episode." for i in range(6)]
    job_id = _setup_project(
        tmp_path,
        monkeypatch,
        episodes={
            "S01E01": _make_rows(originals),
            "S01E02": _make_rows(originals),
        },
    )

    class InBandSummaryFakeLLM(RoleTrackingFakeLLM):
        async def __call__(self, model_name, prompt, **kwargs):
            role = kwargs.get("role", "other")
            self.calls.append({"role": role, "model": model_name, "prompt": prompt, "kwargs": kwargs})
            if role == "translation":
                nums = re.findall(r"^(\d+)\|", prompt, re.M)
                return json.dumps(
                    {
                        "lines": [{"i": int(n), "t": f"ΜΕΤ {n}"} for n in nums],
                        "episode_summary": "The heroes infiltrate the fortress and meet Master Ren.",
                    },
                    ensure_ascii=False,
                )
            return await super().__call__(model_name, prompt, **kwargs)

    fake_llm = InBandSummaryFakeLLM()
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_llm)
    summary_spy = AsyncMock(return_value="Fallback should not be called")
    monkeypatch.setattr("adk_agents.operations.generate_episode_summary_adk", summary_spy)

    cfg = {**BASE_CONFIG, "episode_request_mode": "whole"}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP",
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=2,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert [c["role"] for c in fake_llm.calls] == ["translation"]
    assert fake_llm.calls[0]["kwargs"]["response_schema"] is EpisodeTranslationResponse
    assert '"episode_summary"' in fake_llm.calls[0]["kwargs"]["request_rules"]
    summary_spy.assert_not_awaited()
    assert (
        EpisodeSummaryManager("TP").get_summary("S01E01")
        == "The heroes infiltrate the fortress and meet Master Ren."
    )
    meta = storage.load_episode_metadata("TP", "S01E01")
    assert meta["qc_stages"]["episode_summary"] == "ok"


@pytest.mark.asyncio
async def test_multi_episode_whole_mode_falls_back_when_in_band_summary_blank(
    tmp_path, monkeypatch
):
    originals = [f"Line {i + 1} of the episode." for i in range(6)]
    job_id = _setup_project(
        tmp_path,
        monkeypatch,
        episodes={
            "S01E01": _make_rows(originals),
            "S01E02": _make_rows(originals),
        },
    )

    class BlankSummaryFakeLLM(RoleTrackingFakeLLM):
        async def __call__(self, model_name, prompt, **kwargs):
            role = kwargs.get("role", "other")
            if role == "translation":
                self.calls.append({"role": role, "model": model_name, "prompt": prompt, "kwargs": kwargs})
                nums = re.findall(r"^(\d+)\|", prompt, re.M)
                return json.dumps(
                    {
                        "lines": [{"i": int(n), "t": f"ΜΕΤ {n}"} for n in nums],
                        "episode_summary": "   ",
                    },
                    ensure_ascii=False,
                )
            return await super().__call__(model_name, prompt, **kwargs)

    fake_llm = BlankSummaryFakeLLM(summary_text="Fallback summary text.")
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_llm)

    cfg = {**BASE_CONFIG, "episode_request_mode": "whole"}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP",
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=2,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert [c["role"] for c in fake_llm.calls] == ["translation", "summary"]
    assert EpisodeSummaryManager("TP").get_summary("S01E01") == "Fallback summary text."
    meta = storage.load_episode_metadata("TP", "S01E01")
    assert meta["qc_stages"]["episode_summary"] == "ok"


@pytest.mark.asyncio
async def test_multi_episode_force_echo_retry_still_collects_summary_in_band(
    tmp_path, monkeypatch
):
    from utils.structured_output import (
        EpisodeTranslationResponse,
        VerifiedEpisodeTranslationResponse,
    )

    originals = [
        "Hold the gate open.",
        "Move to the courtyard.",
        "Protect the scholar.",
        "Light the signal fire.",
        "Retreat to the tower.",
    ]
    job_id = _setup_project(
        tmp_path,
        monkeypatch,
        episodes={
            "S01E01": _make_rows(originals),
            "S01E02": _make_rows(originals),
        },
    )

    calls = []

    async def scripted_generate(model_name, prompt, **kwargs):
        role = kwargs.get("role", "other")
        calls.append({"role": role, "kwargs": kwargs})
        if len(calls) == 1:
            # Duplicate index triggers force_echo retry and omits episode_summary.
            return json.dumps(
                {
                    "lines": [
                        {"i": 1, "t": "Κράτα την πύλη ανοιχτή."},
                        {"i": 2, "t": "Πήγαινε στην αυλή."},
                        {"i": 3, "t": "Προστάτεψε τον λόγιο."},
                        {"i": 3, "t": "Διπλότυπη γραμμή."},
                        {"i": 4, "t": "Άναψε τη φωτιά."},
                        {"i": 5, "t": "Υποχώρησε στον πύργο."},
                    ]
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "lines": [
                    {"i": idx + 1, "s": orig, "t": f"ΜΕΤ {idx + 1}"}
                    for idx, orig in enumerate(originals)
                ],
                "episode_summary": "The defenders hold the gate and retreat to the tower.",
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
    summary_spy = AsyncMock(return_value="Fallback should not be called")
    monkeypatch.setattr("adk_agents.operations.generate_episode_summary_adk", summary_spy)

    cfg = {**BASE_CONFIG, "episode_request_mode": "whole"}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP",
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=2,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert [c["role"] for c in calls] == ["translation", "translation"]
    assert calls[0]["kwargs"]["response_schema"] is EpisodeTranslationResponse
    assert calls[1]["kwargs"]["response_schema"] is VerifiedEpisodeTranslationResponse
    assert '"episode_summary"' in calls[1]["kwargs"]["request_rules"]
    summary_spy.assert_not_awaited()
    assert (
        EpisodeSummaryManager("TP").get_summary("S01E01")
        == "The defenders hold the gate and retreat to the tower."
    )
    meta = storage.load_episode_metadata("TP", "S01E01")
    assert meta["qc_stages"]["episode_summary"] == "ok"


@pytest.mark.asyncio
async def test_single_episode_and_existing_summary_skip_in_band_summary_request(
    tmp_path, monkeypatch
):
    from utils.structured_output import SceneTranslationResponse

    originals = [f"Line {i + 1} of the episode." for i in range(6)]

    # 1. Single-episode project should not ask for episode_summary in-band.
    job_id_single = _setup_project(
        tmp_path / "single",
        monkeypatch,
        episodes={"Movie": _make_rows(originals)},
    )
    fake_single = RoleTrackingFakeLLM()
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_single)
    summary_spy = AsyncMock(return_value="Should not be called")
    monkeypatch.setattr("adk_agents.operations.generate_episode_summary_adk", summary_spy)

    cfg = {**BASE_CONFIG, "episode_request_mode": "whole"}
    ok_single = await translation_service._translate_episode_atomic(
        job_id=job_id_single,
        project_name="TP",
        episode_name="Movie",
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

    assert ok_single is True
    assert [c["role"] for c in fake_single.calls] == ["translation"]
    assert fake_single.calls[0]["kwargs"]["response_schema"] is SceneTranslationResponse
    assert '"episode_summary"' not in (fake_single.calls[0]["kwargs"].get("request_rules") or "")
    summary_spy.assert_not_awaited()

    # 2. Multi-episode project with an existing summary should also skip in-band summary collection.
    job_id_existing = _setup_project(
        tmp_path / "existing",
        monkeypatch,
        episodes={
            "S01E01": _make_rows(originals),
            "S01E02": _make_rows(originals),
        },
    )
    mgr = EpisodeSummaryManager("TP")
    mgr.save_summary("S01E01", "Existing saved summary.")

    fake_existing = RoleTrackingFakeLLM()
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_existing)

    ok_existing = await translation_service._translate_episode_atomic(
        job_id=job_id_existing,
        project_name="TP",
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=2,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok_existing is True
    assert [c["role"] for c in fake_existing.calls] == ["translation"]
    assert fake_existing.calls[0]["kwargs"]["response_schema"] is SceneTranslationResponse
    assert '"episode_summary"' not in (fake_existing.calls[0]["kwargs"].get("request_rules") or "")
    assert mgr.get_summary("S01E01") == "Existing saved summary."
    summary_spy.assert_not_awaited()

