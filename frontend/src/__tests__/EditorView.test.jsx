import { useState } from 'react';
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
        downloadEpisode: vi.fn(),
    },
}));

const jobs = { addJob: vi.fn(), activeJobs: {}, isLive: () => false };
vi.mock('../context/JobContext', () => ({ useJobs: () => jobs }));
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
vi.mock('../components/GlossaryEditor', () => ({ default: () => null }));
vi.mock('../components/ReviewLineResolver', () => ({
    default: ({ line, onUpdateLineText }) => (
        <div>
            <span>Review: {line.original}</span>
            <button type="button" onClick={() => onUpdateLineText(line.index, 'fixed')}>Fix</button>
        </div>
    ),
}));

import { api } from '../api';
import EpisodeView from '../components/EpisodeView';
import EditorView from '../components/EditorView';

function makeTrackedRow(base, onReadOriginal) {
    const row = { ...base };
    const originalText = base.original;
    Object.defineProperty(row, 'original', {
        enumerable: true,
        configurable: true,
        get() {
            onReadOriginal();
            return originalText;
        },
    });
    return row;
}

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

describe('EditorView memoization and derivations', () => {
    it('does not re-render untouched SubtitleRow instances on single-line keystroke', () => {
        const readCounts = [0, 0, 0];
        const initialRows = [
            makeTrackedRow({ id: '1', timecode: '00:00:01,000 --> 00:00:03,000', original: 'First line', translated: 'Πρώτη' }, () => { readCounts[0] += 1; }),
            makeTrackedRow({ id: '2', timecode: '00:00:04,000 --> 00:00:06,000', original: 'Second line', translated: 'Δεύτερη' }, () => { readCounts[1] += 1; }),
            makeTrackedRow({ id: '3', timecode: '00:00:07,000 --> 00:00:09,000', original: 'Third line', translated: 'Τρίτη' }, () => { readCounts[2] += 1; }),
        ];

        const onSave = vi.fn();
        const Harness = () => {
            const [rows, setRows] = useState(initialRows);
            return (
                <EditorView
                    data={rows}
                    glossary={{ terms: [] }}
                    project={{ target_language: 'Greek' }}
                    projectName="Show"
                    episodeName="E1"
                    activeLanguage="Greek"
                    onDataUpdate={setRows}
                    onSave={onSave}
                    isLoading={false}
                    dirty={false}
                />
            );
        };

        render(<Harness />);
        expect(readCounts).toEqual([1, 1, 1]);

        const textareas = screen.getAllByRole('textbox');
        // index 0 is the search input; row textareas start at index 1
        fireEvent.change(textareas[2], { target: { value: 'Δεύτερη!' } });

        // Untouched rows 0 and 2 must not re-render; only edited row 1 re-renders
        expect(readCounts[0]).toBe(1);
        expect(readCounts[2]).toBe(1);
        expect(textareas[2]).toHaveValue('Δεύτερη!');
    });

    it('keeps filters, counts, search, and selection checks exact', () => {
        const initialRows = [
            { id: 1, timecode: '00:00:01,000 --> 00:00:02,000', original: 'Alpha', translated: 'Άλφα', is_edited: true },
            { id: 2, timecode: '00:00:03,000 --> 00:00:04,000', original: 'Beta', translated: '' },
            { id: 3, timecode: '00:00:05,000 --> 00:00:06,000', original: 'Gamma', translated: 'Γάμμα', needs_review: true },
            { id: 4, timecode: '00:00:07,000 --> 00:00:08,000', original: 'Karaoke', translated: '', _ass: { translatable: false, kind: 'karaoke' } },
        ];

        const Harness = () => {
            const [rows, setRows] = useState(initialRows);
            return (
                <EditorView
                    data={rows}
                    glossary={{ terms: [] }}
                    project={{ target_language: 'Greek' }}
                    projectName="Show"
                    episodeName="E1"
                    activeLanguage="Greek"
                    onDataUpdate={setRows}
                    onSave={vi.fn()}
                    isLoading={false}
                    dirty={false}
                />
            );
        };

        render(<Harness />);

        // Verify initial counts
        expect(screen.getByRole('button', { name: 'All (4)' })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Untranslated (1)' })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Needs Review (1)' })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Edited (1)' })).toBeInTheDocument();

        // Filter to Untranslated
        fireEvent.click(screen.getByRole('button', { name: 'Untranslated (1)' }));
        expect(screen.getByText('Beta')).toBeInTheDocument();
        expect(screen.queryByText('Alpha')).not.toBeInTheDocument();

        // Filter to Needs Review
        fireEvent.click(screen.getByRole('button', { name: 'Needs Review (1)' }));
        expect(screen.getByText('Review: Gamma')).toBeInTheDocument();

        // Back to All and test search
        fireEvent.click(screen.getByRole('button', { name: 'All (4)' }));
        const searchInput = screen.getByPlaceholderText('Search original or translated text...');
        fireEvent.change(searchInput, { target: { value: 'alpha' } });
        expect(screen.getByText('Alpha')).toBeInTheDocument();
        expect(screen.queryByText('Beta')).not.toBeInTheDocument();

        // Clear search and verify select-all / indeterminate state
        fireEvent.change(searchInput, { target: { value: '' } });
        const selectAll = screen.getByTitle('Select all visible lines');
        expect(selectAll).not.toBeChecked();
        expect(selectAll.indeterminate).toBe(false);

        // Select one row -> indeterminate
        const checkboxes = screen.getAllByRole('checkbox');
        fireEvent.click(checkboxes[1]);
        expect(selectAll).not.toBeChecked();
        expect(selectAll.indeterminate).toBe(true);

        // Click select-all -> all visible selected
        fireEvent.click(selectAll);
        expect(selectAll).toBeChecked();
        expect(selectAll.indeterminate).toBe(false);
        expect(screen.getByText('4 selected')).toBeInTheDocument();

        // Click select-all again -> clears selection
        fireEvent.click(selectAll);
        expect(selectAll).not.toBeChecked();
        expect(selectAll.indeterminate).toBe(false);
    });
});

describe('EpisodeView and EditorView reference preservation and edit isolation', () => {
    beforeEach(() => {
        rowRenderCount = 0;
        api.getEpisode.mockReset();
        api.getProject.mockReset();
        api.saveEpisode.mockReset();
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
});
