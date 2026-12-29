import { useState, useEffect, useCallback, useRef } from 'react';
import { api } from '../../api';
import { useWsConnected } from '../../context/JobContext';
import { usePoll } from '../../hooks/usePoll';
import { isQueueStatus } from './queueStatus';

// A runner claiming an episode (agent_task_claimed) turns its row from Waiting to Translating: show that at once.
const QUEUE_EVENTS = ['queue_updated', 'agent_submission', 'sync_completed', 'agent_runner_submitted', 'agent_task_claimed'];
const TERMINAL_JOB_STATUSES = ['completed', 'failed', 'cancelled'];

const jsonEqual = (a, b) => {
    if (Object.is(a, b)) return true;
    if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return false;
    if (Array.isArray(a) || Array.isArray(b)) {
        if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
        for (let i = 0; i < a.length; i += 1) {
            if (!jsonEqual(a[i], b[i])) return false;
        }
        return true;
    }
    const keysA = Object.keys(a);
    const keysB = Object.keys(b);
    if (keysA.length !== keysB.length) return false;
    for (let i = 0; i < keysA.length; i += 1) {
        const key = keysA[i];
        if (!Object.prototype.hasOwnProperty.call(b, key) || !jsonEqual(a[key], b[key])) return false;
    }
    return true;
};

