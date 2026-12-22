import { Profiler } from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const renderCounts = {
    projectDetail: 0,
    glossaryTab: 0,
    glossaryEditor: 0,
    characterProfilesPanel: 0,
    contextTab: 0,
    episodeSummariesPanel: 0,
    modals: 0,
    settingsModal: 0,
};

const capturedGlossaryEditorProps = [];
let latestSettingsOnClose = null;

vi.mock('../api', () => ({
    api: {
        getActivity: vi.fn(),
        getJob: vi.fn(),
        cancelJob: vi.fn(() => Promise.resolve({ data: {} })),
        getEvents: vi.fn(() => Promise.resolve({ data: { events: [], latest_id: 0 } })),
        getWsTicket: vi.fn(() => Promise.resolve({ data: { ticket: 'tok' } })),
        getSettings: vi.fn(() => Promise.resolve({ data: { translation_engine: 'agent' } })),
        getQueue: vi.fn(() => Promise.resolve({ data: { items: [], extractions: [] } })),
        getProject: vi.fn(),
        getProjectTokenSummary: vi.fn(() => Promise.resolve({ data: null })),
        getEpisodes: vi.fn(() => Promise.resolve({ data: [] })),
        getUniverse: vi.fn(() => Promise.resolve({ data: null })),
        getCharacters: vi.fn(() => Promise.resolve({ data: {} })),
        getSummaries: vi.fn(() => Promise.resolve({ data: {} })),
        updateGlossary: vi.fn(() => Promise.resolve({ data: {} })),
    },
}));

vi.mock('../components/project/PriorityControl', async () => {
    const actual = await vi.importActual('../components/project/PriorityControl');
    const RealPriorityControl = actual.default;
    return {
        default: (props) => {
            renderCounts.projectDetail += 1;
            return <RealPriorityControl {...props} />;
        },
    };
});

vi.mock('../components/project/tabs/GlossaryTab', async () => {
    const React = await vi.importActual('react');
    const actual = await vi.importActual('../components/project/tabs/GlossaryTab');
    const RealGlossaryTab = actual.default;
    const TrackedGlossaryTab = React.memo(function TrackedGlossaryTab(props) {
        renderCounts.glossaryTab += 1;
        return <RealGlossaryTab {...props} />;
    });
    return { default: TrackedGlossaryTab };
});

vi.mock('../components/GlossaryEditor', async () => {
    const React = await vi.importActual('react');
    const actual = await vi.importActual('../components/GlossaryEditor');
    const RealGlossaryEditor = actual.default;
    const TrackedGlossaryEditor = React.memo(function TrackedGlossaryEditor(props) {
        renderCounts.glossaryEditor += 1;
        capturedGlossaryEditorProps.push({ glossary: props.glossary, onSave: props.onSave });
        return <RealGlossaryEditor {...props} />;
    });
    return { default: TrackedGlossaryEditor };
});

vi.mock('../components/CharacterProfilesPanel', async () => {
    const React = await vi.importActual('react');
    const actual = await vi.importActual('../components/CharacterProfilesPanel');
    const RealPanel = actual.default;
    const TrackedPanel = React.memo(function TrackedCharacterProfilesPanel(props) {
        renderCounts.characterProfilesPanel += 1;
        return <RealPanel {...props} />;
    });
    return { default: TrackedPanel };
});

vi.mock('../components/project/tabs/ContextTab', async () => {
    const React = await vi.importActual('react');
    const actual = await vi.importActual('../components/project/tabs/ContextTab');
    const RealContextTab = actual.default;
    const TrackedContextTab = React.memo(function TrackedContextTab(props) {
        renderCounts.contextTab += 1;
        return <RealContextTab {...props} />;
    });
    return { default: TrackedContextTab };
});

vi.mock('../components/EpisodeSummariesPanel', async () => {
    const React = await vi.importActual('react');
    const actual = await vi.importActual('../components/EpisodeSummariesPanel');
    const RealPanel = actual.default;
    const TrackedPanel = React.memo(function TrackedEpisodeSummariesPanel(props) {
        renderCounts.episodeSummariesPanel += 1;
        return <RealPanel {...props} />;
    });
    return { default: TrackedPanel };
});

