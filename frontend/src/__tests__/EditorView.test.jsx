import { useState } from 'react';
import { render, screen, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';

vi.mock('../api', () => ({
    api: {
        downloadEpisode: vi.fn(),
    },
}));
const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
const confirm = vi.fn(() => Promise.resolve(true));
vi.mock('../context/DialogContext', () => ({ useDialogs: () => ({ confirm }) }));
vi.mock('../components/GlossaryEditor', () => ({ default: () => null }));
vi.mock('../components/ReviewLineResolver', () => ({
    default: ({ line, onUpdateLineText }) => (
        <div>
            <span>Review: {line.original}</span>
            <button type="button" onClick={() => onUpdateLineText(line.index, 'fixed')}>Fix</button>
        </div>
    ),
}));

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
