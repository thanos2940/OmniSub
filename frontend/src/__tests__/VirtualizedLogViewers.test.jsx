import { Profiler, useState } from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));

const mockJobsState = {
    activeJobs: {},
    snapshot: null,
    cancelJob: vi.fn(),
    removeJob: vi.fn(),
    refresh: vi.fn(),
};
vi.mock('../context/JobContext', () => ({
    useJobs: () => mockJobsState,
    useJobActions: () => ({
        cancelJob: (...args) => mockJobsState.cancelJob(...args),
        removeJob: (...args) => mockJobsState.removeJob(...args),
        refresh: (...args) => mockJobsState.refresh(...args),
    }),
    useJobSelector: (selector) => selector(mockJobsState),
    useJobStore: () => ({ getSnapshot: () => mockJobsState, subscribe: () => () => {} }),
    useWsConnected: () => false,
}));

const mockRunnerState = {
    info: { running: true, message: 'idle' },
    engine: 'model',
    engines: ['model'],
    queue: {},
    loading: false,
    tick: 0,
};
vi.mock('../components/activity/useRunnerStatus', () => ({
    default: () => mockRunnerState,
    describeRunner: () => ({ label: 'Idle', tone: 'neutral' }),
}));

vi.mock('../components/queue/AgentRunnerPanel', () => ({ default: () => <div data-testid="agent-runner-panel" /> }));
vi.mock('../components/queue/QueueStats', () => ({ default: () => <div data-testid="queue-stats" /> }));
vi.mock('../components/autopilot/AutopilotPanel', () => ({ default: () => <div data-testid="autopilot-panel" /> }));
vi.mock('../components/activity/LiveWorkList', () => ({ default: () => <div data-testid="live-work-list" /> }));
vi.mock('../components/queue/QueueItemList', () => ({
    default: ({ items, onViewLogs }) => (
        <div data-testid="queue-item-list">
            {items.map((item) => (
                <button key={item.id} type="button" onClick={() => onViewLogs(item.id, item.title || `Job ${item.id}`)}>
                    View Logs {item.id}
                </button>
            ))}
        </div>
    ),
}));

vi.mock('../api', () => ({
    api: {
        getSystemLogList: vi.fn(),
        getSystemLog: vi.fn(),
        getQueue: vi.fn(),
        getQueueItemLogs: vi.fn(),
        getJob: vi.fn(),
    },
    saveBlob: vi.fn(),
}));

let modalCommits = 0;
vi.mock('../components/queue/QueueLogsModal', async (importOriginal) => {
    const { memo } = await import('react');
    const mod = await importOriginal();
    const RealModal = mod.default;
    const ProfiledQueueLogsModal = memo(function ProfiledQueueLogsModal(props) {
        return (
            <Profiler
                id="queue-logs-modal"
                onRender={() => {
                    modalCommits += 1;
                }}
            >
                <RealModal {...props} />
            </Profiler>
        );
    });
    return { ...mod, default: ProfiledQueueLogsModal };
});

import { api, saveBlob } from '../api';
import VirtualizedLogList from '../components/common/VirtualizedLogList';
import LogsPanel from '../components/system/LogsPanel';
import QueueLogsModal from '../components/queue/QueueLogsModal';
import ActivityPage from '../components/activity/ActivityPage';

const makeSystemLines = (count) =>
    Array.from({ length: count }, (_, i) => {
        if (i % 50 === 0) return `2026-12-22 10:00:00 ERROR Failed to process item ${i}`;
        if (i % 25 === 0) return `2026-12-22 10:00:00 WARNING Slow response for item ${i}`;
        return `2026-12-22 10:00:00 INFO Processed subtitle line ${i} successfully`;
    });

const makeJobLines = (count) =>
    Array.from({ length: count }, (_, i) => {
        if (i % 40 === 0) return `[job] Error during chunk ${i}`;
        if (i % 20 === 0) return `[job] Warning: rate limit approached on chunk ${i}`;
        if (i % 10 === 0) return `[job] Saved checkpoint file for chunk ${i}`;
        return `[job] Translating segment ${i}`;
    });

const LOGS_PANEL_REGEX_SOURCES = new Set([
    String(/\b(ERROR|CRITICAL|Traceback|Exception)\b/),
    String(/\bWARN(ING)?\b/),
]);

