"""
Regression tests for offloading synchronous disk/SQLite I/O in atomic_runner and batch_runner,
mid-reset cancellation, and thread-safe concurrent project-level writes.
"""

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from services.translation.atomic_runner import _translate_episode_atomic
from services.translation.batch_runner import _process_batch_translation
from utils import metadata_index, paths, storage
from utils.episode_summaries import EpisodeSummaryManager
from utils.jobs_manager import create_job, jobs
from utils.translation_queue import TranslationQueue


@pytest.fixture
def isolated_runner_env(tmp_path, monkeypatch):
    """Set up isolated projects directory and SQLite metadata/queue DB."""
    db_file = tmp_path / "runner_offload.db"
    data_dir = tmp_path / "data"
    projects_dir = tmp_path / "projects"
    data_dir.mkdir(parents=True, exist_ok=True)
    projects_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(paths, "DB_FILE", db_file)
    monkeypatch.setattr(paths, "DATA_DIR", data_dir)
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(metadata_index, "DB_FILE", db_file)
    monkeypatch.setattr("utils.translation_queue.DB_FILE", db_file)
    metadata_index._init()
    TranslationQueue(db_file)
    return projects_dir, db_file, tmp_path


async def _measure_max_stall_ms(coro, tick_seconds: float = 0.01) -> float:
    """Run ``coro`` alongside a 10ms asyncio heartbeat and return peak event-loop stall in ms."""
    stalls_ms = []
    done = False

    async def _heartbeat():
        last = time.perf_counter()
        while not done:
            await asyncio.sleep(tick_seconds)
            now = time.perf_counter()
            stalls_ms.append(max(0.0, (now - last - tick_seconds) * 1000.0))
            last = now

    hb = asyncio.create_task(_heartbeat())
    try:
        await coro
    finally:
        done = True
        await hb

    return max(stalls_ms) if stalls_ms else 0.0


@pytest.mark.asyncio
async def test_batch_translation_force_reset_no_event_loop_stall_and_single_stats_update(
    isolated_runner_env,
):
    """force=True reset across 20 episodes keeps peak 10ms heartbeat stall < 20ms
    and calls update_project_stats_on_change exactly once after the loop."""
    project_name = "BatchResetShow"
    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "glossary": {"terms": [{"original": "Hero", "translated": "Ήρωας"}]},
            "context_guide": "Action anime.",
        },
    )

    episode_names = [f"S01E{i:02d}" for i in range(1, 21)]
    for ep_name in episode_names:
        cues = [
            {
                "id": "1",
                "start": "00:00:01,000",
                "end": "00:00:02,000",
                "original": f"Line {ep_name}",
                "translated": f"Γραμμή {ep_name}",
                "translations": {"el": f"Γραμμή {ep_name}"},
            }
        ]
        storage.save_episode(
            project_name,
            ep_name,
            cues,
            {"translated": True, "translation_status": "completed", "line_count": 1},
            update_stats=False,
        )
        cp_path = storage.episode_dir(project_name, ep_name) / "checkpoint.json"
        cp_path.write_text('{"entries": {}}', encoding="utf-8")

    storage.update_project_stats_on_change(project_name)
    assert storage.load_project_metadata(project_name).get("arr_translated_episodes") == 20

    orig_save_episode = storage.save_episode
    orig_update_stats = storage.update_project_stats_on_change
    save_update_stats_flags = []
    stats_calls = 0

    def _slow_save_episode(proj, ep, data, metadata=None, update_stats=True):
        save_update_stats_flags.append(update_stats)
        time.sleep(0.015)
        return orig_save_episode(proj, ep, data, metadata, update_stats=update_stats)

    def _spy_update_stats(proj):
        nonlocal stats_calls
        stats_calls += 1
        time.sleep(0.03)
        return orig_update_stats(proj)

    async def _noop_translate(**kwargs):
        return True

    job_id = create_job("batch_reset_test")

    with patch.object(storage, "save_episode", side_effect=_slow_save_episode), \
         patch.object(storage, "update_project_stats_on_change", side_effect=_spy_update_stats), \
         patch("services.translation.batch_runner.create_translation_pipeline", return_value=object()), \
         patch("services.translation.batch_runner._translate_episode_atomic", side_effect=_noop_translate):
        max_stall_ms = await _measure_max_stall_ms(
            _process_batch_translation(
                job_id=job_id,
                project_name=project_name,
                episode_names=episode_names,
                model="gemini-2.5-flash",
                enhance_glossary_flag=False,
                force=True,
            ),
            tick_seconds=0.01,
        )

    assert max_stall_ms < 20.0, f"Event loop stalled for {max_stall_ms:.2f}ms during force=True batch reset"
    assert len(save_update_stats_flags) == 20
    assert all(flag is False for flag in save_update_stats_flags)
    assert stats_calls == 1
    assert jobs[job_id].status == "completed"
    assert storage.load_project_metadata(project_name).get("arr_translated_episodes") == 0

    for ep_name in episode_names:
        ep_data = storage.load_episode(project_name, ep_name)
        assert "translated" not in ep_data["data"][0]
        assert "el" not in (ep_data["data"][0].get("translations") or {})
        assert not (storage.episode_dir(project_name, ep_name) / "checkpoint.json").exists()


