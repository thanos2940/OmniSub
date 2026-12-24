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
from speed import stall_limit_ms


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
@pytest.mark.timing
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

    assert max_stall_ms < stall_limit_ms(20.0), f"Event loop stalled for {max_stall_ms:.2f}ms during force=True batch reset"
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
@pytest.mark.timing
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

    assert max_stall_ms < stall_limit_ms(20.0), f"Event loop stalled for {max_stall_ms:.2f}ms during 4 concurrent atomic runs"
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


@pytest.mark.asyncio
@pytest.mark.timing
async def test_slow_blacklist_reads_and_incremental_saves_do_not_stall_event_loop(
    isolated_runner_env, monkeypatch
):
    """Slow _bl.for_lines (scene & whole-episode modes) and slow incremental storage.save_episode
    keep the 10ms asyncio heartbeat stall below 20ms, while preserving blacklist prompt blocks."""
    from services.translation.atomic_runner import _snapshot_parsed_srt
    from utils import blacklist as bl

    _, db_file, _ = isolated_runner_env
    monkeypatch.setattr(bl, "DB_FILE", db_file)
    bl._init()

    # Verify lightweight snapshot isolates cue dicts and nested translation dicts
    orig_cues = [
        {"id": str(i + 1), "original": f"Hi {i}", "translations": {"el": f"Γεια {i}"}, "_ass": {"style": "Default"}}
        for i in range(100)
    ]
    snap = _snapshot_parsed_srt(orig_cues)
    orig_cues[0]["translated"] = "Mutated"
    orig_cues[0]["translations"]["el"] = "Mutated"
    assert "translated" not in snap[0]
    assert snap[0]["translations"]["el"] == "Γεια 0"

    project_name = "BlacklistOffloadShow"
    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "glossary": {"terms": [{"original": "Hero", "translated": "Ήρωας"}]},
            "context_guide": "Action drama.",
        },
    )

    cues = [
        {
            "id": str(i + 1),
            "start": f"00:{i // 60:02d}:{i % 60:02d},000",
            "end": f"00:{i // 60:02d}:{i % 60:02d},900",
            "original": f"Original line {i + 1}",
        }
        for i in range(60)
    ]
    storage.save_episode(
        project_name,
        "S01E01",
        cues,
        {"translated": False, "translation_status": "pending", "line_count": len(cues)},
        update_stats=False,
    )
    bl.add(project_name, "S01E01", 0, "Original line 1", "Κακή μετάφραση", reason="rejected")

    orig_for_lines = bl.for_lines
    orig_save_episode = storage.save_episode
    for_lines_calls = 0
    incremental_save_calls = 0
    captured_prompts = []

    def _slow_for_lines(proj, ep, indices):
        nonlocal for_lines_calls
        for_lines_calls += 1
        time.sleep(0.06)
        return orig_for_lines(proj, ep, indices)

    def _slow_save_episode(proj, ep, data, metadata=None, update_stats=True):
        nonlocal incremental_save_calls
        if update_stats is False:
            incremental_save_calls += 1
            time.sleep(0.06)
        return orig_save_episode(proj, ep, data, metadata, update_stats=update_stats)

    async def _fake_generate(**kwargs):
        prompt = kwargs.get("prompt", "")
        captured_prompts.append(prompt)
        # Count numbered cue lines in prompt ("1| ...", "2| ...")
        cue_lines = [ln for ln in prompt.splitlines() if "|" in ln and ln.split("|", 1)[0].strip().isdigit()]
        items = [{"i": idx + 1, "t": f"Μετάφραση {idx + 1}"} for idx in range(len(cue_lines))]
        return json.dumps({"lines": items})

    def _two_scenes(data, **kw):
        mid = len(data) // 2
        return [
            {"scene_id": 1, "start_index": 0, "lines": data[:mid]},
            {"scene_id": 2, "start_index": mid, "lines": data[mid:]},
        ]

    gcfg_scenes = {
        "episode_request_mode": "scenes",
        "macro_chunking": False,
        "sequential_scenes": False,
        "incremental_save_throttle_seconds": 0.0,
        "episode_summaries_enabled": False,
        "character_profiles_enabled": False,
        "context_cache_enabled": False,
        "tm_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "review_pass_enabled": False,
        "auto_repair_enabled": False,
        "repair_pass_enabled": False,
    }

    job_id = create_job("blacklist_scene_stall")
    with patch.object(bl, "for_lines", side_effect=_slow_for_lines), \
         patch.object(storage, "save_episode", side_effect=_slow_save_episode), \
         patch("adk_agents.llm_factory.generate", side_effect=_fake_generate), \
         patch("services.translation.atomic_runner.build_scene_ast", side_effect=_two_scenes):
        max_stall_ms = await _measure_max_stall_ms(
            _translate_episode_atomic(
                job_id=job_id,
                project_name=project_name,
                episode_name="S01E01",
                target_lang="Greek",
                semaphore=asyncio.Semaphore(2),
                global_config=gcfg_scenes,
                model_name="gemini-2.5-flash",
                disable_tm=True,
            ),
            tick_seconds=0.01,
        )

    assert max_stall_ms < stall_limit_ms(20.0), f"Event loop stalled for {max_stall_ms:.2f}ms in scene mode"
    assert for_lines_calls == 2
    assert incremental_save_calls >= 2
    assert any("Κακή μετάφραση" in p for p in captured_prompts)

    # Also verify whole-episode mode offloads _bl.for_lines
    storage.save_episode(
        project_name,
        "S01E02",
        cues[:5],
        {"translated": False, "translation_status": "pending", "line_count": 5},
        update_stats=False,
    )
    bl.add(project_name, "S01E02", 0, "Original line 1", "Λάθος απόδοση", reason="rejected")
    for_lines_calls = 0
    captured_prompts.clear()

    gcfg_whole = dict(gcfg_scenes)
    gcfg_whole["episode_request_mode"] = "whole"
    gcfg_whole["new_terms_suggest_enabled"] = False

    job_id_whole = create_job("blacklist_whole_stall")
    with patch.object(bl, "for_lines", side_effect=_slow_for_lines), \
         patch("adk_agents.llm_factory.generate", side_effect=_fake_generate):
        max_stall_whole_ms = await _measure_max_stall_ms(
            _translate_episode_atomic(
                job_id=job_id_whole,
                project_name=project_name,
                episode_name="S01E02",
                target_lang="Greek",
                semaphore=asyncio.Semaphore(1),
                global_config=gcfg_whole,
                model_name="gemini-2.5-flash",
                disable_tm=True,
            ),
            tick_seconds=0.01,
        )

    assert max_stall_whole_ms < stall_limit_ms(20.0), f"Event loop stalled for {max_stall_whole_ms:.2f}ms in whole-episode mode"
    assert for_lines_calls >= 1
    assert any("Λάθος απόδοση" in p for p in captured_prompts)


