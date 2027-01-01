import { memo, useState, useEffect, useCallback, useRef, useId } from 'react';
import { X, Play, RotateCcw, SkipForward } from 'lucide-react';
import { api } from '../../api';
import { useWsConnected } from '../../context/JobContext';
import { usePoll } from '../../hooks/usePoll';
import { Button, DialogShell, IconButton, Spinner } from '../ui';
import {
    ACTIVE_STATES, AUTOPILOT_EVENTS, SOURCE_KIND_LABEL, WS_ACTIVE_INTERVAL_MS, asList, canCheckNow, canRetry, canSkip,
    errorText, fmtDateTime, isMissingEndpoint, itemTitle, reasonText,
} from './autopilotMeta';
import StateChip from './StateChip';
import WaitingCountdown from './WaitingCountdown';

const ACTIVE_INTERVAL_MS = 5000;

const Row = ({ label, children }) => (
    <div className="grid grid-cols-[110px_1fr] gap-2 py-1.5 border-b border-gray-100 dark:border-gray-800 last:border-0 text-xs">
        <dt className="text-muted font-semibold">{label}</dt>
        <dd className="text-gray-800 dark:text-gray-200 break-words min-w-0">{children}</dd>
    </div>
);

const ItemDrawer = memo(({ itemId, toast, onClose, onChanged }) => {
    const wsConnected = useWsConnected();
    const [item, setItem] = useState(null);
    const [error, setError] = useState('');
    const [notFound, setNotFound] = useState(false);
    const [busy, setBusy] = useState(false);
    const etagRef = useRef(null);
    const prevItemIdRef = useRef(itemId);
    const hasErrorRef = useRef(false);
    const titleId = useId();

    const isActive = Boolean(item && ACTIVE_STATES.includes(item.state));
    const pollIntervalMs = isActive ? (wsConnected ? WS_ACTIVE_INTERVAL_MS : ACTIVE_INTERVAL_MS) : null;

    const load = useCallback(async ({ signal } = {}) => {
        try {
            const res = await api.getAutopilotItem(itemId, signal, etagRef.current);
            if (signal?.aborted) return;
            if (res?.headers?.etag) etagRef.current = res.headers.etag;
            if (res?.status === 304) {
                if (hasErrorRef.current) {
                    hasErrorRef.current = false;
                    setError('');
                }
                return;
            }
            setItem(res?.data ?? null);
            if (hasErrorRef.current) {
                hasErrorRef.current = false;
                setError('');
            }
        } catch (e) {
            if (signal?.aborted || e?.code === 'ERR_CANCELED' || e?.name === 'CanceledError' || e?.name === 'AbortError') {
                return;
            }
            if (isMissingEndpoint(e)) {
                setNotFound(true);
                hasErrorRef.current = true;
                setError('This item no longer exists.');
                return;
            }
            hasErrorRef.current = true;
            setError(errorText(e));
            throw e;
        }
    }, [itemId]);

    // An event without an item_id is about several items, this one maybe among them.
    const isAboutThisItem = useCallback((detail) => {
        const changedId = detail?.data?.item_id ?? detail?.item_id;
        return changedId == null || String(changedId) === String(itemId);
    }, [itemId]);

    const { refresh } = usePoll(load, {
        intervalMs: pollIntervalMs,
        enabled: Boolean(itemId) && !notFound,
        refreshOn: AUTOPILOT_EVENTS,
        eventFilter: isAboutThisItem,
    });

    useEffect(() => {
        if (prevItemIdRef.current === itemId) return;
        prevItemIdRef.current = itemId;
        etagRef.current = null;
        setItem(null);
        setError('');
        setNotFound(false);
        refresh();
    }, [itemId, refresh]);

    const act = async (fn, okMsg) => {
        setBusy(true);
        try {
            const res = await fn(itemId);
            etagRef.current = null;
            if (res?.data && res.data.id) setItem(res.data);
            else await refresh();
            toast.success(okMsg);
            onChanged();
        } catch (e) {
            toast.error(errorText(e));
        } finally {
            setBusy(false);
        }
    };

    const events = asList(item?.events).slice().reverse();
    const outputs = asList(item?.outputs);

    return (
        <DialogShell
            open={Boolean(itemId)}
            onClose={onClose}
            variant="drawer-right"
            aria-labelledby={titleId}
        >
            <div className="min-h-0 flex-1 overflow-y-auto p-5 space-y-4">
                <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0">
                        <h3 id={titleId} className="text-base font-bold text-gray-900 dark:text-white break-words">{item ? itemTitle(item) : 'Loading...'}</h3>
                        {item && <div className="mt-1"><StateChip state={item.state} /></div>}
                    </div>
                    <IconButton icon={X} label="Close" onClick={onClose} data-autofocus="" />
                </div>

                {error && <div role="alert" className="text-sm text-rose-600 dark:text-rose-400">{error}</div>}
                {!item && !error && <Spinner />}

                {item && (
                    <>
                        <div className="flex flex-wrap gap-2">
                            {canCheckNow(item.state) && (
                                <Button size="sm" icon={Play} disabled={busy} onClick={() => act(api.autopilotItemNow, 'Checking now.')}>Check now</Button>
                            )}
                            {canRetry(item.state) && (
                                <Button size="sm" icon={RotateCcw} disabled={busy} onClick={() => act(api.retryAutopilotItem, 'Queued for another try.')}>Retry</Button>
                            )}
                            {canSkip(item.state) && (
                                <Button size="sm" variant="ghost" icon={SkipForward} disabled={busy} onClick={() => act(api.skipAutopilotItem, 'Skipped.')}>Skip</Button>
                            )}
                        </div>

                        <dl>
                            <Row label="Kind">{item.kind === 'movie' ? 'Movie' : 'Episode'} from {item.source === 'radarr' ? 'Radarr' : 'Sonarr'}</Row>
                            <Row label="Project">{item.project_name || '-'}{item.episode_name ? ` / ${item.episode_name}` : ''}</Row>
                            <Row label="Video file"><span className="font-mono text-[11px]">{item.media_path}</span></Row>
                            {item.reason && <Row label="Reason">{reasonText(item.reason)}</Row>}
                            {item.detail && <Row label="Detail">{item.detail}</Row>}
                            <Row label="Source">{SOURCE_KIND_LABEL[item.source_kind] || item.source_kind || '-'}</Row>
                            <Row label="Outputs">
                                {outputs.length === 0 ? '-' : outputs.map((o, i) => (
                                    <div key={i} className="font-mono text-[11px] break-all">{typeof o === 'string' ? o : o?.path}</div>
                                ))}
                            </Row>
                            <Row label="Detected">{fmtDateTime(item.detected_at) || '-'}</Row>
                            <Row label="Due">
                                {fmtDateTime(item.due_at) || '-'}
                                {item.state === 'waiting' && <WaitingCountdown dueAt={item.due_at} variant="drawer" />}
                            </Row>
                            <Row label="Updated">{fmtDateTime(item.updated_at) || '-'}</Row>
                            <Row label="Attempts">{item.attempts ?? 0}{item.next_attempt_at ? `, next try ${fmtDateTime(item.next_attempt_at)}` : ''}</Row>
                            <Row label="Id"><span className="font-mono text-[11px]">{item.id}</span></Row>
                        </dl>

                        <div>
                            <h4 className="text-xs font-semibold text-muted uppercase tracking-wider mb-2">Timeline</h4>
                            {events.length === 0 ? (
                                <p className="text-xs text-muted">No events yet.</p>
                            ) : (
                                <ol className="relative border-l border-gray-200 dark:border-gray-700 ml-1.5 space-y-3">
                                    {events.map((ev, i) => (
                                        <li key={i} className="pl-4 relative">
                                            <span className="absolute -left-[5px] top-1 w-2.5 h-2.5 rounded-full bg-indigo-500" />
                                            <div className="flex items-center gap-2 flex-wrap">
                                                <span className="text-[10px] text-muted tabular-nums">{fmtDateTime(ev.t)}</span>
                                                {ev.state && <StateChip state={ev.state} />}
                                            </div>
                                            <div className="text-xs text-gray-700 dark:text-gray-300 mt-0.5 break-words">{ev.message}</div>
                                        </li>
                                    ))}
                                </ol>
                            )}
                        </div>
                    </>
                )}
            </div>
        </DialogShell>
    );
});

ItemDrawer.displayName = 'ItemDrawer';

export default ItemDrawer;
