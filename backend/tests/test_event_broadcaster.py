"""Unit and benchmark regression tests for EventBroadcaster and websocket_endpoint."""

import asyncio
import statistics
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import pytest
from fastapi.testclient import TestClient

import main
from utils.event_broadcaster import EventBroadcaster, broadcaster as global_broadcaster


class FakeWebSocket:
    """Minimal async WebSocket test double with configurable send/close behavior."""

    def __init__(
        self,
        *,
        send_delay: float = 0.0,
        hang_send: bool = False,
        fail_send: Optional[Exception] = None,
        hang_close: bool = False,
        gate: Optional[asyncio.Event] = None,
        on_send_start: Optional[asyncio.Event] = None,
    ):
        self.send_delay = send_delay
        self.hang_send = hang_send
        self.fail_send = fail_send
        self.hang_close = hang_close
        self.gate = gate
        self.on_send_start = on_send_start
        self.accepted = False
        self.closed = False
        self.close_calls = 0
        self.close_codes: List[Optional[int]] = []
        self.received: List[Dict[str, Any]] = []
        self.received_with_times: List[Tuple[Dict[str, Any], float]] = []

    async def accept(self) -> None:
        self.accepted = True

    async def send_json(self, data: Dict[str, Any]) -> None:
        if self.on_send_start is not None:
            self.on_send_start.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.hang_send:
            await asyncio.Event().wait()
        if self.send_delay > 0:
            await asyncio.sleep(self.send_delay)
        if self.fail_send is not None:
            raise self.fail_send
        now = time.perf_counter()
        self.received.append(data)
        self.received_with_times.append((data, now))

    async def close(self, code: Optional[int] = None) -> None:
        self.close_calls += 1
        self.close_codes.append(code)
        if self.hang_close:
            await asyncio.Event().wait()
        self.closed = True


class FakeEndpointWebSocket:
    """Fake WebSocket for directly exercising main.websocket_endpoint."""

    def __init__(self, *, receive_texts: Optional[List[str]] = None, hang_receive: bool = False, hang_send_text: bool = False):
        self.headers: Dict[str, str] = {}
        self.url = "ws://localhost:2945/api/ws"
        self.client = type("Client", (), {"host": "127.0.0.1"})()
        self.query_params: Dict[str, str] = {}
        self._receive_texts = list(receive_texts or [])
        self._hang_receive = hang_receive
        self._hang_send_text = hang_send_text
        self.accepted = False
        self.closed = False
        self.close_codes: List[Optional[int]] = []
        self.sent_texts: List[str] = []

    async def accept(self) -> None:
        self.accepted = True

    async def receive_text(self) -> str:
        if self._receive_texts:
            return self._receive_texts.pop(0)
        if self._hang_receive:
            await asyncio.Event().wait()
        raise main.WebSocketDisconnect(code=1000)

    async def send_text(self, data: str) -> None:
        if self._hang_send_text:
            await asyncio.Event().wait()
        self.sent_texts.append(data)

    async def close(self, code: Optional[int] = None) -> None:
        self.closed = True
        self.close_codes.append(code)


async def _wait_until_drained(eb: EventBroadcaster, timeout: float = 2.0) -> None:
    """Wait until EventBroadcaster's active drain task and pending queue are idle."""
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        with eb._lock:
            task = eb._drain_task
            pending = len(eb._pending_broadcasts)
            scheduled = eb._drain_scheduled
        if task is not None and not task.done():
            await asyncio.wait_for(asyncio.shield(task), timeout=max(0.05, deadline - time.perf_counter()))
            continue
        if pending == 0 and not scheduled:
            return
        await asyncio.sleep(0.005)
    raise AssertionError("Timed out waiting for EventBroadcaster drain task to finish")


# ---------------------------------------------------------------------------
# Unit tests: broadcast_async concurrency, timeouts, and eviction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_broadcast_async_parallel_sends_not_blocked_by_stalled_client():
    eb = EventBroadcaster(send_timeout=0.5)
    stalled = FakeWebSocket(send_delay=0.25)
    healthy = [FakeWebSocket() for _ in range(4)]

    await eb.connect(stalled)
    for ws in healthy:
        await eb.connect(ws)

    sent_at = time.perf_counter()
    await eb.broadcast_async({"id": 1, "type": "ping_test"})

    for ws in healthy:
        assert len(ws.received_with_times) == 1
        _, recv_at = ws.received_with_times[0]
        # Healthy clients must receive the event concurrently, long before the 250ms stalled client finishes.
        assert (recv_at - sent_at) < 0.1

    assert len(stalled.received) == 1
    assert len(eb.active_connections) == 5


