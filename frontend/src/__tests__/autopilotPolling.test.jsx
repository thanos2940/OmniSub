import { render, renderHook, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getAutopilotStatus: vi.fn(),
        getAutopilotItems: vi.fn(),
        getAutopilotItem: vi.fn(),
        retryAutopilotItem: vi.fn(),
        skipAutopilotItem: vi.fn(),
        autopilotItemNow: vi.fn(),
    },
}));

import { api } from '../api';
import useAutopilotStatus from '../components/autopilot/useAutopilotStatus';
import ItemsTable from '../components/autopilot/ItemsTable';
import ItemDrawer from '../components/autopilot/ItemDrawer';

const tick = async (ms) => {
    await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
    });
};

const make404 = () => Object.assign(new Error('Not Found'), { response: { status: 404 } });
const make500 = () => Object.assign(new Error('Server Error'), { response: { status: 500, data: { detail: 'boom' } } });

const makeToast = () => ({
    success: vi.fn(),
    error: vi.fn(),
    warning: vi.fn(),
    info: vi.fn(),
});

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
    detected_at: '2026-12-16T08:00:00Z',
    due_at: null,
    updated_at: '2026-12-16T08:05:00Z',
    attempts: 1,
    next_attempt_at: null,
    source_kind: 'embedded_srt',
    outputs: ['/tv/Severance.S01E01.el.srt'],
    events: [{ t: '2026-12-16T08:05:00Z', state: 'done', message: 'Translated' }],
    ...over,
});

