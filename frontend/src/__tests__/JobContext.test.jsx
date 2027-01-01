import { render, renderHook, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getActivity: vi.fn(),
        getJob: vi.fn(),
        cancelJob: vi.fn(() => Promise.resolve({ data: {} })),
        getEvents: vi.fn(() => Promise.resolve({ data: { events: [], latest_id: 0 } })),
        getWsTicket: vi.fn(() => Promise.resolve({ data: { ticket: 't1' } })),
    },
}));

import { api } from '../api';
import { JobProvider, useJobs, useJobActions, useJobSelector, useWsConnected, STARTED_KEY } from '../context/JobContext';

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

const job = (over = {}) => ({
    id: 'j1', type: 'create_context', project: 'Show', episode: null, status: 'running', progress: 40,
    message: 'working', stage: null, eta_seconds: null, logs: ['[12:00:00] hi'], started_at: 1, parent_id: null,
    link: '/project/Show', ...over,
});

const wrapper = ({ children }) => <JobProvider>{children}</JobProvider>;

// Each getActivity call answers with the next snapshot in the list (the last one repeats).
const serveSnapshots = (list) => {
    let i = 0;
    api.getActivity.mockImplementation(() => {
        const snap = list[Math.min(i, list.length - 1)];
        i += 1;
        return Promise.resolve({ data: snap });
    });
};

const tick = async (ms) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms); }); };

