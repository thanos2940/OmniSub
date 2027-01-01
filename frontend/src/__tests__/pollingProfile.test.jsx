import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getActivity: vi.fn(),
        getAgentRunner: vi.fn(),
        getQueue: vi.fn(),
        getGlobalReviewCount: vi.fn(),
        getUpdateStatus: vi.fn(),
        getAuthStatus: vi.fn(),
        getEvents: vi.fn(),
        getWsTicket: vi.fn(),
        getAutopilotStatus: vi.fn(),
        getAutopilotItems: vi.fn(),
        getJob: vi.fn(),
        cancelJob: vi.fn(),
        pauseQueue: vi.fn(async () => ({ data: {} })),
        resumeQueue: vi.fn(async () => ({ data: {} })),
    },
}));

import { api } from '../api';
import { JobProvider } from '../context/JobContext';
import { ToastProvider } from '../context/ToastContext';
import TopBar from '../components/TopBar';
import ActivityPage from '../components/activity/ActivityPage';
import { useEpisodeQueue } from '../hooks/useTranslate';

class MockWebSocket {
    static OPEN = 1;
    static CLOSED = 3;
    static instances = [];

    constructor(url) {
        this.url = url;
        this.readyState = 0;
        this.sent = [];
        MockWebSocket.instances.push(this);
    }

    open() {
        this.readyState = MockWebSocket.OPEN;
        this.onopen?.();
    }

    send(msg) {
        this.sent.push(msg);
    }

    close() {
        this.readyState = MockWebSocket.CLOSED;
        this.onclose?.();
    }
}

const setHidden = (hidden) => {
    Object.defineProperty(document, 'hidden', { value: hidden, configurable: true });
    document.dispatchEvent(new Event('visibilitychange'));
};

const tick = async (ms) => {
    await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
    });
};

const makeSnapshot = (over = {}) => ({
    ts: 1,
    jobs: [],
    queue: [],
    runner: {
        status: 'stopped',
        running: false,
        paused: false,
        message: '',
        lanes: [],
        config: { engine: 'antigravity' },
        session: { episodes: 0, lines: 0, calls: 0 },
    },
    worker: { paused: false, pending: 0, running: 0 },
    summary: { pending: 0, running: 0, completed: 0, failed: 0 },
    translation_engine: 'agent',
    engines: { second_engine: 'off', engines: {} },
    ...over,
});

function EditorPollerStub({ projectName = 'Show' }) {
    useEpisodeQueue(projectName);
    return <div data-testid="editor-stub" />;
}

const countPeriodicRequests = () => ({
    activity: api.getActivity.mock.calls.length,
    runner: api.getAgentRunner.mock.calls.length,
    queue: api.getQueue.mock.calls.length,
    reviewCount: api.getGlobalReviewCount.mock.calls.length,
    updateStatus: api.getUpdateStatus.mock.calls.length,
    events: api.getEvents.mock.calls.length,
    autopilotStatus: api.getAutopilotStatus.mock.calls.length,
    autopilotItems: api.getAutopilotItems.mock.calls.length,
});

const totalRequests = (counts) => Object.values(counts).reduce((sum, n) => sum + n, 0);

const clearApiCounts = () => {
    api.getActivity.mockClear();
    api.getAgentRunner.mockClear();
    api.getQueue.mockClear();
    api.getGlobalReviewCount.mockClear();
    api.getUpdateStatus.mockClear();
    api.getEvents.mockClear();
    api.getAutopilotStatus.mockClear();
    api.getAutopilotItems.mockClear();
};

const setupDefaultMocks = (snapshot = makeSnapshot()) => {
    api.getActivity.mockResolvedValue({ data: snapshot });
    api.getAgentRunner.mockResolvedValue({
        data: {
            ...snapshot.runner,
            log: [],
            log_seq: 0,
        },
    });
    api.getQueue.mockResolvedValue({
        data: { items: [], extractions: [], summary: {}, rate_limits: {}, paused: false },
    });
    api.getGlobalReviewCount.mockResolvedValue({ data: { count: 0 } });
    api.getUpdateStatus.mockResolvedValue({ data: { update_available: false } });
    api.getAuthStatus.mockResolvedValue({ data: { auth_enabled: true } });
    api.getEvents.mockResolvedValue({ data: { events: [], latest_id: 0 } });
    api.getWsTicket.mockResolvedValue({ data: { ticket: 'tok' } });
    api.getAutopilotStatus.mockResolvedValue({
        data: { enabled: true, counts: {}, language: { name: 'Greek' } },
    });
    api.getAutopilotItems.mockResolvedValue({ data: { items: [], total: 0 } });
};