describe('Autopilot usePoll + ETag/304 migration', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        vi.resetAllMocks();
    });

    afterEach(() => {
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        vi.useRealTimers();
    });

    describe('useAutopilotStatus', () => {
        it('stops polling immediately after HTTP 404 (0 follow-up requests)', async () => {
            api.getAutopilotStatus.mockRejectedValue(make404());

            const { result } = renderHook(() => useAutopilotStatus(5000));
            await tick(0);

            expect(result.current.unsupported).toBe(true);
            expect(api.getAutopilotStatus).toHaveBeenCalledTimes(1);

            await tick(60000);
            expect(api.getAutopilotStatus).toHaveBeenCalledTimes(1);
        });

        it('polls every 30s when idle, 5s when active or starting, and skips setStatus on HTTP 304', async () => {
            const idlePayload = { enabled: true, running: true, counts: { done: 10 }, language: { name: 'Greek' } };
            const activePayload = { enabled: true, running: true, counts: { waiting: 1, done: 10 }, language: { name: 'Greek' } };
            const startingPayload = { enabled: true, running: false, counts: { done: 10 }, language: { name: 'Greek' } };

            api.getAutopilotStatus
                .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"st-1"' }, data: idlePayload })
                .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"st-1"' }, data: '' })
                .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"st-2"' }, data: activePayload })
                .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"st-3"' }, data: startingPayload })
                .mockResolvedValue({ status: 304, headers: { etag: 'W/"st-3"' }, data: '' });

            let renders = 0;
            const { result } = renderHook(() => {
                renders += 1;
                return useAutopilotStatus(5000);
            });

            await tick(0);
            expect(api.getAutopilotStatus).toHaveBeenCalledTimes(1);
            expect(api.getAutopilotStatus.mock.calls[0][1]).toBeNull();
            expect(result.current.status).toBe(idlePayload);

            // Idle: no tick at 29s, fires at 30s with stored ETag, 304 causes zero state replacements
            const rendersBefore304 = renders;
            await tick(29000);
            expect(api.getAutopilotStatus).toHaveBeenCalledTimes(1);

            await tick(1000);
            expect(api.getAutopilotStatus).toHaveBeenCalledTimes(2);
            expect(api.getAutopilotStatus.mock.calls[1][1]).toBe('W/"st-1"');
            expect(renders).toBe(rendersBefore304);
            expect(result.current.status).toBe(idlePayload);

            // Next 30s tick returns active counts -> switches to 5s polling
            await tick(30000);
            expect(api.getAutopilotStatus).toHaveBeenCalledTimes(3);
            expect(result.current.status).toBe(activePayload);

            // Active: polls after 5s and returns starting (enabled: true, running: false) -> stays at 5s
            await tick(5000);
            expect(api.getAutopilotStatus).toHaveBeenCalledTimes(4);
            expect(api.getAutopilotStatus.mock.calls[3][1]).toBe('W/"st-2"');
            expect(result.current.status).toBe(startingPayload);

            // Starting: still polls at 5s
            await tick(5000);
            expect(api.getAutopilotStatus).toHaveBeenCalledTimes(5);
            expect(api.getAutopilotStatus.mock.calls[4][1]).toBe('W/"st-3"');
        });

        it('applies exponential backoff on non-404 errors', async () => {
            api.getAutopilotStatus.mockRejectedValue(make500());

            const { result } = renderHook(() => useAutopilotStatus(5000));
            await tick(0);
            expect(api.getAutopilotStatus).toHaveBeenCalledTimes(1);
            expect(result.current.error).toBe('boom');
            expect(result.current.unsupported).toBe(false);

            // 1st error -> 5000 * 2^1 = 10000ms
            await tick(9000);
            expect(api.getAutopilotStatus).toHaveBeenCalledTimes(1);
            await tick(1000);
            expect(api.getAutopilotStatus).toHaveBeenCalledTimes(2);

            // 2nd error -> 5000 * 2^2 = 20000ms
            await tick(19000);
            expect(api.getAutopilotStatus).toHaveBeenCalledTimes(2);
            await tick(1000);
            expect(api.getAutopilotStatus).toHaveBeenCalledTimes(3);
        });
    });

    describe('ItemsTable', () => {
        it('aborts superseded in-flight requests and resets ETag when filter changes', async () => {
            let resolveFirst;
            let firstSignal;
            api.getAutopilotItems
                .mockImplementationOnce((_params, signal) => {
                    firstSignal = signal;
                    return new Promise((resolve) => { resolveFirst = resolve; });
                })
                .mockResolvedValueOnce({
                    status: 200,
                    headers: { etag: 'W/"done-1"' },
                    data: { items: [makeItem({ id: 'done-1', title: 'Done Show', state: 'done' })], total: 1 },
                });

            const toast = makeToast();
            const onStateChange = vi.fn();
            const { rerender } = render(
                <ItemsTable state="" onStateChange={onStateChange} toast={toast} activeCount={0} />,
            );

            await tick(0);
            expect(api.getAutopilotItems).toHaveBeenCalledTimes(1);
            expect(firstSignal.aborted).toBe(false);

            // Change state filter while first request is still in flight
            rerender(<ItemsTable state="done" onStateChange={onStateChange} toast={toast} activeCount={0} />);
            await tick(0);

            expect(firstSignal.aborted).toBe(true);
            expect(api.getAutopilotItems).toHaveBeenCalledTimes(2);
            expect(api.getAutopilotItems.mock.calls[1][0]).toMatchObject({ state: 'done' });
            expect(api.getAutopilotItems.mock.calls[1][2]).toBeNull();
            expect(screen.getByText('Done Show S01E01')).toBeInTheDocument();

            // Resolving the stale first request must NOT overwrite newer results
            await act(async () => {
                resolveFirst({
                    status: 200,
                    headers: { etag: 'W/"stale-all"' },
                    data: { items: [makeItem({ id: 'stale-1', title: 'Stale Show', state: 'failed' })], total: 1 },
                });
            });

            expect(screen.getByText('Done Show S01E01')).toBeInTheDocument();
            expect(screen.queryByText('Stale Show S01E01')).not.toBeInTheDocument();
        });

        it('skips state updates on HTTP 304, slows to 30s when idle, and stops on HTTP 404', async () => {
            const item = makeItem({ id: 'i1', title: 'Silo', state: 'done' });
            api.getAutopilotItems
                .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"items-1"' }, data: { items: [item], total: 1 } })
                .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"items-1"' }, data: '' })
                .mockRejectedValueOnce(make404());

            render(<ItemsTable state="" onStateChange={vi.fn()} toast={makeToast()} activeCount={0} />);
            await tick(0);
            expect(screen.getByText('Silo S01E01')).toBeInTheDocument();
            expect(api.getAutopilotItems).toHaveBeenCalledTimes(1);
            expect(api.getAutopilotItems.mock.calls[0][2]).toBeNull();

            // Idle: no poll at 25s, fires at 30s with ETag
            await tick(25000);
            expect(api.getAutopilotItems).toHaveBeenCalledTimes(1);

            await tick(5000);
            expect(api.getAutopilotItems).toHaveBeenCalledTimes(2);
            expect(api.getAutopilotItems.mock.calls[1][2]).toBe('W/"items-1"');
            expect(screen.getByText('Silo S01E01')).toBeInTheDocument();

            // Next 30s tick returns 404 -> stops polling completely
            await tick(30000);
            expect(api.getAutopilotItems).toHaveBeenCalledTimes(3);
            expect(screen.getByText(/does not have Autopilot yet/i)).toBeInTheDocument();

            await tick(60000);
            expect(api.getAutopilotItems).toHaveBeenCalledTimes(3);
        });
    });

    describe('ItemDrawer', () => {
        it('stops periodic polling for terminal items, resumes on Retry, skips setItem on 304, and closes on Escape', async () => {
            const failedItem = makeItem({ id: 'item-term', state: 'failed', detail: 'network' });
            const waitingItem = makeItem({ id: 'item-term', state: 'waiting', detail: null, due_at: '2026-12-16T08:10:00Z' });

            api.getAutopilotItem
                .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"it-1"' }, data: failedItem })
                .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"it-2"' }, data: waitingItem })
                .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"it-2"' }, data: '' });
            api.retryAutopilotItem.mockResolvedValueOnce({ status: 200, data: waitingItem });

            const onClose = vi.fn();
            const onChanged = vi.fn();
            render(<ItemDrawer itemId="item-term" toast={makeToast()} onClose={onClose} onChanged={onChanged} />);

            await tick(0);
            expect(api.getAutopilotItem).toHaveBeenCalledTimes(1);
            expect(screen.getByText('Severance S01E01')).toBeInTheDocument();

            // Terminal item: 0 follow-up polls over 60 seconds
            await tick(60000);
            expect(api.getAutopilotItem).toHaveBeenCalledTimes(1);

            // Clicking Retry moves item back to active ('waiting') and resumes 5s polling
            fireEvent.click(screen.getByRole('button', { name: /retry/i }));
            await tick(0);
            expect(api.retryAutopilotItem).toHaveBeenCalledWith('item-term');
            expect(onChanged).toHaveBeenCalledTimes(1);

            // Active item polls at 5s (ETag was cleared on Retry, so first active poll sends null, second sends W/"it-2")
            await tick(5000);
            expect(api.getAutopilotItem).toHaveBeenCalledTimes(2);
            expect(api.getAutopilotItem.mock.calls[1][2]).toBeNull();

            await tick(5000);
            expect(api.getAutopilotItem).toHaveBeenCalledTimes(3);
            expect(api.getAutopilotItem.mock.calls[2][2]).toBe('W/"it-2"');

            // Escape shortcut still closes the drawer
            fireEvent.keyDown(window, { key: 'Escape' });
            expect(onClose).toHaveBeenCalledTimes(1);
        });

        it('stops polling immediately when GET /api/autopilot/items/{id} returns HTTP 404', async () => {
            api.getAutopilotItem.mockRejectedValue(make404());

            render(<ItemDrawer itemId="missing-id" toast={makeToast()} onClose={vi.fn()} onChanged={vi.fn()} />);
            await tick(0);

            expect(api.getAutopilotItem).toHaveBeenCalledTimes(1);
            expect(screen.getByText('This item no longer exists.')).toBeInTheDocument();

            await tick(60000);
            expect(api.getAutopilotItem).toHaveBeenCalledTimes(1);
        });
    });
});
