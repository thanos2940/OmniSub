import { useState, useEffect, useMemo, useCallback, useDeferredValue, useRef, memo } from 'react';
import { Sparkles, X, Globe, Plus, Search, RefreshCw, BookOpen } from 'lucide-react';
import { api } from '../api';
import { useToast } from '../context/ToastContext';
import { useVirtualList } from '../hooks/useVirtualList';
import { Button, IconButton, Modal } from './ui';

const TYPE_COLORS = {
    character: 'bg-amber-100 dark:bg-amber-950/50 text-amber-800 dark:text-amber-300 border-amber-200 dark:border-amber-900',
    location: 'bg-emerald-100 dark:bg-emerald-950/50 text-emerald-800 dark:text-emerald-300 border-emerald-200 dark:border-emerald-900',
    organization: 'bg-blue-100 dark:bg-blue-950/50 text-blue-800 dark:text-blue-300 border-blue-200 dark:border-blue-900',
    object: 'bg-purple-100 dark:bg-purple-950/50 text-purple-800 dark:text-purple-300 border-purple-200 dark:border-purple-900',
    technique: 'bg-rose-100 dark:bg-rose-950/50 text-rose-800 dark:text-rose-300 border-rose-200 dark:border-rose-900',
    other: 'bg-gray-100 dark:bg-gray-800 text-gray-800 dark:text-gray-300 border-gray-200 dark:border-gray-700',
};

const TermHarvestCard = memo(function TermHarvestCard({
    item,
    itemKey,
    originalIndex,
    isSelected,
    parentProjectName,
    onToggleSelect,
    onAddSingle,
    onDismissSingle,
    registerRow,
}) {
    const typeClass = TYPE_COLORS[item.type] || TYPE_COLORS.other;
    const rowRef = useCallback((el) => {
        registerRow(itemKey, el);
    }, [registerRow, itemKey]);

    return (
        <div ref={rowRef} className="pb-3" data-term-index={originalIndex}>
            <div
                className={`p-4 rounded-xl border transition-all ${
                    isSelected
                        ? 'border-indigo-300 dark:border-indigo-700 bg-indigo-50/30 dark:bg-indigo-950/20 shadow-sm'
                        : 'border-gray-200 dark:border-gray-700/80 bg-white dark:bg-gray-800/60 hover:border-gray-300'
                }`}
            >
                <div className="flex items-start gap-3">
                    <label className="-ml-1.5 -mt-0.5 inline-flex h-7 w-7 min-h-6 min-w-6 shrink-0 cursor-pointer items-center justify-center rounded-md">
                        <input
                            type="checkbox"
                            checked={isSelected}
                            onChange={() => onToggleSelect(originalIndex)}
                            className="h-3.5 w-3.5 rounded border-gray-300 text-indigo-600 focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 focus-visible:ring-offset-1"
                        />
                        <span className="sr-only">Select {item.term}</span>
                    </label>
                    <div className="flex-1">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex items-center gap-2">
                                <span className="font-bold text-sm text-gray-900 dark:text-white">
                                    {item.term}
                                </span>
                                <span className="text-muted text-xs">→</span>
                                <span className="font-bold text-sm text-indigo-600 dark:text-indigo-400">
                                    {item.translation}
                                </span>
                            </div>

                            <div className="flex items-center gap-1.5">
                                <span className={`text-[10px] font-bold px-2 py-0.5 rounded-md uppercase tracking-wider border ${typeClass}`}>
                                    {item.type}
                                </span>
                                {item.gender && item.gender !== 'n/a' && (
                                    <span className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-gray-100 dark:bg-gray-700 text-gray-600 dark:text-gray-300">
                                        {item.gender}
                                    </span>
                                )}
                            </div>
                        </div>

                        {item.description && (
                            <p className="text-xs text-gray-600 dark:text-gray-300 mt-1">
                                {item.description}
                            </p>
                        )}

                        {item.context_snippet && (
                            <div className="mt-2 p-2 rounded-lg bg-gray-50 dark:bg-gray-800/80 border border-gray-150 dark:border-gray-750 text-[11px] text-gray-500 dark:text-gray-400 italic">
                                “{item.context_snippet}”
                            </div>
                        )}
                    </div>

                    {/* Quick Actions */}
                    <div className="flex items-center gap-1 flex-shrink-0 self-center">
                        <button
                            onClick={() => onAddSingle(item, false)}
                            className="p-1.5 text-xs font-semibold text-indigo-600 dark:text-indigo-400 hover:bg-indigo-50 dark:hover:bg-indigo-950/50 rounded-lg transition-colors border border-transparent hover:border-indigo-200"
                            title="Add to the glossary" aria-label={`Add ${item.term} to the glossary`}
                        >
                            <Plus className="w-4 h-4" />
                        </button>
                        {parentProjectName && (
                            <button
                                onClick={() => onAddSingle(item, true)}
                                className="p-1.5 text-xs font-semibold text-purple-600 dark:text-purple-400 hover:bg-purple-50 dark:hover:bg-purple-950/50 rounded-lg transition-colors border border-transparent hover:border-purple-200"
                                title={`Add to the glossary of ${parentProjectName}, shared by its shows`} aria-label={`Add ${item.term} to the group's glossary`}
                            >
                                <Globe className="w-4 h-4" />
                            </button>
                        )}
                        <button
                            onClick={() => onDismissSingle(item.term)}
                            className="p-1.5 text-xs font-semibold text-icon-muted hover:text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/40 rounded-lg transition-colors"
                            title="Leave it out" aria-label={`Leave ${item.term} out`}
                        >
                            <X className="w-4 h-4" />
                        </button>
                    </div>
                </div>
            </div>
        </div>
    );
});

