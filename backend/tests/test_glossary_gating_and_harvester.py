"""
Unit and integration tests for gating redundant glossary calls and hardening term harvesting.

Covers:
1. Worker skips harvest_terms_for_episode() when new_terms_suggest_enabled=False.
2. Worker skips harvest_terms_for_episode() and logs skip reason when project glossary meets/exceeds maturity cap.
3. term_harvester.py honors optional max_existing_terms, removes the 100-term exclusion slice, and passes
   HarvestedTermsResponse as response_schema when structured output is enabled.
4. _process_batch_translation() decouples enhance_glossary_flag from per-scene CartographerAgent execution,
   building a bare TranslatorAgent by default when context_cache_enabled=False.
5. Manual glossary harvest endpoints continue to harvest terms regardless of the automatic maturity cap.
"""

import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.adk.agents import Agent, SequentialAgent

from utils import storage
from utils.jobs_manager import JobStatus, jobs
from utils.storage_modules import atomic_io, episode_store, project_store
from services import term_harvester


@pytest.fixture(autouse=True)
def isolated_storage(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = tmp_path / "config.json"

    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(atomic_io, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(project_store, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(episode_store, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(storage, "CONFIG_FILE", cfg_file)
    storage.save_global_config({
        "translation_engine": "model",
        "structured_output_enabled": True,
        "glossary_harvest_max_terms": 150,
    })
    yield projects_dir


def _setup_worker_episode(tmp_path, project_name: str, episode_name: str, glossary_terms):
    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "show_name": project_name,
            "settings": {"translation_model": "gemini-2.5-flash"},
            "glossary": {"terms": glossary_terms},
        },
    )
    media_file = tmp_path / f"{project_name}.{episode_name}.mkv"
    media_file.touch()
    storage.save_original_subtitle(
        project_name,
        episode_name,
        "1\n00:00:01,000 --> 00:00:02,000\nHello world\n",
        filename=f"{project_name}.{episode_name}.en.srt",
    )
    storage.save_episode(
        project_name,
        episode_name,
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello world", "translated": ""}],
        {"arr_media_path": str(media_file), "arr_source": True, "has_source_sub": True, "line_count": 1},
    )


def _make_fake_translate(project_name: str):
    async def fake_translate(*args, **kwargs):
        ep_name = kwargs["episode_name"]
        ep_meta = storage.load_episode_metadata(project_name, ep_name) or {}
        ep_meta["translated"] = True
        storage.save_episode(
            project_name,
            ep_name,
            [
                {
                    "id": "1",
                    "timecode": "00:00:01,000 --> 00:00:02,000",
                    "original": "Hello world",
                    "translated": "Γεια σου κόσμε",
                    "translations": {"el": "Γεια σου κόσμε"},
                }
            ],
            ep_meta,
        )
        return True

    return fake_translate


@pytest.mark.asyncio
async def test_worker_skips_harvest_when_new_terms_suggest_disabled(tmp_path, monkeypatch):
    from services.worker.translation_item_worker import process_translation_item

    project_name = "SuggestDisabledShow"
    episode_name = "S01E01"
    _setup_worker_episode(
        tmp_path,
        project_name,
        episode_name,
        glossary_terms=[{"term": "Stark", "translation": "Σταρκ"}],
    )

    mock_harvest = AsyncMock(return_value=[{"term": "ShouldNotRun", "translation": "Όχι"}])
    monkeypatch.setattr("services.worker.translation_item_worker.translate_episode_atomic", _make_fake_translate(project_name))
    monkeypatch.setattr("services.project_bootstrap.ensure_project_context", AsyncMock(return_value=({"terms": []}, "")))
    monkeypatch.setattr("services.term_harvester.harvest_terms_for_episode", mock_harvest)
    monkeypatch.setattr("adk_config.adk_session_manager.update_glossary", AsyncMock())

    item = {
        "id": 501,
        "project_name": project_name,
        "episode_name": episode_name,
        "attempts": 0,
        "options": {"enhance_glossary": True},
    }
    await process_translation_item(
        queue=MagicMock(),
        item=item,
        global_config={"new_terms_suggest_enabled": False, "glossary_harvest_max_terms": 150},
    )

    mock_harvest.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_skips_harvest_when_glossary_meets_maturity_cap_and_logs_reason(tmp_path, monkeypatch, caplog):
    from services.worker.translation_item_worker import process_translation_item

    project_name = "MatureGlossaryShow"
    episode_name = "S05E01"
    mature_terms = [{"term": f"Term_{i:03d}", "translation": f"Όρος_{i:03d}"} for i in range(5)]
    _setup_worker_episode(tmp_path, project_name, episode_name, glossary_terms=mature_terms)

    mock_harvest = AsyncMock(return_value=[{"term": "ShouldNotRun", "translation": "Όχι"}])
    monkeypatch.setattr("services.worker.translation_item_worker.translate_episode_atomic", _make_fake_translate(project_name))
    monkeypatch.setattr("services.project_bootstrap.ensure_project_context", AsyncMock(return_value=({"terms": mature_terms}, "")))
    monkeypatch.setattr("services.term_harvester.harvest_terms_for_episode", mock_harvest)
    monkeypatch.setattr("adk_config.adk_session_manager.update_glossary", AsyncMock())

    item = {
        "id": 502,
        "project_name": project_name,
        "episode_name": episode_name,
        "attempts": 0,
        "options": {"enhance_glossary": True},
    }
    with caplog.at_level(logging.INFO):
        await process_translation_item(
            queue=MagicMock(),
            item=item,
            global_config={"new_terms_suggest_enabled": True, "glossary_harvest_max_terms": 5},
        )

    mock_harvest.assert_not_awaited()
    assert any("maturity cap (5)" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_worker_runs_harvest_when_below_maturity_cap_or_cap_disabled(tmp_path, monkeypatch):
    from services.worker.translation_item_worker import process_translation_item

    project_name = "GrowingGlossaryShow"
    episode_name = "S01E02"
    terms = [{"term": f"Term_{i:03d}", "translation": f"Όρος_{i:03d}"} for i in range(5)]
    _setup_worker_episode(tmp_path, project_name, episode_name, glossary_terms=terms)

    mock_harvest = AsyncMock(return_value=[])
    monkeypatch.setattr("services.worker.translation_item_worker.translate_episode_atomic", _make_fake_translate(project_name))
    monkeypatch.setattr("services.project_bootstrap.ensure_project_context", AsyncMock(return_value=({"terms": terms}, "")))
    monkeypatch.setattr("services.term_harvester.harvest_terms_for_episode", mock_harvest)
    monkeypatch.setattr("adk_config.adk_session_manager.update_glossary", AsyncMock())

    # Below cap (5 < 10) -> harvests
    item1 = {
        "id": 503,
        "project_name": project_name,
        "episode_name": episode_name,
        "attempts": 0,
        "options": {"enhance_glossary": True},
    }
    await process_translation_item(
        queue=MagicMock(),
        item=item1,
        global_config={"new_terms_suggest_enabled": True, "glossary_harvest_max_terms": 10},
    )
    assert mock_harvest.await_count == 1

    # Cap disabled (0) -> harvests on another episode
    episode_name_2 = "S01E03"
    media_file_2 = tmp_path / f"{project_name}.{episode_name_2}.mkv"
    media_file_2.touch()
    storage.save_original_subtitle(
        project_name,
        episode_name_2,
        "1\n00:00:01,000 --> 00:00:02,000\nHello again\n",
        filename=f"{project_name}.{episode_name_2}.en.srt",
    )
    storage.save_episode(
        project_name,
        episode_name_2,
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello again", "translated": ""}],
        {"arr_media_path": str(media_file_2), "arr_source": True, "has_source_sub": True, "line_count": 1},
    )
    item2 = {
        "id": 504,
        "project_name": project_name,
        "episode_name": episode_name_2,
        "attempts": 0,
        "options": {"enhance_glossary": True},
    }
    await process_translation_item(
        queue=MagicMock(),
        item=item2,
        global_config={"new_terms_suggest_enabled": True, "glossary_harvest_max_terms": 0},
    )
    assert mock_harvest.await_count == 2


@pytest.mark.asyncio
async def test_harvest_terms_from_lines_includes_over_100_existing_terms_and_passes_response_schema():
    existing_terms = [{"term": f"ExistingTerm_{i:03d}", "translation": f"Όρος_{i:03d}"} for i in range(135)]
    existing_glossary = {"terms": existing_terms}

    mock_resp = json.dumps({
        "discovered_terms": [
            {
                "term": "Valyria",
                "translation": "Βαλύρια",
                "type": "location",
                "gender": "feminine",
                "description": "Ancient freehold",
                "context_snippet": "We sailed past Valyria.",
                "confidence": 0.96,
            }
        ]
    })

    with patch("adk_agents.llm_factory.generate", new_callable=AsyncMock) as mock_gen:
        mock_gen.return_value = mock_resp
        discovered = await term_harvester.harvest_terms_from_lines(
            source_lines=["We sailed past Valyria."],
            target_lines=["Περάσαμε από τη Βαλύρια."],
            target_language="Greek",
            existing_glossary=existing_glossary,
            model_name="gemini-2.5-flash-lite",
        )

    assert len(discovered) == 1
    assert discovered[0]["term"] == "Valyria"
    mock_gen.assert_awaited_once()
    call_kwargs = mock_gen.call_args.kwargs
    prompt = call_kwargs["prompt"]

    # Every one of the 135 existing terms (past the old 100-item slice) must appear in the prompt
    for i in range(135):
        assert f"existingterm_{i:03d}" in prompt

    # Pydantic response_schema must be passed when structured output is enabled
    assert call_kwargs["response_schema"] is term_harvester.HarvestedTermsResponse
    assert call_kwargs["role"] == "glossary"


@pytest.mark.asyncio
async def test_harvest_terms_from_lines_omits_response_schema_when_structured_output_disabled():
    storage.save_global_config({
        "translation_engine": "model",
        "structured_output_enabled": False,
    })

    with patch("adk_agents.llm_factory.generate", new_callable=AsyncMock) as mock_gen:
        mock_gen.return_value = json.dumps({"discovered_terms": []})
        await term_harvester.harvest_terms_from_lines(
            source_lines=["Enter Rivendell."],
            target_lines=["Μπες στο Ρίβεντελ."],
            target_language="Greek",
            existing_glossary={"terms": []},
            model_name="gemini-2.5-flash-lite",
        )

    mock_gen.assert_awaited_once()
    assert mock_gen.call_args.kwargs["response_schema"] is None


@pytest.mark.asyncio
async def test_harvest_terms_from_lines_and_for_episode_respect_explicit_max_existing_terms():
    existing_glossary = {
        "terms": [{"term": f"Known_{i}", "translation": f"Γνωστό_{i}"} for i in range(10)]
    }
    with patch("adk_agents.llm_factory.generate", new_callable=AsyncMock) as mock_gen:
        res = await term_harvester.harvest_terms_from_lines(
            source_lines=["Enter Mordor."],
            target_lines=["Μπες στη Μόρντορ."],
            existing_glossary=existing_glossary,
            max_existing_terms=10,
        )
    assert res == []
    mock_gen.assert_not_awaited()

    project_name = "CappedEpisodeProject"
    storage.create_project(
        project_name,
        {"target_language": "Greek", "glossary": existing_glossary},
    )
    storage.save_episode(
        project_name,
        "S01E01",
        [{"index": 1, "original": "Enter Mordor.", "translated": "Μπες στη Μόρντορ."}],
    )
    with patch("adk_agents.llm_factory.generate", new_callable=AsyncMock) as mock_gen:
        res = await term_harvester.harvest_terms_for_episode(
            project_name,
            "S01E01",
            max_existing_terms=10,
        )
    assert res == []
    mock_gen.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_translation_uncached_enhance_glossary_builds_bare_translator_and_zero_cartographer_calls(monkeypatch):
    from services.translation import batch_runner

    project_name = "UncachedBatchShow"
    episode_name = "S01E01"
    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "show_name": project_name,
            "settings": {"translation_model": "gemini-2.5-flash"},
            "glossary": {"terms": [{"term": "Hogwarts", "translation": "Χόγκουαρτς"}]},
        },
    )
    storage.save_episode(
        project_name,
        episode_name,
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Welcome to Hogwarts.", "translated": ""}],
        {"translated": False},
    )
    storage.save_global_config({
        "translation_engine": "model",
        "context_cache_enabled": False,
        "episode_request_mode": "scenes",
    })

    captured_agents = []

    async def fake_translate_atomic(**kwargs):
        captured_agents.append(kwargs["shared_agent"])
        return True

    cartographer_spy = MagicMock(side_effect=AssertionError("CartographerAgent should not be created"))
    monkeypatch.setattr("adk_agents.translation_pipeline.create_cartographer_agent", cartographer_spy)
    monkeypatch.setattr(batch_runner, "_translate_episode_atomic", fake_translate_atomic)

    job_id = "batch_no_cartographer_job"
    jobs[job_id] = JobStatus(id=job_id, status="pending", progress=0.0, message="", logs=[])

    await batch_runner._process_batch_translation(
        job_id=job_id,
        project_name=project_name,
        episode_names=[episode_name],
        model="gemini-2.5-flash",
        enhance_glossary_flag=True,
        is_simple_pipeline=False,
    )

    cartographer_spy.assert_not_called()
    assert len(captured_agents) == 1
    assert isinstance(captured_agents[0], Agent)
    assert not isinstance(captured_agents[0], SequentialAgent)
    assert captured_agents[0].name == "TranslatorAgent"


@pytest.mark.asyncio
async def test_batch_translation_bootstrap_refresh_also_skips_cartographer_by_default(monkeypatch):
    from services.translation import batch_runner

    project_name = "BootstrapBatchShow"
    episode_name = "S01E01"
    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "show_name": project_name,
            "settings": {"translation_model": "gemini-2.5-flash"},
            "glossary": {"terms": []},
        },
    )
    storage.save_episode(
        project_name,
        episode_name,
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Welcome to Hogwarts.", "translated": ""}],
        {"translated": False},
    )

    captured_agents = []

    async def fake_translate_atomic(**kwargs):
        captured_agents.append(kwargs["shared_agent"])
        return True

    async def fake_ensure_context(*args, **kwargs):
        return {"terms": [{"term": "Hogwarts", "translation": "Χόγκουαρτς"}]}, "Fantasy school"

    cartographer_spy = MagicMock(side_effect=AssertionError("CartographerAgent should not be created"))
    monkeypatch.setattr("adk_agents.translation_pipeline.create_cartographer_agent", cartographer_spy)
    monkeypatch.setattr("services.project_bootstrap.ensure_project_context", fake_ensure_context)
    monkeypatch.setattr(batch_runner, "_translate_episode_atomic", fake_translate_atomic)

    job_id = "batch_bootstrap_no_cartographer_job"
    jobs[job_id] = JobStatus(id=job_id, status="pending", progress=0.0, message="", logs=[])

    await batch_runner._process_batch_translation(
        job_id=job_id,
        project_name=project_name,
        episode_names=[episode_name],
        model="gemini-2.5-flash",
        enhance_glossary_flag=True,
        is_simple_pipeline=False,
    )

    cartographer_spy.assert_not_called()
    assert len(captured_agents) == 1
    assert isinstance(captured_agents[0], Agent)
    assert captured_agents[0].name == "TranslatorAgent"


