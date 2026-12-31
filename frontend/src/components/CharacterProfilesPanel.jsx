import { memo, useState, useEffect, useRef, useCallback, useMemo } from 'react';
import { FileText, Sparkles, Plus, Edit2, Trash2, Check, RefreshCw } from 'lucide-react';
import { Button, Card, Field, INPUT, Modal } from './ui';
import { errorText } from '../hooks/useTranslate';
import { api } from '../api';
import { useToast } from '../context/ToastContext';
import { useDialogs } from '../context/DialogContext';
import { useJobActions, useJobStore } from '../context/JobContext';

const NEW_CHARACTER = { name: '', gender: 'unknown', formality: 'informal', speech_patterns: '', notes: '' };

const shallowEqual = (a, b) => {
    const keys = Object.keys(a);
    return keys.length === Object.keys(b).length && keys.every(k => Object.is(a[k], b[k]));
};

// A reload answers with new objects for the same profiles: compare what the card shows.
const cardPropsEqual = (a, b) => (
    a.name === b.name
    && a.onEdit === b.onEdit
    && a.onDelete === b.onDelete
    && (a.char === b.char || shallowEqual(a.char, b.char))
);

const CharacterProfileCard = memo(({ name, char, onEdit, onDelete }) => (
    <div className={`rounded-xl p-4 transition-all border ${
        char.inherited
            ? 'border-dashed border-amber-350 dark:border-amber-900/80 bg-amber-50/5 hover:border-amber-400 hover:shadow-md'
            : 'bg-gray-50 dark:bg-gray-900/50 border-gray-200 dark:border-gray-700 hover:border-emerald-300'
    }`}>
        <div className="flex justify-between items-start mb-2">
            <div className="flex items-center gap-2">
                <h3 className="font-bold text-gray-900 dark:text-white text-lg">{name}</h3>
                {char.inherited && (
                     <span 
                        className="text-[9px] font-bold px-1.5 py-0.5 rounded bg-amber-100 dark:bg-amber-950/70 text-amber-800 dark:text-amber-300 border border-amber-200 dark:border-amber-900" 
                        title={`Inherited from parent universe project: ${char.inherited_from}`}
                    >
                        {char.inherited_from || 'Universe'}
                    </span>
                )}
            </div>
            <div className="flex items-center gap-1">
                <button type="button" onClick={() => onEdit(name, char)} className="p-1.5 text-icon-muted hover:text-indigo-600 hover:bg-indigo-50 dark:hover:bg-indigo-900/20 rounded transition-colors" title="Edit" aria-label={`Edit ${name}`}>
                    <Edit2 size={14} />
                </button>
                {!char.inherited && (
                    <button type="button" onClick={() => onDelete(name)} className="p-1.5 text-icon-muted hover:text-red-500 hover:bg-red-50 dark:hover:bg-red-900/20 rounded transition-colors" title="Delete" aria-label={`Delete ${name}`}>
                        <Trash2 size={14} />
                    </button>
                )}
            </div>
        </div>
        <div className="flex gap-2 mb-3">
            <span className="px-2 py-0.5 bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded text-xs text-gray-600 dark:text-gray-300 capitalize">
                Gender: {char.gender}
            </span>
            <span className="px-2 py-0.5 bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded text-xs text-gray-600 dark:text-gray-300 capitalize">
                Formality: {char.formality}
            </span>
        </div>
        {char.speech_patterns && (
            <p className="text-sm text-gray-600 dark:text-gray-400 line-clamp-2 mb-2">
                <span className="font-semibold text-gray-700 dark:text-gray-300">Speech: </span>
                {char.speech_patterns}
            </p>
        )}
        {char.notes && (
            <p className="text-xs text-muted italic line-clamp-1">{char.notes}</p>
        )}
    </div>
), cardPropsEqual);

CharacterProfileCard.displayName = 'CharacterProfileCard';

