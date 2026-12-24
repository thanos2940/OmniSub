"""Temporary: says what a Windows event loop is waiting for when it does not close."""
import asyncio.windows_events as we, faulthandler, gc, os, sys, time, _overlapped, threading
P = we.IocpProactor
OUT = open(os.environ["IOCP_LOG"], "w", encoding="utf-8", buffering=1)
from collections import deque
PKT = deque(maxlen=400)
_gq = _overlapped.GetQueuedCompletionStatus
def gq(port, ms):
    r = _gq(port, ms)
    if r is not None: PKT.append((round(time.monotonic(), 4), threading.current_thread().name, port, r))
    return r
_overlapped.GetQueuedCompletionStatus = gq
CLOSED = deque(maxlen=60)
_ch = we._winapi.CloseHandle
def ch(h):
    CLOSED.append((round(time.monotonic(), 4), threading.current_thread().name, h, [f.name for f in __import__("traceback").extract_stack(limit=5)]))
    return _ch(h)
we._winapi.CloseHandle = ch
ISSUED = {}
CUR = {"t": ""}
_reg = P._register
def reg(self, ov, obj, callback):
    f = _reg(self, ov, obj, callback)
    ISSUED[ov.address] = (time.monotonic(), threading.current_thread().name, ov.pending, repr(obj)[:200], callback.__qualname__, CUR["t"], id(self), getattr(ov, "error", None), f.done())
    return f
P._register = reg
def close(self):
    if self._iocp is None: return
    for fut, ov, obj, cb in list(self._cache.values()):
        if not fut.cancelled() and not isinstance(fut, we._WaitCancelFuture):
            try: fut.cancel()
            except OSError as e: print("CANCEL FAILED", e, file=OUT)
    t0 = time.monotonic()
    while self._cache:
        self._poll(1.0)
        if time.monotonic() - t0 > 8:
            o = OUT
            print("\nSTUCK_CLOSE in", CUR["t"], "proactor", id(self), "iocp", self._iocp, "thread", threading.current_thread().name, file=o)
            for a, (fut, ov, obj, cb) in self._cache.items():
                print("  STUCK entry", hex(a), repr(fut)[:300], "pending", ov.pending, "err", getattr(ov, "error", None), "event", ov.event, "obj", repr(obj)[:200], "fileno", getattr(obj, "fileno", lambda: None)(), cb.__qualname__, "ISSUED", ISSUED.get(a), "now", time.monotonic(), file=o)
                try: print("  getresult", ov.getresult(), file=o)
                except BaseException as e: print("  getresult raised", repr(e), file=o)
            others = [x for x in gc.get_objects() if isinstance(x, P)]
            for x in others: print("  other proactor", id(x), x._iocp, len(x._cache), file=o)
            stuck = set(self._cache)
            for a in stuck: print("  packets for", hex(a), [p for p in PKT if p[3][3] == a], file=o)
            print("  last packets", *list(PKT)[-40:], sep="\n    ", file=o)
            print("  same-port", [p for p in PKT if p[2] == self._iocp][-20:], file=o)
            print("  closed handles", *list(CLOSED)[-30:], sep="\n    ", file=o)
            print("  threads", [t.name for t in threading.enumerate()], file=o)
            faulthandler.dump_traceback(file=o); o.flush()
            os._exit(77)
    self._results = []
    we._winapi.CloseHandle(self._iocp); self._iocp = None
P.close = close
def pytest_runtest_logstart(nodeid, location): CUR["t"] = nodeid
