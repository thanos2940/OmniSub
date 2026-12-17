import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
const dialogs = { confirm: vi.fn(() => Promise.resolve(true)), prompt: vi.fn(() => Promise.resolve(null)) };

vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../context/DialogContext', () => ({ useDialogs: () => dialogs }));
vi.mock('../api', () => ({
    api: {
        getReviewQueue: vi.fn(),
        getGlobalReviewQueue: vi.fn(),
        getFeedbackSuggestions: vi.fn(() => Promise.resolve({ data: { suggestions: [] } })),
        resolveReviewItem: vi.fn(() => Promise.resolve({ data: {} })),
        resolveAllReviewItems: vi.fn(() => Promise.resolve({ data: {} })),
        blacklistAndRetry: vi.fn(() => Promise.resolve({ data: {} })),
        measureConformance: vi.fn(() => Promise.resolve({ data: null })),
        saveReviewLine: vi.fn(() => Promise.resolve({ data: {} })),
        acceptFeedbackSuggestion: vi.fn(() => Promise.resolve({ data: {} })),
    },
}));

import { api } from '../api';
import ReviewQueuePanel, { ReviewQueueRow, getRowKey } from '../components/ReviewQueuePanel';
import ReviewLineResolver from '../components/ReviewLineResolver';

const makeItem = (idx, overrides = {}) => ({
    project_name: 'ShowA',
    episode: 'S01E01',
    index: idx,
    timecode: `00:00:${String(idx % 60).padStart(2, '0')},000 --> 00:00:${String((idx % 60) + 2).padStart(2, '0')},000`,
    original: `Original line ${idx}`,
    translated: `Translated line ${idx}`,
    review_issues: 'CPS too high',
    ...overrides,
});

const makeConformance = (cps, isConformant = true) => ({
    is_conformant: isConformant,
    metrics: { cps, max_line_len: 20, line_count: 1 },
    limits: { max_cps: 20, max_chars_per_line: 42, max_lines: 2 },
    issues: isConformant ? [] : ['CPS too high'],
});

