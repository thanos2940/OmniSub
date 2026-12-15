import { renderHook, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getQueue: vi.fn(),
    },
}));

import { api } from '../api';
import { useEpisodeQueue } from '../hooks/useTranslate';

describe('useEpisodeQueue', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        api.getQueue.mockReset();
    });

    afterEach(() => {
        vi.useRealTimers();
    });

    it('polls with activeOnly=true and keeps the active Map reference stable when entries do not change', async () => {
        api.getQueue.mockResolvedValue({
            data: {
                items: [{ project_name: 'ShowA', episode_name: 'S01E01', status: 'running', progress: 25 }],
                extractions: [],
            },
        });

        const { result } = renderHook(() => useEpisodeQueue('ShowA'));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });

        expect(api.getQueue).toHaveBeenCalledWith(false, 'ShowA', expect.any(Object), null, true);
        const firstMap = result.current.active;
        expect(firstMap.get('S01E01')).toEqual({ phase: 'running', progress: 25 });

        // Next poll returns identical active state -> Map reference must stay stable.
        await act(async () => { await result.current.refresh(); });
        expect(api.getQueue).toHaveBeenCalledTimes(2);
        expect(result.current.active).toBe(firstMap);
    });

    it('updates the active Map when phase or progress changes and fires onSettled when an episode disappears', async () => {
        const onSettled = vi.fn();
        api.getQueue
            .mockResolvedValueOnce({
                data: {
                    items: [{ project_name: 'ShowA', episode_name: 'S01E01', status: 'queued', progress: null }],
                    extractions: [],
                },
            })
            .mockResolvedValueOnce({
                data: {
                    items: [{ project_name: 'ShowA', episode_name: 'S01E01', status: 'running', progress: 10 }],
                    extractions: [],
                },
            })
            .mockResolvedValueOnce({
                data: {
                    items: [{ project_name: 'ShowA', episode_name: 'S01E01', status: 'running', progress: 65 }],
                    extractions: [],
                },
            })
            .mockResolvedValueOnce({
                data: {
                    items: [],
                    extractions: [],
                },
            });

        const { result } = renderHook(() => useEpisodeQueue('ShowA', onSettled));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });

        const mapQueued = result.current.active;
        expect(mapQueued.get('S01E01')).toEqual({ phase: 'queued', progress: null });
        expect(onSettled).not.toHaveBeenCalled();

        // Phase changes from queued -> running
        await act(async () => { await result.current.refresh(); });
        const mapRunning10 = result.current.active;
        expect(mapRunning10).not.toBe(mapQueued);
        expect(mapRunning10.get('S01E01')).toEqual({ phase: 'running', progress: 10 });
        expect(onSettled).not.toHaveBeenCalled();

        // Progress changes from 10 -> 65
        await act(async () => { await result.current.refresh(); });
        const mapRunning65 = result.current.active;
        expect(mapRunning65).not.toBe(mapRunning10);
        expect(mapRunning65.get('S01E01')).toEqual({ phase: 'running', progress: 65 });
        expect(onSettled).not.toHaveBeenCalled();

        // Episode settles and disappears from active_only response -> onSettled fires
        await act(async () => { await result.current.refresh(); });
        expect(result.current.active.size).toBe(0);
        expect(onSettled).toHaveBeenCalledTimes(1);

        // Subsequent empty poll keeps empty Map reference stable
        const emptyMap = result.current.active;
        api.getQueue.mockResolvedValueOnce({ data: { items: [], extractions: [] } });
        await act(async () => { await result.current.refresh(); });
        expect(result.current.active).toBe(emptyMap);
        expect(onSettled).toHaveBeenCalledTimes(1);
    });
});
