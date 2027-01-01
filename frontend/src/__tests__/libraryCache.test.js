// #639: the shared library list revalidates with its ETag.
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../api', () => ({ api: { getLibrary: vi.fn() } }));

import { api } from '../api';
import {
    DEFAULT_LIBRARY_CACHE_TTL_MS, fetchLibraryProjects, getCachedLibraryProjects, invalidateLibraryCache, seedLibraryCache,
} from '../utils/libraryCache';

const LIBRARY = { series: [{ name: 'A' }], movies: [{ name: 'B' }] };

describe('libraryCache', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        invalidateLibraryCache();
        api.getLibrary.mockReset();
    });
    afterEach(() => vi.useRealTimers());

    it('sends the ETag on each of 4 expirations and keeps the same array through 304s', async () => {
        api.getLibrary
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"1"' }, data: LIBRARY })
            .mockResolvedValue({ status: 304, headers: { etag: 'W/"1"' }, data: '' });
        const first = await fetchLibraryProjects();
        for (let i = 0; i < 4; i += 1) {
            vi.advanceTimersByTime(DEFAULT_LIBRARY_CACHE_TTL_MS);
            expect(getCachedLibraryProjects().isFresh).toBe(false);
            expect(await fetchLibraryProjects()).toBe(first);
            expect(getCachedLibraryProjects()).toEqual({ projects: first, isFresh: true });
        }
        expect(first.map(p => p.name)).toEqual(['A', 'B']);
        expect(api.getLibrary.mock.calls).toEqual([[], ...Array(4).fill([{ etag: 'W/"1"' }])]);
    });

    it('uses the ETag it was seeded with, and takes a changed library', async () => {
        seedLibraryCache(LIBRARY, 'W/"seed"');
        await fetchLibraryProjects();
        expect(api.getLibrary).not.toHaveBeenCalled();

        vi.advanceTimersByTime(DEFAULT_LIBRARY_CACHE_TTL_MS);
        api.getLibrary.mockResolvedValue({ status: 200, headers: { etag: 'W/"2"' }, data: { series: [{ name: 'C' }] } });
        expect((await fetchLibraryProjects()).map(p => p.name)).toEqual(['C']);
        expect(api.getLibrary).toHaveBeenCalledWith({ etag: 'W/"seed"' });
    });

    it('asks without an ETag after it was invalidated, even for an answer still on its way', async () => {
        let answer;
        seedLibraryCache(LIBRARY, 'W/"1"');
        vi.advanceTimersByTime(DEFAULT_LIBRARY_CACHE_TTL_MS);
        api.getLibrary.mockReturnValueOnce(new Promise(resolve => { answer = resolve; }));
        const late = fetchLibraryProjects();
        invalidateLibraryCache();
        answer({ status: 304, headers: { etag: 'W/"1"' } });
        expect((await late).map(p => p.name)).toEqual(['A', 'B']);
        expect(getCachedLibraryProjects().projects).toBeNull();

        api.getLibrary.mockResolvedValue({ status: 200, headers: {}, data: LIBRARY });
        await fetchLibraryProjects();
        expect(api.getLibrary).toHaveBeenLastCalledWith();
    });
});
