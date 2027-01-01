import { Profiler } from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const profilerCounts = {
    autopilotPanel: 0,
    itemDrawer: 0,
    nonWaitingRows: 0,
    waitingRows: 0,
};

const resetProfilerCounts = () => {
    profilerCounts.autopilotPanel = 0;
    profilerCounts.itemDrawer = 0;
    profilerCounts.nonWaitingRows = 0;
    profilerCounts.waitingRows = 0;
};

vi.mock('../api', () => ({
    api: {
        getAgentRunner: vi.fn(),
        getQueue: vi.fn(),
        getAutopilotStatus: vi.fn(),
        getAutopilotItems: vi.fn(),
        getAutopilotItem: vi.fn(),
        retryAutopilotItem: vi.fn(),
        skipAutopilotItem: vi.fn(),
        autopilotItemNow: vi.fn(),
    },
}));

let mockJobsValue = null;
vi.mock('../context/JobContext', () => ({
    useJobs: () => mockJobsValue,
    useJobActions: () => ({
        cancelJob: (...args) => mockJobsValue?.cancelJob?.(...args),
        removeJob: (...args) => mockJobsValue?.removeJob?.(...args),
        refresh: (...args) => mockJobsValue?.refresh?.(...args),
    }),
    useJobSelector: (selector) => selector({
        snapshot: mockJobsValue?.snapshot ?? null,
        activeJobs: mockJobsValue?.activeJobs ?? {},
    }),
    useJobStore: () => ({
        getSnapshot: () => ({
            snapshot: mockJobsValue?.snapshot ?? null,
            activeJobs: mockJobsValue?.activeJobs ?? {},
        }),
        subscribe: () => () => {},
    }),
    useWsConnected: () => true,
}));

const toast = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() };
vi.mock('../context/ToastContext', () => ({
    useToast: () => toast,
}));

vi.mock('../components/autopilot/AutopilotPanel', async () => {
    const actual = await vi.importActual('../components/autopilot/AutopilotPanel');
    const ActualAutopilotPanel = actual.default;
    const ProfiledAutopilotPanel = (props) => (
        <Profiler id="AutopilotPanel" onRender={() => { profilerCounts.autopilotPanel += 1; }}>
            <ActualAutopilotPanel {...props} />
        </Profiler>
    );
    return { default: ProfiledAutopilotPanel };
});

vi.mock('../components/autopilot/ItemDrawer', async () => {
    const actual = await vi.importActual('../components/autopilot/ItemDrawer');
    const ActualItemDrawer = actual.default;
    const ProfiledItemDrawer = (props) => (
        <Profiler id="ItemDrawer" onRender={() => { profilerCounts.itemDrawer += 1; }}>
            <ActualItemDrawer {...props} />
        </Profiler>
    );
    return { default: ProfiledItemDrawer };
});

vi.mock('../components/autopilot/StateChip', async () => {
    const actual = await vi.importActual('../components/autopilot/StateChip');
    const ActualStateChip = actual.default;
    const ProfiledStateChip = (props) => (
        <Profiler
            id={`StateChip-${props.state}`}
            onRender={() => {
                if (props.state === 'waiting') profilerCounts.waitingRows += 1;
                else profilerCounts.nonWaitingRows += 1;
            }}
        >
            <ActualStateChip {...props} />
        </Profiler>
    );
    return { default: ProfiledStateChip };
});

import { api } from '../api';
import ActivityPage from '../components/activity/ActivityPage';
import ItemsTable from '../components/autopilot/ItemsTable';

const tick = async (ms) => {
    await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
    });
};

const makeItem = (over = {}) => ({
    id: 'item-1',
    source: 'sonarr',
    kind: 'episode',
    title: 'Severance',
    season: 1,
    episode: 1,
    media_path: '/tv/Severance.S01E01.mkv',
    state: 'done',
    reason: null,
    detail: null,
    detected_at: '2026-12-22T10:00:00Z',
    due_at: null,
    updated_at: '2026-12-22T10:05:00Z',
    attempts: 1,
    next_attempt_at: null,
    source_kind: 'embedded_srt',
    outputs: ['/tv/Severance.S01E01.el.srt'],
    events: [{ t: '2026-12-22T10:05:00Z', state: 'done', message: 'Translated' }],
    ...over,
});

