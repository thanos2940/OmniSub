import { useState, useEffect, useMemo, useRef, useCallback, memo } from 'react';
import { useSearchParams } from 'react-router-dom';
import { ShieldAlert, Check, CheckCircle, RefreshCw, BookOpen, Plus, Filter, X } from 'lucide-react';
import { api } from '../api';
import { useToast } from '../context/ToastContext';
import { useDialogs } from '../context/DialogContext';
import ReviewLineResolver from './ReviewLineResolver';
import { Spinner } from './ui';
import { useVirtualList } from '../hooks/useVirtualList';

export const INITIAL_VISIBLE_COUNT = 40;
export const VISIBLE_BATCH_SIZE = 40;
const SCROLL_LOAD_THRESHOLD_PX = 200;
const ESTIMATED_ROW_HEIGHT_PX = 112;
const VIRTUAL_OVERSCAN = 8;
const SHORTCUTS_STORAGE_KEY = 'omnisub:review-shortcuts';

function readShortcutsPref() {
    try {
        return localStorage.getItem(SHORTCUTS_STORAGE_KEY) !== 'false';
    } catch {
        return true;
    }
}

export const getRowKey = (item, effectiveProject) =>
    `${item.project_name || effectiveProject || ''}-${item.episode}-${item.index}`;

const getNextActiveKeyAfterRemoval = (displayedItems, keyToIndex, effectiveProject, prevActiveKey, removedKey) => {
    const hasPrev = prevActiveKey != null && keyToIndex.has(prevActiveKey);
    const effectivePrev = hasPrev
        ? prevActiveKey
        : (displayedItems.length > 0 ? getRowKey(displayedItems[0], effectiveProject) : null);

    if (effectivePrev !== removedKey) {
        return effectivePrev;
    }

    if (displayedItems.length <= 1) {
        return null;
    }

    const removedIdx = keyToIndex.get(removedKey);
    if (removedIdx == null) {
        return getRowKey(displayedItems[0], effectiveProject);
    }

    const nextItem = removedIdx + 1 < displayedItems.length
        ? displayedItems[removedIdx + 1]
        : displayedItems[removedIdx - 1];
    return getRowKey(nextItem, effectiveProject);
};

export const ReviewQueueRow = memo(function ReviewQueueRow({
    item,
    rowKey,
    isActive,
    isResolving,
    resolvedProject,
    showProjectBadge,
    onSelect,
    onResolve,
    onResolved,
    onUpdateLineText,
    onDraftChange,
    onSkip,
    registerRow,
}) {
    const rowRef = useCallback((el) => {
        registerRow?.(rowKey, el);
    }, [registerRow, rowKey]);

    return (
        <div
            ref={rowRef}
            id={`queue-item-${rowKey}`}
            onClick={(e) => {
                if (e.target.closest('button, a, input, select, textarea')) return;
                onSelect(rowKey);
            }}
            className={`p-4 transition-colors ${
                isActive
                    ? 'bg-indigo-50/20 dark:bg-indigo-950/10 border-l-4 border-indigo-500'
                    : 'cursor-pointer hover:bg-gray-50 dark:hover:bg-gray-800/50'
            }`}
        >
            <div className="flex justify-between items-start mb-3">
                <div className="flex items-center gap-2">
                    {showProjectBadge && (
                        <span className="text-xs font-bold px-2 py-0.5 rounded bg-indigo-50 dark:bg-indigo-950 text-indigo-700 dark:text-indigo-300 border border-indigo-100 dark:border-indigo-900">
                            {item.project_name}
                        </span>
                    )}
                    <span className="text-xs font-semibold px-2 py-0.5 rounded bg-gray-100 dark:bg-gray-700 text-gray-600 dark:text-gray-300">
                        {item.episode}
                    </span>
                    <span className="text-xs font-mono text-muted">Idx: {item.index + 1}</span>
                </div>
                {!isActive && (
                    <button
                        type="button"
                        onClick={(e) => {
                            e.stopPropagation();
                            onResolve(item.project_name, item.episode, item.index);
                        }}
                        disabled={isResolving}
                        className="flex items-center gap-1 text-xs font-medium text-status-pass hover:text-emerald-800 dark:hover:text-emerald-200 bg-emerald-50 hover:bg-emerald-100 dark:bg-emerald-900/20 dark:hover:bg-emerald-900/40 px-2 py-1 rounded transition-colors disabled:opacity-50"
                    >
                        <Check size={12} aria-hidden="true" /> Resolve
                    </button>
                )}
            </div>

            {isActive ? (
                <div onClick={(e) => e.stopPropagation()}>
                    <ReviewLineResolver
                        projectName={resolvedProject}
                        episodeName={item.episode}
                        line={item}
                        onResolved={() => onResolved(resolvedProject, item.episode, item.index)}
                        onUpdateLineText={(lineIdx, newTxt) => onUpdateLineText(item.episode, lineIdx, newTxt, resolvedProject)}
                        onDraftChange={onDraftChange ? (_lineIdx, newTxt) => onDraftChange(rowKey, newTxt) : undefined}
                        onSkip={onSkip}
                    />
                </div>
            ) : (
                <button
                    type="button"
                    onClick={(e) => {
                        e.stopPropagation();
                        onSelect(rowKey);
                    }}
                    aria-label={`Open line ${item.index + 1} of ${item.episode}`}
                    className="grid w-full grid-cols-2 gap-4 rounded-lg text-left focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500"
                >
                    <div className="text-xs text-gray-600 dark:text-gray-400 line-clamp-2">
                        <span className="font-bold text-[9px] text-muted block uppercase mb-0.5">Source</span>
                        {item.original}
                    </div>
                    <div className="text-xs font-medium text-gray-900 dark:text-white line-clamp-2">
                        <span className="font-bold text-[9px] text-indigo-700 dark:text-indigo-300 block uppercase mb-0.5">Translation</span>
                        {item.translated}
                    </div>
                </button>
            )}
        </div>
    );
});

