import { useEffect, useMemo, useRef } from 'react';

const NO_ITEMS = [];
// Lines that repeat (blank ones, say) make several positions look like the start of the overlap. Each is verified in
// full, so only this many are tried before everything is built again.
const MAX_SHIFT_CHECKS = 32;

// How many entries dropped off the front of `prevRaw` to give the start of `nextRaw`, or -1 when `nextRaw` does not
// continue `prevRaw`. Every entry of the overlap is compared.
const findShift = (prevRaw, nextRaw, isSame) => {
    let checks = 0;
    // Overlaps longer than nextRaw cannot end at its head.
    for (let shift = Math.max(0, prevRaw.length - nextRaw.length); shift < prevRaw.length; shift += 1) {
        if (!isSame(prevRaw[shift], nextRaw[0])) continue;
        const overlap = prevRaw.length - shift;
        let i = 1;
        while (i < overlap && isSame(prevRaw[shift + i], nextRaw[i])) i += 1;
        if (i === overlap) return shift;
        checks += 1;
        if (checks >= MAX_SHIFT_CHECKS) return -1;
    }
    return -1;
};

// The items of `nextRaw`, taking over those of `prevRaw` when it grew at the end and/or lost lines at the start (a log
// that is appended to, or its last N lines). Returns `prevItems` itself when nothing changed.
export const computeIncrementalLogItems = (prevRaw, prevItems, nextRaw, buildItem, isSame = Object.is) => {
    if (!nextRaw || nextRaw.length === 0) return NO_ITEMS;
    if (prevRaw === nextRaw) return prevItems;
    const shift = prevRaw && prevRaw.length > 0 ? findShift(prevRaw, nextRaw, isSame) : -1;
    if (shift === -1) return nextRaw.map(entry => buildItem(entry));
    const kept = prevRaw.length - shift;
    if (shift === 0 && kept === nextRaw.length) return prevItems;
    const items = prevItems.slice(shift);
    for (let i = kept; i < nextRaw.length; i += 1) items.push(buildItem(nextRaw[i]));
    return items;
};

// `buildItem` and `isSame` must be stable (defined outside the component).
export const useIncrementalLogItems = (rawItems, buildItem, isSame = Object.is) => {
    const cacheRef = useRef({ raw: null, items: NO_ITEMS });
    const items = useMemo(
        () => computeIncrementalLogItems(cacheRef.current.raw, cacheRef.current.items, rawItems, buildItem, isSame),
        [rawItems, buildItem, isSame],
    );
    useEffect(() => {
        cacheRef.current = { raw: rawItems, items };
    }, [rawItems, items]);
    return items;
};
