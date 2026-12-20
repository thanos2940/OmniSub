"""Tests for episode-level TM query batching, whole-episode few-shots, and from_tm write skipping."""

import asyncio
import re
import pytest

import utils.storage as storage
import utils.metadata_index as metadata_index
from utils.rate_limiter import no_op_rate_limiter
from utils.jobs_manager import jobs, JobStatus
from utils.translation_memory import TranslationMemory
from services import translation_service


BASE_CONFIG = {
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
    "max_lines_per_scene": 2,
    "macro_chunking": False,
    "whole_episode_max_cues": 1200,
    "scene_lookahead_lines": 0,
    "incremental_save_throttle_seconds": 0,
    "sequential_scenes": True,
}


def _setup_episode(tmp_path, monkeypatch, lines):
    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)

    storage.create_project("TMBatchProj", {
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-2.5-flash"},
    })
    rows = [{
        "id": str(i + 1),
        "timecode": (
            f"00:{(i * 5) // 60:02d}:{(i * 5) % 60:02d},000 --> "
            f"00:{(i * 5 + 1) // 60:02d}:{(i * 5 + 1) % 60:02d},000"
        ),
        "original": text,
        "translated": "",
        "translations": {},
    } for i, text in enumerate(lines)]
    storage.save_episode("TMBatchProj", "E01", rows, {"arr_media_path": None})

    job_id = "tm_batch_test"
    jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])
    return job_id


class _FakeTM:
    """Fake TM recording search, build_few_shot_block, and add_translations calls."""

    format_few_shot_block = staticmethod(TranslationMemory.format_few_shot_block)

    def __init__(self, exact_map=None, semantic_hits=None):
        self.exact_map = exact_map or {}
        self.semantic_hits = semantic_hits or {}
        self.search_calls = []
        self.build_few_shot_calls = []
        self.added_calls = []

    def get_exact_matches(self, source_lines, **kwargs):
        return {i: self.exact_map[i] for i in range(len(source_lines)) if i in self.exact_map}

    def search(self, source_lines, top_k=3, similarity_threshold=0.80):
        self.search_calls.append(list(source_lines))
        return {
            i: list(self.semantic_hits[line])
            for i, line in enumerate(source_lines)
            if line in self.semantic_hits
        }

    def build_few_shot_block(self, *args, **kwargs):
        self.build_few_shot_calls.append((args, kwargs))
        raise AssertionError("Scene mode should not call tm.build_few_shot_block per scene")

    def add_translations(self, source_lines, target_lines, episode_name, **kwargs):
        self.added_calls.append((list(source_lines), list(target_lines), episode_name))
        return len(source_lines)


@pytest.mark.asyncio
async def test_atomic_runner_whole_episode_passes_few_shot_and_skips_from_tm_writes(tmp_path, monkeypatch):
    lines = ["Yes.", "Take the sword.", "Run away."]
    job_id = _setup_episode(tmp_path, monkeypatch, lines)

    fake_tm = _FakeTM(
        exact_map={0: {"target": "Ναι.", "is_user_edited": False, "episode": "E00"}},
        semantic_hits={
            "Take the sword.": [{
                "source": "Grab the sword.",
                "target": "Πιάσε το σπαθί.",
                "score": 0.88,
                "episode": "E00",
                "is_user_edited": True,
                "character": "",
            }],
        },
    )
    fake_tm_cls = type("_FakeTMFactory", (), {
        "__new__": lambda cls, *a, **k: fake_tm,
        "format_few_shot_block": staticmethod(TranslationMemory.format_few_shot_block),
    })
    monkeypatch.setattr("services.translation.atomic_runner.TranslationMemory", fake_tm_cls)

    captured_prompts = []

    async def fake_generate(model_name, prompt, **kwargs):
        captured_prompts.append(prompt)
        nums = re.findall(r'^(\d+)\|', prompt, re.M)
        return "\n".join(f"{n}| ΜΕΤ {n}" for n in nums)

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    cfg = {**BASE_CONFIG, "episode_request_mode": "whole"}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id, project_name="TMBatchProj", episode_name="E01", target_lang="Greek",
        shared_agent=None, rate_limiter=no_op_rate_limiter, semaphore=asyncio.Semaphore(2),
        global_config=cfg, total_episodes=1, episode_idx=0, start_progress=0.0,
        model_name="gemini-2.5-flash",
    )
    assert ok is True

    # Whole-episode prompt received the TM few-shot block
    assert len(captured_prompts) == 1
    assert "Previous translations for reference:" in captured_prompts[0]
    assert "Grab the sword." in captured_prompts[0]
    assert "Πιάσε το σπαθί. [verified]" in captured_prompts[0]

    # Exactly one episode-level semantic search over only the untranslated lines
    assert len(fake_tm.search_calls) == 1
    assert fake_tm.search_calls[0] == ["Take the sword.", "Run away."]

    # Post-translation TM storage skipped line 0 ("Yes.", marked from_tm=True)
    assert len(fake_tm.added_calls) == 1
    written_sources, _, _ = fake_tm.added_calls[0]
    assert "Yes." not in written_sources
    assert "Take the sword." in written_sources
    assert "Run away." in written_sources


