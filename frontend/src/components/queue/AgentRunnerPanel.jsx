import { memo, useState, useEffect, useMemo, useRef, useCallback } from 'react';
import { Link } from 'react-router-dom';
import { Activity, AlertTriangle, Clock, Gauge, Loader2, Pause, Play, RefreshCw, ScrollText, Settings } from 'lucide-react';
import { api } from '../../api';
import { Button, Card, Notice, OverflowMenu, ProgressBar, Stat, StatusChip } from '../ui';
import useRunnerStatus, { describeRunner, ENGINE_LABEL } from '../activity/useRunnerStatus';
import { fmtMinutes, fmtRate, fmtTime } from '../activity/runnerFormat';
import { workLabel } from '../../utils/formatters';
import { useIncrementalLogItems } from '../common/useIncrementalLogItems';
import VirtualizedLogList from '../common/VirtualizedLogList';

const LOG_STYLE = {
    ok: 'text-emerald-400',
    warn: 'text-amber-400',
    error: 'text-rose-400',
    info: 'text-gray-300',
};

const errorText = (err) => err.response?.data?.detail || err.response?.data?.message || err.message;

const SECOND_ROLE = {
    standby: 'Second engine: takes episodes while the first cannot translate.',
    both: 'Second engine: shares the queue with the first.',
};

// State, controls and log of whatever translates: the agent CLI runner (lanes, quota pauses, speed) and/or the
// Gemini worker, the first engine on top and the second below it while it may take episodes
// (services/engine_policy.py). Their settings live in Settings > Translation.
const AgentRunnerPanel = memo(function AgentRunnerPanel(props) {
    const [showLog, setShowLog] = useState(false);
    const runner = useRunnerStatus({ intervalMs: 3000, withLog: true, showLog });
    const toggleLog = useCallback(() => setShowLog(v => !v), []);
    const { engine, engines } = runner;
    const second = engines?.second_engine;
    const shown = (e) => e === engine || ((second === 'standby' || second === 'both') && engines?.engines?.[e]?.role === 'second');
    const order = engine === 'model' ? ['model', 'agent'] : ['agent', 'model'];
    return (
        <div className="space-y-4">
            {order.filter(shown).map(e => (e === 'model'
                ? <GeminiSection key="model" {...props} runner={runner} role={e === engine ? null : SECOND_ROLE[second]} />
                : <RunnerSection key="agent" {...props} runner={runner} showLog={showLog} onToggleLog={toggleLog} role={e === engine ? null : SECOND_ROLE[second]} />))}
        </div>
    );
});

export default AgentRunnerPanel;

// The last error, until something went right after it (a submit, a start): a runner that recovered
// does not keep a red banner from hours ago.
function findLastError(log) {
    for (let i = log.length - 1; i >= 0; i -= 1) {
        if (log[i].level === 'error') return log[i];
        if (log[i].level === 'ok') return null;
    }
    return null;
}

const buildLogItem = (e) => ({ ...e, className: LOG_STYLE[e.level] || LOG_STYLE.info });
const isSameEntry = (a, b) => a === b
    || (a.seq === b.seq && a.level === b.level && a.t === b.t && a.text === b.text);

const renderLogEntry = (e) => <><span className="text-gray-400">{e.t}</span> {e.text}</>;

const NEAR_END_PX = 80;
const isNearEnd = (box) => box.scrollHeight - box.scrollTop - box.clientHeight < NEAR_END_PX;

// The runner's log (up to 400 lines). It follows new lines while scrolled to the end.
function RunnerLog({ log }) {
    const box = useRef(null);
    const following = useRef(false);
    const items = useIncrementalLogItems(log, buildLogItem, isSameEntry);

    useEffect(() => {
        const el = box.current;
        if (el && (following.current || isNearEnd(el))) el.scrollTop = el.scrollHeight;
    }, [items]);

    return (
        <VirtualizedLogList
            ref={box}
            role="log"
            items={items}
            renderItem={renderLogEntry}
            onScroll={(e) => { following.current = isNearEnd(e.currentTarget); }}
            fallbackHeight={240}
            rowClassName="pb-0.5 !whitespace-normal"
            className="max-h-60 select-text overflow-y-auto rounded-lg bg-gray-950 p-3 font-mono text-xs leading-relaxed"
        />
    );
}

