import { renderHook, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getQueue: vi.fn(),
    },
}));

vi.mock('../context/JobContext', () => ({
    useWsConnected: vi.fn(() => true),
    useOptionalJobSelector: vi.fn(() => 'agent'),
}));

import { api } from '../api';
import { useWsConnected } from '../context/JobContext';
import { useEpisodeQueue } from '../hooks/useTranslate';

const dispatchEvent = (detail) => {
    window.dispatchEvent(new CustomEvent('omnisub:event', { detail }));
};

const tick = async (ms) => {
    await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
    });
};

describe('useEpisodeQueue project scoping and in-place project switches', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        vi.clearAllMocks();
        useWsConnected.mockReturnValue(true);
        api.getQueue.mockResolvedValue({
            status: 200,
            headers: { etag: 'W/"empty"' },
            data: { items: [], extractions: [] },
        });
    });

    afterEach(() => {
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        vi.useRealTimers();
    });

    it('keeps idle ShowA at <= 1 GET /api/queue request per minute during 60 ShowB job_updated events', async () => {
        renderHook(() => useEpisodeQueue('ShowA'));
        await tick(0);
        expect(api.getQueue).toHaveBeenCalledTimes(1);

        api.getQueue.mockClear();

        for (let i = 0; i < 60; i++) {
            act(() => {
                dispatchEvent({
                    type: 'job_updated',
                    data: { id: 'bg_showb', project_name: 'ShowB', episode_name: 'S01E01', progress: i },
                });
            });
            await tick(1000);
        }

        // Only the 60s idle safety-net poll should have fired.
        expect(api.getQueue.mock.calls.length).toBeLessThanOrEqual(1);
    });

    it('refreshes ShowA immediately on matching project events and unscoped global events', async () => {
        renderHook(() => useEpisodeQueue('ShowA'));
        await tick(0);
        api.getQueue.mockClear();

        const matchingEvents = [
            { type: 'job_updated', data: { project_name: 'showa', episode_name: 'S01E01', progress: 25 } },
            { type: 'queue_updated', data: { project_name: 'ShowA', reason: 'enqueue' } },
            { type: 'agent_task_claimed', data: { project: 'SHOWA', episode: 'S01E01' } },
            { type: 'agent_runner_submitted', project_name: 'ShowA' },
            { type: 'agent_submission', project: 'ShowA' },
            { type: 'sync_completed', data: { added: 3 } },
            { type: 'queue_updated', data: { reason: 'library_disk_sync' } },
        ];

        for (let i = 0; i < matchingEvents.length; i++) {
            act(() => {
                dispatchEvent(matchingEvents[i]);
            });
            await tick(0);
            expect(api.getQueue).toHaveBeenCalledTimes(i + 1);
            // Advance past the 1s throttle window before the next event.
            await tick(1100);
        }
    });

    it('clears ShowA badges immediately, aborts in-flight ShowA request, fetches ShowB immediately, and skips stale onSettled on active->idle switch', async () => {
        const onSettled = vi.fn();
        const signalsByProject = {};
        let releaseInFlightShowA = null;
        let showACalls = 0;

        api.getQueue.mockImplementation((_reconcile, project, signal) => {
            signalsByProject[project] = signalsByProject[project] || [];
            signalsByProject[project].push(signal);

            if (project === 'ShowA') {
                showACalls += 1;
                if (showACalls === 1) {
                    return Promise.resolve({
                        status: 200,
                        headers: { etag: 'W/"showa-1"' },
                        data: {
                            items: [{ id: '1', project_name: 'ShowA', episode_name: 'S01E01', status: 'running', progress: 42 }],
                            extractions: [],
                        },
                    });
                }
                return new Promise((resolve) => {
                    releaseInFlightShowA = () => resolve({
                        status: 200,
                        headers: { etag: 'W/"showa-2"' },
                        data: { items: [], extractions: [] },
                    });
                });
            }

            return Promise.resolve({
                status: 200,
                headers: { etag: 'W/"showb-1"' },
                data: { items: [], extractions: [] },
            });
        });

        const { result, rerender } = renderHook(
            ({ projectName }) => useEpisodeQueue(projectName, onSettled),
            { initialProps: { projectName: 'ShowA' } },
        );
        await tick(0);

        expect(result.current.active.get('S01E01')).toEqual({ phase: 'running', progress: 42 });

        // Trigger a second ShowA poll (4s active interval) that stays in flight during the switch.
        await tick(4000);
        expect(showACalls).toBe(2);
        const inFlightShowASignal = signalsByProject.ShowA[1];
        expect(inFlightShowASignal.aborted).toBe(false);

        // Switch in place from active ShowA to idle ShowB.
        rerender({ projectName: 'ShowB' });

        // Badges clear immediately without waiting for timers or network.
        expect(result.current.active.size).toBe(0);
        // In-flight ShowA request was aborted.
        expect(inFlightShowASignal.aborted).toBe(true);

        // Immediate ShowB fetch issued with cleared ETag (null).
        await tick(0);
        const showBCall = api.getQueue.mock.calls.find(call => call[1] === 'ShowB');
        expect(showBCall).toBeDefined();
        expect(showBCall[3]).toBeNull();
        expect(result.current.active.size).toBe(0);

        // Even if the stale ShowA promise resolves late, it must not fire onSettled or restore ShowA badges.
        await act(async () => {
            releaseInFlightShowA?.();
            await vi.advanceTimersByTimeAsync(0);
        });
        expect(onSettled).not.toHaveBeenCalled();
        expect(result.current.active.size).toBe(0);
    });

    it('displays ShowB badges immediately on idle ShowA -> active ShowB switch without waiting 60s', async () => {
        api.getQueue.mockImplementation((_reconcile, project) => {
            if (project === 'ShowB') {
                return Promise.resolve({
                    status: 200,
                    headers: { etag: 'W/"showb-active"' },
                    data: {
                        items: [{ id: '2', project_name: 'ShowB', episode_name: 'S02E05', status: 'queued', progress: null }],
                        extractions: [],
                    },
                });
            }
            return Promise.resolve({
                status: 200,
                headers: { etag: 'W/"showa-idle"' },
                data: { items: [], extractions: [] },
            });
        });

        const { result, rerender } = renderHook(
            ({ projectName }) => useEpisodeQueue(projectName),
            { initialProps: { projectName: 'ShowA' } },
        );
        await tick(0);
        expect(result.current.active.size).toBe(0);

        // Switch in place to active ShowB; fetch runs immediately without advancing the 60s idle timer.
        rerender({ projectName: 'ShowB' });
        await tick(0);

        expect(result.current.active.get('S02E05')).toEqual({ phase: 'queued', progress: null });
    });
});

