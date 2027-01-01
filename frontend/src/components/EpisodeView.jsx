import React, { useState, useEffect, useMemo, useCallback } from 'react';
import { useParams, Link, useNavigate } from 'react-router-dom';
import { api } from '../api';
import { useDocumentTitle } from '../hooks/useDocumentTitle';
import EditorView from './EditorView';
import { Languages, Loader2, RotateCcw, Sparkles, Trash2, Wand2, Clock } from 'lucide-react';
import { isLiveInSnapshot, useJobActions, useJobSelector } from '../context/JobContext';
import { useToast } from '../context/ToastContext';
import { useDialogs } from '../context/DialogContext';
import TermHarvestModal from './TermHarvestModal';
import { Button, ConfirmDialog, Notice, OverflowMenu, PageHeader, ProgressBar, StatusChip } from './ui';
import { errorText, useEpisodeQueue, useTranslate, useTranslationEngine } from '../hooks/useTranslate';
import { usePoll } from '../hooks/usePoll';
import { useUnsavedChangesGuard } from '../hooks/useUnsavedChangesGuard';
import { NO_SUPPRESSED_TERMS } from './glossary/useGlossaryState';

const LANG_MAP = {
    "Greek": "el", "English": "en", "Spanish": "es", "French": "fr",
    "German": "de", "Italian": "it", "Portuguese": "pt", "Russian": "ru",
    "Japanese": "ja", "Korean": "ko", "Chinese": "zh"
};
const getLangCode = (langName) => LANG_MAP[langName] || "en";

const isTranslatableLine = (item) => item.translatable !== false && item._ass?.translatable !== false;

const isMissingLine = (item) => !item.translated && isTranslatableLine(item);

// The cues in which `data` differs from `from`, when it came from it by edits of one cue each; null otherwise.
// React may batch a few edits into one render, so the patches are followed back.
const MAX_PATCH_STEPS = 16;
const patchedCues = (patches, data, from) => {
    const indices = [];
    let at = data;
    for (let step = 0; step < MAX_PATCH_STEPS; step++) {
        const patch = at ? patches.get(at) : undefined;
        if (!patch) return null;
        if (!indices.includes(patch.index)) indices.push(patch.index);
        if (patch.base === from) return indices;
        at = patch.base;
    }
    return null;
};

const COMPLETED_JOB_TYPES = [
    'translate_episode',
    'batch_translate',
    'auto_translate',
    'pipeline',
    'retranslate_compare',
    'retranslate_invalidated',
];

const isRunningEpisodeJob = (job, projectName, episodeName) =>
    Boolean(job)
    && job.status === 'running'
    && job.type === 'translate_episode'
    && (job.metadata?.projectId ?? job.project_name) === projectName
    && (job.metadata?.episodeName ?? job.episode_name) === episodeName;

const sameCompletedJob = (a, b) => {
    if (a === b) return true;
    if (!a || !b) return false;
    return a.id === b.id && a.status === b.status;
};

const sameRunningEpisodeJob = (a, b) => {
    if (a === b) return true;
    if (!a || !b) return false;
    return a.id === b.id
        && a.status === b.status
        && a.progress === b.progress
        && a.message === b.message;
};

const EpisodeJobMonitor = React.memo(function EpisodeJobMonitor({
    projectName,
    episodeName,
    addJobRef,
    onCompletedJob,
    onActiveJobRunningChange,
    pollLive,
}) {
    const { addJob } = useJobActions();
    addJobRef.current = addJob;

    // Watch for completed translation jobs (model engine) of this project: one of this episode, or one
    // that names no episode (a project-wide run).
    const completedJob = useJobSelector((state) => {
        const jobs = Object.values(state.activeJobs || {});
        return jobs.find((job) => {
            if (!job || job.status !== 'completed' || !COMPLETED_JOB_TYPES.includes(job.type)) return false;
            if ((job.metadata?.projectId ?? job.project_name) !== projectName) return false;
            const jobEpisode = job.metadata?.episodeName ?? job.episode_name;
            return !jobEpisode || jobEpisode === episodeName;
        }) ?? null;
    }, sameCompletedJob);

    useEffect(() => {
        if (completedJob) {
            onCompletedJob(completedJob);
        }
    }, [completedJob, onCompletedJob]);

    // Live View Polling: reload progressively while the server lists work on THIS episode (a job or a
    // running queue row whose project and episode both match).
    const isTranslating = useJobSelector((state) => isLiveInSnapshot(state.snapshot, projectName, episodeName));
    usePoll(pollLive, { intervalMs: 3000, enabled: isTranslating });

    const hasActiveJob = useJobSelector((state) =>
        Object.values(state.activeJobs || {}).some((job) => isRunningEpisodeJob(job, projectName, episodeName))
    );

    useEffect(() => {
        onActiveJobRunningChange(hasActiveJob);
        return () => onActiveJobRunningChange(false);
    }, [hasActiveJob, onActiveJobRunningChange]);

    return null;
});

