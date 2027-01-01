import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';

const DEFAULT_ESTIMATED_ROW_HEIGHT = 104;
const DEFAULT_VIEWPORT_HEIGHT = 600;
const DEFAULT_OVERSCAN = 6;

function findStartIndex(offsets, count, targetOffset) {
    if (count <= 0) return 0;
    let lo = 0;
    let hi = count - 1;
    while (lo < hi) {
        const mid = (lo + hi) >>> 1;
        if (offsets[mid + 1] <= targetOffset) {
            lo = mid + 1;
        } else {
            hi = mid;
        }
    }
    return lo;
}

function findEndIndex(offsets, count, targetEndOffset) {
    if (count <= 0) return 0;
    let lo = 0;
    let hi = count;
    while (lo < hi) {
        const mid = (lo + hi) >>> 1;
        if (offsets[mid] < targetEndOffset) {
            lo = mid + 1;
        } else {
            hi = mid;
        }
    }
    return lo;
}

function computeWindow(scrollTop, effectiveViewport, offsets, count, overscan) {
    if (count <= 0) {
        return {
            startIndex: 0,
            endIndex: -1,
            topSpacerHeight: 0,
            bottomSpacerHeight: 0,
            totalHeight: 0,
            clampedScrollTop: 0,
        };
    }

    const totalHeight = offsets[count];
    const maxScrollTop = Math.max(0, totalHeight - effectiveViewport);
    const clampedScrollTop = Math.min(Math.max(0, scrollTop), maxScrollTop);
    const viewBottom = clampedScrollTop + effectiveViewport;

    const firstVisible = findStartIndex(offsets, count, clampedScrollTop);
    const rawEnd = findEndIndex(offsets, count, viewBottom);
    const lastVisible = Math.max(firstVisible, rawEnd - 1);

    const startIndex = Math.max(0, firstVisible - overscan);
    const endIndex = Math.min(count - 1, lastVisible + overscan);

    const topSpacerHeight = offsets[startIndex];
    const bottomSpacerHeight = Math.max(0, totalHeight - offsets[endIndex + 1]);

    return {
        startIndex,
        endIndex,
        topSpacerHeight,
        bottomSpacerHeight,
        totalHeight,
        clampedScrollTop,
    };
}

