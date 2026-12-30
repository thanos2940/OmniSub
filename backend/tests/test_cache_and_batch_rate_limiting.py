"""Unit tests for routing cache_manager and batch_translator RPCs through rate_limited_call / rate_limited_call_sync."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import google.api_core.exceptions
import pytest

from services.batch_translator import BatchTranslator, _ItemPlan
from services.prompt_assembler import TranslationRequest
from utils.api_call_wrapper import rate_limited_call_sync
from utils.cache_manager import (
    NON_RETRYABLE_COOLDOWN_SECONDS,
    _make_slot_key,
    get_or_create_cache,
    get_or_create_cache_async,
)
from utils.rate_limiter import DailyLimitExhausted, RateLimiter


_CACHEABLE_SYS = "System instruction. " * 250


def _make_meta(show_name: str = "RateLimitCacheShow") -> dict:
    return {
        "show_name": show_name,
        "target_language": "Greek",
        "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
        "context_guide": "Show context guide.",
    }


def _make_fake_cache(name: str = "cachedContents/ok-1"):
    return SimpleNamespace(
        name=name,
        expire_time=datetime.now(timezone.utc) + timedelta(hours=1),
    )


# ============================================================================
# 1. rate_limited_call_sync unit tests
# ============================================================================


def test_rate_limited_call_sync_retries_429_reports_backoff_and_success(monkeypatch):
    limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")
    success_calls = []
    monkeypatch.setattr(limiter, "report_success", lambda: success_calls.append(True))
    monkeypatch.setattr("utils.rate_limiter.time.sleep", lambda _: None)
    monkeypatch.setattr("utils.api_call_wrapper.time.sleep", lambda _: None)

    attempts = {"n": 0}

    def flaky():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise google.api_core.exceptions.ResourceExhausted(
                "429 RESOURCE_EXHAUSTED: requests per minute exceeded; retry after 1 seconds"
            )
        return "ok"

    result = rate_limited_call_sync(flaky, limiter, max_retries=2, base_delay=0.01, max_delay=0.05)

    assert result == "ok"
    assert attempts["n"] == 2
    assert limiter._backoff_until > 0.0
    assert len(success_calls) == 1


def test_rate_limited_call_sync_latches_daily_quota_and_raises_daily_limit_exhausted(monkeypatch):
    limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")
    success_calls = []
    monkeypatch.setattr(limiter, "report_success", lambda: success_calls.append(True))

    def daily_exhausted():
        raise google.api_core.exceptions.ResourceExhausted(
            "429 RESOURCE_EXHAUSTED: GenerateRequestsPerDayPerProjectPerModel exceeded"
        )

    with pytest.raises(DailyLimitExhausted):
        rate_limited_call_sync(daily_exhausted, limiter, max_retries=3)

    assert limiter._daily_exhausted is True
    assert success_calls == []


# ============================================================================
# 2. cache_manager: DailyLimitExhausted propagation (no 300s cooldown)
# ============================================================================


@pytest.mark.asyncio
async def test_get_or_create_cache_async_daily_exhausted_limiter_raises_without_cooldown(monkeypatch):
    limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")
    limiter.trigger_daily_limit()

    mock_client = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: limiter)

    meta = _make_meta("DailyExhaustedAsyncShow")
    slot_key = _make_slot_key("gemini-2.5-flash", "Greek", True)

    with pytest.raises(DailyLimitExhausted):
        await get_or_create_cache_async(
            meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True
        )

    assert mock_client.caches.create.call_count == 0
    assert slot_key not in (meta.get("context_cache_slots") or {})


def test_get_or_create_cache_sync_daily_exhausted_limiter_raises_without_cooldown(monkeypatch):
    limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")
    limiter.trigger_daily_limit()

    mock_client = MagicMock()
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: limiter)

    meta = _make_meta("DailyExhaustedSyncShow")
    slot_key = _make_slot_key("gemini-2.5-flash", "Greek", True)

    with pytest.raises(DailyLimitExhausted):
        get_or_create_cache(
            meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True
        )

    assert mock_client.caches.create.call_count == 0
    assert slot_key not in (meta.get("context_cache_slots") or {})


@pytest.mark.asyncio
async def test_get_or_create_cache_async_daily_quota_429_from_create_latches_and_raises_without_cooldown(monkeypatch):
    limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")

    mock_client = MagicMock()
    mock_client.caches.create.side_effect = RuntimeError(
        "429 RESOURCE_EXHAUSTED: GenerateRequestsPerDayPerProjectPerModel"
    )
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: limiter)

    meta = _make_meta("DailyQuotaCreateShow")
    slot_key = _make_slot_key("gemini-2.5-flash", "Greek", True)

    with pytest.raises(DailyLimitExhausted):
        await get_or_create_cache_async(
            meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True
        )

    assert limiter._daily_exhausted is True
    assert slot_key not in (meta.get("context_cache_slots") or {})


# ============================================================================
# 3. cache_manager: 429 retry, backoff reporting, report_success, and delete
# ============================================================================


@pytest.mark.asyncio
async def test_get_or_create_cache_async_429_sets_backoff_retries_and_reports_success(monkeypatch):
    limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")
    success_calls = []
    monkeypatch.setattr(limiter, "report_success", lambda: success_calls.append(True))
    monkeypatch.setattr("utils.rate_limiter.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("utils.api_call_wrapper.asyncio.sleep", AsyncMock())

    attempts = {"n": 0}

    def fake_create(**kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("429 RESOURCE_EXHAUSTED: requests per minute exceeded; retry after 1s")
        return _make_fake_cache("cachedContents/retried-async")

    mock_client = MagicMock()
    mock_client.caches.create.side_effect = fake_create
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: limiter)

    meta = _make_meta("Retry429AsyncShow")
    slot_key = _make_slot_key("gemini-2.5-flash", "Greek", True)

    cache_name, updated = await get_or_create_cache_async(
        meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True
    )

    assert cache_name == "cachedContents/retried-async"
    assert attempts["n"] == 2
    assert limiter._backoff_until > 0.0
    assert len(success_calls) == 1
    slot = updated["context_cache_slots"][slot_key]
    assert slot["failed_fingerprint"] is None
    assert slot["retry_after"] is None


def test_get_or_create_cache_sync_429_sets_backoff_retries_and_reports_success(monkeypatch):
    limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")
    success_calls = []
    monkeypatch.setattr(limiter, "report_success", lambda: success_calls.append(True))
    monkeypatch.setattr("utils.rate_limiter.time.sleep", lambda _: None)
    monkeypatch.setattr("utils.api_call_wrapper.time.sleep", lambda _: None)

    attempts = {"n": 0}

    def fake_create(**kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("429 RESOURCE_EXHAUSTED: requests per minute exceeded; retry after 1s")
        return _make_fake_cache("cachedContents/retried-sync")

    mock_client = MagicMock()
    mock_client.caches.create.side_effect = fake_create
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: limiter)

    meta = _make_meta("Retry429SyncShow")
    slot_key = _make_slot_key("gemini-2.5-flash", "Greek", True)

    cache_name, updated = get_or_create_cache(
        meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True
    )

    assert cache_name == "cachedContents/retried-sync"
    assert attempts["n"] == 2
    assert limiter._backoff_until > 0.0
    assert len(success_calls) == 1
    assert updated["context_cache_slots"][slot_key]["failed_fingerprint"] is None


@pytest.mark.asyncio
async def test_delete_remote_cache_best_effort_on_404_but_reports_429_backoff(monkeypatch):
    """404 on delete still proceeds to create; 429 on delete reports backoff and retries."""
    limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")
    monkeypatch.setattr("utils.rate_limiter.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("utils.api_call_wrapper.asyncio.sleep", AsyncMock())

    delete_attempts = {"n": 0}

    def fake_delete(name):
        delete_attempts["n"] += 1
        if delete_attempts["n"] == 1:
            raise RuntimeError("429 RESOURCE_EXHAUSTED: requests per minute exceeded; retry after 1s")
        # Second attempt returns 404 (already expired) -> best-effort swallowed
        raise RuntimeError("404 NOT_FOUND: CachedContent already expired")

    mock_client = MagicMock()
    mock_client.caches.delete.side_effect = fake_delete
    mock_client.caches.create.return_value = _make_fake_cache("cachedContents/after-delete")
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: limiter)

    meta = _make_meta("DeleteBestEffortShow")
    slot_key = _make_slot_key("gemini-2.5-flash", "Greek", True)
    meta["context_cache_slots"] = {
        slot_key: {
            "name": "cachedContents/stale-old",
            "fingerprint": "old-fp",
            "expiry": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
            "last_used": datetime.now(timezone.utc).isoformat(),
            "failed_fingerprint": None,
            "retry_after": None,
            "non_retryable": False,
            "last_error": None,
        }
    }

    cache_name, _ = await get_or_create_cache_async(
        meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True
    )

    assert cache_name == "cachedContents/after-delete"
    assert delete_attempts["n"] == 2
    assert limiter._backoff_until > 0.0


@pytest.mark.asyncio
async def test_non_retryable_cache_error_still_records_non_retryable_cooldown(monkeypatch):
    limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")
    mock_client = MagicMock()
    mock_client.caches.create.side_effect = RuntimeError("400 INVALID_ARGUMENT: min_total_token_count not met")
    monkeypatch.setattr("utils.cache_manager._get_client", lambda: mock_client)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: limiter)

    meta = _make_meta("NonRetryableShow")
    slot_key = _make_slot_key("gemini-2.5-flash", "Greek", True)

    cache_name, updated = await get_or_create_cache_async(
        meta, "gemini-2.5-flash", _CACHEABLE_SYS, target_language="Greek", structured=True
    )

    assert cache_name is None
    slot = updated["context_cache_slots"][slot_key]
    assert slot["non_retryable"] is True
    retry_after = datetime.fromisoformat(slot["retry_after"])
    # Cooldown should be ~NON_RETRYABLE_COOLDOWN_SECONDS (86400s), far above 300s
    assert (retry_after - datetime.now(timezone.utc)).total_seconds() > NON_RETRYABLE_COOLDOWN_SECONDS - 60


@pytest.mark.asyncio
async def test_atomic_runner_propagates_daily_limit_exhausted_from_cache_setup(monkeypatch):
    """atomic_runner must propagate DailyLimitExhausted from get_or_create_cache_async instead of swallowing it."""
    from services.translation.atomic_runner import _translate_episode_atomic
    from utils import storage

    project_name = "DailyCachePropagateShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": []},
            "context_guide": "Guide.",
        },
    )
    storage.save_episode(
        project_name,
        "S01E01",
        [{"index": 1, "original": "Hello", "timecode": "00:00:01,000 --> 00:00:02,000"}],
        metadata={"translated": False},
    )

    limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash")
    limiter.trigger_daily_limit()
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: limiter)
    monkeypatch.setattr("services.translation.atomic_runner.get_ephemeral_session_service", lambda: MagicMock())

    shared_agent = MagicMock()
    shared_agent.instruction = "Full instruction"

    with pytest.raises(DailyLimitExhausted):
        await _translate_episode_atomic(
            job_id="job_daily_cache",
            project_name=project_name,
            episode_name="S01E01",
            target_lang="Greek",
            shared_agent=shared_agent,
            rate_limiter=limiter,
            model_name="gemini-2.5-flash",
            global_config={
                "context_cache_enabled": True,
                "daily_limit_policy": "pause",
                "character_profiles_enabled": False,
                "tm_enabled": False,
                "episode_summaries_enabled": False,
            },
        )


# ============================================================================
# 4. batch_translator: rate limiting, 429 backoff, daily exhaustion, report_success
# ============================================================================


def _setup_batch_run_once(monkeypatch, *, model: str = "gemini-2.5-flash", fake_batches=None):
    class FakeQueue:
        def __init__(self):
            self.repended = []
            self.updated = []

        def claim_backlog_window(self, n):
            return [{"id": "b1", "project_name": "ShowA", "episode_name": "S01E01", "attempts": 1}]

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    bt = BatchTranslator()
    bt.queue = FakeQueue()

    rows = [{"original": "Hello", "translated": "", "translations": {}}]
    plan = _ItemPlan(
        item={"id": "b1", "project_name": "ShowA", "episode_name": "S01E01", "attempts": 1},
        rows=rows,
        target_code="el",
        is_primary=True,
        n_scenes=1,
        model=model,
    )
    req = TranslationRequest(
        system_instruction="SYS",
        prompt="1| Hello",
        response_schema=None,
        expected_count=1,
        structured=False,
        index_map=[0],
    )

    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
    monkeypatch.setattr(bt, "_plan_item", lambda it, cfg: (plan, [req]))
    monkeypatch.setattr(bt, "_write_target", lambda p, s: 0)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)
    monkeypatch.setattr("services.batch_translator.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("utils.rate_limiter.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("utils.api_call_wrapper.asyncio.sleep", AsyncMock())

    class FakeClient:
        def __init__(self):
            self.batches = fake_batches

    import google.genai as real_genai
    monkeypatch.setattr(real_genai, "Client", FakeClient)

    return bt


@pytest.mark.asyncio
async def test_batch_translator_acquires_tokens_retries_429_and_reports_success(monkeypatch):
    submit_model = "gemini-2.5-flash"
    batch_limiter = RateLimiter(
        requests_per_minute=60,
        daily_limit=1500,
        model_name=submit_model,
        notify_concurrency=False,
    )
    live_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name=submit_model)
    acquired_models = []
    success_calls = []

    orig_acquire = batch_limiter.acquire

    async def tracked_acquire():
        acquired_models.append(submit_model)
        return await orig_acquire()

    monkeypatch.setattr(batch_limiter, "acquire", tracked_acquire)
    monkeypatch.setattr(batch_limiter, "report_success", lambda: success_calls.append(True))

    requested_models = []

    def fake_get_batch_limiter(m):
        requested_models.append(m)
        return batch_limiter

    monkeypatch.setattr("utils.rate_limiter.batch_per_model_rate_limiter.get_limiter", fake_get_batch_limiter)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: live_limiter)

    create_attempts = {"n": 0}
    get_attempts = {"n": 0}

    class FakeBatches:
        def create(self, model, src):
            create_attempts["n"] += 1
            if create_attempts["n"] == 1:
                raise RuntimeError("429 RESOURCE_EXHAUSTED: requests per minute exceeded; retry after 1s")
            return SimpleNamespace(name="batches/job-1")

        def get(self, name):
            get_attempts["n"] += 1
            if get_attempts["n"] == 1:
                raise RuntimeError("429 RESOURCE_EXHAUSTED: requests per minute exceeded; retry after 1s")
            return SimpleNamespace(
                name=name,
                state="JOB_STATE_SUCCEEDED",
                dest=SimpleNamespace(
                    inlined_responses=[
                        SimpleNamespace(response=SimpleNamespace(text="1| Γεια"))
                    ]
                ),
            )

    bt = _setup_batch_run_once(monkeypatch, model=submit_model, fake_batches=FakeBatches())
    applied = await bt.run_once({"batch_api_enabled": True, "queue_worker_paused": False})

    assert applied == 1
    assert requested_models == [submit_model]
    # 2 attempts for create; status polls (batches.get) are deliberately not
    # routed through the limiter so they don't consume the daily request count.
    assert len(acquired_models) == 2
    assert create_attempts["n"] == 2
    assert get_attempts["n"] == 2
    assert batch_limiter._backoff_until > 0.0
    # Batch 429 must NOT affect live per_model_rate_limiter backoff or exhaustion flags.
    assert live_limiter._backoff_until == 0.0
    assert live_limiter._daily_exhausted is False
    assert live_limiter._daily_count == 0
    # 1 report_success for create only
    assert len(success_calls) == 1
    assert bt.queue.repended == []


@pytest.mark.asyncio
async def test_batch_translator_daily_quota_error_latches_defers_items_and_raises(monkeypatch):
    submit_model = "gemini-2.5-flash"
    batch_limiter = RateLimiter(
        requests_per_minute=60,
        daily_limit=1500,
        model_name=submit_model,
        notify_concurrency=False,
    )
    live_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name=submit_model)
    monkeypatch.setattr("utils.rate_limiter.batch_per_model_rate_limiter.get_limiter", lambda m: batch_limiter)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: live_limiter)

    class FakeBatches:
        def create(self, model, src):
            raise RuntimeError("429 RESOURCE_EXHAUSTED: GenerateRequestsPerDayPerProjectPerModel")

        def get(self, name):
            raise AssertionError("batches.get must not be called after daily exhaustion on create")

    bt = _setup_batch_run_once(monkeypatch, model=submit_model, fake_batches=FakeBatches())

    with pytest.raises(DailyLimitExhausted):
        await bt.run_once({"batch_api_enabled": True, "queue_worker_paused": False})

    assert batch_limiter._daily_exhausted is True
    # Live limiter must remain completely untouched by batch daily quota exhaustion.
    assert live_limiter._daily_exhausted is False
    assert live_limiter._backoff_until == 0.0
    # Must defer back to pending with a retry timestamp instead of stranding in paused_daily_limit.
    assert bt.queue.repended == []
    assert len(bt.queue.updated) == 1
    item_id, update_kwargs = bt.queue.updated[0]
    assert item_id == "b1"
    assert update_kwargs["status"] == "pending"
    assert update_kwargs["started_at"] is None
    assert update_kwargs["next_retry_at"] is not None
    assert update_kwargs["attempts"] == 0


@pytest.mark.asyncio
async def test_batch_translator_poll_does_not_consume_daily_request_count(monkeypatch):
    submit_model = "gemini-2.5-flash"
    limiter = RateLimiter(
        requests_per_minute=60,
        daily_limit=1500,
        model_name=submit_model,
        notify_concurrency=False,
    )
    monkeypatch.setattr("utils.rate_limiter.batch_per_model_rate_limiter.get_limiter", lambda m: limiter)

    get_attempts = {"n": 0}

    class FakeBatches:
        def create(self, model, src):
            return SimpleNamespace(name="batches/job-poll-count")

        def get(self, name):
            get_attempts["n"] += 1
            if get_attempts["n"] < 3:
                return SimpleNamespace(name=name, state="JOB_STATE_RUNNING")
            return SimpleNamespace(
                name=name,
                state="JOB_STATE_SUCCEEDED",
                dest=SimpleNamespace(
                    inlined_responses=[
                        SimpleNamespace(response=SimpleNamespace(text="1| Γεια"))
                    ]
                ),
            )

    bt = _setup_batch_run_once(monkeypatch, model=submit_model, fake_batches=FakeBatches())
    applied = await bt.run_once({"batch_api_enabled": True, "queue_worker_paused": False})

    assert applied == 1
    assert get_attempts["n"] == 3
    # Only the submit counts against the model's local daily request budget.
    assert limiter._daily_count == 1
    assert limiter._daily_exhausted is False


@pytest.mark.asyncio
async def test_batch_translator_failed_precondition_still_repends_for_live_worker(monkeypatch):
    submit_model = "gemini-2.5-flash"
    limiter = RateLimiter(
        requests_per_minute=60,
        daily_limit=1500,
        model_name=submit_model,
        notify_concurrency=False,
    )
    monkeypatch.setattr("utils.rate_limiter.batch_per_model_rate_limiter.get_limiter", lambda m: limiter)

    class FakeBatches:
        def create(self, model, src):
            raise RuntimeError("400 FAILED_PRECONDITION: Precondition check failed.")

        def get(self, name):
            raise AssertionError("batches.get must not be called")

    bt = _setup_batch_run_once(monkeypatch, model=submit_model, fake_batches=FakeBatches())
    applied = await bt.run_once({"batch_api_enabled": True, "queue_worker_paused": False})

    assert applied == 0
    assert limiter._daily_exhausted is False
    assert bt.queue.repended == ["b1"]
    assert bt.queue.updated == []


@pytest.mark.asyncio
async def test_live_daily_limit_does_not_block_batch_submission_or_batch_loop(monkeypatch):
    """Live per_model_rate_limiter daily exhaustion must not block BatchTranslator.run_once or _batch_loop."""
    submit_model = "gemini-2.5-flash"
    live_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name=submit_model)
    live_limiter.trigger_daily_limit()
    assert live_limiter._daily_exhausted is True

    batch_limiter = RateLimiter(
        requests_per_minute=60,
        daily_limit=1500,
        model_name=submit_model,
        notify_concurrency=False,
    )
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", lambda m: live_limiter)
    monkeypatch.setattr("utils.rate_limiter.batch_per_model_rate_limiter.get_limiter", lambda m: batch_limiter)

    class FakeBatches:
        def create(self, model, src):
            return SimpleNamespace(name="batches/live-exhausted-ok")

        def get(self, name):
            return SimpleNamespace(
                name=name,
                state="JOB_STATE_SUCCEEDED",
                dest=SimpleNamespace(
                    inlined_responses=[
                        SimpleNamespace(response=SimpleNamespace(text="1| Γεια"))
                    ]
                ),
            )

    bt = _setup_batch_run_once(monkeypatch, model=submit_model, fake_batches=FakeBatches())
    applied = await bt.run_once({"batch_api_enabled": True, "queue_worker_paused": False})

    assert applied == 1
    assert batch_limiter._daily_count == 1
    assert batch_limiter._daily_exhausted is False
    assert live_limiter._daily_exhausted is True

    # Verify _batch_loop runs normally (sleeps 30s, not 120s daily-limit backoff) when live is exhausted.
    import asyncio
    import main as main_mod
    import services.batch_translator as bt_mod

    bt2 = _setup_batch_run_once(monkeypatch, model=submit_model, fake_batches=FakeBatches())
    monkeypatch.setattr(bt_mod, "batch_translator", bt2)

    loop_state = {"after_run_once": False, "sleep_calls": []}
    orig_run_once = bt2.run_once

    async def tracked_run_once(cfg):
        res = await orig_run_once(cfg)
        loop_state["after_run_once"] = True
        return res

    monkeypatch.setattr(bt2, "run_once", tracked_run_once)

    async def fake_loop_sleep(seconds):
        if loop_state["after_run_once"]:
            loop_state["sleep_calls"].append(seconds)
            raise asyncio.CancelledError()
        return None

    monkeypatch.setattr(main_mod.storage, "load_global_config", lambda: {"batch_api_enabled": True, "queue_worker_paused": False})
    monkeypatch.setattr(main_mod.asyncio, "sleep", fake_loop_sleep)

    await main_mod._batch_loop()
    assert loop_state["sleep_calls"] == [30]


@pytest.mark.asyncio
async def test_batch_translator_groups_by_model_and_isolates_per_model_quota_exhaustion(monkeypatch):
    """One model's batch daily exhaustion defers only its items; other models still submit and complete."""
    from services.batch_translator import BatchTranslator, _ItemPlan
    from services.prompt_assembler import TranslationRequest

    pro_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-pro", notify_concurrency=False)
    pro_limiter.trigger_daily_limit()
    flash_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name="gemini-2.5-flash", notify_concurrency=False)

    limiters = {
        "gemini-2.5-pro": pro_limiter,
        "gemini-2.5-flash": flash_limiter,
    }
    monkeypatch.setattr("utils.rate_limiter.batch_per_model_rate_limiter.get_limiter", lambda m: limiters[m])

    class FakeQueue:
        def __init__(self):
            self.updated = []
            self.repended = []

        def claim_backlog_window(self, n):
            return [
                {"id": "pro1", "project_name": "ShowPro", "episode_name": "E01", "attempts": 1},
                {"id": "flash1", "project_name": "ShowFlash", "episode_name": "E01", "attempts": 1},
            ]

        def repend(self, item_id):
            self.repended.append(item_id)

        def update_status(self, item_id, **kwargs):
            self.updated.append((item_id, kwargs))

    bt = BatchTranslator()
    bt.queue = FakeQueue()

    plans_by_id = {
        "pro1": _ItemPlan(
            item={"id": "pro1", "project_name": "ShowPro", "episode_name": "E01", "attempts": 1},
            rows=[{"original": "Hello Pro", "translated": "", "translations": {}}],
            target_code="el",
            is_primary=True,
            n_scenes=1,
            model="gemini-2.5-pro",
        ),
        "flash1": _ItemPlan(
            item={"id": "flash1", "project_name": "ShowFlash", "episode_name": "E01", "attempts": 1},
            rows=[{"original": "Hello Flash", "translated": "", "translations": {}}],
            target_code="el",
            is_primary=True,
            n_scenes=1,
            model="gemini-2.5-flash",
        ),
    }

    def fake_plan_item(it, cfg):
        p = plans_by_id[it["id"]]
        req = TranslationRequest(
            system_instruction="SYS",
            prompt=f"1| {p.rows[0]['original']}",
            response_schema=None,
            expected_count=1,
            structured=False,
            index_map=[0],
        )
        return p, [req]

    submitted_models = []

    class FakeBatches:
        def create(self, model, src):
            submitted_models.append((model, len(src)))
            return SimpleNamespace(name=f"batches/{model}")

        def get(self, name):
            return SimpleNamespace(
                name=name,
                state="JOB_STATE_SUCCEEDED",
                dest=SimpleNamespace(
                    inlined_responses=[
                        SimpleNamespace(response=SimpleNamespace(text="1| Γεια Flash"))
                    ]
                ),
            )

    class FakeClient:
        def __init__(self):
            self.batches = FakeBatches()

    import google.genai as real_genai
    monkeypatch.setattr(real_genai, "Client", FakeClient)
    monkeypatch.setattr(bt, "_over_budget", lambda cfg: False)
    monkeypatch.setattr(bt, "_plan_item", fake_plan_item)
    monkeypatch.setattr(bt, "_write_target", lambda p, s: 0)
    monkeypatch.setattr("services.engine_policy.takes_queue", lambda engine, cfg: True)
    monkeypatch.setattr("services.batch_translator.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("utils.rate_limiter.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("utils.api_call_wrapper.asyncio.sleep", AsyncMock())

    applied = await bt.run_once({"batch_api_enabled": True, "queue_worker_paused": False})

    assert applied == 1
    assert submitted_models == [("gemini-2.5-flash", 1)]
    assert bt.queue.repended == []
    updates = dict(bt.queue.updated)
    assert updates["pro1"]["status"] == "pending"
    assert updates["pro1"]["started_at"] is None
    assert updates["pro1"]["next_retry_at"] is not None
    assert updates["pro1"]["attempts"] == 0
    assert updates["flash1"]["status"] == "completed"


# ============================================================================
# 5. Per-model limiter routing: cached_translator, batch_runner, line_recovery, atomic_runner
# ============================================================================


@pytest.mark.asyncio
async def test_generate_cached_keys_limiter_by_effective_model_and_switches_on_stale_cache_fallback(monkeypatch):
    """generate_cached acquires limiter for bound_model while cached and switches to model on stale-cache fallback."""
    from services.cached_translator import generate_cached

    alias_model = "gemini-flash-latest"
    bound_model = "gemini-2.5-flash-001"
    alias_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name=alias_model)
    bound_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name=bound_model)

    limiters = {alias_model: alias_limiter, bound_model: bound_limiter}
    requested_models = []
    used_limiters = []

    def fake_get_limiter(m):
        requested_models.append(m)
        return limiters[m]

    async def fake_rate_limited_call(coro_factory, rate_limiter, **kwargs):
        used_limiters.append(rate_limiter.model_name)
        return await coro_factory()

    attempts = {"n": 0}
    called_models = []

    class FakeModels:
        def generate_content(self, model, contents, config):
            attempts["n"] += 1
            called_models.append(model)
            if attempts["n"] == 1:
                raise RuntimeError("404 NOT_FOUND: CachedContent cachedContents/bound-1 not found")
            return SimpleNamespace(text="1| Γεια", model_version=alias_model, usage_metadata=None)

    fake_client = SimpleNamespace(models=FakeModels())

    monkeypatch.setattr("services.cached_translator._get_client", lambda api_key=None: fake_client)
    monkeypatch.setattr("utils.cache_manager.get_cache_bound_model", lambda name: bound_model)
    monkeypatch.setattr("utils.rate_limiter.per_model_rate_limiter.get_limiter", fake_get_limiter)
    monkeypatch.setattr("utils.api_call_wrapper.rate_limited_call", fake_rate_limited_call)

    meta = {}
    text = await generate_cached(
        model=alias_model,
        user_prompt="1| Hello",
        cache_name="cachedContents/bound-1",
        system_instruction="Translate carefully.",
        meta=meta,
    )

    assert text == "1| Γεια"
    assert called_models == [bound_model, alias_model]
    assert requested_models == [bound_model, alias_model]
    assert used_limiters == [bound_model, alias_model]
    assert meta["cache_invalidated"] == "cachedContents/bound-1"