@pytest.mark.asyncio
async def test_manual_glossary_endpoints_harvest_regardless_of_maturity_cap():
    from routers.projects import (
        HarvestTermsRequest,
        harvest_episode_terms_endpoint,
        harvest_project_terms_endpoint,
    )

    # Set a very low automatic maturity cap (2) while project has 10 terms
    storage.save_global_config({
        "translation_engine": "model",
        "structured_output_enabled": True,
        "glossary_harvest_max_terms": 2,
    })

    project_name = "ManualHarvestMatureShow"
    episode_name = "S01E01"
    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "glossary": {
                "terms": [{"term": f"Known_{i}", "translation": f"Γνωστό_{i}"} for i in range(10)]
            },
        },
    )
    storage.save_episode(
        project_name,
        episode_name,
        [{"index": 1, "original": "Enter Winterfell.", "translated": "Μπες στο Γουίντερφελ."}],
    )

    mock_resp = json.dumps({
        "discovered_terms": [
            {"term": "Winterfell", "translation": "Γουίντερφελ", "type": "location"}
        ]
    })

    with patch("adk_agents.llm_factory.generate", new_callable=AsyncMock) as mock_gen:
        mock_gen.return_value = mock_resp
        ep_res = await harvest_episode_terms_endpoint(project_name, episode_name, HarvestTermsRequest())
        proj_res = await harvest_project_terms_endpoint(
            project_name,
            HarvestTermsRequest(episode_names=[episode_name]),
        )

    assert len(ep_res["terms"]) == 1
    assert ep_res["terms"][0]["term"] == "Winterfell"
    assert ep_res["terms"][0]["context_snippet"] == "Enter Winterfell."
    assert len(proj_res["terms"]) == 1
    assert proj_res["terms"][0]["term"] == "Winterfell"
    assert mock_gen.await_count == 2


