import { useState, useRef, useEffect, useCallback, useMemo, useDeferredValue, useReducer } from 'react';
import { TERM_TYPES, normalizeType, typeLabel } from './termKinds';
import { api } from '../../api';
import { useDialogs } from '../../context/DialogContext';

const FACET_FIELDS = new Set(['type', 'upstream_modified', 'inherited', 'is_override']);

let _uidCounter = 0;
export const ensureUids = (arr) => (arr || []).map(t => (t && t._uid != null) ? t : { ...t, _uid: `t${Date.now()}_${_uidCounter++}` });
export const stripUids = (arr) => (arr || []).map(t => {
    if (!t || typeof t !== 'object') return t;
    const copy = { ...t };
    delete copy._uid;
    return copy;
});

// One shared empty list: a fresh `[]` default on every render would look like a new prop each time.
export const NO_SUPPRESSED_TERMS = Object.freeze([]);

const sameList = (a, b) => a === b || (a.length === b.length && a.every((v, i) => v === b[i]));

const deepEqualIgnoreUid = (a, b) => {
    if (Object.is(a, b)) return true;
    if (a == null || b == null || typeof a !== 'object' || typeof b !== 'object') return false;
    if (Array.isArray(a)) {
        if (!Array.isArray(b) || a.length !== b.length) return false;
        for (let i = 0; i < a.length; i++) {
            if (!deepEqualIgnoreUid(a[i], b[i])) return false;
        }
        return true;
    }
    if (Array.isArray(b)) return false;
    const keysA = Object.keys(a);
    const keysB = Object.keys(b);
    let countA = 0;
    for (let i = 0; i < keysA.length; i++) {
        const k = keysA[i];
        if (k === '_uid') continue;
        const valA = a[k];
        if (valA === undefined) continue;
        countA += 1;
        if (!deepEqualIgnoreUid(valA, b[k])) return false;
    }
    let countB = 0;
    for (let i = 0; i < keysB.length; i++) {
        const k = keysB[i];
        if (k === '_uid') continue;
        if (b[k] === undefined) continue;
        countB += 1;
    }
    return countA === countB;
};

export const areTermsEqual = (a, b) => {
    const listA = a || [];
    const listB = b || [];
    if (listA === listB) return true;
    if (listA.length !== listB.length) return false;
    for (let i = 0; i < listA.length; i++) {
        if (!deepEqualIgnoreUid(listA[i], listB[i])) return false;
    }
    return true;
};

export const SOURCE_FILTERS = {
    ALL: 'all',
    INHERITED: 'inherited',
    OVERRIDE: 'override',
    PROJECT_ONLY: 'project_only',
    UPSTREAM_MODIFIED: 'upstream_modified',
    SUPPRESSED: 'suppressed',
};

