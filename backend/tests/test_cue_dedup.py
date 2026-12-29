"""Tests for shared intra-episode cue filtering and deduplication across all translation lanes."""

from copy import deepcopy
from unittest.mock import MagicMock

import pytest

from services.translation.cue_dedup import (
    cross_episode_dedup_key,
    fan_out_map,
    fan_out_row_translation,
    is_passthrough_cue,
    is_song_cue,
    is_translatable_cue,
    plan_episode_cues,
    resolve_translate_lyrics,
)
from utils import ass_parser


def _ms_to_tc(start_ms: int, end_ms: int) -> str:
    return ass_parser._ms_to_srt_timecode(start_ms, end_ms)


def _ass_cue(
    original: str,
    start_ms: int,
    end_ms: int,
    *,
    kind: str = "dialogue",
    style: str = "Default",
    translatable: bool = True,
    reason: str = "",
    extra_ass: dict = None,
) -> dict:
    meta = {
        "kind": kind,
        "style": style,
        "translatable": translatable,
        "start_ms": start_ms,
        "end_ms": end_ms,
    }
    if reason:
        meta["reason"] = reason
    if extra_ass:
        meta.update(extra_ass)
    return {
        "timecode": _ms_to_tc(start_ms, end_ms),
        "original": original,
        "translated": "",
        "translations": {},
        "_ass": meta,
    }


def _srt_cue(original: str, start_ms: int, end_ms: int) -> dict:
    return {
        "timecode": _ms_to_tc(start_ms, end_ms),
        "original": original,
        "translated": "",
        "translations": {},
    }


# ---------------------------------------------------------------------------
# 1. Unit tests for cue_dedup.py
# ---------------------------------------------------------------------------


class TestCueDedupUnit:

    def test_filters_untranslatable_and_blank_cues(self):
        cues = [
            _ass_cue("m 0 0 l 10 0", 0, 100, kind="drawing", translatable=False),
            _ass_cue("   ", 100, 200),
            _ass_cue("bbbbbbbb", 200, 300, kind="sign", style="Signs"),
            _ass_cue("♪", 300, 400, kind="dialogue"),
            _ass_cue("...", 400, 500, kind="dialogue"),
            _ass_cue("A", 500, 600, kind="sign", style="Signs"),        # single ASCII letter sign -> passthrough
            _ass_cue("I", 600, 700, kind="dialogue"),                    # single-letter dialogue -> translatable
            _srt_cue("12345", 700, 800),                                 # digits only -> passthrough
            _srt_cue("Hello!", 800, 900),
        ]

        plan = plan_episode_cues(cues)

        assert plan.representatives == [6, 8]
        assert plan.passthrough_indices == [0, 2, 3, 4, 5, 7]
        assert plan.blank_indices == [1]
        assert plan.followers_by_rep == {}
        assert is_passthrough_cue(cues[2]) is True
        assert is_translatable_cue(cues[5]) is False
        assert is_translatable_cue(cues[6]) is True

    def test_collapses_ass_signs_casefolded_and_whitespace_normalized(self):
        cues = [
            _ass_cue("Currently Disclosed Information", 1000, 1040, kind="sign", style="Signs"),
            _ass_cue("currently   disclosed\ninformation", 1040, 1080, kind="sign", style="Signs"),
            _ass_cue("CURRENTLY DISCLOSED INFORMATION", 5000, 5040, kind="sign", style="Signs"),
            _ass_cue("Wall Maria", 6000, 6500, kind="sign", style="Signs"),
        ]

        plan = plan_episode_cues(cues)

        assert plan.representatives == [0, 3]
        assert plan.followers_by_rep == {0: [1, 2]}
        assert plan.deduplicated_count == 2

    def test_merges_stacked_ass_layers_with_matching_timecodes_only(self):
        cues = [
            _ass_cue("Episode 1", 1000, 3000, kind="dialogue", style="Title-Border"),
            _ass_cue("Episode 1", 1000, 3000, kind="dialogue", style="Title-Fill"),
            _ass_cue("Episode   1", 1000, 3000, kind="dialogue", style="Title-Shadow"),
            # Distinct timestamp: spoken dialogue with same text stays ungrouped!
            _ass_cue("Episode 1", 9000, 11000, kind="dialogue", style="Default"),
        ]

        plan = plan_episode_cues(cues)

        assert plan.representatives == [0, 3]
        assert plan.followers_by_rep == {0: [1, 2]}

    def test_collapses_repeated_in_episode_song_lyrics(self):
        cues = [
            _ass_cue("Fly into the sky", 1000, 3000, kind="lyrics", style="Default"),
            _ass_cue("Shine so bright", 3100, 5000, kind="dialogue", style="OP-ENG"),
            _ass_cue("Hold on tight", 5100, 7000, kind="dialogue", style="Default", reason="lyrics"),
            _ass_cue("FLY INTO THE SKY", 40000, 42000, kind="lyrics", style="Default"),
            _ass_cue("shine   so bright", 42100, 44000, kind="dialogue", style="OP-ENG"),
            _ass_cue("hold on tight", 44100, 46000, kind="dialogue", style="Default", reason="lyrics"),
        ]

        assert all(is_song_cue(c) for c in cues)
        plan = plan_episode_cues(cues)

        assert plan.representatives == [0, 1, 2]
        assert plan.followers_by_rep == {0: [3], 1: [4], 2: [5]}

    def test_preserves_distinct_timestamp_dialogue_and_plain_srt(self):
        cues = [
            _srt_cue("Are you ready?", 1000, 2000),
            _srt_cue("Are you ready?", 1000, 2000),  # plain SRT never deduplicated
            _srt_cue("Are you ready?", 5000, 6000),
            _ass_cue("Yes, sir.", 7000, 8000, kind="dialogue", style="Default"),
            _ass_cue("Yes, sir.", 12000, 13000, kind="dialogue", style="Default"),
        ]

        plan = plan_episode_cues(cues)

        assert plan.representatives == [0, 1, 2, 3, 4]
        assert plan.followers_by_rep == {}

    def test_respects_skip_indices_for_prefilled_cues(self):
        cues = [
            _ass_cue("Wall Maria", 1000, 1040, kind="sign", style="Signs"),
            _ass_cue("Wall Maria", 1040, 1080, kind="sign", style="Signs"),
            _ass_cue("Wall Maria", 1080, 1120, kind="sign", style="Signs"),
        ]

        plan = plan_episode_cues(cues, skip_indices={0})

        assert plan.representatives == [1]
        assert plan.followers_by_rep == {1: [2]}

    def test_fan_out_helpers(self):
        rows = [
            _ass_cue("Wall Maria", 1000, 1040, kind="sign", style="Signs"),
            _ass_cue("Wall Maria", 1040, 1080, kind="sign", style="Signs"),
            _ass_cue("Wall Maria", 1080, 1120, kind="sign", style="Signs"),
        ]
        followers = {0: [1, 2]}
        tmap = {0: "Τείχος Μαρία"}

        updated = fan_out_row_translation(
            rows, 0, "Τείχος Μαρία", followers, target_code="el", is_primary=True, translated_map=tmap
        )
        assert updated == 2
        assert tmap == {0: "Τείχος Μαρία", 1: "Τείχος Μαρία", 2: "Τείχος Μαρία"}
        assert rows[1]["translated"] == "Τείχος Μαρία"
        assert rows[2]["translations"]["el"] == "Τείχος Μαρία"

        tmap2 = {0: "Τείχος Μαρία"}
        assert fan_out_map(tmap2, followers) == 2
        assert tmap2 == {0: "Τείχος Μαρία", 1: "Τείχος Μαρία", 2: "Τείχος Μαρία"}

    def test_cross_episode_dedup_key_lyrics_signs_and_exclusions(self):
        lyric_kind = _ass_cue("  Fly   into\nTHE sky  ", 1000, 3000, kind="lyrics", style="Default")
        lyric_style = _ass_cue("Shine So Bright", 3000, 5000, kind="dialogue", style="OP-ENG")
        lyric_reason = _ass_cue("Hold On Tight", 5000, 7000, kind="dialogue", style="Default", reason="lyrics")
        sign = _ass_cue("  Wall   MARIA ", 7000, 8000, kind="sign", style="Signs")
        dialogue = _ass_cue("Good morning.", 8000, 9000, kind="dialogue", style="Default")
        stacked_layer = _ass_cue("Episode 1", 9000, 11000, kind="dialogue", style="Title-Fill")
        plain_srt = _srt_cue("Wall Maria", 11000, 12000)
        untranslatable_ass = _ass_cue("Wall Maria", 12000, 13000, kind="sign", style="Signs", translatable=False)
        blank_sign = _ass_cue("   ", 13000, 14000, kind="sign", style="Signs")
        symbol_lyric = _ass_cue("♪", 14000, 15000, kind="lyrics", style="OP-ENG")
        single_letter_sign = _ass_cue("A", 15000, 16000, kind="sign", style="Signs")

        assert cross_episode_dedup_key(lyric_kind) == ("lyrics", "fly into the sky")
        assert cross_episode_dedup_key(lyric_style) == ("lyrics", "shine so bright")
        assert cross_episode_dedup_key(lyric_reason) == ("lyrics", "hold on tight")
        assert cross_episode_dedup_key(sign) == ("sign", "wall maria")

        # translate_lyrics=False skips song cues but still keys ASS signs
        assert cross_episode_dedup_key(lyric_kind, translate_lyrics=False) is None
        assert cross_episode_dedup_key(lyric_style, translate_lyrics=False) is None
        assert cross_episode_dedup_key(lyric_reason, translate_lyrics=False) is None
        assert cross_episode_dedup_key(sign, translate_lyrics=False) == ("sign", "wall maria")

        # Dialogue, ASS layers, plain SRT, blank, and untranslatable cues return None
        assert cross_episode_dedup_key(dialogue) is None
        assert cross_episode_dedup_key(stacked_layer) is None
        assert cross_episode_dedup_key(plain_srt) is None
        assert cross_episode_dedup_key(untranslatable_ass) is None
        assert cross_episode_dedup_key(blank_sign) is None
        assert cross_episode_dedup_key(symbol_lyric) is None
        assert cross_episode_dedup_key(single_letter_sign) is None


