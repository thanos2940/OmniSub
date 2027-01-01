import { createContext, Profiler, useCallback, useContext, useMemo, useRef, useSyncExternalStore } from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const {
    LibrarySyncModalMock,
    NewProjectModalMock,
    AddToUniverseModalMock,
    EmbeddedTracksModalMock,
} = vi.hoisted(() => ({
    LibrarySyncModalMock: vi.fn(() => null),
    NewProjectModalMock: vi.fn(() => null),
    AddToUniverseModalMock: vi.fn(() => null),
    EmbeddedTracksModalMock: vi.fn(() => null),
}));

vi.mock('../api', () => ({
    api: {
        getLibrary: vi.fn(),
        getArrStatus: vi.fn(),
        getSettings: vi.fn(),
        syncArrAll: vi.fn(),
        syncSonarr: vi.fn(),
        syncRadarr: vi.fn(),
    },
}));

vi.mock('../components/library/libraryUtils', async (importOriginal) => {
    const mod = await importOriginal();
    return { ...mod, sortLibraryEntries: vi.fn(mod.sortLibraryEntries) };
});

const TestJobActionsContext = createContext(null);
const TestJobStoreContext = createContext(null);

vi.mock('../context/JobContext', () => ({
    useJobActions: () => {
        const actions = useContext(TestJobActionsContext);
        if (!actions) throw new Error('useJobActions must be used within a TestJobProvider');
        return actions;
    },
    useJobSelector: (selector, isEqual = Object.is) => {
        const store = useContext(TestJobStoreContext);
        if (!store) throw new Error('useJobSelector must be used within a TestJobProvider');
        const selectorRef = useRef(selector);
        const isEqualRef = useRef(isEqual);
        selectorRef.current = selector;
        isEqualRef.current = isEqual;

        const cacheRef = useRef({ initialized: false, value: undefined });
        const subscribe = useCallback((listener) => store.subscribe(listener), [store]);
        const getSnapshot = useCallback(() => {
            const next = selectorRef.current(store.getSnapshot());
            if (cacheRef.current.initialized && isEqualRef.current(cacheRef.current.value, next)) {
                return cacheRef.current.value;
            }
            cacheRef.current = { initialized: true, value: next };
            return next;
        }, [store]);

        return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
    },
}));

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../components/LibrarySyncModal', () => ({ default: LibrarySyncModalMock }));
vi.mock('../components/library/NewProjectModal', () => ({ default: NewProjectModalMock }));
vi.mock('../components/library/AddToUniverseModal', () => ({ default: AddToUniverseModalMock }));
vi.mock('../components/project/modals/EmbeddedTracksModal', () => ({ default: EmbeddedTracksModalMock }));

import { api } from '../api';
import CommandPalette from '../components/CommandPalette';
import LibraryPage from '../components/library/LibraryPage';
import { sortLibraryEntries } from '../components/library/libraryUtils';
import { getCachedLibraryProjects, invalidateLibraryCache } from '../utils/libraryCache';

const flush = () => act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
});

let pushJobState = null;

function TestJobProvider({ initial, children }) {
    const storeRef = useRef(null);
    if (!storeRef.current) {
        const listeners = new Set();
        storeRef.current = {
            state: {
                activeJobs: initial.activeJobs || {},
                snapshot: initial.snapshot ?? null,
            },
            getSnapshot() {
                return this.state;
            },
            subscribe(listener) {
                listeners.add(listener);
                return () => listeners.delete(listener);
            },
            emit() {
                for (const listener of listeners) {
                    listener();
                }
            },
        };
    }

    const actions = useMemo(() => ({
        addJob: initial.addJob || vi.fn(),
        refresh: initial.refresh || vi.fn(),
    }), [initial.addJob, initial.refresh]);

    pushJobState = (updater) => {
        const prev = storeRef.current.state;
        const next = typeof updater === 'function' ? updater(prev) : updater;
        storeRef.current.state = next;
        storeRef.current.emit();
    };

    return (
        <TestJobStoreContext.Provider value={storeRef.current}>
            <TestJobActionsContext.Provider value={actions}>
                {children}
            </TestJobActionsContext.Provider>
        </TestJobStoreContext.Provider>
    );
}

