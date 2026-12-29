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

    # 3. Cancelled async sleeper must not increment _daily_count, call on_success, or leak _last_refill
    success_calls = []
    monkeypatch.setattr(concurrency_manager, "on_success", lambda model: success_calls.append(model))

    async def cancelling_sleep(duration):
        raise asyncio.CancelledError()

    monkeypatch.setattr(rl_mod.asyncio, "sleep", cancelling_sleep)

    with pytest.raises(asyncio.CancelledError):
        await limiter.acquire()

    assert limiter._daily_count == 2
    assert success_calls == []
    assert limiter._last_refill == pytest.approx(4008.0)

    # Subsequent caller must commit within one normal interval (4.0s) with no phantom delay
    monkeypatch.setattr(rl_mod.asyncio, "sleep", fake_async_sleep)
    async_sleeps.clear()
    await limiter.acquire()
    assert async_sleeps == [pytest.approx(4.0)]
    assert limiter._daily_count == 3
    assert limiter._last_refill == pytest.approx(4012.0)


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


@pytest.mark.asyncio
async def test_virtual_clock_cancel_10_queued_callers_no_phantom_stall(monkeypatch):
    """Cancelling 10 queued callers at 15 RPM leaves _daily_count == 0, refunds _last_refill,
    and allows the next caller to acquire within one normal 4.0s interval instead of 44.0s."""
    import utils.rate_limiter as rl_mod

    now = [1000.0]
    monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])

    waiter_futures = []
    real_sleep = asyncio.sleep

    async def controllable_sleep(duration):
        fut = asyncio.get_running_loop().create_future()
        waiter_futures.append((duration, fut))
        await fut

    monkeypatch.setattr(rl_mod.asyncio, "sleep", controllable_sleep)

    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
    limiter._tokens = 0.0
    limiter._last_refill = now[0]

    tasks = [asyncio.create_task(limiter.acquire()) for _ in range(10)]
    # Yield so all 10 tasks reserve slots and enter sleep
    for _ in range(20):
        if len(waiter_futures) == 10:
            break
        await real_sleep(0)

    assert len(waiter_futures) == 10
    assert limiter._last_refill == pytest.approx(1040.0)
    assert [d for d, _ in waiter_futures] == [pytest.approx(4.0 * i) for i in range(1, 11)]

    # Cancel all 10 queued tasks
    for t in tasks:
        t.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(r, asyncio.CancelledError) for r in results)

    assert limiter._daily_count == 0
    assert limiter._last_refill == pytest.approx(1000.0)

    # Next caller should only wait one normal 4.0s interval (not 44.0s)
    next_sleeps = []

    async def advancing_sleep(duration):
        next_sleeps.append(duration)
        now[0] += duration

    monkeypatch.setattr(rl_mod.asyncio, "sleep", advancing_sleep)
    await limiter.acquire()

    assert next_sleeps == [pytest.approx(4.0)]
    assert now[0] == pytest.approx(1004.0)
    assert limiter._daily_count == 1
    assert limiter._last_refill == pytest.approx(1004.0)


@pytest.mark.asyncio
async def test_virtual_clock_partial_cancel_and_post_429_cancel_do_not_corrupt_last_refill(monkeypatch):
    """Partial cancellation refunds only cancelled slots; cancellation after a 429 epoch bump
    must not refund or pull back the post-429 _last_refill."""
    import utils.rate_limiter as rl_mod

    now = [2000.0]
    monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])

    waiter_futures = []
    real_sleep = asyncio.sleep

    async def controllable_sleep(duration):
        fut = asyncio.get_running_loop().create_future()
        waiter_futures.append((duration, fut))
        await fut

    monkeypatch.setattr(rl_mod.asyncio, "sleep", controllable_sleep)

    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
    limiter._tokens = 0.0
    limiter._last_refill = now[0]

    # Queue 4 callers -> _last_refill = 2016.0
    tasks = [asyncio.create_task(limiter.acquire()) for _ in range(4)]
    for _ in range(20):
        if len(waiter_futures) == 4:
            break
        await real_sleep(0)
    assert limiter._last_refill == pytest.approx(2016.0)

    # Cancel 2 of the 4 callers -> _last_refill refunds 8.0s to 2008.0
    tasks[2].cancel()
    tasks[3].cancel()
    res = await asyncio.gather(tasks[2], tasks[3], return_exceptions=True)
    assert all(isinstance(r, asyncio.CancelledError) for r in res)
    assert limiter._last_refill == pytest.approx(2008.0)

    # Trigger a 429 backoff -> epoch increments and _last_refill resets to 2010.0
    limiter.report_rate_limit(retry_after=10.0)
    assert limiter._backoff_epoch == 1
    assert limiter._last_refill == pytest.approx(2010.0)

    # Cancel remaining pre-429 callers -> must NOT refund post-429 _last_refill
    tasks[0].cancel()
    tasks[1].cancel()
    res2 = await asyncio.gather(tasks[0], tasks[1], return_exceptions=True)
    assert all(isinstance(r, asyncio.CancelledError) for r in res2)
    assert limiter._last_refill == pytest.approx(2010.0)
    assert limiter._daily_count == 0


