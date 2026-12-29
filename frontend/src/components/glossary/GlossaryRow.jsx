import { memo } from 'react';
import {
    Globe, AlertCircle, ChevronDown, ChevronUp, Check, RotateCcw, ArrowUpCircle, Trash2, EyeOff
} from 'lucide-react';
import { normalizeGender, normalizeType } from './termKinds';
import { IconButton } from '../ui';

const GlossaryRow = memo(function GlossaryRow({
    term,
    isSelected,
    isModifiedDiffOpen,
    isPromoting,
    parentProject,
    readOnly,
    allTypes,
    onToggleSelect,
    onToggleDiff,
    onTermChange,
    onAdoptUpstream,
    onRevertToUniverse,
    onSilenceUpstreamDiff,
    onInlinePromote,
    onRemoveTerm,
}) {
    const parentDef = term.parent_term;

    return (
        <>
            <tr
                data-row-uid={term._uid}
                className={`transition-colors ${
                isSelected
                    ? 'bg-indigo-50/40 dark:bg-indigo-950/20'
                    : term.upstream_modified
                        ? 'bg-amber-50/30 dark:bg-amber-950/15 hover:bg-amber-50/50'
                        : 'hover:bg-gray-50/60 dark:hover:bg-gray-750/40'
            }`}>
                {!readOnly && (
                    <td className="p-3 text-center">
                        <input
                            type="checkbox"
                            checked={isSelected}
                            aria-label={`Select ${term.term || 'term'}`}
                            onChange={() => onToggleSelect(term._uid)}
                            className="rounded text-indigo-600 focus:ring-indigo-500 w-3.5 h-3.5 border-gray-300"
                        />
                    </td>
                )}

                {/* Term Name & Origin Badges */}
                <td className="p-3">
                    <div className="flex flex-col gap-1">
                        <input
                            type="text"
                            value={term.term || ''}
                            disabled={readOnly}
                            aria-label={`Source term${term.term ? ` for ${term.term}` : ''}`}
                            onChange={(e) => onTermChange(term._uid, 'term', e.target.value)}
                            className="w-full font-bold text-gray-900 dark:text-white bg-transparent border-0 focus:ring-1 focus:ring-indigo-500 rounded px-1.5 py-0.5"
                            placeholder="English Term"
                        />
                        <div className="flex items-center gap-1.5 flex-wrap pl-1.5">
                            {term.inherited ? (
                                <span className="text-[10px] font-semibold px-1.5 py-0.2 rounded bg-purple-50 dark:bg-purple-950 text-purple-700 dark:text-purple-300 border border-purple-200 dark:border-purple-900/60 flex items-center gap-1">
                                    <Globe className="w-2.5 h-2.5" />
                                    {term.inherited_from || 'Universe'}
                                </span>
                            ) : term.is_override ? (
                                <span className="text-[10px] font-semibold px-1.5 py-0.2 rounded bg-amber-50 dark:bg-amber-950 text-amber-700 dark:text-amber-300 border border-amber-200 dark:border-amber-900/60">
                                    Local Override
                                </span>
                            ) : (
                                <span className="text-[10px] font-semibold px-1.5 py-0.2 rounded bg-gray-100 dark:bg-gray-700 text-gray-600 dark:text-gray-300">
                                    Project Only
                                </span>
                            )}

                            {term.upstream_modified && (
                                <button
                                    type="button"
                                    onClick={() => onToggleDiff(term._uid, isModifiedDiffOpen)}
                                    className="text-[10px] font-bold px-1.5 py-0.2 rounded bg-badge-warning text-white flex items-center gap-1 shadow-sm"
                                    title="Parent definition changed upstream. Click to compare."
                                >
                                    <AlertCircle className="w-2.5 h-2.5" />
                                    Upstream Changed
                                    {isModifiedDiffOpen ? <ChevronUp className="w-2.5 h-2.5" /> : <ChevronDown className="w-2.5 h-2.5" />}
                                </button>
                            )}
                        </div>
                    </div>
                </td>

                {/* Translation */}
                <td className="p-3">
                    <input
                        type="text"
                        value={term.translation || ''}
                        disabled={readOnly}
                        aria-label={`Translation of ${term.term || 'this term'}`}
                        onChange={(e) => onTermChange(term._uid, 'translation', e.target.value)}
                        className="w-full font-semibold text-indigo-600 dark:text-indigo-400 bg-transparent border-0 focus:ring-1 focus:ring-indigo-500 rounded px-1.5 py-0.5"
                        placeholder="Target Translation"
                    />
                </td>

                {/* Type Dropdown */}
                <td className="p-3">
                    <select
                        value={normalizeType(term.type)}
                        disabled={readOnly}
                        aria-label={`Type of ${term.term || 'this term'}`}
                        onChange={(e) => onTermChange(term._uid, 'type', e.target.value)}
                        className="w-full text-xs font-semibold rounded-lg border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-750 text-gray-800 dark:text-gray-200 py-1 px-2 focus:ring-1 focus:ring-indigo-500"
                    >
                        {allTypes.map(t => (
                            <option key={t} value={t.toLowerCase()}>{t}</option>
                        ))}
                    </select>
                </td>

                {/* Gender Dropdown */}
                <td className="p-3">
                    <select
                        value={normalizeGender(term.gender)}
                        disabled={readOnly}
                        aria-label={`Gender of ${term.term || 'this term'}`}
                        onChange={(e) => onTermChange(term._uid, 'gender', e.target.value)}
                        className="w-full text-xs rounded-lg border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-750 text-gray-800 dark:text-gray-200 py-1 px-2 focus:ring-1 focus:ring-indigo-500"
                    >
                        <option value="">Not set</option>
                        <option value="masculine">Masculine</option>
                        <option value="feminine">Feminine</option>
                        <option value="neuter">Neuter</option>
                    </select>
                </td>

                {/* Description & Flags */}
                <td className="p-3">
                    <div className="flex flex-col gap-1">
                        <input
                            type="text"
                            value={term.description || ''}
                            disabled={readOnly}
                            aria-label={`Context notes for ${term.term || 'this term'}`}
                            onChange={(e) => onTermChange(term._uid, 'description', e.target.value)}
                            className="w-full text-xs text-gray-600 dark:text-gray-300 bg-transparent border-0 focus:ring-1 focus:ring-indigo-500 rounded px-1.5 py-0.5"
                            placeholder="Context notes..."
                        />
                        <input
                            type="text"
                            value={term.sense || ''}
                            disabled={readOnly}
                            aria-label={`Used as sense for ${term.term || 'this term'}`}
                            onChange={(e) => onTermChange(term._uid, 'sense', e.target.value)}
                            className="w-full text-[11px] italic text-gray-500 dark:text-gray-400 bg-transparent border-0 focus:ring-1 focus:ring-indigo-500 rounded px-1.5 py-0.5"
                            placeholder="Used as… (only for words with an everyday meaning)"
                            title={'The sense in which this rendering applies, e.g. "the menu command" for Load. Elsewhere the word is translated by its meaning ("a heavy load").'}
                        />
                        <div className="flex items-center gap-3 pl-1.5 text-[11px] text-muted">
                            <label className="flex items-center gap-1 cursor-pointer select-none">
                                <input
                                    type="checkbox"
                                    checked={term.case_sensitive ?? false}
                                    disabled={readOnly}
                                    onChange={(e) => onTermChange(term._uid, 'case_sensitive', e.target.checked)}
                                    className="rounded text-indigo-600 w-3 h-3"
                                />
                                <span>Case Sensitive</span>
                            </label>
                            <label className="flex items-center gap-1 cursor-pointer select-none">
                                <input
                                    type="checkbox"
                                    checked={term.keep_original ?? false}
                                    disabled={readOnly}
                                    onChange={(e) => onTermChange(term._uid, 'keep_original', e.target.checked)}
                                    className="rounded text-indigo-600 w-3 h-3"
                                />
                                <span>Keep Original</span>
                            </label>
                        </div>
                    </div>
                </td>

                {/* Actions */}
                <td className="p-3 text-center">
                    <div className="flex items-center justify-center gap-1">
                        {/* Promote to Universe */}
                        {!term.inherited && parentProject && !readOnly && (
                            <IconButton
                                icon={ArrowUpCircle}
                                label={`Promote ${term.term || 'term'} to ${parentProject} universe`}
                                density="compact"
                                size={16}
                                disabled={isPromoting}
                                onClick={() => onInlinePromote(term)}
                                className={`text-purple-600 hover:bg-purple-50 hover:text-purple-700 dark:hover:bg-purple-950/50 ${isPromoting ? 'animate-spin' : ''}`}
                            />
                        )}

                        {/* Revert override */}
                        {term.is_override && !readOnly && (
                            <IconButton
                                icon={RotateCcw}
                                label={`Revert ${term.term || 'term'} to parent universe definition`}
                                title="Revert override to parent universe definition"
                                density="compact"
                                size={16}
                                onClick={() => onRevertToUniverse(term._uid)}
                                className="text-blue-600 hover:bg-blue-50 hover:text-blue-700 dark:hover:bg-blue-950/50"
                            />
                        )}

                        {/* Delete / Suppress */}
                        {!readOnly && (
                            <IconButton
                                icon={term.inherited ? EyeOff : Trash2}
                                label={term.inherited ? `Suppress ${term.term} from this show` : `Delete ${term.term}`}
                                density="compact"
                                size={16}
                                onClick={() => onRemoveTerm(term._uid)}
                                className="text-icon-muted hover:text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/50"
                            />
                        )}
                    </div>
                </td>
            </tr>

            {/* Upstream Diff Accordion Row */}
            {isModifiedDiffOpen && parentDef && (
                <tr data-row-uid={term._uid} data-diff-row="true" className="bg-amber-50/60 dark:bg-amber-950/30 border-b border-amber-200 dark:border-amber-900/60">
                    <td colSpan={readOnly ? 6 : 7} className="p-4">
                        <div className="flex flex-col md:flex-row items-start md:items-center justify-between gap-4">
                            <div className="space-y-1">
                                <div className="text-xs font-bold text-amber-900 dark:text-amber-200 flex items-center gap-1.5">
                                    <AlertCircle className="w-4 h-4 text-amber-600" />
                                    Upstream Parent Definition:
                                </div>
                                <div className="text-xs text-amber-800 dark:text-amber-300 font-mono bg-white/70 dark:bg-gray-850 p-2 rounded-lg border border-amber-200 dark:border-amber-900">
                                    <strong>{parentDef.term}</strong> &rarr; <span className="text-indigo-600 dark:text-indigo-400 font-bold">{parentDef.translation}</span> | Type: {parentDef.type} | Gender: {parentDef.gender} | Notes: {parentDef.description || 'none'}
                                </div>
                            </div>

                            <div className="flex items-center gap-2">
                                <button
                                    type="button"
                                    onClick={() => onAdoptUpstream(term._uid)}
                                    className="px-3 py-1.5 bg-amber-600 hover:bg-amber-700 text-white rounded-lg text-xs font-bold flex items-center gap-1 shadow-sm transition-all"
                                >
                                    <Check className="w-3.5 h-3.5" /> Adopt Upstream
                                </button>
                                <button
                                    type="button"
                                    onClick={() => onRevertToUniverse(term._uid)}
                                    className="px-3 py-1.5 bg-blue-600 hover:bg-blue-700 text-white rounded-lg text-xs font-bold flex items-center gap-1 shadow-sm transition-all"
                                >
                                    <RotateCcw className="w-3.5 h-3.5" /> Revert to Parent
                                </button>
                                <button
                                    type="button"
                                    onClick={() => onSilenceUpstreamDiff(term._uid)}
                                    className="px-3 py-1.5 bg-white dark:bg-gray-800 hover:bg-gray-100 text-gray-700 dark:text-gray-300 border border-gray-200 dark:border-gray-700 rounded-lg text-xs font-semibold transition-colors"
                                >
                                    Keep Local
                                </button>
                            </div>
                        </div>
                    </td>
                </tr>
            )}
        </>
    );
});

export { GlossaryRow };
export default GlossaryRow;
