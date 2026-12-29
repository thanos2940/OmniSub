import { render, screen, fireEvent, waitFor, act, within } from '@testing-library/react';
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

let resolverRenderCount = 0;
vi.mock('../components/ReviewLineResolver', async (importOriginal) => {
    const mod = await importOriginal();
    const Actual = mod.default?.type || mod.default;
    const TrackedReviewLineResolver = (props) => {
        resolverRenderCount += 1;
        return Actual(props);
    };
    return { ...mod, default: TrackedReviewLineResolver };
});

import { api } from '../api';
import ReviewQueuePanel, { ReviewQueueRow, getRowKey, INITIAL_VISIBLE_COUNT } from '../components/ReviewQueuePanel';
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

        // Typing in the active row's textarea keeps drafts in a ref (0 row re-renders),
        // then blurring commits the edited draft to queue state (1 row re-render).
        const row1 = document.getElementById(`queue-item-${getRowKey(items[1], 'ShowA')}`);
        const textarea = row1.querySelector('textarea');
        fireEvent.change(textarea, { target: { value: 'Edited line 1' } });
        expect(renderSpy).toHaveBeenCalledTimes(0);

        fireEvent.blur(textarea);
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

    it('binds window keydown listener once on mount, retains surviving DOM nodes on resolve, and virtualizes rows on scroll (200-item queue)', async () => {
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
            expect(document.getElementById(`queue-item-${getRowKey(items[INITIAL_VISIBLE_COUNT - 1], 'ShowA')}`)).toBeInTheDocument();
        });
        expect(document.getElementById(`queue-item-${getRowKey(items[INITIAL_VISIBLE_COUNT], 'ShowA')}`)).not.toBeInTheDocument();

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

        // Capture DOM references for surviving mounted rows 1..INITIAL_VISIBLE_COUNT-1 before resolving row 0
        const survivingBefore = [];
        for (let i = 1; i < INITIAL_VISIBLE_COUNT; i++) {
            survivingBefore.push(document.getElementById(`queue-item-${getRowKey(items[i], 'ShowA')}`));
        }

        const firstRowResolveBtn = document.getElementById(`queue-item-${getRowKey(items[0], 'ShowA')}`).querySelector('button');
        fireEvent.click(firstRowResolveBtn);

        await waitFor(() => {
            expect(document.getElementById(`queue-item-${getRowKey(items[0], 'ShowA')}`)).not.toBeInTheDocument();
        });

        // Every surviving mounted row keeps its exact DOM node (no unmount/remount) and stable id
        for (let i = 1; i < INITIAL_VISIBLE_COUNT; i++) {
            expect(document.getElementById(`queue-item-${getRowKey(items[i], 'ShowA')}`)).toBe(survivingBefore[i - 1]);
        }

        // Scrolling deep down shifts the virtual window: mounts target rows, unmounts top rows, keeps DOM bounded
        const scrollContainer = container.querySelector('.max-h-\\[600px\\]');
        expect(scrollContainer).toBeInTheDocument();
        Object.defineProperty(scrollContainer, 'clientHeight', { value: 600, configurable: true });
        scrollContainer.scrollTop = 5600;
        fireEvent.scroll(scrollContainer);

        await waitFor(() => {
            expect(document.getElementById(`queue-item-${getRowKey(items[INITIAL_VISIBLE_COUNT + 10], 'ShowA')}`)).toBeInTheDocument();
        });

        // Earlier top rows are unmounted and top spacer preserves scroll offset
        expect(document.getElementById(`queue-item-${getRowKey(items[1], 'ShowA')}`)).not.toBeInTheDocument();
        expect(container.querySelectorAll('[id^="queue-item-"]').length).toBeLessThanOrEqual(INITIAL_VISIBLE_COUNT);
        const topSpacer = container.querySelector('[data-virtual-spacer="top"]');
        expect(topSpacer).toBeInTheDocument();
        expect(parseFloat(topSpacer.style.height)).toBeGreaterThan(0);

        // Scrolling back to top remounts top rows and unmounts deep rows
        scrollContainer.scrollTop = 0;
        fireEvent.scroll(scrollContainer);
        await waitFor(() => {
            expect(document.getElementById(`queue-item-${getRowKey(items[1], 'ShowA')}`)).toBeInTheDocument();
        });
        expect(document.getElementById(`queue-item-${getRowKey(items[INITIAL_VISIBLE_COUNT + 10], 'ShowA')}`)).not.toBeInTheDocument();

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

    it('mounts only the initial slice for a 300-item global /review queue', async () => {
        const items = Array.from({ length: 300 }, (_, i) =>
            makeItem(i, { project_name: `Show${i % 5}`, episode: `S01E${String((i % 12) + 1).padStart(2, '0')}` })
        );
        api.getGlobalReviewQueue.mockResolvedValue({ data: { items } });

        const { container } = render(
            <MemoryRouter initialEntries={['/review']}>
                <ReviewQueuePanel />
            </MemoryRouter>
        );

        await waitFor(() => {
            expect(container.querySelector('textarea')).toBeInTheDocument();
        });

        const mountedRows = container.querySelectorAll('[id^="queue-item-"]');
        expect(mountedRows).toHaveLength(INITIAL_VISIBLE_COUNT);
        expect(INITIAL_VISIBLE_COUNT).toBeLessThanOrEqual(40);
        expect(screen.getByText('300')).toBeInTheDocument();
    });

    it('triggers 0 ReviewQueuePanel renders, 0 ReviewQueueRow renders, and 1 ReviewLineResolver render per keystroke across 10 characters', async () => {
        const items = Array.from({ length: 300 }, (_, i) =>
            makeItem(i, { project_name: `Show${i % 5}` })
        );
        api.getGlobalReviewQueue.mockResolvedValue({ data: { items } });

        let panelRenderCount = 0;
        const TrackedPanel = (props) => {
            panelRenderCount += 1;
            return ReviewQueuePanel(props);
        };
        const rowSpy = vi.spyOn(ReviewQueueRow, 'type');

        const { container } = render(
            <MemoryRouter initialEntries={['/review']}>
                <TrackedPanel />
            </MemoryRouter>
        );

        await waitFor(() => {
            expect(container.querySelector('textarea')).toBeInTheDocument();
        });

        panelRenderCount = 0;
        resolverRenderCount = 0;
        rowSpy.mockClear();

        const textarea = container.querySelector('textarea');
        let text = textarea.value;
        for (let i = 0; i < 10; i++) {
            text += String(i);
            fireEvent.change(textarea, { target: { value: text } });
        }

        expect(panelRenderCount).toBe(0);
        expect(rowSpy).toHaveBeenCalledTimes(0);
        expect(resolverRenderCount).toBe(10);
        expect(textarea.value).toBe(`Translated line 00123456789`);
    });

    it('submits edited draft text on Ctrl+Enter, inactive row Resolve after blur/switch, and blacklist shortcut', async () => {
        const items = [
            makeItem(0, { translated: 'Initial 0' }),
            makeItem(1, { translated: 'Initial 1' }),
            makeItem(2, { translated: 'Initial 2' }),
        ];
        api.getReviewQueue.mockResolvedValue({ data: { items } });

        const { container } = render(
            <MemoryRouter>
                <ReviewQueuePanel projectName="ShowA" />
            </MemoryRouter>
        );

        const keys = items.map(item => getRowKey(item, 'ShowA'));
        await waitFor(() => {
            expect(container.querySelector('textarea')).toBeInTheDocument();
        });

        // 1) Edit item 0 without blurring, then switch to item 1 and resolve item 0 via its inactive Resolve button
        const row0Textarea = document.getElementById(`queue-item-${keys[0]}`).querySelector('textarea');
        fireEvent.change(row0Textarea, { target: { value: 'Draft edited 0' } });
        fireEvent.click(document.getElementById(`queue-item-${keys[1]}`));

        // Draft was flushed to queue state on row switch so inactive row 0 shows the updated text
        expect(document.getElementById(`queue-item-${keys[0]}`)).toHaveTextContent('Draft edited 0');

        const row0ResolveBtn = document.getElementById(`queue-item-${keys[0]}`).querySelector('button');
        fireEvent.click(row0ResolveBtn);
        await waitFor(() => {
            expect(api.resolveReviewItem).toHaveBeenCalledWith('ShowA', 'S01E01', 0, 'Draft edited 0');
        });

        // 2) Edit item 1, blur, and resolve via window Ctrl+Enter
        const row1Textarea = document.getElementById(`queue-item-${keys[1]}`).querySelector('textarea');
        fireEvent.change(row1Textarea, { target: { value: 'Draft edited 1' } });
        fireEvent.blur(row1Textarea);
        fireEvent.keyDown(window, { key: 'Enter', ctrlKey: true });
        await waitFor(() => {
            expect(api.resolveReviewItem).toHaveBeenCalledWith('ShowA', 'S01E01', 1, 'Draft edited 1');
        });

        // 3) Edit item 2 without blurring and blacklist via 'b' -> sends draft text as bad_target
        const row2Textarea = document.getElementById(`queue-item-${keys[2]}`).querySelector('textarea');
        fireEvent.change(row2Textarea, { target: { value: 'Draft bad 2' } });
        fireEvent.keyDown(window, { key: 'b' });
        await waitFor(() => {
            expect(api.blacklistAndRetry).toHaveBeenCalledWith('ShowA', 'S01E01', expect.objectContaining({
                line_index: 2,
                bad_target: 'Draft bad 2',
            }));
        });
    });

    it('shifts the virtualized window via scrollToIndex on j, k, and Skip while keeping mounted rows bounded', async () => {
        const items = Array.from({ length: 100 }, (_, i) => makeItem(i));
        api.getReviewQueue.mockResolvedValue({ data: { items } });

        const { container } = render(
            <MemoryRouter>
                <ReviewQueuePanel projectName="ShowA" />
            </MemoryRouter>
        );

        const keys = items.map(item => getRowKey(item, 'ShowA'));
        await waitFor(() => {
            expect(document.getElementById(`queue-item-${keys[INITIAL_VISIBLE_COUNT - 1]}`)).toBeInTheDocument();
        });
        expect(document.getElementById(`queue-item-${keys[INITIAL_VISIBLE_COUNT]}`)).not.toBeInTheDocument();

        const scrollContainer = container.querySelector('.max-h-\\[600px\\]');
        expect(scrollContainer).toBeInTheDocument();

        // Navigate to index 39, then press 'j' to cross into index 40
        for (let i = 0; i < INITIAL_VISIBLE_COUNT - 1; i++) {
            fireEvent.keyDown(window, { key: 'j' });
        }
        expect(document.getElementById(`queue-item-${keys[INITIAL_VISIBLE_COUNT - 1]}`).querySelector('textarea')).toBeInTheDocument();
        const scrollTopAt39 = scrollContainer.scrollTop;

        fireEvent.keyDown(window, { key: 'j' });
        await waitFor(() => {
            expect(document.getElementById(`queue-item-${keys[INITIAL_VISIBLE_COUNT]}`)).toBeInTheDocument();
        });
        expect(document.getElementById(`queue-item-${keys[INITIAL_VISIBLE_COUNT]}`).querySelector('textarea')).toBeInTheDocument();
        expect(scrollContainer.scrollTop).toBeGreaterThan(scrollTopAt39);
        // Top rows have been unmounted by the virtual window
        expect(document.getElementById(`queue-item-${keys[0]}`)).not.toBeInTheDocument();

        // Navigate back with 'k' and verify scrollToIndex updates scrollTop
        const scrollTopAt40 = scrollContainer.scrollTop;
        fireEvent.keyDown(window, { key: 'k' });
        expect(document.getElementById(`queue-item-${keys[INITIAL_VISIBLE_COUNT - 1]}`).querySelector('textarea')).toBeInTheDocument();
        expect(scrollContainer.scrollTop).toBeLessThan(scrollTopAt40);

        // Navigate to index 79 and click Skip to cross into index 80
        for (let i = INITIAL_VISIBLE_COUNT - 1; i < 79; i++) {
            fireEvent.keyDown(window, { key: 'j' });
        }
        expect(document.getElementById(`queue-item-${keys[79]}`).querySelector('textarea')).toBeInTheDocument();
        const scrollTopAt79 = scrollContainer.scrollTop;

        const skipBtn = screen.getByRole('button', { name: 'Skip' });
        fireEvent.click(skipBtn);

        await waitFor(() => {
            expect(document.getElementById(`queue-item-${keys[80]}`)).toBeInTheDocument();
        });
        expect(document.getElementById(`queue-item-${keys[80]}`).querySelector('textarea')).toBeInTheDocument();
        expect(scrollContainer.scrollTop).toBeGreaterThan(scrollTopAt79);
        expect(document.getElementById(`queue-item-${keys[0]}`)).not.toBeInTheDocument();
        // Mounted row count remains bounded rather than growing to 80+
        expect(container.querySelectorAll('[id^="queue-item-"]').length).toBeLessThanOrEqual(INITIAL_VISIBLE_COUNT + 10);
    });

    it('keeps DOM bounded on a 300-item queue with memoization, ResizeObserver tracking, draft flushing, and j/k/Skip/Ctrl+Enter/b', async () => {
        const OriginalResizeObserver = global.ResizeObserver;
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

        try {
            const items = Array.from({ length: 300 }, (_, i) => makeItem(i));
            api.getReviewQueue.mockResolvedValue({ data: { items } });

            const rowSpy = vi.spyOn(ReviewQueueRow, 'type');

            const { container } = render(
                <MemoryRouter>
                    <ReviewQueuePanel projectName="ShowA" />
                </MemoryRouter>
            );

            const keys = items.map(item => getRowKey(item, 'ShowA'));
            await waitFor(() => {
                expect(document.getElementById(`queue-item-${keys[0]}`)).toBeInTheDocument();
            });

            const scrollContainer = container.querySelector('.max-h-\\[600px\\]');
            Object.defineProperty(scrollContainer, 'clientHeight', { value: 600, configurable: true });
            scrollContainer.scrollTop = 0;
            fireEvent.scroll(scrollContainer);

            // Viewport-bounded mount count (well below 300)
            const initialMounted = container.querySelectorAll('[id^="queue-item-"]').length;
            expect(initialMounted).toBeGreaterThan(0);
            expect(initialMounted).toBeLessThanOrEqual(30);

            // ResizeObserver receives active row element via registerRow and updates spacer heights when expanded
            const rowObserver = observers[0];
            const row0El = document.getElementById(`queue-item-${keys[0]}`);
            expect(rowObserver.elements.has(row0El)).toBe(true);
            const bottomSpacerBefore = parseFloat(container.querySelector('[data-virtual-spacer="bottom"]').style.height);
            act(() => {
                rowObserver.cb([{ target: row0El, borderBoxSize: [{ blockSize: 280 }] }]);
            });
            // Expanding row 0 pushes rows below the 600px viewport into the bottom spacer
            expect(parseFloat(container.querySelector('[data-virtual-spacer="bottom"]').style.height)).toBeGreaterThan(bottomSpacerBefore);

            // Row memoization: pressing 'j' only re-renders old active (0) and new active (1)
            rowSpy.mockClear();
            fireEvent.keyDown(window, { key: 'j' });
            expect(document.getElementById(`queue-item-${keys[1]}`).querySelector('textarea')).toBeInTheDocument();
            expect(rowSpy).toHaveBeenCalledTimes(2);

            // Draft flushing on 'j': edit row 1 without blurring, then navigate to row 2
            const row1Textarea = document.getElementById(`queue-item-${keys[1]}`).querySelector('textarea');
            fireEvent.change(row1Textarea, { target: { value: 'Draft on row 1' } });
            fireEvent.keyDown(window, { key: 'j' });
            expect(document.getElementById(`queue-item-${keys[1]}`)).toHaveTextContent('Draft on row 1');
            expect(document.getElementById(`queue-item-${keys[2]}`).querySelector('textarea')).toBeInTheDocument();

            // Draft flushing on 'k': edit row 2 without blurring, then navigate back to row 1
            const row2Textarea = document.getElementById(`queue-item-${keys[2]}`).querySelector('textarea');
            fireEvent.change(row2Textarea, { target: { value: 'Draft on row 2' } });
            fireEvent.keyDown(window, { key: 'k' });
            expect(document.getElementById(`queue-item-${keys[2]}`)).toHaveTextContent('Draft on row 2');
            expect(document.getElementById(`queue-item-${keys[1]}`).querySelector('textarea')).toBeInTheDocument();

            // Skip advances to row 2 and flushes draft
            const row1TextareaAgain = document.getElementById(`queue-item-${keys[1]}`).querySelector('textarea');
            fireEvent.change(row1TextareaAgain, { target: { value: 'Draft before skip' } });
            fireEvent.click(screen.getByRole('button', { name: 'Skip' }));
            expect(document.getElementById(`queue-item-${keys[1]}`)).toHaveTextContent('Draft before skip');
            expect(document.getElementById(`queue-item-${keys[2]}`).querySelector('textarea')).toBeInTheDocument();

            // Scroll deep to the bottom of the 300-item queue and verify bounded DOM + unmounted top rows
            scrollContainer.scrollTop = 295 * 112;
            fireEvent.scroll(scrollContainer);
            await waitFor(() => {
                expect(document.getElementById(`queue-item-${keys[299]}`)).toBeInTheDocument();
            });
            expect(document.getElementById(`queue-item-${keys[0]}`)).not.toBeInTheDocument();
            expect(container.querySelectorAll('[id^="queue-item-"]').length).toBeLessThanOrEqual(30);

            // Select final item (index 299) and resolve via Ctrl+Enter -> clamps active selection to index 298
            fireEvent.click(document.getElementById(`queue-item-${keys[299]}`));
            expect(document.getElementById(`queue-item-${keys[299]}`).querySelector('textarea')).toBeInTheDocument();
            fireEvent.keyDown(window, { key: 'Enter', ctrlKey: true });
            await waitFor(() => {
                expect(api.resolveReviewItem).toHaveBeenCalledWith('ShowA', 'S01E01', 299, 'Translated line 299');
            });
            await waitFor(() => {
                expect(document.getElementById(`queue-item-${keys[299]}`)).not.toBeInTheDocument();
            });
            expect(document.getElementById(`queue-item-${keys[298]}`).querySelector('textarea')).toBeInTheDocument();

            // Blacklist newly-last item (index 298) via 'b' -> clamps active selection to index 297
            fireEvent.keyDown(window, { key: 'b' });
            await waitFor(() => {
                expect(api.blacklistAndRetry).toHaveBeenCalledWith('ShowA', 'S01E01', expect.objectContaining({
                    line_index: 298,
                    bad_target: 'Translated line 298',
                }));
            });
            await waitFor(() => {
                expect(document.getElementById(`queue-item-${keys[298]}`)).not.toBeInTheDocument();
            });
            expect(document.getElementById(`queue-item-${keys[297]}`).querySelector('textarea')).toBeInTheDocument();
            expect(container.querySelectorAll('[id^="queue-item-"]').length).toBeLessThanOrEqual(30);
        } finally {
            global.ResizeObserver = OriginalResizeObserver;
        }
    });

    it('requests limit=40&offset=0 on mount, shows total in badge and resolve-all prompt, and loads next page on scroll', async () => {
        const page1 = Array.from({ length: 40 }, (_, i) => makeItem(i, { translated: `Page1 line ${i}` }));
        const page2 = Array.from({ length: 40 }, (_, i) => makeItem(40 + i, { translated: `Page2 line ${40 + i}` }));

        api.getReviewQueue
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"review-page-1"' },
                data: { items: page1, count: 40, total: 120, limit: 40, offset: 0, has_more: true },
            })
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"review-page-2"' },
                data: { items: page2, count: 40, total: 120, limit: 40, offset: 40, has_more: true },
            });

        const { container } = render(
            <MemoryRouter>
                <ReviewQueuePanel projectName="ShowA" />
            </MemoryRouter>
        );

        await waitFor(() => {
            expect(document.getElementById(`queue-item-${getRowKey(page1[39], 'ShowA')}`)).toBeInTheDocument();
        });

        expect(api.getReviewQueue).toHaveBeenNthCalledWith(
            1,
            'ShowA',
            null,
            expect.objectContaining({ limit: 40, offset: 0, etag: null })
        );
        expect(screen.getByText('120')).toBeInTheDocument();

        // Scroll near the bottom of page 1 to trigger page 2 fetch while virtualizing rows
        const scrollContainer = container.querySelector('.max-h-\\[600px\\]');
        Object.defineProperty(scrollContainer, 'clientHeight', { value: 600, configurable: true });
        scrollContainer.scrollTop = 40 * 112 - 650;
        fireEvent.scroll(scrollContainer);

        await waitFor(() => {
            expect(api.getReviewQueue).toHaveBeenNthCalledWith(
                2,
                'ShowA',
                null,
                expect.objectContaining({ limit: 40, offset: 40 })
            );
        });
        // Scroll down to page 2's end -> page2[39] mounts while page1[0] is virtualized out
        scrollContainer.scrollTop = 79 * 112 - 500;
        fireEvent.scroll(scrollContainer);
        await waitFor(() => {
            expect(document.getElementById(`queue-item-${getRowKey(page2[39], 'ShowA')}`)).toBeInTheDocument();
        });
        expect(document.getElementById(`queue-item-${getRowKey(page1[0], 'ShowA')}`)).not.toBeInTheDocument();
        expect(container.querySelectorAll('[id^="queue-item-"]').length).toBeLessThanOrEqual(30);

        // Resolve All confirmation should display the full total (120), not just loaded rows
        dialogs.confirm.mockResolvedValueOnce(false);
        fireEvent.click(screen.getByRole('button', { name: /Resolve All/i }));
        await waitFor(() => {
            expect(dialogs.confirm).toHaveBeenCalledWith(expect.objectContaining({
                message: expect.stringContaining('120 lines'),
            }));
        });
    });

    it('sends If-None-Match etag on refresh and preserves queue on HTTP 304', async () => {
        const page1 = [
            makeItem(0, { project_name: 'ShowA', translated: 'Keep me 0' }),
            makeItem(1, { project_name: 'ShowA', translated: 'Keep me 1' }),
        ];

        api.getGlobalReviewQueue
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"global-etag-1"' },
                data: { items: page1, count: 2, total: 2, limit: 40, offset: 0, has_more: false },
            })
            .mockResolvedValueOnce({
                status: 304,
                headers: { etag: 'W/"global-etag-1"' },
                data: '',
            });

        render(
            <MemoryRouter initialEntries={['/review']}>
                <ReviewQueuePanel />
            </MemoryRouter>
        );

        await waitFor(() => {
            expect(document.getElementById(`queue-item-${getRowKey(page1[1])}`)).toBeInTheDocument();
        });

        expect(api.getGlobalReviewQueue).toHaveBeenNthCalledWith(
            1,
            { limit: 40, offset: 0 },
            { etag: null }
        );

        fireEvent.click(screen.getByRole('button', { name: 'Refresh Queue' }));

        await waitFor(() => {
            expect(api.getGlobalReviewQueue).toHaveBeenNthCalledWith(
                2,
                { limit: 40, offset: 0 },
                { etag: 'W/"global-etag-1"' }
            );
        });

        // Items remain intact after 304 response
        expect(document.getElementById(`queue-item-${getRowKey(page1[0])}`)).toBeInTheDocument();
        expect(document.getElementById(`queue-item-${getRowKey(page1[1])}`)).toBeInTheDocument();
    });

    it('scopes Resolve All to activeEpisodeFilter and passes episode to api.resolveAllReviewItems (P3-1)', async () => {
        const ep1Items = [
            makeItem(0, { episode: 'S01E01', translated: 'Line 1' }),
            makeItem(1, { episode: 'S01E01', translated: 'Line 2' }),
        ];
        api.getReviewQueue.mockResolvedValueOnce({
            status: 200,
            headers: {},
            data: { items: ep1Items, count: 2, total: 2, limit: 40, offset: 0, has_more: false },
        });
        dialogs.confirm.mockResolvedValueOnce(true);

        render(
            <MemoryRouter initialEntries={['/review?project=ShowA&episode=S01E01']}>
                <ReviewQueuePanel projectName="ShowA" />
            </MemoryRouter>
        );

        await waitFor(() => {
            expect(document.getElementById(`queue-item-${getRowKey(ep1Items[0], 'ShowA')}`)).toBeInTheDocument();
        });

        fireEvent.click(screen.getByRole('button', { name: /Resolve All/i }));

        await waitFor(() => {
            expect(dialogs.confirm).toHaveBeenCalledWith(expect.objectContaining({
                title: expect.stringContaining('S01E01'),
                message: expect.stringContaining('2 lines'),
            }));
            expect(api.resolveAllReviewItems).toHaveBeenCalledWith('ShowA', 'S01E01');
        });
    });

    it('shows loadError with Retry button instead of false "all caught up" on fetch failure (P3-10)', async () => {
        const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
        const recoveredItem = makeItem(0, { translated: 'Recovered line' });
        api.getReviewQueue
            .mockRejectedValueOnce(new Error('Network down'))
            .mockResolvedValueOnce({
                status: 200,
                headers: {},
                data: { items: [recoveredItem], count: 1, total: 1, limit: 40, offset: 0, has_more: false },
            });

        render(
            <MemoryRouter>
                <ReviewQueuePanel projectName="ShowA" />
            </MemoryRouter>
        );

        await waitFor(() => {
            expect(screen.getByRole('alert')).toBeInTheDocument();
        });
        expect(screen.getByText(/Network down/i)).toBeInTheDocument();
        expect(screen.queryByText(/all caught up/i)).not.toBeInTheDocument();

        fireEvent.click(screen.getByRole('button', { name: /Retry/i }));

        await waitFor(() => {
            expect(document.getElementById(`queue-item-${getRowKey(recoveredItem, 'ShowA')}`)).toBeInTheDocument();
        });
        expect(screen.queryByRole('alert')).not.toBeInTheDocument();
        errorSpy.mockRestore();
    });

    it('supports Cmd+Enter (metaKey) in ReviewQueuePanel and ReviewLineResolver and editable target translation in Promote to Glossary (P3-10)', async () => {
        const item = makeItem(0, {
            original: 'Welcome to the Shadow Garden, hero.',
            translated: 'Καλώς ήρθες στον Κήπο των Σκιών, ήρωα.',
        });
        api.getReviewQueue.mockResolvedValueOnce({
            status: 200,
            headers: {},
            data: { items: [item], count: 1, total: 1, limit: 40, offset: 0, has_more: false },
        });

        render(
            <MemoryRouter>
                <ReviewQueuePanel projectName="ShowA" />
            </MemoryRouter>
        );

        const rowKey = getRowKey(item, 'ShowA');
        await waitFor(() => {
            expect(document.getElementById(`queue-item-${rowKey}`)).toBeInTheDocument();
        });

        // Promote to Glossary opens a modal with BOTH source term and target translation editable
        fireEvent.click(screen.getByRole('button', { name: /Promote to Glossary/i }));
        const modal = screen.getByRole('dialog', { name: /Add to the glossary/i });
        const termInput = within(modal).getByLabelText(/English term or phrase/i);
        const translationInput = within(modal).getByLabelText(/Target translation/i);
        expect(termInput.value).toBe('Welcome to the Shadow Garden, hero.');
        expect(translationInput.value).toBe('Καλώς ήρθες στον Κήπο των Σκιών, ήρωα.');

        fireEvent.change(termInput, { target: { value: 'Shadow Garden' } });
        fireEvent.change(translationInput, { target: { value: 'Κήπος των Σκιών' } });
        fireEvent.click(screen.getByRole('button', { name: /Add term/i }));

        await waitFor(() => {
            expect(api.acceptFeedbackSuggestion).toHaveBeenCalledWith('ShowA', {
                term: 'Shadow Garden',
                translation: 'Κήπος των Σκιών',
                type: 'other',
                gender: 'n/a',
            });
        });

        // Cmd+Enter inside ReviewLineResolver textarea resolves the item
        const textarea = document.getElementById(`queue-item-${rowKey}`).querySelector('textarea');
        fireEvent.keyDown(textarea, { key: 'Enter', metaKey: true });

        await waitFor(() => {
            expect(api.resolveReviewItem).toHaveBeenCalledWith(
                'ShowA',
                'S01E01',
                0,
                'Καλώς ήρθες στον Κήπο των Σκιών, ήρωα.'
            );
        });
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

describe('ReviewQueuePanel S#15 accessibility and scoped shortcuts', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        Element.prototype.scrollIntoView = vi.fn();
    });

    it('S#15: exposes sibling Open button on inactive rows, persists Shortcuts toggle, and scopes j/k/b to container', async () => {
        localStorage.removeItem('omnisub:review-shortcuts');
        const items = [
            makeItem(0, { translated: 'First' }),
            makeItem(1, { translated: 'Second' }),
        ];
        api.getReviewQueue.mockResolvedValue({ data: { items } });

        render(
            <MemoryRouter>
                <button type="button" data-testid="outside-btn">Outside</button>
                <ReviewQueuePanel projectName="ShowA" />
            </MemoryRouter>
        );

        const keys = items.map(item => getRowKey(item, 'ShowA'));
        await waitFor(() => {
            expect(document.getElementById(`queue-item-${keys[1]}`)).toBeInTheDocument();
        });

        // Inactive row has sibling Open button (not containing Resolve)
        const openRow2Btn = screen.getByRole('button', { name: 'Open line 2 of S01E01' });
        expect(within(openRow2Btn).queryByRole('button')).toBeNull();

        // Focus outside container -> j/k/b ignored
        const outsideBtn = screen.getByTestId('outside-btn');
        outsideBtn.focus();
        fireEvent.keyDown(window, { key: 'j' });
        expect(document.getElementById(`queue-item-${keys[0]}`).querySelector('textarea')).toBeInTheDocument();

        // Activating the sibling Open button opens row 2
        fireEvent.click(openRow2Btn);
        expect(document.getElementById(`queue-item-${keys[1]}`).querySelector('textarea')).toBeInTheDocument();

        // Turn off Shortcuts toggle -> persists and disables j/k/b
        const toggle = screen.getByRole('switch', { name: /Shortcuts/i });
        expect(toggle).toHaveAttribute('aria-checked', 'true');
        fireEvent.click(toggle);
        expect(toggle).toHaveAttribute('aria-checked', 'false');
        expect(localStorage.getItem('omnisub:review-shortcuts')).toBe('false');

        fireEvent.keyDown(window, { key: 'k' });
        expect(document.getElementById(`queue-item-${keys[1]}`).querySelector('textarea')).toBeInTheDocument();
        localStorage.removeItem('omnisub:review-shortcuts');
    });
});
