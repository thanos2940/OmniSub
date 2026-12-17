import { useCallback, useMemo } from 'react';
import { Book } from 'lucide-react';
import GlossaryRow from './GlossaryRow';

const DEFAULT_ALL_TYPES = ['Character', 'Location', 'Organization', 'Object', 'Technique', 'Other'];

const GlossaryTable = ({
    filteredTerms,
    selectedTerms,
    toggleSelectTerm,
    toggleSelectAllFiltered,
    expandedDiffUid,
    setExpandedDiffUid,
    handleTermChange,
    handleAdoptUpstream,
    handleRevertToUniverse,
    handleSilenceUpstreamDiff,
    handleInlinePromote,
    handleRemoveTerm,
    promotingTerm,
    parentProject,
    readOnly = false,
    allTypes = DEFAULT_ALL_TYPES,
    totalTerms = null,
}) => {
    // An empty glossary is not the same as a filter that hides everything: say which one it is.
    const empty = totalTerms === 0;
    const allFilteredSelected = useMemo(
        () => filteredTerms.length > 0 && filteredTerms.every(t => selectedTerms.has(t.term._uid)),
        [filteredTerms, selectedTerms]
    );
    const handleToggleDiff = useCallback((uid, isOpen) => {
        setExpandedDiffUid(isOpen ? null : uid);
    }, [setExpandedDiffUid]);

    return (
        <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse">
                <thead>
                    <tr className="border-b border-gray-100 dark:border-gray-700 bg-gray-50/80 dark:bg-gray-850/80 text-[11px] font-bold text-gray-500 dark:text-gray-400 uppercase tracking-wider">
                        {!readOnly && (
                            <th className="p-3 w-10 text-center">
                                <input
                                    type="checkbox"
                                    checked={allFilteredSelected}
                                    onChange={toggleSelectAllFiltered}
                                    aria-label="Select all shown terms"
                                    className="rounded text-indigo-600 focus:ring-indigo-500 w-3.5 h-3.5 border-gray-300"
                                />
                            </th>
                        )}
                        <th className="p-3 min-w-[180px]">Source Term</th>
                        <th className="p-3 min-w-[200px]">Translation</th>
                        <th className="p-3 w-36 min-w-[9rem]">Type</th>
                        <th className="p-3 w-32 min-w-[8rem]">Gender</th>
                        <th className="p-3 min-w-[200px]">Notes &amp; Used as</th>
                        <th className="p-3 w-28 text-center">Actions</th>
                    </tr>
                </thead>
                <tbody className="divide-y divide-gray-100 dark:divide-gray-750 text-xs">
                    {filteredTerms.length === 0 ? (
                        <tr>
                            <td colSpan={readOnly ? 6 : 7} className="text-center py-12 text-muted">
                                <Book className="w-8 h-8 mx-auto mb-2 text-icon-muted" aria-hidden="true" />
                                <p className="font-semibold text-muted">{empty ? 'No terms yet' : 'No glossary terms match your filter'}</p>
                                <p className="text-[11px] mt-0.5">{empty ? 'Add a term, find terms in the dialogue, or let the AI build the glossary.' : 'Try clearing your search or adding new terms.'}</p>
                            </td>
                        </tr>
                    ) : (
                        filteredTerms.map(({ term }) => (
                            <GlossaryRow
                                key={term._uid}
                                term={term}
                                isSelected={selectedTerms.has(term._uid)}
                                isModifiedDiffOpen={expandedDiffUid === term._uid}
                                isPromoting={Boolean(promotingTerm && promotingTerm === term.term)}
                                parentProject={parentProject}
                                readOnly={readOnly}
                                allTypes={allTypes}
                                onToggleSelect={toggleSelectTerm}
                                onToggleDiff={handleToggleDiff}
                                onTermChange={handleTermChange}
                                onAdoptUpstream={handleAdoptUpstream}
                                onRevertToUniverse={handleRevertToUniverse}
                                onSilenceUpstreamDiff={handleSilenceUpstreamDiff}
                                onInlinePromote={handleInlinePromote}
                                onRemoveTerm={handleRemoveTerm}
                            />
                        ))
                    )}
                </tbody>
            </table>
        </div>
    );
};

export default GlossaryTable;
