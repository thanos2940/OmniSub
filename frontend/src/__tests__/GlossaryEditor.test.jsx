import { Profiler } from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

const { renderedRowUids, originalRowRef, lastAllTypesRef, toast } = vi.hoisted(() => ({
    renderedRowUids: [],
    originalRowRef: { current: null },
    lastAllTypesRef: { current: null },
    toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));

vi.mock('../api', () => ({ api: {} }));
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

    it('re-renders only the edited GlossaryRow in a 200-term glossary', () => {
        expect(originalRowRef.current?.$$typeof).toBe(Symbol.for('react.memo'));

        render(<GlossaryEditor glossary={{ terms: makeTerms(200) }} onSave={() => {}} />);
        expect(renderedRowUids).toHaveLength(200);
        const initialAllTypes = lastAllTypesRef.current;

        renderedRowUids.length = 0;
        const targetInput = screen.getByDisplayValue('Trans_100');
        fireEvent.change(targetInput, { target: { value: 'Trans_100_edited' } });

        expect(renderedRowUids).toHaveLength(1);
        expect(lastAllTypesRef.current).toBe(initialAllTypes);
        expect(screen.getByDisplayValue('Trans_100_edited')).toBeInTheDocument();
    });

    it('re-renders only affected GlossaryRow instances on selection and upstream diff toggles', () => {
        render(<GlossaryEditor glossary={{ terms: makeTerms(200) }} onSave={() => {}} />);
        expect(renderedRowUids).toHaveLength(200);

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
});
