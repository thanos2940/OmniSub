"""
Stress Tests for RateLimiter, DualLock, and Concurrent Sync/Async Token Acquisition.
"""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import pytest

from utils.rate_limiter import (
    DualLock,
    RateLimiter,
    DailyLimitExhausted,
    PerModelRateLimiter,
    ProxyRateLimiter,
    active_model_var,
    _calculate_next_daily_reset,
)


class TestDualLockMechanism:
    """Empirical tests for DualLock supporting both with and async with."""

    def test_duallock_reentrancy_in_sync_thread(self):
        lock = DualLock()
        with lock:
            with lock:
                with lock:
                    assert True

    @pytest.mark.asyncio
    async def test_duallock_reentrancy_in_async_task(self):
        lock = DualLock()
        async with lock:
            async with lock:
                async with lock:
                    assert True

    def test_duallock_mutual_exclusion_between_threads(self):
        lock = DualLock()
        counter = [0]
        num_threads = 20
        increments = 500

        def worker():
            for _ in range(increments):
                with lock:
                    val = counter[0]
                    # simulate slight work
                    counter[0] = val + 1

        threads = [threading.Thread(target=worker) for _ in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert counter[0] == num_threads * increments


class TestRateLimiterConcurrencyStress:
    """High-concurrency stress testing of RateLimiter with DualLock."""

    def test_multithreaded_acquire_sync_exact_accounting(self):
        # 10,000 RPM so acquire_sync won't sleep long
        limiter = RateLimiter(requests_per_minute=100000, daily_limit=50000)
        num_threads = 25
        calls_per_thread = 40
        errors = []

        def worker():
            for _ in range(calls_per_thread):
                try:
                    limiter.acquire_sync()
                except Exception as e:
                    errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0, f"Errors encountered: {errors}"
        expected_total = num_threads * calls_per_thread
        assert limiter._daily_count == expected_total
        assert limiter._tokens >= 0.0

    @pytest.mark.asyncio
    async def test_async_acquire_exact_accounting(self):
        limiter = RateLimiter(requests_per_minute=100000, daily_limit=50000)
        num_tasks = 25
        calls_per_task = 40

        async def worker():
            for _ in range(calls_per_task):
                await limiter.acquire()

        tasks = [asyncio.create_task(worker()) for _ in range(num_tasks)]
        await asyncio.gather(*tasks)

        expected_total = num_tasks * calls_per_task
        assert limiter._daily_count == expected_total
        assert limiter._tokens >= 0.0

    def test_mixed_sync_threads_and_async_event_loop_concurrency(self):
        """Simulate simultaneous sync background worker threads and async FastAPI requests hitting the same limiter."""
        limiter = RateLimiter(requests_per_minute=100000, daily_limit=50000)
        sync_threads_count = 10
        sync_calls_per_thread = 30

        async_tasks_count = 10
        async_calls_per_task = 30

        errors = []

        def sync_worker():
            for _ in range(sync_calls_per_thread):
                try:
                    limiter.acquire_sync()
                except Exception as e:
                    errors.append(e)

        def async_runner():
            async def async_worker():
                for _ in range(async_calls_per_task):
                    try:
                        await limiter.acquire()
                    except Exception as e:
                        errors.append(e)

            async def main_async():
                tasks = [asyncio.create_task(async_worker()) for _ in range(async_tasks_count)]
                await asyncio.gather(*tasks)

            asyncio.run(main_async())

        threads = [threading.Thread(target=sync_worker) for _ in range(sync_threads_count)]
        async_thread = threading.Thread(target=async_runner)

        for t in threads:
            t.start()
        async_thread.start()

        for t in threads:
            t.join()
        async_thread.join()

        assert len(errors) == 0, f"Encountered errors in mixed sync/async concurrency: {errors}"
        expected_total = (sync_threads_count * sync_calls_per_thread) + (async_tasks_count * async_calls_per_task)
        assert limiter._daily_count == expected_total

    def test_daily_exhaustion_raises_in_both_sync_and_async(self):
        limiter = RateLimiter(requests_per_minute=1000, daily_limit=10)
        limiter.trigger_daily_limit()

        # Sync check
        with pytest.raises(DailyLimitExhausted):
            limiter.acquire_sync()

        # Async check
        async def async_check():
            with pytest.raises(DailyLimitExhausted):
                await limiter.acquire()

        asyncio.run(async_check())

    def test_daily_reset_rollover_clears_exhaustion(self):
        limiter = RateLimiter(requests_per_minute=1000, daily_limit=100)
        limiter.trigger_daily_limit()
        assert limiter._daily_exhausted is True

        # Simulate time moving past daily reset
        future_time = limiter._daily_reset + 1.0
        assert limiter.is_daily_reset_due(future_time) is True

        # maybe_reset_daily
        limiter._daily_reset = time.time() - 10  # in the past
        still_exhausted = limiter.maybe_reset_daily()
        assert still_exhausted is False
        assert limiter._daily_exhausted is False
        assert limiter._daily_count == 0

    def test_backoff_until_and_429_report(self):
        limiter = RateLimiter(requests_per_minute=6000, daily_limit=1000)

        # Report 429
        limiter.report_rate_limit(retry_after=0.2)
        assert limiter._tokens == 1.0
        stats = limiter.get_stats()
        assert stats["is_backing_off"] is True
        assert stats["backoff_remaining"] > 0

        # acquire_sync will wait for backoff to expire
        start = time.time()
        limiter.acquire_sync()
        duration = time.time() - start
        assert duration >= 0.15  # Waited approximately the backoff delay

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "rpm,pre_acquires,waiters",
        [
            (15, 0, 8),
            (15, 5, 8),
            (60, 0, 12),
        ],
    )
    async def test_concurrent_post_429_wake_limits_immediate_burst(
        self, monkeypatch, rpm, pre_acquires, waiters
    ):
        """When _backoff_until expires with concurrent waiters, at most 1 dispatches immediately."""
        import utils.rate_limiter as rl_mod

        now = [1000.0]
        monkeypatch.setattr(rl_mod.time, "time", lambda: now[0])

        orig_sleep = asyncio.sleep
        backoff_entered = 0
        backoff_release = asyncio.Event()
        token_waits = []
        backoff_waits = []

        async def fake_sleep(duration):
            nonlocal backoff_entered
            if now[0] < limiter._backoff_until:
                backoff_waits.append(duration)
                backoff_entered += 1
                if backoff_entered == waiters:
                    now[0] = limiter._backoff_until
                    backoff_release.set()
                await backoff_release.wait()
            else:
                token_waits.append(duration)
                await orig_sleep(0)

        monkeypatch.setattr(rl_mod.asyncio, "sleep", fake_sleep)

        limiter = RateLimiter(requests_per_minute=rpm, daily_limit=1500)
        for _ in range(pre_acquires):
            await limiter.acquire()

        limiter.report_rate_limit(retry_after=60.0)
        assert limiter._tokens == pytest.approx(1.0)

        await asyncio.gather(*(limiter.acquire() for _ in range(waiters)))

        assert len(backoff_waits) == waiters
        assert all(w == pytest.approx(60.0) for w in backoff_waits)

        immediate_dispatches = waiters - len(token_waits)
        assert immediate_dispatches == 1

        expected_interval = 60.0 / rpm
        assert sorted(token_waits) == pytest.approx(
            [expected_interval * i for i in range(1, waiters)]
        )
        assert limiter._daily_count == pre_acquires + waiters

    def test_report_rate_limit_clamps_empty_consecutive_and_negative_tokens(self):
        """Empty buckets stay 0.0, consecutive 429s keep halving below 1.0, negatives clamp to 0.0."""
        # Full bucket clamps to 1.0, then consecutive 429s halve further
        limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
        limiter.report_rate_limit(retry_after=10.0)
        assert limiter._tokens == pytest.approx(1.0)
        limiter.report_rate_limit(retry_after=10.0)
        assert limiter._tokens == pytest.approx(0.5)
        limiter.report_rate_limit(retry_after=10.0)
        assert limiter._tokens == pytest.approx(0.25)

        # Empty bucket stays at 0.0
        empty_limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
        empty_limiter._tokens = 0.0
        empty_limiter.report_rate_limit(retry_after=60.0)
        assert empty_limiter._tokens == pytest.approx(0.0)

        # Negative balance clamps to 0.0
        neg_limiter = RateLimiter(requests_per_minute=15, daily_limit=1500)
        neg_limiter._tokens = -3.0
        neg_limiter.report_rate_limit(retry_after=60.0)
        assert neg_limiter._tokens == pytest.approx(0.0)

    def test_load_config_and_state_clamps_tokens_during_active_backoff(self, monkeypatch, tmp_path):
        """Restoring persisted state during an active backoff clamps tokens to [0.0, 1.0]."""
        import json
        import utils.storage as storage_mod

        state_file = tmp_path / "rate_limiter_state_clamp.json"
        monkeypatch.setattr(PerModelRateLimiter, "STATE_FILE", state_file)
        monkeypatch.setattr(
            storage_mod,
            "load_global_config",
            lambda: {
                "rate_limits": {
                    "active-high": {"rpm": 60, "rpd": 1500},
                    "active-low": {"rpm": 15, "rpd": 1500},
                    "active-zero": {"rpm": 15, "rpd": 1500},
                    "active-neg": {"rpm": 15, "rpd": 1500},
                    "expired-backoff": {"rpm": 15, "rpd": 1500},
                }
            },
        )

        now = time.time()
        state_file.write_text(
            json.dumps(
                {
                    "active-high": {
                        "backoff_until": now + 60.0,
                        "tokens": 30.0,
                        "last_refill": now,
                    },
                    "active-low": {
                        "backoff_until": now + 60.0,
                        "tokens": 0.5,
                        "last_refill": now,
                    },
                    "active-zero": {
                        "backoff_until": now + 60.0,
                        "tokens": 0.0,
                        "last_refill": now,
                    },
                    "active-neg": {
                        "backoff_until": now + 60.0,
                        "tokens": -4.0,
                        "last_refill": now,
                    },
                    "expired-backoff": {
                        "backoff_until": now - 10.0,
                        "tokens": 12.0,
                        "last_refill": now - 10.0,
                    },
                }
            )
        )

        pml = PerModelRateLimiter()
        assert pml.get_limiter("active-high")._tokens == pytest.approx(1.0)
        assert pml.get_limiter("active-low")._tokens == pytest.approx(0.5)
        assert pml.get_limiter("active-zero")._tokens == pytest.approx(0.0)
        assert pml.get_limiter("active-neg")._tokens == pytest.approx(0.0)
        assert pml.get_limiter("expired-backoff")._tokens == pytest.approx(12.0)