@pytest.mark.asyncio
async def test_virtual_clock_6_concurrent_callers_short_10s_429_uniform_repacing(monkeypatch):
    """6 concurrent callers at 15 RPM with a short 10s 429 must neither bypass backoff
    nor be double-charged beyond the post-backoff RPM schedule."""
    import heapq
    import utils.rate_limiter as rl_mod

    now = [1000.0]
    monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])

    # Deterministic virtual-clock event queue: (wake_time, seq, future)
    heap = []
    seq = 0
    real_sleep = asyncio.sleep

    async def virtual_sleep(duration):
        nonlocal seq
        seq += 1
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(heap, (now[0] + duration, seq, fut))
        await fut

    monkeypatch.setattr(rl_mod.asyncio, "sleep", virtual_sleep)

    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
    limiter._tokens = 0.0
    limiter._last_refill = now[0]

    commit_times = []

    async def worker():
        await limiter.acquire()
        commit_times.append(now[0])

    tasks = [asyncio.create_task(worker()) for _ in range(6)]
    # Let all 6 callers reserve pre-429 slots (1004, 1008, 1012, 1016, 1020, 1024)
    for _ in range(20):
        if len(heap) == 6:
            break
        await real_sleep(0)
    assert len(heap) == 6
    assert limiter._last_refill == pytest.approx(1024.0)

    # At t=1001.0, an in-flight call reports a short 10s 429 (backoff_until = 1011.0 < 1024.0)
    now[0] = 1001.0
    limiter.report_rate_limit(retry_after=10.0)
    assert limiter._backoff_until == pytest.approx(1011.0)
    assert limiter._last_refill == pytest.approx(1011.0)
    assert limiter._backoff_epoch == 1

    # Drive the virtual clock until all 6 callers finish
    while heap:
        next_t, _, fut = heapq.heappop(heap)
        now[0] = next_t
        if not fut.done():
            fut.set_result(None)
        # Drain all ready waiters at the exact same timestamp
        while heap and heap[0][0] == next_t:
            _, _, same_fut = heapq.heappop(heap)
            if not same_fut.done():
                same_fut.set_result(None)
        for _ in range(5):
            await real_sleep(0)

    await asyncio.gather(*tasks)

    # All 6 callers commit strictly after backoff_until (1011.0) on a clean 4.0s RPM cadence
    expected = [1015.0, 1019.0, 1023.0, 1027.0, 1031.0, 1035.0]
    assert commit_times == [pytest.approx(t) for t in expected]
    assert limiter._daily_count == 6
    assert limiter._last_refill == pytest.approx(1035.0)


