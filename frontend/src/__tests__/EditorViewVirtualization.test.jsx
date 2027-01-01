import { Profiler } from 'react';
import { render, fireEvent, act } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

let headerRenderCount = 0;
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

vi.mock('../components/ui', async () => {
    const actual = await vi.importActual('../components/ui');
    const OrigPageHeader = actual.PageHeader;
    return {
        ...actual,
        PageHeader: (props) => {
            headerRenderCount += 1;
            return <OrigPageHeader {...props} />;
        },
    };
});

vi.mock('../api', () => ({
    api: {
        getEpisode: vi.fn(),
        getProject: vi.fn(),
        saveEpisode: vi.fn(),
        retranslateLine: vi.fn(),
    },
}));

const jobs = { addJob: vi.fn(), activeJobs: {}, snapshot: null, isLive: () => false };
vi.mock('../context/JobContext', () => ({
    useJobs: () => jobs,
    useJobActions: () => ({ addJob: jobs.addJob }),
    useJobSelector: (selector) => selector(jobs),
    isLiveInSnapshot: () => false,
}));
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

import { api } from '../api';
import EpisodeView from '../components/EpisodeView';
import EditorView from '../components/EditorView';

const makeCues = (count) =>
    Array.from({ length: count }, (_, i) => ({
        id: i + 1,
        timecode: `00:${String(Math.floor(i / 60)).padStart(2, '0')}:${String(i % 60).padStart(2, '0')},000 --> 00:${String(Math.floor((i + 1) / 60)).padStart(2, '0')}:${String((i + 1) % 60).padStart(2, '0')},000`,
        original: `Original line ${i + 1}`,
        translated: `Greek line ${i + 1}`,
        translations: {
            el: `Greek line ${i + 1}`,
            es: `Spanish line ${i + 1}`,
        },
    }));

const flush = () => act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
});

const renderEpisode = (onProfilerRender = null) => {
    const content = (
        <MemoryRouter initialEntries={['/project/Show/episode/E1']}>
            <Routes>
                <Route path="/project/:projectName/episode/:episodeName" element={<EpisodeView />} />
            </Routes>
        </MemoryRouter>
    );
    return render(
        onProfilerRender ? <Profiler id="episode" onRender={onProfilerRender}>{content}</Profiler> : content
    );
};