@pytest.mark.asyncio
async def test_batch_runner_passes_per_model_limiter_instead_of_legacy_proxy(monkeypatch):
    """_process_batch_translation passes per_model_rate_limiter.get_limiter(model) to _translate_episode_atomic."""
    import services.translation.batch_runner as batch_runner_mod
    from utils.jobs_manager import create_job
    from utils.rate_limiter import translation_rate_limiter

    target_model = "gemini-2.5-pro"
    expected_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name=target_model)
    requested_models = []
    captured = {}

    def fake_get_limiter(m):
        requested_models.append(m)
        return expected_limiter

    async def fake_translate_episode_atomic(**kwargs):
        captured.update(kwargs)
        return True

    job_id = create_job("batch_limiter_test")
    monkeypatch.setattr(
        batch_runner_mod.storage,
        "load_project_metadata",
        lambda project_name: {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Hero", "translation": "Ήρωας"}]},
            "context_guide": "Guide.",
        },
    )
    monkeypatch.setattr(batch_runner_mod.storage, "load_global_config", lambda: {})
    monkeypatch.setattr(batch_runner_mod, "create_translation_pipeline", lambda **kwargs: MagicMock())
    monkeypatch.setattr(batch_runner_mod, "_translate_episode_atomic", fake_translate_episode_atomic)
    monkeypatch.setattr(batch_runner_mod.per_model_rate_limiter, "get_limiter", fake_get_limiter)

    await batch_runner_mod._process_batch_translation(
        job_id=job_id,
        project_name="BatchLimiterShow",
        episode_names=["S01E01"],
        model=target_model,
        enhance_glossary_flag=False,
    )

    assert target_model in requested_models
    assert all(m == target_model for m in requested_models)
    assert captured["rate_limiter"] is expected_limiter
    assert captured["rate_limiter"] is not translation_rate_limiter
    assert captured["model_name"] == target_model