# ---------------------------------------------------------------------------
# 2. Lane parity tests: atomic_runner, batch_translator, batch_runner
# ---------------------------------------------------------------------------


def _build_mixed_episode_cues():
    """Episode with untranslatable cues, duplicate signs, stacked layers, repeated lyrics, and dialogue."""
    return [
        _ass_cue("bbbbbbbb", 0, 500, kind="sign", style="Signs"),                         # 0: filler passthrough
        _ass_cue("♪", 500, 900, kind="dialogue", style="Default"),                        # 1: symbol passthrough
        _ass_cue("Good morning.", 1000, 2000, kind="dialogue", style="Default"),          # 2: rep (dialogue 1)
        _ass_cue("Wall Maria", 2100, 2140, kind="sign", style="Signs"),                   # 3: rep (sign)
        _ass_cue("Wall Maria", 2140, 2180, kind="sign", style="Signs"),                   # 4: follower of 3
        _ass_cue("Title Card", 3000, 5000, kind="dialogue", style="Title-Border"),        # 5: rep (stacked layer)
        _ass_cue("Title Card", 3000, 5000, kind="dialogue", style="Title-Fill"),          # 6: follower of 5
        _ass_cue("Fly into the sky", 6000, 8000, kind="lyrics", style="OP-ENG"),          # 7: rep (lyric)
        _ass_cue("Fly into the sky", 14000, 16000, kind="lyrics", style="OP-ENG"),        # 8: follower of 7
        _ass_cue("Good morning.", 20000, 21000, kind="dialogue", style="Default"),        # 9: rep (dialogue 2 - distinct ts)
    ]


@pytest.mark.asyncio
async def test_atomic_runner_whole_episode_dedup_and_fanout(tmp_path, monkeypatch):
    """Live lane (whole-episode mode) sends only representative cues and fans out to followers."""
    from services.translation import atomic_runner
    from utils import storage
    from utils.jobs_manager import jobs

    proj_dir = tmp_path / "projects"
    proj_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)

    cues = _build_mixed_episode_cues()
    proj_meta = {
        "show_name": "DedupAnime",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "settings": {"translate_lyrics": True},
    }
    storage.create_project("DedupAnime", proj_meta)
    storage.save_episode("DedupAnime", "S01E01", deepcopy(cues), {"line_count": len(cues)})

    generate_calls = []

    async def fake_generate(**kwargs):
        generate_calls.append(kwargs)
        return (
            '{"lines": ['
            '{"i": 1, "t": "Καλημέρα."},'
            '{"i": 2, "t": "Τείχος Μαρία"},'
            '{"i": 3, "t": "Κάρτα Τίτλου"},'
            '{"i": 4, "t": "Πέτα στον ουρανό"},'
            '{"i": 5, "t": "Καλημέρα σου."}'
            ']}'
        )

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    cfg = {
        "context_cache_enabled": False,
        "character_profiles_enabled": False,
        "episode_summaries_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "repair_pass_enabled": False,
        "script_guard_enabled": False,
        "glossary_enforce_enabled": False,
        "tm_enabled": False,
        "episode_request_mode": "auto",
        "whole_episode_max_cues": 1200,
    }

    jobs["j_live_dedup"] = MagicMock(cancelled=False, scene_status={}, result={})
    try:
        ok = await atomic_runner._translate_episode_atomic(
            job_id="j_live_dedup",
            project_name="DedupAnime",
            episode_name="S01E01",
            target_lang="Greek",
            global_config=cfg,
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )
    finally:
        jobs.pop("j_live_dedup", None)

    assert ok is True
    assert len(generate_calls) == 1
    prompt = generate_calls[0]["prompt"]
    # Untranslatable cues excluded
    assert "bbbbbbbb" not in prompt
    assert "♪" not in prompt
    # Only 5 representative lines sent (indices 2, 3, 5, 7, 9)
    assert "5| Good morning." in prompt
    assert "6|" not in prompt

    saved = storage.load_episode("DedupAnime", "S01E01")["data"]
    assert len(saved) == len(cues)  # 1:1 row layout preserved
    # Passthrough cues seeded with authored text
    assert saved[0]["translated"] == "bbbbbbbb"
    assert saved[1]["translated"] == "♪"
    # Followers received identical translations
    assert saved[3]["translated"] == saved[4]["translated"] == "Τείχος Μαρία"
    assert saved[5]["translated"] == saved[6]["translated"] == "Κάρτα Τίτλου"
    assert saved[7]["translated"] == saved[8]["translated"] == "Πέτα στον ουρανό"
    # Distinct-timestamp dialogue preserved separately
    assert saved[2]["translated"] == "Καλημέρα."
    assert saved[9]["translated"] == "Καλημέρα σου."
    # Lyrics memory recorded
    updated_meta = storage.load_project_metadata("DedupAnime")
    assert updated_meta.get("song_lyrics_memory")


@pytest.mark.asyncio
async def test_atomic_runner_scene_mode_dedup_and_checkpoint_fanout(tmp_path, monkeypatch):
    """Live lane (scene mode) dispatches only representatives and writes followers into checkpoint."""
    from services.translation import atomic_runner
    from utils import storage
    from utils.jobs_manager import jobs

    proj_dir = tmp_path / "projects"
    proj_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)

    cues = _build_mixed_episode_cues()
    proj_meta = {
        "show_name": "SceneAnime",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "settings": {"translate_lyrics": True},
    }
    storage.create_project("SceneAnime", proj_meta)
    storage.save_episode("SceneAnime", "S01E01", deepcopy(cues), {"line_count": len(cues)})

    generate_calls = []
    checkpoint_snapshots = []
    orig_write_json = atomic_runner.write_json_atomic

    def spy_write_json(path, data, *args, **kwargs):
        if str(path).endswith("checkpoint.json"):
            checkpoint_snapshots.append(deepcopy(data))
        return orig_write_json(path, data, *args, **kwargs)

    async def fake_generate(**kwargs):
        generate_calls.append(kwargs)
        prompt = kwargs["prompt"]
        lines_out = []
        idx = 1
        while f"{idx}| " in prompt:
            lines_out.append(f'{{"i": {idx}, "t": "Μτφ {idx}"}}')
            idx += 1
        return '{"lines": [' + ",".join(lines_out) + ']}'

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr(atomic_runner, "write_json_atomic", spy_write_json)

    cfg = {
        "context_cache_enabled": False,
        "character_profiles_enabled": False,
        "episode_summaries_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "repair_pass_enabled": False,
        "script_guard_enabled": False,
        "glossary_enforce_enabled": False,
        "tm_enabled": False,
        "episode_request_mode": "scenes",
        "macro_chunking": False,
        "max_lines_per_scene": 20,
        "sequential_scenes": True,
    }

    jobs["j_scene_dedup"] = MagicMock(cancelled=False, scene_status={}, result={})
    try:
        ok = await atomic_runner._translate_episode_atomic(
            job_id="j_scene_dedup",
            project_name="SceneAnime",
            episode_name="S01E01",
            target_lang="Greek",
            global_config=cfg,
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )
    finally:
        jobs.pop("j_scene_dedup", None)

    assert ok is True
    numbered_lines = [
        line.split("| ", 1)[1]
        for c in generate_calls
        for line in c["prompt"].splitlines()
        if "| " in line and line.split("| ", 1)[0].strip().isdigit()
    ]
    assert "bbbbbbbb" not in numbered_lines
    assert "♪" not in numbered_lines
    assert numbered_lines.count("Wall Maria") == 1
    assert numbered_lines.count("Title Card") == 1
    assert numbered_lines.count("Fly into the sky") == 1
    assert numbered_lines.count("Good morning.") == 2

    # Checkpoint captured follower indices before completion
    assert checkpoint_snapshots
    last_cp = checkpoint_snapshots[-1]
    assert last_cp["3"]["t"] == last_cp["4"]["t"]
    assert last_cp["5"]["t"] == last_cp["6"]["t"]
    assert last_cp["7"]["t"] == last_cp["8"]["t"]


