import { Profiler } from 'react';
import { render, screen, fireEvent, within } from '@testing-library/react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import * as termKinds from '../components/glossary/termKinds';
import GlossaryReviewModal from '../components/GlossaryReviewModal';

const makeTerm = (overrides = {}) => ({
    term: 'Aether',
    translation: 'Αιθέρας',
    type: 'other',
    gender: 'masculine',
    description: 'Ancient energy',
    ...overrides,
});

afterEach(() => {
    vi.restoreAllMocks();
});

describe('GlossaryReviewModal', () => {
    describe('similarity matching parity', () => {
        it('detects exact term matches and leaves them unselected by default', () => {
            const onConfirm = vi.fn();
            const existing = [makeTerm({ term: 'Kuro', translation: 'Κούρο' })];
            const candidates = [
                makeTerm({ term: 'kuro', translation: 'Κούρο2' }),
                makeTerm({ term: 'Shiro', translation: 'Σίρο' }),
            ];

            render(
                <GlossaryReviewModal
                    isOpen
                    onClose={vi.fn()}
                    onConfirm={onConfirm}
                    newTerms={candidates}
                    existingTerms={existing}
                />
            );

            // Only Shiro should be selected initially
            expect(screen.getByText('1 selected')).toBeInTheDocument();
            expect(screen.getByText('Similar existing terms found:')).toBeInTheDocument();
            expect(screen.getByText('Kuro')).toBeInTheDocument();

            fireEvent.click(screen.getByRole('button', { name: /Add 1 term/i }));
            expect(onConfirm).toHaveBeenCalledWith(
                [expect.objectContaining({ term: 'Shiro' })],
                []
            );
        });

        it('matches exact translations, stemmed terms, and exact 0.7 / 0.8 Levenshtein boundaries', () => {
            const existing = [
                makeTerm({ term: 'UnrelatedOne', translation: 'Ίδια Μετάφραση' }),
                makeTerm({ term: 'Dragon', translation: 'Δράκος' }),
                // 10-char term for exact 0.7 boundary (3 edits => 1 - 3/10 = 0.7)
                makeTerm({ term: 'abcdefghij', translation: 'AlphaValue' }),
                // 5-char translation for exact 0.8 boundary (1 edit => 1 - 1/5 = 0.8)
                makeTerm({ term: 'Zebra', translation: 'abcde' }),
            ];
            const candidates = [
                // Rule 2: exact translation match
                makeTerm({ term: 'DifferentTerm', translation: 'ίδια μετάφραση' }),
                // Rule 3: stemmed plural match (Dragons -> Dragon)
                makeTerm({ term: 'Dragons', translation: 'Δράκοι' }),
                // Rule 3: exact 0.7 Levenshtein boundary (matches)
                makeTerm({ term: 'abcdefgxyz', translation: 'BetaValue' }),
                // Rule 3: 0.6 Levenshtein ratio (4 edits / 10 -> does NOT match)
                makeTerm({ term: 'abcdefwxyz', translation: 'GammaValue' }),
                // Rule 5: exact 0.8 translation boundary (matches)
                makeTerm({ term: 'Quasar', translation: 'abcdx' }),
                // Rule 5: 0.6 translation ratio (does NOT match)
                makeTerm({ term: 'Nebula', translation: 'abcxy' }),
            ];

            render(
                <GlossaryReviewModal
                    isOpen
                    onClose={vi.fn()}
                    onConfirm={vi.fn()}
                    newTerms={candidates}
                    existingTerms={existing}
                />
            );

            expect(screen.getByText('UnrelatedOne')).toBeInTheDocument();
            expect(screen.getByText('Dragon')).toBeInTheDocument();
            expect(screen.getByText('abcdefghij')).toBeInTheDocument();
            expect(screen.getByText('Zebra')).toBeInTheDocument();

            // Exactly 4 cards should have similarity warnings (candidates 0, 1, 2, 4)
            expect(screen.getAllByText('Similar existing terms found:')).toHaveLength(4);
        });

        it('preserves Unicode word boundaries for ASCII, Greek, CJK, and astral code points', () => {
            const existing = [
                makeTerm({ term: 'Sword', translation: 'T1' }),
                makeTerm({ term: 'Σπαθί', translation: 'T2' }),
                makeTerm({ term: '魔法', translation: 'T3' }),
                // Astral CJK Extension B character (U+20000, \p{L}) adjacent to 'zx'
                makeTerm({ term: '\u{20000}zx', translation: 'T4' }),
                makeTerm({ term: 'zx\u{20000}', translation: 'T5' }),
                // Astral emoji (U+1F600, non-word) adjacent to 'qy'
                makeTerm({ term: '\u{1F600}qy', translation: 'T6' }),
                makeTerm({ term: 'qy\u{1F600}', translation: 'T7' }),
            ];
            const candidates = [
                // ASCII word boundary match
                makeTerm({ term: 'Fire Sword', translation: 'C1' }),
                // ASCII non-boundary (must NOT match Sword)
                makeTerm({ term: 'Swordfish', translation: 'C2' }),
                // Greek word boundary match
                makeTerm({ term: 'Σπαθί του Ήλιου', translation: 'C3' }),
                // Greek non-boundary (must NOT match Σπαθί; distance 1/6=0.83 would trigger rule 3 if too short, so make longer)
                makeTerm({ term: 'Σπαθίμακρύτατο', translation: 'C4' }),
                // CJK punctuation-delimited match
                makeTerm({ term: '「魔法」', translation: 'C5' }),
                // CJK adjacent ideographs (must NOT match 魔法; length 7 so ratio < 0.7)
                makeTerm({ term: '魔法剣士物語集', translation: 'C6' }),
                // Astral letter adjacent: 'zx' must NOT match '\u{20000}zx' or 'zx\u{20000}'
                makeTerm({ term: 'zx', translation: 'C7' }),
                // Astral emoji adjacent: 'qy' MUST match '\u{1F600}qy' and 'qy\u{1F600}'
                makeTerm({ term: 'qy', translation: 'C8' }),
            ];

            render(
                <GlossaryReviewModal
                    isOpen
                    onClose={vi.fn()}
                    onConfirm={vi.fn()}
                    newTerms={candidates}
                    existingTerms={existing}
                />
            );

            // Matched cards: Fire Sword, Σπαθί του Ήλιου, 「魔法」, qy
            expect(screen.getByText('Sword')).toBeInTheDocument();
            expect(screen.getByText('Σπαθί')).toBeInTheDocument();
            expect(screen.getByText('魔法')).toBeInTheDocument();
            expect(screen.getByText('\u{1F600}qy')).toBeInTheDocument();
            expect(screen.getByText('qy\u{1F600}')).toBeInTheDocument();

            // Astral letter adjacent terms must NOT match 'zx'
            expect(screen.queryByText('\u{20000}zx')).not.toBeInTheDocument();
            expect(screen.queryByText('zx\u{20000}')).not.toBeInTheDocument();
            expect(screen.getAllByText('Similar existing terms found:')).toHaveLength(4);
        });
    });

    describe('editing, merging, warnings, and prop stability', () => {
        it('recomputes similarities on blur and supports merging into an existing term', () => {
            const onConfirm = vi.fn();
            const existing = [
                makeTerm({ term: 'Shadow Blade', translation: 'Σκιώδης Λεπίδα' }),
            ];
            const candidates = [
                makeTerm({ term: 'Sun Spear', translation: 'Ηλιακό Δόρυ' }),
                makeTerm({ term: 'Moon Shield', translation: 'Σεληνιακή Ασπίδα' }),
            ];

            render(
                <GlossaryReviewModal
                    isOpen
                    onClose={vi.fn()}
                    onConfirm={onConfirm}
                    newTerms={candidates}
                    existingTerms={existing}
                />
            );

            expect(screen.queryByText('Similar existing terms found:')).not.toBeInTheDocument();

            // Edit first term to match existing term and blur
            const termInput = screen.getByDisplayValue('Sun Spear');
            fireEvent.change(termInput, { target: { value: 'Shadow' } });
            fireEvent.blur(termInput);

            expect(screen.getByText('Similar existing terms found:')).toBeInTheDocument();
            expect(screen.getByText('Shadow Blade')).toBeInTheDocument();

            // Merge first term into Shadow Blade
            fireEvent.click(screen.getByRole('button', { name: /Merge/i }));
            expect(screen.getByText('Merging into: Shadow Blade')).toBeInTheDocument();

            fireEvent.click(screen.getByRole('button', { name: /Add 2 terms/i }));
            expect(onConfirm).toHaveBeenCalledWith(
                [expect.objectContaining({ term: 'Moon Shield' })],
                [expect.objectContaining({ term: 'Shadow', original_term_name: 'Shadow Blade' })]
            );
        });

        it('expands and collapses when more than 2 similar terms match', () => {
            const existing = [
                makeTerm({ term: 'Fire', translation: 'Φωτιά' }),
                makeTerm({ term: 'Storm', translation: 'Καταιγίδα' }),
                makeTerm({ term: 'Fire Storms', translation: 'Πύρινες Καταιγίδες' }),
            ];
            const candidates = [makeTerm({ term: 'Fire Storm', translation: 'Πύρινη Θύελλα' })];

            render(
                <GlossaryReviewModal
                    isOpen
                    onClose={vi.fn()}
                    onConfirm={vi.fn()}
                    newTerms={candidates}
                    existingTerms={existing}
                />
            );

            expect(screen.getByText('Fire')).toBeInTheDocument();
            expect(screen.getByText('Storm')).toBeInTheDocument();
            expect(screen.queryByText('Fire Storms')).not.toBeInTheDocument();

            fireEvent.click(screen.getByRole('button', { name: /\+1 more/i }));
            expect(screen.getByText('Fire Storms')).toBeInTheDocument();

            fireEvent.click(screen.getByRole('button', { name: /Show less/i }));
            expect(screen.queryByText('Fire Storms')).not.toBeInTheDocument();
        });

        it('preserves editableTerms when parent re-renders with a new empty existingTerms array or omits it', () => {
            const candidates = [makeTerm({ term: 'Starlight', translation: 'Αστρόφως' })];

            const { rerender } = render(
                <GlossaryReviewModal
                    isOpen
                    onClose={vi.fn()}
                    onConfirm={vi.fn()}
                    newTerms={candidates}
                />
            );

            const input = screen.getByDisplayValue('Starlight');
            fireEvent.change(input, { target: { value: 'Starlight Edited' } });
            expect(screen.getByDisplayValue('Starlight Edited')).toBeInTheDocument();

            // Simulate GlossaryTab re-rendering with a fresh `[]` fallback for existingTerms
            rerender(
                <GlossaryReviewModal
                    isOpen
                    onClose={vi.fn()}
                    onConfirm={vi.fn()}
                    newTerms={candidates}
                    existingTerms={[]}
                />
            );
            expect(screen.getByDisplayValue('Starlight Edited')).toBeInTheDocument();
        });

        it('supports bulk editing type and gender for selected terms only', () => {
            const onConfirm = vi.fn();
            const candidates = [
                makeTerm({ term: 'Alpha', type: 'other', gender: '' }),
                makeTerm({ term: 'Beta', type: 'other', gender: '' }),
            ];

            render(
                <GlossaryReviewModal
                    isOpen
                    onClose={vi.fn()}
                    onConfirm={onConfirm}
                    newTerms={candidates}
                    existingTerms={[]}
                />
            );

            // Deselect Beta by clicking its card
            fireEvent.click(screen.getByDisplayValue('Beta').closest('.cursor-pointer'));
            expect(screen.getByText('1 selected')).toBeInTheDocument();

            const bulkBar = screen.getByText(/Bulk Edit:/i).parentElement;
            const [bulkTypeSelect, bulkGenderSelect] = within(bulkBar).getAllByRole('combobox');
            fireEvent.change(bulkTypeSelect, { target: { value: 'character' } });
            fireEvent.change(bulkGenderSelect, { target: { value: 'feminine' } });

            fireEvent.click(screen.getByRole('button', { name: /Add 1 term/i }));
            expect(onConfirm).toHaveBeenCalledWith(
                [expect.objectContaining({ term: 'Alpha', type: 'character', gender: 'feminine' })],
                []
            );
        });
    });

    describe('React Profiler and memoization performance', () => {
        it('opens 50x400 dataset without blocking and re-renders only 1 card per keystroke', () => {
            const existingTerms = Array.from({ length: 400 }, (_, i) => makeTerm({
                term: `Existing Glossary Entry ${i}`,
                translation: `Υπάρχων Όρος ${i}`,
            }));
            const newTerms = Array.from({ length: 50 }, (_, i) => makeTerm({
                term: `Candidate Entry ${i}`,
                translation: `Υποψήφιος Όρος ${i}`,
            }));

            const normalizeGenderSpy = vi.spyOn(termKinds, 'normalizeGender');
            const openDurations = [];
            const keystrokeDurations = [];
            let phase = 'open';

            const onRender = (_id, _phase, actualDuration) => {
                if (phase === 'open') {
                    openDurations.push(actualDuration);
                } else if (phase === 'keystroke') {
                    keystrokeDurations.push(actualDuration);
                }
            };

            const openStart = performance.now();
            render(
                <Profiler id="GlossaryReviewModal" onRender={onRender}>
                    <GlossaryReviewModal
                        isOpen
                        onClose={vi.fn()}
                        onConfirm={vi.fn()}
                        newTerms={newTerms}
                        existingTerms={existingTerms}
                    />
                </Profiler>
            );
            const openElapsedMs = performance.now() - openStart;

            // Pre-indexed matching + 1D Levenshtein should open 50x400 far below the ~828ms baseline
            expect(openElapsedMs).toBeLessThan(500);
            expect(openDurations.length).toBeGreaterThan(0);

            // Reset spy after initial open + similarities commit
            normalizeGenderSpy.mockClear();
            phase = 'keystroke';

            const firstInput = screen.getByDisplayValue('Candidate Entry 0');
            fireEvent.change(firstInput, { target: { value: 'Candidate Entry 0!' } });

            // Only the 1 edited GlossaryReviewTermCard should re-render (not all 50 cards)
            expect(normalizeGenderSpy).toHaveBeenCalledTimes(1);
            expect(keystrokeDurations.length).toBeGreaterThan(0);
        });
    });
});
