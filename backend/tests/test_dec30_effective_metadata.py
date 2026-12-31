"""A child project works with its parent's glossary when lines are retranslated, recovered or checked (#592)."""

import json
import re
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from main import app
from services.translation import batch_runner, line_recovery
from utils import consistency, storage
from utils.jobs_manager import create_job, jobs

PARENT, CHILD = "Universe", "Season 2"


@pytest.fixture
def child(monkeypatch):
    storage.save_global_config({
        "translation_engine": "model", "context_cache_enabled": False, "character_profiles_enabled": False})
    storage.create_project(PARENT, {
        "show_name": PARENT, "target_language": "Greek", "context_guide": "Parent guide.",
        "glossary": {"terms": [{"term": "Guild", "translation": "Συντεχνία"}]},
    })
    storage.create_project(CHILD, {
        "show_name": CHILD, "target_language": "Greek", "parent_project": PARENT, "glossary": {"terms": []}})
    monkeypatch.setattr(line_recovery, "auto_export_translated_subtitle", lambda *a, **k: None)
    yield CHILD
    own = storage.load_project_metadata(CHILD)   # what was inherited is never saved into the child
    assert own["glossary"]["terms"] == []
    assert "Parent guide" not in (own.get("context_guide") or "")


def _save(*pairs):
    storage.save_episode(CHILD, "S01E01", [
        {"id": str(i), "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},900", "original": source,
         "translated": text, "translations": {"el": text} if text else {}}
        for i, (source, text) in enumerate(pairs, 1)
    ], {"translated": True})


def _model(monkeypatch, answer):
    calls = []

    async def generate(*args, **kwargs):
        calls.append(f"{kwargs.get('system_instruction') or ''}\n{kwargs.get('prompt') or ''}")
        return answer(calls[-1])

    monkeypatch.setattr("adk_agents.llm_factory.generate", generate)
    return calls


def test_the_helper_merges_the_parent_and_honours_a_patched_loader(child, monkeypatch):
    terms = storage.load_effective_project_metadata(child)["glossary"]["terms"]
    assert [(t["term"], t["translation"]) for t in terms] == [("Guild", "Συντεχνία")]
    assert storage.load_effective_project_metadata("No such project") == {}
    with monkeypatch.context() as patched:
        patched.setattr(storage, "load_project_metadata", lambda _p: {"show_name": "patched"})
        assert storage.load_effective_project_metadata(child) == {"show_name": "patched"}


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["targeted", "comparison"])
async def test_retranslation_enforces_the_inherited_term(child, monkeypatch, lane):
    _save(("The Guild is here.", "Η Ένωση είναι εδώ."))
    calls = _model(monkeypatch, lambda _p: '{"lines": [{"i": 1, "t": "Η Συντεχνία είναι εδώ."}]}')
    finalizer_metas = []
    real_options = batch_runner.finalizer_options
    monkeypatch.setattr(batch_runner, "finalizer_options",
                        lambda meta, *a, **k: finalizer_metas.append(meta) or real_options(meta, *a, **k))
    job_id = create_job("retranslate", project_name=child)
    if lane == "targeted":
        await batch_runner._process_targeted_retranslation(job_id, child, ["Guild"], "gemini-2.5-flash")
    else:
        await batch_runner._process_retranslation_for_comparison(
            job_id, child, "S01E01", "Greek", "gemini-2.5-flash", "cmp")

    assert jobs[job_id].status == "completed"
    assert calls and "Συντεχνία" in calls[0]
    assert finalizer_metas and all(m["glossary"]["terms"][0]["term"] == "Guild" for m in finalizer_metas)


@pytest.mark.asyncio
async def test_reconciliation_fixes_a_leaked_inherited_term(child, monkeypatch):
    rows = [{"original": "Guild!", "translated": "Ένωση!", "translations": {"el": "Ένωση!"}}]
    _model(monkeypatch, lambda _p: "1| Guild!")
    count = await line_recovery._retranslate_minority_lines(
        project_name=child, parsed_srt=rows,
        drift_findings=[{"term": "Guild", "canonical": "Συντεχνία", "minority_lines": [{"index": 0}]}],
        target_lang_code="el", target_lang_name="Greek", job_id="job", rate_limiter=MagicMock())
    assert count == 1
    assert rows[0]["translated"] == "Συντεχνία!"


def _recover(prompt):
    numbers = re.findall(r"^\[TARGET (\d+)\]", prompt, re.MULTILINE)
    return json.dumps({"lines": [{"i": int(n), "t": "Η Συντεχνία περιμένει."} for n in numbers]})


@pytest.mark.asyncio
async def test_missing_line_recovery_gets_the_inherited_term(child, monkeypatch):
    _save(("Hello.", "Γεια."), ("The Guild waits.", ""))
    calls = _model(monkeypatch, _recover)
    job_id = create_job("translate_missing", project_name=child)
    await line_recovery.translate_project_missing_lines(job_id, child)
    assert jobs[job_id].status == "completed"
    assert "'Guild' -> 'Συντεχνία'" in calls[0]
    assert storage.load_episode(child, "S01E01")["data"][1]["translated"] == "Η Συντεχνία περιμένει."


@pytest.mark.asyncio
async def test_recovery_without_a_glossary_argument_looks_it_up(child, monkeypatch):
    calls = _model(monkeypatch, _recover)
    rows = [{"original": "The Guild waits.", "translated": "", "translations": {}}]
    recovered = await line_recovery._translate_missing_lines_with_context(
        project_name=child, episode_name="S01E01", line_indices=[0], parsed_srt=rows, translated_map={},
        target_lang_name="Greek", target_lang_code="el", model_name="gemini-2.5-flash", rate_limiter=MagicMock())
    assert recovered == {0: "Η Συντεχνία περιμένει."}
    assert "'Guild' -> 'Συντεχνία'" in calls[0]


def test_consistency_reports_inherited_drift_and_follows_the_parent(child):
    _save(("The Guild is here.", "Η Συντεχνία είναι εδώ."), ("Join the Guild.", "Μπες στην Ένωση."))
    assert [t["term"] for t in consistency.build_report(child)["terms"]] == ["Guild"]

    client = TestClient(app)
    url = f"/projects/{child}/consistency"
    first = client.get(url)
    assert first.status_code == 200 and first.json()["terms"][0]["term"] == "Guild"
    etag = first.headers["etag"]
    assert client.get(url, headers={"If-None-Match": etag}).status_code == 304

    parent = storage.load_project_metadata(PARENT)
    parent["glossary"]["terms"][0]["translation"] = "Ένωση"
    storage.save_project_metadata(PARENT, parent)
    changed = client.get(url, headers={"If-None-Match": etag})
    assert changed.status_code == 200 and changed.headers["etag"] != etag
