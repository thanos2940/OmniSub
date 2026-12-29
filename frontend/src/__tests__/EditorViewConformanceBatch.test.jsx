import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
const dialogs = { confirm: vi.fn(async () => true), prompt: vi.fn(async () => null) };

vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../context/DialogContext', () => ({ useDialogs: () => dialogs }));
vi.mock('../api', () => ({
    api: {
        measureConformance: vi.fn(),
        measureConformanceBatch: vi.fn(),
        saveReviewLine: vi.fn(() => Promise.resolve({ data: {} })),
        resolveReviewItem: vi.fn(() => Promise.resolve({ data: {} })),
        acceptFeedbackSuggestion: vi.fn(() => Promise.resolve({ data: {} })),
        blacklistAndRetry: vi.fn(() => Promise.resolve({ data: {} })),
    },
}));

import { api } from '../api';
import EditorView from '../components/EditorView';
import ReviewLineResolver from '../components/ReviewLineResolver';

const makeConformance = (cps, isConformant = true) => ({
    is_conformant: isConformant,
    metrics: { char_count: 20, cps, max_line_len: 20, line_count: 1, duration: 1.5 },
    limits: { max_cps: 17, max_chars_per_line: 42, max_lines: 2 },
    issues: isConformant ? [] : [`reading speed ${cps} CPS > 17`],
});

const makeFlaggedDataset = (totalCount, flaggedCount) =>
    Array.from({ length: totalCount }, (_, i) => {
        const flagged = i < flaggedCount;
        const secStart = String(i % 55).padStart(2, '0');
        const secEnd = String((i % 55) + 2).padStart(2, '0');
        return {
            id: i + 1,
            timecode: `00:00:${secStart},000 --> 00:00:${secEnd},000`,
            original: `Source line ${i + 1}`,
            translated: `Translated line ${i + 1}`,
            needs_review: flagged,
            review_issues: flagged ? 'Conformance: reading speed too high' : null,
        };
    });

const makeEditorProps = (data, overrides = {}) => ({
    data,
    glossary: { terms: [] },
    project: { name: 'Show', target_language: 'Greek' },
    projectName: 'Show',
    episodeName: 'S01E01',
    activeLanguage: 'Greek',
    onDataUpdate: vi.fn(),
    onSave: vi.fn(),
    isLoading: false,
    dirty: false,
    ...overrides,
});

