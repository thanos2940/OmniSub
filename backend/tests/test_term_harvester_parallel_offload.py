"""Regression tests for offloaded storage I/O and bounded parallel term harvesting."""

import asyncio
import json
import threading
import time
from unittest.mock import patch

import pytest

from routers import projects as projects_router
from routers.schemas import HarvestTermsRequest
from services import term_harvester
from utils import storage


def _make_translated_cues(tag: str) -> list[dict]:
    return [
        {
            "index": 1,
            "original": f"Welcome to {tag} Citadel.",
            "translated": f"Καλώς ήρθατε στην Ακρόπολη {tag}.",
        },
        {
            "index": 2,
            "original": f"Speak with Captain {tag}.",
            "translated": f"Μίλα με τον Καπετάνιο {tag}.",
        },
    ]


def _setup_project(tmp_path, monkeypatch, project_name: str, episode_count: int = 5) -> list[str]:
    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path)
    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "ExistingHero", "translation": "ΥπάρχωνΉρωας"}]},
        },
    )
    ep_names = [f"S01E{i:02d}" for i in range(1, episode_count + 1)]
    for ep in ep_names:
        storage.save_episode(
            project_name,
            ep,
            _make_translated_cues(ep),
            {"translated": True, "line_count": 2},
        )
    return ep_names


@pytest.mark.asyncio
async def test_explicit_project_harvest_offloads_reads_reuses_metadata_and_runs_bounded_parallel(
    tmp_path, monkeypatch
):
    project_name = "ParallelExplicitShow"
    ep_names = _setup_project(tmp_path, monkeypatch, project_name, episode_count=5)

    loop_thread_id = threading.get_ident()
    meta_threads = []
    ep_read_log = []

    orig_load_meta = storage.load_resolved_project_metadata
    orig_load_ep = storage.load_episode_data

    def tracked_meta(proj):
        meta_threads.append(threading.get_ident())
        return orig_load_meta(proj)

    def tracked_ep(proj, ep):
        ep_read_log.append((ep, threading.get_ident()))
        return orig_load_ep(proj, ep)

    monkeypatch.setattr(storage, "load_resolved_project_metadata", tracked_meta)
    monkeypatch.setattr(storage, "load_episode_data", tracked_ep)

    in_flight = 0
    max_in_flight = 0
    # Make later episodes finish faster than earlier ones to verify episode-order deduplication.
    delays_by_ep = {
        "S01E01": 0.14,
        "S01E02": 0.12,
        "S01E03": 0.08,
        "S01E04": 0.06,
        "S01E05": 0.04,
    }

    async def fake_generate(*args, **kwargs):
        nonlocal in_flight, max_in_flight
        prompt = kwargs.get("prompt", "")
        ep_tag = next(ep for ep in ep_names if ep in prompt)
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(delays_by_ep[ep_tag])
        finally:
            in_flight -= 1
        return json.dumps(
            {
                "discovered_terms": [
                    {"term": f"Unique_{ep_tag}", "translation": f"Μοναδικό_{ep_tag}", "type": "location"},
                    {"term": "SharedRelic", "translation": f"Κειμήλιο_{ep_tag}", "type": "object"},
                ]
            }
        )

    with (
        patch("services.agy_llm.agent_mode", return_value=False),
        patch("adk_agents.llm_factory.generate", side_effect=fake_generate),
    ):
        t0 = time.perf_counter()
        res = await projects_router.harvest_project_terms_endpoint(
            project_name,
            HarvestTermsRequest(episode_names=ep_names),
        )
        elapsed = time.perf_counter() - t0

    # 1 metadata read + K episode reads, all off the event loop
    assert len(meta_threads) == 1
    assert meta_threads[0] != loop_thread_id
    assert len(ep_read_log) == len(ep_names)
    assert all(tid != loop_thread_id for _, tid in ep_read_log)
    assert sorted(ep for ep, _ in ep_read_log) == ep_names

    # Bounded parallel execution: overlapped (faster than sequential sum 0.44s) and <= semaphore cap (3)
    assert 1 < max_in_flight <= projects_router.HARVEST_PROJECT_MAX_CONCURRENCY
    assert elapsed < sum(delays_by_ep.values()) * 0.75

    # Deterministic episode order and first-seen deduplication (SharedRelic comes from S01E01)
    terms = res["terms"]
    assert [t["term"] for t in terms] == [
        "Unique_S01E01",
        "SharedRelic",
        "Unique_S01E02",
        "Unique_S01E03",
        "Unique_S01E04",
        "Unique_S01E05",
    ]
    shared = next(t for t in terms if t["term"] == "SharedRelic")
    assert shared["translation"] == "Κειμήλιο_S01E01"


