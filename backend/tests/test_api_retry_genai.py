"""
Transient errors of the google-genai SDK are retried
====================================================
``rate_limited_call`` retried 503/504 only as ``google.api_core`` exceptions, but the google-genai
SDK raises its own ``errors.ServerError`` — so a "model is experiencing high demand" 503 failed the
call at once. Network-free: the API call is a stub.
"""

import pytest
from google.genai import errors

from utils.api_call_wrapper import rate_limited_call


class _Limiter:
    async def acquire(self):
        return None

    def report_rate_limit(self, retry_after):
        pass


def _server_error(code=503):
    return errors.ServerError(code, {"error": {"code": code, "message": "This model is currently experiencing "
                                                                         "high demand.", "status": "UNAVAILABLE"}})


@pytest.mark.asyncio
async def test_a_503_from_the_genai_sdk_is_retried():
    calls = []

    async def call():
        calls.append(1)
        if len(calls) < 3:
            raise _server_error()
        return "ok"

    assert await rate_limited_call(call, rate_limiter=_Limiter(), base_delay=0.01) == "ok"
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_a_lasting_503_still_fails_after_the_retries():
    async def call():
        raise _server_error(504)

    with pytest.raises(errors.ServerError):
        await rate_limited_call(call, rate_limiter=_Limiter(), max_retries=2, base_delay=0.01)


