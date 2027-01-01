// #636: a repeated GET is answered from memory when the server says 304.
import { describe, it, expect, vi } from 'vitest';
import { createEtagCache } from '../utils/etagCache';

const ok = (etag, data) => ({ status: 200, headers: { etag }, data });

describe('createEtagCache', () => {
    it('sends the ETag from the second request on and gives the same data back on 304', async () => {
        const cache = createEtagCache();
        const data = { logs: ['a'] };
        const request = vi.fn().mockResolvedValueOnce(ok('W/"1"', data)).mockResolvedValueOnce({ status: 304, headers: {}, data: '' });
        expect(await cache.fetch('j1', request)).toBe(data);
        expect(await cache.fetch('j1', request)).toBe(data);
        expect(request.mock.calls).toEqual([[undefined], ['W/"1"']]);
    });

    it('replaces the answer on 200, and keeps ids apart', async () => {
        const cache = createEtagCache();
        await cache.fetch('a', async () => ok('W/"a1"', 'A1'));
        const requestB = vi.fn(async () => ok('W/"b1"', 'B1'));
        await cache.fetch('b', requestB);
        expect(requestB).toHaveBeenCalledWith(undefined);
        expect(await cache.fetch('a', async () => ok('W/"a2"', 'A2'))).toBe('A2');
        const again = vi.fn(async () => ({ status: 304 }));
        expect(await cache.fetch('a', again)).toBe('A2');
        expect(again).toHaveBeenCalledWith('W/"a2"');
    });

    it('forgets on request, when an answer has no ETag, and the least recently used beyond its size', async () => {
        const cache = createEtagCache(2);
        const probe = async (id) => {
            const request = vi.fn(async () => ({ status: 200, headers: {}, data: null }));
            await cache.fetch(id, request);
            return request.mock.calls[0][0];
        };
        await cache.fetch('a', async () => ok('"a"', 1));
        cache.forget('a');
        expect(await probe('a')).toBeUndefined();

        await cache.fetch('a', async () => ok('"a"', 1));
        await cache.fetch('b', async () => ok('"b"', 2));
        await cache.fetch('a', async () => ({ status: 304 }));   // used again: b is now the oldest
        await cache.fetch('c', async () => ok('"c"', 3));
        expect(await probe('b')).toBeUndefined();
        expect(await probe('a')).toBe('"a"');
        expect(await probe('a')).toBeUndefined();   // that last answer had no ETag
    });

    it('lets errors through and keeps what it knew', async () => {
        const cache = createEtagCache();
        await cache.fetch('a', async () => ok('"a"', 'A'));
        await expect(cache.fetch('a', async () => { throw new Error('offline'); })).rejects.toThrow('offline');
        expect(await cache.fetch('a', async () => ({ status: 304 }))).toBe('A');
    });
});