// The form of one profile. It keeps what is typed to itself, so a keystroke does not render the list behind it.
// `editing`: { key: the profile's name, null for a new one; profile }, a new object each time it opens; null when closed.
const CharacterEditModal = ({ editing, onClose, onSave }) => {
    const [formData, setFormData] = useState(NEW_CHARACTER);
    const [source, setSource] = useState(null);
    if (editing !== source) {   // opened (again): start from the saved profile
        setSource(editing);
        if (editing) setFormData(editing.profile);
    }
    const isNew = !!editing && editing.key === null;

    return (
        <Modal
            open={!!editing}
            onClose={onClose}
            title={isNew ? 'New character' : `Edit ${formData.name || 'character'}`}
            subtitle="Gender and way of speaking keep their lines consistent from episode to episode."
            width="lg"
            footer={(
                <>
                    <Button variant="ghost" onClick={onClose}>Cancel</Button>
                    <Button variant="primary" icon={Check} onClick={() => onSave(formData)}>Save</Button>
                </>
            )}
        >
            <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); onSave(formData); }}>
                <Field label="Name" htmlFor="char-name">
                    <input id="char-name" type="text" className={INPUT} value={formData.name} data-autofocus={isNew ? '' : undefined}
                        onChange={(e) => setFormData({ ...formData, name: e.target.value })} disabled={!isNew} />
                </Field>
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <Field label="Gender" htmlFor="char-gender">
                        <select id="char-gender" className={INPUT} value={formData.gender} onChange={(e) => setFormData({ ...formData, gender: e.target.value })}>
                            <option value="unknown">Unknown</option>
                            <option value="masculine">Masculine</option>
                            <option value="feminine">Feminine</option>
                            <option value="neuter">Neuter</option>
                        </select>
                    </Field>
                    <Field label="How they speak to others" htmlFor="char-formality">
                        <select id="char-formality" className={INPUT} value={formData.formality} onChange={(e) => setFormData({ ...formData, formality: e.target.value })}>
                            <option value="informal">Informally</option>
                            <option value="formal">Formally</option>
                            <option value="mixed">Depends on whom</option>
                        </select>
                    </Field>
                </div>
                <Field label="Way of speaking" htmlFor="char-speech" hint="Tone, humour, favourite words or phrases.">
                    <textarea id="char-speech" className={`${INPUT} min-h-[80px] resize-y`} value={formData.speech_patterns}
                        onChange={(e) => setFormData({ ...formData, speech_patterns: e.target.value })} placeholder="Dry, short sentences; calls everyone by their surname" />
                </Field>
                <Field label="Notes" htmlFor="char-notes">
                    <input id="char-notes" type="text" className={INPUT} value={formData.notes}
                        onChange={(e) => setFormData({ ...formData, notes: e.target.value })} placeholder="Mira's older brother" />
                </Field>
            </form>
        </Modal>
    );
};

