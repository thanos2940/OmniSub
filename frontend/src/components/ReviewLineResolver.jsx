import { useState, useEffect, useId, useRef, memo } from 'react';
import { Check, Save, Sparkles, AlertTriangle, Ban } from 'lucide-react';
import { api } from '../api';
import { useToast } from '../context/ToastContext';
import { useDialogs } from '../context/DialogContext';
import { Button, ConformanceMetric, INPUT, Modal } from './ui';

const ReviewLineResolver = memo(function ReviewLineResolver({
    projectName,
    episodeName,
    line,
    onResolved,
    onUpdateLineText,
    onDraftChange,
    onSkip,
    initialConformance,
}) {
    const hasInitialConformanceProp = initialConformance !== undefined;
    const [text, setText] = useState(line.translated || '');
    const [localConformance, setLocalConformance] = useState(null);
    const [promoting, setPromoting] = useState(false);
    const [promoteOpen, setPromoteOpen] = useState(false);
    const [promoteTerm, setPromoteTerm] = useState('');
    const [promoteTranslation, setPromoteTranslation] = useState('');
    const [blacklisting, setBlacklisting] = useState(false);
    const requestIdRef = useRef(0);
    const userEditedRef = useRef(false);
    const initialTextRef = useRef(line.translated || '');
    const latestTranslatedRef = useRef(line.translated || '');
    latestTranslatedRef.current = line.translated || '';
    const lastUserTextRef = useRef(null);
    const prevLineRef = useRef({
        index: line.index,
        episode: line.episode,
        translated: line.translated || '',
    });
    const toast = useToast();
    const { confirm } = useDialogs();
    const textareaId = useId();

    const isFirstResetRef = useRef(true);
    useEffect(() => {
        if (isFirstResetRef.current) {
            isFirstResetRef.current = false;
            return;
        }
        userEditedRef.current = false;
        initialTextRef.current = latestTranslatedRef.current;
        setLocalConformance(null);
    }, [line.index, line.episode, projectName]);

    useEffect(() => {
        // Reset only when switching lines OR when an external update changes the
        // incoming translation, skipping mount no-ops and echo updates from user edits.
        const incoming = line.translated || '';
        const prev = prevLineRef.current;
        const lineChanged = prev.index !== line.index || prev.episode !== line.episode;
        const translatedChanged = prev.translated !== incoming;

        prevLineRef.current = {
            index: line.index,
            episode: line.episode,
            translated: incoming,
        };

        if (!lineChanged && !translatedChanged) {
            return;
        }

        if (lineChanged) {
            lastUserTextRef.current = null;
            setText(incoming);
            return;
        }

        if (lastUserTextRef.current !== null && incoming === lastUserTextRef.current) {
            lastUserTextRef.current = null;
            return;
        }

        lastUserTextRef.current = null;
        setText(incoming);
    }, [line.index, line.episode, line.translated]);

    useEffect(() => {
        const reqId = ++requestIdRef.current;

        if (!text.trim()) {
            setLocalConformance(null);
            return undefined;
        }

        if (hasInitialConformanceProp && !userEditedRef.current && text === initialTextRef.current) {
            return undefined;
        }

        const controller = new AbortController();
        const delayDebounce = setTimeout(async () => {
            try {
                const res = await api.measureConformance(projectName, text, line.timecode, controller.signal);
                if (controller.signal.aborted || reqId !== requestIdRef.current) return;
                setLocalConformance(res.data);
            } catch (err) {
                if (
                    controller.signal.aborted ||
                    reqId !== requestIdRef.current ||
                    err?.name === 'CanceledError' ||
                    err?.name === 'AbortError' ||
                    err?.code === 'ERR_CANCELED'
                ) {
                    return;
                }
                console.error("Conformance check failed", err);
            }
        }, 300);

        return () => {
            clearTimeout(delayDebounce);
            controller.abort();
        };
    }, [text, projectName, line.timecode, hasInitialConformanceProp]);

    const conformance = !text.trim()
        ? null
        : (hasInitialConformanceProp && !userEditedRef.current && text === initialTextRef.current)
            ? initialConformance
            : localConformance;

    const [saving, setSaving] = useState(false);
    const [resolving, setResolving] = useState(false);

    const handleSaveOnly = async () => {
        setSaving(true);
        try {
            const activeEp = episodeName || line.episode;
            await api.saveReviewLine(projectName, activeEp, line.index, text);
            if (onUpdateLineText) {
                onUpdateLineText(line.index, text);
            }
            toast.success("Translation saved");
        } catch (err) {
            console.error("Failed to save", err);
            toast.error("Failed to save translation.");
        } finally {
            setSaving(false);
        }
    };

    const handleResolve = async () => {
        setResolving(true);
        try {
            const activeEp = episodeName || line.episode;
            await api.resolveReviewItem(projectName, activeEp, line.index, text);
            toast.success("Saved and resolved");
            if (onResolved) {
                onResolved(line.index, text);
            }
        } catch (err) {
            console.error("Failed to resolve", err);
            toast.error("Failed to resolve item.");
        } finally {
            setResolving(false);
        }
    };

    const handlePromote = () => {
        setPromoteTerm((line.original || '').trim());
        setPromoteTranslation(text.trim());
        setPromoteOpen(true);
    };

    const handlePromoteSubmit = async (e) => {
        e.preventDefault();
        const term = promoteTerm.trim();
        const translation = promoteTranslation.trim();
        if (!term || !translation) return;
        setPromoting(true);
        try {
            await api.acceptFeedbackSuggestion(projectName, {
                term,
                translation,
                type: "other",
                gender: "n/a"
            });
            toast.success(`Added "${term}" to glossary!`);
            setPromoteOpen(false);
        } catch (err) {
            console.error(err);
            toast.error("Failed to add to glossary");
        } finally {
            setPromoting(false);
        }
    };

    const handleBlacklist = async () => {
        if (!(await confirm({
            title: 'Reject this translation?',
            message: 'It is never offered again for this line, and the line is translated once more.',
            confirmLabel: 'Reject and retranslate',
        }))) return;
        setBlacklisting(true);
        try {
            const activeEp = episodeName || line.episode;
            await api.blacklistAndRetry(projectName, activeEp, {
                line_index: line.index,
                bad_target: line.translated || '',
                source_text: line.original,
                reason: "User flagged: blacklisted and retried"
            });
            toast.success("Blacklisted translation and enqueued retry job!");
            if (onResolved) {
                onResolved(line.index, text); // Treat as completed/resolved locally
            }
        } catch (err) {
            console.error(err);
            toast.error("Failed to trigger blacklist retry");
        } finally {
            setBlacklisting(false);
        }
    };

    return (
        <div className="bg-slate-50 dark:bg-gray-900/40 p-5 rounded-2xl border border-gray-200 dark:border-gray-700/60 shadow-inner">
            <div className="flex flex-col gap-4">
                {/* Meta details */}
                <div className="flex justify-between items-center text-xs text-muted">
                    <span className="font-mono bg-white dark:bg-gray-800 px-2.5 py-1 rounded-lg border border-gray-200 dark:border-gray-700">
                        Timecode: {line.timecode}
                    </span>
                    <span className="font-semibold text-status-fail flex items-center gap-1">
                        <AlertTriangle size={14} aria-hidden="true" />
                        {line.review_issues || "Manual review flagged"}
                    </span>
                </div>

                {/* Subtitle text inputs side-by-side */}
                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                    {/* Source */}
                    <div className="bg-white dark:bg-gray-800 p-4 rounded-xl border border-gray-200 dark:border-gray-700 flex flex-col gap-2">
                        <span className="text-[10px] font-bold text-muted uppercase tracking-wider">Source (English)</span>
                        <p className="text-gray-800 dark:text-gray-200 text-sm leading-relaxed whitespace-pre-wrap">{line.original}</p>
                    </div>

                    {/* Target Translation */}
                    <div className="bg-indigo-50/20 dark:bg-indigo-950/5 p-4 rounded-xl border border-indigo-100 dark:border-indigo-900/30 flex flex-col gap-2 relative">
                        <label htmlFor={textareaId} className="text-[10px] font-bold text-indigo-700 dark:text-indigo-300 uppercase tracking-wider">Target Translation</label>
                        <textarea
                            id={textareaId}
                            value={text}
                            onChange={(e) => {
                                const nextText = e.target.value;
                                if (!userEditedRef.current) {
                                    userEditedRef.current = true;
                                    if (initialConformance) {
                                        setLocalConformance(initialConformance);
                                    }
                                }
                                lastUserTextRef.current = nextText;
                                setText(nextText);
                                if (onDraftChange) {
                                    onDraftChange(line.index, nextText);
                                } else if (onUpdateLineText) {
                                    onUpdateLineText(line.index, nextText);
                                }
                            }}
                            onBlur={() => {
                                if (onDraftChange && onUpdateLineText) {
                                    onUpdateLineText(line.index, text);
                                }
                            }}
                            onKeyDown={(e) => {
                                if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
                                    e.preventDefault();
                                    e.stopPropagation();
                                    handleResolve();
                                }
                            }}
                            className="w-full min-h-[70px] bg-white dark:bg-gray-800 p-3 rounded-lg border border-gray-200 dark:border-gray-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-indigo-600 dark:focus-visible:ring-indigo-400 text-gray-900 dark:text-white text-sm font-medium resize-y"
                            placeholder="Type translation here..."
                        />
                    </div>
                </div>

                {/* Conformance Live Meter */}
                {conformance && conformance.metrics && (
                    <div className="bg-white dark:bg-gray-800/80 p-4 rounded-xl border border-gray-100 dark:border-gray-800 flex flex-wrap items-center gap-6 justify-between transition-all">
                        <div className="flex items-center gap-2">
                            <span className="text-xs font-bold text-muted uppercase tracking-wider">Live Conformance:</span>
                            {conformance.is_conformant ? (
                                <span className="bg-emerald-50 dark:bg-emerald-950/40 text-status-pass border border-emerald-200 dark:border-emerald-900 text-[10px] font-bold px-2 py-0.5 rounded-full uppercase tracking-wide">
                                    Conformant
                                </span>
                            ) : (
                                <span className="bg-rose-50 dark:bg-rose-950/40 text-status-fail border border-rose-200 dark:border-rose-900 text-[10px] font-bold px-2 py-0.5 rounded-full uppercase tracking-wide">
                                    Out of limits
                                </span>
                            )}
                        </div>

                        <div className="flex items-center gap-6 text-xs">
                            <ConformanceMetric
                                label="CPS"
                                value={conformance.metrics.cps}
                                limit={conformance.limits.max_cps}
                                pass={conformance.metrics.cps <= conformance.limits.max_cps}
                            />
                            <ConformanceMetric
                                label="Max Line Length"
                                value={conformance.metrics.max_line_len}
                                limit={conformance.limits.max_chars_per_line}
                                pass={conformance.metrics.max_line_len <= conformance.limits.max_chars_per_line}
                            />
                            <ConformanceMetric
                                label="Line Count"
                                value={conformance.metrics.line_count}
                                limit={conformance.limits.max_lines}
                                pass={conformance.metrics.line_count <= conformance.limits.max_lines}
                            />
                        </div>

                        {conformance.issues.length > 0 && (
                            <div className="w-full mt-2 text-xs text-status-fail bg-rose-50/70 dark:bg-rose-950/30 p-2.5 rounded-lg border border-rose-200/70 dark:border-rose-900/50 flex items-center gap-2">
                                <AlertTriangle size={14} className="flex-shrink-0" aria-hidden="true" />
                                <span>Issues: {conformance.issues.join(", ")}</span>
                            </div>
                        )}
                    </div>
                )}

                {/* Actions */}
                <div className="flex flex-wrap items-center justify-between gap-3 pt-2">
                    <div className="flex items-center gap-2">
                        <button
                            onClick={handleSaveOnly}
                            disabled={saving}
                            className="flex items-center gap-1.5 px-3 py-2 bg-white dark:bg-gray-800 hover:bg-gray-100 dark:hover:bg-gray-700 text-gray-700 dark:text-gray-300 rounded-xl text-xs font-semibold border border-gray-200 dark:border-gray-700 transition-all active:scale-[0.98] disabled:opacity-50"
                        >
                            <Save size={14} /> {saving ? 'Saving...' : 'Save'}
                        </button>
                        <button
                            onClick={handlePromote}
                            disabled={promoting}
                            className="flex items-center gap-1.5 px-3 py-2 bg-indigo-50 dark:bg-indigo-950/20 hover:bg-indigo-100 dark:hover:bg-indigo-900/40 text-indigo-700 dark:text-indigo-400 rounded-xl text-xs font-semibold border border-indigo-100/50 dark:border-indigo-900/30 transition-all active:scale-[0.98]"
                        >
                            <Sparkles size={14} /> Promote to Glossary
                        </button>
                        <button
                            onClick={handleBlacklist}
                            disabled={blacklisting}
                            className="flex items-center gap-1.5 px-3 py-2 bg-rose-50 dark:bg-rose-950/20 hover:bg-rose-100 dark:hover:bg-rose-900/40 text-rose-700 dark:text-rose-400 rounded-xl text-xs font-semibold border border-rose-100/50 dark:border-rose-900/30 transition-all active:scale-[0.98]"
                        >
                            <Ban size={14} /> {blacklisting ? 'Retrying...' : 'Blacklist + Retry'}
                        </button>
                    </div>

                    <div className="flex items-center gap-2">
                        {onSkip && (
                            <button
                                onClick={onSkip}
                                className="px-4 py-2 hover:bg-gray-100 dark:hover:bg-gray-800 text-muted rounded-xl text-xs font-semibold transition-all active:scale-[0.98]"
                            >
                                Skip
                            </button>
                        )}
                        <button
                            onClick={handleResolve}
                            disabled={resolving}
                            className="flex items-center gap-1.5 px-5 py-2 bg-emerald-700 hover:bg-emerald-800 text-white rounded-xl text-xs font-bold transition-all shadow-md shadow-emerald-700/10 active:scale-[0.98] disabled:opacity-50"
                        >
                            <Check size={14} /> {resolving ? 'Resolving...' : 'Accept & Resolve'}
                        </button>
                    </div>
                </div>
            </div>
            {promoteOpen && (
                <Modal
                    open
                    title="Add to the glossary"
                    onClose={() => { if (!promoting) setPromoteOpen(false); }}
                    width="md"
                    footer={(
                        <>
                            <Button variant="ghost" onClick={() => setPromoteOpen(false)} disabled={promoting}>
                                Cancel
                            </Button>
                            <Button
                                variant="primary"
                                type="submit"
                                form={`promote-glossary-${line.index}`}
                                disabled={!promoteTerm.trim() || !promoteTranslation.trim() || promoting}
                            >
                                {promoting ? 'Adding...' : 'Add term'}
                            </Button>
                        </>
                    )}
                >
                    <form id={`promote-glossary-${line.index}`} onSubmit={handlePromoteSubmit} className="space-y-3">
                        <p className="text-sm text-gray-600 dark:text-gray-300">
                            Shorten both fields to the name or phrase you want kept consistent across episodes.
                        </p>
                        <label className="block space-y-1.5">
                            <span className="block text-sm font-medium text-gray-700 dark:text-gray-300">English term or phrase</span>
                            <input
                                className={INPUT}
                                value={promoteTerm}
                                onChange={(e) => setPromoteTerm(e.target.value)}
                                data-autofocus=""
                            />
                        </label>
                        <label className="block space-y-1.5">
                            <span className="block text-sm font-medium text-gray-700 dark:text-gray-300">Target translation</span>
                            <input
                                className={INPUT}
                                value={promoteTranslation}
                                onChange={(e) => setPromoteTranslation(e.target.value)}
                            />
                        </label>
                    </form>
                </Modal>
            )}
        </div>
    );
});

export default ReviewLineResolver;
