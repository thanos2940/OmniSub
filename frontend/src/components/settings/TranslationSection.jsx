import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { Bot, Send, Sparkles } from 'lucide-react';
import { api } from '../../api';
import { Button, Card, ChoiceGroup, Field, INPUT, StatusChip, Toggle } from '../ui';
import ModelCombobox from '../ModelCombobox';
import { cx, errorText, FieldGrid, Notice, NumberInput, Disclosure, Divider } from './parts';
import GeminiKeyField from './GeminiKeyField';
import ModelEngineSettings from './ModelEngineSettings';

const ENGINES = [
    { id: 'antigravity', label: 'Antigravity', command: 'agy', hint: 'Default. Models from `agy models`.' },
    { id: 'claude', label: 'Claude Code', command: 'claude', hint: 'Uses your Claude subscription.' },
    { id: 'gemini', label: 'Gemini CLI', command: 'gemini', hint: 'Uses the Gemini CLI sign-in.' },
];

// What `agy models` lists today; any other name can still be typed.
const AGY_MODELS = [
    'gemini-3.8-flash-low', 'gemini-3.8-flash-medium', 'gemini-3.8-flash-high',
    'gemini-4-argon-low', 'gemini-4-argon-medium', 'gemini-4-argon-high',
    'claude-sonnet-5-5-low', 'claude-sonnet-5-5-medium', 'claude-sonnet-5-5-high',
    'claude-opus-5-5-low', 'claude-opus-5-5-medium', 'claude-opus-5-5-high',
    'gpt-oss-120b-medium',
];
const CLAUDE_MODELS = ['claude-sonnet-5-5', 'claude-opus-5-5'];
const SUGGESTIONS = { antigravity: AGY_MODELS, claude: CLAUDE_MODELS, gemini: [] };

function EngineTile({ engine, selected, found, onSelect }) {
    return (
        <button
            type="button"
            role="radio"
            aria-checked={selected}
            onClick={onSelect}
            className={cx(
                'rounded-lg border p-3 text-left transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500',
                selected
                    ? 'border-indigo-500 bg-indigo-50/60 dark:border-indigo-400 dark:bg-indigo-950/30'
                    : 'border-gray-200 hover:bg-gray-50 dark:border-gray-700 dark:hover:bg-gray-800',
            )}
        >
            <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-sm font-semibold text-gray-900 dark:text-white">{engine.label}</span>
                {found === undefined
                    ? null
                    : <StatusChip tone={found ? 'success' : 'warning'}>{found ? 'Found' : 'Not found'}</StatusChip>}
            </div>
            <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
                <code className="font-mono">{engine.command}</code> · {engine.hint}
            </p>
        </button>
    );
}

