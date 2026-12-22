import { createContext, useContext, useState } from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getLibrary: vi.fn(),
        getArrStatus: vi.fn(),
        getSettings: vi.fn(),
    },
}));

const TestJobContext = createContext(null);
vi.mock('../context/JobContext', () => ({
    useJobs: () => useContext(TestJobContext),
}));

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../components/LibrarySyncModal', () => ({ default: () => null }));
vi.mock('../components/library/NewProjectModal', () => ({ default: () => null }));
vi.mock('../components/library/AddToUniverseModal', () => ({ default: () => null }));
vi.mock('../components/project/modals/EmbeddedTracksModal', () => ({ default: () => null }));

import { api } from '../api';
import CommandPalette from '../components/CommandPalette';
import LibraryPage from '../components/library/LibraryPage';
import { getCachedLibraryProjects, invalidateLibraryCache } from '../utils/libraryCache';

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