@pytest.mark.asyncio
async def test_line_recovery_passes_per_model_limiter_instead_of_legacy_proxy(monkeypatch):
    """translate_project_missing_lines passes per_model_rate_limiter.get_limiter(model_name) to recovery."""
    import services.translation.line_recovery as line_recovery_mod
    from utils.jobs_manager import create_job
    from utils.rate_limiter import translation_rate_limiter

    target_model = "gemini-2.5-flash"
    expected_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name=target_model)
    requested_models = []
    captured = {}

    def fake_get_limiter(m):
        requested_models.append(m)
        return expected_limiter

    async def fake_recover(**kwargs):
        captured.update(kwargs)
        return {0: "Γεια"}

    job_id = create_job("line_recovery_limiter_test")
    monkeypatch.setattr(
        line_recovery_mod.storage,
        "load_project_metadata",
        lambda project_name: {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": []},
        },
    )
    monkeypatch.setattr(
        line_recovery_mod.storage,
        "load_episode",
        lambda project_name, ep_name: {
            "data": [{"index": 1, "original": "Hello", "translated": "", "translations": {}}]
        },
    )
    monkeypatch.setattr(line_recovery_mod.storage, "load_episode_metadata", lambda project_name, ep_name: {})
    monkeypatch.setattr(line_recovery_mod.storage, "save_episode", lambda *args, **kwargs: None)
    monkeypatch.setattr(line_recovery_mod, "auto_export_translated_subtitle", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        line_recovery_mod,
        "_scan_project_missing_lines",
        lambda *args, **kwargs: [
            {"episode_name": "S01E01", "line_idx": 0, "lang_code": "el", "lang_name": "Greek"}
        ],
    )
    monkeypatch.setattr("utils.model_resolver.resolve_model", lambda role, meta=None, **kwargs: target_model)
    monkeypatch.setattr(line_recovery_mod.per_model_rate_limiter, "get_limiter", fake_get_limiter)
    monkeypatch.setattr(line_recovery_mod, "_translate_missing_lines_with_context", fake_recover)

    await line_recovery_mod.translate_project_missing_lines(job_id, "LineRecoveryLimiterShow")

    assert requested_models == [target_model]
    assert captured["rate_limiter"] is expected_limiter
    assert captured["rate_limiter"] is not translation_rate_limiter
    assert captured["model_name"] == target_model