describe('JobContext', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        vi.stubGlobal('WebSocket', undefined); // no socket in jsdom; the events poll is mocked
        localStorage.clear();
        api.getJob.mockReset();
        api.getActivity.mockReset();
        api.getEvents.mockReset();
        api.getEvents.mockResolvedValue({ data: { events: [], latest_id: 0 } });
    });
    afterEach(() => {
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        vi.unstubAllGlobals();
        vi.useRealTimers();
    });

    it('drops a card once the snapshot stops listing it, after the grace period', async () => {
        serveSnapshots([
            emptySnapshot({ jobs: [job()], summary: { completed: 0 } }),
            emptySnapshot({ jobs: [], summary: { completed: 1 } }),
        ]);
        const { result } = renderHook(() => useJobs(), { wrapper });
        await tick(0);
        expect(result.current.activeJobs.j1).toMatchObject({ status: 'running', project_name: 'Show', metadata: { link: '/project/Show' } });

        await tick(5000); // next poll: gone from the snapshot -> grace with its final state
        expect(result.current.activeJobs.j1).toMatchObject({ status: 'completed', message: 'Finished' });
        expect(result.current.activeJobs.j1.finished_at).toBeTypeOf('number');

        await tick(10200);
        expect(result.current.activeJobs.j1).toBeUndefined();
    });

    it('shows a queue row as a bg_ card and marks an orphan', async () => {
        serveSnapshots([emptySnapshot({
            queue: [
                { id: 'q1', project: 'Show', episode: 'S01E01', kind: 'translation', status: 'running', engine: 'agent', progress: 12.5, units_done: 40, units_total: 320, lane: 1, message: '', link: '/project/Show/episode/S01E01' },
                { id: 'q2', project: 'Show', episode: 'S01E02', kind: 'translation', status: 'orphaned', engine: 'model', progress: 0, units_done: null, units_total: null, lane: null, message: '', link: null },
            ],
        })]);
        const { result } = renderHook(() => useJobs(), { wrapper });
        await tick(0);
        expect(result.current.activeJobs.bg_q1).toMatchObject({
            type: 'translate_episode', status: 'running', progress: 12.5, episode_name: 'S01E01',
            metadata: { source: 'agent', units_done: 40, units_total: 320, lane: 1 },
        });
        expect(result.current.activeJobs.bg_q1.message).toBe('40/320 lines');
        expect(result.current.activeJobs.bg_q2).toMatchObject({ status: 'orphaned', metadata: { source: 'queue_worker', link: '/project/Show/episode/S01E02' } });
    });

    it('fetches a started-here job once when the snapshot never lists it, and keeps its final status', async () => {
        serveSnapshots([emptySnapshot()]);
        api.getJob.mockResolvedValue({ data: { status: 'completed', progress: 100, message: 'Guide written', logs: ['done'], result: { ok: true } } });
        const { result } = renderHook(() => useJobs(), { wrapper });
        await tick(0);

        act(() => { result.current.addJob('j9', 'create_context', 'Generating Context Guide for Show', { projectId: 'Show', link: '/project/Show' }); });
        await tick(0);
        expect(result.current.activeJobs.j9).toMatchObject({ status: 'pending', message: 'Starting…', type: 'create_context' });
        expect(JSON.parse(localStorage.getItem(STARTED_KEY)).j9).toMatchObject({ type: 'create_context' });
        expect(api.getJob).not.toHaveBeenCalled();

        await tick(31000);
        expect(api.getJob).toHaveBeenCalledTimes(1);
        expect(api.getJob).toHaveBeenCalledWith('j9');
        expect(result.current.activeJobs.j9).toMatchObject({ status: 'completed', message: 'Guide written', result: { ok: true } });
        expect(result.current.activeJobs.j9.finished_at).toBeTypeOf('number');

        await tick(60000);
        expect(api.getJob).toHaveBeenCalledTimes(1);
        expect(result.current.activeJobs.j9.status).toBe('completed');
    });

    it('fetches the final state when a started-here job leaves the snapshot; a 404 is a cancellation', async () => {
        serveSnapshots([
            emptySnapshot(),
            emptySnapshot({ jobs: [job({ id: 'j2', status: 'running', progress: 10 })] }),
            emptySnapshot(),
        ]);
        api.getJob.mockRejectedValue({ response: { status: 404 } });
        const { result } = renderHook(() => useJobs(), { wrapper });
        await tick(0);
        act(() => { result.current.addJob('j2', 'create_context', 'Guide', { projectId: 'Show' }); });
        await tick(0); // addJob refreshes: the second snapshot lists it
        expect(result.current.activeJobs.j2.status).toBe('running');
        await tick(5000); // third snapshot: gone
        expect(api.getJob).toHaveBeenCalledTimes(1);
        expect(result.current.activeJobs.j2).toMatchObject({ status: 'cancelled', message: 'No longer on the server' });
    });

    it('isLive needs both project and episode to match (project alone when no episode is given)', async () => {
        serveSnapshots([emptySnapshot({
            jobs: [job({ id: 'j3', project: 'Show', episode: 'S01E01' })],
            queue: [{ id: 'q3', project: 'Other', episode: 'S02E02', kind: 'translation', status: 'running', engine: 'model', progress: 0 }],
        })]);
        const { result } = renderHook(() => useJobs(), { wrapper });
        await tick(0);
        expect(result.current.isLive('Show', 'S01E01')).toBe(true);
        expect(result.current.isLive('show', 's01e01')).toBe(true);
        expect(result.current.isLive('Show', 'S01E02')).toBe(false);
        expect(result.current.isLive('Show')).toBe(true);
        expect(result.current.isLive('Other', 'S02E02')).toBe(true);
        expect(result.current.isLive('Other', 'S01E01')).toBe(false);
        expect(result.current.isLive('Nope')).toBe(false);
    });

    it('clearAll empties the panel without touching the server', async () => {
        serveSnapshots([emptySnapshot({ jobs: [job()] })]);
        const { result } = renderHook(() => useJobs(), { wrapper });
        await tick(0);
        act(() => { result.current.addJob('j5', 'arr_sync', 'Syncing', { link: '/' }); });
        await tick(0);
        expect(Object.keys(result.current.activeJobs).sort()).toEqual(['j1', 'j5']);

        act(() => { result.current.clearAll(); });
        await tick(0);
        expect(result.current.activeJobs).toEqual({});
        expect(JSON.parse(localStorage.getItem(STARTED_KEY))).toEqual({});
        expect(api.cancelJob).not.toHaveBeenCalled();
        // still live on the server: isLive keeps answering from the snapshot
        expect(result.current.isLive('Show')).toBe(true);
    });

    it('expires started-here ids from localStorage after 10 minutes on load', async () => {
        const old = Date.now() - 11 * 60 * 1000;
        localStorage.setItem(STARTED_KEY, JSON.stringify({
            stale: { id: 'stale', type: 'x', description: 'x', metadata: {}, started_at: old },
            fresh: { id: 'fresh', type: 'x', description: 'x', metadata: {}, started_at: Date.now() },
        }));
        serveSnapshots([emptySnapshot()]);
        const { result } = renderHook(() => useJobs(), { wrapper });
        await tick(0);
        expect(result.current.activeJobs.stale).toBeUndefined();
        expect(result.current.activeJobs.fresh).toMatchObject({ status: 'pending' });
    });

    it('records 0 post-initial re-renders across 60s of identical visible polls and preserves references', async () => {
        let ts = 1000;
        api.getActivity.mockImplementation(() => {
            ts += 5;
            // Alternate key order across polls while keeping identical semantic content
            const payload = ts % 10 === 0
                ? {
                    engines: { primary: 'agent', secondary: 'model' },
                    translation_engine: 'agent',
                    by_project: { Show: { pending: 0, running: 0 } },
                    summary: { pending: 0, running: 0, completed: 0, failed: 0 },
                    worker: { paused: false, pending: 0, running: 0 },
                    runner: { status: 'idle', running: false, paused: false, message: '', lanes: [], config: {} },
                    queue: [],
                    jobs: [],
                    ts,
                }
                : emptySnapshot({
                    ts,
                    by_project: { Show: { running: 0, pending: 0 } },
                    engines: { secondary: 'model', primary: 'agent' },
                });
            return Promise.resolve({ data: payload });
        });

        let renders = 0;
        const { result } = renderHook(() => {
            renders += 1;
            return useJobs();
        }, { wrapper });

        await tick(0);
        const initialRenders = renders;
        const initialContext = result.current;
        const initialSnapshot = result.current.snapshot;
        const initialActiveJobs = result.current.activeJobs;
        const initialIsLive = result.current.isLive;

        for (let i = 0; i < 12; i += 1) {
            await tick(5000);
        }

        expect(api.getActivity).toHaveBeenCalledTimes(13); // 1 initial + 12 polls at 5s
        expect(renders - initialRenders).toBe(0);
        expect(result.current).toBe(initialContext);
        expect(result.current.snapshot).toBe(initialSnapshot);
        expect(result.current.activeJobs).toBe(initialActiveJobs);
        expect(result.current.isLive).toBe(initialIsLive);
    });

    // The tab is visible: since #51 a hidden tab does not poll the activity snapshot at all.
    it('records 0 post-initial re-renders across identical polls', async () => {
        let ts = 2000;
        api.getActivity.mockImplementation(() => {
            ts += 15;
            return Promise.resolve({ data: emptySnapshot({ ts }) });
        });

        let renders = 0;
        renderHook(() => {
            renders += 1;
            return useJobs();
        }, { wrapper });

        await tick(0);
        const initialRenders = renders;

        for (let i = 0; i < 4; i += 1) {
            await tick(5000);
        }

        expect(api.getActivity).toHaveBeenCalledTimes(5); // 1 initial + 4 polls at 5s
        expect(renders - initialRenders).toBe(0);

        // Hidden: no further polls, and so no re-renders either.
        Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        document.dispatchEvent(new Event('visibilitychange'));
        for (let i = 0; i < 4; i += 1) {
            await tick(15000);
        }
        expect(api.getActivity).toHaveBeenCalledTimes(5);
        expect(renders - initialRenders).toBe(0);
    });

    it('records 0 post-initial re-renders across 60s of idle housekeeping clock ticks', async () => {
        let calls = 0;
        api.getActivity.mockImplementation(() => {
            calls += 1;
            if (calls === 1) return Promise.resolve({ data: emptySnapshot({ ts: 1 }) });
            // Keep subsequent polls pending so only the 30s housekeeping interval fires
            return new Promise(() => {});
        });

        let renders = 0;
        renderHook(() => {
            renders += 1;
            return useJobs();
        }, { wrapper });

        await tick(0);
        const initialRenders = renders;

        for (let i = 0; i < 2; i += 1) {
            await tick(30000);
        }
        expect(renders - initialRenders).toBe(0);

        // Also verify while hidden
        Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        for (let i = 0; i < 2; i += 1) {
            await tick(30000);
        }
        expect(renders - initialRenders).toBe(0);
    });

    it('commits a new snapshot immediately when any meaningful field changes', async () => {
        serveSnapshots([
            emptySnapshot({ ts: 1, by_project: {}, engines: { primary: 'agent' } }),
            emptySnapshot({ ts: 2, by_project: { Show: { pending: 1, running: 0 } }, engines: { primary: 'agent' } }),
            emptySnapshot({ ts: 3, by_project: { Show: { pending: 1, running: 0 } }, engines: { primary: 'model' } }),
            emptySnapshot({ ts: 4, by_project: { Show: { pending: 1, running: 0 } }, engines: { primary: 'model' }, worker: { paused: true, pending: 0, running: 0 } }),
        ]);

        const { result } = renderHook(() => useJobs(), { wrapper });
        await tick(0);
        expect(result.current.snapshot.by_project).toEqual({});

        await tick(5000);
        expect(result.current.snapshot.by_project).toEqual({ Show: { pending: 1, running: 0 } });

        await tick(5000);
        expect(result.current.snapshot.engines).toEqual({ primary: 'model' });

        await tick(5000);
        expect(result.current.snapshot.worker.paused).toBe(true);
    });

    it('skips intermediate housekeeping ticks for active finals and expires them after FINAL_TTL_MS', async () => {
        serveSnapshots([emptySnapshot({ ts: 1 })]);
        api.getJob.mockResolvedValue({ data: { status: 'completed', progress: 100, message: 'Done', logs: [] } });

        let renders = 0;
        const { result } = renderHook(() => {
            renders += 1;
            return useJobs();
        }, { wrapper });
        await tick(0);

        act(() => { result.current.addJob('j10', 'create_context', 'Guide', { projectId: 'Show' }); });
        await tick(31000);
        expect(result.current.activeJobs.j10).toMatchObject({ status: 'completed', message: 'Done' });

        // During the 10-minute FINAL_TTL_MS window, identical polls and housekeeping ticks should not re-render
        const afterFinalRenders = renders;
        await tick(60000);
        expect(renders - afterFinalRenders).toBe(0);
        expect(result.current.activeJobs.j10).toBeDefined();

        // Once 10 minutes pass since finished_at, housekeeping prunes it
        await tick(10 * 60 * 1000);
        expect(result.current.activeJobs.j10).toBeUndefined();
    });

    it('drops GET /api/activity to 60s when WebSocket is open and idle, and returns to 5s on job start or WS close', async () => {
        class MockWebSocket {
            static OPEN = 1;
            static CLOSED = 3;
            static instances = [];
            constructor(url) {
                this.url = url;
                this.readyState = 0;
                MockWebSocket.instances.push(this);
            }
            open() {
                this.readyState = MockWebSocket.OPEN;
                this.onopen?.();
            }
            send() {}
            close() {
                this.readyState = MockWebSocket.CLOSED;
                this.onclose?.();
            }
        }
        vi.stubGlobal('WebSocket', MockWebSocket);
        serveSnapshots([emptySnapshot()]);

        const { result } = renderHook(() => useJobs(), { wrapper });
        await tick(0);
        expect(api.getActivity).toHaveBeenCalledTimes(1);

        // Open WebSocket while snapshot is idle -> interval drops to 60s safety net
        act(() => { MockWebSocket.instances[0].open(); });
        await tick(0);
        api.getActivity.mockClear();

        await tick(55000);
        expect(api.getActivity).toHaveBeenCalledTimes(0);

        await tick(5000);
        expect(api.getActivity).toHaveBeenCalledTimes(1);

        // Starting a job restores 5s polling immediately
        api.getActivity.mockClear();
        act(() => { result.current.addJob('j10', 'create_context', 'Building context', { projectId: 'Show' }); });
        await tick(0);
        expect(api.getActivity).toHaveBeenCalledTimes(1); // immediate refresh on addJob

        await tick(5000);
        expect(api.getActivity).toHaveBeenCalledTimes(2);

        // Clearing local started jobs returns to idle 60s polling while WS is still open
        act(() => { result.current.clearAll(); });
        await tick(0);
        api.getActivity.mockClear();
        await tick(10000);
        expect(api.getActivity).toHaveBeenCalledTimes(0);

        // Closing WebSocket immediately restores 5s polling even while idle
        act(() => { MockWebSocket.instances[0].close(); });
        await tick(0);
        api.getActivity.mockClear();
        await tick(5000);
        expect(api.getActivity).toHaveBeenCalledTimes(1);
    });

    it('doubles WebSocket reconnect delays from 3s up to 60s on visible disconnects and resets after onopen', async () => {
        class MockWebSocket {
            static CONNECTING = 0;
            static OPEN = 1;
            static CLOSED = 3;
            static instances = [];
            constructor(url) {
                this.url = url;
                this.readyState = MockWebSocket.CONNECTING;
                MockWebSocket.instances.push(this);
            }
            open() {
                this.readyState = MockWebSocket.OPEN;
                this.onopen?.();
            }
            send() {}
            close() {
                this.readyState = MockWebSocket.CLOSED;
                this.onclose?.();
            }
        }
        vi.stubGlobal('WebSocket', MockWebSocket);
        api.getWsTicket.mockClear();
        serveSnapshots([emptySnapshot()]);

        renderHook(() => useJobs(), { wrapper });
        await tick(0);
        expect(MockWebSocket.instances).toHaveLength(1);
        expect(api.getWsTicket).toHaveBeenCalledTimes(1);

        const expectedDelays = [3000, 6000, 12000, 24000, 48000, 60000, 60000];
        for (let i = 0; i < expectedDelays.length; i += 1) {
            const delay = expectedDelays[i];
            const prevCount = MockWebSocket.instances.length;

            act(() => { MockWebSocket.instances[prevCount - 1].close(); });
            await tick(delay - 1);
            expect(MockWebSocket.instances).toHaveLength(prevCount);

            await tick(1);
            expect(MockWebSocket.instances).toHaveLength(prevCount + 1);
        }

        // Opening a connection resets the backoff back to 3,000ms
        const openIndex = MockWebSocket.instances.length - 1;
        act(() => { MockWebSocket.instances[openIndex].open(); });
        await tick(0);

        act(() => { MockWebSocket.instances[openIndex].close(); });
        await tick(2999);
        expect(MockWebSocket.instances).toHaveLength(openIndex + 1);

        await tick(1);
        expect(MockWebSocket.instances).toHaveLength(openIndex + 2);
    });

    it('applies exponential backoff on synchronous WebSocket construction errors and aborts mid-ticket if tab hides', async () => {
        let shouldThrow = true;
        let resolveTicket;
        class MockWebSocket {
            static CONNECTING = 0;
            static OPEN = 1;
            static CLOSED = 3;
            static attempts = 0;
            static instances = [];
            constructor(url) {
                MockWebSocket.attempts += 1;
                if (shouldThrow) throw new Error('boom');
                this.url = url;
                this.readyState = MockWebSocket.CONNECTING;
                MockWebSocket.instances.push(this);
            }
            open() {
                this.readyState = MockWebSocket.OPEN;
                this.onopen?.();
            }
            send() {}
            close() {
                this.readyState = MockWebSocket.CLOSED;
                this.onclose?.();
            }
        }
        vi.stubGlobal('WebSocket', MockWebSocket);
        api.getWsTicket.mockReset();
        api.getWsTicket.mockResolvedValue({ data: { ticket: 't1' } });
        serveSnapshots([emptySnapshot()]);

        renderHook(() => useJobs(), { wrapper });
        await tick(0);
        expect(MockWebSocket.attempts).toBe(1);

        // First retry at 3,000ms
        await tick(2999);
        expect(MockWebSocket.attempts).toBe(1);
        await tick(1);
        expect(MockWebSocket.attempts).toBe(2);

        // Second retry at 6,000ms; tab hides while getWsTicket is in-flight
        shouldThrow = false;
        api.getWsTicket.mockImplementationOnce(() => new Promise((resolve) => {
            resolveTicket = resolve;
        }));
        await tick(5999);
        expect(MockWebSocket.attempts).toBe(2);
        await tick(1);
        expect(api.getWsTicket).toHaveBeenCalledTimes(3);

        Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        document.dispatchEvent(new Event('visibilitychange'));
        await act(async () => {
            resolveTicket({ data: { ticket: 'late-ticket' } });
            await Promise.resolve();
        });
        expect(MockWebSocket.instances).toHaveLength(0);

        // Returning to visible reconnects immediately
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        document.dispatchEvent(new Event('visibilitychange'));
        await tick(0);
        expect(MockWebSocket.instances).toHaveLength(1);
    });

    it('exposes wsConnected via useWsConnected and useJobs on open/close/error without re-rendering useWsConnected consumers on snapshot updates', async () => {
        // Standalone useWsConnected outside JobProvider defaults safely to false
        const standalone = renderHook(() => useWsConnected());
        expect(standalone.result.current).toBe(false);
        standalone.unmount();

        class MockWebSocket {
            static CONNECTING = 0;
            static OPEN = 1;
            static CLOSED = 3;
            static instances = [];
            constructor(url) {
                this.url = url;
                this.readyState = MockWebSocket.CONNECTING;
                MockWebSocket.instances.push(this);
            }
            open() {
                this.readyState = MockWebSocket.OPEN;
                this.onopen?.();
            }
            send() {}
            error() {
                this.onerror?.(new Event('error'));
            }
            close() {
                this.readyState = MockWebSocket.CLOSED;
                this.onclose?.();
            }
        }
        vi.stubGlobal('WebSocket', MockWebSocket);
        serveSnapshots([
            emptySnapshot({ ts: 1, summary: { pending: 0, running: 0, completed: 0, failed: 0 } }),
            emptySnapshot({ ts: 2, summary: { pending: 0, running: 0, completed: 1, failed: 0 } }),
        ]);

        let wsHookRenders = 0;
        const wsConsumer = renderHook(() => {
            wsHookRenders += 1;
            return useWsConnected();
        }, { wrapper });

        let latestJobs = null;
        let latestWs = null;
        const JobsConsumer = () => {
            latestJobs = useJobs();
            return null;
        };
        const WsOnlyChild = () => {
            latestWs = useWsConnected();
            return null;
        };

        render(
            <JobProvider>
                <JobsConsumer />
                <WsOnlyChild />
            </JobProvider>,
        );
        await tick(0);

        expect(wsConsumer.result.current).toBe(false);
        expect(latestWs).toBe(false);
        expect(latestJobs.wsConnected).toBe(false);

        // Open sockets -> transitions to true
        act(() => {
            MockWebSocket.instances.forEach(s => s.open());
        });
        await tick(0);
        expect(wsConsumer.result.current).toBe(true);
        expect(latestWs).toBe(true);
        expect(latestJobs.wsConnected).toBe(true);

        // Unrelated snapshot update must NOT re-render a useWsConnected-only consumer
        const rendersBeforeSnapshot = wsHookRenders;
        await tick(60000);
        expect(wsHookRenders).toBe(rendersBeforeSnapshot);
        expect(latestJobs.snapshot.summary.completed).toBe(1);

        // Close socket -> transitions to false
        act(() => {
            MockWebSocket.instances.forEach(s => s.close());
        });
        await tick(0);
        expect(wsConsumer.result.current).toBe(false);
        expect(latestWs).toBe(false);
        expect(latestJobs.wsConnected).toBe(false);

        // Reconnect after 3s, open, then error -> transitions true -> false
        const prevCount = MockWebSocket.instances.length;
        await tick(3000);
        expect(MockWebSocket.instances.length).toBeGreaterThan(prevCount);
        act(() => {
            MockWebSocket.instances.slice(prevCount).forEach(s => s.open());
        });
        await tick(0);
        expect(wsConsumer.result.current).toBe(true);
        expect(latestWs).toBe(true);
        expect(latestJobs.wsConnected).toBe(true);

        act(() => {
            MockWebSocket.instances.slice(prevCount).forEach(s => s.error());
        });
        await tick(0);
        expect(wsConsumer.result.current).toBe(false);
        expect(latestWs).toBe(false);
        expect(latestJobs.wsConnected).toBe(false);
    });

    it('keeps useJobActions referentially stable and re-renders useJobSelector only when the selected slice changes', async () => {
        serveSnapshots([
            emptySnapshot({
                ts: 1,
                runner: { status: 'running', running: true, paused: false, message: '', lanes: [], config: {} },
                jobs: [job({ id: 'other-1', project: 'OtherShow', progress: 10 })],
            }),
            emptySnapshot({
                ts: 2,
                runner: { status: 'running', running: true, paused: false, message: '', lanes: [], config: {} },
                jobs: [job({ id: 'other-1', project: 'OtherShow', progress: 50 })],
            }),
            emptySnapshot({
                ts: 3,
                runner: { status: 'paused', running: true, paused: true, message: '', lanes: [], config: {} },
                jobs: [job({ id: 'other-1', project: 'OtherShow', progress: 90 })],
            }),
        ]);

        let actionsRenders = 0;
        let selectorRenders = 0;
        let latestActions = null;
        let latestPaused = null;

        const ActionsConsumer = () => {
            actionsRenders += 1;
            latestActions = useJobActions();
            return null;
        };

        const PausedSelectorConsumer = () => {
            selectorRenders += 1;
            latestPaused = useJobSelector(s => Boolean(s.snapshot?.runner?.paused));
            return null;
        };

        render(
            <JobProvider>
                <ActionsConsumer />
                <PausedSelectorConsumer />
            </JobProvider>,
        );
        await tick(0);

        const initialActions = latestActions;
        const initialActionsRenders = actionsRenders;
        const initialSelectorRenders = selectorRenders;
        expect(latestPaused).toBe(false);

        // Unrelated job progress update (10% -> 50%): neither ActionsConsumer nor PausedSelectorConsumer re-renders
        await tick(5000);
        expect(actionsRenders).toBe(initialActionsRenders);
        expect(selectorRenders).toBe(initialSelectorRenders);
        expect(latestActions).toBe(initialActions);
        expect(latestPaused).toBe(false);

        // Selected slice changes (paused: false -> true): only PausedSelectorConsumer re-renders
        await tick(5000);
        expect(actionsRenders).toBe(initialActionsRenders);
        expect(latestActions).toBe(initialActions);
        expect(selectorRenders).toBe(initialSelectorRenders + 1);
        expect(latestPaused).toBe(true);
    });

    it('keeps event fallback strictly single-flight with peak concurrency 1 and no duplicate cursors on slow responses', async () => {
        serveSnapshots([emptySnapshot()]);

        let inFlight = 0;
        let peakConcurrent = 0;
        let overlappingStarts = 0;
        const sinceArgs = [];
        const signals = [];

        api.getEvents.mockImplementation((since, signal) => {
            sinceArgs.push(since);
            signals.push(signal);
            if (inFlight > 0) overlappingStarts += 1;
            inFlight += 1;
            peakConcurrent = Math.max(peakConcurrent, inFlight);

            return new Promise((resolve) => {
                setTimeout(() => {
                    inFlight -= 1;
                    const nextId = since === 0 ? 42 : since + 1;
                    resolve({
                        status: 200,
                        headers: { etag: `W/"events-${since}-50-${nextId}"` },
                        data: { events: [], latest_id: nextId },
                    });
                }, 15000);
            });
        });

        renderHook(() => useJobs(), { wrapper });
        await tick(0);
        // No immediate call at t=0
        expect(api.getEvents).toHaveBeenCalledTimes(0);

        // 30-second window with 15s slow responses:
        // t=6s starts call #1 (since=0), resolves at t=21s (sets lastEventId=42),
        // t=27s starts call #2 (since=42), still in flight at t=30s.
        await tick(30000);

        expect(peakConcurrent).toBe(1);
        expect(overlappingStarts).toBe(0);
        expect(sinceArgs).toEqual([0, 42]);
        expect(signals.every(s => s instanceof AbortSignal)).toBe(true);
    });

    it('backs off event fallback 2x up to 60000ms on errors and resets on success or visibility restore', async () => {
        serveSnapshots([emptySnapshot()]);
        api.getEvents.mockRejectedValue(Object.assign(new Error('503'), { response: { status: 503 } }));

        renderHook(() => useJobs(), { wrapper });
        await tick(0);

        // Initial attempt at 6000ms -> fails (errors=1)
        await tick(5999);
        expect(api.getEvents).toHaveBeenCalledTimes(0);
        await tick(1);
        expect(api.getEvents).toHaveBeenCalledTimes(1);

        // Exponential backoff: 12s, 24s, 48s, 60s, 60s
        const backoffDelays = [12000, 24000, 48000, 60000, 60000];
        for (let i = 0; i < backoffDelays.length; i += 1) {
            const delay = backoffDelays[i];
            const prevCalls = api.getEvents.mock.calls.length;
            await tick(delay - 1);
            expect(api.getEvents).toHaveBeenCalledTimes(prevCalls);
            await tick(1);
            expect(api.getEvents).toHaveBeenCalledTimes(prevCalls + 1);
        }

        // Next call succeeds -> resets backoff to 6000ms
        api.getEvents.mockResolvedValueOnce({
            status: 200,
            headers: { etag: 'W/"events-0-50-0"' },
            data: { events: [], latest_id: 0 },
        });
        await tick(60000);
        const afterSuccessCalls = api.getEvents.mock.calls.length;

        // Next call happens at 6000ms (and fails again -> errors=1, would wait 12000ms)
        await tick(5999);
        expect(api.getEvents).toHaveBeenCalledTimes(afterSuccessCalls);
        await tick(1);
        expect(api.getEvents).toHaveBeenCalledTimes(afterSuccessCalls + 1);

        // Hide and restore visibility -> resets backoff to 6000ms
        Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        document.dispatchEvent(new Event('visibilitychange'));
        await tick(30000);
        expect(api.getEvents).toHaveBeenCalledTimes(afterSuccessCalls + 1);

        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        document.dispatchEvent(new Event('visibilitychange'));
        await tick(5999);
        expect(api.getEvents).toHaveBeenCalledTimes(afterSuccessCalls + 1);
        await tick(1);
        expect(api.getEvents).toHaveBeenCalledTimes(afterSuccessCalls + 2);
    });

    it('aborts in-flight event fallback on unmount, WebSocket open, and tab hide, with zero timers while WS is open', async () => {
        class MockWebSocket {
            static CONNECTING = 0;
            static OPEN = 1;
            static CLOSED = 3;
            static instances = [];
            constructor(url) {
                this.url = url;
                this.readyState = MockWebSocket.CONNECTING;
                MockWebSocket.instances.push(this);
            }
            open() {
                this.readyState = MockWebSocket.OPEN;
                this.onopen?.();
            }
            send() {}
            close() {
                this.readyState = MockWebSocket.CLOSED;
                this.onclose?.();
            }
        }
        vi.stubGlobal('WebSocket', MockWebSocket);
        serveSnapshots([emptySnapshot()]);

        const capturedSignals = [];
        api.getEvents.mockImplementation((_since, signal) => {
            capturedSignals.push(signal);
            return new Promise((_resolve, reject) => {
                signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
            });
        });

        // 1. Hung CONNECTING socket -> fallback fires at 6s, then WS opens and aborts it
        const hook = renderHook(() => useJobs(), { wrapper });
        await tick(6000);
        expect(api.getEvents).toHaveBeenCalledTimes(1);
        expect(capturedSignals[0]).toBeInstanceOf(AbortSignal);
        expect(capturedSignals[0].aborted).toBe(false);

        act(() => { MockWebSocket.instances[0].open(); });
        await tick(0);
        expect(capturedSignals[0].aborted).toBe(true);

        // While WS is open, no fallback polls fire over 60s
        await tick(60000);
        expect(api.getEvents).toHaveBeenCalledTimes(1);

        // 2. Closing WS re-arms fallback; hiding tab aborts in-flight poll
        act(() => { MockWebSocket.instances[0].close(); });
        await tick(6000);
        expect(api.getEvents).toHaveBeenCalledTimes(2);
        expect(capturedSignals[1].aborted).toBe(false);

        Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        document.dispatchEvent(new Event('visibilitychange'));
        await tick(0);
        expect(capturedSignals[1].aborted).toBe(true);

        // 3. Restoring visibility re-arms fallback; unmounting aborts in-flight poll
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        document.dispatchEvent(new Event('visibilitychange'));
        await tick(6000);
        expect(api.getEvents).toHaveBeenCalledTimes(3);
        expect(capturedSignals[2].aborted).toBe(false);

        hook.unmount();
        expect(capturedSignals[2].aborted).toBe(true);
        await tick(60000);
        expect(api.getEvents).toHaveBeenCalledTimes(3);
    });
});

