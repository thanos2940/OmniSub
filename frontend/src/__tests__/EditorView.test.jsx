import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

let rowRenderCount = 0;

vi.mock('lucide-react', async () => {
    const actual = await vi.importActual('lucide-react');
    const OrigRefreshCw = actual.RefreshCw;
    return {
        ...actual,
        RefreshCw: (props) => {
            rowRenderCount += 1;
            return <OrigRefreshCw {...props} />;
        },
    };
});

vi.mock('../api', () => ({
    api: {
        getEpisode: vi.fn(),
        getProject: vi.fn(),
        saveEpisode: vi.fn(),
        retranslateLine: vi.fn(),
    },
}));

const jobs = { addJob: vi.fn(), activeJobs: {}, snapshot: null, isLive: () => false };
vi.mock('../context/JobContext', () => ({
    useJobs: () => jobs,
    useJobActions: () => ({ addJob: jobs.addJob }),
    useJobSelector: (selector) => selector(jobs),
    isLiveInSnapshot: () => false,
}));
const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
const dialogs = { confirm: vi.fn(async () => true) };
vi.mock('../context/DialogContext', () => ({ useDialogs: () => dialogs }));
const queue = { active: new Map(), refresh: vi.fn() };
const translateHook = { translate: vi.fn(), busy: false, notice: null, clearNotice: vi.fn() };
vi.mock('../hooks/useTranslate', () => ({
    errorText: (err, fallback) => fallback,
    useEpisodeQueue: () => queue,
    useTranslate: () => translateHook,
    useTranslationEngine: () => 'agent',
}));
vi.mock('../components/TermHarvestModal', () => ({ default: () => null }));

import { api } from '../api';
import EpisodeView from '../components/EpisodeView';
import EditorView from '../components/EditorView';

const makeCues = (count = 4) =>
    Array.from({ length: count }, (_, i) => ({
        id: i + 1,
        timecode: `00:00:0${i},000 --> 00:00:0${i + 1},000`,
        original: `Original ${i + 1}`,
        translated: `Greek ${i + 1}`,
        translations: {
            el: `Greek ${i + 1}`,
            es: `Spanish ${i + 1}`,
        },
    }));

const renderEpisode = () =>
    render(
        <MemoryRouter initialEntries={['/project/Show/episode/E1']}>
            <Routes>
                <Route path="/project/:projectName/episode/:episodeName" element={<EpisodeView />} />
            </Routes>
        </MemoryRouter>
    );

const flush = () => act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); });

const deferred = () => {
    let resolve;
    let reject;
    const promise = new Promise((res, rej) => {
        resolve = res;
        reject = rej;
    });
    return { promise, resolve, reject };
};