// The agent CLI's settings. `linesOnly`: it is the second engine for the lines the Gemini API leaves out, so the
// lanes and the runner's own switches do not apply.
function RunnerCard({ settings, onChange, runner, role, linesOnly = false }) {
    const { form, info, set } = runner;
    const found = info?.engines;
    const suggestions = SUGGESTIONS[form.engine] || [];
    const running = !!info?.running;
    const missing = found && form.engine && !found[form.engine];
    return (
        <Card
            title="Agent CLI"
            subtitle={linesOnly
                ? 'Translates the lines the Gemini API refuses or leaves out, in one request per episode.'
                : 'The runner translates queued episodes through an agent CLI signed in on this server.'}
            actions={(
                <>
                    {role}
                    {info && !linesOnly && <StatusChip tone={running ? 'success' : 'neutral'}>{running ? 'Running' : 'Stopped'}</StatusChip>}
                    {info?.paused && !linesOnly && <StatusChip tone="warning">Paused</StatusChip>}
                </>
            )}
        >
            <div className="space-y-5">
                <div>
                    <div className="mb-1.5 text-sm font-medium text-gray-700 dark:text-gray-300" id="runner-cli-label">Agent CLI</div>
                    <div role="radiogroup" aria-labelledby="runner-cli-label" className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                        {ENGINES.map(e => (
                            <EngineTile
                                key={e.id}
                                engine={e}
                                selected={form.engine === e.id}
                                found={found ? !!found[e.id] : undefined}
                                onSelect={() => set('engine', e.id)}
                            />
                        ))}
                    </div>
                    {missing && (
                        <Notice tone="warning" className="mt-3">
                            <p>This CLI was not found on the server, so translation cannot start with it.</p>
                            {form.engine === 'antigravity' && (
                                <p>Install Antigravity, then run <code className="font-mono">agy</code> once in a terminal as the account Omnisub runs as and sign in.</p>
                            )}
                        </Notice>
                    )}
                    {running && !linesOnly && <p className="mt-2 text-xs text-gray-500 dark:text-gray-400">A running runner switches CLI and lane count the next time it starts.</p>}
                </div>

                <FieldGrid>
                    <Field label="Model" htmlFor="runner-model" hint={form.engine === 'antigravity' ? 'Pick one or type another. Applies at once.' : 'Leave empty for the CLI’s own default. Applies at once.'}>
                        <input
                            id="runner-model"
                            list="runner-model-options"
                            value={form.model}
                            onChange={(e) => set('model', e.target.value)}
                            placeholder="CLI default"
                            className={cx(INPUT, 'font-mono')}
                        />
                        <datalist id="runner-model-options">{suggestions.map(m => <option key={m} value={m} />)}</datalist>
                    </Field>
                    <Field label="Fallback models" htmlFor="runner-fallbacks" hint="Comma separated, tried in order while the main model’s quota is used up.">
                        <input
                            id="runner-fallbacks"
                            list="runner-model-options"
                            value={form.fallback_models}
                            onChange={(e) => set('fallback_models', e.target.value)}
                            placeholder="claude-sonnet-5-5-low"
                            className={cx(INPUT, 'font-mono')}
                        />
                    </Field>
                </FieldGrid>
                {!linesOnly && (<>
                <div className="grid grid-cols-2 gap-4 md:grid-cols-4">
                    <Field label="Lanes" htmlFor="runner-lanes" hint="Episodes at once (1 to 8).">
                        <NumberInput id="runner-lanes" min={1} max={8} value={form.lanes} onChange={(v) => set('lanes', v)} />
                    </Field>
                    <Field label="Per show" htmlFor="runner-per-show" hint="Episodes of one show at once.">
                        <NumberInput id="runner-per-show" min={1} max={8} value={form.per_show} onChange={(v) => set('per_show', v)} />
                    </Field>
                    <Field label="Lines per request" htmlFor="runner-chunk" hint="Longer episodes are split at scene changes.">
                        <NumberInput id="runner-chunk" min={40} max={600} step={10} value={form.chunk_lines} onChange={(v) => set('chunk_lines', v)} />
                    </Field>
                    <Field label="Fix rounds" htmlFor="runner-fix" hint="Follow-ups for missing or wrong lines.">
                        <NumberInput id="runner-fix" min={0} max={4} value={form.fix_rounds} onChange={(v) => set('fix_rounds', v)} />
                    </Field>
                </div>

                <Divider />
                <Toggle
                    label="Prepare a new show first"
                    description="Build the context guide and glossary before the first episode of a show that has none."
                    checked={form.bootstrap}
                    onChange={(v) => set('bootstrap', v)}
                />
                <Field label="Second pass (review)" htmlFor="runner-review"
                    hint="After an episode is translated, a reviewer checks every line against the English: meaning, the gender of who speaks and to whom, forms of address, glossary names, lines on the wrong cue. It costs one more request per part.">
                    <select id="runner-review" className={INPUT} value={form.review || 'fix'} onChange={(e) => set('review', e.target.value)}>
                        <option value="fix">Correct real errors; send unsure ones to Review</option>
                        <option value="flag">Only flag what it finds (nothing changes by itself)</option>
                        <option value="off">Off</option>
                    </select>
                </Field>
                <Toggle
                    label="Reuse earlier translations"
                    description="Lines that match something already translated in the same show are taken from translation memory."
                    checked={settings.tm_enabled ?? true}
                    onChange={(v) => onChange('tm_enabled', v)}
                />
                <Toggle
                    label="Start with Omnisub"
                    description="The runner starts when the server starts and keeps watching the queue. Pause and resume it on the Activity page."
                    checked={settings.agent_runner_autostart ?? true}
                    onChange={(v) => onChange('agent_runner_autostart', v)}
                />
                <Field label="Release an idle claim after" htmlFor="claim-ttl" hint="An episode an agent claimed but has not touched for this long goes back to the queue.">
                    <div className="flex items-center gap-2">
                        <NumberInput id="claim-ttl" min={1} max={168} value={settings.agent_claim_ttl_hours ?? 12} onChange={(v) => onChange('agent_claim_ttl_hours', v)} />
                        <span className="text-sm text-gray-500 dark:text-gray-400">hours</span>
                    </div>
                </Field>
                </>)}
            </div>
        </Card>
    );
}

