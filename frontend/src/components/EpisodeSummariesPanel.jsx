import { memo, useState, useEffect, useId, useRef, useCallback, useMemo } from 'react';
import { Film, Sparkles, Edit2, Trash2, Check, RefreshCw, Loader2 } from 'lucide-react';
import { api } from '../api';
import { useToast } from '../context/ToastContext';
import { useDialogs } from '../context/DialogContext';
import { useJobActions, useJobStore } from '../context/JobContext';
import { Button, Card, EmptyState, INPUT } from './ui';
import { errorText } from '../hooks/useTranslate';
import { useVirtualList } from '../hooks/useVirtualList';

const EpisodeSummaryCard = memo(function EpisodeSummaryCard({
    epName,
    summary,
    isEditing,
    isGenerating,
    activeDraftRef,
    registerRow,
    onEdit,
    onCancelEdit,
    onSave,
    onGenerate,
    onDelete,
}) {
    const [draft, setDraft] = useState(() => (
        isEditing && activeDraftRef?.current?.epName === epName
            ? activeDraftRef.current.content
            : (summary || '')
    ));
    const textareaId = useId();

    const rowRef = useCallback((el) => {
        registerRow?.(epName, el);
    }, [registerRow, epName]);

    useEffect(() => {
        if (isEditing) {
            const nextDraft = activeDraftRef?.current?.epName === epName
                ? activeDraftRef.current.content
                : (summary || '');
            setDraft(nextDraft);
        }
    }, [isEditing, epName, summary, activeDraftRef]);

    const handleChange = useCallback((e) => {
        const nextValue = e.target.value;
        setDraft(nextValue);
        if (activeDraftRef) {
            activeDraftRef.current = { epName, content: nextValue };
        }
    }, [activeDraftRef, epName]);

    return (
        <div ref={rowRef} className="p-4">
            <div className="mb-1 flex items-start justify-between gap-2">
                <span className="rounded bg-indigo-50 px-2 py-0.5 text-xs font-semibold uppercase text-indigo-700 dark:bg-indigo-950/50 dark:text-indigo-300">{epName}</span>
                <div className="flex items-center gap-1">
                    {!isEditing && (
                        <Button size="sm" variant="ghost" icon={Edit2} onClick={() => onEdit(epName, summary)} aria-label={`Edit summary of ${epName}`} title="Edit" />
                    )}
                    <Button size="sm" variant="ghost" icon={Sparkles} loading={isGenerating} onClick={() => onGenerate(epName)} aria-label={`Rewrite summary of ${epName}`} title="Write it again" />
                    <Button size="sm" variant="ghost" icon={Trash2} onClick={() => onDelete(epName)} aria-label={`Delete summary of ${epName}`} title="Delete" />
                </div>
            </div>
            {isEditing ? (
                <div className="mt-2 space-y-2">
                    <label htmlFor={textareaId} className="sr-only">{`Summary for ${epName}`}</label>
                    <textarea
                        id={textareaId}
                        value={draft}
                        onChange={handleChange}
                        placeholder="Write the summary here…"
                        className={`${INPUT} min-h-[120px] resize-y leading-relaxed`}
                    />
                    <div className="flex justify-end gap-2">
                        <Button size="sm" onClick={onCancelEdit}>Cancel</Button>
                        <Button size="sm" variant="primary" icon={Check} onClick={() => onSave(epName, draft)}>Save</Button>
                    </div>
                </div>
            ) : (
                <p className="whitespace-pre-wrap text-sm leading-relaxed text-gray-600 dark:text-gray-400">{summary}</p>
            )}
        </div>
    );
});

