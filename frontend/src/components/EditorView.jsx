import React, { useState, useRef, useEffect, useLayoutEffect, useCallback, useMemo, useDeferredValue } from 'react';
import { motion } from 'framer-motion';
import { Download, Book, X, Save, Trash2, Search, FolderOutput, ArrowUp, ArrowDown, RotateCcw, Loader2, RefreshCw, Check, Undo2 } from 'lucide-react';
import GlossaryEditor from './GlossaryEditor';
import ReviewLineResolver from './ReviewLineResolver';
import { api } from '../api';
import { useToast } from '../context/ToastContext';
import { Button, IconButton, Modal } from './ui';
import { useDialogs } from '../context/DialogContext';
import { useVirtualList } from '../hooks/useVirtualList';

function getDurationSeconds(timecode) {
    if (!timecode || !timecode.includes('-->')) return 0;
    try {
        const [startStr, endStr] = timecode.split('-->').map(s => s.trim());
        const parseTc = (t) => {
            const parts = t.replace(',', '.').split(':');
            if (parts.length === 3) {
                return parseFloat(parts[0]) * 3600 + parseFloat(parts[1]) * 60 + parseFloat(parts[2]);
            }
            return 0;
        };
        const duration = parseTc(endStr) - parseTc(startStr);
        return duration > 0 ? duration : 0;
    } catch {
        return 0;
    }
}

// "00:01:02,345 --> 00:01:04,000" as two short lines ("01:02.345", "01:04.000"): the full form wrapped
// over three lines in its narrow column and made every row taller than its text.
function shortTimes(timecode) {
    if (!timecode || !timecode.includes('-->')) return [timecode || '', ''];
    const short = (t) => t.trim().replace(',', '.').replace(/^00:/, '');
    const [start, end] = timecode.split('-->');
    return [short(start), short(end)];
}

function TimeCell({ timecode }) {
    const [start, end] = shortTimes(timecode);
    return (
        <div className="hidden sm:flex flex-col justify-center gap-0.5 px-2 py-3 text-[11px] leading-tight font-mono tabular-nums text-muted border-r border-gray-100 dark:border-gray-700" title={timecode}>
            <span>{start}</span>
            {end && <span className="text-gray-300 dark:text-gray-600">{end}</span>}
        </div>
    );
}

function isTranslatable(item) {
    if (!item) return false;
    if (item.translatable === false) return false;
    if (item._ass && item._ass.translatable === false) return false;
    return true;
}

function getCueKey(item, idx) {
    return item.id ?? idx;
}

function getCueFlags(item) {
    return {
        isUntranslated: isTranslatable(item) && !item.translated && !item.needs_review,
        isReview: !!item.needs_review,
        isEdited: !!(item.is_edited || item.tm_user_edited),
    };
}

function matchesCueStatus(flags, filterStatus) {
    if (filterStatus === 'untranslated') return flags.isUntranslated;
    if (filterStatus === 'review') return flags.isReview;
    if (filterStatus === 'edited') return flags.isEdited;
    return true;
}

function getCachedStaticLower(cache, key, item) {
    const original = item.original || '';
    const timecode = item.timecode || '';
    const cached = cache.get(key);
    if (cached && cached.original === original && cached.timecode === timecode) {
        return cached;
    }
    const entry = {
        original,
        originalLower: original.toLowerCase(),
        timecode,
        timecodeLower: timecode.toLowerCase(),
    };
    cache.set(key, entry);
    return entry;
}

function matchesCueQuery(cache, key, item, query) {
    if (!query) return true;
    const staticLower = getCachedStaticLower(cache, key, item);
    if (staticLower.originalLower.includes(query) || staticLower.timecodeLower.includes(query)) {
        return true;
    }
    return (item.translated || '').toLowerCase().includes(query);
}