const sampleLibrary = {
    series: [
        { name: 'Zeta', show_name: 'Zeta', episode_count: 10, translated_count: 2, priority: 'normal', arr_source: 'sonarr' },
        { name: 'Alpha', show_name: 'Alpha', episode_count: 10, translated_count: 5, priority: 'normal', arr_source: 'sonarr' },
        { name: 'Beta', show_name: 'Beta', episode_count: 10, translated_count: 10, priority: 'normal', arr_source: 'sonarr' },
    ],
    movies: [],
    universes: [],
    other: [],
    ignored: [],
    last_sync: null,
};

const renderLibrary = (initialSnapshot = { summary: {}, by_project: {} }) =>
    render(
        <TestJobProvider
            initial={{
                activeJobs: {},
                addJob: vi.fn(),
                snapshot: initialSnapshot,
                refresh: vi.fn(),
            }}
        >
            <MemoryRouter>
                <LibraryPage />
            </MemoryRouter>
        </TestJobProvider>
    );

describe('LibraryPage sorting narrowing and live queue badges', () => {
    beforeEach(() => {
        pushJobState = null;
        api.getLibrary.mockReset();
        api.getArrStatus.mockReset();
        api.getSettings.mockReset();
        api.getLibrary.mockResolvedValue({ data: sampleLibrary });
        api.getArrStatus.mockResolvedValue({ data: { sonarr: { configured: true }, radarr: { configured: false } } });
        api.getSettings.mockResolvedValue({ data: { default_target_language: 'Greek' } });
    });

    afterEach(() => {
        vi.restoreAllMocks();
    });

    it('skips re-sorting titles on JobContext snapshot updates when filterStatus is not queued while still updating row badges', async () => {
        renderLibrary({ summary: { pending: 0, running: 0 }, by_project: {} });
        await flush();

        expect(screen.getByText('Alpha')).toBeInTheDocument();
        expect(screen.getByText('Beta')).toBeInTheDocument();
        expect(screen.getByText('Zeta')).toBeInTheDocument();

        const localeCompareSpy = vi.spyOn(String.prototype, 'localeCompare');

        // Emit JobContext snapshot updates with fresh by_project objects.
        await act(async () => {
            pushJobState(prev => ({
                ...prev,
                snapshot: {
                    summary: { pending: 3, running: 0 },
                    by_project: { Zeta: { queued: 3, running: 0 } },
                },
            }));
        });

        expect(localeCompareSpy).not.toHaveBeenCalled();
        expect(screen.getByText('3 queued')).toBeInTheDocument();

        await act(async () => {
            pushJobState(prev => ({
                ...prev,
                snapshot: {
                    summary: { pending: 2, running: 1 },
                    by_project: { Zeta: { queued: 2, running: 1 } },
                },
            }));
        });

        expect(localeCompareSpy).not.toHaveBeenCalled();
        expect(screen.getByText('Translating')).toBeInTheDocument();
    });

    it('updates the filtered list live from snapshot.by_project when filterStatus is queued', async () => {
        renderLibrary({
            summary: { pending: 2, running: 0 },
            by_project: { Beta: { queued: 2, running: 0 } },
        });
        await flush();

        const statusSelect = screen.getByLabelText('Filter by status');
        fireEvent.change(statusSelect, { target: { value: 'queued' } });

        expect(screen.getByText('Beta')).toBeInTheDocument();
        expect(screen.queryByText('Alpha')).not.toBeInTheDocument();
        expect(screen.queryByText('Zeta')).not.toBeInTheDocument();

        // Update snapshot.by_project while filterStatus === 'queued': Alpha joins the filtered list live.
        await act(async () => {
            pushJobState(prev => ({
                ...prev,
                snapshot: {
                    summary: { pending: 1, running: 1 },
                    by_project: {
                        Beta: { queued: 1, running: 0 },
                        Alpha: { queued: 0, running: 1 },
                    },
                },
            }));
        });

        expect(screen.getByText('Alpha')).toBeInTheDocument();
        expect(screen.getByText('Beta')).toBeInTheDocument();
        expect(screen.queryByText('Zeta')).not.toBeInTheDocument();
        expect(screen.getByText('Translating')).toBeInTheDocument();
        expect(screen.getByText('1 queued')).toBeInTheDocument();
    });
});