@pytest.mark.asyncio
async def test_virtual_clock_long_429_backoff_async(monkeypatch):
    """Long 429 backoff (longer than queued horizon) resets all queued async callers cleanly."""
    import heapq
    import utils.rate_limiter as rl_mod

    now = [5000.0]
    monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])

    heap = []
    seq = 0
    real_sleep = asyncio.sleep

    async def virtual_sleep(duration):
        nonlocal seq
        seq += 1
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(heap, (now[0] + duration, seq, fut))
        await fut

    monkeypatch.setattr(rl_mod.asyncio, "sleep", virtual_sleep)

    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
    limiter._tokens = 0.0
    limiter._last_refill = now[0]

    commit_times = []

    async def worker():
        await limiter.acquire()
        commit_times.append(now[0])

    tasks = [asyncio.create_task(worker()) for _ in range(3)]
    for _ in range(20):
        if len(heap) == 3:
            break
        await real_sleep(0)
    assert limiter._last_refill == pytest.approx(5012.0)

    # 60s 429 at t=5001.0 -> backoff_until = 5061.0
    now[0] = 5001.0
    limiter.report_rate_limit(retry_after=60.0)
    assert limiter._backoff_until == pytest.approx(5061.0)
    assert limiter._last_refill == pytest.approx(5061.0)

    while heap:
        next_t, _, fut = heapq.heappop(heap)
        now[0] = next_t
        if not fut.done():
            fut.set_result(None)
        while heap and heap[0][0] == next_t:
            _, _, same_fut = heapq.heappop(heap)
            if not same_fut.done():
                same_fut.set_result(None)
        for _ in range(5):
            await real_sleep(0)

    await asyncio.gather(*tasks)

    assert commit_times == [pytest.approx(5065.0), pytest.approx(5069.0), pytest.approx(5073.0)]
    assert limiter._daily_count == 3


