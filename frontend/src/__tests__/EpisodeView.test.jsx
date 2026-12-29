import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter, Routes, Route, useNavigate } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getEpisode: vi.fn(),
        getProject: vi.fn(),
        saveEpisode: vi.fn(),
    },
}));
let live = false;
const jobs = { addJob: vi.fn(), activeJobs: {}, snapshot: null, isLive: () => live };
vi.mock('../context/JobContext', () => ({
    useJobs: () => jobs,
    useJobActions: () => ({ addJob: jobs.addJob }),
    useJobSelector: (selector) => selector(jobs),
    isLiveInSnapshot: () => live,
}));
const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
const queue = { active: new Map(), refresh: vi.fn() };
let onQueueSettled = null;
const translateHook = { translate: vi.fn(), busy: false, notice: null, clearNotice: vi.fn() };
vi.mock('../hooks/useTranslate', () => ({
    errorText: (err, fallback) => fallback,
    useEpisodeQueue: (_projectName, onSettled) => {
        onQueueSettled = onSettled;
        return queue;
    },
    useTranslate: () => translateHook,
    useTranslationEngine: () => 'agent',
}));
vi.mock('../components/TermHarvestModal', () => ({ default: () => null }));
// A minimal editor: one textarea per line, and the Save button.
vi.mock('../components/EditorView', () => ({
    default: ({ data, onDataUpdate, onSave, dirty }) => (
        <div>
            {dirty && <span>Unsaved changes</span>}
            {data.map((item, idx) => (
                <textarea key={idx} aria-label={`line ${idx}`} value={item.translated || ''}
                    onChange={e => onDataUpdate(data.map((it, i) => (i === idx ? { ...it, translated: e.target.value } : it)))} />
            ))}
            <button type="button" onClick={() => onSave()}>Save</button>
        </div>
    ),
}));

import { api } from '../api';
import EpisodeView from '../components/EpisodeView';

const deferred = () => {
    let resolve;
    const promise = new Promise(r => { resolve = r; });
    return { promise, resolve };
};
const episode = (text, etag = 'e1') => ({ status: 200, headers: { etag }, data: { data: [{ id: 1, original: 'Hi', translated: text, translations: { el: text } }], metadata: {} } });
const project = { status: 200, data: { name: 'Show', target_language: 'Greek', glossary: { terms: [] }, episodes: [] } };

let navigateTo = null;
const Nav = () => { navigateTo = useNavigate(); return null; };
const renderAt = (path) => render(
    <MemoryRouter initialEntries={[path]}>
        <Nav />
        <Routes>
            <Route path="/project/:projectName/episode/:episodeName" element={<EpisodeView />} />
        </Routes>
    </MemoryRouter>
);
const flush = () => act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); });