describe('LibraryPage ETag, visibility guard, abort cleanup, and cache priming', () => {
    const setDocumentHidden = (hidden) => {
        Object.defineProperty(document, 'hidden', {
            configurable: true,
            get: () => hidden,
        });
    };

    beforeEach(() => {
        vi.useFakeTimers();
        pushJobState = null;
        invalidateLibraryCache();
        setDocumentHidden(false);
        api.getLibrary.mockReset();
        api.getArrStatus.mockReset();
        api.getSettings.mockReset();
        toast.error.mockReset();
        api.getLibrary.mockResolvedValue({
            status: 200,
            headers: { etag: 'W/"lib-1"' },
            data: sampleLibrary,
        });
        api.getArrStatus.mockResolvedValue({ data: { sonarr: { configured: true }, radarr: { configured: false } } });
        api.getSettings.mockResolvedValue({ data: { default_target_language: 'Greek' } });
    });

    afterEach(() => {
        setDocumentHidden(false);
        vi.useRealTimers();
        vi.restoreAllMocks();
    });

    it('defers finishedCount reloads while hidden and performs one catch-up reload on visibilitychange', async () => {
        renderLibrary({ summary: { completed: 0, pending: 3, running: 1 }, by_project: {} });
        await flush();

        expect(api.getLibrary).toHaveBeenCalledTimes(1);
        expect(api.getLibrary.mock.calls[0][0]).toMatchObject({ etag: null });

        // Hide tab and emit three completion increments spaced past RELOAD_GAP_MS.
        setDocumentHidden(true);
        for (const completed of [1, 2, 3]) {
            await act(async () => {
                pushJobState(prev => ({
                    ...prev,
                    snapshot: {
                        summary: { completed, pending: 3 - completed, running: 0 },
                        by_project: {},
                    },
                }));
            });
            await act(async () => {
                await vi.advanceTimersByTimeAsync(20000);
            });
        }

        // Zero hidden-tab reloads must have occurred.
        expect(api.getLibrary).toHaveBeenCalledTimes(1);

        // Return to visible tab -> triggers exactly one catch-up reload carrying the stored ETag.
        setDocumentHidden(false);
        await act(async () => {
            document.dispatchEvent(new Event('visibilitychange'));
            await Promise.resolve();
            await Promise.resolve();
        });

        expect(api.getLibrary).toHaveBeenCalledTimes(2);
        expect(api.getLibrary.mock.calls[1][0]).toMatchObject({ etag: 'W/"lib-1"' });

        // A second visibilitychange with no new completions must not refetch.
        await act(async () => {
            document.dispatchEvent(new Event('visibilitychange'));
            await Promise.resolve();
        });
        expect(api.getLibrary).toHaveBeenCalledTimes(2);
    });

    it('preserves existing library state on HTTP 304 and seeds libraryCache on HTTP 200', async () => {
        api.getLibrary
            .mockResolvedValueOnce({
                status: 200,
                headers: { etag: 'W/"lib-v1"' },
                data: sampleLibrary,
            })
            .mockResolvedValueOnce({
                status: 304,
                headers: { etag: 'W/"lib-v1"' },
                data: '',
            });

        renderLibrary({ summary: { completed: 0 }, by_project: {} });
        await flush();

        expect(screen.getByText('Alpha')).toBeInTheDocument();
        expect(screen.getByText('Beta')).toBeInTheDocument();

        // Shared cache should be primed immediately from the initial 200 response.
        const cached = getCachedLibraryProjects();
        expect(cached.isFresh).toBe(true);
        expect(cached.projects.map(p => p.name)).toEqual(['Zeta', 'Alpha', 'Beta']);

        // Trigger a reload that answers 304 -> existing rows remain intact and no error toast is shown.
        await act(async () => {
            pushJobState(prev => ({
                ...prev,
                snapshot: { summary: { completed: 1 }, by_project: {} },
            }));
        });
        await act(async () => {
            await vi.advanceTimersByTimeAsync(16000);
            await Promise.resolve();
            await Promise.resolve();
        });

        expect(api.getLibrary).toHaveBeenCalledTimes(2);
        expect(api.getLibrary.mock.calls[1][0]).toMatchObject({ etag: 'W/"lib-v1"' });
        expect(screen.getByText('Alpha')).toBeInTheDocument();
        expect(screen.getByText('Beta')).toBeInTheDocument();
        expect(toast.error).not.toHaveBeenCalled();
    });

    it('aborts in-flight getLibrary request and cleans up visibilitychange listener on unmount', async () => {
        let capturedSignal = null;
        let rejectRequest = null;
        api.getLibrary.mockImplementationOnce(({ signal }) => {
            capturedSignal = signal;
            return new Promise((_resolve, reject) => {
                rejectRequest = reject;
            });
        });

        const { unmount } = renderLibrary({ summary: { completed: 0 }, by_project: {} });
        await flush();

        expect(capturedSignal).toBeTruthy();
        expect(capturedSignal.aborted).toBe(false);

        unmount();
        expect(capturedSignal.aborted).toBe(true);

        // Settling the aborted promise with a CanceledError must not toast an error.
        await act(async () => {
            const err = new Error('canceled');
            err.name = 'CanceledError';
            err.code = 'ERR_CANCELED';
            rejectRequest(err);
            await Promise.resolve();
        });
        expect(toast.error).not.toHaveBeenCalled();
    });

    it('primes CommandPalette so opening it after LibraryPage loads issues zero duplicate api.getLibrary calls', async () => {
        render(
            <TestJobProvider
                initial={{
                    activeJobs: {},
                    addJob: vi.fn(),
                    snapshot: { summary: {}, by_project: {} },
                    refresh: vi.fn(),
                }}
            >
                <MemoryRouter>
                    <LibraryPage />
                    <CommandPalette />
                </MemoryRouter>
            </TestJobProvider>
        );
        await flush();

        expect(api.getLibrary).toHaveBeenCalledTimes(1);

        // Open CommandPalette with Ctrl+K -> renders titles from primed cache with zero extra fetches.
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
        expect(screen.getByPlaceholderText('Search titles, pages and actions...')).toBeInTheDocument();
        expect(api.getLibrary).toHaveBeenCalledTimes(1);
    });
});