describe('ReviewQueueRow memoization', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        Element.prototype.scrollIntoView = vi.fn();
    });

    afterEach(() => {
        vi.restoreAllMocks();
    });

    it('skips re-rendering when props are unchanged and re-renders only when its own props change', () => {
        expect(ReviewQueueRow.$$typeof).toBe(Symbol.for('react.memo'));
        const renderSpy = vi.spyOn(ReviewQueueRow, 'type');

        const item = makeItem(0);
        const rowKey = getRowKey(item, 'ShowA');
        const handlers = {
            onSelect: vi.fn(),
            onResolve: vi.fn(),
            onResolved: vi.fn(),
            onUpdateLineText: vi.fn(),
            onSkip: vi.fn(),
        };

        const { rerender } = render(
            <ReviewQueueRow
                item={item}
                rowKey={rowKey}
                isActive={false}
                isResolving={false}
                resolvedProject="ShowA"
                showProjectBadge={false}
                {...handlers}
            />
        );
        expect(renderSpy).toHaveBeenCalledTimes(1);

        // Re-render parent with identical props -> React.memo bails out
        rerender(
            <ReviewQueueRow
                item={item}
                rowKey={rowKey}
                isActive={false}
                isResolving={false}
                resolvedProject="ShowA"
                showProjectBadge={false}
                {...handlers}
            />
        );
        expect(renderSpy).toHaveBeenCalledTimes(1);

        // Changing isActive triggers a re-render
        rerender(
            <ReviewQueueRow
                item={item}
                rowKey={rowKey}
                isActive={true}
                isResolving={false}
                resolvedProject="ShowA"
                showProjectBadge={false}
                {...handlers}
            />
        );
        expect(renderSpy).toHaveBeenCalledTimes(2);
    });

    it('only re-renders affected rows on navigation and editing inside ReviewQueuePanel', async () => {
        const items = Array.from({ length: 10 }, (_, i) => makeItem(i));
        api.getReviewQueue.mockResolvedValue({ data: { items } });

        const renderSpy = vi.spyOn(ReviewQueueRow, 'type');

        render(
            <MemoryRouter>
                <ReviewQueuePanel projectName="ShowA" />
            </MemoryRouter>
        );

        await waitFor(() => {
            expect(document.getElementById(`queue-item-${getRowKey(items[9], 'ShowA')}`)).toBeInTheDocument();
        });

        // Initial render renders all 10 rows once
        expect(renderSpy).toHaveBeenCalledTimes(10);
        renderSpy.mockClear();

        // Pressing 'j' moves activeKey from item 0 -> item 1: only row 0 and row 1 re-render
        fireEvent.keyDown(window, { key: 'j' });
        expect(renderSpy).toHaveBeenCalledTimes(2);
        renderSpy.mockClear();

        // Editing the active row's textarea only re-renders that 1 row
        const row1 = document.getElementById(`queue-item-${getRowKey(items[1], 'ShowA')}`);
        const textarea = row1.querySelector('textarea');
        fireEvent.change(textarea, { target: { value: 'Edited line 1' } });
        expect(renderSpy).toHaveBeenCalledTimes(1);
    });

    it('re-renders only the newly active row when resolving or blacklisting item 0', async () => {
        const items = Array.from({ length: 5 }, (_, i) => makeItem(i));
        api.getReviewQueue.mockResolvedValue({ data: { items } });

        const renderSpy = vi.spyOn(ReviewQueueRow, 'type');

        render(
            <MemoryRouter>
                <ReviewQueuePanel projectName="ShowA" />
            </MemoryRouter>
        );

        const keys = items.map(item => getRowKey(item, 'ShowA'));
        await waitFor(() => {
            expect(document.getElementById(`queue-item-${keys[4]}`)).toBeInTheDocument();
        });
        expect(renderSpy).toHaveBeenCalledTimes(5);
        renderSpy.mockClear();

        // Resolve active item 0 via Ctrl+Enter
        fireEvent.keyDown(window, { key: 'Enter', ctrlKey: true });
        await waitFor(() => {
            expect(document.getElementById(`queue-item-${keys[0]}`)).not.toBeInTheDocument();
        });
        expect(document.getElementById(`queue-item-${keys[1]}`).querySelector('textarea')).toBeInTheDocument();

        const survivingAfterResolve = renderSpy.mock.calls
            .map(([props]) => props.rowKey)
            .filter(rk => rk !== keys[0]);
        expect(survivingAfterResolve).toEqual([keys[1]]);

        renderSpy.mockClear();

        // Blacklist now-active item 1 via 'b'
        fireEvent.keyDown(window, { key: 'b' });
        await waitFor(() => {
            expect(document.getElementById(`queue-item-${keys[1]}`)).not.toBeInTheDocument();
        });
        expect(document.getElementById(`queue-item-${keys[2]}`).querySelector('textarea')).toBeInTheDocument();

        const survivingAfterBlacklist = renderSpy.mock.calls
            .map(([props]) => props.rowKey)
            .filter(rk => rk !== keys[1]);
        expect(survivingAfterBlacklist).toEqual([keys[2]]);
    });

    it('triggers zero re-renders on surviving rows when resolving an inactive row', async () => {
        const items = Array.from({ length: 5 }, (_, i) => makeItem(i));
        api.getReviewQueue.mockResolvedValue({ data: { items } });

        const renderSpy = vi.spyOn(ReviewQueueRow, 'type');

        render(
            <MemoryRouter>
                <ReviewQueuePanel projectName="ShowA" />
            </MemoryRouter>
        );

        const keys = items.map(item => getRowKey(item, 'ShowA'));
        await waitFor(() => {
            expect(document.getElementById(`queue-item-${keys[4]}`)).toBeInTheDocument();
        });
        expect(renderSpy).toHaveBeenCalledTimes(5);
        renderSpy.mockClear();

        // Item 0 is active; resolve inactive item 2 via its Resolve button
        const inactiveRowBtn = document.getElementById(`queue-item-${keys[2]}`).querySelector('button');
        fireEvent.click(inactiveRowBtn);

        await waitFor(() => {
            expect(document.getElementById(`queue-item-${keys[2]}`)).not.toBeInTheDocument();
        });

        // Item 0 remains active and zero surviving rows re-rendered
        expect(document.getElementById(`queue-item-${keys[0]}`).querySelector('textarea')).toBeInTheDocument();
        const survivingRenders = renderSpy.mock.calls
            .map(([props]) => props.rowKey)
            .filter(rk => rk !== keys[2]);
        expect(survivingRenders).toEqual([]);
    });
});