def test_acquire_sync_cancellation_rollback_and_backoff_epochs(monkeypatch):
    """acquire_sync refunds _last_refill on interruption, invalidates stale reservations
    across short/long 429 epochs, and handles daily exhaustion without leaking reservations."""
    import utils.rate_limiter as rl_mod

    now = [6000.0]
    monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])

    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
    limiter._tokens = 0.0
    limiter._last_refill = now[0]

    # 1. Interruption (BaseException) during time.sleep refunds _last_refill
    def interrupting_sleep(duration):
        raise KeyboardInterrupt()

    monkeypatch.setattr(rl_mod.time, "sleep", interrupting_sleep)
    with pytest.raises(KeyboardInterrupt):
        limiter.acquire_sync()

    assert limiter._daily_count == 0
    assert limiter._last_refill == pytest.approx(6000.0)

    # Subsequent sync caller commits in one normal 4.0s interval
    sleeps = []

    def normal_sleep(duration):
        sleeps.append(duration)
        now[0] += duration

    monkeypatch.setattr(rl_mod.time, "sleep", normal_sleep)
    limiter.acquire_sync()
    assert sleeps == [pytest.approx(4.0)]
    assert limiter._daily_count == 1
    assert limiter._last_refill == pytest.approx(6004.0)

    # 2. Short 429 that expires BEFORE the sync sleeper wakes up:
    # epoch mismatch must invalidate the stale reservation and force re-pacing.
    sleeps.clear()
    triggered_short = False

    def short_429_sleep(duration):
        nonlocal triggered_short
        sleeps.append(duration)
        if not triggered_short:
            triggered_short = True
            # 1s into a 4s token wait, a 2s 429 fires (backoff_until = 6007.0 < wake time 6008.0)
            now[0] += 1.0
            limiter.report_rate_limit(retry_after=2.0)  # backoff_until = 6007.0, epoch = 1
            now[0] += duration - 1.0  # wakes at 6008.0 (>= backoff_until, stale epoch 0 != 1)
        else:
            now[0] += duration

    monkeypatch.setattr(rl_mod.time, "sleep", short_429_sleep)
    limiter.acquire_sync()
    # At 6008.0, 1.0s elapsed since _last_refill=6007.0 -> 0.25 tokens refilled -> needs 3.0s more -> commits at 6011.0
    assert sleeps == [pytest.approx(4.0), pytest.approx(3.0)]
    assert now[0] == pytest.approx(6011.0)
    assert limiter._daily_count == 2
    assert limiter._last_refill == pytest.approx(6011.0)

    # 3. Long 429 backoff (60s) during sync token wait
    sleeps.clear()
    triggered_long = False

    def long_429_sleep(duration):
        nonlocal triggered_long
        sleeps.append(duration)
        if not triggered_long:
            triggered_long = True
            now[0] += 1.0
            limiter.report_rate_limit(retry_after=60.0)  # backoff_until = 6072.0, epoch = 2
            now[0] += duration - 1.0  # wakes at 6015.0 (57.0s left in backoff)
        else:
            now[0] += duration

    monkeypatch.setattr(rl_mod.time, "sleep", long_429_sleep)
    limiter.acquire_sync()
    assert sleeps == [pytest.approx(4.0), pytest.approx(57.0), pytest.approx(4.0)]
    assert now[0] == pytest.approx(6076.0)
    assert limiter._daily_count == 3
    assert limiter._last_refill == pytest.approx(6076.0)

    # 4. Cancellation after a mid-sleep 429 must NOT roll back post-429 _last_refill
    def backoff_then_interrupt(duration):
        now[0] += 1.0
        limiter.report_rate_limit(retry_after=10.0)  # backoff_until = 6087.0, epoch = 3
        raise KeyboardInterrupt()

    monkeypatch.setattr(rl_mod.time, "sleep", backoff_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        limiter.acquire_sync()
    assert limiter._backoff_epoch == 3
    assert limiter._last_refill == pytest.approx(6087.0)
    assert limiter._daily_count == 3


@pytest.mark.asyncio
async def test_concurrent_429_burst_deduplicates_concurrency_and_token_penalties(monkeypatch):
    """Three concurrent rate_limited_call tasks hitting 429 from one burst halve concurrency once and clamp tokens once."""
    import google.api_core.exceptions
    import utils.rate_limiter as rl_mod
    from utils.api_call_wrapper import rate_limited_call

    now = [8000.0]
    monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])

    model = "test-burst-dedup-model"
    prev_state = (concurrency_manager.enabled, concurrency_manager.base, concurrency_manager.c_max)
    prev_ctrl = concurrency_manager._controllers.pop(model, None)

    try:
        concurrency_manager.set_defaults(enabled=True, base=6, c_max=6)
        assert concurrency_manager.current(model) == 6

        limiter = RateLimiter(requests_per_minute=15, daily_limit=1500, model_name=model)
        pml = PerModelRateLimiter(backoff_jitter=0.0)
        pml._limiters[model] = limiter
        proxy = ProxyRateLimiter(pml)

        entered = 0
        all_entered = asyncio.Event()

        async def make_429_call(retry_after_secs: int):
            async def call():
                nonlocal entered
                entered += 1
                if entered == 3:
                    all_entered.set()
                await all_entered.wait()
                raise google.api_core.exceptions.TooManyRequests(
                    f"429 rpm exceeded, retry in {retry_after_secs}s"
                )

            with pytest.raises(google.api_core.exceptions.TooManyRequests):
                await rate_limited_call(call, rate_limiter=proxy, max_retries=0, base_delay=2.0)

        token = active_model_var.set(model)
        try:
            await asyncio.gather(
                make_429_call(10),
                make_429_call(15),
                make_429_call(12),
            )
        finally:
            active_model_var.reset(token)

        # Concurrency halved ONCE (6 -> 3), not collapsed to 1
        assert concurrency_manager.current(model) == 3
        # Tokens clamped ONCE (1.0), not re-halved to 0.5 / 0.25
        assert limiter._tokens == pytest.approx(1.0)
        # Single backoff epoch increment for the burst
        assert limiter._backoff_epoch == 1
        # Backoff window monotonically extended to max retry_after (15s) and _last_refill aligned
        assert limiter._backoff_until == pytest.approx(8015.0)
        assert limiter._last_refill == pytest.approx(8015.0)
    finally:
        concurrency_manager.set_defaults(*prev_state)
        concurrency_manager._controllers.pop(model, None)
        if prev_ctrl is not None:
            concurrency_manager._controllers[model] = prev_ctrl


def test_report_rate_limit_does_not_hold_rate_limiter_lock(monkeypatch):
    """RateLimiter.report_rate_limit must invoke concurrency_manager.on_rate_limited outside RateLimiter._lock."""
    import threading

    limiter = RateLimiter(requests_per_minute=1000, daily_limit=1500, model_name="test-429-no-lock-nesting")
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

    monkeypatch.setattr(concurrency_manager, "on_rate_limited", check_lock)
    limiter.report_rate_limit(retry_after=5.0)
    assert lock_free_from_other_thread == [True]


