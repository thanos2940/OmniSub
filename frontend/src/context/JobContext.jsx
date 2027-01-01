import { createContext, useContext, useState, useEffect, useRef, useCallback, useMemo, useSyncExternalStore } from 'react';
import { api } from '../api';
import { usePoll } from '../hooks/usePoll';
import { createEtagCache } from '../utils/etagCache';
import { jsonEqual } from '../utils/jsonEqual';
import { isRunnerBusy, snapshotsSemanticallyEqual } from './activitySnapshot';

// Live work on the server, as one snapshot (docs/REVIEW_activity_runner_polling_2026-10-26.md, Step 2).
//
// `GET /api/activity` is polled every 5 s (15 s hidden) and refreshed at once on server events; it lists
// the in-memory jobs that are live and the queue rows that are running right now. Everything the panel
// shows derives from the last snapshot, so a card can never outlive the work it stands for:
//   - a snapshot job or queue row -> a card while it is listed, then a 10 s "just finished" grace;
//   - a job this browser started (`addJob`) -> "Starting..." until the snapshot lists it, and once it
//     is gone its final state is fetched once (`GET /api/jobs/{id}`) and kept for 10 minutes so pages
//     waiting for `status === 'completed'` still see it.
// localStorage keeps only the ids started here (`omnisub_started_jobs`), 10 minutes at most.

const JobContext = createContext(null);
const JobActionsContext = createContext(null);
const JobStoreContext = createContext(null);
const WsStatusContext = createContext(false);

export const useOptionalJobs = () => useContext(JobContext);

export const useJobs = () => {
    const context = useContext(JobContext);
    if (!context) {
        throw new Error('useJobs must be used within a JobProvider');
    }
    return context;
};

export const useJobActions = () => {
    const context = useContext(JobActionsContext);
    if (!context) {
        throw new Error('useJobActions must be used within a JobProvider');
    }
    return context;
};

export const useJobStore = () => useContext(JobStoreContext);

const useStoreSelector = (store, selector, fallback, isEqual) => {
    const selectorRef = useRef(selector);
    const isEqualRef = useRef(isEqual);
    const fallbackRef = useRef(fallback);
    selectorRef.current = selector;
    isEqualRef.current = isEqual;
    fallbackRef.current = fallback;

    const cacheRef = useRef({ initialized: false, value: undefined });

    const subscribe = useCallback((listener) => (store ? store.subscribe(listener) : () => {}), [store]);

    const getSnapshot = useCallback(() => {
        const next = store ? selectorRef.current(store.getSnapshot()) : fallbackRef.current;
        if (cacheRef.current.initialized && isEqualRef.current(cacheRef.current.value, next)) {
            return cacheRef.current.value;
        }
        cacheRef.current = { initialized: true, value: next };
        return next;
    }, [store]);

    return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
};

export const useJobSelector = (selector, isEqual = Object.is) => {
    const store = useContext(JobStoreContext);
    if (!store) {
        throw new Error('useJobSelector must be used within a JobProvider');
    }
    return useStoreSelector(store, selector, undefined, isEqual);
};

export const useOptionalJobSelector = (selector, fallback, isEqual = Object.is) => {
    const store = useContext(JobStoreContext);
    return useStoreSelector(store, selector, fallback, isEqual);
};

export const useWsConnected = () => useContext(WsStatusContext);

export const isLiveInSnapshot = (snapshot, project, episode) => {
    if (!snapshot || !project) return false;
    const p = String(project).toLowerCase();
    const e = episode == null ? null : String(episode).toLowerCase();
    const match = (jp, je) => String(jp || '').toLowerCase() === p && (e === null || String(je || '').toLowerCase() === e);
    return (snapshot.jobs || []).some(j => match(j.project, j.episode))
        || (snapshot.queue || []).some(q => match(q.project, q.episode));
};

export const STARTED_KEY = 'omnisub_started_jobs';
const STARTED_TTL_MS = 10 * 60 * 1000;   // ids started here live this long in localStorage
const FINAL_TTL_MS = 10 * 60 * 1000;     // a fetched final state stays this long in the panel
const STARTING_WINDOW_MS = 30 * 1000;    // "Starting..." card before we ask the server what happened
const GRACE_MS = 10 * 1000;              // a vanished snapshot entry stays this long with its last state
const HOUSEKEEPING_MS = 30 * 1000;
const WS_RECONNECT_BASE_MS = 3000;
const WS_RECONNECT_MAX_MS = 60000;
const EVENT_POLL_BASE_MS = 6000;
const EVENT_POLL_MAX_MS = 60000;
const FINAL_FETCH_ATTEMPTS = 3;          // a non-terminal answer is re-checked this many times
const TERMINAL_STATUSES = ['completed', 'failed', 'cancelled'];
const REFRESH_EVENTS = [
    'job_updated', 'queue_updated', 'agent_runner', 'agent_runner_submitted', 'agent_task_claimed',
    'agent_submission', 'task_completed', 'sync_completed',
];

