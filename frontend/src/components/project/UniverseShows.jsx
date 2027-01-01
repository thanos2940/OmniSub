import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { Film, Layers, Link2, Search, Tv, Unlink } from 'lucide-react';
import { api } from '../../api';
import { useDialogs } from '../../context/DialogContext';
import { errorText } from '../../hooks/useTranslate';
import { fetchLibraryProjects, invalidateLibraryCache } from '../../utils/libraryCache';
import { Button, Card, EmptyState, IconButton, INPUT, Modal, StatusChip } from '../ui';

const SHARED = { glossary: 'glossary', context: 'context guide', characters: 'characters' };

// What a show takes from the universe, when it does not take all three.
function inheritsNote(inherits) {
    const off = Object.keys(SHARED).filter(k => inherits && inherits[k] === false);
    if (!off.length) return null;
    return `Not using its ${off.map(k => SHARED[k]).join(', ')}`;
}

// Picks titles to link to the universe: every title in the library but the universe and its shows; a title already in
// another universe says so (linking moves it).
function LinkShowsModal({ open, universe, members, onClose, onLinked, toast }) {
    const [library, setLibrary] = useState(null);
    const [search, setSearch] = useState('');
    const [picked, setPicked] = useState(() => new Set());
    const [saving, setSaving] = useState(false);

    useEffect(() => {
        if (!open) return;
        setPicked(new Set());
        setSearch('');
        fetchLibraryProjects().then(setLibrary).catch(() => setLibrary([]));
    }, [open]);

    const titles = useMemo(() => {
        if (!library) return [];
        const inside = new Set(members.map(m => m.name));
        return library
            .filter(t => t.name !== universe && !inside.has(t.name))
            .sort((a, b) => (a.show_name || a.name).localeCompare(b.show_name || b.name));
    }, [library, members, universe]);
    const q = search.trim().toLowerCase();
    const shown = q ? titles.filter(t => (t.show_name || t.name).toLowerCase().includes(q)) : titles;

    const toggle = (name) => setPicked(prev => {
        const next = new Set(prev);
        if (next.has(name)) next.delete(name); else next.add(name);
        return next;
    });

    const link = async () => {
        setSaving(true);
        try {
            const res = await api.changeUniverseMembers(universe, { add: [...picked] });
            invalidateLibraryCache();   // the library says which universe a title is in
            const n = res.data?.linked?.length || 0;
            toast.success(`${n} title${n === 1 ? '' : 's'} now share${n === 1 ? 's' : ''} this universe.`);
            onLinked();
            onClose();
        } catch (err) {
            toast.error(errorText(err, 'Could not link them.'));
        } finally {
            setSaving(false);
        }
    };

    return (
        <Modal
            open={open}
            onClose={onClose}
            title={`Link titles to ${universe}`}
            subtitle="They use its glossary, context guide and characters from their next translation. Their own terms stay theirs and win over the universe’s."
            footer={(
                <>
                    <Button variant="ghost" onClick={onClose} disabled={saving}>Cancel</Button>
                    <Button variant="primary" icon={Link2} loading={saving} disabled={!picked.size} onClick={link}>
                        {picked.size ? `Link ${picked.size}` : 'Link'}
                    </Button>
                </>
            )}
        >
            <div className="space-y-3">
                <div className="relative">
                    <Search size={15} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-icon-muted" aria-hidden="true" />
                    <input type="search" value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search titles"
                        aria-label="Search titles" className={`${INPUT} pl-9`} data-autofocus />
                </div>
                {!library ? <p className="text-sm text-gray-500 dark:text-gray-400">Loading the library…</p> : shown.length === 0 ? (
                    <p className="text-sm text-gray-500 dark:text-gray-400">{titles.length ? 'Nothing matches.' : 'Every title is already in this universe.'}</p>
                ) : (
                    <ul className="max-h-80 divide-y divide-gray-100 overflow-y-auto rounded-lg border border-gray-200 dark:divide-gray-800 dark:border-gray-700">
                        {shown.map(t => {
                            const Icon = t.type === 'parent' ? Layers : (t.arr_media_type === 'movie' || t.type === 'movie') ? Film : Tv;
                            return (
                                <li key={t.name}>
                                    <label className="flex cursor-pointer items-center gap-3 px-3 py-2 text-sm hover:bg-gray-50 dark:hover:bg-gray-800">
                                        <input type="checkbox" checked={picked.has(t.name)} onChange={() => toggle(t.name)}
                                            className="h-4 w-4 rounded border-gray-300 text-indigo-600 focus:ring-indigo-500 dark:border-gray-600" />
                                        <Icon size={15} className="shrink-0 text-icon-muted" aria-hidden="true" />
                                        <span className="min-w-0 flex-1 truncate text-gray-900 dark:text-white">{t.show_name || t.name}</span>
                                        {t.parent_project && <span className="shrink-0 text-xs text-amber-600 dark:text-amber-400">moves from {t.parent_project}</span>}
                                    </label>
                                </li>
                            );
                        })}
                    </ul>
                )}
            </div>
        </Modal>
    );
}

