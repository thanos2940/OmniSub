import { render, fireEvent, waitFor, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

let cardRenderCount = 0;

vi.mock('lucide-react', async () => {
    const actual = await vi.importActual('lucide-react');
    const OrigPlus = actual.Plus;
    return {
        ...actual,
        Plus: (props) => {
            if (props.className === 'w-4 h-4') {
                cardRenderCount += 1;
            }
            return <OrigPlus {...props} />;
        },
    };
});

vi.mock('../api', () => ({
    api: {
        harvestEpisodeTerms: vi.fn(),
        harvestProjectTerms: vi.fn(),
        mergeGlossaryTerms: vi.fn(),
        promoteTermsBatch: vi.fn(),
    },
}));

const toast = {
    success: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    warning: vi.fn(),
};
vi.mock('../context/ToastContext', () => ({
    useToast: () => toast,
}));

import { api } from '../api';
import TermHarvestModal from '../components/TermHarvestModal';

const makeTerms = (count) =>
    Array.from({ length: count }, (_, i) => ({
        term: `Term ${String(i).padStart(3, '0')}`,
        translation: `Translation ${String(i).padStart(3, '0')}`,
        type: i % 2 === 0 ? 'character' : 'location',
        gender: i % 3 === 0 ? 'masculine' : 'n/a',
        description: i % 2 === 0 ? `Description for term ${i}` : '',
        context_snippet: i % 4 === 0 ? `Context line mentioning Term ${i}` : '',
    }));

const getDialog = () => document.querySelector('dialog[open]');

describe('TermHarvestModal memoization, selection, and virtualization', () => {
    const OriginalResizeObserver = global.ResizeObserver;

    beforeEach(() => {
        cardRenderCount = 0;
        api.harvestEpisodeTerms.mockReset();
        api.harvestProjectTerms.mockReset();
        api.mergeGlossaryTerms.mockReset();
        api.promoteTermsBatch.mockReset();
        toast.success.mockReset();
        toast.error.mockReset();
        toast.info.mockReset();
        toast.warning.mockReset();

        api.mergeGlossaryTerms.mockResolvedValue({
            data: { added: 1, conflicts: [], skipped: 0 },
        });
        api.promoteTermsBatch.mockResolvedValue({ data: {} });
    });

    afterEach(() => {
        global.ResizeObserver = OriginalResizeObserver;
    });

    it('keeps mounted cards and DOM node count bounded at 500 terms and virtualizes while scrolling', async () => {
        const terms = makeTerms(500);
        api.harvestProjectTerms.mockResolvedValue({ data: { terms } });

        render(
            <TermHarvestModal
                isOpen
                onClose={vi.fn()}
                projectName="BigShow"
            />
        );

        await waitFor(() => {
            expect(getDialog()?.querySelector('[data-term-index="0"]')).not.toBeNull();
        });

        const dialog = getDialog();
        const scrollEl = dialog.querySelector('[data-term-index]').parentElement.parentElement;

        // Zero clientHeight fallback renders bounded initial slice (40 cards), not all 500.
        const initialCards = dialog.querySelectorAll('[data-term-index]');
        expect(initialCards.length).toBe(40);
        expect(dialog.querySelectorAll('*').length).toBeLessThan(2000);

        const initialBottomSpacer = dialog.querySelector('[data-virtual-spacer="bottom"]');
        expect(initialBottomSpacer).not.toBeNull();
        expect(parseFloat(initialBottomSpacer.style.height)).toBeGreaterThan(40000);

        // Simulate a real bounded modal viewport height and scroll across top, middle, and bottom.
        Object.defineProperty(scrollEl, 'clientHeight', { configurable: true, value: 600 });

        for (const top of [0, 20000, 40000, 55400]) {
            scrollEl.scrollTop = top;
            fireEvent.scroll(scrollEl);

            const mountedCards = dialog.querySelectorAll('[data-term-index]');
            expect(mountedCards.length).toBeGreaterThan(0);
            expect(mountedCards.length).toBeLessThanOrEqual(30);
            expect(dialog.querySelectorAll('*').length).toBeLessThan(1500);
        }

        // Near bottom: early cards are unmounted, last card is mounted, top spacer preserves scroll height.
        expect(dialog.querySelector('[data-term-index="0"]')).toBeNull();
        expect(dialog.querySelector('[data-term-index="499"]')).not.toBeNull();
        const topSpacer = dialog.querySelector('[data-virtual-spacer="top"]');
        expect(topSpacer).not.toBeNull();
        expect(parseFloat(topSpacer.style.height)).toBeGreaterThan(40000);

        // Scrolling back to top restores card 0 and unmounts card 499.
        scrollEl.scrollTop = 0;
        fireEvent.scroll(scrollEl);
        expect(dialog.querySelector('[data-term-index="0"]')).not.toBeNull();
        expect(dialog.querySelector('[data-term-index="499"]')).toBeNull();
    });

    it('re-renders only the toggled card on checkbox toggle', async () => {
        const terms = makeTerms(500);
        api.harvestProjectTerms.mockResolvedValue({ data: { terms } });

        render(
            <TermHarvestModal
                isOpen
                onClose={vi.fn()}
                projectName="BigShow"
            />
        );

        await waitFor(() => {
            expect(getDialog()?.querySelector('[data-term-index="0"]')).not.toBeNull();
        });

        const dialog = getDialog();
        const card3Checkbox = dialog.querySelector('[data-term-index="3"] input[type="checkbox"]');
        expect(card3Checkbox.checked).toBe(true);

        cardRenderCount = 0;
        fireEvent.click(card3Checkbox);
        expect(card3Checkbox.checked).toBe(false);
        expect(cardRenderCount).toBe(1);

        cardRenderCount = 0;
        fireEvent.click(card3Checkbox);
        expect(card3Checkbox.checked).toBe(true);
        expect(cardRenderCount).toBe(1);
    });

    it('tracks original term indices accurately when selecting and submitting under an active filter', async () => {
        const terms = makeTerms(100);
        api.harvestProjectTerms.mockResolvedValue({ data: { terms } });
        const onClose = vi.fn();

        render(
            <TermHarvestModal
                isOpen
                onClose={onClose}
                projectName="BigShow"
            />
        );

        await waitFor(() => {
            expect(getDialog()?.querySelector('[data-term-index="0"]')).not.toBeNull();
        });

        const dialog = getDialog();
        const selectAllCheckbox = dialog.querySelector('label input[type="checkbox"]');
        const filterInput = dialog.querySelector('input[aria-label="Filter terms"]');

        // Deselect all first.
        fireEvent.click(selectAllCheckbox);
        expect(selectAllCheckbox.checked).toBe(false);

        // Filter to original index 75.
        fireEvent.change(filterInput, { target: { value: 'Term 075' } });
        await waitFor(() => {
            expect(dialog.querySelectorAll('[data-term-index]').length).toBe(1);
            expect(dialog.querySelector('[data-term-index="75"]')).not.toBeNull();
        });

        // Select the single filtered term and submit.
        const filteredCheckbox = dialog.querySelector('[data-term-index="75"] input[type="checkbox"]');
        expect(filteredCheckbox.checked).toBe(false);
        fireEvent.click(filteredCheckbox);
        expect(filteredCheckbox.checked).toBe(true);
        expect(selectAllCheckbox.checked).toBe(true);

        const addBtn = Array.from(dialog.querySelectorAll('button')).find((b) =>
            b.textContent.includes('Add 1 to the glossary')
        );
        expect(addBtn).toBeTruthy();
        fireEvent.click(addBtn);

        await waitFor(() => {
            expect(api.mergeGlossaryTerms).toHaveBeenCalledWith('BigShow', [terms[75]]);
            expect(onClose).toHaveBeenCalled();
        });
    });

    it('handles select-all toggling accurately on both full and filtered sets', async () => {
        const terms = makeTerms(500);
        api.harvestProjectTerms.mockResolvedValue({ data: { terms } });

        render(
            <TermHarvestModal
                isOpen
                onClose={vi.fn()}
                projectName="BigShow"
            />
        );

        await waitFor(() => {
            expect(getDialog()?.querySelector('[data-term-index="0"]')).not.toBeNull();
        });

        const dialog = getDialog();
        const selectAllCheckbox = dialog.querySelector('label input[type="checkbox"]');
        const filterInput = dialog.querySelector('input[aria-label="Filter terms"]');

        expect(selectAllCheckbox.checked).toBe(true);

        // Toggle off all 500
        fireEvent.click(selectAllCheckbox);
        expect(selectAllCheckbox.checked).toBe(false);
        expect(dialog.textContent).toContain('Add 0 to the glossary');

        // Filter to terms matching "Term 49" (490..499 => 10 terms)
        fireEvent.change(filterInput, { target: { value: 'Term 49' } });
        await waitFor(() => {
            expect(dialog.textContent).toContain('Select all (10)');
        });
        expect(selectAllCheckbox.checked).toBe(false);

        // Select all filtered (10)
        fireEvent.click(selectAllCheckbox);
        expect(selectAllCheckbox.checked).toBe(true);
        expect(dialog.textContent).toContain('Add 10 to the glossary');

        // Uncheck one of the 10 filtered terms => select-all becomes unchecked
        const card490Checkbox = dialog.querySelector('[data-term-index="490"] input[type="checkbox"]');
        fireEvent.click(card490Checkbox);
        expect(selectAllCheckbox.checked).toBe(false);
        expect(dialog.textContent).toContain('Add 9 to the glossary');

        // Clicking select-all re-selects all 10 filtered terms
        fireEvent.click(selectAllCheckbox);
        expect(selectAllCheckbox.checked).toBe(true);
        expect(dialog.textContent).toContain('Add 10 to the glossary');
    });

    it('remaps selectedIndices when dismissing or adding single terms so neighbors are not mis-selected', async () => {
        const terms = [
            { term: 'Alpha', translation: 'Άλφα', type: 'character' },
            { term: 'Beta', translation: 'Βήτα', type: 'location' },
            { term: 'Gamma', translation: 'Γάμμα', type: 'object' },
            { term: 'Delta', translation: 'Δέλτα', type: 'technique' },
        ];
        api.harvestProjectTerms.mockResolvedValue({ data: { terms } });
        const onClose = vi.fn();

        render(
            <TermHarvestModal
                isOpen
                onClose={onClose}
                projectName="Show"
            />
        );

        await waitFor(() => {
            expect(getDialog()?.querySelector('[data-term-index="3"]')).not.toBeNull();
        });

        const dialog = getDialog();

        // Uncheck Beta (index 1) => selected: Alpha(0), Gamma(2), Delta(3)
        fireEvent.click(dialog.querySelector('[data-term-index="1"] input[type="checkbox"]'));
        expect(dialog.textContent).toContain('Add 3 to the glossary');

        // Dismiss Alpha (index 0) => remaining: Beta(0), Gamma(1), Delta(2); selected must be Gamma(1), Delta(2)
        fireEvent.click(dialog.querySelector('button[aria-label="Leave Alpha out"]'));
        expect(dialog.textContent).toContain('Add 2 to the glossary');
        expect(dialog.querySelector('[data-term-index="0"] input[type="checkbox"]').checked).toBe(false);
        expect(dialog.querySelector('[data-term-index="1"] input[type="checkbox"]').checked).toBe(true);
        expect(dialog.querySelector('[data-term-index="2"] input[type="checkbox"]').checked).toBe(true);

        // Add single Gamma => remaining: Beta(0), Delta(1); selected must be Delta(1) only
        fireEvent.click(dialog.querySelector('button[aria-label="Add Gamma to the glossary"]'));
        await waitFor(() => {
            expect(dialog.querySelectorAll('[data-term-index]').length).toBe(2);
        });
        expect(dialog.textContent).toContain('Add 1 to the glossary');
        expect(dialog.querySelector('[data-term-index="0"] input[type="checkbox"]').checked).toBe(false);
        expect(dialog.querySelector('[data-term-index="1"] input[type="checkbox"]').checked).toBe(true);

        api.mergeGlossaryTerms.mockClear();
        const addSelectedBtn = Array.from(dialog.querySelectorAll('button')).find((b) =>
            b.textContent.includes('Add 1 to the glossary')
        );
        fireEvent.click(addSelectedBtn);

        await waitFor(() => {
            expect(api.mergeGlossaryTerms).toHaveBeenCalledWith('Show', [terms[3]]);
            expect(onClose).toHaveBeenCalled();
        });
    });

    it('keeps each term its own choice when the list is filtered and terms leave it (P3-7)', async () => {
        const terms = [
            { term: 'Alpha', translation: 'A1', type: 'character' },
            { term: 'Beta', translation: 'B', type: 'character' },
            { term: 'alpha ', translation: 'A2', type: 'location' },   // same name, another sense
            { term: 'Gamma', translation: 'C', type: 'object' },
        ];
        api.harvestProjectTerms.mockResolvedValue({ data: { terms } });
        render(<TermHarvestModal isOpen onClose={vi.fn()} projectName="Show" />);
        await waitFor(() => expect(getDialog()?.querySelector('[data-term-index="3"]')).not.toBeNull());
        const dialog = getDialog();
        const box = (i) => dialog.querySelector(`[data-term-index="${i}"] input[type="checkbox"]`);
        const filter = (value) => fireEvent.change(dialog.querySelector('input[aria-label="Filter terms"]'), { target: { value } });

        fireEvent.click(box(1));   // Beta off
        filter('alpha');
        await waitFor(() => expect(dialog.querySelectorAll('[data-term-index]').length).toBe(2));
        fireEvent.click(dialog.querySelector('button[aria-label="Leave Alpha out"]'));   // not its namesake
        await waitFor(() => expect(dialog.querySelectorAll('[data-term-index]').length).toBe(1));
        // Select all (off) touches only what the filter shows: Gamma, hidden, stays selected.
        fireEvent.click(dialog.querySelector('label input[type="checkbox"]'));
        expect(dialog.textContent).toContain('Add 1 to the glossary');

        filter('');
        await waitFor(() => expect(dialog.querySelectorAll('[data-term-index]').length).toBe(3));
        expect([box(0).checked, box(1).checked, box(2).checked]).toEqual([false, false, true]);
        fireEvent.click([...dialog.querySelectorAll('button')].find(b => b.textContent.includes('Add 1 to the glossary')));
        await waitFor(() => expect(api.mergeGlossaryTerms).toHaveBeenCalledWith('Show', [terms[3]]));
    });

    it('updates spacer heights on ResizeObserver measurements and resets scroll when filter changes', async () => {
        const observers = [];
        class MockResizeObserver {
            constructor(cb) {
                this.cb = cb;
                this.elements = new Set();
                observers.push(this);
            }
            observe(el) { this.elements.add(el); }
            unobserve(el) { this.elements.delete(el); }
            disconnect() { this.elements.clear(); }
        }
        global.ResizeObserver = MockResizeObserver;

        const terms = makeTerms(200);
        api.harvestProjectTerms.mockResolvedValue({ data: { terms } });

        const { rerender } = render(
            <TermHarvestModal
                isOpen={false}
                onClose={vi.fn()}
                projectName="Show"
            />
        );
        expect(getDialog()).toBeNull();

        rerender(
            <TermHarvestModal
                isOpen
                onClose={vi.fn()}
                projectName="Show"
            />
        );

        await waitFor(() => {
            expect(getDialog()?.querySelector('[data-term-index="0"]')).not.toBeNull();
        });

        const dialog = getDialog();
        const scrollEl = dialog.querySelector('[data-term-index]').parentElement.parentElement;
        Object.defineProperty(scrollEl, 'clientHeight', { configurable: true, value: 500 });

        // Trigger ResizeObserver for card 0 while mounted, reporting a taller height (250px vs 112px estimate)
        const card0 = dialog.querySelector('[data-term-index="0"]');
        const rowObserver = observers.find((obs) => obs.elements.has(card0));
        expect(rowObserver).toBeTruthy();

        const bottomBefore = parseFloat(dialog.querySelector('[data-virtual-spacer="bottom"]').style.height);

        act(() => {
            rowObserver.cb([{ target: card0, borderBoxSize: [{ blockSize: 250 }] }]);
        });

        // Scroll down past card 0 and verify top spacer reflects the measured 250px height (+138px over 112px estimate)
        scrollEl.scrollTop = 5000;
        fireEvent.scroll(scrollEl);
        const topSpacerAfter = parseFloat(dialog.querySelector('[data-virtual-spacer="top"]').style.height);
        // Without measurement, every row is 112px so topSpacer would be an exact multiple of 112.
        expect(topSpacerAfter % 112).toBe(250 % 112);
        expect(bottomBefore).toBeGreaterThan(0);

        // Changing the filter query resets scroll back to top.
        const filterInput = dialog.querySelector('input[aria-label="Filter terms"]');
        fireEvent.change(filterInput, { target: { value: 'Term 0' } });
        await waitFor(() => {
            expect(scrollEl.scrollTop).toBe(0);
        });
    });
});
