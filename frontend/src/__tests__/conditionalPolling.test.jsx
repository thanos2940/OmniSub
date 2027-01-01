import { render, renderHook, act, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getActivity: vi.fn(),
        getJob: vi.fn(),
        cancelJob: vi.fn(() => Promise.resolve({ data: {} })),
        getEvents: vi.fn(() => Promise.resolve({ data: { events: [], latest_id: 0 } })),
        getQueue: vi.fn(),
        getAgentRunner: vi.fn(),
        getGlobalReviewCount: vi.fn(),
        getUpdateStatus: vi.fn(() => Promise.resolve({ status: 200, data: { update_available: false } })),
        getAuthStatus: vi.fn(() => Promise.resolve({ status: 200, data: { auth_enabled: false } })),
    },
}));

vi.mock('../components/activity/ActivityIndicator', () => ({
    default: () => null,
}));

import { api } from '../api';
import { JobProvider, useJobs } from '../context/JobContext';
import { useQueueData } from '../components/queue/useQueueData';
import useRunnerStatus from '../components/activity/useRunnerStatus';
import { useJobLogs } from '../components/activity/useLiveWork';
import TopBar from '../components/TopBar';

const tick = async (ms) => {
    await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
    });
};

const emptySnapshot = (over = {}) => ({
    ts: 1,
    jobs: [],
    queue: [],
    runner: { status: 'idle', running: false, paused: false, message: '', lanes: [], config: {} },
    worker: { paused: false, pending: 0, running: 0 },
    summary: { pending: 0, running: 0, completed: 0, failed: 0 },
    translation_engine: 'agent',
    ...over,
});

