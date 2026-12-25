"""
Adaptive concurrency controller (Plan 10).

Per-model AIMD (additive-increase / multiplicative-decrease) tuning of how many
episodes the worker runs in parallel, driven by observed rate-limit signals:
  - a window of successful calls with no backoff  -> +1 (additive increase)
  - a 429 / reported rate-limit                    -> halve (multiplicative decrease)

In-memory only; on restart each model resets to the configured base (safe).
"""

import asyncio
from collections import deque
import threading
import weakref
from typing import Any, Deque, Dict, Optional


class ConcurrencyController:
    def __init__(self, model: str, base: int, c_max: int):
        self.model = model
        self.c_max = max(1, int(c_max))
        self._c = float(max(1, int(base)))
        self._success_streak = 0

    def current(self) -> int:
        return max(1, min(self.c_max, int(round(self._c))))

    def on_success(self) -> None:
        self._success_streak += 1
        if self._success_streak >= 5 and self._c < self.c_max:
            self._c = min(self.c_max, self._c + 1.0)
            self._success_streak = 0

    def on_rate_limited(self) -> None:
        self._c = max(1.0, self._c * 0.5)
        self._success_streak = 0


class ConcurrencyManager:
    def __init__(self):
        self._controllers: Dict[str, ConcurrencyController] = {}
        self._lock = threading.Lock()
        self.enabled = False
        self.base = 2
        self.c_max = 6

    def set_defaults(self, enabled: bool, base: int, c_max: int) -> None:
        with self._lock:
            self.enabled = bool(enabled)
            self.base = max(1, int(base))
            self.c_max = max(1, int(c_max))

    def _get_locked(self, model: str) -> ConcurrencyController:
        c = self._controllers.get(model)
        if c is None:
            c = ConcurrencyController(model, self.base, self.c_max)
            self._controllers[model] = c
        else:
            c.c_max = self.c_max
        return c

    def _get(self, model: str) -> ConcurrencyController:
        with self._lock:
            return self._get_locked(model)

    def current(self, model: str) -> int:
        with self._lock:
            if not self.enabled:
                return self.base
            return self._get_locked(model).current()

    def on_success(self, model: str) -> None:
        with self._lock:
            if self.enabled:
                self._get_locked(model).on_success()

    def on_rate_limited(self, model: str) -> None:
        with self._lock:
            if self.enabled:
                self._get_locked(model).on_rate_limited()

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {m: c.current() for m, c in self._controllers.items()}


# Singleton
concurrency_manager = ConcurrencyManager()


class ResizableSemaphore:
    """Cancellation-safe asyncio semaphore whose concurrency limit can change in place.

    When ``set_limit`` increases the limit, queued waiters are woken immediately up
    to the new capacity. When ``set_limit`` decreases the limit below ``active``,
    in-flight holders drain normally while new acquirers wait until ``active < limit``.
    """

    def __init__(self, limit: int):
        self._limit: int = max(1, int(limit))
        self._active: int = 0
        self._waiters: Deque[asyncio.Future] = deque()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def active(self) -> int:
        return self._active

    @property
    def available(self) -> int:
        return max(0, self._limit - self._active)

    def locked(self) -> bool:
        return self._active >= self._limit

    def _wake_up_next(self) -> None:
        while self._waiters and self._active < self._limit:
            fut = self._waiters.popleft()
            if not fut.done():
                self._active += 1
                fut.set_result(True)

    def set_limit(self, new_limit: int) -> None:
        self._limit = max(1, int(new_limit))
        self._wake_up_next()

    async def acquire(self) -> bool:
        while self._waiters and self._waiters[0].done():
            self._waiters.popleft()
        if self._active < self._limit and not self._waiters:
            self._active += 1
            return True

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._waiters.append(fut)
        try:
            await fut
        except BaseException:
            if fut.done() and not fut.cancelled():
                # A permit was already granted to this future before cancellation.
                self.release()
            else:
                try:
                    self._waiters.remove(fut)
                except ValueError:
                    pass
                self._wake_up_next()
            raise
        return True

    def release(self) -> None:
        if self._active <= 0:
            raise ValueError("ResizableSemaphore released too many times")
        self._active -= 1
        self._wake_up_next()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.release()
        return False


