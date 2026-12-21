import { render, screen, act } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getActivity: vi.fn(),
        getAgentRunner: vi.fn(),
        getSettings: vi.fn(),
        getQueue: vi.fn(),
        getJob: vi.fn(),
        cancelJob: vi.fn(() => Promise.resolve({ data: {} })),
        getEvents: vi.fn(() => Promise.resolve({ data: { events: [], latest_id: 0 } })),
        getWsTicket: vi.fn(() => Promise.resolve({ data: { ticket: 'tok' } })),
        getEpisode: vi.fn(),
        getProject: vi.fn(),
        getProjectTokenSummary: vi.fn(),
        getEpisodes: vi.fn(),
        getUniverse: vi.fn(),
        saveEpisode: vi.fn(),
    },
}));

vi.mock('../components/EditorView', () => ({
    default: ({ data }) => (
        <div data-testid="editor-stub">
            {(data || []).map((item, idx) => (
                <span key={idx} data-testid={`line-${idx}`}>{item.translated || ''}</span>
            ))}
        </div>
    ),
}));
vi.mock('../components/TermHarvestModal', () => ({ default: () => null }));
vi.mock('../components/ProjectSettingsModal', () => ({ default: () => null }));
vi.mock('../components/project/modals/ApplyFixesModal', () => ({ default: () => null }));
vi.mock('../components/project/modals/CheckMissingModal', () => ({ default: () => null }));
vi.mock('../components/project/modals/ScriptFixModal', () => ({ default: () => null }));
vi.mock('../components/project/modals/EmbeddedTracksModal', () => ({ default: () => null }));
vi.mock('../components/project/modals/SyncOptionsModal', () => ({ default: () => null }));
vi.mock('../components/project/dialogs/TranslateDialog', () => ({ default: () => null }));
vi.mock('../components/project/dialogs/ExtractDialog', () => ({ default: () => null }));
vi.mock('../components/project/PriorityControl', () => ({ default: () => null }));
vi.mock('../components/project/tabs/EpisodesTab', () => ({
    default: ({ episodes }) => <div data-testid="episodes-tab">{episodes.length} episodes</div>,
}));
vi.mock('../components/project/UniverseShows', () => ({ default: () => null }));
vi.mock('../components/project/tabs/ContextTab', () => ({ default: () => null }));
vi.mock('../components/project/tabs/GlossaryTab', () => ({ default: () => null }));
vi.mock('../components/project/tabs/HistoryTab', () => ({ default: () => null }));

import { api } from '../api';
import { JobProvider } from '../context/JobContext';
import { ToastProvider } from '../context/ToastContext';
import { DialogProvider } from '../context/DialogContext';
import EpisodeView from '../components/EpisodeView';
import ProjectDetail from '../components/ProjectDetail';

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

    receive(payload) {
        this.onmessage?.({ data: JSON.stringify(payload) });
    }

    close() {
        this.readyState = MockWebSocket.CLOSED;
        this.onclose?.();
    }
}

const tick = async (ms = 0) => {
    await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
        await Promise.resolve();
        await Promise.resolve();
    });
};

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
    engines: { second_engine: 'off', engines: {} },
    ...over,
});

const episodePayload = (text, etag) => ({
    status: 200,
    headers: { etag },
    data: { data: [{ id: 1, original: 'Hi', translated: text, translations: { el: text } }], metadata: {} },
});