const loadStarted = () => {
    try {
        const raw = localStorage.getItem(STARTED_KEY);
        if (!raw) return {};
        const parsed = JSON.parse(raw);
        const now = Date.now();
        const live = {};
        for (const [id, entry] of Object.entries(parsed || {})) {
            if (!entry || typeof entry !== 'object') continue;
            if (typeof entry.started_at !== 'number' || now - entry.started_at >= STARTED_TTL_MS) continue;
            live[id] = { ...entry, id };
        }
        return live;
    } catch {
        return {};
    }
};

const saveStarted = (started) => {
    try {
        localStorage.setItem(STARTED_KEY, JSON.stringify(started || {}));
    } catch {
        // storage full or blocked: the panel still works for this page load
    }
};

const pruneStarted = (started, now = Date.now()) => {
    let changed = false;
    const next = {};
    for (const [id, entry] of Object.entries(started || {})) {
        if (entry && now - entry.started_at < STARTED_TTL_MS) next[id] = entry;
        else changed = true;
    }
    return changed ? next : started;
};

const linkFor = (project, episode) => {
    if (project && episode) return `/project/${encodeURIComponent(project)}/episode/${encodeURIComponent(episode)}`;
    if (project) return `/project/${encodeURIComponent(project)}`;
    return null;
};

const describeJob = (job) => {
    const type = String(job.type || 'job').replace(/_/g, ' ');
    if (job.episode && job.project) return `${type}: ${job.project} ${job.episode}`;
    if (job.project) return `${type}: ${job.project}`;
    return type;
};

const EMPTY_LOGS = Object.freeze([]);

// A snapshot job in the shape every consumer of activeJobs has always read.
const jobCard = (job, startedEntry) => {
    const meta = startedEntry?.metadata || {};
    const project = job.project ?? meta.projectId ?? null;
    const episode = job.episode ?? meta.episodeName ?? null;
    return {
        id: job.id,
        type: job.type || startedEntry?.type || 'job',
        description: startedEntry?.description || describeJob(job),
        status: job.status || 'running',
        progress: typeof job.progress === 'number' ? job.progress : 0,
        message: job.message || '',
        logs: Array.isArray(job.logs) && job.logs.length > 0 ? job.logs : EMPTY_LOGS,
        project_name: project,
        episode_name: episode,
        metadata: { ...meta, projectId: project, episodeName: episode, link: job.link || meta.link || linkFor(project, episode) },
        pipeline_stage: job.stage ?? null,
        eta_seconds: job.eta_seconds ?? null,
        parentId: job.parent_id || null,
        started_at: job.started_at ?? null,
        finished_at: null,
    };
};

// A running queue row (the worker, the extraction lane or an agent) as a card.
const queueCard = (row) => {
    const engine = row.engine === 'agent' ? 'agent' : 'queue_worker';
    const who = engine === 'agent' ? 'Agent' : (row.kind === 'extraction' ? 'Extracting' : 'Worker');
    const name = row.episode || row.project || `Queue #${row.id}`;
    const units = Number.isFinite(row.units_total) && row.units_total > 0
        ? `${row.units_done ?? 0}/${row.units_total} lines`
        : '';
    return {
        id: `bg_${row.id}`,
        type: 'translate_episode',
        description: `${who}: ${name}`,
        status: row.status === 'orphaned' ? 'orphaned' : 'running',
        progress: typeof row.progress === 'number' ? row.progress : 0,
        message: row.message || units || (row.status === 'orphaned' ? 'Marked running, but nothing is working on it.' : ''),
        logs: EMPTY_LOGS,
        project_name: row.project || null,
        episode_name: row.episode || null,
        metadata: {
            projectId: row.project || null,
            episodeName: row.episode || null,
            link: row.link || linkFor(row.project, row.episode),
            source: engine,
            kind: row.kind || 'translation',
            units_done: row.units_done ?? null,
            units_total: row.units_total ?? null,
            lane: row.lane ?? null,
        },
        pipeline_stage: null,
        eta_seconds: null,
        parentId: null,
        finished_at: null,
    };
};

