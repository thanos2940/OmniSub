import { useState, useEffect, useMemo, useCallback, useRef, memo } from 'react';
import { TERM_TYPES, normalizeGender, normalizeType, typeLabel } from './glossary/termKinds';
import { Check, Plus, AlertCircle, Trash2, ChevronDown, ChevronUp, Merge } from 'lucide-react';
import { useDialogs } from '../context/DialogContext';
import { Button, Modal } from './ui';

const EMPTY_ARRAY = [];
const WORD_CHAR_RE = /^[\p{L}\p{N}]$/u;

const TYPE_COLORS = {
    character: "text-blue-700 bg-blue-100 dark:bg-blue-900/30 dark:text-blue-300",
    location: "text-emerald-700 bg-emerald-100 dark:bg-emerald-900/30 dark:text-emerald-300",
    organization: "text-orange-700 bg-orange-100 dark:bg-orange-900/30 dark:text-orange-300",
    event: "text-red-700 bg-red-100 dark:bg-red-900/30 dark:text-red-300",
    object: "text-yellow-700 bg-yellow-100 dark:bg-yellow-900/30 dark:text-yellow-300",
    technique: "text-fuchsia-700 bg-fuchsia-100 dark:bg-fuchsia-900/30 dark:text-fuchsia-300",
    other: "text-gray-700 bg-gray-100 dark:bg-gray-700 dark:text-gray-300"
};

const stem = (word) => {
    if (!word || word.length <= 3) return word;
    if (word.endsWith('ies')) return word.slice(0, -3) + 'y';
    if (word.endsWith('es')) return word.slice(0, -2);
    if (word.endsWith('s')) return word.slice(0, -1);
    return word;
};

const levenshteinDistance = (a, b, maxDistance = Infinity) => {
    if (a.length === 0) return b.length;
    if (b.length === 0) return a.length;
    if (Math.abs(a.length - b.length) > maxDistance) return maxDistance + 1;

    // Keep `a` as the shorter string to minimize row size
    if (a.length > b.length) {
        const tmp = a;
        a = b;
        b = tmp;
    }

    const aLen = a.length;
    const bLen = b.length;
    let prev = new Array(aLen + 1);
    let curr = new Array(aLen + 1);

    for (let j = 0; j <= aLen; j++) {
        prev[j] = j;
    }

    for (let i = 1; i <= bLen; i++) {
        curr[0] = i;
        let rowMin = i;
        const bChar = b.charCodeAt(i - 1);

        for (let j = 1; j <= aLen; j++) {
            const cost = bChar === a.charCodeAt(j - 1) ? 0 : 1;
            const sub = prev[j - 1] + cost;
            const ins = curr[j - 1] + 1;
            const del = prev[j] + 1;
            const val = sub < ins ? (sub < del ? sub : del) : (ins < del ? ins : del);
            curr[j] = val;
            if (val < rowMin) rowMin = val;
        }

        if (rowMin > maxDistance) {
            return maxDistance + 1;
        }

        const tmp = prev;
        prev = curr;
        curr = tmp;
    }

    return prev[aLen];
};

const getSimilarityRatioFromStemmed = (aStem, aLen, bStem, bLen, minRatio = 0) => {
    if (aStem === bStem) return 1.0;

    const maxLength = Math.max(aLen, bLen);
    if (maxLength === 0) return 1.0;

    let maxDistance = Infinity;
    if (minRatio > 0) {
        maxDistance = Math.floor(maxLength * (1 - minRatio) + 1e-9);
        while (maxDistance >= 0 && (1 - (maxDistance / maxLength)) < minRatio) {
            maxDistance--;
        }
        if (Math.abs(aStem.length - bStem.length) > maxDistance) {
            return 0;
        }
    }

    const distance = levenshteinDistance(aStem, bStem, maxDistance);
    if (distance > maxDistance) return 0;
    return 1 - (distance / maxLength);
};