@pytest.mark.asyncio
async def test_rate_limiter_backoff_wake_jitter_async_and_sync(monkeypatch):
    """Optional positive wake jitter staggers backoff sleeps when enabled while staying exact at 0.0."""
    import utils.rate_limiter as rl_mod

    now = [9000.0]
    monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])
    monkeypatch.setattr(rl_mod.random, "uniform", lambda a, b: (a + b) * 0.5)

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

    # Async with positive backoff_jitter
    limiter_async = RateLimiter(requests_per_minute=15, daily_limit=1500, backoff_jitter=0.5)
    limiter_async.report_rate_limit(retry_after=10.0)
    await limiter_async.acquire()
    assert async_sleeps == [pytest.approx(10.25)]

    # Sync with positive backoff_jitter
    limiter_sync = RateLimiter(requests_per_minute=15, daily_limit=1500, backoff_jitter=0.4)
    limiter_sync.report_rate_limit(retry_after=10.0)
    limiter_sync.acquire_sync()
    assert sync_sleeps == [pytest.approx(10.2)]

    # Deterministic default (backoff_jitter=0.0) stays exact
    async_sleeps.clear()
    limiter_exact = RateLimiter(requests_per_minute=15, daily_limit=1500)
    limiter_exact.report_rate_limit(retry_after=10.0)
    await limiter_exact.acquire()
    assert async_sleeps == [pytest.approx(10.0)]


@pytest.mark.asyncio
async def test_global_inflight_semaphore_caps_multi_episode_concurrency(monkeypatch):
    """Multiple concurrent episodes with concurrent_scenes=3 never exceed the shared global in-flight cap."""
    import utils.storage as storage
    from utils.api_call_wrapper import rate_limited_call
    from utils.concurrency_controller import (
        ResizableSemaphore,
        build_scene_semaphore,
        compute_global_inflight_cap,
        get_model_inflight_semaphore,
    )

    model = "test-global-cap-model"
    cfg = {"concurrent_scenes": 3, "concurrency_max": 5}
    assert compute_global_inflight_cap(model, global_config=cfg, rpm=15) == 5
    # The user's own per-episode setting is honoured above concurrency_max
    assert compute_global_inflight_cap(model, global_config={"concurrent_scenes": 10}, rpm=60) == 10
    # Low RPM tightens cap below concurrency_max
    assert compute_global_inflight_cap(model, global_config={"concurrency_max": 10}, rpm=6) == 3

    monkeypatch.setattr(storage, "load_global_config", lambda: dict(cfg))

    class _FastModelLimiter:
        model_name = model
        requests_per_minute = 15

        async def acquire(self):
            return None

    limiter = _FastModelLimiter()
    global_sem = get_model_inflight_semaphore(model, global_config=cfg, rpm=15)
    assert isinstance(global_sem, ResizableSemaphore)
    assert global_sem.limit == 5

    # Verify CombinedSemaphore only acquires local_sem (no double-acquire of global_sem)
    probe_sem = build_scene_semaphore(model, global_config=cfg, rpm=15)
    async with probe_sem:
        assert global_sem.active == 0

    global_inflight = 0
    global_max = 0
    ep_max_seen = []

    async def run_episode(ep_idx: int):
        nonlocal global_inflight, global_max
        sem = build_scene_semaphore(model, global_config=cfg, rpm=15)
        ep_inflight = 0
        ep_max = 0

        async def run_scene():
            nonlocal global_inflight, global_max, ep_inflight, ep_max
            async with sem:
                ep_inflight += 1
                ep_max = max(ep_max, ep_inflight)
                try:
                    async def _api_call():
                        nonlocal global_inflight, global_max
                        global_inflight += 1
                        global_max = max(global_max, global_inflight)
                        try:
                            await asyncio.sleep(0.01)
                        finally:
                            global_inflight -= 1

                    await rate_limited_call(_api_call, rate_limiter=limiter)
                finally:
                    ep_inflight -= 1

        await asyncio.gather(*(run_scene() for _ in range(4)))
        ep_max_seen.append(ep_max)

    # 6 episodes * 3 scenes = 18 potential concurrent calls, capped at 5 globally
    await asyncio.gather(*(run_episode(i) for i in range(6)))

    assert global_max <= 5
    assert global_max == 5
    assert all(m <= 3 for m in ep_max_seen)
    assert global_sem.active == 0