const startingCard = (entry) => ({
    id: entry.id,
    type: entry.type,
    description: entry.description,
    status: 'pending',
    progress: 0,
    message: 'Starting…',
    logs: EMPTY_LOGS,
    project_name: entry.metadata?.projectId || null,
    episode_name: entry.metadata?.episodeName || null,
    metadata: entry.metadata || {},
    pipeline_stage: null,
    eta_seconds: null,
    parentId: entry.metadata?.parentId || null,
    finished_at: null,
});

const toMillis = (value) => {
    if (typeof value !== 'number') return null;
    return value < 1e11 ? value * 1000 : value;
};

// ---- cards keep their reference while they say the same thing, so a page watching one job does not re-render for another

const reuseCard = (prev, next) => {
    if (!prev) return next;
    if (jsonEqual(prev.logs, next.logs)) next.logs = prev.logs;
    if (jsonEqual(prev.metadata, next.metadata)) next.metadata = prev.metadata;
    for (const key in next) {
        if (!Object.is(prev[key], next[key])) return next;
    }
    return prev;
};

// The previous dictionary when it holds the same cards in the same order.
const reuseCards = (prev, next) => {
    const prevIds = Object.keys(prev);
    const nextIds = Object.keys(next);
    if (prevIds.length !== nextIds.length) return next;
    for (let i = 0; i < nextIds.length; i += 1) {
        const id = nextIds[i];
        if (prevIds[i] !== id || prev[id] !== next[id]) return next;
    }
    return prev;
};

const startingCards = new WeakMap();   // entry -> its "Starting..." card (entries are replaced, never changed)
const startingCardOf = (entry) => {
    let card = startingCards.get(entry);
    if (!card) {
        card = startingCard(entry);
        startingCards.set(entry, card);
    }
    return card;
};

