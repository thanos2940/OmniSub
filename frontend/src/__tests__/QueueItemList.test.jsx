import { render, screen, fireEvent, renderHook, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };

vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../hooks/usePoll', () => ({
    usePoll: () => ({ refresh: vi.fn(() => Promise.resolve()) }),
}));
vi.mock('../api', () => ({
    api: {
        getQueue: vi.fn(() => Promise.resolve({ data: { items: [], summary: {}, rate_limits: {} }, headers: {} })),
        getQueueItemLogs: vi.fn(() => Promise.resolve({ data: { logs: ['fallback log'] } })),
        prepareAgentTask: vi.fn(() => Promise.resolve({ data: { success: true } })),
        continueQueueItem: vi.fn(() => Promise.resolve({})),
        postponeQueueItem: vi.fn(() => Promise.resolve({})),
        releaseQueueItem: vi.fn(() => Promise.resolve({})),
        stopQueueItem: vi.fn(() => Promise.resolve({})),
        retryQueueItem: vi.fn(() => Promise.resolve({})),
        prioritizeQueueItem: vi.fn(() => Promise.resolve({})),
        deleteQueueItem: vi.fn(() => Promise.resolve({})),
    },
}));

import { api } from '../api';
import QueueItemList from '../components/queue/QueueItemList';
import QueueItemRow from '../components/queue/QueueItemRow';
import { useQueueData } from '../components/queue/useQueueData';

const makeItem = (id, overrides = {}) => ({
    id,
    project_name: `Show ${id}`,
    episode_name: `S01E${String(id).padStart(2, '0')}`,
    status: 'pending',
    work_type: 'translation',
    priority: 1,
    attempts: 0,
    ...overrides,
});

const renderList = (props) => render(
    <MemoryRouter>
        <QueueItemList {...props} />
    </MemoryRouter>,
);

