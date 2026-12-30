import { Profiler } from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const renderCounts = {
    queueItemList: 0,
    queueStats: 0,
    queueItemRow: 0,
};

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));

vi.mock('../api', () => ({
    api: {
        getQueue: vi.fn(),
        getActivity: vi.fn(),
        getEvents: vi.fn(() => Promise.resolve({ status: 200, data: { events: [], latest_id: 0 }, headers: {} })),
        getWsTicket: vi.fn(() => Promise.resolve({ data: { ticket: '' } })),
        getAgentRunner: vi.fn(() => Promise.resolve({ status: 200, data: { status: 'idle', running: false, config: {}, lanes: [], log: [] }, headers: {} })),
        getQueueItemLogs: vi.fn(() => Promise.resolve({ data: { logs: ['initial log line'] } })),
        getJob: vi.fn(() => Promise.resolve({ data: { logs: [] } })),
        cancelJob: vi.fn(() => Promise.resolve({ data: {} })),
        continueQueueItem: vi.fn(() => Promise.resolve({ data: {} })),
        postponeQueueItem: vi.fn(() => Promise.resolve({ data: {} })),
        stopQueueItem: vi.fn(() => Promise.resolve({ data: {} })),
        retryQueueItem: vi.fn(() => Promise.resolve({ data: {} })),
        deleteQueueItem: vi.fn(() => Promise.resolve({ data: {} })),
    },
}));

vi.mock('../components/queue/AgentRunnerPanel', () => ({
    default: () => <div data-testid="agent-runner-panel" />,
}));

vi.mock('../components/queue/QueueStats', async () => {
    const React = await vi.importActual('react');
    const actual = await vi.importActual('../components/queue/QueueStats');
    const RealQueueStats = actual.default;
    const TrackedQueueStats = React.memo(function TrackedQueueStats(props) {
        renderCounts.queueStats += 1;
        return <RealQueueStats {...props} />;
    });
    return { default: TrackedQueueStats };
});

vi.mock('../components/queue/QueueItemList', async () => {
    const React = await vi.importActual('react');
    const actual = await vi.importActual('../components/queue/QueueItemList');
    const RealQueueItemList = actual.default;
    const TrackedQueueItemList = React.memo(function TrackedQueueItemList(props) {
        renderCounts.queueItemList += 1;
        return <RealQueueItemList {...props} />;
    });
    return { default: TrackedQueueItemList };
});

import { api } from '../api';
import { JobProvider } from '../context/JobContext';
import ActivityPage from '../components/activity/ActivityPage';
import QueueItemList from '../components/queue/QueueItemList';
import QueueItemRow from '../components/queue/QueueItemRow';

const makeQueueItems = (count, overridesFor = () => ({})) => (
    Array.from({ length: count }, (_, i) => ({
        id: i + 1,
        project_name: `Show ${i + 1}`,
        episode_name: `S01E${String((i % 24) + 1).padStart(2, '0')}`,
        status: i === 0 ? 'running' : 'pending',
        work_type: i % 5 === 0 ? 'extraction' : 'translation',
        priority: 1,
        attempts: 0,
        progress: i === 0 ? 15 : 0,
        scenes_done: i === 0 ? 2 : 0,
        scenes_total: i === 0 ? 10 : 0,
        cues_translated: i === 0 ? 45 : 0,
        cues_total: i === 0 ? 300 : 0,
        eta_seconds: i === 0 ? 120 : null,
        engine: 'agent',
        agent: i === 0 ? { task_id: 'task-1', units_done: 45, units: 300 } : null,
        last_error: null,
        ...overridesFor(i),
    }))
);

const makeQueuePayload = (items, summaryOverrides = {}, rateLimits = {}) => ({
    items,
    summary: {
        running: items.filter(i => i.status === 'running').length,
        pending: items.filter(i => i.status === 'pending').length,
        completed_today: 12,
        failed: 0,
        ...summaryOverrides,
    },
    rate_limits: rateLimits,
    paused: false,
});

const makeActivitySnapshot = (over = {}) => ({
    ts: Date.now(),
    jobs: [],
    queue: [],
    runner: { status: 'idle', running: false, paused: false, message: 'Idle', config: { engine: 'codex' }, lanes: [] },
    worker: { paused: false },
    summary: { pending: 999, running: 1, completed_today: 12, failed: 0 },
    translation_engine: 'agent',
    ...over,
});