@pytest.mark.asyncio
async def test_second_scene_enters_llm_while_first_scene_is_blocked_in_save_lock(
    isolated_runner_env, monkeypatch
):
    """With semaphore=Semaphore(1), Scene 2 acquires semaphore and enters its LLM call
    while Scene 1 is blocked inside _save_lock persistence."""
    import threading
    from utils import blacklist as bl

    _, db_file, _ = isolated_runner_env
    monkeypatch.setattr(bl, "DB_FILE", db_file)
    bl._init()

    project_name = "SemaphoreNarrowShow"
    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "glossary": {"terms": []},
            "context_guide": "Concurrency test.",
        },
    )
    storage.save_episode(
        project_name,
        "S01E01",
        [
            {"id": "1", "start": "00:00:01,000", "end": "00:00:02,000", "original": "Scene one line"},
            {"id": "2", "start": "00:00:10,000", "end": "00:00:11,000", "original": "Scene two line"},
        ],
        {"translated": False, "translation_status": "pending", "line_count": 2},
        update_stats=False,
    )

    orig_save_episode = storage.save_episode
    scene1_in_save_lock = threading.Event()
    allow_scene1_save_finish = threading.Event()
    scene2_entered_llm_while_scene1_saving = False
    llm_call_count = 0
    incremental_saves = 0

    def _blocking_incremental_save(proj, ep, data, metadata=None, update_stats=True):
        nonlocal incremental_saves
        if update_stats is False:
            incremental_saves += 1
            if incremental_saves == 1:
                scene1_in_save_lock.set()
                # Wait for Scene 2's LLM call to prove semaphore was already released.
                allow_scene1_save_finish.wait(timeout=3.0)
        return orig_save_episode(proj, ep, data, metadata, update_stats=update_stats)

    async def _fake_generate(**kwargs):
        nonlocal llm_call_count, scene2_entered_llm_while_scene1_saving
        llm_call_count += 1
        if llm_call_count == 2:
            # Wait briefly for Scene 1 to enter its worker-thread incremental save
            for _ in range(100):
                if scene1_in_save_lock.is_set():
                    break
                await asyncio.sleep(0.005)
            if scene1_in_save_lock.is_set() and not allow_scene1_save_finish.is_set():
                scene2_entered_llm_while_scene1_saving = True
            allow_scene1_save_finish.set()
        return json.dumps({"lines": [{"i": 1, "t": f"Γραμμή {llm_call_count}"}]})

    def _two_scenes(data, **kw):
        return [
            {"scene_id": 1, "start_index": 0, "lines": data[:1]},
            {"scene_id": 2, "start_index": 1, "lines": data[1:]},
        ]

    gcfg = {
        "episode_request_mode": "scenes",
        "macro_chunking": False,
        "sequential_scenes": False,
        "incremental_save_throttle_seconds": 0.0,
        "episode_summaries_enabled": False,
        "character_profiles_enabled": False,
        "context_cache_enabled": False,
        "tm_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "review_pass_enabled": False,
        "auto_repair_enabled": False,
        "repair_pass_enabled": False,
    }

    job_id = create_job("semaphore_narrow_test")
    with patch.object(storage, "save_episode", side_effect=_blocking_incremental_save), \
         patch("adk_agents.llm_factory.generate", side_effect=_fake_generate), \
         patch("services.translation.atomic_runner.build_scene_ast", side_effect=_two_scenes):
        ok = await _translate_episode_atomic(
            job_id=job_id,
            project_name=project_name,
            episode_name="S01E01",
            target_lang="Greek",
            semaphore=asyncio.Semaphore(1),
            global_config=gcfg,
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )

    assert ok is True
    assert llm_call_count == 2
    assert scene1_in_save_lock.is_set()
    assert scene2_entered_llm_while_scene1_saving is True


