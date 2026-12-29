import { Profiler } from 'react';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const { rowRenderStats, ROW_ICON_NAMES } = vi.hoisted(() => ({
    rowRenderStats: { count: 0 },
    ROW_ICON_NAMES: new Set([
        'Film', 'Tv', 'Settings', 'Library', 'ShieldAlert',
        'Activity', 'Server', 'Plane', 'ScrollText', 'RefreshCw',
        'Moon', 'Monitor', 'Pause', 'Play',
    ]),
}));

vi.mock('lucide-react', async (importOriginal) => {
    const actual = await importOriginal();
    const wrapped = { ...actual };
    for (const name of ROW_ICON_NAMES) {
        const OriginalIcon = actual[name];
        if (OriginalIcon) {
            wrapped[name] = function TrackedIcon(props) {
                rowRenderStats.count += 1;
                return <OriginalIcon {...props} />;
            };
        }
    }
    return wrapped;
});

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
const jobActions = { addJob: vi.fn() };
vi.mock('../context/JobContext', () => ({ useJobActions: () => jobActions }));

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
    fetchLibraryProjects,
    getCachedLibraryProjects,
    invalidateLibraryCache,
    seedLibraryCache,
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
    rowRenderStats.count = 0;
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

function buildLargeLibrary(count = 500) {
    return {
        universes: [],
        series: Array.from({ length: count }, (_, idx) => {
            const num = idx + 1;
            return {
                name: `show-${num}`,
                show_name: `Show ${num}`,
                type: 'series',
                arr_media_type: 'series',
                target_language: 'Spanish',
                episode_count: 12,
            };
        }),
        movies: [],
        other: [],
        ignored: [],
    };
}

