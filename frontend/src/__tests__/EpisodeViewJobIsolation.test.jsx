import { Profiler, createContext, useContext, useState } from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

let editorRenderCount = 0;
let rowRenderCount = 0;

vi.mock('lucide-react', async () => {
    const actual = await vi.importActual('lucide-react');
    const OrigSearch = actual.Search;
    const OrigRefreshCw = actual.RefreshCw;
    return {
        ...actual,
        Search: (props) => {
            editorRenderCount += 1;
            return <OrigSearch {...props} />;
        },
        RefreshCw: (props) => {
            rowRenderCount += 1;
            return <OrigRefreshCw {...props} />;
        },
    };
});

vi.mock('../api', () => ({
    api: {
        getActivity: vi.fn(),
        getJob: vi.fn(),
        cancelJob: vi.fn(() => Promise.resolve({ data: {} })),
        getEvents: vi.fn(() => Promise.resolve({ data: { events: [], latest_id: 0 } })),
        getWsTicket: vi.fn(() => Promise.resolve({ data: { ticket: 'tok' } })),
        getEpisode: vi.fn(),
        getProject: vi.fn(),
        saveEpisode: vi.fn(),
        fixConsistency: vi.fn(),
    },
}));

const TestJobContext = createContext(null);
vi.mock('../context/JobContext', async () => {
    const actual = await vi.importActual('../context/JobContext');
    return {
        ...actual,
        useJobs: () => {
            const testCtx = useContext(TestJobContext);
            if (testCtx) return testCtx;
            // eslint-disable-next-line react-hooks/rules-of-hooks
            return actual.useJobs();
        },
        useJobActions: () => {
            const testCtx = useContext(TestJobContext);
            if (testCtx) return { addJob: testCtx.addJob };
            // eslint-disable-next-line react-hooks/rules-of-hooks
            return actual.useJobActions();
        },
        useJobSelector: (selector, isEqual) => {
            const testCtx = useContext(TestJobContext);
            if (testCtx) {
                return selector({
                    activeJobs: testCtx.activeJobs || {},
                    snapshot: testCtx.snapshot ?? testCtx.isLive ?? null,
                });
            }
            // eslint-disable-next-line react-hooks/rules-of-hooks
            return actual.useJobSelector(selector, isEqual);
        },
        isLiveInSnapshot: (snapshot, project, episode) => {
            if (typeof snapshot === 'function') {
                return snapshot(project, episode);
            }
            return actual.isLiveInSnapshot(snapshot, project, episode);
        },
    };
});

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
import { JobProvider } from '../context/JobContext';
import EpisodeView from '../components/EpisodeView';

class MockWebSocket {
    static OPEN = 1;
    static CLOSED = 3;
    static instances = [];

    constructor(url) {
        this.url = url;
        this.readyState = 0;
        MockWebSocket.instances.push(this);
    }

    open() {
        this.readyState = MockWebSocket.OPEN;
        this.onopen?.();
    }

    send() {}

    close() {
        this.readyState = MockWebSocket.CLOSED;
        this.onclose?.();
    }
}

const makeSnapshot = (over = {}) => ({
    ts: 1,
    jobs: [],
    queue: [],
    runner: {
        status: 'running',
        running: true,
        paused: false,
        message: '',
        lanes: [],
        config: { engine: 'antigravity' },
    },
    worker: { paused: false, pending: 0, running: 0 },
    summary: { pending: 0, running: 0, completed: 0, failed: 0 },
    translation_engine: 'agent',
    ...over,
});

const advanceTick = async (ms = 0) => {
    await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
        await Promise.resolve();
        await Promise.resolve();
    });
};

const makeCues = (count = 5, prefix = 'Greek') =>
    Array.from({ length: count }, (_, i) => ({
        id: i + 1,
        timecode: `00:00:0${i},000 --> 00:00:0${i + 1},000`,
        original: `Original ${i + 1}`,
        translated: `${prefix} ${i + 1}`,
        translations: { el: `${prefix} ${i + 1}` },
    }));

const flush = () => act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
});

let pushJobState = null;