@pytest.mark.asyncio
async def test_resizable_semaphore_shrink_grow_and_cancellation_safety():
    """get_model_inflight_semaphore resizes in place and handles shrink, grow, and task cancellation safely."""
    from utils.concurrency_controller import ResizableSemaphore, get_model_inflight_semaphore

    model = "test-resizable-sem-model"
    sem4 = get_model_inflight_semaphore(model, global_config={"concurrency_max": 4, "concurrent_scenes": 4}, rpm=20)
    assert isinstance(sem4, ResizableSemaphore)
    assert sem4.limit == 4

    # Acquire 4 permits
    for _ in range(4):
        await sem4.acquire()
    assert sem4.active == 4

    # Shrink cap from 4 to 2 in place: must return the exact same instance
    sem2 = get_model_inflight_semaphore(model, global_config={"concurrency_max": 2, "concurrent_scenes": 2}, rpm=20)
    assert sem2 is sem4
    assert sem2.limit == 2
    assert sem2.active == 4

    # A 5th acquirer must block while active >= 2
    fifth_entered = asyncio.Event()

    async def fifth_task():
        await sem2.acquire()
        fifth_entered.set()

    t5 = asyncio.create_task(fifth_task())
    await asyncio.sleep(0.01)
    assert not fifth_entered.is_set()

    # Release 1 (active: 4 -> 3): still >= 2, fifth remains blocked
    sem2.release()
    await asyncio.sleep(0.01)
    assert sem2.active == 3
    assert not fifth_entered.is_set()

    # Release 2nd (active: 3 -> 2): still == 2, fifth remains blocked
    sem2.release()
    await asyncio.sleep(0.01)
    assert sem2.active == 2
    assert not fifth_entered.is_set()

    # Release 3rd (active: 2 -> 1): drops below 2, fifth wakes up (active becomes 2)
    sem2.release()
    await asyncio.wait_for(fifth_entered.wait(), timeout=1.0)
    await t5
    assert sem2.active == 2

    # Queue 3 more tasks while active == 2 and limit == 2
    woken = []

    async def queued_worker(idx: int):
        await sem2.acquire()
        woken.append(idx)

    waiters = [asyncio.create_task(queued_worker(i)) for i in range(3)]
    await asyncio.sleep(0.01)
    assert woken == []

    # Grow cap from 2 to 4 in place: same instance, immediately wakes 2 of the 3 waiters
    sem_grown = get_model_inflight_semaphore(model, global_config={"concurrency_max": 4, "concurrent_scenes": 4}, rpm=20)
    assert sem_grown is sem4
    assert sem_grown.limit == 4
    await asyncio.sleep(0.01)
    assert sorted(woken) == [0, 1]
    assert sem_grown.active == 4

    # Cancel the 3rd waiter while still queued: must not leak or corrupt active
    waiters[2].cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiters[2]
    assert sem_grown.active == 4

    # Test cancellation AFTER permit grant before the waiter resumes:
    # Queue two waiters (c1, c2) while full (active=4, limit=4).
    c2_entered = asyncio.Event()

    async def waiter_c1():
        await sem_grown.acquire()

    async def waiter_c2():
        await sem_grown.acquire()
        c2_entered.set()

    tc1 = asyncio.create_task(waiter_c1())
    tc2 = asyncio.create_task(waiter_c2())
    await asyncio.sleep(0.01)

    # Release 1 slot -> grants permit to tc1; immediately cancel tc1 before it runs.
    sem_grown.release()
    tc1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tc1

    # tc1 must have released its granted permit so tc2 wakes up!
    await asyncio.wait_for(c2_entered.wait(), timeout=1.0)
    await tc2
    assert sem_grown.active == 4

    # Clean up all 4 held permits
    for _ in range(4):
        sem_grown.release()
    assert sem_grown.active == 0


