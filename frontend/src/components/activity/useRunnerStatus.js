import { useState, useRef, useCallback, useEffect } from 'react';
import { api } from '../../api';
import { useJobs } from '../../context/JobContext';
import { usePoll } from '../../hooks/usePoll';

// Live state of whatever translates: the agent runner or, when `translation_engine` is "model", the Gemini worker
// (and `engines`: whether the second engine takes episodes too, services/engine_policy.py). Without `withLog` it is a view of the `/api/activity` snapshot JobContext already
// polls and makes no request of its own. With `withLog` (the Activity page) it fetches
// `GET /api/agent/runner?since=` when the runner section is shown, refreshes on runner events,
// and polls periodically only while the runner is active or the log drawer is open.

export const ENGINE_LABEL = { antigravity: 'agy', claude: 'Claude Code', gemini: 'Gemini CLI' };

const LOG_EVENTS = ['agent_runner', 'agent_runner_log', 'agent_runner_submitted'];

// Matches AgentRunnerPanel's visibility rule for RunnerSection.
export function isRunnerSectionShown(engine, engines) {
    const second = engines?.second_engine;
    return engine === 'agent' || ((second === 'standby' || second === 'both') && engines?.engines?.agent?.role === 'second');
}

// One short description of who translates for the top-bar pill and the Activity panel: the first engine, plus the
// second when it takes episodes from the queue right now (`engines`: the snapshot's engine_policy state).
// -> { label, tone: neutral | success | warning | danger | info | accent }
export function describeRunner(info, engine, queue, engines) {
    const base = describeFirst(info, engine, queue);
    const other = engine === 'model' ? 'agent' : 'model';
    const state = engines?.engines?.[other];
    if (state && state.role === 'second' && state.takes_queue && state.available) {
        const name = other === 'model' ? 'Gemini' : (ENGINE_LABEL[info?.config?.engine] || 'agy');
        return { ...base, label: `${base.label} + ${name}` };
    }
    return base;
}

function describeFirst(info, engine, queue) {
    if (engine === 'model') {
        const summary = queue?.summary || {};
        if (queue?.held) return { label: 'Gemini · update waiting', tone: 'warning' };
        if (queue?.paused) return { label: 'Gemini · paused', tone: 'warning' };
        if ((summary.running || 0) > 0) return { label: `Gemini · translating ${summary.running}`, tone: 'success' };
        if ((summary.pending || 0) > 0) return { label: `Gemini · ${summary.pending} queued`, tone: 'info' };
        return { label: 'Gemini · idle', tone: 'neutral' };
    }
    if (!info) return { label: 'runner', tone: 'neutral' };
    const name = ENGINE_LABEL[info.config?.engine] || 'agy';
    const status = info.status || 'stopped';
    const active = (info.lanes || []).filter(l => l.task).length;
    if (info.paused) return { label: 'paused', tone: 'warning' };
    if (status === 'error') return { label: `${name} · error`, tone: 'danger' };
    if (!info.running || status === 'stopped' || status === 'done') return { label: 'stopped', tone: 'neutral' };
    if (status === 'waiting') return { label: `${name} · waiting`, tone: 'warning' };
    if (status === 'stopping') return { label: `${name} · stopping`, tone: 'warning' };
    if (active > 0) return { label: `${name} · translating ${active}`, tone: 'success' };
    if (status === 'running') return { label: `${name} · working`, tone: 'success' };
    return { label: `${name} · idle`, tone: 'info' };
}

export default function useRunnerStatus({ intervalMs = 3000, withLog = false, showLog = false } = {}) {
    const { snapshot, refresh: refreshSnapshot } = useJobs();
    const [own, setOwn] = useState(null);     // the runner as GET /api/agent/runner last reported it (withLog)
    const [log, setLog] = useState([]);
    const seq = useRef(0);
    const quotaRef = useRef(false);
    const etagRef = useRef(null);

    const engine = snapshot?.translation_engine === 'model' ? 'model' : 'agent';
    const engines = snapshot?.engines || null;
    const runnerShown = !!snapshot && isRunnerSectionShown(engine, engines);
    const info = withLog ? (own || snapshot?.runner || null) : (snapshot?.runner || null);
    const runnerActive = !!(info?.running || snapshot?.runner?.running);
    const pollEnabled = withLog && runnerShown;
    const pollIntervalMs = (runnerActive || showLog) ? intervalMs : null;

    const fetchLog = useCallback(async ({ signal } = {}) => {
        const quota = quotaRef.current;
        quotaRef.current = false;
        if (quota) etagRef.current = null;
        const res = await api.getAgentRunner(seq.current, quota, signal, quota ? null : etagRef.current);
        if (res.status === 304) return;
        if (res.headers?.etag) etagRef.current = res.headers.etag;
        const data = res.data || {};
        setOwn(data);
        const since = seq.current;
        if ((data.log_seq || 0) < since) { // the server restarted: reload the whole log next time
            seq.current = 0;
            etagRef.current = null;
            setLog([]);
        } else {
            const fresh = (data.log || []).filter(e => e.seq > since);
            seq.current = Math.max(since, data.log_seq || 0);
            if (fresh.length) setLog(prev => [...prev, ...fresh].slice(-400));
        }
    }, []);

    const { refresh: refreshLog } = usePoll(fetchLog, {
        intervalMs: pollIntervalMs,
        enabled: pollEnabled,
        refreshOn: LOG_EVENTS,
    });

    const prevShowLog = useRef(showLog);
    useEffect(() => {
        const wasOpen = prevShowLog.current;
        prevShowLog.current = showLog;
        if (!wasOpen && showLog && pollEnabled) {
            refreshLog();
        }
    }, [showLog, pollEnabled, refreshLog]);

    // refresh(quota): with the log view, asks the runner (and agy's quota when `quota`); otherwise
    // refreshes the shared snapshot.
    const refresh = useCallback(async (quota = false) => {
        if (pollEnabled) {
            if (quota) quotaRef.current = true;
            await refreshLog();
        }
        await refreshSnapshot();
    }, [pollEnabled, refreshLog, refreshSnapshot]);

    // `held`: an update waits for the work in hand and no new work starts (its reason, else null).
    const queue = snapshot ? { summary: snapshot.summary || {}, paused: !!snapshot.worker?.paused, held: snapshot.worker?.held || null } : null;
    const loading = !snapshot && !(withLog && own);

    return { info, engine, engines, queue, log, loading, refresh };
}
