import { memo, useState, useEffect, useRef, useCallback, useMemo } from 'react';
import { Link } from 'react-router-dom';
import { useVirtualizer } from '@tanstack/react-virtual';
import {
    Search, Loader2, ChevronDown, ChevronRight, Wrench, Bot,
    AlertTriangle, CheckCircle2, ArrowRight,
} from 'lucide-react';
import { api } from '../../api';
import { usePoll } from '../../hooks/usePoll';
import { Button, Card } from '../ui';
import { useToast, formatErrorMessage } from '../../context/ToastContext';
import { BROKEN_LABELS, BROKEN_HINTS, brokenGroups, joinParts, repairParts, toCount } from '../../utils/translationAudit';

// Library-wide translation check: scans every translated episode of every project (a background job
// on the server) for untranslated lines, lines that carry another line's translation, and garbled /
// leftover prompt text. It can repair what is safe to repair and queue the rest for the agent runner.

const POLL_MS = 2000;

const TONES = {
    orange: 'bg-orange-100 dark:bg-orange-950 text-orange-800 dark:text-orange-300 border-orange-300 dark:border-orange-700/60',
    rose: 'bg-rose-100 dark:bg-rose-950 text-rose-800 dark:text-rose-300 border-rose-300 dark:border-rose-700/60',
    amber: 'bg-amber-100 dark:bg-amber-950 text-amber-800 dark:text-amber-300 border-amber-300 dark:border-amber-700/60',
    gray: 'bg-gray-100 dark:bg-gray-800 text-gray-700 dark:text-gray-300 border-gray-200 dark:border-gray-700',
};

const VALUE_TONES = {
    neutral: 'text-gray-900 dark:text-white',
    orange: 'text-orange-500',
    rose: 'text-rose-500',
    gray: 'text-gray-500 dark:text-gray-400',
};


const isState = (data) => !!data && typeof data === 'object' && typeof data.status === 'string';
const isAbortError = (err, signal) =>
    Boolean(signal?.aborted || err?.name === 'AbortError' || err?.name === 'CanceledError' || err?.code === 'ERR_CANCELED');

const toDate = (value) => {
    if (value == null || value === '') return null;
    // Epoch seconds or milliseconds, or an ISO string.
    const d = typeof value === 'number' ? new Date(value < 1e12 ? value * 1000 : value) : new Date(value);
    return Number.isNaN(d.getTime()) ? null : d;
};

const fmtWhen = (value) => {
    const d = toDate(value);
    return d ? d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '';
};

const fmtTook = (from, to) => {
    const a = toDate(from);
    const b = toDate(to);
    if (!a || !b) return '';
    const sec = Math.max(0, Math.round((b - a) / 1000));
    if (sec < 60) return `${sec} s`;
    const min = Math.floor(sec / 60);
    return min < 60 ? `${min} min ${sec % 60} s` : `${Math.floor(min / 60)} h ${min % 60} min`;
};

// What a finished run was ("Check finished …") and what a running one is doing ("Checking …").
const runLabel = (options) => (options?.requeue ? 'Repair & queue' : options?.repair ? 'Repair' : 'Check');
const activityLabel = (options) => (options?.requeue ? 'Repairing & queuing' : options?.repair ? 'Repairing' : 'Checking');

// One project of the result with the numbers the UI needs. `rows` only holds episodes with issues ({ row, broken }:
// the server's row and its broken text by group); the per-project lists/counts are cross-checked against them so a
// missing field never hides a problem.
const summarizeProject = (project) => {
    const derived = { incomplete: 0, misplaced: 0, imported: 0, broken: 0 };
    let fixableLines = 0;
    let mixedLines = 0;
    const rows = (project.episodes || []).map((row) => {
        const broken = brokenGroups(row.broken);
        if (toCount(row.dialogue) + toCount(row.signs) > 0) derived.incomplete += 1;
        if (toCount(row.misplaced) > 0) derived[row.imported ? 'imported' : 'misplaced'] += 1;
        if (broken.total > 0) derived.broken += 1;
        fixableLines += broken.fixable;
        mixedLines += broken.mixed;
        return { row, broken };
    });
    const counts = {
        incomplete: Math.max(toCount(project.incomplete), derived.incomplete),
        misplaced: Math.max(toCount(project.misplaced), derived.misplaced),
        imported: Math.max(toCount(project.misplaced_imported), derived.imported),
        broken: Math.max(toCount(project.broken), derived.broken),
    };
    const issues = counts.incomplete + counts.misplaced + counts.imported + counts.broken;
    return {
        name: project.project_name,
        raw: project,
        rows,
        counts,
        issues,
        fixableLines,
        mixedLines,
        changesText: joinParts(repairParts(project)),
        visible: issues > 0 || rows.length > 0 || !!project.error,
    };
};

