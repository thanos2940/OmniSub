import pytest
import asyncio
import time
from utils.rate_limiter import RateLimiter, ProxyRateLimiter, PerModelRateLimiter, DailyLimitExhausted, active_model_var
from utils.concurrency_controller import concurrency_manager
from utils.api_call_wrapper import is_daily_quota_error


@pytest.mark.asyncio
async def test_count_does_not_gate_daily_limit():
    """Daily exhaustion is response-driven now: exceeding the configured count
    must NOT halt the model as long as the API hasn't returned a daily 429."""
    limiter = RateLimiter(requests_per_minute=1000, daily_limit=1)
    limiter._daily_count = 50  # way over the configured 'limit', but no API signal
    # Should acquire fine — we no longer count our way to exhaustion.
    await limiter.acquire()
    assert limiter._daily_exhausted is False


@pytest.mark.asyncio
async def test_api_signal_latches_daily_limit():
    """A real daily-quota response latches exhaustion and blocks further acquires."""
    limiter = RateLimiter(requests_per_minute=1000, daily_limit=1500)
    limiter.trigger_daily_limit()
    assert limiter._daily_exhausted is True
    with pytest.raises(DailyLimitExhausted):
        await limiter.acquire()


def test_maybe_reset_daily_lifts_latch_after_boundary():
    """maybe_reset_daily clears the latch once past the reset boundary, so paused
    work recovers even when no acquire() runs."""
    limiter = RateLimiter(requests_per_minute=10, daily_limit=10)
    limiter.trigger_daily_limit()
    # Boundary in the past -> latch should lift.
    limiter._daily_reset = time.time() - 1
    assert limiter.maybe_reset_daily() is False
    assert limiter._daily_exhausted is False
    # Boundary in the future -> latch stays.
    limiter.trigger_daily_limit()
    limiter._daily_reset = time.time() + 3600
    assert limiter.maybe_reset_daily() is True


def test_is_daily_quota_error_distinguishes_per_day_from_per_minute():
    per_day = Exception(
        "429 Resource exhausted. quotaId: GenerateRequestsPerDayPerProjectPerModel"
    )
    per_minute = Exception(
        "429 Resource exhausted. quotaId: GenerateRequestsPerMinutePerProjectPerModel"
    )
    assert is_daily_quota_error(per_day) is True
    assert is_daily_quota_error(per_minute) is False


def test_probe_scheduling_and_clear():
    """trigger schedules a probe; should_probe_daily gates on the window; clear lifts."""
    limiter = RateLimiter(requests_per_minute=10, daily_limit=10)
    limiter.trigger_daily_limit()
    assert limiter._daily_exhausted is True
    # Probe window is in the future -> not due yet.
    assert limiter._next_daily_probe > time.time()
    assert limiter.should_probe_daily() is False
    # Force the window open -> due.
    limiter._next_daily_probe = time.time() - 1
    assert limiter.should_probe_daily() is True
    # Defer pushes it back out.
    limiter.defer_probe()
    assert limiter.should_probe_daily() is False
    # Clear lifts the latch entirely.
    limiter.clear_daily_limit()
    assert limiter._daily_exhausted is False
    assert limiter._daily_count == 0
    assert limiter.should_probe_daily() is False


@pytest.mark.asyncio
async def test_recheck_clears_available_model(monkeypatch):
    """recheck_daily_limits lifts the latch for a model the probe reports available."""
    import utils.daily_limit_probe as probe_mod
    from utils.rate_limiter import per_model_rate_limiter

    model = "gemini-test-probe"
    limiter = per_model_rate_limiter.get_limiter(model)
    limiter.trigger_daily_limit()
    assert model in per_model_rate_limiter.exhausted_models()

    async def fake_probe(m):
        return {"model": m, "available": True, "reason": "stub"}
    monkeypatch.setattr(probe_mod, "probe_model_quota", fake_probe)

    out = await probe_mod.recheck_daily_limits(force=True)
    assert model in out["cleared"]
    assert limiter._daily_exhausted is False