@pytest.mark.asyncio
@pytest.mark.timing
async def test_broadcast_async_evicts_timed_out_and_failing_clients_and_closes():
    eb = EventBroadcaster(send_timeout=0.06)
    hung = FakeWebSocket(hang_send=True)
    failing = FakeWebSocket(fail_send=RuntimeError("broken pipe"))
    hung_close = FakeWebSocket(hang_send=True, hang_close=True)
    healthy = FakeWebSocket()

    for ws in (hung, failing, hung_close, healthy):
        await eb.connect(ws)

    started = time.perf_counter()
    await eb.broadcast_async({"id": 1, "type": "evict_test"})
    elapsed = time.perf_counter() - started

    assert len(healthy.received) == 1
    assert eb.active_connections == [healthy]
    assert hung.close_calls == 1 and hung.closed
    assert failing.close_calls == 1 and failing.closed
    assert hung_close.close_calls == 1
    # Bounded send timeout + bounded close timeout (min(send_timeout, 0.5) == 0.06)
    assert elapsed < 0.5

    # Subsequent broadcasts only hit the surviving healthy client and return immediately.
    t0 = time.perf_counter()
    await eb.broadcast_async({"id": 2, "type": "after_evict"})
    assert (time.perf_counter() - t0) < 0.05
    assert len(healthy.received) == 2


# ---------------------------------------------------------------------------
# Unit tests: bounded task scheduling and queue overflow in broadcast_event
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_broadcast_event_bounds_tasks_from_async_caller():
    gate = asyncio.Event()
    first_started = asyncio.Event()
    eb = EventBroadcaster(max_history=100, send_timeout=1.0, max_pending_broadcasts=100)
    ws = FakeWebSocket(gate=gate, on_send_start=first_started)
    await eb.connect(ws)

    loop = asyncio.get_running_loop()
    created_tasks = []
    orig_create_task = loop.create_task

    def counting_create_task(coro, *args, **kwargs):
        task = orig_create_task(coro, *args, **kwargs)
        created_tasks.append(task)
        return task

    loop.create_task = counting_create_task
    try:
        eb.broadcast_event("burst", {"seq": 0})
        await asyncio.wait_for(first_started.wait(), timeout=1.0)
        tasks_before_burst = len(created_tasks)

        for i in range(1, 30):
            eb.broadcast_event("burst", {"seq": i})

        # Only a single drain task (and single in-flight _send_one task) should exist
        # for the entire burst, and queuing 29 more events must spawn 0 additional tasks.
        # (Python <=3.11's asyncio.wait_for also wraps awaited coroutines in Tasks,
        # whereas Python 3.12+ uses asyncio.timeout without extra Tasks.)
        drain_tasks = [
            t for t in created_tasks
            if t.get_coro().__qualname__.endswith("_drain_broadcasts")
        ]
        send_tasks = [
            t for t in created_tasks
            if t.get_coro().__qualname__.endswith("_send_one")
        ]
        assert len(drain_tasks) == 1
        assert len(send_tasks) == 1
        assert len(created_tasks) == tasks_before_burst
        assert eb._drain_task is drain_tasks[0]

        gate.set()
        await _wait_until_drained(eb)
    finally:
        loop.create_task = orig_create_task

    assert [m["seq"] for m in ws.received] == list(range(30))
    assert eb._drain_task is None


