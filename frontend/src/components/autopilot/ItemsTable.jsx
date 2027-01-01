import { memo, useState, useEffect, useCallback, useRef } from 'react';
import { Search, Play, RotateCcw, SkipForward, ChevronLeft, ChevronRight, Film, Tv, Clock } from 'lucide-react';
import { api } from '../../api';
import { useWsConnected } from '../../context/JobContext';
import { usePoll } from '../../hooks/usePoll';
import { reconcileById } from '../../utils/reconcileById';
import { Button, Card, EmptyState, INPUT, Spinner } from '../ui';
import {
    ACTIVE_STATES, AUTOPILOT_EVENTS, STATE_ORDER, STATE_LABEL, SOURCE_KIND_LABEL, WS_ACTIVE_INTERVAL_MS,
    WS_IDLE_INTERVAL_MS, baseName, canCheckNow, canRetry, canSkip, errorText, fmtAgo, isMissingEndpoint, itemTitle, lastEvent, reasonText,
} from './autopilotMeta';
import ItemDrawer from './ItemDrawer';
import StateChip from './StateChip';
import WaitingCountdown from './WaitingCountdown';

const PAGE = 25;
const ACTIVE_INTERVAL_MS = 5000;
const IDLE_INTERVAL_MS = 30000;

const raceWithAbort = (promise, signal) => {
    if (!signal) return promise;
    if (signal.aborted) {
        promise.catch(() => {});
        return Promise.resolve({ __aborted: true });
    }
    return new Promise((resolve, reject) => {
        const onAbort = () => resolve({ __aborted: true });
        signal.addEventListener('abort', onAbort, { once: true });
        promise.then(
            (val) => { signal.removeEventListener('abort', onAbort); resolve(val); },
            (err) => {
                signal.removeEventListener('abort', onAbort);
                if (signal.aborted) resolve({ __aborted: true });
                else reject(err);
            },
        );
    });
};

const ItemRow = memo(({ item, busy, onSelect, onCheckNow, onRetry, onSkip }) => {
    const Kind = item.kind === 'movie' ? Film : Tv;
    const sourceLabel = SOURCE_KIND_LABEL[item.source_kind] || item.source_kind || '';
    const titleBtnRef = useRef(null);
    return (
        <li
            onClick={(e) => {
                if (e.target.closest('button, a, input, select, textarea')) return;
                onSelect(item.id, titleBtnRef.current);
            }}
            className="flex cursor-pointer flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3 hover:bg-gray-50 dark:hover:bg-gray-800/50 sm:px-5"
        >
            <Kind size={16} className="shrink-0 text-icon-muted" aria-hidden="true" />
            <div className="min-w-0 flex-1 basis-56">
                <button
                    ref={titleBtnRef}
                    type="button"
                    onClick={(e) => {
                        e.stopPropagation();
                        onSelect(item.id, e.currentTarget);
                    }}
                    className="block max-w-full truncate rounded text-left text-sm font-semibold text-gray-900 hover:text-indigo-600 dark:text-white dark:hover:text-indigo-400"
                    title={item.media_path}
                >
                    {itemTitle(item)}
                </button>
                <div className="truncate text-xs text-gray-500 dark:text-gray-400">{baseName(item.media_path)}</div>
            </div>
            <div className="shrink-0 basis-36">
                <StateChip state={item.state} />
                {item.state === 'waiting' && <WaitingCountdown dueAt={item.due_at} />}
                {item.state === 'failed' && item.attempts > 0 && (
                    <div className="mt-1 text-xs text-muted">after {item.attempts} attempt{item.attempts === 1 ? '' : 's'}</div>
                )}
            </div>
            <div className="min-w-0 flex-1 basis-56 text-xs text-gray-500 dark:text-gray-400">
                <div className="line-clamp-2" title={lastEvent(item)}>{lastEvent(item) || (item.reason ? reasonText(item.reason) : '')}</div>
                <div className="mt-0.5">
                    {sourceLabel}{sourceLabel && item.updated_at ? ' · ' : ''}{fmtAgo(item.updated_at)}
                </div>
            </div>
            <div className="flex shrink-0 gap-1.5">
                {canCheckNow(item.state) && (
                    <Button size="sm" icon={Play} loading={busy} title="Do not wait, check this file now" onClick={(e) => onCheckNow(e, item)}>Check now</Button>
                )}
                {canRetry(item.state) && (
                    <Button size="sm" icon={RotateCcw} loading={busy} title="Run this item again from the start" onClick={(e) => onRetry(e, item)}>Retry</Button>
                )}
                {canSkip(item.state) && (
                    <Button size="sm" variant="ghost" icon={SkipForward} disabled={busy} title="Leave this file alone" onClick={(e) => onSkip(e, item)}>Skip</Button>
                )}
            </div>
        </li>
    );
});

