import { Profiler } from 'react';
import { render, screen, fireEvent, within, act } from '@testing-library/react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import * as termKinds from '../components/glossary/termKinds';
import GlossaryReviewModal, { buildExistingIndex, findSimilarTerms } from '../components/GlossaryReviewModal';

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

    describe('indexed similarity parity, closed-modal gating, and batched rendering', () => {
        // Unindexed reference implementation matching the original 5 rules
        const refWordCharRe = /^[\p{L}\p{N}]$/u;
        const refStem = (word) => {
            if (!word || word.length <= 3) return word;
            if (word.endsWith('ies')) return word.slice(0, -3) + 'y';
            if (word.endsWith('es')) return word.slice(0, -2);
            if (word.endsWith('s')) return word.slice(0, -1);
            return word;
        };
        const refLevenshtein = (a, b) => {
            const m = a.length;
            const n = b.length;
            const dp = Array.from({ length: m + 1 }, () => new Array(n + 1).fill(0));
            for (let i = 0; i <= m; i++) dp[i][0] = i;
            for (let j = 0; j <= n; j++) dp[0][j] = j;
            for (let i = 1; i <= m; i++) {
                for (let j = 1; j <= n; j++) {
                    const cost = a[i - 1] === b[j - 1] ? 0 : 1;
                    dp[i][j] = Math.min(dp[i - 1][j] + 1, dp[i][j - 1] + 1, dp[i - 1][j - 1] + cost);
                }
            }
            return dp[m][n];
        };
        const refRatio = (a, b) => {
            const aS = refStem(a);
            const bS = refStem(b);
            if (aS === bS) return 1.0;
            const maxLen = Math.max(a.length, b.length);
            if (maxLen === 0) return 1.0;
            return 1 - refLevenshtein(aS, bS) / maxLen;
        };
        const refIsWordBefore = (str, idx) => {
            if (idx <= 0) return false;
            const prev = str.charCodeAt(idx - 1);
            if (prev >= 0xDC00 && prev <= 0xDFFF && idx >= 2) {
                const hi = str.charCodeAt(idx - 2);
                if (hi >= 0xD800 && hi <= 0xDBFF) return refWordCharRe.test(str.slice(idx - 2, idx));
            }
            return refWordCharRe.test(str[idx - 1]);
        };
        const refIsWordAt = (str, idx) => {
            if (idx >= str.length) return false;
            const code = str.charCodeAt(idx);
            if (code >= 0xD800 && code <= 0xDBFF && idx + 1 < str.length) {
                const lo = str.charCodeAt(idx + 1);
                if (lo >= 0xDC00 && lo <= 0xDFFF) return refWordCharRe.test(str.slice(idx, idx + 2));
            }
            return refWordCharRe.test(str[idx]);
        };
        const refWordIncluded = (full, sub) => {
            if (!full || !sub || sub.length > full.length) return false;
            let pos = 0;
            while (pos <= full.length - sub.length) {
                const idx = full.indexOf(sub, pos);
                if (idx === -1) return false;
                if (!refIsWordBefore(full, idx) && !refIsWordAt(full, idx + sub.length)) return true;
                pos = idx + 1;
            }
            return false;
        };
        const refFindSimilar = (candidate, existingList) => {
            const lowerNew = (candidate.term || '').trim().toLowerCase();
            const lowerNewTrans = (candidate.translation || '').trim().toLowerCase();
            if (!lowerNew && !lowerNewTrans) return [];
            const out = [];
            for (const existing of existingList) {
                const lowerEx = (existing.term || '').trim().toLowerCase();
                const lowerExTrans = (existing.translation || '').trim().toLowerCase();
                const match =
                    (lowerNew && lowerEx && lowerNew === lowerEx) ||
                    (lowerNewTrans && lowerExTrans && lowerNewTrans === lowerExTrans) ||
                    (lowerNew && lowerEx && refRatio(lowerNew, lowerEx) >= 0.7) ||
                    (lowerNew && lowerEx && (refWordIncluded(lowerNew, lowerEx) || refWordIncluded(lowerEx, lowerNew))) ||
                    (lowerNewTrans && lowerExTrans && refRatio(lowerNewTrans, lowerExTrans) >= 0.8);
                if (match) out.push(existing);
            }
            return out;
        };

        it('matches unindexed reference scan in exact content and order across ASCII, Greek, CJK, astral, punctuation-only, and boundary cases', () => {
            const longBase = 'a'.repeat(70) + 'bcde';
            const existing = [
                makeTerm({ term: 'Sword', translation: 'Σπαθί' }),
                makeTerm({ term: 'Fire Sword', translation: 'Πύρινο Σπαθί' }),
                makeTerm({ term: 'Dragons', translation: 'Δράκοι' }),
                makeTerm({ term: 'Valkyries', translation: 'Βαλκυρίες' }),
                makeTerm({ term: 'Boxes', translation: 'Κουτιά' }),
                makeTerm({ term: 'abcdefghij', translation: 'abcde' }),
                makeTerm({ term: 'Σπαθί', translation: 'Ίδια Μετάφραση' }),
                makeTerm({ term: '魔法', translation: 'Μαγεία' }),
                makeTerm({ term: '「魔法」', translation: 'Μαγεία2' }),
                makeTerm({ term: '\u{20000}zx', translation: 'T4' }),
                makeTerm({ term: 'zx\u{20000}', translation: 'T5' }),
                makeTerm({ term: '\u{1F600}qy', translation: 'T6' }),
                makeTerm({ term: 'qy\u{1F600}', translation: 'T7' }),
                makeTerm({ term: '!!!', translation: 'Exclaim' }),
                makeTerm({ term: '---', translation: 'Dash' }),
                makeTerm({ term: 'hello !!!', translation: 'Greeting' }),
                makeTerm({ term: 'hello!!!', translation: 'GreetingTight' }),
                makeTerm({ term: 'a --- b', translation: 'Dashed' }),
                makeTerm({ term: '(magic)', translation: 'ParenMagic' }),
                makeTerm({ term: 'fire fire', translation: 'DoubleFire' }),
                makeTerm({ term: longBase, translation: 'LongTerm' }),
                makeTerm({ term: '', translation: 'OnlyTrans' }),
                makeTerm({ term: 'OnlyTerm', translation: '' }),
            ];

            const queries = [
                makeTerm({ term: 'sword', translation: 'Unrelated' }),
                makeTerm({ term: 'Fire', translation: 'Unrelated' }),
                makeTerm({ term: 'Swordfish', translation: 'Unrelated' }),
                makeTerm({ term: 'Dragon', translation: 'Unrelated' }),
                makeTerm({ term: 'Valkyrie', translation: 'Unrelated' }),
                makeTerm({ term: 'Box', translation: 'Unrelated' }),
                makeTerm({ term: 'abcdefgxyz', translation: 'Unrelated' }), // exact 0.7 term boundary
                makeTerm({ term: 'abcdefwxyz', translation: 'Unrelated' }), // 0.6 term (no match)
                makeTerm({ term: 'Unrelated', translation: 'abcdx' }),       // exact 0.8 trans boundary
                makeTerm({ term: 'Unrelated', translation: 'abcxy' }),       // 0.6 trans (no match)
                makeTerm({ term: 'Σπαθί του Ήλιου', translation: 'Unrelated' }),
                makeTerm({ term: 'Σπαθίμακρύτατο', translation: 'Unrelated' }),
                makeTerm({ term: 'Unrelated', translation: 'ίδια μετάφραση' }),
                makeTerm({ term: '「魔法」', translation: 'Unrelated' }),
                makeTerm({ term: '魔法剣士物語集', translation: 'Unrelated' }),
                makeTerm({ term: 'zx', translation: 'Unrelated' }),
                makeTerm({ term: 'qy', translation: 'Unrelated' }),
                makeTerm({ term: '!!!', translation: 'Unrelated' }),
                makeTerm({ term: '---', translation: 'Unrelated' }),
                makeTerm({ term: 'say !!! now', translation: 'Unrelated' }),
                makeTerm({ term: 'say!!!now', translation: 'Unrelated' }),
                makeTerm({ term: 'magic', translation: 'Unrelated' }),
                makeTerm({ term: 'pure (magic) spell', translation: 'Unrelated' }),
                makeTerm({ term: 'fire', translation: 'Unrelated' }),
                makeTerm({ term: 'a'.repeat(70) + 'bcxy', translation: 'Unrelated' }), // > 64 chars buffer resize
                makeTerm({ term: '', translation: 'onlytrans' }),
                makeTerm({ term: '   ', translation: '   ' }),
            ];

            const index = buildExistingIndex(existing);

            for (const q of queries) {
                const expected = refFindSimilar(q, existing);
                const actual = findSimilarTerms(q, index);
                expect(actual).toEqual(expected);
            }
        });

        it('performs zero reads of existingTerms entries when mounted with isOpen={false}', () => {
            const backing = Array.from({ length: 200 }, (_, i) => makeTerm({
                term: `Existing ${i}`,
                translation: `Υπάρχων ${i}`,
            }));
            let readCount = 0;
            const proxiedExisting = new Proxy(backing, {
                get(target, prop, receiver) {
                    if (prop === 'length' || (typeof prop === 'string' && /^\d+$/.test(prop))) {
                        readCount++;
                    }
                    return Reflect.get(target, prop, receiver);
                },
            });

            const { rerender } = render(
                <GlossaryReviewModal
                    isOpen={false}
                    onClose={vi.fn()}
                    onConfirm={vi.fn()}
                    newTerms={[makeTerm({ term: 'Candidate 0' })]}
                    existingTerms={proxiedExisting}
                />
            );

            expect(readCount).toBe(0);

            // Opening the modal should then read existingTerms and display the modal
            rerender(
                <GlossaryReviewModal
                    isOpen
                    onClose={vi.fn()}
                    onConfirm={vi.fn()}
                    newTerms={[makeTerm({ term: 'Candidate 0' })]}
                    existingTerms={proxiedExisting}
                />
            );

            expect(readCount).toBeGreaterThan(0);
            expect(screen.getByDisplayValue('Candidate 0')).toBeInTheDocument();
        });

        it('mounts only the initial batch for 100 candidates, appends on sentinel intersection, and applies Select all, Bulk Edit, and onConfirm to all 100', () => {
            let ioCallback = null;
            class MockIntersectionObserver {
                constructor(cb) {
                    ioCallback = cb;
                }
                observe() {}
                disconnect() {}
                unobserve() {}
            }
            vi.stubGlobal('IntersectionObserver', MockIntersectionObserver);

            const onConfirm = vi.fn();
            const existing = [
                makeTerm({ term: 'UniqueSpecialTerm25', translation: 'Existing Match 25' }),
                makeTerm({ term: 'UniqueSpecialTerm95', translation: 'Existing Match 95' }),
            ];
            const candidates = Array.from({ length: 100 }, (_, i) => makeTerm({
                term: i === 25 ? 'UniqueSpecialTerm25' : i === 95 ? 'UniqueSpecialTerm95' : `Candidate ${i}`,
                translation: `Translation ${i}`,
                type: 'other',
                gender: '',
            }));

            try {
                render(
                    <GlossaryReviewModal
                        isOpen
                        onClose={vi.fn()}
                        onConfirm={onConfirm}
                        newTerms={candidates}
                        existingTerms={existing}
                    />
                );

                // Initial mount renders only the first batch (20 cards) instead of all 100
                const initialInputs = document.body.querySelectorAll('input[placeholder="Term"]');
                expect(initialInputs.length).toBe(20);
                expect(screen.getByTestId('glossary-review-sentinel')).toBeInTheDocument();

                // Exact-name selection defaults were computed synchronously across all 100 candidates
                // (indices 25 and 95 are exact matches -> 98 selected initially)
                expect(screen.getByText('98 selected')).toBeInTheDocument();
                expect(screen.getByText(/100 new terms/i)).toBeInTheDocument();

                // Trigger sentinel intersection to append the next batch (cards 20..39)
                act(() => {
                    ioCallback([{ isIntersecting: true }]);
                });

                const afterFirstScrollInputs = document.body.querySelectorAll('input[placeholder="Term"]');
                expect(afterFirstScrollInputs.length).toBe(40);
                // Newly mounted card 25 should immediately show its similarity warning
                expect(screen.getByDisplayValue('UniqueSpecialTerm25')).toBeInTheDocument();
                expect(screen.getByText('Existing Match 25')).toBeInTheDocument();

                // Select all, Bulk Edit, and Confirm must apply to ALL 100 candidates (including unmounted 40..99)
                fireEvent.click(screen.getByRole('button', { name: 'Select all' }));
                expect(screen.getByText('100 selected')).toBeInTheDocument();

                const bulkBar = screen.getByText(/Bulk Edit:/i).parentElement;
                const [bulkTypeSelect, bulkGenderSelect] = within(bulkBar).getAllByRole('combobox');
                fireEvent.change(bulkTypeSelect, { target: { value: 'location' } });
                fireEvent.change(bulkGenderSelect, { target: { value: 'neuter' } });

                fireEvent.click(screen.getByRole('button', { name: /Add 100 terms/i }));
                expect(onConfirm).toHaveBeenCalledTimes(1);
                const [addedTerms, updatedTerms] = onConfirm.mock.calls[0];
                expect(updatedTerms).toEqual([]);
                expect(addedTerms).toHaveLength(100);
                expect(addedTerms.every((t) => t.type === 'location' && t.gender === 'neuter')).toBe(true);
                expect(addedTerms[99].term).toBe('Candidate 99');
            } finally {
                vi.unstubAllGlobals();
            }
        });

        it('falls back to scroll listener when IntersectionObserver is unavailable', () => {
            vi.stubGlobal('IntersectionObserver', undefined);

            const candidates = Array.from({ length: 50 }, (_, i) => makeTerm({
                term: `Scroll Candidate ${i}`,
                translation: `Scroll Trans ${i}`,
            }));

            try {
                render(
                    <GlossaryReviewModal
                        isOpen
                        onClose={vi.fn()}
                        onConfirm={vi.fn()}
                        newTerms={candidates}
                        existingTerms={[]}
                    />
                );

                expect(document.body.querySelectorAll('input[placeholder="Term"]').length).toBe(20);

                const listContainer = screen.getByTestId('glossary-review-sentinel').parentElement;
                Object.defineProperty(listContainer, 'scrollHeight', { value: 1000, configurable: true });
                Object.defineProperty(listContainer, 'clientHeight', { value: 400, configurable: true });
                Object.defineProperty(listContainer, 'scrollTop', { value: 500, configurable: true });

                fireEvent.scroll(listContainer);

                expect(document.body.querySelectorAll('input[placeholder="Term"]').length).toBe(40);
            } finally {
                vi.unstubAllGlobals();
            }
        });
    });
});