// Sends one line to a Gemini model through the same request path translations use, and shows what
// answered: proof that a model name (a -latest alias included) works with the stored key.
function TestModelLine({ defaultModel }) {
    const [model, setModel] = useState('');
    const [busy, setBusy] = useState(false);
    const [result, setResult] = useState(null);
    const chosen = model.trim() || defaultModel || '';
    const run = async () => {
        setBusy(true);
        setResult(null);
        try {
            setResult((await api.testGeminiModel(chosen || null)).data);
        } catch (err) {
            setResult({ ok: false, error: errorText(err, 'The test did not run') });
        } finally {
            setBusy(false);
        }
    };
    return (
        <div className="space-y-2">
            <Field label="Try a model" htmlFor="try-gemini-model" hint="Translates one short line with this model. Uses one small request of its quota.">
                <div className="flex flex-col gap-2 sm:flex-row">
                    <div className="sm:flex-1">
                        <ModelCombobox id="try-gemini-model" value={model} onChange={setModel} placeholder={defaultModel || 'Default Gemini model'} />
                    </div>
                    <Button icon={Send} loading={busy} onClick={run}>Send a test line</Button>
                </div>
            </Field>
            {result && (result.ok ? (
                <Notice tone="success">
                    <p>
                        <code className="font-mono">{result.model}</code> answered in {result.seconds} s
                        {result.answered_by && result.answered_by !== result.model && <> (served by <code className="font-mono">{result.answered_by}</code>)</>}
                        {result.thinking_budget === 0 ? ', thinking off' : result.thinking_budget == null ? ', model’s own thinking' : `, thinking budget ${result.thinking_budget}`}:
                    </p>
                    <p className="mt-1 italic">{result.answer}</p>
                </Notice>
            ) : (
                <Notice tone="danger">{result.model ? <><code className="font-mono">{result.model}</code>: </> : null}{result.error}</Notice>
            ))}
        </div>
    );
}

function SafetyFilterField({ settings, onChange }) {
    return (
        <Field
            label="Safety filter"
            htmlFor="gemini-safety"
            hint="Off lets violent and crude dialogue through. Applies to every Gemini request. Google’s prohibited-content and child-safety blocks stay on whatever you choose."
        >
            <select
                id="gemini-safety"
                value={settings.gemini_safety_filter || 'off'}
                onChange={(e) => onChange('gemini_safety_filter', e.target.value)}
                className={INPUT}
            >
                <option value="off">Off (recommended)</option>
                <option value="only_high">Block only high-risk content</option>
                <option value="default">Google default</option>
            </select>
        </Field>
    );
}

function DailyBudgetField({ settings, onChange }) {
    const budget = settings.daily_budget_usd ?? 0;
    return (
        <Field
            label="Daily budget cap (USD)"
            htmlFor="daily-budget-usd"
            hint="Stops Gemini API batch translation if daily spend reaches this USD amount. Set 0 for no cap."
        >
            <div className="flex items-center gap-2">
                <span className="text-sm text-gray-500 dark:text-gray-400">$</span>
                <NumberInput
                    id="daily-budget-usd"
                    min={0}
                    max={1000}
                    step={0.5}
                    value={budget}
                    onChange={(v) => onChange('daily_budget_usd', v)}
                />
                <span className="whitespace-nowrap shrink-0 text-xs text-gray-500 dark:text-gray-400">
                    {budget === 0 ? 'No cap' : 'per day'}
                </span>
            </div>
        </Field>
    );
}