const isWordCharBefore = (str, idx) => {
    if (idx <= 0) return false;
    const prevCode = str.charCodeAt(idx - 1);
    if (prevCode >= 0xDC00 && prevCode <= 0xDFFF && idx >= 2) {
        const highCode = str.charCodeAt(idx - 2);
        if (highCode >= 0xD800 && highCode <= 0xDBFF) {
            return WORD_CHAR_RE.test(str.slice(idx - 2, idx));
        }
    }
    return WORD_CHAR_RE.test(str[idx - 1]);
};

const isWordCharAt = (str, idx) => {
    if (idx >= str.length) return false;
    const code = str.charCodeAt(idx);
    if (code >= 0xD800 && code <= 0xDBFF && idx + 1 < str.length) {
        const lowCode = str.charCodeAt(idx + 1);
        if (lowCode >= 0xDC00 && lowCode <= 0xDFFF) {
            return WORD_CHAR_RE.test(str.slice(idx, idx + 2));
        }
    }
    return WORD_CHAR_RE.test(str[idx]);
};

const isWordIncluded = (fullString, subString) => {
    if (!fullString || !subString || subString.length > fullString.length) return false;
    let pos = 0;
    while (pos <= fullString.length - subString.length) {
        const idx = fullString.indexOf(subString, pos);
        if (idx === -1) return false;
        const endIdx = idx + subString.length;
        if (!isWordCharBefore(fullString, idx) && !isWordCharAt(fullString, endIdx)) {
            return true;
        }
        pos = idx + 1;
    }
    return false;
};

const buildExistingIndex = (existingTerms) => {
    const entries = existingTerms.map((raw) => {
        const rawLower = (raw.term || '').toLowerCase();
        const termLower = rawLower.trim();
        const transLower = (raw.translation || '').trim().toLowerCase();
        return {
            raw,
            rawLower,
            termLower,
            termStem: stem(termLower),
            transLower,
            transStem: stem(transLower),
        };
    });
    const exactNames = new Set(entries.map((entry) => entry.rawLower));
    return { entries, exactNames };
};

const findSimilarTerms = (newTermObj, indexedExisting) => {
    if (!newTermObj || !indexedExisting || indexedExisting.length === 0) return EMPTY_ARRAY;

    const lowerNew = (newTermObj.term || '').trim().toLowerCase();
    const lowerNewTrans = (newTermObj.translation || '').trim().toLowerCase();
    if (!lowerNew && !lowerNewTrans) return EMPTY_ARRAY;

    const newTermStem = lowerNew ? stem(lowerNew) : '';
    const newTransStem = lowerNewTrans ? stem(lowerNewTrans) : '';

    let matches = null;
    for (let i = 0; i < indexedExisting.length; i++) {
        const existing = indexedExisting[i];
        const lowerExisting = existing.termLower;
        const lowerExistingTrans = existing.transLower;

        let isSimilar = false;

        // 1. Exact match on term
        if (lowerNew && lowerExisting && lowerNew === lowerExisting) {
            isSimilar = true;
        }
        // 2. Exact match on translation (prevents mapping two different english words to same translation)
        else if (lowerNewTrans && lowerExistingTrans && lowerNewTrans === lowerExistingTrans) {
            isSimilar = true;
        }
        // 3. Levenshtein ratio >= 0.7 for catching typos
        else if (
            lowerNew &&
            lowerExisting &&
            getSimilarityRatioFromStemmed(newTermStem, lowerNew.length, existing.termStem, lowerExisting.length, 0.7) >= 0.7
        ) {
            isSimilar = true;
        }
        // 4. Word boundary substring inclusion (either way)
        else if (
            lowerNew &&
            lowerExisting &&
            (isWordIncluded(lowerNew, lowerExisting) || isWordIncluded(lowerExisting, lowerNew))
        ) {
            isSimilar = true;
        }
        // 5. Check translation similarity (tighter threshold of 0.8 to avoid false positives on short words)
        else if (
            lowerNewTrans &&
            lowerExistingTrans &&
            getSimilarityRatioFromStemmed(newTransStem, lowerNewTrans.length, existing.transStem, lowerExistingTrans.length, 0.8) >= 0.8
        ) {
            isSimilar = true;
        }

        if (isSimilar) {
            if (!matches) matches = [];
            matches.push(existing.raw);
        }
    }

    return matches || EMPTY_ARRAY;
};

