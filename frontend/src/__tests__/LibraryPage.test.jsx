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
import LibraryPage from '../components/library/LibraryPage';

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