@pytest.mark.asyncio
async def test_broadcast_event_bounds_tasks_from_sync_background_thread():
    gate = asyncio.Event()
    first_started = asyncio.Event()
    eb = EventBroadcaster(max_history=100, send_timeout=1.0, max_pending_broadcasts=100)
    ws = FakeWebSocket(gate=gate, on_send_start=first_started)
    await eb.connect(ws)

    loop = asyncio.get_running_loop()
    eb.set_event_loop(loop)

    created_tasks = []
    orig_create_task = loop.create_task

    def counting_create_task(coro, *args, **kwargs):
        task = orig_create_task(coro, *args, **kwargs)
        created_tasks.append(task)
        return task

    loop.create_task = counting_create_task
    try:
        def producer() -> None:
            for i in range(25):
                eb.broadcast_event("thread_burst", {"seq": i})

        t = threading.Thread(target=producer)
        t.start()
        t.join(timeout=2.0)
        assert not t.is_alive()

        await asyncio.wait_for(first_started.wait(), timeout=1.0)
        drain_tasks = [
            t for t in created_tasks
            if t.get_coro().__qualname__.endswith("_drain_broadcasts")
        ]
        send_tasks = [
            t for t in created_tasks
            if t.get_coro().__qualname__.endswith("_send_one")
        ]
        assert len(drain_tasks) == 1
        assert len(send_tasks) == 1
        assert eb._drain_task is drain_tasks[0]

        gate.set()
        await _wait_until_drained(eb)
    finally:
        loop.create_task = orig_create_task

    assert [m["seq"] for m in ws.received] == list(range(25))
    assert eb._drain_task is None


@pytest.mark.asyncio
async def test_broadcast_event_drops_oldest_frame_when_queue_full_but_keeps_history():
    gate = asyncio.Event()
    first_started = asyncio.Event()
    eb = EventBroadcaster(max_history=50, send_timeout=1.0, max_pending_broadcasts=5)
    ws = FakeWebSocket(gate=gate, on_send_start=first_started)
    await eb.connect(ws)

    # Event 0 enters broadcast_async and pauses on gate.
    eb.broadcast_event("overflow", {"seq": 0})
    await asyncio.wait_for(first_started.wait(), timeout=1.0)

    # Burst events 1..15 into the bounded deque(maxlen=5): 1..10 are evicted, 11..15 remain.
    for i in range(1, 16):
        eb.broadcast_event("overflow", {"seq": i})

    gate.set()
    await _wait_until_drained(eb)

    assert [m["seq"] for m in ws.received] == [0, 11, 12, 13, 14, 15]
    # Polling history must remain completely intact for all 16 events.
    history = eb.get_events(since_id=0, limit=50)
    assert [e["seq"] for e in history] == list(range(16))


def test_broadcast_event_before_set_event_loop_and_after_loop_shutdown():
    eb = EventBroadcaster(max_history=20)

    # Before set_event_loop (and with no running loop)
    ev1 = eb.broadcast_event("early_event", {"k": 1})
    assert ev1["id"] == 1
    assert eb.latest_id == 1
    assert len(eb.get_events(since_id=0)) == 1

    # After loop shutdown
    closed_loop = asyncio.new_event_loop()
    eb.set_event_loop(closed_loop)
    closed_loop.close()

    ev2 = eb.broadcast_event("after_shutdown", {"k": 2})
    assert ev2["id"] == 2
    assert [e["type"] for e in eb.get_events(since_id=0)] == ["early_event", "after_shutdown"]


# ---------------------------------------------------------------------------
# Unit tests: websocket_endpoint receive idle timeout and pong timeout
# ---------------------------------------------------------------------------