def test_batch_translator_dedup_fanout_and_zero_gap_flags(tmp_path, monkeypatch):
    """Batch API lane sends only representatives, fans out in _apply_scene, and flags 0 gaps."""
    from services.batch_translator import BatchTranslator
    from utils import storage

    proj_dir = tmp_path / "projects"
    proj_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)

    cues = _build_mixed_episode_cues()
    proj_meta = {
        "show_name": "BatchAnime",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "settings": {"translate_lyrics": True},
    }
    storage.create_project("BatchAnime", proj_meta)
    storage.save_episode("BatchAnime", "S01E01", deepcopy(cues), {"line_count": len(cues)})

    bt = BatchTranslator()
    item = {"id": "q1", "project_name": "BatchAnime", "episode_name": "S01E01", "lang": ""}
    config = {"tm_enabled": False, "episode_request_mode": "auto", "whole_episode_max_cues": 1200}

    plan, reqs = bt._plan_item(item, config)

    assert plan is not None
    assert len(reqs) == 1
    assert reqs[0].index_map == [2, 3, 5, 7, 9]
    assert "bbbbbbbb" not in reqs[0].prompt
    assert "♪" not in reqs[0].prompt

    resp = (
        '{"lines": ['
        '{"i": 1, "t": "Καλημέρα."},'
        '{"i": 2, "t": "Τείχος Μαρία"},'
        '{"i": 3, "t": "Κάρτα Τίτλου"},'
        '{"i": 4, "t": "Πέτα στον ουρανό"},'
        '{"i": 5, "t": "Καλημέρα σου."}'
        ']}'
    )
    bt._apply_scene(plan, reqs[0], resp, project="BatchAnime")
    stats = bt._finalize_item(plan)

    assert stats["ok"] is True
    assert stats["gap_count"] == 0
    assert plan.rows[0]["translated"] == "bbbbbbbb"
    assert plan.rows[1]["translated"] == "♪"
    assert plan.rows[3]["translated"] == plan.rows[4]["translated"] == "Τείχος Μαρία"
    assert plan.rows[5]["translated"] == plan.rows[6]["translated"] == "Κάρτα Τίτλου"
    assert plan.rows[7]["translated"] == plan.rows[8]["translated"] == "Πέτα στον ουρανό"
    assert plan.rows[2]["translated"] == "Καλημέρα."
    assert plan.rows[9]["translated"] == "Καλημέρα σου."
    assert not any(r.get("needs_review") for r in plan.rows)


@pytest.mark.asyncio
async def test_batch_runner_retranslation_dedup_and_fanout(monkeypatch):
    """Retranslation lane sends only representatives and fans out to followers in both modes."""
    from services.translation import batch_runner
    from utils import storage
    from utils.jobs_manager import jobs

    proj_meta = {
        "show_name": "RetransAnime",
        "target_language": "Greek",
        "glossary": {"terms": []},
    }
    cues = _build_mixed_episode_cues()
    saved = {}
    generate_calls = []

    async def fake_generate(**kwargs):
        generate_calls.append(kwargs)
        prompt = kwargs["prompt"]
        lines_out = []
        idx = 1
        while f"{idx}| " in prompt:
            lines_out.append(f'{{"i": {idx}, "t": "Νέα {idx}"}}')
            idx += 1
        return '{"lines": [' + ",".join(lines_out) + ']}'

    monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": deepcopy(cues)})
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode", lambda p, e, d, m=None: saved.__setitem__("data", deepcopy(d)))
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"context_cache_enabled": False, "character_profiles_enabled": False, "whole_episode_max_cues": 1200},
    )
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    jobs["j_retrans_dedup"] = MagicMock(cancelled=False)
    try:
        await batch_runner._process_retranslation_for_comparison(
            "j_retrans_dedup",
            "RetransAnime",
            "S01E01",
            "Greek",
            "gemini-2.5-flash",
            "cmp_dedup",
            apply_in_place=True,
        )
    finally:
        jobs.pop("j_retrans_dedup", None)

    assert len(generate_calls) == 1
    prompt = generate_calls[0]["prompt"]
    assert "bbbbbbbb" not in prompt
    assert "♪" not in prompt
    assert "5| Good morning." in prompt
    assert "6|" not in prompt

    rows = saved["data"]
    assert rows[0]["translated"] == "bbbbbbbb"
    assert rows[1]["translated"] == "♪"
    assert rows[3]["translated"] == rows[4]["translated"] == "Νέα 2"
    assert rows[5]["translated"] == rows[6]["translated"] == "Νέα 3"
    assert rows[7]["translated"] == rows[8]["translated"] == "Νέα 4"
    assert rows[3]["comparisons"]["cmp_dedup"] == rows[4]["comparisons"]["cmp_dedup"] == "Νέα 2"
    assert rows[5]["comparisons"]["cmp_dedup"] == rows[6]["comparisons"]["cmp_dedup"] == "Νέα 3"


# ---------------------------------------------------------------------------
# 3. Heavy-ASS >1200 raw cues staying within whole_episode_max_cues (1200)
# ---------------------------------------------------------------------------


def _build_heavy_ass_episode(n_dialogue: int = 200, n_sign_frames: int = 1200):
    """1400 raw cues, but only 201 unique representatives (well under 1200 cap)."""
    cues = []
    t = 0
    for i in range(n_dialogue):
        cues.append(_ass_cue(f"Spoken line {i + 1}.", t, t + 1000, kind="dialogue", style="Default"))
        t += 1200
    for f in range(n_sign_frames):
        cues.append(_ass_cue("Motion Tracked Sign", t + f * 40, t + (f + 1) * 40, kind="sign", style="Signs"))
    return cues


@pytest.mark.asyncio
async def test_heavy_ass_over_1200_raw_cues_uses_whole_episode_in_all_lanes(tmp_path, monkeypatch):
    """An episode with >1200 raw cues but <=1200 representatives uses whole-episode single-call mode."""
    from services.batch_translator import BatchTranslator
    from services.translation import atomic_runner, batch_runner
    from utils import storage
    from utils.jobs_manager import jobs

    proj_dir = tmp_path / "projects"
    proj_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)

    heavy_cues = _build_heavy_ass_episode(n_dialogue=200, n_sign_frames=1200)
    assert len(heavy_cues) == 1400

    proj_meta = {"show_name": "HeavyASS", "target_language": "Greek", "glossary": {"terms": []}}
    storage.create_project("HeavyASS", proj_meta)
    storage.save_episode("HeavyASS", "S01E01", deepcopy(heavy_cues), {"line_count": len(heavy_cues)})

    # 1. Batch API lane -> 1 single request with 201 representatives
    bt = BatchTranslator()
    plan, reqs = bt._plan_item(
        {"id": "q_heavy", "project_name": "HeavyASS", "episode_name": "S01E01", "lang": ""},
        {"tm_enabled": False, "episode_request_mode": "auto", "whole_episode_max_cues": 1200},
    )
    assert len(reqs) == 1
    assert reqs[0].expected_count == 201
    assert len(plan.followers_by_rep[200]) == 1199

    # 2. Live lane -> 1 single generate() call (whole-episode mode)
    live_calls = []

    async def fake_generate(**kwargs):
        live_calls.append(kwargs)
        items = ",".join(f'{{"i": {k}, "t": "Γραμμή {k}"}}' for k in range(1, 202))
        return '{"lines": [' + items + "]}"

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    live_cfg = {
        "context_cache_enabled": False,
        "character_profiles_enabled": False,
        "episode_summaries_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "repair_pass_enabled": False,
        "script_guard_enabled": False,
        "glossary_enforce_enabled": False,
        "tm_enabled": False,
        "episode_request_mode": "auto",
        "whole_episode_max_cues": 1200,
    }
    jobs["j_heavy_live"] = MagicMock(cancelled=False, scene_status={}, result={})
    try:
        ok = await atomic_runner._translate_episode_atomic(
            job_id="j_heavy_live",
            project_name="HeavyASS",
            episode_name="S01E01",
            target_lang="Greek",
            global_config=live_cfg,
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )
    finally:
        jobs.pop("j_heavy_live", None)

    assert ok is True
    assert len(live_calls) == 1
    saved_live = storage.load_episode("HeavyASS", "S01E01")["data"]
    assert all(row["translated"] == "Γραμμή 201" for row in saved_live[200:])

    # 3. Retranslation lane -> 1 single generate() call (whole-episode mode)
    retrans_calls = []

    async def fake_retrans_generate(**kwargs):
        retrans_calls.append(kwargs)
        items = ",".join(f'{{"i": {k}, "t": "Επανάληψη {k}"}}' for k in range(1, 202))
        return '{"lines": [' + items + "]}"

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_retrans_generate)
    monkeypatch.setattr(storage, "load_global_config", lambda: live_cfg)

    jobs["j_heavy_retrans"] = MagicMock(cancelled=False)
    try:
        await batch_runner._process_retranslation_for_comparison(
            "j_heavy_retrans",
            "HeavyASS",
            "S01E01",
            "Greek",
            "gemini-2.5-flash",
            "cmp_heavy",
            apply_in_place=True,
        )
    finally:
        jobs.pop("j_heavy_retrans", None)

    assert len(retrans_calls) == 1
    saved_retrans = storage.load_episode("HeavyASS", "S01E01")["data"]
    assert all(row["translated"] == "Επανάληψη 201" for row in saved_retrans[200:])


