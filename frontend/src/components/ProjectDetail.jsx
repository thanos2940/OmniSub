import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { AlertCircle, EyeOff, Languages, Layers, Loader2, PauseCircle, RefreshCw, Settings as SettingsIcon } from 'lucide-react';
import { useToast } from '../context/ToastContext';
import { useJobActions, useJobSelector } from '../context/JobContext';
import { useProjectDetail } from '../hooks/useProjectDetail';
import { useEpisodeSelection } from '../hooks/useEpisodeSelection';
import { errorText, useEpisodeQueue, useTranslate, useTranslationEngine } from '../hooks/useTranslate';
import { api } from '../api';
import { Button, ConfirmDialog, EmptyState, IconButton, Notice, Page, PageHeader, TabPanel, Tabs } from './ui';
import { useDocumentTitle } from '../hooks/useDocumentTitle';

import ProjectSettingsModal from './ProjectSettingsModal';
import ApplyFixesModal from './project/modals/ApplyFixesModal';
import CheckMissingModal from './project/modals/CheckMissingModal';
import ScriptFixModal from './project/modals/ScriptFixModal';
import EmbeddedTracksModal from './project/modals/EmbeddedTracksModal';
import SyncOptionsModal from './project/modals/SyncOptionsModal';
import TranslateDialog from './project/dialogs/TranslateDialog';
import ExtractDialog from './project/dialogs/ExtractDialog';
import TermHarvestModal from './TermHarvestModal';
import PriorityControl from './project/PriorityControl';

import EpisodesTab from './project/tabs/EpisodesTab';
import UniverseShows from './project/UniverseShows';
import ContextTab from './project/tabs/ContextTab';
import GlossaryTab from './project/tabs/GlossaryTab';
import HistoryTab from './project/tabs/HistoryTab';

const TAB_IDS = ['episodes', 'glossary', 'context', 'history'];

const typeLabel = (project) => {
    if (project.type === 'parent') return 'Universe';
    if (project.arr_media_type === 'movie') return 'Movie';
    if (project.arr_media_type === 'series') return 'Series';
    return 'Project';
};

