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
const jobs = { addJob: vi.fn(), activeJobs: {}, isLive: () => live };
vi.mock('../context/JobContext', () => ({ useJobs: () => jobs }));
const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
const queue = { active: new Map(), refresh: vi.fn() };
const translateHook = { translate: vi.fn(), busy: false, notice: null, clearNotice: vi.fn() };
vi.mock('../hooks/useTranslate', () => ({
    errorText: (err, fallback) => fallback,
    useEpisodeQueue: () => queue,
    useTranslate: () => translateHook,
    useTranslationEngine: () => 'agent',
}));
vi.mock('../components/TermHarvestModal', () => ({ default: () => null }));
let lastEditorProps = null;
// A minimal editor: one textarea per line, and the Save button.
vi.mock('../components/EditorView', () => ({
    default: (props) => {
        lastEditorProps = props;
        const { data, onDataUpdate, onSave, dirty } = props;
        return (
            <div>
                {dirty && <span>Unsaved changes</span>}
                {data.map((item, idx) => (
                    <textarea key={idx} aria-label={`line ${idx}`} value={item.translated || ''}
                        onChange={e => onDataUpdate(data.map((it, i) => (i === idx ? { ...it, translated: e.target.value, is_edited: true } : it)))} />
                ))}
                <button type="button" onClick={() => onSave()}>Save</button>
            </div>
        );
    },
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
        lastEditorProps = null;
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

    it('preserves untouched row references on single-line edit in primary language', async () => {
        const multiLineEpisode = {
            status: 200,
            headers: { etag: 'e1' },
            data: {
                data: [
                    { id: 1, original: 'One', translated: 'Ένα', translations: { el: 'Ένα' } },
                    { id: 2, original: 'Two', translated: '', translations: { el: '' } },
                    { id: 3, original: 'Three', translated: 'Τρία', translations: { el: 'Τρία' } },
                ],
                metadata: {},
            },
        };
        api.getEpisode.mockImplementation(() => Promise.resolve(multiLineEpisode));
        api.saveEpisode.mockImplementation(() => Promise.resolve({ data: { etag: 'e2' }, headers: {} }));
        renderAt('/project/Show/episode/E1');
        await flush();

        expect(screen.getByText(/1 not translated yet/)).toBeInTheDocument();
        const beforeRows = lastEditorProps.data;
        expect(beforeRows).toHaveLength(3);

        fireEvent.change(screen.getByLabelText('line 1'), { target: { value: 'Δύο' } });
        const afterRows = lastEditorProps.data;

        expect(afterRows[0]).toBe(beforeRows[0]);
        expect(afterRows[2]).toBe(beforeRows[2]);
        expect(afterRows[1]).not.toBe(beforeRows[1]);
        expect(afterRows[1].translated).toBe('Δύο');
        expect(afterRows[1].translations.el).toBe('Δύο');
        expect(afterRows[1].is_edited).toBe(true);
        expect(screen.getByText('Unsaved changes')).toBeInTheDocument();
        expect(screen.getByText(/fully translated/)).toBeInTheDocument();

        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Save' })); });
        await flush();
        const savedPayload = api.saveEpisode.mock.calls[0][2];
        expect(savedPayload[0]).toBe(beforeRows[0]);
        expect(savedPayload[2]).toBe(beforeRows[2]);
        expect(savedPayload[1].translated).toBe('Δύο');
        expect(savedPayload[1].translations.el).toBe('Δύο');
    });

    it('preserves untouched row references on single-line edit in secondary language and resets cache on language switch', async () => {
        const multiLangProject = {
            status: 200,
            data: {
                name: 'Show',
                target_language: 'Greek',
                target_languages: ['Greek', 'Spanish'],
                glossary: { terms: [] },
                episodes: [],
            },
        };
        const multiLineEpisode = {
            status: 200,
            headers: { etag: 'e1' },
            data: {
                data: [
                    { id: 1, original: 'One', translated: 'Ένα', translations: { el: 'Ένα', es: 'Uno' } },
                    { id: 2, original: 'Two', translated: 'Δύο', translations: { el: 'Δύο', es: 'Dos' } },
                    { id: 3, original: 'Three', translated: 'Τρία', translations: { el: 'Τρία', es: 'Tres' } },
                ],
                metadata: {},
            },
        };
        api.getProject.mockImplementation(() => Promise.resolve(multiLangProject));
        api.getEpisode.mockImplementation(() => Promise.resolve(multiLineEpisode));
        renderAt('/project/Show/episode/E1');
        await flush();

        // Switch to secondary language (Spanish)
        fireEvent.change(screen.getByLabelText('Language'), { target: { value: 'Spanish' } });
        const spanishBefore = lastEditorProps.data;
        expect(spanishBefore.map(r => r.translated)).toEqual(['Uno', 'Dos', 'Tres']);

        // Edit line 1 in Spanish
        fireEvent.change(screen.getByLabelText('line 1'), { target: { value: 'Dos editado' } });
        const spanishAfter = lastEditorProps.data;

        expect(spanishAfter[0]).toBe(spanishBefore[0]);
        expect(spanishAfter[2]).toBe(spanishBefore[2]);
        expect(spanishAfter[1]).not.toBe(spanishBefore[1]);
        expect(spanishAfter[1].translated).toBe('Dos editado');
        expect(spanishAfter[1].translations.es).toBe('Dos editado');
        expect(spanishAfter[1].translations.el).toBe('Δύο');

        // Switch back to primary language (Greek): cache must be bypassed and Greek text intact
        fireEvent.change(screen.getByLabelText('Language'), { target: { value: 'Greek' } });
        const greekAfter = lastEditorProps.data;
        expect(greekAfter.map(r => r.translated)).toEqual(['Ένα', 'Δύο', 'Τρία']);
    });

    it('processes all rows when a bulk update replaces every row', async () => {
        const multiLineEpisode = {
            status: 200,
            headers: { etag: 'e1' },
            data: {
                data: [
                    { id: 1, original: 'One', translated: 'A', translations: { el: 'A' } },
                    { id: 2, original: 'Two', translated: 'B', translations: { el: 'B' } },
                ],
                metadata: {},
            },
        };
        api.getEpisode.mockImplementation(() => Promise.resolve(multiLineEpisode));
        renderAt('/project/Show/episode/E1');
        await flush();

        act(() => {
            lastEditorProps.onDataUpdate([
                { ...lastEditorProps.data[0], translated: 'B', is_edited: true },
                { ...lastEditorProps.data[1], translated: '', is_edited: true },
            ]);
        });

        expect(lastEditorProps.data.map(r => r.translated)).toEqual(['B', '']);
        expect(lastEditorProps.data.every(r => r.is_edited)).toBe(true);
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
});
