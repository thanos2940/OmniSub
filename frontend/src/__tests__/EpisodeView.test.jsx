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
        api.getEpisode.mockReset();
        api.getProject.mockReset();
        api.saveEpisode.mockReset();
        api.getProject.mockImplementation(() => Promise.resolve(project));
    });
    afterEach(() => vi.useRealTimers());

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
});
