"""Shared bounded ThreadPoolExecutor for slow SMB exports and SubtitleEdit runs.

Isolates potentially slow or hung NAS/SMB writes and SubtitleEdit subprocess calls
from FastAPI's default threadpool so concurrent API requests and WebSocket updates
remain responsive.
"""

import asyncio
import functools
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional, TypeVar

DEFAULT_EXPORT_MAX_WORKERS = 4

_lock = threading.Lock()
_export_executor: Optional[ThreadPoolExecutor] = None

T = TypeVar("T")


def get_export_executor(max_workers: int = DEFAULT_EXPORT_MAX_WORKERS) -> ThreadPoolExecutor:
    """Return the shared bounded executor for slow export / SubtitleEdit work."""
    global _export_executor
    with _lock:
        if _export_executor is None:
            workers = max(1, int(max_workers or DEFAULT_EXPORT_MAX_WORKERS))
            _export_executor = ThreadPoolExecutor(
                max_workers=workers,
                thread_name_prefix="omnisub-export",
            )
        return _export_executor


async def run_in_export_executor(func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a blocking callable on the dedicated bounded export ThreadPoolExecutor."""
    loop = asyncio.get_running_loop()
    call = functools.partial(func, *args, **kwargs) if (args or kwargs) else func
    return await loop.run_in_executor(get_export_executor(), call)


def shutdown_executors(wait: bool = False, cancel_futures: bool = True) -> None:
    """Shut down shared executors during application teardown."""
    global _export_executor
    with _lock:
        executor = _export_executor
        _export_executor = None
    if executor is not None:
        executor.shutdown(wait=wait, cancel_futures=cancel_futures)