const sumOf = (projects, pick) => projects.reduce((n, p) => n + toCount(pick(p)), 0);

// What a repair/requeue run changed across the library (totals first, per-project sums as fallback).
const libraryChanges = (result) => {
    const totals = result?.totals || {};
    const projects = result?.projects || [];
    const enqueued = totals.enqueued ?? sumOf(projects, (p) => p.enqueue?.enqueued_count);
    const parts = repairParts({
        repaired_lines: totals.repaired_lines ?? sumOf(projects, (p) => p.repaired_lines),
        cleared_lines: totals.cleared_lines ?? sumOf(projects, (p) => p.cleared_lines),
        broken_cleared: sumOf(projects, (p) => p.broken_cleared),
        disk_repaired: sumOf(projects, (p) => p.disk_repaired),
        reexported: sumOf(projects, (p) => p.reexported),
    });
    if (toCount(enqueued)) parts.push(`queued ${toCount(enqueued)} episode(s) for the agent`);
    return { text: joinParts(parts), enqueued: toCount(enqueued) };
};

// Everything the result view shows, worked out once per result.
const summarizeResult = (result) => {
    const projects = (result?.projects || []).map(summarizeProject).filter((p) => p.visible)
        .sort((a, b) => b.issues - a.issues || String(a.name).localeCompare(String(b.name)));
    const totals = result?.totals || {};
    const stat = (totalKey, countKey) => Math.max(toCount(totals[totalKey]), sumOf(projects, (p) => p.counts[countKey]));
    const n = {
        checked: toCount(totals.episodes_checked),
        incomplete: stat('incomplete', 'incomplete'),
        misplaced: stat('misplaced', 'misplaced'),
        imported: stat('misplaced_imported', 'imported'),
        broken: stat('broken', 'broken'),
    };
    // Per-kind detail decides whether a plain repair has anything to do (it leaves mixed alphabets alone).
    const fixableLines = sumOf(projects, (p) => p.fixableLines);
    const mixedLines = sumOf(projects, (p) => p.mixedLines);
    const canQueue = n.incomplete + n.misplaced + n.broken > 0;
    const changes = result ? libraryChanges(result) : { text: '', enqueued: 0 };
    return {
        projects,
        totals,
        n,
        canRepair: n.broken > 0 && (fixableLines > 0 || mixedLines === 0),
        canQueue,
        changes,
        showQueueLink: canQueue || changes.enqueued > 0,
    };
};

// The toast text when a run we watched finishes: [kind, message].
const finishedToast = (job) => {
    const options = job.options || {};
    const { text } = libraryChanges(job.result);
    if (options.repair || options.requeue) {
        return ['success', text ? `Library repair finished. ${text}.` : 'Library repair finished; nothing needed repairing.'];
    }
    const totals = job.result?.totals || {};
    const found = [];
    if (toCount(totals.incomplete)) found.push(`${toCount(totals.incomplete)} with untranslated lines`);
    if (toCount(totals.misplaced)) found.push(`${toCount(totals.misplaced)} with lines on the wrong line`);
    if (toCount(totals.broken)) found.push(`${toCount(totals.broken)} with garbled text`);
    if (found.length === 0) return ['success', 'Library check finished: every translated episode looks complete.'];
    return ['warning', `Library check finished: ${found.join(', ')}.`];
};

const Chip = ({ tone = 'gray', title, children }) => (
    <span title={title} className={`px-2 py-0.5 rounded-full text-[10px] font-bold border whitespace-nowrap ${TONES[tone]}`}>
        {children}
    </span>
);

const Stat = ({ label, note, value, tone = 'neutral', title }) => (
    <div title={title} className="p-3 rounded-xl border border-gray-100 dark:border-gray-800 bg-gray-50/60 dark:bg-gray-900/30">
        <div className="text-[10px] font-semibold text-muted uppercase tracking-wider leading-tight">{label}</div>
        <div className={`text-xl font-bold mt-1 tabular-nums ${value > 0 ? VALUE_TONES[tone] : VALUE_TONES.neutral}`}>{value}</div>
        {note && <div className="text-[10px] text-muted leading-tight">{note}</div>}
    </div>
);

