"""Regression tests for ``storage.list_translated_episodes`` and the five
project-wide scan paths that pre-filter untranslated episodes via cached metadata.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from routers import projects as projects_router
from services import script_repair_service
from services.translation import batch_runner
from utils import consistency, storage
from utils.jobs_manager import create_job, jobs


@pytest.fixture
def project(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)

    from utils import metadata_index

    monkeypatch.setattr(metadata_index, "DB_FILE", tmp_path / "omnisub_test.db")
    metadata_index._init()

    name = "PartialSeries"
    storage.create_project(
        name,
        {
            "show_name": name,
            "target_language": "Greek",
            "glossary": {
                "terms": [
                    {"term": "Starship", "translation": "Αστρόπλοιο"},
                ]
            },
        },
    )
    return name


def _untranslated_cues(term_text: str = "The Starship arrived."):
    return [
        {
            "id": 1,
            "index": 1,
            "timecode": "00:00:01,000 --> 00:00:02,000",
            "original": term_text,
            "translated": "",
            "translations": {},
        },
        {
            "id": 2,
            "index": 2,
            "timecode": "00:00:03,000 --> 00:00:04,000",
            "original": "Ready to launch.",
            "translated": "",
            "translations": {},
        },
    ]


def _translated_cues(original: str = "The Starship arrived.", translated: str = "Το σκάφος έφτασε."):
    return [
        {
            "id": 1,
            "index": 1,
            "timecode": "00:00:01,000 --> 00:00:02,000",
            "original": original,
            "translated": translated,
            "translations": {"el": translated},
        },
        {
            "id": 2,
            "index": 2,
            "timecode": "00:00:03,000 --> 00:00:04,000",
            "original": "Ready to launch.",
            "translated": "Έτοιμοι για εκτόξευση.",
            "translations": {"el": "Έτοιμοι για εκτόξευση."},
        },
    ]


def _partial_cues(original: str = "The Starship arrived.", translated: str = "Το σκάφος έφτασε."):
    return [
        {
            "id": 1,
            "index": 1,
            "timecode": "00:00:01,000 --> 00:00:02,000",
            "original": original,
            "translated": translated,
            "translations": {"el": translated},
        },
        {
            "id": 2,
            "index": 2,
            "timecode": "00:00:03,000 --> 00:00:04,000",
            "original": "Still missing translation.",
            "translated": "",
            "translations": {},
        },
    ]


def _strip_has_translated_cues(project_name: str, ep_name: str) -> None:
    """Simulate a legacy episode saved before has_translated_cues existed."""
    meta_path = storage.episode_dir(project_name, ep_name) / "metadata.json"
    raw = json.loads(meta_path.read_text(encoding="utf-8"))
    raw.pop("has_translated_cues", None)
    meta_path.write_text(json.dumps(raw), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Unit tests for storage.list_translated_episodes
# ---------------------------------------------------------------------------


def test_list_translated_episodes_filtering_and_sorted_order(project):
    # Untranslated (has_translated_cues=False) -> skipped
    storage.save_episode(project, "S01E05", _untranslated_cues(), {"translated": False, "line_count": 2})
    # Translated -> included
    storage.save_episode(project, "S01E02", _translated_cues(), {"translated": True, "line_count": 2})
    # Partially translated (translated=False, has_translated_cues=True) -> included
    storage.save_episode(
        project,
        "S01E01",
        _partial_cues(),
        {"translated": False, "translation_status": "translating", "line_count": 2},
    )
    # Empty episode with line_count=0 and no has_translated_cues -> skipped
    storage.save_episode(project, "S01E06", [], {"translated": False, "line_count": 0})
    _strip_has_translated_cues(project, "S01E06")
    # Legacy episode missing has_translated_cues (line_count > 0) -> included
    storage.save_episode(project, "S01E03", _translated_cues(), {"translated": False, "line_count": 2})
    _strip_has_translated_cues(project, "S01E03")
    # Episode missing metadata.json altogether -> included
    storage.save_episode(project, "S01E04", _translated_cues(), {"translated": False, "line_count": 2})
    (storage.episode_dir(project, "S01E04") / "metadata.json").unlink()
    # Episode with translation_status == "completed" even if has_translated_cues is False -> included
    storage.save_episode(
        project,
        "S01E07",
        _untranslated_cues(),
        {"translated": False, "translation_status": "completed", "line_count": 2},
    )

    # Snapshot legacy metadata before calling to ensure read-only behavior
    legacy_meta_path = storage.episode_dir(project, "S01E03") / "metadata.json"
    before_text = legacy_meta_path.read_text(encoding="utf-8")

    result = storage.list_translated_episodes(project)

    assert result == ["S01E01", "S01E02", "S01E03", "S01E04", "S01E07"]
    assert legacy_meta_path.read_text(encoding="utf-8") == before_text
    assert "has_translated_cues" not in json.loads(legacy_meta_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 2. Five scan callers skip untranslated episodes (zero load_episode/data calls)
# ---------------------------------------------------------------------------


def test_consistency_build_report_skips_untranslated_episodes(project, monkeypatch):
    storage.save_episode(project, "S01E01", _translated_cues(), {"translated": True, "line_count": 2})
    for i in range(2, 7):
        storage.save_episode(project, f"S01E{i:02d}", _untranslated_cues(), {"translated": False, "line_count": 2})

    loaded = []
    real_load = storage.load_episode

    def tracked_load(proj, ep):
        loaded.append(ep)
        return real_load(proj, ep)

    monkeypatch.setattr(storage, "load_episode", tracked_load)

    report = consistency.build_report(project)

    assert loaded == ["S01E01"]
    assert report["count"] == 1
    assert report["terms"][0]["term"] == "Starship"
    assert report["terms"][0]["drift_count"] == 1


def test_script_repair_collect_project_issues_skips_untranslated_episodes(project, monkeypatch):
    # S01E01 has a look-alike Latin 'v' in Greek text ("Δεv") and a wrong-script char
    storage.save_episode(
        project,
        "S01E01",
        _translated_cues("Major!", "Δεv Ταγματάρχה!"),
        {"translated": True, "line_count": 2},
    )
    for i in range(2, 7):
        storage.save_episode(project, f"S01E{i:02d}", _untranslated_cues(), {"translated": False, "line_count": 2})

    loaded = []
    real_load = storage.load_episode

    def tracked_load(proj, ep):
        loaded.append(ep)
        return real_load(proj, ep)

    monkeypatch.setattr(storage, "load_episode", tracked_load)

    issues = script_repair_service.collect_project_issues(project, "el")

    assert loaded == ["S01E01"]
    assert issues["chars_fixed"] >= 1
    assert len(issues["tickets"]) == 1
    assert issues["tickets"][0]["episode"] == "S01E01"


@pytest.mark.asyncio
async def test_harvest_project_terms_skips_untranslated_and_breaks_at_three(project, monkeypatch):
    # 5 translated episodes and 10 untranslated episodes
    for i in range(1, 6):
        storage.save_episode(project, f"S01E{i:02d}", _translated_cues(), {"translated": True, "line_count": 2})
    for i in range(6, 16):
        storage.save_episode(project, f"S01E{i:02d}", _untranslated_cues(), {"translated": False, "line_count": 2})

    loaded_data = []
    real_load_data = storage.load_episode_data

    def tracked_load_data(proj, ep):
        loaded_data.append(ep)
        return real_load_data(proj, ep)

    monkeypatch.setattr(storage, "load_episode_data", tracked_load_data)

    harvested_eps = []

    async def fake_harvest(proj, ep, model_name=None):
        harvested_eps.append(ep)
        return [{"term": f"Term_{ep}", "translation": f"Όρος_{ep}"}]

    with patch("services.term_harvester.harvest_terms_for_episode", side_effect=fake_harvest):
        res = await projects_router.harvest_project_terms_endpoint(project, request=None)

    assert loaded_data == ["S01E01", "S01E02", "S01E03"]
    assert harvested_eps == ["S01E01", "S01E02", "S01E03"]
    assert len(res["terms"]) == 3


def test_queue_episodes_with_gaps_skips_untranslated_episodes(project, monkeypatch):
    # S01E01 fully translated (no gap), S01E02 partially translated (has gap), S01E03..07 untranslated
    storage.save_episode(project, "S01E01", _translated_cues(), {"translated": True, "line_count": 2})
    storage.save_episode(project, "S01E02", _partial_cues(), {"translated": False, "line_count": 2})
    for i in range(3, 8):
        storage.save_episode(project, f"S01E{i:02d}", _untranslated_cues(), {"translated": False, "line_count": 2})

    loaded_data = []
    real_load_data = storage.load_episode_data

    def tracked_load_data(proj, ep):
        loaded_data.append(ep)
        return real_load_data(proj, ep)

    monkeypatch.setattr(storage, "load_episode_data", tracked_load_data)

    enqueued = []
    fake_service = MagicMock()

    def fake_enqueue(proj, eps, prio, full=False, include_translated=True):
        enqueued.extend(eps)
        return {"enqueued_count": len(eps)}

    fake_service.enqueue_target_project.side_effect = fake_enqueue

    job_id = create_job("translate_missing", project_name=project)
    with patch("services.agent_task_service.agent_task_service", fake_service):
        projects_router._queue_episodes_with_gaps(job_id, project)

    assert loaded_data == ["S01E01", "S01E02"]
    assert enqueued == ["S01E02"]
    assert jobs[job_id].status == "completed"
    assert jobs[job_id].result == {"episodes": ["S01E02"], "queued": 1}


@pytest.mark.asyncio
async def test_targeted_retranslation_skips_untranslated_and_preserves_empty_message(project, monkeypatch):
    # Case A: 1 translated episode + 5 untranslated episodes -> only S01E01 loaded
    storage.save_episode(project, "S01E01", _translated_cues(), {"translated": True, "line_count": 2})
    for i in range(2, 7):
        storage.save_episode(project, f"S01E{i:02d}", _untranslated_cues(), {"translated": False, "line_count": 2})

    loaded = []
    real_load = storage.load_episode

    def tracked_load(proj, ep):
        loaded.append(ep)
        return real_load(proj, ep)

    monkeypatch.setattr(storage, "load_episode", tracked_load)

    job_id = create_job("targeted_retranslation", project_name=project)
    with patch("services.translation.batch_runner.create_translation_pipeline", return_value=MagicMock()):
        # Use a term not in S01E01 so it finishes cleanly right after scanning episodes
        await batch_runner._process_targeted_retranslation(job_id, project, ["NonExistentTerm"], model="gemini-2.5-flash")

    assert loaded == ["S01E01"]
    assert jobs[job_id].status == "completed"
    assert jobs[job_id].message == "No episodes contain the affected terms"

    # Case B: Project with only untranslated episodes -> zero loads, preserves empty-list completion message
    untranslated_proj = "AllUntranslated"
    storage.create_project(untranslated_proj, {"show_name": untranslated_proj, "target_language": "Greek"})
    for i in range(1, 4):
        storage.save_episode(untranslated_proj, f"S01E{i:02d}", _untranslated_cues(), {"translated": False, "line_count": 2})

    loaded.clear()
    job_id_empty = create_job("targeted_retranslation", project_name=untranslated_proj)
    await batch_runner._process_targeted_retranslation(job_id_empty, untranslated_proj, ["Starship"], model="gemini-2.5-flash")

    assert loaded == []
    assert jobs[job_id_empty].status == "completed"
    assert jobs[job_id_empty].message == "No episodes to process"


# ---------------------------------------------------------------------------
# 3. Legacy episodes missing has_translated_cues are still loaded and scanned
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_episodes_without_flag_are_still_scanned_by_all_callers(project, monkeypatch):
    # Create legacy episodes (missing has_translated_cues) that contain translations/gaps/issues
    storage.save_episode(
        project,
        "S01E01",
        _partial_cues("The Starship arrived!", "Δεv σκάφος Ταγματάρχה!"),
        {"translated": False, "line_count": 2},
    )
    _strip_has_translated_cues(project, "S01E01")
    # Also add a modern untranslated episode to verify it is still skipped
    storage.save_episode(project, "S01E02", _untranslated_cues(), {"translated": False, "line_count": 2})

    # 1. consistency.build_report finds drift in legacy S01E01
    report = consistency.build_report(project)
    assert report["count"] == 1
    assert report["terms"][0]["drift"][0]["episode"] == "S01E01"

    # 2. script_repair_service.collect_project_issues finds issues in legacy S01E01
    issues = script_repair_service.collect_project_issues(project, "el")
    assert issues["chars_fixed"] >= 1
    assert len(issues["tickets"]) == 1
    assert issues["tickets"][0]["episode"] == "S01E01"

    # 3. harvest_project_terms_endpoint harvests legacy S01E01
    harvested = []

    async def fake_harvest(proj, ep, model_name=None):
        harvested.append(ep)
        return [{"term": "Starship", "translation": "Αστρόπλοιο"}]

    with patch("services.term_harvester.harvest_terms_for_episode", side_effect=fake_harvest):
        await projects_router.harvest_project_terms_endpoint(project, request=None)
    assert harvested == ["S01E01"]

    # 4. _queue_episodes_with_gaps queues legacy partial S01E01
    enqueued = []
    fake_service = MagicMock()
    fake_service.enqueue_target_project.side_effect = lambda p, eps, prio, **kw: (
        enqueued.extend(eps) or {"enqueued_count": len(eps)}
    )
    job_id = create_job("translate_missing", project_name=project)
    with patch("services.agent_task_service.agent_task_service", fake_service):
        projects_router._queue_episodes_with_gaps(job_id, project)
    assert enqueued == ["S01E01"]

    # 5. _process_targeted_retranslation scans legacy S01E01
    loaded = []
    real_load = storage.load_episode
    monkeypatch.setattr(storage, "load_episode", lambda p, e: (loaded.append(e) or real_load(p, e)))
    job_id_tgt = create_job("targeted_retranslation", project_name=project)
    with patch("services.translation.batch_runner.create_translation_pipeline", return_value=MagicMock()):
        await batch_runner._process_targeted_retranslation(
            job_id_tgt, project, ["NoMatchTerm"], model="gemini-2.5-flash"
        )
    assert loaded == ["S01E01"]


# ---------------------------------------------------------------------------
# 4. Guardrail: check_missing_translations still scans untranslated episodes
# ---------------------------------------------------------------------------


def test_check_missing_translations_still_scans_untranslated_episodes(project):
    storage.save_episode(project, "S01E01", _translated_cues(), {"translated": True, "line_count": 2})
    storage.save_episode(project, "S01E02", _untranslated_cues(), {"translated": False, "line_count": 2})

    res = projects_router.check_missing_translations(project)

    assert res["total_missing"] == 2
    assert [r["episode_name"] for r in res["results"]] == ["S01E02"]