@pytest.mark.asyncio
async def test_recheck_defers_when_still_limited(monkeypatch):
    """recheck keeps the latch and defers the probe when the API still says exhausted."""
    import utils.daily_limit_probe as probe_mod
    from utils.rate_limiter import per_model_rate_limiter

    model = "gemini-test-probe-2"
    limiter = per_model_rate_limiter.get_limiter(model)
    limiter.trigger_daily_limit()
    limiter._next_daily_probe = time.time() - 1  # make it due

    async def fake_probe(m):
        return {"model": m, "available": False, "reason": "daily quota still exhausted"}
    monkeypatch.setattr(probe_mod, "probe_model_quota", fake_probe)

    out = await probe_mod.recheck_daily_limits(force=False)
    assert out["cleared"] == []
    assert limiter._daily_exhausted is True
    assert limiter.should_probe_daily() is False  # deferred

@pytest.mark.asyncio
async def test_proxy_rate_limiter_throttles_exhausted_model():
    """Test that ProxyRateLimiter raises DailyLimitExhausted for exhausted models."""
    limiter = RateLimiter(requests_per_minute=1, daily_limit=1)
    limiter._tokens = 0.0
    limiter._daily_count = 1
    limiter._daily_exhausted = True

    pml = PerModelRateLimiter()
    pml._limiters['gemini-1.5-flash'] = limiter
    proxy = ProxyRateLimiter(pml)

    active_model_var.set("gemini-1.5-flash")
    with pytest.raises(DailyLimitExhausted):
        await proxy.acquire()


def test_clear_daily_exhausted_latch_preserves_count():
    limiter = RateLimiter(requests_per_minute=10, daily_limit=10)
    limiter.trigger_daily_limit()
    assert limiter._daily_exhausted is True
    # Save the current count (trigger sets it to daily_limit)
    original_count = limiter._daily_count
    
    limiter.clear_daily_exhausted_latch()
    assert limiter._daily_exhausted is False
    assert limiter._daily_count == original_count
    assert limiter._next_daily_probe == 0.0


def test_load_state_preserves_latch_until_reset_boundary(monkeypatch, tmp_path):
    """A response-driven daily latch must survive a restart: it is NOT cleared just
    because the informational count is under the configured rpd (the real per-model
    quota is often far lower). Only crossing the daily-reset boundary lifts it on load."""
    state_file = tmp_path / "rate_limiter_state.json"
    monkeypatch.setattr(PerModelRateLimiter, "STATE_FILE", state_file)

    import utils.storage as storage_mod
    monkeypatch.setattr(storage_mod, "load_global_config", lambda: {
        "rate_limits": {"model-a": {"rpm": 10, "rpd": 1000}}
    })

    import json

    # Case 1: reset boundary in the FUTURE -> the latch must persist across restart,
    # even though daily_count (500) < daily_limit (1000). Otherwise we'd immediately
    # re-hammer a key the API already told us is out for the day.
    state_file.write_text(json.dumps({
        "model-a": {
            "daily_count": 500,
            "daily_reset": time.time() + 3600,
            "daily_exhausted": True,
            "backoff_until": 0.0,
            "tokens": 10.0,
            "last_refill": time.time(),
            "next_daily_probe": time.time() + 1800,
        }
    }))
    limiter = PerModelRateLimiter().get_limiter("model-a")
    assert limiter._daily_exhausted is True
    assert limiter._daily_count == 500

    # Case 2: reset boundary in the PAST -> the latch lifts on load and the count resets.
    state_file.write_text(json.dumps({
        "model-a": {
            "daily_count": 500,
            "daily_reset": time.time() - 1,
            "daily_exhausted": True,
            "backoff_until": 0.0,
            "tokens": 10.0,
            "last_refill": time.time(),
            "next_daily_probe": time.time() + 1800,
        }
    }))
    limiter2 = PerModelRateLimiter().get_limiter("model-a")
    assert limiter2._daily_exhausted is False
    assert limiter2._daily_count == 0


@pytest.mark.asyncio
async def test_rate_limited_call_clears_latch_on_success():
    from utils.api_call_wrapper import rate_limited_call
    
    class DummyLimiter:
        def __init__(self):
            self.called_clear_latch = False
            
        async def acquire(self):
            pass
            
        def clear_daily_exhausted_latch(self):
            self.called_clear_latch = True
            
    limiter = DummyLimiter()
    
    async def fake_api():
        return "success"
        
    res = await rate_limited_call(fake_api, limiter)
    assert res == "success"
    assert limiter.called_clear_latch is True