@pytest.mark.asyncio
async def test_concurrent_failover_and_stale_cache_release_lock_and_guard_epoch(
    isolated_runner_env, monkeypatch
):
    """Concurrent _handle_stale_cache and _handle_daily_limit_failover do not hold
    failover_state['lock'] during _create_or_reuse_cache, share singleflight cache creation,
    and never let a stale recreation from an older epoch overwrite a newer failover epoch."""
    from unittest.mock import AsyncMock, MagicMock
    from utils import blacklist as bl
    from utils.rate_limiter import DailyLimitExhausted

    _, db_file, _ = isolated_runner_env
    monkeypatch.setattr(bl, "DB_FILE", db_file)
    bl._init()

    project_name = "FailoverEpochGuardShow"
    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Failover epoch test guide.",
            "settings": {"daily_limit_policy": "auto_fallback"},
        },
    )
    storage.save_episode(
        project_name,
        "S01E01",
        [
            {"id": "1", "start": "00:00:01,000", "end": "00:00:02,000", "original": "Scene 1 line"},
            {"id": "2", "start": "00:00:10,000", "end": "00:00:11,000", "original": "Scene 2 line"},
            {"id": "3", "start": "00:00:20,000", "end": "00:00:21,000", "original": "Scene 3 line"},
        ],
        {"translated": False, "translation_status": "pending", "line_count": 3},
        update_stats=False,
    )

    stale_recreate_entered = asyncio.Event()
    fallback_cache_committed = asyncio.Event()
    release_stale_recreate = asyncio.Event()
    cache_create_calls = []

    async def _fake_get_or_create_cache_async(meta, model, inst, **kw):
        cache_create_calls.append(model)
        # 1) Initial cache creation for primary model
        if model == "gemini-2.5-flash" and len(cache_create_calls) == 1:
            return ("cachedContents/primary-v1", {"context_cache_name": "cachedContents/primary-v1"})
        # 2) Stale cache recreation on primary model (epoch 0): pause until failover commits epoch 1
        if model == "gemini-2.5-flash":
            stale_recreate_entered.set()
            await asyncio.wait_for(release_stale_recreate.wait(), timeout=3.0)
            return ("cachedContents/stale-primary-v99", {"context_cache_name": "cachedContents/stale-primary-v99"})
        # 3) Fallback model cache creation (epoch 1) — succeeds immediately while stale recreation is paused,
        # proving failover_state["lock"] is NOT held during _create_or_reuse_cache.
        if model == "gemini-flash-lite-latest":
            await asyncio.sleep(0.01)
            fallback_cache_committed.set()
            return ("cachedContents/fallback-v2", {"context_cache_name": "cachedContents/fallback-v2"})
        return (None, meta)

    async def _fake_persist_cache_meta_async(*args, **kwargs):
        return None

    monkeypatch.setattr("utils.cache_manager.get_or_create_cache_async", _fake_get_or_create_cache_async)
    monkeypatch.setattr("utils.cache_manager.persist_cache_metadata_async", _fake_persist_cache_meta_async)

    primary_limiter = MagicMock()
    primary_limiter.acquire = AsyncMock()
    primary_limiter.is_daily_limit_exhausted.return_value = False
    primary_limiter.maybe_reset_daily.return_value = False
    fallback_limiter = MagicMock()
    fallback_limiter.acquire = AsyncMock()
    fallback_limiter.is_daily_limit_exhausted.return_value = False
    fallback_limiter.maybe_reset_daily.return_value = False

    monkeypatch.setattr(
        "utils.rate_limiter.per_model_rate_limiter.get_limiter",
        lambda m: fallback_limiter if m == "gemini-flash-lite-latest" else primary_limiter,
    )
    monkeypatch.setattr(
        "utils.model_resolver.resolve_model",
        lambda role, meta=None, **kw: "gemini-flash-lite-latest" if kw.get("check_exhaustion") else "gemini-2.5-flash",
    )
    monkeypatch.setattr(
        "adk_agents.translation_pipeline.create_translation_pipeline",
        lambda **kw: MagicMock(),
    )

    generated_calls = []
    started_on_primary = 0
    all_three_on_primary = asyncio.Event()

    async def _fake_generate(**kwargs):
        nonlocal started_on_primary
        prompt = kwargs.get("prompt", "")
        model = kwargs.get("model_name")
        cache_name = kwargs.get("cache_name")
        generated_calls.append({"model": model, "cache_name": cache_name, "prompt": prompt})

        if model == "gemini-2.5-flash":
            started_on_primary += 1
            if started_on_primary >= 3:
                all_three_on_primary.set()
            await asyncio.wait_for(all_three_on_primary.wait(), timeout=3.0)

        # Scene 1 first attempt: trigger stale cache error on primary-v1
        if "1| Scene 1 line" in prompt and model == "gemini-2.5-flash" and cache_name == "cachedContents/primary-v1":
            raise RuntimeError("404 NOT_FOUND: CachedContent cachedContents/primary-v1 not found")

        # Scene 2 first attempt: wait until Scene 1 is blocked inside _create_or_reuse_cache,
        # then trigger DailyLimitExhausted on primary model!
        if "1| Scene 2 line" in prompt and model == "gemini-2.5-flash":
            await asyncio.wait_for(stale_recreate_entered.wait(), timeout=3.0)
            raise DailyLimitExhausted(1500, 1500)

        # Scene 3 first attempt: wait until Scene 1 is blocked inside _create_or_reuse_cache,
        # then also raise DailyLimitExhausted on primary model so it joins the singleflight future!
        if "1| Scene 3 line" in prompt and model == "gemini-2.5-flash":
            await asyncio.wait_for(stale_recreate_entered.wait(), timeout=3.0)
            raise DailyLimitExhausted(1500, 1500)

        # Once Scene 2 retries on fallback model, let Scene 1's stale recreation finish and assert it
        # does NOT overwrite cachedContents/fallback-v2.
        if "1| Scene 2 line" in prompt and model == "gemini-flash-lite-latest":
            release_stale_recreate.set()

        return json.dumps({"lines": [{"i": 1, "t": "Μεταφρασμένη γραμμή"}]})

    def _three_scenes(data, **kw):
        return [
            {"scene_id": 1, "start_index": 0, "lines": data[0:1]},
            {"scene_id": 2, "start_index": 1, "lines": data[1:2]},
            {"scene_id": 3, "start_index": 2, "lines": data[2:3]},
        ]

    gcfg = {
        "episode_request_mode": "scenes",
        "macro_chunking": False,
        "sequential_scenes": False,
        "episode_summaries_enabled": False,
        "character_profiles_enabled": False,
        "context_cache_enabled": True,
        "tm_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "review_pass_enabled": False,
        "auto_repair_enabled": False,
        "repair_pass_enabled": False,
    }

    job_id = create_job("failover_epoch_guard_test")
    with patch("adk_agents.llm_factory.generate", side_effect=_fake_generate), \
         patch("services.translation.atomic_runner.build_scene_ast", side_effect=_three_scenes):
        ok = await _translate_episode_atomic(
            job_id=job_id,
            project_name=project_name,
            episode_name="S01E01",
            target_lang="Greek",
            rate_limiter=primary_limiter,
            semaphore=asyncio.Semaphore(3),
            global_config=gcfg,
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )

    assert ok is True
    # Fallback cache creation happened exactly ONCE (singleflight shared by Scene 2 & Scene 3)
    assert cache_create_calls.count("gemini-flash-lite-latest") == 1
    # Every retry on fallback model used cachedContents/fallback-v2, never the stale primary recreation
    fallback_calls = [c for c in generated_calls if c["model"] == "gemini-flash-lite-latest"]
    assert len(fallback_calls) == 3
    assert all(c["cache_name"] == "cachedContents/fallback-v2" for c in fallback_calls)
    assert all(c["cache_name"] != "cachedContents/stale-primary-v99" for c in generated_calls)