# ---------------------------------------------------------------------------
# 4. ASS Export verification (reconstruct_ass + unify_layer_duplicates)
# ---------------------------------------------------------------------------


def test_ass_export_after_dedup_fanout_has_zero_divergences_and_zero_gaps(tmp_path, monkeypatch):
    """After dedup + fan-out, unify_layer_duplicates rewrites 0 rows and reconstruct_ass exports cleanly."""
    from services.batch_translator import BatchTranslator
    from utils import storage

    ass_content = (
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Sign-Border,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Sign-Fill,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: OP-ENG,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:00.50,0:00:01.00,Default,,0,0,0,,♪\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Sign-Border,,0,0,0,,{\\pos(700,80)}The Curtain Rises\n"
        "Dialogue: 1,0:00:01.00,0:00:03.00,Sign-Fill,,0,0,0,,{\\pos(700,80)}The Curtain Rises\n"
        "Dialogue: 0,0:00:04.00,0:00:06.00,OP-ENG,,0,0,0,,Fly into the sky\n"
        "Dialogue: 0,0:00:10.00,0:00:12.00,OP-ENG,,0,0,0,,Fly into the sky\n"
        "Dialogue: 0,0:00:15.00,0:00:17.00,Default,,0,0,0,,Hello there.\n"
    )
    parsed = ass_parser.parse_ass(ass_content)
    assert len(parsed) == 6

    proj_dir = tmp_path / "projects"
    proj_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)
    storage.create_project("ExportShow", {"show_name": "ExportShow", "target_language": "Greek", "glossary": {"terms": []}})
    storage.save_episode("ExportShow", "S01E01", deepcopy(parsed), {"line_count": len(parsed)})

    bt = BatchTranslator()
    plan, reqs = bt._plan_item(
        {"id": "q_exp", "project_name": "ExportShow", "episode_name": "S01E01", "lang": ""},
        {"tm_enabled": False, "episode_request_mode": "auto", "whole_episode_max_cues": 1200},
    )
    assert len(reqs) == 1
    assert reqs[0].expected_count == 3  # 1 sign (2 layers), 1 lyric (2 occurrences), 1 dialogue; ♪ skipped

    resp = (
        '{"lines": ['
        '{"i": 1, "t": "Η αυλαία ανοίγει"},'
        '{"i": 2, "t": "Πέτα στον ουρανό"},'
        '{"i": 3, "t": "Γεια σου."}'
        ']}'
    )
    bt._apply_scene(plan, reqs[0], resp, project="ExportShow")
    stats = bt._finalize_item(plan)

    assert stats["ok"] is True
    assert stats["gap_count"] == 0
    assert stats["review_count"] == 0

    # Because layers already share one translation before export, unify_layer_duplicates rewrites 0 rows
    assert ass_parser.unify_layer_duplicates(plan.rows, lang_code="el") == 0

    exported = ass_parser.reconstruct_ass(plan.rows, original_content=ass_content, target_lang_code="el")
    assert "♪" in exported
    assert exported.count("Η αυλαία ανοίγει") == 2
    assert exported.count("Πέτα στον ουρανό") == 2
    assert exported.count("Γεια σου.") == 1


# ---------------------------------------------------------------------------
# 5. translate_lyrics=False enforcement across cue_dedup and all runners
# ---------------------------------------------------------------------------


