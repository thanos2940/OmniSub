import { useCallback, useEffect, useRef } from 'react';

// The one poller every periodic request in the UI goes through
// (docs/REVIEW_activity_runner_polling_2026-10-26.md, Step 3).
//
//   usePoll(fn, { intervalMs, hiddenIntervalMs, enabled, refreshOn, eventFilter, resetKey })
//
// - runs `fn({ signal })` at once and then every `intervalMs` (paused while the tab is hidden unless
//   `hiddenIntervalMs` is set; on visibility resume it runs at once only when periodic polling is
//   active, `refreshOn` is non-empty, or the initial fetch was deferred while hidden);
// - supports `intervalMs: null` to keep `omnisub:event` listeners active without periodic timer ticks;
// - never overlaps itself: a tick that lands while a call is in flight is skipped, a refresh asked for
//   while one is in flight runs once after it (coalesced);
// - backs off x2 per consecutive error, up to 60 s;
// - refreshes (throttled to one per second, trailing call kept) on every `omnisub:event` whose
//   `detail.type` is in `refreshOn` and (when provided) passes `eventFilter(detail, event)`;
// - aborts the in-flight request on unmount or `resetKey` change so a late answer is ignored.
//
// Returns { refresh }: refresh() resolves once a fresh call has completed.

const MAX_BACKOFF_MS = 60000;
const EVENT_THROTTLE_MS = 1000;

