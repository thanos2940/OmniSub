"""Tests for language-scoped song_lyrics_memory across helpers and translation lanes."""

import asyncio
import json
import re
from unittest.mock import MagicMock

import pytest

from services import agent_workspace as aw
from services.batch_translator import BatchTranslator, _ItemPlan, _WindowContext
from services.translation.atomic_runner import _translate_episode_atomic
from utils import ass_parser, storage
from utils.jobs_manager import JobStatus, jobs


# ---------------------------------------------------------------------------
# 1. Helper-level unit tests (apply / record / merge / casefold / legacy)
# ---------------------------------------------------------------------------


def test_secondary_apply_gets_zero_hits_from_primary_bucket_and_never_touches_translated():
    """Recording el lyrics and applying fr produces 0 wrong-language hits and never modifies entry['translated']."""
    proj_meta = {}
    ep1_el = [
        {
            "original": "Dedicate your hearts",
            "translated": "Αφιερώστε τις καρδιές σας",
            "translations": {"el": "Αφιερώστε τις καρδιές σας"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        }
    ]
    assert ass_parser.record_song_lyrics_memory(ep1_el, proj_meta, target_lang_code="el", is_primary=True) is True
    assert proj_meta["song_lyrics_memory"] == {
        "el": {"dedicate your hearts": "Αφιερώστε τις καρδιές σας"}
    }

    ep2 = [
        {
            "original": "Dedicate your hearts",
            "translated": "Αφιερώστε τις καρδιές σας",
            "translations": {"el": "Αφιερώστε τις καρδιές σας"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        }
    ]
    applied = ass_parser.apply_song_lyrics_memory(ep2, proj_meta, target_lang_code="fr", is_primary=False)
    assert applied == 0
    assert ep2[0]["translated"] == "Αφιερώστε τις καρδιές σας"
    assert "fr" not in ep2[0]["translations"]
    assert not ep2[0].get("from_lyrics_memory")


def test_secondary_record_and_apply_prefills_when_primary_exists_without_clobbering():
    """Recording fr lyrics then applying fr pre-fills recurring cues even when el is in entry['translated']."""
    proj_meta = {
        "song_lyrics_memory": {
            "el": {"dedicate your hearts": "Αφιερώστε τις καρδιές σας"},
        }
    }
    ep1_fr = [
        {
            "original": "Dedicate your hearts",
            "translated": "Αφιερώστε τις καρδιές σας",
            "translations": {
                "el": "Αφιερώστε τις καρδιές σας",
                "fr": "  Consacrez vos cœurs  ",
            },
            "_ass": {"kind": "lyrics", "style": "OP"},
        }
    ]
    assert ass_parser.record_song_lyrics_memory(ep1_fr, proj_meta, target_lang_code="fr", is_primary=False) is True
    assert proj_meta["song_lyrics_memory"]["el"] == {"dedicate your hearts": "Αφιερώστε τις καρδιές σας"}
    assert proj_meta["song_lyrics_memory"]["fr"] == {"dedicate your hearts": "Consacrez vos cœurs"}

    ep2 = [
        {
            "original": "Dedicate your hearts",
            "translated": "Αφιερώστε τις καρδιές σας",
            "translations": {"el": "Αφιερώστε τις καρδιές σας"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        }
    ]
    applied = ass_parser.apply_song_lyrics_memory(ep2, proj_meta, target_lang_code="fr", is_primary=False)
    assert applied == 1
    assert ep2[0]["translations"]["fr"] == "Consacrez vos cœurs"
    assert ep2[0]["translated"] == "Αφιερώστε τις καρδιές σας"
    assert ep2[0]["translations"]["el"] == "Αφιερώστε τις καρδιές σας"
    assert ep2[0]["from_lyrics_memory"] is True


def test_secondary_record_ignores_primary_translated_fallback():
    """When is_primary=False and entry['translations']['fr'] is absent, record must not read entry['translated']."""
    proj_meta = {}
    cues = [
        {
            "original": "Dedicate your hearts",
            "translated": "Αφιερώστε τις καρδιές σας",
            "translations": {"el": "Αφιερώστε τις καρδιές σας"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        }
    ]
    modified = ass_parser.record_song_lyrics_memory(cues, proj_meta, target_lang_code="fr", is_primary=False)
    assert modified is False
    assert "fr" not in proj_meta.get("song_lyrics_memory", {})


def test_case_insensitivity_and_whitespace_normalization():
    """Querying 'Dedicate your hearts' matches a recorded 'Dedicate Your Hearts' entry."""
    proj_meta = {}
    ep1 = [
        {
            "original": "  Dedicate   Your Hearts ",
            "translated": "Αφιερώστε τις καρδιές σας",
            "translations": {"fr": "Consacrez vos cœurs"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        }
    ]
    assert ass_parser.record_song_lyrics_memory(ep1, proj_meta, target_lang_code="fr", is_primary=False) is True
    assert "dedicate your hearts" in proj_meta["song_lyrics_memory"]["fr"]

    ep2 = [
        {
            "original": "Dedicate your hearts",
            "translated": "Αφιερώστε τις καρδιές σας",
            "translations": {"el": "Αφιερώστε τις καρδιές σας"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        }
    ]
    applied = ass_parser.apply_song_lyrics_memory(ep2, proj_meta, target_lang_code="fr", is_primary=False)
    assert applied == 1
    assert ep2[0]["translations"]["fr"] == "Consacrez vos cœurs"
    assert ep2[0]["translated"] == "Αφιερώστε τις καρδιές σας"


def test_legacy_flat_song_lyrics_memory_compatibility():
    """Legacy flat song_lyrics_memory pre-fills for is_primary=True and returns 0 hits for is_primary=False."""
    legacy_meta = {
        "song_lyrics_memory": {
            "Dedicate Your Hearts": "Αφιερώστε τις καρδιές σας",
            "Fly high": "Πέτα ψηλά",
        }
    }

    # Secondary language ignores legacy flat entries
    fr_cues = [
        {
            "original": "Dedicate your hearts",
            "translated": "",
            "_ass": {"kind": "lyrics", "style": "OP"},
        }
    ]
    assert ass_parser.apply_song_lyrics_memory(fr_cues, legacy_meta, target_lang_code="fr", is_primary=False) == 0
    assert fr_cues[0]["translated"] == ""
    assert "translations" not in fr_cues[0]

    # Primary language reads legacy flat entries (case-insensitively)
    el_cues = [
        {
            "original": "Dedicate your hearts",
            "translated": "",
            "_ass": {"kind": "lyrics", "style": "OP"},
        }
    ]
    assert ass_parser.apply_song_lyrics_memory(el_cues, legacy_meta, target_lang_code="el", is_primary=True) == 1
    assert el_cues[0]["translated"] == "Αφιερώστε τις καρδιές σας"
    assert el_cues[0]["translations"]["el"] == "Αφιερώστε τις καρδιές σας"

    # Secondary record leaves legacy flat entries intact and writes only under 'fr'
    fr_done = [
        {
            "original": "Fly high",
            "translated": "Πέτα ψηλά",
            "translations": {"fr": "Vole haut"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        }
    ]
    assert ass_parser.record_song_lyrics_memory(fr_done, legacy_meta, target_lang_code="fr", is_primary=False) is True
    assert legacy_meta["song_lyrics_memory"]["Dedicate Your Hearts"] == "Αφιερώστε τις καρδιές σας"
    assert legacy_meta["song_lyrics_memory"]["fr"] == {"fly high": "Vole haut"}

    # Primary record promotes legacy flat entries into 'el' and removes stale flat keys without touching 'fr'
    el_new = [
        {
            "original": "New lyric",
            "translated": "Νέος στίχος",
            "translations": {"el": "Νέος στίχος"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        }
    ]
    assert ass_parser.record_song_lyrics_memory(el_new, legacy_meta, target_lang_code="el", is_primary=True) is True
    mem = legacy_meta["song_lyrics_memory"]
    assert "Dedicate Your Hearts" not in mem
    assert "Fly high" not in mem
    assert mem["el"] == {
        "dedicate your hearts": "Αφιερώστε τις καρδιές σας",
        "fly high": "Πέτα ψηλά",
        "new lyric": "Νέος στίχος",
    }
    assert mem["fr"] == {"fly high": "Vole haut"}


def test_merge_song_lyrics_memory_preserves_siblings_and_cleans_legacy():
    """merge_song_lyrics_memory deep-merges buckets, preserves sibling languages, and cleans legacy flat entries."""
    latest_pmeta = {
        "song_lyrics_memory": {
            "Legacy Line": "Παλιός στίχος",
            "el": {"concurrent el": "Σύγχρονο"},
            "de": {"fly high": "Flieg hoch"},
        }
    }
    source = {
        "el": {"fly high": "Πέτα ψηλά"},
        "fr": {"fly high": "Vole haut"},
    }
    ass_parser.merge_song_lyrics_memory(
        latest_pmeta,
        source,
        lang_codes=["el", "fr"],
        primary_lang_code="el",
    )
    mem = latest_pmeta["song_lyrics_memory"]
    assert "Legacy Line" not in mem
    assert mem["el"] == {
        "legacy line": "Παλιός στίχος",
        "concurrent el": "Σύγχρονο",
        "fly high": "Πέτα ψηλά",
    }
    assert mem["fr"] == {"fly high": "Vole haut"}
    assert mem["de"] == {"fly high": "Flieg hoch"}


# ---------------------------------------------------------------------------
# 2. Batch lane tests (_flush_window_writebacks and _plan_item)
# ---------------------------------------------------------------------------


def test_batch_window_writeback_preserves_el_and_fr_buckets(monkeypatch):
    """Flushing both el and fr plans in one batch window preserves both language buckets without overwriting."""
    from services import batch_translator as bt_mod

    stored_pmeta = {
        "target_language": "Greek",
        "song_lyrics_memory": {
            "Legacy OP": "Παλιό OP",
            "de": {"fly high": "Flieg hoch"},
        },
    }
    saved_snapshots = []

    monkeypatch.setattr(bt_mod.storage, "load_project_metadata", lambda p: dict(stored_pmeta))
    monkeypatch.setattr(
        bt_mod.storage,
        "save_project_metadata",
        lambda p, m: saved_snapshots.append((p, json.loads(json.dumps(m)))),
    )

    el_rows = [
        {
            "original": "Fly High",
            "translated": "Πέτα ψηλά",
            "translations": {"el": "Πέτα ψηλά"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        }
    ]
    fr_rows = [
        {
            "original": "Fly High",
            "translated": "Πέτα ψηλά",
            "translations": {"el": "Πέτα ψηλά", "fr": "Vole haut"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        }
    ]
    plan_el = _ItemPlan(
        {"project_name": "ShowA", "episode_name": "E01"},
        el_rows,
        target_code="el",
        is_primary=True,
        n_scenes=1,
        tm_enabled=False,
    )
    plan_fr = _ItemPlan(
        {"project_name": "ShowA", "episode_name": "E01"},
        fr_rows,
        target_code="fr",
        is_primary=False,
        n_scenes=1,
        tm_enabled=False,
    )

    ctx = _WindowContext()
    ctx.project_meta["ShowA"] = json.loads(json.dumps(stored_pmeta))
    ctx.completed_plans.extend([plan_el, plan_fr])

    BatchTranslator._flush_window_writebacks(ctx)

    assert len(saved_snapshots) == 1
    proj, saved_meta = saved_snapshots[0]
    assert proj == "ShowA"
    mem = saved_meta["song_lyrics_memory"]
    assert "Legacy OP" not in mem
    assert mem["el"] == {"legacy op": "Παλιό OP", "fly high": "Πέτα ψηλά"}
    assert mem["fr"] == {"fly high": "Vole haut"}
    assert mem["de"] == {"fly high": "Flieg hoch"}


# ---------------------------------------------------------------------------
# 3. Live lane test (atomic_runner.py)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_live_lane_secondary_run_scopes_lyrics_memory_and_avoids_translated_fallback(tmp_path, monkeypatch):
    """Live secondary-language run passes is_primary=False, ignores entry['translated'] fallback, and merges only 'fr'."""
    import services.translation.atomic_runner as runner_mod
    from utils.rate_limiter import no_op_rate_limiter

    rows = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": "Dedicate Your Hearts",
            "translated": "Αφιερώστε τις καρδιές σας",
            "translations": {"el": "Αφιερώστε τις καρδιές σας"},
            "from_lyrics_memory": True,  # left over from earlier primary run
            "_ass": {"kind": "lyrics", "style": "OP", "translatable": True},
        },
        {
            "id": "2",
            "timecode": "00:00:04,000 --> 00:00:06,000",
            "original": "Fly High",
            "translated": "Πέτα ψηλά",
            "translations": {"el": "Πέτα ψηλά"},
            "_ass": {"kind": "lyrics", "style": "OP", "translatable": True},
        },
        {
            "id": "3",
            "timecode": "00:00:07,000 --> 00:00:09,000",
            "original": "Hello there.",
            "translated": "Γεια σου.",
            "translations": {"el": "Γεια σου."},
            "_ass": {"kind": "dialogue", "style": "Default", "translatable": True},
        },
    ]

    proj_meta = {
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-2.5-flash", "translate_lyrics": True},
        "song_lyrics_memory": {
            "el": {
                "dedicate your hearts": "Αφιερώστε τις καρδιές σας",
                "fly high": "Πέτα ψηλά",
            },
            "fr": {
                "fly high": "Vole haut",
            },
        },
        "glossary": {"terms": []},
        "context_guide": "",
    }

    ep_store = {"E01": json.loads(json.dumps(rows))}
    meta_store = {"ShowLive": json.loads(json.dumps(proj_meta))}
    saved_metas = []

    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(storage, "load_project_metadata", lambda p: json.loads(json.dumps(meta_store[p])))
    monkeypatch.setattr(storage, "load_resolved_project_metadata", lambda p: json.loads(json.dumps(meta_store[p])))
    monkeypatch.setattr(storage, "save_project_metadata", lambda p, m: (meta_store.__setitem__(p, json.loads(json.dumps(m))), saved_metas.append(json.loads(json.dumps(m)))))
    monkeypatch.setattr(storage, "load_episode", lambda p, e: {"data": json.loads(json.dumps(ep_store[e]))})
    monkeypatch.setattr(storage, "save_episode", lambda p, e, d, *a, **kw: ep_store.__setitem__(e, json.loads(json.dumps(d))))
    monkeypatch.setattr(storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(storage, "save_episode_metadata", lambda p, e, m: None)
    monkeypatch.setattr(storage, "list_episodes", lambda p: ["E01"])

    captured_apply_kwargs = []
    orig_apply = ass_parser.apply_song_lyrics_memory

    def _spy_apply(*args, **kwargs):
        captured_apply_kwargs.append(dict(kwargs))
        return orig_apply(*args, **kwargs)

    monkeypatch.setattr(ass_parser, "apply_song_lyrics_memory", _spy_apply)

    sent_sources = []

    async def fake_generate(model_name, prompt, **kwargs):
        matches = re.findall(r"^(\d+)\|\s*(.+)$", prompt, re.M)
        for _, txt in matches:
            sent_sources.append(txt.strip())
        out_lines = []
        for n, txt in matches:
            s = txt.strip()
            if s == "Dedicate Your Hearts":
                out_lines.append(f"{n}| Consacrez vos cœurs")
            else:
                out_lines.append(f"{n}| FR::{s}")
        return "\n".join(out_lines)

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    job_id = "job_live_fr_lyrics"
    jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])

    cfg = {
        "tm_enabled": False,
        "glossary_enforce_enabled": False,
        "enable_reviewer": False,
        "episode_summaries_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "conformance_enabled": False,
        "condense_enabled": False,
        "character_profiles_enabled": False,
        "repair_pass_enabled": False,
        "new_terms_suggest_enabled": False,
        "source_clean_enabled": False,
        "context_cache_enabled": False,
        "script_guard_enabled": False,
        "macro_chunking": True,
        "episode_request_mode": "scenes",
        "max_lines_per_scene": 450,
        "incremental_save_throttle_seconds": 0,
        "sequential_scenes": True,
    }

    ok = await _translate_episode_atomic(
        job_id=job_id,
        project_name="ShowLive",
        episode_name="E01",
        target_lang="French",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(1),
        global_config=cfg,
        model_name="gemini-2.5-flash",
    )
    assert ok is True
    assert captured_apply_kwargs and captured_apply_kwargs[0].get("is_primary") is False

    # Cue 2 ("Fly High") was prefilled from fr memory; Cue 1 ("Dedicate Your Hearts") was NOT skipped
    # despite having from_lyrics_memory=True and el text in entry["translated"]!
    assert "Fly High" not in sent_sources
    assert "Dedicate Your Hearts" in sent_sources

    saved_ep = ep_store["E01"]
    # Primary Greek translations untouched
    assert saved_ep[0]["translated"] == "Αφιερώστε τις καρδιές σας"
    assert saved_ep[1]["translated"] == "Πέτα ψηλά"
    # Secondary French translations populated
    assert saved_ep[0]["translations"]["fr"] == "Consacrez vos cœurs"
    assert saved_ep[1]["translations"]["fr"] == "Vole haut"

    # Project metadata merged fr without clobbering el
    assert saved_metas
    final_mem = meta_store["ShowLive"]["song_lyrics_memory"]
    assert final_mem["el"] == {
        "dedicate your hearts": "Αφιερώστε τις καρδιές σας",
        "fly high": "Πέτα ψηλά",
    }
    assert final_mem["fr"] == {
        "fly high": "Vole haut",
        "dedicate your hearts": "Consacrez vos cœurs",
    }


# ---------------------------------------------------------------------------
# 4. Agent lane tests (agent_workspace + agent_tasks/submission)
# ---------------------------------------------------------------------------


def test_agent_workspace_build_workspace_secondary_scopes_lyrics_memory():
    """build_workspace passes is_primary=False and pre-fills only entry['translations'][target_code]."""
    proj_meta = {
        "song_lyrics_memory": {
            "el": {"dedicate your hearts": "Αφιερώστε τις καρδιές σας"},
            "fr": {"dedicate your hearts": "Consacrez vos cœurs"},
        }
    }
    cues = [
        {
            "original": "Dedicate Your Hearts",
            "translated": "Αφιερώστε τις καρδιές σας",
            "translations": {"el": "Αφιερώστε τις καρδιές σας"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        },
        {
            "original": "Unseen Lyric",
            "translated": "Άγνωστος στίχος",
            "translations": {"el": "Άγνωστος στίχος"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        },
    ]

    units, _ = aw.build_workspace(cues, proj_meta, target_code="fr", is_primary=False, full=False)

    # First cue prefilled from fr memory without modifying entry['translated']
    assert cues[0]["translations"]["fr"] == "Consacrez vos cœurs"
    assert cues[0]["translated"] == "Αφιερώστε τις καρδιές σας"
    # Only the unseen lyric remains untranslated for French
    assert len(units) == 1
    assert units[0].text == "Unseen Lyric"


def test_agent_submission_secondary_records_lyrics_without_reading_primary_translated(tmp_path, monkeypatch):
    """Agent submission passes is_primary=False to record_song_lyrics_memory and preserves sibling buckets."""
    from services.agent_tasks import submission as sub_mod

    cues = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": "Dedicate Your Hearts",
            "translated": "Αφιερώστε τις καρδιές σας",
            "translations": {"el": "Αφιερώστε τις καρδιές σας"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        },
        {
            "id": "2",
            "timecode": "00:00:04,000 --> 00:00:06,000",
            "original": "Untranslated Secondary Lyric",
            "translated": "Ελληνικός στίχος",
            "translations": {"el": "Ελληνικός στίχος"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        },
    ]
    unit1 = aw.Unit(id=1, kind="lyrics", text="Dedicate Your Hearts", cues=[0], start_ms=1000, end_ms=3000)
    fp = aw.source_fingerprint(cues, [unit1])

    folder = tmp_path / "task_fr"
    folder.mkdir()
    manifest = {
        "task_id": "t_fr_1",
        "project_name": "ShowAgent",
        "episode_name": "E01",
        "target_language": "French",
        "target_code": "fr",
        "is_primary": False,
        "status": "claimed",
    }
    plan = {
        "source_fingerprint": fp,
        "units": [
            {
                "id": 1,
                "kind": "lyrics",
                "text": "Dedicate Your Hearts",
                "cues": [0],
                "start_ms": 1000,
                "end_ms": 3000,
            }
        ],
    }

    pmeta_store = {
        "target_language": "Greek",
        "song_lyrics_memory": {
            "el": {"dedicate your hearts": "Αφιερώστε τις καρδιές σας"},
        },
    }

    monkeypatch.setattr(sub_mod.storage, "load_episode_data", lambda p, e: json.loads(json.dumps(cues)))
    monkeypatch.setattr(sub_mod.storage, "save_episode", lambda p, e, d: None)
    monkeypatch.setattr(sub_mod.storage, "load_project_metadata", lambda p: json.loads(json.dumps(pmeta_store)))
    monkeypatch.setattr(sub_mod.storage, "save_project_metadata", lambda p, m: pmeta_store.update(m))
    monkeypatch.setattr(sub_mod.storage, "load_global_config", lambda: {"tm_enabled": False})
    monkeypatch.setattr(sub_mod.storage, "load_episode_metadata", lambda p, e: {})
    monkeypatch.setattr(sub_mod.storage, "save_episode_metadata", lambda p, e, m: None)
    monkeypatch.setattr(
        sub_mod,
        "writeback_filtered_translations",
        lambda *a, **kw: MagicMock(stored_count=0, error=None),
    )

    from services.agent_task_service import AgentTaskService

    class _DummySub(AgentTaskService):
        def _load_task(self, task_id):
            return folder, dict(manifest), dict(plan), None

        def _write_manifest(self, f, m):
            pass

        def _read_translations(self, f, units, content):
            return {1: "Consacrez vos cœurs"}

        def _vocab(self, project_name):
            return None

        def _export_episode(self, *a, **kw):
            return None

    svc = _DummySub()
    monkeypatch.setattr(svc, "_cleanup_task_dir", lambda f: None, raising=False)
    res = svc.submit_task_result("t_fr_1", force=True)
    assert res.get("success") is True
    assert pmeta_store["song_lyrics_memory"]["el"] == {
        "dedicate your hearts": "Αφιερώστε τις καρδιές σας"
    }
    assert pmeta_store["song_lyrics_memory"]["fr"] == {
        "dedicate your hearts": "Consacrez vos cœurs"
    }
    # Cue 2 had only Greek in entry['translated'] and no French -> must NOT be recorded under 'fr'
    assert "untranslated secondary lyric" not in pmeta_store["song_lyrics_memory"]["fr"]


# ---------------------------------------------------------------------------
# 5. Passthrough ASS cue exclusion tests (karaoke, drawing, romaji, empty, translate_lyrics=False)
# ---------------------------------------------------------------------------

_SAMPLE_OP_WITH_PASSTHROUGH_ASS = """[Script Info]
Title: OP Passthrough Test
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: OP,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1
Style: OP-Romaji,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:04.00,OP,,0,0,0,,Dedicate your hearts
Dialogue: 0,0:00:01.00,0:00:04.00,OP-Romaji,,0,0,0,,Shinzou wo sasageyo
Dialogue: 0,0:00:05.00,0:00:08.00,OP,,0,0,0,,{\\k20}Shi{\\k20}nzou {\\k20}wo
Dialogue: 0,0:00:09.00,0:00:12.00,OP,,0,0,0,,{\\p1}m 0 0 l 100 0 100 100{\\p0}
Dialogue: 0,0:00:13.00,0:00:15.00,OP,,0,0,0,,{\\pos(100,200)}
"""


def test_passthrough_ass_cues_excluded_from_record_and_apply_song_lyrics_memory():
    """OP-Romaji, \\k karaoke, \\p1 drawings, and empty cues under song styles are never recorded or replayed."""
    ep1_cues = ass_parser.parse_ass(_SAMPLE_OP_WITH_PASSTHROUGH_ASS, include_passthrough=True, translate_lyrics=True)
    assert len(ep1_cues) == 5

    # Simulate translation runner: translatable lyric gets translated; passthrough rows copy original text.
    for entry in ep1_cues:
        if entry["_ass"]["translatable"]:
            entry["translated"] = "Αφιερώστε τις καρδιές σας"
            entry["translations"] = {"el": "Αφιερώστε τις καρδιές σας"}
        else:
            entry["translated"] = entry["original"]
            entry["translations"] = {"el": entry["original"]}

    proj_meta = {}
    modified = ass_parser.record_song_lyrics_memory(ep1_cues, proj_meta, target_lang_code="el", is_primary=True)
    assert modified is True
    assert proj_meta["song_lyrics_memory"] == {
        "el": {"dedicate your hearts": "Αφιερώστε τις καρδιές σας"}
    }

    # Even if stale polluted keys exist in project memory, apply_song_lyrics_memory must skip all passthrough cues.
    polluted_meta = {
        "song_lyrics_memory": {
            "el": {
                "dedicate your hearts": "Αφιερώστε τις καρδιές σας",
                "shinzou wo sasageyo": "Shinzou wo sasageyo",
                "shinzou wo": "Shinzou wo",
                "m 0 0 l 100 0 100 100": "m 0 0 l 100 0 100 100",
            }
        }
    }
    ep2_cues = ass_parser.parse_ass(_SAMPLE_OP_WITH_PASSTHROUGH_ASS, include_passthrough=True, translate_lyrics=True)
    applied = ass_parser.apply_song_lyrics_memory(ep2_cues, polluted_meta, target_lang_code="el", is_primary=True)
    assert applied == 1

    translatable_cues = [e for e in ep2_cues if e["_ass"]["translatable"]]
    passthrough_cues = [e for e in ep2_cues if not e["_ass"]["translatable"]]
    assert len(translatable_cues) == 1
    assert translatable_cues[0]["translated"] == "Αφιερώστε τις καρδιές σας"
    assert translatable_cues[0]["from_lyrics_memory"] is True
    for cue in passthrough_cues:
        assert cue["translated"] == ""
        assert not cue.get("from_lyrics_memory")


def test_translate_lyrics_false_cues_excluded_from_lyrics_memory():
    """Lyrics parsed with translate_lyrics=False carry translatable=False and are skipped by record and apply."""
    ep1_cues = ass_parser.parse_ass(_SAMPLE_OP_WITH_PASSTHROUGH_ASS, include_passthrough=True, translate_lyrics=False)
    lyric_cue = next(e for e in ep1_cues if e["original"] == "Dedicate your hearts")
    assert lyric_cue["_ass"]["kind"] == "lyrics"
    assert lyric_cue["_ass"]["reason"] == "lyrics"
    assert lyric_cue["_ass"]["translatable"] is False

    # Even if passthrough seeding copied original text, record must skip it.
    for entry in ep1_cues:
        entry["translated"] = entry["original"]
        entry["translations"] = {"el": entry["original"]}

    proj_meta = {}
    assert ass_parser.record_song_lyrics_memory(ep1_cues, proj_meta, target_lang_code="el", is_primary=True) is False
    assert "el" not in proj_meta.get("song_lyrics_memory", {})

    # Apply must also skip translate_lyrics=False cues even when memory has a match.
    ep2_cues = ass_parser.parse_ass(_SAMPLE_OP_WITH_PASSTHROUGH_ASS, include_passthrough=True, translate_lyrics=False)
    existing_meta = {
        "song_lyrics_memory": {
            "el": {"dedicate your hearts": "Αφιερώστε τις καρδιές σας"}
        }
    }
    applied = ass_parser.apply_song_lyrics_memory(ep2_cues, existing_meta, target_lang_code="el", is_primary=True)
    assert applied == 0
    for entry in ep2_cues:
        assert entry["translated"] == ""
        assert not entry.get("from_lyrics_memory")


def test_synthetic_ass_entries_without_translatable_key_respect_kind_and_reason_guards():
    """Legacy/synthetic _ass dicts without 'translatable' match lyrics but still reject karaoke, drawing, and empty."""
    cues = [
        {
            "original": "Dedicate your hearts",
            "translated": "Αφιερώστε τις καρδιές σας",
            "translations": {"el": "Αφιερώστε τις καρδιές σας"},
            "_ass": {"kind": "lyrics", "style": "OP"},
        },
        {
            "original": "Shinzou wo",
            "translated": "Shinzou wo",
            "translations": {"el": "Shinzou wo"},
            "_ass": {"kind": "karaoke", "style": "OP"},
        },
        {
            "original": "m 0 0 l 10 10",
            "translated": "m 0 0 l 10 10",
            "translations": {"el": "m 0 0 l 10 10"},
            "_ass": {"kind": "drawing", "style": "OP"},
        },
        {
            "original": "Empty song cue",
            "translated": "Empty song cue",
            "translations": {"el": "Empty song cue"},
            "_ass": {"kind": "lyrics", "reason": "empty", "style": "OP"},
        },
    ]

    proj_meta = {}
    assert ass_parser.record_song_lyrics_memory(cues, proj_meta, target_lang_code="el", is_primary=True) is True
    assert proj_meta["song_lyrics_memory"] == {
        "el": {"dedicate your hearts": "Αφιερώστε τις καρδιές σας"}
    }