// Memoized row: only re-renders when its own `item` (or isLoading/selected) changes. With
// stable callbacks below, editing one line no longer re-renders the whole episode — big win
// for long episodes where the old inline data.map() rebuilt every row on each keystroke.
const SubtitleRow = React.memo(function SubtitleRow({
    item, idx, isLoading, projectName, episodeName, selected, retranslating, initialConformance,
    onChangeTranslation, onResolved, onUpdateTm, onToggleSelect, onDeleteLine, onSave, onRetranslate,
    registerRow, registerTextarea, onFocusNextCue
}) {
    const rowKey = item.id ?? idx;
    const rowRef = useCallback((el) => {
        registerRow?.(rowKey, el);
    }, [registerRow, rowKey]);

    const textareaRef = useCallback((el) => {
        registerTextarea?.(idx, el);
    }, [registerTextarea, idx]);

    const resolverLine = useMemo(
        () => (item.needs_review ? { ...item, index: idx } : null),
        [item, idx]
    );
    const handleResolverUpdateLineText = useCallback(
        (lineIndex, newText) => onChangeTranslation(item.id != null ? item.id : lineIndex, newText, idx),
        [onChangeTranslation, item.id, idx]
    );
    const selectCell = (
        <div className="hidden sm:flex p-2 pt-4 border-r border-gray-100 dark:border-gray-700 flex-col items-center gap-1.5">
            <input
                type="checkbox"
                checked={selected}
                aria-label={`Select cue ${idx + 1}`}
                onChange={() => onToggleSelect(item.id)}
                className="w-4 h-4 rounded border-gray-300 dark:border-gray-600 text-indigo-600 focus:ring-indigo-500"
            />
            <span className="text-[10px] font-mono text-gray-300 dark:text-gray-600 select-none">{idx + 1}</span>
            <IconButton
                icon={Trash2}
                label={`Delete cue ${idx + 1}`}
                density="compact"
                size={13}
                onClick={() => onDeleteLine(idx)}
                className="opacity-0 group-hover:opacity-100 focus-visible:opacity-100 text-gray-300 dark:text-gray-600 hover:text-red-500 hover:bg-red-50 dark:hover:bg-red-900/20"
            />
        </div>
    );

    const mobileHeader = (
        <div className="flex sm:hidden items-center justify-between px-3 py-1.5 bg-gray-50/90 dark:bg-gray-800/90 border-b border-gray-100 dark:border-gray-700 text-xs">
            <div className="flex items-center gap-2">
                <input
                    type="checkbox"
                    checked={selected}
                    aria-label={`Select cue ${idx + 1}`}
                    onChange={() => onToggleSelect(item.id)}
                    className="w-4 h-4 rounded border-gray-300 dark:border-gray-600 text-indigo-600 focus:ring-indigo-500"
                />
                <span className="font-bold text-gray-700 dark:text-gray-300">Cue #{idx + 1}</span>
                <span className="font-mono text-[11px] text-muted">{item.timecode}</span>
            </div>
            <IconButton
                icon={Trash2}
                label={`Delete cue ${idx + 1}`}
                density="compact"
                size={13}
                onClick={() => onDeleteLine(idx)}
                className="text-icon-muted hover:text-red-500"
            />
        </div>
    );

    // ASS/SSA passthrough events (karaoke timing, vector drawings) are never translated —
    // render them read-only with a badge so they aren't mistaken for missing translations.
    const assMeta = item._ass || null;
    const isPassthrough = !!(assMeta && assMeta.translatable === false);
    const passthroughKind = isPassthrough ? (assMeta.kind || 'effect') : null;

    // Reading speed metrics
    const durationSec = getDurationSeconds(item.timecode);
    const translatedText = item.translated || '';
    const charCount = translatedText.length;
    const lines = translatedText.split('\n');
    const maxCpl = lines.length > 0 ? Math.max(...lines.map(l => l.length)) : 0;
    const cps = durationSec > 0 && charCount > 0 ? Number((charCount / durationSec).toFixed(1)) : 0;
    const isCpsWarning = cps > 21;
    const isCplWarning = maxCpl > 42;

    return (
        <div
            ref={rowRef}
            data-cue-idx={idx}
            className={`hover:bg-gray-50/50 dark:hover:bg-gray-700/30 transition-colors group ${selected ? 'bg-indigo-50/40 dark:bg-indigo-900/20' : ''}`}
        >
            {item.needs_review ? (
                <div className="grid grid-cols-1 sm:grid-cols-[44px_100px_1fr_1fr] divide-y sm:divide-y-0 sm:divide-x divide-gray-100 dark:divide-gray-700">
                    {mobileHeader}
                    {selectCell}
                    <TimeCell timecode={item.timecode} />
                    <div className="sm:col-span-2 p-4 bg-rose-50/10 dark:bg-rose-950/5 border-l-4 border-rose-500">
                        <div className="text-xs text-rose-500 font-bold mb-2 uppercase tracking-wide">
                            Needs Review — Cue {idx + 1}
                        </div>
                        <ReviewLineResolver
                            projectName={projectName}
                            episodeName={episodeName}
                            line={resolverLine}
                            initialConformance={initialConformance}
                            onResolved={onResolved}
                            onUpdateLineText={handleResolverUpdateLineText}
                        />
                    </div>
                </div>
            ) : (
                <div className="grid grid-cols-1 sm:grid-cols-[44px_100px_1fr_1fr] divide-y sm:divide-y-0 sm:divide-x divide-gray-100 dark:divide-gray-700">
                    {mobileHeader}
                    {selectCell}
                    <TimeCell timecode={item.timecode} />
                    <div className="p-3 sm:p-4 text-gray-700 dark:text-gray-300 border-r-0 sm:border-r border-gray-100 dark:border-gray-700 leading-relaxed text-sm">
                        {item.original}
                        {item.review_note && (
                            <span title={item.review_note} className="mt-1.5 flex w-fit items-center gap-1 rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300">
                                <Check size={11} /> Corrected by review
                            </span>
                        )}
                    </div>
                    <div className={`p-0 transition-colors relative ${item.tm_user_edited ? 'bg-amber-50/30 group-hover:bg-amber-50/50' : 'bg-indigo-50/10 group-hover:bg-indigo-50/30'}`}>
                        <textarea
                            ref={textareaRef}
                            data-cue-idx={idx}
                            aria-label={`Translation for cue ${idx + 1}`}
                            value={isPassthrough ? (item.original || '') : (item.translated || '')}
                            onChange={(e) => onChangeTranslation(item.id, e.target.value, idx)}
                            onKeyDown={(e) => {
                                if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
                                    e.preventDefault();
                                    if (onSave) onSave();
                                    onFocusNextCue?.(idx);
                                }
                            }}
                            placeholder={isPassthrough ? "Effect / karaoke — not translated" : (isLoading ? "Translating..." : "Not translated")}
                            disabled={isLoading || isPassthrough || retranslating}
                            readOnly={isPassthrough}
                            title={isPassthrough ? "This ASS event (karaoke/vector effect) is passed through unchanged." : undefined}
                            className={`w-full h-full min-h-[72px] p-3 sm:p-4 pb-7 bg-transparent border-none resize-y text-gray-900 dark:text-gray-100 font-medium leading-relaxed focus:bg-white/50 dark:focus:bg-gray-800/50 focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-indigo-600 dark:focus-visible:ring-indigo-400 transition-all placeholder:italic placeholder:text-muted disabled:opacity-50 ${isPassthrough ? 'text-muted italic' : ''}`}
                        />
                        {retranslating && (
                            <div className="absolute inset-0 z-10 flex flex-col items-center justify-center gap-1 bg-white/80 text-center dark:bg-gray-900/80" role="status">
                                <span className="flex items-center gap-2 text-sm font-medium text-indigo-600 dark:text-indigo-300"><Loader2 size={16} className="animate-spin" /> Translating this line again…</span>
                                <span className="text-xs text-gray-500 dark:text-gray-400">This can take up to 30 seconds.</span>
                            </div>
                        )}
                        {isLoading && !item.translated && (
                            <div className="absolute inset-0 flex items-center justify-center pointer-events-none">
                                <span className="text-indigo-400 italic animate-pulse">Translating...</span>
                            </div>
                        )}
                        {item.from_tm && item.is_edited && (
                            <div className="absolute bottom-2 left-4 flex items-center gap-2 bg-amber-50/95 dark:bg-gray-800/95 px-2.5 py-1 rounded-lg border border-amber-200 dark:border-amber-900 shadow-md text-xs font-semibold text-amber-800 dark:text-amber-300 select-none z-10 hover:bg-amber-100/95 transition-colors">
                                <input
                                    type="checkbox"
                                    id={`update-tm-${item.id}`}
                                    checked={item.update_tm !== false}
                                    onChange={(e) => onUpdateTm(item.id, e.target.checked, idx)}
                                    className="w-3.5 h-3.5 rounded border-amber-300 text-amber-600 focus:ring-amber-500 cursor-pointer"
                                />
                                <label htmlFor={`update-tm-${item.id}`} className="cursor-pointer">
                                    Update Translation Memory (future reuse)
                                </label>
                            </div>
                        )}
                        {/* Live Reading Speed & Length Counters */}
                        {!isPassthrough && charCount > 0 && (
                            <div className="absolute bottom-1.5 right-2 flex items-center gap-1 text-[10px] font-mono pointer-events-none select-none">
                                <span
                                    className={`px-1.5 py-0.5 rounded ${
                                        isCplWarning
                                            ? 'bg-amber-100 dark:bg-amber-900/50 text-amber-800 dark:text-amber-200 font-bold border border-amber-300 dark:border-amber-700'
                                            : 'bg-gray-100/80 dark:bg-gray-800/80 text-muted'
                                    }`}
                                    title={`Max Characters per Line: ${maxCpl} (Recommended ≤ 40-42)`}
                                >
                                    {maxCpl} CPL {isCplWarning && '⚠️'}
                                </span>
                                {durationSec > 0 && (
                                    <span
                                        className={`px-1.5 py-0.5 rounded ${
                                            isCpsWarning
                                                ? 'bg-rose-100 dark:bg-rose-900/50 text-rose-800 dark:text-rose-200 font-bold border border-rose-300 dark:border-rose-700'
                                                : 'bg-gray-100/80 dark:bg-gray-800/80 text-muted'
                                        }`}
                                        title={`Characters per Second: ${cps} (Recommended ≤ 18-20 CPS)`}
                                    >
                                        {cps} CPS {isCpsWarning && '⚠️'}
                                    </span>
                                )}
                            </div>
                        )}

                        <div className="absolute top-2 right-2 pointer-events-none flex items-center gap-1 flex-wrap justify-end">
                            {!isPassthrough && onRetranslate && (
                                <button
                                    type="button"
                                    data-retranslate-btn=""
                                    onClick={() => onRetranslate(idx)}
                                    disabled={retranslating || isLoading}
                                    className="pointer-events-auto flex items-center gap-1 rounded px-2 py-0.5 text-[10px] font-bold text-indigo-700 transition-opacity hover:bg-indigo-100 disabled:opacity-40 dark:text-indigo-300 dark:hover:bg-indigo-900/40 sm:opacity-0 sm:group-hover:opacity-100 sm:focus-visible:opacity-100"
                                    title="Translate this line again with the context of its neighbours"
                                >
                                    <RefreshCw size={10} />
                                    <span>Retranslate line</span>
                                </button>
                            )}
                            {isPassthrough && (
                                <span className="pointer-events-auto px-2 py-0.5 rounded text-[10px] font-bold bg-purple-100 dark:bg-purple-900/40 text-purple-700 dark:text-purple-300 uppercase tracking-wider shadow-sm" title="Karaoke/effect line — passed through untranslated">
                                    {passthroughKind}
                                </span>
                            )}
                            {item.previous_translated && item.previous_translated !== item.translated && (
                                <button
                                    type="button"
                                    onClick={() => onChangeTranslation(item.id, item.previous_translated, idx)}
                                    className="pointer-events-auto flex items-center gap-1 px-2 py-0.5 rounded text-[10px] font-bold bg-amber-100 hover:bg-amber-200 dark:bg-amber-900/50 dark:hover:bg-amber-900/70 text-amber-800 dark:text-amber-200 border border-amber-300 dark:border-amber-700 transition-colors shadow-sm cursor-pointer"
                                    title={`Previous: ${item.previous_translated}`}
                                >
                                    <RotateCcw size={10} />
                                    <span>Revert</span>
                                </button>
                            )}
                            {item.from_tm && (
                                item.tm_user_edited ? (
                                    <span className="pointer-events-auto px-2 py-0.5 rounded text-[10px] font-bold bg-amber-100 dark:bg-amber-900/40 text-amber-700 dark:text-amber-300 uppercase tracking-wider shadow-sm" title={item.tm_origin_episode ? `Reused from your previous edits in ${item.tm_origin_episode}` : "Reused from your previous edits"}>User Edit</span>
                                ) : (
                                    <span className="pointer-events-auto px-2 py-0.5 rounded text-[10px] font-bold bg-indigo-100 dark:bg-indigo-900/40 text-indigo-700 dark:text-indigo-300 uppercase tracking-wider shadow-sm" title={item.tm_origin_episode ? `Matched from Translation Memory (${item.tm_origin_episode})` : "Matched from Translation Memory"}>TM Match</span>
                                )
                            )}
                        </div>
                    </div>
                </div>
            )}
        </div>
    );
});