const GlossaryReviewTermCard = memo(({
    index,
    term,
    isSelected,
    mergeTarget,
    similar,
    isExpanded,
    onToggle,
    onTermChange,
    onTermBlur,
    onSetMergeTarget,
    onToggleExpandedWarning,
}) => {
    const isMerged = !!mergeTarget;
    const typeColorClass = TYPE_COLORS[normalizeType(term.type)] || TYPE_COLORS.other;
    const displaySimilar = isExpanded ? similar : similar.slice(0, 2);

    return (
        <div
            onClick={() => onToggle(index)}
            className={`p-4 rounded-lg border-2 cursor-pointer transition-all ${isSelected
                ? (isMerged ? 'border-emerald-500 bg-emerald-50 dark:bg-emerald-900/10' : 'border-blue-500 bg-blue-50 dark:bg-blue-900/20')
                : 'border-gray-200 dark:border-gray-700 hover:border-blue-300 dark:hover:border-blue-700'
                }`}
        >
            <div className="flex items-start gap-3">
                <div className={`mt-1 w-5 h-5 rounded border-2 flex items-center justify-center transition-colors shrink-0 ${isSelected
                    ? (isMerged ? 'border-emerald-500 bg-emerald-500' : 'border-blue-500 bg-blue-500')
                    : 'border-gray-300 dark:border-gray-600'
                    }`}>
                    {isSelected && (
                        <Check size={14} className="text-white" />
                    )}
                </div>
                <div className="flex-1 min-w-0">
                    {isMerged && (
                        <div className="text-xs font-medium text-emerald-600 dark:text-emerald-400 mb-1 flex items-center gap-1">
                            <Merge size={12} />
                            Merging into: {mergeTarget}
                        </div>
                    )}
                    <div className="flex flex-wrap items-center gap-2 mb-2">
                        <input
                            type="text"
                            value={term.term}
                            onChange={(e) => onTermChange(index, 'term', e.target.value)}
                            onBlur={() => onTermBlur(index, term)}
                            onClick={(e) => e.stopPropagation()}
                            className="font-bold text-gray-900 dark:text-white bg-transparent border-b border-gray-300 dark:border-gray-600 focus:border-blue-500 outline-none px-1 py-0.5 min-w-[120px]"
                            placeholder="Term"
                        />
                        <select
                            value={normalizeType(term.type)}
                            aria-label={`Type of ${term.term}`}
                            onChange={(e) => onTermChange(index, 'type', e.target.value)}
                            onClick={(e) => e.stopPropagation()}
                            className={`text-sm px-2 py-0.5 rounded-full border-none outline-none cursor-pointer ${typeColorClass}`}
                        >
                            {TERM_TYPES.map(t => <option key={t} value={t}>{typeLabel(t)}</option>)}
                            {!TERM_TYPES.includes(normalizeType(term.type)) && (
                                <option value={normalizeType(term.type)}>{typeLabel(term.type)}</option>
                            )}
                        </select>
                        <select
                            value={normalizeGender(term.gender)}
                            aria-label={`Gender of ${term.term}`}
                            onChange={(e) => onTermChange(index, 'gender', e.target.value)}
                            onClick={(e) => e.stopPropagation()}
                            className="text-sm px-2 py-0.5 rounded-full bg-gray-100 dark:bg-gray-700 text-gray-600 dark:text-gray-300 border-none outline-none cursor-pointer"
                        >
                            <option value="">Not set</option>
                            <option value="masculine">Masculine</option>
                            <option value="feminine">Feminine</option>
                            <option value="neuter">Neuter</option>
                        </select>
                    </div>
                    <textarea
                        value={term.description}
                        onChange={(e) => onTermChange(index, 'description', e.target.value)}
                        onClick={(e) => e.stopPropagation()}
                        className="w-full text-sm text-gray-600 dark:text-gray-400 mb-2 bg-transparent border border-gray-200 dark:border-gray-700 rounded p-2 focus:border-blue-500 outline-none resize-y"
                        rows={2}
                        placeholder="Description"
                    />
                    {term.context_quote && (
                        <div className="text-xs text-gray-500 dark:text-gray-400 italic mb-3 border-l-2 border-gray-300 dark:border-gray-600 pl-2 py-1 bg-gray-50 dark:bg-gray-800/50 rounded-r">
                            “{term.context_quote}”
                        </div>
                    )}
                    <div className="flex items-center gap-2 text-sm">
                        <span className="text-gray-500 dark:text-gray-400 shrink-0">Translation:</span>
                        <input
                            type="text"
                            value={term.translation}
                            onChange={(e) => onTermChange(index, 'translation', e.target.value)}
                            onBlur={() => onTermBlur(index, term)}
                            onClick={(e) => e.stopPropagation()}
                            className="font-medium text-indigo-600 dark:text-indigo-400 bg-transparent border-b border-gray-300 dark:border-gray-600 focus:border-indigo-500 outline-none px-1 py-0.5 flex-1"
                            placeholder="Translation"
                        />
                    </div>
                </div>
            </div>
            {similar.length > 0 && (
                <div className="mt-3 p-3 bg-yellow-50 dark:bg-yellow-900/20 rounded-lg border border-yellow-200 dark:border-yellow-700/50">
                    <div className="flex items-center gap-2 mb-2">
                        <AlertCircle size={14} className="text-yellow-600 dark:text-yellow-400" />
                        <span className="text-xs font-medium text-yellow-800 dark:text-yellow-200">
                            Similar existing terms found:
                        </span>
                    </div>
                    <div className="flex flex-col gap-2">
                        {displaySimilar.map((t, i) => (
                            <div key={i} className="flex items-center justify-between px-3 py-2 bg-yellow-100 dark:bg-yellow-900/40 rounded border border-yellow-200 dark:border-yellow-700/50">
                                <div className="flex flex-col gap-0.5">
                                    <span className="text-xs font-bold text-yellow-900 dark:text-yellow-100">{t.term}</span>
                                    {t.translation && <span className="text-[10px] text-yellow-700 dark:text-yellow-300">{t.translation}</span>}
                                </div>
                                <button
                                    onClick={(e) => {
                                        e.stopPropagation();
                                        onSetMergeTarget(index, t.term);
                                    }}
                                    className="text-[10px] px-2 py-1 bg-yellow-200 hover:bg-yellow-300 dark:bg-yellow-700 dark:hover:bg-yellow-600 text-yellow-800 dark:text-yellow-100 rounded transition-colors font-medium flex items-center gap-1"
                                >
                                    <Merge size={10} />
                                    Merge
                                </button>
                            </div>
                        ))}
                        {similar.length > 2 && (
                            <button
                                onClick={(e) => onToggleExpandedWarning(index, e)}
                                className="text-xs text-yellow-700 dark:text-yellow-400 hover:underline flex items-center gap-1 mt-1 self-start"
                            >
                                {isExpanded ? <><ChevronUp size={12} /> Show less</> : <><ChevronDown size={12} /> +{similar.length - 2} more</>}
                            </button>
                        )}
                    </div>
                </div>
            )}
        </div>
    );
});