class TestPerModelAndProxyRateLimiter:
    """Test PerModelRateLimiter and ProxyRateLimiter thread safety."""

    def test_proxy_rate_limiter_routes_via_context_var(self, tmp_path, monkeypatch):
        pml = PerModelRateLimiter()
        proxy = ProxyRateLimiter(pml)

        active_model_var.set("gemini-2.5-flash")
        limiter1 = proxy.current_limiter
        assert limiter1.model_name == "gemini-2.5-flash"

        active_model_var.set("gemini-2.5-pro")
        limiter2 = proxy.current_limiter
        assert limiter2.model_name == "gemini-2.5-pro"
        assert limiter1 is not limiter2

    def test_concurrent_get_limiter_creation(self):
        pml = PerModelRateLimiter()
        limiters = []
        errors = []

        def worker(idx):
            try:
                model_name = f"model-{idx % 5}"
                lim = pml.get_limiter(model_name)
                limiters.append(lim)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0
        assert len(pml._limiters) == 6  # default + 5 models


class TestLockDecouplingAndNonBlockingDualLock:
    """Regression tests for AB-BA deadlock elimination and non-blocking DualLock.__aenter__."""

    @pytest.mark.asyncio
    async def test_duallock_aenter_does_not_block_event_loop_under_thread_contention(self):
        lock = DualLock()
        thread_acquired = threading.Event()
        release_thread = threading.Event()
        waiter_entered = asyncio.Event()

        def holder():
            with lock:
                thread_acquired.set()
                release_thread.wait(timeout=5.0)

        t = threading.Thread(target=holder)
        t.start()
        assert thread_acquired.wait(timeout=2.0)

        ticks_while_contended = 0

        async def waiter():
            async with lock:
                waiter_entered.set()

        async def heartbeat():
            nonlocal ticks_while_contended
            for _ in range(10):
                await asyncio.sleep(0.005)
                ticks_while_contended += 1
                if ticks_while_contended >= 5:
                    release_thread.set()

        try:
            await asyncio.wait_for(asyncio.gather(waiter(), heartbeat()), timeout=5.0)
        finally:
            release_thread.set()
            t.join(timeout=2.0)

        assert not t.is_alive()
        assert waiter_entered.is_set()
        assert ticks_while_contended >= 5

    @pytest.mark.asyncio
    async def test_duallock_aenter_cancellation_does_not_leak_lock(self):
        lock = DualLock()
        thread_acquired = threading.Event()
        release_thread = threading.Event()

        def holder():
            with lock:
                thread_acquired.set()
                release_thread.wait(timeout=5.0)

        t = threading.Thread(target=holder)
        t.start()
        assert thread_acquired.wait(timeout=2.0)

        async def waiter():
            async with lock:
                pass

        task = asyncio.create_task(waiter())
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        release_thread.set()
        t.join(timeout=2.0)
        assert not t.is_alive()

        # Verify lock is completely free from both another thread and the event loop
        acquired_from_other_thread = []

        def probe():
            got = lock.acquire(blocking=False)
            acquired_from_other_thread.append(got)
            if got:
                lock.release()

        probe_thread = threading.Thread(target=probe)
        probe_thread.start()
        probe_thread.join(timeout=2.0)
        assert acquired_from_other_thread == [True]

        async with lock:
            assert True

    def test_concurrent_acquire_sync_and_get_all_stats_no_deadlock(self, tmp_path, monkeypatch):
        """Concurrent acquire_sync() mutations + save_state() and get_all_stats() polling must never deadlock."""
        state_file = tmp_path / "rate_limiter_stress.json"
        monkeypatch.setattr(PerModelRateLimiter, "STATE_FILE", state_file)

        pml = PerModelRateLimiter()
        pml._SAVE_MIN_INTERVAL = 0.0  # force save_state() on every on_change()
        limiter = pml.get_limiter("stress-model")
        limiter.requests_per_minute = 100000
        limiter._tokens = 100000.0
        limiter.daily_limit = 50000

        num_mutators = 6
        calls_per_mutator = 40
        num_pollers = 4
        stop_pollers = threading.Event()
        errors = []
        poll_counts = [0] * num_pollers

        def mutator():
            try:
                for _ in range(calls_per_mutator):
                    limiter.acquire_sync()
            except Exception as e:
                errors.append(e)

        def poller(idx):
            try:
                while not stop_pollers.is_set():
                    stats = pml.get_all_stats()
                    assert "stress-model" in stats
                    poll_counts[idx] += 1
            except Exception as e:
                errors.append(e)

        mutator_threads = [threading.Thread(target=mutator) for _ in range(num_mutators)]
        poller_threads = [threading.Thread(target=poller, args=(i,)) for i in range(num_pollers)]

        for t in poller_threads:
            t.start()
        for t in mutator_threads:
            t.start()

        for t in mutator_threads:
            t.join(timeout=10.0)
        stop_pollers.set()
        for t in poller_threads:
            t.join(timeout=5.0)

        assert all(not t.is_alive() for t in mutator_threads), "Mutator thread deadlocked"
        assert all(not t.is_alive() for t in poller_threads), "Poller thread deadlocked"
        assert errors == []
        assert limiter._daily_count == num_mutators * calls_per_mutator
        assert sum(poll_counts) > 0

    @pytest.mark.asyncio
    async def test_on_change_runs_outside_rate_limiter_lock_and_once_per_acquire(self):
        lock_free_observations = []
        call_count = 0

        limiter = RateLimiter(requests_per_minute=100000, daily_limit=50000)

        def on_change():
            nonlocal call_count
            call_count += 1
            result = []

            def check_lock():
                got = limiter._lock.acquire(blocking=False)
                result.append(got)
                if got:
                    limiter._lock.release()

            probe = threading.Thread(target=check_lock)
            probe.start()
            probe.join(timeout=2.0)
            lock_free_observations.append(result == [True])

        limiter.on_change = on_change

        # 1. acquire() with simultaneous daily reset + token debit should fire on_change once
        limiter._daily_reset = time.time() - 10
        await limiter.acquire()
        assert call_count == 1

        # 2. acquire_sync() with simultaneous daily reset + token debit should fire on_change once
        limiter._daily_reset = time.time() - 10
        limiter.acquire_sync()
        assert call_count == 2

        # 3. report_rate_limit
        limiter.report_rate_limit(retry_after=0.0)
        assert call_count == 3

        # 4. trigger_daily_limit
        limiter.trigger_daily_limit()
        assert call_count == 4

        # 5. defer_probe
        limiter.defer_probe()
        assert call_count == 5

        # 6. clear_daily_exhausted_latch
        limiter.clear_daily_exhausted_latch()
        assert call_count == 6

        # 7. clear_daily_limit
        limiter.clear_daily_limit()
        assert call_count == 7

        # 8. maybe_reset_daily (when reset due)
        limiter._daily_reset = time.time() - 10
        limiter.maybe_reset_daily()
        assert call_count == 8

        assert len(lock_free_observations) == 8
        assert all(lock_free_observations), "on_change() was invoked while RateLimiter._lock was still held"

    def test_get_limiter_persists_outside_per_model_lock(self, tmp_path, monkeypatch):
        state_file = tmp_path / "rate_limiter_get_limiter.json"
        monkeypatch.setattr(PerModelRateLimiter, "STATE_FILE", state_file)

        pml = PerModelRateLimiter()
        pml._SAVE_MIN_INTERVAL = 0.0
        lock_free_during_write = []

        orig_write = pml._write_state_to_disk

        def spy_write(payload: str):
            result = []

            def check_lock():
                got = pml._lock.acquire(blocking=False)
                result.append(got)
                if got:
                    pml._lock.release()

            probe = threading.Thread(target=check_lock)
            probe.start()
            probe.join(timeout=2.0)
            lock_free_during_write.append(result == [True])
            orig_write(payload)

        monkeypatch.setattr(pml, "_write_state_to_disk", spy_write)

        limiter = pml.get_limiter("brand-new-model-for-lock-test")
        assert limiter.model_name == "brand-new-model-for-lock-test"
        assert lock_free_during_write == [True], "_write_state_to_disk ran while PerModelRateLimiter._lock was held"