def test_is_daily_quota_error_bypasses_on_per_minute_overlap():
    mixed_msg = Exception(
        "429 Quota exceeded for resource limit 'Generate requests per minute'. daily limit: 1500"
    )
    assert is_daily_quota_error(mixed_msg) is False


def test_is_daily_quota_error_expanded_markers():
    daily_err_1 = Exception("429 ResourceExhausted: You have exhausted your daily quota. Please wait until tomorrow.")
    daily_err_2 = Exception("429 Quota exceeded for quota metric GenerateRequestsPerDayPerProjectPerModel")
    daily_err_3 = Exception("429 Free tier limit reached. Daily limit: 1500")
    
    rpm_err_1 = Exception("429 Quota exceeded for GenerateContent requests per minute per region")
    rpm_err_2 = Exception("429 ResourceExhausted: TPM limit exceeded")

    assert is_daily_quota_error(daily_err_1) is True
    assert is_daily_quota_error(daily_err_2) is True
    assert is_daily_quota_error(daily_err_3) is True

    assert is_daily_quota_error(rpm_err_1) is False
    assert is_daily_quota_error(rpm_err_2) is False


def test_trigger_daily_limit_aligns_probe_to_reset_boundary():
    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
    future_reset = time.time() + 7200
    limiter.trigger_daily_limit(reset_time=future_reset)

    assert limiter._daily_exhausted is True
    assert limiter._daily_reset == future_reset
    assert limiter._next_daily_probe == future_reset
    assert limiter.should_probe_daily() is False


@pytest.mark.asyncio
async def test_acquire_waits_for_backoff_until_without_token_consumption():
    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
    limiter.report_rate_limit(retry_after=0.1)  # 100ms backoff
    assert limiter._backoff_until > time.time()
    
    start_tokens = limiter._tokens
    start_count = limiter._daily_count
    
    start = time.time()
    await limiter.acquire()
    duration = time.time() - start

    assert duration >= 0.09
    assert limiter._daily_count == start_count + 1


@pytest.mark.asyncio
async def test_report_rate_limit_prevents_full_bucket_burst_after_60s_backoff(monkeypatch):
    """After a 60s 429 backoff on an empty bucket, acquire/acquire_sync must not refill the full RPM bucket."""
    import utils.rate_limiter as rl_mod

    now = [1000.0]
    monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])

    async_sleeps = []

    async def fake_async_sleep(duration):
        async_sleeps.append(duration)
        now[0] += duration

    sync_sleeps = []

    def fake_sync_sleep(duration):
        sync_sleeps.append(duration)
        now[0] += duration

    monkeypatch.setattr(rl_mod.asyncio, "sleep", fake_async_sleep)
    monkeypatch.setattr(rl_mod.time, "sleep", fake_sync_sleep)

    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
    for _ in range(15):
        await limiter.acquire()
    assert limiter._tokens == pytest.approx(0.0)
    assert async_sleeps == []

    # Trigger a 60s cooldown and jump to its end
    limiter.report_rate_limit(retry_after=60.0)
    assert limiter._backoff_until == pytest.approx(1060.0)
    assert limiter._last_refill == pytest.approx(1060.0)
    assert limiter._tokens == pytest.approx(0.0)

    now[0] = 1060.0
    await limiter.acquire()
    # Must pace at 15 RPM (4.0s per token) instead of refilling 15 tokens immediately
    assert async_sleeps == [pytest.approx(4.0)]

    # Verify acquire_sync also does not refill across a 60s backoff
    limiter.report_rate_limit(retry_after=60.0)
    now[0] = limiter._backoff_until
    limiter.acquire_sync()
    assert sync_sleeps == [pytest.approx(4.0)]


