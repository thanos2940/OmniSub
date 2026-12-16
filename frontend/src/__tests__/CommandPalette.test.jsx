import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));

vi.mock('../api', () => ({
    api: {
        getLibrary: vi.fn(),
        getProjects: vi.fn(),
        syncArrAll: vi.fn(() => Promise.resolve({ data: {} })),
    },
}));

import { api } from '../api';
import CommandPalette from '../components/CommandPalette';
import {
    invalidateLibraryCache,
    DEFAULT_LIBRARY_CACHE_TTL_MS,
} from '../utils/libraryCache';

function LocationDisplay() {
    const location = useLocation();
    return <div data-testid="location">{location.pathname}</div>;
}

function renderPalette() {
    return render(
        <MemoryRouter initialEntries={['/']}>
            <CommandPalette />
            <LocationDisplay />
        </MemoryRouter>,
    );
}

const SAMPLE_LIBRARY = {
    universes: [
        { name: 'fate-universe', show_name: 'Fate Universe', type: 'parent', target_language: 'Spanish', episode_count: 3 },
    ],
    series: [
        { name: 'frieren', show_name: 'Frieren', type: 'series', arr_media_type: 'series', target_language: 'Spanish', episode_count: 28 },
    ],
    movies: [
        { name: 'spirited-away', show_name: 'Spirited Away', type: 'movie', arr_media_type: 'movie', target_language: 'French', episode_count: 1 },
    ],
    other: [
        { name: 'custom-ova', show_name: 'Custom OVA', type: 'series', target_language: 'German', episode_count: 4 },
    ],
    ignored: [
        { name: 'archived-show', show_name: 'Archived Show', type: 'series', target_language: 'Italian', episode_count: 12 },
    ],
};

function deferred() {
    let resolve;
    let reject;
    const promise = new Promise((res, rej) => {
        resolve = res;
        reject = rej;
    });
    return { promise, resolve, reject };
}

beforeEach(() => {
    vi.clearAllMocks();
    invalidateLibraryCache();
    api.getLibrary.mockResolvedValue({ data: SAMPLE_LIBRARY });
});

afterEach(() => {
    vi.restoreAllMocks();
});

