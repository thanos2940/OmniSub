import asyncio
import random
import time
import json
import logging
from typing import List, Dict, Optional, Callable
import contextvars
from datetime import datetime, time as datetime_time, timedelta
from zoneinfo import ZoneInfo
import threading

from utils.paths import BATCH_RATE_LIMITER_STATE_FILE, RATE_LIMITER_STATE_FILE

logger = logging.getLogger(__name__)

# Task-local active model name
active_model_var = contextvars.ContextVar("active_model", default="default")


class DualLock:
    """A hybrid lock that supports both synchronous `with` and asynchronous `async with`.

    Uses threading.RLock internally so fast memory state modifications are protected
    across both asyncio tasks and synchronous threads without blocking the event loop.
    """
    def __init__(self):
        self._lock = threading.RLock()

    def __enter__(self):
        return self._lock.__enter__()

    def __exit__(self, exc_type, exc_val, exc_tb):
        return self._lock.__exit__(exc_type, exc_val, exc_tb)

    async def __aenter__(self):
        while not self._lock.acquire(blocking=False):
            await asyncio.sleep(0.001)
        return True

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return self._lock.__exit__(exc_type, exc_val, exc_tb)

    def acquire(self, blocking=True, timeout=-1):
        return self._lock.acquire(blocking, timeout)

    def release(self):
        return self._lock.release()


def _calculate_next_daily_reset(now_ts: float) -> float:
    try:
        tz = ZoneInfo("America/Los_Angeles")
    except Exception:
        # If timezone info is missing (e.g. bare Windows without tzdata), use rolling 24 hour fallback
        return now_ts + 86400
    try:
        dt = datetime.fromtimestamp(now_ts, tz)
        tomorrow = dt.date() + timedelta(days=1)
        next_midnight = datetime.combine(tomorrow, datetime_time.min, tzinfo=tz)
        return next_midnight.timestamp()
    except Exception:
        return now_ts + 86400


class DailyLimitExhausted(Exception):
    """Raised when the daily API request limit has been reached."""
    def __init__(self, daily_count, daily_limit, reset_time=None):
        self.daily_count = daily_count
        self.daily_limit = daily_limit
        self.reset_time = reset_time
        super().__init__(f"Daily limit exhausted: {daily_count}/{daily_limit}")


