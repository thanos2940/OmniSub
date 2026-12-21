"""Tests verifying prefill passes run before scene/macro chunking in live and batch lanes."""

import asyncio
import json
import re
from unittest.mock import MagicMock

import pytest

import utils.storage as storage
import utils.metadata_index as metadata_index
from utils.jobs_manager import jobs, JobStatus
from utils.rate_limiter import no_op_rate_limiter
from utils.srt_parser import build_macro_chunks
from utils.translation_memory import TranslationMemory
from services.translation.atomic_runner import _translate_episode_atomic, _source_hash
from services.batch_translator import BatchTranslator


def _make_tc(idx: int, step_ms: int = 1500, extra_gap_indices=None) -> str:
    extra_gap_indices = extra_gap_indices or {}
    t_ms = idx * step_ms
    for g_idx, gap_ms in extra_gap_indices.items():
        if idx >= g_idx:
            t_ms += gap_ms
    start_ms = t_ms
    end_ms = t_ms + 1000

    def _fmt(ms: int) -> str:
        s, rem_ms = divmod(ms, 1000)
        m, sec = divmod(s, 60)
        h, mn = divmod(m, 60)
        return f"{h:02d}:{mn:02d}:{sec:02d},{rem_ms:03d}"

    return f"{_fmt(start_ms)} --> {_fmt(end_ms)}"


def _make_rows(count: int, step_ms: int = 1500, extra_gap_indices=None):
    return [
        {
            "id": str(i + 1),
            "timecode": _make_tc(i, step_ms=step_ms, extra_gap_indices=extra_gap_indices),
            "original": f"Source line {i}",
            "translated": "",
            "translations": {},
        }
        for i in range(count)
    ]


BASE_LIVE_CONFIG = {
    "tm_enabled": True,
    "tm_exact_match_threshold": 0.95,
    "tm_similarity_threshold": 0.80,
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
    "episode_request_mode": "scenes",
    "macro_chunking": True,
    "max_lines_per_scene": 450,
    "scene_lookahead_lines": 2,
    "incremental_save_throttle_seconds": 0,
    "sequential_scenes": True,
}


class _FakeTM:
    format_few_shot_block = staticmethod(TranslationMemory.format_few_shot_block)

    def __init__(self, exact_by_source=None, semantic_by_source=None):
        self.exact_by_source = exact_by_source or {}
        self.semantic_by_source = semantic_by_source or {}
        self.search_calls = []

    def get_exact_matches(self, source_lines, **kwargs):
        out = {}
        for i, src in enumerate(source_lines):
            if src in self.exact_by_source:
                out[i] = {"target": self.exact_by_source[src], "is_user_edited": True, "episode": "E00"}
        return out

    def search(self, source_lines, top_k=3, similarity_threshold=0.80):
        self.search_calls.append(list(source_lines))
        return {
            i: list(self.semantic_by_source[src])
            for i, src in enumerate(source_lines)
            if src in self.semantic_by_source
        }

    def add_translations(self, *args, **kwargs):
        return 0


def _patch_storage(tmp_path, monkeypatch, project_name, project_meta, episode_name, rows):
    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)
    storage.create_project(project_name, project_meta)
    storage.save_episode(project_name, episode_name, rows, {"arr_media_path": None})