// The shows of a universe: who shares it, what each keeps on its own, and Link / Take out.
export default function UniverseShows({ universe, members = [], onChanged, toast, compact = false }) {
    const { confirm } = useDialogs();
    const [linking, setLinking] = useState(false);

    const takeOut = async (member) => {
        const ok = await confirm({
            title: `Take ${member.show_name || member.name} out of ${universe}?`,
            message: 'It keeps its own terms, context guide and characters and stops using the universe’s. Nothing is deleted.',
            confirmLabel: 'Take out',
        });
        if (!ok) return;
        try {
            await api.changeUniverseMembers(universe, { remove: [member.name] });
            invalidateLibraryCache();
            toast.success(`${member.show_name || member.name} no longer shares ${universe}.`);
            onChanged();
        } catch (err) {
            toast.error(errorText(err, 'Could not take it out.'));
        }
    };

    return (
        <Card
            title={compact ? `Shares its glossary with ${members.length} title${members.length === 1 ? '' : 's'}` : `Titles in this universe (${members.length})`}
            subtitle="They all use this glossary, context guide and characters. A title’s own term wins over the universe’s."
            actions={<Button size="sm" icon={Link2} onClick={() => setLinking(true)}>Link titles</Button>}
        >
            {members.length === 0 ? (
                <EmptyState icon={Layers} title="No titles linked yet"
                    description="Link the series and movies of this franchise: they will translate names and terms the same way."
                    action={<Button variant="primary" icon={Link2} onClick={() => setLinking(true)}>Link titles</Button>} />
            ) : (
                <ul className="divide-y divide-gray-100 dark:divide-gray-800">
                    {members.map(m => {
                        const note = inheritsNote(m.inherits);
                        const Icon = m.arr_media_type === 'movie' || m.type === 'movie' ? Film : Tv;
                        return (
                            <li key={m.name} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-2.5">
                                <Icon size={16} className="shrink-0 text-icon-muted" aria-hidden="true" />
                                <div className="min-w-0 flex-1">
                                    <Link to={`/project/${encodeURIComponent(m.name)}`} className="block truncate text-sm font-medium text-gray-900 hover:text-indigo-600 dark:text-white dark:hover:text-indigo-400">
                                        {m.show_name || m.name}
                                    </Link>
                                    <div className="flex flex-wrap gap-x-3 text-xs text-gray-500 dark:text-gray-400">
                                        <span>{m.episodes} episode{m.episodes === 1 ? '' : 's'}</span>
                                        <span>{m.own_terms} own term{m.own_terms === 1 ? '' : 's'}</span>
                                        {m.target_language && <span>to {m.target_language}</span>}
                                    </div>
                                </div>
                                {note && <StatusChip tone="warning">{note}</StatusChip>}
                                <IconButton icon={Unlink} label={`Take ${m.show_name || m.name} out of the universe`} onClick={() => takeOut(m)} />
                            </li>
                        );
                    })}
                </ul>
            )}
            <LinkShowsModal open={linking} universe={universe} members={members} onClose={() => setLinking(false)}
                onLinked={onChanged} toast={toast} />
        </Card>
    );
}