// Episode summaries of one project. `embedded` renders the body only (the caller provides the card).
const EpisodeSummariesPanel = ({ projectName, projectSettings, embedded = false }) => {
    const [summaries, setSummaries] = useState({});
    const [loading, setLoading] = useState(true);
    const [generatingEp, setGeneratingEp] = useState(null);
    const [generatingJobId, setGeneratingJobId] = useState(null);
    const [editingEp, setEditingEp] = useState(null);
    const [adding, setAdding] = useState(false);
    const [newEpisode, setNewEpisode] = useState('');
    const [episodeNames, setEpisodeNames] = useState([]);

    const toast = useToast();
    const { confirm } = useDialogs();
    const { addJob } = useJobActions();
    const jobStore = useJobStore();
    const isMounted = useRef(true);
    const activeDraftRef = useRef({ epName: null, content: '' });

    useEffect(() => {
        isMounted.current = true;
        return () => {
            isMounted.current = false;
        };
    }, []);

    const loadSummaries = useCallback(async () => {
        if (!isMounted.current) return;
        setLoading(true);
        try {
            const res = await api.getSummaries(projectName);
            if (isMounted.current) {
                setSummaries(res.data || {});
            }
        } catch (err) {
            console.error("Failed to load summaries", err);
        } finally {
            if (isMounted.current) {
                setLoading(false);
            }
        }
    }, [projectName]);

    useEffect(() => {
        loadSummaries();
    }, [loadSummaries]);

    // Track active summary generation job through JobContext only while a job ID is active
    useEffect(() => {
        if (!generatingJobId || !jobStore) return undefined;
        const checkJob = () => {
            const job = jobStore.getSnapshot()?.activeJobs?.[generatingJobId];
            if (!job) return;

            if (job.status === 'completed') {
                if (isMounted.current) {
                    toast.success(`Summary for ${generatingEp || 'episode'} ready.`);
                    loadSummaries();
                    setGeneratingJobId(null);
                    setGeneratingEp(null);
                }
            } else if (job.status === 'failed' || job.status === 'cancelled') {
                if (isMounted.current) {
                    toast.error(`Summary generation failed: ${job.message || 'Error'}`);
                    setGeneratingJobId(null);
                    setGeneratingEp(null);
                }
            }
        };
        checkJob();
        return jobStore.subscribe(checkJob);
    }, [jobStore, generatingJobId, generatingEp, loadSummaries, toast]);

    const openAdding = async () => {
        setAdding(true);
        if (episodeNames.length) return;
        try {
            const res = await api.getEpisodes(projectName);
            if (isMounted.current) setEpisodeNames((res.data || []).map(e => e.name));
        } catch {
            // The field still accepts a typed name.
        }
    };

    const contextModel = projectSettings?.context_model || null;

    const handleGenerate = useCallback(async (episodeName) => {
        const epToGenerate = (episodeName || '').trim();
        if (!epToGenerate) return;

        setGeneratingEp(epToGenerate);
        try {
            const res = await api.generateSummary(projectName, epToGenerate, contextModel);
            const jobId = res.data?.job_id;
            toast.success(`Writing the summary for ${epToGenerate}…`);
            setAdding(false);
            setNewEpisode('');
            if (jobId) {
                addJob(jobId, 'episode_summary', `Generating summary for ${epToGenerate} (${projectName})`, {
                    projectId: projectName,
                    episodeName: epToGenerate,
                    link: `/project/${encodeURIComponent(projectName)}`
                });
                setGeneratingJobId(jobId);
            } else {
                setTimeout(() => {
                    if (isMounted.current) {
                        loadSummaries();
                        setGeneratingEp(null);
                    }
                }, 2000);
            }
        } catch (err) {
            console.error("Failed to generate summary", err);
            if (isMounted.current) {
                toast.error(errorText(err, 'Could not generate the summary.'));
                setGeneratingEp(null);
            }
        }
    }, [projectName, contextModel, toast, addJob, loadSummaries]);

    const handleSave = useCallback(async (episodeName, draftContent) => {
        const content = draftContent ?? '';
        if (!content.trim()) return toast.error("Summary cannot be empty.");
        try {
            await api.updateSummary(projectName, episodeName, content);
            toast.success(`Summary for ${episodeName} saved.`);
            if (activeDraftRef.current.epName === episodeName) {
                activeDraftRef.current = { epName: null, content: '' };
            }
            setEditingEp((prev) => (prev === episodeName ? null : prev));
            loadSummaries();
        } catch (err) {
            console.error("Failed to save summary", err);
            toast.error(errorText(err, 'Could not save the summary.'));
        }
    }, [projectName, toast, loadSummaries]);

    const handleDelete = useCallback(async (episodeName) => {
        if (!(await confirm({
            title: `Delete the summary of ${episodeName}?`,
            message: 'Later episodes no longer get it as context. It can be written again from the episode.',
            confirmLabel: 'Delete summary', danger: true,
        }))) return;
        try {
            await api.deleteSummary(projectName, episodeName);
            toast.success("Summary deleted.");
            if (activeDraftRef.current.epName === episodeName) {
                activeDraftRef.current = { epName: null, content: '' };
            }
            setEditingEp((prev) => (prev === episodeName ? null : prev));
            loadSummaries();
        } catch (err) {
            console.error("Failed to delete summary", err);
            toast.error(errorText(err, 'Could not delete the summary.'));
        }
    }, [confirm, projectName, toast, loadSummaries]);

    const handleEdit = useCallback((episodeName, content) => {
        activeDraftRef.current = { epName: episodeName, content: content || '' };
        setEditingEp(episodeName);
    }, []);

    const handleCancelEdit = useCallback(() => {
        activeDraftRef.current = { epName: null, content: '' };
        setEditingEp(null);
    }, []);

    const epsList = useMemo(() => Object.keys(summaries).sort(), [summaries]);

    const getVirtualItemKey = useCallback((index) => epsList[index] ?? index, [epsList]);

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
        count: epsList.length,
        getItemKey: getVirtualItemKey,
        estimateSize: 120,
        overscan: 6,
        fallbackCount: 60,
    });

    const renderedEps = useMemo(
        () => epsList.slice(startIndex, endIndex),
        [epsList, startIndex, endIndex]
    );

    // Sync initial viewport height once the scroll container mounts after loading finishes.
    useEffect(() => {
        if (loading || epsList.length === 0) return;
        const scrollEl = scrollContainerRef.current;
        if (scrollEl && scrollEl.clientHeight > 0) {
            handleScroll({ currentTarget: scrollEl });
        }
    }, [loading, epsList.length, scrollContainerRef, handleScroll]);

    useEffect(() => {
        activeDraftRef.current = { epName: null, content: '' };
        setEditingEp(null);
        resetScroll();
    }, [projectName, resetScroll]);

    const addForm = adding && (
        <form className="flex flex-wrap items-center gap-2" onSubmit={(e) => { e.preventDefault(); handleGenerate(newEpisode); }}>
            <input list={`summary-episodes-${projectName}`} value={newEpisode} onChange={(e) => setNewEpisode(e.target.value)}
                placeholder="Episode, e.g. S01E01" aria-label="Episode to summarise" className={`${INPUT} w-56`} autoFocus />
            <datalist id={`summary-episodes-${projectName}`}>
                {episodeNames.map(n => <option key={n} value={n} />)}
            </datalist>
            <Button type="submit" size="sm" variant="primary" icon={Sparkles} disabled={!newEpisode.trim() || !!generatingEp}>Write summary</Button>
            <Button size="sm" variant="ghost" onClick={() => setAdding(false)}>Cancel</Button>
        </form>
    );

    const toolbar = (
        <div className="flex flex-wrap items-center gap-2">
            {!adding && <Button size="sm" icon={Sparkles} onClick={openAdding} disabled={!!generatingEp}>New summary</Button>}
            <Button size="sm" variant="ghost" icon={RefreshCw} onClick={loadSummaries} aria-label="Refresh summaries" title="Refresh summaries" />
        </div>
    );

    const body = loading ? (
        <div className="flex items-center justify-center gap-2 py-8 text-sm text-muted"><Loader2 size={16} className="animate-spin" /> Loading summaries…</div>
    ) : (
        <div className="space-y-3">
            {addForm}
            {epsList.length === 0 ? (
                <EmptyState icon={Film} title="No summaries yet"
                    description="They are written automatically after each translated episode, so the next one knows what happened." />
            ) : (
                <div
                    ref={scrollContainerRef}
                    onScroll={handleScroll}
                    className="max-h-[600px] overflow-y-auto rounded-lg border border-gray-100 dark:border-gray-750"
                >
                    <div ref={listContainerRef}>
                        {topSpacerHeight > 0 && (
                            <div aria-hidden="true" data-virtual-spacer="top" style={{ height: topSpacerHeight }} />
                        )}
                        <div className="divide-y divide-gray-100 dark:divide-gray-750">
                            {renderedEps.map(epName => (
                                <EpisodeSummaryCard
                                    key={epName}
                                    epName={epName}
                                    summary={summaries[epName]}
                                    isEditing={editingEp === epName}
                                    isGenerating={generatingEp === epName}
                                    activeDraftRef={activeDraftRef}
                                    registerRow={registerRow}
                                    onEdit={handleEdit}
                                    onCancelEdit={handleCancelEdit}
                                    onSave={handleSave}
                                    onGenerate={handleGenerate}
                                    onDelete={handleDelete}
                                />
                            ))}
                        </div>
                        {bottomSpacerHeight > 0 && (
                            <div aria-hidden="true" data-virtual-spacer="bottom" style={{ height: bottomSpacerHeight }} />
                        )}
                    </div>
                </div>
            )}
        </div>
    );

    if (embedded) {
        return (
            <div className="space-y-3">
                <div className="flex justify-end">{toolbar}</div>
                {body}
            </div>
        );
    }
    return (
        <Card title="Episode summaries" subtitle={`${epsList.length} written`} actions={toolbar}>
            {body}
        </Card>
    );
};

export default memo(EpisodeSummariesPanel);
