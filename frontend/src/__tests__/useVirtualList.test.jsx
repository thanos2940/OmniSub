// #613: scrolling reads no layout, and a resized row does not rebuild the keys.
import { Profiler } from 'react';
import { render, act, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { useVirtualList } from '../hooks/useVirtualList';

const COUNT = 2000;
const ROW = 50;
let commits = 0;
let list = null;
let observers = [];
const getItemKey = vi.fn(i => `k${i}`);

class MockResizeObserver {
    constructor(callback) { this.callback = callback; this.targets = new Set(); observers.push(this); }
    observe(el) { this.targets.add(el); }
    unobserve(el) { this.targets.delete(el); }
    disconnect() { this.targets.clear(); }
}

function Rows() {
    list = useVirtualList({ count: COUNT, getItemKey, keysVersion: 1, estimateSize: ROW, overscan: 2 });
    const rows = [];
    for (let i = list.startIndex; i < list.endIndex; i += 1) {
        rows.push(<div key={i} data-row={i} ref={el => list.registerRow(`k${i}`, el)}>{i}</div>);
    }
    return (
        <div data-testid="scroller" ref={list.scrollContainerRef} onScroll={list.handleScroll}>
            <div ref={list.listContainerRef}>{rows}</div>
        </div>
    );
}

const resize = (index, height) => act(() => {
    const row = document.querySelector(`[data-row="${index}"]`);
    const observer = observers.find(o => o.targets.has(row));
    observer.callback([{ target: row, borderBoxSize: [{ blockSize: height }] }]);
});
const scrollTo = (el, top) => { el.scrollTop = top; fireEvent.scroll(el); };

describe('useVirtualList', () => {
    let rect;
    let offsetTopReads;
    let restore;

    const mount = () => {
        const { getByTestId } = render(<Profiler id="list" onRender={() => { commits += 1; }}><Rows /></Profiler>);
        return getByTestId('scroller');
    };

    beforeEach(() => {
        commits = 0;
        observers = [];
        offsetTopReads = 0;
        getItemKey.mockClear();
        vi.stubGlobal('ResizeObserver', MockResizeObserver);
        rect = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue({ height: 80 });
        const clientHeight = vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(500);
        const offsetTop = vi.spyOn(HTMLElement.prototype, 'offsetTop', 'get').mockImplementation(() => { offsetTopReads += 1; return 0; });
        restore = () => { rect.mockRestore(); clientHeight.mockRestore(); offsetTop.mockRestore(); };
    });
    afterEach(() => {
        restore();
        vi.unstubAllGlobals();
    });

    it('measures no row during a commit and commits once per scroll step', () => {
        const scroller = mount();
        commits = 0;
        for (let step = 1; step <= 10; step += 1) {
            scrollTo(scroller, step * 1000);
            expect(commits).toBe(step);
        }
        expect(rect).not.toHaveBeenCalled();
        expect(list.startIndex).toBe(10000 / ROW - 2);
    });

    it('keeps the keys and keyToIndex while 10 rows change height, and only moves the offsets', () => {
        mount();
        const before = list.keyToIndex;
        getItemKey.mockClear();
        for (let i = 0; i < 10; i += 1) resize(i, 70);
        expect(getItemKey).not.toHaveBeenCalled();
        expect(list.keyToIndex).toBe(before);
        expect(list.totalHeight).toBe(COUNT * ROW + 10 * 20);
    });

    it('reads no offsetTop while scrolling, and again when the viewport height changes', () => {
        const scroller = mount();
        offsetTopReads = 0;
        for (let i = 1; i <= 50; i += 1) scrollTo(scroller, i % 10);
        expect(offsetTopReads).toBe(0);
        vi.spyOn(scroller, 'clientHeight', 'get').mockReturnValue(700);
        scrollTo(scroller, 5);
        expect(offsetTopReads).toBeGreaterThan(0);
    });

    it('keeps the view in place when a row above it turns out taller', () => {
        const scroller = mount();
        scrollTo(scroller, 50000);
        resize(list.startIndex, 90);   // an overscanned row above the viewport
        expect(scroller.scrollTop).toBe(50040);
    });

    it('measures rows as they mount where there is no ResizeObserver', () => {
        vi.stubGlobal('ResizeObserver', undefined);
        mount();
        expect(rect).toHaveBeenCalled();
        expect(list.totalHeight).toBeGreaterThan(COUNT * ROW);
    });
});