const renderApp = (initialEntry, children) => render(
    <MemoryRouter initialEntries={[initialEntry]}>
        <ToastProvider>
            <JobProvider>
                <TopBar />
                {children}
            </JobProvider>
        </ToastProvider>
    </MemoryRouter>,
);

describe('Visibility pause and adaptive idle polling profile', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        MockWebSocket.instances = [];
        vi.stubGlobal('WebSocket', MockWebSocket);
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        localStorage.clear();
        vi.clearAllMocks();
        setupDefaultMocks();
    });

    afterEach(() => {
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        vi.unstubAllGlobals();
        vi.useRealTimers();
    });

    it('sends 0 periodic requests per minute on hidden ActivityPage (baseline: 14 first-min, 12 steady-state)', async () => {
        renderApp('/activity', <ActivityPage />);
        await tick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await tick(0);

        clearApiCounts();
        act(() => { setHidden(true); });
        await tick(60000);

        expect(totalRequests(countPeriodicRequests())).toBe(0);
    });

    it('sends 0 periodic requests per minute on hidden Library view (baseline: 6 first-min, 4 steady-state)', async () => {
        renderApp('/', <div data-testid="library-view" />);
        await tick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await tick(0);

        clearApiCounts();
        act(() => { setHidden(true); });
        await tick(60000);

        expect(totalRequests(countPeriodicRequests())).toBe(0);
    });

    it('sends 0 periodic requests per minute on hidden Editor view with useEpisodeQueue (baseline: 6 first-min, 4 steady-state)', async () => {
        renderApp('/project/Show/episode/S01E01', <EditorPollerStub projectName="Show" />);
        await tick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await tick(0);

        clearApiCounts();
        act(() => { setHidden(true); });
        await tick(60000);

        expect(totalRequests(countPeriodicRequests())).toBe(0);
    });

    it('sends 0 getWsTicket calls and 0 WebSocket attempts over 60s when disconnected while hidden, then reconnects immediately on visible', async () => {
        renderApp('/', <div data-testid="library-view" />);
        await tick(0);
        expect(MockWebSocket.instances).toHaveLength(1);
        expect(api.getWsTicket).toHaveBeenCalledTimes(1);

        // Open, then hide the tab and drop the WebSocket while hidden
        act(() => { MockWebSocket.instances[0].open(); });
        await tick(0);
        act(() => { setHidden(true); });
        act(() => { MockWebSocket.instances[0].close(); });
        await tick(0);

        api.getWsTicket.mockClear();
        clearApiCounts();
        const socketsBeforeHideWindow = MockWebSocket.instances.length;

        await tick(60000);

        expect(api.getWsTicket).toHaveBeenCalledTimes(0);
        expect(MockWebSocket.instances).toHaveLength(socketsBeforeHideWindow);
        expect(totalRequests(countPeriodicRequests())).toBe(0);

        // Returning to visible reconnects immediately without waiting for backoff
        act(() => { setHidden(false); });
        await tick(0);

        expect(api.getWsTicket).toHaveBeenCalledTimes(1);
        expect(MockWebSocket.instances).toHaveLength(socketsBeforeHideWindow + 1);
    });

    it('cuts idle visible ActivityPage (agent engine, queue tab) from 40 req/min to 2 req/min and gates runner log polling', async () => {
        renderApp('/activity', <ActivityPage />);
        await tick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await tick(0);

        // One-time initial runner fetch happened so lastError and runner details are populated
        expect(api.getAgentRunner).toHaveBeenCalledTimes(1);

        clearApiCounts();
        await tick(60000);

        const idleCounts = countPeriodicRequests();
        expect(idleCounts).toEqual({
            activity: 1,       // 60s WS-idle safety net (down from 12)
            runner: 0,         // stopped & log drawer closed (down from 20)
            queue: 1,          // 60s WS-idle safety net (down from 6)
            reviewCount: 0,    // event-driven while the WS is open
            updateStatus: 0,   // every 15 min
            events: 0,         // WS open
            autopilotStatus: 0,
            autopilotItems: 0,
        });
        expect(totalRequests(idleCounts)).toBe(2);

        // While the log drawer is closed a routine log line fetches nothing; an error still does (lastError)
        const logEvent = (level) => act(() => {
            window.dispatchEvent(new CustomEvent('omnisub:event', { detail: { type: 'agent_runner_log', level } }));
        });
        logEvent('info');
        await tick(2000);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(0);
        logEvent('error');
        await tick(0);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(1);

        // Opening the log drawer fetches logs immediately and polls every 3s while open
        api.getAgentRunner.mockClear();
        fireEvent.click(screen.getByRole('button', { name: /show log/i }));
        await tick(0);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(1);

        await tick(9000);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(4); // initial + 3 ticks at 3s

        // Closing the log drawer cancels the 3s timer immediately
        api.getAgentRunner.mockClear();
        fireEvent.click(screen.getByRole('button', { name: /hide log/i }));
        await tick(15000);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(0);

        // Closing the WebSocket reverts idle ActivityPage queue polling to 10s (6 req/min)
        act(() => { MockWebSocket.instances[0]?.close(); });
        await tick(0);
        clearApiCounts();
        await tick(60000);
        expect(countPeriodicRequests().queue).toBe(6);
    });

    it('skips GET /api/agent/runner entirely on idle visible ActivityPage under model-only engine', async () => {
        setupDefaultMocks(makeSnapshot({
            translation_engine: 'model',
            engines: { second_engine: 'off', engines: {} },
        }));

        renderApp('/activity', <ActivityPage />);
        await tick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await tick(0);

        // RunnerSection is not shown for model-only engine -> 0 initial calls
        expect(api.getAgentRunner).toHaveBeenCalledTimes(0);

        clearApiCounts();
        await tick(60000);

        const idleCounts = countPeriodicRequests();
        expect(idleCounts.runner).toBe(0);
        expect(idleCounts.queue).toBe(1);
        expect(totalRequests(idleCounts)).toBe(2);
    });

    it('cuts idle visible Editor view (useEpisodeQueue) from 4 queue polls/min to 1/min when WS is open and reverts to 15s on close', async () => {
        renderApp('/project/Show/episode/S01E01', <EditorPollerStub projectName="Show" />);
        await tick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await tick(0);

        clearApiCounts();
        await tick(60000);

        const idleCounts = countPeriodicRequests();
        expect(idleCounts).toEqual({
            activity: 1,       // 60s WS-idle safety net
            runner: 0,
            queue: 1,          // 60s WS-idle safety net (down from 4)
            reviewCount: 0,    // event-driven while the WS is open
            updateStatus: 0,   // every 15 min
            events: 0,         // WS open
            autopilotStatus: 0,
            autopilotItems: 0,
        });
        expect(totalRequests(idleCounts)).toBe(2);

        // Closing the WebSocket immediately reverts idle useEpisodeQueue polling to 15s (4 req/min)
        act(() => { MockWebSocket.instances[0]?.close(); });
        await tick(0);
        clearApiCounts();
        await tick(60000);
        expect(countPeriodicRequests().queue).toBe(4);
    });

    it('never fetches the hidden queue on the autopilot tab, throttles idle autopilot polling, and refreshes on return', async () => {
        renderApp('/activity?tab=autopilot', <ActivityPage />);
        await tick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await tick(0);

        expect(api.getQueue).toHaveBeenCalledTimes(0);

        clearApiCounts();
        await tick(60000);

        const autopilotCounts = countPeriodicRequests();
        expect(autopilotCounts).toEqual({
            activity: 1,        // 60s WS-idle safety net
            runner: 0,          // stopped & log drawer closed
            queue: 0,           // paused on autopilot tab (down from 6)
            reviewCount: 0,     // event-driven while the WS is open
            updateStatus: 0,    // every 15 min
            events: 0,
            autopilotStatus: 1, // 60s safety net under autopilot_updated (down from 12)
            autopilotItems: 1,  // 60s safety net under autopilot_updated (down from 12)
        });
        expect(totalRequests(autopilotCounts)).toBe(3);

        // Neither queue events nor coming back to the browser tab fetch the queue while on the autopilot tab
        api.getQueue.mockResolvedValue({
            data: {
                items: [{ id: 1, status: 'pending', project_name: 'Show', episode_name: 'S01E01' }],
                summary: { pending: 1 },
                rate_limits: {},
                paused: false,
            },
        });
        for (const type of ['queue_updated', 'agent_task_claimed', 'queue_updated']) {
            act(() => { window.dispatchEvent(new CustomEvent('omnisub:event', { detail: { type } })); });
            await tick(1100);
        }
        for (let i = 0; i < 3; i += 1) {
            act(() => { setHidden(true); });
            await tick(100);
            act(() => { setHidden(false); });
            await tick(100);
        }
        expect(api.getQueue).toHaveBeenCalledTimes(0);

        // Switching from autopilot back to queue runs one immediate refresh and resumes 10s polling while active
        api.getQueue.mockClear();
        fireEvent.click(screen.getByRole('tab', { name: /queue/i }));
        await tick(0);
        expect(api.getQueue).toHaveBeenCalledTimes(1);

        await tick(10000);
        expect(api.getQueue).toHaveBeenCalledTimes(2);
    });

    it('resumes a paused Gemini queue from the autopilot tab, where the queue list itself is not loaded', async () => {
        setupDefaultMocks(makeSnapshot({
            translation_engine: 'model',
            worker: { paused: true, pending: 1, running: 0 },
        }));
        renderApp('/activity?tab=autopilot', <ActivityPage />);
        await tick(0);

        fireEvent.click(screen.getByRole('button', { name: 'Resume translations' }));
        await tick(0);
        expect(api.resumeQueue).toHaveBeenCalledTimes(1);
        expect(api.pauseQueue).not.toHaveBeenCalled();
        expect(api.getQueue).not.toHaveBeenCalled();
    });

    it('sends no review count request through queue_updated bursts and refreshes on review events', async () => {
        renderApp('/', <div />);
        await tick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await tick(0);
        const send = (type) => act(() => {
            window.dispatchEvent(new CustomEvent('omnisub:event', { detail: { type } }));
        });

        api.getGlobalReviewCount.mockClear();
        for (let i = 0; i < 120; i += 1) {
            send('queue_updated');
            await tick(500);
        }
        expect(api.getGlobalReviewCount).toHaveBeenCalledTimes(0);

        for (const type of ['review_updated', 'agent_submission', 'task_completed', 'sync_completed']) {
            api.getGlobalReviewCount.mockClear();
            send(type);
            await tick(1100);
            expect(api.getGlobalReviewCount, type).toHaveBeenCalledTimes(1);
        }
    });
});