// `index`, `count`, `start` and `measureRef` come from EpisodeList for a windowed row.
const EpisodeRow = memo(({ projectName, row, broken, index, count, start, measureRef }) => {
    const untranslated = toCount(row.dialogue) + toCount(row.signs);
    const flagged = toCount(row.misplaced);
    const windowed = index !== undefined;
    return (
        <li
            ref={measureRef}
            data-index={index}
            aria-posinset={windowed ? index + 1 : undefined}
            aria-setsize={count}
            style={windowed ? { transform: `translateY(${start}px)` } : undefined}
            className={`flex flex-wrap items-center gap-x-3 gap-y-1 py-2 text-xs${windowed ? ' absolute left-0 top-0 w-full' : ''}${index > 0 ? ' border-t border-gray-100 dark:border-gray-800' : ''}`}
        >
            <Link
                to={`/project/${encodeURIComponent(projectName)}/episode/${encodeURIComponent(row.episode_name)}`}
                className="font-mono font-semibold text-gray-800 dark:text-gray-200 hover:text-indigo-600 dark:hover:text-indigo-400"
            >
                {row.episode_name}
            </Link>
            {row.imported && (
                <span className="px-1.5 py-0.5 rounded text-[9px] font-bold uppercase bg-gray-100 dark:bg-gray-800 text-gray-500 dark:text-gray-400"
                    title="An imported subtitle file, not translated by Omnisub">
                    imported
                </span>
            )}
            <div className="flex flex-wrap items-center gap-1.5">
                {untranslated > 0 && (
                    <Chip tone="orange" title={`${toCount(row.dialogue)} dialogue line(s) and ${toCount(row.signs)} on-screen text line(s) are still untranslated`}>
                        {untranslated} untranslated
                    </Chip>
                )}
                {flagged > 0 && !row.imported && (
                    <Chip tone="rose" title="These lines carry the translation of another line">
                        {flagged} on the wrong line
                    </Chip>
                )}
                {flagged > 0 && row.imported && (
                    <Chip tone="gray" title="This imported subtitle does not line up with the source (another cut or timing). It is left as it is.">
                        {flagged} don&rsquo;t match the source
                    </Chip>
                )}
                {broken.garbled > 0 && <Chip tone="rose" title={BROKEN_HINTS.garbled}>{broken.garbled} {BROKEN_LABELS.garbled}</Chip>}
                {broken.leftover > 0 && <Chip tone="rose" title={BROKEN_HINTS.leftover}>{broken.leftover} {BROKEN_LABELS.leftover}</Chip>}
                {broken.mixed > 0 && <Chip tone="amber" title={BROKEN_HINTS.mixed}>{broken.mixed} {BROKEN_LABELS.mixed}</Chip>}
                {broken.other > 0 && <Chip tone="rose" title={BROKEN_HINTS.other}>{broken.other} {BROKEN_LABELS.other}</Chip>}
            </div>
            {toCount(row.total_lines) > 0 && (
                <span className="ml-auto text-[10px] text-muted tabular-nums">
                    {toCount(row.translated_lines)} / {toCount(row.total_lines)} lines translated
                </span>
            )}
        </li>
    );
});

EpisodeRow.displayName = 'EpisodeRow';

const WINDOW_ABOVE = 10;       // longer lists mount only the rows in view
const LIST_HEIGHT = 288;       // max-h-72, where the browser reports no size (tests)
const ROW_HEIGHT = 33;         // one line of chips; wrapped rows are measured

const measureRow = (element) => element?.getBoundingClientRect?.().height || ROW_HEIGHT;

const observeListRect = (instance, cb) => {
    const element = instance.scrollElement;
    if (!element) return undefined;
    const emit = () => {
        const rect = element.getBoundingClientRect();
        cb({ width: rect.width || 800, height: rect.height || LIST_HEIGHT });
    };
    emit();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(emit);
    observer.observe(element);
    return () => observer.disconnect();
};