class CombinedSemaphore:
    """Async context manager enforcing the per-episode scene concurrency limit.

    Global per-model in-flight capping is enforced inside ``rate_limited_call``
    via ``get_model_inflight_semaphore`` so callers never double-acquire the same
    model permit or hold global permits across retry sleeps.
    """

    def __init__(self, local_sem: asyncio.Semaphore, global_sem: Optional[Any] = None):
        self.local_sem = local_sem
        self.global_sem = global_sem

    async def acquire(self) -> bool:
        await self.local_sem.acquire()
        return True

    def release(self) -> None:
        self.local_sem.release()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.release()
        return False


_inflight_semaphores_lock = threading.Lock()
# Event loop -> {model_key: ResizableSemaphore}
_inflight_semaphores_by_loop: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, ResizableSemaphore]]" = (
    weakref.WeakKeyDictionary()
)


def compute_global_inflight_cap(
    model_name: Optional[str],
    global_config: Optional[Dict] = None,
    rpm: Optional[int] = None,
) -> int:
    """Derive the shared per-model global in-flight scene cap from config and model RPM."""
    if global_config is None:
        try:
            from utils.storage import load_global_config
            cfg = load_global_config() or {}
        except Exception:
            cfg = {}
    else:
        cfg = global_config
    model_key = model_name or "default"

    if rpm is None:
        rate_limits_cfg = cfg.get("rate_limits")
        if isinstance(rate_limits_cfg, dict):
            model_limits = rate_limits_cfg.get(model_key) or rate_limits_cfg.get("default")
            if isinstance(model_limits, dict) and model_limits.get("rpm"):
                rpm = int(model_limits["rpm"])
    if rpm is None:
        try:
            from utils.rate_limiter import per_model_rate_limiter
            rpm = int(per_model_rate_limiter.get_limiter(model_key).requests_per_minute)
        except Exception:
            rpm = 15

    effective_rpm = max(1, int(rpm))
    # One episode may still use all the parallel parts the user set (concurrent_scenes goes up to 16).
    concurrency_cap = max(
        1,
        int(cfg.get("concurrency_max") or concurrency_manager.c_max or 6),
        int(cfg.get("concurrent_scenes") or 3),
    )
    rpm_cap = max(1, effective_rpm // 2)
    return max(1, min(concurrency_cap, rpm_cap))


def get_model_inflight_semaphore(
    model_name: Optional[str],
    global_config: Optional[Dict] = None,
    rpm: Optional[int] = None,
) -> ResizableSemaphore:
    """Return the persistent per-model in-flight ResizableSemaphore for the current event loop."""
    loop = asyncio.get_running_loop()
    model_key = model_name or "default"
    cap = compute_global_inflight_cap(model_key, global_config=global_config, rpm=rpm)

    with _inflight_semaphores_lock:
        per_model = _inflight_semaphores_by_loop.get(loop)
        if per_model is None:
            per_model = {}
            _inflight_semaphores_by_loop[loop] = per_model
        sem = per_model.get(model_key)
        if sem is None:
            sem = ResizableSemaphore(cap)
            per_model[model_key] = sem
            return sem
    if sem.limit != cap:
        sem.set_limit(cap)
    return sem


def build_scene_semaphore(
    model_name: Optional[str],
    global_config: Optional[Dict] = None,
    rpm: Optional[int] = None,
) -> CombinedSemaphore:
    """Build a semaphore enforcing the per-episode ``concurrent_scenes`` limit.

    Global per-model concurrency is enforced inside ``rate_limited_call``; calling
    ``get_model_inflight_semaphore`` here keeps the shared per-model cap in sync
    with ``global_config`` / ``rpm`` while ``CombinedSemaphore`` acquires only
    ``local_sem``.
    """
    cfg = global_config or {}
    concurrent_scenes = max(1, int(cfg.get("concurrent_scenes") or 3))
    local_sem = asyncio.Semaphore(concurrent_scenes)
    global_sem = get_model_inflight_semaphore(
        model_name,
        global_config=global_config,
        rpm=rpm,
    )
    return CombinedSemaphore(local_sem, global_sem)