// `layoutKey` changes when other rows are listed or their order changes; without it every new `items` array counts.
export function useVirtualRows({
    items,
    layoutKey = items,
    scrollRef,
    tbodyRef,
    estimatedRowHeight = DEFAULT_ESTIMATED_ROW_HEIGHT,
    overscan = DEFAULT_OVERSCAN,
    defaultViewportHeight = DEFAULT_VIEWPORT_HEIGHT,
    measureKey = null,
}) {
    const scrollTopRef = useRef(0);
    const [viewportHeight, setViewportHeight] = useState(defaultViewportHeight);
    const [measureVersion, setMeasureVersion] = useState(0);
    const [windowTick, setWindowTick] = useState(0);
    const measuredHeightsRef = useRef(new Map());

    // Track scroll container height via ResizeObserver when available (falls back to defaultViewportHeight in JSDOM).
    useLayoutEffect(() => {
        const el = scrollRef.current;
        if (!el) return undefined;

        const updateViewport = () => {
            const h = el.clientHeight;
            if (h > 0) {
                setViewportHeight(prev => (prev === h ? prev : h));
            }
        };

        updateViewport();

        if (typeof ResizeObserver === 'undefined') return undefined;
        const observer = new ResizeObserver(updateViewport);
        observer.observe(el);
        return () => observer.disconnect();
    }, [scrollRef]);

    const itemsRef = useRef(items);
    itemsRef.current = items;
    const itemCount = items.length;

    // Build prefix-sum offsets in one pass; only rebuilds when the listed rows, the estimate, or measured heights change.
    const offsets = useMemo(() => {
        void measureVersion;
        void layoutKey;
        const rows = itemsRef.current;
        const arr = new Float64Array(itemCount + 1);
        const heightsMap = measuredHeightsRef.current;
        for (let i = 0; i < itemCount; i++) {
            const uid = rows[i].term?._uid;
            const h = (uid != null ? heightsMap.get(uid) : undefined) ?? estimatedRowHeight;
            arr[i + 1] = arr[i] + h;
        }
        return arr;
    }, [layoutKey, itemCount, estimatedRowHeight, measureVersion]);

    const effectiveViewport = viewportHeight > 0 ? viewportHeight : defaultViewportHeight;

    const offsetsRef = useRef(offsets);
    offsetsRef.current = offsets;
    const countRef = useRef(itemCount);
    countRef.current = itemCount;
    const effectiveViewportRef = useRef(effectiveViewport);
    effectiveViewportRef.current = effectiveViewport;
    const overscanRef = useRef(overscan);
    overscanRef.current = overscan;

    const {
        startIndex,
        endIndex,
        topSpacerHeight,
        bottomSpacerHeight,
        totalHeight,
        clampedScrollTop,
    } = useMemo(() => {
        void windowTick;
        return computeWindow(
            scrollTopRef.current,
            effectiveViewport,
            offsets,
            itemCount,
            overscan
        );
    }, [offsets, itemCount, effectiveViewport, overscan, windowTick]);

    const lastRangeRef = useRef({ startIndex, endIndex });
    lastRangeRef.current = { startIndex, endIndex };

    // If the list shrank below the current scroll offset, sync scrollTop back into range.
    useEffect(() => {
        if (scrollTopRef.current !== clampedScrollTop) {
            scrollTopRef.current = clampedScrollTop;
            if (scrollRef.current && scrollRef.current.scrollTop !== clampedScrollTop) {
                scrollRef.current.scrollTop = clampedScrollTop;
            }
        }
    }, [clampedScrollTop, totalHeight, scrollRef]);

    const measureVisibleRows = useCallback(() => {
        const tbody = tbodyRef.current;
        if (!tbody) return;
        const rows = tbody.querySelectorAll('tr[data-row-uid]');
        if (rows.length === 0) return;

        const totals = new Map();
        for (let i = 0; i < rows.length; i++) {
            const el = rows[i];
            const uid = el.getAttribute('data-row-uid');
            if (!uid) continue;
            const h = el.getBoundingClientRect().height || el.offsetHeight;
            if (h > 0) {
                totals.set(uid, (totals.get(uid) || 0) + h);
            }
        }

        if (totals.size === 0) return;

        let changed = false;
        for (const [uid, h] of totals.entries()) {
            const prev = measuredHeightsRef.current.get(uid);
            if (prev === undefined || Math.abs(prev - h) > 0.5) {
                measuredHeightsRef.current.set(uid, h);
                changed = true;
            }
        }
        if (changed) {
            setMeasureVersion(v => v + 1);
        }
    }, [tbodyRef]);

    // Measure mounted rows after layout (including when the visible window or expanded diff accordion changes).
    useLayoutEffect(() => {
        measureVisibleRows();
    }, [measureVisibleRows, startIndex, endIndex, measureKey]);

    // Observe tbody size changes for dynamic row height updates (e.g. text wrapping or accordion expansion).
    useLayoutEffect(() => {
        const tbody = tbodyRef.current;
        if (!tbody || typeof ResizeObserver === 'undefined') return undefined;
        const observer = new ResizeObserver(measureVisibleRows);
        observer.observe(tbody);
        return () => observer.disconnect();
    }, [tbodyRef, measureVisibleRows]);

    const visibleItems = useMemo(() => {
        if (endIndex < startIndex) return [];
        return items.slice(startIndex, endIndex + 1);
    }, [items, startIndex, endIndex]);

    const onScroll = useCallback((e) => {
        const nextTop = e.currentTarget.scrollTop;
        scrollTopRef.current = nextTop;
        const next = computeWindow(
            nextTop,
            effectiveViewportRef.current,
            offsetsRef.current,
            countRef.current,
            overscanRef.current
        );
        const prev = lastRangeRef.current;
        if (next.startIndex !== prev.startIndex || next.endIndex !== prev.endIndex) {
            setWindowTick(t => t + 1);
        }
    }, []);

    const scrollToTop = useCallback(() => {
        if (scrollRef.current) {
            scrollRef.current.scrollTop = 0;
        }
        scrollTopRef.current = 0;
        const next = computeWindow(
            0,
            effectiveViewportRef.current,
            offsetsRef.current,
            countRef.current,
            overscanRef.current
        );
        const prev = lastRangeRef.current;
        if (next.startIndex !== prev.startIndex || next.endIndex !== prev.endIndex) {
            setWindowTick(t => t + 1);
        }
    }, [scrollRef]);

    return {
        visibleItems,
        startIndex,
        endIndex,
        topSpacerHeight,
        bottomSpacerHeight,
        totalHeight,
        onScroll,
        scrollToTop,
    };
}