@pytest.mark.asyncio
async def test_live_runner_2200_cues_with_950_prefilled_uses_3_macro_chunks(tmp_path, monkeypatch):
    """2,200-cue ASS episode with 950 prefilled (passthrough + TM + lyrics) -> 1,250 untranslated -> 3 requests."""
    rows = _make_rows(2200)
    # 500 ASS passthrough cues scattered at indices 0..499
    for i in range(500):
        rows[i]["_ass"] = {"translatable": False, "reason": "karaoke"}
        rows[i]["original"] = f"Karaoke {i}"
    # 300 TM exact matches at indices 500..799
    tm_exact = {rows[i]["original"]: f"TM_TR_{i}" for i in range(500, 800)}
    # 150 song lyrics cues at indices 800..949
    lyrics_mem = {}
    for i in range(800, 950):
        rows[i]["_ass"] = {"translatable": True, "kind": "lyrics", "style": "OP"}
        rows[i]["original"] = f"Lyric line {i}"
        lyrics_mem[rows[i]["original"]] = f"LYRIC_TR_{i}"

    proj_meta = {
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-2.5-flash", "translate_lyrics": True},
        "song_lyrics_memory": lyrics_mem,
    }
    _patch_storage(tmp_path, monkeypatch, "AssShow", proj_meta, "E01", rows)

    # Verify ordering: prefill_exact_matches & apply_song_lyrics_memory run BEFORE build_macro_chunks
    call_order = []
    import services.tm_policy as tm_policy_mod
    import utils.ass_parser as ass_parser_mod
    import services.translation.atomic_runner as runner_mod

    orig_prefill = tm_policy_mod.prefill_exact_matches
    orig_lyrics = ass_parser_mod.apply_song_lyrics_memory
    orig_macro = runner_mod.build_macro_chunks

    def _wrapped_prefill(*a, **kw):
        call_order.append("prefill_exact_matches")
        return orig_prefill(*a, **kw)

    def _wrapped_lyrics(*a, **kw):
        call_order.append("apply_song_lyrics_memory")
        return orig_lyrics(*a, **kw)

    def _wrapped_macro(data, **kw):
        call_order.append(("build_macro_chunks", len(data)))
        return orig_macro(data, **kw)

    monkeypatch.setattr(tm_policy_mod, "prefill_exact_matches", _wrapped_prefill)
    monkeypatch.setattr(ass_parser_mod, "apply_song_lyrics_memory", _wrapped_lyrics)
    monkeypatch.setattr(runner_mod, "build_macro_chunks", _wrapped_macro)

    fake_tm = _FakeTM(exact_by_source=tm_exact)
    fake_tm_cls = type("_FakeTMFactory", (), {
        "__new__": lambda cls, *a, **k: fake_tm,
        "format_few_shot_block": staticmethod(TranslationMemory.format_few_shot_block),
    })
    monkeypatch.setattr(runner_mod, "TranslationMemory", fake_tm_cls)

    request_sizes = []

    async def fake_generate(model_name, prompt, **kwargs):
        # Extract numbered source lines `N| Source line X`
        matches = re.findall(r'^(\d+)\|\s*(.+)$', prompt, re.M)
        request_sizes.append(len(matches))
        return "\n".join(f"{n}| TR::{txt.strip()}" for n, txt in matches)

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = "job_2200_live"
    jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])

    ok = await _translate_episode_atomic(
        job_id=job_id,
        project_name="AssShow",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=dict(BASE_LIVE_CONFIG),
        model_name="gemini-2.5-flash",
    )
    assert ok is True
    assert call_order[0] == "prefill_exact_matches"
    assert call_order[1] == "apply_song_lyrics_memory"
    assert call_order[2] == ("build_macro_chunks", 1250)

    assert len(request_sizes) == 3
    assert sum(request_sizes) == 1250
    assert all(sz <= 450 for sz in request_sizes)

    saved = storage.load_episode("AssShow", "E01")["data"]
    # Passthrough untouched
    assert saved[0]["translated"] == "Karaoke 0"
    # TM exact match preserved
    assert saved[500]["translated"] == "TM_TR_500"
    # Lyrics memory preserved
    assert saved[800]["translated"] == "LYRIC_TR_800"
    # Translated cues landed at their exact original global indices
    assert saved[950]["translated"] == "TR::Source line 950"
    assert saved[2199]["translated"] == "TR::Source line 2199"


