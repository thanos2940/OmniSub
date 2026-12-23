import { memo, useEffect, useState } from 'react';
import { fmtCountdown } from './autopilotMeta';

const WaitingCountdown = memo(({ dueAt, variant = 'row' }) => {
    const [now, setNow] = useState(() => Date.now());

    useEffect(() => {
        if (!dueAt) return undefined;
        const t = setInterval(() => {
            if (!document.hidden) setNow(Date.now());
        }, 1000);
        return () => clearInterval(t);
    }, [dueAt]);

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