describe('CommandPalette search capping, row memoization, and batched selection reset', () => {
    it('caps broad non-empty search results at 50 rows on a 500-project library while still finding exact matches past index 50', async () => {
        api.getLibrary.mockResolvedValue({ data: buildLargeLibrary(500) });

        renderPalette();
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });

        // Empty query keeps 8-project cap (7 pages + 5 actions + 8 projects = 20 rows)
        expect(await screen.findByText('Show 1')).toBeInTheDocument();
        expect(screen.getByText('Show 8')).toBeInTheDocument();
        expect(screen.queryByText('Show 9')).not.toBeInTheDocument();

        const input = screen.getByPlaceholderText('Search titles, pages and actions...');

        // Broad query 'e' matches every project subtitle ('eps)'), but must cap mounted rows at 50
        rowRenderStats.count = 0;
        fireEvent.change(input, { target: { value: 'e' } });
        const mountedRowCount = rowRenderStats.count;
        expect(mountedRowCount).toBeLessThanOrEqual(50);
        expect(mountedRowCount).toBe(50);

        // Exact title query finds a project well past index 50
        fireEvent.change(input, { target: { value: 'Show 450' } });
        expect(screen.getByText('Show 450')).toBeInTheDocument();
        expect(screen.queryByText('Show 1')).not.toBeInTheDocument();

        fireEvent.keyDown(input, { key: 'Enter' });
        expect(screen.getByTestId('location')).toHaveTextContent('/project/show-450');
    });

    it('re-renders only the two changed rows on ArrowDown, ArrowUp, and hover, and batches typing from a non-zero selection into a single commit', async () => {
        api.getLibrary.mockResolvedValue({ data: buildLargeLibrary(500) });

        const commits = [];
        const onRender = (_id, phase) => {
            commits.push(phase);
        };

        render(
            <MemoryRouter initialEntries={['/']}>
                <Profiler id="command-palette" onRender={onRender}>
                    <CommandPalette />
                </Profiler>
                <LocationDisplay />
            </MemoryRouter>,
        );

        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
        expect(await screen.findByText('Show 1')).toBeInTheDocument();

        const input = screen.getByPlaceholderText('Search titles, pages and actions...');
        fireEvent.change(input, { target: { value: 'e' } });
        expect(screen.getByText('Show 1')).toBeInTheDocument();

        // ArrowDown from 0 -> 1 should only re-render the 2 affected rows
        rowRenderStats.count = 0;
        fireEvent.keyDown(input, { key: 'ArrowDown' });
        expect(rowRenderStats.count).toBe(2);

        // ArrowUp from 1 -> 0 should only re-render the 2 affected rows
        rowRenderStats.count = 0;
        fireEvent.keyDown(input, { key: 'ArrowUp' });
        expect(rowRenderStats.count).toBe(2);

        // Hovering a non-selected row should only re-render the 2 affected rows
        rowRenderStats.count = 0;
        const targetRowTitle = screen.getByText('Show 1');
        fireEvent.mouseEnter(targetRowTitle);
        expect(rowRenderStats.count).toBe(2);

        // Now selectedIndex is non-zero; typing a new query must batch setQuery + setSelectedIndex(0) into 1 commit
        commits.length = 0;
        fireEvent.change(input, { target: { value: 'Show 450' } });
        expect(commits.length).toBe(1);

        // Pressing Enter selects the reset row 0 ('Show 450')
        fireEvent.keyDown(input, { key: 'Enter' });
        expect(screen.getByTestId('location')).toHaveTextContent('/project/show-450');
    });

    it('handles empty search results and shrinking lists after background refresh safely', async () => {
        const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(3_000_000);
        api.getLibrary.mockResolvedValueOnce({ data: buildLargeLibrary(10) });

        renderPalette();
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
        expect(await screen.findByText('Show 8')).toBeInTheDocument();

        const input = screen.getByPlaceholderText('Search titles, pages and actions...');

        // Empty result set: ArrowDown, ArrowUp, Enter should not throw or navigate
        fireEvent.change(input, { target: { value: 'zzz-no-such-item' } });
        expect(screen.getByText(/No results found for/i)).toBeInTheDocument();
        fireEvent.keyDown(input, { key: 'ArrowDown' });
        fireEvent.keyDown(input, { key: 'ArrowUp' });
        fireEvent.keyDown(input, { key: 'Enter' });
        expect(screen.getByTestId('location')).toHaveTextContent('/');

        // Close and reopen past TTL with a deferred background refresh that shrinks the list
        fireEvent.keyDown(window, { key: 'Escape' });
        await waitFor(() => {
            expect(screen.queryByPlaceholderText('Search titles, pages and actions...')).not.toBeInTheDocument();
        });

        const refreshDeferred = deferred();
        api.getLibrary.mockReturnValueOnce(refreshDeferred.promise);
        nowSpy.mockReturnValue(3_000_000 + DEFAULT_LIBRARY_CACHE_TTL_MS + 1_000);
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });

        const reopenedInput = screen.getByPlaceholderText('Search titles, pages and actions...');
        // Reopening resets query to '' and selection to 0
        expect(reopenedInput).toHaveValue('');

        // Filter to Show 1..Show 10 (10 items) and move selection to index 9 ('Show 10')
        fireEvent.change(reopenedInput, { target: { value: 'Show ' } });
        for (let i = 0; i < 9; i++) {
            fireEvent.keyDown(reopenedInput, { key: 'ArrowDown' });
        }

        // Background refresh shrinks matching projects to only 2 items
        await act(async () => {
            refreshDeferred.resolve({
                data: {
                    universes: [],
                    series: [
                        { name: 'show-1', show_name: 'Show 1', type: 'series', target_language: 'Spanish', episode_count: 12 },
                        { name: 'show-2', show_name: 'Show 2', type: 'series', target_language: 'Spanish', episode_count: 12 },
                    ],
                    movies: [],
                    other: [],
                    ignored: [],
                },
            });
        });

        // Pressing Enter with clamped selection selects the last remaining item ('Show 2')
        fireEvent.keyDown(reopenedInput, { key: 'Enter' });
        expect(screen.getByTestId('location')).toHaveTextContent('/project/show-2');
    });

    it('reuses cache primed via seedLibraryCache without issuing a duplicate api.getLibrary call', async () => {
        seedLibraryCache(SAMPLE_LIBRARY);

        renderPalette();
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });

        expect(screen.getByText('Frieren')).toBeInTheDocument();
        expect(screen.getByText('Spirited Away')).toBeInTheDocument();
        expect(api.getLibrary).not.toHaveBeenCalled();
    });

    it('prevents an older in-flight fetchLibraryProjects response from overwriting newer seedLibraryCache data', async () => {
        const staleFetch = deferred();
        api.getLibrary.mockReturnValueOnce(staleFetch.promise);

        const fetchPromise = fetchLibraryProjects();

        seedLibraryCache({
            universes: [],
            series: [
                { name: 'fresh-show', show_name: 'Fresh Show', type: 'series', target_language: 'Greek', episode_count: 10 },
            ],
            movies: [],
            other: [],
            ignored: [],
        });

        staleFetch.resolve({ data: SAMPLE_LIBRARY });
        await fetchPromise;

        const cached = getCachedLibraryProjects();
        expect(cached.isFresh).toBe(true);
        expect(cached.projects.map((p) => p.name)).toEqual(['fresh-show']);
    });
});