const ProjectDetail = () => {
    const { projectName, name } = useParams();
    const effectiveProjectName = projectName || name;
    const toast = useToast();
    const { addJob } = useJobActions();
    const [searchParams, setSearchParams] = useSearchParams();
    const requestedTab = searchParams.get('tab');
    const activeTab = TAB_IDS.includes(requestedTab) ? requestedTab : 'episodes';

    const [settingsOpen, setSettingsOpen] = useState(false);
    const [syncOpen, setSyncOpen] = useState(false);
    const [fixesModal, setFixesModal] = useState({ open: false, episodeName: null });
    const [checkMissingModal, setCheckMissingModal] = useState({ open: false, episodeName: null });
    const [scriptFixModal, setScriptFixModal] = useState({ open: false, episodeName: null });
    const [tracksModal, setTracksModal] = useState({ open: false, episodeName: null });
    const [deleteTarget, setDeleteTarget] = useState(null); // episode names
    const [translateDialog, setTranslateDialog] = useState(null); // { names, mode, bulk }
    const [extractDialog, setExtractDialog] = useState(null);     // { names, bulk }
    const [termsFor, setTermsFor] = useState(null);               // episode names to find glossary terms in
    const [batchFixes, setBatchFixes] = useState(null);           // episode names for SubtitleEdit fixes
    const [deleting, setDeleting] = useState(false);
    const [changingPriority, setChangingPriority] = useState(false);

    const {
        project, episodes, subprojects, universe, tokenSummary, loading, error, loadData,
        handleSaveSettings, handleUpload, handleDeleteEpisode, handleBatchExtractEmbedded, handleBatchDelete, handleAiAction,
        handleBatchDownload, handleBatchExportToPath,
    } = useProjectDetail({ projectName: effectiveProjectName, addJob, toast });
    useDocumentTitle(project?.name || effectiveProjectName);

    const engine = useTranslationEngine();
    const selection = useEpisodeSelection(episodes);
    const {
        selectedEpisodes, setSelectedEpisodes, toggleEpisode, toggleMultiple, selectAll, clearSelection, invertSelection,
    } = selection;
    const episodesSelection = useMemo(() => ({
        selectedEpisodes,
        setSelectedEpisodes,
        toggleEpisode,
        toggleMultiple,
        selectAll,
        clearSelection,
        invertSelection,
        selected: selectedEpisodes,
    }), [selectedEpisodes, setSelectedEpisodes, toggleEpisode, toggleMultiple, selectAll, clearSelection, invertSelection]);
    const { translate, translateMissing, busy, notice, clearNotice } = useTranslate({ projectName: effectiveProjectName, engine, toast, addJob });
    const reload = useCallback(() => loadData(true), [loadData]);
    const { active: queue, refresh: refreshQueue } = useEpisodeQueue(effectiveProjectName, reload);

    const pendingRefreshRef = useRef(false);

    // Refresh when an agent submits a translation or a disk sync finishes.
    useEffect(() => {
        pendingRefreshRef.current = false;
        const handleRefresh = (e) => {
            const detail = e?.detail || {};
            if (!detail.project_name || detail.project_name.toLowerCase() === effectiveProjectName.toLowerCase()) {
                if (typeof document !== 'undefined' && document.hidden) {
                    pendingRefreshRef.current = true;
                    return;
                }
                loadData(true);
            }
        };
        const handleVisibilityChange = () => {
            if (typeof document !== 'undefined' && !document.hidden && pendingRefreshRef.current) {
                pendingRefreshRef.current = false;
                loadData(true);
            }
        };
        window.addEventListener('omnisub:agent-submitted', handleRefresh);
        window.addEventListener('omnisub:sync-completed', handleRefresh);
        document.addEventListener('visibilitychange', handleVisibilityChange);
        return () => {
            pendingRefreshRef.current = false;
            window.removeEventListener('omnisub:agent-submitted', handleRefresh);
            window.removeEventListener('omnisub:sync-completed', handleRefresh);
            document.removeEventListener('visibilitychange', handleVisibilityChange);
        };
    }, [effectiveProjectName, loadData]);

    // The "Queued …" strip describes work in the queue: once the last of this show's episodes has left it (translated,
    // cancelled, failed), it no longer says anything true, so it goes.
    const queuedCount = queue.size;
    const runnerPaused = useJobSelector((state) => {
        if (engine !== 'agent' || queuedCount === 0) return false;
        const runner = state.snapshot?.runner;
        return Boolean(runner?.paused || runner?.status === 'paused');
    });
    const hadQueue = useRef(false);
    useEffect(() => {
        if (queuedCount > 0) hadQueue.current = true;
        else if (hadQueue.current) {
            hadQueue.current = false;
            clearNotice();
        }
    }, [queuedCount, clearNotice]);

    const setTab = (id) => {
        const next = new URLSearchParams(searchParams);
        if (id === 'episodes') next.delete('tab'); else next.set('tab', id);
        setSearchParams(next, { replace: true });
    };

    const stats = useMemo(() => {
        const total = episodes.length;
        const translated = episodes.filter(e => e.translated).length;
        return { total, translated, percent: total ? Math.round((translated / total) * 100) : 0 };
    }, [episodes]);

    const currentPriority = project?.translation_priority || (project?.arr_disabled ? 'ignored' : 'normal');

    const handlePriorityChange = async (priority) => {
        if (!project || priority === currentPriority || changingPriority) return;
        setChangingPriority(true);
        try {
            await api.updateProjectPriority(effectiveProjectName, priority);
            toast.success(`Priority set to ${priority}.`);
            await loadData(true);
        } catch (err) {
            toast.error(errorText(err, 'Could not change the priority.'));
        } finally {
            setChangingPriority(false);
        }
    };

    const afterQueue = useCallback(async (result) => {
        if (result) {
            await refreshQueue();
            loadData(true);
        }
    }, [refreshQueue, loadData]);
    const handleTranslate = useCallback(async (names, options) => afterQueue(await translate(names, options)), [afterQueue, translate]);
    const handleTranslateMissing = async () => afterQueue(await translateMissing());

    const handleAction = useCallback((kind, ep) => {
        if (kind === 'retranslate') setTranslateDialog({ names: [ep.name], mode: 'full', bulk: false });
        else if (kind === 'tracks') setTracksModal({ open: true, episodeName: ep.name });
        else if (kind === 'export') handleBatchExportToPath([ep.name]);
        else if (kind === 'download') api.downloadEpisode(effectiveProjectName, ep.name).catch(err => toast.error(errorText(err, 'Could not download the subtitle.')));
        else if (kind === 'terms') setTermsFor([ep.name]);
        else if (kind === 'fixes') setFixesModal({ open: true, episodeName: ep.name });
        else if (kind === 'missing') setCheckMissingModal({ open: true, episodeName: ep.name });
        else if (kind === 'script') setScriptFixModal({ open: true, episodeName: ep.name });
        else if (kind === 'delete') setDeleteTarget([ep.name]);
    }, [effectiveProjectName, handleBatchExportToPath, toast]);

    const handleBulk = useCallback(async (kind) => {
        const names = [...selectedEpisodes];
        if (!names.length) return;
        if (kind === 'translate') setTranslateDialog({ names, mode: 'gaps', bulk: true });
        else if (kind === 'extract') setExtractDialog({ names, bulk: true });
        else if (kind === 'terms') setTermsFor(names);
        else if (kind === 'export') await handleBatchExportToPath(names);
        else if (kind === 'download') await handleBatchDownload(names);
        else if (kind === 'fixes') setBatchFixes(names);
        else if (kind === 'delete') setDeleteTarget(names);
    }, [selectedEpisodes, handleBatchExportToPath, handleBatchDownload]);

    const confirmTranslate = async ({ full, overwrite }) => {
        const { names, bulk } = translateDialog;
        setTranslateDialog(null);
        await handleTranslate(names, { retranslate: full, overwrite });
        if (bulk) selection.clearSelection();
    };

    const confirmExtract = async ({ prefer, force, translateAfter }) => {
        const { names, bulk } = extractDialog;
        setExtractDialog(null);
        // With "translate after", the server queues each episode as its subtitle comes in and starts a stopped runner.
        const started = await handleBatchExtractEmbedded(names, force, { prefer, translateAfter });
        if (started && bulk) selection.clearSelection();
    };

    const confirmDelete = async (alsoDisk) => {
        setDeleting(true);
        try {
            if (deleteTarget.length === 1) await handleDeleteEpisode(deleteTarget[0], alsoDisk);
            else if (await handleBatchDelete(deleteTarget, alsoDisk)) selection.clearSelection();
        } finally {
            setDeleting(false);
            setDeleteTarget(null);
        }
    };

    if (loading) {
        return (
            <Page>
                <div className="flex min-h-[320px] flex-col items-center justify-center gap-3 text-sm text-gray-500 dark:text-gray-400">
                    <Loader2 className="animate-spin text-indigo-600" size={28} /> Loading {effectiveProjectName}…
                </div>
            </Page>
        );
    }

    if (error || !project) {
        return (
            <Page width="narrow">
                <EmptyState icon={AlertCircle} title="Title not found" description={error || 'It may have been removed, or the server could not be reached.'}
                    action={<Link to="/" className="text-sm font-medium text-indigo-600 hover:underline dark:text-indigo-400">Back to the library</Link>} />
            </Page>
        );
    }

    const isParent = project.type === 'parent';
    const isUniverse = Boolean(isParent || universe?.is_universe || project?.is_universe);
    // The universe this title is part of (not the one it is): linked in the breadcrumb and the subtitle.
    const memberOf = !isUniverse ? (universe?.universe ?? project?.universe ?? null) : null;
    const ignored = currentPriority === 'ignored';
    const subtitle = [
        typeLabel(project),
        project.target_language || 'Default language',
        isParent ? `${subprojects.length} title${subprojects.length === 1 ? '' : 's'}` : `${stats.total} ${stats.total === 1 ? 'episode' : 'episodes'}`,
        !isParent && stats.total > 0 ? `${stats.percent}% translated` : null,
    ].filter(Boolean).join(' · ');
    const breadcrumb = [
        { label: 'Library', to: '/' },
        ...(memberOf ? [{ label: memberOf, to: `/project/${encodeURIComponent(memberOf)}` }] : []),
        { label: project.name || effectiveProjectName },
    ];

    const tabs = [
        { id: 'episodes', label: isParent ? 'Titles' : 'Episodes', count: isParent ? subprojects.length : stats.total },
        { id: 'glossary', label: 'Glossary', count: project.glossary?.terms?.length || undefined },
        { id: 'context', label: 'Context' },
        { id: 'history', label: 'Quality' },
    ];

    return (
        <Page>
            <PageHeader
                breadcrumb={breadcrumb}
                title={project.name || effectiveProjectName}
                subtitle={subtitle}
                actions={(
                    <>
                        {!isParent && (
                            <>
                                <Button variant="primary" icon={Languages} loading={busy} disabled={stats.total === 0} onClick={handleTranslateMissing}
                                    title="Queue every episode that has no translation yet">
                                    Translate missing
                                </Button>
                                <Button icon={RefreshCw} onClick={() => setSyncOpen(true)} title="Check the disk and the media server for changes">Sync</Button>
                            </>
                        )}
                        <IconButton icon={SettingsIcon} label={isParent ? 'Universe settings' : 'Show settings'} onClick={() => setSettingsOpen(true)} />
                    </>
                )}
            >
                <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-sm text-gray-600 dark:text-gray-300 empty:hidden">
                    {!isParent && (
                        <span className="flex items-center gap-2">
                            <span>Priority</span>
                            <PriorityControl value={currentPriority} onChange={handlePriorityChange} disabled={changingPriority} />
                        </span>
                    )}
                    {memberOf && (
                        <span className="inline-flex items-center gap-1.5" title="This title uses the universe’s glossary, context guide and characters">
                            <Layers size={14} aria-hidden="true" /> Part of
                            <Link to={`/project/${encodeURIComponent(memberOf)}`} className="font-medium text-indigo-600 hover:underline dark:text-indigo-400">{memberOf}</Link>
                        </span>
                    )}
                </div>
            </PageHeader>

            <div className="mb-5 space-y-3 empty:hidden">
                {ignored && (
                    <Notice tone="danger" icon={EyeOff} title="This title is ignored"
                        actions={<Button size="sm" onClick={() => handlePriorityChange('normal')}>Stop ignoring</Button>}>
                        Nothing is translated automatically. Translating an episode yourself still works.
                    </Notice>
                )}
                {project?.skip_marker_folder && (
                    <Notice tone="info" icon={EyeOff} title="Skipped by an .omnisub-skip file">
                        The file in <code className="break-all font-mono text-xs">{project.skip_marker_folder}</code> keeps the
                        Autopilot, playback and &quot;Translate all missing&quot; away from this title. Translating an episode
                        yourself still works; delete the file to include it again.
                    </Notice>
                )}
                {runnerPaused && (
                    <Notice tone="warning" icon={PauseCircle} title="The runner is paused"
                        actions={<Link to="/activity" className="text-sm font-medium underline">Open Activity</Link>}>
                        Queued episodes wait until you resume it.
                    </Notice>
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

            <Tabs idPrefix="project" tabs={tabs} value={activeTab} onChange={setTab} />

            <TabPanel idPrefix="project" tabId={activeTab}>
                {activeTab === 'episodes' && isUniverse && (
                    <div className={isParent ? '' : 'mb-4'}>
                        <UniverseShows universe={effectiveProjectName} members={subprojects} onChanged={reload} toast={toast} compact={!isParent} />
                    </div>
                )}
                {activeTab === 'episodes' && !isParent && (
                    <EpisodesTab
                        projectName={effectiveProjectName} episodes={episodes}
                        selection={episodesSelection}
                        queue={queue} busy={busy}
                        onTranslate={handleTranslate} onAction={handleAction} onBulk={handleBulk} onUpload={handleUpload}
                    />
                )}
                {activeTab === 'glossary' && (
                    <GlossaryTab project={project} projectName={effectiveProjectName} engine={engine} universe={universe} onAiAction={handleAiAction} onReload={loadData} toast={toast} />
                )}
                {activeTab === 'context' && (
                    <ContextTab project={project} projectName={effectiveProjectName} engine={engine} onAiAction={handleAiAction} onReload={loadData} toast={toast} />
                )}
                {activeTab === 'history' && <HistoryTab projectName={effectiveProjectName} />}
            </TabPanel>

            {settingsOpen && (
                <ProjectSettingsModal
                    isOpen onClose={() => setSettingsOpen(false)}
                    project={project} settings={project.settings} onSave={handleSaveSettings} tokenSummary={tokenSummary}
                    episodes={episodes} onReload={reload} toast={toast}
                />
            )}
            {syncOpen && (
                <SyncOptionsModal isOpen onClose={() => setSyncOpen(false)} projectName={effectiveProjectName} onSuccess={loadData} toast={toast} />
            )}
            {fixesModal.open && (
                <ApplyFixesModal
                    isOpen onClose={() => setFixesModal({ open: false, episodeName: null })}
                    projectName={effectiveProjectName} episodeName={fixesModal.episodeName} isBatch={false}
                    selectedEpisodes={[]} onSuccess={loadData} toast={toast}
                />
            )}
            {checkMissingModal.open && (
                <CheckMissingModal
                    isOpen onClose={() => setCheckMissingModal({ open: false, episodeName: null })}
                    projectName={effectiveProjectName} episodeName={checkMissingModal.episodeName} onSuccess={loadData} toast={toast}
                />
            )}
            {scriptFixModal.open && (
                <ScriptFixModal
                    isOpen onClose={() => setScriptFixModal({ open: false, episodeName: null })}
                    projectName={effectiveProjectName} episodeName={scriptFixModal.episodeName} onSuccess={loadData} toast={toast}
                />
            )}
            {translateDialog && (
                <TranslateDialog
                    open names={translateDialog.names} defaultMode={translateDialog.mode}
                    onCancel={() => setTranslateDialog(null)} onConfirm={confirmTranslate}
                />
            )}
            {extractDialog && (
                <ExtractDialog open names={extractDialog.names} onCancel={() => setExtractDialog(null)} onConfirm={confirmExtract} />
            )}
            {termsFor && (
                <TermHarvestModal
                    isOpen onClose={() => setTermsFor(null)} projectName={effectiveProjectName}
                    parentProjectName={project.parent_project} episodeNames={termsFor} onSaved={reload}
                />
            )}
            {batchFixes && (
                <ApplyFixesModal
                    isOpen onClose={() => setBatchFixes(null)}
                    projectName={effectiveProjectName} episodeName={null} isBatch
                    selectedEpisodes={batchFixes} onSuccess={loadData} toast={toast}
                />
            )}
            {tracksModal.open && (
                <EmbeddedTracksModal
                    isOpen onClose={() => setTracksModal({ open: false, episodeName: null })}
                    projectName={effectiveProjectName} episodeName={tracksModal.episodeName} onSuccess={loadData} toast={toast}
                />
            )}

            {deleteTarget && (
                <ConfirmDialog
                    open busy={deleting} danger confirmLabel="Delete translation"
                    title={deleteTarget.length === 1 ? `Delete the translation of ${deleteTarget[0]}?` : `Delete the translation of ${deleteTarget.length} episodes?`}
                    checkbox={{ label: 'Also delete the translated subtitle file next to the video' }}
                    onCancel={() => setDeleteTarget(null)} onConfirm={confirmDelete}
                >
                    <p>The translation stored in Omnisub is removed. The source subtitle stays, so the episode can be translated again.</p>
                </ConfirmDialog>
            )}
        </Page>
    );
};

export default ProjectDetail;
