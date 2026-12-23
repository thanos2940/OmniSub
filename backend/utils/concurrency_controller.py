"""
Adaptive concurrency controller (Plan 10).

Per-model AIMD (additive-increase / multiplicative-decrease) tuning of how many
episodes the worker runs in parallel, driven by observed rate-limit signals:
  - a window of successful calls with no backoff  -> +1 (additive increase)
  - a 429 / reported rate-limit                    -> halve (multiplicative decrease)

In-memory only; on restart each model resets to the configured base (safe).
"""

import asyncio
import threading
import weakref
from typing import Dict, Optional, Tuple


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


class CombinedSemaphore:
    """Async context manager enforcing both a per-episode and a shared global semaphore.

    Always acquires ``local_sem`` first and ``global_sem`` second (releasing in
    reverse order) so lock ordering is strict and cancellation-safe.
    """

    def __init__(self, local_sem: asyncio.Semaphore, global_sem: asyncio.Semaphore):
        self.local_sem = local_sem
        self.global_sem = global_sem

    async def acquire(self) -> bool:
        await self.local_sem.acquire()
        try:
            await self.global_sem.acquire()
        except BaseException:
            self.local_sem.release()
            raise
        return True

    def release(self) -> None:
        try:
            self.global_sem.release()
        finally:
            self.local_sem.release()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.release()
        return False


_inflight_semaphores_lock = threading.Lock()
# Event loop -> {model_key: (cap, asyncio.Semaphore)}
_inflight_semaphores_by_loop: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, Tuple[int, asyncio.Semaphore]]]" = (
    weakref.WeakKeyDictionary()
)


def compute_global_inflight_cap(
    model_name: Optional[str],
    global_config: Optional[Dict] = None,
    rpm: Optional[int] = None,
) -> int:
    """Derive the shared per-model global in-flight scene cap from config and model RPM."""
    cfg = global_config or {}
    model_key = model_name or "default"

    if rpm is None:
        rate_limits_cfg = cfg.get("rate_limits")
        if isinstance(rate_limits_cfg, dict):
            model_cfg = rate_limits_cfg.get(model_key) or rate_limits_cfg.get("default")
            if isinstance(model_cfg, dict) and model_cfg.get("rpm"):
                rpm = int(model_cfg["rpm"])
    if rpm is None:
        try:
            from utils.rate_limiter import per_model_rate_limiter
            rpm = int(per_model_rate_limiter.get_limiter(model_key).requests_per_minute)
        except Exception:
            rpm = 15

    effective_rpm = max(1, int(rpm))
    concurrency_cap = max(1, int(cfg.get("concurrency_max") or concurrency_manager.c_max or 6))
    rpm_cap = max(1, effective_rpm // 2)
    cap = max(1, min(concurrency_cap, rpm_cap))

    explicit_cap = cfg.get("max_inflight_requests")
    if explicit_cap is not None:
        try:
            explicit_val = int(explicit_cap)
            if explicit_val > 0:
                cap = max(1, min(cap, explicit_val))
        except (TypeError, ValueError):
            pass

    return cap


def get_model_inflight_semaphore(
    model_name: Optional[str],
    global_config: Optional[Dict] = None,
    rpm: Optional[int] = None,
) -> asyncio.Semaphore:
    """Return the shared per-model in-flight asyncio.Semaphore for the current event loop."""
    loop = asyncio.get_running_loop()
    model_key = model_name or "default"
    cap = compute_global_inflight_cap(model_key, global_config=global_config, rpm=rpm)

    with _inflight_semaphores_lock:
        per_model = _inflight_semaphores_by_loop.get(loop)
        if per_model is None:
            per_model = {}
            _inflight_semaphores_by_loop[loop] = per_model
        entry = per_model.get(model_key)
        if entry is None or entry[0] != cap:
            sem = asyncio.Semaphore(cap)
            per_model[model_key] = (cap, sem)
            return sem
        return entry[1]


def build_scene_semaphore(
    model_name: Optional[str],
    global_config: Optional[Dict] = None,
    rpm: Optional[int] = None,
) -> CombinedSemaphore:
    """Build a composite semaphore enforcing per-episode ``concurrent_scenes`` and global per-model cap."""
    cfg = global_config or {}
    concurrent_scenes = max(1, int(cfg.get("concurrent_scenes") or 3))
    local_sem = asyncio.Semaphore(concurrent_scenes)
    global_sem = get_model_inflight_semaphore(model_name, global_config=cfg, rpm=rpm)
    return CombinedSemaphore(local_sem, global_sem)