describe('TopBar requests (#643)', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        MockWebSocket.instances = [];
        vi.stubGlobal('WebSocket', MockWebSocket);
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        localStorage.clear();
        vi.clearAllMocks();
        setupDefaultMocks();
    });
    afterEach(() => {
        vi.unstubAllGlobals();
        vi.useRealTimers();
    });
    const counts = () => [api.getGlobalReviewCount.mock.calls.length, api.getUpdateStatus.mock.calls.length];

    it('asks for nothing in 10 minutes with the WebSocket, for updates at 15, and for the count on reconnect', async () => {
        renderApp('/', <div />);
        await tick(0);
        expect(counts()).toEqual([1, 1]);
        act(() => { MockWebSocket.instances[0].open(); });
        await tick(0);
        clearApiCounts();
        await tick(10 * 60 * 1000);
        expect(counts()).toEqual([0, 0]);
        await tick(5 * 60 * 1000);
        expect(counts()).toEqual([0, 1]);

        // Without it the count is polled once a minute; what was missed is read once it is back.
        act(() => { MockWebSocket.instances.at(-1).close(); });
        await tick(0);
        clearApiCounts();
        await tick(60000);
        expect(counts()[0]).toBe(1);

        expect(MockWebSocket.instances).toHaveLength(2);   // the new connection, still opening
        clearApiCounts();
        act(() => { MockWebSocket.instances.at(-1).open(); });
        await tick(0);
        expect(counts()[0]).toBe(1);
        await tick(60000);
        expect(counts()[0]).toBe(1);
    });
});