@pytest.mark.asyncio
async def test_resizable_semaphore_releases_permit_during_429_and_503_backoff_sleep(monkeypatch):
    """When rate_limited_call sleeps on 429 or 503 backoff, the global model permit is released before sleep."""
    import google.api_core.exceptions
    import utils.api_call_wrapper as wrapper_mod
    import utils.storage as storage
    from utils.api_call_wrapper import rate_limited_call
    from utils.concurrency_controller import get_model_inflight_semaphore

    model = "test-backoff-release-model"
    # Cap == 1 (rpm=2 -> rpm_cap=1) also verifies no deadlock when cap == 1
    monkeypatch.setattr(storage, "load_global_config", lambda: {"concurrency_max": 4, "concurrent_scenes": 3})

    class _NoBackoffLimiter:
        model_name = model
        requests_per_minute = 2

        async def acquire(self):
            return None

        def report_rate_limit(self, delay, observed_epoch=None):
            return None

        def report_success(self):
            return None

    limiter = _NoBackoffLimiter()
    sem = get_model_inflight_semaphore(model, rpm=2)
    assert sem.limit == 1

    for exc_factory in (
        lambda: google.api_core.exceptions.ResourceExhausted("429 per minute throttle; retry after 0.05 seconds"),
        lambda: google.api_core.exceptions.ServiceUnavailable("503 temporary overload"),
    ):
        sleep_started = asyncio.Event()
        allow_sleep_finish = asyncio.Event()
        active_during_sleep = []

        async def controlled_sleep(delay):
            active_during_sleep.append(sem.active)
            sleep_started.set()
            await allow_sleep_finish.wait()

        monkeypatch.setattr(wrapper_mod.asyncio, "sleep", controlled_sleep)

        attempts = {"a": 0}

        async def call_a():
            attempts["a"] += 1
            if attempts["a"] == 1:
                raise exc_factory()
            return "a-ok"

        async def call_b():
            return "b-ok"

        task_a = asyncio.create_task(
            rate_limited_call(call_a, rate_limiter=limiter, max_retries=2, base_delay=0.05)
        )
        await asyncio.wait_for(sleep_started.wait(), timeout=1.0)

        # Permit MUST be released before asyncio.sleep
        assert active_during_sleep == [0]
        assert sem.active == 0

        # Sibling call B must acquire the sole permit and complete while A is sleeping
        res_b = await asyncio.wait_for(
            rate_limited_call(call_b, rate_limiter=limiter, max_retries=1, base_delay=0.01),
            timeout=1.0,
        )
        assert res_b == "b-ok"

        allow_sleep_finish.set()
        res_a = await asyncio.wait_for(task_a, timeout=1.0)
        assert res_a == "a-ok"
        assert sem.active == 0


@pytest.mark.asyncio
async def test_resizable_semaphore_enforce_inflight_cap_opt_out(monkeypatch):
    """rate_limited_call(..., enforce_inflight_cap=False) bypasses the per-model ResizableSemaphore."""
    import utils.storage as storage
    from utils.api_call_wrapper import rate_limited_call
    from utils.concurrency_controller import get_model_inflight_semaphore

    model = "test-opt-out-cap-model"
    monkeypatch.setattr(storage, "load_global_config", lambda: {"concurrency_max": 1, "concurrent_scenes": 1})

    class _FastLimiter:
        model_name = model
        requests_per_minute = 2

        async def acquire(self):
            return None

    limiter = _FastLimiter()
    sem = get_model_inflight_semaphore(model, rpm=2)
    assert sem.limit == 1

    both_inside = asyncio.Event()
    inside = 0

    async def concurrent_probe():
        nonlocal inside
        inside += 1
        if inside == 2:
            both_inside.set()
        await asyncio.wait_for(both_inside.wait(), timeout=1.0)
        return "ok"

    results = await asyncio.gather(
        rate_limited_call(concurrent_probe, rate_limiter=limiter, enforce_inflight_cap=False),
        rate_limited_call(concurrent_probe, rate_limiter=limiter, enforce_inflight_cap=False),
    )
    assert results == ["ok", "ok"]
    assert sem.active == 0