function TestJobProvider({ initial, children }) {
    const [state, setState] = useState(initial);
    pushJobState = setState;
    return <TestJobContext.Provider value={state}>{children}</TestJobContext.Provider>;
}

const renderEpisodeWithJobs = (initialJobs) =>
    render(
        <TestJobProvider initial={initialJobs}>
            <MemoryRouter initialEntries={['/project/Show/episode/E1']}>
                <Routes>
                    <Route path="/project/:projectName/episode/:episodeName" element={<EpisodeView />} />
                </Routes>
            </MemoryRouter>
        </TestJobProvider>
    );

describe('EpisodeView job isolation and EditorView memoization', () => {
    beforeEach(() => {
        editorRenderCount = 0;
        rowRenderCount = 0;
        pushJobState = null;
        api.getEpisode.mockReset();
        api.getProject.mockReset();
        api.saveEpisode.mockReset();
        api.getActivity.mockReset();
        api.getActivity.mockResolvedValue({ status: 200, data: makeSnapshot() });
        api.getEvents.mockResolvedValue({ status: 200, data: { events: [], latest_id: 0 } });
        api.getWsTicket.mockResolvedValue({ status: 200, data: { ticket: 'tok' } });
        MockWebSocket.instances = [];
        localStorage.clear();
        toast.info.mockReset();
        toast.success.mockReset();
        toast.error.mockReset();

        api.getEpisode.mockResolvedValue({
            status: 200,
            headers: { etag: 'e1' },
            data: { data: makeCues(5), metadata: {} },
        });
        api.getProject.mockResolvedValue({
            status: 200,
            data: {
                name: 'Show',
                target_language: 'Greek',
                glossary: { terms: [] },
                episodes: [],
            },
        });
    });

    afterEach(() => {
        vi.unstubAllGlobals();
        vi.useRealTimers();
        vi.restoreAllMocks();
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
    });

    it('skips EditorView and SubtitleRow re-renders on unrelated JobContext ticks', async () => {
        const addJob = vi.fn();
        renderEpisodeWithJobs({
            addJob,
            activeJobs: {},
            isLive: () => false,
        });
        await flush();

        expect(editorRenderCount).toBeGreaterThanOrEqual(1);
        expect(rowRenderCount).toBeGreaterThanOrEqual(5);

        editorRenderCount = 0;
        rowRenderCount = 0;

        // Emit multiple unrelated 5s JobContext ticks with fresh object/function references.
        for (let tick = 1; tick <= 3; tick++) {
            await act(async () => {
                pushJobState({
                    addJob,
                    activeJobs: {
                        [`other-${tick}`]: {
                            id: `other-${tick}`,
                            status: 'running',
                            type: 'translate_episode',
                            progress: tick * 20,
                            message: `Translating OtherShow E9 (${tick * 20}%)`,
                            metadata: { projectId: 'OtherShow', episodeName: 'E9' },
                        },
                    },
                    isLive: (p, ep) => p === 'OtherShow' && ep === 'E9',
                });
            });
        }

        await act(async () => {
            pushJobState({
                addJob,
                activeJobs: {
                    'other-done': {
                        id: 'other-done',
                        status: 'completed',
                        type: 'translate_episode',
                        metadata: { projectId: 'OtherShow', episodeName: 'E9' },
                    },
                },
                isLive: () => false,
            });
        });

        expect(editorRenderCount).toBe(0);
        expect(rowRenderCount).toBe(0);
        expect(api.getEpisode).toHaveBeenCalledTimes(1);
    });

    it('shows progress bar, polls while isLive is true, and reloads when an active episode job completes', async () => {
        vi.useFakeTimers();
        const addJob = vi.fn();
        api.getEpisode
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'e1' }, data: { data: makeCues(2, 'Initial'), metadata: {} } })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'e2' }, data: { data: makeCues(2, 'Partial 1'), metadata: {} } })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'e3' }, data: { data: makeCues(2, 'Partial 2'), metadata: {} } })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'e4' }, data: { data: makeCues(2, 'Final'), metadata: {} } });

        renderEpisodeWithJobs({
            addJob,
            activeJobs: {},
            isLive: () => false,
        });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // Start a job targeting this open episode (usePoll runs immediately when enabled becomes true).
        await act(async () => {
            pushJobState({
                addJob,
                activeJobs: {
                    'job-e1': {
                        id: 'job-e1',
                        status: 'running',
                        type: 'translate_episode',
                        progress: 42,
                        message: 'Translating batch 2/5...',
                        metadata: { projectId: 'Show', episodeName: 'E1' },
                    },
                },
                isLive: (p, ep) => p === 'Show' && ep === 'E1',
            });
        });
        await flush();

        expect(screen.getByRole('status')).toBeInTheDocument();
        expect(screen.getByText('Translating batch 2/5...')).toBeInTheDocument();
        expect(screen.getByText('42%')).toBeInTheDocument();
        expect(api.getEpisode).toHaveBeenCalledTimes(2);

        // 3s live poll fires while isLive is true.
        await act(async () => {
            await vi.advanceTimersByTimeAsync(3000);
        });
        await flush();
        expect(api.getEpisode).toHaveBeenCalledTimes(3);
        const textareasDuringPoll = screen.getAllByRole('textbox').filter(el => el.tagName === 'TEXTAREA');
        expect(textareasDuringPoll[0]).toHaveValue('Partial 2 1');

        // Job finishes -> triggers authoritative reload.
        await act(async () => {
            pushJobState({
                addJob,
                activeJobs: {
                    'job-e1': {
                        id: 'job-e1',
                        status: 'completed',
                        type: 'translate_episode',
                        progress: 100,
                        metadata: { projectId: 'Show', episodeName: 'E1' },
                    },
                },
                isLive: () => false,
            });
        });
        await flush();

        expect(api.getEpisode).toHaveBeenCalledTimes(4);
        const textareasAfterDone = screen.getAllByRole('textbox').filter(el => el.tagName === 'TEXTAREA');
        expect(textareasAfterDone[0]).toHaveValue('Final 1');
    });

    it('toasts instead of reloading when a job for the open episode completes with unsaved edits', async () => {
        const addJob = vi.fn();
        renderEpisodeWithJobs({
            addJob,
            activeJobs: {},
            isLive: () => false,
        });
        await flush();

        const textareas = screen.getAllByRole('textbox').filter(el => el.tagName === 'TEXTAREA');
        fireEvent.change(textareas[0], { target: { value: 'My unsaved edit' } });

        await act(async () => {
            pushJobState({
                addJob,
                activeJobs: {
                    'job-e1-dirty': {
                        id: 'job-e1-dirty',
                        status: 'completed',
                        type: 'translate_episode',
                        metadata: { projectId: 'Show', episodeName: 'E1' },
                    },
                },
                isLive: () => false,
            });
        });
        await flush();

        expect(toast.info).toHaveBeenCalledWith('Translation finished. Save your changes to load the new translation.');
        expect(api.getEpisode).toHaveBeenCalledTimes(1);
        expect(textareas[0]).toHaveValue('My unsaved edit');
    });

    it('produces 0 Profiler commits and 0 <option> reconciliations across 10 unrelated 5-second ticks on a 250-episode show under JobProvider', async () => {
        vi.useFakeTimers();
        vi.stubGlobal('WebSocket', MockWebSocket);

        const episodes = Array.from({ length: 250 }, (_, i) => ({
            name: `S01E${String(i + 1).padStart(3, '0')}`,
        }));
        api.getProject.mockResolvedValue({
            status: 200,
            data: {
                name: 'LongAnime',
                target_language: 'Greek',
                glossary: { terms: [] },
                episodes,
            },
        });
        api.getEpisode.mockResolvedValue({
            status: 200,
            headers: { etag: 'e1' },
            data: { data: makeCues(5), metadata: {} },
        });

        let tickNum = 0;
        api.getActivity.mockImplementation(() => {
            tickNum += 1;
            return Promise.resolve({
                status: 200,
                data: makeSnapshot({
                    ts: tickNum,
                    jobs: [
                        {
                            id: 'other-show-job',
                            type: 'translate_episode',
                            project: 'OtherShow',
                            episode: 'S02E05',
                            status: 'running',
                            progress: (tickNum * 9) % 100,
                            message: `Translating OtherShow tick ${tickNum}`,
                        },
                    ],
                }),
            });
        });

        let profilerCommits = 0;
        const onRender = () => {
            profilerCommits += 1;
        };

        render(
            <JobProvider>
                <Profiler id="EpisodeView-250" onRender={onRender}>
                    <MemoryRouter initialEntries={['/project/LongAnime/episode/S01E001']}>
                        <Routes>
                            <Route path="/project/:projectName/episode/:episodeName" element={<EpisodeView />} />
                        </Routes>
                    </MemoryRouter>
                </Profiler>
            </JobProvider>,
        );

        await advanceTick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await advanceTick(100);

        expect(screen.getAllByRole('option')).toHaveLength(250);

        const episodesMapSpy = vi.spyOn(episodes, 'map');
        profilerCommits = 0;
        editorRenderCount = 0;
        rowRenderCount = 0;
        const activityCallsBefore = api.getActivity.mock.calls.length;

        for (let i = 0; i < 10; i += 1) {
            await advanceTick(5000);
        }

        expect(api.getActivity.mock.calls.length - activityCallsBefore).toBeGreaterThanOrEqual(10);
        expect(profilerCommits).toBe(0);
        expect(episodesMapSpy).toHaveBeenCalledTimes(0);
        expect(editorRenderCount).toBe(0);
        expect(rowRenderCount).toBe(0);
    });

    it('does not show a progress banner or disable actions on LongAnime/S01E001 when OtherShow/S01E001 has a running job', async () => {
        vi.useFakeTimers();
        vi.stubGlobal('WebSocket', MockWebSocket);

        api.getProject.mockResolvedValue({
            status: 200,
            data: {
                name: 'LongAnime',
                target_language: 'Greek',
                glossary: { terms: [] },
                episodes: [{ name: 'S01E001' }, { name: 'S01E002' }],
            },
        });
        api.getEpisode.mockResolvedValue({
            status: 200,
            headers: { etag: 'e1' },
            data: { data: makeCues(3), metadata: {} },
        });

        let currentSnapshot = makeSnapshot({
            ts: 1,
            jobs: [
                {
                    id: 'other-s01e001',
                    type: 'translate_episode',
                    project: 'OtherShow',
                    episode: 'S01E001',
                    status: 'running',
                    progress: 64,
                    message: 'Translating OtherShow S01E001...',
                },
            ],
        });
        api.getActivity.mockImplementation(() => Promise.resolve({ status: 200, data: currentSnapshot }));

        render(
            <JobProvider>
                <MemoryRouter initialEntries={['/project/LongAnime/episode/S01E001']}>
                    <Routes>
                        <Route path="/project/:projectName/episode/:episodeName" element={<EpisodeView />} />
                    </Routes>
                </MemoryRouter>
            </JobProvider>,
        );

        await advanceTick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await advanceTick(100);

        expect(screen.queryByRole('status')).toBeNull();
        expect(screen.queryByText('64%')).toBeNull();
        expect(screen.queryByText('Translating OtherShow S01E001...')).toBeNull();
        expect(screen.getByRole('button', { name: 'Retranslate' })).toBeEnabled();
        expect(api.getEpisode).toHaveBeenCalledTimes(1);

        // A running job for LongAnime/S01E001 itself SHOULD show the progress banner and disable actions.
        currentSnapshot = makeSnapshot({
            ts: 2,
            jobs: [
                {
                    id: 'longanime-s01e001',
                    type: 'translate_episode',
                    project: 'LongAnime',
                    episode: 'S01E001',
                    status: 'running',
                    progress: 55,
                    message: 'Translating LongAnime S01E001...',
                },
            ],
        });
        await advanceTick(5000);

        expect(screen.getByRole('status')).toBeInTheDocument();
        expect(screen.getByText('55%')).toBeInTheDocument();
        expect(screen.getByText('Translating LongAnime S01E001...')).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Retranslate' })).toBeDisabled();
    });
});
