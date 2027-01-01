// #642: new log lines build new items only.
import { renderHook } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { computeIncrementalLogItems, useIncrementalLogItems } from '../components/common/useIncrementalLogItems';

const build = vi.fn(text => ({ text }));
const lines = (from, to) => Array.from({ length: to - from }, (_, i) => `line ${from + i}`);
const next = (prevRaw, prevItems, raw) => computeIncrementalLogItems(prevRaw, prevItems, raw, build);
const start = (raw) => { const items = next(null, [], raw); build.mockClear(); return items; };
const texts = (items) => items.map(i => i.text);

beforeEach(() => build.mockClear());

describe('computeIncrementalLogItems', () => {
    it('builds 5 items when 5 lines join 2000', () => {
        const before = lines(0, 2000);
        const items = start(before);
        const after = lines(0, 2005);
        const result = next(before, items, after);
        expect(build).toHaveBeenCalledTimes(5);
        expect(result[0]).toBe(items[0]);
        expect(result[1999]).toBe(items[1999]);
        expect(texts(result)).toEqual(after);
    });

    it('builds 5 items when a window of 500 lines moves by 5', () => {
        const before = lines(0, 500);
        const items = start(before);
        const after = lines(5, 505);
        const result = next(before, items, after);
        expect(build).toHaveBeenCalledTimes(5);
        expect(result[0]).toBe(items[5]);
        expect(texts(result)).toEqual(after);
    });

    it('returns the same items for the same lines in a new array', () => {
        const items = start(['a', 'b']);
        expect(next(['a', 'b'], items, ['a', 'b'])).toBe(items);
        expect(build).not.toHaveBeenCalled();
    });

    it.each([
        ['repeated lines, appended', ['a', '', '', 'a', ''], ['a', '', '', 'a', '', 'a', 'x']],
        ['repeated lines, moved', ['', '', 'a', '', ''], ['a', '', '', 'b', '']],
        ['all lines the same', ['', '', ''], ['', '', '', '', '']],
        ['a shorter log', ['a', 'b', 'c', 'd'], ['a', 'b']],
        ['the last lines only', ['a', 'b', 'c', 'd'], ['c', 'd']],
        ['another log', ['a', 'b'], ['x', 'y', 'z']],
        ['another log with the same first line', ['a', 'b', 'c'], ['a', 'x', 'c']],
        ['the log starting over', ['a', 'b', 'c'], ['a']],
    ])('always shows exactly the new lines: %s', (_name, before, after) => {
        expect(texts(next(before, start(before), after))).toEqual(after);
    });

    it('gives up after a few tries on a long log of repeated lines, and is still right', () => {
        const before = [...Array(3000).fill(''), 'end'];
        const after = [...Array(3000).fill(''), 'other'];
        const isSame = vi.fn(Object.is);
        const items = start(before);
        expect(texts(computeIncrementalLogItems(before, items, after, build, isSame))).toEqual(after);
        expect(isSame.mock.calls.length).toBeLessThan(40 * 3001);
    });

    it('is empty for no lines', () => {
        const items = start(['a']);
        expect(next(['a'], items, [])).toEqual([]);
        expect(next(['a'], items, undefined)).toEqual([]);
    });
});

describe('useIncrementalLogItems', () => {
    it('carries the items over from render to render, and compares entries with isSame', () => {
        const entry = (seq) => ({ seq, text: `l${seq}` });
        const buildEntry = vi.fn(e => ({ ...e }));
        const isSame = (a, b) => a.seq === b.seq;
        const { result, rerender } = renderHook(({ log }) => useIncrementalLogItems(log, buildEntry, isSame),
            { initialProps: { log: [1, 2, 3].map(entry) } });
        const first = result.current;
        buildEntry.mockClear();
        rerender({ log: [2, 3, 4].map(entry) });   // new objects, as every answer of the server
        expect(buildEntry).toHaveBeenCalledTimes(1);
        expect(result.current[0]).toBe(first[1]);
        rerender({ log: [2, 3, 4].map(entry) });
        expect(buildEntry).toHaveBeenCalledTimes(1);
        rerender({ log: [] });
        expect(result.current).toEqual([]);
    });
});