function GeminiSection({ runner, queuePaused, onTogglePause, role }) {
    const { queue, engines } = runner;
    const summary = queue?.summary || {};
    const paused = !!(queue?.paused ?? queuePaused);
    const settingsLink = (
        <Link to="/settings?section=translation" className="inline-flex items-center gap-1 text-xs font-medium text-indigo-600 hover:underline dark:text-indigo-400">
            <Settings size={13} /> Translation settings
        </Link>
    );
    if (role) {
        // The second engine: whether it takes episodes right now, in one line (the queue's counts are below).
        const state = engines?.engines?.model || {};
        const now = state.available === false
            ? { tone: 'warning', label: 'Cannot translate', text: 'No Gemini API key, or its daily limit is used up.' }
            : state.takes_queue
                ? { tone: 'success', label: 'Taking episodes', text: 'It translates episodes from the queue now.' }
                : { tone: 'neutral', label: 'Standing by', text: 'It steps in when the agent CLI cannot translate.' };
        return (
            <Card title="Gemini API" subtitle={role} actions={<><StatusChip tone={now.tone}>{now.label}</StatusChip>{settingsLink}</>}>
                <p className="text-sm text-gray-600 dark:text-gray-300">{now.text}</p>
            </Card>
        );
    }
    const state = describeRunner(null, 'model', queue);
    return (
        <Card
            title="Gemini API"
            subtitle="Translating with your Gemini API key."
            actions={(
                <>
                    <StatusChip tone={state.tone}>{state.label}</StatusChip>
                    <Button size="sm" icon={paused ? Play : Pause} onClick={() => onTogglePause(paused)}>{paused ? 'Resume translations' : 'Pause translations'}</Button>
                    {settingsLink}
                </>
            )}
        >
            <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
                <Stat label="Running" value={summary.running || 0} tone={summary.running ? 'accent' : 'neutral'} />
                <Stat label="Waiting" value={summary.pending || 0} />
                <Stat label="Done today" value={summary.completed_today || 0} tone="success" />
                <Stat label="Failed" value={summary.failed || 0} tone={summary.failed ? 'danger' : 'neutral'} />
            </div>
        </Card>
    );
}