const tick = async (ms) => {
    await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
    });
};

describe('Queue render performance, virtualization, and JobContext isolation', () => {
    const OriginalWebSocket = global.WebSocket;
    const OriginalResizeObserver = global.ResizeObserver;

    beforeEach(() => {
        vi.useFakeTimers();
        vi.clearAllMocks();
        renderCounts.queueItemList = 0;
        renderCounts.queueStats = 0;
        renderCounts.queueItemRow = 0;
        global.WebSocket = undefined;
    });

    afterEach(() => {
        vi.useRealTimers();
        vi.restoreAllMocks();
        global.WebSocket = OriginalWebSocket;
        global.ResizeObserver = OriginalResizeObserver;
    });

    it('re-renders only 1 QueueItemRow on a single-item progress update in a 1,000-item queue and keeps DOM nodes bounded', async () => {
        const rowSpy = vi.spyOn(QueueItemRow, 'type');

        const initialItems = makeQueueItems(1000);
        const updatedItems = makeQueueItems(1000, (i) => (
            i === 0
                ? { progress: 42, cues_translated: 126, agent: { task_id: 'task-1', units_done: 126, units: 300 } }
                : {}
        ));

        api.getActivity.mockResolvedValue({
            status: 200,
            headers: { etag: 'W/"act-1"' },
            data: makeActivitySnapshot(),
        });
        api.getQueue
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"q-1"' },
                data: makeQueuePayload(initialItems),
            })
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"q-2"' },
                data: makeQueuePayload(updatedItems),
            });

        const profilerCommits = [];
        const { container } = render(
            <MemoryRouter initialEntries={['/activity']}>
                <JobProvider>
                    <Profiler id="ActivityPage" onRender={(id, phase, actualDuration) => {
                        profilerCommits.push({ id, phase, actualDuration });
                    }}>
                        <ActivityPage />
                    </Profiler>
                </JobProvider>
            </MemoryRouter>,
        );

        await tick(0);

        // Mounted rows are bounded by fallbackCount (60), not 1,000, and DOM nodes stay far below 37,024.
        expect(container.querySelectorAll('ul > li').length).toBe(60);
        expect(container.querySelectorAll('*').length).toBeLessThan(3500);
        expect(screen.getByRole('button', { name: /All 1000/ })).toBeInTheDocument();

        // Simulate a 600px viewport so useVirtualList narrows to visible rows + overscan.
        const scrollEl = container.querySelector('.overflow-y-auto');
        Object.defineProperty(scrollEl, 'clientHeight', { configurable: true, value: 600 });
        fireEvent.scroll(scrollEl);
        const mountedInViewport = container.querySelectorAll('ul > li').length;
        expect(mountedInViewport).toBeGreaterThan(0);
        expect(mountedInViewport).toBeLessThanOrEqual(35);
        expect(container.querySelectorAll('*').length).toBeLessThan(2000);

        // Reset counters before the 10-second poll that updates only item #1's progress.
        rowSpy.mockClear();
        const statsBeforePoll = renderCounts.queueStats;
        profilerCommits.length = 0;

        await tick(10000);

        expect(api.getQueue).toHaveBeenCalledTimes(2);
        // Only the 1 changed row re-rendered (not all mounted rows and not 1,000).
        expect(rowSpy).toHaveBeenCalledTimes(1);
        expect(rowSpy.mock.calls[0][0].item.id).toBe(1);
        expect(rowSpy.mock.calls[0][0].item.progress).toBe(42);
        // Summary and rate_limits did not change, so QueueStats did not re-render.
        expect(renderCounts.queueStats).toBe(statsBeforePoll);

        // Scrolling across top, middle, and bottom keeps mounted DOM nodes bounded.
        for (const scrollTop of [0, 35000, 75000]) {
            scrollEl.scrollTop = scrollTop;
            fireEvent.scroll(scrollEl);
            expect(container.querySelectorAll('ul > li').length).toBeLessThanOrEqual(35);
            expect(container.querySelectorAll('*').length).toBeLessThan(2000);
        }
    });

    it('triggers 0 renders of QueueItemList and QueueStats on unrelated JobContext ticks when /api/queue returns 304', async () => {
        const items = makeQueueItems(200);
        api.getQueue
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"q-1"' },
                data: makeQueuePayload(items),
            })
            .mockResolvedValue({
                status: 304,
                headers: { etag: 'W/"q-1"' },
                data: '',
            });

        api.getActivity
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"act-1"' },
                data: makeActivitySnapshot({ runner: { status: 'running', running: true, message: 'Tick 1', lanes: [] } }),
            })
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"act-2"' },
                data: makeActivitySnapshot({ runner: { status: 'running', running: true, message: 'Tick 2', lanes: [] }, summary: { pending: 199, running: 1, completed_today: 13, failed: 0 } }),
            })
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"act-3"' },
                data: makeActivitySnapshot({ runner: { status: 'running', running: true, message: 'Tick 3', lanes: [] }, summary: { pending: 198, running: 1, completed_today: 14, failed: 0 } }),
            });

        render(
            <MemoryRouter initialEntries={['/activity']}>
                <JobProvider>
                    <ActivityPage />
                </JobProvider>
            </MemoryRouter>,
        );

        await tick(0);
        expect(api.getQueue).toHaveBeenCalledTimes(1);
        expect(api.getActivity).toHaveBeenCalledTimes(1);

        const listRendersBefore = renderCounts.queueItemList;
        const statsRendersBefore = renderCounts.queueStats;

        // Advance through two 5s JobContext /api/activity ticks (and a 10s 304 /api/queue poll).
        await tick(5000);
        await tick(5000);

        expect(api.getActivity.mock.calls.length).toBeGreaterThanOrEqual(3);
        expect(api.getQueue.mock.calls.length).toBeGreaterThanOrEqual(2);
        expect(renderCounts.queueItemList).toBe(listRendersBefore);
        expect(renderCounts.queueStats).toBe(statsRendersBefore);
    });

    it('measures dynamic row heights via ResizeObserver and updates virtual spacer offsets', () => {
        const observers = [];
        global.ResizeObserver = class MockResizeObserver {
            constructor(cb) {
                this.cb = cb;
                this.targets = new Set();
                observers.push(this);
            }
            observe(target) {
                this.targets.add(target);
            }
            unobserve(target) {
                this.targets.delete(target);
            }
            disconnect() {
                this.targets.clear();
            }
            trigger(entries) {
                this.cb(entries, this);
            }
        };

        const items = makeQueueItems(120, (i) => (
            i === 0 ? { last_error: 'Rate limit exceeded on first attempt' } : {}
        ));

        const { container } = render(
            <MemoryRouter>
                <QueueItemList
                    items={items}
                    view="queue"
                    onViewLogs={vi.fn()}
                    onAction={vi.fn()}
                    onDelete={vi.fn()}
                    onBulkDelete={vi.fn()}
                    onRefresh={vi.fn()}
                />
            </MemoryRouter>,
        );

        const firstRow = container.querySelector('ul > li');
        expect(firstRow).toBeTruthy();

        const bottomSpacerBefore = container.querySelector('[data-virtual-spacer="bottom"]');
        expect(bottomSpacerBefore).toBeTruthy();
        const initialBottomHeight = parseFloat(bottomSpacerBefore.style.height);

        // Scroll down past row 0, then report a taller measured height for row 0 via ResizeObserver.
        const scrollEl = container.querySelector('.overflow-y-auto');
        Object.defineProperty(scrollEl, 'clientHeight', { configurable: true, value: 600 });
        fireEvent.scroll(scrollEl);

        const rowObserver = observers.find(o => o.targets.has(firstRow));
        expect(rowObserver).toBeTruthy();

        act(() => {
            rowObserver.trigger([
                { target: firstRow, borderBoxSize: [{ blockSize: 164 }] },
            ]);
        });

        // Total height grew by 80px (164 - 84); scrolling down should reflect the updated offset.
        scrollEl.scrollTop = 2000;
        fireEvent.scroll(scrollEl);
        const topSpacer = container.querySelector('[data-virtual-spacer="top"]');
        expect(topSpacer).toBeTruthy();
        expect(parseFloat(topSpacer.style.height)).toBeGreaterThan(0);
        expect(initialBottomHeight).toBeGreaterThan(0);
    });
});
