import { memo, useState, useEffect, useCallback, useMemo } from 'react';
import { Clock, Pause, Play, RotateCcw, Trash2, X } from 'lucide-react';
import { api } from '../../api';
import { useToast } from '../../context/ToastContext';
import { useVirtualList } from '../../hooks/useVirtualList';
import { Button, Card, ConfirmDialog, EmptyState } from '../ui';
import AgentTaskModal from '../modals/AgentTaskModal';
import QueueItemRow from './QueueItemRow';
import { isQueueStatus } from './queueStatus';

const EMPTY_LIVE = {};
const WORK_TYPE_OPTIONS = [
    ['translation', 'Translation'],
    ['retranslate', 'Retranslation'],
    ['extraction', 'Extraction'],
    ['export_retry', 'Export retry'],
];

function QueueItemList({ items = [], view = 'queue', live = EMPTY_LIVE, onViewLogs, onAction, onDelete, onBulkDelete, onRefresh }) {
    const toast = useToast();
    const [selected, setSelected] = useState(() => new Set());
    const [filter, setFilter] = useState('all'); // queue view: all | running | waiting | postponed
    const [workType, setWorkType] = useState('all');
    const [busy, setBusy] = useState(false);
    const [confirmDelete, setConfirmDelete] = useState(false);
    const [preparingId, setPreparingId] = useState(null);
    const [agentModalData, setAgentModalData] = useState(null);

    const shown = useMemo(() => {
        const inView = items.filter(i => (view === 'queue' ? isQueueStatus(i.status) : !isQueueStatus(i.status)));
        return inView.filter(i => {
            if (view === 'queue') {
                if (filter === 'running' && i.status !== 'running') return false;
                if (filter === 'waiting' && !['pending', 'queued', 'paused_daily_limit'].includes(i.status)) return false;
                if (filter === 'postponed' && i.status !== 'postponed') return false;
            }
            if (workType !== 'all' && (i.work_type || i.kind || 'translation').toLowerCase() !== workType) return false;
            return true;
        });
    }, [items, view, filter, workType]);

    const getItemKey = useCallback((index) => shown[index]?.id ?? index, [shown]);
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
        count: shown.length,
        getItemKey,
        estimateSize: 84,
        overscan: 10,
        fallbackCount: 60,
    });

    const counts = useMemo(() => {
        if (view !== 'queue') return null;
        let all = 0;
        let running = 0;
        let waiting = 0;
        let postponed = 0;
        for (const i of items) {
            if (!isQueueStatus(i.status)) continue;
            all += 1;
            if (i.status === 'running') running += 1;
            else if (i.status === 'postponed') postponed += 1;
            else if (i.status === 'pending' || i.status === 'queued' || i.status === 'paused_daily_limit') waiting += 1;
        }
        return { all, running, waiting, postponed };
    }, [items, view]);

    useEffect(() => {
        setSelected(new Set());
        resetScroll();
    }, [view, filter, workType, resetScroll]);

    const allSelected = useMemo(
        () => shown.length > 0 && shown.every(i => selected.has(i.id)),
        [shown, selected],
    );
    const toggle = useCallback((id) => setSelected(prev => {
        const next = new Set(prev);
        if (next.has(id)) next.delete(id);
        else next.add(id);
        return next;
    }), []);

    // One bulk action: run `fn` on every selected item whose status allows it and report the outcome.
    const runBulk = async (verb, allowed, fn) => {
        const targets = shown.filter(i => selected.has(i.id) && (!allowed || allowed.includes(i.status)));
        if (!targets.length) {
            toast.info(`None of the selected items can be ${verb}.`);
            return;
        }
        setBusy(true);
        const results = await Promise.allSettled(targets.map(t => fn(t.id)));
        const ok = results.filter(r => r.status === 'fulfilled').length;
        const failed = results.length - ok;
        if (failed === 0) toast.success(`${ok} item${ok === 1 ? '' : 's'} ${verb}.`);
        else if (ok > 0) toast.warning(`${ok} ${verb}, ${failed} failed.`);
        else toast.error(`Could not change ${failed} item${failed === 1 ? '' : 's'}.`);
        setSelected(new Set());
        setBusy(false);
        onRefresh?.();
    };

    const bulkDelete = async () => {
        setBusy(true);
        await onBulkDelete?.(Array.from(selected));
        setSelected(new Set());
        setBusy(false);
        setConfirmDelete(false);
    };

    const claimForAgent = useCallback(async (item) => {
        setPreparingId(item.id);
        try {
            const res = await api.prepareAgentTask(item.id);
            if (res.data?.success) {
                setAgentModalData(res.data);
                onRefresh?.();
            } else {
                toast.error(res.data?.message || 'Could not prepare the agent workspace.');
            }
        } catch (err) {
            toast.error(err.response?.data?.message || err.response?.data?.detail || err.message);
        } finally {
            setPreparingId(null);
        }
    }, [onRefresh, toast]);

    const emptyText = view === 'queue'
        ? { title: 'Nothing in the queue', description: 'Translate a title from the Library, or let Autopilot pick up new files.' }
        : { title: 'No history yet', description: 'Finished and failed translations are listed here.' };

    const visible = useMemo(
        () => shown.slice(startIndex, endIndex),
        [shown, startIndex, endIndex],
    );

    return (
        <Card padded={false}>
            <div className="flex flex-wrap items-center gap-2 border-b border-gray-100 px-4 py-3 dark:border-gray-750 sm:px-5">
                <input
                    type="checkbox"
                    checked={allSelected}
                    onChange={() => setSelected(allSelected ? new Set() : new Set(shown.map(i => i.id)))}
                    className="h-4 w-4 rounded border-gray-300 text-indigo-600 focus:ring-indigo-500 dark:border-gray-600"
                    aria-label="Select all shown"
                />
                {view === 'queue' && (
                    <div className="flex flex-wrap gap-1.5" role="group" aria-label="Filter the queue">
                        {[['all', 'All'], ['running', 'Translating'], ['waiting', 'Waiting'], ['postponed', 'Postponed']].map(([id, label]) => (
                            <button
                                key={id}
                                type="button"
                                onClick={() => setFilter(id)}
                                aria-pressed={filter === id}
                                className={`rounded-full px-2.5 py-1 text-xs font-medium transition-colors ${filter === id
                                    ? 'bg-indigo-600 text-white'
                                    : 'bg-gray-100 text-gray-600 hover:bg-gray-200 dark:bg-gray-800 dark:text-gray-300 dark:hover:bg-gray-750'}`}
                            >
                                {label} <span className="tabular-nums opacity-80">{counts[id]}</span>
                            </button>
                        ))}
                    </div>
                )}
                <select
                    value={workType}
                    onChange={e => setWorkType(e.target.value)}
                    aria-label="Filter by kind of work"
                    className="ml-auto h-8 rounded-lg border border-gray-250 bg-white px-2 text-xs text-gray-700 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-200"
                >
                    <option value="all">All kinds of work</option>
                    {WORK_TYPE_OPTIONS.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
                </select>
            </div>

            <div
                ref={scrollContainerRef}
                onScroll={handleScroll}
                className="max-h-[70vh] overflow-y-auto"
            >
                <div ref={listContainerRef}>
                    {shown.length === 0 ? (
                        <EmptyState icon={Clock} title={emptyText.title} description={emptyText.description} />
                    ) : (
                        <>
                            {topSpacerHeight > 0 && (
                                <div aria-hidden="true" data-virtual-spacer="top" style={{ height: topSpacerHeight }} />
                            )}
                            <ul className="divide-y divide-gray-100 dark:divide-gray-750">
                                {visible.map(item => (
                                    <QueueItemRow
                                        key={item.id}
                                        item={item}
                                        view={view}
                                        liveJob={live[item.id]}
                                        selected={selected.has(item.id)}
                                        preparing={preparingId === item.id}
                                        onToggle={toggle}
                                        onViewLogs={onViewLogs}
                                        onAction={onAction}
                                        onDelete={onDelete}
                                        onClaimForAgent={claimForAgent}
                                        registerRow={registerRow}
                                    />
                                ))}
                            </ul>
                            {bottomSpacerHeight > 0 && (
                                <div aria-hidden="true" data-virtual-spacer="bottom" style={{ height: bottomSpacerHeight }} />
                            )}
                        </>
                    )}
                </div>
            </div>

            {selected.size > 0 && (
                <div className="fixed inset-x-3 bottom-4 z-40 mx-auto flex max-w-2xl flex-wrap items-center justify-center gap-2 rounded-xl border border-gray-200 bg-white p-3 shadow-lg dark:border-gray-700 dark:bg-gray-850">
                    <span className="mr-1 text-sm font-medium text-gray-800 dark:text-gray-100">{selected.size} selected</span>
                    {view === 'queue' ? (
                        <>
                            <Button size="sm" variant="primary" icon={Play} disabled={busy} onClick={() => runBulk('moved to the front', ['pending', 'queued', 'postponed', 'paused_daily_limit', 'failed'], (id) => api.continueQueueItem(id, true))}>Run now</Button>
                            <Button size="sm" icon={Pause} disabled={busy} onClick={() => runBulk('postponed', ['pending', 'queued'], api.postponeQueueItem)}>Postpone</Button>
                            <Button size="sm" variant="danger" icon={X} disabled={busy} onClick={() => runBulk('cancelled', ['running', 'pending', 'queued', 'postponed', 'paused_daily_limit'], api.stopQueueItem)}>Cancel</Button>
                        </>
                    ) : (
                        <Button size="sm" variant="primary" icon={RotateCcw} disabled={busy} onClick={() => runBulk('queued again', null, api.retryQueueItem)}>Retry</Button>
                    )}
                    <Button size="sm" variant="danger" icon={Trash2} disabled={busy} onClick={() => setConfirmDelete(true)}>Remove</Button>
                    <Button size="sm" variant="ghost" onClick={() => setSelected(new Set())}>Clear</Button>
                </div>
            )}

            <ConfirmDialog
                open={confirmDelete}
                title="Remove from the list?"
                message={`${selected.size} item${selected.size === 1 ? '' : 's'} will be removed from the queue records. Subtitles already written are not touched.`}
                confirmLabel="Remove"
                danger
                busy={busy}
                onConfirm={bulkDelete}
                onCancel={() => setConfirmDelete(false)}
            />

            <AgentTaskModal agentModalData={agentModalData} onClose={() => setAgentModalData(null)} />
        </Card>
    );
}

export default memo(QueueItemList);
