import { useState, useEffect, useCallback, useDeferredValue, useMemo, useRef } from 'react';
import { Link } from 'react-router-dom';
import { AlertTriangle, EyeOff, Film, FolderPlus, Languages, Layers, Library, RefreshCw, Search, Settings2, Tv, Folder, X } from 'lucide-react';
import { api } from '../../api';
import { useJobActions, useJobSelector } from '../../context/JobContext';
import { useToast } from '../../context/ToastContext';
import { Button, Card, ConfirmDialog, EmptyState, IconButton, INPUT, Page, PageHeader, ProgressBar, Spinner, TabPanel, Tabs } from '../ui';
import EmbeddedTracksModal from '../project/modals/EmbeddedTracksModal';
import LibrarySyncModal from '../LibrarySyncModal';
import LibraryRow from './LibraryRow';
import NewProjectModal from './NewProjectModal';
import AddToUniverseModal from './AddToUniverseModal';
import { describeEnqueueResult, itemPriority, sortLibraryEntries } from './libraryUtils';
import { getSavedSyncOptions } from './syncOptions';
import { seedLibraryCache } from '../../utils/libraryCache';

const PAGE = 200;               // rows rendered at first (and per "Show more"); a big library renders in steps
const RELOAD_GAP_MS = 15000;    // finished episodes reload the counts at most this often
const NO_COUNTS = {};
const isDocumentHidden = () => typeof document !== 'undefined' && document.hidden;

const matchesStatus = (item, status, queuedProjects) => {
    if (status === 'translated') return item.episode_count > 0 && item.translated_count >= item.episode_count;
    if (status === 'pending') return item.episode_count > 0 && item.translated_count < item.episode_count;
    if (status === 'no_subs') return item.episode_count === 0;
    if (status === 'queued') return !!queuedProjects?.has(item.name);
    return true;
};

const queueCountsEqual = (a, b) => {
    if (a === b) return true;
    if (!a || !b) return false;
    const aKeys = Object.keys(a);
    const bKeys = Object.keys(b);
    if (aKeys.length !== bKeys.length) return false;
    for (let i = 0; i < aKeys.length; i += 1) {
        const key = aKeys[i];
        if (!Object.prototype.hasOwnProperty.call(b, key)) return false;
        const aEntry = a[key];
        const bEntry = b[key];
        if (Boolean(aEntry) !== Boolean(bEntry)) return false;
        if ((aEntry?.queued || 0) !== (bEntry?.queued || 0)) return false;
        if ((aEntry?.running || 0) !== (bEntry?.running || 0)) return false;
    }
    return true;
};

const syncJobEqual = (a, b) => {
    if (a === b) return true;
    if (!a || !b) return false;
    return a.status === b.status
        && a.progress === b.progress
        && a.message === b.message
        && a.result === b.result;
};

