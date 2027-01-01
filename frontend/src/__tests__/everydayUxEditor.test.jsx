// P3-5, P3-6, P3-8, P3-9: the episode editor never loses, skips or half-writes an edit.
import { render, screen, fireEvent, act, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getEpisode: vi.fn(), getProject: vi.fn(), saveEpisode: vi.fn(), updateGlossary: vi.fn(),
        exportToPath: vi.fn(), downloadEpisode: vi.fn(),
    },
    saveBlob: vi.fn(),
}));
const jobs = { addJob: vi.fn(), activeJobs: {}, snapshot: null };
vi.mock('../context/JobContext', () => ({
    useJobActions: () => jobs,
    useJobSelector: (selector) => selector(jobs),
    isLiveInSnapshot: () => false,
}));
const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
const dialogs = { confirm: vi.fn() };
vi.mock('../context/DialogContext', () => ({ useDialogs: () => dialogs }));
const queue = { active: new Map(), refresh: vi.fn() };
const translateHook = { translate: vi.fn(), busy: false, notice: null, clearNotice: vi.fn() };
vi.mock('../hooks/useTranslate', () => ({
    errorText: (err, fallback) => fallback,
    useEpisodeQueue: () => queue,
    useTranslate: () => translateHook,
    useTranslationEngine: () => 'agent',
}));
const harvestProps = vi.fn();
vi.mock('../components/TermHarvestModal', () => ({ default: (props) => { harvestProps(props); return null; } }));

import { api } from '../api';
import EpisodeView from '../components/EpisodeView';

const cues = ['one', 'two', 'three', 'four'].map((t, i) => ({
    id: i + 1, timecode: `00:00:0${i},000 --> 00:00:0${i + 1},000`, original: `Line ${i + 1}`, translated: t, translations: { el: t },
}));

const open = async () => {
    render(
        <MemoryRouter initialEntries={['/project/Show/episode/E1']}>
            <Routes>
                <Route path="/project/:projectName/episode/:episodeName" element={<EpisodeView />} />
                <Route path="/" element={<p>Library page</p>} />
            </Routes>
        </MemoryRouter>,
    );
    await screen.findByLabelText('Translation for cue 1');
    await act(async () => {});   // the field can show before the effects of that render ran
};
const line = (n) => screen.getByLabelText(`Translation for cue ${n}`);
const edit = (n, value) => fireEvent.change(line(n), { target: { value } });
const texts = () => [1, 2, 3, 4].map(n => line(n).value);
const click = async (el) => act(async () => { fireEvent.click(el); });
const save = () => screen.getByRole('button', { name: 'Save changes' });

beforeEach(() => {
    vi.clearAllMocks();
    dialogs.confirm.mockResolvedValue(true);
    api.getEpisode.mockResolvedValue({ status: 200, headers: { etag: 'e1' }, data: { data: cues, metadata: { arr_media_path: '/tv/e1.mkv' } } });
    api.getProject.mockResolvedValue({
        status: 200,
        data: {
            name: 'Show', target_language: 'Greek', episodes: [], parent_project: 'Fate', suppressed_terms: ['Saber'],
            glossary: { terms: [{ term: 'Ghoul', translation: 'Γκουλ', type: 'other', gender: 'neuter' }] },
        },
    });
    api.saveEpisode.mockResolvedValue({ data: { etag: 'e2' } });
    api.updateGlossary.mockResolvedValue({ data: {} });
    api.exportToPath.mockResolvedValue({ data: { path: '/tv/e1.el.srt' } });
    api.downloadEpisode.mockResolvedValue({});
});