describe('useEpisodeQueue and events that name several projects (#608)', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        vi.clearAllMocks();
        useWsConnected.mockReturnValue(true);
        api.getQueue.mockResolvedValue({ status: 200, headers: { etag: 'W/"empty"' }, data: { items: [], extractions: [] } });
    });
    afterEach(() => vi.useRealTimers());

    it.each([
        ['another project', { project_name: 'ShowB', project_names: ['ShowB'] }, 0],
        ['two other projects', { project_names: ['ShowB', 'ShowC'] }, 0],
        ['no project at all', { project_names: [] }, 0],
        ['this project among others, in another case', { project_names: ['ShowB', 'SHOWA'] }, 1],
        ['an event for every project', { reason: 'pause' }, 1],
    ])('%s', async (_name, data, requests) => {
        renderHook(() => useEpisodeQueue('ShowA'));
        await tick(0);
        api.getQueue.mockClear();
        act(() => dispatchEvent({ type: 'queue_updated', data }));
        await tick(1100);
        expect(api.getQueue).toHaveBeenCalledTimes(requests);
    });

    it('sends no request during a burst of 10 changes in another project', async () => {
        renderHook(() => useEpisodeQueue('ShowA'));
        await tick(0);
        api.getQueue.mockClear();
        for (let i = 0; i < 10; i += 1) {
            act(() => dispatchEvent({ type: 'queue_updated', data: { project_name: 'ShowB', project_names: ['ShowB'], reason: 'progress' } }));
            await tick(1100);
        }
        expect(api.getQueue).not.toHaveBeenCalled();
    });
});
