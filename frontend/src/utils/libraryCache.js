import { api } from '../api';

export const LIBRARY_GROUPS = ['universes', 'series', 'movies', 'other', 'ignored'];
export const DEFAULT_LIBRARY_CACHE_TTL_MS = 30_000;

let cachedProjects = null;
let cachedEtag = null;      // of the answer cachedProjects came from
let cachedAt = 0;
let inflightPromise = null;
let requestSeq = 0;

export function flattenLibraryProjects(data) {
    if (!data || typeof data !== 'object') return [];
    return LIBRARY_GROUPS.flatMap((group) => (Array.isArray(data[group]) ? data[group] : []));
}

export function getCachedLibraryProjects(now = Date.now(), ttlMs = DEFAULT_LIBRARY_CACHE_TTL_MS) {
    if (cachedProjects === null) {
        return { projects: null, isFresh: false };
    }
    return {
        projects: cachedProjects,
        isFresh: (now - cachedAt) < ttlMs,
    };
}

export function fetchLibraryProjects({ force = false, ttlMs = DEFAULT_LIBRARY_CACHE_TTL_MS } = {}) {
    const now = Date.now();
    if (!force && cachedProjects !== null && (now - cachedAt) < ttlMs) {
        return Promise.resolve(cachedProjects);
    }
    if (!force && inflightPromise) {
        return inflightPromise;
    }

    const seq = ++requestSeq;
    const known = cachedProjects;
    const promise = (known !== null && cachedEtag ? api.getLibrary({ etag: cachedEtag }) : api.getLibrary())
        .then((res) => {
            const nextEtag = res?.headers?.etag ?? res?.headers?.ETag ?? null;
            if (res?.status === 304 && known !== null) {
                if (seq === requestSeq) {
                    cachedAt = Date.now();
                    if (nextEtag) cachedEtag = nextEtag;
                }
                return known;
            }
            const flattened = flattenLibraryProjects(res?.data);
            if (seq === requestSeq) {
                cachedProjects = flattened;
                cachedEtag = nextEtag;
                cachedAt = Date.now();
            }
            return flattened;
        })
        .finally(() => {
            if (inflightPromise === promise) {
                inflightPromise = null;
            }
        });

    inflightPromise = promise;
    return promise;
}

export function seedLibraryCache(data, etag = null) {
    if (!data || typeof data !== 'object') return [];
    const flattened = flattenLibraryProjects(data);
    cachedProjects = flattened;
    cachedEtag = etag;
    cachedAt = Date.now();
    inflightPromise = null;
    requestSeq += 1;
    return flattened;
}

export function invalidateLibraryCache() {
    cachedProjects = null;
    cachedEtag = null;
    cachedAt = 0;
    inflightPromise = null;
    requestSeq += 1;
}