describe('CommandPalette cached library loading', () => {
    it('calls api.getLibrary() (never api.getProjects()), flattens all five groups with real episode_count, and navigates on selection', async () => {
        renderPalette();

        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });

        expect(await screen.findByText('Frieren')).toBeInTheDocument();
        expect(api.getLibrary).toHaveBeenCalledTimes(1);
        expect(api.getProjects).not.toHaveBeenCalled();

        // All five groups are present with accurate episode counts
        expect(screen.getByText('Fate Universe')).toBeInTheDocument();
        expect(screen.getByText('→ Spanish (3 eps)')).toBeInTheDocument();

        expect(screen.getByText('Frieren')).toBeInTheDocument();
        expect(screen.getByText('→ Spanish (28 eps)')).toBeInTheDocument();

        expect(screen.getByText('Spirited Away')).toBeInTheDocument();
        expect(screen.getByText('→ French (1 eps)')).toBeInTheDocument();

        expect(screen.getByText('Custom OVA')).toBeInTheDocument();
        expect(screen.getByText('→ German (4 eps)')).toBeInTheDocument();

        expect(screen.getByText('Archived Show')).toBeInTheDocument();
        expect(screen.getByText('→ Italian (12 eps)')).toBeInTheDocument();

        // Category filtering works (Movies vs Series)
        const input = screen.getByPlaceholderText('Search titles, pages and actions...');
        fireEvent.change(input, { target: { value: 'Movies' } });
        expect(screen.getByText('Spirited Away')).toBeInTheDocument();
        expect(screen.queryByText('Frieren')).not.toBeInTheDocument();

        // Selecting navigates to /project/<encoded name>
        fireEvent.click(screen.getByText('Spirited Away'));
        expect(screen.getByTestId('location')).toHaveTextContent('/project/spirited-away');
    });

    it('reuses cached projects immediately on reopen within the fresh window without triggering a new request', async () => {
        const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(1_000_000);
        renderPalette();

        // First open fetches from /api/library
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
        expect(await screen.findByText('Frieren')).toBeInTheDocument();
        expect(api.getLibrary).toHaveBeenCalledTimes(1);

        // Close palette
        fireEvent.keyDown(window, { key: 'Escape' });
        await waitFor(() => {
            expect(screen.queryByPlaceholderText('Search titles, pages and actions...')).not.toBeInTheDocument();
        });

        // Advance time within fresh window and reopen
        nowSpy.mockReturnValue(1_000_000 + DEFAULT_LIBRARY_CACHE_TTL_MS - 1_000);
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });

        // Renders immediately from cache without another network call
        expect(screen.getByText('Frieren')).toBeInTheDocument();
        expect(screen.getByText('→ Spanish (28 eps)')).toBeInTheDocument();
        expect(api.getLibrary).toHaveBeenCalledTimes(1);
    });

    it('shows cached projects immediately after the fresh window expires and updates when background refresh resolves', async () => {
        const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(2_000_000);
        renderPalette();

        // First open populates cache
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
        expect(await screen.findByText('Frieren')).toBeInTheDocument();
        expect(api.getLibrary).toHaveBeenCalledTimes(1);

        // Close palette
        fireEvent.keyDown(window, { key: 'Escape' });
        await waitFor(() => {
            expect(screen.queryByPlaceholderText('Search titles, pages and actions...')).not.toBeInTheDocument();
        });

        // Prepare deferred background refresh
        const refreshDeferred = deferred();
        api.getLibrary.mockReturnValueOnce(refreshDeferred.promise);

        // Advance time past the fresh TTL and reopen
        nowSpy.mockReturnValue(2_000_000 + DEFAULT_LIBRARY_CACHE_TTL_MS + 1_000);
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });

        // Cached item is visible immediately while refresh is still pending
        expect(screen.getByText('Frieren')).toBeInTheDocument();
        expect(api.getLibrary).toHaveBeenCalledTimes(2);

        // Resolve background refresh with updated episode count and new title
        await act(async () => {
            refreshDeferred.resolve({
                data: {
                    universes: [],
                    series: [
                        { name: 'frieren', show_name: 'Frieren', type: 'series', target_language: 'Spanish', episode_count: 29 },
                        { name: 'dandadan', show_name: 'Dandadan', type: 'series', target_language: 'Spanish', episode_count: 12 },
                    ],
                    movies: [],
                    other: [],
                    ignored: [],
                },
            });
        });

        expect(await screen.findByText('Dandadan')).toBeInTheDocument();
        expect(screen.getByText('→ Spanish (29 eps)')).toBeInTheDocument();
    });

    it('deduplicates concurrent requests across rapid close/reopen while a fetch is in flight', async () => {
        const inflight = deferred();
        api.getLibrary.mockReturnValueOnce(inflight.promise);

        renderPalette();

        // Open palette (starts fetch #1)
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
        expect(screen.getByPlaceholderText('Search titles, pages and actions...')).toBeInTheDocument();
        expect(api.getLibrary).toHaveBeenCalledTimes(1);

        // Close and immediately reopen before fetch #1 settles
        fireEvent.keyDown(window, { key: 'Escape' });
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });

        // Still only 1 underlying API call
        expect(api.getLibrary).toHaveBeenCalledTimes(1);

        await act(async () => {
            inflight.resolve({ data: SAMPLE_LIBRARY });
        });

        expect(await screen.findByText('Frieren')).toBeInTheDocument();
    });

    it('ignores stale rejection when palette closes before request settles and keeps pages usable on error', async () => {
        const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
        const pendingReject = deferred();
        api.getLibrary.mockReturnValueOnce(pendingReject.promise);

        renderPalette();

        // Open then close before failure settles
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
        fireEvent.keyDown(window, { key: 'Escape' });

        await act(async () => {
            pendingReject.reject(new Error('network offline'));
            await Promise.resolve();
        });

        // Stale rejection ignored because palette was closed
        expect(consoleErrorSpy).not.toHaveBeenCalled();

        // Reopen when offline while staying open -> shows non-blocking error banner and keeps navigation usable
        api.getLibrary.mockRejectedValueOnce(new Error('backend unavailable'));
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });

        expect(await screen.findByText('Could not load your titles. Pages and commands still work.')).toBeInTheDocument();
        expect(screen.getByText('Settings')).toBeInTheDocument();
        fireEvent.click(screen.getByText('Settings'));
        expect(screen.getByTestId('location')).toHaveTextContent('/settings');
    });
});