class TestTranslateLyricsEnforcement:

    def test_resolve_translate_lyrics_fallback_order(self):
        assert resolve_translate_lyrics(None) is True
        assert resolve_translate_lyrics({}) is True
        assert resolve_translate_lyrics({"translate_lyrics": False}) is False
        assert resolve_translate_lyrics({"translate_lyrics": True}) is True
        assert resolve_translate_lyrics({"settings": {"translate_lyrics": False}, "translate_lyrics": True}) is False
        assert resolve_translate_lyrics({"settings": {"translate_lyrics": True}, "translate_lyrics": False}) is True
        assert resolve_translate_lyrics({"settings": None, "translate_lyrics": False}) is False
        assert resolve_translate_lyrics({"settings": {"translate_lyrics": None}, "translate_lyrics": False}) is False

    def test_cue_dedup_routes_song_cues_to_passthrough_when_disabled(self):
        cues = [
            _ass_cue("Hello there.", 1000, 2000, kind="dialogue", style="Default"),          # 0: dialogue
            _ass_cue("Fly into the sky", 3000, 5000, kind="lyrics", style="Default"),        # 1: kind=lyrics
            _ass_cue("Shine so bright", 5100, 7000, kind="dialogue", style="OP-ENG"),        # 2: style=OP-ENG
            _ass_cue("Hold on tight", 7100, 9000, kind="dialogue", style="Default", reason="lyrics"),  # 3: reason=lyrics
            _ass_cue("Shine so bright", 40000, 42000, kind="dialogue", style="OP-ENG"),      # 4: duplicate OP-ENG
            _ass_cue("   ", 43000, 44000, kind="lyrics", style="OP-ENG"),                    # 5: blank song cue
            _ass_cue("Wall Maria", 45000, 46000, kind="sign", style="Signs"),                # 6: sign
        ]

        # Disabled: all non-blank song cues go to passthrough_indices, none to reps/followers
        plan_off = plan_episode_cues(cues, translate_lyrics=False)
        assert plan_off.representatives == [0, 6]
        assert plan_off.followers_by_rep == {}
        assert plan_off.passthrough_indices == [1, 2, 3, 4]
        assert plan_off.blank_indices == [5]

        for idx in (1, 2, 3, 4):
            assert is_passthrough_cue(cues[idx], translate_lyrics=False) is True
            assert is_translatable_cue(cues[idx], translate_lyrics=False) is False
            assert is_passthrough_cue(cues[idx], translate_lyrics=True) is False
            assert is_translatable_cue(cues[idx], translate_lyrics=True) is True
        assert is_passthrough_cue(cues[5], translate_lyrics=False) is False
        assert is_translatable_cue(cues[5], translate_lyrics=False) is False
        assert is_translatable_cue(cues[0], translate_lyrics=False) is True
        assert is_translatable_cue(cues[6], translate_lyrics=False) is True

        # Enabled (default): song cues remain translatable and deduplicated
        plan_on = plan_episode_cues(cues, translate_lyrics=True)
        assert plan_on.representatives == [0, 1, 2, 3, 6]
        assert plan_on.followers_by_rep == {2: [4]}
        assert plan_on.passthrough_indices == []
        assert plan_on.blank_indices == [5]

    @pytest.mark.asyncio
    async def test_atomic_runner_skips_song_cues_when_translate_lyrics_disabled(self, tmp_path, monkeypatch):
        from services.translation import atomic_runner
        from utils import storage
        from utils.jobs_manager import jobs

        proj_dir = tmp_path / "projects"
        proj_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)

        cues = _build_mixed_episode_cues()
        proj_meta = {
            "show_name": "NoLyricsLive",
            "target_language": "Greek",
            "glossary": {"terms": []},
            "settings": {"translate_lyrics": False},
        }
        storage.create_project("NoLyricsLive", proj_meta)
        storage.save_episode("NoLyricsLive", "S01E01", deepcopy(cues), {"line_count": len(cues)})

        generate_calls = []

        async def fake_generate(**kwargs):
            generate_calls.append(kwargs)
            return (
                '{"lines": ['
                '{"i": 1, "t": "Καλημέρα."},'
                '{"i": 2, "t": "Τείχος Μαρία"},'
                '{"i": 3, "t": "Κάρτα Τίτλου"},'
                '{"i": 4, "t": "Καλημέρα σου."}'
                ']}'
            )

        monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

        cfg = {
            "context_cache_enabled": False,
            "character_profiles_enabled": False,
            "episode_summaries_enabled": False,
            "intra_episode_reconcile_enabled": False,
            "repair_pass_enabled": False,
            "script_guard_enabled": False,
            "glossary_enforce_enabled": False,
            "tm_enabled": False,
            "episode_request_mode": "auto",
            "whole_episode_max_cues": 1200,
        }

        jobs["j_live_nolyrics"] = MagicMock(cancelled=False, scene_status={}, result={})
        try:
            ok = await atomic_runner._translate_episode_atomic(
                job_id="j_live_nolyrics",
                project_name="NoLyricsLive",
                episode_name="S01E01",
                target_lang="Greek",
                global_config=cfg,
                model_name="gemini-2.5-flash",
                disable_tm=True,
            )
        finally:
            jobs.pop("j_live_nolyrics", None)

        assert ok is True
        assert len(generate_calls) == 1
        prompt = generate_calls[0]["prompt"]
        assert "Fly into the sky" not in prompt
        assert "4| Good morning." in prompt
        assert "5|" not in prompt

        saved = storage.load_episode("NoLyricsLive", "S01E01")["data"]
        assert saved[7]["translated"] == "Fly into the sky"
        assert saved[8]["translated"] == "Fly into the sky"
        assert saved[7]["translations"]["el"] == "Fly into the sky"
        assert saved[8]["translations"]["el"] == "Fly into the sky"
        # Persisted _ass.translatable must NOT be mutated
        assert saved[7]["_ass"]["translatable"] is True
        assert saved[8]["_ass"]["translatable"] is True
        # Passthrough lyrics must NOT pollute song_lyrics_memory
        updated_meta = storage.load_project_metadata("NoLyricsLive")
        assert not updated_meta.get("song_lyrics_memory")

    def test_batch_translator_skips_song_cues_when_translate_lyrics_disabled(self, tmp_path, monkeypatch):
        from services.batch_translator import BatchTranslator
        from utils import storage

        proj_dir = tmp_path / "projects"
        proj_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)

        cues = _build_mixed_episode_cues()
        proj_meta = {
            "show_name": "NoLyricsBatch",
            "target_language": "Greek",
            "glossary": {"terms": []},
            "settings": {"translate_lyrics": False},
        }
        storage.create_project("NoLyricsBatch", proj_meta)
        storage.save_episode("NoLyricsBatch", "S01E01", deepcopy(cues), {"line_count": len(cues)})

        bt = BatchTranslator()
        item = {"id": "q_nolyrics", "project_name": "NoLyricsBatch", "episode_name": "S01E01", "lang": ""}
        config = {"tm_enabled": False, "episode_request_mode": "auto", "whole_episode_max_cues": 1200}

        plan, reqs = bt._plan_item(item, config)
        assert plan is not None
        assert len(reqs) == 1
        assert reqs[0].index_map == [2, 3, 5, 9]
        assert "Fly into the sky" not in reqs[0].prompt

        resp = (
            '{"lines": ['
            '{"i": 1, "t": "Καλημέρα."},'
            '{"i": 2, "t": "Τείχος Μαρία"},'
            '{"i": 3, "t": "Κάρτα Τίτλου"},'
            '{"i": 4, "t": "Καλημέρα σου."}'
            ']}'
        )
        bt._apply_scene(plan, reqs[0], resp, project="NoLyricsBatch")
        stats = bt._finalize_item(plan)
        bt._write_target(plan, stats=stats)

        assert stats["ok"] is True
        assert stats["gap_count"] == 0
        assert plan.rows[7]["translated"] == "Fly into the sky"
        assert plan.rows[8]["translated"] == "Fly into the sky"
        assert plan.rows[7]["_ass"]["translatable"] is True
        assert not (storage.load_project_metadata("NoLyricsBatch") or {}).get("song_lyrics_memory")

    @pytest.mark.asyncio
    async def test_batch_runner_comparison_skips_song_cues_when_disabled(self, monkeypatch):
        from services.translation import batch_runner
        from utils import storage
        from utils.jobs_manager import jobs

        proj_meta = {
            "show_name": "NoLyricsCmp",
            "target_language": "Greek",
            "glossary": {"terms": []},
            "settings": {"translate_lyrics": False},
        }
        cues = _build_mixed_episode_cues()
        saved = {}
        generate_calls = []

        async def fake_generate(**kwargs):
            generate_calls.append(kwargs)
            prompt = kwargs["prompt"]
            lines_out = []
            idx = 1
            while f"{idx}| " in prompt:
                lines_out.append(f'{{"i": {idx}, "t": "Νέα {idx}"}}')
                idx += 1
            return '{"lines": [' + ",".join(lines_out) + ']}'

        monkeypatch.setattr(storage, "load_project_metadata", lambda p: proj_meta)
        monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: proj_meta)
        monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": deepcopy(cues)})
        monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
        monkeypatch.setattr(storage, "save_episode", lambda p, e, d, m=None: saved.__setitem__("data", deepcopy(d)))
        monkeypatch.setattr(
            storage,
            "load_global_config",
            lambda: {"context_cache_enabled": False, "character_profiles_enabled": False, "whole_episode_max_cues": 1200},
        )
        monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

        jobs["j_cmp_nolyrics"] = MagicMock(cancelled=False)
        try:
            await batch_runner._process_retranslation_for_comparison(
                "j_cmp_nolyrics",
                "NoLyricsCmp",
                "S01E01",
                "Greek",
                "gemini-2.5-flash",
                "cmp_nolyrics",
                apply_in_place=True,
            )
        finally:
            jobs.pop("j_cmp_nolyrics", None)

        assert len(generate_calls) == 1
        prompt = generate_calls[0]["prompt"]
        assert "Fly into the sky" not in prompt
        assert "4| Good morning." in prompt
        assert "5|" not in prompt

        rows = saved["data"]
        assert rows[7]["translated"] == "Fly into the sky"
        assert rows[8]["translated"] == "Fly into the sky"
        assert "comparisons" not in rows[7]
        assert "comparisons" not in rows[8]

    @pytest.mark.asyncio
    async def test_batch_runner_targeted_retranslation_skips_song_cues_when_disabled(self, tmp_path, monkeypatch):
        from services.translation import batch_runner
        from utils import storage
        from utils.jobs_manager import create_job, jobs

        proj_dir = tmp_path / "projects"
        proj_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)
        monkeypatch.setattr(
            "services.translation.export_formatter.auto_export_translated_subtitle",
            lambda *a, **k: None,
        )

        proj_meta = {
            "show_name": "NoLyricsTargeted",
            "target_language": "Greek",
            "glossary": {"terms": [{"source": "Titan", "target": "Τιτάνας"}]},
            "settings": {"translate_lyrics": False},
        }
        storage.create_project("NoLyricsTargeted", proj_meta)

        # Scene 1: term only appears in OP-ENG song cue -> should NOT be scanned as affected
        ep1_cues = [
            _ass_cue("Titan rises in the sky", 1000, 3000, kind="lyrics", style="OP-ENG"),
            _ass_cue("Good morning.", 4000, 5000, kind="dialogue", style="Default"),
        ]
        ep1_cues[0]["translated"] = "Titan rises in the sky"
        ep1_cues[1]["translated"] = "Καλημέρα."
        storage.save_episode("NoLyricsTargeted", "S01E01", ep1_cues, {"translated": True})

        # Scene 2: term appears in dialogue AND scene also has an OP-ENG song cue
        ep2_cues = [
            _ass_cue("A Titan is coming!", 1000, 2000, kind="dialogue", style="Default"),
            _ass_cue("Fly into the sky", 2200, 3000, kind="lyrics", style="OP-ENG"),
        ]
        ep2_cues[0]["translated"] = "Έρχεται ένας γίγαντας!"
        ep2_cues[1]["translated"] = "Fly into the sky"
        storage.save_episode("NoLyricsTargeted", "S01E02", ep2_cues, {"translated": True})

        generate_calls = []

        async def fake_generate(**kwargs):
            generate_calls.append(kwargs)
            return '{"lines": [{"i": 1, "t": "Έρχεται ένας Τιτάνας!"}]}'

        monkeypatch.setattr(
            storage,
            "load_global_config",
            lambda: {"context_cache_enabled": False, "character_profiles_enabled": False, "tm_enabled": False},
        )
        monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

        job_id = create_job("targeted_retranslation", project_name="NoLyricsTargeted")
        try:
            await batch_runner._process_targeted_retranslation(
                job_id, "NoLyricsTargeted", ["Titan"], "gemini-2.5-flash"
            )
            assert jobs[job_id].status == "completed"
            assert jobs[job_id].result["episodes_affected"] == ["S01E02"]
        finally:
            jobs.pop(job_id, None)

        assert len(generate_calls) == 1
        assert "Fly into the sky" not in generate_calls[0]["prompt"]
        assert "Titan rises in the sky" not in generate_calls[0]["prompt"]

        saved_ep2 = storage.load_episode("NoLyricsTargeted", "S01E02")["data"]
        assert saved_ep2[0]["translated"] == "Έρχεται ένας Τιτάνας!"
        assert saved_ep2[1]["translated"] == "Fly into the sky"

    @pytest.mark.asyncio
    async def test_line_recovery_skips_song_cues_when_translate_lyrics_disabled(self, tmp_path, monkeypatch):
        from services.translation import line_recovery
        from utils import storage
        from utils.jobs_manager import create_job, jobs

        proj_dir = tmp_path / "projects"
        proj_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)
        monkeypatch.setattr(line_recovery, "auto_export_translated_subtitle", lambda *a, **k: None)

        proj_meta = {
            "show_name": "NoLyricsRecover",
            "target_language": "Greek",
            "settings": {"translate_lyrics": False},
        }
        storage.create_project("NoLyricsRecover", proj_meta)

        cues = [
            _ass_cue("Hello.", 1000, 2000, kind="dialogue", style="Default"),
            _ass_cue("Fly into the sky", 3000, 5000, kind="lyrics", style="OP-ENG"),  # missing, disabled
            _ass_cue("Wait for me!", 6000, 7000, kind="dialogue", style="Default"),  # missing, translatable
        ]
        cues[0]["translated"] = "Γεια."
        cues[0]["translations"]["el"] = "Γεια."
        storage.save_episode("NoLyricsRecover", "S01E01", deepcopy(cues), {"translated": True})

        generate_calls = []

        async def fake_generate(**kwargs):
            generate_calls.append(kwargs)
            return '{"lines": [{"i": 1, "t": "Περίμενέ με!"}]}'

        monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

        job_id = create_job("translate_missing", project_name="NoLyricsRecover")
        try:
            await line_recovery.translate_project_missing_lines(job_id, "NoLyricsRecover")
            assert jobs[job_id].status == "completed"
        finally:
            jobs.pop(job_id, None)

        assert len(generate_calls) == 1
        prompt = generate_calls[0]["prompt"]
        assert "[TARGET 1] EN: Wait for me!" in prompt
        assert "[TARGET 2]" not in prompt
        # Song cue appears only as context (authored text), never as a [TARGET]
        assert "[TARGET" not in [ln for ln in prompt.splitlines() if "Fly into the sky" in ln]

        saved = storage.load_episode("NoLyricsRecover", "S01E01")["data"]
        assert saved[2]["translated"] == "Περίμενέ με!"
        assert saved[1]["translated"] == ""

        # Direct call to _translate_missing_lines_with_context with only song cues dispatches 0 LLM calls
        direct_calls = []

        async def fail_if_called(**kwargs):
            direct_calls.append(kwargs)
            raise AssertionError("LLM should not be called for disabled song cues")

        monkeypatch.setattr("adk_agents.llm_factory.generate", fail_if_called)
        recovered = await line_recovery._translate_missing_lines_with_context(
            project_name="NoLyricsRecover",
            episode_name="S01E01",
            line_indices=[1],
            parsed_srt=cues,
            translated_map={0: "Γεια."},
            target_lang_name="Greek",
            target_lang_code="el",
            model_name="gemini-2.5-flash",
            rate_limiter=MagicMock(),
        )
        assert recovered == {}
        assert direct_calls == []

    @pytest.mark.asyncio
    async def test_toggle_translate_lyrics_without_reimport(self, tmp_path, monkeypatch):
        """An episode parsed with default parse_subtitle respects translate_lyrics=False
        and translates lyrics again immediately when toggled back to True."""
        from services.translation import atomic_runner, batch_runner
        from utils import storage, subtitle_io
        from utils.jobs_manager import jobs

        ass_content = (
            "[Script Info]\nScriptType: v4.00+\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
            "Style: OP-ENG,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,8,10,10,10,1\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:04.00,0:00:06.00,OP-ENG,,0,0,0,,Fly into the sky\n"
            "Dialogue: 0,0:00:10.00,0:00:12.00,OP-ENG,,0,0,0,,Fly into the sky\n"
            "Dialogue: 0,0:00:15.00,0:00:17.00,Default,,0,0,0,,Hello there.\n"
        )
        parsed = subtitle_io.parse_subtitle(ass_content, "episode.ass")
        assert len(parsed) == 3
        assert parsed[0]["_ass"]["translatable"] is True
        assert parsed[1]["_ass"]["translatable"] is True

        proj_dir = tmp_path / "projects"
        proj_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)

        proj_meta = {
            "show_name": "ToggleShow",
            "target_language": "Greek",
            "glossary": {"terms": []},
            "settings": {"translate_lyrics": False},
        }
        storage.create_project("ToggleShow", proj_meta)
        storage.save_episode("ToggleShow", "S01E01", deepcopy(parsed), {"line_count": len(parsed)})

        cfg = {
            "context_cache_enabled": False,
            "character_profiles_enabled": False,
            "episode_summaries_enabled": False,
            "intra_episode_reconcile_enabled": False,
            "repair_pass_enabled": False,
            "script_guard_enabled": False,
            "glossary_enforce_enabled": False,
            "tm_enabled": False,
            "episode_request_mode": "auto",
            "whole_episode_max_cues": 1200,
        }

        # Run 1: translate_lyrics=False -> only dialogue sent, lyrics pass through
        run1_calls = []

        async def fake_generate_run1(**kwargs):
            run1_calls.append(kwargs)
            return '{"lines": [{"i": 1, "t": "Γεια σου."}]}'

        monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate_run1)

        jobs["j_toggle_off"] = MagicMock(cancelled=False, scene_status={}, result={})
        try:
            ok = await atomic_runner._translate_episode_atomic(
                job_id="j_toggle_off",
                project_name="ToggleShow",
                episode_name="S01E01",
                target_lang="Greek",
                global_config=cfg,
                model_name="gemini-2.5-flash",
                disable_tm=True,
            )
        finally:
            jobs.pop("j_toggle_off", None)

        assert ok is True
        assert len(run1_calls) == 1
        assert "Fly into the sky" not in run1_calls[0]["prompt"]
        saved_off = storage.load_episode("ToggleShow", "S01E01")["data"]
        assert saved_off[0]["translated"] == "Fly into the sky"
        assert saved_off[1]["translated"] == "Fly into the sky"
        assert saved_off[2]["translated"] == "Γεια σου."
        assert saved_off[0]["_ass"]["translatable"] is True
        assert saved_off[1]["_ass"]["translatable"] is True

        # Toggle translate_lyrics back to True in project settings without re-importing
        meta_on = storage.load_project_metadata("ToggleShow")
        meta_on["settings"]["translate_lyrics"] = True
        storage.save_project_metadata("ToggleShow", meta_on)

        # Run 2: retranslation immediately translates the OP-ENG lyrics again
        run2_calls = []

        async def fake_generate_run2(**kwargs):
            run2_calls.append(kwargs)
            return '{"lines": [{"i": 1, "t": "Πέτα στον ουρανό"}, {"i": 2, "t": "Γεια σου ξανά."}]}'

        monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate_run2)
        monkeypatch.setattr(storage, "load_global_config", lambda: cfg)

        jobs["j_toggle_on"] = MagicMock(cancelled=False)
        try:
            await batch_runner._process_retranslation_for_comparison(
                "j_toggle_on",
                "ToggleShow",
                "S01E01",
                "Greek",
                "gemini-2.5-flash",
                "cmp_toggle_on",
                apply_in_place=True,
            )
        finally:
            jobs.pop("j_toggle_on", None)

        assert len(run2_calls) == 1
        assert "Fly into the sky" in run2_calls[0]["prompt"]
        saved_on = storage.load_episode("ToggleShow", "S01E01")["data"]
        assert saved_on[0]["translated"] == "Πέτα στον ουρανό"
        assert saved_on[1]["translated"] == "Πέτα στον ουρανό"
        assert saved_on[2]["translated"] == "Γεια σου ξανά."