describe('LibraryPage JobContext selector isolation and modal guards', () => {
    beforeEach(() => {
        pushJobState = null;
        api.getLibrary.mockReset();
        api.getArrStatus.mockReset();
        api.getSettings.mockReset();
        api.syncArrAll.mockReset();
        api.syncSonarr.mockReset();
        api.syncRadarr.mockReset();
        toast.success.mockReset();
        toast.error.mockReset();
        LibrarySyncModalMock.mockClear();
        NewProjectModalMock.mockClear();
        AddToUniverseModalMock.mockClear();
        EmbeddedTracksModalMock.mockClear();
        api.getLibrary.mockResolvedValue({ data: sampleLibrary });
        api.getArrStatus.mockResolvedValue({ data: { sonarr: { configured: true }, radarr: { configured: false } } });
        api.getSettings.mockResolvedValue({ data: { default_target_language: 'French' } });
    });

    afterEach(() => {
        vi.restoreAllMocks();
    });

    it('produces zero LibraryPage commits and zero closed-modal renders on unrelated job ticks', async () => {
        const onRender = vi.fn();

        render(
            <TestJobProvider
                initial={{
                    activeJobs: {},
                    addJob: vi.fn(),
                    snapshot: {
                        summary: { pending: 2, running: 1, completed: 5 },
                        by_project: { Alpha: { queued: 2, running: 1 } },
                    },
                    refresh: vi.fn(),
                }}
            >
                <MemoryRouter>
                    <Profiler id="LibraryPage" onRender={onRender}>
                        <LibraryPage />
                    </Profiler>
                </MemoryRouter>
            </TestJobProvider>
        );
        await flush();

        expect(screen.getByText('Alpha')).toBeInTheDocument();
        // Closed modals must not have mounted at all during initial render.
        expect(LibrarySyncModalMock).not.toHaveBeenCalled();
        expect(NewProjectModalMock).not.toHaveBeenCalled();
        expect(AddToUniverseModalMock).not.toHaveBeenCalled();
        expect(EmbeddedTracksModalMock).not.toHaveBeenCalled();

        onRender.mockClear();
        const localeCompareSpy = vi.spyOn(String.prototype, 'localeCompare');

        // Emit 5 unrelated /api/activity ticks (new snapshot objects, unrelated activeJobs, same counts).
        for (let tick = 1; tick <= 5; tick += 1) {
            await act(async () => {
                pushJobState(prev => ({
                    ...prev,
                    activeJobs: {
                        [`unrelated-${tick}`]: { id: `unrelated-${tick}`, status: 'running', progress: tick * 10, message: `Tick ${tick}` },
                    },
                    snapshot: {
                        summary: { pending: 2, running: 1, completed: 5 },
                        by_project: { Alpha: { queued: 2, running: 1 } },
                        runner: { tick },
                    },
                }));
            });
        }

        expect(onRender).not.toHaveBeenCalled();
        expect(localeCompareSpy).not.toHaveBeenCalled();
        expect(LibrarySyncModalMock).not.toHaveBeenCalled();
        expect(NewProjectModalMock).not.toHaveBeenCalled();
        expect(AddToUniverseModalMock).not.toHaveBeenCalled();
        expect(EmbeddedTracksModalMock).not.toHaveBeenCalled();
    });

    it('skips localeCompare re-sorting when filterStatus is queued and per-project counts change without membership changes', async () => {
        renderLibrary({
            summary: { pending: 3, running: 0 },
            by_project: {
                Alpha: { queued: 2, running: 0 },
                Beta: { queued: 1, running: 0 },
            },
        });
        await flush();

        fireEvent.change(screen.getByLabelText('Filter by status'), { target: { value: 'queued' } });
        expect(screen.getByText('Alpha')).toBeInTheDocument();
        expect(screen.getByText('Beta')).toBeInTheDocument();
        expect(screen.queryByText('Zeta')).not.toBeInTheDocument();

        const localeCompareSpy = vi.spyOn(String.prototype, 'localeCompare');

        // Change counts for Alpha and Beta while keeping the exact same queued project set.
        await act(async () => {
            pushJobState(prev => ({
                ...prev,
                snapshot: {
                    summary: { pending: 1, running: 1 },
                    by_project: {
                        Beta: { queued: 1, running: 0 },
                        Alpha: { queued: 0, running: 1 },
                    },
                },
            }));
        });

        expect(localeCompareSpy).not.toHaveBeenCalled();
        expect(screen.getByText('Translating')).toBeInTheDocument();
        expect(screen.getByText('1 queued')).toBeInTheDocument();
    });

    it('updates sync progress live and clears sync state with a single toast on completion', async () => {
        api.syncArrAll.mockResolvedValue({ data: { job_id: 'sync-1' } });
        const addJob = vi.fn();

        render(
            <TestJobProvider
                initial={{
                    activeJobs: {},
                    addJob,
                    snapshot: { summary: {}, by_project: {} },
                    refresh: vi.fn(),
                }}
            >
                <MemoryRouter>
                    <LibraryPage />
                </MemoryRouter>
            </TestJobProvider>
        );
        await flush();
        expect(api.getLibrary).toHaveBeenCalledTimes(1);

        // Start sync
        await act(async () => {
            fireEvent.click(screen.getByRole('button', { name: /Sync now/i }));
            await Promise.resolve();
        });
        expect(addJob).toHaveBeenCalledWith('sync-1', 'arr_sync', expect.any(String), { link: '/' });
        expect(screen.getByText('Starting the sync...')).toBeInTheDocument();

        // Live progress update
        await act(async () => {
            pushJobState(prev => ({
                ...prev,
                activeJobs: {
                    'sync-1': { id: 'sync-1', status: 'running', progress: 45, message: 'Scanning Sonarr...' },
                },
            }));
        });
        expect(screen.getByText('Scanning Sonarr...')).toBeInTheDocument();
        expect(screen.getByText('45%')).toBeInTheDocument();

        // Sync completes
        await act(async () => {
            pushJobState(prev => ({
                ...prev,
                activeJobs: {
                    'sync-1': { id: 'sync-1', status: 'completed', progress: 100, message: 'Synced 3 titles.' },
                },
            }));
            await Promise.resolve();
            await Promise.resolve();
        });

        expect(screen.queryByText('Scanning Sonarr...')).not.toBeInTheDocument();
        expect(toast.success).toHaveBeenCalledTimes(1);
        expect(toast.success).toHaveBeenCalledWith('Synced 3 titles.');
        expect(api.getLibrary).toHaveBeenCalledTimes(2);

        // Subsequent ticks that still retain the completed sync job must not re-toast or re-fetch.
        await act(async () => {
            pushJobState(prev => ({
                ...prev,
                activeJobs: {
                    'sync-1': { id: 'sync-1', status: 'completed', progress: 100, message: 'Synced 3 titles.' },
                    'other-1': { id: 'other-1', status: 'running', progress: 20, message: 'Other job' },
                },
            }));
        });
        expect(toast.success).toHaveBeenCalledTimes(1);
        expect(api.getLibrary).toHaveBeenCalledTimes(2);
    });

    it('clears sync state and toasts once when a sync job fails, and stays stable when by_project is missing', async () => {
        api.syncArrAll.mockResolvedValue({ data: { job_id: 'sync-fail' } });
        const onRender = vi.fn();

        render(
            <TestJobProvider
                initial={{
                    activeJobs: {},
                    addJob: vi.fn(),
                    snapshot: { summary: {} },
                    refresh: vi.fn(),
                }}
            >
                <MemoryRouter>
                    <Profiler id="LibraryPage" onRender={onRender}>
                        <LibraryPage />
                    </Profiler>
                </MemoryRouter>
            </TestJobProvider>
        );
        await flush();

        // Missing snapshot.by_project ticks must preserve NO_COUNTS without re-rendering.
        onRender.mockClear();
        await act(async () => {
            pushJobState(prev => ({
                ...prev,
                snapshot: { summary: {} },
            }));
        });
        await act(async () => {
            pushJobState(prev => ({
                ...prev,
                snapshot: { summary: {}, by_project: {} },
            }));
        });
        expect(onRender).not.toHaveBeenCalled();

        // Start sync and fail it.
        await act(async () => {
            fireEvent.click(screen.getByRole('button', { name: /Sync now/i }));
            await Promise.resolve();
        });
        await act(async () => {
            pushJobState(prev => ({
                ...prev,
                activeJobs: {
                    'sync-fail': { id: 'sync-fail', status: 'failed', progress: 10, message: 'Sonarr unreachable.' },
                },
            }));
            await Promise.resolve();
        });

        expect(screen.queryByText('Starting the sync...')).not.toBeInTheDocument();
        expect(toast.error).toHaveBeenCalledTimes(1);
        expect(toast.error).toHaveBeenCalledWith('Sonarr unreachable.');
        expect(api.getLibrary).toHaveBeenCalledTimes(1);
    });

    it('mounts NewProjectModal lazily with defaultLanguage loaded from settings', async () => {
        renderLibrary({ summary: {}, by_project: {} });
        await flush();

        expect(NewProjectModalMock).not.toHaveBeenCalled();

        // Switch to Other tab and open New project modal
        fireEvent.click(screen.getByRole('tab', { name: /Other/i }));
        fireEvent.click(screen.getByRole('button', { name: /New project/i }));

        expect(NewProjectModalMock).toHaveBeenCalledTimes(1);
        expect(NewProjectModalMock.mock.calls[0][0]).toMatchObject({
            open: true,
            defaultLanguage: 'French',
        });
    });
});

