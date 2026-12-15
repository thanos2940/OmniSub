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