def test_batch_planner_2200_cues_with_950_prefilled_uses_3_macro_chunks(tmp_path, monkeypatch):
    """BatchTranslator._plan_item packs 1,250 untranslated out of 2,200 total into 3 scene requests."""
    rows = _make_rows(2200)
    for i in range(500):
        rows[i]["_ass"] = {"translatable": False, "reason": "karaoke"}
        rows[i]["original"] = f"Karaoke {i}"
    tm_exact = {rows[i]["original"]: f"TM_TR_{i}" for i in range(500, 800)}
    lyrics_mem = {}
    for i in range(800, 950):
        rows[i]["_ass"] = {"translatable": True, "kind": "lyrics", "style": "OP"}
        rows[i]["original"] = f"Lyric line {i}"
        lyrics_mem[rows[i]["original"]] = f"LYRIC_TR_{i}"

    proj_meta = {
        "show_name": "AssShowBatch",
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-2.5-flash", "translate_lyrics": True},
        "song_lyrics_memory": lyrics_mem,
        "glossary": {"terms": []},
        "context_guide": "",
    }
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": rows})
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)

    import utils.translation_memory as tm_mod
    fake_tm = _FakeTM(exact_by_source=tm_exact)
    monkeypatch.setattr(tm_mod, "TranslationMemory", lambda *a, **k: fake_tm)

    bt = BatchTranslator()
    plan, reqs = bt._plan_item(
        {"id": "b1", "project_name": "AssShowBatch", "episode_name": "E01", "lang": "el"},
        {
            "tm_enabled": True,
            "episode_request_mode": "scenes",
            "macro_chunking": True,
            "max_lines_per_scene": 450,
            "default_translation_model": "gemini-2.5-flash",
        },
    )
    assert plan is not None
    assert len(reqs) == 3
    assert all(r.expected_count <= 450 for r in reqs)
    combined_indices = [idx for r in reqs for idx in r.index_map]
    assert combined_indices == list(range(950, 2200))

    # Apply mock responses and confirm writeback hits exact global indices
    for req in reqs:
        lines_out = "\n".join(
            f"{k + 1}| BATCH_TR_{g}" for k, g in enumerate(req.index_map)
        )
        bt._apply_scene(plan, req, lines_out)

    assert plan.rows[0]["translated"] == "Karaoke 0"
    assert plan.rows[500]["translated"] == "TM_TR_500"
    assert plan.rows[800]["translated"] == "LYRIC_TR_800"
    assert plan.rows[950]["translated"] == "BATCH_TR_950"
    assert plan.rows[2199]["translated"] == "BATCH_TR_2199"


@pytest.mark.asyncio
async def test_live_runner_1400_cues_with_1000_resumed_uses_1_request(tmp_path, monkeypatch):
    """Resuming 400 scattered untranslated cues across 1,400 total cues sends 1 LLM request."""
    rows = _make_rows(1400)
    proj_meta = {
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-2.5-flash"},
    }
    _patch_storage(tmp_path, monkeypatch, "ResumeShow", proj_meta, "E01", rows)

    # Scatter 400 untranslated indices across the 1,400-cue episode; resume the other 1,000 via checkpoint
    untranslated_set = set(range(0, 1400, 7)) | set(range(1, 1400, 7))  # 200 + 200 = 400 cues
    assert len(untranslated_set) == 400
    cp_data = {
        str(i): {"h": _source_hash(rows[i]), "t": f"CP_TR_{i}"}
        for i in range(1400)
        if i not in untranslated_set
    }
    cp_path = storage.episode_dir("ResumeShow", "E01") / "checkpoint.json"
    cp_path.write_text(json.dumps(cp_data), encoding="utf-8")

    request_sizes = []

    async def fake_generate(model_name, prompt, **kwargs):
        matches = re.findall(r'^(\d+)\|\s*(.+)$', prompt, re.M)
        request_sizes.append(len(matches))
        return "\n".join(f"{n}| RESUME_TR::{txt.strip()}" for n, txt in matches)

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = "job_1400_resume"
    jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])

    cfg = {**BASE_LIVE_CONFIG, "tm_enabled": False}
    ok = await _translate_episode_atomic(
        job_id=job_id,
        project_name="ResumeShow",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        model_name="gemini-2.5-flash",
    )
    assert ok is True
    assert request_sizes == [400]

    saved = storage.load_episode("ResumeShow", "E01")["data"]
    for i in range(1400):
        if i in untranslated_set:
            assert saved[i]["translated"] == f"RESUME_TR::Source line {i}"
        else:
            assert saved[i]["translated"] == f"CP_TR_{i}"