const ReviewQueuePanel = ({ projectName }) => {
    const [searchParams, setSearchParams] = useSearchParams();
    const queryProject = searchParams.get('project');
    const queryEpisode = searchParams.get('episode');
    const effectiveProject = projectName || queryProject;

    const [activeEpisodeFilter, setActiveEpisodeFilter] = useState(queryEpisode || null);
    const [queue, setQueue] = useState([]);
    const [totalCount, setTotalCount] = useState(0);
    const [hasMore, setHasMore] = useState(false);
    const [loadingMore, setLoadingMore] = useState(false);
    const [loading, setLoading] = useState(true);
    const [loadError, setLoadError] = useState(null);
    const [resolvingId, setResolvingId] = useState(null);
    const [resolvingAll, setResolvingAll] = useState(false);
    const [activeKey, setActiveKey] = useState(null);
    const [suggestions, setSuggestions] = useState([]);
    const [shortcutsEnabled, setShortcutsEnabled] = useState(readShortcutsPref);
    const queueContainerRef = useRef(null);
    const draftsRef = useRef(new Map());

    const toggleShortcuts = useCallback(() => {
        setShortcutsEnabled(prev => {
            const next = !prev;
            try { localStorage.setItem(SHORTCUTS_STORAGE_KEY, String(next)); } catch { /* ignore */ }
            return next;
        });
    }, []);
    const lastScrolledKeyRef = useRef(null);
    const etagRef = useRef(null);
    const hasMoreRef = useRef(false);
    hasMoreRef.current = hasMore;
    const loadingMoreRef = useRef(false);
    loadingMoreRef.current = loadingMore;
    const requestIdRef = useRef(0);
    const toast = useToast();
    const { confirm } = useDialogs();

    useEffect(() => {
        setActiveEpisodeFilter(queryEpisode || null);
    }, [queryEpisode]);

    const handleClearEpisodeFilter = () => {
        setActiveEpisodeFilter(null);
        const nextParams = new URLSearchParams(searchParams);
        nextParams.delete('episode');
        setSearchParams(nextParams, { replace: true });
    };

    const fetchReviewPage = useCallback(({ offset = 0, limit = INITIAL_VISIBLE_COUNT, etag = null } = {}) => {
        if (effectiveProject) {
            return api.getReviewQueue(effectiveProject, activeEpisodeFilter, { limit, offset, etag });
        }
        const params = { limit, offset };
        if (activeEpisodeFilter) params.episode = activeEpisodeFilter;
        return api.getGlobalReviewQueue(params, { etag });
    }, [effectiveProject, activeEpisodeFilter]);

    const loadQueue = useCallback(async ({ useEtag = false } = {}) => {
        const reqId = ++requestIdRef.current;
        if (!useEtag) {
            setLoading(true);
            setLoadError(null);
        }
        try {
            const etagToSend = useEtag ? etagRef.current : null;
            const res = await fetchReviewPage({ offset: 0, limit: INITIAL_VISIBLE_COUNT, etag: etagToSend });
            if (reqId !== requestIdRef.current) return;
            if (res?.status === 304) {
                const headerEtag = res.headers?.etag || res.headers?.ETag;
                if (headerEtag) etagRef.current = headerEtag;
                setLoadError(null);
                return;
            }
            const items = res?.data?.items || [];
            const headerEtag = res?.headers?.etag || res?.headers?.ETag || null;
            etagRef.current = headerEtag;
            const initialDisplayed = activeEpisodeFilter
                ? items.filter(item => item.episode === activeEpisodeFilter)
                : items;
            const nextTotal = typeof res?.data?.total === 'number'
                ? res.data.total
                : initialDisplayed.length;
            const nextHasMore = typeof res?.data?.has_more === 'boolean'
                ? res.data.has_more
                : false;
            draftsRef.current.clear();
            setLoadError(null);
            setQueue(items);
            setTotalCount(nextTotal);
            setHasMore(nextHasMore);
            setActiveKey(initialDisplayed.length > 0 ? getRowKey(initialDisplayed[0], effectiveProject) : null);
        } catch (err) {
            console.error("Failed to load review queue", err);
            if (reqId !== requestIdRef.current) return;
            if (useEtag && displayedQueueRef.current.length > 0) {
                latestRef.current.toast.error("Failed to refresh review queue.");
            } else {
                setLoadError(err?.response?.data?.detail || err?.message || "Could not load the review queue.");
            }
        } finally {
            if (reqId === requestIdRef.current && !useEtag) {
                setLoading(false);
            }
        }
    }, [fetchReviewPage, activeEpisodeFilter, effectiveProject]);

    const loadMore = useCallback(async () => {
        if (!hasMoreRef.current || loadingMoreRef.current) return;
        const reqId = requestIdRef.current;
        loadingMoreRef.current = true;
        setLoadingMore(true);
        try {
            const nextOffset = queueRef.current.length;
            const res = await fetchReviewPage({ offset: nextOffset, limit: VISIBLE_BATCH_SIZE });
            if (reqId !== requestIdRef.current) return;
            const newItems = res?.data?.items || [];
            const nextHasMore = typeof res?.data?.has_more === 'boolean'
                ? res.data.has_more
                : false;
            if (typeof res?.data?.total === 'number') {
                setTotalCount(res.data.total);
            }
            setHasMore(nextHasMore);
            if (newItems.length > 0) {
                setQueue(prev => {
                    const seen = new Set(prev.map(item => getRowKey(item, effectiveProject)));
                    const unique = newItems.filter(item => !seen.has(getRowKey(item, effectiveProject)));
                    return unique.length > 0 ? [...prev, ...unique] : prev;
                });
            }
        } catch (err) {
            console.error("Failed to load more review queue items", err);
        } finally {
            if (reqId === requestIdRef.current) {
                loadingMoreRef.current = false;
                setLoadingMore(false);
            }
        }
    }, [fetchReviewPage, effectiveProject]);

    const loadSuggestions = useCallback(async () => {
        if (!effectiveProject) return;
        try {
            const res = await api.getFeedbackSuggestions(effectiveProject);
            setSuggestions(res.data?.suggestions || []);
        } catch (err) {
            console.error("Failed to load suggestions", err);
        }
    }, [effectiveProject]);

    const displayedQueue = useMemo(() => {
        if (!activeEpisodeFilter) return queue;
        return queue.filter(item => item.episode === activeEpisodeFilter);
    }, [queue, activeEpisodeFilter]);

    const getVirtualItemKey = useCallback((index) => {
        const item = displayedQueue[index];
        return item ? getRowKey(item, effectiveProject) : index;
    }, [displayedQueue, effectiveProject]);

    const {
        scrollContainerRef,
        listContainerRef,
        startIndex,
        endIndex,
        topSpacerHeight,
        bottomSpacerHeight,
        totalHeight,
        keyToIndex,
        handleScroll,
        registerRow,
        scrollToIndex,
        resetScroll,
    } = useVirtualList({
        count: displayedQueue.length,
        getItemKey: getVirtualItemKey,
        estimateSize: ESTIMATED_ROW_HEIGHT_PX,
        overscan: VIRTUAL_OVERSCAN,
        fallbackCount: INITIAL_VISIBLE_COUNT,
    });

    const totalHeightRef = useRef(totalHeight);
    totalHeightRef.current = totalHeight;

    useEffect(() => {
        etagRef.current = null;
        resetScroll();
        loadQueue({ useEtag: false });
        loadSuggestions();
    }, [effectiveProject, activeEpisodeFilter, loadQueue, loadSuggestions, resetScroll]);

    const effectiveActiveKey = useMemo(() => {
        if (displayedQueue.length === 0) return null;
        if (activeKey != null && keyToIndex.has(activeKey)) {
            return activeKey;
        }
        return getRowKey(displayedQueue[0], effectiveProject);
    }, [displayedQueue, activeKey, effectiveProject, keyToIndex]);

    const activeIndex = useMemo(() => {
        if (effectiveActiveKey == null) return -1;
        return keyToIndex.get(effectiveActiveKey) ?? -1;
    }, [effectiveActiveKey, keyToIndex]);

    const renderedQueue = useMemo(() => {
        return displayedQueue.slice(startIndex, endIndex);
    }, [displayedQueue, startIndex, endIndex]);

    const queueRef = useRef(queue);
    queueRef.current = queue;

    const displayedQueueRef = useRef(displayedQueue);
    displayedQueueRef.current = displayedQueue;

    const latestRef = useRef({
        displayedQueue,
        keyToIndex,
        activeKey: effectiveActiveKey,
        effectiveProject,
        handleResolve: null,
        flushDraft: null,
        loadMore: null,
        toast,
        confirm,
    });

    const handleDraftChange = useCallback((rowKey, newText) => {
        draftsRef.current.set(rowKey, newText);
    }, []);

    const flushDraft = useCallback((rowKey) => {
        if (!rowKey || !draftsRef.current.has(rowKey)) return;
        const draftText = draftsRef.current.get(rowKey);
        draftsRef.current.delete(rowKey);
        const curEffectiveProject = latestRef.current.effectiveProject;
        setQueue(prev => {
            let changed = false;
            const next = prev.map(item => {
                if (getRowKey(item, curEffectiveProject) !== rowKey) return item;
                if ((item.translated || '') === draftText) return item;
                changed = true;
                return { ...item, translated: draftText };
            });
            return changed ? next : prev;
        });
    }, []);

    const handleSelect = useCallback((rowKey) => {
        const prevActiveKey = latestRef.current.activeKey;
        if (prevActiveKey && prevActiveKey !== rowKey) {
            flushDraft(prevActiveKey);
        }
        setActiveKey(rowKey);
    }, [flushDraft]);

    const handleResolve = useCallback(async (itemProjectName, episode, index) => {
        const { effectiveProject: curProject, toast: curToast } = latestRef.current;
        const targetProj = itemProjectName || curProject;
        const removedKey = getRowKey({ project_name: itemProjectName, episode, index }, curProject);
        setResolvingId(removedKey);
        try {
            const draftText = draftsRef.current.get(removedKey);
            const activeItem = queueRef.current.find(item =>
                (item.project_name || curProject) === targetProj &&
                item.episode === episode &&
                item.index === index
            );
            const text = draftText !== undefined ? draftText : (activeItem ? activeItem.translated : "");
            await api.resolveReviewItem(targetProj, episode, index, text);
            draftsRef.current.delete(removedKey);
            curToast.success("Item resolved");

            // Remove from queue
            etagRef.current = null;
            const currentDisplayed = displayedQueueRef.current;
            const currentKeyToIndex = latestRef.current.keyToIndex;
            const nextProject = latestRef.current.effectiveProject;
            setQueue(prev => prev.filter(item => !(
                (item.project_name || curProject) === targetProj &&
                item.episode === episode &&
                item.index === index
            )));
            setTotalCount(prev => Math.max(0, prev - 1));
            setActiveKey(prev => getNextActiveKeyAfterRemoval(currentDisplayed, currentKeyToIndex, nextProject, prev, removedKey));
            if (currentDisplayed.length <= 1 && hasMoreRef.current) {
                latestRef.current.loadMore?.();
            }
        } catch (err) {
            console.error("Failed to resolve item", err);
            curToast.error("Failed to resolve item.");
        } finally {
            setResolvingId(null);
        }
    }, []);

    const handleItemResolved = useCallback((resolvedProject, episode, index) => {
        const { effectiveProject: curProject, keyToIndex: currentKeyToIndex } = latestRef.current;
        const removedKey = getRowKey({ project_name: resolvedProject, episode, index }, curProject);
        draftsRef.current.delete(removedKey);
        etagRef.current = null;
        const currentDisplayed = displayedQueueRef.current;
        setQueue(prev => prev.filter(it => !(
            (it.project_name || curProject) === resolvedProject &&
            it.episode === episode &&
            it.index === index
        )));
        setTotalCount(prev => Math.max(0, prev - 1));
        setActiveKey(prev => getNextActiveKeyAfterRemoval(currentDisplayed, currentKeyToIndex, curProject, prev, removedKey));
        if (currentDisplayed.length <= 1 && hasMoreRef.current) {
            latestRef.current.loadMore?.();
        }
    }, []);

    const handleSkip = useCallback(() => {
        const items = displayedQueueRef.current;
        const {
            effectiveProject: curEffectiveProject,
            activeKey: curActiveKey,
            keyToIndex: curKeyToIndex,
            loadMore: curLoadMore,
        } = latestRef.current;
        if (items.length === 0) return;

        const currentIdx = curActiveKey != null ? curKeyToIndex.get(curActiveKey) : undefined;
        const baseIdx = currentIdx == null ? 0 : currentIdx;
        const nextIdx = Math.min(items.length - 1, baseIdx + 1);
        const nextKey = getRowKey(items[nextIdx], curEffectiveProject);

        if (curActiveKey && nextKey !== curActiveKey) {
            flushDraft(curActiveKey);
        }
        if (hasMoreRef.current && !loadingMoreRef.current && nextIdx >= items.length - 5) {
            curLoadMore?.();
        }
        setActiveKey(prev => {
            const idx = prev != null ? curKeyToIndex.get(prev) : undefined;
            const bIdx = idx == null ? 0 : idx;
            const nIdx = Math.min(items.length - 1, bIdx + 1);
            return getRowKey(items[nIdx], curEffectiveProject);
        });
    }, [flushDraft]);

    const handleListScroll = useCallback((e) => {
        handleScroll(e);
        if (!hasMoreRef.current || loadingMoreRef.current) return;
        const { scrollTop, scrollHeight, clientHeight } = e.currentTarget;
        const effectiveScrollHeight = scrollHeight > 0 ? scrollHeight : totalHeightRef.current;
        if (effectiveScrollHeight > 0 && effectiveScrollHeight - scrollTop - clientHeight < SCROLL_LOAD_THRESHOLD_PX) {
            loadMore();
        }
    }, [handleScroll, loadMore]);

    latestRef.current = {
        displayedQueue,
        keyToIndex,
        activeKey: effectiveActiveKey,
        effectiveProject,
        handleResolve,
        flushDraft,
        loadMore,
        shortcutsEnabled,
        toast,
        confirm,
    };

    // Keyboard navigation listener — registered once on mount, reads latest state from ref
    useEffect(() => {
        const handleKeyDown = (e) => {
            const {
                displayedQueue: curDisplayedQueue,
                keyToIndex: curKeyToIndex,
                activeKey: curActiveKey,
                effectiveProject: curEffectiveProject,
                handleResolve: curHandleResolve,
                flushDraft: curFlushDraft,
                loadMore: curLoadMore,
                shortcutsEnabled: curShortcutsEnabled,
                toast: curToast,
                confirm: curConfirm,
            } = latestRef.current;

            if (curDisplayedQueue.length === 0) return;
            if (document.querySelector('dialog[open]')) return;   // a question is open: the keys belong to it

            const isSingleCharKey = e.key === 'j' || e.key === 'k' || e.key === 'b';
            if (isSingleCharKey) {
                if (!curShortcutsEnabled) return;
                if (e.altKey || e.ctrlKey || e.metaKey) return;
                const activeEl = document.activeElement;
                const isFormControl = activeEl && (
                    activeEl.tagName === 'INPUT' ||
                    activeEl.tagName === 'TEXTAREA' ||
                    activeEl.tagName === 'SELECT' ||
                    activeEl.isContentEditable
                );
                if (isFormControl) return;
                // Scope single-character shortcuts to the review queue container when focus is elsewhere.
                const container = queueContainerRef.current;
                if (
                    container &&
                    activeEl &&
                    activeEl !== document.body &&
                    activeEl !== document.documentElement &&
                    !container.contains(activeEl)
                ) {
                    return;
                }
            }

            if (e.key === 'j') {
                e.preventDefault();
                const currentIdx = curActiveKey != null ? curKeyToIndex.get(curActiveKey) : undefined;
                const baseIdx = currentIdx == null ? 0 : currentIdx;
                const nextIdx = Math.min(curDisplayedQueue.length - 1, baseIdx + 1);
                const nextKey = getRowKey(curDisplayedQueue[nextIdx], curEffectiveProject);
                if (curActiveKey && nextKey !== curActiveKey) {
                    curFlushDraft(curActiveKey);
                }
                if (hasMoreRef.current && !loadingMoreRef.current && nextIdx >= curDisplayedQueue.length - 5) {
                    curLoadMore?.();
                }
                setActiveKey(prev => {
                    const idx = prev != null ? curKeyToIndex.get(prev) : undefined;
                    const bIdx = idx == null ? 0 : idx;
                    const nIdx = Math.min(curDisplayedQueue.length - 1, bIdx + 1);
                    return getRowKey(curDisplayedQueue[nIdx], curEffectiveProject);
                });
            } else if (e.key === 'k') {
                e.preventDefault();
                const currentIdx = curActiveKey != null ? curKeyToIndex.get(curActiveKey) : undefined;
                const baseIdx = currentIdx == null ? 0 : currentIdx;
                const nextIdx = Math.max(0, baseIdx - 1);
                const nextKey = getRowKey(curDisplayedQueue[nextIdx], curEffectiveProject);
                if (curActiveKey && nextKey !== curActiveKey) {
                    curFlushDraft(curActiveKey);
                }
                setActiveKey(prev => {
                    const idx = prev != null ? curKeyToIndex.get(prev) : undefined;
                    const bIdx = idx == null ? 0 : idx;
                    const nIdx = Math.max(0, bIdx - 1);
                    return getRowKey(curDisplayedQueue[nIdx], curEffectiveProject);
                });
            } else if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
                e.preventDefault();
                const activeIdx = curActiveKey != null ? curKeyToIndex.get(curActiveKey) : undefined;
                const activeItem = activeIdx != null ? curDisplayedQueue[activeIdx] : undefined;
                if (activeItem) {
                    curHandleResolve(activeItem.project_name, activeItem.episode, activeItem.index);
                }
            } else if (e.key === 'b') {
                e.preventDefault();
                const activeIdx = curActiveKey != null ? curKeyToIndex.get(curActiveKey) : undefined;
                const activeItem = activeIdx != null ? curDisplayedQueue[activeIdx] : undefined;
                if (activeItem) {
                    curConfirm({
                        title: `Reject the translation of line ${activeItem.index + 1}?`,
                        message: 'It is never offered again for this line, and the line is translated once more.',
                        confirmLabel: 'Reject and retranslate',
                    }).then((ok) => {
                        if (ok) {
                            const targetProj = activeItem.project_name || curEffectiveProject;
                            const removedKey = getRowKey(activeItem, curEffectiveProject);
                            const draftText = draftsRef.current.get(removedKey);
                            const badTarget = draftText !== undefined ? draftText : activeItem.translated;
                            api.blacklistAndRetry(targetProj, activeItem.episode, {
                                line_index: activeItem.index,
                                bad_target: badTarget,
                                source_text: activeItem.original,
                                reason: "Keyboard shortcut blacklist"
                            }).then(() => {
                                draftsRef.current.delete(removedKey);
                                etagRef.current = null;
                                curToast.success("Rejected: the line is translated again.");
                                const currentDisplayed = displayedQueueRef.current;
                                const currentKeyToIndex = latestRef.current.keyToIndex;
                                const nextProject = latestRef.current.effectiveProject;
                                setQueue(prev => prev.filter(it => !(
                                    (it.project_name || curEffectiveProject) === targetProj &&
                                    it.episode === activeItem.episode &&
                                    it.index === activeItem.index
                                )));
                                setTotalCount(prev => Math.max(0, prev - 1));
                                setActiveKey(prev => getNextActiveKeyAfterRemoval(currentDisplayed, currentKeyToIndex, nextProject, prev, removedKey));
                                if (currentDisplayed.length <= 1 && hasMoreRef.current) {
                                    latestRef.current.loadMore?.();
                                }
                            }).catch(err => {
                                console.error("Failed to blacklist and retry", err);
                                curToast.error("Could not reject the translation.");
                            });
                        }
                    });
                }
            }
        };

        window.addEventListener('keydown', handleKeyDown);
        return () => window.removeEventListener('keydown', handleKeyDown);
    }, []);

    useEffect(() => {
        if (effectiveActiveKey == null || activeIndex < 0) {
            lastScrolledKeyRef.current = null;
            return;
        }
        if (lastScrolledKeyRef.current === effectiveActiveKey) return;
        lastScrolledKeyRef.current = effectiveActiveKey;
        scrollToIndex(activeIndex, { align: 'auto' });
    }, [effectiveActiveKey, activeIndex, scrollToIndex]);

    const displayTotal = hasMore || totalCount > displayedQueue.length
        ? totalCount
        : displayedQueue.length;

    const handleResolveAll = async () => {
        if (!effectiveProject) return;
        const lineNoun = displayTotal === 1 ? 'line' : 'lines';
        const confirmOptions = activeEpisodeFilter
            ? {
                title: `Accept every review line in ${activeEpisodeFilter}?`,
                message: `The ${displayTotal} ${lineNoun} waiting in ${activeEpisodeFilter} are marked as reviewed and leave the list.`,
                confirmLabel: 'Accept all',
            }
            : {
                title: 'Accept every line to review?',
                message: `The ${displayTotal} ${lineNoun} waiting here are marked as reviewed and leave the list.`,
                confirmLabel: 'Accept all',
            };
        if (!(await confirm(confirmOptions))) return;
        setResolvingAll(true);
        try {
            if (activeEpisodeFilter) {
                await api.resolveAllReviewItems(effectiveProject, activeEpisodeFilter);
            } else {
                await api.resolveAllReviewItems(effectiveProject);
            }
            toast.success(activeEpisodeFilter ? `Resolved all items in ${activeEpisodeFilter}` : "All items resolved");
            draftsRef.current.clear();
            etagRef.current = null;
            setQueue([]);
            setTotalCount(0);
            setHasMore(false);
            setActiveKey(null);
        } catch (err) {
            console.error("Failed to resolve all", err);
            toast.error("Failed to resolve all items.");
        } finally {
            setResolvingAll(false);
        }
    };

    const handleLocalLineUpdate = useCallback((arg1, arg2, arg3, arg4) => {
        let episodeName, lineIndex, newText, targetProjectName;
        if (typeof arg1 === 'string' && typeof arg2 === 'number') {
            episodeName = arg1;
            lineIndex = arg2;
            newText = arg3;
            targetProjectName = arg4;
        } else {
            lineIndex = arg1;
            newText = arg2;
        }

        const curEffectiveProject = latestRef.current.effectiveProject;
        if (episodeName != null) {
            const key = getRowKey(
                { project_name: targetProjectName, episode: episodeName, index: lineIndex },
                curEffectiveProject
            );
            draftsRef.current.delete(key);
        }

        setQueue(prev => {
            let changed = false;
            const next = prev.map(item => {
                const matchesIndex = item.index === lineIndex;
                const matchesEp = !episodeName || item.episode === episodeName;
                const matchesProj = !targetProjectName || !item.project_name || item.project_name === targetProjectName;
                if (matchesIndex && matchesEp && matchesProj) {
                    if ((item.translated || '') === newText) return item;
                    changed = true;
                    return { ...item, translated: newText };
                }
                return item;
            });
            return changed ? next : prev;
        });
    }, []);

    const handleAcceptSuggestion = async (sug) => {
        if (!effectiveProject) return;
        try {
            await api.acceptFeedbackSuggestion(effectiveProject, {
                term: sug.term,
                translation: sug.suggested_translation,
                type: "other",
                gender: "n/a"
            });
            toast.success(`Added "${sug.term}" to glossary!`);
            setSuggestions(prev => prev.filter(s => s.term !== sug.term));
        } catch (err) {
            toast.error("Failed to accept suggestion");
        }
    };

    if (loading) {
        return (
            <div className="rounded-xl border border-gray-200 bg-white dark:border-gray-750 dark:bg-gray-850">
                <Spinner label="Loading the lines to review…" />
            </div>
        );
    }

    return (
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
            {/* Main Review Queue */}
            <div ref={queueContainerRef} className={`overflow-hidden rounded-xl border border-gray-200 bg-white dark:border-gray-750 dark:bg-gray-850 ${effectiveProject ? 'lg:col-span-2' : 'lg:col-span-3'}`}>
                <div className="flex items-start justify-between gap-3 border-b border-gray-100 px-4 py-3 dark:border-gray-750 sm:px-5">
                    <div className="flex min-w-0 flex-col">
                        <h2 className="flex items-center gap-2 text-sm font-semibold text-gray-900 dark:text-white">
                            <ShieldAlert size={16} className="text-rose-500" aria-hidden="true" /> Lines to review
                            <span className="rounded-full bg-gray-100 px-2 py-0.5 text-xs font-medium tabular-nums text-gray-600 dark:bg-gray-800 dark:text-gray-300">{displayTotal}</span>
                        </h2>
                        <p className="mt-0.5 hidden text-xs text-muted sm:block">
                            {shortcutsEnabled ? (
                                <>Keyboard shortcuts: <kbd className="px-1.5 py-0.5 rounded bg-gray-100 dark:bg-gray-800 border border-gray-200 dark:border-gray-700 text-gray-700 dark:text-gray-200 font-mono text-[9px]">j</kbd> next, <kbd className="px-1.5 py-0.5 rounded bg-gray-100 dark:bg-gray-800 border border-gray-200 dark:border-gray-700 text-gray-700 dark:text-gray-200 font-mono text-[9px]">k</kbd> prev, <kbd className="px-1.5 py-0.5 rounded bg-gray-100 dark:bg-gray-800 border border-gray-200 dark:border-gray-700 text-gray-700 dark:text-gray-200 font-mono text-[9px]">ctrl+enter</kbd> resolve, <kbd className="px-1.5 py-0.5 rounded bg-gray-100 dark:bg-gray-800 border border-gray-200 dark:border-gray-700 text-gray-700 dark:text-gray-200 font-mono text-[9px]">b</kbd> blacklist</>
                            ) : (
                                <>Single-key shortcuts off (<kbd className="px-1.5 py-0.5 rounded bg-gray-100 dark:bg-gray-800 border border-gray-200 dark:border-gray-700 text-gray-700 dark:text-gray-200 font-mono text-[9px]">ctrl+enter</kbd> still resolves)</>
                            )}
                        </p>
                    </div>
                    <div className="flex items-center gap-2">
                        <button
                            type="button"
                            role="switch"
                            aria-checked={shortcutsEnabled}
                            onClick={toggleShortcuts}
                            className="inline-flex items-center gap-1.5 rounded-lg border border-gray-200 px-2.5 py-1 text-xs font-medium text-gray-700 hover:bg-gray-50 dark:border-gray-700 dark:text-gray-300 dark:hover:bg-gray-800"
                            title="Toggle single-key shortcuts (j, k, b)"
                        >
                            <span>Shortcuts</span>
                            <span
                                aria-hidden="true"
                                className={`inline-flex h-4 w-7 items-center rounded-full transition-colors ${shortcutsEnabled ? 'bg-indigo-600' : 'bg-gray-300 dark:bg-gray-600'}`}
                            >
                                <span className={`inline-block h-3 w-3 rounded-full bg-white shadow transition-transform ${shortcutsEnabled ? 'translate-x-3.5' : 'translate-x-0.5'}`} />
                            </span>
                        </button>
                        {effectiveProject && displayedQueue.length > 0 && (
                            <button
                                onClick={handleResolveAll}
                                disabled={resolvingAll}
                                className="flex items-center gap-1.5 px-3 py-1.5 text-sm bg-gray-100 hover:bg-gray-200 dark:bg-gray-700 dark:hover:bg-gray-600 text-gray-700 dark:text-gray-300 rounded-lg font-medium transition-colors disabled:opacity-50"
                            >
                                <CheckCircle size={14} /> Resolve All
                            </button>
                        )}
                        <button
                            type="button"
                            onClick={() => loadQueue({ useEtag: true })}
                            aria-label="Refresh Queue"
                            className="p-1.5 text-icon-muted hover:text-indigo-600 hover:bg-indigo-50 dark:hover:text-indigo-300 dark:hover:bg-indigo-900/20 rounded-lg transition-colors"
                            title="Refresh Queue"
                        >
                            <RefreshCw size={16} aria-hidden="true" />
                        </button>
                    </div>
                </div>

                {/* Active Filter Chip Banner */}
                {activeEpisodeFilter && (
                    <div className="mx-6 mt-4 p-3 bg-amber-50 dark:bg-amber-950/40 border border-amber-200 dark:border-amber-800 rounded-xl flex items-center justify-between text-xs animate-in fade-in duration-200">
                        <div className="flex items-center gap-2 text-amber-900 dark:text-amber-200">
                            <span className="p-1 bg-amber-100 dark:bg-amber-900/60 rounded-md">
                                <Filter size={13} className="text-amber-600 dark:text-amber-400" />
                            </span>
                            <span>
                                Filtered to episode: <strong className="font-semibold text-amber-950 dark:text-amber-100">{activeEpisodeFilter}</strong>
                                {effectiveProject && <> &middot; Project: <strong className="font-semibold text-amber-950 dark:text-amber-100">{effectiveProject}</strong></>}
                                <span className="text-amber-700/70 dark:text-amber-400/70 ml-1.5">
                                    ({displayTotal} line{displayTotal !== 1 ? 's' : ''})
                                </span>
                            </span>
                        </div>
                        <button
                            type="button"
                            onClick={handleClearEpisodeFilter}
                            className="px-2.5 py-1 bg-white hover:bg-amber-100 dark:bg-gray-800 dark:hover:bg-gray-700 text-amber-900 dark:text-amber-200 border border-amber-200 dark:border-amber-800 rounded-lg flex items-center gap-1 font-semibold transition-colors shadow-xs"
                            title="Clear filter and view all episodes"
                        >
                            <X size={12} />
                            <span>Clear Filter</span>
                        </button>
                    </div>
                )}

                <div className="p-0">
                    {loadError && displayedQueue.length === 0 ? (
                        <div className="text-center py-12 px-4" role="alert">
                            <div className="inline-flex items-center justify-center w-16 h-16 rounded-full bg-rose-50 dark:bg-rose-900/20 mb-4">
                                <ShieldAlert size={32} className="text-rose-500" aria-hidden="true" />
                            </div>
                            <h3 className="text-lg font-medium text-gray-900 dark:text-white mb-1">Couldn’t load lines to review</h3>
                            <p className="text-muted text-sm mb-4">{loadError}</p>
                            <button
                                type="button"
                                onClick={() => loadQueue({ useEtag: false })}
                                className="inline-flex items-center gap-1.5 px-4 py-2 text-sm font-medium rounded-lg bg-indigo-600 hover:bg-indigo-700 text-white transition-colors"
                            >
                                <RefreshCw size={14} aria-hidden="true" /> Retry
                            </button>
                        </div>
                    ) : displayedQueue.length === 0 ? (
                        <div className="text-center py-12">
                            <div className="inline-flex items-center justify-center w-16 h-16 rounded-full bg-emerald-50 dark:bg-emerald-900/20 mb-4">
                                <CheckCircle size={32} className="text-emerald-500" />
                            </div>
                            <h3 className="text-lg font-medium text-gray-900 dark:text-white mb-1">You’re all caught up!</h3>
                            <p className="text-muted text-sm">
                                {activeEpisodeFilter ? `No items in episode "${activeEpisodeFilter}" need manual review.` : 'No items currently need manual review.'}
                            </p>
                        </div>
                    ) : (
                        <div
                            ref={scrollContainerRef}
                            onScroll={handleListScroll}
                            className="max-h-[600px] overflow-y-auto"
                        >
                            <div ref={listContainerRef}>
                                {topSpacerHeight > 0 && (
                                    <div aria-hidden="true" data-virtual-spacer="top" style={{ height: topSpacerHeight }} />
                                )}
                                <div className="divide-y divide-gray-100 dark:divide-gray-700">
                                    {renderedQueue.map((item) => {
                                        const resolvedProject = item.project_name || effectiveProject;
                                        const rowKey = getRowKey(item, effectiveProject);
                                        return (
                                            <ReviewQueueRow
                                                key={rowKey}
                                                item={item}
                                                rowKey={rowKey}
                                                isActive={rowKey === effectiveActiveKey}
                                                isResolving={resolvingId === rowKey}
                                                resolvedProject={resolvedProject}
                                                showProjectBadge={!projectName && Boolean(item.project_name)}
                                                onSelect={handleSelect}
                                                onResolve={handleResolve}
                                                onResolved={handleItemResolved}
                                                onUpdateLineText={handleLocalLineUpdate}
                                                onDraftChange={handleDraftChange}
                                                onSkip={handleSkip}
                                                registerRow={registerRow}
                                            />
                                        );
                                    })}
                                </div>
                                {bottomSpacerHeight > 0 && (
                                    <div aria-hidden="true" data-virtual-spacer="bottom" style={{ height: bottomSpacerHeight }} />
                                )}
                            </div>
                            {loadingMore && (
                                <div className="py-3 text-center text-xs text-muted">
                                    Loading more…
                                </div>
                            )}
                        </div>
                    )}
                </div>
            </div>

            {/* Glossary Suggestions sidebar */}
            {effectiveProject && (
                <div className="flex flex-col gap-3 rounded-xl border border-gray-200 bg-white p-4 dark:border-gray-750 dark:bg-gray-850 sm:p-5">
                    <div>
                        <h2 className="flex items-center gap-2 text-sm font-semibold text-gray-900 dark:text-white">
                            <BookOpen size={16} className="text-indigo-500" />
                            Suggested glossary terms
                        </h2>
                        <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                            Names and terms that keep coming back in the translated episodes. Adding them keeps them the same everywhere.
                        </p>
                    </div>

                    {suggestions.length === 0 ? (
                        <div className="py-6 text-center text-xs text-muted">
                            Nothing yet. Terms show up here as more episodes are translated.
                        </div>
                    ) : (
                        <div className="divide-y divide-gray-100 dark:divide-gray-700 overflow-y-auto max-h-[400px] flex-1">
                            {suggestions.map((sug, i) => (
                                <div key={`${sug.term}-${i}`} className="py-3 flex items-center justify-between gap-3 group">
                                    <div className="flex flex-col gap-1 min-w-0">
                                        <span className="text-xs font-bold text-gray-900 dark:text-white truncate">{sug.term}</span>
                                        <div className="flex items-center gap-2 text-[10px] text-muted">
                                            <span className="truncate text-indigo-600 dark:text-indigo-400 font-medium">{sug.suggested_translation}</span>
                                            <span>•</span>
                                            <span>{sug.occurrences}x</span>
                                        </div>
                                    </div>
                                    <button
                                        onClick={() => handleAcceptSuggestion(sug)}
                                        className="flex items-center gap-1 p-1 bg-indigo-50 hover:bg-indigo-100 dark:bg-indigo-950/40 dark:hover:bg-indigo-900/60 text-indigo-600 dark:text-indigo-400 rounded-lg text-[10px] font-bold transition-all"
                                        title="Add to Glossary"
                                    >
                                        <Plus size={12} /> Add
                                    </button>
                                </div>
                            ))}
                        </div>
                    )}
                </div>
            )}
        </div>
    );
};

export default ReviewQueuePanel;