export const useGlossaryState = ({
    glossary,
    initialSuppressed = NO_SUPPRESSED_TERMS,
    onChange,
    readOnly = false,
    projectName = null,
    parentProject = null,
    toast = null,
}) => {
    const [terms, setTerms] = useState(() => ensureUids(glossary?.terms || []));
    const termsRef = useRef(terms);
    termsRef.current = terms;
    const uidIndexMapRef = useRef(new Map());
    const skipFacetForTermsRef = useRef(null);
    const cachedFacetsRef = useRef(null);
    const pinnedEditUidsRef = useRef(new Set());
    const lastFilterKeyRef = useRef('');
    const pendingInlineEditRef = useRef(null);
    const cachedFilteredRef = useRef(null);
    const getTerms = useCallback(() => termsRef.current, []);

    const findIndexByUid = useCallback((list, uid) => {
        let idx = uidIndexMapRef.current.get(uid);
        if (idx !== undefined && idx < list.length && list[idx]?._uid === uid) {
            return idx;
        }
        const rebuilt = new Map();
        for (let i = 0; i < list.length; i++) {
            rebuilt.set(list[i]._uid, i);
        }
        uidIndexMapRef.current = rebuilt;
        idx = rebuilt.get(uid);
        return idx === undefined ? -1 : idx;
    }, []);
    const { confirm } = useDialogs();
    const [suppressedTerms, setSuppressedTerms] = useState(() => initialSuppressed || []);
    const [selectedTerms, setSelectedTerms] = useState(new Set());
    const [promotingTerm, setPromotingTerm] = useState(null);
    const [expandedDiffUid, setExpandedDiffUid] = useState(null);

    // Filters
    const [searchFilter, setSearchFilter] = useState('');
    const [sourceFilter, setSourceFilter] = useState(SOURCE_FILTERS.ALL);
    const [typeFilter, setTypeFilter] = useState('All');

    const isInternalUpdateRef = useRef(false);
    const dirtyRef = useRef(false);
    const [, rerender] = useReducer(n => n + 1, 0);
    const debounceTimerRef = useRef(null);
    const originalTermsMapRef = useRef(new Map());

    useEffect(() => {
        const map = new Map();
        (glossary?.terms || []).forEach(t => {
            if (t.term) {
                map.set(t.term.toLowerCase().trim ? t.term.toLowerCase().trim() : t.term.toLowerCase(), t);
            }
        });
        originalTermsMapRef.current = map;
    }, [glossary?.terms]);

    // The server copy (what the parent last passed in). A refetch with new content replaces the terms only
    // while nothing is edited; with unsaved edits it only raises `serverChanged`, and reloadFromServer()
    // takes the server copy when the user asks for it. A refetch with the same content changes nothing.
    const [serverChanged, setServerChangedState] = useState(false);
    const serverChangedRef = useRef(false);
    const setServerChanged = useCallback((v) => { serverChangedRef.current = v; setServerChangedState(v); }, []);
    const serverTermsRef = useRef(glossary?.terms);
    const lastEmittedTermsRef = useRef(null);
    const serverSuppressedRef = useRef(initialSuppressed || NO_SUPPRESSED_TERMS);

    useEffect(() => {
        const incoming = glossary?.terms;
        if (incoming === serverTermsRef.current) return;
        if (dirtyRef.current && incoming === lastEmittedTermsRef.current) {
            serverTermsRef.current = incoming;
            return;
        }
        if (areTermsEqual(incoming, serverTermsRef.current)) {
            serverTermsRef.current = incoming;
            return;
        }
        serverTermsRef.current = incoming;
        if (dirtyRef.current) {
            // The parent echoing our own edits back (onChange) is not a change on the server.
            if (lastEmittedTermsRef.current && areTermsEqual(incoming, lastEmittedTermsRef.current)) return;
            if (!areTermsEqual(incoming, termsRef.current)) setServerChanged(true);
        } else {
            setTerms(ensureUids(incoming || []));
        }
    }, [glossary?.terms, setServerChanged]);

    useEffect(() => {
        const next = initialSuppressed || NO_SUPPRESSED_TERMS;
        if (sameList(next, serverSuppressedRef.current)) return;
        serverSuppressedRef.current = next;
        if (dirtyRef.current) {
            setServerChanged(true);
        } else {
            setSuppressedTerms(prev => (sameList(prev, next) ? prev : next));
        }
    }, [initialSuppressed, setServerChanged]);

    // Discard the unsaved edits and show the server copy.
    const reloadFromServer = useCallback(() => {
        dirtyRef.current = false;
        isInternalUpdateRef.current = false;
        lastEmittedTermsRef.current = null;
        setTerms(ensureUids(serverTermsRef.current || []));
        setSuppressedTerms(serverSuppressedRef.current);
        setSelectedTerms(new Set());
        setServerChanged(false);
    }, [setServerChanged]);

    // After a successful save: nothing is unsaved any more; if the server copy moved meanwhile, show it.
    const markSaved = useCallback(() => {
        dirtyRef.current = false;
        lastEmittedTermsRef.current = null;
        if (serverChangedRef.current) reloadFromServer();
        else rerender();
    }, [reloadFromServer]);

    // Debounced sync with parent
    useEffect(() => {
        if (onChange && isInternalUpdateRef.current) {
            if (debounceTimerRef.current) {
                clearTimeout(debounceTimerRef.current);
            }

            debounceTimerRef.current = setTimeout(() => {
                const emittedTerms = stripUids(terms);
                lastEmittedTermsRef.current = emittedTerms;
                onChange({ ...glossary, terms: emittedTerms }, suppressedTerms);
                isInternalUpdateRef.current = false;
            }, 300);
        }

        return () => {
            if (debounceTimerRef.current) {
                clearTimeout(debounceTimerRef.current);
            }
        };
    }, [terms, suppressedTerms, onChange, glossary]);

    const handleTermChange = useCallback((uid, field, value) => {
        if (readOnly) return;
        setTerms(prev => {
            const idx = findIndexByUid(prev, uid);
            if (idx === -1) return prev;
            isInternalUpdateRef.current = true;
            dirtyRef.current = true;
            pinnedEditUidsRef.current.add(uid);
            const next = prev.slice();
            next[idx] = { ...next[idx], [field]: value };
            pendingInlineEditRef.current = {
                prevTerms: prev,
                nextTerms: next,
                uid,
                index: idx,
            };
            if (!FACET_FIELDS.has(field)) {
                skipFacetForTermsRef.current = next;
            }
            return next;
        });
    }, [readOnly, findIndexByUid]);

    // Asked first, then removed by _uid (the position may have moved while the question was open).
    const handleRemoveTerm = useCallback(async (uid) => {
        if (readOnly) return;
        const targetTerm = termsRef.current.find(t => t._uid === uid);
        if (!targetTerm) return;
        const name = targetTerm.term || 'this term';
        if (targetTerm.inherited) {
            const ok = await confirm({
                title: `Hide "${name}" in this show?`,
                message: `It comes from ${targetTerm.inherited_from || 'the shared universe'}, where it stays, along with the other shows that share it.`,
                confirmLabel: 'Hide in this show',
            });
            if (!ok) return;
            const normName = (targetTerm.term || '').trim();
            if (normName) setSuppressedTerms(sup => sup.includes(normName) ? sup : [...sup, normName]);
            if (toast?.info) toast.info(`"${name}" is hidden in this show. Save the glossary to keep it so.`);
        } else {
            const ok = await confirm({
                title: `Remove "${name}"?`,
                message: 'It leaves the glossary when you save it.',
                confirmLabel: 'Remove', danger: true,
            });
            if (!ok) return;
        }
        isInternalUpdateRef.current = true;
        dirtyRef.current = true;
        setTerms(prev => prev.filter(t => t._uid !== uid));
    }, [readOnly, toast, confirm]);

    const handleUnsuppressTerm = useCallback((termName) => {
        isInternalUpdateRef.current = true;
        dirtyRef.current = true;
        setSuppressedTerms(prev => prev.filter(t => t.toLowerCase() !== termName.toLowerCase()));
        if (toast?.success) toast.success(`"${termName}" restored. Click Save to apply.`);
    }, [toast]);

    const handleRevertToUniverse = useCallback((uid) => {
        setTerms(prev => {
            const idx = findIndexByUid(prev, uid);
            if (idx === -1) return prev;
            const targetTerm = prev[idx];
            if (!targetTerm || !targetTerm.term) return prev;
            const parentDef = targetTerm.parent_term || originalTermsMapRef.current.get(targetTerm.term.toLowerCase());
            if (!parentDef) return prev;

            isInternalUpdateRef.current = true;
            dirtyRef.current = true;
            const next = prev.slice();
            next[idx] = {
                ...next[idx],
                translation: parentDef.translation || '',
                type: parentDef.type || 'other',
                gender: parentDef.gender || 'neuter',
                description: parentDef.description || '',
                keep_original: parentDef.keep_original || false,
                case_sensitive: parentDef.case_sensitive !== false,
                is_override: false,
                upstream_modified: false,
            };
            if (toast?.info) toast.info(`Reverted "${targetTerm.term}" to universe standard.`);
            return next;
        });
    }, [toast, findIndexByUid]);

    const handleAdoptUpstream = useCallback((uid) => {
        setTerms(prev => {
            const idx = findIndexByUid(prev, uid);
            if (idx === -1) return prev;
            const targetTerm = prev[idx];
            if (!targetTerm || !targetTerm.parent_term) return prev;
            const parentDef = targetTerm.parent_term;

            isInternalUpdateRef.current = true;
            dirtyRef.current = true;
            const next = prev.slice();
            next[idx] = {
                ...next[idx],
                translation: parentDef.translation || targetTerm.translation,
                type: parentDef.type || targetTerm.type,
                gender: parentDef.gender || targetTerm.gender,
                description: parentDef.description || targetTerm.description,
                keep_original: parentDef.keep_original ?? targetTerm.keep_original,
                case_sensitive: parentDef.case_sensitive ?? targetTerm.case_sensitive,
                upstream_modified: false,
            };
            if (toast?.success) toast.success(`Adopted upstream definition for "${targetTerm.term}".`);
            return next;
        });
    }, [toast, findIndexByUid]);

    const handleSilenceUpstreamDiff = useCallback((uid) => {
        setTerms(prev => {
            const idx = findIndexByUid(prev, uid);
            if (idx === -1) return prev;
            const next = prev.slice();
            next[idx] = { ...next[idx], upstream_modified: false };
            return next;
        });
    }, [findIndexByUid]);

    const handleInlinePromote = useCallback(async (term) => {
        if (!projectName || !parentProject) {
            if (toast?.error) toast.error("No parent universe linked to promote to.");
            return;
        }
        if (!term.term || !term.translation) {
            if (toast?.warning) toast.warning("Term and translation are required before promoting.");
            return;
        }

        setPromotingTerm(term.term);
        try {
            await api.promoteTerm(projectName, {
                term: term.term,
                translation: term.translation,
                type: term.type,
                gender: term.gender,
                case_sensitive: term.case_sensitive,
                keep_original: term.keep_original,
                description: term.description,
            });
            if (toast?.success) toast.success(`"${term.term}" promoted to ${parentProject} universe!`);
            setTerms(prev => prev.map(t => (t.term.toLowerCase() === term.term.toLowerCase())
                ? { ...t, inherited: true, inherited_from: parentProject, is_override: false, upstream_modified: false }
                : t
            ));
        } catch (err) {
            console.error("Failed to promote term", err);
            if (toast?.error) toast.error("Failed to promote term to universe.");
        } finally {
            setPromotingTerm(null);
        }
    }, [projectName, parentProject, toast]);

    const handleAddTerm = useCallback(() => {
        const newTerm = {
            _uid: `t${Date.now()}_${_uidCounter++}`,
            term: '',
            translation: '',
            type: typeFilter !== 'All' ? typeFilter.toLowerCase() : 'other',
            gender: 'neuter',
            description: '',
            keep_original: false,
            case_sensitive: false,
            inherited: false,
            is_override: false,
            upstream_modified: false,
        };
        isInternalUpdateRef.current = true;
        dirtyRef.current = true;
        setTerms(prev => [newTerm, ...prev]);
    }, [typeFilter]);

    // Selection handlers
    const toggleSelectTerm = useCallback((uid) => {
        setSelectedTerms(prev => {
            const next = new Set(prev);
            if (next.has(uid)) next.delete(uid);
            else next.add(uid);
            return next;
        });
    }, []);

    // Derived types & counts in a single memoized pass, keeping allTypes referentially stable when types don't change.
    // Skips scanning when handleTermChange only edited non-facet fields (e.g. term, translation, description, sense).
    const prevAllTypesRef = useRef(null);
    const { allTypes, upstreamModifiedCount, inheritedCount, overrideCount } = useMemo(() => {
        if (cachedFacetsRef.current && skipFacetForTermsRef.current === terms) {
            return cachedFacetsRef.current;
        }
        const typeSet = new Set(TERM_TYPES);
        let upstreamModified = 0;
        let inherited = 0;
        let override = 0;
        for (let i = 0; i < terms.length; i++) {
            const t = terms[i];
            typeSet.add(normalizeType(t.type));
            if (t.upstream_modified) upstreamModified += 1;
            if (t.inherited) inherited += 1;
            if (t.is_override) override += 1;
        }
        const nextTypes = Array.from(typeSet, typeLabel);
        const prevTypes = prevAllTypesRef.current;
        const stableAllTypes = (prevTypes && sameList(prevTypes, nextTypes)) ? prevTypes : nextTypes;
        prevAllTypesRef.current = stableAllTypes;
        const result = {
            allTypes: stableAllTypes,
            upstreamModifiedCount: upstreamModified,
            inheritedCount: inherited,
            overrideCount: override,
        };
        cachedFacetsRef.current = result;
        return result;
    }, [terms]);

    // Defer search filtering so typing in the search box stays synchronous while row filtering runs at lower priority.
    const deferredSearchFilter = useDeferredValue(searchFilter);

    // Filter computation
    // `structureVersion` names which terms are listed and in what order: an inline edit keeps it, anything that lists
    // them anew (a filter, an added or removed term, a reload) raises it.
    const { items: filteredTerms, structureVersion: filteredStructureVersion } = useMemo(() => {
        const filterKey = `${deferredSearchFilter}\0${sourceFilter}\0${typeFilter}`;
        if (filterKey !== lastFilterKeyRef.current) {
            pinnedEditUidsRef.current.clear();
            lastFilterKeyRef.current = filterKey;
        }
        const cached = cachedFilteredRef.current;
        if (cached && cached.terms === terms && cached.filterKey === filterKey) {
            return cached;
        }
        const pending = pendingInlineEditRef.current;
        if (
            cached &&
            cached.filterKey === filterKey &&
            pending &&
            pending.prevTerms === cached.terms &&
            pending.nextTerms === terms
        ) {
            const filteredIdx = cached.uidToFilteredIndex.get(pending.uid);
            if (filteredIdx !== undefined) {
                const patched = cached.items.slice();
                patched[filteredIdx] = { term: terms[pending.index], index: pending.index };
                const next = {
                    terms,
                    filterKey,
                    items: patched,
                    uidToFilteredIndex: cached.uidToFilteredIndex,
                    structureVersion: cached.structureVersion,
                };
                cachedFilteredRef.current = next;
                pendingInlineEditRef.current = null;
                return next;
            }
        }
        pendingInlineEditRef.current = null;

        const pinnedUids = pinnedEditUidsRef.current;
        const q = deferredSearchFilter.toLowerCase();
        const normalizedTypeFilter = typeFilter === 'All' ? null : normalizeType(typeFilter);
        const result = [];
        const uidToFilteredIndex = new Map();
        for (let index = 0; index < terms.length; index++) {
            const term = terms[index];
            if (pinnedUids.has(term._uid)) {
                uidToFilteredIndex.set(term._uid, result.length);
                result.push({ term, index });
                continue;
            }
            const matchesSearch = !q ||
                (term.term && term.term.toLowerCase().includes(q)) ||
                (term.translation && term.translation.toLowerCase().includes(q)) ||
                (term.description && term.description.toLowerCase().includes(q));
            if (!matchesSearch) continue;

            if (sourceFilter === SOURCE_FILTERS.INHERITED && !term.inherited) continue;
            if (sourceFilter === SOURCE_FILTERS.OVERRIDE && !term.is_override) continue;
            if (sourceFilter === SOURCE_FILTERS.PROJECT_ONLY && (term.inherited || term.is_override)) continue;
            if (sourceFilter === SOURCE_FILTERS.UPSTREAM_MODIFIED && !term.upstream_modified) continue;

            if (normalizedTypeFilter !== null && normalizeType(term.type) !== normalizedTypeFilter) continue;

            uidToFilteredIndex.set(term._uid, result.length);
            result.push({ term, index });
        }
        const rebuilt = {
            terms,
            filterKey,
            items: result,
            uidToFilteredIndex,
            structureVersion: (cached?.structureVersion ?? 0) + 1,
        };
        cachedFilteredRef.current = rebuilt;
        return rebuilt;
    }, [terms, deferredSearchFilter, sourceFilter, typeFilter]);

    const filteredTermsRef = useRef(filteredTerms);
    filteredTermsRef.current = filteredTerms;

    const toggleSelectAllFiltered = useCallback(() => {
        const visibleUids = filteredTermsRef.current.map(t => t.term._uid);
        setSelectedTerms(prev => {
            const allSelected = visibleUids.length > 0 && prev.size >= visibleUids.length && visibleUids.every(uid => prev.has(uid));
            const next = new Set(prev);
            if (allSelected) {
                visibleUids.forEach(uid => next.delete(uid));
            } else {
                visibleUids.forEach(uid => next.add(uid));
            }
            return next;
        });
    }, []);

    // Bulk actions
    const handleBulkPromote = useCallback(async () => {
        if (!parentProject || !projectName) return;
        const selectedList = terms.filter(t => selectedTerms.has(t._uid) && t.term);
        if (selectedList.length === 0) return;

        try {
            await api.promoteTermsBatch(projectName, selectedList);
            if (toast?.success) toast.success(`Promoted ${selectedList.length} terms to ${parentProject} universe!`);
            setTerms(prev => prev.map(t => selectedTerms.has(t._uid)
                ? { ...t, inherited: true, inherited_from: parentProject, is_override: false, upstream_modified: false }
                : t
            ));
            setSelectedTerms(new Set());
        } catch {
            if (toast?.error) toast.error("Failed to batch promote terms.");
        }
    }, [parentProject, projectName, terms, selectedTerms, toast]);

    const handleBulkSuppress = useCallback(async () => {
        const selectedList = terms.filter(t => selectedTerms.has(t._uid) && t.term);
        if (selectedList.length === 0) return;

        const termNames = selectedList.map(t => t.term.trim());
        try {
            await api.suppressTermsBatch(projectName, termNames);
            setSuppressedTerms(prev => [...new Set([...prev, ...termNames])]);
            setTerms(prev => prev.filter(t => !selectedTerms.has(t._uid)));
            setSelectedTerms(new Set());
            if (toast?.success) toast.success(`Suppressed ${selectedList.length} terms.`);
        } catch {
            if (toast?.error) toast.error("Failed to batch suppress terms.");
        }
    }, [projectName, terms, selectedTerms, toast]);

    const handleBulkRevert = useCallback(async () => {
        const selectedList = terms.filter(t => selectedTerms.has(t._uid) && t.term);
        if (selectedList.length === 0) return;

        const termNames = selectedList.map(t => t.term.trim());
        try {
            await api.revertTermsBatch(projectName, termNames);
            if (toast?.success) toast.success(`Reverted overrides for ${selectedList.length} terms.`);
            setTerms(prev => prev.map(t => {
                if (selectedTerms.has(t._uid) && t.parent_term) {
                    return {
                        ...t,
                        ...t.parent_term,
                        is_override: false,
                        upstream_modified: false,
                    };
                }
                return t;
            }));
            setSelectedTerms(new Set());
        } catch {
            if (toast?.error) toast.error("Failed to batch revert terms.");
        }
    }, [projectName, terms, selectedTerms, toast]);

    const handleBulkDelete = useCallback(async () => {
        const count = selectedTerms.size;
        if (!count) return;
        const ok = await confirm({
            title: `Remove ${count} term${count === 1 ? '' : 's'}?`,
            message: 'They leave the glossary when you save it.',
            confirmLabel: 'Remove', danger: true,
        });
        if (!ok) return;
        isInternalUpdateRef.current = true;
        dirtyRef.current = true;
        setTerms(prev => prev.filter(t => !selectedTerms.has(t._uid)));
        setSelectedTerms(new Set());
        if (toast?.info) toast.info(`Removed ${count} term${count === 1 ? '' : 's'}. Save the glossary to keep the change.`);
    }, [selectedTerms, toast, confirm]);

    const handleHarvestedTermsAdded = useCallback((newHarvestedTerms, directToUniverse = false) => {
        if (!newHarvestedTerms || newHarvestedTerms.length === 0) return;
        if (directToUniverse) {
            const formatted = newHarvestedTerms.map(t => ({
                ...t,
                _uid: `t${Date.now()}_${_uidCounter++}`,
                inherited: true,
                inherited_from: parentProject,
                is_override: false,
            }));
            setTerms(prev => [...formatted, ...prev]);
        } else {
            const formatted = newHarvestedTerms.map(t => ({
                ...t,
                _uid: `t${Date.now()}_${_uidCounter++}`,
                inherited: false,
                is_override: false,
            }));
            setTerms(prev => [...formatted, ...prev]);
            isInternalUpdateRef.current = true;
            dirtyRef.current = true;
        }
    }, [parentProject]);

    return {
        terms,
        termsRef,
        getTerms,
        setTerms,
        suppressedTerms,
        setSuppressedTerms,
        selectedTerms,
        setSelectedTerms,
        promotingTerm,
        expandedDiffUid,
        setExpandedDiffUid,
        searchFilter,
        setSearchFilter,
        sourceFilter,
        setSourceFilter,
        typeFilter,
        setTypeFilter,
        filteredTerms,
        filteredStructureVersion,
        allTypes,
        upstreamModifiedCount,
        inheritedCount,
        overrideCount,
        toggleSelectTerm,
        toggleSelectAllFiltered,
        handleTermChange,
        handleRemoveTerm,
        handleUnsuppressTerm,
        handleRevertToUniverse,
        handleAdoptUpstream,
        handleSilenceUpstreamDiff,
        handleInlinePromote,
        handleAddTerm,
        handleBulkPromote,
        handleBulkSuppress,
        handleBulkRevert,
        handleBulkDelete,
        handleHarvestedTermsAdded,
        dirtyRef,
        // Every edit sets dirtyRef together with the terms or suppressed terms, so the render it causes reads it here.
        isDirty: dirtyRef.current,
        serverChanged,
        reloadFromServer,
        markSaved,
    };
};
