import { renderHook, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getProject: vi.fn(() => Promise.resolve({ data: { name: 'Show', type: 'show' } })),
        getProjectTokenSummary: vi.fn(() => Promise.resolve({ data: null })),
        getEpisodes: vi.fn(() => Promise.resolve({ data: [] })),
        getUniverse: vi.fn(() => Promise.resolve({ data: null })),
    },
}));

import { api } from '../api';
import { useProjectDetail } from '../hooks/useProjectDetail';

const deferred = () => {
    let resolve;
    let reject;
    const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
    return { promise, resolve, reject };
};

const flush = () => act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); });

describe('useProjectDetail', () => {
    beforeEach(() => {
        api.getProject.mockReset().mockImplementation(() => Promise.resolve({ data: { name: 'Show', type: 'show' } }));
        api.getProjectTokenSummary.mockReset().mockImplementation(() => Promise.resolve({ data: null }));
        api.getEpisodes.mockReset().mockImplementation(() => Promise.resolve({ data: [] }));
        api.getUniverse.mockReset().mockImplementation(() => Promise.resolve({ data: null }));
    });

    it('reloads only for a completed job of this project', async () => {
        const { rerender } = renderHook(({ activeJobs }) => useProjectDetail({ projectName: 'Show', activeJobs }), {
            initialProps: { activeJobs: {} },
        });
        await flush();
        expect(api.getProject).toHaveBeenCalledTimes(1);

        // Another project's glossary job (a listed type, and "Show" is a substring of its name).
        rerender({ activeJobs: { a: { id: 'a', type: 'create_glossary', status: 'completed', project_name: 'Show 2', description: 'Generating Glossary for Show 2', metadata: { projectId: 'Show 2' } } } });
        await flush();
        expect(api.getProject).toHaveBeenCalledTimes(1);

        rerender({ activeJobs: { b: { id: 'b', type: 'create_glossary', status: 'completed', project_name: 'Show', metadata: { projectId: 'Show' } } } });
        await flush();
        expect(api.getProject).toHaveBeenCalledTimes(2);
    });

    it('coalesces overlapping and short-window silent reloads into one 4-request cycle', async () => {
        const pending = deferred();
        const { result } = renderHook(() => useProjectDetail({ projectName: 'Show', activeJobs: {} }));
        await flush();
        expect(api.getProject).toHaveBeenCalledTimes(1);

        api.getProject.mockClear();
        api.getProjectTokenSummary.mockClear();
        api.getEpisodes.mockClear();
        api.getUniverse.mockClear();
        api.getProject.mockImplementationOnce(() => pending.promise);

        // Fire two overlapping silent reloads while the first is in flight
        act(() => {
            result.current.loadData(true);
            result.current.loadData(true);
        });
        expect(api.getProject).toHaveBeenCalledTimes(1);
        expect(api.getProjectTokenSummary).toHaveBeenCalledTimes(1);
        expect(api.getEpisodes).toHaveBeenCalledTimes(1);
        expect(api.getUniverse).toHaveBeenCalledTimes(1);

        await act(async () => {
            pending.resolve({ data: { name: 'Show', type: 'show' } });
        });
        await flush();

        // A third silent trigger right after completion falls within the short coalescing window
        await act(async () => {
            await result.current.loadData(true);
        });
        expect(api.getProject).toHaveBeenCalledTimes(1);
        expect(api.getProjectTokenSummary).toHaveBeenCalledTimes(1);
        expect(api.getEpisodes).toHaveBeenCalledTimes(1);
        expect(api.getUniverse).toHaveBeenCalledTimes(1);
    });

    it('forwards AbortSignal to all 4 getters, aborts on project switch and unmount, and ignores late responses', async () => {
        const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
        const showADef = deferred();
        const showBDef = deferred();
        const signals = [];

        api.getProject.mockImplementation((name, signal) => {
            signals.push(signal);
            return name === 'ShowA' ? showADef.promise : showBDef.promise;
        });

        const { result, rerender, unmount } = renderHook(
            ({ projectName }) => useProjectDetail({ projectName, activeJobs: {} }),
            { initialProps: { projectName: 'ShowA' } },
        );
        await flush();

        expect(signals[0]).toBeInstanceOf(AbortSignal);
        expect(signals[0].aborted).toBe(false);
        expect(api.getProjectTokenSummary.mock.calls[0][1]).toBe(signals[0]);
        expect(api.getEpisodes.mock.calls[0][1]).toBe(signals[0]);
        expect(api.getUniverse.mock.calls[0][1]).toBe(signals[0]);

        // Switch project while ShowA is still in flight -> ShowA signal aborts
        rerender({ projectName: 'ShowB' });
        await flush();
        expect(signals[0].aborted).toBe(true);
        expect(signals[1]).toBeInstanceOf(AbortSignal);
        expect(signals[1].aborted).toBe(false);

        // Resolve ShowB first, then late ShowA -> ShowB stays in state
        await act(async () => {
            showBDef.resolve({ data: { name: 'ShowB', type: 'show' } });
        });
        await flush();
        expect(result.current.project?.name).toBe('ShowB');

        await act(async () => {
            showADef.resolve({ data: { name: 'ShowA', type: 'show' } });
        });
        await flush();
        expect(result.current.project?.name).toBe('ShowB');

        // Start a silent reload for ShowB, then unmount while it is in flight -> signal aborts
        const silentDef = deferred();
        api.getProject.mockImplementationOnce((_name, signal) => {
            signals.push(signal);
            return silentDef.promise;
        });
        act(() => { result.current.loadData(true); });
        expect(signals[2]).toBeInstanceOf(AbortSignal);
        expect(signals[2].aborted).toBe(false);

        unmount();
        expect(signals[2].aborted).toBe(true);
        expect(errSpy).not.toHaveBeenCalled();
        errSpy.mockRestore();
    });
});