describe('Completion refetch coalescing and JobContext snapshot reuse profile', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        MockWebSocket.instances = [];
        vi.stubGlobal('WebSocket', MockWebSocket);
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        localStorage.clear();
        vi.clearAllMocks();

        api.getProject.mockResolvedValue({
            status: 200,
            data: { name: 'Show', type: 'show', target_language: 'Greek', glossary: { terms: [] }, episodes: [] },
        });
        api.getProjectTokenSummary.mockResolvedValue({ status: 200, data: null });
        api.getEpisodes.mockResolvedValue({
            status: 200,
            data: [{ name: 'E1', translated: false }, { name: 'E2', translated: false }],
        });
        api.getUniverse.mockResolvedValue({ status: 200, data: null });
        api.getSettings.mockResolvedValue({ status: 200, data: { translation_engine: 'agent' } });
        api.getAgentRunner.mockResolvedValue({ status: 200, data: { status: 'running', running: true, paused: false } });
    });

    afterEach(() => {
        vi.unstubAllGlobals();
        vi.useRealTimers();
    });

    it('EpisodeView: cuts single-completion getEpisode calls from 2 uncached (baseline) to 1 ETag-cached, 0 on other episode, and 0 getSettings calls', async () => {
        const BASELINE_SINGLE_COMPLETION_GET_EPISODE = 2;
        const BASELINE_OTHER_EPISODE_SETTLED_GET_EPISODE = 1;

        api.getActivity.mockResolvedValue({
            status: 200,
            headers: { etag: 'W/"act-1"' },
            data: makeSnapshot({
                queue: [
                    { id: 10, project_name: 'Show', episode_name: 'E1', status: 'running', progress: 50 },
                    { id: 11, project_name: 'Show', episode_name: 'E2', status: 'running', progress: 80 },
                ],
            }),
        });
        api.getQueue.mockResolvedValue({
            status: 200,
            data: {
                items: [
                    { project_name: 'Show', episode_name: 'E1', status: 'running', progress: 50 },
                    { project_name: 'Show', episode_name: 'E2', status: 'running', progress: 80 },
                ],
                extractions: [],
            },
        });
        api.getEpisode
            .mockResolvedValueOnce(episodePayload('v1', 'W/"ep-1"'))
            .mockResolvedValueOnce(episodePayload('v2', 'W/"ep-2"'))
            .mockResolvedValue({ status: 304, headers: { etag: 'W/"ep-2"' }, data: '' });

        render(
            <MemoryRouter initialEntries={['/project/Show/episode/E1']}>
                <ToastProvider>
                    <DialogProvider>
                        <JobProvider>
                            <Routes>
                                <Route path="/project/:projectName/episode/:episodeName" element={<EpisodeView />} />
                            </Routes>
                        </JobProvider>
                    </DialogProvider>
                </ToastProvider>
            </MemoryRouter>,
        );

        await tick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await tick(0);

        // Mounted inside JobProvider with populated snapshot -> 0 getSettings calls.
        expect(api.getSettings).toHaveBeenCalledTimes(0);
        expect(api.getEpisode).toHaveBeenCalledTimes(1);
        expect(screen.getByTestId('line-0')).toHaveTextContent('v1');

        // 1) Another episode (E2) settles in the same project -> 0 getEpisode calls (baseline: 1).
        api.getEpisode.mockClear();
        api.getQueue.mockResolvedValue({
            status: 200,
            data: {
                items: [{ project_name: 'Show', episode_name: 'E1', status: 'running', progress: 60 }],
                extractions: [],
            },
        });
        act(() => {
            MockWebSocket.instances[0].receive({ type: 'queue_updated', project_name: 'Show', episode_name: 'E2' });
        });
        await tick(0);

        const otherEpisodeCalls = api.getEpisode.mock.calls.length;
        expect(otherEpisodeCalls).toBe(0);
        expect(otherEpisodeCalls).toBeLessThan(BASELINE_OTHER_EPISODE_SETTLED_GET_EPISODE);

        // Advance past usePoll's 1s event throttle before the next completion event.
        await tick(1100);
        api.getEpisode.mockClear();

        // 2) Active episode (E1) finishes: agent_submission followed by queue_updated.
        api.getQueue.mockResolvedValue({ status: 200, data: { items: [], extractions: [] } });
        api.getActivity.mockResolvedValue({
            status: 200,
            headers: { etag: 'W/"act-2"' },
            data: makeSnapshot({ queue: [] }),
        });

        act(() => {
            MockWebSocket.instances[0].receive({ type: 'agent_submission', project_name: 'Show', episode_name: 'E1' });
            MockWebSocket.instances[0].receive({ type: 'queue_updated', project_name: 'Show', episode_name: 'E1' });
        });
        await tick(0);

        const completionCalls = api.getEpisode.mock.calls.length;
        expect(completionCalls).toBe(1);
        expect(completionCalls).toBeLessThan(BASELINE_SINGLE_COMPLETION_GET_EPISODE);
        // Stored ETag from initial load was preserved and forwarded as If-None-Match.
        expect(api.getEpisode.mock.calls[0][2]).toBe('W/"ep-1"');
        expect(screen.getByTestId('line-0')).toHaveTextContent('v2');
        expect(api.getSettings).toHaveBeenCalledTimes(0);
    });

    it('ProjectDetail: collapses 3 overlapping completion triggers from 12 requests (baseline) to 3, with 0 getUniverse, 0 getSettings, and 0 getAgentRunner calls', async () => {
        const BASELINE_OVERLAPPING_COMPLETION_REQUESTS = 12;

        api.getProject.mockResolvedValue({
            status: 200,
            data: {
                name: 'Show',
                type: 'show',
                target_language: 'Greek',
                parent_project: 'Franchise Universe',
                universe: 'Franchise Universe',
                is_universe: false,
                universe_show_name: 'Franchise Universe',
                glossary: { terms: [] },
                episodes: [],
            },
        });
        api.getActivity.mockResolvedValue({
            status: 200,
            headers: { etag: 'W/"act-1"' },
            data: makeSnapshot({
                runner: { status: 'paused', running: true, paused: true, message: '', lanes: [] },
                queue: [
                    { id: 42, project_name: 'Show', episode_name: 'E1', status: 'running', progress: 90 },
                ],
            }),
        });
        api.getQueue.mockResolvedValue({
            status: 200,
            data: {
                items: [{ project_name: 'Show', episode_name: 'E1', status: 'running', progress: 90 }],
                extractions: [],
            },
        });

        render(
            <MemoryRouter initialEntries={['/project/Show']}>
                <ToastProvider>
                    <DialogProvider>
                        <JobProvider>
                            <Routes>
                                <Route path="/project/:projectName" element={<ProjectDetail />} />
                            </Routes>
                        </JobProvider>
                    </DialogProvider>
                </ToastProvider>
            </MemoryRouter>,
        );

        await tick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await tick(0);

        // Parent universe breadcrumb renders from project metadata with 0 getUniverse calls.
        expect(screen.getAllByText('Franchise Universe').length).toBeGreaterThan(0);
        expect(api.getUniverse).toHaveBeenCalledTimes(0);

        // Snapshot runner paused banner renders without calling getAgentRunner or getSettings.
        expect(screen.getByText('The runner is paused')).toBeInTheDocument();
        expect(api.getSettings).toHaveBeenCalledTimes(0);
        expect(api.getAgentRunner).toHaveBeenCalledTimes(0);

        // Clear initial mount counts before simulating single completion burst.
        api.getProject.mockClear();
        api.getProjectTokenSummary.mockClear();
        api.getEpisodes.mockClear();
        api.getUniverse.mockClear();

        // Single completion fires all 3 triggers:
        // 1. omnisub:agent-submitted -> loadData(true)
        // 2. useEpisodeQueue onSettled -> loadData(true)
        // 3. JobContext activity refresh moves vanished queue row to graced completed -> activeJobs effect -> loadData(true)
        api.getQueue.mockResolvedValue({ status: 200, data: { items: [], extractions: [] } });
        api.getActivity.mockResolvedValue({
            status: 200,
            headers: { etag: 'W/"act-2"' },
            data: makeSnapshot({
                runner: { status: 'running', running: true, paused: false, message: '', lanes: [] },
                queue: [],
            }),
        });

        act(() => {
            MockWebSocket.instances[0].receive({ type: 'agent_submission', project_name: 'Show', episode_name: 'E1' });
            MockWebSocket.instances[0].receive({ type: 'queue_updated', project_name: 'Show', episode_name: 'E1' });
        });
        await tick(0);

        const reloadRequests =
            api.getProject.mock.calls.length +
            api.getProjectTokenSummary.mock.calls.length +
            api.getEpisodes.mock.calls.length +
            api.getUniverse.mock.calls.length;

        expect(api.getProject).toHaveBeenCalledTimes(1);
        expect(api.getProjectTokenSummary).toHaveBeenCalledTimes(1);
        expect(api.getEpisodes).toHaveBeenCalledTimes(1);
        expect(api.getUniverse).toHaveBeenCalledTimes(0);
        expect(reloadRequests).toBe(3);
        expect(reloadRequests).toBeLessThan(BASELINE_OVERLAPPING_COMPLETION_REQUESTS);

        // queuedCount transitioned from 1 -> 0 with 0 getAgentRunner and 0 getSettings calls.
        expect(api.getAgentRunner).toHaveBeenCalledTimes(0);
        expect(api.getSettings).toHaveBeenCalledTimes(0);
    });
});