@pytest.mark.asyncio
async def test_a_client_error_is_not_retried():
    calls = []

    async def call():
        calls.append(1)
        raise errors.ClientError(400, {"error": {"code": 400, "message": "bad request", "status": "INVALID_ARGUMENT"}})

    with pytest.raises(errors.ClientError):
        await rate_limited_call(call, rate_limiter=_Limiter(), base_delay=0.01)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_rate_limited_call_applies_bounded_jitter_and_respects_retry_after(monkeypatch):
    """rate_limited_call applies non-zero bounded jitter on 429 fallback and 502/503/504 retries."""
    import google.api_core.exceptions
    import utils.api_call_wrapper as wrapper_mod
    from utils.rate_limiter import NoOpRateLimiter

    sleeps = []

    async def fake_sleep(duration):
        sleeps.append(duration)

    monkeypatch.setattr(wrapper_mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(wrapper_mod.random, "uniform", lambda a, b: (a + b) * 0.5)

    # 1. 429 fallback sleep with retry_after=5.0 -> floor=5.0, jitter_span=1.25 -> 5.625s
    attempts = {"n": 0}

    async def flaky_429():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise google.api_core.exceptions.TooManyRequests("429 rpm exceeded, retry in 5s")
        return "ok-429"

    res = await rate_limited_call(flaky_429, rate_limiter=NoOpRateLimiter(), max_retries=2, base_delay=2.0)
    assert res == "ok-429"
    assert len(sleeps) == 1
    assert sleeps[0] > 5.0
    assert sleeps[0] == pytest.approx(5.625)

    # 2. 503 ServerError transient retry -> base=2.0, jitter_span=0.5 -> 2.25s
    sleeps.clear()
    attempts["n"] = 0

    async def flaky_503():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise _server_error(503)
        return "ok-503"

    res2 = await rate_limited_call(flaky_503, rate_limiter=_Limiter(), max_retries=2, base_delay=2.0)
    assert res2 == "ok-503"
    assert len(sleeps) == 1
    assert sleeps[0] > 2.0
    assert sleeps[0] == pytest.approx(2.25)

    # 3. 429 fallback never drops below retry_after even when jitter is at lower bound 0.0
    sleeps.clear()
    attempts["n"] = 0
    monkeypatch.setattr(wrapper_mod.random, "uniform", lambda a, b: a)

    res3 = await rate_limited_call(flaky_429, rate_limiter=NoOpRateLimiter(), max_retries=2, base_delay=1.0)
    assert res3 == "ok-429"
    assert sleeps == [pytest.approx(5.0)]


def test_rate_limited_call_sync_applies_bounded_jitter_and_respects_retry_after(monkeypatch):
    """rate_limited_call_sync applies non-zero bounded jitter on 429 fallback and 502/503/504 retries."""
    import google.api_core.exceptions
    import utils.api_call_wrapper as wrapper_mod
    from utils.api_call_wrapper import rate_limited_call_sync
    from utils.rate_limiter import NoOpRateLimiter

    sleeps = []
    monkeypatch.setattr(wrapper_mod.time, "sleep", lambda d: sleeps.append(d))
    monkeypatch.setattr(wrapper_mod.random, "uniform", lambda a, b: (a + b) * 0.5)

    # 1. 429 fallback sleep with retry_after=6.0 -> floor=6.0, jitter_span=1.5 -> 6.75s
    attempts = {"n": 0}

    def flaky_429_sync():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise google.api_core.exceptions.TooManyRequests("429 rpm exceeded, retry in 6s")
        return "ok-sync-429"

    res = rate_limited_call_sync(flaky_429_sync, rate_limiter=NoOpRateLimiter(), max_retries=2, base_delay=2.0)
    assert res == "ok-sync-429"
    assert len(sleeps) == 1
    assert sleeps[0] > 6.0
    assert sleeps[0] == pytest.approx(6.75)

    # 2. 503 ServiceUnavailable retry -> base=2.0, jitter_span=0.5 -> 2.25s
    sleeps.clear()
    attempts["n"] = 0

    def flaky_503_sync():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise google.api_core.exceptions.ServiceUnavailable("503 unavailable")
        return "ok-sync-503"

    res2 = rate_limited_call_sync(flaky_503_sync, rate_limiter=NoOpRateLimiter(), max_retries=2, base_delay=2.0)
    assert res2 == "ok-sync-503"
    assert len(sleeps) == 1
    assert sleeps[0] > 2.0
    assert sleeps[0] == pytest.approx(2.25)

    # 3. 504 ServerError retry -> base=4.0, jitter_span=1.0 -> 4.5s
    sleeps.clear()
    attempts["n"] = 0

    def flaky_504_sync():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise _server_error(504)
        return "ok-sync-504"

    res3 = rate_limited_call_sync(flaky_504_sync, rate_limiter=NoOpRateLimiter(), max_retries=2, base_delay=4.0)
    assert res3 == "ok-sync-504"
    assert len(sleeps) == 1
    assert sleeps[0] > 4.0
    assert sleeps[0] == pytest.approx(4.5)


@pytest.mark.asyncio
async def test_concurrent_503_burst_coordinates_shared_backoff_and_deduplicates_epoch_async(monkeypatch):
    """A concurrent 503 burst sets shared backoff, advances epoch once, notifies concurrency once, and avoids double-sleep."""
    import asyncio
    import google.api_core.exceptions
    import utils.api_call_wrapper as wrapper_mod
    from utils.concurrency_controller import concurrency_manager
    from utils.rate_limiter import RateLimiter

    limiter = RateLimiter(requests_per_minute=600, daily_limit=1500, model_name="gemini-2.5-flash")
    wrapper_sleeps = []
    limiter_sleeps = []
    rate_limit_notifications = []
    daily_limit_triggers = []

    async def fake_wrapper_sleep(duration):
        wrapper_sleeps.append(duration)

    async def fake_limiter_sleep(duration):
        limiter_sleeps.append(duration)
        # Fast-forward backoff window once a worker waits on acquire()
        limiter._backoff_until = 0.0

    monkeypatch.setattr(wrapper_mod.asyncio, "sleep", fake_wrapper_sleep)
    monkeypatch.setattr("utils.rate_limiter.asyncio.sleep", fake_limiter_sleep)
    monkeypatch.setattr(
        concurrency_manager,
        "on_rate_limited",
        lambda model: rate_limit_notifications.append(model),
    )
    monkeypatch.setattr(
        limiter,
        "trigger_daily_limit",
        lambda *args, **kwargs: daily_limit_triggers.append((args, kwargs)),
    )

    entered = asyncio.Event()
    in_flight = {"count": 0}
    attempts = {"w0": 0, "w1": 0, "w2": 0}

    async def worker(worker_id: str, exc_factory):
        async def _call():
            attempts[worker_id] += 1
            if attempts[worker_id] == 1:
                in_flight["count"] += 1
                if in_flight["count"] == 3:
                    entered.set()
                await entered.wait()
                raise exc_factory()
            return f"ok-{worker_id}"

        return await rate_limited_call(
            _call,
            rate_limiter=limiter,
            max_retries=2,
            base_delay=2.0,
            max_delay=10.0,
        )

    results = await asyncio.gather(
        worker("w0", lambda: _server_error(503)),
        worker("w1", lambda: google.api_core.exceptions.ServiceUnavailable("503 overloaded")),
        worker("w2", lambda: _server_error(504)),
    )

    assert results == ["ok-w0", "ok-w1", "ok-w2"]
    assert limiter._backoff_epoch == 1
    assert rate_limit_notifications == ["gemini-2.5-flash"]
    # Workers relied on limiter.acquire() shared backoff instead of local asyncio.sleep
    assert wrapper_sleeps == []
    assert len(limiter_sleeps) >= 1
    # Backoff delay was bounded exponential (2.0s), never 60s default
    assert all(d < 10.0 for d in limiter_sleeps)
    # 502/503/504 must never latch daily quota
    assert limiter._daily_exhausted is False
    assert daily_limit_triggers == []


def test_concurrent_503_burst_coordinates_shared_backoff_and_deduplicates_epoch_sync(monkeypatch):
    """rate_limited_call_sync coordinates 502/503/504 overload bursts through shared RateLimiter without double-sleep."""
    import threading
    from concurrent.futures import ThreadPoolExecutor
    import google.api_core.exceptions
    import utils.api_call_wrapper as wrapper_mod
    from utils.api_call_wrapper import rate_limited_call_sync
    from utils.concurrency_controller import concurrency_manager
    from utils.rate_limiter import RateLimiter

    limiter = RateLimiter(requests_per_minute=600, daily_limit=1500, model_name="gemini-2.5-pro")
    wrapper_sleeps = []
    limiter_sleeps = []
    rate_limit_notifications = []
    daily_limit_triggers = []

    monkeypatch.setattr(wrapper_mod.time, "sleep", lambda d: wrapper_sleeps.append(d))

    def fake_limiter_sleep(duration):
        limiter_sleeps.append(duration)
        limiter._backoff_until = 0.0

    monkeypatch.setattr("utils.rate_limiter.time.sleep", fake_limiter_sleep)
    monkeypatch.setattr(
        concurrency_manager,
        "on_rate_limited",
        lambda model: rate_limit_notifications.append(model),
    )
    monkeypatch.setattr(
        limiter,
        "trigger_daily_limit",
        lambda *args, **kwargs: daily_limit_triggers.append((args, kwargs)),
    )

    barrier = threading.Barrier(3)

    def worker(worker_id: str, exc_factory):
        attempts = {"n": 0}

        def _call():
            attempts["n"] += 1
            if attempts["n"] == 1:
                barrier.wait(timeout=5.0)
                raise exc_factory()
            return f"ok-{worker_id}"

        return rate_limited_call_sync(
            _call,
            rate_limiter=limiter,
            max_retries=2,
            base_delay=2.0,
            max_delay=10.0,
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [
            pool.submit(worker, "s0", lambda: _server_error(503)),
            pool.submit(worker, "s1", lambda: google.api_core.exceptions.DeadlineExceeded("504 timeout")),
            pool.submit(worker, "s2", lambda: _server_error(502)),
        ]
        results = [f.result(timeout=10.0) for f in futs]

    assert results == ["ok-s0", "ok-s1", "ok-s2"]
    assert limiter._backoff_epoch == 1
    assert rate_limit_notifications == ["gemini-2.5-pro"]
    assert wrapper_sleeps == []
    assert len(limiter_sleeps) >= 1
    assert all(d < 10.0 for d in limiter_sleeps)
    assert limiter._daily_exhausted is False
    assert daily_limit_triggers == []


@pytest.mark.asyncio
async def test_503_with_minimal_stub_without_report_rate_limit_still_retries_with_jitter(monkeypatch):
    """Minimal stub limiters without report_rate_limit/get_stats still retry 503 with local jittered sleep."""
    import utils.api_call_wrapper as wrapper_mod

    class _MinimalStub:
        async def acquire(self):
            return None

    sleeps = []

    async def fake_sleep(duration):
        sleeps.append(duration)

    monkeypatch.setattr(wrapper_mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(wrapper_mod.random, "uniform", lambda a, b: (a + b) * 0.5)

    attempts = {"n": 0}

    async def flaky():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise _server_error(503)
        return "ok-stub"

    res = await rate_limited_call(flaky, rate_limiter=_MinimalStub(), max_retries=2, base_delay=2.0)
    assert res == "ok-stub"
    assert sleeps == [pytest.approx(2.25)]


