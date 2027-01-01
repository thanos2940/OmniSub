// Reading GET /api/activity: what JobContext asks about a snapshot.

const isIgnoredKey = (key, path) => (
    (path === '' && key === 'ts')
    || (path === 'runner' && (key === 'throughput' || key === 'eta_minutes'))
);

// Deep equality that allocates nothing and stops at the first difference. Key order does not matter and a key set to
// undefined counts as missing. `path` is '' at the top, 'runner' in the runner, null anywhere deeper.
const sameValue = (a, b, path) => {
    if (Object.is(a, b)) return true;
    if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return false;
    if (Array.isArray(a) !== Array.isArray(b)) return false;
    if (Array.isArray(a)) {
        if (a.length !== b.length) return false;
        for (let i = 0; i < a.length; i += 1) {
            if (!sameValue(a[i], b[i], null)) return false;
        }
        return true;
    }
    for (const key in a) {
        if (isIgnoredKey(key, path)) continue;
        if (!sameValue(a[key], b[key], path === '' && key === 'runner' ? 'runner' : null)) return false;
    }
    for (const key in b) {
        if (b[key] !== undefined && a[key] === undefined && !isIgnoredKey(key, path)) return false;
    }
    return true;
};

// The server leaves the same volatile fields out of the ETag (backend/routers/activity.py).
export const snapshotsSemanticallyEqual = (a, b) => sameValue(a, b, '');

const INACTIVE_RUNNER_STATUSES = new Set(['idle', 'waiting', 'stopped', 'done', 'error']);

// Whether the agent runner has an episode in hand. `running` only says its threads are alive, which they also are
// while it waits for work or is paused. A status this page does not know counts as busy.
export const isRunnerBusy = (runner) => {
    if (!runner?.running) return false;
    if (Array.isArray(runner.lanes) && runner.lanes.some(lane => lane?.task)) return true;
    return !INACTIVE_RUNNER_STATUSES.has(runner.status);
};