def test_report_rate_limit_monotonic_and_clamps_non_positive(monkeypatch):
    """A shorter 429 hint must not truncate a longer cooldown, and <=0 hints clamp to 0.0."""
    import utils.rate_limiter as rl_mod

    now = [1000.0]
    monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])

    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
    limiter.report_rate_limit(retry_after=60.0)
    assert limiter._backoff_until == pytest.approx(1060.0)
    assert limiter._last_refill == pytest.approx(1060.0)

    # A shorter 5s report 5s later must not shorten the 60s cooldown
    now[0] = 1005.0
    limiter.report_rate_limit(retry_after=5.0)
    assert limiter._backoff_until == pytest.approx(1060.0)
    assert limiter._last_refill == pytest.approx(1060.0)

    # Negative and zero hints must never move deadlines backward
    limiter.report_rate_limit(retry_after=-10.0)
    limiter.report_rate_limit(retry_after=0.0)
    assert limiter._backoff_until == pytest.approx(1060.0)
    assert limiter._last_refill == pytest.approx(1060.0)

    # On a fresh limiter, negative retry_after clamps to 0.0
    now[0] = 2000.0
    fresh = RateLimiter(requests_per_minute=15, daily_limit=1500)
    fresh.report_rate_limit(retry_after=-5.0)
    assert fresh._backoff_until == pytest.approx(2000.0)
    assert fresh._last_refill == pytest.approx(2000.0)


def test_load_state_aligns_last_refill_with_active_backoff(monkeypatch, tmp_path):
    """Loading persisted state with an active cooldown aligns _last_refill to _backoff_until."""
    import json
    import utils.storage as storage_mod

    state_file = tmp_path / "rate_limiter_state.json"
    monkeypatch.setattr(PerModelRateLimiter, "STATE_FILE", state_file)
    monkeypatch.setattr(storage_mod, "load_global_config", lambda: {
        "rate_limits": {"model-a": {"rpm": 15, "rpd": 1500}}
    })

    now = time.time()
    backoff_until = now + 60.0
    state_file.write_text(json.dumps({
        "model-a": {
            "daily_count": 15,
            "daily_reset": now + 3600,
            "daily_exhausted": False,
            "backoff_until": backoff_until,
            "tokens": 0.0,
            "last_refill": now - 10.0,
            "next_daily_probe": 0.0,
        }
    }))

    limiter = PerModelRateLimiter().get_limiter("model-a")
    assert limiter._backoff_until == pytest.approx(backoff_until)
    assert limiter._last_refill == pytest.approx(backoff_until)


@pytest.mark.asyncio
async def test_acquire_rechecks_backoff_after_token_sleep_and_repaces(monkeypatch):
    """Queued async sleepers waking into an active backoff must wait out backoff and re-pace."""
    import utils.rate_limiter as rl_mod

    now = [1000.0]
    monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])

    sleeps = []
    triggered = False

    async def fake_sleep(duration):
        nonlocal triggered
        sleeps.append(duration)
        if not triggered:
            # Mid-sleep 429 backoff fires 1.0s into the 4.0s token wait
            triggered = True
            now[0] += 1.0
            limiter.report_rate_limit(retry_after=10.0)  # backoff_until = 1011.0
            # Caller finishes original 4.0s sleep -> wakes at 1004.0 (7.0s left in backoff)
            now[0] += duration - 1.0
        else:
            now[0] += duration

    monkeypatch.setattr(rl_mod.asyncio, "sleep", fake_sleep)

    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
    limiter._tokens = 0.0
    limiter._last_refill = now[0]

    await limiter.acquire()

    # 1) 4.0s initial token wait -> wakes at 1004.0, sees backoff_until=1011.0
    # 2) 7.0s backoff wait -> wakes at 1011.0, reservation cleared
    # 3) 4.0s fresh token-refill pace after backoff -> commits at 1015.0
    assert sleeps == [pytest.approx(4.0), pytest.approx(7.0), pytest.approx(4.0)]
    assert now[0] == pytest.approx(1015.0)
    assert limiter._daily_count == 1
    assert limiter._tokens == pytest.approx(0.0)
    assert limiter._last_refill == pytest.approx(1015.0)


