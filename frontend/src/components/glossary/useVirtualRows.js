import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';

const DEFAULT_ESTIMATED_ROW_HEIGHT = 104;
const DEFAULT_VIEWPORT_HEIGHT = 600;
const DEFAULT_OVERSCAN = 6;

export function useVirtualRows({
    items,
    scrollRef,
    tbodyRef,
    estimatedRowHeight = DEFAULT_ESTIMATED_ROW_HEIGHT,
    overscan = DEFAULT_OVERSCAN,
    defaultViewportHeight = DEFAULT_VIEWPORT_HEIGHT,
    measureKey = null,
}) {
    const [scrollTop, setScrollTop] = useState(0);
    const [viewportHeight, setViewportHeight] = useState(defaultViewportHeight);
    const [measureVersion, setMeasureVersion] = useState(0);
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

    const {
        startIndex,
        endIndex,
        topSpacerHeight,
        bottomSpacerHeight,
        totalHeight,
        clampedScrollTop,
    } = useMemo(() => {
        const count = items.length;
        if (count === 0) {
            return {
                startIndex: 0,
                endIndex: -1,
                topSpacerHeight: 0,
                bottomSpacerHeight: 0,
                totalHeight: 0,
                clampedScrollTop: 0,
            };
        }

        const heightsMap = measuredHeightsRef.current;
        const effectiveViewport = viewportHeight > 0 ? viewportHeight : defaultViewportHeight;
        const heights = new Array(count);
        let total = 0;
        for (let i = 0; i < count; i++) {
            const uid = items[i].term?._uid;
            const h = (uid != null ? heightsMap.get(uid) : undefined) ?? estimatedRowHeight;
            heights[i] = h;
            total += h;
        }

        const maxScrollTop = Math.max(0, total - effectiveViewport);
        const effectiveScrollTop = Math.min(Math.max(0, scrollTop), maxScrollTop);
        const viewBottom = effectiveScrollTop + effectiveViewport;

        let offset = 0;
        let firstVisible = 0;
        let foundFirst = false;
        let lastVisible = count - 1;

        for (let i = 0; i < count; i++) {
            const h = heights[i];
            const rowEnd = offset + h;
            if (!foundFirst && rowEnd > effectiveScrollTop) {
                firstVisible = i;
                foundFirst = true;
            }
            if (foundFirst && offset >= viewBottom) {
                lastVisible = Math.max(firstVisible, i - 1);
                break;
            }
            offset = rowEnd;
        }

        const start = Math.max(0, firstVisible - overscan);
        const end = Math.min(count - 1, lastVisible + overscan);

        let topSpacer = 0;
        for (let i = 0; i < start; i++) {
            topSpacer += heights[i];
        }
        let bottomSpacer = 0;
        for (let i = end + 1; i < count; i++) {
            bottomSpacer += heights[i];
        }

        return {
            startIndex: start,
            endIndex: end,
            topSpacerHeight: topSpacer,
            bottomSpacerHeight: bottomSpacer,
            totalHeight: total,
            clampedScrollTop: effectiveScrollTop,
        };
    // measureVersion intentionally triggers recalculation when DOM row heights change
    // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [items, scrollTop, viewportHeight, defaultViewportHeight, estimatedRowHeight, overscan, measureVersion]);

    // If the list shrank below the current scroll offset, sync scrollTop back into range.
    useEffect(() => {
        if (scrollTop !== clampedScrollTop) {
            setScrollTop(clampedScrollTop);
            if (scrollRef.current && scrollRef.current.scrollTop !== clampedScrollTop) {
                scrollRef.current.scrollTop = clampedScrollTop;
            }
        }
    }, [scrollTop, clampedScrollTop, scrollRef]);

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
        setScrollTop(prev => (prev === nextTop ? prev : nextTop));
    }, []);

    const scrollToTop = useCallback(() => {
        if (scrollRef.current) {
            scrollRef.current.scrollTop = 0;
        }
        setScrollTop(0);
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
