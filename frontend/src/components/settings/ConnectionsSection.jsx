import { useEffect, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { Film, Plus, Tv, Trash2, Play, RefreshCw, Webhook as WebhookIcon, PlayCircle } from 'lucide-react';
import { api } from '../../api';
import { useJobActions } from '../../context/JobContext';
import { useToast } from '../../context/ToastContext';
import { webhookOrigin } from '../../utils/webhooks';
import { Button, Card, Field, IconButton, INPUT, StatusChip, Toggle } from '../ui';
import {
    CopyButton, Disclosure, Divider, errorText, FieldGrid, Notice, NumberInput, SECRET_SENTINEL, SecretInput, TestResult, cx,
} from './parts';

const secretArg = (value) => (value && value !== SECRET_SENTINEL ? value : undefined);

// A sync runs as a background job: register it, so the activity indicator follows it and reports how it ends.
function useStartSync() {
    const toast = useToast();
    const { addJob } = useJobActions();
    const [starting, setStarting] = useState(false);
    const start = async (call, label) => {
        setStarting(true);
        try {
            const res = await call();
            if (!res.data?.job_id) throw new Error('the server did not start a job');
            addJob(res.data.job_id, 'arr_sync', `Syncing ${label}...`, { link: '/' });
            toast.success('Sync started');
        } catch (err) {
            toast.error(`Could not start the sync: ${errorText(err)}`);
        } finally {
            setStarting(false);
        }
    };
    return { starting, start };
}

// ---------------------------------------------------------------- Sonarr / Radarr

const ARR = {
    sonarr: {
        label: 'Sonarr', subtitle: 'TV series', icon: Tv, placeholder: 'http://localhost:8989',
        test: (s) => api.testSonarr({ url: s.sonarr_url, api_key: secretArg(s.sonarr_api_key) }),
        sync: () => api.syncSonarr(),
    },
    radarr: {
        label: 'Radarr', subtitle: 'Movies', icon: Film, placeholder: 'http://localhost:7878',
        test: (s) => api.testRadarr({ url: s.radarr_url, api_key: secretArg(s.radarr_api_key) }),
        sync: () => api.syncRadarr(),
    },
};

function ArrCard({ kind, settings, saved, onChange }) {
    const cfg = ARR[kind];
    const { starting, start } = useStartSync();
    const [testing, setTesting] = useState(false);
    const [result, setResult] = useState(null);
    const Icon = cfg.icon;
    const set = (suffix, value) => onChange(`${kind}_${suffix}`, value);
    // Test uses what is typed here; a sync uses what the server has stored.
    const unsaved = ['url', 'api_key'].some(suffix => (settings[`${kind}_${suffix}`] || '') !== (saved[`${kind}_${suffix}`] || ''));

    const test = async () => {
        setTesting(true);
        setResult(null);
        try {
            const res = await cfg.test(settings);
            setResult(res.data?.connected
                ? { ok: true, text: `Connected to ${cfg.label}${res.data.version ? ` ${res.data.version}` : ''}.` }
                : { ok: false, text: res.data?.error || 'Could not connect.' });
        } catch (err) {
            setResult({ ok: false, text: errorText(err, 'The test failed') });
        } finally {
            setTesting(false);
        }
    };

    return (
        <Card
            title={<span className="inline-flex items-center gap-2"><Icon size={16} className="text-icon-muted" aria-hidden="true" />{cfg.label}</span>}
            subtitle={cfg.subtitle}
            actions={<StatusChip tone={settings[`${kind}_enabled`] ? 'success' : 'neutral'}>{settings[`${kind}_enabled`] ? 'Enabled' : 'Off'}</StatusChip>}
        >
            <div className="space-y-4">
                <Toggle label={`Use ${cfg.label}`} description="Reads the library from it and follows its imports." checked={!!settings[`${kind}_enabled`]} onChange={(v) => set('enabled', v)} />
                <FieldGrid>
                    <Field label="URL" htmlFor={`${kind}-url`}>
                        <input id={`${kind}-url`} className={INPUT} value={settings[`${kind}_url`] || ''} onChange={(e) => set('url', e.target.value)} placeholder={cfg.placeholder} />
                    </Field>
                    <Field label="API key" htmlFor={`${kind}-key`} hint={`Found in ${cfg.label} under Settings > General.`}>
                        <SecretInput id={`${kind}-key`} value={settings[`${kind}_api_key`]} isSet={settings.secrets_set?.[`${kind}_api_key`]} onChange={(v) => set('api_key', v)} placeholder="API key" />
                    </Field>
                </FieldGrid>
                <div className="flex flex-wrap items-center gap-2">
                    <Button icon={PlayCircle} onClick={test} loading={testing}>Test</Button>
                    <Button icon={RefreshCw} onClick={() => start(cfg.sync, cfg.label)} loading={starting} disabled={starting || unsaved}>Sync now</Button>
                    {unsaved && <span className="text-xs text-gray-500 dark:text-gray-400">Save your changes before you sync.</span>}
                </div>
                <TestResult result={result} />
            </div>
        </Card>
    );
}

function LibrarySyncCard({ settings, onChange }) {
    const { starting, start } = useStartSync();
    return (
        <Card title="Library sync" subtitle="Keeps the library in step with Sonarr and Radarr. It never queues translations by itself.">
            <div className="flex flex-wrap items-end justify-between gap-4">
                <Field label="Sync every" htmlFor="arr-interval" hint="Minutes. 0 syncs only when you ask, and on webhooks.">
                    <div className="flex items-center gap-2">
                        <NumberInput id="arr-interval" min={0} max={10080} value={settings.arr_sync_interval ?? 0} onChange={(v) => onChange('arr_sync_interval', v)} />
                        <span className="text-sm text-gray-500 dark:text-gray-400">minutes</span>
                    </div>
                </Field>
                <Button icon={RefreshCw} onClick={() => start(() => api.syncArrAll(), 'Sonarr and Radarr')} loading={starting}>Sync everything now</Button>
            </div>
        </Card>
    );
}

// ---------------------------------------------------------------- Plex

function PlexCard({ settings, onChange }) {
    const [testing, setTesting] = useState(false);
    const [result, setResult] = useState(null);
    const [libraries, setLibraries] = useState([]);

    const test = async () => {
        setTesting(true);
        setResult(null);
        setLibraries([]);
        try {
            const res = await api.testPlexConnection({ url: settings.plex_url, token: secretArg(settings.plex_token) });
            const d = res.data || {};
            if (d.connected) {
                setResult({ ok: true, text: `Connected to ${d.name || 'Plex'}${d.version ? `, version ${d.version}` : ''}.` });
                setLibraries(d.sections || []);
            } else {
                setResult({ ok: false, text: d.error || 'Could not connect.' });
            }
        } catch (err) {
            setResult({ ok: false, text: errorText(err, 'The test failed') });
        } finally {
            setTesting(false);
        }
    };

    return (
        <Card title="Plex" subtitle="Asked to rescan a library after every subtitle Omnisub writes, so it shows up without a manual refresh.">
            <div className="space-y-4">
                <Toggle label="Refresh Plex after a subtitle is written" checked={!!settings.plex_refresh_enabled} onChange={(v) => onChange('plex_refresh_enabled', v)} />
                <FieldGrid>
                    <Field label="URL" htmlFor="plex-url">
                        <input id="plex-url" className={INPUT} value={settings.plex_url || ''} onChange={(e) => onChange('plex_url', e.target.value)} placeholder="http://localhost:32400" />
                    </Field>
                    <Field label="Token" htmlFor="plex-token" hint="The X-Plex-Token of your account.">
                        <SecretInput id="plex-token" value={settings.plex_token} isSet={settings.secrets_set?.plex_token} onChange={(v) => onChange('plex_token', v)} placeholder="X-Plex-Token" />
                    </Field>
                </FieldGrid>
                <Button icon={PlayCircle} onClick={test} loading={testing}>Test</Button>
                <p className="text-xs text-gray-500 dark:text-gray-400">
                    Path mappings below also apply to Docker Plex, Jellyfin, and Emby paths.
                </p>
                <TestResult result={result} />
                {libraries.length > 0 && (
                    <div>
                        <div className="mb-1.5 text-xs font-medium uppercase tracking-wide text-gray-500 dark:text-gray-400">Libraries</div>
                        <ul className="divide-y divide-gray-100 rounded-lg border border-gray-200 text-sm dark:divide-gray-750 dark:border-gray-750">
                            {libraries.map(s => (
                                <li key={s.key} className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-0.5 px-3 py-2">
                                    <span className="font-medium text-gray-900 dark:text-white">{s.title} <span className="font-normal text-gray-500 dark:text-gray-400">({s.type})</span></span>
                                    <span className="min-w-0 break-all font-mono text-xs text-gray-500 dark:text-gray-400">{(s.locations || []).join(', ')}</span>
                                </li>
                            ))}
                        </ul>
                    </div>
                )}
            </div>
        </Card>
    );
}

// ---------------------------------------------------------------- Jellyfin / Emby

const MEDIA_SERVERS = {
    jellyfin: {
        label: 'Jellyfin',
        subtitle: 'Notified when a subtitle is written so it appears without a manual library scan.',
        placeholder: 'http://localhost:8096',
        hint: 'Found in Jellyfin under Dashboard > API Keys.',
        test: (s) => api.testJellyfinConnection({ url: s.jellyfin_url, api_key: secretArg(s.jellyfin_api_key) }),
    },
    emby: {
        label: 'Emby',
        subtitle: 'Notified when a subtitle is written so it appears without a manual library scan.',
        placeholder: 'http://localhost:8096',
        hint: 'Found in Emby under Settings > API Keys.',
        test: (s) => api.testEmbyConnection({ url: s.emby_url, api_key: secretArg(s.emby_api_key) }),
    },
};

function MediaServerCard({ kind, settings, onChange }) {
    const cfg = MEDIA_SERVERS[kind];
    const [testing, setTesting] = useState(false);
    const [result, setResult] = useState(null);
    const set = (suffix, value) => onChange(`${kind}_${suffix}`, value);

    const test = async () => {
        setTesting(true);
        setResult(null);
        try {
            const res = await cfg.test(settings);
            const d = res.data || {};
            setResult(d.connected
                ? { ok: true, text: `Connected to ${d.name || cfg.label}${d.version ? `, version ${d.version}` : ''}.` }
                : { ok: false, text: d.error || 'Could not connect.' });
        } catch (err) {
            setResult({ ok: false, text: errorText(err, 'The test failed') });
        } finally {
            setTesting(false);
        }
    };

    return (
        <Card title={cfg.label} subtitle={cfg.subtitle}>
            <div className="space-y-4">
                <Toggle
                    label={`Refresh ${cfg.label} after a subtitle is written`}
                    checked={!!settings[`${kind}_refresh_enabled`]}
                    onChange={(v) => set('refresh_enabled', v)}
                />
                <FieldGrid>
                    <Field label="URL" htmlFor={`${kind}-url`}>
                        <input
                            id={`${kind}-url`}
                            className={INPUT}
                            value={settings[`${kind}_url`] || ''}
                            onChange={(e) => set('url', e.target.value)}
                            placeholder={cfg.placeholder}
                        />
                    </Field>
                    <Field label="API key" htmlFor={`${kind}-key`} hint={cfg.hint}>
                        <SecretInput
                            id={`${kind}-key`}
                            value={settings[`${kind}_api_key`]}
                            isSet={settings.secrets_set?.[`${kind}_api_key`]}
                            onChange={(v) => set('api_key', v)}
                            placeholder="API key"
                        />
                    </Field>
                </FieldGrid>
                <Button icon={PlayCircle} onClick={test} loading={testing}>Test</Button>
                <TestResult result={result} />
            </div>
        </Card>
    );
}

// ---------------------------------------------------------------- path mappings

function PathMappingsCard({ settings, onChange }) {
    const mappings = settings.arr_path_mappings || [];
    const [searchParams] = useSearchParams();
    const requestedPath = searchParams.get('test_path') || '';   // the Library page links here with a path it could not reach
    const [remote, setRemote] = useState(requestedPath);
    const [testing, setTesting] = useState(false);
    const [result, setResult] = useState(null);
    const inputRef = useRef(null);
    const set = (next) => onChange('arr_path_mappings', next);

    useEffect(() => {
        if (!requestedPath) return;
        setRemote(requestedPath);
        setResult(null);
        inputRef.current?.scrollIntoView?.({ block: 'center' });
    }, [requestedPath]);

    const test = async () => {
        setTesting(true);
        setResult(null);
        try {
            const res = await api.testPath(remote.trim(), mappings);
            const d = res.data || {};
            setResult(d.exists
                ? { ok: true, text: `${d.local_path || remote} is reachable.` }
                : { ok: false, text: `${d.local_path || remote} was not found on this machine.` });
        } catch (err) {
            setResult({ ok: false, text: errorText(err, 'Could not resolve the path') });
        } finally {
            setTesting(false);
        }
    };

    return (
        <Card
            title="Path mappings"
            subtitle="For when Sonarr or Radarr see the media under another path than Omnisub does (Docker, a network share)."
            actions={<Button size="sm" icon={Plus} onClick={() => set([...mappings, { remote: '', local: '' }])}>Add mapping</Button>}
        >
            <div className="space-y-4">
                {mappings.length === 0 ? (
                    <p className="text-sm text-gray-500 dark:text-gray-400">No mappings. Paths are used as Sonarr and Radarr report them.</p>
                ) : (
                    <div className="space-y-3">
                        {mappings.map((m, i) => (
                            <div key={i} className="grid grid-cols-[1fr_auto] items-center gap-2 md:grid-cols-[1fr_1fr_auto]">
                                <input
                                    aria-label="Path as Sonarr or Radarr see it"
                                    className={cx(INPUT, 'font-mono text-xs')}
                                    value={m.remote || ''}
                                    placeholder="As the arr sees it: /media/tv"
                                    onChange={(e) => set(mappings.map((x, j) => (j === i ? { ...x, remote: e.target.value } : x)))}
                                />
                                <IconButton icon={Trash2} label="Remove mapping" className="md:order-3" onClick={() => set(mappings.filter((_, j) => j !== i))} />
                                <input
                                    aria-label="Path on this machine"
                                    className={cx(INPUT, 'col-span-2 font-mono text-xs md:col-span-1')}
                                    value={m.local || ''}
                                    placeholder="On this machine: D:\Media\TV"
                                    onChange={(e) => set(mappings.map((x, j) => (j === i ? { ...x, local: e.target.value } : x)))}
                                />
                            </div>
                        ))}
                    </div>
                )}
                <Toggle
                    label="Only use mapped folders"
                    description="Refuse to read, write or probe media outside the folders above. Every library folder needs a mapping first, also when the path is the same on both sides."
                    checked={!!settings.strict_media_roots}
                    onChange={(v) => onChange('strict_media_roots', v)}
                />
                <Divider />
                <Field label="Try a path" htmlFor="path-test" hint={settings.strict_media_roots
                    ? 'Only paths inside your saved mappings can be tested.'
                    : 'Uses the mappings above, including ones you have not saved yet.'}>
                    <div className="flex flex-col gap-2 sm:flex-row">
                        <input ref={inputRef} id="path-test" className={cx(INPUT, 'font-mono text-xs sm:flex-1')} value={remote} onChange={(e) => setRemote(e.target.value)} placeholder="A path as Sonarr or Radarr report it" />
                        <Button icon={Play} onClick={test} loading={testing} disabled={!remote.trim()}>Test</Button>
                    </div>
                </Field>
                <TestResult result={result} />
            </div>
        </Card>
    );
}

// ---------------------------------------------------------------- webhooks

const randomToken = () => {
    const bytes = new Uint8Array(24);
    crypto.getRandomValues(bytes);
    return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
};


function WebhooksCard({ settings, onChange }) {
    const toast = useToast();
    const secret = settings.webhook_secret;
    const known = secret && secret !== SECRET_SENTINEL;
    const stored = !!settings.secrets_set?.webhook_secret;
    // Settings mask the stored token, so the full URLs come from their own endpoint; re-read after a save.
    const [served, setServed] = useState(null);
    useEffect(() => {
        let alive = true;
        api.getWebhookUrls()
            .then(res => { if (alive) setServed(res.data); })
            .catch(() => { if (alive) setServed(null); });
        return () => { alive = false; };
    }, [stored, known]);
    // A token generated or typed here wins until it is saved; then the server's copy is the same one.
    const fromServer = !known && served?.configured;
    const toUrl = h => ({
        ...h,
        url: `${webhookOrigin()}${fromServer && served[h.key] ? served[h.key] : `${h.path}?token=${known ? encodeURIComponent(secret) : 'YOUR_TOKEN'}`}`,
    });
    const hooks = [
        { name: 'Sonarr', key: 'sonarr', path: '/api/webhook/sonarr' },
        { name: 'Radarr', key: 'radarr', path: '/api/webhook/radarr' },
    ].map(toUrl);
    // Playback started (Settings › Automation › When someone starts watching)
    const playbackHooks = [
        { name: 'Plex', key: 'plex', path: '/api/webhook/plex' },
        { name: 'Tautulli', key: 'tautulli', path: '/api/webhook/tautulli' },
        { name: 'Jellyfin', key: 'jellyfin', path: '/api/webhook/jellyfin' },
        { name: 'Emby', key: 'emby', path: '/api/webhook/emby' },
    ].map(toUrl);
    const placeholder = !known && !fromServer;
    return (
        <Card title="Webhooks" subtitle="Lets Sonarr and Radarr tell Omnisub about an import at once, instead of waiting for the next check.">
            <div className="space-y-4">
                <ol className="list-decimal space-y-1 pl-5 text-sm text-gray-600 dark:text-gray-300">
                    <li>In Sonarr or Radarr open Settings &gt; Connect &gt; Add &gt; Webhook.</li>
                    <li>Paste the URL below, keep the method POST, and tick On Import, On Upgrade and On Rename.</li>
                    <li>Use the Test button there. A reply of success means the token matches.</li>
                </ol>
                <div className="space-y-2">
                    {hooks.map(h => (
                        <div key={h.name} className="flex items-center gap-2 rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 dark:border-gray-750 dark:bg-gray-900">
                            <span className="w-14 shrink-0 text-xs font-semibold text-gray-600 dark:text-gray-300">{h.name}</span>
                            <code className="min-w-0 flex-1 break-all font-mono text-xs text-gray-800 dark:text-gray-200">{h.url}</code>
                            <CopyButton text={h.url} onCopied={() => placeholder && toast.info('Generate a token and save before you paste this URL.')} />
                        </div>
                    ))}
                </div>
                <div className="space-y-2">
                    <p className="text-sm text-gray-600 dark:text-gray-300">
                        Playback started, for <span className="font-medium">When someone starts watching</span> (Settings › Automation).
                        Setup for each server: <a className="font-medium underline" href="https://github.com/thanos2940/OmniSub/blob/main/docs/settings.md#playback-webhooks" target="_blank" rel="noreferrer">docs/settings.md</a>.
                    </p>
                    {playbackHooks.map(h => (
                        <div key={h.name} className="flex items-center gap-2 rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 dark:border-gray-750 dark:bg-gray-900">
                            <span className="w-16 shrink-0 text-xs font-semibold text-gray-600 dark:text-gray-300">{h.name}</span>
                            <code className="min-w-0 flex-1 break-all font-mono text-xs text-gray-800 dark:text-gray-200">{h.url}</code>
                            <CopyButton text={h.url} onCopied={() => placeholder && toast.info('Generate a token and save before you paste this URL.')} />
                        </div>
                    ))}
                </div>
                <Field
                    label="Webhook token"
                    htmlFor="webhook-secret"
                    hint={known
                        ? 'New token, not saved yet. Save, then update the URL in Sonarr and Radarr.'
                        : stored
                            ? 'A token is stored on the server; the URLs above include it. Generating a new one means updating Sonarr and Radarr.'
                            : 'No token is set, so webhooks are refused. Generate one.'}
                >
                    <div className="flex flex-col gap-2 sm:flex-row">
                        <div className="sm:flex-1">
                            <SecretInput id="webhook-secret" value={secret} isSet={stored} onChange={(v) => onChange('webhook_secret', v)} placeholder="Token" />
                        </div>
                        <Button icon={WebhookIcon} onClick={() => onChange('webhook_secret', randomToken())}>Generate new</Button>
                    </div>
                </Field>
            </div>
        </Card>
    );
}

// ---------------------------------------------------------------- media probe

function MediaProbe() {
    const [path, setPath] = useState('');
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState(null);
    const [result, setResult] = useState(null);
    const run = async () => {
        setBusy(true);
        setError(null);
        setResult(null);
        try {
            const res = await api.testMediaProbe(path.trim());
            setResult(res.data);
        } catch (err) {
            setError(errorText(err, 'The probe failed'));
        } finally {
            setBusy(false);
        }
    };
    return (
        <Disclosure title="Check a video file" subtitle="Lists the subtitle tracks ffprobe finds inside a video, to see what extraction would work with.">
            <div className="flex flex-col gap-2 sm:flex-row">
                <input aria-label="Path to a video file" className={cx(INPUT, 'font-mono text-xs sm:flex-1')} value={path} onChange={(e) => setPath(e.target.value)} placeholder="D:\Anime\Show\Episode01.mkv" />
                <Button icon={Play} onClick={run} loading={busy} disabled={!path.trim()}>Probe</Button>
            </div>
            {error && <Notice tone="danger">{error}</Notice>}
            {result && (
                <div className="space-y-2">
                    <p className="text-sm font-medium text-gray-900 dark:text-white">{(result.tracks || []).length} subtitle track(s)</p>
                    <ul className="divide-y divide-gray-100 rounded-lg border border-gray-200 text-sm dark:divide-gray-750 dark:border-gray-750">
                        {(result.tracks || []).map((t, i) => (
                            <li key={i} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
                                <span className="min-w-0">
                                    <span className="font-medium text-gray-900 dark:text-white">#{t.index ?? i}</span>{' '}
                                    <span className="text-gray-600 dark:text-gray-300">{t.codec_name || t.format} · {t.language || 'und'}</span>
                                    {t.title && <span className="text-gray-500 dark:text-gray-400"> · {t.title}</span>}
                                </span>
                                <StatusChip tone={t.is_ass ? 'accent' : 'neutral'}>{t.is_ass ? 'ASS' : 'Text'}</StatusChip>
                            </li>
                        ))}
                    </ul>
                </div>
            )}
        </Disclosure>
    );
}

export default function ConnectionsSection({ settings, onChange, saved = settings }) {
    return (
        <div className="space-y-5">
            <ArrCard kind="sonarr" settings={settings} saved={saved} onChange={onChange} />
            <ArrCard kind="radarr" settings={settings} saved={saved} onChange={onChange} />
            <LibrarySyncCard settings={settings} onChange={onChange} />
            <PlexCard settings={settings} onChange={onChange} />
            <MediaServerCard kind="jellyfin" settings={settings} onChange={onChange} />
            <MediaServerCard kind="emby" settings={settings} onChange={onChange} />
            <PathMappingsCard settings={settings} onChange={onChange} />
            <WebhooksCard settings={settings} onChange={onChange} />
            <MediaProbe />
        </div>
    );
}
