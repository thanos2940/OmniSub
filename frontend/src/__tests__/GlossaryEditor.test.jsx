import { Profiler } from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

const {
    renderedRowUids,
    facetFilterRenders,
    importExportRenders,
    originalRowRef,
    originalFacetFilterRef,
    originalImportExportRef,
    lastAllTypesRef,
    toast,
    saveBlobMock,
} = vi.hoisted(() => ({
    renderedRowUids: [],
    facetFilterRenders: { count: 0 },
    importExportRenders: { count: 0 },
    originalRowRef: { current: null },
    originalFacetFilterRef: { current: null },
    originalImportExportRef: { current: null },
    lastAllTypesRef: { current: null },
    toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
    saveBlobMock: vi.fn(),
}));

vi.mock('../api', () => ({ api: {}, saveBlob: saveBlobMock }));
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../components/TermHarvestModal', () => ({ default: () => null }));
vi.mock('../components/glossary/GlossaryRow', async (importOriginal) => {
    const { memo } = await import('react');
    const mod = await importOriginal();
    const OriginalRow = mod.default;
    originalRowRef.current = OriginalRow;
    const TrackedRow = memo(function TrackedGlossaryRow(props) {
        renderedRowUids.push(props.term._uid);
        lastAllTypesRef.current = props.allTypes;
        return <OriginalRow {...props} />;
    }, OriginalRow.compare);
    return { ...mod, default: TrackedRow, GlossaryRow: TrackedRow };
});
vi.mock('../components/glossary/GlossaryFacetFilter', async (importOriginal) => {
    const { memo } = await import('react');
    const mod = await importOriginal();
    const OriginalFacetFilter = mod.default;
    originalFacetFilterRef.current = OriginalFacetFilter;
    const TrackedFacetFilter = memo(function TrackedGlossaryFacetFilter(props) {
        facetFilterRenders.count += 1;
        return <OriginalFacetFilter {...props} />;
    }, OriginalFacetFilter.compare);
    return { ...mod, default: TrackedFacetFilter, GlossaryFacetFilter: TrackedFacetFilter };
});
vi.mock('../components/glossary/GlossaryImportExport', async (importOriginal) => {
    const { memo } = await import('react');
    const mod = await importOriginal();
    const OriginalImportExport = mod.default;
    originalImportExportRef.current = OriginalImportExport;
    const TrackedImportExport = memo(function TrackedGlossaryImportExport(props) {
        importExportRenders.count += 1;
        return <OriginalImportExport {...props} />;
    }, OriginalImportExport.compare);
    return { ...mod, default: TrackedImportExport, GlossaryImportExport: TrackedImportExport };
});

import GlossaryEditor from '../components/GlossaryEditor';

const term = (over = {}) => ({ term: 'Ghoul', translation: 'Γκουλ', type: 'concept', gender: 'neuter', ...over });

const makeTerms = (count) => Array.from({ length: count }, (_, i) => ({
    term: `Term_${i}`,
    translation: `Trans_${i}`,
    type: i % 2 === 0 ? 'character' : 'location',
    gender: 'neuter',
    description: `Desc_${i}`,
    upstream_modified: i === 5 || i === 10,
    parent_term: (i === 5 || i === 10)
        ? { term: `Term_${i}`, translation: `Upstream_${i}`, type: 'character', gender: 'neuter', description: 'Upstream note' }
        : undefined,
}));

