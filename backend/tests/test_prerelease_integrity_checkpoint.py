"""Resume checkpoints carry a fingerprint of each line's source.

A checkpoint is keyed by list index. A re-import or the lazy ASS compaction changes
what an index means, so an entry must only be reused when the cue now at that index
has the same source text; old plain-string entries (no fingerprint) are dropped.
"""

import asyncio
import hashlib
import json
import re
from unittest.mock import MagicMock

import pytest

import utils.storage as storage
import utils.metadata_index as metadata_index
from utils.rate_limiter import no_op_rate_limiter
from utils.jobs_manager import jobs, JobStatus
from services import translation_service


CONFIG = {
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
    "max_lines_per_scene": 50,
    "whole_episode_max_cues": 1200,
    "scene_lookahead_lines": 0,
    "incremental_save_throttle_seconds": 0,
    "sequential_scenes": False,
    "episode_request_mode": "scenes",
}


def _h(text):
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:16]


_GREEK = "αβγδεζηθικλμνξοπ"


def _gr(text):
    """A Greek token that names its source (the QC funnel tickets Latin output)."""
    return "".join(_GREEK[int(c, 16)] for c in _h(text)[:8])


def _rows(texts):
    return [{
        "id": str(i + 1),
        "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},500",
        "original": t,
        "translated": "",
        "translations": {},
    } for i, t in enumerate(texts)]


class FakeLLM:
    """Answers 'N| ΜΕΤ <source>' for each numbered prompt line, so every line's
    translation names the source it was produced from."""

    def __init__(self):
        self.prompts = []

    async def __call__(self, model_name, prompt, **kwargs):
        self.prompts.append(prompt)
        out = []
        for n, src in re.findall(r"^(\d+)\|\s*(.*)$", prompt, re.M):
            out.append(f"{n}| ΜΕΤ {_gr(src)}")
        return "\n".join(out)


def _setup(tmp_path, monkeypatch, texts):
    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)
    storage.create_project("TP", {
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-2.5-flash"},
    })
    storage.save_episode("TP", "E01", _rows(texts), {"arr_media_path": None})
    jobs["cp_test"] = JobStatus(id="cp_test", status="running", progress=0.0, message="", logs=[])
    return "cp_test"


async def _run(job_id):
    return await translation_service._translate_episode_atomic(
        job_id=job_id, project_name="TP", episode_name="E01", target_lang="Greek",
        shared_agent=None, rate_limiter=no_op_rate_limiter, semaphore=asyncio.Semaphore(2),
        global_config=dict(CONFIG), total_episodes=1, episode_idx=0, start_progress=0.0,
        model_name="gemini-flash-lite-latest",
    )


OLD = [f"Hello number {i + 1}" for i in range(8)]


@pytest.mark.asyncio
async def test_shifted_source_never_reuses_a_checkpoint_line_on_another_cue(tmp_path, monkeypatch):
    # The new source has a cue inserted at position 3: indices 0-2 still hold the same
    # lines, everything from 3 on moved down by one.
    new = OLD[:3] + ["Inserted line"] + OLD[3:]
    job_id = _setup(tmp_path, monkeypatch, new)
    # A checkpoint written for the OLD cue list (a failed run before the re-import).
    cp = {str(i): {"h": _h(t), "t": f"ΠΑΛΙΟ {_gr(t)}"} for i, t in enumerate(OLD)}
    cp_path = storage.episode_dir("TP", "E01") / "checkpoint.json"
    cp_path.write_text(json.dumps(cp, ensure_ascii=False), encoding="utf-8")

    fake = FakeLLM()
    monkeypatch.setattr("adk_agents.llm_factory.generate", fake)

    assert await _run(job_id) is True
    data = storage.load_episode("TP", "E01")["data"]
    for i, row in enumerate(data):
        el = row["translations"]["el"]
        if i < 3:
            # Unchanged source at the same index: resumed, not asked again.
            assert el == f"ΠΑΛΙΟ {_gr(row['original'])}"
        else:
            # Whatever text a line got, it was made from its own source.
            assert not el.startswith("ΠΑΛΙΟ"), (i, row["original"], el)
            assert el == f"ΜΕΤ {_gr(row['original'])}"
    asked = "\n".join(fake.prompts)
    assert "Hello number 1" not in asked  # resumed lines are not re-sent
    assert not cp_path.exists()  # removed on success


