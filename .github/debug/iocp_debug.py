"""Temporary: says what a Windows event loop is waiting for when it does not close."""
import asyncio.windows_events as we, faulthandler, gc, os, sys, time, _overlapped, threading
P = we.IocpProactor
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
            except OSError as e: print("CANCEL FAILED", e, file=sys.__stderr__)
    t0 = time.monotonic()
    while self._cache:
        self._poll(1.0)
        if time.monotonic() - t0 > 8:
            o = sys.__stderr__
            print("\nSTUCK_CLOSE in", CUR["t"], "proactor", id(self), "iocp", self._iocp, "thread", threading.current_thread().name, file=o)
            for a, (fut, ov, obj, cb) in self._cache.items():
                print("  STUCK entry", hex(a), repr(fut)[:300], "pending", ov.pending, "err", getattr(ov, "error", None), "event", ov.event, "obj", repr(obj)[:200], "fileno", getattr(obj, "fileno", lambda: None)(), cb.__qualname__, "ISSUED", ISSUED.get(a), "now", time.monotonic(), file=o)
                try: print("  getresult", ov.getresult(), file=o)
                except BaseException as e: print("  getresult raised", repr(e), file=o)
            others = [x for x in gc.get_objects() if isinstance(x, P)]
            for x in others: print("  other proactor", id(x), x._iocp, len(x._cache), file=o)
            print("  threads", [t.name for t in threading.enumerate()], file=o)
            faulthandler.dump_traceback(file=o); o.flush()
            os._exit(77)
    self._results = []
    we._winapi.CloseHandle(self._iocp); self._iocp = None
P.close = close
def pytest_runtest_logstart(nodeid, location): CUR["t"] = nodeid
