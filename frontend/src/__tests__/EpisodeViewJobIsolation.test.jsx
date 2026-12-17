import { createContext, useContext, useState } from 'react';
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
        getEpisode: vi.fn(),
        getProject: vi.fn(),
        saveEpisode: vi.fn(),
        fixConsistency: vi.fn(),
    },
}));

const TestJobContext = createContext(null);
vi.mock('../context/JobContext', () => ({
    useJobs: () => useContext(TestJobContext),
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
});