export function usePoll(fn, {
    intervalMs = 5000,
    hiddenIntervalMs = null,
    enabled = true,
    refreshOn = [],
    eventFilter = null,
    resetKey = undefined,
} = {}) {
    const fnRef = useRef(fn);
    fnRef.current = fn;
    const eventFilterRef = useRef(eventFilter);
    eventFilterRef.current = eventFilter;
    const refreshOnKey = refreshOn.join('|');

    // Everything the timer loop needs, outside React state so no re-render is caused by bookkeeping.
    const st = useRef({
        alive: false,
        gen: 0,
        hasRun: false,
        inFlight: null,      // promise of the call in flight, or null
        again: false,        // a refresh was asked for while a call was in flight
        againWait: null,
        againResolve: null,
        errors: 0,
        timer: null,
        controller: null,
        lastEvent: 0,
        eventTimer: null,
        intervalMs,
        hiddenIntervalMs,
    }).current;
    st.intervalMs = intervalMs;
    st.hiddenIntervalMs = hiddenIntervalMs;

    const runOnce = useCallback(async () => {
        if (!st.alive) return;
        const myGen = st.gen;
        st.hasRun = true;
        if (st.inFlight) {
            // Coalesce: one more call after the current one, shared by everyone who asked meanwhile.
            st.again = true;
            if (!st.againWait) st.againWait = new Promise(resolve => { st.againResolve = resolve; });
            return st.againWait;
        }
        if (st.timer) {
            clearTimeout(st.timer);
            st.timer = null;
        }
        const controller = typeof AbortController === 'function' ? new AbortController() : null;
        st.controller = controller;
        let ok = true;
        const call = (async () => {
            try {
                await fnRef.current({ signal: controller?.signal });
                if (st.gen === myGen) st.errors = 0;
            } catch {
                if (st.gen === myGen && !controller?.signal?.aborted) {
                    ok = false;
                    st.errors += 1;
                }
            }
        })();
        st.inFlight = call;
        await call;
        if (st.gen !== myGen) return;
        st.inFlight = null;
        st.controller = null;
        if (!st.alive) return;
        if (st.again) {
            st.again = false;
            const resolve = st.againResolve;
            st.againWait = null;
            st.againResolve = null;
            st.timer = setTimeout(async () => {
                await runOnce();
                resolve?.();
            }, 0);
            return;
        }
        const base = (typeof document !== 'undefined' && document.hidden) ? st.hiddenIntervalMs : st.intervalMs;
        if (base != null && base > 0) {
            const delay = ok ? base : Math.min(base * (2 ** st.errors), MAX_BACKOFF_MS);
            st.timer = setTimeout(runOnce, delay);
        }
    }, [st]);

    const refresh = useCallback(() => runOnce(), [runOnce]);

    useEffect(() => {
        if (!enabled) return undefined;
        st.gen += 1;
        st.alive = true;
        st.hasRun = false;
        st.errors = 0;
        st.again = false;
        st.againWait = null;
        st.againResolve = null;
        st.inFlight = null;
        st.controller = null;
        st.lastEvent = 0;

        const onVisible = () => {
            if (typeof document === 'undefined') return;
            if (document.hidden) {
                if (st.timer) {
                    clearTimeout(st.timer);
                    st.timer = null;
                }
                if (st.eventTimer) {
                    clearTimeout(st.eventTimer);
                    st.eventTimer = null;
                }
                if (!st.inFlight && st.hiddenIntervalMs != null && st.hiddenIntervalMs > 0) {
                    st.timer = setTimeout(runOnce, st.hiddenIntervalMs);
                }
            } else {
                const shouldResume = (st.intervalMs != null && st.intervalMs > 0) || Boolean(refreshOnKey) || !st.hasRun;
                if (shouldResume) runOnce();
            }
        };
        const onEvent = (e) => {
            const detail = e?.detail;
            const type = detail?.type;
            if (!type || !refreshOnKey.split('|').includes(type)) return;
            if (eventFilterRef.current && !eventFilterRef.current(detail, e)) return;
            if (typeof document !== 'undefined' && document.hidden && st.hiddenIntervalMs == null) return;
            const now = Date.now();
            const wait = EVENT_THROTTLE_MS - (now - st.lastEvent);
            if (wait <= 0) {
                st.lastEvent = now;
                runOnce();
            } else if (!st.eventTimer) {
                st.eventTimer = setTimeout(() => {
                    st.eventTimer = null;
                    st.lastEvent = Date.now();
                    runOnce();
                }, wait);
            }
        };

        document.addEventListener('visibilitychange', onVisible);
        if (refreshOnKey) window.addEventListener('omnisub:event', onEvent);
        if (typeof document === 'undefined' || !document.hidden || st.hiddenIntervalMs != null) {
            runOnce();
        }

        return () => {
            st.gen += 1;
            st.alive = false;
            document.removeEventListener('visibilitychange', onVisible);
            if (refreshOnKey) window.removeEventListener('omnisub:event', onEvent);
            if (st.timer) clearTimeout(st.timer);
            if (st.eventTimer) clearTimeout(st.eventTimer);
            st.timer = null;
            st.eventTimer = null;
            if (st.controller) st.controller.abort();
            st.controller = null;
            st.inFlight = null;
            const resolve = st.againResolve;
            st.again = false;
            st.againWait = null;
            st.againResolve = null;
            resolve?.();
        };
    }, [enabled, refreshOnKey, resetKey, runOnce, st]);

    // Reschedule or pause the armed timer immediately when intervalMs changes while mounted.
    const prevIntervalRef = useRef(intervalMs);
    useEffect(() => {
        const prev = prevIntervalRef.current;
        prevIntervalRef.current = intervalMs;
        if (!enabled || !st.alive || prev === intervalMs) return;
        if (typeof document !== 'undefined' && document.hidden) return;
        if (st.timer) {
            clearTimeout(st.timer);
            st.timer = null;
        }
        if (st.inFlight) return;
        if (intervalMs != null && intervalMs > 0) {
            const delay = st.errors > 0
                ? Math.min(intervalMs * (2 ** st.errors), MAX_BACKOFF_MS)
                : intervalMs;
            st.timer = setTimeout(runOnce, delay);
        }
    }, [intervalMs, enabled, runOnce, st]);

    return { refresh };
}

export default usePoll;