const QUEUE_MODAL_REGEX_SOURCES = new Set([
    String(/(failed|failure|error|exception)/),
    String(/(warning|incomplete|limit)/),
    String(/(export|saved|stored|checkpoint file)/),
]);

const trackLineClassRegex = (patternSet) => {
    const origTest = RegExp.prototype.test;
    const counter = { calls: 0 };
    vi.spyOn(RegExp.prototype, 'test').mockImplementation(function trackedTest(str) {
        if (patternSet.has(String(this))) counter.calls += 1;
        return origTest.call(this, str);
    });
    return counter;
};

const LOG_LIST = [
    { name: 'ombisub', file: 'ombisub.log', size: 204800, modified: '2026-12-22T10:00:00Z' },
];

describe('VirtualizedLogList', () => {
    it('renders small lists directly so all lines are queryable in JSDOM', () => {
        const items = [
            { text: 'alpha', className: 'text-gray-800' },
            { text: 'beta', className: 'text-amber-600' },
            { text: 'gamma', className: 'text-rose-600' },
        ];
        const { container } = render(
            <VirtualizedLogList items={items} role="log" aria-label="Log lines" />,
        );
        expect(container.querySelectorAll('[data-log-line]')).toHaveLength(3);
        expect(screen.getByText('alpha')).toBeTruthy();
        expect(screen.getByText('gamma')).toBeTruthy();
    });

    it('virtualizes large lists using fallback height in JSDOM and mounts fewer than 100 rows', () => {
        const items = makeSystemLines(2000).map((text) => ({ text, className: 'text-gray-800' }));
        const { container } = render(
            <VirtualizedLogList items={items} wrap={false} role="log" aria-label="Log lines" />,
        );
        const rows = container.querySelectorAll('[data-log-line]');
        expect(rows.length).toBeGreaterThan(0);
        expect(rows.length).toBeLessThan(100);
        expect(rows[0].className).toContain('whitespace-pre');
        expect(rows[0].className).toContain('min-w-full');
        expect(rows[0].className).not.toContain('whitespace-pre-wrap');
    });
});