const WindowedEpisodeList = ({ projectName, rows }) => {
    const scrollRef = useRef(null);
    const virtualizer = useVirtualizer({
        count: rows.length,
        getScrollElement: () => scrollRef.current,
        estimateSize: () => ROW_HEIGHT,
        overscan: 5,
        initialRect: { width: 800, height: LIST_HEIGHT },
        observeElementRect: observeListRect,
        measureElement: measureRow,
    });
    return (
        <div ref={scrollRef} className="max-h-72 overflow-y-auto">
            <ul className="relative" style={{ height: `${virtualizer.getTotalSize()}px` }}>
                {virtualizer.getVirtualItems().map(({ index, start }) => (
                    <EpisodeRow
                        key={rows[index].row.episode_name}
                        projectName={projectName}
                        row={rows[index].row}
                        broken={rows[index].broken}
                        index={index}
                        count={rows.length}
                        start={start}
                        measureRef={virtualizer.measureElement}
                    />
                ))}
            </ul>
        </div>
    );
};

const EpisodeList = ({ projectName, rows }) => (rows.length > WINDOW_ABOVE
    ? <WindowedEpisodeList projectName={projectName} rows={rows} />
    : (
        <ul className="max-h-72 overflow-y-auto divide-y divide-gray-100 dark:divide-gray-800">
            {rows.map(({ row, broken }) => <EpisodeRow key={row.episode_name} projectName={projectName} row={row} broken={broken} />)}
        </ul>
    ));

const ProjectGroup = memo(({ project, isOpen, onToggle }) => {
    const { name, rows, counts, raw, changesText } = project;
    return (
        <div className="rounded-xl border border-gray-100 dark:border-gray-800 overflow-hidden">
            <button
                type="button"
                onClick={() => onToggle(name)}
                aria-expanded={isOpen}
                className="w-full flex flex-wrap items-center gap-x-2 gap-y-1.5 px-3 py-2.5 text-left bg-gray-50/60 dark:bg-gray-900/30 hover:bg-gray-100/70 dark:hover:bg-gray-800/50 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-indigo-600 dark:focus-visible:ring-indigo-400"
            >
                <span className="flex items-center gap-2 min-w-0">
                    {isOpen ? <ChevronDown size={16} className="text-icon-muted shrink-0" /> : <ChevronRight size={16} className="text-icon-muted shrink-0" />}
                    <span className="font-bold text-sm text-gray-900 dark:text-white truncate">{name}</span>
                </span>
                <span className="ml-auto flex flex-wrap items-center justify-end gap-1.5">
                    {raw.error && <Chip tone="rose" title={String(raw.error)}>could not be checked</Chip>}
                    {counts.incomplete > 0 && <Chip tone="orange" title="Episodes with untranslated lines">{counts.incomplete} incomplete</Chip>}
                    {counts.misplaced > 0 && <Chip tone="rose" title="Episodes with lines on the wrong line">{counts.misplaced} misaligned</Chip>}
                    {counts.broken > 0 && <Chip tone="rose" title="Episodes with garbled, leftover or mixed-alphabet text">{counts.broken} garbled</Chip>}
                    {counts.imported > 0 && <Chip tone="gray" title="Imported subtitles that do not match the source">{counts.imported} imported</Chip>}
                </span>
            </button>
            {isOpen && (
                <div className="px-3 pb-3 pt-1 space-y-2">
                    {raw.error && (
                        <p className="text-xs text-rose-600 dark:text-rose-400 flex items-start gap-1.5">
                            <AlertTriangle size={13} className="shrink-0 mt-0.5" /> Could not check this project: {formatErrorMessage(raw.error)}
                        </p>
                    )}
                    {(changesText || raw.enqueue?.message) && (
                        <p className="text-[11px] text-emerald-700 dark:text-emerald-400">
                            {[changesText, raw.enqueue?.message].filter(Boolean).join(' · ')}
                        </p>
                    )}
                    {rows.length > 0 && <EpisodeList projectName={name} rows={rows} />}
                    <Link
                        to={`/project/${encodeURIComponent(name)}`}
                        className="inline-flex items-center gap-1 text-[11px] font-semibold text-indigo-600 dark:text-indigo-400 hover:underline"
                    >
                        Open project <ArrowRight size={11} />
                    </Link>
                </div>
            )}
        </div>
    );
});

ProjectGroup.displayName = 'ProjectGroup';