@pytest.mark.asyncio
async def test_batch_translation_force_reset_cancellation_stops_mid_loop(isolated_runner_env):
    """Cancelling a job during the force=True reset loop stops resetting further episodes
    and marks the job cancelled."""
    project_name = "CancelResetShow"
    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "glossary": {"terms": [{"original": "Hero", "translated": "Ήρωας"}]},
            "context_guide": "Drama.",
        },
    )

    episode_names = [f"S01E{i:02d}" for i in range(1, 11)]
    for ep_name in episode_names:
        storage.save_episode(
            project_name,
            ep_name,
            [
                {
                    "id": "1",
                    "start": "00:00:01,000",
                    "end": "00:00:02,000",
                    "original": f"Line {ep_name}",
                    "translated": f"Γραμμή {ep_name}",
                    "translations": {"el": f"Γραμμή {ep_name}"},
                }
            ],
            {"translated": True, "translation_status": "completed", "line_count": 1},
            update_stats=False,
        )

    job_id = create_job("batch_cancel_reset_test")
    orig_save_episode = storage.save_episode
    reset_episodes = []
    translate_called = False

    def _cancel_after_two(proj, ep, data, metadata=None, update_stats=True):
        reset_episodes.append(ep)
        res = orig_save_episode(proj, ep, data, metadata, update_stats=update_stats)
        if len(reset_episodes) == 2:
            jobs[job_id].cancelled = True
        return res

    async def _fail_if_called(**kwargs):
        nonlocal translate_called
        translate_called = True
        return True

    with patch.object(storage, "save_episode", side_effect=_cancel_after_two), \
         patch("services.translation.batch_runner.create_translation_pipeline", return_value=object()), \
         patch("services.translation.batch_runner._translate_episode_atomic", side_effect=_fail_if_called):
        await _process_batch_translation(
            job_id=job_id,
            project_name=project_name,
            episode_names=episode_names,
            model="gemini-2.5-flash",
            enhance_glossary_flag=False,
            force=True,
        )

    assert jobs[job_id].status == "cancelled"
    assert reset_episodes == ["S01E01", "S01E02"]
    assert not translate_called

    # Unreset episodes still retain their original translations
    ep3_meta = storage.load_episode_metadata(project_name, "S01E03")
    assert ep3_meta["translated"] is True
    ep3_data = storage.load_episode(project_name, "S01E03")
    assert ep3_data["data"][0]["translated"] == "Γραμμή S01E03"