vi.mock('../components/ProjectSettingsModal', () => ({
    default: ({ isOpen, onClose }) => {
        renderCounts.modals += 1;
        renderCounts.settingsModal += 1;
        latestSettingsOnClose = onClose;
        return isOpen ? <div data-testid="settings-modal">Settings Open</div> : null;
    },
}));
vi.mock('../components/project/modals/ApplyFixesModal', () => ({
    default: () => { renderCounts.modals += 1; return null; },
}));
vi.mock('../components/project/modals/CheckMissingModal', () => ({
    default: () => { renderCounts.modals += 1; return null; },
}));
vi.mock('../components/project/modals/ScriptFixModal', () => ({
    default: () => { renderCounts.modals += 1; return null; },
}));
vi.mock('../components/project/modals/EmbeddedTracksModal', () => ({
    default: () => { renderCounts.modals += 1; return null; },
}));
vi.mock('../components/project/modals/SyncOptionsModal', () => ({
    default: () => { renderCounts.modals += 1; return null; },
}));
vi.mock('../components/project/dialogs/TranslateDialog', () => ({
    default: () => { renderCounts.modals += 1; return null; },
}));
vi.mock('../components/project/dialogs/ExtractDialog', () => ({
    default: () => { renderCounts.modals += 1; return null; },
}));
vi.mock('../components/TermHarvestModal', () => ({
    default: ({ episodeNames }) => {
        if (episodeNames !== undefined) renderCounts.modals += 1;
        return null;
    },
}));

import { api } from '../api';
import { JobProvider } from '../context/JobContext';
import { ToastProvider } from '../context/ToastContext';
import { DialogProvider } from '../context/DialogContext';
import ProjectDetail from '../components/ProjectDetail';
import GlossaryTab from '../components/project/tabs/GlossaryTab';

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

    send() {}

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
    ...over,
});

const makeTerms = (count) => Array.from({ length: count }, (_, i) => ({
    term: `Term ${i + 1}`,
    translation: `Translation ${i + 1}`,
    type: 'character',
    notes: '',
}));

const makeCharacters = (count) => Object.fromEntries(
    Array.from({ length: count }, (_, i) => [
        `Character ${i + 1}`,
        { gender: 'unknown', formality: 'informal', speech_patterns: 'Casual', notes: `Note ${i + 1}` },
    ]),
);

const makeSummaries = (count) => Object.fromEntries(
    Array.from({ length: count }, (_, i) => [
        `S01E${String(i + 1).padStart(2, '0')}`,
        `Episode ${i + 1} summary text describing events in detail.`,
    ]),
);

const resetCounts = () => {
    for (const key of Object.keys(renderCounts)) {
        renderCounts[key] = 0;
    }
    capturedGlossaryEditorProps.length = 0;
};