@pytest.mark.asyncio
async def test_old_format_checkpoint_is_ignored(tmp_path, monkeypatch):
    job_id = _setup(tmp_path, monkeypatch, OLD)
    cp_path = storage.episode_dir("TP", "E01") / "checkpoint.json"
    cp_path.write_text(json.dumps({str(i): f"ΠΑΛΙΟ {i}" for i in range(len(OLD))}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr("adk_agents.llm_factory.generate", FakeLLM())

    assert await _run(job_id) is True
    data = storage.load_episode("TP", "E01")["data"]
    assert all(r["translations"]["el"] == f"ΜΕΤ {_gr(r['original'])}" for r in data)


@pytest.mark.asyncio
async def test_checkpoint_is_written_with_source_fingerprints(tmp_path, monkeypatch):
    job_id = _setup(tmp_path, monkeypatch, OLD)
    snapshots = []
    from services.translation import atomic_runner
    real_write = atomic_runner.write_json_atomic

    def spy(path, data):
        if path.name.startswith("checkpoint"):
            snapshots.append(json.loads(json.dumps(data)))
        return real_write(path, data)

    monkeypatch.setattr(atomic_runner, "write_json_atomic", spy)
    monkeypatch.setattr("adk_agents.llm_factory.generate", FakeLLM())

    assert await _run(job_id) is True
    assert snapshots
    last = snapshots[-1]
    assert set(last) == {str(i) for i in range(len(OLD))}
    for k, v in last.items():
        assert v == {"h": _h(OLD[int(k)]), "t": f"ΜΕΤ {_gr(OLD[int(k)])}"}


def test_filter_checkpoint_rejects_out_of_range_and_mismatched_entries():
    from services.translation.atomic_runner import _filter_checkpoint
    rows = _rows(["A", "B"])
    kept, discarded = _filter_checkpoint({
        "0": {"h": _h("A"), "t": "α"},     # valid
        "1": {"h": _h("A"), "t": "β"},     # hash of a different source
        "5": {"h": _h("A"), "t": "γ"},     # out of range
        "x": {"h": _h("A"), "t": "δ"},     # not an index
        "-1": "plain old string",          # old format
    }, rows)
    assert kept == {0: "α"}
    assert discarded == 4


@pytest.mark.asyncio
async def test_force_new_removes_every_language_checkpoint(tmp_path, monkeypatch):
    from services.worker.translation_item_worker import process_translation_item
    from services.autopilot import ownership
    from utils import paths

    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(paths, "DATA_DIR", str(data_dir))
    ownership._initialised.clear()

    storage.create_project("FP", {"show_name": "FP", "target_language": "Greek"})
    media_file = tmp_path / "Show.S01E01.mkv"
    media_file.touch()
    storage.save_original_subtitle("FP", "S01E01", "1\n00:00:01,000 --> 00:00:02,000\nHello\n", filename="Show.S01E01.en.srt")
    storage.save_episode("FP", "S01E01", [
        {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": "Γεια"},
    ], {"arr_media_path": str(media_file), "arr_source": True, "has_source_sub": True, "line_count": 1})
    ep_dir = storage.episode_dir("FP", "S01E01")
    for name in ("checkpoint.json", "checkpoint.el.json", "checkpoint.fr.json"):
        (ep_dir / name).write_text("{}", encoding="utf-8")

    seen = {}

    async def fake_atomic(*args, **kwargs):
        seen["left"] = sorted(p.name for p in ep_dir.glob("checkpoint*.json"))
        return True

    async def fake_bootstrap(*args, **kwargs):
        return {}, ""

    monkeypatch.setattr("services.worker.translation_item_worker.translate_episode_atomic", fake_atomic)
    monkeypatch.setattr("services.project_bootstrap.ensure_project_context", fake_bootstrap)
    monkeypatch.setattr(
        "services.translation.export_formatter.auto_export_translated_subtitle",
        MagicMock(return_value=None),
    )

    item = {
        "id": 77, "project_name": "FP", "episode_name": "S01E01", "attempts": 0,
        "options": {"translation_type": "original"},
    }
    await process_translation_item(queue=MagicMock(), item=item, global_config={})

    assert seen.get("left") == []
    assert not list(ep_dir.glob("checkpoint*.json"))