ItemRow.displayName = 'ItemRow';

const ItemsTable = ({ state, onStateChange, toast, onChanged, refreshKey, activeCount = 0, hasActive }) => {
    const wsConnected = useWsConnected();
    const [items, setItems] = useState([]);
    const [total, setTotal] = useState(0);
    const [offset, setOffset] = useState(0);
    const [query, setQuery] = useState('');
    const [debounced, setDebounced] = useState('');
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState('');
    const [unsupported, setUnsupported] = useState(false);
    const [busyId, setBusyId] = useState('');
    const [openId, setOpenId] = useState(null);
    const openerRef = useRef(null);
    const prevOpenIdRef = useRef(null);
    const etagRef = useRef(null);
    const inFlightCtrlRef = useRef(null);
    const mountedRef = useRef(false);
    const hasErrorRef = useRef(false);
    const loadingRef = useRef(true);

    useEffect(() => {
        const next = query.trim();
        if (next === debounced) return undefined;
        const t = setTimeout(() => { setDebounced(next); setOffset(0); }, 300);
        return () => clearTimeout(t);
    }, [query, debounced]);

    useEffect(() => { setOffset(0); }, [state]);

    const isActive = hasActive ?? (activeCount > 0 || items.some(i => ACTIVE_STATES.includes(i.state)));
    const pollIntervalMs = wsConnected
        ? (isActive ? WS_ACTIVE_INTERVAL_MS : WS_IDLE_INTERVAL_MS)
        : (isActive ? ACTIVE_INTERVAL_MS : IDLE_INTERVAL_MS);

    const load = useCallback(async ({ signal } = {}) => {
        const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
        inFlightCtrlRef.current = ctrl;
        const onOuterAbort = () => ctrl?.abort();
        if (signal && ctrl) {
            if (signal.aborted) ctrl.abort();
            else signal.addEventListener('abort', onOuterAbort, { once: true });
        }
        const effectiveSignal = ctrl?.signal || signal;
        let aborted = false;
        try {
            const res = await raceWithAbort(
                api.getAutopilotItems({ state, q: debounced, limit: PAGE, offset }, effectiveSignal, etagRef.current),
                effectiveSignal,
            );
            if (res?.__aborted || effectiveSignal?.aborted) {
                aborted = true;
                return;
            }
            if (res?.headers?.etag) etagRef.current = res.headers.etag;
            if (res?.status === 304) {
                if (hasErrorRef.current) {
                    hasErrorRef.current = false;
                    setError('');
                }
                return;
            }
            const d = res?.data || {};
            setItems(prev => reconcileById(prev, d.items));   // an unchanged item keeps its object, and its row
            setTotal(d.total ?? (d.items || []).length);
            if (hasErrorRef.current) {
                hasErrorRef.current = false;
                setError('');
            }
        } catch (e) {
            if (effectiveSignal?.aborted || e?.code === 'ERR_CANCELED' || e?.name === 'CanceledError' || e?.name === 'AbortError') {
                aborted = true;
                return;
            }
            if (isMissingEndpoint(e)) {
                setUnsupported(true);
                hasErrorRef.current = true;
                setError('This server does not have Autopilot yet. Update Omnisub.');
                return;
            }
            hasErrorRef.current = true;
            setError(errorText(e));
            throw e;
        } finally {
            if (signal && ctrl) signal.removeEventListener('abort', onOuterAbort);
            if (inFlightCtrlRef.current === ctrl) inFlightCtrlRef.current = null;
            if (!aborted && !effectiveSignal?.aborted && loadingRef.current) {
                loadingRef.current = false;
                setLoading(false);
            }
        }
    }, [state, debounced, offset]);

    const { refresh } = usePoll(load, {
        intervalMs: pollIntervalMs,
        enabled: !unsupported,
        refreshOn: AUTOPILOT_EVENTS,
    });

    useEffect(() => {
        if (!mountedRef.current) {
            mountedRef.current = true;
            return;
        }
        etagRef.current = null;
        loadingRef.current = true;
        setLoading(true);
        if (inFlightCtrlRef.current) {
            inFlightCtrlRef.current.abort();
            inFlightCtrlRef.current = null;
        }
        refresh();
    }, [state, debounced, offset, refreshKey, refresh]);

    const act = useCallback(async (e, item, fn, okMsg) => {
        e.stopPropagation();
        setBusyId(item.id);
        try {
            await fn(item.id);
            toast.success(okMsg);
            await refresh();
            if (onChanged) onChanged();
        } catch (err) {
            toast.error(`${itemTitle(item)}: ${errorText(err)}`);
        } finally {
            setBusyId('');
        }
    }, [toast, refresh, onChanged]);

    const handleSelect = useCallback((id, triggerEl) => {
        openerRef.current = triggerEl || document.activeElement;
        setOpenId(id);
    }, []);
    const handleCheckNow = useCallback((e, item) => act(e, item, api.autopilotItemNow, 'Checking now.'), [act]);
    const handleRetry = useCallback((e, item) => act(e, item, api.retryAutopilotItem, 'Queued for another try.'), [act]);
    const handleSkip = useCallback((e, item) => act(e, item, api.skipAutopilotItem, 'Skipped.'), [act]);
    const handleCloseDrawer = useCallback(() => setOpenId(null), []);

    useEffect(() => {
        if (prevOpenIdRef.current && !openId) {
            const target = openerRef.current;
            openerRef.current = null;
            if (target && typeof target.focus === 'function' && target.isConnected) {
                target.focus();
            }
        }
        prevOpenIdRef.current = openId;
    }, [openId]);
    const handleDrawerChanged = useCallback(() => {
        refresh();
        if (onChanged) onChanged();
    }, [refresh, onChanged]);

    const clearFilters = () => {
        setQuery('');
        setDebounced('');
        setOffset(0);
        if (state) onStateChange('');
    };

    const pages = Math.max(1, Math.ceil(total / PAGE));
    const page = Math.floor(offset / PAGE) + 1;

    return (
        <Card
            title={`Items (${total})`}
            subtitle="Every file Autopilot has seen, newest first."
            padded={false}
            actions={(
                <>
                    <select
                        value={state} onChange={(e) => onStateChange(e.target.value)} aria-label="Filter by state"
                        className={`${INPUT} !w-auto`}
                    >
                        <option value="">All (active first)</option>
                        {STATE_ORDER.map(s => <option key={s} value={s}>{STATE_LABEL[s]}</option>)}
                    </select>
                    <div className="relative">
                        <Search size={14} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-icon-muted" aria-hidden="true" />
                        <input
                            type="search" value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search title or file" aria-label="Search items"
                            className={`${INPUT} w-44 pl-8`}
                        />
                    </div>
                </>
            )}
        >
            {error ? (
                <p role="alert" className="p-5 text-sm text-rose-600 dark:text-rose-400">{error}</p>
            ) : loading && items.length === 0 ? (
                <Spinner label="Loading items..." />
            ) : items.length === 0 ? (
                <EmptyState
                    icon={Clock}
                    title={state || debounced ? 'No items match this filter' : 'Nothing here yet'}
                    description={state || debounced ? undefined : 'New Sonarr and Radarr imports show up as soon as they are detected.'}
                    action={(state || debounced) && <Button onClick={clearFilters}>Clear filters</Button>}
                />
            ) : (
                <ul className="divide-y divide-gray-100 dark:divide-gray-750">
                    {items.map(it => (
                        <ItemRow
                            key={it.id}
                            item={it}
                            busy={busyId === it.id}
                            onSelect={handleSelect}
                            onCheckNow={handleCheckNow}
                            onRetry={handleRetry}
                            onSkip={handleSkip}
                        />
                    ))}
                </ul>
            )}

            {total > PAGE && (
                <div className="flex items-center justify-between border-t border-gray-100 p-3 text-xs text-gray-500 dark:border-gray-750 dark:text-gray-400">
                    <span>Page {page} of {pages}</span>
                    <div className="flex gap-1.5">
                        <Button size="sm" icon={ChevronLeft} disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>Previous</Button>
                        <Button size="sm" disabled={offset + PAGE >= total} onClick={() => setOffset(offset + PAGE)}>Next <ChevronRight size={14} /></Button>
                    </div>
                </div>
            )}

            {openId && (
                <ItemDrawer
                    itemId={openId} toast={toast} onClose={handleCloseDrawer}
                    onChanged={handleDrawerChanged}
                />
            )}
        </Card>
    );
};

export default ItemsTable;
