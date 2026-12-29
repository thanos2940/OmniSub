"""
Unit tests for DualLock, rate_limiter sync/async concurrency, and SQLite queue concurrency hardening.
"""

import asyncio
import threading
import time
import pytest

from utils.rate_limiter import DualLock, RateLimiter, DailyLimitExhausted
from utils.translation_queue import TranslationQueue


def test_duallock_sync_and_async():
    lock = DualLock()

    # Sync context
    with lock:
        assert True

    # Async context
    async def async_lock_test():
        async with lock:
            assert True

    asyncio.run(async_lock_test())


def test_rate_limiter_multithreaded_acquire_sync():
    limiter = RateLimiter(requests_per_minute=6000, daily_limit=100000)
    errors = []

    def worker():
        try:
            for _ in range(50):
                limiter.acquire_sync()
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(errors) == 0
    assert limiter._daily_count == 500


def test_translation_queue_reset_orphaned_running(tmp_path):
    db_file = tmp_path / "test_queue.db"
    queue = TranslationQueue(db_path=db_file)

    item1_id = queue.enqueue("ProjA", "Ep01", priority=1)
    item2_id = queue.enqueue("ProjA", "Ep02", priority=1)

    # Claim item1 so it becomes 'running'
    claimed = queue.claim_next()
    assert claimed is not None
    assert claimed["status"] == "running"

    # Reset orphaned running
    reset_count = queue.reset_orphaned_running()
    assert reset_count == 1

    summary = queue.get_summary()
    assert summary["running"] == 0
    assert summary["pending"] == 2


@pytest.mark.asyncio
async def test_whole_episode_atomic_runner_respects_global_inflight_cap(tmp_path, monkeypatch):
    """Concurrent whole-episode runs through _translate_episode_atomic never exceed compute_global_inflight_cap."""
    import types
    import utils.storage as storage
    import utils.metadata_index as metadata_index
    from utils.jobs_manager import jobs, JobStatus
    from utils.rate_limiter import per_model_rate_limiter, RateLimiter
    from utils.concurrency_controller import get_model_inflight_semaphore
    from services import cached_translator, translation_service

    model = "test-whole-ep-cap-model"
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
        "context_cache_enabled": False,
        "script_guard_enabled": False,
        "episode_request_mode": "whole_episode",
        "whole_episode_max_cues": 1200,
        "max_lines_per_scene": 50,
        "scene_lookahead_lines": 0,
        "incremental_save_throttle_seconds": 0,
        "sequential_scenes": False,
        "translation_engine": "model",
        "second_engine": "off",
        "concurrent_scenes": 2,
        "concurrency_max": 2,
    }

    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(storage, "load_global_config", lambda: dict(cfg))
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)

    storage.create_project("WholeEpProj", {
        "target_language": "Greek",
        "settings": {"translation_model": model},
    })
    for ep_idx in range(4):
        rows = [
            {
                "id": str(i + 1),
                "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},500",
                "original": f"Line {i + 1} ep {ep_idx}",
                "translated": "",
                "translations": {},
            }
            for i in range(3)
        ]
        storage.save_episode("WholeEpProj", f"E0{ep_idx + 1}", rows, {"arr_media_path": None})

    # Install a fast limiter with rpm=4 -> cap = min(2, 4//2) = 2
    limiter = RateLimiter(requests_per_minute=4, daily_limit=1500, model_name=model, notify_concurrency=False)
    limiter._tokens = 100.0
    prev_limiter = per_model_rate_limiter._limiters.get(model)
    per_model_rate_limiter._limiters[model] = limiter

    inflight = 0
    max_inflight = 0
    inflight_lock = threading.Lock()

    class _FakeModels:
        def generate_content(self, model, contents, config):
            nonlocal inflight, max_inflight
            with inflight_lock:
                inflight += 1
                max_inflight = max(max_inflight, inflight)
            try:
                time.sleep(0.05)
                return types.SimpleNamespace(text="1| ΜΕΤ 1\n2| ΜΕΤ 2\n3| ΜΕΤ 3", model_version=model)
            finally:
                with inflight_lock:
                    inflight -= 1

    fake_client = types.SimpleNamespace(models=_FakeModels())
    monkeypatch.setattr(cached_translator, "_get_client", lambda api_key=None: fake_client)

    try:
        sem = get_model_inflight_semaphore(model, global_config=cfg, rpm=4)
        assert sem.limit == 2

        async def run_ep(ep_idx: int):
            job_id = f"job_whole_ep_{ep_idx}"
            jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])
            return await translation_service._translate_episode_atomic(
                job_id=job_id,
                project_name="WholeEpProj",
                episode_name=f"E0{ep_idx + 1}",
                target_lang="Greek",
                shared_agent=None,
                rate_limiter=limiter,
                semaphore=asyncio.Semaphore(2),
                global_config=cfg,
                total_episodes=4,
                episode_idx=ep_idx,
                start_progress=0.0,
                model_name=model,
            )

        results = await asyncio.gather(*(run_ep(i) for i in range(4)))
        assert all(results)
        assert max_inflight <= 2
        assert max_inflight == 2
        assert sem.active == 0
    finally:
        if prev_limiter is None:
            per_model_rate_limiter._limiters.pop(model, None)
        else:
            per_model_rate_limiter._limiters[model] = prev_limiter