def test_untranslated_lyrics_are_not_sent_to_repair_or_review():
    """With translate_lyrics off, songs keep their source text: QC must not have them translated after all."""
    from utils.qc_funnel import validate_lines
    from utils.review_pipeline import select_lines_for_review

    text = "We are singing through the night again!"
    rows = [
        {"original": text, "translated": text, "translations": {"el": text}, "_ass": {"translatable": True, "kind": "lyrics"}},
        {"original": text, "translated": text, "translations": {"el": text}, "_ass": {"translatable": True, "kind": "dialogue"}},
    ]
    assert [t["index"] for t in validate_lines(rows, "el", primary_code="el", translate_lyrics=False)] == [1]
    assert [t["index"] for t in validate_lines(rows, "el", primary_code="el")] == [0, 1]
    picked = select_lines_for_review(rows, {}, max_review_pct=1.0, target_lang_code="el", primary_code="el",
                                     translate_lyrics=False)
    assert picked == [1]


# ---------------------------------------------------------------------------
# 6. Post-translation QC fan-out to deduplicated followers
# ---------------------------------------------------------------------------


def _build_stacked_sign_and_lyrics_cues():
    """Episode with stacked Sign-Shadow / Sign-Fill layers, repeated lyrics, and dialogue."""
    return [
        _ass_cue("The Curtain Rises", 1000, 3000, kind="sign", style="Sign-Shadow"),   # 0: rep (sign)
        _ass_cue("The Curtain Rises", 1000, 3000, kind="sign", style="Sign-Fill"),     # 1: follower of 0
        _ass_cue("Fly into the sky", 4000, 6000, kind="lyrics", style="OP-ENG"),       # 2: rep (lyric)
        _ass_cue("Fly into the sky", 12000, 14000, kind="lyrics", style="OP-ENG"),     # 3: follower of 2
        _ass_cue("Good morning.", 15000, 17000, kind="dialogue", style="Default"),     # 4: singleton dialogue
    ]