const EditorView = React.memo(function EditorView({ data, dataChange = null, glossary, onRetranslateLine, onUpdateGlossary, onDataUpdate, onPatchCue, onSave, isLoading, project, projectName, parentProject, suppressedTerms, episodeName, activeLanguage, onDeleteLines, onExportToPath, hasMediaPath, dirty, onUpdateTermsInScenes }) {
    const { confirm } = useDialogs();
    const [showGlossary, setShowGlossary] = useState(false);
    const [glossaryDirty, setGlossaryDirty] = useState(false);
    const [savingGlossary, setSavingGlossary] = useState(false);
    const [shiftUndo, setShiftUndo] = useState(null);   // { before, after }: the lines around the last Shift up / down
    const [selected, setSelected] = useState(new Set());
    const [filterStatus, setFilterStatus] = useState('all'); // all, untranslated, review, edited
    const [searchQuery, setSearchQuery] = useState('');
    const deferredSearchQuery = useDeferredValue(searchQuery);
    const [retranslatingIdx, setRetranslatingIdx] = useState(null);
    const retranslatingIdxRef = useRef(null);
    const selectAllRef = useRef(null);
    const textareaRefs = useRef(new Map());
    const pendingFocusCueIdxRef = useRef(null);

    // Always-fresh ref to data so the callbacks below can stay stable (no `data` dep),
    // which is what lets SubtitleRow's React.memo skip unchanged rows.
    const dataRef = useRef(data);
    dataRef.current = data;

    const handleTranslationChange = useCallback((id, newText, knownIdx) => {
        if (onPatchCue) {
            const cur = dataRef.current;
            const targetIdx = (typeof knownIdx === 'number' && cur[knownIdx] && (cur[knownIdx].id != null ? cur[knownIdx].id === id : knownIdx === id))
                ? knownIdx
                : cur.findIndex((item, idx) => (item.id != null ? item.id === id : idx === id));
            if (targetIdx !== -1) {
                onPatchCue(targetIdx, { translated: newText, is_edited: true, review_note: undefined });
            }
            return;
        }
        if (onDataUpdate) {
            onDataUpdate(dataRef.current.map((item, idx) =>
                (item.id != null ? item.id === id : idx === id) ? { ...item, translated: newText, is_edited: true, review_note: undefined } : item
            ));
        }
    }, [onPatchCue, onDataUpdate]);

    const handleResolved = useCallback((lineIndex, resolvedText) => {
        if (onPatchCue) {
            onPatchCue(lineIndex, { translated: resolvedText, needs_review: false, review_issues: null });
            return;
        }
        if (onDataUpdate) {
            onDataUpdate(dataRef.current.map((it, i) =>
                i === lineIndex
                    ? { ...it, translated: resolvedText, needs_review: false, review_issues: null }
                    : it
            ));
        }
    }, [onPatchCue, onDataUpdate]);

    // One line at a time: the server rewrites the episode file on each, so they must not overlap.
    const handleRetranslate = useCallback(async (idx) => {
        if (retranslatingIdxRef.current !== null) return;
        retranslatingIdxRef.current = idx;
        setRetranslatingIdx(idx);
        try {
            await onRetranslateLine(idx);
        } catch {
            // Caller handles error reporting; prevent unhandled rejection from button click.
        } finally {
            retranslatingIdxRef.current = null;
            setRetranslatingIdx(null);
        }
    }, [onRetranslateLine]);

    const handleUpdateTm = useCallback((id, checked, knownIdx) => {
        if (onPatchCue) {
            const cur = dataRef.current;
            const targetIdx = (typeof knownIdx === 'number' && cur[knownIdx] && cur[knownIdx].id === id)
                ? knownIdx
                : cur.findIndex(it => it.id === id);
            if (targetIdx !== -1) {
                onPatchCue(targetIdx, { update_tm: checked });
            }
            return;
        }
        if (onDataUpdate) {
            onDataUpdate(dataRef.current.map(it => it.id === id ? { ...it, update_tm: checked } : it));
        }
    }, [onPatchCue, onDataUpdate]);

    const handleToggleSelect = useCallback((id) => {
        setSelected(prev => {
            const next = new Set(prev);
            if (next.has(id)) next.delete(id); else next.add(id);
            return next;
        });
    }, []);

    const handleDeleteLine = useCallback(async (idx) => {
        const item = dataRef.current[idx];
        if (!item) return;
        if (!(await confirm({
            title: `Delete line ${idx + 1}?`,
            message: `"${(item.original || '').slice(0, 120)}"\n\nIt is removed from the episode and from the subtitle file it writes. This cannot be undone.`,
            confirmLabel: 'Delete line', danger: true,
        }))) return;
        if (onDeleteLines) {
            await onDeleteLines([idx]);
            setSelected(new Set());
        }
    }, [onDeleteLines, confirm]);

    // Manual realignment for the whole-episode "split/shift" bug: when the model
    // splits a long cue and renumbers the tail, every following cue inherits its
    // neighbour's translation. Select the first misaligned cue and shift the
    // translated text (only) — timecodes/original stay put. Shifting is per active
    // language and is undoable by not saving (or reloading). Inclusive of the
    // selected cue so pointing at the first wrong line fixes it too.
    const handleShiftTranslations = useCallback(async (direction) => {
        if (selected.size !== 1 || !onDataUpdate) return;
        const anchorId = [...selected][0];
        const cur = dataRef.current;
        const anchor = cur.findIndex(it => it.id === anchorId);
        if (anchor < 0 || cur.length < 2) return;

        const n = cur.length;
        const last = n - 1;
        const up = direction === 'up';
        const cueNo = anchor + 1;
        const msg = up
            ? `Each line from ${cueNo} on takes the translation of the line after it (${cueNo} ← ${cueNo + 1}, and so on). `
              + `The text of line ${cueNo} is dropped and the last line (${n}) is left empty, to translate again.\n\n`
              + 'Use it when a translation was put in twice and everything below sits one line too low.'
            : `Each line from ${cueNo} on takes the translation of the line before it (${cueNo + 1} ← ${cueNo}, and so on). `
              + `Line ${cueNo} is left empty, to translate again, and the last line's translation drops off the end.\n\n`
              + 'Use it when a translation is missing above and everything below sits one line too high.';
        if (!(await confirm({
            title: `Shift the translations ${up ? 'up' : 'down'} from line ${cueNo}?`,
            message: msg,
            detail: <p className="text-xs text-gray-500 dark:text-gray-400">Timecodes and the English never move. Nothing is saved until you press Save changes.</p>,
            confirmLabel: `Shift ${up ? 'up' : 'down'}`,
        }))) return;

        const next = cur.map(it => ({ ...it }));
        const set = (i, text) => {
            next[i].translated = text;
            next[i].is_edited = true;
            // Content changed, so any stale review flag on this cue no longer applies.
            next[i].needs_review = false;
            next[i].review_issues = null;
        };

        if (up) {
            for (let i = anchor; i < last; i++) set(i, next[i + 1].translated || '');
            set(last, '');
        } else {
            for (let i = last; i > anchor; i--) set(i, next[i - 1].translated || '');
            set(anchor, '');
        }

        onDataUpdate(next);
        setShiftUndo({ before: cur, after: next });
        setSelected(new Set());
    }, [selected, onDataUpdate, confirm]);

    // One step back: every line the shift moved gets its text back; a line edited since keeps the edit.
    const canUndoShift = shiftUndo?.before.length === data.length;
    const handleUndoShift = useCallback(() => {
        const { before, after } = shiftUndo;
        onDataUpdate(dataRef.current.map((it, i) => {
            const old = before[i];
            const shifted = after[i];
            if (it.id !== old.id || (it.translated || '') !== (shifted.translated || '')) return it;
            return { ...it, translated: old.translated, is_edited: old.is_edited, needs_review: old.needs_review, review_issues: old.review_issues };
        }));
        setShiftUndo(null);
    }, [shiftUndo, onDataUpdate]);
    useEffect(() => { if (!dirty) setShiftUndo(null); }, [dirty]);
    useEffect(() => { setShiftUndo(null); }, [projectName, episodeName, activeLanguage]);

    // Ctrl+S / Cmd+S saves the episode. By the key's place too, for layouts whose S key types another letter (Greek σ).
    const saveShortcutRef = useRef(null);
    saveShortcutRef.current = dirty && !isLoading ? onSave : null;
    useEffect(() => {
        const onKeyDown = (e) => {
            if (!(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey) return;
            if (e.key?.toLowerCase() !== 's' && !(e.code === 'KeyS' && e.key?.charCodeAt(0) > 127)) return;
            e.preventDefault();
            if (e.repeat || document.querySelector('dialog[open]')) return;   // a dialog is open: not this page's save
            saveShortcutRef.current?.();
        };
        window.addEventListener('keydown', onKeyDown);
        return () => window.removeEventListener('keydown', onKeyDown);
    }, []);

    const handleDeleteSelected = async () => {
        const indexes = data
            .map((item, idx) => (selected.has(item.id) ? idx : -1))
            .filter(idx => idx !== -1);
        if (indexes.length === 0) return;
        if (!(await confirm({
            title: `Delete ${indexes.length} line${indexes.length !== 1 ? 's' : ''}?`,
            message: 'They are removed from the episode and from the subtitle file it writes. This cannot be undone.',
            confirmLabel: 'Delete', danger: true,
        }))) return;
        if (onDeleteLines) {
            await onDeleteLines(indexes);
            setSelected(new Set());
        }
    };

    // Search + status filtering and status counts. Uses a per-cue cache of lowercased
    // immutable search fields (`original`, `timecode`) and an incremental fast path for
    // single-cue edits when visible row membership stays unchanged so typing does not
    // re-scan the entire episode or trigger virtualizer offset rebuilds.
    const staticSearchCacheRef = useRef(new Map());
    const filterStateRef = useRef(null);
    const dataChangeRef = useRef(dataChange);   // only ever used together with the `data` it names
    dataChangeRef.current = dataChange;
    const query = deferredSearchQuery.trim().toLowerCase();
    const { visibleRows, counts, keysVersion } = useMemo(() => {
        const prev = filterStateRef.current;
        if (prev && prev.data === data && prev.filterStatus === filterStatus && prev.query === query) {
            return prev;
        }

        const searchCache = staticSearchCacheRef.current;
        if (searchCache.size > data.length * 2 + 256) {
            searchCache.clear();
        }

        if (
            prev &&
            prev.filterStatus === filterStatus &&
            prev.query === query &&
            prev.data.length === data.length
        ) {
            const changedIndices = [];
            const MAX_INCREMENTAL_CHANGES = 16;
            const hint = dataChangeRef.current;
            if (hint && hint.data === data && hint.base === prev.data) {
                // The page says which cues it edited: no need to compare them all.
                for (const i of hint.indices) {
                    if (data[i] !== prev.data[i]) changedIndices.push(i);
                }
            } else {
                for (let i = 0; i < data.length; i++) {
                    if (data[i] !== prev.data[i]) {
                        changedIndices.push(i);
                        if (changedIndices.length > MAX_INCREMENTAL_CHANGES) break;
                    }
                }
            }

            if (changedIndices.length === 0) {
                const nextState = { ...prev, data };
                filterStateRef.current = nextState;
                return nextState;
            }

            if (changedIndices.length <= MAX_INCREMENTAL_CHANGES) {
                let untranslated = prev.counts.untranslated;
                let review = prev.counts.review;
                let edited = prev.counts.edited;
                let membershipChanged = false;

                for (let c = 0; c < changedIndices.length; c++) {
                    const idx = changedIndices[c];
                    const prevItem = prev.data[idx];
                    const item = data[idx];
                    const oldFlags = getCueFlags(prevItem);
                    const newFlags = getCueFlags(item);

                    untranslated += (newFlags.isUntranslated ? 1 : 0) - (oldFlags.isUntranslated ? 1 : 0);
                    review += (newFlags.isReview ? 1 : 0) - (oldFlags.isReview ? 1 : 0);
                    edited += (newFlags.isEdited ? 1 : 0) - (oldFlags.isEdited ? 1 : 0);

                    const prevKey = getCueKey(prevItem, idx);
                    const nextKey = getCueKey(item, idx);
                    const wasVisible = prev.idxToVisiblePos[idx] !== -1;
                    const nowVisible =
                        matchesCueStatus(newFlags, filterStatus) &&
                        matchesCueQuery(searchCache, nextKey, item, query);

                    if (wasVisible !== nowVisible || prevKey !== nextKey) {
                        membershipChanged = true;
                        break;
                    }
                }

                if (!membershipChanged) {
                    let nextVisibleRows = prev.visibleRows;
                    let cloned = false;
                    for (let c = 0; c < changedIndices.length; c++) {
                        const idx = changedIndices[c];
                        const visPos = prev.idxToVisiblePos[idx];
                        if (visPos !== -1) {
                            if (!cloned) {
                                nextVisibleRows = prev.visibleRows.slice();
                                cloned = true;
                            }
                            nextVisibleRows[visPos] = { item: data[idx], idx };
                        }
                    }

                    const nextCounts =
                        untranslated === prev.counts.untranslated &&
                        review === prev.counts.review &&
                        edited === prev.counts.edited &&
                        data.length === prev.counts.all
                            ? prev.counts
                            : { all: data.length, untranslated, review, edited };

                    const nextState = {
                        data,
                        filterStatus,
                        query,
                        visibleRows: nextVisibleRows,
                        counts: nextCounts,
                        idxToVisiblePos: prev.idxToVisiblePos,
                        keysVersion: prev.keysVersion,
                    };
                    filterStateRef.current = nextState;
                    return nextState;
                }
            }
        }

        const rows = [];
        const idxToVisiblePos = new Int32Array(data.length);
        idxToVisiblePos.fill(-1);
        let untranslated = 0;
        let review = 0;
        let edited = 0;
        for (let idx = 0; idx < data.length; idx++) {
            const item = data[idx];
            const flags = getCueFlags(item);

            if (flags.isUntranslated) untranslated++;
            if (flags.isReview) review++;
            if (flags.isEdited) edited++;

            if (
                matchesCueStatus(flags, filterStatus) &&
                matchesCueQuery(searchCache, getCueKey(item, idx), item, query)
            ) {
                idxToVisiblePos[idx] = rows.length;
                rows.push({ item, idx });
            }
        }

        let nextKeysVersion = prev ? prev.keysVersion : 0;
        if (prev) {
            if (rows.length !== prev.visibleRows.length) {
                nextKeysVersion = prev.keysVersion + 1;
            } else {
                for (let i = 0; i < rows.length; i++) {
                    const prevRow = prev.visibleRows[i];
                    const curRow = rows[i];
                    if (getCueKey(prevRow.item, prevRow.idx) !== getCueKey(curRow.item, curRow.idx)) {
                        nextKeysVersion = prev.keysVersion + 1;
                        break;
                    }
                }
            }
        }

        const nextCounts =
            prev &&
            untranslated === prev.counts.untranslated &&
            review === prev.counts.review &&
            edited === prev.counts.edited &&
            data.length === prev.counts.all
                ? prev.counts
                : { all: data.length, untranslated, review, edited };

        const nextState = {
            data,
            filterStatus,
            query,
            visibleRows: rows,
            counts: nextCounts,
            idxToVisiblePos,
            keysVersion: nextKeysVersion,
        };
        filterStateRef.current = nextState;
        return nextState;
    }, [data, filterStatus, query]);

    const visibleRowsRef = useRef(visibleRows);
    visibleRowsRef.current = visibleRows;

    const getVirtualItemKey = useCallback((index) => {
        const row = visibleRowsRef.current[index];
        return row ? (row.item.id ?? row.idx) : index;
    }, []);

    const {
        scrollContainerRef,
        listContainerRef,
        startIndex,
        endIndex,
        topSpacerHeight,
        bottomSpacerHeight,
        handleScroll,
        registerRow,
        scrollToIndex,
        resetScroll,
    } = useVirtualList({
        count: visibleRows.length,
        getItemKey: getVirtualItemKey,
        keysVersion,
        estimateSize: 96,
        overscan: 10,
        fallbackCount: 60,
    });

    const renderedRows = useMemo(
        () => visibleRows.slice(startIndex, endIndex),
        [visibleRows, startIndex, endIndex]
    );
    const renderedRowsRef = useRef(renderedRows);
    renderedRowsRef.current = renderedRows;

    const renderedReviewKeysSignature = useMemo(() => {
        let sig = '';
        for (let i = 0; i < renderedRows.length; i++) {
            const { item, idx } = renderedRows[i];
            if (!item.needs_review) continue;
            const text = item.translated || '';
            if (!text.trim()) continue;
            const rowKey = item.id != null ? String(item.id) : `idx-${idx}`;
            sig = sig ? `${sig},${rowKey}` : rowKey;
        }
        return sig;
    }, [renderedRows]);

    const registerTextarea = useCallback((cueIdx, el) => {
        if (el) {
            textareaRefs.current.set(cueIdx, el);
        } else {
            textareaRefs.current.delete(cueIdx);
        }
    }, []);

    const handleFocusNextCue = useCallback((currentDataIdx) => {
        const rows = visibleRowsRef.current;
        const currentVisiblePos = rows.findIndex((row) => row.idx === currentDataIdx);
        if (currentVisiblePos === -1) return;

        for (let i = currentVisiblePos + 1; i < rows.length; i++) {
            const candidate = rows[i];
            if (candidate.item.needs_review) continue;
            if (candidate.item._ass && candidate.item._ass.translatable === false) continue;
            if (candidate.idx === retranslatingIdxRef.current) continue;

            const mounted = textareaRefs.current.get(candidate.idx);
            if (mounted && !mounted.disabled) {
                pendingFocusCueIdxRef.current = null;
                mounted.focus();
            } else {
                pendingFocusCueIdxRef.current = candidate.idx;
                scrollToIndex(i, { align: 'auto' });
            }
            return;
        }
    }, [scrollToIndex]);

    useLayoutEffect(() => {
        const targetIdx = pendingFocusCueIdxRef.current;
        if (targetIdx === null) return;
        const mounted = textareaRefs.current.get(targetIdx);
        if (mounted && !mounted.disabled) {
            pendingFocusCueIdxRef.current = null;
            mounted.focus();
        }
    }, [startIndex, endIndex, visibleRows]);

    const hasBatchConformance = typeof api.measureConformanceBatch === 'function';
    const [conformanceByRow, setConformanceByRow] = useState({});
    const fetchedConformanceKeysRef = useRef(new Set());
    const inFlightBatchesRef = useRef(new Set());
    const batchRequestIdRef = useRef(0);

    const abortInFlightBatches = useCallback(() => {
        for (const active of inFlightBatchesRef.current) {
            for (const key of active.keys) {
                fetchedConformanceKeysRef.current.delete(key);
            }
            active.controller.abort();
        }
        inFlightBatchesRef.current.clear();
    }, []);

    useEffect(() => {
        staticSearchCacheRef.current.clear();
        abortInFlightBatches();
        batchRequestIdRef.current += 1;
        fetchedConformanceKeysRef.current = new Set();
        setConformanceByRow(prev => (Object.keys(prev).length === 0 ? prev : {}));
    }, [projectName, episodeName, abortInFlightBatches]);

    useEffect(() => {
        return () => {
            abortInFlightBatches();
        };
    }, [filterStatus, query, abortInFlightBatches]);

    useEffect(() => {
        void renderedReviewKeysSignature;
        if (!projectName || !hasBatchConformance) return;

        const currentRenderedRows = renderedRowsRef.current;
        const pendingRows = [];
        for (let i = 0; i < currentRenderedRows.length; i++) {
            const { item, idx } = currentRenderedRows[i];
            if (!item.needs_review) continue;
            const text = item.translated || '';
            if (!text.trim()) continue;
            const rowKey = item.id != null ? String(item.id) : `idx-${idx}`;
            if (fetchedConformanceKeysRef.current.has(rowKey)) continue;
            pendingRows.push({ rowKey, text, timecode: item.timecode || '' });
        }

        if (pendingRows.length === 0) return;

        const reqId = ++batchRequestIdRef.current;
        const controller = new AbortController();
        const batchKeys = pendingRows.map(r => r.rowKey);
        const batchEntry = { controller, keys: batchKeys };
        inFlightBatchesRef.current.add(batchEntry);

        for (const key of batchKeys) {
            fetchedConformanceKeysRef.current.add(key);
        }

        const payload = pendingRows.map(({ text, timecode }) => ({ text, timecode }));
        api.measureConformanceBatch(projectName, payload, controller.signal)
            .then((res) => {
                if (controller.signal.aborted || reqId !== batchRequestIdRef.current) {
                    return;
                }
                const results = res?.data?.results;
                if (!Array.isArray(results) || results.length === 0) return;
                setConformanceByRow(prev => {
                    let changed = false;
                    const next = { ...prev };
                    for (let i = 0; i < pendingRows.length && i < results.length; i++) {
                        const result = results[i];
                        if (result) {
                            next[pendingRows[i].rowKey] = result;
                            changed = true;
                        }
                    }
                    return changed ? next : prev;
                });
            })
            .catch((err) => {
                if (
                    controller.signal.aborted ||
                    reqId !== batchRequestIdRef.current ||
                    err?.name === 'CanceledError' ||
                    err?.name === 'AbortError' ||
                    err?.code === 'ERR_CANCELED'
                ) {
                    return;
                }
                console.error('Batch conformance check failed', err);
            })
            .finally(() => {
                inFlightBatchesRef.current.delete(batchEntry);
            });
    }, [projectName, episodeName, filterStatus, query, renderedReviewKeysSignature, hasBatchConformance]);

    const handleSearchChange = useCallback((e) => {
        setSearchQuery(e.target.value);
        resetScroll();
    }, [resetScroll]);

    const handleClearSearch = useCallback(() => {
        setSearchQuery('');
        resetScroll();
    }, [resetScroll]);

    const handleFilterStatusChange = useCallback((status) => {
        setFilterStatus(status);
        resetScroll();
    }, [resetScroll]);

    const { allVisibleSelected, someVisibleSelected } = useMemo(() => {
        if (visibleRows.length === 0 || selected.size === 0) {
            return { allVisibleSelected: false, someVisibleSelected: false };
        }
        let all = true;
        let some = false;
        for (let i = 0; i < visibleRows.length; i++) {
            if (selected.has(visibleRows[i].item.id)) {
                some = true;
            } else {
                all = false;
            }
            if (some && !all) break;
        }
        return { allVisibleSelected: all, someVisibleSelected: some };
    }, [visibleRows, selected]);

    useEffect(() => {
        if (selectAllRef.current) {
            selectAllRef.current.indeterminate = someVisibleSelected && !allVisibleSelected;
        }
    }, [someVisibleSelected, allVisibleSelected]);

    const handleToggleSelectVisible = () => {
        setSelected(prev => {
            const next = new Set(prev);
            if (allVisibleSelected) visibleRows.forEach(({ item }) => next.delete(item.id));
            else visibleRows.forEach(({ item }) => next.add(item.id));
            return next;
        });
    };

    // The file the export writes (ASS stays ASS, long lines balanced, untranslated lines left out), in the language
    // being edited; unsaved changes are saved first so the download is what the editor shows.
    const toast = useToast();
    const [downloading, setDownloading] = useState(false);
    const handleDownload = async () => {
        setDownloading(true);
        try {
            if (dirty && onSave && (await onSave()) === false) return;   // onSave said why
            const lang = activeLanguage && activeLanguage !== project?.target_language ? activeLanguage : null;
            await api.downloadEpisode(projectName, episodeName, lang);
        } catch (err) {
            console.error('Download failed', err);
            toast.error('The subtitle could not be downloaded.');
        } finally {
            setDownloading(false);
        }
    };

    // The dialog closes only once the terms are saved; a failed save keeps it open with the edits in it.
    const handleSaveGlossary = async (...args) => {
        setSavingGlossary(true);
        try {
            const saved = await onUpdateGlossary?.(...args);
            if (saved !== false) setShowGlossary(false);
            return saved;
        } finally {
            setSavingGlossary(false);
        }
    };
    const confirmCloseGlossary = () => !glossaryDirty || confirm({
        title: 'Discard your changes?', message: 'The glossary edits are not saved yet.',
        confirmLabel: 'Discard', cancelLabel: 'Keep editing', danger: true,
    });

    return (
        <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            className="h-full flex flex-col bg-slate-50 dark:bg-gray-900"
        >
            {/* Header */}
            <header className="bg-white dark:bg-gray-800 border-b border-gray-200 dark:border-gray-700 px-4 py-3 sm:px-6 sm:py-4 flex flex-wrap justify-between items-center gap-2 shadow-sm z-10">
                <div className="flex items-center gap-4">
                    <h2 className="hidden text-base font-semibold text-gray-900 dark:text-white sm:block">Translation editor</h2>
                    <Button size="sm" icon={Book} onClick={() => setShowGlossary(true)}>Glossary</Button>
                </div>
                <div className="flex flex-wrap items-center gap-2 sm:gap-3">
                    {dirty && (
                        <span className="flex items-center gap-1.5 text-xs font-semibold text-amber-600 dark:text-amber-400 bg-amber-50 dark:bg-amber-900/20 px-2.5 py-1 rounded-full">
                            <span className="w-1.5 h-1.5 rounded-full bg-amber-500" aria-hidden="true" />
                            Unsaved changes
                        </span>
                    )}
                    {hasMediaPath && onExportToPath && (
                        <Button icon={FolderOutput} onClick={onExportToPath} disabled={isLoading}
                            title="Write the translated subtitle next to the video">
                            Write next to the video
                        </Button>
                    )}
                    <Button icon={Download} loading={downloading} onClick={handleDownload}
                        title={dirty ? 'Save the changes and download the subtitle file' : 'Download the subtitle file'}>
                        Download
                    </Button>
                    <Button variant="primary" icon={Save} onClick={() => onSave()} disabled={isLoading || !dirty} loading={isLoading}
                        title={hasMediaPath ? 'Save the changes (the subtitle next to the video is written again)' : 'Save the changes'}>
                        Save changes
                    </Button>
                </div>
            </header>

            {/* Filter / Search / Selection Toolbar */}
            <div className="bg-white dark:bg-gray-800 border-b border-gray-200 dark:border-gray-700 px-6 py-2.5 flex flex-wrap items-center gap-3 z-10">
                <div className="relative flex-1 min-w-[220px] max-w-md">
                    <Search className="absolute left-3 top-2 h-4 w-4 text-icon-muted" aria-hidden="true" />
                    <input
                        type="text"
                        placeholder="Search original or translated text..."
                        aria-label="Search original or translated text"
                        value={searchQuery}
                        onChange={handleSearchChange}
                        className="w-full pl-9 pr-8 py-1.5 text-sm bg-gray-50 dark:bg-gray-700 border border-gray-200 dark:border-gray-600 text-gray-900 dark:text-gray-100 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-500 focus:bg-white dark:focus:bg-gray-800"
                    />
                    {searchQuery && (
                        <IconButton
                            icon={X}
                            label="Clear search"
                            density="compact"
                            size={14}
                            onClick={handleClearSearch}
                            className="absolute right-1.5 top-1 text-icon-muted hover:text-gray-600 dark:hover:text-gray-300"
                        />
                    )}
                </div>
                <div className="flex gap-1.5">
                    {[
                        { id: 'all', label: 'All' },
                        { id: 'untranslated', label: 'Untranslated' },
                        { id: 'review', label: 'Needs Review' },
                        { id: 'edited', label: 'Edited' },
                    ].map(btn => (
                        <button
                            key={btn.id}
                            onClick={() => handleFilterStatusChange(btn.id)}
                            className={`px-2.5 py-1 text-xs font-medium rounded-lg border transition-all ${
                                filterStatus === btn.id
                                    ? 'bg-indigo-600 border-indigo-600 text-white'
                                    : 'bg-white dark:bg-gray-700 border-gray-200 dark:border-gray-600 text-gray-600 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-600'
                            }`}
                        >
                            {btn.label} ({counts[btn.id]})
                        </button>
                    ))}
                </div>
                {canUndoShift && (
                    <Button size="sm" icon={Undo2} onClick={handleUndoShift} disabled={isLoading}
                        title="Put the translations back where they were before the last shift">
                        Undo shift
                    </Button>
                )}
                {selected.size > 0 && (
                    <div className="flex items-center gap-2 ml-auto">
                        <span className="text-xs font-semibold text-indigo-600 dark:text-indigo-400">{selected.size} selected</span>
                        {selected.size === 1 && (
                            <div className="flex items-center gap-1.5 pr-2 mr-1 border-r border-gray-200 dark:border-gray-700">
                                <span className="text-[11px] font-medium text-muted select-none">Realign:</span>
                                <button
                                    onClick={() => handleShiftTranslations('up')}
                                    disabled={isLoading}
                                    className="flex items-center gap-1 px-2.5 py-1.5 text-xs font-semibold text-indigo-600 dark:text-indigo-400 bg-indigo-50 dark:bg-indigo-900/20 hover:bg-indigo-100 dark:hover:bg-indigo-900/40 border border-indigo-200 dark:border-indigo-800 rounded-lg transition-colors disabled:opacity-50"
                                    title="Shift every translation from this cue downward UP by one (fixes a split/shift where text sits one cue too low). Timecodes don't move; review then Save."
                                >
                                    <ArrowUp size={13} />
                                    Shift up
                                </button>
                                <button
                                    onClick={() => handleShiftTranslations('down')}
                                    disabled={isLoading}
                                    className="flex items-center gap-1 px-2.5 py-1.5 text-xs font-semibold text-indigo-600 dark:text-indigo-400 bg-indigo-50 dark:bg-indigo-900/20 hover:bg-indigo-100 dark:hover:bg-indigo-900/40 border border-indigo-200 dark:border-indigo-800 rounded-lg transition-colors disabled:opacity-50"
                                    title="Shift every translation from this cue downward DOWN by one (insert a gap here when a translation is missing). Timecodes don't move; review then Save."
                                >
                                    <ArrowDown size={13} />
                                    Shift down
                                </button>
                            </div>
                        )}
                        <button
                            onClick={handleDeleteSelected}
                            disabled={isLoading}
                            className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold text-red-600 dark:text-red-400 bg-red-50 dark:bg-red-900/20 hover:bg-red-100 dark:hover:bg-red-900/40 border border-red-200 dark:border-red-800 rounded-lg transition-colors disabled:opacity-50"
                            title="Delete selected lines permanently"
                        >
                            <Trash2 size={13} />
                            Delete Selected
                        </button>
                        <button
                            onClick={() => setSelected(new Set())}
                            className="px-3 py-1.5 text-xs font-medium text-gray-500 dark:text-gray-400 hover:text-gray-700 dark:hover:text-gray-200 hover:bg-gray-100 dark:hover:bg-gray-700 rounded-lg transition-colors"
                        >
                            Clear
                        </button>
                    </div>
                )}
            </div>

            {/* Main Content - Side by Side Grid */}
            <div ref={scrollContainerRef} className="flex-1 overflow-y-auto p-2 sm:p-6" onScroll={handleScroll}>
                <div className="max-w-7xl mx-auto bg-white dark:bg-gray-800 rounded-xl shadow-sm border border-gray-200 dark:border-gray-700 overflow-hidden">
                    {/* Table Header */}
                    <div className="hidden sm:grid sm:grid-cols-[44px_100px_1fr_1fr] bg-gray-50 dark:bg-gray-900/50 border-b border-gray-200 dark:border-gray-700 font-semibold text-gray-500 dark:text-gray-400 text-sm sticky top-0 z-10">
                        <div className="p-3 border-r border-gray-200 dark:border-gray-700 flex items-center justify-center">
                            <input
                                ref={selectAllRef}
                                type="checkbox"
                                checked={allVisibleSelected}
                                onChange={handleToggleSelectVisible}
                                disabled={visibleRows.length === 0}
                                aria-label="Select all visible lines"
                                className="w-4 h-4 rounded border-gray-300 dark:border-gray-600 text-indigo-600 focus:ring-indigo-500"
                                title="Select all visible lines"
                            />
                        </div>
                        <div className="p-4 border-r border-gray-200 dark:border-gray-700">Timecode</div>
                        <div className="p-4 border-r border-gray-200 dark:border-gray-700">Original</div>
                        <div className="p-4">Translated</div>
                    </div>

                    {/* Table Body */}
                    <div
                        ref={listContainerRef}
                        data-retranslating={retranslatingIdx !== null ? 'true' : undefined}
                    >
                        {visibleRows.length === 0 ? (
                            <div className="p-10 text-center text-sm text-muted">
                                No lines match the current search/filter.
                            </div>
                        ) : (
                            <>
                                {topSpacerHeight > 0 && (
                                    <div aria-hidden="true" data-virtual-spacer="top" style={{ height: topSpacerHeight }} />
                                )}
                                <div className="divide-y divide-gray-100 dark:divide-gray-700">
                                    {renderedRows.map(({ item, idx }) => {
                                        const rowKey = item.id != null ? String(item.id) : `idx-${idx}`;
                                        const rowInitialConformance = item.needs_review && hasBatchConformance
                                            ? (conformanceByRow[rowKey] ?? null)
                                            : undefined;
                                        return (
                                            <SubtitleRow
                                                key={item.id ?? idx}
                                                item={item}
                                                idx={idx}
                                                isLoading={isLoading}
                                                projectName={projectName}
                                                episodeName={episodeName}
                                                selected={selected.has(item.id)}
                                                initialConformance={rowInitialConformance}
                                                onChangeTranslation={handleTranslationChange}
                                                onResolved={handleResolved}
                                                onUpdateTm={handleUpdateTm}
                                                onToggleSelect={handleToggleSelect}
                                                onDeleteLine={handleDeleteLine}
                                                onSave={onSave}
                                                retranslating={retranslatingIdx === idx}
                                                onRetranslate={onRetranslateLine ? handleRetranslate : undefined}
                                                registerRow={registerRow}
                                                registerTextarea={registerTextarea}
                                                onFocusNextCue={handleFocusNextCue}
                                            />
                                        );
                                    })}
                                </div>
                                {bottomSpacerHeight > 0 && (
                                    <div aria-hidden="true" data-virtual-spacer="bottom" style={{ height: bottomSpacerHeight }} />
                                )}
                            </>
                        )}
                    </div>
                </div>
            </div>

            {/* Glossary */}
            <Modal
                open={showGlossary}
                onClose={() => setShowGlossary(false)}
                icon={Book}
                title="Glossary"
                subtitle="Names and terms, and how this show translates them."
                width="full"
                dirty={glossaryDirty}
                onBeforeClose={confirmCloseGlossary}
                className="h-[calc(100dvh-2rem)]"
                bodyClassName="p-0 bg-gray-50 dark:bg-gray-900/50 flex flex-col overflow-hidden"
            >
                <GlossaryEditor
                    glossary={glossary}
                    onSave={handleSaveGlossary}
                    onDirtyChange={setGlossaryDirty}
                    isSaving={isLoading || savingGlossary}
                    projectName={projectName}
                    parentProject={parentProject}
                    suppressedTerms={suppressedTerms}
                    onUpdateTermsInScenes={onUpdateTermsInScenes}
                />
            </Modal>
        </motion.div>
    );
});

export default EditorView;