export const JobProvider = ({ children }) => {
    const [snapshot, setSnapshot] = useState(null);
    const [connected, setConnected] = useState(false);
    const [started, setStarted] = useState(loadStarted);
    const [finals, setFinals] = useState({});   // id -> final card of a job started here (React state only)
    const [graced, setGraced] = useState({});   // id -> { card, until } for vanished snapshot entries
    const [hidden, setHidden] = useState({});   // ids dismissed from the panel while still listed
    const [clock, setClock] = useState(() => Date.now()); // advanced when a time-based expiry passes

    const startedRef = useRef(started);
    startedRef.current = started;
    const finalsRef = useRef(finals);
    finalsRef.current = finals;
    const gracedRef = useRef(graced);
    gracedRef.current = graced;
    const lastCardsRef = useRef({});            // cards of the previous snapshot, to notice what vanished
    const lastSummaryRef = useRef(null);
    const fetchingRef = useRef(new Set());
    const attemptsRef = useRef({});
    const [jobAnswers] = useState(createEtagCache);   // the last GET /jobs/{id} of jobs that are not settled yet
    const [wsConnected, setWsConnected] = useState(false);
    const wsConnectedRef = useRef(false);

    const updateStarted = useCallback((updater) => {
        setStarted(prev => {
            const next = updater(prev);
            if (next !== prev) saveStarted(next);
            return next;
        });
    }, []);

    // ---- the final state of a job this browser started, fetched once it left the snapshot
    const fetchFinal = useCallback(async (id) => {
        if (fetchingRef.current.has(id)) return;
        if (TERMINAL_STATUSES.includes(finalsRef.current[id]?.status)) return; // already known
        fetchingRef.current.add(id);
        const entry = startedRef.current[id];
        try {
            const s = await jobAnswers.fetch(id, etag => (
                etag ? api.getJob(id, undefined, etag) : api.getJob(id)
            )) || {};
            const attempts = (attemptsRef.current[id] || 0) + 1;
            attemptsRef.current[id] = attempts;
            const terminal = TERMINAL_STATUSES.includes(s.status);
            if (!terminal && attempts < FINAL_FETCH_ATTEMPTS) {
                // The snapshot no longer lists it but the server still calls it live: look again next tick.
                return;
            }
            jobAnswers.forget(id);
            const project = s.project_name || entry?.metadata?.projectId || null;
            const episode = s.episode_name || entry?.metadata?.episodeName || null;
            const card = {
                id,
                type: s.type || entry?.type || 'job',
                description: entry?.description || describeJob({ type: s.type, project, episode }),
                status: terminal ? s.status : 'cancelled',
                progress: typeof s.progress === 'number' ? s.progress : (s.status === 'completed' ? 100 : 0),
                message: terminal ? (s.message || '') : 'No longer on the server',
                logs: Array.isArray(s.logs) ? s.logs : [],
                result: s.result,
                completed_episodes: s.completed_episodes || [],
                failed_episodes: s.failed_episodes || [],
                project_name: project,
                episode_name: episode,
                metadata: { ...(entry?.metadata || {}), projectId: project, episodeName: episode, link: entry?.metadata?.link || linkFor(project, episode) },
                pipeline_stage: s.pipeline_stage ?? null,
                eta_seconds: null,
                parentId: s.parent_id || entry?.metadata?.parentId || null,
                finished_at: Date.now(),
                server_finished_at: toMillis(s.finished_at),
            };
            setFinals(prev => ({ ...prev, [id]: card }));
        } catch (err) {
            jobAnswers.forget(id);
            if (err?.response?.status === 404) {
                setFinals(prev => ({
                    ...prev,
                    [id]: {
                        id,
                        type: entry?.type || 'job',
                        description: entry?.description || id,
                        status: 'cancelled',
                        progress: 0,
                        message: 'No longer on the server',
                        logs: EMPTY_LOGS,
                        project_name: entry?.metadata?.projectId || null,
                        episode_name: entry?.metadata?.episodeName || null,
                        metadata: entry?.metadata || {},
                        pipeline_stage: null,
                        eta_seconds: null,
                        parentId: null,
                        finished_at: Date.now(),
                    },
                }));
            }
            // any other error: the next snapshot tick tries again
        } finally {
            fetchingRef.current.delete(id);
        }
    }, [jobAnswers]);

    const activityEtagRef = useRef(null);      // sent with the next request; dropped after an error
    const shownSnapshotRef = useRef({ etag: null, data: null });   // the last snapshot put into state

    // ---- the snapshot poll
    const fetchActivity = useCallback(async ({ signal } = {}) => {
        try {
            const res = await api.getActivity(signal, activityEtagRef.current);
            if (res.status === 304) return;
            const data = res.data;
            if (!data || typeof data !== 'object') return;
            const etag = res.headers?.etag ?? res.headers?.ETag ?? null;
            const shown = shownSnapshotRef.current;
            const unchanged = etag !== null && shown.etag !== null
                ? etag === shown.etag
                : shown.data !== null && snapshotsSemanticallyEqual(shown.data, data);
            activityEtagRef.current = etag;
            shownSnapshotRef.current = { etag, data: unchanged ? shown.data : data };
            if (!unchanged) setSnapshot(data);
            setConnected(true);
        } catch (err) {
            if (!signal?.aborted) {
                activityEtagRef.current = null;
                setConnected(false);
            }
            throw err;
        }
    }, []);

    const hasWaitingStarted = Object.keys(started).some(id => !finals[id]);
    const isIdle = !!snapshot
        && (snapshot.jobs || []).length === 0
        && (snapshot.queue || []).length === 0
        && !hasWaitingStarted
        && !isRunnerBusy(snapshot.runner);

    const { refresh } = usePoll(fetchActivity, {
        intervalMs: wsConnected && isIdle ? 60000 : 5000,
        hiddenIntervalMs: null,
        refreshOn: REFRESH_EVENTS,
    });

    // The cards of everything the snapshot lists, built once per snapshot; an unchanged card is the previous object.
    const liveCardsRef = useRef({});
    const liveCards = useMemo(() => {
        const prev = liveCardsRef.current;
        const next = {};
        for (const job of snapshot?.jobs || []) next[job.id] = reuseCard(prev[job.id], jobCard(job, started[job.id]));
        for (const row of snapshot?.queue || []) {
            const id = `bg_${row.id}`;
            next[id] = reuseCard(prev[id], queueCard(row));
        }
        return reuseCards(prev, next);
    }, [snapshot, started]);
    liveCardsRef.current = liveCards;

    // Each new snapshot: notice what vanished (grace or final fetch) and what never showed up.
    useEffect(() => {
        if (!snapshot) return;
        const now = Date.now();
        const cards = liveCardsRef.current;
        const prev = lastCardsRef.current;
        const prevSummary = lastSummaryRef.current;
        const completedRose = !!(prevSummary && snapshot.summary
            && (snapshot.summary.completed || 0) > (prevSummary.completed || 0));
        const newlyGraced = {};
        for (const [id, card] of Object.entries(prev)) {
            if (cards[id]) continue;
            if (startedRef.current[id]) {
                fetchFinal(id);
                continue;
            }
            const done = (card.progress || 0) >= 99 || completedRose;
            newlyGraced[id] = {
                until: now + GRACE_MS,
                card: {
                    ...card,
                    status: done ? 'completed' : 'cancelled',
                    progress: done ? 100 : card.progress,
                    message: done ? 'Finished' : 'No longer running',
                    finished_at: now,
                },
            };
        }
        if (Object.keys(newlyGraced).length) setGraced(g => ({ ...g, ...newlyGraced }));

        // Started here, never listed, and past the starting window: ask the server what happened.
        for (const [id, entry] of Object.entries(startedRef.current)) {
            if (cards[id] || finalsRef.current[id]) continue;
            if (now - entry.started_at >= STARTING_WINDOW_MS) fetchFinal(id);
        }

        lastCardsRef.current = cards;
        lastSummaryRef.current = snapshot.summary || null;
    }, [snapshot, fetchFinal]);

    // Housekeeping: expire started ids (localStorage), finals, grace entries and hidden ids.
    useEffect(() => {
        const sweep = () => {
            const startedEntries = Object.entries(startedRef.current);
            const finalsEntries = Object.entries(finalsRef.current);
            const gracedEntries = Object.entries(gracedRef.current);
            if (!startedEntries.length && !finalsEntries.length && !gracedEntries.length) return;

            const now = Date.now();
            const hasExpiredStarted = startedEntries.some(([, entry]) => !entry || now - entry.started_at >= STARTED_TTL_MS);
            const hasExpiredFinals = finalsEntries.some(([, card]) => now - card.finished_at >= FINAL_TTL_MS);
            const hasExpiredGraced = gracedEntries.some(([, g]) => g.until <= now);
            if (!hasExpiredStarted && !hasExpiredFinals && !hasExpiredGraced) return;

            if (hasExpiredStarted) updateStarted(prev => pruneStarted(prev, now));
            if (hasExpiredFinals) {
                setFinals(prev => {
                    const next = {};
                    let changed = false;
                    for (const [id, card] of Object.entries(prev)) {
                        if (now - card.finished_at < FINAL_TTL_MS) next[id] = card;
                        else changed = true;
                    }
                    return changed ? next : prev;
                });
            }
            if (hasExpiredGraced) {
                setGraced(prev => {
                    const next = {};
                    let changed = false;
                    for (const [id, g] of Object.entries(prev)) {
                        if (g.until > now) next[id] = g;
                        else changed = true;
                    }
                    return changed ? next : prev;
                });
            }
            setClock(now);
        };
        const interval = setInterval(sweep, HOUSEKEEPING_MS);
        return () => clearInterval(interval);
    }, [updateStarted]);

    // Grace entries leave on time, not at the next housekeeping sweep.
    useEffect(() => {
        const untils = Object.values(graced).map(g => g.until);
        if (!untils.length) return undefined;
        const delay = Math.max(0, Math.min(...untils) - Date.now()) + 50;
        const timer = setTimeout(() => {
            const now = Date.now();
            setGraced(prev => {
                const next = {};
                let changed = false;
                for (const [id, g] of Object.entries(prev)) {
                    if (g.until > now) next[id] = g;
                    else changed = true;
                }
                return changed ? next : prev;
            });
        }, delay);
        return () => clearTimeout(timer);
    }, [graced]);

    // A "Starting..." card turns into a final fetch at 30 s even when no snapshot changes meanwhile.
    useEffect(() => {
        const waiting = Object.values(started).filter(e => !finals[e.id] && !lastCardsRef.current[e.id]);
        if (!waiting.length) return undefined;
        const soonest = Math.min(...waiting.map(e => e.started_at + STARTING_WINDOW_MS));
        const timer = setTimeout(() => {
            const now = Date.now();
            for (const e of waiting) {
                if (now - e.started_at >= STARTING_WINDOW_MS && !lastCardsRef.current[e.id]) fetchFinal(e.id);
            }
            setClock(now);
        }, Math.max(0, soonest - Date.now()) + 50);
        return () => clearTimeout(timer);
    }, [started, finals, fetchFinal]);

    // ---- public actions
    const addJob = useCallback((jobId, type, description, metadata = {}) => {
        if (!jobId) return;
        const id = String(jobId);
        updateStarted(prev => ({ ...prev, [id]: { id, type, description, metadata: metadata || {}, started_at: Date.now() } }));
        setFinals(prev => {
            if (!prev[id]) return prev;
            const next = { ...prev };
            delete next[id];
            return next;
        });
        setHidden(prev => {
            if (!prev[id]) return prev;
            const next = { ...prev };
            delete next[id];
            return next;
        });
        delete attemptsRef.current[id];
        jobAnswers.forget(id);
        refresh();
    }, [updateStarted, refresh, jobAnswers]);

    const removeJob = useCallback((jobId) => {
        const id = String(jobId);
        updateStarted(prev => {
            if (!prev[id]) return prev;
            const next = { ...prev };
            delete next[id];
            return next;
        });
        setFinals(prev => {
            if (!prev[id]) return prev;
            const next = { ...prev };
            delete next[id];
            return next;
        });
        setGraced(prev => {
            if (!prev[id]) return prev;
            const next = { ...prev };
            delete next[id];
            return next;
        });
        if (lastCardsRef.current[id]) setHidden(prev => ({ ...prev, [id]: true }));
    }, [updateStarted]);

    const clearAll = useCallback(() => {
        updateStarted(() => ({}));
        setFinals({});
        setGraced({});
        const live = {};
        for (const id of Object.keys(lastCardsRef.current)) live[id] = true;
        setHidden(live);
    }, [updateStarted]);

    const cancelJob = useCallback(async (jobId) => {
        try {
            await api.cancelJob(jobId);
        } catch (err) {
            console.error(`Failed to cancel job ${jobId}`, err);
        }
        refresh();
    }, [refresh]);

    const isLive = useCallback((project, episode) => (
        isLiveInSnapshot(snapshot, project, episode)
    ), [snapshot]);

    // ---- WebSocket to the server, with the HTTP events poll as fallback. Every event is re-dispatched
    // on `window` as `omnisub:event` (usePoll subscribers) and the legacy per-type events stay.
    useEffect(() => {
        let ws = null;
        let reconnectTimeout = null;
        let eventPollTimeout = null;
        let eventPollInFlight = false;
        let eventPollController = null;
        let eventPollErrors = 0;
        let eventEtag = null;
        let lastEventId = null;
        let isUnmounted = false;
        let reconnectAttempt = 0;
        let isConnecting = false;

        const isDocumentHidden = () => typeof document !== 'undefined' && document.hidden;

        const isWsOpen = () => wsConnectedRef.current || (ws && ws.readyState === (WebSocket.OPEN ?? 1));

        const canPollEvents = () => !isUnmounted && !isDocumentHidden() && !isWsOpen();

        const clearReconnectTimeout = () => {
            if (reconnectTimeout) {
                clearTimeout(reconnectTimeout);
                reconnectTimeout = null;
            }
        };

        const clearEventPollTimeout = () => {
            if (eventPollTimeout) {
                clearTimeout(eventPollTimeout);
                eventPollTimeout = null;
            }
        };

        const stopEventPoll = () => {
            clearEventPollTimeout();
            if (eventPollController) {
                eventPollController.abort();
                eventPollController = null;
            }
        };

        const hasActiveSocket = () => {
            if (!ws || typeof WebSocket === 'undefined') return false;
            const connecting = WebSocket.CONNECTING ?? 0;
            const open = WebSocket.OPEN ?? 1;
            return ws.readyState === connecting || ws.readyState === open;
        };

        const scheduleReconnect = () => {
            clearReconnectTimeout();
            if (isUnmounted || isDocumentHidden()) return;
            const delay = Math.min(WS_RECONNECT_BASE_MS * (2 ** reconnectAttempt), WS_RECONNECT_MAX_MS);
            reconnectAttempt += 1;
            reconnectTimeout = setTimeout(() => {
                reconnectTimeout = null;
                connectWs();
            }, delay);
        };

        const handleIncomingEvent = (payload) => {
            if (!payload || !payload.type) return;
            if (payload.id) {
                const nextId = Math.max(lastEventId ?? 0, payload.id);
                if (nextId !== lastEventId) {
                    lastEventId = nextId;
                    eventEtag = null;
                }
            }

            window.dispatchEvent(new CustomEvent('omnisub:event', { detail: payload }));

            const data = payload.data || payload;
            if (payload.type === 'job_updated') {
                const id = data.id ? String(data.id) : null;
                if (id && startedRef.current[id] && TERMINAL_STATUSES.includes(data.status)) fetchFinal(id);
            }
            if (payload.type === 'agent_submission' || payload.type === 'task_completed') {
                window.dispatchEvent(new CustomEvent('omnisub:agent-submitted', { detail: data }));
            }
            if (payload.type === 'queue_updated') {
                window.dispatchEvent(new CustomEvent('omnisub:queue-updated', { detail: data }));
            }
            if (payload.type === 'sync_completed') {
                window.dispatchEvent(new CustomEvent('omnisub:sync-completed', { detail: data }));
            }
        };

        const scheduleEventPoll = () => {
            clearEventPollTimeout();
            if (!canPollEvents() || eventPollInFlight) return;
            const delay = eventPollErrors > 0
                ? Math.min(EVENT_POLL_BASE_MS * (2 ** eventPollErrors), EVENT_POLL_MAX_MS)
                : EVENT_POLL_BASE_MS;
            eventPollTimeout = setTimeout(() => {
                eventPollTimeout = null;
                pollEventFallback();
            }, delay);
        };

        const pollEventFallback = async () => {
            if (!canPollEvents() || eventPollInFlight) return;
            clearEventPollTimeout();
            eventPollInFlight = true;
            const controller = typeof AbortController === 'function' ? new AbortController() : null;
            eventPollController = controller;
            const sinceSent = lastEventId ?? 0;

            try {
                const res = await api.getEvents(sinceSent, controller?.signal, eventEtag);
                if (isUnmounted || controller?.signal?.aborted) return;
                eventPollErrors = 0;

                if (res?.status === 304) {
                    if (res.headers?.etag) eventEtag = res.headers.etag;
                    return;
                }

                const responseEtag = res?.headers?.etag ?? res?.headers?.ETag ?? null;
                const latestId = res?.data?.latest_id ?? 0;
                const events = res?.data?.events || [];

                if (lastEventId === null) {
                    // First calibration run: record latest ID without replaying historical events
                    lastEventId = latestId || (events.length > 0 ? events[events.length - 1].id : 0);
                    eventEtag = (lastEventId ?? 0) === sinceSent ? responseEtag : null;
                    return;
                }

                const prevEventId = lastEventId;
                for (const ev of events) {
                    handleIncomingEvent(ev);
                }
                if (latestId > lastEventId) {
                    lastEventId = latestId;
                }
                eventEtag = lastEventId === prevEventId && lastEventId === sinceSent ? responseEtag : null;
            } catch {
                if (!isUnmounted && !controller?.signal?.aborted) {
                    eventEtag = null;
                    eventPollErrors += 1;
                }
            } finally {
                if (eventPollController === controller) {
                    eventPollController = null;
                }
                eventPollInFlight = false;
                if (canPollEvents()) {
                    scheduleEventPoll();
                }
            }
        };

        const connectWs = async () => {
            if (typeof WebSocket === 'undefined') return;
            if (isUnmounted || isDocumentHidden() || isConnecting || hasActiveSocket()) return;
            clearReconnectTimeout();
            isConnecting = true;
            try {
                // A one-time ticket from an authenticated call, so the API key itself never travels in a URL (a
                // reverse proxy would log it). Without one (no login needed on this network) the socket opens bare.
                let ticket = '';
                try { ticket = (await api.getWsTicket()).data?.ticket || ''; } catch { /* polling covers it */ }
                if (isUnmounted || isDocumentHidden() || hasActiveSocket()) return;
                try {
                    const apiBase = import.meta.env.VITE_API_URL ?? (import.meta.env.DEV ? 'http://localhost:2945' : '');
                    const base = apiBase || window.location.origin;
                    const proto = base.startsWith('https') ? 'wss:' : 'ws:';
                    const host = base.replace(/^https?:\/\//, '');
                    // Behind a reverse-proxy path the socket lives under it too (window.__OMNISUB_BASE__).
                    const wsUrl = `${proto}//${host}${apiBase ? '' : (window.__OMNISUB_BASE__ || '')}/api/ws`;
                    const socket = new WebSocket(ticket ? `${wsUrl}?ticket=${encodeURIComponent(ticket)}` : wsUrl);
                    ws = socket;

                    socket.onopen = () => {
                        if (isUnmounted || ws !== socket) {
                            socket.close();
                            return;
                        }
                        reconnectAttempt = 0;
                        eventPollErrors = 0;
                        wsConnectedRef.current = true;
                        setWsConnected(true);
                        stopEventPoll();
                        socket._pingInterval = setInterval(() => {
                            if (ws === socket && socket.readyState === (WebSocket.OPEN ?? 1)) {
                                socket.send('ping');
                            }
                        }, 30000);
                    };

                    socket.onmessage = (event) => {
                        if (ws !== socket) return;
                        if (event.data === 'pong') return;
                        try {
                            const payload = JSON.parse(event.data);
                            handleIncomingEvent(payload);
                        } catch (e) {
                            console.debug('Failed to parse WS event:', e);
                        }
                    };

                    socket.onclose = () => {
                        if (socket._pingInterval) clearInterval(socket._pingInterval);
                        if (ws !== socket) return;
                        ws = null;
                        wsConnectedRef.current = false;
                        setWsConnected(false);
                        scheduleReconnect();
                        scheduleEventPoll();
                    };

                    socket.onerror = () => {
                        if (ws !== socket) return;
                        wsConnectedRef.current = false;
                        setWsConnected(false);
                        socket.close();
                    };
                } catch {
                    wsConnectedRef.current = false;
                    setWsConnected(false);
                    scheduleReconnect();
                    scheduleEventPoll();
                }
            } finally {
                isConnecting = false;
            }
        };

        const onVisibilityChange = () => {
            if (isUnmounted) return;
            if (isDocumentHidden()) {
                clearReconnectTimeout();
                stopEventPoll();
                return;
            }
            eventPollErrors = 0;
            if (!hasActiveSocket()) {
                reconnectAttempt = 0;
                clearReconnectTimeout();
                connectWs();
            }
            scheduleEventPoll();
        };

        if (typeof document !== 'undefined') {
            document.addEventListener('visibilitychange', onVisibilityChange);
        }
        if (typeof WebSocket !== 'undefined') connectWs();
        scheduleEventPoll();

        return () => {
            isUnmounted = true;
            wsConnectedRef.current = false;
            if (typeof document !== 'undefined') {
                document.removeEventListener('visibilitychange', onVisibilityChange);
            }
            clearReconnectTimeout();
            stopEventPoll();
            if (ws) {
                if (ws._pingInterval) clearInterval(ws._pingInterval);
                ws.close();
            }
        };
    }, [fetchFinal]);

    // ---- what the panel and the pages see: a dict keyed by id, as it always was
    const activeJobsRef = useRef({});
    const activeJobs = useMemo(() => {
        const now = Math.max(clock, Date.now());
        const out = {};
        for (const [id, card] of Object.entries(liveCards)) {
            if (!hidden[id]) out[id] = card;
        }
        for (const [id, g] of Object.entries(graced)) {
            if (!out[id] && !hidden[id] && g.until > now) out[id] = g.card;
        }
        for (const [id, card] of Object.entries(finals)) {
            if (!out[id] && now - card.finished_at < FINAL_TTL_MS) out[id] = card;
        }
        for (const [id, entry] of Object.entries(started)) {
            if (out[id] || finals[id]) continue;
            if (now - entry.started_at < STARTING_WINDOW_MS) out[id] = startingCardOf(entry);
        }
        return reuseCards(activeJobsRef.current, out);
    }, [liveCards, started, finals, graced, hidden, clock]);
    activeJobsRef.current = activeJobs;

    // Hidden ids are forgotten once the server stops listing them.
    useEffect(() => {
        if (!snapshot || !Object.keys(hidden).length) return;
        const listed = new Set([
            ...(snapshot.jobs || []).map(j => j.id),
            ...(snapshot.queue || []).map(q => `bg_${q.id}`),
            ...Object.keys(graced),
        ]);
        setHidden(prev => {
            const next = {};
            let changed = false;
            for (const id of Object.keys(prev)) {
                if (listed.has(id)) next[id] = true;
                else changed = true;
            }
            return changed ? next : prev;
        });
    }, [snapshot, graced, hidden]);

    const storeRef = useRef(null);
    if (!storeRef.current) {
        const listeners = new Set();
        storeRef.current = {
            state: { activeJobs: {}, snapshot: null, connected: false, wsConnected: false },
            getSnapshot() {
                return this.state;
            },
            subscribe(listener) {
                listeners.add(listener);
                return () => listeners.delete(listener);
            },
            emit() {
                for (const listener of listeners) {
                    listener();
                }
            },
        };
    }

    const storeState = useMemo(() => ({
        activeJobs,
        snapshot,
        connected,
        wsConnected,
    }), [activeJobs, snapshot, connected, wsConnected]);

    storeRef.current.state = storeState;

    useEffect(() => {
        storeRef.current.emit();
    }, [storeState]);

    const actionsValue = useMemo(() => ({
        addJob,
        removeJob,
        clearAll,
        cancelJob,
        refresh,
    }), [addJob, removeJob, clearAll, cancelJob, refresh]);

    const contextValue = useMemo(() => ({
        activeJobs,
        snapshot,
        connected,
        wsConnected,
        addJob,
        removeJob,
        clearAll,
        cancelJob,
        refresh,
        isLive,
    }), [activeJobs, snapshot, connected, wsConnected, addJob, removeJob, clearAll, cancelJob, refresh, isLive]);

    return (
        <WsStatusContext.Provider value={wsConnected}>
            <JobStoreContext.Provider value={storeRef.current}>
                <JobActionsContext.Provider value={actionsValue}>
                    <JobContext.Provider value={contextValue}>
                        {children}
                    </JobContext.Provider>
                </JobActionsContext.Provider>
            </JobStoreContext.Provider>
        </WsStatusContext.Provider>
    );
};