describe('saving, exporting and downloading', () => {
    it('writes next to the video only after the edits are saved, and not when saving fails (P3-8)', async () => {
        await open();
        edit(1, 'changed');
        api.saveEpisode.mockRejectedValueOnce(new Error('disk full'));
        await click(screen.getByRole('button', { name: 'Write next to the video' }));
        expect(api.saveEpisode).toHaveBeenCalledTimes(1);
        expect(api.exportToPath).not.toHaveBeenCalled();

        await click(screen.getByRole('button', { name: 'Write next to the video' }));
        expect(api.saveEpisode).toHaveBeenCalledTimes(2);
        expect(api.exportToPath).toHaveBeenCalledTimes(1);
        expect(api.saveEpisode.mock.invocationCallOrder[1]).toBeLessThan(api.exportToPath.mock.invocationCallOrder[0]);

        await click(screen.getByRole('button', { name: 'Write next to the video' }));   // nothing unsaved now
        expect(api.saveEpisode).toHaveBeenCalledTimes(2);
    });

    it('does not download the old text when saving fails (P3-8)', async () => {
        await open();
        edit(1, 'changed');
        api.saveEpisode.mockRejectedValueOnce(new Error('disk full'));
        await click(screen.getByRole('button', { name: 'Download' }));
        expect(api.downloadEpisode).not.toHaveBeenCalled();
        await click(screen.getByRole('button', { name: 'Download' }));
        expect(api.downloadEpisode).toHaveBeenCalledTimes(1);
    });

    it('Ctrl+S and Cmd+S save only when there is something to save, on a Greek layout too (P3-9)', async () => {
        await open();
        const press = async (init) => {
            let notPrevented;
            await act(async () => { notPrevented = fireEvent.keyDown(window, init); });
            return notPrevented;
        };
        expect(save()).toBeDisabled();
        expect(await press({ key: 's', ctrlKey: true })).toBe(false);   // the browser's own save dialog stays away
        expect(api.saveEpisode).not.toHaveBeenCalled();

        edit(1, 'a');
        expect(save()).toBeEnabled();
        await press({ key: 's', metaKey: true });
        expect(api.saveEpisode).toHaveBeenCalledTimes(1);
        expect(save()).toBeDisabled();

        edit(1, 'b');
        await press({ key: 'σ', code: 'KeyS', ctrlKey: true });
        expect(api.saveEpisode).toHaveBeenCalledTimes(2);

        edit(1, 'c');
        await press({ key: 'o', code: 'KeyS', ctrlKey: true });   // Dvorak: that key is O
        await press({ key: 's' });
        expect(api.saveEpisode).toHaveBeenCalledTimes(2);
    });

    it('shows Save changes as busy while it saves (P3-9)', async () => {
        await open();
        let finish;
        api.saveEpisode.mockReturnValueOnce(new Promise(r => { finish = r; }));
        edit(1, 'a');
        await click(save());
        expect(save()).toBeDisabled();
        expect(save()).toHaveAttribute('aria-busy', 'true');
        await act(async () => { finish({ data: { etag: 'e2' } }); });
        expect(save()).not.toHaveAttribute('aria-busy');
    });
});

describe('Undo shift (P3-9)', () => {
    const shift = async (n, dir) => {
        await click(screen.getAllByLabelText(`Select cue ${n}`)[0]);
        await click(screen.getByRole('button', { name: `Shift ${dir}` }));
    };

    it.each([['up', ['one', 'three', 'four', '']], ['down', ['one', '', 'two', 'three']]])('takes a shift %s back', async (dir, shifted) => {
        await open();
        expect(screen.queryByRole('button', { name: 'Undo shift' })).toBeNull();
        await shift(2, dir);
        expect(texts()).toEqual(shifted);
        await click(screen.getByRole('button', { name: 'Undo shift' }));
        expect(texts()).toEqual(['one', 'two', 'three', 'four']);
        expect(screen.queryByRole('button', { name: 'Undo shift' })).toBeNull();
    });

    it('keeps a line typed after the shift, and goes away once saved', async () => {
        await open();
        await shift(2, 'up');
        edit(1, 'typed later');
        await click(screen.getByRole('button', { name: 'Undo shift' }));
        expect(texts()).toEqual(['typed later', 'two', 'three', 'four']);

        await shift(2, 'up');
        await click(save());
        expect(screen.queryByRole('button', { name: 'Undo shift' })).toBeNull();
    });
});