@pytest.mark.asyncio
async def test_concurrent_atomic_runner_preflight_and_postflight_no_event_loop_stall(
    isolated_runner_env,
):
    """Four concurrent _translate_episode_atomic runs with simulated disk/SQLite latency
    in preflight, cancellation check, and postflight keep 10ms heartbeat stall < 20ms."""
    project_name = "ConcurrentAtomicShow"
    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "glossary": {"terms": [{"original": "Hero", "translated": "Ήρωας"}]},
            "context_guide": "Sci-fi series.",
        },
    )

    # Seed a prior episode summary so preflight get_previous_summaries reads from disk
    summary_mgr = EpisodeSummaryManager(project_name)
    summary_mgr.save_summary("S01E00", "Prologue summary.")

    episode_names = [f"S01E0{i}" for i in range(1, 5)]
    for ep_name in episode_names:
        storage.save_episode(
            project_name,
            ep_name,
            [
                {
                    "id": "1",
                    "start": "00:00:01,000",
                    "end": "00:00:02,000",
                    "original": f"Hello from {ep_name}",
                    "translated": f"Γεια από {ep_name}",
                    "translations": {"el": f"Γεια από {ep_name}"},
                }
            ],
            {"translated": False, "translation_status": "pending", "line_count": 1},
            update_stats=False,
        )
        cp_path = storage.episode_dir(project_name, ep_name) / "checkpoint.json"
        cp_path.write_text(json.dumps({"version": 2, "entries": {}}), encoding="utf-8")

    orig_load_ep = storage.load_episode
    orig_save_ep = storage.save_episode
    orig_save_ep_meta = storage.save_episode_metadata
    orig_get_prev = EpisodeSummaryManager.get_previous_summaries
    orig_save_summary = EpisodeSummaryManager.save_summary
    orig_get_item = TranslationQueue.get_item

    calls = {
        "load_episode": 0,
        "save_episode": 0,
        "save_episode_metadata": 0,
        "get_previous_summaries": 0,
        "save_summary": 0,
        "queue_get_item": 0,
    }

    def _slow_load_ep(proj, ep):
        calls["load_episode"] += 1
        time.sleep(0.04)
        return orig_load_ep(proj, ep)

    def _slow_save_ep(proj, ep, data, metadata=None, update_stats=True):
        calls["save_episode"] += 1
        time.sleep(0.04)
        return orig_save_ep(proj, ep, data, metadata, update_stats=update_stats)

    def _slow_save_ep_meta(proj, ep, metadata, **kwargs):
        calls["save_episode_metadata"] += 1
        time.sleep(0.04)
        return orig_save_ep_meta(proj, ep, metadata, **kwargs)

    def _slow_get_prev(self, ep, count=2):
        calls["get_previous_summaries"] += 1
        time.sleep(0.04)
        return orig_get_prev(self, ep, count=count)

    def _slow_save_summary(self, ep, text):
        calls["save_summary"] += 1
        time.sleep(0.04)
        return orig_save_summary(self, ep, text)

    def _slow_get_item(self, item_id):
        calls["queue_get_item"] += 1
        time.sleep(0.04)
        return orig_get_item(self, item_id)

    async def _fake_generate_summary(parsed_srt, ep_name, **kwargs):
        return f"Summary for {ep_name}"

    gcfg = {
        "episode_summaries_enabled": True,
        "character_profiles_enabled": False,
        "context_cache_enabled": False,
        "tm_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "review_pass_enabled": False,
        "auto_repair_enabled": False,
    }

    job_ids = [create_job(f"atomic_offload_{ep}") for ep in episode_names]

    with patch.object(storage, "load_episode", side_effect=_slow_load_ep), \
         patch.object(storage, "save_episode", side_effect=_slow_save_ep), \
         patch.object(storage, "save_episode_metadata", side_effect=_slow_save_ep_meta), \
         patch.object(EpisodeSummaryManager, "get_previous_summaries", _slow_get_prev), \
         patch.object(EpisodeSummaryManager, "save_summary", _slow_save_summary), \
         patch.object(TranslationQueue, "get_item", _slow_get_item), \
         patch("adk_agents.operations.generate_episode_summary_adk", side_effect=_fake_generate_summary):

        async def _run_four():
            return await asyncio.gather(
                *[
                    _translate_episode_atomic(
                        job_id=jid,
                        project_name=project_name,
                        episode_name=ep,
                        target_lang="Greek",
                        global_config=gcfg,
                        total_episodes=4,
                        episode_idx=idx,
                        model_name="gemini-2.5-flash",
                        disable_tm=True,
                    )
                    for idx, (jid, ep) in enumerate(zip(job_ids, episode_names))
                ]
            )

        max_stall_ms = await _measure_max_stall_ms(_run_four(), tick_seconds=0.01)

    assert max_stall_ms < 20.0, f"Event loop stalled for {max_stall_ms:.2f}ms during 4 concurrent atomic runs"
    assert calls["load_episode"] == 4
    assert calls["save_episode"] == 4
    assert calls["save_episode_metadata"] == 4
    assert calls["get_previous_summaries"] == 4
    assert calls["save_summary"] == 4
    assert calls["queue_get_item"] >= 4

    all_summaries = summary_mgr.load_all()
    for ep_name in episode_names:
        assert all_summaries.get(ep_name) == f"Summary for {ep_name}"
        ep_meta = storage.load_episode_metadata(project_name, ep_name)
        assert ep_meta["translation_status"] == "completed"
        assert not (storage.episode_dir(project_name, ep_name) / "checkpoint.json").exists()