describe('ReviewQueuePanel', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        Element.prototype.scrollIntoView = vi.fn();
    });

    afterEach(() => {
        vi.restoreAllMocks();
    });

    it('binds window keydown listener once on mount and retains surviving DOM nodes on resolve (200-item queue)', async () => {
        const items = Array.from({ length: 200 }, (_, i) => makeItem(i));
        api.getReviewQueue.mockResolvedValue({ data: { items } });

        const addSpy = vi.spyOn(window, 'addEventListener');
        const removeSpy = vi.spyOn(window, 'removeEventListener');

        const { container, unmount } = render(
            <MemoryRouter>
                <ReviewQueuePanel projectName="ShowA" />
            </MemoryRouter>
        );

        await waitFor(() => {
            expect(document.getElementById(`queue-item-${getRowKey(items[199], 'ShowA')}`)).toBeInTheDocument();
        });

        const keydownAddsAfterMount = addSpy.mock.calls.filter(([ev]) => ev === 'keydown').length;
        const keydownRemovesAfterMount = removeSpy.mock.calls.filter(([ev]) => ev === 'keydown').length;
        expect(keydownAddsAfterMount).toBe(1);
        expect(keydownRemovesAfterMount).toBe(0);

        // Navigate with 'j' 10 times and 'k' 5 times -> no listener rebinds
        for (let i = 0; i < 10; i++) {
            fireEvent.keyDown(window, { key: 'j' });
        }
        for (let i = 0; i < 5; i++) {
            fireEvent.keyDown(window, { key: 'k' });
        }

        // Edit active textarea -> no listener rebinds
        const textarea = container.querySelector('textarea');
        expect(textarea).toBeInTheDocument();
        for (let i = 0; i < 5; i++) {
            fireEvent.change(textarea, { target: { value: `Updated text ${i}` } });
        }

        expect(addSpy.mock.calls.filter(([ev]) => ev === 'keydown').length).toBe(1);
        expect(removeSpy.mock.calls.filter(([ev]) => ev === 'keydown').length).toBe(0);

        // Capture DOM references for surviving rows 1..199 before resolving row 0
        const survivingBefore = [];
        for (let i = 1; i < 200; i++) {
            survivingBefore.push(document.getElementById(`queue-item-${getRowKey(items[i], 'ShowA')}`));
        }

        const firstRowResolveBtn = document.getElementById(`queue-item-${getRowKey(items[0], 'ShowA')}`).querySelector('button');
        fireEvent.click(firstRowResolveBtn);

        await waitFor(() => {
            expect(document.getElementById(`queue-item-${getRowKey(items[0], 'ShowA')}`)).not.toBeInTheDocument();
        });

        // Every surviving row keeps its exact DOM node (no unmount/remount) and stable id
        for (let i = 1; i < 200; i++) {
            expect(document.getElementById(`queue-item-${getRowKey(items[i], 'ShowA')}`)).toBe(survivingBefore[i - 1]);
        }

        unmount();
        expect(removeSpy.mock.calls.filter(([ev]) => ev === 'keydown').length).toBe(1);
    });

    it('uses unique project-scoped keys in global queue when projects share episode and index', async () => {
        const showAItem = makeItem(0, { project_name: 'ShowA', episode: 'S01E01', translated: 'Alpha line' });
        const showBItem = makeItem(0, { project_name: 'ShowB', episode: 'S01E01', translated: 'Beta line' });
        api.getGlobalReviewQueue.mockResolvedValue({
            data: {
                items: [showAItem, showBItem],
            },
        });

        render(
            <MemoryRouter>
                <ReviewQueuePanel />
            </MemoryRouter>
        );

        const showAKey = getRowKey(showAItem);
        const showBKey = getRowKey(showBItem);

        await waitFor(() => {
            expect(document.getElementById(`queue-item-${showBKey}`)).toBeInTheDocument();
        });

        const secondRowNodeBefore = document.getElementById(`queue-item-${showBKey}`);
        expect(screen.getByText('ShowA')).toBeInTheDocument();
        expect(screen.getByText('ShowB')).toBeInTheDocument();

        // Resolve first item (ShowA) via Ctrl+Enter
        fireEvent.keyDown(window, { key: 'Enter', ctrlKey: true });

        await waitFor(() => {
            expect(api.resolveReviewItem).toHaveBeenCalledWith('ShowA', 'S01E01', 0, 'Alpha line');
        });
        await waitFor(() => {
            expect(document.getElementById(`queue-item-${showAKey}`)).not.toBeInTheDocument();
        });

        // ShowB's DOM node survives with its stable key id
        expect(document.getElementById(`queue-item-${showBKey}`)).toBe(secondRowNodeBefore);
        expect(screen.getByText('ShowB')).toBeInTheDocument();
    });

    it('supports j, k, ctrl+enter, b shortcuts, respects dialog/input guards, and clamps active selection on last item resolve', async () => {
        const items = [
            makeItem(0, { translated: 'First' }),
            makeItem(1, { translated: 'Second' }),
            makeItem(2, { translated: 'Third' }),
        ];
        api.getReviewQueue.mockResolvedValue({
            data: { items },
        });

        const { container } = render(
            <MemoryRouter>
                <ReviewQueuePanel projectName="ShowA" />
            </MemoryRouter>
        );

        const keys = items.map(item => getRowKey(item, 'ShowA'));

        await waitFor(() => {
            expect(document.getElementById(`queue-item-${keys[2]}`)).toBeInTheDocument();
        });

        // Focus inside textarea: j/k/b should be ignored
        const textarea = container.querySelector('textarea');
        textarea.focus();
        fireEvent.keyDown(window, { key: 'j' });
        expect(document.getElementById(`queue-item-${keys[0]}`).querySelector('textarea')).toBeInTheDocument();
        textarea.blur();

        // Open dialog guard: shortcuts should be ignored while dialog[open] exists
        const openDialog = document.createElement('dialog');
        openDialog.setAttribute('open', '');
        document.body.appendChild(openDialog);
        fireEvent.keyDown(window, { key: 'j' });
        expect(document.getElementById(`queue-item-${keys[0]}`).querySelector('textarea')).toBeInTheDocument();
        openDialog.remove();

        // Navigate with j to last item (index 2)
        fireEvent.keyDown(window, { key: 'j' });
        fireEvent.keyDown(window, { key: 'j' });
        expect(document.getElementById(`queue-item-${keys[2]}`).querySelector('textarea')).toBeInTheDocument();

        // Resolve last item via ctrl+enter -> active selection should fall back to item 1
        fireEvent.keyDown(window, { key: 'Enter', ctrlKey: true });
        await waitFor(() => {
            expect(api.resolveReviewItem).toHaveBeenCalledWith('ShowA', 'S01E01', 2, 'Third');
        });
        await waitFor(() => {
            expect(document.getElementById(`queue-item-${keys[2]}`)).not.toBeInTheDocument();
        });
        expect(document.getElementById(`queue-item-${keys[1]}`).querySelector('textarea')).toBeInTheDocument();

        // Blacklist via 'b' shortcut on item 1 -> calls confirm + blacklistAndRetry and falls back to item 0
        fireEvent.keyDown(window, { key: 'b' });
        await waitFor(() => {
            expect(dialogs.confirm).toHaveBeenCalledTimes(1);
            expect(api.blacklistAndRetry).toHaveBeenCalledWith('ShowA', 'S01E01', expect.objectContaining({
                line_index: 1,
                bad_target: 'Second',
            }));
        });
        await waitFor(() => {
            expect(document.getElementById(`queue-item-${keys[1]}`)).not.toBeInTheDocument();
        });
        expect(document.getElementById(`queue-item-${keys[0]}`).querySelector('textarea')).toBeInTheDocument();
    });
});