describe('the glossary dialog', () => {
    const openGlossary = async () => {
        await open();
        await click(screen.getByRole('button', { name: 'Glossary' }));
        return screen.getByRole('dialog', { name: 'Glossary' });
    };
    const rename = (dialog) => fireEvent.change(within(dialog).getByLabelText('Translation of Ghoul'), { target: { value: 'Βρικόλακας' } });

    it('knows its project, universe and hidden terms (P3-6)', async () => {
        const dialog = await openGlossary();
        expect(harvestProps).toHaveBeenCalledWith(expect.objectContaining({ projectName: 'Show', parentProjectName: 'Fate', onTermsAdded: expect.any(Function) }));
        rename(dialog);
        await click(within(dialog).getByRole('button', { name: 'Save glossary' }));
        expect(api.updateGlossary).toHaveBeenCalledWith('Show', expect.objectContaining({ terms: [expect.objectContaining({ translation: 'Βρικόλακας' })] }), false, ['Saber']);
    });

    it('stays open with the edits when saving fails, closes when it works (P3-6)', async () => {
        const dialog = await openGlossary();
        rename(dialog);
        api.updateGlossary.mockRejectedValueOnce(new Error('nope'));
        await click(within(dialog).getByRole('button', { name: 'Save glossary' }));
        expect(within(dialog).getByLabelText('Translation of Ghoul')).toHaveValue('Βρικόλακας');
        expect(within(dialog).getByText('Unsaved changes')).toBeInTheDocument();
        await click(within(dialog).getByRole('button', { name: 'Save glossary' }));
        expect(screen.queryByRole('dialog', { name: 'Glossary' })).toBeNull();
        expect(dialogs.confirm).not.toHaveBeenCalled();
    });

    it('asks before it closes on unsaved terms, and only then (P3-5)', async () => {
        const dialog = await openGlossary();
        expect(within(dialog).queryByText('Unsaved changes')).toBeNull();
        rename(dialog);
        expect(within(dialog).getByText('Unsaved changes')).toBeInTheDocument();
        dialogs.confirm.mockResolvedValueOnce(false);
        await click(within(dialog).getByRole('button', { name: 'Close' }));
        expect(within(dialog).getByLabelText('Translation of Ghoul')).toHaveValue('Βρικόλακας');
        await click(within(dialog).getByRole('button', { name: 'Close' }));
        expect(dialogs.confirm).toHaveBeenCalledTimes(2);
        expect(screen.queryByRole('dialog', { name: 'Glossary' })).toBeNull();

        await click(screen.getByRole('button', { name: 'Glossary' }));
        await click(within(screen.getByRole('dialog', { name: 'Glossary' })).getByRole('button', { name: 'Close' }));
        expect(dialogs.confirm).toHaveBeenCalledTimes(2);   // nothing edited: no question
    });
});

describe('leaving the episode by a link (P3-5)', () => {
    it('asks while there are unsaved edits', async () => {
        await open();
        edit(1, 'changed');
        dialogs.confirm.mockResolvedValueOnce(false);
        await click(screen.getByRole('link', { name: 'Library' }));
        expect(dialogs.confirm).toHaveBeenCalledTimes(1);
        expect(line(1)).toHaveValue('changed');
        await click(screen.getByRole('link', { name: 'Library' }));
        expect(screen.getByText('Library page')).toBeInTheDocument();
    });

    it('does not ask when nothing is unsaved', async () => {
        await open();
        edit(1, 'changed');
        await click(save());
        await click(screen.getByRole('link', { name: 'Library' }));
        await waitFor(() => expect(screen.getByText('Library page')).toBeInTheDocument());
        expect(dialogs.confirm).not.toHaveBeenCalled();
    });
});