class RateLimiter:
    def __init__(
        self,
        requests_per_minute: int = 15,
        daily_limit: int = 1500,
        on_change: Optional[Callable[[], None]] = None,
        model_name: str = "default",
        backoff_jitter: float = 0.0,
        notify_concurrency: bool = True,
    ):
        self.requests_per_minute = requests_per_minute
        self.daily_limit = daily_limit
        self.on_change = on_change
        self.model_name = model_name
        self.backoff_jitter = max(0.0, float(backoff_jitter))
        self._notify_concurrency = notify_concurrency

        self._tokens = float(requests_per_minute)
        self._last_refill = time.time()
        self._daily_count = 0
        self._daily_reset = _calculate_next_daily_reset(time.time())
        self._lock = DualLock()
        self._backoff_until = 0.0
        self._backoff_epoch = 0
        self._daily_exhausted = False
        # When (epoch secs) we may next auto-probe the API to see if a latched
        # daily limit has lifted. 0.0 = no probe scheduled (not exhausted).
        self._next_daily_probe = 0.0

    def is_daily_reset_due(self, now: Optional[float] = None) -> bool:
        """Check if the current time is past the daily reset boundary."""
        if now is None:
            now = time.time()
        with self._lock:
            return now >= self._daily_reset

    def _backoff_wake_jitter(self) -> float:
        """Return optional positive wake jitter to stagger concurrent post-backoff waiters."""
        if self.backoff_jitter <= 0.0:
            return 0.0
        return random.uniform(0.0, self.backoff_jitter)

    def _rollback_reservation(self, reservation_epoch: int, reserved_delta: float) -> None:
        """Refund an unconsumed future _last_refill reservation if still in the same backoff epoch."""
        if reserved_delta <= 0.0:
            return
        changed = False
        with self._lock:
            if reservation_epoch == self._backoff_epoch:
                now = time.time()
                if self._last_refill > now:
                    self._last_refill = max(now, self._last_refill - reserved_delta)
                    changed = True
        if changed and self.on_change:
            self.on_change()

    async def acquire(self):
        """Acquire a token, waiting if necessary."""
        reserved = False
        reservation_epoch = 0
        reserved_delta = 0.0
        try:
            while True:
                wait_time = 0.0
                backoff_wait = 0.0
                changed = False
                committed = False
                async with self._lock:
                    # Check daily reset
                    now = time.time()
                    if now >= self._daily_reset:
                        self._daily_count = 0
                        self._daily_exhausted = False
                        self._daily_reset = _calculate_next_daily_reset(now)
                        changed = True

                    # Daily exhaustion is detected from the API's own 429 responses
                    if self._daily_exhausted:
                        raise DailyLimitExhausted(self._daily_count, self.daily_limit, self._daily_reset)

                    # Invalidate stale reservations if a 429 backoff occurred since we reserved
                    if reserved and reservation_epoch != self._backoff_epoch:
                        reserved = False
                        reserved_delta = 0.0

                    # Calculate backoff wait if currently rate-limited by RPM
                    if now < self._backoff_until:
                        backoff_wait = self._backoff_until - now
                        reserved = False
                        reserved_delta = 0.0
                    elif reserved:
                        # Reserved token slot matured without backoff or exhaustion; commit now
                        self._daily_count += 1
                        reserved = False
                        reserved_delta = 0.0
                        changed = True
                        committed = True
                    else:
                        # Refill tokens
                        prev_last_refill = self._last_refill
                        elapsed = now - self._last_refill
                        refill_amount = elapsed * (self.requests_per_minute / 60.0)
                        self._tokens = min(float(self.requests_per_minute), self._tokens + refill_amount)
                        self._last_refill = now

                        # If no tokens, calculate token wait
                        if self._tokens < 1.0:
                            token_wait = (1.0 - self._tokens) / (self.requests_per_minute / 60.0)
                            self._tokens = 0.0  # Reset tokens to 0 since we are waiting for the next one
                            self._last_refill = now + token_wait
                            wait_time = token_wait
                            reserved = True
                            reservation_epoch = self._backoff_epoch
                            reserved_delta = max(0.0, self._last_refill - max(prev_last_refill, now))
                        else:
                            self._tokens -= 1.0
                            # Increment daily count since we are committing to make a request
                            self._daily_count += 1
                            committed = True

                        changed = True

                if changed and self.on_change:
                    self.on_change()

                if committed:
                    break

                # If backing off from an RPM limit, sleep outside the lock without claiming a token
                if backoff_wait > 0.0:
                    await asyncio.sleep(backoff_wait + self._backoff_wake_jitter())
                    continue

                # Sleep outside the lock for normal token refill pacing, then re-check state
                if wait_time > 0.0:
                    await asyncio.sleep(wait_time)
                    continue
        except BaseException:
            if reserved and reserved_delta > 0.0:
                self._rollback_reservation(reservation_epoch, reserved_delta)
            raise

    def acquire_sync(self):
        """Synchronous version of acquire for non-async callers."""
        reserved = False
        reservation_epoch = 0
        reserved_delta = 0.0
        try:
            while True:
                wait_time = 0.0
                backoff_wait = 0.0
                changed = False
                committed = False

                with self._lock:
                    now = time.time()
                    if now >= self._daily_reset:
                        self._daily_count = 0
                        self._daily_exhausted = False
                        self._daily_reset = _calculate_next_daily_reset(now)
                        changed = True

                    if self._daily_exhausted:
                        raise DailyLimitExhausted(self._daily_count, self.daily_limit, self._daily_reset)

                    if reserved and reservation_epoch != self._backoff_epoch:
                        reserved = False
                        reserved_delta = 0.0

                    if now < self._backoff_until:
                        backoff_wait = self._backoff_until - now
                        reserved = False
                        reserved_delta = 0.0
                    elif reserved:
                        self._daily_count += 1
                        reserved = False
                        reserved_delta = 0.0
                        changed = True
                        committed = True
                    else:
                        prev_last_refill = self._last_refill
                        elapsed = now - self._last_refill
                        refill_amount = elapsed * (self.requests_per_minute / 60.0)
                        self._tokens = min(float(self.requests_per_minute), self._tokens + refill_amount)
                        self._last_refill = now

                        if self._tokens < 1.0:
                            token_wait = (1.0 - self._tokens) / (self.requests_per_minute / 60.0)
                            self._tokens = 0.0
                            self._last_refill = now + token_wait
                            wait_time = token_wait
                            reserved = True
                            reservation_epoch = self._backoff_epoch
                            reserved_delta = max(0.0, self._last_refill - max(prev_last_refill, now))
                        else:
                            self._tokens -= 1.0
                            self._daily_count += 1
                            committed = True

                        changed = True

                if changed and self.on_change:
                    self.on_change()

                if committed:
                    break

                if backoff_wait > 0.0:
                    time.sleep(backoff_wait + self._backoff_wake_jitter())
                    continue

                if wait_time > 0.0:
                    time.sleep(wait_time)
                    continue
        except BaseException:
            if reserved and reserved_delta > 0.0:
                self._rollback_reservation(reservation_epoch, reserved_delta)
            raise

    def report_success(self) -> None:
        """Called when an API request completes successfully."""
        if not self._notify_concurrency:
            return
        try:
            from utils.concurrency_controller import concurrency_manager
            concurrency_manager.on_success(self.model_name)
        except Exception:
            pass

    def report_rate_limit(self, retry_after: float = None, observed_epoch: Optional[int] = None):
        """Called when a 429 is received.

        When ``observed_epoch`` is supplied and is older than ``self._backoff_epoch``,
        this 429 belongs to a burst that has already been penalized: extend
        ``_backoff_until`` monotonically and align ``_last_refill``, but skip
        re-halving ``_tokens`` and skip re-halving adaptive concurrency.
        """
        now = time.time()
        delay = max(0.0, retry_after) if retry_after is not None else 60.0
        changed = False
        notify_concurrency = False
        with self._lock:
            new_backoff_until = max(self._backoff_until, now + delay)
            is_stale = observed_epoch is not None and observed_epoch < self._backoff_epoch
            if is_stale:
                if new_backoff_until > self._backoff_until or self._last_refill != new_backoff_until:
                    self._backoff_until = new_backoff_until
                    self._last_refill = self._backoff_until
                    changed = True
            else:
                self._backoff_until = new_backoff_until
                self._backoff_epoch += 1
                self._last_refill = self._backoff_until
                # Halve and clamp tokens to at most 1.0 so post-backoff wakes
                # dispatch at most one immediate request before RPM pacing resumes
                self._tokens = max(0.0, min(self._tokens * 0.5, 1.0))
                notify_concurrency = True
                changed = True
        if notify_concurrency and self._notify_concurrency:
            try:
                from utils.concurrency_controller import concurrency_manager
                concurrency_manager.on_rate_limited(self.model_name)
            except Exception:
                pass
        if changed and self.on_change:
            self.on_change()

    def trigger_daily_limit(self, reset_time: float = None):
        """Latch the daily limit as exhausted.

        Called when the API itself returns a daily-quota 429 (RESOURCE_EXHAUSTED
        with a per-day quota id). This is the authoritative signal — we no longer
        guess exhaustion by counting. ``reset_time`` may carry an API-provided
        retry hint; otherwise we fall back to the next local daily-reset boundary.
        """
        changed = False
        with self._lock:
            self._daily_exhausted = True
            if reset_time and reset_time > time.time():
                self._daily_reset = reset_time
            else:
                self._daily_reset = _calculate_next_daily_reset(time.time())
            # Schedule the next automatic probe directly at the reset boundary
            # instead of pinging the API every 30 minutes while latched.
            self._next_daily_probe = self._daily_reset
            changed = True
        if changed and self.on_change:
            self.on_change()

    def should_probe_daily(self) -> bool:
        """True when this model is daily-latched and its next probe window is due."""
        with self._lock:
            return self._daily_exhausted and time.time() >= self._next_daily_probe

    def defer_probe(self) -> None:
        """Push the next automatic probe out to the next daily reset boundary.

        Called after a probe confirms the daily limit is still in effect.
        """
        changed = False
        with self._lock:
            self._next_daily_probe = _calculate_next_daily_reset(time.time())
            changed = True
        if changed and self.on_change:
            self.on_change()

    def clear_daily_limit(self) -> None:
        """Lift the daily-exhausted latch (a probe found the quota available again).

        Resets the informational counter and recomputes the next reset boundary so
        normal accounting resumes. Idempotent.
        """
        changed = False
        with self._lock:
            self._daily_exhausted = False
            self._daily_count = 0
            self._next_daily_probe = 0.0
            self._daily_reset = _calculate_next_daily_reset(time.time())
            changed = True
        if changed and self.on_change:
            self.on_change()

    def clear_daily_exhausted_latch(self) -> None:
        """Clear the exhausted flag without resetting the daily count."""
        changed = False
        with self._lock:
            if self._daily_exhausted:
                self._daily_exhausted = False
                self._next_daily_probe = 0.0
                changed = True
        if changed and self.on_change:
            self.on_change()

    def maybe_reset_daily(self) -> bool:
        """Clear the daily-exhausted latch if we've passed the reset boundary.

        ``acquire`` clears the latch on reset, but when every item is paused on a
        daily limit no ``acquire`` runs — so the latch would never lift. The worker
        calls this each loop to let paused work recover at the daily reset.
        Returns the current exhausted state.
        """
        now = time.time()
        changed = False
        with self._lock:
            if now >= self._daily_reset:
                self._daily_count = 0
                self._daily_exhausted = False
                self._daily_reset = _calculate_next_daily_reset(now)
                changed = True
            exhausted = self._daily_exhausted
        if changed and self.on_change:
            self.on_change()
        return exhausted

    def estimate_requests(self, episode_names: List[str], avg_scenes_per_episode: float = 8) -> Dict:
        """Estimate usage for a list of episodes."""
        total_requests = int(len(episode_names) * avg_scenes_per_episode)
        with self._lock:
            remaining_daily = self.daily_limit - self._daily_count
            exceeds_daily = total_requests > remaining_daily
            estimated_minutes = total_requests / self.requests_per_minute
            days_needed = (total_requests // self.daily_limit) + 1

            return {
                "total_requests": total_requests,
                "estimated_minutes": estimated_minutes,
                "exceeds_daily": exceeds_daily,
                "days_needed": days_needed,
                "remaining_daily": remaining_daily,
            }

    def estimate_requests_from_scenes(self, total_scenes: int) -> Dict:
        """Estimate usage for a known number of scenes."""
        with self._lock:
            remaining_daily = self.daily_limit - self._daily_count
            exceeds_daily = total_scenes > remaining_daily
            estimated_minutes = total_scenes / self.requests_per_minute

            return {
                "total_requests": total_scenes,
                "estimated_minutes": estimated_minutes,
                "exceeds_daily": exceeds_daily,
                "remaining_daily": remaining_daily,
            }

    def update_limits(self, requests_per_minute: int, daily_limit: int) -> None:
        """Update RPM and daily limits in place while preserving active backoff and daily state."""
        with self._lock:
            now = time.time()
            self.requests_per_minute = requests_per_minute
            self.daily_limit = daily_limit
            ceiling = float(requests_per_minute)
            if now < self._backoff_until:
                self._tokens = max(0.0, min(self._tokens, min(1.0, ceiling)))
            else:
                self._tokens = min(self._tokens, ceiling)

    def get_stats(self) -> Dict:
        now = time.time()
        with self._lock:
            return {
                "daily_count": self._daily_count,
                "daily_limit": self.daily_limit,
                "tokens_available": round(self._tokens, 2),
                "is_backing_off": now < self._backoff_until,
                "backoff_remaining": max(0, round(self._backoff_until - now, 1)),
                # Response-driven daily-limit state (set only by a real API 429).
                "daily_exhausted": self._daily_exhausted,
                "next_probe_in": max(0, round(self._next_daily_probe - now)) if self._daily_exhausted else None,
            }


class NoOpRateLimiter:
    """A rate limiter that never throttles — for local models, which are unmetered.

    Satisfies the same interface ``rate_limited_call`` and the translation pipeline
    expect, so local runs share the exact same call wrapper as cloud without ever
    waiting for tokens or latching a daily limit.
    """
    requests_per_minute = 1_000_000
    daily_limit = 0
    model_name = "local"
    _daily_count = 0
    _daily_exhausted = False

    async def acquire(self):
        return

    def acquire_sync(self):
        return

    def report_success(self) -> None:
        return

    def report_rate_limit(self, retry_after: float = None, observed_epoch: Optional[int] = None):
        return

    def trigger_daily_limit(self, reset_time: float = None):
        return

    def maybe_reset_daily(self) -> bool:
        return False

    def should_probe_daily(self) -> bool:
        return False

    def defer_probe(self) -> None:
        return

    def clear_daily_limit(self) -> None:
        return

    def clear_daily_exhausted_latch(self) -> None:
        return

    def get_stats(self) -> Dict:
        return {
            "daily_count": 0,
            "daily_limit": 0,
            "tokens_available": None,
            "is_backing_off": False,
            "daily_exhausted": False,
            "next_probe_in": None,
            "local": True,
        }


# Shared singleton — stateless, so one instance is safe across all local work.
no_op_rate_limiter = NoOpRateLimiter()


class PerModelRateLimiter:
    STATE_FILE = RATE_LIMITER_STATE_FILE

    # Debounce disk writes: on_change fires on every acquire (i.e. every API call),
    # which previously wrote the whole state JSON synchronously each time. Coalesce to
    # at most one write per interval; flush() forces a pending write.
    _SAVE_MIN_INTERVAL = 2.0

    def __init__(self, state_file=None, notify_concurrency: bool = True, backoff_jitter: float = 0.5):
        if state_file is not None:
            self.STATE_FILE = state_file
        self._notify_concurrency = notify_concurrency
        self._limiters: Dict[str, RateLimiter] = {}
        self._config = {}
        self._last_save = 0.0
        self._save_pending = False
        self._deferred_timer: Optional[asyncio.TimerHandle] = None
        self._lock = DualLock()
        self.backoff_jitter = max(0.0, float(backoff_jitter))
        self.load_config_and_state()

    def _write_state_to_disk(self, payload: str):
        try:
            from utils.storage_modules.atomic_io import write_text_atomic
            write_text_atomic(self.STATE_FILE, payload)
        except Exception as e:
            logger.error(f"Failed to save rate limiter state: {e}")

    def _trigger_deferred_save(self):
        with self._lock:
            self._deferred_timer = None
        self.save_state(force=True)

    @staticmethod
    def _normalize_rate_limits(raw_rate_limits: Optional[Dict[str, Dict]]) -> Dict[str, Dict]:
        normalized = {
            model: dict(limits) if isinstance(limits, dict) else {}
            for model, limits in (raw_rate_limits or {}).items()
        }
        if "default" not in normalized:
            normalized["default"] = {"rpm": 15, "rpd": 1500}
        return normalized

    @staticmethod
    def _apply_persisted_state(limiter: RateLimiter, m_state: Dict, rpm: int, now: float) -> None:
        with limiter._lock:
            limiter._daily_count = m_state.get("daily_count", 0)
            limiter._daily_reset = m_state.get("daily_reset", now + 86400)
            limiter._daily_exhausted = m_state.get("daily_exhausted", False)
            # Exhaustion is API-429-driven, not count-driven.
            # Only the daily-reset boundary clears it on load, so a key that
            # hit its real quota stays latched across restarts.
            if limiter._daily_exhausted and now >= limiter._daily_reset:
                limiter._daily_exhausted = False
                limiter._daily_count = 0
                limiter._daily_reset = _calculate_next_daily_reset(now)
            limiter._backoff_until = m_state.get("backoff_until", 0.0)
            limiter._tokens = m_state.get("tokens", float(rpm))
            if limiter._backoff_until > now:
                limiter._tokens = max(0.0, min(limiter._tokens, min(1.0, float(rpm))))
            else:
                limiter._tokens = min(limiter._tokens, float(rpm))
            limiter._last_refill = m_state.get("last_refill", now)
            limiter._last_refill = max(limiter._last_refill, limiter._backoff_until)
            limiter._next_daily_probe = 0.0 if not limiter._daily_exhausted else m_state.get("next_daily_probe", 0.0)

    def reload_config(self, rate_limits: Optional[Dict[str, Dict]] = None) -> None:
        """Reload RPM/RPD config in place without reading STATE_FILE or replacing existing limiters."""
        if rate_limits is None:
            from utils.storage import load_global_config
            cfg = load_global_config()
            raw_rate_limits = cfg.get("rate_limits", {})
        else:
            raw_rate_limits = rate_limits

        new_config = self._normalize_rate_limits(raw_rate_limits)
        default_limits = new_config["default"]
        default_rpm = default_limits.get("rpm", 15)
        default_rpd = default_limits.get("rpd", 1500)

        with self._lock:
            self._config = new_config
            for model, limits in new_config.items():
                rpm = limits.get("rpm", 15)
                rpd = limits.get("rpd", 1500)
                limiter = self._limiters.get(model)
                if limiter is None:
                    self._limiters[model] = RateLimiter(
                        requests_per_minute=rpm,
                        daily_limit=rpd,
                        on_change=self.save_state,
                        model_name=model,
                        backoff_jitter=self.backoff_jitter,
                        notify_concurrency=self._notify_concurrency,
                    )
                else:
                    limiter.update_limits(rpm, rpd)

            for model, limiter in self._limiters.items():
                if model not in new_config:
                    limiter.update_limits(default_rpm, default_rpd)

    def load_config_and_state(self):
        # Read config and persisted state from disk before acquiring DualLock.
        from utils.storage import load_global_config
        cfg = load_global_config()
        new_config = self._normalize_rate_limits(cfg.get("rate_limits", {}))

        state = {}
        if self.STATE_FILE.exists():
            try:
                state = json.loads(self.STATE_FILE.read_text(encoding='utf-8'))
            except Exception as e:
                logger.error(f"Failed to load rate limiter state: {e}")

        default_limits = new_config["default"]
        default_rpm = default_limits.get("rpm", 15)
        default_rpd = default_limits.get("rpd", 1500)

        with self._lock:
            self._config = new_config
            now = time.time()

            # Initialize or update rate limiters from config in place, applying saved state if valid.
            for model, limits in new_config.items():
                rpm = limits.get("rpm", 15)
                rpd = limits.get("rpd", 1500)
                limiter = self._limiters.get(model)
                if limiter is None:
                    limiter = RateLimiter(
                        requests_per_minute=rpm,
                        daily_limit=rpd,
                        on_change=self.save_state,
                        model_name=model,
                        backoff_jitter=self.backoff_jitter,
                        notify_concurrency=self._notify_concurrency,
                    )
                    self._limiters[model] = limiter
                else:
                    limiter.update_limits(rpm, rpd)

                if model in state:
                    self._apply_persisted_state(limiter, state[model], rpm, now)

            for model, limiter in self._limiters.items():
                if model not in new_config:
                    limiter.update_limits(default_rpm, default_rpd)
                    if model in state:
                        self._apply_persisted_state(limiter, state[model], default_rpm, now)

    def save_state(self, force: bool = False, sync: bool = False):
        """Persist limiter state, debounced. Pass ``force=True`` to write immediately."""
        now = time.time()
        with self._lock:
            if not force and (now - self._last_save) < self._SAVE_MIN_INTERVAL:
                self._save_pending = True
                if self._deferred_timer is None:
                    try:
                        loop = asyncio.get_running_loop()
                        delay = max(0.1, self._SAVE_MIN_INTERVAL - (now - self._last_save))
                        self._deferred_timer = loop.call_later(delay, self._trigger_deferred_save)
                    except RuntimeError:
                        pass
                return

            if self._deferred_timer is not None:
                try:
                    self._deferred_timer.cancel()
                except Exception:
                    pass
                self._deferred_timer = None

            state = {}
            for model, limiter in self._limiters.items():
                state[model] = {
                    "daily_count": limiter._daily_count,
                    "daily_reset": limiter._daily_reset,
                    "daily_exhausted": limiter._daily_exhausted,
                    "backoff_until": limiter._backoff_until,
                    "tokens": limiter._tokens,
                    "last_refill": limiter._last_refill,
                    "next_daily_probe": limiter._next_daily_probe,
                }
            payload = json.dumps(state, indent=2, ensure_ascii=False)
            self._last_save = now
            self._save_pending = False

        if sync:
            self._write_state_to_disk(payload)
        else:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(asyncio.to_thread(self._write_state_to_disk, payload))
            except RuntimeError:
                self._write_state_to_disk(payload)

    def flush(self):
        """Write any debounced pending state (call periodically / on shutdown)."""
        with self._lock:
            pending = self._save_pending
            if self._deferred_timer is not None:
                try:
                    self._deferred_timer.cancel()
                except Exception:
                    pass
                self._deferred_timer = None
        if pending:
            self.save_state(force=True, sync=True)

    def get_configured_rpm(self, model_name: str) -> int:
        """Read the configured RPM for model_name without instantiating a limiter."""
        model_key = model_name or "default"
        with self._lock:
            limiter = self._limiters.get(model_key)
            if limiter is not None:
                return int(limiter.requests_per_minute)
            limits = self._config.get(model_key, self._config.get("default", {"rpm": 15, "rpd": 1500}))
            return int(limits.get("rpm", 15))

    def get_limiter(self, model_name: str) -> RateLimiter:
        model_key = model_name or "default"
        created = False
        with self._lock:
            if model_key not in self._limiters:
                # Try to get from config, fallback to default (15 RPM / 1500 RPD)
                limits = self._config.get(model_key, self._config.get("default", {"rpm": 15, "rpd": 1500}))
                rpm = limits.get("rpm", 15)
                rpd = limits.get("rpd", 1500)
                self._limiters[model_key] = RateLimiter(
                    requests_per_minute=rpm,
                    daily_limit=rpd,
                    on_change=self.save_state,
                    model_name=model_key,
                    backoff_jitter=self.backoff_jitter,
                    notify_concurrency=self._notify_concurrency,
                )
                created = True
            limiter = self._limiters[model_key]
        if created:
            self.save_state()
        return limiter

    def get_all_stats(self) -> Dict:
        with self._lock:
            limiters = list(self._limiters.items())
        return {model: limiter.get_stats() for model, limiter in limiters}

    def exhausted_models(self) -> List[str]:
        """Models currently latched as daily-exhausted."""
        with self._lock:
            return [m for m, lim in self._limiters.items() if lim._daily_exhausted]


class ProxyRateLimiter:
    def __init__(self, per_model_limiter: PerModelRateLimiter):
        self.pml = per_model_limiter

    @property
    def current_limiter(self) -> RateLimiter:
        model_name = active_model_var.get()
        return self.pml.get_limiter(model_name)

    @property
    def model_name(self) -> str:
        return self.current_limiter.model_name

    @property
    def requests_per_minute(self) -> int:
        return self.current_limiter.requests_per_minute

    @requests_per_minute.setter
    def requests_per_minute(self, val: int):
        self.current_limiter.requests_per_minute = val
        self.pml.save_state()

    @property
    def daily_limit(self) -> int:
        return self.current_limiter.daily_limit

    @daily_limit.setter
    def daily_limit(self, val: int):
        self.current_limiter.daily_limit = val
        self.pml.save_state()

    @property
    def _daily_count(self) -> int:
        return self.current_limiter._daily_count

    @property
    def _daily_reset(self) -> Optional[float]:
        return getattr(self.current_limiter, "_daily_reset", None)

    @property
    def _backoff_epoch(self) -> Optional[int]:
        return getattr(self.current_limiter, "_backoff_epoch", None)

    @property
    def _daily_exhausted(self) -> bool:
        return self.current_limiter._daily_exhausted

    @_daily_exhausted.setter
    def _daily_exhausted(self, val: bool):
        self.current_limiter._daily_exhausted = val

    async def acquire(self):
        await self.current_limiter.acquire()

    def acquire_sync(self):
        self.current_limiter.acquire_sync()

    def report_success(self) -> None:
        self.current_limiter.report_success()

    def report_rate_limit(self, retry_after: float = None, observed_epoch: Optional[int] = None):
        if observed_epoch is None:
            self.current_limiter.report_rate_limit(retry_after)
        else:
            self.current_limiter.report_rate_limit(retry_after, observed_epoch=observed_epoch)

    def trigger_daily_limit(self, reset_time: float = None):
        self.current_limiter.trigger_daily_limit(reset_time)

    def maybe_reset_daily(self) -> bool:
        return self.current_limiter.maybe_reset_daily()

    def should_probe_daily(self) -> bool:
        return self.current_limiter.should_probe_daily()

    def defer_probe(self) -> None:
        self.current_limiter.defer_probe()

    def clear_daily_limit(self) -> None:
        self.current_limiter.clear_daily_limit()

    def clear_daily_exhausted_latch(self) -> None:
        self.current_limiter.clear_daily_exhausted_latch()

    def estimate_requests(self, episode_names: List[str], avg_scenes_per_episode: float = 8) -> Dict:
        return self.current_limiter.estimate_requests(episode_names, avg_scenes_per_episode)

    def estimate_requests_from_scenes(self, total_scenes: int) -> Dict:
        return self.current_limiter.estimate_requests_from_scenes(total_scenes)

    def get_stats(self) -> Dict:
        return self.current_limiter.get_stats()


# Presets/Global Instances
per_model_rate_limiter = PerModelRateLimiter()
batch_per_model_rate_limiter = PerModelRateLimiter(
    state_file=BATCH_RATE_LIMITER_STATE_FILE,
    notify_concurrency=False,
)
translation_rate_limiter = ProxyRateLimiter(per_model_rate_limiter)


def get_rate_limiter(model_name: str = "default") -> RateLimiter:
    return per_model_rate_limiter.get_limiter(model_name)


def get_batch_rate_limiter(model_name: str = "default") -> RateLimiter:
    return batch_per_model_rate_limiter.get_limiter(model_name)
