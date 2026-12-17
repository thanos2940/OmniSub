import { renderHook, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getQueue: vi.fn(),
        getSettings: vi.fn(),
        getActivity: vi.fn(),
        getJob: vi.fn(),
        cancelJob: vi.fn(() => Promise.resolve({ data: {} })),
        getEvents: vi.fn(() => Promise.resolve({ data: { events: [], latest_id: 0 } })),
        getWsTicket: vi.fn(() => Promise.resolve({ data: { ticket: 'tok' } })),
    },
}));

import { api } from '../api';
import { JobProvider } from '../context/JobContext';
import { useEpisodeQueue, useTranslationEngine } from '../hooks/useTranslate';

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

        // Episode settles and disappears from active_only response -> onSettled fires with settled episode names
        await act(async () => { await result.current.refresh(); });
        expect(result.current.active.size).toBe(0);
        expect(onSettled).toHaveBeenCalledTimes(1);
        expect(onSettled).toHaveBeenCalledWith(['S01E01']);

        // Subsequent empty poll keeps empty Map reference stable
        const emptyMap = result.current.active;
        api.getQueue.mockResolvedValueOnce({ data: { items: [], extractions: [] } });
        await act(async () => { await result.current.refresh(); });
        expect(result.current.active).toBe(emptyMap);
        expect(onSettled).toHaveBeenCalledTimes(1);
    });
});

describe('useTranslationEngine', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        vi.stubGlobal('WebSocket', undefined);
        api.getSettings.mockReset();
        api.getActivity.mockReset();
    });

    afterEach(() => {
        vi.unstubAllGlobals();
        vi.useRealTimers();
    });

    it('reads snapshot.translation_engine from JobProvider without calling api.getSettings', async () => {
        api.getActivity.mockResolvedValue({
            status: 200,
            headers: { etag: 'W/"act-1"' },
            data: {
                ts: 1,
                jobs: [],
                queue: [],
                runner: { status: 'idle', running: false, paused: false, lanes: [] },
                translation_engine: 'model',
            },
        });

        const wrapper = ({ children }) => <JobProvider>{children}</JobProvider>;
        const { result } = renderHook(() => useTranslationEngine(), { wrapper });

        await act(async () => { await vi.advanceTimersByTimeAsync(0); });

        expect(result.current).toBe('model');
        expect(api.getSettings).not.toHaveBeenCalled();
    });

    it('falls back to api.getSettings when rendered outside JobProvider', async () => {
        api.getSettings.mockResolvedValue({ data: { translation_engine: 'model' } });

        const { result } = renderHook(() => useTranslationEngine());
        await act(async () => { await Promise.resolve(); await Promise.resolve(); });

        expect(api.getSettings).toHaveBeenCalledTimes(1);
        expect(result.current).toBe('model');
    });
});