@pytest.mark.asyncio
async def test_harvest_instruction_omits_greek_rule_and_schema_prose_and_attaches_local_snippet():
    assert "context_snippet" not in term_harvester.HarvestedTerm.model_fields

    # 1. Non-Greek with structured output enabled: omits Greek tonos rule and duplicate schema prose
    storage.save_global_config({
        "translation_engine": "model",
        "structured_output_enabled": True,
    })
    mock_resp = json.dumps({
        "discovered_terms": [
            {
                "term": "Rivendell",
                "translation": "Rivendel",
                "type": "location",
                "gender": "n/a",
                "description": "Elven refuge",
                "confidence": 0.95,
            }
        ]
    })
    with patch("adk_agents.llm_factory.generate", new_callable=AsyncMock) as mock_gen:
        mock_gen.return_value = mock_resp
        discovered = await term_harvester.harvest_terms_from_lines(
            source_lines=["We ride to RIVENDELL at dawn."],
            target_lines=["Cabalgamos a Rivendel al amanecer."],
            target_language="Spanish",
            existing_glossary={"terms": []},
            model_name="gemini-2.5-flash-lite",
        )

    assert len(discovered) == 1
    assert discovered[0]["context_snippet"] == "We ride to RIVENDELL at dawn."
    sys_inst_es = mock_gen.call_args.kwargs["system_instruction"]
    assert "τόνος" not in sys_inst_es
    assert "Greek" not in sys_inst_es
    assert "For each term, output:" not in sys_inst_es
    assert '"discovered_terms"' not in sys_inst_es
    assert "context_snippet" not in sys_inst_es

    # 2. Greek with structured output disabled: includes Greek tonos rule and lean JSON schema (without context_snippet)
    storage.save_global_config({
        "translation_engine": "model",
        "structured_output_enabled": False,
    })
    with patch("adk_agents.llm_factory.generate", new_callable=AsyncMock) as mock_gen:
        mock_gen.return_value = json.dumps({"discovered_terms": []})
        await term_harvester.harvest_terms_from_lines(
            source_lines=["Tanjiro drew his blade."],
            target_lines=["Ο Τάντζιρο έβγαλε το σπαθί του."],
            target_language="Greek",
            existing_glossary={"terms": []},
            model_name="gemini-2.5-flash-lite",
        )

    sys_inst_el = mock_gen.call_args.kwargs["system_instruction"]
    assert "τόνος" in sys_inst_el
    assert "For each term, output:" in sys_inst_el
    assert '"discovered_terms"' in sys_inst_el
    assert "context_snippet" not in sys_inst_el