@pytest.mark.asyncio
async def test_acquire_concurrent_sleepers_respect_mid_sleep_backoff():
    """Multiple concurrent async sleepers must not fire into an active backoff window."""
    limiter = RateLimiter(requests_per_minute=600, daily_limit=1500)  # 0.1s per token
    limiter._tokens = 0.0
    limiter._last_refill = time.time()

    completion_times = []

    async def worker():
        await limiter.acquire()
        completion_times.append(time.time())

    tasks = [asyncio.create_task(worker()) for _ in range(4)]
    # Let all 4 tasks enter token-refill sleep
    await asyncio.sleep(0.02)

    backoff_duration = 0.25
    limiter.report_rate_limit(retry_after=backoff_duration)
    backoff_until = limiter._backoff_until

    await asyncio.gather(*tasks)

    assert len(completion_times) == 4
    assert all(t >= backoff_until - 0.005 for t in completion_times)
    assert limiter._daily_count == 4


def test_acquire_sync_rechecks_backoff_after_token_sleep_and_repaces(monkeypatch):
    """Sync caller waking into an active backoff must wait out backoff and re-pace."""
    import utils.rate_limiter as rl_mod

    now = [2000.0]
    monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])

    sleeps = []
    triggered = False

    def fake_sleep(duration):
        nonlocal triggered
        sleeps.append(duration)
        if not triggered:
            triggered = True
            now[0] += 1.0
            limiter.report_rate_limit(retry_after=10.0)  # backoff_until = 2011.0
            now[0] += duration - 1.0
        else:
            now[0] += duration

    monkeypatch.setattr(rl_mod.time, "sleep", fake_sleep)

    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
    limiter._tokens = 0.0
    limiter._last_refill = now[0]

    limiter.acquire_sync()

    assert sleeps == [pytest.approx(4.0), pytest.approx(7.0), pytest.approx(4.0)]
    assert now[0] == pytest.approx(2015.0)
    assert limiter._daily_count == 1
    assert limiter._tokens == pytest.approx(0.0)
    assert limiter._last_refill == pytest.approx(2015.0)


@pytest.mark.asyncio
async def test_acquire_rechecks_daily_exhaustion_after_token_sleep(monkeypatch):
    """Async sleepers waking after trigger_daily_limit must raise DailyLimitExhausted without inflating counts."""
    success_calls = []
    monkeypatch.setattr(concurrency_manager, "on_success", lambda model: success_calls.append(model))

    limiter = RateLimiter(requests_per_minute=600, daily_limit=1500, model_name="test-daily-async")
    limiter._tokens = 0.0
    limiter._last_refill = time.time()

    async def worker():
        await limiter.acquire()

    tasks = [asyncio.create_task(worker()) for _ in range(3)]
    await asyncio.sleep(0.02)

    limiter.trigger_daily_limit()

    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert len(results) == 3
    assert all(isinstance(r, DailyLimitExhausted) for r in results)
    assert limiter._daily_count == 0
    assert success_calls == []


def test_acquire_sync_rechecks_daily_exhaustion_after_token_sleep(monkeypatch):
    """Sync caller waking after trigger_daily_limit must raise DailyLimitExhausted without inflating counts."""
    import utils.rate_limiter as rl_mod

    now = [3000.0]
    monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])

    success_calls = []
    monkeypatch.setattr(concurrency_manager, "on_success", lambda model: success_calls.append(model))

    sleeps = []

    def fake_sleep(duration):
        sleeps.append(duration)
        limiter.trigger_daily_limit()
        now[0] += duration

    monkeypatch.setattr(rl_mod.time, "sleep", fake_sleep)

    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500, model_name="test-daily-sync")
    limiter._tokens = 0.0
    limiter._last_refill = now[0]

    with pytest.raises(DailyLimitExhausted):
        limiter.acquire_sync()

    assert sleeps == [pytest.approx(4.0)]
    assert limiter._daily_count == 0
    assert success_calls == []