describe('EditorView viewport virtualization, deferred search, and memoized header', () => {
    const OriginalResizeObserver = global.ResizeObserver;

    beforeEach(() => {
        headerRenderCount = 0;
        rowRenderCount = 0;
        api.getEpisode.mockReset();
        api.getProject.mockReset();
        api.saveEpisode.mockReset();
        api.retranslateLine.mockReset();
        dialogs.confirm.mockReset();
        dialogs.confirm.mockResolvedValue(true);

        api.getEpisode.mockResolvedValue({
            status: 200,
            headers: { etag: 'e1' },
            data: { data: makeCues(1500), metadata: {} },
        });
        api.getProject.mockResolvedValue({
            status: 200,
            data: {
                name: 'Show',
                target_language: 'Greek',
                target_languages: ['Greek', 'Spanish'],
                glossary: { terms: [] },
                episodes: Array.from({ length: 24 }, (_, i) => `E${i + 1}`),
            },
        });
        api.saveEpisode.mockResolvedValue({ data: { etag: 'e2' }, headers: {} });
    });

    afterEach(() => {
        global.ResizeObserver = OriginalResizeObserver;
    });

    it('keeps mounted SubtitleRow and DOM node counts bounded while scrolling across a 1,500-cue episode', () => {
        const cues = makeCues(1500);
        const { container } = render(
            <EditorView
                data={cues}
                glossary={{ terms: [] }}
                project={{ name: 'Show', target_language: 'Greek' }}
                projectName="Show"
                episodeName="E1"
                activeLanguage="Greek"
                onDataUpdate={vi.fn()}
                onSave={vi.fn()}
                isLoading={false}
                dirty={false}
            />
        );

        const scrollEl = container.querySelector('.overflow-y-auto');
        // Zero clientHeight fallback renders bounded initial slice (60 rows), not all 1,500.
        expect(container.querySelectorAll('textarea').length).toBe(60);

        Object.defineProperty(scrollEl, 'clientHeight', { configurable: true, value: 800 });

        // Scroll through top, middle, and bottom of the 1,500-cue episode.
        const scrollPositions = [0, 36000, 72000, 108000, 143200];
        for (const top of scrollPositions) {
            scrollEl.scrollTop = top;
            fireEvent.scroll(scrollEl);

            const mountedTextareas = container.querySelectorAll('textarea');
            expect(mountedTextareas.length).toBeGreaterThan(0);
            expect(mountedTextareas.length).toBeLessThanOrEqual(40);
            expect(container.querySelectorAll('*').length).toBeLessThan(2500);
        }

        // At bottom, early cues are unmounted and top spacer preserves scroll height.
        expect(container.querySelector('textarea[data-cue-idx="0"]')).toBeNull();
        expect(container.querySelector('textarea[data-cue-idx="1499"]')).not.toBeNull();
        const topSpacer = container.querySelector('[data-virtual-spacer="top"]');
        expect(topSpacer).not.toBeNull();
        expect(parseFloat(topSpacer.style.height)).toBeGreaterThan(100000);

        // Scrolling back to top unmounts bottom cues and restores cue 0.
        scrollEl.scrollTop = 0;
        fireEvent.scroll(scrollEl);
        expect(container.querySelector('textarea[data-cue-idx="0"]')).not.toBeNull();
        expect(container.querySelector('textarea[data-cue-idx="1499"]')).toBeNull();
        const bottomSpacer = container.querySelector('[data-virtual-spacer="bottom"]');
        expect(bottomSpacer).not.toBeNull();
        expect(parseFloat(bottomSpacer.style.height)).toBeGreaterThan(100000);
    }, 15000);

    it('dynamically updates virtualized spacer heights when ResizeObserver reports a taller row', () => {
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

        const cues = makeCues(100);
        const { container } = render(
            <EditorView
                data={cues}
                glossary={{ terms: [] }}
                project={{ name: 'Show', target_language: 'Greek' }}
                projectName="Show"
                episodeName="E1"
                activeLanguage="Greek"
                onDataUpdate={vi.fn()}
                onSave={vi.fn()}
                isLoading={false}
                dirty={false}
            />
        );

        const scrollEl = container.querySelector('.overflow-y-auto');
        Object.defineProperty(scrollEl, 'clientHeight', { configurable: true, value: 400 });
        scrollEl.scrollTop = 0;
        fireEvent.scroll(scrollEl);

        const row0 = container.querySelector('[data-cue-idx="0"]');
        expect(row0).not.toBeNull();

        // Scroll to bottom to inspect top spacer height before and after row 0 measurement.
        const rowObserver = observers.find((obs) => obs.elements.has(row0));
        expect(rowObserver).toBeDefined();

        // Simulate row 0 expanding to 296px (+200px over 96px estimate).
        act(() => {
            rowObserver.cb([{ target: row0, borderBoxSize: [{ blockSize: 296 }] }]);
        });

        // Scroll past row 0 so row 0 is folded into the top spacer.
        scrollEl.scrollTop = 4800;
        fireEvent.scroll(scrollEl);
        const topSpacerAfter = container.querySelector('[data-virtual-spacer="top"]');
        expect(topSpacerAfter).not.toBeNull();
        // With row 0 at 296px (+200px vs 96px), the top spacer height must reflect the measured height (not a multiple of 96).
        const spacerHeight = parseFloat(topSpacerAfter.style.height);
        expect((spacerHeight - 200) % 96).toBe(0);
    });

    it('supports Ctrl+Enter and Cmd+Enter save-and-focus navigation across virtualized window boundaries', () => {
        const onSave = vi.fn();
        const cues = makeCues(200);
        const { container } = render(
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

        const scrollEl = container.querySelector('.overflow-y-auto');
        Object.defineProperty(scrollEl, 'clientHeight', { configurable: true, value: 400 });
        scrollEl.scrollTop = 0;
        fireEvent.scroll(scrollEl);

        const initialTextareas = container.querySelectorAll('textarea');
        const lastMounted = initialTextareas[initialTextareas.length - 1];
        const lastMountedIdx = Number(lastMounted.getAttribute('data-cue-idx'));
        const nextIdx = lastMountedIdx + 1;

        // Confirm the next cue sits outside the currently mounted window.
        expect(container.querySelector(`textarea[data-cue-idx="${nextIdx}"]`)).toBeNull();

        lastMounted.focus();
        expect(document.activeElement).toBe(lastMounted);

        fireEvent.keyDown(lastMounted, { key: 'Enter', ctrlKey: true });

        expect(onSave).toHaveBeenCalledTimes(1);
        const newlyMountedNext = container.querySelector(`textarea[data-cue-idx="${nextIdx}"]`);
        expect(newlyMountedNext).not.toBeNull();
        expect(document.activeElement).toBe(newlyMountedNext);

        // Verify Cmd+Enter advances from the newly focused cue as well.
        fireEvent.keyDown(newlyMountedNext, { key: 'Enter', metaKey: true });
        expect(onSave).toHaveBeenCalledTimes(2);
        const afterNext = container.querySelector(`textarea[data-cue-idx="${nextIdx + 1}"]`);
        expect(afterNext).not.toBeNull();
        expect(document.activeElement).toBe(afterNext);
    });

    it('resets scroll position in search and filter handlers without a duplicate post-render reset commit', () => {
        const cues = makeCues(500);
        cues[10] = { ...cues[10], is_edited: true };
        let commitCount = 0;
        const { container } = render(
            <Profiler id="editor-search" onRender={() => { commitCount += 1; }}>
                <EditorView
                    data={cues}
                    glossary={{ terms: [] }}
                    project={{ name: 'Show', target_language: 'Greek' }}
                    projectName="Show"
                    episodeName="E1"
                    activeLanguage="Greek"
                    onDataUpdate={vi.fn()}
                    onSave={vi.fn()}
                    isLoading={false}
                    dirty={false}
                />
            </Profiler>
        );

        const scrollEl = container.querySelector('.overflow-y-auto');
        Object.defineProperty(scrollEl, 'clientHeight', { configurable: true, value: 600 });
        scrollEl.scrollTop = 20000;
        fireEvent.scroll(scrollEl);
        expect(scrollEl.scrollTop).toBe(20000);

        // Switching filter status while scrolled deep resets scrollTop in the same single commit.
        const editedBtn = Array.from(container.querySelectorAll('button')).find((b) => b.textContent.includes('Edited (1)'));
        expect(editedBtn).toBeDefined();
        commitCount = 0;
        fireEvent.click(editedBtn);
        expect(scrollEl.scrollTop).toBe(0);
        expect(commitCount).toBe(1);
        expect(container.querySelectorAll('textarea')).toHaveLength(1);

        // Switch back to All and scroll deep again, then type a search query.
        const allBtn = Array.from(container.querySelectorAll('button')).find((b) => b.textContent.includes('All (500)'));
        fireEvent.click(allBtn);
        scrollEl.scrollTop = 20000;
        fireEvent.scroll(scrollEl);
        expect(scrollEl.scrollTop).toBe(20000);

        const searchInput = container.querySelector('input[type="text"]');
        fireEvent.change(searchInput, { target: { value: 'Original line 499' } });
        expect(searchInput.value).toBe('Original line 499');
        expect(scrollEl.scrollTop).toBe(0);
        const matchingTextareas = container.querySelectorAll('textarea');
        expect(matchingTextareas).toHaveLength(1);
        expect(matchingTextareas[0].value).toBe('Greek line 499');
    });

    it('renders zero EpisodeJobHeader re-renders on cue typing and patches only the edited cue', async () => {
        const initialCues = makeCues(1500);
        api.getEpisode.mockResolvedValue({
            status: 200,
            headers: { etag: 'e1' },
            data: { data: initialCues, metadata: {} },
        });

        const { container } = renderEpisode();
        await flush();

        const scrollEl = container.querySelector('.overflow-y-auto');
        Object.defineProperty(scrollEl, 'clientHeight', { configurable: true, value: 800 });
        scrollEl.scrollTop = 0;
        fireEvent.scroll(scrollEl);

        const firstTextarea = container.querySelector('textarea[data-cue-idx="0"]');
        expect(firstTextarea).not.toBeNull();

        headerRenderCount = 0;
        rowRenderCount = 0;

        for (let k = 1; k <= 5; k++) {
            fireEvent.change(firstTextarea, { target: { value: `Greek line 1 edit ${k}` } });
        }

        // Zero EpisodeJobHeader re-renders because header summary values did not change.
        expect(headerRenderCount).toBe(0);
        // Only the edited SubtitleRow re-rendered once per keystroke.
        expect(rowRenderCount).toBe(5);

        const saveBtn = Array.from(container.querySelectorAll('button')).find((b) => b.textContent.includes('Save changes'));
        await act(async () => {
            fireEvent.click(saveBtn);
        });
        await flush();

        const savedPayload = api.saveEpisode.mock.calls[0][2];
        expect(savedPayload[0]).not.toBe(initialCues[0]);
        expect(savedPayload[0].translated).toBe('Greek line 1 edit 5');
        expect(savedPayload[0].translations.el).toBe('Greek line 1 edit 5');
        expect(savedPayload[1]).toBe(initialCues[1]);
        expect(savedPayload[1499]).toBe(initialCues[1499]);
    }, 15000);

    it('triggers 0 Float64Array offset rebuilds and 0 unchanged-cue .toLowerCase() scans across 10 keystrokes with active search (1,500 cues)', () => {
        const OriginalFloat64Array = global.Float64Array;
        let float64AllocCount = 0;
        const TrackedFloat64Array = new Proxy(OriginalFloat64Array, {
            construct(target, args, newTarget) {
                float64AllocCount += 1;
                return Reflect.construct(target, args, newTarget);
            },
        });
        global.Float64Array = TrackedFloat64Array;

        const origToLowerCase = String.prototype.toLowerCase;
        let unchangedCueLowerCalls = 0;
        let editedCueStaticLowerCalls = 0;
        let editedCueTranslatedLowerCalls = 0;
        const lowerSpy = vi.spyOn(String.prototype, 'toLowerCase').mockImplementation(function trackedToLower() {
            const str = String(this);
            if (str.startsWith('Original line 1') && str === 'Original line 1') {
                editedCueStaticLowerCalls += 1;
            } else if (str.startsWith('Original line ') || str.startsWith('Greek line ')) {
                if (str.startsWith('Greek line 1 edit ')) {
                    editedCueTranslatedLowerCalls += 1;
                } else {
                    unchangedCueLowerCalls += 1;
                }
            } else if (str.includes('-->')) {
                if (str.startsWith('00:00:00,000')) {
                    editedCueStaticLowerCalls += 1;
                } else {
                    unchangedCueLowerCalls += 1;
                }
            }
            return origToLowerCase.call(this);
        });

        try {
            const cues = makeCues(1500);
            let currentCues = cues;
            const handlePatchCue = (idx, patch) => {
                const next = currentCues.slice();
                next[idx] = { ...next[idx], ...patch };
                currentCues = next;
                rerender(
                    <EditorView
                        data={currentCues}
                        glossary={{ terms: [] }}
                        project={{ name: 'Show', target_language: 'Greek' }}
                        projectName="Show"
                        episodeName="E1"
                        activeLanguage="Greek"
                        onPatchCue={handlePatchCue}
                        onDataUpdate={vi.fn()}
                        onSave={vi.fn()}
                        isLoading={false}
                        dirty={true}
                    />
                );
            };

            const { container, rerender } = render(
                <EditorView
                    data={currentCues}
                    glossary={{ terms: [] }}
                    project={{ name: 'Show', target_language: 'Greek' }}
                    projectName="Show"
                    episodeName="E1"
                    activeLanguage="Greek"
                    onPatchCue={handlePatchCue}
                    onDataUpdate={vi.fn()}
                    onSave={vi.fn()}
                    isLoading={false}
                    dirty={false}
                />
            );

            // Activate a search query that matches all 1,500 cues via translated text.
            const searchInput = container.querySelector('input[type="text"]');
            fireEvent.change(searchInput, { target: { value: 'Greek line' } });

            const firstTextarea = container.querySelector('textarea[data-cue-idx="0"]');
            expect(firstTextarea).not.toBeNull();

            // Reset counters after initial mount + search setup.
            float64AllocCount = 0;
            unchangedCueLowerCalls = 0;
            editedCueStaticLowerCalls = 0;
            editedCueTranslatedLowerCalls = 0;

            for (let k = 1; k <= 10; k++) {
                fireEvent.change(firstTextarea, { target: { value: `Greek line 1 edit ${k}` } });
            }

            // 0 virtualizer Float64Array offset rebuilds when visible row keys stay identical.
            expect(float64AllocCount).toBe(0);
            // Active search keystrokes do 0 .toLowerCase() scans across unchanged cues and 0 on cached original/timecode.
            expect(unchangedCueLowerCalls).toBe(0);
            expect(editedCueStaticLowerCalls).toBe(0);
            expect(editedCueTranslatedLowerCalls).toBe(10);
            // Edited count accurately reflects cue 0 becoming edited.
            const editedBtn = Array.from(container.querySelectorAll('button')).find((b) => b.textContent.includes('Edited (1)'));
            expect(editedBtn).toBeDefined();
        } finally {
            global.Float64Array = OriginalFloat64Array;
            lowerSpy.mockRestore();
        }
    });

    it('updates visibleRows, counts, and virtualizer offsets when an edit changes filter or search membership', () => {
        const OriginalFloat64Array = global.Float64Array;
        let float64AllocCount = 0;
        const TrackedFloat64Array = new Proxy(OriginalFloat64Array, {
            construct(target, args, newTarget) {
                float64AllocCount += 1;
                return Reflect.construct(target, args, newTarget);
            },
        });
        global.Float64Array = TrackedFloat64Array;

        try {
            let currentCues = [
                { id: 1, timecode: '00:00:01,000 --> 00:00:02,000', original: 'Alpha', translated: '' },
                { id: 2, timecode: '00:00:02,000 --> 00:00:03,000', original: 'Beta', translated: '' },
                { id: 3, timecode: '00:00:03,000 --> 00:00:04,000', original: 'Gamma', translated: 'MatchWord' },
            ];

            const handlePatchCue = (idx, patch) => {
                const next = currentCues.slice();
                next[idx] = { ...next[idx], ...patch };
                currentCues = next;
                rerender(
                    <EditorView
                        data={currentCues}
                        glossary={{ terms: [] }}
                        project={{ name: 'Show', target_language: 'Greek' }}
                        projectName="Show"
                        episodeName="E1"
                        activeLanguage="Greek"
                        onPatchCue={handlePatchCue}
                        onDataUpdate={vi.fn()}
                        onSave={vi.fn()}
                        isLoading={false}
                        dirty={true}
                    />
                );
            };

            const { container, rerender } = render(
                <EditorView
                    data={currentCues}
                    glossary={{ terms: [] }}
                    project={{ name: 'Show', target_language: 'Greek' }}
                    projectName="Show"
                    episodeName="E1"
                    activeLanguage="Greek"
                    onPatchCue={handlePatchCue}
                    onDataUpdate={vi.fn()}
                    onSave={vi.fn()}
                    isLoading={false}
                    dirty={false}
                />
            );

            // Filter to Untranslated (2 cues: id 1 and id 2).
            const untranslatedBtn = Array.from(container.querySelectorAll('button')).find((b) => b.textContent.includes('Untranslated (2)'));
            expect(untranslatedBtn).toBeDefined();
            fireEvent.click(untranslatedBtn);
            expect(container.querySelectorAll('textarea')).toHaveLength(2);

            float64AllocCount = 0;
            // Translate cue 0 -> it leaves Untranslated filter, counts update to Untranslated (1) & Edited (1), offsets rebuild.
            const cue0Textarea = container.querySelector('textarea[data-cue-idx="0"]');
            fireEvent.change(cue0Textarea, { target: { value: 'Translated Alpha' } });

            expect(container.querySelectorAll('textarea')).toHaveLength(1);
            expect(container.querySelector('textarea[data-cue-idx="1"]')).not.toBeNull();
            expect(Array.from(container.querySelectorAll('button')).some((b) => b.textContent.includes('Untranslated (1)'))).toBe(true);
            expect(Array.from(container.querySelectorAll('button')).some((b) => b.textContent.includes('Edited (1)'))).toBe(true);
            expect(float64AllocCount).toBeGreaterThan(0);

            // Switch to All + search for 'MatchWord' -> only cue 2 matches.
            const allBtn = Array.from(container.querySelectorAll('button')).find((b) => b.textContent.includes('All (3)'));
            fireEvent.click(allBtn);
            const searchInput = container.querySelector('input[type="text"]');
            fireEvent.change(searchInput, { target: { value: 'MatchWord' } });
            expect(container.querySelectorAll('textarea')).toHaveLength(1);
            expect(container.querySelector('textarea[data-cue-idx="2"]')).not.toBeNull();

            // Edit cue 2 so it no longer matches 'MatchWord' -> visible list becomes empty and offsets rebuild.
            float64AllocCount = 0;
            const cue2Textarea = container.querySelector('textarea[data-cue-idx="2"]');
            fireEvent.change(cue2Textarea, { target: { value: 'Different' } });
            expect(container.querySelectorAll('textarea')).toHaveLength(0);
            expect(float64AllocCount).toBeGreaterThan(0);
        } finally {
            global.Float64Array = OriginalFloat64Array;
        }
    });
});

describe('projecting one edited cue (#631)', () => {
    const LANGS = ['Greek', 'Spanish'];
    let reads;     // cue index -> how often its translations were looked at

    // Cues that count the looks at them; an edited cue is a plain copy.
    const countedCues = (count, over = () => ({})) => makeCues(count).map((cue, i) => {
        const { translations, ...rest } = { ...cue, ...over(i) };
        return { ...rest, get translations() { reads.set(i, (reads.get(i) || 0) + 1); return translations; } };
    });
    const serve = (cues) => {
        api.getEpisode.mockResolvedValue({ status: 200, headers: { etag: 'e1' }, data: { data: cues, metadata: {} } });
        api.getProject.mockResolvedValue({ status: 200, data: { name: 'Show', target_language: 'Greek', target_languages: LANGS, glossary: { terms: [] }, episodes: ['E1'] } });
    };
    const type = (container, index, value) => fireEvent.change(container.querySelector(`textarea[data-cue-idx="${index}"]`), { target: { value } });
    const button = (container, text) => Array.from(container.querySelectorAll('button')).find(b => b.textContent.includes(text));

    beforeEach(() => {
        reads = new Map();
        dialogs.confirm.mockResolvedValue(true);
    });

    it.each([['Greek', 'el'], ['Spanish', 'es']])('looks at no other cue while typing (%s)', async (language) => {
        serve(countedCues(800));
        const { container } = renderEpisode();
        await flush();
        if (language !== 'Greek') {
            fireEvent.change(Array.from(container.querySelectorAll('select')).find(s => s.value === 'Greek'), { target: { value: language } });
            await flush();
            expect(container.querySelector('textarea[data-cue-idx="0"]').value).toBe('Spanish line 1');
        }
        type(container, 0, 'x');     // from here on cue 0 is a plain copy
        reads.clear();
        for (let i = 1; i <= 10; i += 1) type(container, 0, `text ${i}`);
        expect([...reads.keys()]).toEqual([]);
        expect(container.querySelector('textarea[data-cue-idx="0"]').value).toBe('text 10');
        expect(container.querySelector('textarea[data-cue-idx="1"]').value).toBe(`${language} line 2`);
    });

    it('keeps the counts right as lines are emptied and filled, one by one and together', async () => {
        const translatable = (i) => (i === 3 ? { translatable: false } : {});
        serve(countedCues(6, translatable));
        const { container } = renderEpisode();
        await flush();
        const counts = () => ['All', 'Untranslated', 'Edited'].map(l => Number(button(container, `${l} (`).textContent.match(/\((\d+)\)/)[1]));
        const header = () => Array.from(container.querySelectorAll('button:not([data-retranslate-btn])'))
            .map(b => b.textContent.trim()).find(t => t === 'Translate' || t === 'Retranslate');
        expect(counts()).toEqual([6, 0, 0]);
        expect(header()).toBe('Retranslate');

        type(container, 0, '');
        expect(counts()).toEqual([6, 1, 1]);
        act(() => {                    // two edits in one render
            type(container, 1, '');
            type(container, 2, '');
        });
        expect(counts()[1]).toBe(3);
        expect(header()).toBe('Translate');
        act(() => {
            [0, 1, 2].forEach(i => type(container, i, `again ${i}`));
        });
        expect(counts()[1]).toBe(0);
        expect([0, 1, 2].map(i => container.querySelector(`textarea[data-cue-idx="${i}"]`).value)).toEqual(['again 0', 'again 1', 'again 2']);
    });

    it('projects every cue again for another language, with the edits made before', async () => {
        serve(countedCues(5));
        const { container } = renderEpisode();
        await flush();
        const values = () => Array.from(container.querySelectorAll('textarea[data-cue-idx]')).map(t => t.value);
        const pick = async (from, to) => {
            fireEvent.change(Array.from(container.querySelectorAll('select')).find(s => s.value === from), { target: { value: to } });
            await flush();
        };
        type(container, 1, 'greek edit');
        await pick('Greek', 'Spanish');
        expect(values()).toEqual([1, 2, 3, 4, 5].map(i => `Spanish line ${i}`));
        type(container, 2, 'spanish edit');
        await pick('Spanish', 'Greek');
        expect(values()).toEqual(['Greek line 1', 'greek edit', 'Greek line 3', 'Greek line 4', 'Greek line 5']);
        await pick('Greek', 'Spanish');
        expect(values()[2]).toBe('spanish edit');
    });

    describe('the hint EditorView gets', () => {
        const COUNT = 600;
        let touched;
        // A cue list that notes which cues are looked at.
        const watched = (cues) => new Proxy(cues, {
            get(target, key, receiver) {
                if (typeof key === 'string' && /^\d+$/.test(key)) touched.add(Number(key));
                return Reflect.get(target, key, receiver);
            },
        });
        const view = (data, dataChange) => (
            <EditorView data={data} dataChange={dataChange} glossary={NO_TERMS} project={PROJECT} projectName="Show" episodeName="E1"
                activeLanguage="Greek" onPatchCue={noop} onDataUpdate={noop} onSave={noop} isLoading={false} dirty={false} />
        );
        const NO_TERMS = { terms: [] };
        const PROJECT = { name: 'Show', target_language: 'Greek' };
        const noop = () => {};
        const edit = (base) => {
            const next = base.slice();
            next[5] = { ...next[5], translated: '' };
            return next;
        };

        it.each([
            ['names the edited cue: only the rows shown are looked at', (base, data) => ({ base, data, indices: [5] }), false],
            ['is missing: every cue is compared', () => null, true],
            ['is about another list: every cue is compared', (base) => ({ base, data: base, indices: [1] }), true],
        ])('%s', (_name, hint, everyCue) => {
            touched = new Set();
            const plain = makeCues(COUNT);
            const base = watched(plain);
            const { container, rerender } = render(view(base, null));
            touched.clear();
            const data = watched(edit(plain));
            rerender(view(data, hint(base, data)));
            expect(touched.has(COUNT - 1)).toBe(everyCue);
            expect(button(container, 'Untranslated (1)')).toBeDefined();
            expect(container.querySelector('textarea[data-cue-idx="5"]').value).toBe('');
        });
    });
});