@pytest.mark.asyncio
async def test_atomic_runner_auxiliary_passes_resolve_model_matched_limiters_and_after_failover(monkeypatch):
    """Auxiliary passes in _translate_episode_atomic pass limiters matching their resolved model, including post-failover."""
    import services.translation.atomic_runner as atomic_mod
    from utils import storage
    from utils.jobs_manager import create_job

    primary_model = "gemini-2.5-flash"
    fallback_model = "gemini-2.5-flash-lite"
    reconcile_model = "gemini-2.5-pro"

    primary_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name=primary_model)
    fallback_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name=fallback_model)
    reconcile_limiter = RateLimiter(requests_per_minute=60, daily_limit=1500, model_name=reconcile_model)

    limiters_by_model = {
        primary_model: primary_limiter,
        fallback_model: fallback_limiter,
        reconcile_model: reconcile_limiter,
    }

    project_name = "AuxLimiterRoutingShow"
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "glossary": {"terms": []},
            "context_guide": "Guide.",
        },
    )
    storage.save_episode(
        project_name,
        "S01E01",
        [
            {"index": 1, "original": "Hello there", "timecode": "00:00:01,000 --> 00:00:02,000"},
            {"index": 2, "original": "Missing line", "timecode": "00:00:03,000 --> 00:00:04,000"},
        ],
        metadata={"translated": False},
    )

    monkeypatch.setattr(atomic_mod.per_model_rate_limiter, "get_limiter", lambda m: limiters_by_model[m])
    monkeypatch.setattr(atomic_mod, "get_ephemeral_session_service", lambda: MagicMock())
    monkeypatch.setattr("utils.model_resolver.get_daily_limit_policy", lambda meta=None: "auto_fallback")

    # First run: reconciliation resolves to a distinct model (gemini-2.5-pro)
    aux_calls = []

    def fake_resolve_model(role, meta=None, **kwargs):
        if role == "reconciliation":
            return reconcile_model
        if kwargs.get("check_exhaustion"):
            return fallback_model
        return primary_model

    monkeypatch.setattr("utils.model_resolver.resolve_model", fake_resolve_model)

    # Simulate scene translation failing over from primary_model to fallback_model, translating only line 0
    translate_attempts = {"n": 0}

    async def fake_generate(*args, **kwargs):
        translate_attempts["n"] += 1
        if translate_attempts["n"] == 1:
            raise DailyLimitExhausted(1500, 1500, None)
        return "1| Γεια σου"

    monkeypatch.setattr("adk_agents.llm_factory.generate", fake_generate)

    async def fake_run_repair_pass(parsed_srt, tickets, target_lang_code, target_lang_name, primary_code, model_name, rate_limiter, **kwargs):
        aux_calls.append(("repair", model_name, rate_limiter))
        # Leave line 1 untranslated during missing-line repair so context fallback runs too
        if len(aux_calls) == 1:
            return 0
        return len(tickets)

    async def fake_context_fallback(**kwargs):
        aux_calls.append(("context_fallback", kwargs["model_name"], kwargs["rate_limiter"]))
        return {1: "Χαμένη γραμμή"}

    async def fake_retranslate_minority(**kwargs):
        aux_calls.append(("reconcile", reconcile_model, kwargs["rate_limiter"]))
        return 1

    monkeypatch.setattr("utils.qc_funnel.run_repair_pass", fake_run_repair_pass)
    monkeypatch.setattr(
        "utils.qc_funnel.validate_lines",
        lambda *args, **kwargs: [{"index": 0, "issues": ["dummy validator ticket"]}],
    )
    monkeypatch.setattr(atomic_mod, "_translate_missing_lines_with_context", fake_context_fallback)
    monkeypatch.setattr(atomic_mod, "_retranslate_minority_lines", fake_retranslate_minority)
    monkeypatch.setattr(
        "utils.consistency._select_ledger_candidates",
        lambda **kwargs: ["Hero"],
    )

    async def fake_ledger(**kwargs):
        return [{"term": "Hero", "canonical": "Ήρωας", "minority_lines": [{"index": 0}]}]

    monkeypatch.setattr("utils.consistency.build_intra_episode_ledger", fake_ledger)

    job_id = create_job("aux_limiter_routing")

    ok = await atomic_mod._translate_episode_atomic(
        job_id=job_id,
        project_name=project_name,
        episode_name="S01E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=primary_limiter,
        model_name=primary_model,
        global_config={
            "context_cache_enabled": False,
            "whole_episode_translation": False,
            "repair_pass_enabled": True,
            "intra_episode_reconcile_enabled": True,
            "daily_limit_policy": "auto_fallback",
            "character_profiles_enabled": False,
            "tm_enabled": False,
            "episode_summaries_enabled": False,
        },
    )

    assert ok is True
    # Expect: missing-line repair, batched context fallback, validator repair, and minority-line reconciliation
    stages = [c[0] for c in aux_calls]
    assert "repair" in stages
    assert "context_fallback" in stages
    assert "reconcile" in stages
    for stage, model_used, limiter_used in aux_calls:
        assert model_used == reconcile_model
        assert limiter_used is reconcile_limiter, f"{stage} used wrong limiter: {limiter_used.model_name}"
        assert limiter_used is not primary_limiter
        assert limiter_used is not fallback_limiter

