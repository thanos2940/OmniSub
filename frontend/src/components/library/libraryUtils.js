export const PRIORITY_OPTIONS = [
    { id: 'high', label: 'High: first' },
    { id: 'normal', label: 'Normal' },
    { id: 'low', label: 'Low: last' },
    { id: 'ignored', label: 'Ignored: never automatically' },
];

export function itemPriority(item) {
    return item.translation_priority || (item.arr_disabled ? 'ignored' : 'normal');
}

// The name a row shows, and sorts and searches by.
export function displayName(item) {
    return item.show_name || item.name || '';
}

export const missingOf = (item) => Math.max(0, (item.episode_count || 0) - (item.translated_count || 0));

const PRIORITY_RANK = { high: 0, normal: 1, low: 2, ignored: 3 };
const collator = new Intl.Collator();   // one for every comparison: localeCompare looks its rules up each time
const byName = (a, b) => collator.compare(displayName(a), displayName(b));
const COMPARE = {
    name: byName,
    priority: (a, b) => (PRIORITY_RANK[itemPriority(a)] - PRIORITY_RANK[itemPriority(b)]) || byName(a, b),
    missing: (a, b) => (missingOf(b) - missingOf(a)) || byName(a, b),
};

// The titles of a tab in order, each with the lowercase name a search looks in: [{ item, searchName }].
export function sortLibraryEntries(items, sortBy) {
    return [...items]
        .sort(COMPARE[sortBy] || byName)
        .map(item => ({ item, searchName: displayName(item).toLowerCase() }));
}

export function isMovieItem(item) {
    return item.arr_media_type === 'movie' || item.type === 'movie';
}

// "Queued 12 for translation, 3 for extraction; 2 without a usable subtitle" from the enqueue-missing answer.
export function describeEnqueueResult(data) {
    const translation = data.queued_for_translation ?? data.enqueued_count ?? 0;
    const extraction = data.queued_for_extraction ?? 0;
    const unusable = data.no_usable_source ?? 0;
    const parts = [];
    if (translation) parts.push(`${translation} for translation`);
    if (extraction) parts.push(`${extraction} for extraction`);
    let text = parts.length ? `Queued ${parts.join(', ')}` : 'Nothing to queue';
    if (unusable) text += `${parts.length ? '; ' : ': '}${unusable} without a usable subtitle`;
    else if (!parts.length && (data.already_available ?? 0) > 0) text += ': everything is already translated';
    return text + '.';
}