describe('JobContext while the agent runner waits (#610)', () => {
    class OpenSocket {
        static OPEN = 1;
        static last = null;
        constructor() { this.readyState = 0; OpenSocket.last = this; }
        open() { this.readyState = 1; this.onopen?.(); }
        send() {}
        close() { this.readyState = 3; this.onclose?.(); }
    }
    const runner = (over) => ({ status: 'waiting', running: true, paused: false, message: '', lanes: [], config: {}, ...over });

    beforeEach(() => {
        vi.useFakeTimers();
        vi.stubGlobal('WebSocket', OpenSocket);
        localStorage.clear();
        api.getActivity.mockReset();
        api.getEvents.mockResolvedValue({ data: { events: [], latest_id: 0 } });
    });
    afterEach(() => {
        vi.unstubAllGlobals();
        vi.useRealTimers();
    });

    const connect = async (runnerState) => {
        serveSnapshots([emptySnapshot({ runner: runnerState })]);
        renderHook(() => useJobs(), { wrapper });
        await tick(0);
        act(() => { OpenSocket.last.open(); });
        await tick(0);
        api.getActivity.mockClear();
    };

    it.each([
        ['idle', runner({ status: 'idle' }), 1],
        ['waiting', runner(), 1],
        ['waiting with an episode in a lane', runner({ lanes: [{ lane: 1, task: 't1' }] }), 12],
        ['running', runner({ status: 'running' }), 12],
        ['stopping', runner({ status: 'stopping' }), 12],
    ])('%s: requests in a minute', async (_name, state, requests) => {
        await connect(state);
        await tick(60000);
        expect(api.getActivity).toHaveBeenCalledTimes(requests);
    });

    it('wakes up at once on an event, and polls every 5 s again without the WebSocket', async () => {
        await connect(runner());
        act(() => { window.dispatchEvent(new CustomEvent('omnisub:event', { detail: { type: 'agent_task_claimed' } })); });
        await tick(0);
        expect(api.getActivity).toHaveBeenCalledTimes(1);

        act(() => { OpenSocket.last.close(); });
        await tick(0);
        api.getActivity.mockClear();
        await tick(10000);
        expect(api.getActivity).toHaveBeenCalledTimes(2);
    });
});