def test_batch_planner_1400_cues_with_1000_translated_uses_1_request(monkeypatch):
    """Batch scene mode with 400 untranslated cues scattered across 1,400 total sends 1 request."""
    rows = _make_rows(1400)
    untranslated_set = set(range(0, 1400, 7)) | set(range(1, 1400, 7))
    assert len(untranslated_set) == 400
    for i in range(1400):
        if i not in untranslated_set:
            rows[i]["translated"] = f"EXISTING_TR_{i}"
            rows[i]["translations"] = {"el": f"EXISTING_TR_{i}"}

    proj_meta = {
        "show_name": "ResumeBatch",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "context_guide": "",
    }
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": rows})
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)

    bt = BatchTranslator()
    plan, reqs = bt._plan_item(
        {"id": "b_res", "project_name": "ResumeBatch", "episode_name": "E01", "lang": "el"},
        {
            "tm_enabled": False,
            "episode_request_mode": "scenes",
            "macro_chunking": True,
            "max_lines_per_scene": 450,
            "default_translation_model": "gemini-2.5-flash",
        },
    )
    assert len(reqs) == 1
    assert reqs[0].expected_count == 400
    assert reqs[0].index_map == sorted(untranslated_set)


@pytest.mark.asyncio
async def test_zero_untranslated_cues_skips_llm_dispatch_in_live_and_batch(tmp_path, monkeypatch):
    """When prefill leaves zero untranslated cues, neither live nor batch dispatches LLM requests."""
    rows = _make_rows(20)
    tm_exact = {rows[i]["original"]: f"TM_ALL_{i}" for i in range(20)}
    proj_meta = {
        "show_name": "AllPrefilled",
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-2.5-flash"},
        "glossary": {"terms": []},
        "context_guide": "",
    }
    _patch_storage(tmp_path, monkeypatch, "AllPrefilled", proj_meta, "E01", rows)

    import services.translation.atomic_runner as runner_mod
    import utils.translation_memory as tm_mod

    fake_tm = _FakeTM(exact_by_source=tm_exact)
    fake_tm_cls = type("_FakeTMFactory", (), {
        "__new__": lambda cls, *a, **k: fake_tm,
        "format_few_shot_block": staticmethod(TranslationMemory.format_few_shot_block),
    })
    monkeypatch.setattr(runner_mod, "TranslationMemory", fake_tm_cls)

    llm_calls = []

    async def fail_if_called(*a, **kw):
        llm_calls.append((a, kw))
        raise AssertionError("LLM must not be called when zero untranslated cues remain")

    monkeypatch.setattr("adk_agents.llm_factory.generate", fail_if_called)

    job_id = "job_zero_untranslated"
    jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])

    ok = await _translate_episode_atomic(
        job_id=job_id,
        project_name="AllPrefilled",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=dict(BASE_LIVE_CONFIG),
        model_name="gemini-2.5-flash",
    )
    assert ok is True
    assert llm_calls == []
    assert fake_tm.search_calls == []

    # Batch planner with all prefilled cues
    rows_batch = _make_rows(20)
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": rows_batch})
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(tm_mod, "TranslationMemory", lambda *a, **k: fake_tm)

    bt = BatchTranslator()
    plan, reqs = bt._plan_item(
        {"id": "b_zero", "project_name": "AllPrefilled", "episode_name": "E01", "lang": "el"},
        {"tm_enabled": True, "episode_request_mode": "scenes", "macro_chunking": True},
    )
    assert plan is not None
    assert plan.n_scenes == 0
    assert reqs == []