const EpisodeJobHeader = React.memo(function EpisodeJobHeader({
    projectName,
    episodeName,
    project,
    subtitle,
    queueEntry,
    complete,
    hasTranslation,
    isAssFormat,
    processing,
    queueing,
    notice,
    clearNotice,
    targetLanguages,
    selectedLang,
    onSelectLang,
    onSwitchEpisode,
    onStartTranslate,
    onSetConfirm,
    onApplyFixes,
    onOpenHarvestModal,
}) {
    const activeJob = useJobSelector(
        (state) => Object.values(state.activeJobs || {}).find((job) => isRunningEpisodeJob(job, projectName, episodeName)) ?? null,
        sameRunningEpisodeJob
    );
    const running = !!activeJob || queueEntry?.phase === 'running';
    const runProgress = activeJob ? activeJob.progress : queueEntry?.progress;
    const busy = processing || running || queueing;

    return (
        <div className="shrink-0 border-b border-gray-200 bg-white px-4 pb-1 pt-4 dark:border-gray-750 dark:bg-gray-850 sm:px-6 [&>header]:mb-3">
            <PageHeader
                breadcrumb={[
                    { label: 'Library', to: '/' },
                    { label: project?.name || projectName, to: `/project/${encodeURIComponent(projectName)}` },
                    { label: episodeName },
                ]}
                title={episodeName}
                subtitle={subtitle}
                actions={(
                    <>
                        {queueEntry && !activeJob ? (
                            <StatusChip tone={queueEntry.phase === 'queued' ? 'info' : 'accent'} icon={queueEntry.phase === 'queued' ? Clock : Loader2}
                                spinning={queueEntry.phase !== 'queued'}
                                className="px-3 py-1.5 text-sm">
                                {queueEntry.phase === 'running' ? 'Translating…' : queueEntry.phase === 'extracting' ? 'Extracting the subtitle…' : 'Queued'}
                            </StatusChip>
                        ) : complete ? (
                            <Button icon={RotateCcw} disabled={busy} onClick={() => onSetConfirm('retranslate')}>Retranslate</Button>
                        ) : (
                            <Button variant="primary" icon={Languages} disabled={busy} loading={queueing} onClick={() => onStartTranslate(false)}
                                title={hasTranslation ? 'Translate the lines that are still missing' : undefined}>
                                Translate
                            </Button>
                        )}
                        <OverflowMenu items={[
                            { label: 'Fix source with SubtitleEdit', icon: Wand2, disabled: busy, hidden: isAssFormat, onClick: () => onApplyFixes('source') },
                            { label: 'Fix translation with SubtitleEdit', icon: Wand2, hidden: !hasTranslation || isAssFormat, disabled: busy, onClick: () => onApplyFixes('target') },
                            { label: 'Find terms in this episode', icon: Sparkles, disabled: busy, onClick: onOpenHarvestModal },
                            { label: 'Delete translation', icon: Trash2, danger: true, hidden: !hasTranslation, disabled: busy, onClick: () => onSetConfirm('clear') },
                        ]} />
                    </>
                )}
            >
                {(project?.episodes?.length > 1 || targetLanguages.length > 1) && (
                    <div className="flex flex-wrap items-center gap-3 text-sm text-gray-600 dark:text-gray-300">
                        {project?.episodes?.length > 1 && (
                            <label className="flex items-center gap-2">
                                Episode
                                <select value={episodeName} onChange={(e) => onSwitchEpisode(e.target.value)}
                                    className="rounded-lg border border-gray-250 bg-white px-2 py-1 text-sm dark:border-gray-700 dark:bg-gray-900">
                                    {project.episodes.map(ep => {
                                        const epN = typeof ep === 'string' ? ep : ep.name;
                                        return <option key={epN} value={epN}>{epN}</option>;
                                    })}
                                </select>
                            </label>
                        )}
                        {targetLanguages.length > 1 && (
                            <label className="flex items-center gap-2">
                                Language
                                <select value={selectedLang} onChange={(e) => onSelectLang(e.target.value)}
                                    className="rounded-lg border border-gray-250 bg-white px-2 py-1 text-sm dark:border-gray-700 dark:bg-gray-900">
                                    {targetLanguages.map(lang => <option key={lang} value={lang}>{lang}</option>)}
                                </select>
                            </label>
                        )}
                    </div>
                )}
            </PageHeader>

            {(running || notice) && (
                <div className="mb-3 space-y-2">
                    {running && (
                        <div className="space-y-1" role="status">
                            <div className="flex justify-between text-xs text-gray-600 dark:text-gray-300">
                                <span>{activeJob?.message || 'Translating this episode…'}</span>
                                {runProgress != null && <span className="tabular-nums">{Math.round(runProgress)}%</span>}
                            </div>
                            <ProgressBar value={runProgress ?? 0} label={activeJob?.message || 'Episode translation progress'} />
                        </div>
                    )}
                    {notice && (
                        <Notice tone={notice.tone} title={notice.text}
                            actions={(
                                <>
                                    {notice.activity && <Link to="/activity" className="text-sm font-medium underline">Open Activity</Link>}
                                    <button type="button" onClick={clearNotice} className="text-sm underline opacity-80 hover:opacity-100">Dismiss</button>
                                </>
                            )} />
                    )}
                </div>
            )}
        </div>
    );
});