@pytest.mark.asyncio
async def test_atomic_runner_repair_pass_filters_followers_and_fans_out(tmp_path, monkeypatch):
    """Stage 1b+2 filters followers out of tickets and fans out repaired reps to followers."""
    from services.translation import atomic_runner
    from utils import qc_funnel, storage
    from utils.jobs_manager import jobs

    proj_dir = tmp_path / "projects"
    proj_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)

    cues = _build_stacked_sign_and_lyrics_cues()
    proj_meta = {
        "show_name": "RepairDedupShow",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "settings": {"translate_lyrics": True},
    }
    storage.create_project("RepairDedupShow", proj_meta)
    storage.save_episode("RepairDedupShow", "S01E01", deepcopy(cues), {"line_count": len(cues)})

    async def fake_generate(**kwargs):
        return (
            '{"lines": ['
            '{"i": 1, "t": "Παλιά αυλαία"},'
            '{"i": 2, "t": "Παλιός ουρανός"},'
            '{"i": 3, "t": "Καλημέρα."}'
            ']}'
        )

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    # Return tickets for both representatives (0, 2) and their followers (1, 3)
    monkeypatch.setattr(
        qc_funnel,
        "validate_lines",
        lambda *args, **kwargs: [
            {"index": 0, "issues": ["glossary"]},
            {"index": 1, "issues": ["glossary"]},
            {"index": 2, "issues": ["glossary"]},
            {"index": 3, "issues": ["glossary"]},
        ],
    )

    seen_ticket_indices = []

    async def fake_run_repair_pass(parsed_srt, tickets, target_lang_code, *args, **kwargs):
        seen_ticket_indices.append([t["index"] for t in tickets])
        parsed_srt[0]["translations"][target_lang_code] = "Η αυλαία ανοίγει"
        parsed_srt[0]["translated"] = "Η αυλαία ανοίγει"
        parsed_srt[2]["translations"][target_lang_code] = "Πέτα στον ουρανό"
        parsed_srt[2]["translated"] = "Πέτα στον ουρανό"
        return 2

    monkeypatch.setattr(qc_funnel, "run_repair_pass", fake_run_repair_pass)

    cfg = {
        "context_cache_enabled": False,
        "character_profiles_enabled": False,
        "episode_summaries_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "repair_pass_enabled": True,
        "script_guard_enabled": False,
        "glossary_enforce_enabled": False,
        "tm_enabled": False,
        "episode_request_mode": "auto",
        "whole_episode_max_cues": 1200,
    }

    jobs["j_repair_fanout"] = MagicMock(cancelled=False, scene_status={}, result={})
    try:
        ok = await atomic_runner._translate_episode_atomic(
            job_id="j_repair_fanout",
            project_name="RepairDedupShow",
            episode_name="S01E01",
            target_lang="Greek",
            global_config=cfg,
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )
    finally:
        jobs.pop("j_repair_fanout", None)

    assert ok is True
    assert seen_ticket_indices == [[0, 2]]
    saved = storage.load_episode("RepairDedupShow", "S01E01")["data"]
    assert saved[0]["translated"] == saved[1]["translated"] == "Η αυλαία ανοίγει"
    assert saved[0]["translations"]["el"] == saved[1]["translations"]["el"] == "Η αυλαία ανοίγει"
    assert saved[2]["translated"] == saved[3]["translated"] == "Πέτα στον ουρανό"
    assert saved[2]["translations"]["el"] == saved[3]["translations"]["el"] == "Πέτα στον ουρανό"
    assert ass_parser.unify_layer_duplicates(saved, lang_code="el") == 0


@pytest.mark.asyncio
async def test_atomic_runner_repair_failover_non_primary_and_empty_guard(tmp_path, monkeypatch):
    """Repair failover retry fans out for non-primary target without overwriting primary or blanking followers."""
    from services.translation import atomic_runner
    from utils import qc_funnel, storage
    from utils.jobs_manager import jobs
    from utils.rate_limiter import DailyLimitExhausted

    proj_dir = tmp_path / "projects"
    proj_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)

    cues = _build_stacked_sign_and_lyrics_cues()
    # Pre-populate primary Greek translations so we can verify secondary French doesn't overwrite them
    for cue, greek_text in zip(
        cues,
        ["Ελληνική αυλαία", "Ελληνική αυλαία", "Ελληνικός ουρανός", "Ελληνικός ουρανός", "Καλημέρα."],
    ):
        cue["translated"] = greek_text
        cue["translations"] = {"el": greek_text}

    proj_meta = {
        "show_name": "RepairFailoverShow",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "settings": {"translate_lyrics": True},
    }
    storage.create_project("RepairFailoverShow", proj_meta)
    storage.save_episode("RepairFailoverShow", "S01E01", deepcopy(cues), {"line_count": len(cues)})

    class _DummyLimiter:
        def __init__(self, name):
            self.name = name
            self.exhausted = False

        def trigger_daily_limit(self):
            self.exhausted = True

        def is_daily_limit_exhausted(self):
            return self.exhausted

        def maybe_reset_daily(self):
            return False

    limiters = {
        "gemini-2.5-flash": _DummyLimiter("primary"),
        "gemini-2.5-flash-lite": _DummyLimiter("fallback"),
    }

    class _DummyRegistry:
        def get_limiter(self, model_name):
            return limiters.setdefault(model_name, _DummyLimiter(model_name))

    monkeypatch.setattr(atomic_runner, "per_model_rate_limiter", _DummyRegistry())
    monkeypatch.setattr(
        "utils.model_resolver.resolve_model",
        lambda role, meta=None, check_exhaustion=True, daily_limit_policy="fail": (
            "gemini-2.5-flash-lite"
            if (check_exhaustion and limiters["gemini-2.5-flash"].is_daily_limit_exhausted())
            else "gemini-2.5-flash"
        ),
    )

    async def fake_generate(**kwargs):
        return (
            '{"lines": ['
            '{"i": 1, "t": "Ancien rideau"},'
            '{"i": 2, "t": "Vole dans le ciel"},'
            '{"i": 3, "t": "Bonjour."}'
            ']}'
        )

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr(
        qc_funnel,
        "validate_lines",
        lambda *args, **kwargs: [
            {"index": 0, "issues": ["glossary"]},
            {"index": 2, "issues": ["glossary"]},
        ],
    )

    repair_calls = []

    async def fake_run_repair_pass(parsed_srt, tickets, target_lang_code, *args, **kwargs):
        repair_calls.append(args[2])  # model_name
        if len(repair_calls) == 1:
            raise DailyLimitExhausted(10, 10)
        # Rep 0 succeeds in secondary language; rep 2 becomes empty (must NOT blank follower 3)
        parsed_srt[0]["translations"][target_lang_code] = "Le rideau se lève"
        parsed_srt[2]["translations"][target_lang_code] = ""
        return 1

    monkeypatch.setattr(qc_funnel, "run_repair_pass", fake_run_repair_pass)

    cfg = {
        "context_cache_enabled": False,
        "character_profiles_enabled": False,
        "episode_summaries_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "repair_pass_enabled": True,
        "script_guard_enabled": False,
        "glossary_enforce_enabled": False,
        "tm_enabled": False,
        "daily_limit_policy": "auto_fallback",
        "episode_request_mode": "auto",
        "whole_episode_max_cues": 1200,
    }

    jobs["j_repair_failover"] = MagicMock(cancelled=False, scene_status={}, result={})
    try:
        ok = await atomic_runner._translate_episode_atomic(
            job_id="j_repair_failover",
            project_name="RepairFailoverShow",
            episode_name="S01E01",
            target_lang="French",
            global_config=cfg,
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )
    finally:
        jobs.pop("j_repair_failover", None)

    assert ok is True
    assert len(repair_calls) == 2
    saved = storage.load_episode("RepairFailoverShow", "S01E01")["data"]
    # Secondary French fanned out to follower 1 without clobbering primary Greek
    assert saved[0]["translations"]["fr"] == saved[1]["translations"]["fr"] == "Le rideau se lève"
    assert saved[0]["translated"] == "Ελληνική αυλαία"
    assert saved[1]["translated"] == "Ελληνική αυλαία"
    # Empty rep 2 did NOT blank out follower 3
    assert saved[3]["translations"]["fr"] == "Vole dans le ciel"
    assert saved[3]["translated"] == "Ελληνικός ουρανός"