@pytest.mark.asyncio
async def test_token_sleep_single_charge_and_cancellation_accounting(monkeypatch):
    """Normal token-refill sleep charges exactly one token and one daily count; cancellation charges zero."""
    import utils.rate_limiter as rl_mod

    now = [4000.0]
    monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])

    async_sleeps = []
    sync_sleeps = []

    async def fake_async_sleep(duration):
        async_sleeps.append(duration)
        now[0] += duration

    def fake_sync_sleep(duration):
        sync_sleeps.append(duration)
        now[0] += duration

    monkeypatch.setattr(rl_mod.asyncio, "sleep", fake_async_sleep)
    monkeypatch.setattr(rl_mod.time, "sleep", fake_sync_sleep)

    # 1. Async single-charge check
    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
    limiter._tokens = 0.0
    limiter._last_refill = now[0]

    await limiter.acquire()
    assert async_sleeps == [pytest.approx(4.0)]
    assert limiter._daily_count == 1
    assert limiter._tokens == pytest.approx(0.0)
    assert limiter._last_refill == pytest.approx(4004.0)

    # 2. Sync single-charge check
    limiter.acquire_sync()
    assert sync_sleeps == [pytest.approx(4.0)]
    assert limiter._daily_count == 2
    assert limiter._tokens == pytest.approx(0.0)
    assert limiter._last_refill == pytest.approx(4008.0)

    # 3. Cancelled async sleeper must not increment _daily_count or call on_success
    success_calls = []
    monkeypatch.setattr(concurrency_manager, "on_success", lambda model: success_calls.append(model))

    async def cancelling_sleep(duration):
        raise asyncio.CancelledError()

    monkeypatch.setattr(rl_mod.asyncio, "sleep", cancelling_sleep)

    with pytest.raises(asyncio.CancelledError):
        await limiter.acquire()

    assert limiter._daily_count == 2
    assert success_calls == []


@pytest.mark.asyncio
async def test_acquire_and_acquire_sync_do_not_ramp_concurrency():
    """Local token acquisition without report_success must leave adaptive concurrency at base."""
    model = "test-no-premature-ramp"
    prev_state = (concurrency_manager.enabled, concurrency_manager.base, concurrency_manager.c_max)
    prev_ctrl = concurrency_manager._controllers.pop(model, None)
    try:
        concurrency_manager.set_defaults(enabled=True, base=2, c_max=6)
        limiter = RateLimiter(requests_per_minute=10000, daily_limit=1500, model_name=model)

        for _ in range(15):
            await limiter.acquire()
        for _ in range(15):
            limiter.acquire_sync()

        assert concurrency_manager.current(model) == 2
        assert concurrency_manager._get(model)._success_streak == 0
    finally:
        concurrency_manager.set_defaults(*prev_state)
        concurrency_manager._controllers.pop(model, None)
        if prev_ctrl is not None:
            concurrency_manager._controllers[model] = prev_ctrl


def test_report_success_ramps_rate_limiter_and_proxy_while_noop_is_inert():
    """RateLimiter and ProxyRateLimiter ramp after 5 report_success calls; NoOpRateLimiter is inert."""
    from utils.rate_limiter import NoOpRateLimiter

    model = "test-report-success-ramp"
    prev_state = (concurrency_manager.enabled, concurrency_manager.base, concurrency_manager.c_max)
    prev_ctrl = concurrency_manager._controllers.pop(model, None)
    prev_local = concurrency_manager._controllers.pop("local", None)
    try:
        concurrency_manager.set_defaults(enabled=True, base=2, c_max=4)
        limiter = RateLimiter(requests_per_minute=1000, daily_limit=1500, model_name=model)

        # 4 successes are not enough to ramp yet
        for _ in range(4):
            limiter.report_success()
        assert concurrency_manager.current(model) == 2
        assert concurrency_manager._get(model)._success_streak == 4

        # 5th success ramps 2 -> 3 and resets streak
        limiter.report_success()
        assert concurrency_manager.current(model) == 3
        assert concurrency_manager._get(model)._success_streak == 0

        # ProxyRateLimiter delegates report_success to active model limiter (ramps 3 -> 4, capped at c_max=4)
        pml = PerModelRateLimiter()
        pml._limiters[model] = limiter
        proxy = ProxyRateLimiter(pml)
        token = active_model_var.set(model)
        try:
            for _ in range(10):
                proxy.report_success()
        finally:
            active_model_var.reset(token)

        assert concurrency_manager.current(model) == 4
        assert concurrency_manager._get(model)._success_streak == 5

        # 429 via report_rate_limit halves _c (4 -> 2) and resets _success_streak
        limiter.report_rate_limit(retry_after=1.0)
        assert concurrency_manager.current(model) == 2
        assert concurrency_manager._get(model)._success_streak == 0

        # Repeated 429s clamp _c at 1
        limiter.report_rate_limit(retry_after=1.0)
        limiter.report_rate_limit(retry_after=1.0)
        assert concurrency_manager.current(model) == 1
        assert concurrency_manager._get(model)._success_streak == 0

        # NoOpRateLimiter.report_success is completely inert
        noop = NoOpRateLimiter()
        for _ in range(10):
            noop.report_success()
        assert "local" not in concurrency_manager._controllers
    finally:
        concurrency_manager.set_defaults(*prev_state)
        concurrency_manager._controllers.pop(model, None)
        concurrency_manager._controllers.pop("local", None)
        if prev_ctrl is not None:
            concurrency_manager._controllers[model] = prev_ctrl
        if prev_local is not None:
            concurrency_manager._controllers["local"] = prev_local