describe('conditional polling hooks (ETag + HTTP 304)', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        vi.stubGlobal('WebSocket', undefined);
        localStorage.clear();
        api.getActivity.mockReset();
        api.getEvents.mockReset();
        api.getEvents.mockResolvedValue({ data: { events: [], latest_id: 0 } });
        api.getQueue.mockReset();
        api.getAgentRunner.mockReset();
        api.getGlobalReviewCount.mockReset();
        api.getUpdateStatus.mockReset();
        api.getUpdateStatus.mockResolvedValue({ status: 200, data: { update_available: false } });
    });

    afterEach(() => {
        vi.unstubAllGlobals();
        vi.useRealTimers();
    });

    it('JobContext stores ETag, forwards it on next poll, and skips setState on 304', async () => {
        const snap1 = emptySnapshot({ ts: 100 });
        api.getActivity
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"act-1"' }, data: snap1 })
            .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"act-1"' }, data: '' })
            // A real change (not just ts, which JobContext's snapshot fingerprint ignores, as the server's ETag does).
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"act-2"' },
                data: emptySnapshot({ ts: 200, summary: { pending: 0, running: 0, completed: 1, failed: 0 } }),
            });

        let renderCount = 0;
        const wrapper = ({ children }) => <JobProvider>{children}</JobProvider>;
        const { result } = renderHook(() => {
            renderCount += 1;
            return useJobs();
        }, { wrapper });

        await tick(0);
        expect(api.getActivity).toHaveBeenCalledTimes(1);
        expect(api.getActivity.mock.calls[0][1]).toBeNull();
        expect(result.current.snapshot).toBe(snap1);

        const rendersBefore304 = renderCount;
        await tick(5000);
        expect(api.getActivity).toHaveBeenCalledTimes(2);
        expect(api.getActivity.mock.calls[1][1]).toBe('W/"act-1"');
        // 304 must not trigger setState or replace snapshot reference
        expect(renderCount).toBe(rendersBefore304);
        expect(result.current.snapshot).toBe(snap1);

        await tick(5000);
        expect(api.getActivity).toHaveBeenCalledTimes(3);
        expect(api.getActivity.mock.calls[2][1]).toBe('W/"act-1"');
        expect(result.current.snapshot.ts).toBe(200);
        expect(result.current.snapshot.summary.completed).toBe(1);
    });

    it('JobContext skips setSnapshot when only runner.throughput or runner.eta_minutes drifts', async () => {
        const snap1 = emptySnapshot({
            ts: 100,
            runner: {
                status: 'running',
                running: true,
                paused: false,
                message: 'Translating',
                lanes: [{ lane: 0, progress: 20 }],
                config: {},
                pending: 3,
                throughput: { lines_per_min: 48.0, episodes_per_hour: 5.5, active_minutes: 1.001 },
                eta_minutes: 14.2,
            },
        });
        const snapDrift = emptySnapshot({
            ts: 105,
            runner: {
                ...snap1.runner,
                throughput: { lines_per_min: 47.4, episodes_per_hour: 5.41, active_minutes: 1.084 },
                eta_minutes: 14.6,
            },
        });
        const snapRealChange = emptySnapshot({
            ts: 110,
            runner: {
                ...snapDrift.runner,
                lanes: [{ lane: 0, progress: 40 }],
            },
        });
        const snapNullRunner = emptySnapshot({ ts: 115, runner: null });

        api.getActivity
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"act-busy-1"' }, data: snap1 })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"act-busy-1"' }, data: snapDrift })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"act-busy-2"' }, data: snapRealChange })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"act-busy-3"' }, data: snapNullRunner });

        let renderCount = 0;
        const wrapper = ({ children }) => <JobProvider>{children}</JobProvider>;
        const { result } = renderHook(() => {
            renderCount += 1;
            return useJobs();
        }, { wrapper });

        await tick(0);
        expect(result.current.snapshot).toBe(snap1);

        // Only ts, runner.throughput, and runner.eta_minutes changed -> skip setSnapshot and re-render.
        const rendersBeforeDrift = renderCount;
        await tick(5000);
        expect(api.getActivity).toHaveBeenCalledTimes(2);
        expect(renderCount).toBe(rendersBeforeDrift);
        expect(result.current.snapshot).toBe(snap1);

        // Real lane progress change -> updates snapshot and delivers fresh throughput/ETA.
        await tick(5000);
        expect(api.getActivity).toHaveBeenCalledTimes(3);
        expect(result.current.snapshot).toBe(snapRealChange);
        expect(result.current.snapshot.runner.throughput.active_minutes).toBe(1.084);
        expect(result.current.snapshot.runner.eta_minutes).toBe(14.6);

        // Null runner is handled without throwing.
        await tick(5000);
        expect(api.getActivity).toHaveBeenCalledTimes(4);
        expect(result.current.snapshot).toBe(snapNullRunner);
    });

    it('useQueueData stores ETag, forwards it on next poll, and skips setState on 304', async () => {
        const payload1 = { items: [{ id: 'q1' }], summary: { pending: 1 }, rate_limits: {}, paused: false };
        const payload2 = { items: [{ id: 'q1' }, { id: 'q2' }], summary: { pending: 2 }, rate_limits: {}, paused: false };
        api.getQueue
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"q-1"' }, data: payload1 })
            .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"q-1"' }, data: '' })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"q-2"' }, data: payload2 });

        let renderCount = 0;
        const { result } = renderHook(() => {
            renderCount += 1;
            return useQueueData({ toast: null, activeJobs: {} });
        });

        await tick(0);
        expect(api.getQueue).toHaveBeenCalledTimes(1);
        expect(api.getQueue.mock.calls[0][3]).toBeNull();
        expect(result.current.queueData).toEqual(payload1);
        const queueDataAfterFirst = result.current.queueData;
        const firstQ1Ref = result.current.queueData.items[0];
        expect(result.current.loading).toBe(false);

        const rendersBefore304 = renderCount;
        await tick(10000);
        expect(api.getQueue).toHaveBeenCalledTimes(2);
        expect(api.getQueue.mock.calls[1][3]).toBe('W/"q-1"');
        expect(renderCount).toBe(rendersBefore304);
        expect(result.current.queueData).toBe(queueDataAfterFirst);

        await tick(10000);
        expect(api.getQueue).toHaveBeenCalledTimes(3);
        expect(api.getQueue.mock.calls[2][3]).toBe('W/"q-1"');
        expect(result.current.queueData).toEqual(payload2);
        expect(result.current.queueData.items[0]).toBe(firstQ1Ref);
    });

    it('useRunnerStatus forwards ETag, skips setState on 304, and clears ETag on quota or server restart', async () => {
        api.getActivity.mockResolvedValue({ status: 200, headers: { etag: 'W/"act-r"' }, data: emptySnapshot() });

        const info1 = { status: 'running', running: true, log: [{ seq: 1, text: 'a' }], log_seq: 1 };
        const infoQuota = { status: 'running', running: true, log: [], log_seq: 5, quota: [{ name: 'pro' }] };
        const infoRestart = { status: 'running', running: true, log: [], log_seq: 0 };
        const infoAfterRestart = { status: 'running', running: true, log: [{ seq: 1, text: 'fresh' }], log_seq: 1 };

        api.getAgentRunner
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"run-1"' }, data: info1 })
            .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"run-1"' }, data: '' })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"run-q"' }, data: infoQuota })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"run-restart"' }, data: infoRestart })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"run-fresh"' }, data: infoAfterRestart });

        let renderCount = 0;
        const wrapper = ({ children }) => <JobProvider>{children}</JobProvider>;
        const { result } = renderHook(() => {
            renderCount += 1;
            return useRunnerStatus({ intervalMs: 3000, withLog: true, showLog: true });
        }, { wrapper });

        await tick(0);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(1);
        expect(api.getAgentRunner.mock.calls[0][3]).toBeNull();
        expect(result.current.info).toBe(info1);
        expect(result.current.log).toEqual([{ seq: 1, text: 'a' }]);

        // Next poll sends ETag and receives 304 -> no re-render
        const rendersBefore304 = renderCount;
        await tick(3000);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(2);
        expect(api.getAgentRunner.mock.calls[1][3]).toBe('W/"run-1"');
        expect(renderCount).toBe(rendersBefore304);
        expect(result.current.info).toBe(info1);

        // Forced quota refresh clears ETag (passes null)
        await act(async () => {
            await result.current.refresh(true);
        });
        expect(api.getAgentRunner).toHaveBeenCalledTimes(3);
        expect(api.getAgentRunner.mock.calls[2][1]).toBe(true);
        expect(api.getAgentRunner.mock.calls[2][3]).toBeNull();
        expect(result.current.info).toBe(infoQuota);

        // Server restart (log_seq=0 < since=5) resets seq=0 and clears ETag
        await tick(3000);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(4);
        expect(api.getAgentRunner.mock.calls[3][3]).toBe('W/"run-q"');
        expect(result.current.log).toEqual([]);

        // Next poll after restart sends since=0 and etag=null
        await tick(3000);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(5);
        expect(api.getAgentRunner.mock.calls[4][0]).toBe(0);
        expect(api.getAgentRunner.mock.calls[4][3]).toBeNull();
        expect(result.current.log).toEqual([{ seq: 1, text: 'fresh' }]);
    });

    it('useRunnerStatus polls nothing and skips info log events while the log is closed, and catches up when it opens', async () => {
        const runner = { status: 'running', running: true, paused: false, message: '', lanes: [], config: {} };
        let snap = emptySnapshot({ runner });
        api.getActivity.mockImplementation(async () => ({ status: 200, headers: {}, data: snap }));
        let lines = [{ seq: 1, level: 'info', text: 'started' }];
        api.getAgentRunner.mockImplementation(async (since) => ({
            status: 200,
            headers: { etag: `W/"${lines.length}"` },
            data: { ...runner, session: { episodes: 7 }, log: lines.filter(l => l.seq > since), log_seq: lines.length },
        }));
        const logEvent = (level) => {
            lines = [...lines, { seq: lines.length + 1, level, text: level }];
            act(() => { window.dispatchEvent(new CustomEvent('omnisub:event', { detail: { type: 'agent_runner_log', level } })); });
        };
        const wrapper = ({ children }) => <JobProvider>{children}</JobProvider>;
        const { result, rerender } = renderHook(
            ({ showLog }) => useRunnerStatus({ withLog: true, showLog }),
            { wrapper, initialProps: { showLog: false } },
        );
        await tick(0);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(1);

        for (let i = 0; i < 12; i += 1) {
            logEvent('info');
            await tick(5000);
        }
        expect(api.getAgentRunner).toHaveBeenCalledTimes(1);

        // The activity snapshot keeps the runner current meanwhile; what only the runner's own answer has stays.
        snap = emptySnapshot({ runner: { ...runner, lanes: [{ lane: 1, task: 't1' }] } });
        await tick(5000);
        expect(result.current.info.lanes).toEqual([{ lane: 1, task: 't1' }]);
        expect(result.current.info.session).toEqual({ episodes: 7 });
        expect(api.getAgentRunner).toHaveBeenCalledTimes(1);

        // An error, a recovery and a quota pause (warn) change what the closed panel shows.
        for (const [i, level] of ['error', 'ok', 'warn'].entries()) {
            logEvent(level);
            await tick(1100);
            expect(api.getAgentRunner).toHaveBeenCalledTimes(2 + i);
            expect(result.current.log.at(-1).level).toBe(level);
        }

        logEvent('info');
        await tick(1100);
        api.getAgentRunner.mockClear();
        rerender({ showLog: true });
        await tick(0);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(1);
        expect(api.getAgentRunner.mock.calls[0][0]).toBe(lines.length - 1);
        expect(result.current.log).toHaveLength(lines.length);
        await tick(9000);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(4);
    });

    it('TopBar stores ETag for review count, forwards it, and skips state update on 304', async () => {
        api.getGlobalReviewCount
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"count-3"' }, data: { count: 3 } })
            .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"count-3"' }, data: '' })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"count-7"' }, data: { count: 7 } });

        render(
            <MemoryRouter>
                <TopBar />
            </MemoryRouter>
        );

        await tick(0);
        expect(api.getGlobalReviewCount).toHaveBeenCalledTimes(1);
        expect(api.getGlobalReviewCount.mock.calls[0][1]).toBeNull();
        expect(screen.getAllByText('3').length).toBeGreaterThan(0);

        // Next poll at 60s sends W/"count-3", receives 304 -> badge stays 3 (not reset to 0!)
        await tick(60000);
        expect(api.getGlobalReviewCount).toHaveBeenCalledTimes(2);
        expect(api.getGlobalReviewCount.mock.calls[1][1]).toBe('W/"count-3"');
        expect(screen.getAllByText('3').length).toBeGreaterThan(0);

        // Next poll returns 200 with count 7 -> badge updates to 7
        await tick(60000);
        expect(api.getGlobalReviewCount).toHaveBeenCalledTimes(3);
        expect(api.getGlobalReviewCount.mock.calls[2][1]).toBe('W/"count-3"');
        expect(screen.getAllByText('7').length).toBeGreaterThan(0);
    });

    it('TopBar stores ETag for update status, forwards it, and skips state update on 304', async () => {
        api.getGlobalReviewCount.mockResolvedValue({ status: 200, data: { count: 0 } });
        api.getUpdateStatus
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"upd-1"' }, data: { update_available: true } })
            .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"upd-1"' }, data: '' })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"upd-2"' }, data: { update_available: false } });

        render(
            <MemoryRouter>
                <TopBar />
            </MemoryRouter>
        );

        await tick(0);
        expect(api.getUpdateStatus).toHaveBeenCalledTimes(1);
        expect(api.getUpdateStatus.mock.calls[0][1]).toBeNull();
        expect(screen.getAllByLabelText('An update is available').length).toBeGreaterThan(0);

        // Next poll at 15 min sends W/"upd-1", receives 304 -> indicator stays visible (not cleared!)
        await tick(15 * 60 * 1000);
        expect(api.getUpdateStatus).toHaveBeenCalledTimes(2);
        expect(api.getUpdateStatus.mock.calls[1][1]).toBe('W/"upd-1"');
        expect(screen.getAllByLabelText('An update is available').length).toBeGreaterThan(0);

        // Next poll returns 200 with update_available: false -> indicator clears
        await tick(15 * 60 * 1000);
        expect(api.getUpdateStatus).toHaveBeenCalledTimes(3);
        expect(api.getUpdateStatus.mock.calls[2][1]).toBe('W/"upd-1"');
        expect(screen.queryByLabelText('An update is available')).not.toBeInTheDocument();
    });

    it('JobContext event fallback forwards ETag, skips replay on 304, and clears ETag on cursor advance or error', async () => {
        api.getActivity.mockResolvedValue({ status: 200, headers: { etag: 'W/"act-e"' }, data: emptySnapshot() });
        api.getEvents
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"events-0-50-0"' }, data: { events: [], latest_id: 0 } })
            .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"events-0-50-0"' }, data: '' })
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"events-0-50-5"' },
                data: { events: [{ id: 5, type: 'queue_updated', data: { reason: 'enqueued' } }], latest_id: 5 },
            })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"events-5-50-5"' }, data: { events: [], latest_id: 5 } })
            .mockRejectedValueOnce(Object.assign(new Error('503'), { response: { status: 503 } }))
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"events-5-50-5"' }, data: { events: [], latest_id: 5 } });

        const received = [];
        const onEvent = (e) => received.push(e.detail);
        window.addEventListener('omnisub:event', onEvent);

        try {
            const wrapper = ({ children }) => <JobProvider>{children}</JobProvider>;
            renderHook(() => useJobs(), { wrapper });

            // 1. First poll at 6s (since=0, etag=null) -> stores ETag
            await tick(6000);
            expect(api.getEvents).toHaveBeenCalledTimes(1);
            expect(api.getEvents.mock.calls[0][0]).toBe(0);
            expect(api.getEvents.mock.calls[0][1]).toBeInstanceOf(AbortSignal);
            expect(api.getEvents.mock.calls[0][2]).toBeNull();
            expect(received).toHaveLength(0);

            // 2. Second poll at 12s sends ETag -> 304 skips replay
            await tick(6000);
            expect(api.getEvents).toHaveBeenCalledTimes(2);
            expect(api.getEvents.mock.calls[1][0]).toBe(0);
            expect(api.getEvents.mock.calls[1][2]).toBe('W/"events-0-50-0"');
            expect(received).toHaveLength(0);

            // 3. Third poll at 18s sends ETag -> 200 with event id 5 replays once and clears ETag
            await tick(6000);
            expect(api.getEvents).toHaveBeenCalledTimes(3);
            expect(api.getEvents.mock.calls[2][0]).toBe(0);
            expect(api.getEvents.mock.calls[2][2]).toBe('W/"events-0-50-0"');
            expect(received).toHaveLength(1);
            expect(received[0]).toMatchObject({ id: 5, type: 'queue_updated' });

            // 4. Fourth poll at 24s uses new cursor since=5 and cleared etag=null
            await tick(6000);
            expect(api.getEvents).toHaveBeenCalledTimes(4);
            expect(api.getEvents.mock.calls[3][0]).toBe(5);
            expect(api.getEvents.mock.calls[3][2]).toBeNull();

            // 5. Fifth poll at 30s forwards new ETag, fails with 503 -> clears ETag and backs off to 12s
            await tick(6000);
            expect(api.getEvents).toHaveBeenCalledTimes(5);
            expect(api.getEvents.mock.calls[4][0]).toBe(5);
            expect(api.getEvents.mock.calls[4][2]).toBe('W/"events-5-50-5"');

            // 6. Sixth poll after 12s backoff sends since=5 with cleared etag=null
            await tick(12000);
            expect(api.getEvents).toHaveBeenCalledTimes(6);
            expect(api.getEvents.mock.calls[5][0]).toBe(5);
            expect(api.getEvents.mock.calls[5][2]).toBeNull();
        } finally {
            window.removeEventListener('omnisub:event', onEvent);
        }
    });
});

describe('job logs opened again (#636)', () => {
    it('useJobLogs shows the full log it had when the server answers 304', async () => {
        vi.stubGlobal('WebSocket', undefined);
        api.getActivity.mockResolvedValue({ status: 200, headers: {}, data: emptySnapshot() });
        api.getJob.mockReset();
        api.getJob
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"j"' }, data: { logs: ['a', 'b', 'c'] } })
            .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"j"' }, data: '' });
        const { result } = renderHook(() => useJobLogs());
        const job = { id: 'j1', type: 'create_context', logs: ['c'] };
        for (let i = 0; i < 2; i += 1) {
            await act(async () => { await result.current.showLogs(job); });
            expect(result.current.logs.lines).toEqual(['a', 'b', 'c']);
            act(() => result.current.closeLogs());
            expect(result.current.logs).toBeNull();
        }
        expect(api.getJob.mock.calls).toEqual([['j1'], ['j1', undefined, 'W/"j"']]);
        vi.unstubAllGlobals();
    });
});
