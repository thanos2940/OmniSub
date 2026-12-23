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

    it('coalesces overlapping and short-window silent reloads into one 3-request cycle for regular shows', async () => {
        const pending = deferred();
        const { result } = renderHook(() => useProjectDetail({ projectName: 'Show', activeJobs: {} }));
        await flush();
        expect(api.getProject).toHaveBeenCalledTimes(1);
        expect(api.getUniverse).toHaveBeenCalledTimes(0);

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
        expect(api.getUniverse).toHaveBeenCalledTimes(0);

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
        expect(api.getUniverse).toHaveBeenCalledTimes(0);
    });

    it('resolves parent universe breadcrumb for regular child shows with zero getUniverse calls on mount and silent reload', async () => {
        api.getProject.mockImplementation(() => Promise.resolve({
            data: {
                name: 'Gundam Zeta',
                type: 'show',
                parent_project: 'Gundam Universe',
                universe: 'Gundam Universe',
                is_universe: false,
                universe_show_name: 'Gundam Universe',
            },
        }));

        const { result, rerender } = renderHook(
            ({ activeJobs }) => useProjectDetail({ projectName: 'Gundam Zeta', activeJobs }),
            { initialProps: { activeJobs: {} } },
        );
        await flush();

        expect(api.getProject).toHaveBeenCalledTimes(1);
        expect(api.getUniverse).toHaveBeenCalledTimes(0);
        expect(result.current.universe).toEqual({
            name: 'Gundam Zeta',
            universe: 'Gundam Universe',
            is_universe: false,
            universe_show_name: 'Gundam Universe',
            parent: 'Gundam Universe',
        });
        expect(result.current.subprojects).toEqual([]);

        // Silent reload after a background job completes still skips api.getUniverse.
        rerender({
            activeJobs: {
                j1: { id: 'j1', type: 'translate', status: 'completed', project_name: 'Gundam Zeta', metadata: { projectId: 'Gundam Zeta' } },
            },
        });
        await flush();
        expect(api.getProject).toHaveBeenCalledTimes(2);
        expect(api.getUniverse).toHaveBeenCalledTimes(0);
    });

    it('fetches full universe overview with AbortSignal for parent and main-series universes', async () => {
        const overviewPayload = {
            name: 'Main Series',
            universe: 'Main Series',
            is_universe: true,
            members: [{ name: 'Spin-Off', episodes: 12, own_terms: 4 }],
            candidates: [{ term: 'Hero', shows: 2, agreed: true, translations: [] }],
            conflicts: [],
        };
        api.getProject.mockImplementation(() => Promise.resolve({
            data: {
                name: 'Main Series',
                type: 'show',
                universe: 'Main Series',
                is_universe: true,
                universe_show_name: 'Main Series',
            },
        }));
        api.getUniverse.mockImplementation(() => Promise.resolve({ data: overviewPayload }));

        const { result } = renderHook(() => useProjectDetail({ projectName: 'Main Series', activeJobs: {} }));
        await flush();

        expect(api.getUniverse).toHaveBeenCalledTimes(1);
        expect(api.getUniverse.mock.calls[0][0]).toBe('Main Series');
        expect(api.getUniverse.mock.calls[0][1]).toBeInstanceOf(AbortSignal);
        expect(result.current.universe).toEqual(overviewPayload);
        expect(result.current.subprojects).toEqual(overviewPayload.members);
    });

    it('forwards AbortSignal to all getters, aborts on project switch and unmount, and ignores late responses', async () => {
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
        expect(api.getUniverse).toHaveBeenCalledTimes(0);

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

    it('forwards cached ETags on silent reloads, skips state updates on 304, and resets ETags on authoritative reload or project switch', async () => {
        const projObj = { name: 'Show', type: 'show' };
        const tokenObj = { total_static_tokens: 150 };
        const epsArr = [{ name: 'S01E01', translated: false }];

        api.getProject.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"p1"' }, data: projObj });
        api.getProjectTokenSummary.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"t1"' }, data: tokenObj });
        api.getEpisodes.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"e1"' }, data: epsArr });

        const { result, rerender } = renderHook(
            ({ projectName }) => useProjectDetail({ projectName, activeJobs: {} }),
            { initialProps: { projectName: 'Show' } },
        );
        await flush();

        // Initial load sends null ETags
        expect(api.getProject.mock.calls[0][2]).toBeNull();
        expect(api.getProjectTokenSummary.mock.calls[0][2]).toBeNull();
        expect(api.getEpisodes.mock.calls[0][2]).toBeNull();
        expect(result.current.project).toBe(projObj);
        expect(result.current.tokenSummary).toBe(tokenObj);
        expect(result.current.episodes).toBe(epsArr);
        const initialUniverse = result.current.universe;

        // Silent reload passes stored ETags and preserves exact state references on 304
        api.getProject.mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"p1"' }, data: '' });
        api.getProjectTokenSummary.mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"t1"' }, data: '' });
        api.getEpisodes.mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"e1"' }, data: '' });

        await act(async () => { await result.current.loadData(true); });
        await flush();

        expect(api.getProject.mock.calls[1][2]).toBe('W/"p1"');
        expect(api.getProjectTokenSummary.mock.calls[1][2]).toBe('W/"t1"');
        expect(api.getEpisodes.mock.calls[1][2]).toBe('W/"e1"');
        expect(result.current.project).toBe(projObj);
        expect(result.current.tokenSummary).toBe(tokenObj);
        expect(result.current.episodes).toBe(epsArr);
        expect(result.current.universe).toBe(initialUniverse);

        // Authoritative loadData(false) resets ETags and sends null
        const projObj2 = { name: 'Show', type: 'show', translation_priority: 'high' };
        api.getProject.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"p2"' }, data: projObj2 });
        api.getProjectTokenSummary.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"t2"' }, data: tokenObj });
        api.getEpisodes.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"e2"' }, data: epsArr });

        await act(async () => { await result.current.loadData(false); });
        await flush();

        expect(api.getProject.mock.calls[2][2]).toBeNull();
        expect(api.getProjectTokenSummary.mock.calls[2][2]).toBeNull();
        expect(api.getEpisodes.mock.calls[2][2]).toBeNull();
        expect(result.current.project).toBe(projObj2);

        // Switching projectName resets ETags and sends null
        api.getProject.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"pB"' }, data: { name: 'OtherShow', type: 'show' } });
        api.getProjectTokenSummary.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"tB"' }, data: null });
        api.getEpisodes.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"eB"' }, data: [] });

        rerender({ projectName: 'OtherShow' });
        await flush();

        expect(api.getProject.mock.calls[3][0]).toBe('OtherShow');
        expect(api.getProject.mock.calls[3][2]).toBeNull();
        expect(api.getProjectTokenSummary.mock.calls[3][2]).toBeNull();
        expect(api.getEpisodes.mock.calls[3][2]).toBeNull();
    });

    it('preserves parent type gating and universe ETag handling when getProject returns 304', async () => {
        const parentProj = { name: 'Franchise', type: 'parent', is_universe: true };
        const uniOverview = { name: 'Franchise', universe: 'Franchise', is_universe: true, members: [{ name: 'S1' }] };

        api.getProject.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"up1"' }, data: parentProj });
        api.getProjectTokenSummary.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"ut1"' }, data: null });
        api.getEpisodes.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"ue1"' }, data: [] });
        api.getUniverse.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"uu1"' }, data: uniOverview });

        const { result } = renderHook(() => useProjectDetail({ projectName: 'Franchise', activeJobs: {} }));
        await flush();

        expect(result.current.project).toBe(parentProj);
        expect(result.current.universe).toBe(uniOverview);
        expect(result.current.subprojects).toBe(uniOverview.members);
        expect(result.current.episodes).toEqual([]);

        // Silent reload: getProject 304, getUniverse 304, getEpisodes 200 -> parent gating still skips setEpisodes
        api.getProject.mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"up1"' }, data: '' });
        api.getProjectTokenSummary.mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"ut1"' }, data: '' });
        api.getEpisodes.mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"ue2"' }, data: [{ name: 'Unexpected' }] });
        api.getUniverse.mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"uu1"' }, data: '' });

        await act(async () => { await result.current.loadData(true); });
        await flush();

        expect(api.getUniverse).toHaveBeenCalledTimes(2);
        expect(api.getUniverse.mock.calls[1][2]).toBe('W/"uu1"');
        expect(result.current.project).toBe(parentProj);
        expect(result.current.universe).toBe(uniOverview);
        expect(result.current.subprojects).toBe(uniOverview.members);
        expect(result.current.episodes).toEqual([]);
    });
});
