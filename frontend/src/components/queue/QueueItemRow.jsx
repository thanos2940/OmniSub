import { memo, useCallback } from 'react';
import { Link } from 'react-router-dom';
import {
    AlertTriangle, ArrowUp, Bot, Check, CheckCircle2, Clock, CornerUpLeft, FileText, Folder, ListTodo, Loader2, Pause,
    Play, RotateCcw, Terminal, Trash2, X, XCircle,
} from 'lucide-react';
import { api } from '../../api';
import { episodePart, formatEta, workLabel } from '../../utils/formatters';
import { IconButton, OverflowMenu, ProgressBar, StatusChip } from '../ui';

const STATUS = {
    pending: { tone: 'info', icon: Clock, label: 'Waiting' },
    queued: { tone: 'info', icon: ListTodo, label: 'Next up' },
    postponed: { tone: 'warning', icon: Pause, label: 'Postponed' },
    running: { tone: 'accent', icon: Loader2, label: 'Translating', spin: true },
    paused_daily_limit: { tone: 'warning', icon: Pause, label: 'Out of quota' },
    completed: { tone: 'success', icon: CheckCircle2, label: 'Done' },
    failed: { tone: 'danger', icon: AlertTriangle, label: 'Failed' },
    cancelled: { tone: 'neutral', icon: XCircle, label: 'Cancelled' },
};

const WORK_TYPES = {
    translation: { label: 'Translation', icon: null },
    retranslate: { label: 'Retranslation', icon: null },
    extraction: { label: 'Extraction', icon: FileText },
    export_retry: { label: 'Export retry', icon: Folder },
};

const PRIORITY_LABEL = (p) => {
    if (p === 10) return 'Run now';
    if (p < 0) return 'High';
    return { 0: 'Webhook', 1: 'Manual', 2: 'Sync', 3: 'Backlog', 5: 'Low' }[p] || 'Backlog';
};

const DATE_FMT = new Intl.DateTimeFormat(undefined);
const TIME_FMT = new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit' });

const formatWhen = (iso) => {
    if (!iso) return '';
    const d = new Date(iso);
    return `${DATE_FMT.format(d)} ${TIME_FMT.format(d)}`;
};

const countdown = (iso) => {
    if (!iso) return null;
    const diff = new Date(iso) - new Date();
    if (diff <= 0) return 'ready';
    return `in ${Math.ceil(diff / 60000)} min`;
};

// `live`: the row as the activity snapshot sees it (liveWork.liveQueueRows): what is being done with it right
// now, or that nothing is (an orphan).
function StatusCell({ item, live }) {
    const key = item.status === 'completed' && item.review_count > 0 ? 'review'
        : item.status === 'running' && live?.orphaned ? 'orphaned' : item.status;
    const s = key === 'review' ? { tone: 'warning', icon: AlertTriangle, label: 'Needs review' }
        : key === 'orphaned' ? { tone: 'warning', icon: AlertTriangle, label: 'Nothing is working on it' }
            : STATUS[key] || { tone: 'neutral', label: key };
    return (
        <div className="min-w-0 space-y-1.5">
            <div className="flex flex-wrap items-center gap-1.5">
                <StatusChip tone={s.tone} icon={s.icon} spinning={!!s.spin}>{s.label}</StatusChip>
                {item.engine === 'agent' && !['completed', 'cancelled'].includes(item.status) && (
                    <StatusChip tone="neutral" icon={Bot} title={item.agent?.task_id ? 'Claimed by the agent runner' : 'Waits for the agent runner'}>agent</StatusChip>
                )}
                {item.status === 'completed' && item.review_count > 0 && (
                    <Link
                        to={`/review?project=${encodeURIComponent(item.project_name)}&episode=${encodeURIComponent(item.episode_name)}`}
                        className="text-xs font-medium text-amber-700 hover:underline dark:text-amber-400"
                    >
                        {item.review_count} line{item.review_count > 1 ? 's' : ''} to review
                    </Link>
                )}
                {item.status === 'completed' && !item.review_count && item.auto_repaired_count > 0 && (
                    <span className="text-xs text-gray-500 dark:text-gray-400">{item.auto_repaired_count} line(s) repaired automatically</span>
                )}
            </div>
            {item.status === 'running' && !live?.orphaned && (
                <div className="w-full max-w-[16rem]">
                    <div className="flex items-center gap-2">
                        <ProgressBar value={Math.max(3, item.progress || 0)} label={`${item.project_name} ${item.episode_name} progress`} />
                        <span className="w-9 shrink-0 text-right text-xs tabular-nums text-gray-600 dark:text-gray-300">{Math.round(item.progress || 0)}%</span>
                    </div>
                    <div className="mt-1 flex flex-wrap gap-x-2 text-xs text-gray-500 dark:text-gray-400">
                        {item.agent
                            ? <span>{item.agent.units_done ?? 0}/{item.agent.units ?? '?'} lines</span>
                            : (
                                <>
                                    {item.scenes_total > 0 && <span>Scene {item.scenes_done || 0}/{item.scenes_total}</span>}
                                    {item.cues_total > 0 && <span>{item.cues_translated || 0}/{item.cues_total} lines</span>}
                                </>
                            )}
                        {item.eta_seconds != null && <span>about {formatEta(item.eta_seconds)} left</span>}
                    </div>
                    {live?.message && <p className="mt-0.5 truncate text-xs text-gray-500 dark:text-gray-400" title={live.message}>{live.message}</p>}
                </div>
            )}
        </div>
    );
}