describe('GlossaryEditor', () => {
    beforeEach(() => {
        renderedRowUids.length = 0;
        facetFilterRenders.count = 0;
        importExportRenders.count = 0;
        vi.clearAllMocks();
    });

    it('settles when rendered without suppressedTerms (no render loop)', async () => {
        let renders = 0;
        await act(async () => {
            render(
                <Profiler id="g" onRender={() => { renders += 1; }}>
                    <GlossaryEditor glossary={{ terms: [term()] }} onSave={() => {}} />
                </Profiler>
            );
        });
        await act(async () => { await new Promise(r => setTimeout(r, 50)); });
        expect(renders).toBeLessThan(5);
    });

    it('keeps an edited term when the parent passes a new glossary, and offers a reload', async () => {
        const { rerender } = render(<GlossaryEditor glossary={{ terms: [term()] }} onSave={() => {}} />);
        const input = screen.getByDisplayValue('Γκουλ');
        fireEvent.change(input, { target: { value: 'Βρικόλακας' } });
        expect(screen.getByDisplayValue('Βρικόλακας')).toBeInTheDocument();

        // Same content, new identity (a refetch): nothing happens.
        rerender(<GlossaryEditor glossary={{ terms: [term()] }} onSave={() => {}} />);
        expect(screen.getByDisplayValue('Βρικόλακας')).toBeInTheDocument();
        expect(screen.queryByText('The glossary changed on the server.')).toBeNull();

        // The server copy really changed: the edit stays, a notice appears.
        rerender(<GlossaryEditor glossary={{ terms: [term(), term({ term: 'Titan', translation: 'Τιτάνας' })] }} onSave={() => {}} />);
        expect(screen.getByDisplayValue('Βρικόλακας')).toBeInTheDocument();
        expect(screen.getByText('The glossary changed on the server.')).toBeInTheDocument();

        fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
        expect(screen.getByDisplayValue('Γκουλ')).toBeInTheDocument();
        expect(screen.getByDisplayValue('Τιτάνας')).toBeInTheDocument();
        expect(screen.queryByText('The glossary changed on the server.')).toBeNull();
    });

    it('keeps the edits unsaved when the save fails, and sends the suppressed terms', async () => {
        const onSave = vi.fn(() => Promise.resolve(false));
        const { rerender } = render(<GlossaryEditor glossary={{ terms: [term()] }} onSave={onSave} suppressedTerms={['Elf']} />);
        fireEvent.change(screen.getByDisplayValue('Γκουλ'), { target: { value: 'Βρικόλακας' } });
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Save glossary/ })); });
        expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ terms: [expect.objectContaining({ translation: 'Βρικόλακας' })] }), false, ['Elf']);

        // Still dirty: a refetch with other content does not wipe the edit.
        rerender(<GlossaryEditor glossary={{ terms: [term({ description: 'x' })] }} onSave={onSave} suppressedTerms={['Elf']} />);
        expect(screen.getByDisplayValue('Βρικόλακας')).toBeInTheDocument();
    });

    it('re-renders only the edited GlossaryRow and zero toolbar siblings in a 200-term glossary', () => {
        expect(originalRowRef.current?.$$typeof).toBe(Symbol.for('react.memo'));
        expect(originalFacetFilterRef.current?.$$typeof).toBe(Symbol.for('react.memo'));
        expect(originalImportExportRef.current?.$$typeof).toBe(Symbol.for('react.memo'));

        render(<GlossaryEditor glossary={{ terms: makeTerms(200) }} onSave={() => {}} />);
        expect(renderedRowUids.length).toBeGreaterThan(0);
        expect(renderedRowUids.length).toBeLessThan(40);
        const initialAllTypes = lastAllTypesRef.current;

        renderedRowUids.length = 0;
        facetFilterRenders.count = 0;
        importExportRenders.count = 0;
        const targetInput = screen.getByDisplayValue('Trans_3');
        fireEvent.change(targetInput, { target: { value: 'Trans_3_edited' } });

        expect(renderedRowUids).toHaveLength(1);
        expect(facetFilterRenders.count).toBe(0);
        expect(importExportRenders.count).toBe(0);
        expect(lastAllTypesRef.current).toBe(initialAllTypes);
        expect(screen.getByDisplayValue('Trans_3_edited')).toBeInTheDocument();
    });

    it('re-renders only affected GlossaryRow instances on selection and upstream diff toggles', () => {
        render(<GlossaryEditor glossary={{ terms: makeTerms(200) }} onSave={() => {}} />);
        expect(renderedRowUids.length).toBeGreaterThan(0);
        expect(renderedRowUids.length).toBeLessThan(40);

        // Toggle one row selection checkbox -> only 1 row re-renders
        renderedRowUids.length = 0;
        const rowCheckboxes = screen.getAllByRole('checkbox');
        // Index 0 is the header "Select all shown terms" checkbox; index 1 is row 0's selection checkbox
        fireEvent.click(rowCheckboxes[1]);
        expect(renderedRowUids).toHaveLength(1);

        // Open upstream diff accordion on the first upstream_modified row (Term_5) -> only 1 row re-renders
        renderedRowUids.length = 0;
        const diffButtons = screen.getAllByRole('button', { name: /Upstream Changed/i });
        expect(diffButtons.length).toBeGreaterThanOrEqual(2);
        // Note: first button with "Upstream Changed" may be the facet filter pill; take the row badges with title
        const rowDiffButtons = screen.getAllByTitle('Parent definition changed upstream. Click to compare.');
        expect(rowDiffButtons).toHaveLength(2);

        fireEvent.click(rowDiffButtons[0]);
        expect(renderedRowUids).toHaveLength(1);
        const firstDiffUid = renderedRowUids[0];
        expect(screen.getByText('Upstream_5')).toBeInTheDocument();

        // Switch expandedDiffUid from row 5 to row 10 -> only those 2 rows re-render
        renderedRowUids.length = 0;
        fireEvent.click(rowDiffButtons[1]);
        expect(renderedRowUids).toHaveLength(2);
        expect(renderedRowUids).toContain(firstDiffUid);
        expect(screen.getByText('Upstream_10')).toBeInTheDocument();
    });

    it('ignores debounced onChange prop echoes without triggering serverChanged or calling JSON.stringify', async () => {
        vi.useFakeTimers();
        const stringifySpy = vi.spyOn(JSON, 'stringify');
        try {
            let latestGlossary = { terms: makeTerms(5) };
            const onChange = vi.fn((updatedGlossary) => {
                latestGlossary = updatedGlossary;
            });

            const { rerender } = render(
                <GlossaryEditor glossary={latestGlossary} onChange={onChange} onSave={() => {}} />
            );

            stringifySpy.mockClear();

            fireEvent.change(screen.getByDisplayValue('Trans_2'), { target: { value: 'Trans_2_local' } });
            await act(async () => {
                vi.advanceTimersByTime(350);
            });

            expect(onChange).toHaveBeenCalledTimes(1);

            // 1. Same-reference echo from parent
            rerender(<GlossaryEditor glossary={latestGlossary} onChange={onChange} onSave={() => {}} />);
            expect(screen.queryByText('The glossary changed on the server.')).toBeNull();
            expect(screen.getByDisplayValue('Trans_2_local')).toBeInTheDocument();

            // 2. Cloned-array echo from parent
            const clonedEcho = { ...latestGlossary, terms: latestGlossary.terms.map(t => ({ ...t })) };
            rerender(<GlossaryEditor glossary={clonedEcho} onChange={onChange} onSave={() => {}} />);
            expect(screen.queryByText('The glossary changed on the server.')).toBeNull();
            expect(screen.getByDisplayValue('Trans_2_local')).toBeInTheDocument();

            // 3. Genuine server change still triggers serverChanged without JSON.stringify
            const serverUpdate = {
                ...latestGlossary,
                terms: [...latestGlossary.terms, term({ term: 'ServerTerm', translation: 'ServerTrans' })],
            };
            rerender(<GlossaryEditor glossary={serverUpdate} onChange={onChange} onSave={() => {}} />);
            expect(screen.getByText('The glossary changed on the server.')).toBeInTheDocument();

            expect(stringifySpy).not.toHaveBeenCalled();
        } finally {
            stringifySpy.mockRestore();
            vi.useRealTimers();
        }
    });

    it('keeps _uid-keyed edits, reverts, and removals accurate after inserting or deleting at the top', async () => {
        const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true);
        try {
            const initialTerms = [
                term({ term: 'Alpha', translation: 'Αλφα' }),
                term({
                    term: 'Beta',
                    translation: 'Βητα_local',
                    is_override: true,
                    parent_term: { term: 'Beta', translation: 'Βητα_parent', type: 'character', gender: 'neuter', description: 'parent' },
                }),
                term({ term: 'Gamma', translation: 'Γαμμα' }),
            ];

            render(<GlossaryEditor glossary={{ terms: initialTerms }} onSave={() => {}} />);

            // Insert a new term at the top of the list (shifts all indices by +1)
            fireEvent.click(screen.getByRole('button', { name: /Add Term/i }));

            // Edit Gamma after top insertion
            fireEvent.change(screen.getByDisplayValue('Γαμμα'), { target: { value: 'Γαμμα_edited' } });
            expect(screen.getByDisplayValue('Γαμμα_edited')).toBeInTheDocument();

            // Delete Alpha near the top (shifts indices again)
            await act(async () => {
                fireEvent.click(screen.getByRole('button', { name: 'Delete Alpha' }));
            });
            expect(screen.queryByDisplayValue('Alpha')).toBeNull();
            expect(screen.getByDisplayValue('Γαμμα_edited')).toBeInTheDocument();

            // Revert Beta override to universe standard
            fireEvent.click(screen.getByTitle('Revert override to parent universe definition'));
            expect(screen.getByDisplayValue('Βητα_parent')).toBeInTheDocument();
            expect(screen.getByDisplayValue('Γαμμα_edited')).toBeInTheDocument();

            // Remove Gamma
            await act(async () => {
                fireEvent.click(screen.getByRole('button', { name: 'Delete Gamma' }));
            });
            expect(screen.queryByDisplayValue('Gamma')).toBeNull();
            expect(screen.getByDisplayValue('Beta')).toBeInTheDocument();
        } finally {
            confirmSpy.mockRestore();
        }
    });

    it('bounds mounted GlossaryRow instances and DOM nodes for 500 terms in both embedded and modal layouts', () => {
        const terms500 = makeTerms(500);

        // Embedded layout (GlossaryTab)
        const embedded = render(<GlossaryEditor embedded glossary={{ terms: terms500 }} onSave={() => {}} />);
        const embeddedRows = embedded.container.querySelectorAll('tbody tr[data-row-uid]');
        const embeddedDomNodes = embedded.container.querySelectorAll('*').length;
        expect(embeddedRows.length).toBeGreaterThan(0);
        expect(embeddedRows.length).toBeLessThan(40);
        expect(embeddedDomNodes).toBeLessThan(3000);
        expect(embedded.getByTestId('glossary-table-scroll').className).toContain('max-h-[65vh]');
        embedded.unmount();

        // Non-embedded layout (EditorView modal)
        renderedRowUids.length = 0;
        const modal = render(<GlossaryEditor glossary={{ terms: terms500 }} onSave={() => {}} />);
        const modalRows = modal.container.querySelectorAll('tbody tr[data-row-uid]');
        const modalDomNodes = modal.container.querySelectorAll('*').length;
        expect(modalRows.length).toBeGreaterThan(0);
        expect(modalRows.length).toBeLessThan(40);
        expect(modalDomNodes).toBeLessThan(3000);
        expect(modal.getByTestId('glossary-table-scroll').className).toContain('flex-1');
    });

    it('selects all 500 filtered terms via header checkbox even when only a viewport slice is mounted', () => {
        const { container } = render(<GlossaryEditor glossary={{ terms: makeTerms(500) }} onSave={() => {}} />);
        const selectAll = screen.getByLabelText('Select all shown terms');
        expect(selectAll).not.toBeChecked();

        fireEvent.click(selectAll);
        expect(selectAll).toBeChecked();
        expect(screen.getByText('500 selected')).toBeInTheDocument();

        // Clicking again deselects all 500
        fireEvent.click(selectAll);
        expect(selectAll).not.toBeChecked();
        const rowCheckboxes = container.querySelectorAll('tbody tr[data-row-uid] td:first-child input[type="checkbox"]');
        expect(rowCheckboxes.length).toBeGreaterThan(0);
        rowCheckboxes.forEach(cb => expect(cb.checked).toBe(false));
    });

    it('scrolls through virtualized rows and returns to top when clicking Add Term', () => {
        const { container } = render(<GlossaryEditor glossary={{ terms: makeTerms(500) }} onSave={() => {}} />);
        const scroller = screen.getByTestId('glossary-table-scroll');

        // Initially Term_0 is mounted and Term_200 is not
        expect(screen.getByDisplayValue('Term_0')).toBeInTheDocument();
        expect(screen.queryByDisplayValue('Term_200')).toBeNull();

        // Scroll down near row 200 (200 * 104px = 20800px)
        fireEvent.scroll(scroller, { target: { scrollTop: 20800 } });
        expect(screen.getByDisplayValue('Term_200')).toBeInTheDocument();
        expect(screen.queryByDisplayValue('Term_0')).toBeNull();
        expect(container.querySelectorAll('tbody tr[data-row-uid]').length).toBeLessThan(40);
        expect(container.querySelector('tr[data-virtual-spacer="top"]')).not.toBeNull();
        expect(container.querySelector('tr[data-virtual-spacer="bottom"]')).not.toBeNull();

        // Clicking Add Term prepends a new empty row and scrolls back to top so it is visible
        fireEvent.click(screen.getByRole('button', { name: /Add Term/i }));
        expect(scroller.scrollTop).toBe(0);
        expect(screen.getByDisplayValue('Term_0')).toBeInTheDocument();
        const termInputs = container.querySelectorAll('tbody tr[data-row-uid] input[placeholder="English Term"]');
        expect(termInputs[0].value).toBe('');
    });

    it('keeps an edited row mounted and focused when its text stops matching an active search filter', () => {
        const { container } = render(<GlossaryEditor glossary={{ terms: makeTerms(50) }} onSave={() => {}} />);
        const searchInput = screen.getByLabelText('Search the glossary');
        fireEvent.change(searchInput, { target: { value: 'Term_12' } });

        const termInput = container.querySelector('tbody input[placeholder="English Term"]');
        expect(termInput).not.toBeNull();
        expect(termInput.value).toBe('Term_12');
        termInput.focus();
        expect(document.activeElement).toBe(termInput);

        // Editing Term_12 so it no longer matches "Term_12" keeps the row mounted and focused
        fireEvent.change(termInput, { target: { value: 'Renamed_12' } });
        expect(screen.getByDisplayValue('Renamed_12')).toBeInTheDocument();
        expect(document.activeElement).toBe(termInput);

        // Changing the search query clears the pin and filters normally
        fireEvent.change(searchInput, { target: { value: 'Term_13' } });
        expect(screen.queryByDisplayValue('Renamed_12')).toBeNull();
        expect(container.querySelector('tbody input[placeholder="English Term"]')?.value).toBe('Term_13');
    });

    it('exports the latest edited terms via GlossaryImportExport getter without re-rendering on edits', async () => {
        render(<GlossaryEditor glossary={{ terms: makeTerms(10) }} onSave={() => {}} />);

        importExportRenders.count = 0;
        fireEvent.change(screen.getByDisplayValue('Trans_0'), { target: { value: 'Trans_0_exported' } });
        expect(importExportRenders.count).toBe(0);

        fireEvent.click(screen.getByTitle('Export JSON'));
        expect(saveBlobMock).toHaveBeenCalledTimes(1);
        const [blob] = saveBlobMock.mock.calls[0];
        const text = await new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve(reader.result);
            reader.onerror = () => reject(reader.error);
            reader.readAsText(blob);
        });
        const parsed = JSON.parse(text);
        expect(parsed.terms[0].translation).toBe('Trans_0_exported');
        expect(parsed.terms[0]._uid).toBeUndefined();
    });
});