const reconcileQueueItems = (prevItems, nextItems) => {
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

const reconcileQueueData = (prev, rawNext) => {
    const next = rawNext || { items: [], summary: {}, rate_limits: {} };
    const items = reconcileQueueItems(prev.items, next.items);
    const nextSummary = next.summary || {};
    const summary = jsonEqual(prev.summary, nextSummary) ? prev.summary : nextSummary;
    const nextRateLimits = next.rate_limits || {};
    const rate_limits = jsonEqual(prev.rate_limits, nextRateLimits) ? prev.rate_limits : nextRateLimits;

    const prevKeys = Object.keys(prev);
    const nextKeys = Object.keys(next);
    if (
        items === prev.items
        && summary === prev.summary
        && rate_limits === prev.rate_limits
        && prevKeys.length === nextKeys.length
        && nextKeys.every(k => k === 'items' || k === 'summary' || k === 'rate_limits' || jsonEqual(prev[k], next[k]))
    ) {
        return prev;
    }
    return {
        ...next,
        items,
        summary,
        rate_limits,
    };
};

export const useQueueData = ({ toast, activeJobs, hasActiveJobs: hasActiveJobsProp, getActiveJobs, isVisibleTab = true }) => {
    const wsConnected = useWsConnected();
    const [queueData, setQueueData] = useState({ items: [], summary: {}, rate_limits: {}, paused: false });
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState(null);
    const [selectedJobLogs, setSelectedJobLogs] = useState(null);
    const [checkingLimit, setCheckingLimit] = useState(false);
    const isMounted = useRef(true);
    const etagRef = useRef(null);

    const loadQueue = useCallback(async ({ signal } = {}) => {
        try {
            const res = await api.getQueue(false, undefined, signal, etagRef.current);
            if (res.status === 304) return;
            if (res.headers?.etag) etagRef.current = res.headers.etag;
            if (isMounted.current) {
                setQueueData(prev => reconcileQueueData(prev, res.data));
                setError(null);
                setLoading(false);
            }
        } catch (e) {
            if (signal?.aborted) return;
            etagRef.current = null;
            console.error("Failed to fetch queue:", e);
            if (isMounted.current) {
                setError("Failed to fetch queue data");
                setLoading(false);
            }
            throw e; // lets the poller back off
        }
    }, []);

    const hasActiveQueueItems = (queueData.items || []).some(item => isQueueStatus(item?.status));
    const hasActiveJobs = typeof hasActiveJobsProp === 'boolean'
        ? hasActiveJobsProp
        : Object.values(activeJobs || {}).some(job => job && !TERMINAL_JOB_STATUSES.includes(job.status));
    const isIdle = !hasActiveQueueItems && !hasActiveJobs;

    // The queue list: every 10 s while active or without WebSocket, slowed to a 60 s safety net when idle on a
    // live WebSocket, paused while hidden or on autopilot, and refreshed at once when the server says it changed.
    const { refresh } = usePoll(loadQueue, {
        intervalMs: !isVisibleTab ? null : (wsConnected && isIdle ? 60000 : 10000),
        refreshOn: QUEUE_EVENTS,
    });
    const fetchQueue = useCallback(() => refresh().catch(() => {}), [refresh]);

    const prevVisibleTab = useRef(isVisibleTab);
    useEffect(() => {
        const wasVisible = prevVisibleTab.current;
        prevVisibleTab.current = isVisibleTab;
        if (!wasVisible && isVisibleTab) {
            fetchQueue();
        }
    }, [isVisibleTab, fetchQueue]);

    useEffect(() => {
        isMounted.current = true;
        const handleAgentSubmitted = (e) => {
            const detail = e.detail || {};
            if (toast?.success) {
                toast.success(`Agent translation submitted: ${detail.project_name || 'Project'} ${detail.episode_name || ''}`);
            }
        };
        window.addEventListener('omnisub:agent-submitted', handleAgentSubmitted);
        return () => {
            isMounted.current = false;
            window.removeEventListener('omnisub:agent-submitted', handleAgentSubmitted);
        };
    }, [toast]);

    const handleAction = useCallback(async (actionFn, itemId, successMsg) => {
        try {
            await actionFn(itemId);
            if (toast?.success) toast.success(successMsg);
            fetchQueue();
        } catch (e) {
            console.error(`Action failed:`, e);
            if (toast?.error) toast.error(`Failed to perform action: ${e.response?.data?.message || e.response?.data?.detail || e.message}`);
        }
    }, [fetchQueue, toast]);

    const handlePauseResume = useCallback(async () => {
        try {
            if (queueData.paused) {
                await api.resumeQueue();
                if (toast?.success) toast.success('Translations resumed.');
            } else {
                await api.pauseQueue();
                if (toast?.success) toast.success('Translations paused.');
            }
            fetchQueue();
        } catch (e) {
            console.error("Failed to toggle queue pause:", e);
            if (toast?.error) toast.error('Failed to toggle queue worker state');
        }
    }, [queueData.paused, fetchQueue, toast]);

    const handleCheckDailyLimit = useCallback(async () => {
        setCheckingLimit(true);
        try {
            const res = await api.checkDailyLimit();
            const cleared = res.data.cleared || [];
            if (cleared.length > 0) {
                if (toast?.success) toast.success(`Daily limit lifted — resuming: ${cleared.join(', ')}`);
            } else if ((res.data.checked || 0) === 0) {
                if (toast?.info) toast.info('No models are currently daily-limited.');
            } else {
                if (toast?.info) toast.info('Daily limit still in effect. Will keep auto-checking.');
            }
            fetchQueue();
        } catch (e) {
            console.error("Failed to check daily limit:", e);
            if (toast?.error) toast.error('Failed to check daily limit');
        } finally {
            if (isMounted.current) {
                setCheckingLimit(false);
            }
        }
    }, [fetchQueue, toast]);

    const handleClearHistory = useCallback(async () => {
        try {
            const res = await api.clearQueueHistory();
            if (toast?.success) toast.success(`Cleared ${res.data.cleared_count} history items`);
            fetchQueue();
        } catch (e) {
            console.error("Failed to clear queue history:", e);
            if (toast?.error) toast.error('Failed to clear queue history');
        }
    }, [fetchQueue, toast]);

    const activeJobsRef = useRef(activeJobs);
    useEffect(() => {
        activeJobsRef.current = activeJobs;
    }, [activeJobs]);

    const getActiveJobsRef = useRef(getActiveJobs);
    useEffect(() => {
        getActiveJobsRef.current = getActiveJobs;
    }, [getActiveJobs]);

    const handleViewLogs = useCallback(async (itemId, title) => {
        try {
            let logs = [];
            // A running queue row's card carries no logs of its own (the activity snapshot lists work,
            // not log lines); ask the queue for them unless a live job already has some.
            const liveJobs = getActiveJobsRef.current ? getActiveJobsRef.current() : activeJobsRef.current;
            const runningJob = Object.values(liveJobs || {}).find(j => j && j.id === `bg_${itemId}`);
            if (runningJob && Array.isArray(runningJob.logs) && runningJob.logs.length > 0) {
                logs = runningJob.logs;
            } else {
                const res = await api.getQueueItemLogs(itemId);
                logs = res.data.logs || [];
            }
            if (isMounted.current) {
                setSelectedJobLogs({ title, itemId, logs });
            }
        } catch (e) {
            console.error("Failed to fetch logs:", e);
            if (toast?.error) toast.error('Failed to load task logs');
        }
    }, [toast]);

    const [syncingTasks, setSyncingTasks] = useState(false);

    const handleSyncTasks = useCallback(async () => {
        setSyncingTasks(true);
        try {
            const res = await api.syncAgentTasks();
            const released = res.data?.released_claims?.length || 0;
            const reconciled = res.data?.reconciled_queue_items || 0;
            if (released > 0 || reconciled > 0) {
                if (toast?.success) toast.success(`Synced: ${released} abandoned agent claim(s) released, ${reconciled} already-translated item(s) completed.`);
            } else {
                if (toast?.info) toast.info('All agent tasks and queue items are up to date.');
            }
            fetchQueue();
        } catch (e) {
            console.error("Failed to sync agent tasks:", e);
            if (toast?.error) toast.error('Failed to sync agent tasks');
        } finally {
            if (isMounted.current) {
                setSyncingTasks(false);
            }
        }
    }, [fetchQueue, toast]);

    const [syncingDisk, setSyncingDisk] = useState(false);

    const handleSyncDisk = useCallback(async () => {
        setSyncingDisk(true);
        try {
            const res = await api.syncDisk({ re_queue_removed: true });
            const data = res.data || {};
            const found = data.total_translations_found || 0;
            const removed = data.total_translations_removed || 0;
            const requeued = data.total_queue_requeued || 0;
            if (found > 0 || removed > 0 || requeued > 0) {
                if (toast?.success) toast.success(`Disk sync complete: ${found} found, ${removed} removed, ${requeued} re-queued.`);
            } else {
                if (toast?.info) toast.info('All disk subtitles and project statuses are up to date.');
            }
            fetchQueue();
        } catch (e) {
            console.error("Failed to sync disk subtitles:", e);
            if (toast?.error) toast.error('Failed to sync disk subtitles');
        } finally {
            if (isMounted.current) {
                setSyncingDisk(false);
            }
        }
    }, [fetchQueue, toast]);

    // 'active': everything waiting and running (episodes being translated stop at once); 'pending': waiting only.
    const handleCancelAll = useCallback(async (status = 'active') => {
        try {
            const res = await api.cancelAllQueueItems(status);
            const n = res.data?.cancelled_count ?? 0;
            if (toast?.success) toast.success(`Cancelled ${n} translation${n === 1 ? '' : 's'}.`);
            fetchQueue();
        } catch (e) {
            console.error("Failed to cancel all tasks:", e);
            if (toast?.error) toast.error(`Failed to cancel all tasks: ${e.response?.data?.detail || e.message}`);
        }
    }, [fetchQueue, toast]);

    const handleClearQueue = useCallback(async (status = 'history') => {
        try {
            const res = await api.clearQueue(status);
            if (status === 'all' || status === 'active' || status === 'pending') {
                try {
                    await api.clearAgentTasks(status);
                } catch {
                    // optional
                }
            }
            const n = res.data?.cleared_count ?? 0;
            const label = ['all', 'pending', 'active'].includes(status) ? status : 'history';
            if (toast?.success) toast.success(status === 'cancelled' ? `Cleared ${n} cancelled item${n === 1 ? '' : 's'}` : `Cleared ${n} ${label} queue item(s)`);
            fetchQueue();
        } catch (e) {
            console.error(`Failed to clear queue (${status}):`, e);
            if (toast?.error) toast.error(`Failed to clear queue: ${e.response?.data?.detail || e.message}`);
        }
    }, [fetchQueue, toast]);

    const handleDeleteQueueItem = useCallback(async (itemId) => {
        try {
            await api.deleteQueueItem(itemId);
            if (toast?.success) toast.success('Queue item removed');
            fetchQueue();
        } catch (e) {
            console.error("Failed to delete queue item:", e);
            if (toast?.error) toast.error(`Failed to delete queue item: ${e.response?.data?.detail || e.message}`);
        }
    }, [fetchQueue, toast]);

    const handleBulkDelete = useCallback(async (itemIds) => {
        if (!itemIds || itemIds.length === 0) return;
        const results = await Promise.allSettled(itemIds.map(id => api.deleteQueueItem(id)));
        const errors = results.filter(r => r.status === 'rejected').map(r => r.reason);
        const deleted = results.length - errors.length;
        if (errors.length > 0) console.error('Failed to delete queue items:', errors);
        if (errors.length === 0) toast?.success?.(`Deleted ${deleted} item(s)`);
        else if (deleted > 0) toast?.warning?.(`Deleted ${deleted} item(s); ${errors.length} could not be deleted.`);
        else toast?.error?.('Failed to delete selected queue items');
        fetchQueue();
    }, [fetchQueue, toast]);

    return {
        queueData,
        loading,
        error,
        selectedJobLogs,
        setSelectedJobLogs,
        checkingLimit,
        syncingTasks,
        fetchQueue,
        handleAction,
        handlePauseResume,
        handleCheckDailyLimit,
        handleClearHistory,
        handleCancelAll,
        handleClearQueue,
        handleDeleteQueueItem,
        handleBulkDelete,
        handleViewLogs,
        handleSyncTasks,
        syncingDisk,
        handleSyncDisk,
    };
};