GlossaryReviewTermCard.displayName = 'GlossaryReviewTermCard';

const GlossaryReviewModal = ({ isOpen, onClose, onConfirm, newTerms, existingTerms = EMPTY_ARRAY, onDelete }) => {
    const { confirm } = useDialogs();
    const [editableTerms, setEditableTerms] = useState([]);
    const [selectedTerms, setSelectedTerms] = useState(new Set());
    const [similarities, setSimilarities] = useState({});
    const [mergeTargets, setMergeTargets] = useState({}); // { idx: existingTermName }
    const [expandedWarnings, setExpandedWarnings] = useState({});

    const safeExistingTerms = existingTerms || EMPTY_ARRAY;
    const existingIndex = useMemo(
        () => buildExistingIndex(safeExistingTerms),
        [safeExistingTerms]
    );
    const existingIndexRef = useRef(existingIndex);
    existingIndexRef.current = existingIndex;

    useEffect(() => {
        if (isOpen && newTerms) {
            const initialTerms = newTerms.map(t => ({ ...t }));
            setEditableTerms(initialTerms);

            // Automatically select terms that don't have exact name matches,
            // but keep exact matches unselected by default so users don't accidentally duplicate
            const { exactNames } = existingIndexRef.current;
            const initialSelection = new Set();
            initialTerms.forEach((term, idx) => {
                if (!exactNames.has((term.term || '').toLowerCase())) {
                    initialSelection.add(idx);
                }
            });
            setSelectedTerms(initialSelection);

            setMergeTargets({});
            setExpandedWarnings({});
        }
    }, [isOpen, newTerms]);

    useEffect(() => {
        if (isOpen && newTerms) {
            const sims = {};
            newTerms.forEach((term, idx) => {
                sims[idx] = findSimilarTerms(term, existingIndex.entries);
            });
            setSimilarities(sims);
        }
    }, [isOpen, newTerms, existingIndex]);

    const handleTermChange = useCallback((index, field, value) => {
        setEditableTerms(prev => {
            const updated = [...prev];
            updated[index] = { ...updated[index], [field]: value };
            return updated;
        });
    }, []);

    const handleTermBlur = useCallback((idx, termObj) => {
        setSimilarities(prev => ({
            ...prev,
            [idx]: findSimilarTerms(termObj, existingIndex.entries)
        }));
    }, [existingIndex]);

    const toggleTerm = useCallback((idx) => {
        setSelectedTerms(prev => {
            const newSelection = new Set(prev);
            if (newSelection.has(idx)) {
                newSelection.delete(idx);
            } else {
                newSelection.add(idx);
            }
            return newSelection;
        });
    }, []);

    const setMergeTarget = useCallback((idx, existingTermName) => {
        setMergeTargets(prev => ({
            ...prev,
            [idx]: existingTermName
        }));
        // Auto-select if merged
        setSelectedTerms(prev => {
            if (prev.has(idx)) return prev;
            const newSelection = new Set(prev);
            newSelection.add(idx);
            return newSelection;
        });
    }, []);

    const toggleExpandedWarning = useCallback((idx, e) => {
        e.stopPropagation();
        setExpandedWarnings(prev => ({
            ...prev,
            [idx]: !prev[idx]
        }));
    }, []);

    const handleBulkChange = (field, value) => {
        setEditableTerms(prev => {
            const updated = [...prev];
            selectedTerms.forEach(idx => {
                updated[idx] = { ...updated[idx], [field]: value };
            });
            return updated;
        });
    };

    const handleConfirm = () => {
        const addedTerms = [];
        const updatedTerms = [];

        editableTerms.forEach((term, idx) => {
            if (selectedTerms.has(idx)) {
                const targetName = mergeTargets[idx];
                if (targetName) {
                    updatedTerms.push({ ...term, original_term_name: targetName });
                } else {
                    addedTerms.push(term);
                }
            }
        });

        onConfirm(addedTerms, updatedTerms);
    };

    if (!isOpen) return null;

    return (
        <Modal
            open={isOpen}
            onClose={onClose}
            title="Review the suggested terms"
            subtitle={`${editableTerms.length} new ${editableTerms.length === 1 ? 'term' : 'terms'}. Choose the ones to add to the glossary.`}
            width="3xl"
            bodyClassName="p-0"
            footerStart={onDelete && (
                <Button variant="ghost" size="sm" icon={Trash2} className="text-rose-600 dark:text-rose-400"
                    title="Discard these suggestions and ask for new ones"
                    onClick={async () => {
                        if (await confirm({
                            title: 'Discard these suggestions?',
                            message: 'Nothing is added to the glossary. You can ask for new suggestions afterwards.',
                            confirmLabel: 'Discard', danger: true,
                        })) {
                            onDelete();
                            onClose();
                        }
                    }}>
                    Discard suggestions
                </Button>
            )}
            footer={(
                <>
                    <Button variant="ghost" onClick={onClose}>Cancel</Button>
                    <Button variant="primary" icon={Plus} disabled={selectedTerms.size === 0} onClick={handleConfirm}>
                        Add {selectedTerms.size} {selectedTerms.size === 1 ? 'term' : 'terms'}
                    </Button>
                </>
            )}
        >
                    {/* Actions & Bulk */}
                    <div className="px-6 py-3 border-b border-gray-200 dark:border-gray-700 flex flex-wrap items-center justify-between gap-4">
                        <div className="flex items-center gap-4">
                            <button
                                onClick={() => setSelectedTerms(new Set(editableTerms.map((_, idx) => idx)))}
                                className="text-sm font-medium text-blue-600 hover:text-blue-700 dark:text-blue-400"
                            >
                                Select all
                            </button>
                            <span className="text-gray-300">|</span>
                            <button
                                onClick={() => setSelectedTerms(new Set())}
                                className="text-sm font-medium text-gray-500 hover:text-gray-700 dark:text-gray-400"
                            >
                                Select none
                            </button>
                            <span className="text-xs text-gray-400 ml-2">
                                {selectedTerms.size} selected
                            </span>
                        </div>
                        
                        {selectedTerms.size > 0 && (
                            <div className="flex items-center gap-2 text-sm">
                                <span className="text-gray-500 dark:text-gray-400 text-xs font-medium uppercase tracking-wider">Bulk Edit:</span>
                                <select
                                    onChange={(e) => handleBulkChange('type', e.target.value)}
                                    className="px-2 py-1 rounded bg-gray-100 dark:bg-gray-700 text-gray-600 dark:text-gray-300 border-none outline-none cursor-pointer"
                                    defaultValue=""
                                >
                                    <option value="" disabled>Type...</option>
                                    {TERM_TYPES.map(t => <option key={t} value={t}>{typeLabel(t)}</option>)}
                                </select>
                                <select
                                    onChange={(e) => handleBulkChange('gender', e.target.value)}
                                    className="px-2 py-1 rounded bg-gray-100 dark:bg-gray-700 text-gray-600 dark:text-gray-300 border-none outline-none cursor-pointer"
                                    defaultValue=""
                                >
                                    <option value="" disabled>Gender...</option>
                                    <option value="masculine">Masculine</option>
                                    <option value="feminine">Feminine</option>
                                    <option value="neuter">Neuter</option>
                                    <option value="n/a">Not set</option>
                                </select>
                            </div>
                        )}
                    </div>

                    {/* Terms List */}
                    <div className="flex-1 overflow-y-auto p-6 space-y-3">
                        {editableTerms.length === 0 ? (
                            <div className="text-center py-12 text-gray-500 dark:text-gray-400">
                                <p className="text-lg font-medium mb-2">No new terms found</p>
                                <p className="text-sm">The AI didn’t discover any new terminology in the selected episodes.</p>
                            </div>
                        ) : (
                            editableTerms.map((term, idx) => (
                                <GlossaryReviewTermCard
                                    key={idx}
                                    index={idx}
                                    term={term}
                                    isSelected={selectedTerms.has(idx)}
                                    mergeTarget={mergeTargets[idx]}
                                    similar={similarities[idx] || EMPTY_ARRAY}
                                    isExpanded={!!expandedWarnings[idx]}
                                    onToggle={toggleTerm}
                                    onTermChange={handleTermChange}
                                    onTermBlur={handleTermBlur}
                                    onSetMergeTarget={setMergeTarget}
                                    onToggleExpandedWarning={toggleExpandedWarning}
                                />
                            ))
                        )}
                    </div>

        </Modal>
    );
};

export default GlossaryReviewModal;