// The Gemini API: the key, the safety filter and a test line; the daily budget when it translates episodes; the model
// for the lines the agent CLI refuses when the CLI is first.
function GeminiApiCard({ settings, onChange, runner, role, takesEpisodes, refusedLinesModel }) {
    const [hasKey, setHasKey] = useState(null);
    const { form, set } = runner;
    return (
        <Card
            title="Gemini API"
            subtitle={takesEpisodes
                ? 'Your key, the safety filter, a daily budget cap, and a quick check that a model answers.'
                : 'Translates the lines the agent CLI’s safety filter refuses, at the end of each episode.'}
            actions={role}
        >
            <div className="space-y-5">
                {hasKey === false && (
                    <Notice tone="warning">
                        {takesEpisodes
                            ? 'No Gemini API key is stored, so the Gemini API cannot translate. Add one below.'
                            : 'No Gemini API key is stored, so refused lines stay untranslated and are reported. Add one below.'}
                    </Notice>
                )}
                <GeminiKeyField onStatus={setHasKey} />
                <FieldGrid>
                    {refusedLinesModel && (
                        <Field label="Model for refused lines" htmlFor="refused-lines-model" hint="Empty uses the default Gemini model.">
                            <ModelCombobox id="refused-lines-model" value={form.rescue_model} onChange={(v) => set('rescue_model', v)} placeholder="Default Gemini model" />
                        </Field>
                    )}
                    <SafetyFilterField settings={settings} onChange={onChange} />
                    {takesEpisodes && <DailyBudgetField settings={settings} onChange={onChange} />}
                </FieldGrid>
                {hasKey && <TestModelLine defaultModel={(refusedLinesModel && form.rescue_model) || settings.default_translation_model} />}
            </div>
        </Card>
    );
}

const FIRST_CHOICES = [
    {
        id: 'model', icon: Sparkles, title: 'Gemini API', badge: 'Recommended',
        body: 'Your Gemini API key and its quota (free tier or pay per use). Nothing to install; works in Docker.',
    },
    {
        id: 'agent', icon: Bot, title: 'Agent CLI', badge: 'Windows · source',
        body: 'Antigravity (agy), Claude Code or the Gemini CLI, signed in on this server. Uses that account’s plan.',
    },
];
const NAME = { agent: 'the agent CLI', model: 'the Gemini API' };
const cap = (text) => text.charAt(0).toUpperCase() + text.slice(1);
const otherOf = (engine) => (engine === 'agent' ? 'model' : 'agent');
const takesEpisodes = (engine, first, second) => engine === first || second === 'standby' || second === 'both';

const secondChoices = (first) => {
    const one = NAME[first];
    const two = NAME[otherOf(first)];
    return [
        { id: 'off', label: 'Off', description: `Only ${one} translates.` },
        { id: 'refused', label: 'Refused lines', description: `${cap(two)} translates only the lines ${one} refuses or leaves out.` },
        { id: 'standby', label: 'Standby', description: `That, and whole episodes while ${one} cannot (${first === 'agent' ? 'out of quota, signed out, stopped' : 'daily limit used up, no key'}).` },
        { id: 'both', label: 'Both at once', description: 'Both take episodes from the queue at the same time. Faster; each keeps its own limits.' },
    ];
};

// The chip on an engine's card: what it does with the current choice.
function RoleChip({ engine, first, second }) {
    if (engine === first) return <StatusChip tone="accent">First</StatusChip>;
    const label = { off: 'Not used', refused: 'Refused lines', standby: 'Standby', both: 'Shares the queue' }[second];
    return <StatusChip tone={second === 'off' ? 'neutral' : 'info'}>{label}</StatusChip>;
}