describe('JobContext snapshots with an ETag, and cards that did not change (#634)', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        vi.stubGlobal('WebSocket', undefined);
        localStorage.clear();
        api.getJob.mockReset();
        api.getActivity.mockReset();
        api.getEvents.mockResolvedValue({ data: { events: [], latest_id: 0 } });
    });
    afterEach(() => {
        vi.unstubAllGlobals();
        vi.useRealTimers();
    });

    const serve = (answer) => {
        let n = 0;
        api.getActivity.mockImplementation(async () => { n += 1; return answer(n); });
    };
    const row = (over) => ({ id: 1, project: 'Show', episode: 'E1', kind: 'translation', status: 'running', engine: 'agent', progress: 5, lane: 1, ...over });

    it('trusts a matching ETag without looking into the answer, and renders nothing', async () => {
        let reads = 0;
        serve((n) => ({
            status: 200, headers: { etag: 'W/"same"' },
            data: n === 1 ? emptySnapshot({ jobs: [job()] }) : { get jobs() { reads += 1; return []; } },
        }));
        let renders = 0;
        const { result } = renderHook(() => { renders += 1; return useJobs(); }, { wrapper });
        await tick(0);
        renders = 0;
        const { snapshot } = result.current;
        await tick(60000);
        expect(api.getActivity).toHaveBeenCalledTimes(13);
        expect(renders).toBe(0);
        expect(reads).toBe(0);
        expect(result.current.snapshot).toBe(snapshot);
    });

    it('takes an answer with another ETag without serialising the snapshot', async () => {
        serve((n) => ({ status: 200, headers: { etag: `W/"${n}"` }, data: emptySnapshot({ jobs: [job({ progress: n })] }) }));
        const { result } = renderHook(() => useJobs(), { wrapper });
        await tick(0);
        const stringify = vi.spyOn(JSON, 'stringify');
        await tick(5000);
        expect(result.current.activeJobs.j1.progress).toBe(2);
        expect(stringify.mock.calls.filter(([value]) => value?.runner)).toHaveLength(0);
        stringify.mockRestore();
    });

    it('compares what the answers say when there is no ETag', async () => {
        serve((n) => ({ data: {
            ...emptySnapshot({ ts: n }), runner: { eta_minutes: n, throughput: n, lanes: [], status: 'idle', running: false },
        } }));
        let renders = 0;
        renderHook(() => { renders += 1; return useJobs(); }, { wrapper });
        await tick(0);
        renders = 0;
        await tick(30000);
        expect(renders).toBe(0);
    });

    it('keeps the cards that did not change while another one does, 20 times', async () => {
        serve((n) => ({ status: 200, headers: { etag: `W/"${n}"` }, data: emptySnapshot({
            jobs: [job(), job({ id: 'j2', progress: n })], queue: [row(), row({ id: 2, episode: 'E2', progress: n })],
        }) }));
        const { result } = renderHook(() => useJobs(), { wrapper });
        await tick(0);
        const { j1, j2, bg_1: bg1 } = result.current.activeJobs;
        for (let i = 0; i < 20; i += 1) await tick(5000);
        expect(result.current.activeJobs.j1).toBe(j1);
        expect(result.current.activeJobs.bg_1).toBe(bg1);
        expect(result.current.activeJobs.j2).not.toBe(j2);
        expect(result.current.activeJobs.j2.progress).toBe(21);
        expect(result.current.activeJobs.bg_2.progress).toBe(21);
    });

    it('asks for a finished job again with the ETag of its last answer, and reads a 304 as that answer (#636)', async () => {
        serve((n) => ({ status: 200, headers: {}, data: emptySnapshot({ summary: { pending: n } }) }));
        api.getJob
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"j"' }, data: { status: 'running', progress: 50 } })
            .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"j"' }, data: '' })
            .mockResolvedValue({ status: 200, headers: { etag: 'W/"j2"' }, data: { status: 'completed', progress: 100, message: 'Done' } });
        const { result } = renderHook(() => useJobs(), { wrapper });
        await tick(0);
        act(() => { result.current.addJob('j9', 'create_context', 'Guide', { projectId: 'Show' }); });
        for (let i = 0; i < 30 && api.getJob.mock.calls.length < 3; i += 1) await tick(5000);
        expect(api.getJob.mock.calls.slice(0, 3)).toEqual([['j9'], ['j9', undefined, 'W/"j"'], ['j9', undefined, 'W/"j"']]);
        expect(result.current.activeJobs.j9).toMatchObject({ status: 'completed', message: 'Done' });
    });
});