@pytest.mark.asyncio
async def test_proxy_rate_limiter_exposes_daily_reset_and_populates_exception():
    """ProxyRateLimiter._daily_reset delegates to current_limiter and populates DailyLimitExhausted.reset_time."""
    import google.api_core.exceptions
    from utils.api_call_wrapper import rate_limited_call, rate_limited_call_sync

    model = "test-proxy-daily-reset-model"
    limiter = RateLimiter(requests_per_minute=15, daily_limit=1500, model_name=model)
    pml = PerModelRateLimiter(backoff_jitter=0.0)
    pml._limiters[model] = limiter
    proxy = ProxyRateLimiter(pml)

    token = active_model_var.set(model)
    try:
        assert proxy._daily_reset == limiter._daily_reset

        async def daily_429_async():
            raise google.api_core.exceptions.ResourceExhausted(
                "Quota exceeded for metric: GenerateRequestsPerDayPerProjectPerModel"
            )

        with pytest.raises(DailyLimitExhausted) as exc_async:
            await rate_limited_call(daily_429_async, rate_limiter=proxy, max_retries=1)
        assert exc_async.value.reset_time is not None
        assert exc_async.value.reset_time == pytest.approx(limiter._daily_reset)

        # Reset latch and test sync path as well
        limiter.clear_daily_limit()

        def daily_429_sync():
            raise RuntimeError("429 RESOURCE_EXHAUSTED requests per day limit reached")

        with pytest.raises(DailyLimitExhausted) as exc_sync:
            rate_limited_call_sync(daily_429_sync, rate_limiter=proxy, max_retries=1)
        assert exc_sync.value.reset_time is not None
        assert exc_sync.value.reset_time == pytest.approx(limiter._daily_reset)
    finally:
        active_model_var.reset(token)


@pytest.mark.asyncio
async def test_compute_global_inflight_cap_does_not_call_get_limiter_or_instantiate_limiters(monkeypatch):
    """compute_global_inflight_cap reads RPM without calling per_model_rate_limiter.get_limiter."""
    from utils.api_call_wrapper import rate_limited_call
    from utils.concurrency_controller import compute_global_inflight_cap
    from utils.rate_limiter import per_model_rate_limiter

    model = "test-readonly-rpm-lookup-model"
    per_model_rate_limiter._limiters.pop(model, None)

    get_limiter_calls = []

    def _fail_if_called(name):
        get_limiter_calls.append(name)
        raise AssertionError(f"get_limiter should not be called for {name}")

    monkeypatch.setattr(per_model_rate_limiter, "get_limiter", _fail_if_called)

    cap = compute_global_inflight_cap(model, global_config={"concurrency_max": 6, "concurrent_scenes": 3})
    assert cap >= 1
    assert get_limiter_calls == []
    assert model not in per_model_rate_limiter._limiters

    class _StubLimiter:
        async def acquire(self):
            return None

    async def _ok():
        return "ok"

    result = await rate_limited_call(_ok, rate_limiter=_StubLimiter(), model_name=model)
    assert result == "ok"
    assert get_limiter_calls == []
    assert model not in per_model_rate_limiter._limiters


@pytest.mark.asyncio
async def test_local_model_bypasses_inflight_semaphore(monkeypatch):
    """Local models (NoOpRateLimiter or local model names) bypass the per-model ResizableSemaphore."""
    import utils.storage as storage
    from utils.api_call_wrapper import rate_limited_call
    from utils.concurrency_controller import get_model_inflight_semaphore
    from utils.rate_limiter import no_op_rate_limiter

    monkeypatch.setattr(storage, "load_global_config", lambda: {"concurrency_max": 1, "concurrent_scenes": 1})

    sem = get_model_inflight_semaphore("local", rpm=2)
    assert sem.limit == 1

    both_inside = asyncio.Event()
    inside = 0

    async def concurrent_local_call():
        nonlocal inside
        inside += 1
        if inside == 2:
            both_inside.set()
        await asyncio.wait_for(both_inside.wait(), timeout=1.0)
        return "local-ok"

    results = await asyncio.gather(
        rate_limited_call(concurrent_local_call, rate_limiter=no_op_rate_limiter),
        rate_limited_call(concurrent_local_call, rate_limiter=no_op_rate_limiter),
    )
    assert results == ["local-ok", "local-ok"]
    assert sem.active == 0







