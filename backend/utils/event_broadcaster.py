"""
Event Broadcaster
=================
Thread-safe and asyncio-friendly WebSocket and polling event broadcast system
for Omnisub. Broadcasts real-time events (agent submissions, queue updates,
disk sync status, etc.) to all connected browser clients.
"""

import asyncio
from collections import deque
import inspect
import logging
import threading
import time
from typing import Any, Deque, Dict, Iterable, List, Optional, Set, Tuple
from fastapi import WebSocket

logger = logging.getLogger("omnisub.events")

DEFAULT_SEND_TIMEOUT = 2.0
DEFAULT_MAX_PENDING_BROADCASTS = 256


class EventBroadcaster:
    """Manages WebSocket clients, event buffering, and real-time broadcasts."""

    def __init__(
        self,
        max_history: int = 100,
        send_timeout: float = DEFAULT_SEND_TIMEOUT,
        max_pending_broadcasts: int = DEFAULT_MAX_PENDING_BROADCASTS,
    ):
        self.active_connections: List[WebSocket] = []
        self._history: List[Dict[str, Any]] = []
        self._max_history = max_history
        self._send_timeout = send_timeout
        self._max_pending_broadcasts = max(1, max_pending_broadcasts)
        self._lock = threading.Lock()
        self._counter = 0
        self._main_loop: Optional[asyncio.AbstractEventLoop] = None
        self._pending_broadcasts: Deque[Dict[str, Any]] = deque(maxlen=self._max_pending_broadcasts)
        self._drain_task: Optional[asyncio.Task] = None
        self._drain_scheduled: bool = False
        self._drain_loop: Optional[asyncio.AbstractEventLoop] = None

    def set_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Register the application's primary asyncio event loop."""
        self._main_loop = loop

    @property
    def latest_id(self) -> int:
        """Return the highest event ID assigned so far."""
        with self._lock:
            return self._counter

    async def connect(self, websocket: WebSocket) -> None:
        """Accept and register a new WebSocket connection."""
        await websocket.accept()
        try:
            self._main_loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        with self._lock:
            self.active_connections.append(websocket)
        logger.debug(f"WebSocket client connected. Active connections: {len(self.active_connections)}")

    def disconnect(self, websocket: WebSocket) -> None:
        """Remove a disconnected WebSocket client."""
        with self._lock:
            if websocket in self.active_connections:
                self.active_connections.remove(websocket)
        logger.debug(f"WebSocket client disconnected. Active connections: {len(self.active_connections)}")

    async def _close_best_effort(self, websocket: WebSocket) -> None:
        """Attempt to close an evicted WebSocket connection without blocking."""
        close_fn = getattr(websocket, "close", None)
        if not callable(close_fn):
            return
        try:
            res = close_fn()
            if inspect.isawaitable(res):
                await asyncio.wait_for(res, timeout=min(self._send_timeout, 0.5))
        except Exception:
            pass

    async def broadcast_async(self, message: Dict[str, Any]) -> None:
        """Broadcast a message to all active WebSocket connections concurrently with send timeouts."""
        with self._lock:
            connections = list(self.active_connections)

        if not connections:
            return

        async def _send_one(ws: WebSocket) -> None:
            await asyncio.wait_for(ws.send_json(message), timeout=self._send_timeout)

        results = await asyncio.gather(
            *(_send_one(ws) for ws in connections),
            return_exceptions=True,
        )

        dead_connections: List[WebSocket] = []
        for ws, result in zip(connections, results):
            if isinstance(result, BaseException):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, (asyncio.TimeoutError, TimeoutError)):
                    logger.debug(f"WebSocket send timed out after {self._send_timeout}s; evicting client")
                else:
                    logger.debug(f"Error sending to WebSocket client: {result}")
                dead_connections.append(ws)

        if dead_connections:
            with self._lock:
                for d in dead_connections:
                    if d in self.active_connections:
                        self.active_connections.remove(d)
            await asyncio.gather(
                *(self._close_best_effort(ws) for ws in dead_connections),
                return_exceptions=True,
            )

    def _ensure_drain_task(self, loop: asyncio.AbstractEventLoop) -> None:
        """Start the single active drain task on ``loop`` if pending broadcasts exist."""
        if loop.is_closed() or not loop.is_running():
            with self._lock:
                if self._drain_loop is loop:
                    self._drain_scheduled = False
                    self._drain_task = None
                    self._drain_loop = None
            return

        with self._lock:
            if (
                self._drain_task is not None
                and not self._drain_task.done()
                and self._drain_task.get_loop() is loop
            ):
                return
            if not self._pending_broadcasts:
                self._drain_scheduled = False
                self._drain_loop = None
                return
            self._drain_loop = loop
            self._drain_task = loop.create_task(self._drain_broadcasts())

    async def _drain_broadcasts(self) -> None:
        """Drain queued WebSocket broadcast payloads in FIFO order using a single task."""
        try:
            while True:
                with self._lock:
                    if not self._pending_broadcasts:
                        self._drain_task = None
                        self._drain_scheduled = False
                        self._drain_loop = None
                        return
                    message = self._pending_broadcasts.popleft()
                try:
                    await self.broadcast_async(message)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.debug(f"Error draining broadcast message: {e}")
        finally:
            current = asyncio.current_task()
            with self._lock:
                if self._drain_task is current:
                    self._drain_task = None
                    self._drain_scheduled = False
                    self._drain_loop = None

    def broadcast_event(self, event_type: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Broadcast an event to all WebSocket clients and buffer in history.
        Safe to call from async functions, background threads, or synchronous callers.
        """
        with self._lock:
            self._counter += 1
            event_id = self._counter
            payload = {
                "id": event_id,
                "type": event_type,
                "timestamp": time.time(),
                "data": data or {},
            }
            # Flatten top-level keys for easy access if needed
            if data:
                for k, v in data.items():
                    if k not in payload:
                        payload[k] = v

            self._history.append(payload)
            if len(self._history) > self._max_history:
                self._history.pop(0)

        # Resolve target running event loop (current loop or registered main loop)
        target_loop: Optional[asyncio.AbstractEventLoop] = None
        from_other_thread = False
        try:
            loop = asyncio.get_running_loop()
            if loop.is_running() and not loop.is_closed():
                target_loop = loop
        except RuntimeError:
            pass

        if target_loop is None and self._main_loop is not None:
            main_loop = self._main_loop
            if main_loop.is_running() and not main_loop.is_closed():
                target_loop = main_loop
                from_other_thread = True

        if target_loop is not None:
            should_schedule = False
            with self._lock:
                self._pending_broadcasts.append(payload)
                task_active = (
                    self._drain_task is not None
                    and not self._drain_task.done()
                    and self._drain_task.get_loop() is target_loop
                )
                scheduled_on_same_loop = (
                    self._drain_scheduled and self._drain_loop is target_loop
                )
                if not task_active and not scheduled_on_same_loop:
                    self._drain_scheduled = True
                    self._drain_loop = target_loop
                    should_schedule = True

            if should_schedule:
                try:
                    if from_other_thread:
                        target_loop.call_soon_threadsafe(self._ensure_drain_task, target_loop)
                    else:
                        self._ensure_drain_task(target_loop)
                except Exception as e:
                    with self._lock:
                        if self._drain_loop is target_loop and (
                            self._drain_task is None or self._drain_task.done()
                        ):
                            self._drain_scheduled = False
                            self._drain_loop = None
                    logger.debug(f"Failed to schedule broadcast on event loop: {e}")

        return payload

    def get_events(self, since_id: int = 0, limit: int = 50) -> List[Dict[str, Any]]:
        """Retrieve recent events newer than since_id for polling clients."""
        with self._lock:
            filtered = [e for e in self._history if e["id"] > since_id]
            return filtered[-limit:]

    def get_events_snapshot(self, since_id: int = 0, limit: int = 50) -> Tuple[List[Dict[str, Any]], int]:
        """Atomically retrieve recent events newer than since_id and the current latest_id."""
        with self._lock:
            filtered = [e for e in self._history if e["id"] > since_id]
            events = filtered[-limit:] if limit > 0 else []
            return events, self._counter


broadcaster = EventBroadcaster()


def broadcast_event(event_type: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Helper to broadcast an event globally."""
    return broadcaster.broadcast_event(event_type, data)


# ------------------------------------------------------------------ coalesced "the queue changed" event

_QUEUE_EVENT_GAP = 0.5   # seconds: queue changes come in bursts (a sync enqueues fifty rows); one event per burst
_queue_lock = threading.Lock()
_queue_last = 0.0
_queue_timer: Optional[threading.Timer] = None
_queue_reason = ""
_queue_projects: Dict[str, str] = {}   # projects of the burst: case-folded name -> name
_queue_global = False                  # a change of the burst named no project: the event is for every project


def queue_changed(
    reason: str,
    *,
    project_name: Optional[str] = None,
    project_names: Optional[Iterable[str]] = None,
    **data: Any,
) -> None:
    """Broadcast ``queue_updated`` for a change to the translation queue, at most once per
    ``_QUEUE_EVENT_GAP``; a change inside the gap is sent when the gap ends (never dropped).

    The event carries the projects of every change in the burst: ``project_names``, and ``project_name`` too when
    there is only one. A change without a project concerns the whole queue, and its burst is sent without either
    field, which every listener takes as its own."""
    global _queue_last, _queue_timer, _queue_reason, _queue_global

    def fire() -> None:
        global _queue_last, _queue_timer, _queue_global
        with _queue_lock:
            _queue_last = time.time()
            _queue_timer = None
            why = _queue_reason
            names = sorted(_queue_projects.values())
            everything = _queue_global
            _queue_projects.clear()
            _queue_global = False
        if not names and not everything:
            return  # another call sent this burst in the meantime
        scope: Dict[str, Any] = {}
        if not everything:
            scope["project_names"] = names
            if len(names) == 1:
                scope["project_name"] = names[0]
        try:
            broadcast_event("queue_updated", {"reason": why, **data, **scope})
        except Exception as exc:  # events are best effort
            logger.debug(f"queue_updated not sent: {exc}")

    affected = [str(name).strip() for name in (project_name, *(project_names or ())) if name]
    affected = [name for name in affected if name]
    with _queue_lock:
        _queue_reason = reason
        if affected:
            for name in affected:
                _queue_projects.setdefault(name.casefold(), name)
        else:
            _queue_global = True
        wait = _QUEUE_EVENT_GAP - (time.time() - _queue_last)
        if wait <= 0:
            pending = False
        else:
            if _queue_timer is None:
                _queue_timer = threading.Timer(wait, fire)
                _queue_timer.daemon = True
                _queue_timer.start()
            pending = True
    if not pending:
        fire()


# ------------------------------------------------------------------ coalesced "the autopilot changed" event

_AUTOPILOT_EVENT_GAP = 0.5   # seconds: one tick moves several items, and each item through several states
_autopilot_lock = threading.Lock()
_autopilot_last = 0.0
_autopilot_timer: Optional[threading.Timer] = None
_autopilot_reason = ""
_autopilot_items: Set[str] = set()   # items of the burst
_autopilot_global = False            # a change of the burst named no item
_autopilot_dirty = False


def autopilot_changed(reason: str, item_id: Optional[str] = None) -> None:
    """Broadcast ``autopilot_updated`` for a change to the autopilot's items or loops, at most once per
    ``_AUTOPILOT_EVENT_GAP`` (the rules of ``queue_changed``). Best effort: it never raises.

    ``item_id`` is sent only when the whole burst was about that one item; an event without it may be about any."""
    global _autopilot_timer, _autopilot_reason, _autopilot_global, _autopilot_dirty

    def fire() -> None:
        global _autopilot_last, _autopilot_timer, _autopilot_global, _autopilot_dirty
        with _autopilot_lock:
            _autopilot_last = time.time()
            _autopilot_timer = None
            dirty, _autopilot_dirty = _autopilot_dirty, False
            data: Dict[str, Any] = {"reason": _autopilot_reason}
            if len(_autopilot_items) == 1 and not _autopilot_global:
                data["item_id"] = next(iter(_autopilot_items))
            _autopilot_items.clear()
            _autopilot_global = False
        if dirty:
            broadcast_event("autopilot_updated", data)

    def fire_quietly() -> None:
        try:
            fire()
        except Exception as exc:
            logger.debug(f"autopilot_updated not sent: {exc}")

    try:
        with _autopilot_lock:
            _autopilot_reason = reason
            _autopilot_dirty = True
            if item_id:
                _autopilot_items.add(str(item_id))
            else:
                _autopilot_global = True
            wait = _AUTOPILOT_EVENT_GAP - (time.time() - _autopilot_last)
            if wait > 0:
                if _autopilot_timer is None:
                    timer = threading.Timer(wait, fire_quietly)
                    timer.daemon = True
                    timer.start()
                    _autopilot_timer = timer
                return
    except Exception as exc:
        logger.debug(f"autopilot_updated not scheduled: {exc}")
        return
    fire_quietly()
