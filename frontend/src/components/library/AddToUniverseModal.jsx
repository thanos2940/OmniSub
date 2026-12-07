import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Layers } from 'lucide-react';
import { api } from '../../api';
import { useToast } from '../../context/ToastContext';
import { errorText } from '../../hooks/useTranslate';
import { Button, ChoiceGroup, Field, INPUT, Modal } from '../ui';

// Adds the titles picked in the library to a universe: one that exists, or a new one made from them. Linked titles
// use the universe's glossary, context guide and characters from their next translation.
export default function AddToUniverseModal({ titles, universes = [], onClose, onDone }) {
    const toast = useToast();
    const navigate = useNavigate();
    const open = !!titles?.length;
    const [mode, setMode] = useState('new');
    const [existing, setExisting] = useState('');
    const [name, setName] = useState('');
    const [saving, setSaving] = useState(false);

    useEffect(() => {
        if (!open) return;
        setMode(universes.length ? 'existing' : 'new');
        setExisting(universes[0]?.name || '');
        setName('');
    }, [open, universes]);

    const save = async () => {
        setSaving(true);
        try {
            let target = existing;
            if (mode === 'new') {
                const res = await api.createUniverse(name.trim(), titles);
                target = res.data?.name || name.trim();
                toast.success(`Created the universe ${target} with ${titles.length} title${titles.length === 1 ? '' : 's'}.`);
            } else {
                const res = await api.changeUniverseMembers(existing, { add: titles });
                const n = res.data?.linked?.length || 0;
                toast.success(`${n} title${n === 1 ? '' : 's'} added to ${existing}.`);
            }
            onDone();
            navigate(`/project/${encodeURIComponent(target)}?tab=glossary`);
        } catch (err) {
            toast.error(errorText(err, 'Could not add them to the universe.'));
        } finally {
            setSaving(false);
        }
    };

    const valid = mode === 'new' ? name.trim().length > 0 : !!existing;
    return (
        <Modal
            open={open}
            onClose={onClose}
            icon={Layers}
            title={`Add ${titles?.length || 0} title${titles?.length === 1 ? '' : 's'} to a universe`}
            subtitle="Titles in one universe share a glossary, a context guide and characters, so names and terms come out the same in all of them. Each keeps its own terms, which win over the universe’s."
            footer={(
                <>
                    <Button variant="ghost" onClick={onClose} disabled={saving}>Cancel</Button>
                    <Button variant="primary" loading={saving} disabled={!valid} onClick={save}>
                        {mode === 'new' ? 'Create universe' : 'Add to universe'}
                    </Button>
                </>
            )}
        >
            <div className="space-y-4">
                {universes.length > 0 && (
                    <ChoiceGroup
                        value={mode}
                        onChange={setMode}
                        options={[
                            { id: 'existing', label: 'An existing universe' },
                            { id: 'new', label: 'A new universe' },
                        ]}
                    />
                )}
                {mode === 'existing' ? (
                    <Field label="Universe" htmlFor="atu-existing">
                        <select id="atu-existing" className={INPUT} value={existing} onChange={(e) => setExisting(e.target.value)}>
                            {universes.map(u => <option key={u.name} value={u.name}>{u.show_name || u.name}</option>)}
                        </select>
                    </Field>
                ) : (
                    <Field label="Name" htmlFor="atu-name" hint="For example the franchise: “Gundam”, “Star Trek”.">
                        <input id="atu-name" className={INPUT} value={name} onChange={(e) => setName(e.target.value)} data-autofocus
                            onKeyDown={(e) => { if (e.key === 'Enter' && valid && !saving) save(); }} />
                    </Field>
                )}
                <p className="text-xs text-gray-500 dark:text-gray-400">
                    Next: the universe’s Glossary tab lists the terms two or more of these titles already define, so you can share them in one click.
                </p>
            </div>
        </Modal>
    );
}