@pytest.mark.asyncio
async def test_auto_select_project_harvest_offloads_reads_with_zero_duplicate_episode_reads(
    tmp_path, monkeypatch
):
    project_name = "ParallelAutoSelectShow"
    ep_names = _setup_project(tmp_path, monkeypatch, project_name, episode_count=5)

    loop_thread_id = threading.get_ident()
    meta_threads = []
    list_threads = []
    ep_read_log = []

    orig_load_meta = storage.load_resolved_project_metadata
    orig_list_eps = storage.list_translated_episodes
    orig_load_ep = storage.load_episode_data

    def tracked_meta(proj):
        meta_threads.append(threading.get_ident())
        return orig_load_meta(proj)

    def tracked_list(proj):
        list_threads.append(threading.get_ident())
        return orig_list_eps(proj)

    def tracked_ep(proj, ep):
        ep_read_log.append((ep, threading.get_ident()))
        return orig_load_ep(proj, ep)

    monkeypatch.setattr(storage, "load_resolved_project_metadata", tracked_meta)
    monkeypatch.setattr(storage, "list_translated_episodes", tracked_list)
    monkeypatch.setattr(storage, "load_episode_data", tracked_ep)

    in_flight = 0
    max_in_flight = 0

    async def fake_generate(*args, **kwargs):
        nonlocal in_flight, max_in_flight
        prompt = kwargs.get("prompt", "")
        ep_tag = next(ep for ep in ep_names if ep in prompt)
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.10)
        finally:
            in_flight -= 1
        return json.dumps(
            {
                "discovered_terms": [
                    {"term": f"Auto_{ep_tag}", "translation": f"Αυτόματο_{ep_tag}", "type": "character"},
                ]
            }
        )

    with (
        patch("services.agy_llm.agent_mode", return_value=False),
        patch("adk_agents.llm_factory.generate", side_effect=fake_generate),
    ):
        t0 = time.perf_counter()
        res = await projects_router.harvest_project_terms_endpoint(project_name, request=None)
        elapsed = time.perf_counter() - t0

    # 1 metadata read, 1 list_translated_episodes, 3 episode reads (no duplicate second read), all off-loop
    assert len(meta_threads) == 1
    assert meta_threads[0] != loop_thread_id
    assert len(list_threads) == 1
    assert list_threads[0] != loop_thread_id
    assert [ep for ep, _ in ep_read_log] == ["S01E01", "S01E02", "S01E03"]
    assert all(tid != loop_thread_id for _, tid in ep_read_log)

    # All 3 selected episodes run in parallel (~0.10s instead of ~0.30s sequential)
    assert max_in_flight == 3
    assert elapsed < 0.25
    assert [t["term"] for t in res["terms"]] == ["Auto_S01E01", "Auto_S01E02", "Auto_S01E03"]


@pytest.mark.asyncio
async def test_single_episode_harvest_offloads_storage_reads_with_backward_compatible_signature(
    tmp_path, monkeypatch
):
    project_name = "SingleEpisodeOffloadShow"
    _setup_project(tmp_path, monkeypatch, project_name, episode_count=1)

    loop_thread_id = threading.get_ident()
    meta_threads = []
    ep_threads = []

    orig_load_meta = storage.load_resolved_project_metadata
    orig_load_ep = storage.load_episode_data

    monkeypatch.setattr(
        storage,
        "load_resolved_project_metadata",
        lambda proj: (meta_threads.append(threading.get_ident()) or orig_load_meta(proj)),
    )
    monkeypatch.setattr(
        storage,
        "load_episode_data",
        lambda proj, ep: (ep_threads.append(threading.get_ident()) or orig_load_ep(proj, ep)),
    )

    async def fake_generate(*args, **kwargs):
        return json.dumps(
            {"discovered_terms": [{"term": "SoloTerm", "translation": "ΜόνοςΌρος", "type": "other"}]}
        )

    with (
        patch("services.agy_llm.agent_mode", return_value=False),
        patch("adk_agents.llm_factory.generate", side_effect=fake_generate),
    ):
        # Direct 3-arg call (same signature used by worker and unit tests)
        direct_terms = await term_harvester.harvest_terms_for_episode(project_name, "S01E01", None)
        # Single-episode endpoint
        ep_res = await projects_router.harvest_episode_terms_endpoint(project_name, "S01E01", request=None)

    assert len(direct_terms) == 1
    assert direct_terms[0]["term"] == "SoloTerm"
    assert len(ep_res["terms"]) == 1
    assert ep_res["terms"][0]["term"] == "SoloTerm"
    assert len(meta_threads) == 2 and all(tid != loop_thread_id for tid in meta_threads)
    assert len(ep_threads) == 2 and all(tid != loop_thread_id for tid in ep_threads)
