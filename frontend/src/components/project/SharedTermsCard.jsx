import { useState } from 'react';
import { Link } from 'react-router-dom';
import { AlertTriangle, Share2 } from 'lucide-react';
import { api } from '../../api';
import { errorText } from '../../hooks/useTranslate';
import { Button, Card, StatusChip } from '../ui';

const showLink = (name) => (
    <Link key={name} to={`/project/${encodeURIComponent(name)}?tab=glossary`} className="underline decoration-dotted hover:text-indigo-600 dark:hover:text-indigo-400">
        {name}
    </Link>
);

const joinLinks = (names) => names.flatMap((n, i) => (i ? [', ', showLink(n)] : [showLink(n)]));

// On a universe's Glossary tab: the terms two or more of its titles define on their own (sharing them gives every
// title one rendering, and the titles' identical copies go), and the titles that render a universe term differently.
export default function SharedTermsCard({ universe, overview, onShared, toast }) {
    const [choice, setChoice] = useState({});   // term -> the translation picked where the titles disagree
    const [busy, setBusy] = useState(null);
    const candidates = overview?.candidates || [];
    const conflicts = overview?.conflicts || [];
    if (!candidates.length && !conflicts.length) return null;
    const agreed = candidates.filter(c => c.agreed);

    const share = async (items, key) => {
        setBusy(key);
        try {
            const terms = items.map(c => ({
                term: c.term, type: c.type,
                translation: choice[c.term] ?? c.translations[0]?.translation ?? '',
            }));
            const res = await api.shareUniverseTerms(universe, terms);
            const n = res.data?.shared || 0;
            toast.success(`${n} term${n === 1 ? '' : 's'} now come${n === 1 ? 's' : ''} from ${universe} for every title in it.`);
            onShared();
        } catch (err) {
            toast.error(errorText(err, 'Could not share the terms.'));
        } finally {
            setBusy(null);
        }
    };

    return (
        <Card
            title="Terms your titles share"
            subtitle="Names and terms that two or more titles of this universe define on their own. Shared here, every title renders them the same way."
            actions={agreed.length > 1 && (
                <Button size="sm" icon={Share2} loading={busy === '*'} disabled={!!busy} onClick={() => share(agreed, '*')}>
                    Share the {agreed.length} that agree
                </Button>
            )}
        >
            <div className="space-y-4">
                {candidates.length > 0 && (
                    <ul className="divide-y divide-gray-100 dark:divide-gray-800">
                        {candidates.map(c => (
                            <li key={c.term} className="flex flex-wrap items-start gap-x-3 gap-y-2 py-2.5">
                                <div className="min-w-0 flex-1">
                                    <div className="flex flex-wrap items-center gap-2">
                                        <span className="text-sm font-semibold text-gray-900 dark:text-white">{c.term}</span>
                                        <StatusChip tone={c.agreed ? 'success' : 'warning'}>{c.agreed ? `${c.shows} titles agree` : `${c.translations.length} renderings`}</StatusChip>
                                    </div>
                                    {c.agreed ? (
                                        <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                                            <span className="font-medium text-gray-800 dark:text-gray-200">{c.translations[0].translation || '(kept as is)'}</span> in {joinLinks(c.translations[0].projects)}
                                        </p>
                                    ) : (
                                        <fieldset className="mt-1 space-y-1">
                                            <legend className="sr-only">Which rendering of {c.term} to share</legend>
                                            {c.translations.map((t, i) => (
                                                <label key={t.translation || i} className="flex items-start gap-2 text-xs text-gray-600 dark:text-gray-300">
                                                    <input type="radio" name={`share-${c.term}`} className="mt-0.5 text-indigo-600 focus:ring-indigo-500"
                                                        checked={(choice[c.term] ?? c.translations[0].translation) === t.translation}
                                                        onChange={() => setChoice(prev => ({ ...prev, [c.term]: t.translation }))} />
                                                    <span>
                                                        <span className="font-medium text-gray-800 dark:text-gray-200">{t.translation || '(kept as is)'}</span> in {joinLinks(t.projects)}
                                                    </span>
                                                </label>
                                            ))}
                                        </fieldset>
                                    )}
                                </div>
                                <Button size="sm" icon={Share2} loading={busy === c.term} disabled={!!busy} onClick={() => share([c], c.term)}>Share</Button>
                            </li>
                        ))}
                    </ul>
                )}
                {conflicts.length > 0 && (
                    <div className="rounded-lg border border-amber-200 bg-amber-50/60 p-3 dark:border-amber-900/50 dark:bg-amber-950/20">
                        <p className="flex items-center gap-2 text-sm font-medium text-amber-900 dark:text-amber-200">
                            <AlertTriangle size={15} aria-hidden="true" /> Titles that render a universe term their own way
                        </p>
                        <p className="mt-0.5 text-xs text-amber-800/80 dark:text-amber-300/80">Their own rendering wins in their episodes. Keep it if it is on purpose; otherwise revert it in that title’s glossary.</p>
                        <ul className="mt-2 space-y-1 text-xs text-gray-700 dark:text-gray-200">
                            {conflicts.map(c => (
                                <li key={c.term}>
                                    <span className="font-semibold">{c.term}</span>: universe <span className="font-medium">{c.universe || '(kept as is)'}</span>
                                    {c.projects.map(p => <span key={p.name}> · {showLink(p.name)} <span className="font-medium">{p.translation}</span></span>)}
                                </li>
                            ))}
                        </ul>
                    </div>
                )}
            </div>
        </Card>
    );
}
