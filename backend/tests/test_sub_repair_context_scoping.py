"""Tests for scoping per-chunk context blocks in atomic_runner._perform_sub_repair."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.translation import atomic_runner
from utils import storage
from utils.jobs_manager import create_job
from utils.rate_limiter import no_op_rate_limiter


def _make_65_term_glossary():
    """Return a glossary with 65 terms (> SYSTEM_GLOSSARY_LIMIT=60) so priority filtering runs."""
    terms = [
        {"term": f"FillerTerm{i}", "translation": f"Όρος{i}"}
        for i in range(60)
    ]
    terms.extend([
        {"term": "Starforge", "translation": "Αστροκάμινος"},
        {"term": "Voidblade", "translation": "Κενόσπαθο"},
        {"term": "Sunspire", "translation": "Ηλιοπύργος"},
        {"term": "Ironcrest", "translation": "Σιδηρόλοφος"},
        {"term": "Moonveil", "translation": "Σεληνόπεπλο"},
    ])
    return {"terms": terms}


def _patch_common_side_effects(monkeypatch, tmp_path):
    import utils.metadata_index as metadata_index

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


class _FakeTM:
    """Minimal TranslationMemory stub returning deterministic semantic matches by cue text."""

    def __init__(self, project_name, target_lang=None):
        self.project_name = project_name

    def find_exact(self, *_args, **_kwargs):
        return None

    def find_exact_batch(self, *_args, **_kwargs):
        return {}

    def search(self, texts, top_k=2, min_similarity=0.80):
        hits = {}
        for idx, text in enumerate(texts):
            if "Starforge" in text:
                hits[idx] = [{"source": "TM_SRC_STARFORGE", "target": "TM_TR_STARFORGE", "score": 0.88}]
            elif "Voidblade" in text:
                hits[idx] = [{"source": "TM_SRC_VOIDBLADE", "target": "TM_TR_VOIDBLADE", "score": 0.89}]
            elif "Sunspire" in text:
                hits[idx] = [{"source": "TM_SRC_SUNSPIRE", "target": "TM_TR_SUNSPIRE", "score": 0.87}]
        return hits

    def add_translations(self, *_args, **_kwargs):
        return 0

    @staticmethod
    def format_few_shot_block(search_results, **kwargs):
        return atomic_runner.TranslationMemory.format_few_shot_block(search_results, **kwargs)


class _FakeProfileManager:
    """Minimal CharacterProfileManager stub returning only profiles mentioned in the given texts."""

    def __init__(self, project_name):
        self.project_name = project_name

    def get_profiles_for_chunk(self, texts, glossary=None):
        joined = " ".join(texts)
        profiles = []
        if "HeroAlpha" in joined:
            profiles.append({"name": "HeroAlpha", "speech_style": "stern commander"})
        if "HeroBeta" in joined:
            profiles.append({"name": "HeroBeta", "speech_style": "sarcastic rogue"})
        if "HeroGamma" in joined:
            profiles.append({"name": "HeroGamma", "speech_style": "gentle healer"})
        return profiles

    def build_profile_context(self, profiles):
        if not profiles:
            return ""
        return "Character profiles:\n" + "\n".join(
            f"- {p['name']}: {p['speech_style']}" for p in profiles
        )


class _FakeEpisodeSummaryManager:
    def __init__(self, project_name):
        self.project_name = project_name

    def get_previous_summaries(self, episode_name, count=2):
        return [{"episode": "S01E00", "summary": "PREVIOUS EPISODE RECAP SENTINEL"}]

    def format_summaries_for_prompt(self, summaries):
        return "Previously on the show: PREVIOUS EPISODE RECAP SENTINEL"


@pytest.mark.asyncio
async def test_sub_repair_scopes_all_context_blocks_and_reindexes_blacklist(tmp_path, monkeypatch):
    """_perform_sub_repair sends only dropped-cue TM hits, glossary terms, character profiles,
    reindexed 1-based blacklist entries, keeps conformance_hint, and omits episode_context."""
    _patch_common_side_effects(monkeypatch, tmp_path)

    project_name = "SubRepairScopedProj"
    glossary = _make_65_term_glossary()
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "settings": {"translation_model": "gemini-2.5-flash"},
            "glossary": glossary,
        },
    )

    cues = [
        {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "HeroAlpha ignited the Starforge."},
        {"id": "2", "timecode": "00:00:03,000 --> 00:00:04,000", "original": "Move quickly before nightfall."},
        # Dropped cue #1 (global index 2 -> sub-repair local index 1)
        {"id": "3", "timecode": "00:00:05,000 --> 00:00:06,000", "original": "HeroBeta drew the Voidblade."},
        {"id": "4", "timecode": "00:00:07,000 --> 00:00:08,000", "original": "Stay behind the shield wall."},
        # Dropped cue #2 (global index 4 -> sub-repair local index 2)
        {"id": "5", "timecode": "00:00:09,000 --> 00:00:10,000", "original": "HeroGamma tended the wounded."},
        {"id": "6", "timecode": "00:00:11,000 --> 00:00:12,000", "original": "The Sunspire glows at dusk."},
    ]
    storage.save_episode(project_name, "S01E01", cues, {})

    monkeypatch.setattr(atomic_runner, "CharacterProfileManager", _FakeProfileManager)
    monkeypatch.setattr(
        "services.tm_policy.prefill_exact_matches",
        lambda parsed_srt, **kw: SimpleNamespace(
            enabled=True,
            tm=_FakeTM(project_name),
            count=0,
            prefilled_indices=[],
            error=None,
        ),
    )
    monkeypatch.setattr("utils.episode_summaries.EpisodeSummaryManager", _FakeEpisodeSummaryManager)
    monkeypatch.setattr(
        "utils.blacklist.for_lines",
        lambda proj, ep, indices: {
            0: ["BadAlpha"],
            2: ["BadBeta"],
            4: ["BadGamma"],
            5: ["BadSunspire"],
        },
    )

    captured_calls = []

    async def fake_generate(model_name, prompt, **kwargs):
        role = kwargs.get("role")
        captured_calls.append({"role": role, "prompt": prompt, "kwargs": kwargs})
        if role == "translation":
            # Drop indices 2 and 4 (1-based lines 3 and 5)
            return json.dumps({
                "lines": [
                    {"i": 1, "t": "Ο HeroAlpha άναψε τον Αστροκάμινο."},
                    {"i": 2, "t": "Κινήσου γρήγορα πριν νυχτώσει."},
                    {"i": 4, "t": "Μείνε πίσω από το τείχος ασπίδων."},
                    {"i": 6, "t": "Ο Ηλιοπύργος λάμπει το σούρουπο."},
                ]
            })
        if role == "repair":
            return json.dumps({
                "lines": [
                    {"i": 1, "t": "Ο HeroBeta τράβηξε το Κενόσπαθο."},
                    {"i": 2, "t": "Η HeroGamma φρόντισε τους τραυματίες."},
                ]
            })
        return "{}"

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    cfg = {
        "tm_enabled": True,
        "episode_summaries_enabled": True,
        "intra_episode_reconcile_enabled": False,
        "conformance_enabled": False,
        "condense_enabled": False,
        "enable_reviewer": False,
        "character_profiles_enabled": True,
        "glossary_enforce_enabled": False,
        "repair_pass_enabled": False,
        "new_terms_suggest_enabled": False,
        "source_clean_enabled": False,
        "context_cache_enabled": False,
        "script_guard_enabled": False,
        "episode_request_mode": "scenes",
        "max_lines_per_scene": 200,
        "scene_lookahead_lines": 0,
        "incremental_save_throttle_seconds": 0,
        "sequential_scenes": True,
        "structured_output_enabled": True,
    }
    monkeypatch.setattr(storage, "load_global_config", lambda: cfg)

    job_id = create_job("batch_translate", project_name=project_name)
    ok = await atomic_runner._translate_episode_atomic(
        job_id=job_id,
        project_name=project_name,
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(1),
        global_config=cfg,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert [c["role"] for c in captured_calls] == ["translation", "repair"]

    scene_prompt = captured_calls[0]["prompt"]
    sub_prompt = captured_calls[1]["prompt"]

    # Scene prompt received full-scene context across all 6 cues
    assert "PREVIOUS EPISODE RECAP SENTINEL" in scene_prompt
    assert "TM_TR_STARFORGE" in scene_prompt
    assert "TM_TR_VOIDBLADE" in scene_prompt
    assert "TM_TR_SUNSPIRE" in scene_prompt
    assert "Starforge" in scene_prompt
    assert "Voidblade" in scene_prompt
    assert "Sunspire" in scene_prompt
    assert "HeroAlpha" in scene_prompt
    assert "HeroBeta" in scene_prompt
    assert "HeroGamma" in scene_prompt
    assert "1: do NOT translate as: BadAlpha" in scene_prompt
    assert "3: do NOT translate as: BadBeta" in scene_prompt
    assert "5: do NOT translate as: BadGamma" in scene_prompt
    assert "6: do NOT translate as: BadSunspire" in scene_prompt

    # Sub-repair prompt is strictly scoped to dropped cues (global indices 2 and 4 -> local 1 and 2)
    assert "PREVIOUS EPISODE RECAP SENTINEL" not in sub_prompt

    # TM hits: only Voidblade (index 2)
    assert "TM_TR_VOIDBLADE" in sub_prompt
    assert "TM_TR_STARFORGE" not in sub_prompt
    assert "TM_TR_SUNSPIRE" not in sub_prompt

    # Priority glossary: only Voidblade (index 2)
    assert "Voidblade" in sub_prompt
    assert "Κενόσπαθο" in sub_prompt
    assert "Starforge" not in sub_prompt
    assert "Αστροκάμινος" not in sub_prompt
    assert "Sunspire" not in sub_prompt
    assert "Ηλιοπύργος" not in sub_prompt

    # Character profiles: only HeroBeta (index 2) and HeroGamma (index 4)
    assert "HeroBeta" in sub_prompt
    assert "HeroGamma" in sub_prompt
    assert "HeroAlpha" not in sub_prompt

    # Blacklist: reindexed to 1-based sub-repair positions (1 -> BadBeta, 2 -> BadGamma)
    assert "1: do NOT translate as: BadBeta" in sub_prompt
    assert "2: do NOT translate as: BadGamma" in sub_prompt
    assert "BadAlpha" not in sub_prompt
    assert "BadSunspire" not in sub_prompt
    assert "3: do NOT translate as:" not in sub_prompt
    assert "5: do NOT translate as:" not in sub_prompt

    saved = storage.load_episode(project_name, "S01E01")["data"]
    assert saved[2]["translated"] == "Ο HeroBeta τράβηξε το Κενόσπαθο."
    assert saved[4]["translated"] == "Η HeroGamma φρόντισε τους τραυματίες."


@pytest.mark.asyncio
async def test_sub_repair_omits_empty_scoped_sections_when_dropped_cue_has_no_matches(tmp_path, monkeypatch):
    """When dropped cues have no TM hits, glossary matches, character profiles, or blacklist entries,
    all four scoped blocks resolve to empty strings and are omitted from the sub-repair prompt."""
    _patch_common_side_effects(monkeypatch, tmp_path)

    project_name = "SubRepairEmptyScopeProj"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "settings": {"translation_model": "gemini-2.5-flash"},
            "glossary": _make_65_term_glossary(),
        },
    )

    cues = [
        {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "HeroAlpha ignited the Starforge."},
        # Dropped cue (global index 1): no TM hit, no glossary term, no profile, no blacklist entry
        {"id": "2", "timecode": "00:00:03,000 --> 00:00:04,000", "original": "Wait right here."},
        {"id": "3", "timecode": "00:00:05,000 --> 00:00:06,000", "original": "The Sunspire glows at dusk."},
    ]
    storage.save_episode(project_name, "S01E01", cues, {})

    monkeypatch.setattr(atomic_runner, "CharacterProfileManager", _FakeProfileManager)
    monkeypatch.setattr(
        "services.tm_policy.prefill_exact_matches",
        lambda parsed_srt, **kw: SimpleNamespace(
            enabled=True,
            tm=_FakeTM(project_name),
            count=0,
            prefilled_indices=[],
            error=None,
        ),
    )
    monkeypatch.setattr("utils.episode_summaries.EpisodeSummaryManager", _FakeEpisodeSummaryManager)
    monkeypatch.setattr(
        "utils.blacklist.for_lines",
        lambda proj, ep, indices: {0: ["BadAlpha"], 2: ["BadSunspire"]},
    )

    captured_calls = []

    async def fake_generate(model_name, prompt, **kwargs):
        role = kwargs.get("role")
        captured_calls.append({"role": role, "prompt": prompt})
        if role == "translation":
            return json.dumps({
                "lines": [
                    {"i": 1, "t": "Ο HeroAlpha άναψε τον Αστροκάμινο."},
                    {"i": 3, "t": "Ο Ηλιοπύργος λάμπει το σούρουπο."},
                ]
            })
        if role == "repair":
            return json.dumps({"lines": [{"i": 1, "t": "Περίμενε εδώ."}]})
        return "{}"

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    cfg = {
        "tm_enabled": True,
        "episode_summaries_enabled": True,
        "intra_episode_reconcile_enabled": False,
        "conformance_enabled": False,
        "condense_enabled": False,
        "enable_reviewer": False,
        "character_profiles_enabled": True,
        "glossary_enforce_enabled": False,
        "repair_pass_enabled": False,
        "new_terms_suggest_enabled": False,
        "source_clean_enabled": False,
        "context_cache_enabled": False,
        "script_guard_enabled": False,
        "episode_request_mode": "scenes",
        "max_lines_per_scene": 200,
        "scene_lookahead_lines": 0,
        "incremental_save_throttle_seconds": 0,
        "sequential_scenes": True,
        "structured_output_enabled": True,
    }
    monkeypatch.setattr(storage, "load_global_config", lambda: cfg)

    job_id = create_job("batch_translate", project_name=project_name)
    ok = await atomic_runner._translate_episode_atomic(
        job_id=job_id,
        project_name=project_name,
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(1),
        global_config=cfg,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert [c["role"] for c in captured_calls] == ["translation", "repair"]

    sub_prompt = captured_calls[1]["prompt"]
    assert "CRITICAL REPAIR:" in sub_prompt
    assert "1| Wait right here." in sub_prompt
    assert "PREVIOUS EPISODE RECAP SENTINEL" not in sub_prompt
    assert "TM_TR_" not in sub_prompt
    assert "Character profiles:" not in sub_prompt
    assert "Avoid these previously-rejected renderings:" not in sub_prompt
    assert "Starforge" not in sub_prompt
    assert "Sunspire" not in sub_prompt


@pytest.mark.asyncio
async def test_sub_repair_stale_cache_switches_scoped_glossary_from_reminder_to_full_block(tmp_path, monkeypatch):
    """When context cache is active, sub-repair sends the scoped reminder block; if the cache expires
    mid-sub-repair, retry switches to the full scoped priority glossary block (never full-scene terms)."""
    _patch_common_side_effects(monkeypatch, tmp_path)

    project_name = "SubRepairCacheProj"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "settings": {"translation_model": "gemini-2.5-flash"},
            "glossary": _make_65_term_glossary(),
        },
    )

    cues = [
        {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "The Starforge burns bright."},
        # Dropped cue
        {"id": "2", "timecode": "00:00:03,000 --> 00:00:04,000", "original": "Lift the Voidblade high."},
    ]
    storage.save_episode(project_name, "S01E01", cues, {})

    monkeypatch.setattr(
        "utils.cache_manager.get_or_create_cache",
        lambda *a, **k: (
            "cachedContents/sub-repair-active",
            {"context_cache_name": "cachedContents/sub-repair-active"},
        ),
    )
    monkeypatch.setattr("utils.cache_manager.invalidate_cache", lambda *a, **k: None)

    repair_attempts = []

    async def fake_generate(model_name, prompt, **kwargs):
        role = kwargs.get("role")
        if role == "translation":
            return json.dumps({"lines": [{"i": 1, "t": "Ο Αστροκάμινος καίει δυνατά."}]})
        if role == "repair":
            repair_attempts.append({"prompt": prompt, "cache_name": kwargs.get("cache_name")})
            if len(repair_attempts) == 1:
                raise RuntimeError("404 NOT_FOUND: CachedContent 'cachedContents/sub-repair-active' not found.")
            return json.dumps({"lines": [{"i": 1, "t": "Σήκωσε ψηλά το Κενόσπαθο."}]})
        return "{}"

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    cfg = {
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
        "context_cache_enabled": True,
        "script_guard_enabled": False,
        "episode_request_mode": "scenes",
        "max_lines_per_scene": 200,
        "scene_lookahead_lines": 0,
        "incremental_save_throttle_seconds": 0,
        "sequential_scenes": True,
        "structured_output_enabled": True,
    }
    monkeypatch.setattr(storage, "load_global_config", lambda: cfg)

    job_id = create_job("batch_translate", project_name=project_name)
    ok = await atomic_runner._translate_episode_atomic(
        job_id=job_id,
        project_name=project_name,
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(1),
        global_config=cfg,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert len(repair_attempts) == 2

    # First attempt (cached): reminder block for Voidblade only (no target translation, no Starforge)
    assert repair_attempts[0]["cache_name"] == "cachedContents/sub-repair-active"
    assert "Voidblade" in repair_attempts[0]["prompt"]
    assert "Κενόσπαθο" not in repair_attempts[0]["prompt"]
    assert "Starforge" not in repair_attempts[0]["prompt"]

    # Second attempt (uncached fallback after 404): full priority block for Voidblade only (with target translation, no Starforge)
    assert repair_attempts[1]["cache_name"] is None
    assert "Voidblade" in repair_attempts[1]["prompt"]
    assert "Κενόσπαθο" in repair_attempts[1]["prompt"]
    assert "Starforge" not in repair_attempts[1]["prompt"]
    assert "Αστροκάμινος" not in repair_attempts[1]["prompt"]