@pytest.mark.asyncio
async def test_live_runner_global_indices_blacklist_and_full_timeline_boundary_hints(tmp_path, monkeypatch):
    """Verify scene_local_to_global, blacklist lookups, context hints, lookahead hints, and writeback."""
    # 12 cues total; cues 0, 1 prefilled via checkpoint; cues 2, 3 untranslated (Scene 1);
    # cues 4, 5 prefilled via TM; cues 6, 7 untranslated (Scene 2); cues 8, 9 prefilled via TM.
    rows = _make_rows(10, step_ms=1000, extra_gap_indices={6: 10000})
    rows[0]["original"] = "Intro zero"
    rows[1]["original"] = "Checkpoint neighbor before scene 1"
    rows[2]["original"] = "Scene 1 first"
    rows[3]["original"] = "Scene 1 second"
    rows[4]["original"] = "TM neighbor after scene 1"
    rows[5]["original"] = "TM neighbor before scene 2"
    rows[6]["original"] = "Scene 2 first"
    rows[7]["original"] = "Scene 2 second"
    rows[8]["original"] = "Trailing neighbor one"
    rows[9]["original"] = "Trailing neighbor two"

    proj_meta = {
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-2.5-flash"},
    }
    _patch_storage(tmp_path, monkeypatch, "BoundaryShow", proj_meta, "E01", rows)

    cp_data = {
        "0": {"h": _source_hash(rows[0]), "t": "Εισαγωγή μηδέν"},
        "1": {"h": _source_hash(rows[1]), "t": "Προηγούμενη από checkpoint"},
    }
    cp_path = storage.episode_dir("BoundaryShow", "E01") / "checkpoint.json"
    cp_path.write_text(json.dumps(cp_data), encoding="utf-8")

    tm_exact = {
        "TM neighbor after scene 1": "Γείτονας TM τέσσερα",
        "TM neighbor before scene 2": "Γείτονας TM πέντε",
        "Trailing neighbor one": "Τελικός ένα",
        "Trailing neighbor two": "Τελικός δύο",
    }
    fake_tm = _FakeTM(exact_by_source=tm_exact)
    import services.translation.atomic_runner as runner_mod
    fake_tm_cls = type("_FakeTMFactory", (), {
        "__new__": lambda cls, *a, **k: fake_tm,
        "format_few_shot_block": staticmethod(TranslationMemory.format_few_shot_block),
    })
    monkeypatch.setattr(runner_mod, "TranslationMemory", fake_tm_cls)

    # Use explicit 2-scene split on the 4 untranslated cues ([2, 3] and [6, 7])
    monkeypatch.setattr(
        runner_mod,
        "build_scene_ast",
        lambda data, **kw: [
            {"scene_id": 1, "start_index": 0, "end_index": 2, "lines": data[:2]},
            {"scene_id": 2, "start_index": 2, "end_index": 4, "lines": data[2:]},
        ],
    )

    recorded_blacklist_maps = []
    import utils.blacklist as bl_mod

    def fake_for_lines(project, episode, global_indices):
        return {g: [f"BAD_{g}"] for g in global_indices if g in (3, 6)}

    def fake_build_negative_block(bl_map, local_to_global):
        recorded_blacklist_maps.append(dict(local_to_global))
        return f"NEG:{local_to_global}"

    monkeypatch.setattr(bl_mod, "for_lines", fake_for_lines)
    monkeypatch.setattr(bl_mod, "build_negative_block", fake_build_negative_block)

    captured_prompts = []

    async def fake_generate(model_name, prompt, **kwargs):
        captured_prompts.append(prompt)
        matches = re.findall(r'^(\d+)\|\s*(.+)$', prompt, re.M)
        return "\n".join(f"{n}| OUT::{txt.strip()}" for n, txt in matches)

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = "job_boundary_hints"
    jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])

    cfg = {
        **BASE_LIVE_CONFIG,
        "macro_chunking": False,
        "max_lines_per_scene": 10,
        "scene_lookahead_lines": 2,
    }
    ok = await _translate_episode_atomic(
        job_id=job_id,
        project_name="BoundaryShow",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        model_name="gemini-2.5-flash",
    )
    assert ok is True
    assert len(captured_prompts) == 2

    # scene_local_to_global maps 1-based local indices to exact global indices
    assert recorded_blacklist_maps == [
        {1: 2, 2: 3},
        {1: 6, 2: 7},
    ]

    # Scene 1 ([2, 3]): previous context is checkpoint-resumed cue 1; lookahead is cues 4 & 5
    assert "Προηγούμενη από checkpoint" in captured_prompts[0]
    assert "TM neighbor after scene 1 | TM neighbor before scene 2" in captured_prompts[0]

    # Scene 2 ([6, 7]): previous context is TM-prefilled cue 5; lookahead is cues 8 & 9
    assert "Γείτονας TM πέντε" in captured_prompts[1]
    assert "Trailing neighbor one | Trailing neighbor two" in captured_prompts[1]

    # Final writeback at exact global indices
    saved = storage.load_episode("BoundaryShow", "E01")["data"]
    assert saved[1]["translated"] == "Προηγούμενη από checkpoint"
    assert saved[2]["translated"] == "OUT::Scene 1 first"
    assert saved[3]["translated"] == "OUT::Scene 1 second"
    assert saved[4]["translated"] == "Γείτονας TM τέσσερα"
    assert saved[5]["translated"] == "Γείτονας TM πέντε"
    assert saved[6]["translated"] == "OUT::Scene 2 first"
    assert saved[7]["translated"] == "OUT::Scene 2 second"