def test_concurrent_episode_summary_save_and_delete_preserve_valid_json(isolated_runner_env):
    """Concurrent EpisodeSummaryManager.save_summary calls for the same project preserve
    all episode summaries with valid JSON on disk."""
    project_name = "ConcurrentSummariesShow"
    storage.create_project(project_name, {"target_language": "Greek"})
    mgr = EpisodeSummaryManager(project_name)

    orig_load_all = EpisodeSummaryManager.load_all

    def _delayed_load_all(self):
        data = orig_load_all(self)
        time.sleep(0.01)
        return data

    episode_count = 16
    with patch.object(EpisodeSummaryManager, "load_all", _delayed_load_all):
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [
                pool.submit(mgr.save_summary, f"S01E{i:02d}", f"Plot summary for episode {i}")
                for i in range(1, episode_count + 1)
            ]
            for f in futures:
                f.result()

    summary_file = storage.project_dir(project_name) / "episode_summaries.json"
    raw = json.loads(summary_file.read_text(encoding="utf-8"))
    assert len(raw) == episode_count
    for i in range(1, episode_count + 1):
        assert raw[f"S01E{i:02d}"] == f"Plot summary for episode {i}"

    # Verify concurrent delete_summary also preserves remaining entries atomically
    with patch.object(EpisodeSummaryManager, "load_all", _delayed_load_all):
        with ThreadPoolExecutor(max_workers=4) as pool:
            del_futures = [
                pool.submit(mgr.delete_summary, f"S01E{i:02d}")
                for i in range(1, 5)
            ]
            assert all(f.result() is True for f in del_futures)

    raw_after = json.loads(summary_file.read_text(encoding="utf-8"))
    assert len(raw_after) == episode_count - 4
    for i in range(1, 5):
        assert f"S01E{i:02d}" not in raw_after
    for i in range(5, episode_count + 1):
        assert raw_after[f"S01E{i:02d}"] == f"Plot summary for episode {i}"


@pytest.mark.asyncio
async def test_concurrent_song_lyrics_memory_updates_preserve_sibling_entries(isolated_runner_env):
    """Concurrent song lyrics memory updates across sibling episodes preserve all entries."""
    project_name = "ConcurrentLyricsShow"
    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "settings": {"translate_lyrics": True},
        },
    )

    episode_names = [f"S01E0{i}" for i in range(1, 5)]
    for i, ep_name in enumerate(episode_names, start=1):
        storage.save_episode(
            project_name,
            ep_name,
            [
                {
                    "id": "1",
                    "start": "00:00:01,000",
                    "end": "00:00:04,000",
                    "original": f"Opening lyric line {i}",
                    "translated": f"Στίχος εισαγωγής {i}",
                    "translations": {"el": f"Στίχος εισαγωγής {i}"},
                    "_ass": {"kind": "lyrics", "style": "OP"},
                }
            ],
            {"translated": False, "translation_status": "pending", "line_count": 1},
            update_stats=False,
        )

    orig_load_pmeta = storage.load_project_metadata

    def _delayed_load_pmeta(proj):
        data = orig_load_pmeta(proj)
        time.sleep(0.03)
        return data

    gcfg = {
        "episode_summaries_enabled": False,
        "character_profiles_enabled": False,
        "context_cache_enabled": False,
        "tm_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "review_pass_enabled": False,
        "auto_repair_enabled": False,
    }
    job_ids = [create_job(f"lyrics_race_{ep}") for ep in episode_names]

    with patch.object(storage, "load_project_metadata", side_effect=_delayed_load_pmeta):
        results = await asyncio.gather(
            *[
                _translate_episode_atomic(
                    job_id=jid,
                    project_name=project_name,
                    episode_name=ep,
                    target_lang="Greek",
                    global_config=gcfg,
                    total_episodes=4,
                    episode_idx=idx,
                    model_name="gemini-2.5-flash",
                    disable_tm=True,
                )
                for idx, (jid, ep) in enumerate(zip(job_ids, episode_names))
            ]
        )

    assert all(results)
    final_pmeta = storage.load_project_metadata(project_name)
    el_lyrics = (final_pmeta.get("song_lyrics_memory") or {}).get("el") or {}
    assert len(el_lyrics) == 4
    for i in range(1, 5):
        assert el_lyrics.get(f"opening lyric line {i}") == f"Στίχος εισαγωγής {i}"