const CharacterProfilesPanel = ({ projectName, projectSettings }) => {
    const [characters, setCharacters] = useState({});
    const [loading, setLoading] = useState(true);
    const [generatingJobId, setGeneratingJobId] = useState(null);
    const [editing, setEditing] = useState(null);
    const [saveChoiceDialog, setSaveChoiceDialog] = useState(null);   // { draft } while it asks where to save
    
    const toast = useToast();
    const { confirm } = useDialogs();
    const { addJob } = useJobActions();
    const jobStore = useJobStore();
    const isMounted = useRef(true);

    useEffect(() => {
        isMounted.current = true;
        return () => {
            isMounted.current = false;
        };
    }, []);

    const loadCharacters = useCallback(async () => {
        if (!isMounted.current) return;
        setLoading(true);
        try {
            const res = await api.getCharacters(projectName);
            if (isMounted.current) {
                setCharacters(res.data || {});
            }
        } catch (err) {
            console.error("Failed to load characters", err);
        } finally {
            if (isMounted.current) {
                setLoading(false);
            }
        }
    }, [projectName]);

    useEffect(() => {
        loadCharacters();
    }, [loadCharacters]);

    // Track active character generation job through JobContext only while a job ID is active
    useEffect(() => {
        if (!generatingJobId || !jobStore) return undefined;
        const checkJob = () => {
            const job = jobStore.getSnapshot()?.activeJobs?.[generatingJobId];
            if (!job) return;

            if (job.status === 'completed') {
                if (isMounted.current) {
                    toast.success("Character profiles generated successfully!");
                    loadCharacters();
                    setGeneratingJobId(null);
                }
            } else if (job.status === 'failed' || job.status === 'cancelled') {
                if (isMounted.current) {
                    toast.error(`Profile generation failed: ${job.message || 'Error occurred'}`);
                    setGeneratingJobId(null);
                }
            }
        };
        checkJob();
        return jobStore.subscribe(checkJob);
    }, [jobStore, generatingJobId, loadCharacters, toast]);

    const handleGenerate = async () => {
        if (generatingJobId) return;
        try {
            const model = projectSettings?.context_model || null;
            const res = await api.generateCharacters(projectName, model);
            const jobId = res.data?.job_id;
            if (!jobId) {
                toast.error("Failed to start generation.");
                return;
            }
            toast.success("Character profiles generation started...");
            addJob(jobId, 'character_profiles', `Generating profiles for ${projectName}`, {
                projectId: projectName,
                link: `/project/${encodeURIComponent(projectName)}`
            });
            setGeneratingJobId(jobId);
        } catch (err) {
            console.error("Failed to generate characters", err);
            toast.error(errorText(err, "Could not find the characters."));
        }
    };

    const handleSave = async (draft) => {
        if (!draft.name.trim()) return toast.error("Character name is required.");

        if (editing?.key && characters[editing.key]?.inherited) {
            setSaveChoiceDialog({ draft });
            return;
        }

        await doSave(draft, false);
    };

    const doSave = async (draft, globalSave) => {
        try {
            await api.updateCharacter(projectName, draft.name, draft, globalSave);
            toast.success(`Saved ${draft.name}${globalSave ? ' for the whole group of shows' : ''}.`);
            setEditing(null);
            setSaveChoiceDialog(null);
            loadCharacters();
        } catch (err) {
            console.error("Failed to save character", err);
            toast.error("Failed to save character.");
        }
    };

    const handleDelete = useCallback(async (name) => {
        if (!(await confirm({
            title: `Delete the profile of ${name}?`,
            message: 'Translations no longer get their gender and way of speaking from it.',
            confirmLabel: 'Delete profile', danger: true,
        }))) return;
        try {
            await api.deleteCharacter(projectName, name);
            toast.success("Character deleted.");
            loadCharacters();
        } catch (err) {
            console.error("Failed to delete character", err);
            toast.error("Failed to delete character.");
        }
    }, [confirm, loadCharacters, projectName, toast]);

    const openEditModal = useCallback((name, char) => setEditing({ key: name, profile: { ...char, name } }), []);
    const openNewModal = () => setEditing({ key: null, profile: NEW_CHARACTER });
    const closeEditModal = useCallback(() => setEditing(null), []);

    const charsList = useMemo(() => Object.keys(characters), [characters]);
    const isGenerating = !!generatingJobId;

    return (
        <Card title="Character profiles" subtitle={loading ? 'Loading…' : `${charsList.length} ${charsList.length === 1 ? 'profile' : 'profiles'}. Gender and speech style keep the translation consistent.`}
            actions={(
                <>
                    <Button size="sm" icon={Sparkles} loading={isGenerating} onClick={handleGenerate}>{isGenerating ? 'Working…' : 'Find characters'}</Button>
                    <Button size="sm" variant="primary" icon={Plus} onClick={openNewModal}>Add character</Button>
                    <Button size="sm" variant="ghost" icon={RefreshCw} onClick={loadCharacters} aria-label="Refresh profiles" title="Refresh profiles" />
                </>
            )}>
            <div>
                {charsList.length === 0 ? (
                    <div className="text-center py-8">
                        <FileText size={40} className="mx-auto text-gray-300 dark:text-gray-600 mb-3" />
                        <p className="text-muted">No character profiles found.</p>
                        <p className="text-sm text-muted mt-1">Use Find characters to pick them out of the first episode, or add them yourself.</p>
                    </div>
                ) : (
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                        {charsList.map(name => (
                            <CharacterProfileCard key={name} name={name} char={characters[name]} onEdit={openEditModal} onDelete={handleDelete} />
                        ))}
                    </div>
                )}
            </div>

            <CharacterEditModal editing={editing} onClose={closeEditModal} onSave={handleSave} />

            <Modal
                open={!!saveChoiceDialog}
                onClose={() => setSaveChoiceDialog(null)}
                title={`Save ${saveChoiceDialog?.draft.name || 'the profile'} where?`}
                width="sm"
                footer={<Button variant="ghost" onClick={() => setSaveChoiceDialog(null)}>Cancel</Button>}
            >
                <p className="text-sm text-gray-600 dark:text-gray-300">
                    This profile comes from the group of shows this one belongs to.
                </p>
                <div className="mt-4 flex flex-col gap-2">
                    <Button variant="primary" onClick={() => doSave(saveChoiceDialog.draft, true)} data-autofocus="">
                        For the whole group
                    </Button>
                    <Button onClick={() => doSave(saveChoiceDialog.draft, false)}>Only for this show</Button>
                </div>
            </Modal>
        </Card>
    );
};

export default memo(CharacterProfilesPanel);
