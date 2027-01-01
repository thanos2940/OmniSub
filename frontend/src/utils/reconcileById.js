import { jsonEqual } from './jsonEqual';

// The next list of an API answer, with the previous object for every item (matched by `id`) that says the same thing,
// so memoised rows do not re-render. The previous list itself when nothing changed.
export const reconcileById = (prevItems, nextItems) => {
    const incoming = Array.isArray(nextItems) ? nextItems : [];
    const previous = Array.isArray(prevItems) ? prevItems : [];
    if (previous.length === 0 && incoming.length === 0) return previous;

    const prevById = new Map();
    for (let i = 0; i < previous.length; i += 1) {
        const item = previous[i];
        if (item && item.id !== undefined) prevById.set(item.id, item);
    }

    let sameOrderAndRefs = previous.length === incoming.length;
    const reconciled = new Array(incoming.length);
    for (let i = 0; i < incoming.length; i += 1) {
        const nextItem = incoming[i];
        const prevItem = nextItem && nextItem.id !== undefined ? prevById.get(nextItem.id) : undefined;
        const kept = prevItem && jsonEqual(prevItem, nextItem) ? prevItem : nextItem;
        reconciled[i] = kept;
        if (sameOrderAndRefs && previous[i] !== kept) {
            sameOrderAndRefs = false;
        }
    }
    return sameOrderAndRefs ? previous : reconciled;
};