describe('LogsPanel virtualization and precomputed metadata', () => {
    beforeEach(() => {
        toast.success.mockClear();
        toast.error.mockClear();
        toast.info.mockClear();
        saveBlob.mockClear();
        api.getSystemLogList.mockReset();
        api.getSystemLog.mockReset();
        api.getSystemLogList.mockResolvedValue({ data: { logs: LOG_LIST } });
    });

    afterEach(() => {
        vi.restoreAllMocks();
    });

    it('mounts fewer than 100 line divs for 2,000 lines and runs zero regex calls on toggles and filter typing', async () => {
        const lines2000 = makeSystemLines(2000);
        api.getSystemLog.mockResolvedValue({
            status: 200,
            headers: { etag: 'W/"big-1"' },
            data: { name: 'ombisub', lines: lines2000, size: 204800, modified: '2026-12-22T10:00:00Z' },
        });

        const regexCounter = trackLineClassRegex(LOGS_PANEL_REGEX_SOURCES);

        const { container } = render(<LogsPanel />);
        await act(async () => {
            await Promise.resolve();
            await Promise.resolve();
        });

        // Initial snapshot computes metadata once across all 2,000 lines.
        expect(regexCounter.calls).toBeGreaterThan(2000);
        regexCounter.calls = 0;

        const logBox = container.querySelector('[role="log"][aria-label="Log lines"]');
        expect(logBox).toBeTruthy();

        const initialRows = logBox.querySelectorAll('[data-log-line]');
        expect(initialRows.length).toBeGreaterThan(0);
        expect(initialRows.length).toBeLessThan(100);

        // Verify exact regex highlight classes on initial lines.
        expect(initialRows[0].className).toContain('text-rose-600');
        expect(initialRows[0].className).toContain('dark:text-rose-400');
        expect(initialRows[25].className).toContain('text-amber-600');
        expect(initialRows[25].className).toContain('dark:text-amber-400');
        expect(initialRows[1].className).toContain('text-gray-800');
        expect(initialRows[1].className).toContain('dark:text-gray-200');

        // Toggle wrap off and back on -> zero regex calls and classes update cleanly.
        const wrapSwitch = screen.getByRole('switch', { name: /wrap long lines/i });
        fireEvent.click(wrapSwitch);
        expect(logBox.querySelector('[data-log-line]').className).toContain('whitespace-pre');
        expect(logBox.querySelector('[data-log-line]').className).not.toContain('whitespace-pre-wrap');

        fireEvent.click(wrapSwitch);
        expect(logBox.querySelector('[data-log-line]').className).toContain('whitespace-pre-wrap');
        expect(regexCounter.calls).toBe(0);

        // Toggle auto-refresh on and off -> zero regex calls.
        const autoSwitch = screen.getByRole('switch', { name: /refresh every 5 seconds/i });
        fireEvent.click(autoSwitch);
        fireEvent.click(autoSwitch);
        expect(regexCounter.calls).toBe(0);

        // Type 5 filter keystrokes -> zero regex calls, immediate input value, fast update.
        const filterInput = screen.getByLabelText('Filter');
        const queries = ['e', 'er', 'err', 'erro', 'error'];
        const start = performance.now();
        for (const q of queries) {
            fireEvent.change(filterInput, { target: { value: q } });
            expect(filterInput.value).toBe(q);
        }
        const elapsedMs = performance.now() - start;

        expect(regexCounter.calls).toBe(0);
        expect(screen.getByText(/Showing 40 of the last 2000 lines\./)).toBeTruthy();
        expect(logBox.querySelectorAll('[data-log-line]')).toHaveLength(40);
        expect(elapsedMs).toBeLessThan(1500);

        // Download still exports all 2,000 backing lines even while filtered/virtualized.
        fireEvent.click(screen.getByRole('button', { name: /download/i }));
        expect(saveBlob).toHaveBeenCalledTimes(1);
        const [blob, filename] = saveBlob.mock.calls[0];
        expect(filename).toBe('ombisub.txt');
        expect(blob).toBeInstanceOf(Blob);
        const exported = await new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve(String(reader.result));
            reader.onerror = reject;
            reader.readAsText(blob);
        });
        expect(exported).toBe(`${lines2000.join('\n')}\n`);
    });

    it('preserves sticky bottom scroll when near bottom and pauses auto-scroll when scrolled up', async () => {
        api.getSystemLog
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"s-1"' },
                data: { name: 'ombisub', lines: ['line 1', 'line 2'], size: 20, modified: '2026-12-22T10:00:00Z' },
            })
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"s-2"' },
                data: { name: 'ombisub', lines: ['line 1', 'line 2', 'line 3'], size: 30, modified: '2026-12-22T10:00:05Z' },
            })
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"s-3"' },
                data: { name: 'ombisub', lines: ['line 1', 'line 2', 'line 3', 'line 4'], size: 40, modified: '2026-12-22T10:00:10Z' },
            });

        const { container } = render(<LogsPanel />);
        await act(async () => {
            await Promise.resolve();
            await Promise.resolve();
        });

        const logBox = container.querySelector('[role="log"]');
        let mockScrollHeight = 1000;
        let mockClientHeight = 400;
        Object.defineProperty(logBox, 'scrollHeight', { configurable: true, get: () => mockScrollHeight });
        Object.defineProperty(logBox, 'clientHeight', { configurable: true, get: () => mockClientHeight });

        // Near bottom: stick.current stays true -> next refresh scrolls to new scrollHeight.
        logBox.scrollTop = 580;
        fireEvent.scroll(logBox);
        mockScrollHeight = 1200;
        fireEvent.click(screen.getByRole('button', { name: /refresh/i }));
        await act(async () => {
            await Promise.resolve();
            await Promise.resolve();
        });
        expect(logBox.scrollTop).toBe(1200);

        // User scrolls up far from bottom -> stick.current becomes false -> refresh leaves scrollTop intact.
        logBox.scrollTop = 100;
        fireEvent.scroll(logBox);
        mockScrollHeight = 1400;
        fireEvent.click(screen.getByRole('button', { name: /refresh/i }));
        await act(async () => {
            await Promise.resolve();
            await Promise.resolve();
        });
        expect(logBox.scrollTop).toBe(100);
    });
});

