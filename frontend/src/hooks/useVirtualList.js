import { useState, useRef, useEffect, useCallback, useMemo } from 'react';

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

function computeRange(scrollTop, viewportHeight, offsets, count, listOffsetTop, overscan, fallbackCount) {
    if (count <= 0) {
        return { startIndex: 0, endIndex: 0 };
    }
    const relativeTop = Math.max(0, scrollTop - listOffsetTop);
    if (viewportHeight <= 0) {
        if (relativeTop <= 0) {
            return { startIndex: 0, endIndex: Math.min(count, fallbackCount) };
        }
        const rawStart = findStartIndex(offsets, count, relativeTop);
        const startIndex = Math.max(0, rawStart - overscan);
        const endIndex = Math.min(count, rawStart + fallbackCount);
        return { startIndex, endIndex };
    }
    const rawStart = findStartIndex(offsets, count, relativeTop);
    const rawEnd = findEndIndex(offsets, count, relativeTop + viewportHeight);
    const startIndex = Math.max(0, rawStart - overscan);
    const endIndex = Math.min(count, Math.max(rawStart + 1, rawEnd) + overscan);
    return { startIndex, endIndex };
}

/**
 * Bidirectional viewport virtualization hook with dynamic ResizeObserver row
 * measurement and a bounded initial-slice fallback when clientHeight is 0
 * (e.g. JSDOM tests without mocked layout dimensions).
 */
