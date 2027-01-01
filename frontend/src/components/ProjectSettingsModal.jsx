import { useEffect, useMemo, useState } from 'react';
import { Save, Settings } from 'lucide-react';
import ModelCombobox from './ModelCombobox';
import QualityTools from './project/QualityTools';
import { Button, Checkbox, Field, INPUT, Modal } from './ui';
import { errorText, Slider } from './settings/parts';
import { fetchLibraryProjects, invalidateLibraryCache } from '../utils/libraryCache';

const DEFAULTS = {
    translation_model: '',
    context_model: '',
    glossary_model: '',
    fallback_translation_model: '',
    auto_export_enabled: false,
    auto_export_dir: '',
    apply_subtitle_edit_fixes: true,
    translate_all_source_formats: false,
    translate_lyrics: true,
    prefer_ass_format: 'auto',
    embedded_deprioritize_keywords: '',
    formality_preference: '',
    custom_translation_instructions: '',
    // Sampling left empty inherits Settings (and, empty there too, Google's defaults).
    temperature: null,
    top_k: null,
    top_p: null,
};

function Section({ title, description, children }) {
    return (
        <section className="space-y-3 border-t border-gray-100 pt-5 first:border-0 first:pt-0 dark:border-gray-750">
            <div>
                <h2 className="text-sm font-semibold text-gray-900 dark:text-white">{title}</h2>
                {description && <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">{description}</p>}
            </div>
            {children}
        </section>
    );
}

// One show's own settings: its languages, how its subtitles are handled, what happens after a translation, what it
// shares with a group of shows, and (Gemini API engine only) its models. Everything else follows Settings.
const ProjectSettingsModal = ({ isOpen, onClose, project, settings: initialSettings, onSave, tokenSummary, episodes = [], onReload, toast }) => {
    const [settings, setSettings] = useState(DEFAULTS);
    const [parentProject, setParentProject] = useState('');
    const [allProjects, setAllProjects] = useState([]);
    const [globalSettings, setGlobalSettings] = useState(null);
    const [extraLangs, setExtraLangs] = useState('');
    const [saving, setSaving] = useState(false);
    // Model pickers and sampling only matter when the Gemini API translates episodes (the agent runner ignores them):
    // as the first engine, or as the second in standby or both.
    const modelEngine = globalSettings?.translation_engine === 'model'
        || ['standby', 'both'].includes(globalSettings?.second_engine);

    useEffect(() => {
        if (!isOpen) return;
        // The library's lean index (names, types, links), not every project's full metadata. The title itself and
        // the titles that share it are left out: picking one would make a loop.
        fetchLibraryProjects().then(all => {
            setAllProjects(all
                .filter(p => p.name !== project?.name && p.parent_project !== project?.name && p.type !== 'episode')
                .sort((a, b) => a.name.localeCompare(b.name)));
        }).catch(() => setAllProjects([]));
        import('../api').then(({ api }) => {
            api.getSettings().then(res => {
                const g = res.data;
                setGlobalSettings(g);
                const src = initialSettings || (project && project.settings) || {};
                setSettings({
                    ...DEFAULTS,
                    temperature: src.temperature ?? null,
                    top_k: src.top_k ?? null,
                    top_p: src.top_p ?? null,
                    translation_model: src.translation_model ?? '',
                    context_model: src.context_model ?? '',
                    glossary_model: src.glossary_model ?? '',
                    fallback_translation_model: src.fallback_translation_model ?? '',
                    translate_lyrics: src.translate_lyrics ?? true,
                    ...src,
                });
            });
        });
    }, [isOpen, project, initialSettings]);

    useEffect(() => {
        const src = initialSettings || (project && project.settings);
        if (src) setSettings(prev => ({ ...prev, ...src }));
        setParentProject(project?.parent_project || '');
        const primary = project?.target_language;
        setExtraLangs((project?.target_languages || []).filter(l => l && l !== primary).join(', '));
    }, [project, initialSettings, isOpen]);

    const set = (key, value) => setSettings(prev => ({ ...prev, [key]: value }));
    // Universes first; any other title can still be the shared one (a main series its movies link to).
    const universeOptions = useMemo(() => {
        const universes = [];
        const titles = [];
        for (const p of allProjects) (p.type === 'parent' ? universes : titles).push(p);
        return { universes, titles };
    }, [allProjects]);
    // Kept as elements: a library has hundreds of titles, and typing in another field must not go through them.
    const universeOptionNodes = useMemo(() => (
        <>
            {universeOptions.universes.length > 0 && (
                <optgroup label="Universes">
                    {universeOptions.universes.map(p => <option key={p.name} value={p.name}>{p.name}</option>)}
                </optgroup>
            )}
            {universeOptions.titles.length > 0 && (
                <optgroup label="Another title (its glossary becomes the shared one)">
                    {universeOptions.titles.map(p => <option key={p.name} value={p.name}>{p.name}</option>)}
                </optgroup>
            )}
        </>
    ), [universeOptions]);

    // Both write the same project file, so one after the other; the dialog closes only when both are saved.
    const handleSave = async () => {
        setSaving(true);
        try {
            if (project?.name) {
                const extras = extraLangs.split(',').map(s => s.trim()).filter(Boolean);
                const uniqueLangs = [...new Set([project?.target_language, ...extras].filter(Boolean))];
                const { api } = await import('../api');
                await api.updateProject(project.name, { target_languages: uniqueLangs });
            }
            const ok = (await onSave(settings, parentProject || null)) !== false;   // onSave reports its own failure
            invalidateLibraryCache();   // it lists which title shares whose glossary
            if (ok) onClose();
        } catch (err) {
            console.error('Failed to save the show settings', err);
            toast?.error?.(errorText(err, 'Could not save the show settings.'));
        } finally {
            setSaving(false);
        }
    };

    const global = (key, fallback = 'none') => (globalSettings ? `From Settings: ${globalSettings[key] || fallback}` : 'Choose a model…');

    return (
        <Modal
            open={isOpen}
            onClose={onClose}
            icon={Settings}
            title="Show settings"
            subtitle={project?.show_name || project?.name}
            width="xl"
            dismissible={!saving}
            footer={(
                <>
                    <Button variant="ghost" onClick={onClose} disabled={saving}>Cancel</Button>
                    <Button variant="primary" icon={Save} onClick={handleSave} loading={saving}>Save</Button>
                </>
            )}
        >
            <div className="space-y-5">
                <Section title="Languages" description={`Translated into ${project?.target_language || 'the default language'}.`}>
                    <Field label="Also translate into" htmlFor="ps-extra-langs"
                        hint="Comma separated, e.g. Spanish, French. Each language gets its own subtitle file next to the video (.es.srt, .fr.srt).">
                        <input id="ps-extra-langs" className={INPUT} value={extraLangs} onChange={(e) => setExtraLangs(e.target.value)} placeholder="None" />
                    </Field>
                </Section>

                <Section title="Translation style" description="Only for this show. Leave empty to follow Settings › Translation.">
                    <Field label="Formality preference" htmlFor="ps-formality-preference"
                        hint="Overrides the global formality setting for this show.">
                        <select
                            id="ps-formality-preference"
                            className={INPUT}
                            value={settings.formality_preference || ''}
                            onChange={(e) => set('formality_preference', e.target.value)}
                        >
                            <option value="">
                                Follow Settings ({globalSettings?.formality_preference ? globalSettings.formality_preference : 'auto'})
                            </option>
                            <option value="auto">Auto</option>
                            <option value="informal">Informal</option>
                            <option value="formal">Formal</option>
                        </select>
                    </Field>
                    <Field label="Custom translation instructions" htmlFor="ps-custom-instructions"
                        hint="Extra prompt instructions for this show. Empty follows Settings.">
                        <textarea
                            id="ps-custom-instructions"
                            rows={3}
                            className={`${INPUT} min-h-[84px] resize-y`}
                            value={settings.custom_translation_instructions || ''}
                            onChange={(e) => set('custom_translation_instructions', e.target.value)}
                            placeholder={globalSettings?.custom_translation_instructions ? `From Settings: ${globalSettings.custom_translation_instructions}` : 'e.g. Use casual phrasing for teen characters.'}
                        />
                    </Field>
                </Section>

                <Section title="Subtitles">
                    <Field label="Prefer ASS subtitles" htmlFor="ps-prefer-ass" hint="ASS keeps the styling, positions and signs of the original. Auto means for anime.">
                        <select
                            id="ps-prefer-ass"
                            className={INPUT}
                            value={settings.prefer_ass_format ?? 'auto'}
                            onChange={(e) => {
                                set('prefer_ass_format', e.target.value);
                                if (e.target.value === 'always') set('translate_all_source_formats', true);
                            }}
                        >
                            <option value="auto">Auto: for anime</option>
                            <option value="always">Always</option>
                            <option value="never">Never: SRT files only</option>
                        </select>
                    </Field>
                    <Checkbox checked={settings.translate_all_source_formats} onChange={(v) => set('translate_all_source_formats', v)}
                        label="Translate both SRT and ASS" description="When a video has both, players can use either." />
                    <Checkbox checked={settings.translate_lyrics ?? true} onChange={(v) => set('translate_lyrics', v)}
                        label="Translate song lyrics" description="Openings, endings and inserted songs, kept the same from episode to episode. Karaoke effects stay untouched." />
                    <Field label="Track names to rank last" htmlFor="ps-keywords" hint="Comma separated words in a track's title (signs, songs). Empty follows Settings.">
                        <input id="ps-keywords" className={`${INPUT} font-mono`} value={settings.embedded_deprioritize_keywords || ''}
                            onChange={(e) => set('embedded_deprioritize_keywords', e.target.value)} placeholder="signs, songs, op, ed" />
                    </Field>
                </Section>

                <Section title="After a translation">
                    <Checkbox checked={settings.apply_subtitle_edit_fixes} onChange={(v) => set('apply_subtitle_edit_fixes', v)}
                        label="Apply SubtitleEdit fixes" description="Fix common errors and split long lines (SubtitleEdit must be set up in Settings › Subtitles)." />
                    <Checkbox checked={settings.auto_export_enabled} onChange={(v) => set('auto_export_enabled', v)}
                        label="Also save a copy in another folder" description="Besides the subtitle next to the video." />
                    {settings.auto_export_enabled && (
                        <Field label="Folder" htmlFor="ps-export-dir" hint="Files are named like the video: Name.el.srt.">
                            <input id="ps-export-dir" className={INPUT} value={settings.auto_export_dir || ''}
                                onChange={(e) => set('auto_export_dir', e.target.value)} placeholder="D:\Subtitles" />
                        </Field>
                    )}
                </Section>

                <Section title="Universe" description="The series and movies of one franchise share a universe: one glossary, context guide and characters, so names and terms come out the same in all of them.">
                    <Field label="Part of" htmlFor="ps-parent" hint="This title’s own terms always win over the universe’s.">
                        <select id="ps-parent" className={INPUT} value={parentProject} onChange={(e) => setParentProject(e.target.value)}>
                            <option value="">No universe: this title stands alone</option>
                            {universeOptionNodes}
                        </select>
                    </Field>
                    {parentProject && (
                        <div className="space-y-2 border-l-2 border-indigo-200 pl-3 dark:border-indigo-900">
                            <Checkbox checked={settings.inherit_glossary !== false} onChange={(v) => set('inherit_glossary', v)} label="Use its glossary" />
                            <Checkbox checked={settings.inherit_context !== false} onChange={(v) => set('inherit_context', v)} label="Use its context guide" />
                            <Checkbox checked={settings.inherit_characters !== false} onChange={(v) => set('inherit_characters', v)} label="Use its characters" />
                        </div>
                    )}
                </Section>

                {modelEngine && (
                    <Section title="Gemini API models" description="Only for this show. Empty fields follow Settings › Translation.">
                        <ModelCombobox label="Translation" value={settings.translation_model} onChange={(v) => set('translation_model', v)} placeholder={global('default_translation_model')} inheritLabel={global('default_translation_model')} />
                        <ModelCombobox label="When that one is out of quota" value={settings.fallback_translation_model} onChange={(v) => set('fallback_translation_model', v)} placeholder={global('fallback_translation_model')} inheritLabel={global('fallback_translation_model')} />
                        <ModelCombobox label="Context guide" value={settings.context_model} onChange={(v) => set('context_model', v)} placeholder={global('default_context_model')} inheritLabel={global('default_context_model')} />
                        <ModelCombobox label="Glossary" value={settings.glossary_model} onChange={(v) => set('glossary_model', v)} placeholder={global('default_glossary_model')} inheritLabel={global('default_glossary_model')} />
                        {[
                            { key: 'temperature', label: 'Temperature', min: 0, max: 2, step: 0.05, google: 1, format: v => Number(v).toFixed(2) },
                            { key: 'top_k', label: 'Top-K', min: 1, max: 100, step: 1, google: 64, format: v => v },
                            { key: 'top_p', label: 'Top-P', min: 0.1, max: 1, step: 0.01, google: 0.95, format: v => Number(v).toFixed(2) },
                        ].map(({ key, label, min, max, step, google, format }) => {
                            const inherited = globalSettings?.[key];
                            const has = inherited !== null && inherited !== undefined;
                            return (
                                <Slider key={key} label={label} min={min} max={max} step={step} format={format}
                                    value={settings[key]} onChange={(v) => set(key, v)}
                                    unsetLabel={has ? `Settings: ${format(inherited)}` : 'Google default'} unsetAt={has ? inherited : google} />
                            );
                        })}
                    </Section>
                )}

                <Section title="Clean-up for every episode" description="Runs now, on every translated episode of this show.">
                    <QualityTools projectName={project?.name} episodes={episodes} onReload={onReload} toast={toast} />
                </Section>

                {tokenSummary && (
                    <details className="group rounded-lg border border-gray-200 px-3 py-2 text-sm dark:border-gray-700">
                        <summary className="cursor-pointer select-none font-medium text-gray-700 marker:text-icon-muted dark:text-gray-300">
                            Prompt size: {tokenSummary.total_static_tokens.toLocaleString()} tokens with every request
                        </summary>
                        <dl className="mt-2 grid grid-cols-[1fr_auto] gap-x-4 gap-y-1 text-xs text-gray-600 dark:text-gray-400">
                            <dt>Glossary</dt><dd className="text-right tabular-nums">{tokenSummary.glossary_tokens.toLocaleString()}</dd>
                            <dt>Context guide</dt><dd className="text-right tabular-nums">{tokenSummary.context_tokens.toLocaleString()}</dd>
                            <dt>Instructions</dt><dd className="text-right tabular-nums">{tokenSummary.base_instruction_tokens.toLocaleString()}</dd>
                        </dl>
                        <p className="mt-2 text-xs text-gray-500 dark:text-gray-400">
                            Sent along with every part of every episode, plus about 6,500 tokens for 200 lines of dialogue. A shorter
                            glossary or guide leaves the model more room.
                        </p>
                    </details>
                )}
            </div>
        </Modal>
    );
};

export default ProjectSettingsModal;