// Memoized: ActivityPage re-renders on every background job tick and selection toggles re-render the list;
// each row only re-renders when its own item, live job, selection, or preparing state changes.
function QueueItemRow({
    item, view, liveJob, selected = false, preparing = false,
    onToggle, onViewLogs, onAction, onDelete, onClaimForAgent, registerRow,
}) {
    const type = WORK_TYPES[(item.work_type || item.kind || 'translation').toLowerCase()] || WORK_TYPES.translation;
    const TypeIcon = type.icon;
    const retry = ['pending', 'queued'].includes(item.status) && item.next_retry_at ? countdown(item.next_retry_at) : null;
    const waiting = ['pending', 'queued', 'paused_daily_limit'].includes(item.status);
    const rowRef = useCallback((el) => {
        registerRow?.(item.id, el);
    }, [registerRow, item.id]);

    return (
        <li ref={rowRef} className={`flex flex-wrap items-start gap-x-4 gap-y-2 px-4 py-3 sm:px-5 ${selected ? 'bg-indigo-50/60 dark:bg-indigo-950/20' : ''}`}>
            <input
                type="checkbox"
                checked={selected}
                onChange={() => onToggle(item.id)}
                className="mt-1 h-4 w-4 shrink-0 rounded border-gray-300 text-indigo-600 focus:ring-indigo-500 dark:border-gray-600"
                aria-label={`Select ${item.project_name} ${item.episode_name}`}
            />
            <div className="min-w-0 flex-1 basis-56">
                <div className="flex items-center gap-2">
                    <Link to={`/project/${encodeURIComponent(item.project_name)}`} className="truncate text-sm font-semibold text-gray-900 hover:text-indigo-600 dark:text-white dark:hover:text-indigo-400">
                        {item.project_name}
                    </Link>
                    {(TypeIcon || type.label !== 'Translation') && (
                        <StatusChip tone="neutral" icon={TypeIcon}>{type.label}</StatusChip>
                    )}
                </div>
                {episodePart(item.project_name, item.episode_name) && (
                    <div className="mt-0.5 truncate text-xs text-gray-500 dark:text-gray-400">{item.episode_name}</div>
                )}
                <div className="mt-1 flex flex-wrap gap-x-3 text-xs text-gray-500 dark:text-gray-400">
                    <span>{PRIORITY_LABEL(item.priority)}</span>
                    {item.attempts > 0 && <span>attempt {item.attempts}/5</span>}
                    {retry && <span className="text-amber-600 dark:text-amber-400">retries {retry}</span>}
                    {view === 'history' && (item.completed_at || item.started_at) && <span>{formatWhen(item.status === 'completed' ? item.completed_at : item.started_at)}</span>}
                </div>
                {item.last_error && (
                    <div className="mt-1 truncate text-xs text-rose-600 dark:text-rose-400" title={item.last_error}>{item.last_error.split('\n')[0]}</div>
                )}
            </div>
            <div className="min-w-0 basis-52"><StatusCell item={item} live={liveJob} /></div>
            <div className="flex shrink-0 items-center gap-0.5">
                {view === 'queue' && (waiting || item.status === 'postponed') && (
                    <IconButton icon={Play} label="Run now" className="text-emerald-600 dark:text-emerald-400" onClick={() => onAction((id) => api.continueQueueItem(id, true), item.id, 'Moved to the front.')} />
                )}
                {view === 'queue' && ['pending', 'queued'].includes(item.status) && (
                    <IconButton icon={Pause} label="Postpone" onClick={() => onAction(api.postponeQueueItem, item.id, 'Postponed.')} />
                )}
                {view === 'queue' && item.status === 'running' && liveJob?.orphaned && (
                    <IconButton icon={CornerUpLeft} label="Put back in the queue" onClick={() => onAction(api.releaseQueueItem, item.id, 'Put back in the queue.')} />
                )}
                {view === 'queue' && ['running', 'pending', 'queued', 'postponed', 'paused_daily_limit'].includes(item.status) && (
                    <IconButton icon={X} label="Cancel" className="text-rose-500 dark:text-rose-400" onClick={() => onAction(api.stopQueueItem, item.id, 'Cancelled.')} />
                )}
                {view === 'history' && ['failed', 'cancelled'].includes(item.status) && (
                    <IconButton icon={RotateCcw} label="Retry" onClick={() => onAction(api.retryQueueItem, item.id, 'Queued again.')} />
                )}
                <IconButton icon={Terminal} label="Logs" onClick={() => onViewLogs(item.id, workLabel(item.project_name, item.episode_name))} />
                <OverflowMenu
                    items={[
                        { label: 'Move to the top', icon: ArrowUp, hidden: view !== 'queue' || !waiting || !(item.priority > 0), onClick: () => onAction(api.prioritizeQueueItem, item.id, 'Moved up.') },
                        { label: 'Claim for an external agent', icon: Bot, hidden: item.status !== 'pending' || preparing, onClick: () => onClaimForAgent(item) },
                        { label: 'Put back in the queue', icon: Check, hidden: !(item.status === 'running' && item.agent?.task_id) || liveJob?.orphaned, onClick: () => onAction(api.releaseQueueItem, item.id, 'Put back in the queue.') },
                        { label: 'Remove from the list', icon: Trash2, danger: true, hidden: !onDelete, onClick: () => onDelete(item.id) },
                    ]}
                />
            </div>
        </li>
    );
}

export default memo(QueueItemRow);
