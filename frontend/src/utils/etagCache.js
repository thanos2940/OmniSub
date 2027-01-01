const MAX_ENTRIES = 20;   // a full job log can be large: keep the last few only

// The last answers of a GET per id, for requests that are repeated now and then (not on a timer).
export const createEtagCache = (maxEntries = MAX_ENTRIES) => {
    const entries = new Map();   // id -> { etag, data }, least recently used first

    const remember = (id, entry) => {
        entries.delete(id);
        entries.set(id, entry);
        if (entries.size > maxEntries) entries.delete(entries.keys().next().value);
    };

    return {
        forget: (id) => { entries.delete(id); },

        // `request(etag)` answers with an axios response; `etag` is undefined when there is nothing to revalidate.
        // Resolves to the response data, the remembered data when the server answers 304.
        async fetch(id, request) {
            const known = entries.get(id);
            const res = await request(known?.etag);
            if (res?.status === 304 && known) {
                remember(id, known);
                return known.data;
            }
            const etag = res?.headers?.etag ?? res?.headers?.ETag;
            if (etag) remember(id, { etag, data: res.data });
            else entries.delete(id);
            return res?.data;
        },
    };
};