describe('QueueItemList memoization, callback stability, and pagination', () => {
    beforeEach(() => {
        vi.clearAllMocks();
    });

    afterEach(() => {
        vi.restoreAllMocks();
    });

    it('does not re-render unchanged QueueItemRow siblings when toggling one row checkbox', () => {
        expect(QueueItemRow.$$typeof).toBe(Symbol.for('react.memo'));
        const renderSpy = vi.spyOn(QueueItemRow, 'type');

        const items = [
            makeItem(1, { status: 'running', progress: 25 }),
            makeItem(2, { status: 'pending' }),
            makeItem(3, { status: 'postponed' }),
            makeItem(4, { status: 'queued' }),
        ];
        const handlers = {
            onViewLogs: vi.fn(),
            onAction: vi.fn(),
            onDelete: vi.fn(),
            onBulkDelete: vi.fn(),
            onRefresh: vi.fn(),
        };

        renderList({ items, view: 'queue', ...handlers });
        expect(renderSpy).toHaveBeenCalledTimes(4);

        renderSpy.mockClear();

        fireEvent.click(screen.getByLabelText('Select Show 2 S01E02'));
        expect(renderSpy).toHaveBeenCalledTimes(1);
        expect(renderSpy.mock.calls[0][0].item.id).toBe(2);
        expect(renderSpy.mock.calls[0][0].selected).toBe(true);
    });

    it('re-renders only the affected row when liveById updates for one running item', () => {
        const renderSpy = vi.spyOn(QueueItemRow, 'type');

        const items = [
            makeItem(1, { status: 'running', progress: 30 }),
            makeItem(2, { status: 'running', progress: 60 }),
            makeItem(3, { status: 'pending' }),
        ];
        const handlers = {
            onViewLogs: vi.fn(),
            onAction: vi.fn(),
            onDelete: vi.fn(),
            onBulkDelete: vi.fn(),
            onRefresh: vi.fn(),
        };
        const liveRow2 = { id: 2, message: 'Translating scene 3', orphaned: false };
        const initialLive = {
            1: { id: 1, message: 'Translating scene 1', orphaned: false },
            2: liveRow2,
        };

        const { rerender } = renderList({ items, view: 'queue', live: initialLive, ...handlers });
        expect(renderSpy).toHaveBeenCalledTimes(3);

        renderSpy.mockClear();

        const updatedLive = {
            1: { id: 1, message: 'Translating scene 2', orphaned: false },
            2: liveRow2,
        };
        rerender(
            <MemoryRouter>
                <QueueItemList items={items} view="queue" live={updatedLive} {...handlers} />
            </MemoryRouter>,
        );

        expect(renderSpy).toHaveBeenCalledTimes(1);
        expect(renderSpy.mock.calls[0][0].item.id).toBe(1);
        expect(renderSpy.mock.calls[0][0].liveJob.message).toBe('Translating scene 2');
    });

    it('keeps handleViewLogs stable across activeJobs ticks and reads the latest logs on click', async () => {
        const initialJobs = {
            bg_10: { id: 'bg_10', logs: ['tick 1'] },
        };
        const { result, rerender } = renderHook(
            ({ activeJobs }) => useQueueData({ toast, activeJobs, isVisibleTab: true }),
            { initialProps: { activeJobs: initialJobs } },
        );

        const firstRef = result.current.handleViewLogs;

        const nextJobs = {
            bg_10: { id: 'bg_10', logs: ['tick 1', 'tick 2'] },
        };
        rerender({ activeJobs: nextJobs });

        expect(result.current.handleViewLogs).toBe(firstRef);

        await act(async () => {
            await result.current.handleViewLogs(10, 'Show 10 S01E10');
        });

        expect(api.getQueueItemLogs).not.toHaveBeenCalled();
        expect(result.current.selectedJobLogs).toEqual({
            title: 'Show 10 S01E10',
            itemId: 10,
            logs: ['tick 1', 'tick 2'],
        });
    });

    it('initially mounts 200 rows for a 500-row list, expands on "Show more", resets on filter changes, and selects all shown', () => {
        const items = Array.from({ length: 500 }, (_, i) =>
            makeItem(i + 1, {
                status: 'completed',
                work_type: i % 2 === 0 ? 'translation' : 'extraction',
                completed_at: '2026-12-16T09:00:00Z',
            }),
        );
        const handlers = {
            onViewLogs: vi.fn(),
            onAction: vi.fn(),
            onDelete: vi.fn(),
            onBulkDelete: vi.fn(),
            onRefresh: vi.fn(),
        };

        const { container } = renderList({ items, view: 'history', ...handlers });

        expect(container.querySelectorAll('ul > li')).toHaveLength(200);
        const showMoreFirst = screen.getByText('Show 200 more of 300');
        expect(showMoreFirst).toBeInTheDocument();

        // "Select all shown" operates across all 500 filtered items, not only the 200 mounted rows
        fireEvent.click(container.querySelector('input[aria-label="Select all shown"]'));
        expect(screen.getByText('500 selected')).toBeInTheDocument();

        // Expand page 2 -> 400 rows
        fireEvent.click(showMoreFirst);
        expect(container.querySelectorAll('ul > li')).toHaveLength(400);
        const showMoreSecond = screen.getByText('Show 100 more of 100');
        expect(showMoreSecond).toBeInTheDocument();

        // Expand page 3 -> all 500 rows, button disappears
        fireEvent.click(showMoreSecond);
        expect(container.querySelectorAll('ul > li')).toHaveLength(500);
        expect(screen.queryByText(/Show .* more of/)).not.toBeInTheDocument();

        // Changing workType filter resets pagination back to 200 (250 extraction items -> 200 mounted, 50 remaining)
        fireEvent.change(container.querySelector('select[aria-label="Filter by kind of work"]'), { target: { value: 'extraction' } });
        expect(container.querySelectorAll('ul > li')).toHaveLength(200);
        expect(screen.getByText('Show 50 more of 50')).toBeInTheDocument();
    }, 20000);

    it('computes queue tab counts accurately in a single pass', () => {
        const items = [
            makeItem(1, { status: 'running' }),
            makeItem(2, { status: 'pending' }),
            makeItem(3, { status: 'queued' }),
            makeItem(4, { status: 'paused_daily_limit' }),
            makeItem(5, { status: 'postponed' }),
            makeItem(6, { status: 'completed' }),
            makeItem(7, { status: 'failed' }),
        ];

        renderList({ items, view: 'queue', onViewLogs: vi.fn(), onAction: vi.fn() });

        expect(screen.getByRole('button', { name: /All 5/ })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: /Translating 1/ })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: /Waiting 3/ })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: /Postponed 1/ })).toBeInTheDocument();
    });
});