const EpisodeView = () => {
    const { projectName, episodeName } = useParams();
    const navigate = useNavigate();
    const toast = useToast();
    const { confirm: ask } = useDialogs();   // `confirm` is this page's own dialog state
    const [data, setData] = useState([]);
    const [project, setProject] = useState(null);
    useDocumentTitle(episodeName ? `${episodeName} · ${project?.name || projectName}` : (project?.name || projectName));
    const [glossary, setGlossary] = useState({ terms: [] });
    const [loading, setLoading] = useState(true);
    const [processing, setProcessing] = useState(false);
    const [activeJobRunning, setActiveJobRunning] = useState(false);
    const [episodeMetadata, setEpisodeMetadata] = useState(null);
    const [dirty, setDirty] = useState(false);
    const [harvestModalOpen, setHarvestModalOpen] = useState(false);
    const [confirm, setConfirm] = useState(null); // 'retranslate' | 'clear'
    const dirtyRef = React.useRef(false);
    dirtyRef.current = dirty;
    const loadingRef = React.useRef(true);
    loadingRef.current = loading;
    const handledJobsRef = React.useRef(new Set());
    const addJobRef = React.useRef(null);
    const addJobStable = useCallback((...args) => addJobRef.current?.(...args), []);
    // ETag from the last successful GET (docs/PLAN_structural_polish.md, Part A)
    // — the 3s live-view poll below sends it back as If-None-Match so an
    // unchanged episode short-circuits to a 304 instead of re-transferring the
    // whole (potentially thousands-of-lines) payload.
    const etagRef = React.useRef(null);
    // Each loadData call takes the next generation; only the latest one may write its answer, so a late
    // response (an earlier load, a poll that started before a full reload) is dropped.
    const loadGenRef = React.useRef(0);
    // Full ("authoritative") loads in flight; a background poll does not start while one runs.
    const fullLoadsRef = React.useRef(0);
    // Bumped on every edit, so a background poll that was in flight while the user typed is dropped.
    const editGenRef = React.useRef(0);
    // Coalesce overlapping silent reloads (e.g. omnisub:agent-submitted + useEpisodeQueue onSettled)
    // and ensure internal silent fetches abort cleanly on episode switch or unmount.
    const silentInFlightRef = React.useRef(null);
    const silentAbortRef = React.useRef(null);
    const pendingSilentRef = React.useRef(false);
    const lastSilentUpdatedAtRef = React.useRef(0);

    const [selectedLang, setSelectedLang] = useState('');

    const primaryLang = project?.target_language || "English";
    const extraLangs = project?.target_languages;
    const targetLanguages = useMemo(
        () => Array.from(new Set([primaryLang, ...(extraLangs || [])])).filter(Boolean),
        [primaryLang, extraLangs]
    );

    useEffect(() => {
        if (primaryLang) {
            setSelectedLang(primaryLang);
        }
    }, [primaryLang]);

    const activeLangCode = getLangCode(selectedLang || primaryLang);
    const primaryLangCode = getLangCode(primaryLang);

    const projectionCacheRef = React.useRef({
        activeLangCode: null,
        primaryLangCode: null,
        map: new WeakMap(),
    });
    // Which cue a new `data` array differs in from the one it was made of: array -> { base, index }.
    const cuePatchesRef = React.useRef(new WeakMap());
    const projectionRef = React.useRef(null);   // the last projection, which an edit of one cue continues

    const { editorData, editorChange, hasTranslation, missingLines } = useMemo(() => {
        const previous = projectionRef.current;
        const sameView = previous !== null
            && previous.activeLangCode === activeLangCode
            && previous.primaryLangCode === primaryLangCode;
        if (sameView && previous.data === data) return previous;
        if (
            projectionCacheRef.current.activeLangCode !== activeLangCode ||
            projectionCacheRef.current.primaryLangCode !== primaryLangCode
        ) {
            projectionCacheRef.current = {
                activeLangCode,
                primaryLangCode,
                map: new WeakMap(),
            };
        }
        const cache = projectionCacheRef.current.map;
        const source = data || [];
        const project = (item) => {
            const resolvedText = item.translations?.[activeLangCode] || (activeLangCode === primaryLangCode ? item.translated : '') || '';
            if (item.translated === resolvedText) return item;
            const cached = cache.get(item);
            if (cached && cached.translated === resolvedText) return cached;
            const projectedItem = { ...item, translated: resolvedText };
            cache.set(item, projectedItem);
            return projectedItem;
        };
        const remember = (projectedList, translatedCount, missingCount, change) => {
            projectionRef.current = {
                data,
                activeLangCode,
                primaryLangCode,
                editorData: projectedList,
                editorChange: change,   // tells EditorView where to look, so it does not compare every cue
                translatedCount,
                hasTranslation: translatedCount > 0,
                missingLines: missingCount,
            };
            return projectionRef.current;
        };

        // Typing changes one cue at a time: project that one and adjust the counts.
        const indices = sameView ? patchedCues(cuePatchesRef.current, data, previous.data) : null;
        if (indices) {
            const projectedList = previous.editorData.slice();
            let { translatedCount, missingLines: missingCount } = previous;
            for (const i of indices) {
                const before = projectedList[i];
                const after = project(source[i]);
                projectedList[i] = after;
                translatedCount += (after.translated ? 1 : 0) - (before.translated ? 1 : 0);
                missingCount += (isMissingLine(after) ? 1 : 0) - (isMissingLine(before) ? 1 : 0);
            }
            return remember(projectedList, translatedCount, missingCount,
                { base: previous.editorData, data: projectedList, indices });
        }

        // Everything else (a load, another language, a shift of many lines) projects every cue.
        const projectedList = new Array(source.length);
        let translatedCount = 0;
        let missingCount = 0;
        for (let i = 0; i < source.length; i++) {
            const projectedItem = project(source[i]);
            projectedList[i] = projectedItem;
            if (projectedItem.translated) translatedCount++;
            else if (isMissingLine(projectedItem)) missingCount++;
        }
        return remember(projectedList, translatedCount, missingCount, null);
    }, [data, activeLangCode, primaryLangCode]);

    // Once projected, a patch is no longer needed; kept, it would hold on to every earlier version of the episode.
    useEffect(() => { if (data) cuePatchesRef.current.delete(data); }, [data]);

    // The latest values the stable handlers below read (they must not change identity on every render,
    // or every memoised SubtitleRow re-renders on each keystroke).
    const liveRef = React.useRef({});
    liveRef.current = { data, editorData, selectedLang, primaryLang, activeLangCode, primaryLangCode };

    const handleEditorDataUpdate = useCallback((updatedEditorData) => {
        const { editorData: prevEditorData, activeLangCode, primaryLangCode } = liveRef.current;
        editGenRef.current += 1;
        setData(prev => (prev || []).map((item, idx) => {
            const updatedItem = (updatedEditorData && updatedEditorData[idx]) || {};
            const prevEditorItem = prevEditorData && prevEditorData[idx];
            if (updatedItem === item || (prevEditorItem != null && updatedItem === prevEditorItem)) {
                return item;
            }

            const nextTranslated = updatedItem.translated ?? '';
            const currentTranslated = item.translations?.[activeLangCode] || (activeLangCode === primaryLangCode ? item.translated : '') || '';
            const nextPreviousTranslated = updatedItem.previous_translated !== undefined ? updatedItem.previous_translated : item.previous_translated;
            if (
                nextTranslated === currentTranslated &&
                updatedItem.is_edited === item.is_edited &&
                updatedItem.update_tm === item.update_tm &&
                updatedItem.needs_review === item.needs_review &&
                updatedItem.review_issues === item.review_issues &&
                updatedItem.review_scores === item.review_scores &&
                nextPreviousTranslated === item.previous_translated
            ) {
                return item;
            }

            const translations = { ...(item.translations || {}) };
            translations[activeLangCode] = nextTranslated;

            const mapped = {
                ...item,
                translations,
                is_edited: updatedItem.is_edited,
                update_tm: updatedItem.update_tm,
                needs_review: updatedItem.needs_review,
                review_issues: updatedItem.review_issues,
                review_scores: updatedItem.review_scores,
                previous_translated: nextPreviousTranslated,
            };

            if (activeLangCode === primaryLangCode) {
                mapped.translated = nextTranslated;
            }
            return mapped;
        }));
        setDirty(true);
    }, []);

    const handlePatchCue = useCallback((cueIndex, patch) => {
        if (typeof cueIndex !== 'number' || cueIndex < 0 || !patch) return;
        const { activeLangCode, primaryLangCode } = liveRef.current;
        editGenRef.current += 1;
        setData(prev => {
            if (!prev || cueIndex >= prev.length) return prev;
            const item = prev[cueIndex];
            if (!item) return prev;

            const hasTranslatedPatch = Object.prototype.hasOwnProperty.call(patch, 'translated');
            const currentTranslated = item.translations?.[activeLangCode] || (activeLangCode === primaryLangCode ? item.translated : '') || '';
            const nextTranslated = hasTranslatedPatch ? (patch.translated ?? '') : currentTranslated;

            const mapped = { ...item };
            let changed = false;

            if (hasTranslatedPatch && nextTranslated !== currentTranslated) {
                mapped.translations = { ...(item.translations || {}), [activeLangCode]: nextTranslated };
                if (activeLangCode === primaryLangCode) {
                    mapped.translated = nextTranslated;
                }
                changed = true;
            }

            const patchKeys = ['is_edited', 'review_note', 'update_tm', 'needs_review', 'review_issues', 'review_scores', 'previous_translated'];
            for (let i = 0; i < patchKeys.length; i++) {
                const key = patchKeys[i];
                if (Object.prototype.hasOwnProperty.call(patch, key) && item[key] !== patch[key]) {
                    mapped[key] = patch[key];
                    changed = true;
                }
            }

            if (!changed) return prev;
            const next = prev.slice();
            next[cueIndex] = mapped;
            cuePatchesRef.current.set(next, { base: prev, index: cueIndex });
            return next;
        });
        setDirty(true);
    }, []);

    // Guard page unload when unsaved changes exist
    useEffect(() => {
        const handleBeforeUnload = (e) => {
            if (dirty) {
                e.preventDefault();
                e.returnValue = '';
            }
        };
        window.addEventListener('beforeunload', handleBeforeUnload);
        return () => window.removeEventListener('beforeunload', handleBeforeUnload);
    }, [dirty]);

    const askToLeave = useCallback(({ samePage }) => samePage || ask({
        title: 'Discard your changes?', message: `The edits in ${episodeName} are not saved yet.`,
        confirmLabel: 'Discard and leave', cancelLabel: 'Keep editing', danger: true,
    }), [ask, episodeName]);
    useUnsavedChangesGuard(dirty, askToLeave);

    const handleSwitchEpisode = useCallback(async (targetEp) => {
        if (!targetEp || targetEp === episodeName) return;
        if (dirtyRef.current && !(await ask({
            title: 'Discard your changes?', message: `The edits in ${episodeName} are not saved yet.`,
            confirmLabel: 'Discard and switch', cancelLabel: 'Keep editing', danger: true,
        }))) {
            return;
        }
        navigate(`/project/${encodeURIComponent(projectName)}/episode/${encodeURIComponent(targetEp)}`);
    }, [episodeName, projectName, ask, navigate]);

    // silent: no full-page spinner. authoritative (default: !silent): the answer replaces the editor even
    // if the user typed meanwhile and clears "unsaved changes" (an explicit reload, after a delete or a
    // fix); otherwise it is a background refresh: it sends the ETag (an unchanged episode answers 304),
    // skips refetching the project, does not start while a full load runs, is dropped if the user edited
    // while it was in flight, and never clears "unsaved changes".
    const loadData = useCallback(async (silent = false, { authoritative = !silent, signal = undefined, rethrow = false } = {}) => {
        if (!episodeName || !projectName) {
            console.error("Missing projectName or episodeName");
            if (!silent) setLoading(false);
            return;
        }
        const SILENT_COALESCE_MS = 500;
        if (!authoritative) {
            if (fullLoadsRef.current > 0) return;
            if (silentInFlightRef.current) {
                if (Date.now() - silentInFlightRef.current.startedAt >= SILENT_COALESCE_MS) {
                    pendingSilentRef.current = true;
                }
                return silentInFlightRef.current.promise;
            }
            if (!rethrow && lastSilentUpdatedAtRef.current > 0 && Date.now() - lastSilentUpdatedAtRef.current < SILENT_COALESCE_MS) {
                return;
            }
        } else {
            pendingSilentRef.current = false;
            silentAbortRef.current?.abort();
            silentAbortRef.current = null;
        }

        const gen = ++loadGenRef.current;
        const editGen = editGenRef.current;
        const ownController = (!authoritative && !signal && typeof AbortController === 'function')
            ? new AbortController()
            : null;
        if (ownController) {
            silentAbortRef.current?.abort();
            silentAbortRef.current = ownController;
        }
        const effectiveSignal = signal || ownController?.signal;
        const isCurrent = () => gen === loadGenRef.current && (authoritative || editGen === editGenRef.current);
        if (authoritative) fullLoadsRef.current += 1;

        let shouldRerunSilent = false;
        const silentEntry = !authoritative ? { gen, promise: null, startedAt: Date.now() } : null;
        if (silentEntry) {
            silentInFlightRef.current = silentEntry;
        }
        const run = (async () => {
            try {
                if (!silent) setLoading(true);
                let epRes;
                let projRes = null;
                if (authoritative) {
                    [epRes, projRes] = await Promise.all([
                        api.getEpisode(projectName, episodeName, null, effectiveSignal),
                        api.getProject(projectName, effectiveSignal)
                    ]);
                } else {
                    epRes = await api.getEpisode(projectName, episodeName, etagRef.current, effectiveSignal);
                }
                if (!isCurrent() || effectiveSignal?.aborted) return;
                if (projRes) {
                    setProject(projRes.data);
                    setGlossary(projRes.data.glossary || { terms: [] });
                }
                if (epRes.status !== 304) {
                    etagRef.current = epRes.headers?.etag || null;
                    const epData = Array.isArray(epRes.data?.data)
                        ? epRes.data.data
                        : (Array.isArray(epRes.data) ? epRes.data : []);
                    setData(epData);
                    setEpisodeMetadata(epRes.data?.metadata || null);
                    if (authoritative) setDirty(false);
                    else lastSilentUpdatedAtRef.current = Date.now();
                }
            } catch (err) {
                const canceled = effectiveSignal?.aborted || err?.code === 'ERR_CANCELED' || err?.name === 'CanceledError' || err?.name === 'AbortError';
                if (!canceled) {
                    console.error("Failed to load episode data", err);
                    if (rethrow) throw err;
                }
            } finally {
                if (authoritative) fullLoadsRef.current -= 1;
                if (ownController && silentAbortRef.current === ownController) {
                    silentAbortRef.current = null;
                }
                if (silentEntry && silentInFlightRef.current === silentEntry) {
                    silentInFlightRef.current = null;
                    if (pendingSilentRef.current) {
                        pendingSilentRef.current = false;
                        if (!effectiveSignal?.aborted && gen === loadGenRef.current && !dirtyRef.current && fullLoadsRef.current === 0) {
                            shouldRerunSilent = true;
                        }
                    }
                }
                // The latest load ends the spinner; an older one only when nothing else is loading.
                if (!effectiveSignal?.aborted && (gen === loadGenRef.current || (!silent && fullLoadsRef.current === 0))) setLoading(false);
            }
        })();

        if (silentEntry) {
            silentEntry.promise = run;
        }
        await run;
        if (shouldRerunSilent) {
            lastSilentUpdatedAtRef.current = 0;
            return loadData(true);
        }
        return undefined;
    }, [projectName, episodeName]);

    useEffect(() => {
        etagRef.current = null; // switching episodes — the old ETag doesn't apply
        lastSilentUpdatedAtRef.current = 0;
        pendingSilentRef.current = false;
        const controller = typeof AbortController === 'function' ? new AbortController() : null;
        loadData(false, { signal: controller?.signal });
        return () => {
            loadGenRef.current += 1;
            controller?.abort();
            silentAbortRef.current?.abort();
            silentAbortRef.current = null;
            silentInFlightRef.current = null;
            pendingSilentRef.current = false;
        };
    }, [loadData]);

    const handleCompletedJob = useCallback((completedJob) => {
        if (completedJob && !handledJobsRef.current.has(completedJob.id)) {
            if (!dirtyRef.current) {
                etagRef.current = null;
                loadData();
            } else {
                toast.info("Translation finished. Save your changes to load the new translation.");
            }
            handledJobsRef.current.add(completedJob.id);
        }
    }, [loadData, toast]);

    const pollLive = useCallback(async ({ signal }) => {
        // Silent reload; nothing while initial load is pending, the tab is hidden, or the user has unsaved edits.
        if (loadingRef.current) return;
        if (typeof document !== 'undefined' && document.hidden) return;
        if (dirtyRef.current) return;
        await loadData(true, { signal, rethrow: true });
    }, [loadData]);

    const pendingEventRefreshRef = React.useRef(false);

    // Live update on agent task submission or disk sync completion
    useEffect(() => {
        pendingEventRefreshRef.current = false;
        const handleRefresh = (e) => {
            const detail = e?.detail || {};
            if (
                (!detail.project_name || detail.project_name.toLowerCase() === projectName.toLowerCase()) &&
                (!detail.episode_name || detail.episode_name.toLowerCase() === episodeName.toLowerCase())
            ) {
                if (dirtyRef.current) return;
                if (typeof document !== 'undefined' && document.hidden) {
                    pendingEventRefreshRef.current = true;
                    return;
                }
                loadData(true);
            }
        };
        const handleVisibilityChange = () => {
            if (typeof document !== 'undefined' && !document.hidden && pendingEventRefreshRef.current) {
                pendingEventRefreshRef.current = false;
                if (!dirtyRef.current) loadData(true);
            }
        };
        window.addEventListener('omnisub:agent-submitted', handleRefresh);
        window.addEventListener('omnisub:sync-completed', handleRefresh);
        document.addEventListener('visibilitychange', handleVisibilityChange);
        return () => {
            pendingEventRefreshRef.current = false;
            window.removeEventListener('omnisub:agent-submitted', handleRefresh);
            window.removeEventListener('omnisub:sync-completed', handleRefresh);
            document.removeEventListener('visibilitychange', handleVisibilityChange);
        };
    }, [projectName, episodeName, loadData]);

    // The runner / worker state of this episode, and the one translate action shared with the project page.
    const engine = useTranslationEngine();
    const { translate, busy: queueing, notice, clearNotice } = useTranslate({ projectName, engine, toast, addJob: addJobStable });
    const { active: queue, refresh: refreshQueue } = useEpisodeQueue(projectName, (settledNames) => {
        if (dirtyRef.current) return;
        const target = String(episodeName || '').toLowerCase();
        const includesCurrent = Array.isArray(settledNames)
            && settledNames.some(name => String(name || '').toLowerCase() === target);
        if (includesCurrent) {
            etagRef.current = null;
            loadData(true);
        }
    });
    const queueEntry = queue.get(episodeName);

    const handleUpdateTermsInScenes = useCallback(async (selectedTermsArray) => {
        try {
            const res = await api.fixConsistency(projectName, selectedTermsArray);
            if (res.data?.job_id) {
                addJobStable(res.data.job_id, 'retranslate_invalidated', `Updating scenes with specific glossary terms...`, {
                    projectId: projectName,
                    episodeName: episodeName,
                    link: `/project/${encodeURIComponent(projectName)}`
                });
                toast.info(`Updating scenes with selected terms...`);
            }
        } catch (err) {
            console.error('Failed to update scenes', err);
            toast.error(errorText(err, 'Could not update the scenes.'));
        }
    }, [projectName, episodeName, addJobStable, toast]);

    const startTranslate = useCallback(async (retranslate) => {
        const result = await translate([episodeName], { retranslate });
        if (result) refreshQueue();
    }, [translate, episodeName, refreshQueue]);

    const handleOpenHarvestModal = useCallback(() => {
        setHarvestModalOpen(true);
    }, []);

    const handleApplyFixes = useCallback(async (track) => {
        const currentSelectedLang = liveRef.current.selectedLang;
        const isSource = track === 'source';
        const label = isSource ? 'source' : `${currentSelectedLang} translation`;
        const msg = isSource
            ? 'SubtitleEdit fixes common errors and splits long lines in the English source, then Omnisub reads it back. '
            + 'Long lines may become two; translations of unchanged lines are kept and split lines are flagged for review. '
            + 'Best done before translating.'
            : `SubtitleEdit fixes common errors and splits long lines in the ${currentSelectedLang} translation, then Omnisub reads it `
            + 'back and writes the subtitle file again. Best done as a last polish after translating.';
        const ok = await ask({
            title: `Apply SubtitleEdit fixes to the ${isSource ? 'source' : 'translation'}?`,
            message: msg,
            detail: dirtyRef.current ? <p className="font-medium text-amber-700 dark:text-amber-400">Your unsaved edits are discarded when the fixed file is read back.</p> : null,
            confirmLabel: 'Apply fixes',
        });
        if (!ok) return;

        setProcessing(true);
        try {
            const res = await api.applyCommonFixes(projectName, episodeName, track, isSource ? null : currentSelectedLang);
            const s = res.data?.stats || {};
            const delta = (s.after ?? 0) - (s.before ?? 0);
            const deltaMsg = delta === 0
                ? 'line count unchanged'
                : delta > 0 ? `+${delta} line${delta !== 1 ? 's' : ''}` : `${delta} line${delta !== -1 ? 's' : ''}`;
            toast.success(`Applied SubtitleEdit fixes to ${label}: ${s.before ?? '?'} → ${s.after ?? '?'} (${deltaMsg})`);
            if (res.data?.etag) {
                etagRef.current = res.data.etag;
            } else {
                etagRef.current = null;
            }
            await loadData();
        } catch (err) {
            console.error('Failed to apply SubtitleEdit fixes', err);
            toast.error(errorText(err, 'Could not apply the SubtitleEdit fixes.'));
        } finally {
            setProcessing(false);
        }
    }, [projectName, episodeName, ask, toast, loadData]);

    const handleClear = async (deleteDiskFile) => {
        setConfirm(null);
        try {
            await api.deleteEpisodeTranslation(projectName, episodeName, deleteDiskFile);
            toast.success('Translation deleted.');
            loadData();
        } catch (err) {
            console.error('Failed to clear translation', err);
            toast.error(errorText(err, 'Could not delete the translation.'));
        }
    };

    // One line again through the runner's agent (10-30 s). The server stores the line and re-exports the
    // file; only that line is merged into what is on screen, so unsaved edits elsewhere stay untouched.
    const handleRetranslateLine = useCallback(async (idx) => {
        const { selectedLang, primaryLang, activeLangCode, primaryLangCode } = liveRef.current;
        try {
            const res = await api.retranslateLine(projectName, episodeName, idx, selectedLang && selectedLang !== primaryLang ? selectedLang : null);
            const text = res.data?.translated ?? '';
            if (res.data?.etag) etagRef.current = res.data.etag;
            setData(prev => {
                const item = prev[idx];
                if (!item) return prev;
                const cue = { ...item, translations: { ...(item.translations || {}), [activeLangCode]: text } };
                if (activeLangCode === primaryLangCode) {
                    cue.translated = text;
                    cue.previous_translated = res.data?.previous_translated ?? item.previous_translated;
                }
                const next = prev.slice();
                next[idx] = cue;
                cuePatchesRef.current.set(next, { base: prev, index: idx });
                return next;
            });
            toast.success(`Line ${idx + 1} translated again. Revert brings the old text back.`);
        } catch (err) {
            console.error('Failed to retranslate line', err);
            toast.error(errorText(err, 'The line could not be translated again.'));
        }
    }, [projectName, episodeName, toast]);

    // Saves with If-Match (the ETag of the copy being edited) so a change made meanwhile by a translation,
    // another tab or the agent is not overwritten silently: the server answers 409, the edits stay on
    // screen and the conflict dialog offers Overwrite (If-Match: *) or Reload.
    const handleSave = useCallback(async (updatedData = null, { force = false } = {}) => {
        const { data, selectedLang, primaryLang } = liveRef.current;
        const payload = updatedData || data;
        const editGen = editGenRef.current;
        const lang = selectedLang && selectedLang !== primaryLang ? selectedLang : null;
        setProcessing(true);
        try {
            const res = await api.saveEpisode(projectName, episodeName, payload, { lang, etag: force ? '*' : etagRef.current });
            const newEtag = res.data?.etag || res.headers?.etag;
            if (newEtag) etagRef.current = newEtag;
            const exportedPath = res.data?.exported_path;
            if (exportedPath) {
                const filename = exportedPath.split(/[\\/]/).pop();
                toast.success(`Saved & exported to media folder (${filename})`);
            } else {
                toast.success('Subtitle changes saved.');
            }
            // Edits typed while the save was in flight are not in it: they stay "unsaved".
            if (editGenRef.current === editGen) setDirty(false);
            if (!newEtag) loadData(true);
            return true;
        } catch (err) {
            if (err?.response?.status === 409) {
                setConfirm('conflict');
            } else {
                console.error('Failed to save episode data', err);
                toast.error(errorText(err, 'Could not save the subtitle changes.'));
            }
            return false;
        } finally {
            setProcessing(false);
        }
    }, [projectName, episodeName, toast, loadData]);

    // Returns true when saved, so the glossary editor only drops its unsaved state on success.
    const handleUpdateGlossary = useCallback(async (newGlossary, globalSave = false, suppressedTerms = null) => {
        try {
            await api.updateGlossary(projectName, newGlossary, globalSave, suppressedTerms);
            // Reload project data to reflect resolved inherited settings
            const projRes = await api.getProject(projectName);
            setProject(projRes.data);
            setGlossary(projRes.data.glossary || { terms: [] });
            toast.success('Glossary saved.');
            return true;
        } catch (err) {
            console.error('Failed to save glossary', err);
            toast.error(errorText(err, 'Could not save the glossary.'));
            return false;
        }
    }, [projectName, toast]);

    const handleDeleteLines = useCallback(async (indexes) => {
        if (dirtyRef.current) {
            const saved = await handleSave();
            if (!saved) return;
        }
        setProcessing(true);
        try {
            const res = await api.deleteLines(projectName, episodeName, indexes);
            const n = res.data?.deleted ?? indexes.length;
            if (res.data?.exported_path) {
                toast.success(`Deleted ${n} line${n !== 1 ? 's' : ''} — exported subtitle updated`);
            } else {
                toast.success(`Deleted ${n} line${n !== 1 ? 's' : ''}`);
            }
            // The line indexes moved: the server copy replaces the editor (no ETag, so never a 304).
            await loadData(true, { authoritative: true });
        } catch (err) {
            console.error('Failed to delete lines', err);
            toast.error(errorText(err, 'Could not delete the lines.'));
        } finally {
            setProcessing(false);
        }
    }, [projectName, episodeName, toast, loadData, handleSave]);

    const handleExportToPath = useCallback(async () => {
        // The server writes its stored copy: save first, and write nothing when that fails.
        if (dirtyRef.current && !(await handleSave())) return;
        setProcessing(true);
        try {
            const res = await api.exportToPath(projectName, episodeName);
            const filename = (res.data?.path || '').split(/[\\/]/).pop();
            toast.success(filename ? `Exported ${filename} next to media file` : 'Exported next to media file');
        } catch (err) {
            console.error('Failed to export to media path', err);
            toast.error(errorText(err, 'Could not export next to the video.'));
        } finally {
            setProcessing(false);
        }
    }, [projectName, episodeName, toast, handleSave]);

    const running = activeJobRunning || queueEntry?.phase === 'running';

    const jobMonitor = (
        <EpisodeJobMonitor
            projectName={projectName}
            episodeName={episodeName}
            addJobRef={addJobRef}
            onCompletedJob={handleCompletedJob}
            onActiveJobRunningChange={setActiveJobRunning}
            pollLive={pollLive}
        />
    );

    if (loading) {
        return (
            <>
                {jobMonitor}
                <div className="flex h-[60vh] items-center justify-center gap-2 text-sm text-muted"><Loader2 size={18} className="animate-spin text-indigo-600" /> Loading {episodeName}…</div>
            </>
        );
    }

    // SubtitleEdit fixes are SRT-only: not offered for ASS/SSA episodes (the backend
    // also refuses them, but hide the affordance so the intent is clear).
    const isAssFormat = ['ass', 'ssa'].includes((episodeMetadata?.original_format || episodeMetadata?.original_extension || '').toLowerCase());
    const complete = hasTranslation && missingLines === 0;
    const subtitle = [
        episodeMetadata?.episode_title,
        `${data.length} lines`,
        hasTranslation ? (missingLines === 0 ? 'fully translated' : `${missingLines} not translated yet`) : 'not translated',
    ].filter(Boolean).join(' · ');

    // Fills the viewport under the TopBar (h-14 plus its 1px border); dvh keeps mobile browser bars out.
    return (
        <>
            {jobMonitor}
            <div className="flex h-[calc(100dvh-3.5rem-1px)] min-h-[32rem] flex-col bg-slate-50 dark:bg-gray-900">
                <EpisodeJobHeader
                    projectName={projectName}
                    episodeName={episodeName}
                    project={project}
                    subtitle={subtitle}
                    queueEntry={queueEntry}
                    complete={complete}
                    hasTranslation={hasTranslation}
                    isAssFormat={isAssFormat}
                    processing={processing}
                    queueing={queueing}
                    notice={notice}
                    clearNotice={clearNotice}
                    targetLanguages={targetLanguages}
                    selectedLang={selectedLang}
                    onSelectLang={setSelectedLang}
                    onSwitchEpisode={handleSwitchEpisode}
                    onStartTranslate={startTranslate}
                    onSetConfirm={setConfirm}
                    onApplyFixes={handleApplyFixes}
                    onOpenHarvestModal={handleOpenHarvestModal}
                />

            {/* Editor */}
            <div className="min-h-0 flex-1 overflow-hidden">
                <EditorView
                    data={editorData}
                    dataChange={editorChange}
                    glossary={glossary}
                    project={project}
                    projectName={projectName}
                    parentProject={project?.parent_project || null}
                    suppressedTerms={project?.suppressed_terms || NO_SUPPRESSED_TERMS}
                    episodeName={episodeName}
                    activeLanguage={selectedLang || primaryLang}
                    onDataUpdate={handleEditorDataUpdate}
                    onPatchCue={handlePatchCue}
                    onSave={handleSave}
                    onUpdateGlossary={handleUpdateGlossary}
                    onDeleteLines={handleDeleteLines}
                    onExportToPath={handleExportToPath}
                    onRetranslateLine={handleRetranslateLine}
                    hasMediaPath={!!(episodeMetadata?.arr_media_path || episodeMetadata?.bazarr_media_path)}
                    dirty={dirty}
                    isLoading={running || processing}
                    onUpdateTermsInScenes={handleUpdateTermsInScenes}
                />
            </div>

            <ConfirmDialog
                open={confirm === 'retranslate'} title={`Retranslate ${episodeName}?`} confirmLabel="Retranslate"
                onCancel={() => setConfirm(null)}
                onConfirm={() => { setConfirm(null); startTranslate(true); }}
            >
                <p>The whole episode is translated again and replaces the current translation, including lines you edited by hand.</p>
                {dirty && <p className="text-amber-700 dark:text-amber-300">You have unsaved edits; they will be replaced too.</p>}
            </ConfirmDialog>
            <ConfirmDialog
                open={confirm === 'clear'} danger title={`Delete the translation of ${episodeName}?`} confirmLabel="Delete translation"
                checkbox={{ label: 'Also delete the translated subtitle file next to the video' }}
                onCancel={() => setConfirm(null)}
                onConfirm={handleClear}
            >
                <p>The source subtitle stays, so the episode can be translated again.</p>
            </ConfirmDialog>
            <ConfirmDialog
                open={confirm === 'conflict'} title="This episode changed on the server" confirmLabel="Overwrite" cancelLabel="Keep editing"
                onCancel={() => setConfirm(null)}
                onConfirm={() => { setConfirm(null); handleSave(null, { force: true }); }}
            >
                <p>It was saved by something else (a translation, the agent or another tab) after you opened it. Your edits are still here.</p>
                <p>Overwrite saves your version over it. Reload discards your edits and shows the server version.</p>
                <Button onClick={() => { setConfirm(null); etagRef.current = null; loadData(); }}>Reload the server version</Button>
            </ConfirmDialog>

            <TermHarvestModal
                isOpen={harvestModalOpen}
                onClose={() => setHarvestModalOpen(false)}
                projectName={projectName}
                parentProjectName={project?.parent_project}
                episodeName={episodeName}
                onSaved={() => loadData()}
            />
            </div>
        </>
    );
};

export default EpisodeView;
