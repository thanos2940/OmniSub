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