describe('EditorView batched conformance and memoized ReviewLineResolver benchmark', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        vi.useFakeTimers();
    });

    afterEach(() => {
        vi.useRealTimers();
        vi.restoreAllMocks();
    });

    it('batches 30 flagged cues in 100-cue episode into 1 HTTP call, <= 60 resolver renders, and 0 re-renders on Select All or isLoading toggle', async () => {
        expect(ReviewLineResolver.$$typeof).toBe(Symbol.for('react.memo'));
        const resolverRenderSpy = vi.spyOn(ReviewLineResolver, 'type');

        api.measureConformanceBatch.mockImplementation((_proj, items) =>
            Promise.resolve({
                data: {
                    results: items.map((_, i) => makeConformance(18.5 + (i % 3), false)),
                },
            })
        );

        const cues = makeFlaggedDataset(100, 30);
        const props = makeEditorProps(cues);
        const { rerender } = render(<EditorView {...props} />);

        // Flush batch response and advance past 300ms debounce to verify no per-row calls fire.
        await act(async () => {
            await Promise.resolve();
            await Promise.resolve();
            vi.advanceTimersByTime(500);
        });

        expect(api.measureConformanceBatch).toHaveBeenCalledTimes(1);
        expect(api.measureConformanceBatch.mock.calls[0][1]).toHaveLength(30);
        expect(api.measureConformance).not.toHaveBeenCalled();

        // 30 initial mounts + 30 batch result arrivals = 60 renders (down from 90 baseline)
        expect(resolverRenderSpy.mock.calls.length).toBeLessThanOrEqual(60);
        expect(screen.getAllByText(/Live Conformance:/i)).toHaveLength(30);

        // Select All toggles `selected` on every SubtitleRow -> 0 ReviewLineResolver re-renders
        resolverRenderSpy.mockClear();
        const selectAllCheckbox = screen.getByTitle('Select all visible lines');
        fireEvent.click(selectAllCheckbox);
        expect(resolverRenderSpy).toHaveBeenCalledTimes(0);

        // Toggling isLoading re-renders every SubtitleRow -> 0 ReviewLineResolver re-renders
        rerender(<EditorView {...props} isLoading={true} />);
        expect(resolverRenderSpy).toHaveBeenCalledTimes(0);
        rerender(<EditorView {...props} isLoading={false} />);
        expect(resolverRenderSpy).toHaveBeenCalledTimes(0);
    });

    it('batches 100 flagged cues in 300-cue episode into at most 1 HTTP call', async () => {
        api.measureConformanceBatch.mockImplementation((_proj, items) =>
            Promise.resolve({
                data: {
                    results: items.map(() => makeConformance(15.0, true)),
                },
            })
        );

        const cues = makeFlaggedDataset(300, 100);
        render(<EditorView {...makeEditorProps(cues)} />);

        await act(async () => {
            await Promise.resolve();
            await Promise.resolve();
            vi.advanceTimersByTime(500);
        });

        expect(api.measureConformanceBatch).toHaveBeenCalledTimes(1);
        // EditorView virtualizes the initial JSDOM viewport to 60 rows, so all 60 mounted flagged cues batch in 1 call.
        expect(api.measureConformanceBatch.mock.calls[0][1]).toHaveLength(60);
        expect(api.measureConformance).not.toHaveBeenCalled();
    });

    it('causes 0 dead-state renders on batch request failure and on single-line conformance failure', async () => {
        const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
        const resolverRenderSpy = vi.spyOn(ReviewLineResolver, 'type');

        api.measureConformanceBatch.mockRejectedValueOnce(new Error('500 Server Error'));

        const cues = makeFlaggedDataset(100, 30);
        render(<EditorView {...makeEditorProps(cues)} />);

        expect(resolverRenderSpy).toHaveBeenCalledTimes(30);
        resolverRenderSpy.mockClear();

        await act(async () => {
            await Promise.resolve();
            await Promise.resolve();
            vi.advanceTimersByTime(500);
        });

        expect(api.measureConformanceBatch).toHaveBeenCalledTimes(1);
        expect(api.measureConformance).not.toHaveBeenCalled();
        expect(resolverRenderSpy).toHaveBeenCalledTimes(0);
        expect(errorSpy).toHaveBeenCalledTimes(1);

        // Also verify standalone ReviewLineResolver has 0 extra renders on measureConformance error
        errorSpy.mockClear();
        resolverRenderSpy.mockClear();
        api.measureConformance.mockRejectedValueOnce(new Error('network error'));

        render(
            <ReviewLineResolver
                projectName="Show"
                episodeName="S01E01"
                line={{
                    index: 0,
                    episode: 'S01E01',
                    timecode: '00:00:01,000 --> 00:00:03,000',
                    original: 'Hello',
                    translated: 'Hola',
                }}
            />
        );
        expect(resolverRenderSpy).toHaveBeenCalledTimes(1);
        resolverRenderSpy.mockClear();

        await act(async () => {
            vi.advanceTimersByTime(300);
            await Promise.resolve();
            await Promise.resolve();
        });

        expect(api.measureConformance).toHaveBeenCalledTimes(1);
        expect(resolverRenderSpy).toHaveBeenCalledTimes(0);
        expect(errorSpy).toHaveBeenCalledTimes(1);
    });

    it('runs debounced single-line api.measureConformance with AbortSignal when editing a flagged cue in EditorView', async () => {
        api.measureConformanceBatch.mockResolvedValue({
            data: {
                results: [makeConformance(22.0, false), makeConformance(14.0, true)],
            },
        });

        const singleCalls = [];
        api.measureConformance.mockImplementation((_proj, text, _tc, signal) => {
            let resolve;
            const promise = new Promise((res) => { resolve = res; });
            singleCalls.push({ text, signal, resolve });
            return promise;
        });

        const cues = makeFlaggedDataset(5, 2);
        const { rerender } = render(<EditorView {...makeEditorProps(cues)} />);

        await act(async () => {
            await Promise.resolve();
            await Promise.resolve();
        });

        expect(api.measureConformanceBatch).toHaveBeenCalledTimes(1);
        expect(screen.getByText('22 / 17')).toBeInTheDocument();

        const textareas = screen.getAllByPlaceholderText('Type translation here...');
        expect(textareas).toHaveLength(2);

        // Edit first flagged cue and simulate parent echoing updated data
        fireEvent.change(textareas[0], { target: { value: 'Shorter edit 1' } });
        const updatedCues = cues.map((c, idx) => (idx === 0 ? { ...c, translated: 'Shorter edit 1' } : c));
        rerender(<EditorView {...makeEditorProps(updatedCues)} />);

        // Must NOT trigger another batch call
        expect(api.measureConformanceBatch).toHaveBeenCalledTimes(1);

        // Advance 300ms -> single-line measureConformance fires with AbortSignal
        await act(async () => {
            vi.advanceTimersByTime(300);
        });
        expect(singleCalls).toHaveLength(1);
        expect(singleCalls[0].text).toBe('Shorter edit 1');
        expect(singleCalls[0].signal).toBeInstanceOf(AbortSignal);
        expect(singleCalls[0].signal.aborted).toBe(false);

        // Rapid second edit aborts first in-flight request
        fireEvent.change(textareas[0], { target: { value: 'Shorter' } });
        expect(singleCalls[0].signal.aborted).toBe(true);

        await act(async () => {
            vi.advanceTimersByTime(300);
        });
        expect(singleCalls).toHaveLength(2);
        expect(singleCalls[1].text).toBe('Shorter');

        await act(async () => {
            singleCalls[1].resolve({ data: makeConformance(9.5, true) });
            await Promise.resolve();
        });
        expect(screen.getByText('9.5 / 17')).toBeInTheDocument();
    });

    it('aborts in-flight batch conformance requests on filter change, episode change, and unmount', async () => {
        const signals = [];
        api.measureConformanceBatch.mockImplementation((_proj, _items, signal) => {
            signals.push(signal);
            return new Promise((_res, reject) => {
                signal.addEventListener('abort', () => {
                    const err = new Error('canceled');
                    err.name = 'AbortError';
                    reject(err);
                });
            });
        });

        const cues = makeFlaggedDataset(10, 4);
        const { rerender, unmount } = render(<EditorView {...makeEditorProps(cues)} />);

        expect(signals).toHaveLength(1);
        expect(signals[0].aborted).toBe(false);

        // Changing filter aborts stale batch request and starts a new one for the filtered view
        fireEvent.click(screen.getByRole('button', { name: /Needs Review \(4\)/i }));
        expect(signals[0].aborted).toBe(true);
        expect(signals).toHaveLength(2);
        expect(signals[1].aborted).toBe(false);

        // Changing episode aborts in-flight request and starts a new one for the new episode
        rerender(<EditorView {...makeEditorProps(cues, { episodeName: 'S01E02' })} />);
        expect(signals[1].aborted).toBe(true);
        expect(signals).toHaveLength(3);
        expect(signals[2].aborted).toBe(false);

        // Unmounting aborts the remaining in-flight request
        unmount();
        expect(signals[2].aborted).toBe(true);
    });

    it('skips batch conformance during keystrokes on a non-review cue and batches newly scrolled review cues once', async () => {
        api.measureConformanceBatch.mockImplementation((_proj, items) =>
            Promise.resolve({
                data: {
                    results: items.map(() => makeConformance(15.0, true)),
                },
            })
        );

        // 150 cues: cue 0 is normal, cues 1-2 are flagged (in initial viewport), cue 120 is flagged (below viewport).
        let currentCues = Array.from({ length: 150 }, (_, i) => {
            const flagged = i === 1 || i === 2 || i === 120;
            return {
                id: i + 1,
                timecode: `00:00:${String(i % 55).padStart(2, '0')},000 --> 00:00:${String((i % 55) + 2).padStart(2, '0')},000`,
                original: `Source line ${i + 1}`,
                translated: `Translated line ${i + 1}`,
                needs_review: flagged,
                review_issues: flagged ? 'Conformance: reading speed too high' : null,
            };
        });

        const handlePatchCue = (idx, patch) => {
            const next = currentCues.slice();
            next[idx] = { ...next[idx], ...patch };
            currentCues = next;
            rerender(<EditorView {...makeEditorProps(currentCues, { onPatchCue: handlePatchCue })} />);
        };

        const { container, rerender } = render(
            <EditorView {...makeEditorProps(currentCues, { onPatchCue: handlePatchCue })} />
        );

        const scrollEl = container.querySelector('.overflow-y-auto');
        Object.defineProperty(scrollEl, 'clientHeight', { configurable: true, value: 600 });
        scrollEl.scrollTop = 0;
        fireEvent.scroll(scrollEl);

        await act(async () => {
            await Promise.resolve();
            await Promise.resolve();
        });

        // Initial viewport fetched only the 2 visible flagged cues (id 2, id 3).
        expect(api.measureConformanceBatch).toHaveBeenCalledTimes(1);
        expect(api.measureConformanceBatch.mock.calls[0][1]).toHaveLength(2);

        // 10 consecutive keystrokes on non-review cue 0 must NOT re-trigger batch conformance.
        const cue0Textarea = container.querySelector('textarea[data-cue-idx="0"]');
        expect(cue0Textarea).not.toBeNull();
        for (let k = 1; k <= 10; k++) {
            fireEvent.change(cue0Textarea, { target: { value: `Edited non-review ${k}` } });
        }
        await act(async () => {
            await Promise.resolve();
        });
        expect(api.measureConformanceBatch).toHaveBeenCalledTimes(1);

        // Scrolling cue 120 (flagged, unfetched) into view triggers 1 batch request for just that key.
        scrollEl.scrollTop = 120 * 96 - 200;
        fireEvent.scroll(scrollEl);
        await act(async () => {
            await Promise.resolve();
            await Promise.resolve();
        });

        expect(api.measureConformanceBatch).toHaveBeenCalledTimes(2);
        expect(api.measureConformanceBatch.mock.calls[1][1]).toHaveLength(1);
        expect(api.measureConformanceBatch.mock.calls[1][1][0].text).toBe('Translated line 121');
    });
});