const makeJobsContext = (over = {}) => ({
    activeJobs: {},
    finishedJobs: [],
    snapshot: {
        ts: 1,
        jobs: [],
        queue: [],
        runner: {
            status: 'running',
            running: true,
            paused: false,
            message: 'Translating',
            lanes: [{ lane: 1, task: 't1', project: 'Severance', episode: 'S01E01', state: 'translating' }],
            config: { engine: 'antigravity' },
            session: { episodes: 1, lines: 120, calls: 2 },
        },
        worker: { paused: false, pending: 0, running: 0 },
        summary: { pending: 0, running: 1, completed_today: 2, failed: 0 },
        translation_engine: 'agent',
        engines: { second_engine: 'off', engines: {} },
        ...over.snapshot,
    },
    refresh: vi.fn(async () => {}),
    cancelJob: vi.fn(),
    dismissJob: vi.fn(),
    ...over,
});

describe('ActivityPage and Autopilot render-churn isolation', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        vi.setSystemTime(new Date('2026-12-22T10:10:00Z'));
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        vi.resetAllMocks();
        resetProfilerCounts();
        mockJobsValue = makeJobsContext();
    });

    afterEach(() => {
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        vi.useRealTimers();
    });

    it('Case 1: performs 0 AutopilotPanel re-renders during 10s of active 3s runner polls', async () => {
        let pollSeq = 0;
        api.getAgentRunner.mockImplementation(async () => {
            pollSeq += 1;
            return {
                status: 200,
                headers: { etag: `W/"runner-${pollSeq}"` },
                data: {
                    status: 'running',
                    running: true,
                    paused: false,
                    message: `Step ${pollSeq}`,
                    lanes: [{ lane: 1, task: 't1', project: 'Severance', episode: 'S01E01', state: 'translating', units_done: pollSeq * 10, units_total: 100 }],
                    config: { engine: 'antigravity' },
                    session: { episodes: 1, lines: pollSeq * 10, calls: pollSeq },
                    log_seq: pollSeq,
                    log: [{ seq: pollSeq, t: '10:10:00', level: 'info', text: `Log line ${pollSeq}` }],
                },
            };
        });
        api.getQueue
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"q-1"' },
                data: { items: [], paused: false, summary: {}, rate_limits: {} },
            })
            .mockResolvedValue({ status: 304, headers: { etag: 'W/"q-1"' }, data: '' });
        api.getAutopilotStatus
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"ap-st-1"' },
                data: { enabled: true, running: true, counts: { done: 5 }, language: { name: 'Greek' } },
            })
            .mockResolvedValue({ status: 304, headers: { etag: 'W/"ap-st-1"' }, data: '' });
        api.getAutopilotItems
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"ap-it-1"' },
                data: { items: [makeItem({ id: 'done-1', state: 'done' })], total: 1 },
            })
            .mockResolvedValue({ status: 304, headers: { etag: 'W/"ap-it-1"' }, data: '' });

        render(
            <MemoryRouter initialEntries={['/activity?tab=autopilot']}>
                <ActivityPage />
            </MemoryRouter>,
        );

        await tick(0);
        expect(screen.getByText('Severance S01E01')).toBeInTheDocument();
        expect(api.getAgentRunner).toHaveBeenCalledTimes(1);

        // With the log closed the runner is not polled at all.
        await tick(10000);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(1);

        // Open the log, reset counters, then advance 10s (3 runner polls at 3s, 6s, 9s).
        fireEvent.click(screen.getByRole('button', { name: /show log/i }));
        await tick(0);
        resetProfilerCounts();
        const runnerCallsBefore = api.getAgentRunner.mock.calls.length;

        await tick(10000);

        expect(api.getAgentRunner.mock.calls.length - runnerCallsBefore).toBe(3);
        expect(profilerCounts.autopilotPanel).toBe(0);
    });

    it('derives QueueStats engine from JobContext snapshot when ActivityPage renders the queue tab', async () => {
        mockJobsValue = makeJobsContext({
            snapshot: {
                translation_engine: 'model',
                engines: { second_engine: 'off', engines: {} },
                worker: { paused: false, pending: 0, running: 0 },
                summary: { pending: 0, running: 0, completed_today: 1, failed: 0, paused_daily_limit: 2 },
            },
        });
        api.getQueue.mockResolvedValue({
            status: 200,
            data: {
                items: [],
                paused: false,
                summary: { pending: 0, running: 0, completed_today: 1, failed: 0, paused_daily_limit: 2 },
                rate_limits: {},
            },
        });

        render(
            <MemoryRouter initialEntries={['/activity']}>
                <ActivityPage />
            </MemoryRouter>,
        );

        await tick(0);

        // QueueStats only renders "Out of quota" when engine === 'model'.
        expect(screen.getByText('Out of quota')).toBeInTheDocument();
        expect(api.getAgentRunner).not.toHaveBeenCalled();
    });

    it('Case 2: performs 0 non-waiting row renders, 0 ItemDrawer re-renders, and 0 window keydown listeners over 10s', async () => {
        const waitingItem = makeItem({
            id: 'wait-1',
            title: 'Waiting Show',
            state: 'waiting',
            due_at: '2026-12-22T10:12:00Z',
        });
        const doneItems = Array.from({ length: 24 }, (_, i) => makeItem({
            id: `done-${i + 1}`,
            title: `Done Show ${i + 1}`,
            episode: i + 1,
            state: 'done',
        }));

        api.getAutopilotItems
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"items-1"' },
                data: { items: [waitingItem, ...doneItems], total: 25 },
            })
            .mockResolvedValue({ status: 304, headers: { etag: 'W/"items-1"' }, data: '' });

        api.getAutopilotItem.mockResolvedValue({
            status: 200,
            headers: { etag: 'W/"item-done-1"' },
            data: doneItems[0],
        });

        const addSpy = vi.spyOn(window, 'addEventListener');
        const removeSpy = vi.spyOn(window, 'removeEventListener');

        render(<ItemsTable state="" onStateChange={vi.fn()} toast={toast} activeCount={1} />);
        await tick(0);

        expect(screen.getByText('checks in 2:00')).toBeInTheDocument();

        // Open ItemDrawer on a done item
        fireEvent.click(screen.getByText('Done Show 1 S01E01'));
        await tick(0);
        expect(screen.getByRole('dialog', { name: 'Done Show 1 S01E01' })).toBeInTheDocument();

        const keydownAddsBefore = addSpy.mock.calls.filter(([evt]) => evt === 'keydown').length;
        const keydownRemovesBefore = removeSpy.mock.calls.filter(([evt]) => evt === 'keydown').length;
        expect(keydownAddsBefore).toBe(0);
        expect(keydownRemovesBefore).toBe(0);

        // Reset profiler counts after initial mount/drawer open, then advance 10 seconds (10 countdown ticks).
        resetProfilerCounts();

        await tick(10000);

        expect(screen.getByText('checks in 1:50')).toBeInTheDocument();
        expect(profilerCounts.nonWaitingRows).toBe(0);
        expect(profilerCounts.itemDrawer).toBe(0);

        // Close drawer with Escape (handled natively by DialogShell onCancel) with zero window keydown churn.
        fireEvent.keyDown(window, { key: 'Escape' });
        expect(screen.queryByRole('dialog', { name: 'Done Show 1 S01E01' })).not.toBeInTheDocument();

        const keydownAddsTotal = addSpy.mock.calls.filter(([evt]) => evt === 'keydown').length;
        const keydownRemovesTotal = removeSpy.mock.calls.filter(([evt]) => evt === 'keydown').length;
        expect(keydownAddsTotal).toBe(0);
        expect(keydownRemovesTotal).toBe(0);

        addSpy.mockRestore();
        removeSpy.mockRestore();
    });

    it('updates waiting row countdown every second, pauses when document.hidden is true, and closes ItemDrawer on Escape', async () => {
        const waitingItem = makeItem({
            id: 'wait-1',
            title: 'Waiting Show',
            state: 'waiting',
            due_at: '2026-12-22T10:12:00Z',
        });

        api.getAutopilotItems
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"w-1"' },
                data: { items: [waitingItem], total: 1 },
            })
            .mockResolvedValue({ status: 304, headers: { etag: 'W/"w-1"' }, data: '' });

        api.getAutopilotItem.mockResolvedValue({
            status: 200,
            headers: { etag: 'W/"item-w-1"' },
            data: waitingItem,
        });

        render(<ItemsTable state="" onStateChange={vi.fn()} toast={toast} activeCount={1} />);
        await tick(0);

        expect(screen.getByText('checks in 2:00')).toBeInTheDocument();

        // Ticks every second while visible
        await tick(1000);
        expect(screen.getByText('checks in 1:59')).toBeInTheDocument();

        await tick(1000);
        expect(screen.getByText('checks in 1:58')).toBeInTheDocument();

        // Pauses while document.hidden is true
        Object.defineProperty(document, 'hidden', { value: true, configurable: true });
        await tick(5000);
        expect(screen.getByText('checks in 1:58')).toBeInTheDocument();

        // Resumes updating once visible again
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        await tick(1000);
        expect(screen.getByText('checks in 1:52')).toBeInTheDocument();

        // Open ItemDrawer on the waiting item, confirm drawer countdown renders, and Escape closes it
        fireEvent.click(screen.getByText('Waiting Show S01E01'));
        await tick(0);
        expect(screen.getByRole('dialog', { name: 'Waiting Show S01E01' })).toBeInTheDocument();
        expect(screen.getByText('(in 1:52)')).toBeInTheDocument();

        fireEvent.keyDown(window, { key: 'Escape' });
        expect(screen.queryByRole('dialog', { name: 'Waiting Show S01E01' })).not.toBeInTheDocument();
    });
});

