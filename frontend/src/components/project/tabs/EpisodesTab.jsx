import { memo, useCallback, useDeferredValue, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { AlertTriangle, BookPlus, ChevronDown, ChevronRight, Download, Film, FileText, FolderOutput, Languages, Layers, Loader2, MoreHorizontal, RotateCcw, Search, ShieldAlert, Trash2, Upload, Wrench, Clock, ListChecks } from 'lucide-react';
import { Button, Card, EmptyState, INPUT, OverflowMenu, ProgressBar, StatusChip } from '../../ui';
import { useVirtualList } from '../../../hooks/useVirtualList';
import { canTranslate, episodeCode, episodeTitle, formatDate, gapInfo, hasSourceSubtitle, lastTranslated, lineProgress, matchesFilter, seasonLabel, seasonNumber } from '../episodeUtils';

const FILTERS = [
    { id: 'all', label: 'All' },
    { id: 'translated', label: 'Translated' },
    { id: 'missing', label: 'Missing' },
    { id: 'progress', label: 'In progress' },
    { id: 'nosub', label: 'No subtitle file' },
];

const EMPTY_SET = new Set();

const GRID = 'grid items-center gap-x-3 gap-y-1.5 grid-cols-[auto_minmax(0,1fr)_auto] md:grid-cols-[1rem_minmax(0,1fr)_10rem_9rem_8rem_13rem]';

// What the translation itself looks like (independent of anything running right now).
function StatusCell({ ep, projectName }) {
    if (!hasSourceSubtitle(ep)) {
        return ep.has_media || ep.metadata?.arr_media_path
            ? <StatusChip tone="neutral" icon={Film} title="No subtitle file yet; it is taken from the video when you translate">In the video</StatusChip>
            : <StatusChip tone="warning" icon={AlertTriangle} title="No subtitle file and no video linked">No subtitle</StatusChip>;
    }
    if (!ep.translated) return <StatusChip tone="neutral">Not translated</StatusChip>;
    const gaps = gapInfo(ep);
    if (gaps.missing > 0) {
        return <StatusChip tone="warning" icon={AlertTriangle} title={`${gaps.missing} line(s) are still in the source language`}>Incomplete · {gaps.missing}</StatusChip>;
    }
    if (gaps.misplaced > 0) {
        return <StatusChip tone="danger" icon={AlertTriangle} title="Some lines carry the translation of a neighbouring line">Misaligned · {gaps.misplaced}</StatusChip>;
    }
    if (gaps.broken > 0) {
        return <StatusChip tone="danger" icon={AlertTriangle} title="Garbled text, leftover prompt text or mixed alphabets. Repair them from Sync.">Garbled · {gaps.broken}</StatusChip>;
    }
    const review = ep.needs_review_count ?? ep.metadata?.needs_review_count ?? 0;
    if (review > 0) {
        return (
            <Link to={`/review?project=${encodeURIComponent(projectName)}&episode=${encodeURIComponent(ep.name)}`} title="Open the flagged lines in Review">
                <StatusChip tone="warning" icon={AlertTriangle} className="hover:brightness-95">Review · {review}</StatusChip>
            </Link>
        );
    }
    return <StatusChip tone="success">Translated</StatusChip>;
}

function ProgressCell({ ep, entryPhase, entryProgress }) {
    if (entryPhase === 'running' && entryProgress != null) {
        return (
            <div className="min-w-[6rem] space-y-1">
                <ProgressBar value={entryProgress} label={`${ep.name} translation progress`} />
                <div className="text-xs tabular-nums text-gray-500 dark:text-gray-400">{Math.round(entryProgress)}%</div>
            </div>
        );
    }
    const p = lineProgress(ep);
    if (p) {
        return (
            <div className="min-w-[6rem] space-y-1">
                <ProgressBar value={p.done} max={p.total} tone={p.done === p.total ? 'success' : 'warning'} label={`${ep.name} translated lines progress`} />
                <div className="text-xs tabular-nums text-gray-500 dark:text-gray-400">{p.done} / {p.total} lines</div>
            </div>
        );
    }
    return <div className="text-xs tabular-nums text-gray-500 dark:text-gray-400">{ep.line_count > 0 ? `${ep.line_count} lines` : '—'}</div>;
}

function ActionCell({ ep, entryPhase, busy, onTranslate, onRetranslate }) {
    if (entryPhase) {
        const label = entryPhase === 'running' ? 'Translating…' : entryPhase === 'extracting' ? 'Extracting…' : 'Queued';
        return (
            <StatusChip tone={entryPhase === 'queued' ? 'info' : 'accent'} icon={entryPhase === 'queued' ? Clock : Loader2} spinning={entryPhase !== 'queued'}>
                {label}
            </StatusChip>
        );
    }
    const gaps = gapInfo(ep);
    const complete = ep.translated && gaps.missing === 0;
    const allowed = canTranslate(ep);
    if (complete) {
        return <Button size="sm" icon={RotateCcw} onClick={() => onRetranslate(ep)} disabled={busy} aria-label={`Retranslate ${ep.name}`}>Retranslate</Button>;
    }
    return (
        <Button size="sm" variant="primary" icon={Languages} onClick={() => onTranslate(ep.name)} disabled={busy || !allowed} aria-label={`Translate ${ep.name}`}
            title={allowed ? (ep.translated ? 'Translate the lines that are still missing' : undefined) : 'No subtitle and no video file linked to this episode'}>
            Translate
        </Button>
    );
}

// Memoized: queue ticks and selection changes re-render EpisodesTab, a row only when its own episode,
// selection, busy state, or queue phase/progress changes (the handlers passed in are stable).
const Row = memo(function Row({ rowKey, registerRow, showTopBorder, ep, projectName, selected, entryPhase, entryProgress, busy, onToggle, onTranslate, onRetranslate, onAction }) {
    const hasSource = hasSourceSubtitle(ep);
    const hasMedia = !!(ep.has_media || ep.metadata?.arr_media_path);
    const title = episodeTitle(ep);
    const date = lastTranslated(ep);
    const setRowRef = useCallback((el) => {
        registerRow?.(rowKey, el);
    }, [registerRow, rowKey]);
    const menuItems = useMemo(() => [
        { label: 'Extract subtitle from video…', icon: Layers, hidden: !hasMedia, onClick: () => onAction('tracks', ep) },
        { label: 'Write subtitle file next to the video', icon: FolderOutput, hidden: !ep.translated || !hasMedia, onClick: () => onAction('export', ep) },
        { label: 'Download subtitle', icon: Download, hidden: !ep.translated, onClick: () => onAction('download', ep) },
        { label: 'Find glossary terms', icon: BookPlus, hidden: !ep.translated, onClick: () => onAction('terms', ep) },
        { label: 'Apply SubtitleEdit fixes', icon: Wrench, hidden: !hasSource, onClick: () => onAction('fixes', ep) },
        { label: 'Check missing lines', icon: Search, hidden: !hasSource || !ep.translated, onClick: () => onAction('missing', ep) },
        { label: 'ScriptGuard check', icon: ShieldAlert, hidden: !ep.translated, onClick: () => onAction('script', ep) },
        { label: 'Delete translation', icon: Trash2, danger: true, hidden: !ep.translated, onClick: () => onAction('delete', ep) },
    ], [ep, hasMedia, hasSource, onAction]);
    return (
        <div
            ref={setRowRef}
            className={`${GRID} px-4 py-2.5 ${showTopBorder ? 'border-t border-gray-100 dark:border-gray-750' : ''} ${selected ? 'bg-indigo-50/60 dark:bg-indigo-950/20' : ''}`}
        >
            <input type="checkbox" checked={selected} onChange={(e) => onToggle(ep.name, e.nativeEvent.shiftKey)}
                aria-label={`Select ${ep.name}`} className="h-4 w-4 rounded border-gray-300 text-indigo-600" />
            <div className="min-w-0">
                <div className="flex items-center gap-2">
                    <span className="truncate text-sm font-medium text-gray-900 dark:text-white" title={ep.name}>{episodeCode(ep)}</span>
                    {ep.has_ass && <span className="rounded bg-purple-100 px-1.5 text-[10px] font-semibold uppercase text-purple-700 dark:bg-purple-950 dark:text-purple-300">ASS</span>}
                </div>
                {title && <div className="truncate text-xs text-gray-500 dark:text-gray-400" title={title}>{title}</div>}
            </div>
            <div className="col-span-2 col-start-2 flex flex-wrap items-center gap-x-4 gap-y-1 md:contents">
                <div><StatusCell ep={ep} projectName={projectName} /></div>
                <ProgressCell ep={ep} entryPhase={entryPhase} entryProgress={entryProgress} />
                <div className="text-xs text-gray-500 dark:text-gray-400">{date ? formatDate(date) : ''}</div>
            </div>
            <div className="col-start-3 row-start-1 flex items-center justify-end gap-1 md:col-start-auto md:row-start-auto">
                <ActionCell ep={ep} entryPhase={entryPhase} busy={busy} onTranslate={onTranslate} onRetranslate={onRetranslate} />
                {hasSource ? (
                    <Link to={`/project/${encodeURIComponent(projectName)}/episode/${encodeURIComponent(ep.name)}`} aria-label={`Open ${ep.name} in the editor`} title="Open in editor"
                        className="inline-flex h-8 w-8 items-center justify-center rounded-lg text-gray-500 hover:bg-gray-100 hover:text-gray-900 dark:text-gray-400 dark:hover:bg-gray-800 dark:hover:text-white">
                        <FileText size={16} />
                    </Link>
                ) : (
                    <span className="hidden h-8 w-8 md:inline-block" aria-hidden="true" />   /* keeps the buttons of every row in one column */
                )}
                <OverflowMenu label={`More actions for ${ep.name}`} items={menuItems} />
            </div>
        </div>
    );
});

function SeasonCheckbox({ names, selected, onToggle, label = 'Select the whole season' }) {
    const ref = useRef(null);
    const count = names.filter(n => selected.has(n)).length;
    useEffect(() => {
        if (ref.current) ref.current.indeterminate = count > 0 && count < names.length;
    }, [count, names.length]);
    return <input ref={ref} type="checkbox" checked={names.length > 0 && count === names.length} onChange={onToggle}
        aria-label={label} title={label} className="h-4 w-4 rounded border-gray-300 text-indigo-600" />;
}

const SeasonHeaderRow = memo(function SeasonHeaderRow({ rowKey, registerRow, season, names, total, isCollapsed, isFirst, selected, onToggleMultiple, onToggleSeason }) {
    const setRowRef = useCallback((el) => {
        registerRow?.(rowKey, el);
    }, [registerRow, rowKey]);
    return (
        <div
            ref={setRowRef}
            className={`flex items-center gap-3 border-b border-gray-100 bg-gray-50 px-4 py-2 dark:border-gray-750 dark:bg-gray-900/40 ${isFirst ? '' : 'border-t'}`}
        >
            <SeasonCheckbox names={names} selected={selected} onToggle={() => onToggleMultiple(names)} />
            <button type="button" onClick={() => onToggleSeason(season)} aria-expanded={!isCollapsed}
                className="flex flex-1 items-center gap-2 text-left text-sm font-semibold text-gray-900 dark:text-white">
                {isCollapsed ? <ChevronRight size={16} /> : <ChevronDown size={16} />}
                {seasonLabel(season)}
            </button>
            <span className="text-xs tabular-nums text-gray-500 dark:text-gray-400">{total.done} / {total.total} translated</span>
        </div>
    );
});

const EpisodesTab = ({
    projectName, episodes, selection, queue, busy,
    onTranslate, onAction, onUpload, onBulk,
}) => {
    const [search, setSearch] = useState('');
    const deferredSearch = useDeferredValue(search);
    const [filter, setFilter] = useState('all');
    const [collapsed, setCollapsed] = useState({});
    const { selected, toggleEpisode, toggleMultiple, clearSelection } = selection;

    // Derive a stable membership key from active episode names so progress-only queue ticks
    // do not recompute counts, visible, visibleNames, seasons, or flattened virtual items.
    const queueMembershipKey = useMemo(() => {
        if (!queue || queue.size === 0) return '';
        const names = [];
        queue.forEach((_, name) => names.push(name));
        names.sort();
        return names.join('\0');
    }, [queue]);

    const activeQueueNames = useMemo(() => {
        if (!queueMembershipKey) return EMPTY_SET;
        return new Set(queueMembershipKey.split('\0'));
    }, [queueMembershipKey]);

    const counts = useMemo(() => {
        let translated = 0;
        let missing = 0;
        let progress = 0;
        let nosub = 0;
        for (let i = 0; i < episodes.length; i += 1) {
            const ep = episodes[i];
            if (ep.translated) translated += 1;
            if (!ep.translated || gapInfo(ep).missing > 0) missing += 1;
            if (activeQueueNames.has(ep.name)) progress += 1;
            if (!hasSourceSubtitle(ep)) nosub += 1;
        }
        return {
            all: episodes.length,
            translated,
            missing,
            progress,
            nosub,
        };
    }, [episodes, activeQueueNames]);

    const filterActiveQueueNames = filter === 'progress' ? activeQueueNames : EMPTY_SET;

    const visible = useMemo(() => {
        const q = deferredSearch.trim().toLowerCase();
        return episodes.filter(ep => matchesFilter(ep, filter, filterActiveQueueNames.has(ep.name))
            && (!q || ep.name.toLowerCase().includes(q) || episodeTitle(ep).toLowerCase().includes(q)));
    }, [episodes, deferredSearch, filter, filterActiveQueueNames]);

    const visibleRef = useRef(visible);
    visibleRef.current = visible;

    const visibleNames = useMemo(() => visible.map(e => e.name), [visible]);

    const seasons = useMemo(() => {
        const bySeason = new Map();
        visible.forEach(ep => {
            const n = seasonNumber(ep);
            if (!bySeason.has(n)) bySeason.set(n, []);
            bySeason.get(n).push(ep);
        });
        return [...bySeason.entries()]
            .sort((a, b) => a[0] - b[0])
            .map(([n, eps]) => [n, eps, eps.map(e => e.name)]);
    }, [visible]);

    const handleToggle = useCallback((name, shift) => {
        toggleEpisode(name, shift, visibleRef.current);
    }, [toggleEpisode]);

    const handleTranslateRow = useCallback((epName) => {
        onTranslate([epName]);
    }, [onTranslate]);

    const handleRetranslateRow = useCallback((ep) => {
        onAction('retranslate', ep);
    }, [onAction]);

    const totalsBySeason = useMemo(() => {
        const t = new Map();
        episodes.forEach(ep => {
            const n = seasonNumber(ep);
            const cur = t.get(n) || { done: 0, total: 0 };
            cur.total += 1;
            if (ep.translated) cur.done += 1;
            t.set(n, cur);
        });
        return t;
    }, [episodes]);

    const toggleSeason = useCallback((n) => setCollapsed(prev => ({ ...prev, [n]: !prev[n] })), []);
    const showSeasonHeaders = seasons.length > 1 || (seasons.length === 1 && seasons[0][0] > 0);

    const flatItems = useMemo(() => {
        const items = [];
        for (let sIdx = 0; sIdx < seasons.length; sIdx += 1) {
            const [n, eps, names] = seasons[sIdx];
            const total = totalsBySeason.get(n) || { done: 0, total: eps.length };
            const isCollapsed = !!collapsed[n] && showSeasonHeaders;
            if (showSeasonHeaders) {
                items.push({
                    type: 'season',
                    key: `season-${n}`,
                    season: n,
                    names,
                    total,
                    isCollapsed,
                    isFirst: items.length === 0,
                });
            }
            if (!isCollapsed) {
                for (let eIdx = 0; eIdx < eps.length; eIdx += 1) {
                    const ep = eps[eIdx];
                    items.push({
                        type: 'episode',
                        key: `ep-${ep.name}`,
                        ep,
                        showTopBorder: eIdx > 0,
                    });
                }
            }
        }
        return items;
    }, [seasons, showSeasonHeaders, collapsed, totalsBySeason]);

    const getVirtualItemKey = useCallback((index) => flatItems[index]?.key ?? `idx-${index}`, [flatItems]);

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
        count: flatItems.length,
        getItemKey: getVirtualItemKey,
        estimateSize: 56,
        overscan: 8,
        fallbackCount: 40,
    });

    const renderedItems = useMemo(
        () => flatItems.slice(startIndex, endIndex),
        [flatItems, startIndex, endIndex]
    );

    useEffect(() => {
        resetScroll();
    }, [filter, deferredSearch, projectName, resetScroll]);

    return (
        <div className="space-y-4">
            <Card padded={false}>
                <div className="flex flex-wrap items-center gap-3 p-3 sm:px-4">
                    <div className="relative w-full sm:w-64">
                        <Search size={15} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-icon-muted" aria-hidden="true" />
                        <input type="search" value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search episodes" aria-label="Search episodes" className={`${INPUT} pl-9`} />
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                        {FILTERS.map(f => (
                            <button key={f.id} type="button" onClick={() => setFilter(f.id)} aria-pressed={filter === f.id}
                                className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium transition-colors ${filter === f.id
                                    ? 'border-indigo-600 bg-indigo-600 text-white'
                                    : 'border-gray-200 text-gray-600 hover:bg-gray-50 dark:border-gray-700 dark:text-gray-300 dark:hover:bg-gray-800'}`}>
                                {f.label}
                                <span className={`tabular-nums ${filter === f.id ? 'text-indigo-100' : 'text-muted'}`}>{counts[f.id]}</span>
                            </button>
                        ))}
                    </div>
                    <label className="ml-auto inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-lg border border-gray-250 bg-white px-2.5 text-xs font-medium text-gray-800 hover:bg-gray-50 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-100 dark:hover:bg-gray-750">
                        <input type="file" multiple accept=".srt,.ass,.ssa,.vtt" onChange={onUpload} className="hidden" />
                        <Upload size={14} /> Upload subtitles
                    </label>
                </div>
            </Card>

            <Card padded={false}>
                <div
                    ref={scrollContainerRef}
                    onScroll={handleScroll}
                    data-testid="episodes-list-scroll"
                    style={{ overflowAnchor: 'none' }}
                    className="max-h-[70vh] overflow-y-auto rounded-xl"
                >
                    {visible.length === 0 ? (
                        <EmptyState icon={Film}
                            title={episodes.length === 0 ? 'No episodes yet' : 'No episodes match'}
                            description={episodes.length === 0 ? 'Sync the title with Sonarr/Radarr, or upload subtitle files.' : 'Try another filter or clear the search.'} />
                    ) : (
                        <div role="table" aria-label="Episodes">
                            <div role="row" className={`${GRID} sticky top-0 z-10 hidden border-b border-gray-100 bg-white/95 px-4 py-2 text-xs font-medium uppercase tracking-wide text-gray-500 backdrop-blur-sm dark:border-gray-750 dark:bg-gray-850/95 dark:text-gray-400 md:grid`}>
                                <SeasonCheckbox names={visibleNames} selected={selected} onToggle={() => toggleMultiple(visibleNames)} label="Select every episode shown" />
                                <span>Episode</span><span>Status</span><span>Lines</span><span>Last translated</span><span className="text-right">Actions</span>
                            </div>
                            <div ref={listContainerRef}>
                                {topSpacerHeight > 0 && (
                                    <div aria-hidden="true" data-virtual-spacer="top" style={{ height: topSpacerHeight }} />
                                )}
                                {renderedItems.map((item) => {
                                    if (item.type === 'season') {
                                        return (
                                            <SeasonHeaderRow
                                                key={item.key}
                                                rowKey={item.key}
                                                registerRow={registerRow}
                                                season={item.season}
                                                names={item.names}
                                                total={item.total}
                                                isCollapsed={item.isCollapsed}
                                                isFirst={item.isFirst}
                                                selected={selected}
                                                onToggleMultiple={toggleMultiple}
                                                onToggleSeason={toggleSeason}
                                            />
                                        );
                                    }
                                    const entry = queue.get(item.ep.name);
                                    return (
                                        <Row
                                            key={item.key}
                                            rowKey={item.key}
                                            registerRow={registerRow}
                                            showTopBorder={item.showTopBorder}
                                            ep={item.ep}
                                            projectName={projectName}
                                            busy={busy}
                                            selected={selected.has(item.ep.name)}
                                            entryPhase={entry?.phase ?? null}
                                            entryProgress={entry?.progress ?? null}
                                            onToggle={handleToggle}
                                            onTranslate={handleTranslateRow}
                                            onRetranslate={handleRetranslateRow}
                                            onAction={onAction}
                                        />
                                    );
                                })}
                                {bottomSpacerHeight > 0 && (
                                    <div aria-hidden="true" data-virtual-spacer="bottom" style={{ height: bottomSpacerHeight }} />
                                )}
                            </div>
                        </div>
                    )}
                </div>
            </Card>

            {selected.size > 0 && (
                <div className="fixed inset-x-4 bottom-4 z-40 mx-auto flex max-w-xl flex-wrap items-center justify-between gap-3 rounded-xl border border-gray-200 bg-white p-3 shadow-xl dark:border-gray-700 dark:bg-gray-850">
                    <div className="flex items-center gap-2 text-sm text-gray-700 dark:text-gray-200">
                        <ListChecks size={16} className="text-indigo-600" />
                        <span className="font-medium">{selected.size} selected</span>
                        <button type="button" onClick={clearSelection} className="text-xs text-muted underline hover:text-gray-900 dark:hover:text-white">Clear</button>
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                        <Button size="sm" variant="primary" icon={Languages} disabled={busy} onClick={() => onBulk('translate')}>Translate…</Button>
                        <Button size="sm" icon={Film} onClick={() => onBulk('extract')}>Extract…</Button>
                        <OverflowMenu label="More actions for the selected episodes" icon={MoreHorizontal} align="right" items={[
                            { label: 'Find glossary terms', icon: BookPlus, onClick: () => onBulk('terms') },
                            { label: 'Write subtitle files next to the videos', icon: FolderOutput, onClick: () => onBulk('export') },
                            { label: 'Download as ZIP', icon: Download, onClick: () => onBulk('download') },
                            { label: 'Apply SubtitleEdit fixes', icon: Wrench, onClick: () => onBulk('fixes') },
                            { label: 'Delete translation', icon: Trash2, danger: true, onClick: () => onBulk('delete') },
                        ]} />
                    </div>
                </div>
            )}

        </div>
    );
};

export default memo(EpisodesTab);