describe('LibraryPage search over a sorted list (#640)', () => {
    const shownTitles = () => Array.from(document.querySelectorAll('li a'), a => a.textContent).filter(t => /^(Title|Éclair|alpha|Beta)/.test(t));
    // By attribute: getByLabelText takes seconds over a few hundred rows.
    const change = (label, value) => fireEvent.change(document.querySelector(`[aria-label="${label}"]`), { target: { value } });
    const search = (value) => change('Search titles', value);
    const load = async (series) => {
        api.getLibrary.mockResolvedValue({ data: { ...sampleLibrary, series } });
        renderLibrary();
        await flush();
    };
    const title = (name, over = {}) => ({ name, show_name: name, episode_count: 10, translated_count: 0, arr_source: 'sonarr', ...over });

    beforeEach(() => {
        invalidateLibraryCache();
        api.getArrStatus.mockResolvedValue({ data: { sonarr: { configured: true }, radarr: { configured: false } } });
        api.getSettings.mockResolvedValue({ data: { default_target_language: 'Greek' } });
    });

    it('does not sort while a title is searched, and shows the matches in order', async () => {
        await load(Array.from({ length: 300 }, (_, i) => title(`Title ${String(299 - i).padStart(3, '0')}`)));
        sortLibraryEntries.mockClear();
        for (const text of ['t', 'ti', 'title 29', 'TITLE 29']) search(text);
        expect(sortLibraryEntries).not.toHaveBeenCalled();
        expect(shownTitles()).toEqual(Array.from({ length: 10 }, (_, i) => `Title 29${i}`));
        change('Sort', 'priority');
        expect(sortLibraryEntries).toHaveBeenCalledTimes(1);
    });

    it('starts again with the first 200 rows after a search, a filter or another order', async () => {
        await load(Array.from({ length: 450 }, (_, i) => title(`Title ${String(i).padStart(3, '0')}`)));
        const more = () => fireEvent.click(Array.from(document.querySelectorAll('button')).find(b => b.textContent.startsWith('Show 200 more of')));
        expect(shownTitles()).toHaveLength(200);
        for (const narrow of [
            () => search('title'),
            () => change('Filter by status', 'pending'),
            () => change('Sort', 'missing'),
        ]) {
            more();
            expect(shownTitles()).toHaveLength(400);
            narrow();
            expect(shownTitles()).toHaveLength(200);
        }
    }, 20000);

    it('deselects a title the search hides', async () => {
        await load([title('alpha'), title('Beta')]);
        fireEvent.click(screen.getByLabelText('Select alpha'));
        fireEvent.click(screen.getByLabelText('Select Beta'));
        search('alp');
        search('');
        expect(screen.getByLabelText('Select alpha')).toBeChecked();
        expect(screen.getByLabelText('Select Beta')).not.toBeChecked();
    });

    it('orders by name as localeCompare does, and by priority and missing lines before the name', () => {
        const items = [
            title('Zeta', { translation_priority: 'high', translated_count: 9 }), title('alpha', { translation_priority: 'low' }),
            title('Éclair'), title('Beta', { translated_count: 9 }), { name: 'dir', show_name: '', episode_count: 20 },
        ];
        const order = (by) => sortLibraryEntries(items, by).map(e => e.item.name);
        const names = items.map(i => i.name);
        expect(order('name')).toEqual([...names].sort((a, b) => a.localeCompare(b)));
        expect(order('priority')).toEqual(['Zeta', 'Beta', 'dir', 'Éclair', 'alpha']);
        expect(order('missing')).toEqual(['dir', 'alpha', 'Éclair', 'Beta', 'Zeta']);
        expect(items.map(i => i.name)).toEqual(names);   // the page's list is left alone
    });
});