@pytest.mark.asyncio
async def test_atomic_runner_failover_switches_to_fallback_model_semaphore(tmp_path, monkeypatch):
    """After _handle_daily_limit_failover, subsequent scene and localized repair calls acquire the fallback model semaphore."""
    import types
    import google.api_core.exceptions
    import utils.storage as storage
    import utils.metadata_index as metadata_index
    from utils.jobs_manager import jobs, JobStatus
    from utils.rate_limiter import per_model_rate_limiter, RateLimiter
    from utils.concurrency_controller import get_model_inflight_semaphore, build_scene_semaphore
    from services import cached_translator, translation_service

    primary_model = "test-failover-primary-model"
    fallback_model = "test-failover-fallback-model"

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
        "context_cache_enabled": False,
        "script_guard_enabled": False,
        "episode_request_mode": "scenes",
        "max_lines_per_scene": 50,
        "scene_lookahead_lines": 0,
        "incremental_save_throttle_seconds": 0,
        "sequential_scenes": False,
        "translation_engine": "model",
        "second_engine": "off",
        "concurrent_scenes": 2,
        "concurrency_max": 2,
        "daily_limit_policy": "auto_fallback",
        "fallback_translation_model": fallback_model,
    }

    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(storage, "load_global_config", lambda: dict(cfg))
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)

    storage.create_project("FailoverProj", {
        "target_language": "Greek",
        "settings": {"translation_model": primary_model},
    })
    rows = [
        {
            "id": str(i + 1),
            "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},500",
            "original": f"Hello {i + 1}",
            "translated": "",
            "translations": {},
        }
        for i in range(4)
    ]
    storage.save_episode("FailoverProj", "E01", rows, {"arr_media_path": None})

    primary_limiter = RateLimiter(requests_per_minute=2, daily_limit=1500, model_name=primary_model, notify_concurrency=False)
    fallback_limiter = RateLimiter(requests_per_minute=4, daily_limit=1500, model_name=fallback_model, notify_concurrency=False)
    fallback_limiter._tokens = 100.0
    prev_primary = per_model_rate_limiter._limiters.get(primary_model)
    prev_fallback = per_model_rate_limiter._limiters.get(fallback_model)
    per_model_rate_limiter._limiters[primary_model] = primary_limiter
    per_model_rate_limiter._limiters[fallback_model] = fallback_limiter

    # Mock resolve_model to return fallback_model after primary is exhausted
    import utils.model_resolver as model_resolver
    monkeypatch.setattr(
        model_resolver,
        "resolve_model",
        lambda role, meta=None, check_exhaustion=False, daily_limit_policy=None, **kw: fallback_model,
    )

    primary_sem = get_model_inflight_semaphore(primary_model, global_config=cfg, rpm=2)
    fallback_sem = get_model_inflight_semaphore(fallback_model, global_config=cfg, rpm=4)
    assert primary_sem.limit == 1
    assert fallback_sem.limit == 2

    observed_calls = []

    class _FakeModels:
        def generate_content(self, model, contents, config):
            observed_calls.append({
                "model": model,
                "primary_active": primary_sem.active,
                "fallback_active": fallback_sem.active,
            })
            if model == primary_model:
                raise google.api_core.exceptions.ResourceExhausted(
                    "Quota exceeded for metric: GenerateRequestsPerDayPerProjectPerModel"
                )
            # First fallback scene call drops line 4 to trigger localized sub-chunk repair;
            # second fallback call (localized sub-chunk repair) returns line 4.
            if len([c for c in observed_calls if c["model"] == fallback_model]) == 1:
                return types.SimpleNamespace(text="1| Γεια 1\n2| Γεια 2\n3| Γεια 3", model_version=model)
            return types.SimpleNamespace(text="1| Γεια 4", model_version=model)

    fake_client = types.SimpleNamespace(models=_FakeModels())
    monkeypatch.setattr(cached_translator, "_get_client", lambda api_key=None: fake_client)

    import adk_agents.translation_pipeline as tp_mod
    monkeypatch.setattr(tp_mod, "create_translation_pipeline", lambda **kw: None)

    try:
        job_id = "job_failover_sem"
        jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])
        scene_sem = build_scene_semaphore(primary_model, global_config=cfg, rpm=2)

        ok = await translation_service._translate_episode_atomic(
            job_id=job_id,
            project_name="FailoverProj",
            episode_name="E01",
            target_lang="Greek",
            shared_agent=None,
            rate_limiter=primary_limiter,
            semaphore=scene_sem,
            global_config=cfg,
            total_episodes=1,
            episode_idx=0,
            start_progress=0.0,
            model_name=primary_model,
        )
        assert ok is True
        # 1 primary call (429 daily), 1 fallback scene call (dropped cue 4), 1 fallback sub-repair call
        assert len(observed_calls) == 3
        assert observed_calls[0]["model"] == primary_model
        assert observed_calls[0]["primary_active"] == 1
        assert observed_calls[0]["fallback_active"] == 0

        # Both fallback scene call and fallback localized repair call must acquire fallback_sem, NOT primary_sem
        for call_info in observed_calls[1:]:
            assert call_info["model"] == fallback_model
            assert call_info["primary_active"] == 0
            assert call_info["fallback_active"] == 1

        assert primary_sem.active == 0
        assert fallback_sem.active == 0
    finally:
        if prev_primary is None:
            per_model_rate_limiter._limiters.pop(primary_model, None)
        else:
            per_model_rate_limiter._limiters[primary_model] = prev_primary
        if prev_fallback is None:
            per_model_rate_limiter._limiters.pop(fallback_model, None)
        else:
            per_model_rate_limiter._limiters[fallback_model] = prev_fallback
