"""Shared Gemini clients for requests made on the event loop, closed when the server stops.

A client dropped without being closed leaves its connections to the garbage collector, which closes them in whatever
thread it happens to run. On Windows, a send from another thread than the event loop's can lose its completion notice,
and the loop then waits for it forever when it closes: the server never exits. So clients are kept here, one per
API key and settings, and closed on the event loop at shutdown.
"""
import asyncio
import logging
import os
import threading
from typing import Any, Callable, Dict, Hashable, Tuple

logger = logging.getLogger("omnisub.gemini_clients")

# What google-genai reads from the environment when a client is created: another value needs another client.
_ENVIRONMENT = (
    "GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_ENTERPRISE",
    "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION",
)

_lock = threading.Lock()
_clients: Dict[Tuple[Hashable, ...], Any] = {}


def shared_client(create: Callable[[], Any], *settings: Hashable) -> Any:
    """The client for ``settings`` and the current API key; ``create`` makes it the first time."""
    key = (*settings, *(os.environ.get(name) for name in _ENVIRONMENT))
    with _lock:
        client = _clients.get(key)
        if client is None:
            client = _clients[key] = create()
        return client


async def close_client(client: Any, timeout: float = 5.0) -> None:
    """Close a client's async and sync connections on the running event loop. Never raises."""
    aio = getattr(client, "aio", None)
    aclose = getattr(aio, "aclose", None)
    if callable(aclose):
        try:
            await asyncio.wait_for(aclose(), timeout=timeout)
        except Exception as e:
            logger.debug(f"Closing a Gemini async client failed (non-critical): {type(e).__name__}: {e}")
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except Exception as e:
            logger.debug(f"Closing a Gemini sync client failed (non-critical): {type(e).__name__}: {e}")


def clear_shared_clients() -> None:
    """Drop all cached shared clients without closing them (for test isolation)."""
    with _lock:
        _clients.clear()


async def close_shared_clients(timeout: float = 5.0) -> None:
    """Close every shared client. Called at shutdown; a request made later gets a new client."""
    with _lock:
        clients = list(_clients.values())
        _clients.clear()
    await asyncio.gather(*(close_client(client, timeout) for client in clients))