describe('ReviewLineResolver conformance cancellation and race protection', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        vi.useFakeTimers();
    });

    afterEach(() => {
        vi.useRealTimers();
        vi.restoreAllMocks();
    });

    it('aborts prior conformance request and ignores out-of-order stale responses', async () => {
        const calls = [];
        api.measureConformance.mockImplementation((_proj, text, _tc, signal) => {
            let resolve;
            const promise = new Promise((res) => { resolve = res; });
            calls.push({ text, signal, resolve });
            return promise;
        });

        render(
            <ReviewLineResolver
                projectName="ShowA"
                episodeName="S01E01"
                line={makeItem(0, { translated: 'First draft' })}
            />
        );

        // Trigger initial debounced request
        await act(async () => {
            vi.advanceTimersByTime(300);
        });
        expect(calls).toHaveLength(1);
        expect(calls[0].signal).toBeInstanceOf(AbortSignal);
        expect(calls[0].signal.aborted).toBe(false);

        // User edits text while first request is still in-flight
        const textarea = screen.getByPlaceholderText('Type translation here...');
        fireEvent.change(textarea, { target: { value: 'Second draft' } });

        // First request's AbortSignal must be aborted immediately on cleanup
        expect(calls[0].signal.aborted).toBe(true);

        // Debounce fires for second request
        await act(async () => {
            vi.advanceTimersByTime(300);
        });
        expect(calls).toHaveLength(2);
        expect(calls[1].signal.aborted).toBe(false);

        // Newer response arrives first
        await act(async () => {
            calls[1].resolve({ data: makeConformance(12.5, true) });
            await Promise.resolve();
        });
        expect(screen.getByText('12.5 / 20')).toBeInTheDocument();

        // Stale first response arrives later (even if transport didn't reject on abort) -> must be ignored
        await act(async () => {
            calls[0].resolve({ data: makeConformance(99.9, false) });
            await Promise.resolve();
        });
        expect(screen.getByText('12.5 / 20')).toBeInTheDocument();
        expect(screen.queryByText('99.9 / 20')).not.toBeInTheDocument();
    });

    it('clears conformance to null and aborts/ignores in-flight request when textarea is cleared to whitespace', async () => {
        let pending;
        api.measureConformance.mockImplementation((_proj, _text, _tc, signal) => {
            return new Promise((resolve) => {
                pending = { signal, resolve };
            });
        });

        render(
            <ReviewLineResolver
                projectName="ShowA"
                episodeName="S01E01"
                line={makeItem(0, { translated: 'Initial text' })}
            />
        );

        await act(async () => {
            vi.advanceTimersByTime(300);
        });
        expect(pending).toBeDefined();

        // Resolve initial conformance so meter is visible
        await act(async () => {
            pending.resolve({ data: makeConformance(14.0, true) });
            await Promise.resolve();
        });
        expect(screen.getByText('14 / 20')).toBeInTheDocument();

        // Trigger a second in-flight request
        const textarea = screen.getByPlaceholderText('Type translation here...');
        fireEvent.change(textarea, { target: { value: 'More text' } });
        await act(async () => {
            vi.advanceTimersByTime(300);
        });
        const inFlight = pending;
        expect(inFlight.signal.aborted).toBe(false);

        // Clear to whitespace -> aborts in-flight request and resets conformance to null
        fireEvent.change(textarea, { target: { value: '   ' } });
        expect(inFlight.signal.aborted).toBe(true);
        expect(screen.queryByText(/Live Conformance/i)).not.toBeInTheDocument();

        // Late resolution from aborted request must not restore meter
        await act(async () => {
            inFlight.resolve({ data: makeConformance(25.0, false) });
            await Promise.resolve();
        });
        expect(screen.queryByText(/Live Conformance/i)).not.toBeInTheDocument();
    });

    it('ignores CanceledError and AbortError without logging to console.error and aborts on unmount', async () => {
        const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
        const signals = [];

        api.measureConformance.mockImplementation((_proj, _text, _tc, signal) => {
            signals.push(signal);
            return new Promise((_res, reject) => {
                signal.addEventListener('abort', () => {
                    const err = new Error('canceled');
                    err.name = signals.length === 1 ? 'CanceledError' : 'AbortError';
                    reject(err);
                });
            });
        });

        const { unmount } = render(
            <ReviewLineResolver
                projectName="ShowA"
                episodeName="S01E01"
                line={makeItem(0, { translated: 'Line A' })}
            />
        );

        await act(async () => {
            vi.advanceTimersByTime(300);
        });
        expect(signals).toHaveLength(1);

        // Edit triggers abort -> CanceledError
        const textarea = screen.getByPlaceholderText('Type translation here...');
        fireEvent.change(textarea, { target: { value: 'Line B' } });
        await act(async () => {
            await Promise.resolve();
        });
        expect(signals[0].aborted).toBe(true);

        // Start second request, then unmount -> AbortError
        await act(async () => {
            vi.advanceTimersByTime(300);
        });
        expect(signals).toHaveLength(2);
        unmount();
        await act(async () => {
            await Promise.resolve();
        });
        expect(signals[1].aborted).toBe(true);
        expect(errorSpy).not.toHaveBeenCalled();
    });
});