describe('ProjectDetail JobContext selector isolation', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        MockWebSocket.instances = [];
        vi.stubGlobal('WebSocket', MockWebSocket);
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        localStorage.clear();
        vi.clearAllMocks();
        resetCounts();
        latestSettingsOnClose = null;

        api.getProject.mockResolvedValue({
            status: 200,
            data: {
                name: 'ShowA',
                type: 'show',
                target_language: 'Greek',
                glossary: { show_name: 'ShowA', terms: makeTerms(50) },
                context_guide: 'A detailed context guide for ShowA.',
                settings: {},
                episodes: [],
            },
        });
        api.getProjectTokenSummary.mockResolvedValue({ status: 200, data: null });
        api.getEpisodes.mockResolvedValue({
            status: 200,
            data: [{ name: 'S01E01', translated: false }],
        });
        api.getUniverse.mockResolvedValue({ status: 200, data: null });
        api.getQueue.mockResolvedValue({ status: 200, data: { items: [], extractions: [] } });
        api.getCharacters.mockResolvedValue({ status: 200, data: makeCharacters(10) });
        api.getSummaries.mockResolvedValue({ status: 200, data: makeSummaries(50) });
        api.getActivity.mockResolvedValue({ status: 200, data: makeSnapshot() });
    });

    afterEach(() => {
        vi.unstubAllGlobals();
        vi.useRealTimers();
    });

    it('Glossary tab: 0 re-renders of ProjectDetail, GlossaryTab, GlossaryEditor, CharacterProfilesPanel, and closed modals across 10 unrelated polls and 10 WS events', async () => {
        let profilerDurationMs = 0;
        const onRender = (_id, _phase, actualDuration) => {
            profilerDurationMs += actualDuration;
        };

        let tickNum = 0;
        api.getActivity.mockImplementation(() => {
            tickNum += 1;
            return Promise.resolve({
                status: 200,
                data: makeSnapshot({
                    ts: tickNum,
                    jobs: [
                        {
                            id: 'other-job',
                            type: 'translate_episode',
                            project: 'OtherShow',
                            episode: 'S02E01',
                            status: 'running',
                            progress: (tickNum * 5) % 100,
                            message: `Translating OtherShow tick ${tickNum}`,
                        },
                    ],
                }),
            });
        });

        render(
            <MemoryRouter initialEntries={['/project/ShowA?tab=glossary']}>
                <ToastProvider>
                    <DialogProvider>
                        <JobProvider>
                            <Profiler id="ProjectDetail-Glossary" onRender={onRender}>
                                <Routes>
                                    <Route path="/project/:projectName" element={<ProjectDetail />} />
                                </Routes>
                            </Profiler>
                        </JobProvider>
                    </DialogProvider>
                </ToastProvider>
            </MemoryRouter>,
        );

        await tick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await tick(100);

        expect(screen.getByText('Character 1')).toBeInTheDocument();
        expect(renderCounts.modals).toBe(0);

        // Reset counters after initial mount settles
        resetCounts();
        profilerDurationMs = 0;
        const callsBeforeTicks = api.getActivity.mock.calls.length;

        // 10 unrelated 5s /api/activity polls
        for (let i = 0; i < 10; i += 1) {
            await tick(5000);
        }

        // 10 unrelated WebSocket job_updated events (spaced by 1100ms to clear usePoll 1s throttle)
        for (let i = 1; i <= 10; i += 1) {
            await tick(1100);
            act(() => {
                MockWebSocket.instances[0].receive({
                    type: 'job_updated',
                    data: { id: 'other-job', project: 'OtherShow', status: 'running', progress: i * 9 },
                });
            });
            await tick(0);
        }

        expect(api.getActivity.mock.calls.length - callsBeforeTicks).toBeGreaterThanOrEqual(20);
        expect(renderCounts.projectDetail).toBe(0);
        expect(renderCounts.glossaryTab).toBe(0);
        expect(renderCounts.glossaryEditor).toBe(0);
        expect(renderCounts.characterProfilesPanel).toBe(0);
        expect(renderCounts.modals).toBe(0);
        expect(profilerDurationMs).toBeLessThan(1);
    });

    it('Context tab: 0 re-renders of ProjectDetail, ContextTab, EpisodeSummariesPanel, and closed modals across 10 unrelated polls and 10 WS events', async () => {
        let profilerDurationMs = 0;
        const onRender = (_id, _phase, actualDuration) => {
            profilerDurationMs += actualDuration;
        };

        let tickNum = 0;
        api.getActivity.mockImplementation(() => {
            tickNum += 1;
            return Promise.resolve({
                status: 200,
                data: makeSnapshot({
                    ts: tickNum,
                    jobs: [
                        {
                            id: 'other-summary-job',
                            type: 'episode_summary',
                            project: 'OtherShow',
                            episode: 'S01E05',
                            status: 'running',
                            progress: (tickNum * 7) % 100,
                            message: `Summarizing OtherShow tick ${tickNum}`,
                        },
                    ],
                }),
            });
        });

        render(
            <MemoryRouter initialEntries={['/project/ShowA?tab=context']}>
                <ToastProvider>
                    <DialogProvider>
                        <JobProvider>
                            <Profiler id="ProjectDetail-Context" onRender={onRender}>
                                <Routes>
                                    <Route path="/project/:projectName" element={<ProjectDetail />} />
                                </Routes>
                            </Profiler>
                        </JobProvider>
                    </DialogProvider>
                </ToastProvider>
            </MemoryRouter>,
        );

        await tick(0);
        act(() => { MockWebSocket.instances[0]?.open(); });
        await tick(0);

        // Expand EpisodeSummariesPanel so all 50 summaries are mounted
        fireEvent.click(screen.getByRole('button', { name: /Episode summaries/i }));
        await tick(0);
        expect(screen.getByText('S01E50')).toBeInTheDocument();
        expect(renderCounts.modals).toBe(0);

        // Reset counters after expansion settles
        resetCounts();
        profilerDurationMs = 0;
        const callsBeforeTicks = api.getActivity.mock.calls.length;

        // 10 unrelated 5s /api/activity polls
        for (let i = 0; i < 10; i += 1) {
            await tick(5000);
        }

        // 10 unrelated WebSocket job_updated events
        for (let i = 1; i <= 10; i += 1) {
            await tick(1100);
            act(() => {
                MockWebSocket.instances[0].receive({
                    type: 'job_updated',
                    data: { id: 'other-summary-job', project: 'OtherShow', status: 'running', progress: i * 8 },
                });
            });
            await tick(0);
        }

        expect(api.getActivity.mock.calls.length - callsBeforeTicks).toBeGreaterThanOrEqual(20);
        expect(renderCounts.projectDetail).toBe(0);
        expect(renderCounts.contextTab).toBe(0);
        expect(renderCounts.episodeSummariesPanel).toBe(0);
        expect(renderCounts.modals).toBe(0);
        expect(profilerDurationMs).toBeLessThan(1);
    });

    it('GlossaryTab preserves stable fallback glossary object and handleSaveGlossary references when project.glossary is null', async () => {
        let tickNum = 0;
        api.getActivity.mockImplementation(() => {
            tickNum += 1;
            return Promise.resolve({
                status: 200,
                data: makeSnapshot({
                    ts: tickNum,
                    jobs: [{ id: 'other-j', type: 'create_glossary', project: 'OtherShow', status: 'running', progress: tickNum * 10 }],
                }),
            });
        });

        const projectWithoutGlossary = { name: 'ShowA', glossary: null, settings: {} };
        const onAiAction = vi.fn();
        const onReload = vi.fn();
        const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };

        const { rerender } = render(
            <MemoryRouter>
                <ToastProvider>
                    <DialogProvider>
                        <JobProvider>
                            <GlossaryTab
                                project={projectWithoutGlossary}
                                projectName="ShowA"
                                engine="agent"
                                universe={null}
                                onAiAction={onAiAction}
                                onReload={onReload}
                                toast={toast}
                            />
                        </JobProvider>
                    </DialogProvider>
                </ToastProvider>
            </MemoryRouter>,
        );

        await tick(0);
        expect(capturedGlossaryEditorProps.length).toBeGreaterThanOrEqual(1);
        const initialProps = capturedGlossaryEditorProps[capturedGlossaryEditorProps.length - 1];
        expect(initialProps.glossary).toEqual({ show_name: 'ShowA', terms: [] });
        const countBeforeTicks = capturedGlossaryEditorProps.length;

        // Unrelated ticks should not re-render GlossaryTab or GlossaryEditor
        for (let i = 0; i < 5; i += 1) {
            await tick(5000);
        }
        expect(capturedGlossaryEditorProps.length).toBe(countBeforeTicks);

        // Even when GlossaryTab re-renders (e.g. engine prop toggles), fallback glossary and handleSaveGlossary stay stable
        rerender(
            <MemoryRouter>
                <ToastProvider>
                    <DialogProvider>
                        <JobProvider>
                            <GlossaryTab
                                project={projectWithoutGlossary}
                                projectName="ShowA"
                                engine="model"
                                universe={null}
                                onAiAction={onAiAction}
                                onReload={onReload}
                                toast={toast}
                            />
                        </JobProvider>
                    </DialogProvider>
                </ToastProvider>
            </MemoryRouter>,
        );
        await tick(0);

        const afterProps = capturedGlossaryEditorProps[capturedGlossaryEditorProps.length - 1];
        expect(afterProps.glossary).toBe(initialProps.glossary);
        expect(afterProps.onSave).toBe(initialProps.onSave);
    });

    it('preserves same-project job progress, completion silent reload, runnerPaused banner toggles, and modal open/close flows', async () => {
        api.getQueue.mockResolvedValue({
            status: 200,
            data: {
                items: [{ project_name: 'ShowA', episode_name: 'S01E01', status: 'running', progress: 20 }],
                extractions: [],
            },
        });

        let currentSnapshot = makeSnapshot({
            ts: 1,
            runner: { status: 'running', running: true, paused: false, message: '', lanes: [] },
        });
        api.getActivity.mockImplementation(() => Promise.resolve({ status: 200, data: currentSnapshot }));

        render(
            <MemoryRouter initialEntries={['/project/ShowA?tab=glossary']}>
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
        expect(api.getProject).toHaveBeenCalledTimes(1);
        expect(screen.queryByText('The runner is paused')).toBeNull();

        // 1. runnerPaused toggles on and off
        currentSnapshot = makeSnapshot({
            ts: 2,
            runner: { status: 'paused', running: true, paused: true, message: '', lanes: [] },
        });
        await tick(5000);
        expect(screen.getByText('The runner is paused')).toBeInTheDocument();

        currentSnapshot = makeSnapshot({
            ts: 3,
            runner: { status: 'running', running: true, paused: false, message: '', lanes: [] },
        });
        await tick(5000);
        expect(screen.queryByText('The runner is paused')).toBeNull();

        // 2. Same-project glossary job shows live progress and triggers silent reload on completion
        currentSnapshot = makeSnapshot({
            ts: 4,
            jobs: [{
                id: 'g1',
                type: 'create_glossary',
                project: 'ShowA',
                status: 'running',
                progress: 35,
                message: 'Scanning episodes',
            }],
        });
        await tick(5000);
        expect(screen.getByText('Building the glossary…')).toBeInTheDocument();
        expect(screen.getByText('35%')).toBeInTheDocument();
        expect(screen.getByText('Scanning episodes')).toBeInTheDocument();

        currentSnapshot = makeSnapshot({
            ts: 5,
            jobs: [{
                id: 'g1',
                type: 'create_glossary',
                project: 'ShowA',
                status: 'running',
                progress: 80,
                message: 'Merging terms',
            }],
        });
        await tick(5000);
        expect(screen.getByText('80%')).toBeInTheDocument();
        expect(screen.getByText('Merging terms')).toBeInTheDocument();

        // Job disappears with summary.completed incremented -> graced completed -> silent reload
        api.getProject.mockClear();
        currentSnapshot = makeSnapshot({
            ts: 6,
            jobs: [],
            summary: { pending: 0, running: 0, completed: 1, failed: 0 },
        });
        await tick(5000);
        expect(screen.queryByText('Building the glossary…')).toBeNull();
        expect(api.getProject).toHaveBeenCalledTimes(1);

        // 3. Modal open/close flow: conditionally mounts only when opened
        expect(renderCounts.settingsModal).toBe(0);
        expect(screen.queryByTestId('settings-modal')).toBeNull();

        fireEvent.click(screen.getByRole('button', { name: 'Show settings' }));
        expect(renderCounts.settingsModal).toBe(1);
        expect(screen.getByTestId('settings-modal')).toBeInTheDocument();

        act(() => { latestSettingsOnClose?.(); });
        expect(screen.queryByTestId('settings-modal')).toBeNull();
    });
});