@pytest.mark.asyncio
async def test_parallel_scene_cancels_siblings_on_daily_limit_but_tolerates_runtime_error(
    isolated_runner_env, monkeypatch
):
    """Raising DailyLimitExhausted in one scene cancels queued sibling tasks before they
    launch LLM requests, while a non-quota RuntimeError allows sibling scenes to finish."""
    from utils import blacklist as bl
    from utils.rate_limiter import DailyLimitExhausted

    _, db_file, _ = isolated_runner_env
    monkeypatch.setattr(bl, "DB_FILE", db_file)
    bl._init()

    project_name = "ParallelCancelShow"
    storage.create_project(
        project_name,
        {
            "target_language": "Greek",
            "glossary": {"terms": []},
            "context_guide": "Parallel cancellation test.",
            "settings": {"daily_limit_policy": "pause_and_wait"},
        },
    )

    cues = [
        {"id": str(i + 1), "start": f"00:00:{i * 10:02d},000", "end": f"00:00:{i * 10 + 2:02d},000", "original": f"Line {i + 1}"}
        for i in range(4)
    ]
    storage.save_episode(
        project_name,
        "S01E01",
        cues,
        {"translated": False, "translation_status": "pending", "line_count": len(cues)},
        update_stats=False,
    )

    def _four_scenes(data, **kw):
        return [
            {"scene_id": i + 1, "start_index": i, "lines": data[i:i + 1]}
            for i in range(len(data))
        ]

    gcfg = {
        "episode_request_mode": "scenes",
        "macro_chunking": False,
        "sequential_scenes": False,
        "episode_summaries_enabled": False,
        "character_profiles_enabled": False,
        "context_cache_enabled": False,
        "tm_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "review_pass_enabled": False,
        "auto_repair_enabled": False,
        "repair_pass_enabled": False,
    }

    # Part 1: DailyLimitExhausted in Scene 1 cancels queued Scenes 2-4 with 0 extra LLM requests
    quota_llm_calls = []

    async def _raise_daily_limit(**kwargs):
        quota_llm_calls.append(kwargs.get("prompt", ""))
        await asyncio.sleep(0.01)
        raise DailyLimitExhausted(1500, 1500)

    job_id_quota = create_job("parallel_cancel_quota")
    with patch("adk_agents.llm_factory.generate", side_effect=_raise_daily_limit), \
         patch("services.translation.atomic_runner.build_scene_ast", side_effect=_four_scenes):
        with pytest.raises(DailyLimitExhausted):
            await _translate_episode_atomic(
                job_id=job_id_quota,
                project_name=project_name,
                episode_name="S01E01",
                target_lang="Greek",
                semaphore=asyncio.Semaphore(1),
                global_config=gcfg,
                model_name="gemini-2.5-flash",
                disable_tm=True,
            )

    assert len(quota_llm_calls) == 1, f"Expected 1 LLM call before sibling cancellation, got {len(quota_llm_calls)}"

    # Part 2: Non-quota RuntimeError in Scene 1 allows Scenes 2-4 to complete normally
    storage.save_episode(
        project_name,
        "S01E02",
        cues,
        {"translated": False, "translation_status": "pending", "line_count": len(cues)},
        update_stats=False,
    )
    non_quota_calls = []

    async def _fail_scene1_runtime(**kwargs):
        prompt = kwargs.get("prompt", "")
        non_quota_calls.append(prompt)
        if "1| Line 1" in prompt:
            raise RuntimeError("malformed scene 1 response")
        return json.dumps({"lines": [{"i": 1, "t": "Επιτυχής μετάφραση"}]})

    job_id_rt = create_job("parallel_tolerate_runtime")
    with patch("adk_agents.llm_factory.generate", side_effect=_fail_scene1_runtime), \
         patch("services.translation.atomic_runner.build_scene_ast", side_effect=_four_scenes):
        await _translate_episode_atomic(
            job_id=job_id_rt,
            project_name=project_name,
            episode_name="S01E02",
            target_lang="Greek",
            semaphore=asyncio.Semaphore(1),
            global_config=gcfg,
            model_name="gemini-2.5-flash",
            disable_tm=True,
        )

    assert len(non_quota_calls) == 4
    assert jobs[job_id_rt].scene_status.get("Scene 1") == "failed"
    assert jobs[job_id_rt].scene_status.get("Scene 2") == "completed"
    assert jobs[job_id_rt].scene_status.get("Scene 3") == "completed"
    assert jobs[job_id_rt].scene_status.get("Scene 4") == "completed"
    assert any("tolerated" in log for log in jobs[job_id_rt].logs)

