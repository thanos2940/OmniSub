import { memo, useEffect, useState } from 'react';
import { fmtCountdown, parseTime } from './autopilotMeta';

// One clock for every countdown on the page: a single 1 s interval while something counts down and the tab is
// visible, none otherwise. Coming back to the tab ticks at once.
const TICK_MS = 1000;
const listeners = new Set();
let timer = null;

const emit = () => {
    const now = Date.now();
    for (const listener of [...listeners]) listener(now);
};

const stop = () => {
    if (timer) clearInterval(timer);
    timer = null;
};

const start = () => {
    if (timer || document.hidden || listeners.size === 0) return;
    timer = setInterval(() => { if (!document.hidden) emit(); }, TICK_MS);
};

const onVisibility = () => {
    stop();
    if (document.hidden) return;
    emit();
    start();
};

const subscribe = (listener) => {
    if (listeners.size === 0) document.addEventListener('visibilitychange', onVisibility);
    listeners.add(listener);
    start();
    return () => {
        listeners.delete(listener);
        if (listeners.size > 0) return;
        stop();
        document.removeEventListener('visibilitychange', onVisibility);
    };
};

const WaitingCountdown = memo(({ dueAt, variant = 'row' }) => {
    const [now, setNow] = useState(() => Date.now());
    const [shownDueAt, setShownDueAt] = useState(dueAt);
    if (shownDueAt !== dueAt) {   // rescheduled: count from this moment, not from the last tick
        setShownDueAt(dueAt);
        setNow(Date.now());
    }

    const dueMs = parseTime(dueAt);
    const pending = dueMs != null && dueMs > now;
    useEffect(() => (pending ? subscribe(setNow) : undefined), [pending]);

    const countdown = fmtCountdown(dueAt, now);
    if (!countdown) return null;

    if (variant === 'drawer') {
        return (
            <span className="text-amber-600 dark:text-amber-400"> (in {countdown})</span>
        );
    }

    return (
        <div className="mt-1 text-xs tabular-nums text-amber-600 dark:text-amber-400">
            {countdown === 'now' ? 'checks any moment' : `checks in ${countdown}`}
        </div>
    );
});

WaitingCountdown.displayName = 'WaitingCountdown';

export default WaitingCountdown;