describe('Autopilot changes announced over the WebSocket (#628)', () => {
    const list = (n, over = {}) => ({
        status: 200, headers: { etag: `W/"items-${n}"` },
        data: {
            items: Array.from({ length: 50 }, (_, i) => makeItem({
                id: `i${i}`, title: `Show ${i}`, ...(i === 0 ? { updated_at: `2026-12-22T10:05:${10 + n}Z`, attempts: n, ...over } : {}),
            })),
            total: 50,
        },
    });
    const send = (data) => act(() => {
        window.dispatchEvent(new CustomEvent('omnisub:event', { detail: { type: 'autopilot_updated', data } }));
    });

    beforeEach(() => {
        vi.useFakeTimers();
        vi.setSystemTime(new Date('2026-12-22T10:10:00Z'));
        vi.resetAllMocks();
        resetProfilerCounts();
    });
    afterEach(() => vi.useRealTimers());

    it('renders only the row that changed: 10 rows for 10 updates of one of 50 items', async () => {
        let n = 0;
        api.getAutopilotItems.mockImplementation(async () => { n += 1; return list(n); });
        render(<ItemsTable state="" onStateChange={vi.fn()} toast={toast} />);
        await tick(0);
        resetProfilerCounts();
        for (let i = 0; i < 10; i += 1) {
            send({ item_id: 'i0', reason: 'transition' });
            await tick(1100);
        }
        expect(n).toBe(11);
        expect(profilerCounts.nonWaitingRows).toBe(10);
    });

    it('sends at most 6 requests in a minute with an active item open', async () => {
        const active = makeItem({ state: 'translating' });
        api.getAutopilotItems.mockResolvedValue({ status: 200, headers: {}, data: { items: [active], total: 1 } });
        api.getAutopilotItem.mockResolvedValue({ status: 200, headers: {}, data: active });
        api.getAutopilotStatus.mockResolvedValue({ status: 200, headers: {}, data: { enabled: true, running: true, counts: { translating: 1 } } });
        api.getQueue.mockResolvedValue({ status: 200, data: { items: [] } });
        api.getAgentRunner.mockResolvedValue({ status: 200, data: { lanes: [], log: [] } });
        mockJobsValue = makeJobsContext();
        render(<MemoryRouter initialEntries={['/activity?tab=autopilot']}><ActivityPage /></MemoryRouter>);
        await tick(0);
        fireEvent.click(screen.getByText('Severance S01E01'));
        await tick(0);
        const calls = [api.getAutopilotItems, api.getAutopilotItem, api.getAutopilotStatus];
        calls.forEach(c => { expect(c).toHaveBeenCalled(); c.mockClear(); });
        await tick(60000);
        const total = calls.reduce((sum, c) => sum + c.mock.calls.length, 0);
        expect(total).toBeGreaterThan(0);
        expect(total).toBeLessThanOrEqual(6);

        // An event refreshes the status and the table too.
        calls.forEach(c => c.mockClear());
        send({ item_id: 'item-1' });
        await tick(0);
        calls.forEach(c => expect(c).toHaveBeenCalledTimes(1));
    });

    it('refreshes the open item only for an event about it, or about no single item', async () => {
        const item = makeItem();
        api.getAutopilotItems.mockResolvedValue({ status: 200, headers: {}, data: { items: [item], total: 1 } });
        api.getAutopilotItem.mockResolvedValue({ status: 200, headers: {}, data: item });
        render(<ItemsTable state="" onStateChange={vi.fn()} toast={toast} />);
        await tick(0);
        fireEvent.click(screen.getByText('Severance S01E01'));
        await tick(1100);
        for (const [data, requests] of [[{ item_id: 'other' }, 0], [{ item_id: 'item-1' }, 1], [{ reason: 'prune' }, 1]]) {
            api.getAutopilotItem.mockClear();
            api.getAutopilotItems.mockClear();
            send(data);
            await tick(1100);
            expect(api.getAutopilotItem).toHaveBeenCalledTimes(requests);
            expect(api.getAutopilotItems).toHaveBeenCalledTimes(1);
        }
    });
});