// What saving the engine choice will do, in one sentence.
function changeNotice(before, after, autostart) {
    const runnerBefore = takesEpisodes('agent', before.first, before.second);
    const runnerAfter = takesEpisodes('agent', after.first, after.second);
    if (runnerBefore && !runnerAfter) {
        return 'When you save, the agent CLI runner finishes the episodes in hand and stops; the episodes waiting for it go to the Gemini API.';
    }
    if (!runnerBefore && runnerAfter) {
        return autostart
            ? 'When you save, the agent CLI runner starts and watches the queue.'
            : 'When you save, the agent CLI may take episodes. “Start with Omnisub” is off, so start the runner on the Activity page.';
    }
    return 'When you save, both engines follow the new choice from their next episode.';
}

// Who translates: the first engine and what the other one does. Everything else on this page follows from it.
function WhoTranslates({ settings, onChange, saved, runner, hasKey }) {
    const first = settings.translation_engine || 'model';
    const second = settings.second_engine || 'refused';
    const other = otherOf(first);
    const agyFound = runner.info?.engines ? !!runner.info.engines[runner.form.engine || 'antigravity'] : undefined;
    // The Docker image has no agent CLI: there the option cannot work, so it is shown as such and cannot be picked.
    const [inDocker, setInDocker] = useState(false);
    useEffect(() => {
        api.getSystemStatus().then(res => setInDocker(res.data?.supervisor === 'docker')).catch(() => {});
    }, []);
    const unavailable = (id) => id === 'agent' && inDocker && agyFound === false && first !== 'agent';
    const before = { first: saved.translation_engine || 'model', second: saved.second_engine || 'refused' };
    const changed = before.first !== first || before.second !== second;
    const otherMissing = second !== 'off' && (other === 'agent' ? agyFound === false : hasKey === false);
    return (
        <Card title="Who translates" subtitle="Applies to every Translate button, the Autopilot, Sonarr and Radarr, and on-demand requests.">
            <div className="space-y-5">
                <div role="radiogroup" aria-label="First engine" className="grid grid-cols-1 gap-2 md:grid-cols-2">
                    {FIRST_CHOICES.map(o => {
                        const Icon = o.icon;
                        const selected = first === o.id;
                        return (
                            <button
                                key={o.id}
                                type="button"
                                role="radio"
                                aria-checked={selected}
                                aria-label={o.title}
                                aria-describedby={`engine-${o.id}-desc`}
                                disabled={unavailable(o.id)}
                                onClick={() => onChange('translation_engine', o.id)}
                                className={cx(
                                    'rounded-lg border p-3 text-left transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500',
                                    selected
                                        ? 'border-indigo-500 bg-indigo-50/60 dark:border-indigo-400 dark:bg-indigo-950/30'
                                        : 'border-gray-200 hover:bg-gray-50 dark:border-gray-700 dark:hover:bg-gray-800',
                                    unavailable(o.id) && 'cursor-not-allowed opacity-60 hover:bg-transparent',
                                )}
                            >
                                <span className="flex flex-wrap items-center gap-2 text-sm font-semibold text-gray-900 dark:text-white">
                                    <Icon size={16} />{o.title}
                                    {selected ? <StatusChip tone="accent">First</StatusChip> : o.badge && <StatusChip tone="info">{o.badge}</StatusChip>}
                                    {o.id === 'agent' && agyFound === false && (
                                        <StatusChip tone={inDocker ? 'neutral' : 'warning'}>{inDocker ? 'Not in the Docker image' : 'CLI not found'}</StatusChip>
                                    )}
                                </span>
                                <span id={`engine-${o.id}-desc`} className="mt-1 block text-xs text-gray-500 dark:text-gray-400">{o.body}</span>
                            </button>
                        );
                    })}
                </div>
                <ChoiceGroup
                    label={`${cap(NAME[other])} as the second engine`}
                    value={second}
                    onChange={(v) => onChange('second_engine', v)}
                    options={secondChoices(first)}
                />
                {otherMissing && (
                    <Notice tone="warning">
                        {other === 'agent'
                            ? (inDocker
                                ? 'The Docker image has no agent CLI, so nothing goes to it. Choose Off, or run Omnisub from source or as the Windows service.'
                                : 'No agent CLI was found on this server, so nothing goes to it until one is installed and signed in (see Agent CLI below).')
                            : 'No Gemini API key is stored, so nothing goes to the Gemini API until you add one (see Gemini API below).'}
                    </Notice>
                )}
                {changed && <Notice tone="info">{changeNotice(before, { first, second }, settings.agent_runner_autostart ?? true)}</Notice>}
            </div>
        </Card>
    );
}