describe('QueueLogsModal virtualization, copy, and ActivityPage polling isolation', () => {
    beforeEach(() => {
        modalCommits = 0;
        toast.success.mockClear();
        toast.error.mockClear();
        toast.info.mockClear();
        api.getQueue.mockReset();
        api.getQueueItemLogs.mockReset();
        api.getJob.mockReset();
        mockJobsState.activeJobs = {};
        mockJobsState.snapshot = null;
        mockRunnerState.tick = 0;
    });

    afterEach(() => {
        vi.restoreAllMocks();
    });

    it('virtualizes 1,000 lines to fewer than 100 mounted divs, preserves highlight classes, and copies full log', async () => {
        const lines1000 = makeJobLines(1000);
        const writeText = vi.fn().mockResolvedValue(undefined);
        Object.defineProperty(navigator, 'clipboard', {
            configurable: true,
            value: { writeText },
        });

        const onClose = vi.fn();
        render(<QueueLogsModal logs={{ title: 'Episode 01', lines: lines1000 }} onClose={onClose} />);

        const rows = document.querySelectorAll('[data-log-line]');
        expect(rows.length).toBeGreaterThan(0);
        expect(rows.length).toBeLessThan(100);

        // Verify exact QueueLogsModal regex classes.
        expect(rows[0].className).toContain('text-rose-400');
        expect(rows[20].className).toContain('text-amber-400');
        expect(rows[10].className).toContain('text-emerald-400');
        expect(rows[1].className).toContain('text-gray-300');

        // Copy copies all 1,000 backing lines.
        await act(async () => {
            fireEvent.click(screen.getByRole('button', { name: /copy/i }));
        });
        expect(writeText).toHaveBeenCalledWith(lines1000.join('\n'));
        expect(toast.info).toHaveBeenCalledWith('Log copied.');
    });

    it('copies without navigator.clipboard (plain HTTP): the text is selected inside the open dialog, outside it is inert', async () => {
        Object.defineProperty(navigator, 'clipboard', { configurable: true, value: undefined });
        const copied = [];
        document.execCommand = vi.fn(() => {
            const field = document.querySelector('textarea');
            copied.push({ text: field.value, inDialog: !!field.closest('dialog[open]') });
            return copied.length === 1;
        });
        try {
            render(<QueueLogsModal logs={{ title: 'Episode 01', lines: ['first', 'second'] }} onClose={vi.fn()} />);
            const button = screen.getByRole('button', { name: /copy/i });

            await act(async () => { fireEvent.click(button); });
            expect(copied).toEqual([{ text: 'first\nsecond', inDialog: true }]);
            expect(toast.info).toHaveBeenCalledWith('Log copied.');
            expect(toast.error).not.toHaveBeenCalled();
            expect(document.querySelector('textarea')).toBeNull();

            await act(async () => { fireEvent.click(button); });   // the browser refuses
            expect(toast.error).toHaveBeenCalledWith('Could not copy the log.');
            expect(document.querySelector('textarea')).toBeNull();
        } finally {
            delete document.execCommand;
        }
    });

    it('commits zero QueueLogsModal updates and zero regex calls across 8 unchanged ActivityPage polling ticks', async () => {
        const lines1000 = makeJobLines(1000);
        api.getQueue.mockResolvedValue({
            status: 200,
            headers: { etag: 'W/"q-1"' },
            data: {
                items: [{ id: 42, status: 'completed', title: 'Episode 42' }],
                summary: {},
                rate_limits: {},
                paused: false,
            },
        });
        api.getQueueItemLogs.mockResolvedValue({ data: { logs: lines1000 } });

        let triggerActivityRerender;
        function Harness() {
            const [, setTick] = useState(0);
            triggerActivityRerender = () => setTick((t) => t + 1);
            return (
                <MemoryRouter>
                    <ActivityPage />
                </MemoryRouter>
            );
        }

        render(<Harness />);
        await act(async () => {
            await Promise.resolve();
            await Promise.resolve();
        });

        const regexCounter = trackLineClassRegex(QUEUE_MODAL_REGEX_SOURCES);

        // Open QueueLogsModal for item 42 (1,000 lines).
        await act(async () => {
            fireEvent.click(screen.getByRole('button', { name: /View Logs 42/i }));
            await Promise.resolve();
        });

        expect(regexCounter.calls).toBeGreaterThan(1000);
        regexCounter.calls = 0;

        const mountedRows = document.querySelectorAll('[data-log-line]');
        expect(mountedRows.length).toBeGreaterThan(0);
        expect(mountedRows.length).toBeLessThan(100);

        const commitsAfterOpen = modalCommits;

        // Simulate 15 seconds of ActivityPage polling:
        // 5 runner status ticks (3s, 6s, 9s, 12s, 15s) + 3 job ticks (5s, 10s, 15s) = 8 ticks
        // where unrelated jobs update or the viewed job has identical log lines.
        const pollSchedule = [
            { kind: 'runner', t: 3000 },
            { kind: 'jobs', t: 5000 },
            { kind: 'runner', t: 6000 },
            { kind: 'runner', t: 9000 },
            { kind: 'jobs', t: 10000 },
            { kind: 'runner', t: 12000 },
            { kind: 'runner', t: 15000 },
            { kind: 'jobs', t: 15000 },
        ];

        for (const tick of pollSchedule) {
            if (tick.kind === 'runner') {
                mockRunnerState.tick += 1;
            } else if (tick.t === 15000) {
                // Fresh activeJobs object AND fresh array instance with identical log lines for bg_42.
                mockJobsState.activeJobs = {
                    bg_42: { id: 'bg_42', status: 'running', progress: 50, logs: [...lines1000] },
                };
            } else {
                // Fresh activeJobs object reference with an unrelated running job.
                mockJobsState.activeJobs = {
                    unrelated: { id: 'bg_999', status: 'running', progress: tick.t / 150, logs: ['other job'] },
                };
            }
            act(() => {
                triggerActivityRerender();
            });
        }

        expect(modalCommits).toBe(commitsAfterOpen);
        expect(regexCounter.calls).toBe(0);

        // When the viewed job actually receives new log lines, the modal updates.
        mockJobsState.activeJobs = {
            bg_42: { id: 'bg_42', status: 'running', logs: [...lines1000, '[job] Saved final output'] },
        };
        act(() => {
            triggerActivityRerender();
        });

        expect(modalCommits).toBeGreaterThan(commitsAfterOpen);
    });

    it('preserves fetched queue logs when synthesized bg_ card has empty logs', async () => {
        const fetchedLines = ['[queue] Loaded episode', '[queue] Translating batch 1'];
        mockJobsState.activeJobs = {
            bg_42: { id: 'bg_42', status: 'running', progress: 25, logs: [] },
        };
        api.getQueue.mockResolvedValue({
            status: 200,
            headers: { etag: 'W/"q-2"' },
            data: {
                items: [{ id: 42, status: 'running', title: 'Episode 42' }],
                summary: {},
                rate_limits: {},
                paused: false,
            },
        });
        api.getQueueItemLogs.mockResolvedValue({ data: { logs: fetchedLines } });

        render(
            <MemoryRouter>
                <ActivityPage />
            </MemoryRouter>
        );
        await act(async () => {
            await Promise.resolve();
            await Promise.resolve();
        });

        await act(async () => {
            fireEvent.click(screen.getByRole('button', { name: /View Logs 42/i }));
            await Promise.resolve();
        });

        expect(api.getQueueItemLogs).toHaveBeenCalledWith(42);
        expect(screen.getByText('[queue] Loaded episode')).toBeInTheDocument();
        expect(screen.getByText('[queue] Translating batch 1')).toBeInTheDocument();
    });
});

describe('log viewers and new lines (#642)', () => {
    afterEach(() => { vi.restoreAllMocks(); });

    it('QueueLogsModal looks at the new lines only, and at all of another log', () => {
        const lines = makeJobLines(1000);
        const view = (title, rows) => <QueueLogsModal logs={{ title, lines: rows }} onClose={noop} />;
        const noop = () => {};
        const counter = trackLineClassRegex(QUEUE_MODAL_REGEX_SOURCES);
        const { rerender } = render(view('Job 1', lines));
        expect(counter.calls).toBeGreaterThanOrEqual(1000);
        counter.calls = 0;
        rerender(view('Job 1', [...lines, '[job] one more', '[job] and another']));
        expect(counter.calls).toBeGreaterThanOrEqual(2);
        expect(counter.calls).toBeLessThanOrEqual(6);
        counter.calls = 0;
        rerender(view('Job 2', ['[other] first', '[other] second failed']));
        expect(screen.getByText('[other] second failed').className).toMatch(/rose/);
        expect(screen.queryByText('[job] one more')).toBeNull();
    });
});