@pytest.mark.asyncio
async def test_atomic_runner_scene_mode_prefetches_tm_once_per_episode(tmp_path, monkeypatch):
    # 24 lines with max_lines_per_scene=10 (minimum floor in atomic_runner) -> 3 scenes
    lines = [f"Line number {i + 1}." for i in range(24)]
    job_id = _setup_episode(tmp_path, monkeypatch, lines)

    fake_tm = _FakeTM(
        semantic_hits={
            "Line number 1.": [{
                "source": "First cue.",
                "target": "Πρώτη ατάκα.",
                "score": 0.86,
                "episode": "E00",
                "is_user_edited": False,
                "character": "",
            }],
            "Line number 15.": [{
                "source": "Middle cue.",
                "target": "Μεσαία ατάκα.",
                "score": 0.87,
                "episode": "E00",
                "is_user_edited": False,
                "character": "",
            }],
        },
    )
    fake_tm_cls = type("_FakeTMFactory", (), {
        "__new__": lambda cls, *a, **k: fake_tm,
        "format_few_shot_block": staticmethod(TranslationMemory.format_few_shot_block),
    })
    monkeypatch.setattr("services.translation.atomic_runner.TranslationMemory", fake_tm_cls)

    captured_prompts = []

    async def fake_generate(model_name, prompt, **kwargs):
        captured_prompts.append(prompt)
        nums = re.findall(r'^(\d+)\|', prompt, re.M)
        return "\n".join(f"{n}| ΜΕΤ {n}" for n in nums)

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    cfg = {**BASE_CONFIG, "max_lines_per_scene": 10, "episode_request_mode": "scenes"}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id, project_name="TMBatchProj", episode_name="E01", target_lang="Greek",
        shared_agent=None, rate_limiter=no_op_rate_limiter, semaphore=asyncio.Semaphore(2),
        global_config=cfg, total_episodes=1, episode_idx=0, start_progress=0.0,
        model_name="gemini-2.5-flash",
    )
    assert ok is True

    # Multiple scenes ran, but tm.search was called only ONCE for the whole episode
    # and tm.build_few_shot_block was never called per scene.
    assert len(captured_prompts) >= 2
    assert len(fake_tm.search_calls) == 1
    assert fake_tm.build_few_shot_calls == []

    # Each scene received its relevant few-shot examples
    assert any("First cue." in p for p in captured_prompts)
    assert any("Middle cue." in p for p in captured_prompts)


@pytest.mark.asyncio
async def test_atomic_runner_whole_episode_caps_tm_search_and_keeps_five_examples(tmp_path, monkeypatch):
    from utils.translation_memory import WHOLE_EPISODE_TM_SEARCH_CAP, sample_lines_for_few_shot

    lines = [f"Cue number {i}." for i in range(200)]
    job_id = _setup_episode(tmp_path, monkeypatch, lines)

    sampled_indices = sample_lines_for_few_shot(list(range(200)))
    semantic_hits = {
        f"Cue number {idx}.": [{
            "source": f"Prior source {k}.",
            "target": f"Προηγούμενη {k}.",
            "score": 0.88,
            "episode": "E00",
            "is_user_edited": False,
            "character": "",
        }]
        for k, idx in enumerate(sampled_indices[:8])
    }
    fake_tm = _FakeTM(semantic_hits=semantic_hits)
    fake_tm_cls = type("_FakeTMFactory", (), {
        "__new__": lambda cls, *a, **k: fake_tm,
        "format_few_shot_block": staticmethod(TranslationMemory.format_few_shot_block),
    })
    monkeypatch.setattr("services.translation.atomic_runner.TranslationMemory", fake_tm_cls)

    captured_prompts = []

    async def fake_generate(model_name, prompt, **kwargs):
        captured_prompts.append(prompt)
        nums = re.findall(r'^(\d+)\|', prompt, re.M)
        return "\n".join(f"{n}| ΜΕΤ {n}" for n in nums)

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    cfg = {**BASE_CONFIG, "episode_request_mode": "whole"}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id, project_name="TMBatchProj", episode_name="E01", target_lang="Greek",
        shared_agent=None, rate_limiter=no_op_rate_limiter, semaphore=asyncio.Semaphore(2),
        global_config=cfg, total_episodes=1, episode_idx=0, start_progress=0.0,
        model_name="gemini-2.5-flash",
    )
    assert ok is True
    assert len(fake_tm.search_calls) == 1
    assert len(fake_tm.search_calls[0]) == WHOLE_EPISODE_TM_SEARCH_CAP
    assert fake_tm.search_calls[0] == [lines[i] for i in sampled_indices]
    assert len(captured_prompts) >= 1
    assert captured_prompts[0].count("Προηγούμενη ") == 5


@pytest.mark.asyncio
async def test_atomic_runner_scene_mode_keeps_full_tm_search_coverage(tmp_path, monkeypatch):
    lines = [f"Scene cue {i}." for i in range(100)]
    job_id = _setup_episode(tmp_path, monkeypatch, lines)

    fake_tm = _FakeTM()
    fake_tm_cls = type("_FakeTMFactory", (), {
        "__new__": lambda cls, *a, **k: fake_tm,
        "format_few_shot_block": staticmethod(TranslationMemory.format_few_shot_block),
    })
    monkeypatch.setattr("services.translation.atomic_runner.TranslationMemory", fake_tm_cls)

    async def fake_generate(model_name, prompt, **kwargs):
        nums = re.findall(r'^(\d+)\|', prompt, re.M)
        return "\n".join(f"{n}| ΜΕΤ {n}" for n in nums)

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    cfg = {**BASE_CONFIG, "max_lines_per_scene": 25, "episode_request_mode": "scenes"}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id, project_name="TMBatchProj", episode_name="E01", target_lang="Greek",
        shared_agent=None, rate_limiter=no_op_rate_limiter, semaphore=asyncio.Semaphore(2),
        global_config=cfg, total_episodes=1, episode_idx=0, start_progress=0.0,
        model_name="gemini-2.5-flash",
    )
    assert ok is True
    assert len(fake_tm.search_calls) == 1
    assert len(fake_tm.search_calls[0]) == 100