const LibraryTranslationCheck = () => {
    const toast = useToast();
    const [job, setJob] = useState(null);           // the last state the server sent
    const [loaded, setLoaded] = useState(false);    // the first GET has answered
    const [loadFailed, setLoadFailed] = useState(false);
    const [starting, setStarting] = useState(false);
    const [confirming, setConfirming] = useState(false);
    const [open, setOpen] = useState({});           // project name -> expanded?
    const alive = useRef(true);
    const prevStatus = useRef(null);
    const etagRef = useRef(null);
    const loadedRef = useRef(false);
    const loadFailedRef = useRef(false);

    useEffect(() => {
        alive.current = true;
        return () => { alive.current = false; };
    }, []);

    const markLoaded = useCallback(() => {
        if (!loadedRef.current) {
            loadedRef.current = true;
            setLoaded(true);
        }
    }, []);

    const markLoadFailed = useCallback((failed) => {
        if (loadFailedRef.current !== failed) {
            loadFailedRef.current = failed;
            setLoadFailed(failed);
        }
    }, []);

    // Takes a state from the server. A run we saw going finish (or fail) gets a toast; the state we
    // find on load never does.
    const applyState = useCallback((data) => {
        if (!alive.current || !isState(data)) return;
        const before = prevStatus.current;
        prevStatus.current = data.status;
        setJob(data);
        markLoadFailed(false);
        if (before === 'running' && data.status === 'done') {
            const [kind, message] = finishedToast(data);
            toast[kind](message);
        } else if (before === 'running' && data.status === 'error') {
            toast.error(`Library check failed: ${formatErrorMessage(data.error) || 'unknown error'}`);
        }
    }, [markLoadFailed, toast]);

    const pollState = useCallback(async ({ signal } = {}) => {
        try {
            const res = await api.getLibraryAudit(signal, etagRef.current);
            if (!alive.current || signal?.aborted) return;
            if (res.headers?.etag) etagRef.current = res.headers.etag;
            if (res.status === 304) {
                markLoadFailed(false);
                markLoaded();
                return;
            }
            applyState(res.data);
            markLoaded();
        } catch (err) {
            if (!alive.current || isAbortError(err, signal)) return;
            markLoadFailed(true);
            markLoaded();
            throw err;
        }
    }, [applyState, markLoaded, markLoadFailed]);

    // Initial load plus 2 s polling while a run is going. usePoll pauses timers while the tab is
    // hidden, catches up when visible again, backs off 2x up to 60 s on errors, and aborts on unmount.
    const running = job?.status === 'running';
    const { refresh } = usePoll(pollState, { intervalMs: running ? POLL_MS : null, enabled: true });

    const startRun = useCallback(async (options) => {
        setConfirming(false);
        setStarting(true);
        etagRef.current = null;
        try {
            const res = await api.startLibraryAudit(options);
            if (isState(res.data)) applyState(res.data);
            else await refresh();
        } catch (err) {
            const body = err?.response?.data;
            if (err?.response?.status === 409) {
                // Already running (maybe started elsewhere): just follow it.
                toast.info('A library check is already running — following its progress.');
                etagRef.current = null;
                if (isState(body)) applyState(body);
                else await refresh();
            } else {
                toast.error(`Could not start the library check: ${formatErrorMessage(body?.detail ?? body?.message ?? err?.message) || 'unknown error'}`);
            }
        } finally {
            if (alive.current) setStarting(false);
        }
    }, [applyState, refresh, toast]);

    const busy = starting || running;
    const result = running ? null : (job?.result || null);

    const { projects, totals, n, canRepair, canQueue, changes, showQueueLink } = useMemo(() => summarizeResult(result), [result]);

    const progress = job?.progress || {};
    const total = toCount(progress.total);
    const done = total > 0 ? Math.min(toCount(progress.done), total) : toCount(progress.done);
    const pct = total > 0 ? Math.round((done / total) * 100) : 0;

    const openByDefault = projects.length === 1;
    const isOpen = (name) => open[name] ?? openByDefault;
    const toggle = useCallback((name) => (
        setOpen((prev) => ({ ...prev, [name]: !(prev[name] ?? openByDefault) }))
    ), [openByDefault]);
    const setAllOpen = (value) => setOpen(Object.fromEntries(projects.map((p) => [p.name, value])));
    const allOpen = projects.length > 0 && projects.every((p) => isOpen(p.name));

    return (
        <Card
            title="Library translation check"
            subtitle="Looks through every translated episode for untranslated lines, lines that carry another line's translation, and garbled or leftover prompt text. Nothing changes unless you repair."
            actions={(
                <Button
                    size="sm"
                    icon={Search}
                    loading={busy}
                    onClick={() => startRun({ repair: false, requeue: false, misplaced: true })}
                    title="Scan the whole library (read-only)"
                >
                    {running ? `${activityLabel(job.options)}...` : 'Check library'}
                </Button>
            )}
        >
            <div className="space-y-4">
            {running && (
                <div className="space-y-1.5">
                    <div className="flex items-center justify-between gap-3 text-xs font-semibold text-gray-600 dark:text-gray-300">
                        <span className="flex items-center gap-1.5 min-w-0">
                            <Loader2 size={12} className="motion-safe:animate-spin text-purple-500 shrink-0" />
                            <span className="truncate">
                                {progress.project ? `${activityLabel(job.options)} ${progress.project}` : `${activityLabel(job.options)}…`}
                            </span>
                        </span>
                        {total > 0 && <span className="tabular-nums shrink-0">{done} / {total}</span>}
                    </div>
                    <div
                        className="h-2 rounded-full bg-gray-100 dark:bg-gray-900 border border-gray-200 dark:border-gray-800 overflow-hidden"
                        role="progressbar" aria-label={progress.project ? `${activityLabel(job.options)} ${progress.project}` : `${activityLabel(job.options)} progress`} aria-valuemin={0} aria-valuemax={100} aria-valuenow={pct}
                    >
                        <div
                            className={`h-full rounded-full bg-gradient-to-r from-purple-500 to-indigo-500 transition-all duration-500 ${total > 0 ? '' : 'motion-safe:animate-pulse'}`}
                            style={{ width: total > 0 ? `${Math.max(pct, 3)}%` : '100%' }}
                        />
                    </div>
                </div>
            )}

            {!loaded && (
                <div role="status" className="flex items-center gap-2 text-xs text-muted">
                    <Loader2 size={12} className="motion-safe:animate-spin" aria-hidden="true" /> Loading the last result…
                </div>
            )}

            {loaded && loadFailed && !job && (
                <p role="status" className="text-xs text-amber-600 dark:text-amber-400 flex items-center gap-1.5">
                    <AlertTriangle size={13} className="shrink-0" aria-hidden="true" /> Could not load the last library check. You can still start a new one.
                </p>
            )}

            {job?.status === 'error' && (
                <div role="alert" className="flex items-start gap-2 p-3 rounded-xl border border-rose-200 dark:border-rose-900/50 bg-rose-50/60 dark:bg-rose-950/20 text-xs text-rose-700 dark:text-rose-400">
                    <AlertTriangle size={14} className="shrink-0 mt-0.5" aria-hidden="true" />
                    <span>The last library check failed: {formatErrorMessage(job.error) || 'unknown error'}</span>
                </div>
            )}

            {loaded && job && !running && !result && job.status !== 'error' && (
                <p className="text-xs text-muted">
                    {job.status === 'idle'
                        ? 'No library check has been run yet. Press “Check library” to scan every project.'
                        : 'The last library check left no result. Press “Check library” to run it again.'}
                </p>
            )}

            {result && (
                <>
                    <p className="text-[11px] text-muted">
                        {runLabel(job.options)} finished {fmtWhen(job.finished_at)}
                        {fmtTook(job.started_at, job.finished_at) ? ` · took ${fmtTook(job.started_at, job.finished_at)}` : ''}
                        {toCount(totals.projects) ? ` · ${toCount(totals.projects)} project(s)` : ''}
                    </p>

                    <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-5 gap-3">
                        <Stat label="Episodes checked" value={n.checked} />
                        <Stat label="With untranslated lines" value={n.incomplete} tone="orange"
                            title="Translated episodes that still contain English dialogue or untranslated signs and info cards" />
                        <Stat label="With lines on the wrong line" note="Omnisub translations" value={n.misplaced} tone="rose"
                            title="Episodes translated by Omnisub whose lines carry the translation of another line" />
                        <Stat label="Imported mismatches" note="imported subtitles" value={n.imported} tone="gray"
                            title="Imported subtitle files that do not line up with the source (another cut or timing). They are never changed or queued." />
                        <Stat label="With garbled text" value={n.broken} tone="rose"
                            title="Episodes with garbled encoding, leftover prompt text or mixed alphabets" />
                    </div>

                    {changes.text && (
                        <div role="status" className="flex items-start gap-2 p-3 rounded-xl border border-emerald-200 dark:border-emerald-900/50 bg-emerald-50/60 dark:bg-emerald-950/20 text-xs text-emerald-800 dark:text-emerald-300">
                            <CheckCircle2 size={14} className="shrink-0 mt-0.5" aria-hidden="true" />
                            <span>{changes.text}. Run the check again to see what is left.</span>
                        </div>
                    )}

                    {projects.length === 0 ? (
                        !changes.text && (
                            <p role="status" className="flex items-center gap-1.5 text-sm font-semibold text-emerald-600 dark:text-emerald-400">
                                <CheckCircle2 size={16} aria-hidden="true" /> Every translated episode in the library looks complete.
                            </p>
                        )
                    ) : (
                        <div className="space-y-2">
                            <div className="flex items-center justify-between">
                                <h3 className="text-[11px] font-bold text-muted uppercase tracking-wider">
                                    Projects with issues ({projects.length})
                                </h3>
                                {projects.length > 1 && (
                                    <button type="button" onClick={() => setAllOpen(!allOpen)}
                                        className="text-[11px] font-semibold text-indigo-600 dark:text-indigo-400 hover:underline">
                                        {allOpen ? 'Collapse all' : 'Expand all'}
                                    </button>
                                )}
                            </div>
                            {projects.map((p) => (
                                <ProjectGroup key={p.name} project={p} isOpen={isOpen(p.name)} onToggle={toggle} />
                            ))}
                            {n.imported > 0 && (
                                <p className="text-[11px] text-muted">
                                    Imported subtitles that do not match the source are left as they are and never queued; retranslate them in full if needed.
                                </p>
                            )}
                        </div>
                    )}

                    {(canRepair || canQueue || showQueueLink) && (
                        <div className="flex flex-wrap items-center gap-2 pt-1">
                            {canRepair && (
                                <Button
                                    size="sm"
                                    icon={Wrench}
                                    disabled={busy}
                                    onClick={() => startRun({ repair: true, requeue: false, misplaced: true })}
                                    title="Fixes garbled encoding and clears leftover prompt text across the library. Lines with mixed alphabets are left in place. Nothing is queued."
                                >
                                    Repair garbled text
                                </Button>
                            )}
                            {canQueue && (
                                <Button
                                    size="sm"
                                    variant="primary"
                                    icon={Bot}
                                    disabled={busy || confirming}
                                    onClick={() => setConfirming(true)}
                                    title="Repair, clear what needs retranslating (with backups) and queue it for the agent runner"
                                >
                                    Repair &amp; queue fixes
                                </Button>
                            )}
                            {showQueueLink && (
                                <Link to="/activity" className="flex items-center gap-1 text-sm font-semibold text-indigo-600 dark:text-indigo-400 hover:underline">
                                    Open Activity to see the runner <ArrowRight size={14} />
                                </Link>
                            )}
                        </div>
                    )}

                    {confirming && (
                        <div className="p-3 rounded-xl border border-amber-200 dark:border-amber-900/50 bg-amber-50/60 dark:bg-amber-950/20 text-xs space-y-2">
                            <div className="font-bold text-amber-800 dark:text-amber-300 flex items-center gap-1.5">
                                <AlertTriangle size={14} /> Repair and queue fixes for the whole library?
                            </div>
                            <ul className="list-disc pl-5 space-y-0.5 text-amber-900/80 dark:text-amber-200/80">
                                <li>Garbled encoding is repaired in place, without losing any text.</li>
                                <li>
                                    Leftover prompt text, lines on the wrong line and lines with mixed alphabets are cleared so the agent can
                                    retranslate them. The old text is saved in a backup next to each episode.
                                </li>
                                <li>Those lines, plus anything still untranslated, are queued for the agent. The runner picks them up from Activity.</li>
                                <li>Imported subtitles are only repaired for encoding. They are never cleared or queued.</li>
                            </ul>
                            <div className="flex items-center justify-end gap-2">
                                <button type="button" onClick={() => setConfirming(false)}
                                    className="px-3 py-1.5 text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-white rounded-lg">
                                    Cancel
                                </button>
                                <button type="button" onClick={() => startRun({ repair: true, requeue: true, misplaced: true })} disabled={busy}
                                    className="px-3 py-1.5 font-bold text-white bg-purple-600 hover:bg-purple-700 rounded-lg disabled:opacity-50">
                                    Yes, repair &amp; queue
                                </button>
                            </div>
                        </div>
                    )}
                </>
            )}
            </div>
        </Card>
    );
};

export default LibraryTranslationCheck;