describe('EpisodeView and EditorView reference preservation and edit isolation', () => {
    beforeEach(() => {
        rowRenderCount = 0;
        api.getEpisode.mockReset();
        api.getProject.mockReset();
        api.saveEpisode.mockReset();
        api.retranslateLine.mockReset();
        dialogs.confirm.mockReset();
        dialogs.confirm.mockResolvedValue(true);

        api.getEpisode.mockResolvedValue({
            status: 200,
            headers: { etag: 'e1' },
            data: { data: makeCues(5), metadata: {} },
        });
        api.getProject.mockResolvedValue({
            status: 200,
            data: {
                name: 'Show',
                target_language: 'Greek',
                target_languages: ['Greek', 'Spanish'],
                glossary: { terms: [] },
                episodes: [],
            },
        });
        api.saveEpisode.mockResolvedValue({ data: { etag: 'e2' }, headers: {} });
    });

    it('isolates 1-based numeric cue IDs so editing cue 1 does not overwrite cue 2', async () => {
        renderEpisode();
        await flush();

        const textareas = screen.getAllByRole('textbox').filter((el) => el.tagName === 'TEXTAREA');
        expect(textareas).toHaveLength(5);
        expect(textareas[0]).toHaveValue('Greek 1');
        expect(textareas[1]).toHaveValue('Greek 2');

        fireEvent.change(textareas[0], { target: { value: 'Updated Greek 1' } });

        expect(textareas[0]).toHaveValue('Updated Greek 1');
        expect(textareas[1]).toHaveValue('Greek 2');
        expect(textareas[2]).toHaveValue('Greek 3');
    });

    it('re-renders only the edited SubtitleRow in primary language mode and preserves untouched row references', async () => {
        const initialCues = makeCues(5);
        api.getEpisode.mockResolvedValue({
            status: 200,
            headers: { etag: 'e1' },
            data: { data: initialCues, metadata: {} },
        });

        renderEpisode();
        await flush();

        const textareas = screen.getAllByRole('textbox').filter((el) => el.tagName === 'TEXTAREA');
        expect(textareas).toHaveLength(5);
        expect(rowRenderCount).toBeGreaterThanOrEqual(5);

        rowRenderCount = 0;
        fireEvent.change(textareas[0], { target: { value: 'Edited cue 1' } });

        expect(rowRenderCount).toBe(1);

        await act(async () => {
            fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
        });
        await flush();

        const savedPayload = api.saveEpisode.mock.calls[0][2];
        expect(savedPayload[0]).not.toBe(initialCues[0]);
        expect(savedPayload[0].translated).toBe('Edited cue 1');
        expect(savedPayload[0].translations.el).toBe('Edited cue 1');
        for (let i = 1; i < initialCues.length; i++) {
            expect(savedPayload[i]).toBe(initialCues[i]);
        }
    });

    it('re-renders only the edited SubtitleRow in secondary language mode and preserves untouched references', async () => {
        const initialCues = makeCues(5);
        api.getEpisode.mockResolvedValue({
            status: 200,
            headers: { etag: 'e1' },
            data: { data: initialCues, metadata: {} },
        });

        renderEpisode();
        await flush();

        const langSelect = screen.getByLabelText(/Language/i);
        fireEvent.change(langSelect, { target: { value: 'Spanish' } });
        await flush();

        const textareas = screen.getAllByRole('textbox').filter((el) => el.tagName === 'TEXTAREA');
        expect(textareas[0]).toHaveValue('Spanish 1');
        expect(textareas[1]).toHaveValue('Spanish 2');

        rowRenderCount = 0;
        fireEvent.change(textareas[2], { target: { value: 'Edited Spanish 3' } });

        expect(rowRenderCount).toBe(1);
        expect(textareas[2]).toHaveValue('Edited Spanish 3');
        expect(textareas[3]).toHaveValue('Spanish 4');

        await act(async () => {
            fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
        });
        await flush();

        const savedPayload = api.saveEpisode.mock.calls[0][2];
        expect(api.saveEpisode.mock.calls[0][3]).toEqual({ lang: 'Spanish', etag: 'e1' });
        expect(savedPayload[2]).not.toBe(initialCues[2]);
        expect(savedPayload[2].translations.es).toBe('Edited Spanish 3');
        expect(savedPayload[2].translated).toBe('Greek 3');
        for (let i = 0; i < initialCues.length; i++) {
            if (i !== 2) {
                expect(savedPayload[i]).toBe(initialCues[i]);
            }
        }
    });

    it('preserves Ctrl+Enter save-and-focus navigation to the next cue textarea', () => {
        const onSave = vi.fn();
        const cues = makeCues(3);

        render(
            <EditorView
                data={cues}
                glossary={{ terms: [] }}
                project={{ name: 'Show', target_language: 'Greek' }}
                projectName="Show"
                episodeName="E1"
                activeLanguage="Greek"
                onDataUpdate={vi.fn()}
                onSave={onSave}
                isLoading={false}
                dirty={true}
            />
        );

        const textareas = screen.getAllByRole('textbox').filter((el) => el.tagName === 'TEXTAREA');
        textareas[0].focus();
        expect(document.activeElement).toBe(textareas[0]);

        fireEvent.keyDown(textareas[0], { key: 'Enter', ctrlKey: true });

        expect(onSave).toHaveBeenCalledTimes(1);
        expect(document.activeElement).toBe(textareas[1]);
    });

    it('keeps bulk shift translations working while preserving unaffected rows before the anchor', async () => {
        const initialCues = makeCues(4);
        api.getEpisode.mockResolvedValue({
            status: 200,
            headers: { etag: 'e1' },
            data: { data: initialCues, metadata: {} },
        });

        renderEpisode();
        await flush();

        // Select cue 2 (index 1, id 2) via its checkbox (first checkbox is select-all, then desktop+mobile per row)
        const checkboxes = screen.getAllByRole('checkbox');
        // Index 0 is select-all; each row has 2 checkboxes (mobile + desktop), so row index 1 starts at index 3
        fireEvent.click(checkboxes[3]);

        const shiftUpBtn = screen.getByRole('button', { name: /Shift up/i });
        await act(async () => {
            fireEvent.click(shiftUpBtn);
        });
        await flush();

        const textareas = screen.getAllByRole('textbox').filter((el) => el.tagName === 'TEXTAREA');
        expect(textareas[0]).toHaveValue('Greek 1');
        expect(textareas[1]).toHaveValue('Greek 3');
        expect(textareas[2]).toHaveValue('Greek 4');
        expect(textareas[3]).toHaveValue('');

        await act(async () => {
            fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
        });
        await flush();

        const savedPayload = api.saveEpisode.mock.calls[0][2];
        expect(savedPayload[0]).toBe(initialCues[0]);
        expect(savedPayload[1]).not.toBe(initialCues[1]);
    });

    it('re-renders only the active SubtitleRow on retranslate start and completion and blocks concurrent clicks', async () => {
        const firstRequest = deferred();
        const secondRequest = deferred();
        const onRetranslateLine = vi.fn()
            .mockImplementationOnce(() => firstRequest.promise)
            .mockImplementationOnce(() => secondRequest.promise);
        const cues = makeCues(5);

        const { container } = render(
            <EditorView
                data={cues}
                glossary={{ terms: [] }}
                project={{ name: 'Show', target_language: 'Greek' }}
                projectName="Show"
                episodeName="E1"
                activeLanguage="Greek"
                onDataUpdate={vi.fn()}
                onSave={vi.fn()}
                onRetranslateLine={onRetranslateLine}
                isLoading={false}
                dirty={false}
            />
        );

        const retranslateButtons = screen.getAllByRole('button', { name: /Retranslate line/i });
        const textareas = screen.getAllByRole('textbox').filter((el) => el.tagName === 'TEXTAREA');
        expect(retranslateButtons).toHaveLength(5);
        expect(rowRenderCount).toBe(5);
        expect(container.querySelector('[data-retranslating="true"]')).toBeNull();

        // Start retranslate on cue 2 (index 1): only that single row should re-render.
        rowRenderCount = 0;
        fireEvent.click(retranslateButtons[1]);

        expect(onRetranslateLine).toHaveBeenCalledTimes(1);
        expect(onRetranslateLine).toHaveBeenCalledWith(1);
        expect(rowRenderCount).toBe(1);
        expect(screen.getByRole('status')).toHaveTextContent(/Translating this line again/i);
        expect(textareas[1]).toBeDisabled();
        expect(textareas[0]).not.toBeDisabled();
        expect(textareas[2]).not.toBeDisabled();
        expect(retranslateButtons[1]).toBeDisabled();
        expect(retranslateButtons[2]).not.toBeDisabled();
        expect(container.querySelector('[data-retranslating="true"]')).not.toBeNull();

        // Clicking another cue's retranslate button while active must be ignored without extra renders.
        fireEvent.click(retranslateButtons[2]);
        expect(onRetranslateLine).toHaveBeenCalledTimes(1);
        expect(rowRenderCount).toBe(1);

        // Completing the request should re-render only the active row and clear the container attribute.
        rowRenderCount = 0;
        await act(async () => {
            firstRequest.resolve();
            await firstRequest.promise;
        });

        expect(rowRenderCount).toBe(1);
        expect(screen.queryByRole('status')).toBeNull();
        expect(textareas[1]).not.toBeDisabled();
        expect(container.querySelector('[data-retranslating="true"]')).toBeNull();

        // Once finished, retranslating another cue works again.
        rowRenderCount = 0;
        fireEvent.click(retranslateButtons[2]);
        expect(onRetranslateLine).toHaveBeenCalledTimes(2);
        expect(onRetranslateLine).toHaveBeenLastCalledWith(2);
        expect(rowRenderCount).toBe(1);

        await act(async () => {
            secondRequest.resolve();
            await secondRequest.promise;
        });
    });

    it('clears retranslate lock when onRetranslateLine rejects so subsequent requests succeed', async () => {
        const failedRequest = deferred();
        const nextRequest = deferred();
        const onRetranslateLine = vi.fn()
            .mockImplementationOnce(() => failedRequest.promise)
            .mockImplementationOnce(() => nextRequest.promise);

        const { container } = render(
            <EditorView
                data={makeCues(3)}
                glossary={{ terms: [] }}
                project={{ name: 'Show', target_language: 'Greek' }}
                projectName="Show"
                episodeName="E1"
                activeLanguage="Greek"
                onDataUpdate={vi.fn()}
                onSave={vi.fn()}
                onRetranslateLine={onRetranslateLine}
                isLoading={false}
                dirty={false}
            />
        );

        const retranslateButtons = screen.getAllByRole('button', { name: /Retranslate line/i });
        fireEvent.click(retranslateButtons[0]);
        expect(container.querySelector('[data-retranslating="true"]')).not.toBeNull();

        await act(async () => {
            failedRequest.reject(new Error('network error'));
            await failedRequest.promise.catch(() => {});
        });

        expect(container.querySelector('[data-retranslating="true"]')).toBeNull();
        fireEvent.click(retranslateButtons[1]);
        expect(onRetranslateLine).toHaveBeenCalledTimes(2);
        expect(onRetranslateLine).toHaveBeenLastCalledWith(1);

        await act(async () => {
            nextRequest.resolve();
            await nextRequest.promise;
        });
    });

    it('isolates EpisodeView single-line retranslate renders and updates single-pass counts and stats', async () => {
        const cues = makeCues(5);
        cues[4] = {
            ...cues[4],
            translated: '',
            translations: { el: '', es: 'Spanish 5' },
        };
        api.getEpisode.mockResolvedValue({
            status: 200,
            headers: { etag: 'e1' },
            data: { data: cues, metadata: {} },
        });
        const pending = deferred();
        api.retranslateLine.mockImplementationOnce(() => pending.promise);

        renderEpisode();
        await flush();

        expect(screen.getByText(/1 not translated yet/i)).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'All (5)' })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Untranslated (1)' })).toBeInTheDocument();

        const retranslateButtons = screen.getAllByRole('button', { name: /Retranslate line/i });
        rowRenderCount = 0;
        fireEvent.click(retranslateButtons[4]);

        expect(api.retranslateLine).toHaveBeenCalledTimes(1);
        expect(rowRenderCount).toBe(1);

        rowRenderCount = 0;
        await act(async () => {
            pending.resolve({
                data: { translated: 'Greek 5', previous_translated: '', etag: 'e2' },
            });
            await pending.promise;
        });
        await flush();

        expect(rowRenderCount).toBe(1);
        const textareas = screen.getAllByRole('textbox').filter((el) => el.tagName === 'TEXTAREA');
        expect(textareas[4]).toHaveValue('Greek 5');
        expect(screen.getByText(/fully translated/i)).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Untranslated (0)' })).toBeInTheDocument();
    });
});