function RunnerSection({ runner, queuePaused, toast, role, showLog: controlledShowLog, onToggleLog }) {
    const { info, log, refresh } = runner;
    const [busy, setBusy] = useState(false);
    const [internalShowLog, setInternalShowLog] = useState(false);
    const showLog = controlledShowLog ?? internalShowLog;
    const toggleLog = onToggleLog ?? (() => setInternalShowLog(v => !v));
    const lastError = useMemo(() => findLastError(log), [log]);

    const act = async (fn, okMsg) => {
        setBusy(true);
        try {
            await fn();
            if (okMsg) toast.success(okMsg);
            await refresh();
        } catch (err) {
            toast.error(`Runner: ${errorText(err)}`);
        } finally {
            setBusy(false);
        }
    };

    const settingsLink = (
        <Link to="/settings?section=translation" className="inline-flex items-center gap-1 text-xs font-medium text-indigo-600 hover:underline dark:text-indigo-400">
            <Settings size={13} /> Runner settings
        </Link>
    );

    if (!info) {
        return <Card title="Agent CLI runner"><div role="status" className="flex items-center gap-2 text-sm text-muted"><Loader2 size={16} className="motion-safe:animate-spin" aria-hidden="true" /> Loading...</div></Card>;
    }

    // ---- agent engine: the runner
    const running = !!info.running;
    const status = info.status || 'stopped';
    const paused = info.paused ?? queuePaused ?? false;
    const state = describeRunner(info, 'agent', null);
    const config = info.config || {};
    const cli = ENGINE_LABEL[config.engine] || 'agent CLI';
    const lanes = (info.lanes || []).filter(l => l.task);
    const pauses = Object.entries(info.pauses || {});
    const session = info.session || {};
    const pending = Number.isFinite(Number(info.pending)) ? Number(info.pending) : null;
    const throughput = info.throughput || null;
    const rate = fmtRate(throughput?.lines_per_min);
    // Nothing waiting and nothing in hand: there is no time left to tell ("< 1 min" read as work about to finish).
    const eta = (info.pending || 0) > 0 || (info.lanes || []).some(l => l.task) ? fmtMinutes(info.eta_minutes) : null;
    const engineMissing = info.engines && !info.engines[config.engine];
    const startRunner = () => act(() => api.startAgentRunner({ ...config, watch: true }), 'Runner started.');

    // No question first: stopping loses nothing, so the message says how to carry on.
    const stopNow = () => act(async () => {
        await api.stopAgentRunner(true);
        toast.success(`Runner stopped. Press ${paused ? 'Resume translations' : 'Start runner'} to carry on; half-done episodes continue where they were.`, 8000);
    });

    const checkQuota = async () => {
        setBusy(true);
        await refresh(true);
        setBusy(false);
    };

    const primary = paused
        ? <Button size="sm" variant="primary" icon={Play} loading={busy} onClick={() => act(async () => { await api.resumeQueue(); if (!running) await api.startAgentRunner({ ...config, watch: true }); }, 'Translations resumed.')}>Resume translations</Button>
        : !running || status === 'stopping'
            ? <Button size="sm" variant="primary" icon={Play} loading={busy} disabled={engineMissing} onClick={startRunner}
                title={engineMissing ? `${cli} is not installed on this computer` : 'Start translating the queue'}>{status === 'stopping' ? 'Keep going' : 'Start runner'}</Button>
            : <Button size="sm" icon={Pause} loading={busy} onClick={() => act(() => api.pauseQueue(), 'Translations paused. Episodes in hand are finished first.')}>Pause translations</Button>;

    return (
        <Card
            title="Agent CLI runner"
            subtitle={[role, info.message || `${cli}${config.model ? ` · ${config.model}` : ' · default model'}`].filter(Boolean).join(' ')}
            actions={(
                <>
                    <StatusChip tone={state.tone}>{state.label}</StatusChip>
                    {pauses.length > 0 && (
                        <Button size="sm" icon={RefreshCw} loading={busy} onClick={() => act(() => api.resumeAgentRunnerNow(), 'Pauses cleared.')}
                            title="Clear quota pauses (for example after adding credits) and try again now">Resume now</Button>
                    )}
                    {primary}
                    <OverflowMenu
                        items={[
                            { label: 'Stop after the current episodes', icon: Pause, hidden: !running, onClick: () => act(() => api.stopAgentRunner(false), 'The runner stops after the episodes in hand.') },
                            { label: 'Stop now', icon: AlertTriangle, danger: true, hidden: !running, onClick: stopNow },
                            { label: 'Check agy quota', icon: Gauge, hidden: config.engine !== 'antigravity', onClick: checkQuota },
                        ]}
                        label="More runner actions"
                    />
                </>
            )}
        >
            <div className="space-y-4">
                <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
                    <Stat label="Waiting" value={pending ?? '-'} hint="episodes for the runner" />
                    <Stat label="Speed" value={rate ? `${rate}/min` : '-'} hint="lines translated" />
                    <Stat label="Time left" value={eta || '-'} hint="at the current speed" />
                    <Stat label="This session" value={session.episodes || 0} hint={`${session.lines || 0} lines · ${session.calls || 0} requests`} />
                </div>

                {paused && (
                    <Notice tone="warning" icon={Pause} live="polite">
                        Translations are paused. Lanes finish the episode in hand and take no new one until you resume.
                    </Notice>
                )}
                {pauses.map(([model, until]) => (
                    <Notice key={model} tone="warning" icon={Clock} live="polite">
                        <strong>{model}</strong> is out of quota until {fmtTime(until)}. The runner carries on by itself, or press Resume now after adding credits.
                    </Notice>
                ))}
                {(status === 'error' || lastError) && (
                    <Notice tone="danger" icon={AlertTriangle}>
                        Last error: {status === 'error' && info.message ? info.message : lastError?.text}
                    </Notice>
                )}
                {engineMissing && (
                    <Notice tone="warning" icon={AlertTriangle} live="polite">
                        {cli} was not found on this computer, so the runner cannot start and nothing is translated.
                        Install it and sign in as the account Omnisub runs as, or{' '}
                        <Link to="/settings?section=translation" className="font-medium underline">translate with the Gemini API instead</Link>.
                    </Notice>
                )}

                {lanes.length > 0 && (
                    <ul className="space-y-3">
                        {lanes.map(l => {
                            const total = Number(l.units_total) || 0;
                            const done = Math.min(Number(l.units_done) || 0, total);
                            return (
                                <li key={l.lane}>
                                    <div className="flex items-center gap-2 text-sm text-gray-800 dark:text-gray-100">
                                        <Loader2 size={14} className="shrink-0 motion-safe:animate-spin text-indigo-500" />
                                        <span className="truncate font-medium">{workLabel(l.project, l.episode)}</span>
                                        <span className="ml-auto shrink-0 text-xs text-gray-500 dark:text-gray-400">{l.state}{l.progress ? ` (${l.progress})` : ''}</span>
                                    </div>
                                    {total > 0 && (
                                        <div className="mt-1.5 flex items-center gap-2" title={`${done} of ${total} lines`}>
                                            <ProgressBar value={done} max={total} label={`${workLabel(l.project, l.episode)} translation progress`} />
                                            <span className="w-10 shrink-0 text-right text-xs tabular-nums text-muted">{Math.round((done / total) * 100)}%</span>
                                        </div>
                                    )}
                                </li>
                            );
                        })}
                    </ul>
                )}
                {lanes.length === 0 && running && !paused && pauses.length === 0 && status !== 'idle' && (
                    <p className="flex items-center gap-2 text-sm text-gray-500 dark:text-gray-400"><Activity size={15} aria-hidden="true" /> No episode in progress right now.</p>
                )}

                {info.quota && info.quota.length > 0 && (
                    <div className="space-y-1 text-xs text-gray-600 dark:text-gray-300">
                        {info.quota.map(g => (
                            <div key={g.name}>
                                <strong>{g.name}</strong>:{' '}
                                {(g.buckets || []).map((b, i) => (
                                    <span key={i} className={b.remaining != null && b.remaining <= 0.05 ? 'font-semibold text-rose-500' : ''}>
                                        {i > 0 ? ' · ' : ''}{b.window ? `${b.window} ` : ''}{b.remaining != null ? `${Math.round(b.remaining * 100)}% left` : '?'}
                                        {b.reset ? ` (resets ${fmtTime(b.reset)})` : ''}
                                    </span>
                                ))}
                            </div>
                        ))}
                    </div>
                )}

                <div className="flex flex-wrap items-center justify-between gap-2">
                    <Button size="sm" variant="ghost" icon={ScrollText} onClick={toggleLog}>{showLog ? 'Hide log' : `Show log${log.length ? ` (${log.length})` : ''}`}</Button>
                    {settingsLink}
                </div>
                {showLog && (
                    log.length === 0
                        ? <p className="text-sm text-gray-500 dark:text-gray-400">The runner has not written anything yet.</p>
                        : <RunnerLog log={log} />
                )}
            </div>
        </Card>
    );
}