export default function LibraryPage() {
    const toast = useToast();
    const { addJob, refresh: refreshActivity } = useJobActions();

    const [library, setLibrary] = useState(null);
    const [loading, setLoading] = useState(true);
    const [shown, setShown] = useState(PAGE);
    const [arrConfigured, setArrConfigured] = useState(true); // assume yes until checked, to avoid a flash
    const [defaultLanguage, setDefaultLanguage] = useState('Greek');

    const [tab, setTab] = useState('series');
    const [search, setSearch] = useState('');
    const [filterStatus, setFilterStatus] = useState('all');
    const [filterPriority, setFilterPriority] = useState('all');
    const [sortBy, setSortBy] = useState('name');
    const [selected, setSelected] = useState(() => new Set());

    const [syncing, setSyncing] = useState(false);
    const [syncJobId, setSyncJobId] = useState(null);
    const [unreachablePaths, setUnreachablePaths] = useState([]);   // of the last sync, until dismissed
    const [syncModalOpen, setSyncModalOpen] = useState(false);
    const [newProjectOpen, setNewProjectOpen] = useState(false);
    const [confirmAll, setConfirmAll] = useState(false);
    const [translatingAll, setTranslatingAll] = useState(false);
    const [translatingProject, setTranslatingProject] = useState('');
    const [bulkBusy, setBulkBusy] = useState(false);
    const [embeddedTarget, setEmbeddedTarget] = useState(null);
    const [universeFor, setUniverseFor] = useState(null);   // titles to add to a universe

    // ------------------------------------------------------------------ data

    // Every project in one small answer (GET /api/library). Per-title queue counts are not in it: they come with
    // the activity snapshot every page already polls (`snapshot.by_project`).
    const etagRef = useRef(null);
    const loadControllerRef = useRef(null);
    const loadLibrary = useCallback(async () => {
        loadControllerRef.current?.abort();
        const controller = new AbortController();
        loadControllerRef.current = controller;
        try {
            const res = await api.getLibrary({ etag: etagRef.current, signal: controller.signal });
            if (controller.signal.aborted || loadControllerRef.current !== controller) return;
            const nextEtag = res?.headers?.etag ?? res?.headers?.ETag;
            if (nextEtag) etagRef.current = nextEtag;
            if (res?.status === 304) return;
            setLibrary(res.data);
            seedLibraryCache(res.data, nextEtag ?? null);
        } catch (err) {
            if (
                controller.signal.aborted
                || err?.name === 'CanceledError'
                || err?.name === 'AbortError'
                || err?.code === 'ERR_CANCELED'
            ) {
                return;
            }
            console.error('Failed to load library', err);
            toast.error('Could not load the library.');
        } finally {
            if (loadControllerRef.current === controller) {
                loadControllerRef.current = null;
                setLoading(false);
            }
        }
    }, [toast]);

    useEffect(() => {
        loadLibrary();
        api.getArrStatus()
            .then(res => setArrConfigured(!!(res.data?.sonarr?.configured || res.data?.radarr?.configured)))
            .catch(() => {});
        api.getSettings()
            .then(res => { if (res.data?.default_target_language) setDefaultLanguage(res.data.default_target_language); })
            .catch(() => {});
    }, [loadLibrary]);

    const activeCount = useJobSelector((state) => {
        const summaryNow = state.snapshot?.summary;
        return summaryNow
            ? (summaryNow.pending || 0) + (summaryNow.running || 0) + (summaryNow.paused_daily_limit || 0)
            : 0;
    });

    // A finished episode changes a title's counts: reload them, at most every RELOAD_GAP_MS (a runner finishing an
    // episode every minute must not reload the library each time it does). Defer reloads while the tab is hidden
    // and perform one catch-up load when it becomes visible again.
    const finishedCount = useJobSelector((state) => state.snapshot?.summary?.completed ?? null);
    const syncJob = useJobSelector(
        (state) => (syncJobId ? state.activeJobs?.[syncJobId] ?? null : null),
        syncJobEqual,
    );
    // Waiting and running work per title, from the activity snapshot (exact however long the queue is).
    const queueByProject = useJobSelector(
        (state) => state.snapshot?.by_project || NO_COUNTS,
        queueCountsEqual,
    );
    const reloadState = useRef({ seen: null, last: 0, timer: null, pendingWhileHidden: false });
    useEffect(() => {
        const st = reloadState.current;
        if (finishedCount == null) return;
        if (st.seen == null || finishedCount <= st.seen) {
            st.seen = finishedCount;
            return;
        }
        st.seen = finishedCount;
        if (isDocumentHidden()) {
            st.pendingWhileHidden = true;
            if (st.timer) {
                clearTimeout(st.timer);
                st.timer = null;
            }
            return;
        }
        if (st.timer) return;
        const wait = Math.max(0, st.last + RELOAD_GAP_MS - Date.now());
        st.timer = setTimeout(() => {
            st.timer = null;
            if (isDocumentHidden()) {
                st.pendingWhileHidden = true;
                return;
            }
            st.last = Date.now();
            loadLibrary();
        }, wait);
    }, [finishedCount, loadLibrary]);

    useEffect(() => {
        if (typeof document === 'undefined') return undefined;
        const onVisibilityChange = () => {
            const st = reloadState.current;
            if (document.hidden || !st.pendingWhileHidden) return;
            st.pendingWhileHidden = false;
            if (st.timer) {
                clearTimeout(st.timer);
                st.timer = null;
            }
            st.last = Date.now();
            loadLibrary();
        };
        document.addEventListener('visibilitychange', onVisibilityChange);
        return () => document.removeEventListener('visibilitychange', onVisibilityChange);
    }, [loadLibrary]);

    useEffect(() => () => {
        clearTimeout(reloadState.current.timer);
        reloadState.current.timer = null;
        loadControllerRef.current?.abort();
    }, []);

    // The library sync runs as a background job.
    useEffect(() => {
        if (!syncJobId || !syncJob) return;
        if (syncJob.status === 'completed') {
            // Forget the job at once: a finished job stays in activeJobs for a while
            // (it would otherwise toast "Sync complete" on each update). Its warnings are kept for the card below.
            setUnreachablePaths(syncJob.result?.unreachable_paths || []);
            setSyncJobId(null);
            setSyncing(false);
            loadLibrary();
            toast.success(syncJob.message || 'Library sync finished.');
        } else if (syncJob.status === 'failed') {
            setSyncing(false);
            setSyncJobId(null);
            toast.error(syncJob.message || 'Library sync failed.');
        }
    }, [syncJob, syncJobId, loadLibrary, toast]);

    // ------------------------------------------------------------------ tabs and filters

    const groups = useMemo(() => ({
        series: library?.series || [],
        movies: library?.movies || [],
        universes: library?.universes || [],
        other: library?.other || [],
        ignored: library?.ignored || [],
    }), [library]);
    const parents = useMemo(
        () => [...groups.universes, ...groups.ignored.filter(p => p.type === 'parent')],
        [groups],
    );

    const summary = useMemo(() => {
        const items = [...groups.series, ...groups.movies];
        const total = items.reduce((n, i) => n + (i.episode_count || 0), 0);
        const done = items.reduce((n, i) => n + (i.translated_count || 0), 0);
        return { titles: items.length, total, done, missing: Math.max(0, total - done), pct: total ? Math.round((done / total) * 100) : 0 };
    }, [groups]);

    const queuedProjectKey = filterStatus === 'queued'
        ? Object.keys(queueByProject).filter(k => queueByProject[k]).sort().join('\0')
        : '';
    const queuedProjectSet = useMemo(
        () => (queuedProjectKey ? new Set(queuedProjectKey.split('\0')) : null),
        [queuedProjectKey],
    );

    // Sorted once per tab and sort order; a search or a filter only takes titles out. The list follows the search box
    // at lower priority, so typing stays smooth in a big library.
    const sortedEntries = useMemo(() => sortLibraryEntries(groups[tab] || [], sortBy), [groups, tab, sortBy]);
    const deferredSearch = useDeferredValue(search);
    const visible = useMemo(() => {
        const q = deferredSearch.trim().toLowerCase();
        const list = [];
        for (const { item, searchName } of sortedEntries) {
            if (q && !searchName.includes(q)) continue;
            if (!matchesStatus(item, filterStatus, queuedProjectSet)) continue;
            if (filterPriority !== 'all' && itemPriority(item) !== filterPriority) continue;
            list.push(item);
        }
        return list;
    }, [sortedEntries, deferredSearch, filterStatus, filterPriority, queuedProjectSet]);

    const tabs = [
        { id: 'series', label: 'Series', icon: Tv, count: groups.series.length },
        { id: 'movies', label: 'Movies', icon: Film, count: groups.movies.length },
        ...(groups.universes.length ? [{ id: 'universes', label: 'Universes', icon: Layers, count: groups.universes.length }] : []),
        { id: 'other', label: 'Other', icon: Folder, count: groups.other.length },
        { id: 'ignored', label: 'Ignored', icon: EyeOff, count: groups.ignored.length },
    ];

    // Another tab, search, filter or order starts again with the first rows.
    const showFirstPage = () => { if (shown !== PAGE) setShown(PAGE); };
    const changeTab = (id) => { setTab(id); setSelected(new Set()); showFirstPage(); };
    const changeSearch = (value) => { setSearch(value); showFirstPage(); };
    const changeFilterStatus = (value) => { setFilterStatus(value); showFirstPage(); };
    const changeFilterPriority = (value) => { setFilterPriority(value); showFirstPage(); };
    const changeSortBy = (value) => { setSortBy(value); showFirstPage(); };
    // The first time the library arrives, open on a tab that has something in it (a library of your own
    // projects only, or only movies, should not greet you with an empty Series tab).
    const tabChosen = useRef(false);
    useEffect(() => {
        if (tabChosen.current || !library) return;
        tabChosen.current = true;
        if (groups[tab]?.length) return;
        const first = ['series', 'movies', 'other'].find(id => groups[id].length);
        if (first && first !== tab) setTab(first);
    }, [library, groups, tab]);
    // Bulk actions work on what is shown: a selected title that the search or a filter hides is deselected.
    useEffect(() => {
        setSelected(prev => {
            if (prev.size === 0) return prev;
            let kept = 0;
            for (let i = 0; i < visible.length && kept < prev.size; i += 1) {
                if (prev.has(visible[i].name)) kept += 1;
            }
            if (kept === prev.size) return prev;
            const next = new Set();
            for (const item of visible) if (prev.has(item.name)) next.add(item.name);
            return next;
        });
    }, [visible]);

    // ------------------------------------------------------------------ actions

    const toggle = useCallback((name) => {
        setSelected(prev => {
            const next = new Set(prev);
            if (next.has(name)) next.delete(name);
            else next.add(name);
            return next;
        });
    }, []);

    const allSelected = visible.length > 0 && visible.every(i => selected.has(i.name));
    const toggleAll = () => setSelected(allSelected ? new Set() : new Set(visible.map(i => i.name)));

    const startSync = async (options) => {
        setSyncing(true);
        setUnreachablePaths([]);
        try {
            let res;
            if (options.source === 'sonarr') res = await api.syncSonarr(options);
            else if (options.source === 'radarr') res = await api.syncRadarr(options);
            else res = await api.syncArrAll(options);
            if (res.data?.job_id) {
                setSyncJobId(res.data.job_id);
                const label = options.source === 'sonarr' ? 'Sonarr' : options.source === 'radarr' ? 'Radarr' : 'Sonarr and Radarr';
                addJob(res.data.job_id, 'arr_sync', `Syncing ${label}...`, { link: '/' });
            } else {
                setSyncing(false);
            }
        } catch (err) {
            setSyncing(false);
            toast.error(`Could not start the sync: ${err.response?.data?.detail || err.message}`);
        }
    };

    const translateAllMissing = async () => {
        setTranslatingAll(true);
        try {
            const res = await api.enqueueAllMissing();
            const queued = res.data?.enqueued_count ?? 0;
            if (res.data?.job_id) {
                addJob(res.data.job_id, 'translate_missing_library', 'Looking for subtitles inside videos...', { link: '/activity' });
            }
            toast.success(`${queued ? `Queued ${queued} now` : 'Nothing with an imported subtitle to queue'}; looking for subtitles inside videos in the background.`);
            refreshActivity();
        } catch (err) {
            toast.error(`Could not queue the missing translations: ${err.response?.data?.detail || err.message}`);
        } finally {
            setTranslatingAll(false);
            setConfirmAll(false);
        }
    };

    const translateMissing = useCallback(async (item) => {
        setTranslatingProject(item.name);
        try {
            const res = await api.enqueueMissing(item.name);
            toast.success(`${item.show_name || item.name}: ${describeEnqueueResult(res.data || {})}`);
            if (res.data?.error) toast.warning(res.data.error);
            refreshActivity();
        } catch (err) {
            toast.error(`Could not queue ${item.show_name || item.name}: ${err.response?.data?.detail || err.message}`);
        } finally {
            setTranslatingProject('');
        }
    }, [toast, refreshActivity]);

    const setPriority = useCallback(async (names, priority) => {
        try {
            if (names.length === 1) await api.updateProjectPriority(names[0], priority);
            else await api.bulkUpdateProjectPriority(names, priority);
            toast.success(names.length === 1 ? `Priority set to ${priority}.` : `${names.length} titles set to ${priority}.`);
            await loadLibrary();
            refreshActivity();
        } catch (err) {
            toast.error(`Could not change the priority: ${err.response?.data?.detail || err.message}`);
        }
    }, [toast, loadLibrary, refreshActivity]);
    const changePriority = useCallback((name, priority) => setPriority([name], priority), [setPriority]);

    const bulkPriority = async (priority) => {
        setBulkBusy(true);
        await setPriority(Array.from(selected), priority);
        setSelected(new Set());
        setBulkBusy(false);
    };

    const bulkTranslate = async () => {
        setBulkBusy(true);
        const items = visible.filter(i => selected.has(i.name) && i.arr_source && itemPriority(i) !== 'ignored');
        let queued = 0;
        for (const item of items) {
            try {
                const res = await api.enqueueMissing(item.name);
                queued += (res.data?.queued_for_translation ?? res.data?.enqueued_count ?? 0) + (res.data?.queued_for_extraction ?? 0);
            } catch (err) {
                toast.error(`${item.show_name || item.name}: ${err.response?.data?.detail || err.message}`);
            }
        }
        toast.success(`Queued ${queued} item${queued === 1 ? '' : 's'} from ${items.length} title${items.length === 1 ? '' : 's'}.`);
        setSelected(new Set());
        setBulkBusy(false);
        refreshActivity();
    };

    const extractFromVideo = useCallback(async (item) => {
        try {
            const res = await api.batchExtractEmbedded(item.name, {});
            if (res.data?.job_id) {
                addJob(res.data.job_id, 'batch_extract_embedded', `Extracting subtitles for ${item.show_name || item.name}...`, { link: `/project/${encodeURIComponent(item.name)}` });
            }
            toast.success('Extracting subtitles from the video files.');
        } catch (err) {
            toast.error(`Could not start the extraction: ${err.response?.data?.detail || err.message}`);
        }
    }, [addJob, toast]);
    const inspectTracks = useCallback((item) => setEmbeddedTarget({ project: item.name, episode: item.name }), []);

    // ------------------------------------------------------------------ render

    const subtitle = library
        ? [
            `${summary.titles} title${summary.titles === 1 ? '' : 's'}`,
            summary.total ? `${summary.pct}% translated` : null,
            summary.missing ? `${summary.missing} episode${summary.missing === 1 ? '' : 's'} missing` : null,
            activeCount ? `${activeCount} in queue` : null,
            library.last_sync ? `synced ${new Date(library.last_sync).toLocaleString()}` : 'not synced yet',
        ].filter(Boolean).join(' · ')
        : 'Loading...';

    const clearFilters = () => {
        setSearch('');
        setFilterStatus('all');
        setFilterPriority('all');
        showFirstPage();
    };

    const emptyFor = () => {
        if (groups[tab]?.length > 0) {   // the tab has titles; the search or the filters hide them all
            return (
                <EmptyState
                    icon={Search}
                    title="Nothing matches these filters"
                    description="Clear the search or the filters to see everything in this tab."
                    action={<Button onClick={clearFilters}>Clear filters</Button>}
                />
            );
        }
        if (tab === 'other') {
            return (
                <EmptyState
                    icon={Folder}
                    title="No projects of your own"
                    description="Projects that do not come from Sonarr or Radarr appear here, for subtitle files you add yourself. Start one with New project."
                />
            );
        }
        if (tab === 'ignored') {
            return <EmptyState icon={EyeOff} title="No ignored titles" description="Titles set to Ignored are skipped by automatic translation. They stay in the library and you can still translate them by hand." />;
        }
        if (!arrConfigured) {
            return (
                <EmptyState
                    icon={Library}
                    title="Connect Sonarr or Radarr"
                    description="Omnisub imports your library from them. You can also add a project of your own in the Other tab."
                    action={<Link to="/settings?section=connections"><Button variant="primary">Open connection settings</Button></Link>}
                />
            );
        }
        return (
            <EmptyState
                icon={tab === 'movies' ? Film : Tv}
                title={library?.last_sync ? `No ${tab === 'movies' ? 'movies' : 'series'} found` : 'The library is empty'}
                description={library?.last_sync ? 'If you added titles recently, run Sync now again.' : 'Sync now imports your titles from Sonarr and Radarr.'}
            />
        );
    };

    return (
        <Page>
            <PageHeader
                title="Library"
                subtitle={subtitle}
                actions={(
                    <>
                        <Button variant="primary" icon={RefreshCw} loading={syncing} disabled={!arrConfigured} onClick={() => startSync(getSavedSyncOptions())}
                            title={arrConfigured ? 'Import new titles and episodes from Sonarr and Radarr' : 'Connect Sonarr or Radarr first'}>
                            {syncing ? 'Syncing...' : 'Sync now'}
                        </Button>
                        <Button icon={Languages} disabled={!arrConfigured || summary.titles === 0} onClick={() => setConfirmAll(true)}>
                            Translate all missing
                        </Button>
                        <Button variant="ghost" icon={Settings2} onClick={() => setSyncModalOpen(true)} title="Choose what a sync scans">
                            <span className="hidden sm:inline">Sync options</span>
                            <span className="sm:hidden">Options</span>
                        </Button>
                    </>
                )}
            />

            {syncing && (
                <Card className="mb-5">
                    <div className="flex items-center gap-3">
                        <RefreshCw size={16} className="shrink-0 animate-spin text-indigo-500" />
                        <div className="min-w-0 flex-1">
                            <p className="truncate text-sm text-gray-700 dark:text-gray-200">{syncJob?.message || 'Starting the sync...'}</p>
                            <ProgressBar value={syncJob?.progress || 0} label={syncJob?.message || 'Library sync progress'} className="mt-2" />
                        </div>
                        <span className="text-xs tabular-nums text-muted">{Math.round(syncJob?.progress || 0)}%</span>
                    </div>
                </Card>
            )}

            <Tabs idPrefix="library" tabs={tabs} value={tab} onChange={changeTab} />

            <TabPanel idPrefix="library" tabId={tab}>
            <div className="mb-4 flex flex-wrap items-center gap-2">
                <div className="relative min-w-[12rem] flex-1 sm:max-w-xs">
                    <Search size={14} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-icon-muted" aria-hidden="true" />
                    <input
                        type="search"
                        className={`${INPUT} pl-8`}
                        placeholder="Search titles"
                        aria-label="Search titles"
                        value={search}
                        onChange={e => changeSearch(e.target.value)}
                    />
                </div>
                <select className={`${INPUT} !w-auto`} aria-label="Filter by status" value={filterStatus} onChange={e => changeFilterStatus(e.target.value)}>
                    <option value="all">Any status</option>
                    <option value="translated">Complete</option>
                    <option value="pending">Not complete</option>
                    <option value="no_subs">No subtitles yet</option>
                    <option value="queued">In the queue</option>
                </select>
                <select className={`${INPUT} !w-auto`} aria-label="Filter by priority" value={filterPriority} onChange={e => changeFilterPriority(e.target.value)}>
                    <option value="all">Any priority</option>
                    <option value="high">High</option>
                    <option value="normal">Normal</option>
                    <option value="low">Low</option>
                    <option value="ignored">Ignored</option>
                </select>
                <select className={`${INPUT} !w-auto`} aria-label="Sort" value={sortBy} onChange={e => changeSortBy(e.target.value)}>
                    <option value="name">Sort by name</option>
                    <option value="priority">Sort by priority</option>
                    <option value="missing">Sort by most missing</option>
                </select>
                {tab === 'other' && (
                    <Button variant="primary" icon={FolderPlus} className="ml-auto" onClick={() => setNewProjectOpen(true)}>New project</Button>
                )}
            </div>

            {loading ? (
                <Spinner label="Loading the library..." />
            ) : visible.length === 0 ? (
                <Card padded={false}>{emptyFor()}</Card>
            ) : (
                <Card padded={false} bodyClassName="">
                    <div className="flex items-center gap-3 border-b border-gray-100 px-4 py-2 text-xs text-gray-500 dark:border-gray-750 dark:text-gray-400 sm:px-5">
                        <input
                            type="checkbox"
                            checked={allSelected}
                            onChange={toggleAll}
                            className="h-4 w-4 rounded border-gray-300 text-indigo-600 focus:ring-indigo-500 dark:border-gray-600"
                            aria-label="Select all shown titles"
                        />
                        <span>{visible.length} title{visible.length === 1 ? '' : 's'}{selected.size ? ` · ${selected.size} selected` : ''}</span>
                    </div>
                    <ul className="divide-y divide-gray-100 dark:divide-gray-750">
                        {visible.slice(0, shown).map(item => (
                            <LibraryRow
                                key={item.name}
                                item={item}
                                queued={queueByProject[item.name]?.queued || 0}
                                running={queueByProject[item.name]?.running || 0}
                                selected={selected.has(item.name)}
                                onToggle={toggle}
                                onPriorityChange={changePriority}
                                onTranslateMissing={translateMissing}
                                translating={translatingProject === item.name}
                                onInspectTracks={inspectTracks}
                                onExtract={extractFromVideo}
                            />
                        ))}
                    </ul>
                    {visible.length > shown && (
                        <div className="border-t border-gray-100 px-4 py-3 text-center dark:border-gray-750">
                            <Button variant="ghost" onClick={() => setShown(n => n + PAGE)}>
                                Show {Math.min(PAGE, visible.length - shown)} more of {visible.length - shown}
                            </Button>
                        </div>
                    )}
                </Card>
            )}
            </TabPanel>

            {unreachablePaths.length > 0 && (
                <Card className="mt-5" title="Some subtitle paths could not be reached" subtitle="Check the path mappings in the connection settings."
                    actions={<IconButton icon={X} label="Dismiss" onClick={() => setUnreachablePaths([])} />}>
                    <ul className="space-y-1 font-mono text-xs text-amber-700 dark:text-amber-400">
                        {unreachablePaths.map(p => (
                            <li key={p} className="flex items-center gap-2">
                                <AlertTriangle size={12} className="shrink-0" />
                                <Link to={`/settings?section=connections&test_path=${encodeURIComponent(p)}`} className="break-all underline">{p}</Link>
                            </li>
                        ))}
                    </ul>
                </Card>
            )}

            {selected.size > 0 && (
                <div className="fixed inset-x-3 bottom-4 z-40 mx-auto flex max-w-2xl flex-wrap items-center justify-center gap-2 rounded-xl border border-gray-200 bg-white p-3 shadow-lg dark:border-gray-700 dark:bg-gray-850">
                    <span className="mr-1 text-sm font-medium text-gray-800 dark:text-gray-100">{selected.size} selected</span>
                    <Button size="sm" disabled={bulkBusy} onClick={() => bulkPriority('high')}>High</Button>
                    <Button size="sm" disabled={bulkBusy} onClick={() => bulkPriority('normal')}>Normal</Button>
                    <Button size="sm" disabled={bulkBusy} onClick={() => bulkPriority('low')}>Low</Button>
                    <Button size="sm" disabled={bulkBusy} onClick={() => bulkPriority('ignored')}>Ignore</Button>
                    <Button size="sm" icon={Layers} disabled={bulkBusy} onClick={() => setUniverseFor([...selected])}
                        title="Let these titles share one glossary, context guide and characters">Universe…</Button>
                    <Button size="sm" variant="primary" icon={Languages} loading={bulkBusy} onClick={bulkTranslate}>Translate missing</Button>
                    <Button size="sm" variant="ghost" onClick={() => setSelected(new Set())}>Clear</Button>
                </div>
            )}

            {confirmAll && (
                <ConfirmDialog
                    open={confirmAll}
                    title="Translate all missing?"
                    message={summary.missing
                        ? `${summary.missing} episode${summary.missing === 1 ? '' : 's'} across ${summary.titles} titles have no translation yet. They are queued now. Omnisub also looks for subtitles inside your video files in the background and queues those.`
                        : 'Every imported episode is translated. Omnisub will still look for subtitles inside your video files and queue any it finds.'}
                    confirmLabel="Queue them"
                    busy={translatingAll}
                    onConfirm={translateAllMissing}
                    onCancel={() => setConfirmAll(false)}
                />
            )}

            {syncModalOpen && (
                <LibrarySyncModal
                    isOpen={syncModalOpen}
                    onClose={() => setSyncModalOpen(false)}
                    onConfirm={startSync}
                />
            )}

            {newProjectOpen && (
                <NewProjectModal
                    open={newProjectOpen}
                    onClose={() => setNewProjectOpen(false)}
                    onCreated={loadLibrary}
                    parents={parents}
                    defaultLanguage={defaultLanguage}
                />
            )}

            {universeFor?.length > 0 && (
                <AddToUniverseModal
                    titles={universeFor}
                    universes={groups.universes}
                    onClose={() => setUniverseFor(null)}
                    onDone={() => { setUniverseFor(null); setSelected(new Set()); loadLibrary(); }}
                />
            )}

            {embeddedTarget && (
                <EmbeddedTracksModal
                    isOpen={!!embeddedTarget}
                    onClose={() => setEmbeddedTarget(null)}
                    projectName={embeddedTarget?.project}
                    episodeName={embeddedTarget?.episode}
                    onExtractionComplete={loadLibrary}
                />
            )}
        </Page>
    );
}