def test_report_success_does_not_hold_rate_limiter_lock(monkeypatch):
    """RateLimiter.report_success must invoke concurrency_manager.on_success without holding RateLimiter._lock."""
    import threading

    limiter = RateLimiter(requests_per_minute=1000, daily_limit=1500, model_name="test-no-lock-nesting")
    lock_free_from_other_thread = []

    def check_lock(_model):
        acquired = []

        def probe():
            got = limiter._lock.acquire(blocking=False)
            acquired.append(got)
            if got:
                limiter._lock.release()

        t = threading.Thread(target=probe)
        t.start()
        t.join()
        lock_free_from_other_thread.append(acquired[0])

    monkeypatch.setattr(concurrency_manager, "on_success", check_lock)
    limiter.report_success()
    assert lock_free_from_other_thread == [True]


def test_concurrency_manager_thread_safe_mutations():
    """Concurrent threads calling set_defaults, on_success, on_rate_limited, current, and stats stay consistent."""
    import threading
    from utils.concurrency_controller import ConcurrencyManager

    mgr = ConcurrencyManager()
    mgr.set_defaults(enabled=True, base=1, c_max=100)
    model = "thread-safe-model"

    num_threads = 10
    calls_per_thread = 50  # 500 total on_success calls -> exactly +100, capped at c_max=100

    barrier = threading.Barrier(num_threads)
    errors = []

    def worker():
        try:
            barrier.wait()
            for _ in range(calls_per_thread):
                mgr.on_success(model)
                val = mgr.current(model)
                assert 1 <= val <= 100
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    # Base=1 + floor(500 / 5) = 101, capped at c_max=100.
    # Reaching c_max=100 after 495 calls leaves 5 calls where _c == c_max (streak increments without lost updates).
    assert mgr.current(model) == 100
    assert mgr.stats() == {model: 100}

    # Mixed concurrent on_success, on_rate_limited, set_defaults, and reads must not raise or corrupt bounds
    stop_event = threading.Event()
    mixed_errors = []

    def mutator_success():
        try:
            while not stop_event.is_set():
                mgr.on_success(model)
        except Exception as exc:
            mixed_errors.append(exc)

    def mutator_limit():
        try:
            while not stop_event.is_set():
                mgr.on_rate_limited(model)
        except Exception as exc:
            mixed_errors.append(exc)

    def mutator_defaults():
        try:
            toggle = False
            while not stop_event.is_set():
                toggle = not toggle
                mgr.set_defaults(enabled=True, base=2, c_max=8 if toggle else 6)
                val = mgr.current(model)
                assert 1 <= val <= 8
                mgr.stats()
        except Exception as exc:
            mixed_errors.append(exc)

    mixed_threads = [
        threading.Thread(target=mutator_success),
        threading.Thread(target=mutator_success),
        threading.Thread(target=mutator_limit),
        threading.Thread(target=mutator_defaults),
    ]
    for t in mixed_threads:
        t.start()
    time.sleep(0.1)
    stop_event.set()
    for t in mixed_threads:
        t.join()

    assert mixed_errors == []
    final_val = mgr.current(model)
    assert 1 <= final_val <= mgr.c_max