export function useVirtualList({
    count,
    getItemKey,
    keysVersion,
    estimateSize = 96,
    overscan = 10,
    fallbackCount = 60,
}) {
    const scrollContainerRef = useRef(null);
    const listContainerRef = useRef(null);
    const getItemKeyRef = useRef(getItemKey);
    getItemKeyRef.current = getItemKey;

    const heightsRef = useRef(new Map());
    const keyToElementRef = useRef(new Map());
    const elementToKeyRef = useRef(new WeakMap());
    const rowObserverRef = useRef(null);

    const scrollTopRef = useRef(0);
    const viewportHeightRef = useRef(0);
    const listOffsetTopRef = useRef(0);

    const [measureVersion, setMeasureVersion] = useState(0);
    const [windowTick, setWindowTick] = useState(0);

    // The keys and the key -> visibleIndex lookup depend on the structure of the list
    // only, so a row that changes height leaves them (and what consumers derive from
    // `keyToIndex`) alone. When callers pass `keysVersion`, rebuild only on structural key changes
    // rather than `getItemKey` identity changes; when omitted, remain backwards
    // compatible by tracking `getItemKey`.
    const keyDep = keysVersion !== undefined ? keysVersion : getItemKey;
    const { keys, keyToIndex } = useMemo(() => {
        void keyDep;
        const list = new Array(count);
        const map = new Map();
        const resolveKey = getItemKeyRef.current;
        for (let i = 0; i < count; i++) {
            const key = resolveKey(i);
            list[i] = key;
            map.set(key, i);
        }
        return { keys: list, keyToIndex: map };
    }, [count, keyDep]);

    // Prefix-sum offsets from the measured heights.
    const offsets = useMemo(() => {
        void measureVersion;
        const arr = new Float64Array(count + 1);
        const heights = heightsRef.current;
        for (let i = 0; i < count; i++) {
            const h = heights.get(keys[i]);
            arr[i + 1] = arr[i] + (h != null && h > 0 ? h : estimateSize);
        }
        return arr;
    }, [keys, count, estimateSize, measureVersion]);

    const offsetsRef = useRef(offsets);
    offsetsRef.current = offsets;
    const keyToIndexRef = useRef(keyToIndex);
    keyToIndexRef.current = keyToIndex;
    const countRef = useRef(count);
    countRef.current = count;
    const paramsRef = useRef({ estimateSize, overscan, fallbackCount });
    paramsRef.current = { estimateSize, overscan, fallbackCount };

    const updateListOffset = useCallback(() => {
        const scrollEl = scrollContainerRef.current;
        const listEl = listContainerRef.current;
        if (scrollEl && listEl) {
            const diff = listEl.offsetTop - scrollEl.offsetTop;
            listOffsetTopRef.current = diff > 0 ? diff : 0;
        }
    }, []);

    // Compute visible window [startIndex, endIndex) and spacer heights.
    const range = useMemo(() => {
        // windowTick is read intentionally so scroll/resize updates recompute range.
        void windowTick;
        return computeRange(
            scrollTopRef.current,
            viewportHeightRef.current,
            offsets,
            count,
            listOffsetTopRef.current,
            overscan,
            fallbackCount
        );
    }, [offsets, count, overscan, fallbackCount, windowTick]);

    const lastRangeRef = useRef(range);
    lastRangeRef.current = range;

    // Observe scroll container viewport size and rendered row heights.
    useEffect(() => {
        const scrollEl = scrollContainerRef.current;
        updateListOffset();

        if (scrollEl) {
            const initialHeight = scrollEl.clientHeight || 0;
            if (initialHeight !== viewportHeightRef.current) {
                viewportHeightRef.current = initialHeight;
                setWindowTick((t) => t + 1);
            }
        }

        const hasResizeObserver = typeof ResizeObserver === 'function';
        let containerObserver = null;
        let rowObserver = null;

        if (hasResizeObserver) {
            rowObserver = new ResizeObserver((entries) => {
                const heights = heightsRef.current;
                const elToKey = elementToKeyRef.current;
                const offsetsNow = offsetsRef.current;
                const idxMap = keyToIndexRef.current;
                const est = paramsRef.current.estimateSize;
                const scroller = scrollContainerRef.current;
                let changed = false;
                let scrollDelta = 0;

                for (let i = 0; i < entries.length; i++) {
                    const entry = entries[i];
                    const key = elToKey.get(entry.target);
                    if (key === undefined) continue;
                    const measured =
                        entry.borderBoxSize?.[0]?.blockSize ??
                        entry.contentRect?.height ??
                        entry.target.getBoundingClientRect?.().height ??
                        0;
                    if (measured > 0) {
                        const prev = heights.get(key);
                        const effectivePrev = prev != null && prev > 0 ? prev : est;
                        if (Math.abs(measured - effectivePrev) >= 0.5) {
                            heights.set(key, measured);
                            changed = true;
                            const itemIdx = idxMap.get(key);
                            if (
                                scroller &&
                                scrollTopRef.current > 0 &&
                                itemIdx != null &&
                                itemIdx < offsetsNow.length - 1 &&
                                offsetsNow[itemIdx] + listOffsetTopRef.current < scrollTopRef.current
                            ) {
                                scrollDelta += measured - effectivePrev;
                            }
                        }
                    }
                }

                if (changed) {
                    if (scrollDelta !== 0 && scroller) {
                        const nextTop = Math.max(0, scroller.scrollTop + scrollDelta);
                        scroller.scrollTop = nextTop;
                        scrollTopRef.current = nextTop;
                    }
                    setMeasureVersion((v) => v + 1);
                }
            });
            rowObserverRef.current = rowObserver;

            // Observe any rows registered before this effect ran.
            keyToElementRef.current.forEach((el) => {
                if (el) rowObserver.observe(el);
            });

            if (scrollEl) {
                containerObserver = new ResizeObserver(() => {
                    updateListOffset();
                    const nextHeight = scrollEl.clientHeight || 0;
                    if (nextHeight !== viewportHeightRef.current) {
                        viewportHeightRef.current = nextHeight;
                        setWindowTick((t) => t + 1);
                    }
                });
                containerObserver.observe(scrollEl);
            }
        }

        const handleWindowResize = () => {
            const scroller = scrollContainerRef.current;
            if (!scroller) return;
            updateListOffset();
            const nextHeight = scroller.clientHeight || 0;
            if (nextHeight !== viewportHeightRef.current) {
                viewportHeightRef.current = nextHeight;
                setWindowTick((t) => t + 1);
            }
        };
        window.addEventListener('resize', handleWindowResize);

        return () => {
            window.removeEventListener('resize', handleWindowResize);
            containerObserver?.disconnect();
            rowObserver?.disconnect();
            rowObserverRef.current = null;
        };
    }, [updateListOffset]);

    const registerRow = useCallback((key, element) => {
        const keyToEl = keyToElementRef.current;
        const elToKey = elementToKeyRef.current;
        const observer = rowObserverRef.current;
        const prevEl = keyToEl.get(key);

        if (prevEl && prevEl !== element) {
            observer?.unobserve(prevEl);
            elToKey.delete(prevEl);
        }

        if (element) {
            keyToEl.set(key, element);
            elToKey.set(element, key);
            observer?.observe(element);
            // The observer reports every new row once, after layout: reading the height here
            // would force a layout per row during the commit and a second commit after it.
            if (typeof ResizeObserver === 'function') return;
            const measured = element.getBoundingClientRect?.().height ?? 0;
            if (measured > 0) {
                const heights = heightsRef.current;
                const prev = heights.get(key);
                const effectivePrev = prev != null && prev > 0 ? prev : paramsRef.current.estimateSize;
                if (Math.abs(measured - effectivePrev) >= 0.5) {
                    heights.set(key, measured);
                    setMeasureVersion((v) => v + 1);
                }
            }
        } else {
            keyToEl.delete(key);
        }
    }, []);

    const handleScroll = useCallback((e) => {
        const target = e.currentTarget;
        const nextScrollTop = target.scrollTop || 0;
        const nextViewportHeight = target.clientHeight || 0;
        const prevViewportHeight = viewportHeightRef.current;

        scrollTopRef.current = nextScrollTop;
        viewportHeightRef.current = nextViewportHeight;
        // Where the list starts only moves with the layout, not with the scroll position. A
        // container that was just laid out (mounted late) shows up as a new viewport height.
        if (nextViewportHeight !== prevViewportHeight) updateListOffset();

        const { overscan: ov, fallbackCount: fb } = paramsRef.current;
        const nextRange = computeRange(
            nextScrollTop,
            nextViewportHeight,
            offsetsRef.current,
            countRef.current,
            listOffsetTopRef.current,
            ov,
            fb
        );
        const prevRange = lastRangeRef.current;
        if (
            nextRange.startIndex !== prevRange.startIndex ||
            nextRange.endIndex !== prevRange.endIndex ||
            nextViewportHeight !== prevViewportHeight
        ) {
            setWindowTick((t) => t + 1);
        }
    }, [updateListOffset]);

    const scrollToIndex = useCallback((index, { align = 'auto' } = {}) => {
        const total = countRef.current;
        if (total <= 0) return;
        const clamped = Math.max(0, Math.min(index, total - 1));
        const offsetsNow = offsetsRef.current;
        updateListOffset();
        const itemTop = offsetsNow[clamped] + listOffsetTopRef.current;
        const itemBottom = offsetsNow[clamped + 1] + listOffsetTopRef.current;

        const scrollEl = scrollContainerRef.current;
        const vh = (scrollEl?.clientHeight || 0) || viewportHeightRef.current;
        const curTop = scrollEl ? scrollEl.scrollTop : scrollTopRef.current;

        let targetTop = curTop;
        if (vh <= 0 || align === 'start') {
            targetTop = itemTop;
        } else if (align === 'center') {
            targetTop = Math.max(0, itemTop - (vh - (itemBottom - itemTop)) / 2);
        } else {
            if (itemTop < curTop) {
                targetTop = itemTop;
            } else if (itemBottom > curTop + vh) {
                targetTop = Math.max(0, itemBottom - vh);
            }
        }

        if (scrollEl) {
            scrollEl.scrollTop = targetTop;
        }
        scrollTopRef.current = targetTop;
        viewportHeightRef.current = vh;
        setWindowTick((t) => t + 1);
    }, [updateListOffset]);

    const resetScroll = useCallback(() => {
        const scrollEl = scrollContainerRef.current;
        if (scrollEl && scrollEl.scrollTop !== 0) {
            scrollEl.scrollTop = 0;
        }
        if (scrollTopRef.current !== 0) {
            scrollTopRef.current = 0;
            setWindowTick((t) => t + 1);
        }
    }, []);

    const totalHeight = offsets[count] || 0;
    const topSpacerHeight = offsets[range.startIndex] || 0;
    const bottomSpacerHeight = Math.max(0, totalHeight - (offsets[range.endIndex] || 0));

    return {
        scrollContainerRef,
        listContainerRef,
        startIndex: range.startIndex,
        endIndex: range.endIndex,
        topSpacerHeight,
        bottomSpacerHeight,
        totalHeight,
        keyToIndex,
        handleScroll,
        registerRow,
        scrollToIndex,
        resetScroll,
    };
}