describe('EpisodeView loads', () => {
    beforeEach(() => {
        live = false;
        onQueueSettled = null;
        api.getEpisode.mockReset();
        api.getProject.mockReset();
        api.saveEpisode.mockReset();
        api.getProject.mockImplementation(() => Promise.resolve(project));
    });
    afterEach(() => {
        vi.useRealTimers();
        vi.restoreAllMocks();
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
    });

    it("ignores a late answer for the previous episode", async () => {
        const first = deferred();
        const second = deferred();
        api.getEpisode.mockImplementation((p, ep) => (ep === 'E1' ? first.promise : second.promise));
        renderAt('/project/Show/episode/E1');
        await flush();

        await act(async () => { navigateTo('/project/Show/episode/E2'); });
        await act(async () => { second.resolve(episode('second episode')); });
        await flush();
        expect(screen.getByLabelText('line 0')).toHaveValue('second episode');

        await act(async () => { first.resolve(episode('first episode')); });
        await flush();
        expect(screen.getByLabelText('line 0')).toHaveValue('second episode');
    });

    it('a background poll that answers after the user typed does not overwrite the edit', async () => {
        vi.useFakeTimers();
        live = true;
        const poll = deferred();
        api.getEpisode
            .mockImplementationOnce(() => Promise.resolve(episode('server v1')))
            .mockImplementation(() => poll.promise);
        renderAt('/project/Show/episode/E1');
        await flush();
        expect(screen.getByLabelText('line 0')).toHaveValue('server v1');

        await act(async () => { await vi.advanceTimersByTimeAsync(3000); }); // the poll starts
        expect(api.getEpisode).toHaveBeenCalledTimes(2);
        expect(api.getEpisode.mock.calls[1][2]).toBe('e1'); // sends the ETag

        fireEvent.change(screen.getByLabelText('line 0'), { target: { value: 'my edit' } });
        await act(async () => { poll.resolve(episode('server v2', 'e2')); });
        await flush();
        expect(screen.getByLabelText('line 0')).toHaveValue('my edit');
        expect(screen.getByText('Unsaved changes')).toBeInTheDocument();
    });

    it('a 304 poll does not fetch the project again', async () => {
        vi.useFakeTimers();
        live = true;
        api.getEpisode
            .mockImplementationOnce(() => Promise.resolve(episode('server v1')))
            .mockImplementation(() => Promise.resolve({ status: 304, headers: {}, data: '' }));
        renderAt('/project/Show/episode/E1');
        await flush();
        expect(api.getProject).toHaveBeenCalledTimes(1);
        await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(2);
        expect(api.getProject).toHaveBeenCalledTimes(1);
    });

    it('saves with If-Match and keeps the edits on a 409', async () => {
        api.getEpisode.mockImplementation(() => Promise.resolve(episode('server v1', 'e1')));
        api.saveEpisode.mockImplementation(() => Promise.reject({ response: { status: 409, data: { detail: 'Conflict: ETag mismatch.' } } }));
        renderAt('/project/Show/episode/E1');
        await flush();
        fireEvent.change(screen.getByLabelText('line 0'), { target: { value: 'my edit' } });
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Save' })); });
        await flush();
        expect(api.saveEpisode).toHaveBeenCalledWith('Show', 'E1', expect.any(Array), { lang: null, etag: 'e1' });
        expect(screen.getByLabelText('line 0')).toHaveValue('my edit');
        expect(screen.getByText('This episode changed on the server')).toBeInTheDocument();

        api.saveEpisode.mockImplementation(() => Promise.resolve({ data: { etag: 'e2' }, headers: {} }));
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Overwrite' })); });
        await flush();
        expect(api.saveEpisode).toHaveBeenLastCalledWith('Show', 'E1', expect.any(Array), { lang: null, etag: '*' });
    });

    it('does not overlap slow live polls while a poll is in flight', async () => {
        vi.useFakeTimers();
        live = true;
        const slowPoll = deferred();
        api.getEpisode
            .mockImplementationOnce(() => Promise.resolve(episode('server v1', 'e1')))
            .mockImplementationOnce(() => slowPoll.promise)
            .mockImplementation(() => Promise.resolve(episode('server v3', 'e3')));

        renderAt('/project/Show/episode/E1');
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // First poll starts at 3s and stays in flight for 12s: no overlapping polls are fired.
        await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
        expect(api.getEpisode).toHaveBeenCalledTimes(2);
        await act(async () => { await vi.advanceTimersByTimeAsync(12000); });
        expect(api.getEpisode).toHaveBeenCalledTimes(2);

        // Once the slow poll finishes, the next poll runs 3s later.
        await act(async () => { slowPoll.resolve(episode('server v2', 'e2')); });
        await flush();
        expect(screen.getByLabelText('line 0')).toHaveValue('server v2');
        await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(3);
        expect(api.getEpisode.mock.calls[2][2]).toBe('e2');
    });

    it('backs off exponentially on live poll errors and recovers on success', async () => {
        vi.useFakeTimers();
        live = true;
        const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
        api.getEpisode
            .mockImplementationOnce(() => Promise.resolve(episode('server v1', 'e1')))
            .mockImplementationOnce(() => Promise.reject(new Error('network down 1')))
            .mockImplementationOnce(() => Promise.reject(new Error('network down 2')))
            .mockImplementation(() => Promise.resolve(episode('server v2', 'e2')));

        renderAt('/project/Show/episode/E1');
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // First poll at 3s fails -> backoff to 6s (3000 * 2^1).
        await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(2);

        await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
        expect(api.getEpisode).toHaveBeenCalledTimes(2); // still waiting

        // At +6s, second poll fails -> backoff to 12s (3000 * 2^2).
        await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(3);

        await act(async () => { await vi.advanceTimersByTimeAsync(9000); });
        expect(api.getEpisode).toHaveBeenCalledTimes(3); // still waiting

        // At +12s, third poll succeeds -> resets interval back to 3s.
        await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(4);
        expect(screen.getByLabelText('line 0')).toHaveValue('server v2');

        await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(5);
        expect(errSpy).toHaveBeenCalledTimes(2);
    });

    it('catches up immediately on visibilitychange when returning from hidden', async () => {
        vi.useFakeTimers();
        live = true;
        api.getEpisode
            .mockImplementationOnce(() => Promise.resolve(episode('server v1', 'e1')))
            .mockImplementation(() => Promise.resolve(episode('server v2', 'e2')));

        renderAt('/project/Show/episode/E1');
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // Hide the tab: polling does not fetch while hidden.
        Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // Become visible again: usePoll triggers an immediate catch-up poll.
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        await act(async () => {
            document.dispatchEvent(new Event('visibilitychange'));
            await vi.advanceTimersByTimeAsync(0);
        });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(2);
        expect(screen.getByLabelText('line 0')).toHaveValue('server v2');
    });

    it('does not refetch api.getProject on non-304 silent polls', async () => {
        vi.useFakeTimers();
        live = true;
        api.getEpisode
            .mockImplementationOnce(() => Promise.resolve(episode('v1', 'e1')))
            .mockImplementationOnce(() => Promise.resolve(episode('v2', 'e2')))
            .mockImplementationOnce(() => Promise.resolve(episode('v3', 'e3')))
            .mockImplementationOnce(() => Promise.resolve(episode('v4', 'e4')));

        renderAt('/project/Show/episode/E1');
        await flush();
        expect(api.getProject).toHaveBeenCalledTimes(1);

        for (let i = 0; i < 3; i++) {
            await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
            await flush();
        }
        expect(api.getEpisode).toHaveBeenCalledTimes(4);
        expect(api.getProject).toHaveBeenCalledTimes(1);
        expect(screen.getByLabelText('line 0')).toHaveValue('v4');
    });

    it('skips post-save getEpisode when saveEpisode returns an ETag and falls back when ETag is omitted', async () => {
        api.getEpisode
            .mockImplementationOnce(() => Promise.resolve(episode('v1', 'e1')))
            .mockImplementationOnce(() => Promise.resolve(episode('v4', 'e4')));
        api.saveEpisode
            .mockImplementationOnce(() => Promise.resolve({ data: { etag: 'e2' }, headers: {} }))
            .mockImplementationOnce(() => Promise.resolve({ data: {}, headers: { etag: 'e3' } }))
            .mockImplementationOnce(() => Promise.resolve({ data: {}, headers: {} }));

        renderAt('/project/Show/episode/E1');
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // Save 1 (body etag): skips redundant GET and updates etagRef to e2.
        fireEvent.change(screen.getByLabelText('line 0'), { target: { value: 'edit 1' } });
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Save' })); });
        await flush();
        expect(api.saveEpisode).toHaveBeenNthCalledWith(1, 'Show', 'E1', expect.any(Array), { lang: null, etag: 'e1' });
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // Save 2 (header etag): sends updated e2, skips redundant GET, updates etagRef to e3.
        fireEvent.change(screen.getByLabelText('line 0'), { target: { value: 'edit 2' } });
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Save' })); });
        await flush();
        expect(api.saveEpisode).toHaveBeenNthCalledWith(2, 'Show', 'E1', expect.any(Array), { lang: null, etag: 'e2' });
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // Save 3 (no etag returned): falls back to loadData(true) to re-sync ETag.
        fireEvent.change(screen.getByLabelText('line 0'), { target: { value: 'edit 3' } });
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Save' })); });
        await flush();
        expect(api.saveEpisode).toHaveBeenNthCalledWith(3, 'Show', 'E1', expect.any(Array), { lang: null, etag: 'e3' });
        expect(api.getEpisode).toHaveBeenCalledTimes(2);
    });

    it('passes AbortSignal and cancels in-flight fetches on episode switch and unmount without error logging', async () => {
        vi.useFakeTimers();
        live = true;
        const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
        const signals = [];
        const abortable = (signal) => new Promise((_resolve, reject) => {
            signal?.addEventListener('abort', () => reject(Object.assign(new Error('canceled'), { code: 'ERR_CANCELED' })));
        });
        api.getEpisode.mockImplementation((p, ep, etag, signal) => {
            signals.push(signal);
            if (ep === 'E1') return abortable(signal);
            if (signals.length === 2) return Promise.resolve(episode('ep2', 'e2'));
            return abortable(signal);
        });

        const { unmount } = renderAt('/project/Show/episode/E1');
        await flush();
        expect(signals[0]).toBeInstanceOf(AbortSignal);
        expect(signals[0].aborted).toBe(false);
        expect(api.getProject.mock.calls[0][1]).toBe(signals[0]);

        // Switching episodes aborts E1's in-flight request.
        await act(async () => { navigateTo('/project/Show/episode/E2'); });
        await flush();
        expect(signals[0].aborted).toBe(true);
        expect(signals[1]).toBeInstanceOf(AbortSignal);
        expect(signals[1].aborted).toBe(false);

        // Start a live poll for E2, then unmount while it is in flight.
        await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
        expect(signals[2]).toBeInstanceOf(AbortSignal);
        expect(signals[2].aborted).toBe(false);

        unmount();
        await flush();
        expect(signals[2].aborted).toBe(true);
        expect(errSpy).not.toHaveBeenCalled();
    });

    it('coalesces omnisub:agent-submitted and onSettled into 1 ETag-bearing getEpisode call and ignores other episodes', async () => {
        const subFetch = deferred();
        api.getEpisode
            .mockImplementationOnce(() => Promise.resolve(episode('v1', 'e1')))
            .mockImplementationOnce(() => subFetch.promise);

        renderAt('/project/Show/episode/E1');
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // Settling a different episode in the same project triggers 0 getEpisode calls.
        await act(async () => { onQueueSettled?.(['E2']); });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // Overlapping agent-submitted + onSettled for E1 runs 1 silent fetch with stored ETag 'e1'.
        act(() => {
            window.dispatchEvent(new CustomEvent('omnisub:agent-submitted', {
                detail: { project_name: 'Show', episode_name: 'E1' },
            }));
            onQueueSettled?.(['E1']);
        });
        expect(api.getEpisode).toHaveBeenCalledTimes(2);
        expect(api.getEpisode.mock.calls[1][2]).toBe('e1');
        expect(api.getEpisode.mock.calls[1][3]).toBeInstanceOf(AbortSignal);

        await act(async () => { subFetch.resolve(episode('v2', 'e2')); });
        await flush();
        expect(screen.getByLabelText('line 0')).toHaveValue('v2');

        // A follow-up onSettled right after the 200 response is also coalesced.
        await act(async () => { onQueueSettled?.(['E1']); });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(2);
    });

    it('aborts internal silent reload from omnisub:agent-submitted on episode switch and preserves dirty edits on onSettled', async () => {
        const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
        const signals = [];
        api.getEpisode
            .mockImplementationOnce((_p, _ep, _etag, signal) => {
                signals.push(signal);
                return Promise.resolve(episode('v1', 'e1'));
            })
            .mockImplementationOnce((_p, _ep, _etag, signal) => {
                signals.push(signal);
                return new Promise((_resolve, reject) => {
                    signal?.addEventListener('abort', () => reject(Object.assign(new Error('canceled'), { code: 'ERR_CANCELED' })));
                });
            })
            .mockImplementationOnce((_p, _ep, _etag, signal) => {
                signals.push(signal);
                return Promise.resolve(episode('ep2', 'e2'));
            });

        renderAt('/project/Show/episode/E1');
        await flush();

        // Dirty edits are never overwritten or reloaded by onSettled.
        fireEvent.change(screen.getByLabelText('line 0'), { target: { value: 'unsaved' } });
        await act(async () => { onQueueSettled?.(['E1']); });
        expect(api.getEpisode).toHaveBeenCalledTimes(1);
        expect(screen.getByLabelText('line 0')).toHaveValue('unsaved');

        // Clear dirty via save or switch directly to test abort on silent fetch: start on clean episode.
        api.saveEpisode.mockResolvedValueOnce({ data: { etag: 'e1-saved' }, headers: {} });
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Save' })); });
        await flush();

        act(() => {
            window.dispatchEvent(new CustomEvent('omnisub:agent-submitted', {
                detail: { project_name: 'Show', episode_name: 'E1' },
            }));
        });
        expect(signals[1]).toBeInstanceOf(AbortSignal);
        expect(signals[1].aborted).toBe(false);

        await act(async () => { navigateTo('/project/Show/episode/E2'); });
        await flush();
        expect(signals[1].aborted).toBe(true);
        expect(errSpy).not.toHaveBeenCalled();
    });

    it('defers omnisub:agent-submitted and omnisub:sync-completed refreshes while hidden and coalesces on visibilitychange', async () => {
        api.getEpisode
            .mockResolvedValueOnce(episode('v1', 'e1'))
            .mockResolvedValueOnce(episode('v2', 'e2'));

        renderAt('/project/Show/episode/E1');
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // Hide the tab and dispatch multiple matching events -> zero GET requests while hidden.
        Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        act(() => {
            window.dispatchEvent(new CustomEvent('omnisub:agent-submitted', { detail: { project_name: 'Show', episode_name: 'E1' } }));
            window.dispatchEvent(new CustomEvent('omnisub:sync-completed', { detail: { project_name: 'Show' } }));
            window.dispatchEvent(new CustomEvent('omnisub:agent-submitted', { detail: { project_name: 'Show', episode_name: 'E1' } }));
        });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // Becoming visible triggers exactly one coalesced refresh.
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        act(() => {
            document.dispatchEvent(new Event('visibilitychange'));
        });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(2);
        expect(screen.getByLabelText('line 0')).toHaveValue('v2');

        // Another visibilitychange with no pending events does not refetch.
        act(() => {
            document.dispatchEvent(new Event('visibilitychange'));
        });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(2);
    });

    it('does not trigger deferred refresh on visibilitychange when editor has unsaved edits', async () => {
        api.getEpisode.mockResolvedValue(episode('v1', 'e1'));

        renderAt('/project/Show/episode/E1');
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // Mark dirty, hide tab, emit events, then return to visible -> still no reload.
        fireEvent.change(screen.getByLabelText('line 0'), { target: { value: 'local edit' } });
        Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        act(() => {
            window.dispatchEvent(new CustomEvent('omnisub:agent-submitted', { detail: { project_name: 'Show', episode_name: 'E1' } }));
        });
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        act(() => {
            document.dispatchEvent(new Event('visibilitychange'));
        });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(1);
        expect(screen.getByLabelText('line 0')).toHaveValue('local edit');
    });
});