@pytest.mark.asyncio
async def test_atomic_runner_reconcile_fans_out_and_uses_failover_rate_limiter(tmp_path, monkeypatch):
    """Intra-episode reconciliation fans out to followers and uses failover_state['rate_limiter']."""
    from services.translation import atomic_runner
    from utils import consistency, storage
    from utils.jobs_manager import jobs
    from utils.rate_limiter import DailyLimitExhausted

    proj_dir = tmp_path / "projects"
    proj_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)

    cues = _build_stacked_sign_and_lyrics_cues()
    proj_meta = {
        "show_name": "ReconcileDedupShow",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "settings": {"translate_lyrics": True},
    }
    storage.create_project("ReconcileDedupShow", proj_meta)
    storage.save_episode("ReconcileDedupShow", "S01E01", deepcopy(cues), {"line_count": len(cues)})

    class _DummyLimiter:
        def __init__(self, name):
            self.name = name
            self.exhausted = False

        def trigger_daily_limit(self):
            self.exhausted = True

        def is_daily_limit_exhausted(self):
            return self.exhausted

        def maybe_reset_daily(self):
            return False

    primary_limiter = _DummyLimiter("primary")
    fallback_limiter = _DummyLimiter("fallback")
    limiters = {
        "gemini-2.5-flash": primary_limiter,
        "gemini-2.5-flash-lite": fallback_limiter,
    }

    class _DummyRegistry:
        def get_limiter(self, model_name):
            return limiters.setdefault(model_name, _DummyLimiter(model_name))

    monkeypatch.setattr(atomic_runner, "per_model_rate_limiter", _DummyRegistry())
    monkeypatch.setattr(
        "utils.model_resolver.resolve_model",
        lambda role, meta=None, check_exhaustion=True, daily_limit_policy="fail": (
            "gemini-2.5-flash-lite"
            if (check_exhaustion and primary_limiter.is_daily_limit_exhausted())
            else "gemini-2.5-flash"
        ),
    )

    gen_attempts = 0

    async def fake_generate(**kwargs):
        nonlocal gen_attempts
        gen_attempts += 1
        if gen_attempts == 1:
            raise DailyLimitExhausted(10, 10)
        return (
            '{"lines": ['
            '{"i": 1, "t": "Παλιά αυλαία"},'
            '{"i": 2, "t": "Παλιός ουρανός"},'
            '{"i": 3, "t": "Καλημέρα."}'
            ']}'
        )

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr(consistency, "_select_ledger_candidates", lambda **kwargs: ["Curtain"])

    async def fake_build_ledger(**kwargs):
        return [
            {
                "term": "Curtain",
                "canonical": "Αυλαία",
                "minority_lines": [{"index": 0}, {"index": 2}],
            }
        ]

    monkeypatch.setattr(consistency, "build_intra_episode_ledger", fake_build_ledger)

    captured_limiters = []

    async def fake_retranslate_minority_lines(
        *,
        parsed_srt,
        target_lang_code,
        rate_limiter,
        **kwargs,
    ):
        captured_limiters.append(rate_limiter)
        parsed_srt[0]["translations"][target_lang_code] = "Η Αυλαία σηκώνεται"
        parsed_srt[0]["translated"] = "Η Αυλαία σηκώνεται"
        parsed_srt[2]["translations"][target_lang_code] = "Πέτα ψηλά στον ουρανό"
        parsed_srt[2]["translated"] = "Πέτα ψηλά στον ουρανό"
        return 2

    monkeypatch.setattr(atomic_runner, "_retranslate_minority_lines", fake_retranslate_minority_lines)

    cfg = {
        "context_cache_enabled": False,
        "character_profiles_enabled": False,
        "episode_summaries_enabled": False,
        "intra_episode_reconcile_enabled": True,
        "intra_episode_reconcile_strict": True,
        "repair_pass_enabled": False,
        "script_guard_enabled": False,
        "glossary_enforce_enabled": False,
        "tm_enabled": False,
        "daily_limit_policy": "auto_fallback",
        "episode_request_mode": "auto",
        "whole_episode_max_cues": 1200,
    }

    jobs["j_reconcile_fanout"] = MagicMock(cancelled=False, scene_status={}, result={})
    try:
        ok = await atomic_runner._translate_episode_atomic(
            job_id="j_reconcile_fanout",
            project_name="ReconcileDedupShow",
            episode_name="S01E01",
            target_lang="Greek",
            global_config=cfg,
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )
    finally:
        jobs.pop("j_reconcile_fanout", None)

    assert ok is True
    assert captured_limiters == [fallback_limiter]
    assert captured_limiters[0] is not primary_limiter
    saved = storage.load_episode("ReconcileDedupShow", "S01E01")["data"]
    assert saved[0]["translated"] == saved[1]["translated"] == "Η Αυλαία σηκώνεται"
    assert saved[2]["translated"] == saved[3]["translated"] == "Πέτα ψηλά στον ουρανό"
    assert ass_parser.unify_layer_duplicates(saved, lang_code="el") == 0


@pytest.mark.asyncio
async def test_atomic_runner_reviewer_filters_followers_and_fans_out(tmp_path, monkeypatch):
    """Judge reviewer filters followers from review_indices and fans out apply_review_results updates."""
    from services.translation import atomic_runner
    from utils import review_pipeline, storage
    from utils.jobs_manager import jobs

    proj_dir = tmp_path / "projects"
    proj_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", proj_dir)

    cues = _build_stacked_sign_and_lyrics_cues()
    proj_meta = {
        "show_name": "ReviewDedupShow",
        "target_language": "Greek",
        "glossary": {"terms": []},
        "settings": {"translate_lyrics": True},
    }
    storage.create_project("ReviewDedupShow", proj_meta)
    storage.save_episode("ReviewDedupShow", "S01E01", deepcopy(cues), {"line_count": len(cues)})

    async def fake_generate(**kwargs):
        return (
            '{"lines": ['
            '{"i": 1, "t": "Παλιά αυλαία"},'
            '{"i": 2, "t": "Παλιός ουρανός"},'
            '{"i": 3, "t": "Καλημέρα."}'
            ']}'
        )

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)
    monkeypatch.setattr(
        review_pipeline,
        "select_lines_for_review",
        lambda *args, **kwargs: [0, 1, 2, 3],
    )

    reviewed_batches = []

    async def fake_run_review(parsed_srt, review_indices, *args, **kwargs):
        reviewed_batches.append(list(review_indices))
        return [
            review_pipeline.ReviewResult(
                line_index=0,
                scores={"accuracy": 0.4, "naturalness": 0.4},
                issues="Stiff sign translation",
                needs_retranslation=True,
                suggestion="Η αυλαία ανοίγει",
            ),
            review_pipeline.ReviewResult(
                line_index=2,
                scores={"accuracy": 0.5, "naturalness": 0.5},
                issues="Awkward lyric phrasing",
                needs_retranslation=True,
                suggestion="Πέτα στον ουρανό",
            ),
        ]

    monkeypatch.setattr(review_pipeline, "run_review", fake_run_review)

    cfg = {
        "context_cache_enabled": False,
        "character_profiles_enabled": False,
        "episode_summaries_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "repair_pass_enabled": False,
        "script_guard_enabled": False,
        "glossary_enforce_enabled": False,
        "enable_reviewer": True,
        "review_episode_sample_pct": 1.0,
        "tm_enabled": False,
        "episode_request_mode": "auto",
        "whole_episode_max_cues": 1200,
    }

    jobs["j_review_fanout"] = MagicMock(cancelled=False, scene_status={}, result={})
    try:
        ok = await atomic_runner._translate_episode_atomic(
            job_id="j_review_fanout",
            project_name="ReviewDedupShow",
            episode_name="S01E01",
            target_lang="Greek",
            global_config=cfg,
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )
    finally:
        jobs.pop("j_review_fanout", None)

    assert ok is True
    assert reviewed_batches == [[0, 2]]
    saved = storage.load_episode("ReviewDedupShow", "S01E01")["data"]
    assert saved[0]["translated"] == saved[1]["translated"] == "Η αυλαία ανοίγει"
    assert saved[0]["translations"]["el"] == saved[1]["translations"]["el"] == "Η αυλαία ανοίγει"
    assert saved[2]["translated"] == saved[3]["translated"] == "Πέτα στον ουρανό"
    assert saved[2]["translations"]["el"] == saved[3]["translations"]["el"] == "Πέτα στον ουρανό"
    assert ass_parser.unify_layer_duplicates(saved, lang_code="el") == 0