def test_websocket_endpoint_idle_timeout_closes_and_disconnects(monkeypatch):
    monkeypatch.setattr(main, "_WS_IDLE_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(main, "_WS_PONG_TIMEOUT_SECONDS", 0.5)

    before_count = len(global_broadcaster.active_connections)
    client = TestClient(main.app)
    with client.websocket_connect("/api/ws") as ws:
        # Wait without sending any message/ping; server should close on idle timeout.
        with pytest.raises(Exception):
            ws.receive_text()

    assert len(global_broadcaster.active_connections) == before_count


def test_websocket_endpoint_ping_keeps_connection_alive(monkeypatch):
    monkeypatch.setattr(main, "_WS_IDLE_TIMEOUT_SECONDS", 0.25)
    monkeypatch.setattr(main, "_WS_PONG_TIMEOUT_SECONDS", 0.5)

    client = TestClient(main.app)
    with client.websocket_connect("/api/ws") as ws:
        for _ in range(3):
            time.sleep(0.06)
            ws.send_text("ping")
            assert ws.receive_text() == "pong"


@pytest.mark.asyncio
async def test_websocket_endpoint_pong_timeout_closes_and_disconnects(monkeypatch):
    monkeypatch.setattr(main, "_WS_IDLE_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(main, "_WS_PONG_TIMEOUT_SECONDS", 0.05)

    fake_ws = FakeEndpointWebSocket(receive_texts=["ping"], hang_receive=True, hang_send_text=True)
    before = list(global_broadcaster.active_connections)

    await main.websocket_endpoint(fake_ws)

    assert fake_ws.accepted is True
    assert fake_ws.closed is True
    assert fake_ws.close_codes == [1001]
    assert fake_ws not in global_broadcaster.active_connections
    assert global_broadcaster.active_connections == before


# ---------------------------------------------------------------------------
# Benchmark regression tests: 5 clients, 10 events (stalled & hung scenarios)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.timing
async def test_benchmark_five_clients_ten_events_stalled_client():
    """Five clients (1 stalled placed first + 4 healthy), 10 events.

    Serial untimed sends would add >= stalled_delay (200ms) to every healthy delivery.
    Parallel timed sends must deliver all 40 healthy messages with sub-50ms median latency.
    """
    stalled_delay = 0.20
    eb = EventBroadcaster(send_timeout=0.50)
    stalled = FakeWebSocket(send_delay=stalled_delay)
    healthy = [FakeWebSocket() for _ in range(4)]

    await eb.connect(stalled)
    for ws in healthy:
        await eb.connect(ws)

    latencies_ms: List[float] = []
    for i in range(10):
        sent_at = time.perf_counter()
        await eb.broadcast_async({"id": i + 1, "type": "bench_stalled", "seq": i})
        for ws in healthy:
            _, recv_at = ws.received_with_times[i]
            latencies_ms.append((recv_at - sent_at) * 1000.0)

    assert len(latencies_ms) == 40
    median_ms = statistics.median(latencies_ms)
    # Must be vastly below the 200ms stalled client delay (typically ~1ms).
    assert median_ms < 50.0, f"Expected parallel median latency < 50ms, got {median_ms:.2f}ms"


@pytest.mark.asyncio
@pytest.mark.timing
async def test_benchmark_five_clients_ten_events_hung_client():
    """Five clients (1 hung placed first + 4 healthy), 10 events.

    Serial untimed sends would block 40/40 healthy deliveries and leak 10 stuck tasks.
    Parallel timed sends with eviction + single drain task must deliver 40/40 healthy
    messages, evict and close the hung client, keep low median latency, and leak 0 tasks.
    """
    eb = EventBroadcaster(send_timeout=0.08, max_pending_broadcasts=64)
    hung = FakeWebSocket(hang_send=True)
    healthy = [FakeWebSocket() for _ in range(4)]

    await eb.connect(hung)
    for ws in healthy:
        await eb.connect(ws)

    sent_times: Dict[int, float] = {}
    for i in range(10):
        sent_times[i] = time.perf_counter()
        eb.broadcast_event("bench_hung", {"seq": i})
        # Space events slightly after the first eviction to measure steady-state delivery latency,
        # while still verifying bounded task count across the full 10-event run.
        if i == 0:
            await _wait_until_drained(eb)

    await _wait_until_drained(eb)

    # Hung client must have been evicted and closed on the first timed-out broadcast.
    assert hung not in eb.active_connections
    assert hung.close_calls == 1
    assert eb.active_connections == healthy

    # All 40 healthy deliveries must succeed with low median latency and 0 stuck tasks.
    latencies_ms: List[float] = []
    for ws in healthy:
        assert len(ws.received_with_times) == 10
        for msg, recv_at in ws.received_with_times:
            latencies_ms.append((recv_at - sent_times[msg["seq"]]) * 1000.0)

    assert len(latencies_ms) == 40
    median_ms = statistics.median(latencies_ms)
    assert median_ms < 30.0, f"Expected hung-client median latency < 30ms, got {median_ms:.2f}ms"
    assert eb._drain_task is None
    assert len(eb._pending_broadcasts) == 0


# ---------------------------------------------------------------------------
# queue_changed / autopilot_changed: one event per burst, with the scope of the burst (#608, #628)
# ---------------------------------------------------------------------------

def _reset_coalescing(monkeypatch, gap: float):
    """A clean burst window of ``gap`` seconds; returns the list the events are recorded in."""
    from utils import event_broadcaster as module

    for prefix in ("_queue", "_autopilot"):
        with getattr(module, f"{prefix}_lock"):
            timer = getattr(module, f"{prefix}_timer")
            if timer is not None:
                timer.cancel()
            setattr(module, f"{prefix}_timer", None)
            setattr(module, f"{prefix}_last", 0.0)
            setattr(module, f"{prefix}_global", False)
    module._queue_projects.clear()
    module._autopilot_items.clear()
    module._autopilot_dirty = False
    monkeypatch.setattr(module, "_QUEUE_EVENT_GAP", gap)
    monkeypatch.setattr(module, "_AUTOPILOT_EVENT_GAP", gap)
    events: List[Tuple[str, Dict[str, Any]]] = []
    monkeypatch.setattr(module, "broadcast_event", lambda kind, data=None: events.append((kind, dict(data or {}))))
    return module, events


def _wait_for(events: list, count: int, timeout: float = 3.0) -> None:
    deadline = time.time() + timeout
    while len(events) < count and time.time() < deadline:
        time.sleep(0.01)
    assert len(events) == count


def test_queue_changed_carries_the_project_of_a_single_change(monkeypatch):
    module, events = _reset_coalescing(monkeypatch, 0.2)
    module.queue_changed("enqueue", project_name=" Show A ")
    assert events == [("queue_updated", {"reason": "enqueue", "project_name": "Show A", "project_names": ["Show A"]})]


def test_queue_changed_collects_every_project_of_a_burst_once(monkeypatch):
    module, events = _reset_coalescing(monkeypatch, 0.2)
    module.queue_changed("first", project_name="Show Z")
    module.queue_changed("second", project_name="Show C")
    module.queue_changed("third", project_names=["Show B", "show c", ""])
    assert len(events) == 1
    _wait_for(events, 2)
    assert events[1] == ("queue_updated", {"reason": "third", "project_names": ["Show B", "Show C"]})

    # Nothing of that burst is left for the next one.
    time.sleep(0.25)
    module.queue_changed("later", project_name="Show D")
    assert events[2][1]["project_names"] == ["Show D"]


def test_one_change_without_a_project_makes_the_burst_global(monkeypatch):
    module, events = _reset_coalescing(monkeypatch, 0.2)
    module.queue_changed("cancel_all")
    assert events == [("queue_updated", {"reason": "cancel_all"})]
    module.queue_changed("update_status", project_name="Show A")
    module.queue_changed("clear")
    module.queue_changed("update_status", project_name="Show B")
    _wait_for(events, 2)
    assert events[1] == ("queue_updated", {"reason": "update_status"})
    # The wildcard does not stick.
    module.queue_changed("update_status", project_name="Show B")
    _wait_for(events, 3)
    assert events[2][1]["project_name"] == "Show B"


def test_autopilot_changed_sends_one_event_per_burst_with_the_item_when_there_is_one(monkeypatch):
    module, events = _reset_coalescing(monkeypatch, 0.2)
    module.autopilot_changed("waiting", "a")
    for state in ("checking", "extracting", "translating"):
        module.autopilot_changed(state, "a")
    _wait_for(events, 2)
    assert events == [("autopilot_updated", {"reason": "waiting", "item_id": "a"}),
                      ("autopilot_updated", {"reason": "translating", "item_id": "a"})]

    for i in range(20):
        module.autopilot_changed("checking", f"item-{i}")
    _wait_for(events, 3)
    assert events[2] == ("autopilot_updated", {"reason": "checking"})   # several items: about none in particular

    module.autopilot_changed("done", "a")
    module.autopilot_changed("pruned")
    _wait_for(events, 4)
    assert events[3] == ("autopilot_updated", {"reason": "pruned"})


def test_autopilot_changed_never_raises(monkeypatch):
    module, _ = _reset_coalescing(monkeypatch, 0.0)

    def boom(*_args, **_kwargs):
        raise RuntimeError("no broadcaster")

    monkeypatch.setattr(module, "broadcast_event", boom)
    module.autopilot_changed("done", "a")