const TermHarvestModal = ({
    isOpen,
    onClose,
    projectName,
    parentProjectName = null,
    episodeName = null,
    episodeNames = null,   // several episodes (the project page's selection)
    onTermsAdded,          // the glossary editor adds them to its own unsaved state; without it they are saved here
    onSaved,               // after terms were saved here
}) => {
    const toast = useToast();
    const [loading, setLoading] = useState(false);
    const [terms, setTerms] = useState([]);
    const [selectedIndices, setSelectedIndices] = useState(() => new Set());
    const [filterQuery, setFilterQuery] = useState('');
    const deferredFilterQuery = useDeferredValue(filterQuery);

    const termsRef = useRef(terms);
    termsRef.current = terms;
    const itemKeyMapRef = useRef(new WeakMap());
    const nextItemKeyRef = useRef(1);

    const getTermKey = useCallback((item, fallbackIndex) => {
        if (item && typeof item === 'object') {
            let key = itemKeyMapRef.current.get(item);
            if (key === undefined) {
                key = nextItemKeyRef.current++;
                itemKeyMapRef.current.set(item, key);
            }
            return key;
        }
        return fallbackIndex;
    }, []);

    const filteredTerms = useMemo(() => {
        const q = deferredFilterQuery.toLowerCase();
        const result = [];
        for (let index = 0; index < terms.length; index++) {
            const item = terms[index];
            if (
                !q ||
                item.term?.toLowerCase().includes(q) ||
                item.translation?.toLowerCase().includes(q) ||
                item.description?.toLowerCase().includes(q)
            ) {
                result.push({ item, index, key: getTermKey(item, index) });
            }
        }
        return result;
    }, [terms, deferredFilterQuery, getTermKey]);

    const getVirtualItemKey = useCallback((visibleIndex) => {
        const entry = filteredTerms[visibleIndex];
        return entry ? entry.key : visibleIndex;
    }, [filteredTerms]);

    const {
        scrollContainerRef,
        listContainerRef,
        startIndex,
        endIndex,
        topSpacerHeight,
        bottomSpacerHeight,
        handleScroll,
        registerRow,
        resetScroll,
    } = useVirtualList({
        count: filteredTerms.length,
        getItemKey: getVirtualItemKey,
        estimateSize: 112,
        overscan: 8,
        fallbackCount: 40,
    });

    const renderedTerms = useMemo(
        () => filteredTerms.slice(startIndex, endIndex),
        [filteredTerms, startIndex, endIndex]
    );

    const allFilteredSelected = useMemo(
        () => filteredTerms.length > 0 && filteredTerms.every(({ index }) => selectedIndices.has(index)),
        [filteredTerms, selectedIndices]
    );

    const handleScan = useCallback(async () => {
        setLoading(true);
        setTerms([]);
        termsRef.current = [];
        setSelectedIndices(new Set());
        resetScroll();
        try {
            let res;
            if (episodeName) {
                res = await api.harvestEpisodeTerms(projectName, episodeName);
            } else {
                res = await api.harvestProjectTerms(projectName, episodeNames?.length ? episodeNames : null);
            }
            const discovered = res.data?.terms || [];
            termsRef.current = discovered;
            setTerms(discovered);
            // Select all by default
            setSelectedIndices(new Set(discovered.map((_, i) => i)));
            resetScroll();
            if (discovered.length === 0) {
                toast.info("No new glossary terms detected in dialogue.");
            }
        } catch (e) {
            console.error("Failed to harvest terms:", e);
            toast.error("Failed to harvest terms from dialogue.");
        } finally {
            setLoading(false);
        }
    }, [episodeName, episodeNames, projectName, resetScroll, toast]);

    useEffect(() => {
        if (isOpen) {
            handleScan();
        }
    }, [isOpen, handleScan]);

    useEffect(() => {
        resetScroll();
    }, [deferredFilterQuery, resetScroll]);

    useEffect(() => {
        if (!isOpen) return;
        window.dispatchEvent(new Event('resize'));
    }, [isOpen]);

    const toggleSelect = useCallback((index) => {
        setSelectedIndices(prev => {
            const next = new Set(prev);
            if (next.has(index)) next.delete(index);
            else next.add(index);
            return next;
        });
    }, []);

    const toggleSelectAll = useCallback(() => {
        setSelectedIndices((prev) => {
            const shown = new Set();
            let allShownSelected = filteredTerms.length > 0;
            for (let i = 0; i < filteredTerms.length; i++) {
                const idx = filteredTerms[i].index;
                shown.add(idx);
                if (allShownSelected && !prev.has(idx)) {
                    allShownSelected = false;
                }
            }
            return allShownSelected ? new Set() : shown;
        });
    }, [filteredTerms]);

    // Into the glossary: through the editor that opened this, or saved here with judgment (a term already in the
    // glossary keeps its rendering).
    const addToProject = useCallback(async (list) => {
        if (onTermsAdded) {
            await onTermsAdded(list, false);
            return `Added ${list.length} term(s) to the glossary.`;
        }
        const res = await api.mergeGlossaryTerms(projectName, list);
        const { added = 0, conflicts = [], skipped = 0 } = res.data || {};
        onSaved?.();
        const notes = [];
        if (conflicts.length) notes.push(`${conflicts.length} already there with another rendering (kept)`);
        if (skipped) notes.push(`${skipped} everyday word(s) left out`);
        return `Added ${added} term(s) to the glossary${notes.length ? `; ${notes.join(', ')}` : ''}.`;
    }, [onSaved, onTermsAdded, projectName]);

    const removeTermByName = useCallback((termName) => {
        const currentTerms = termsRef.current;
        const nextTerms = [];
        const indexMap = new Map();
        for (let i = 0; i < currentTerms.length; i++) {
            if (currentTerms[i].term !== termName) {
                indexMap.set(i, nextTerms.length);
                nextTerms.push(currentTerms[i]);
            }
        }
        if (nextTerms.length === currentTerms.length) return;
        termsRef.current = nextTerms;
        setTerms(nextTerms);
        setSelectedIndices((prevSelected) => {
            if (prevSelected.size === 0) return prevSelected;
            const nextSelected = new Set();
            prevSelected.forEach((oldIdx) => {
                const mapped = indexMap.get(oldIdx);
                if (mapped !== undefined) {
                    nextSelected.add(mapped);
                }
            });
            return nextSelected;
        });
    }, []);

    const handleAddSelectedToProject = useCallback(async () => {
        const selected = Array.from(selectedIndices).map(i => terms[i]).filter(Boolean);
        if (selected.length === 0) return;

        try {
            toast.success(await addToProject(selected));
            onClose();
        } catch (e) {
            toast.error("Failed to add terms.");
        }
    }, [addToProject, onClose, selectedIndices, terms, toast]);

    const handleAddSelectedToUniverse = useCallback(async () => {
        if (!parentProjectName) return;
        const selected = Array.from(selectedIndices).map(i => terms[i]).filter(Boolean);
        if (selected.length === 0) return;

        try {
            await api.promoteTermsBatch(projectName, selected);
            toast.success(`Added ${selected.length} term(s) to the glossary of ${parentProjectName}, shared by its shows.`);
            onTermsAdded?.(selected, true);
            onSaved?.();
            onClose();
        } catch (e) {
            toast.error("Failed to elevate terms to parent universe.");
        }
    }, [onClose, onSaved, onTermsAdded, parentProjectName, projectName, selectedIndices, terms, toast]);

    const handleAddSingle = useCallback(async (term, toParent = false) => {
        try {
            if (toParent && parentProjectName) {
                await api.promoteTermsBatch(projectName, [term]);
                toast.success(`Added "${term.term}" to ${parentProjectName} Universe!`);
            } else {
                toast.success(await addToProject([term]));
            }
            removeTermByName(term.term);
        } catch (e) {
            toast.error("Failed to add term.");
        }
    }, [addToProject, parentProjectName, projectName, removeTermByName, toast]);

    const handleDismissSingle = useCallback((termName) => {
        removeTermByName(termName);
    }, [removeTermByName]);

    if (!isOpen) return null;

    return (
        <Modal
            open={isOpen}
            onClose={onClose}
            icon={Sparkles}
            title="Find glossary terms"
            subtitle={episodeName
                ? `Names and terms in the translation of ${episodeName}`
                : episodeNames?.length
                    ? `Names and terms in the translation of ${episodeNames.length === 1 ? episodeNames[0] : `${episodeNames.length} episodes`}`
                    : `Names and terms in the first translated episodes of ${projectName}`}
            width="3xl"
            bodyClassName="p-0 flex flex-col overflow-hidden"
            headerActions={<IconButton icon={RefreshCw} label="Look again" onClick={handleScan} disabled={loading} />}
            footerStart={terms.length ? `${terms.length} term${terms.length === 1 ? '' : 's'} found` : null}
            footer={<Button onClick={onClose}>Done</Button>}
        >
                    {/* Toolbar */}
                    {terms.length > 0 && !loading && (
                        <div className="shrink-0 px-5 py-3 border-b border-gray-100 dark:border-gray-750 bg-gray-50/50 dark:bg-gray-800/40 flex items-center justify-between gap-4">
                            <div className="flex items-center gap-3 flex-1">
                                <label className="flex items-center gap-2 cursor-pointer select-none text-xs font-semibold text-gray-600 dark:text-gray-300">
                                    <input
                                        type="checkbox"
                                        checked={allFilteredSelected}
                                        onChange={toggleSelectAll}
                                        className="rounded text-indigo-600 focus:ring-indigo-500 w-3.5 h-3.5 border-gray-300"
                                    />
                                    <span>Select all ({filteredTerms.length})</span>
                                </label>
                                <div className="relative flex-1 max-w-xs">
                                    <Search className="w-3.5 h-3.5 text-icon-muted absolute left-2.5 top-2.5" aria-hidden="true" />
                                    <input
                                        type="text"
                                        placeholder="Filter terms…" aria-label="Filter terms"
                                        value={filterQuery}
                                        onChange={(e) => setFilterQuery(e.target.value)}
                                        className="w-full pl-8 pr-3 py-1.5 text-xs rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 focus:ring-1 focus:ring-indigo-500 text-gray-800 dark:text-gray-200"
                                    />
                                </div>
                            </div>

                            <div className="flex items-center gap-2">
                                <button
                                    onClick={handleAddSelectedToProject}
                                    disabled={selectedIndices.size === 0}
                                    className="px-3 py-1.5 text-xs font-bold text-indigo-700 dark:text-indigo-300 bg-indigo-50 dark:bg-indigo-950/60 hover:bg-indigo-100 rounded-lg border border-indigo-200 dark:border-indigo-800 transition-colors disabled:opacity-50 flex items-center gap-1.5 shadow-sm"
                                >
                                    <Plus className="w-3.5 h-3.5" aria-hidden="true" /> Add {selectedIndices.size} to the glossary
                                </button>
                                {parentProjectName && (
                                    <button
                                        onClick={handleAddSelectedToUniverse}
                                        disabled={selectedIndices.size === 0}
                                        className="px-3 py-1.5 text-xs font-bold text-purple-700 dark:text-purple-300 bg-purple-50 dark:bg-purple-950/60 hover:bg-purple-100 rounded-lg border border-purple-200 dark:border-purple-800 transition-colors disabled:opacity-50 flex items-center gap-1.5 shadow-sm"
                                    >
                                        <Globe className="w-3.5 h-3.5" aria-hidden="true" /> Add {selectedIndices.size} to the group
                                    </button>
                                )}
                            </div>
                        </div>
                    )}

                    {/* Content List */}
                    <div
                        ref={scrollContainerRef}
                        onScroll={handleScroll}
                        className="p-5 overflow-y-auto flex-1 min-h-0"
                    >
                        {loading ? (
                            <div className="py-16 flex flex-col items-center justify-center text-center">
                                <div className="p-4 rounded-2xl bg-indigo-50 dark:bg-indigo-950/50 text-indigo-600 dark:text-indigo-400 mb-4 motion-safe:animate-pulse">
                                    <Sparkles className="w-8 h-8 motion-safe:animate-spin" />
                                </div>
                                <h3 className="font-bold text-gray-800 dark:text-gray-200 text-sm">Looking for names and terms…</h3>
                                <p className="text-xs text-muted max-w-sm mt-1">
                                    Reading the dialogue for recurring names of people, places and groups, and the show&apos;s own terms.
                                </p>
                            </div>
                        ) : filteredTerms.length === 0 ? (
                            <div className="py-16 text-center text-muted">
                                <BookOpen className="w-10 h-10 mx-auto mb-2 opacity-40" />
                                <p className="text-sm font-semibold text-gray-500 dark:text-gray-400">No new names or terms</p>
                                <p className="text-xs mt-1">Everything found is already in the glossary.</p>
                            </div>
                        ) : (
                            <div ref={listContainerRef}>
                                {topSpacerHeight > 0 && (
                                    <div aria-hidden="true" data-virtual-spacer="top" style={{ height: topSpacerHeight }} />
                                )}
                                {renderedTerms.map(({ item, index, key }) => (
                                    <TermHarvestCard
                                        key={key}
                                        item={item}
                                        itemKey={key}
                                        originalIndex={index}
                                        isSelected={selectedIndices.has(index)}
                                        parentProjectName={parentProjectName}
                                        onToggleSelect={toggleSelect}
                                        onAddSingle={handleAddSingle}
                                        onDismissSingle={handleDismissSingle}
                                        registerRow={registerRow}
                                    />
                                ))}
                                {bottomSpacerHeight > 0 && (
                                    <div aria-hidden="true" data-virtual-spacer="bottom" style={{ height: bottomSpacerHeight }} />
                                )}
                            </div>
                        )}
                    </div>

        </Modal>
    );
};

export default TermHarvestModal;