function TranslationStyleCard({ settings, onChange }) {
    return (
        <Card title="Translation style" subtitle="Default tone and custom instructions applied to all translations unless overridden per show.">
            <div className="space-y-4">
                <FieldGrid>
                    <Field
                        label="Formality preference"
                        htmlFor="formality-preference"
                        hint="Controls how formal or informal dialogue should sound in the target language."
                    >
                        <select
                            id="formality-preference"
                            className={INPUT}
                            value={settings.formality_preference || 'auto'}
                            onChange={(e) => onChange('formality_preference', e.target.value)}
                        >
                            <option value="auto">Auto (match dialogue)</option>
                            <option value="informal">Informal</option>
                            <option value="formal">Formal</option>
                        </select>
                    </Field>
                </FieldGrid>
                <Field
                    label="Custom translation instructions"
                    htmlFor="custom-translation-instructions"
                    hint="Optional guidance appended to translation prompts (e.g. dialect choices, honorifics, or tone)."
                >
                    <textarea
                        id="custom-translation-instructions"
                        rows={3}
                        className={cx(INPUT, 'min-h-[84px] resize-y')}
                        value={settings.custom_translation_instructions || ''}
                        onChange={(e) => onChange('custom_translation_instructions', e.target.value)}
                        placeholder="e.g. Keep Japanese honorifics (-san, -kun); use natural everyday phrasing."
                    />
                </Field>
            </div>
        </Card>
    );
}

export default function TranslationSection({ settings, onChange, runner, saved = settings }) {
    const first = settings.translation_engine || 'model';
    const second = settings.second_engine || 'refused';
    const [hasKey, setHasKey] = useState(null);
    useEffect(() => {
        api.getApiKeyStatus().then(res => setHasKey(!!res.data?.has_key)).catch(() => setHasKey(null));
    }, []);
    const used = (engine) => engine === first || second !== 'off';
    const role = (engine) => <RoleChip engine={engine} first={first} second={second} />;

    const agent = (
        <RunnerCard settings={settings} onChange={onChange} runner={runner} role={role('agent')}
            linesOnly={!takesEpisodes('agent', first, second)} />
    );
    const gemini = (
        <>
            <GeminiApiCard settings={settings} onChange={onChange} runner={runner} role={role('model')}
                takesEpisodes={takesEpisodes('model', first, second)} refusedLinesModel={first === 'agent' && second !== 'off'} />
            {takesEpisodes('model', first, second) && (
                <Card title="Gemini models and quality" subtitle="Which Gemini models translate episodes, and how carefully.">
                    <ModelEngineSettings settings={settings} onChange={onChange} />
                </Card>
            )}
        </>
    );
    const cards = (engine) => {
        const body = engine === 'agent' ? agent : gemini;
        if (used(engine)) return body;
        return (
            <Disclosure
                title={engine === 'agent' ? 'Agent CLI settings' : 'Gemini API settings'}
                subtitle="Not used with the choice above. Kept for when you change it."
            >
                {body}
            </Disclosure>
        );
    };

    return (
        <div className="space-y-5">
            <WhoTranslates settings={settings} onChange={onChange} saved={saved} runner={runner} hasKey={hasKey} />
            {takesEpisodes('agent', first, second) && (
                <Notice tone="info">
                    The agent CLI runner works through the queue in lanes. <Link to="/activity" className="font-medium underline">Activity</Link> shows
                    its progress and has Pause and Resume.
                </Notice>
            )}
            {used('agent') && !runner.info && (
                <Notice tone="warning">The runner’s state could not be read, so its settings cannot be saved right now. Reload the page to try again.</Notice>
            )}
            {cards(first)}
            {cards(otherOf(first))}
            <TranslationStyleCard settings={settings} onChange={onChange} />
        </div>
    );
}