def test_batch_planner_boundary_hints_use_full_episode_timeline(monkeypatch):
    """Batch scene requests include previous translated neighbor and next lookahead from full rows."""
    rows = _make_rows(8, step_ms=1000)
    rows[0]["original"] = "Prev line"
    rows[0]["translated"] = "Προηγούμενη γραμμή"
    rows[0]["translations"] = {"el": "Προηγούμενη γραμμή"}
    rows[1]["original"] = "Untranslated A"
    rows[2]["original"] = "Untranslated B"
    rows[3]["original"] = "Already translated next 1"
    rows[3]["translated"] = "Ήδη μεταφρασμένη 1"
    rows[3]["translations"] = {"el": "Ήδη μεταφρασμένη 1"}
    rows[4]["original"] = "Already translated next 2"
    rows[4]["translated"] = "Ήδη μεταφρασμένη 2"
    rows[4]["translations"] = {"el": "Ήδη μεταφρασμένη 2"}
    for i in range(5, 8):
        rows[i]["translated"] = f"Done {i}"
        rows[i]["translations"] = {"el": f"Done {i}"}

    proj_meta = {
        "show_name": "BatchBoundary",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "context_guide": "",
    }
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": rows})
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)

    bt = BatchTranslator()
    plan, reqs = bt._plan_item(
        {"id": "b_bnd", "project_name": "BatchBoundary", "episode_name": "E01", "lang": "el"},
        {
            "tm_enabled": False,
            "episode_request_mode": "scenes",
            "macro_chunking": True,
            "max_lines_per_scene": 450,
            "scene_lookahead_lines": 2,
            "default_translation_model": "gemini-2.5-flash",
        },
    )
    assert len(reqs) == 1
    assert reqs[0].index_map == [1, 2]
    assert "Προηγούμενη γραμμή" in reqs[0].prompt
    assert "Already translated next 1 | Already translated next 2" in reqs[0].prompt


def test_build_macro_chunks_respects_max_lines_and_preserves_time_gaps():
    """build_macro_chunks never exceeds max_lines_per_chunk and still splits at natural time gaps."""
    # 1,250 cues with a big 20s gap at index 420 and another at index 835
    cues = _make_rows(1250, step_ms=1000, extra_gap_indices={420: 20000, 835: 20000})
    chunks = build_macro_chunks(cues, max_lines_per_chunk=450)
    assert len(chunks) == 3
    assert chunks[0]["end_index"] == 420
    assert chunks[1]["start_index"] == 420
    assert chunks[1]["end_index"] == 835
    assert chunks[2]["start_index"] == 835
    assert all(len(c["lines"]) <= 450 for c in chunks)

    # Even with a smaller model cap (max_lines_per_chunk=200) and a big gap at 250,
    # no chunk may exceed 200 lines.
    cues_600 = _make_rows(600, step_ms=1000, extra_gap_indices={250: 30000})
    chunks_200 = build_macro_chunks(cues_600, max_lines_per_chunk=200)
    assert len(chunks_200) == 3
    assert all(len(c["lines"]) <= 200 for c in chunks_200)
    assert sum(len(c["lines"]) for c in chunks_200) == 600
