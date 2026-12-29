import { useState, useEffect, useCallback } from 'react';
import { api, AUTH_STORAGE_KEY } from '../../api';
import { useToast } from '../../context/ToastContext';
import { Button, Card, Field, INPUT, Toggle } from '../ui';
import { CopyButton, errorText, FieldGrid, Notice } from './parts';

function readStoredKey() {
    try { return localStorage.getItem(AUTH_STORAGE_KEY) || ''; } catch { return ''; }
}

// Login and the API key external apps and scripts send as X-Api-Key. Credentials are changed
// with their own button: they are not part of the Save bar.
export default function SecuritySettings() {
    const toast = useToast();
    const [status, setStatus] = useState(null);
    const [username, setUsername] = useState('');
    const [currentPassword, setCurrentPassword] = useState('');
    const [password, setPassword] = useState('');
    const [confirm, setConfirm] = useState('');
    const [regenerate, setRegenerate] = useState(false);
    const [saving, setSaving] = useState(false);
    const [error, setError] = useState(null);
    const [apiKey, setApiKey] = useState(readStoredKey);
    const [shown, setShown] = useState(false);

    const load = useCallback(async () => {
        try {
            const res = await api.getAuthStatus();
            setStatus(res.data || {});
            if (res.data?.username) setUsername(prev => prev || res.data.username);
        } catch {
            setStatus({});
        }
        setApiKey(readStoredKey());
    }, []);

    useEffect(() => { load(); }, [load]);

    // In Docker the server may not see visitors' real addresses (Docker Desktop, rootless Docker): then every
    // visitor looks local, including ones that come in through a port forward from the internet.
    const [inDocker, setInDocker] = useState(false);
    useEffect(() => {
        api.getSystemStatus().then(res => setInDocker(res.data?.supervisor === 'docker')).catch(() => {});
    }, []);

    const isConfigured = status?.credentials_set !== false;

    const submit = async (e) => {
        e.preventDefault();
        setError(null);
        if (!username.trim()) return setError('Enter a username.');
        if (isConfigured && !currentPassword) return setError('Enter your current password.');
        if (!password) return setError('Enter a password.');
        if (password !== confirm) return setError('The two passwords do not match.');
        setSaving(true);
        try {
            const res = await api.setCredentials(username.trim(), password, regenerate, isConfigured ? currentPassword : null);
            if (res.data?.api_key) {
                try { localStorage.setItem(AUTH_STORAGE_KEY, res.data.api_key); } catch { /* private mode */ }
            }
            toast.success('Login updated');
            setCurrentPassword('');
            setPassword('');
            setConfirm('');
            setRegenerate(false);
            await load();
        } catch (err) {
            setError(errorText(err, 'Could not update the login'));
        } finally {
            setSaving(false);
        }
    };

    const localBypass = !!status?.local_bypass;
    const [bypassBusy, setBypassBusy] = useState(false);
    const setLocalBypass = async (enabled) => {
        setBypassBusy(true);
        try {
            await api.setLocalBypass(enabled);
            toast.success(enabled ? 'Devices on your network no longer need the login' : 'Every device needs the login again');
            await load();
        } catch (err) {
            toast.error(errorText(err, 'Could not change it'));
        } finally {
            setBypassBusy(false);
        }
    };
    const logOut = () => {
        try { localStorage.removeItem(AUTH_STORAGE_KEY); } catch { /* private mode */ }
        window.location.reload();
    };
    return (
        <div className="space-y-5">
            <Notice tone="success" live="off">
                <p className="font-medium">A login is always required</p>
                <p>Every page and API call needs the login or the API key{localBypass ? ', except from devices on your own network' : ''}. Sonarr/Radarr webhooks use their own token.</p>
            </Notice>

            <Card title="Who needs the login">
                <Toggle
                    label="Not for local addresses"
                    description="This computer and devices on your home network that connect directly need no login. Visitors through a reverse proxy (Caddy) or from the internet always do."
                    checked={localBypass}
                    disabled={bypassBusy || !status}
                    onChange={setLocalBypass}
                />
                {inDocker && (
                    <Notice tone={localBypass ? 'warning' : 'info'} live="off" className="mt-3">
                        Omnisub runs in Docker. Docker Desktop (Windows, macOS) and rootless Docker hide visitors&apos; real
                        addresses, so every visitor looks local, also one coming from the internet through a port forward.
                        Leave this off unless the port is only reachable from your own network.
                    </Notice>
                )}
            </Card>

            <Card title="Login" subtitle={status?.username ? `One administrator account: ${status.username}.` : 'One administrator account.'}
                actions={<Button size="sm" variant="ghost" onClick={logOut}>Log out</Button>}>
                <form onSubmit={submit} className="space-y-4" noValidate>
                    <Field label="Username" htmlFor="sec-user">
                        <input id="sec-user" className={INPUT} autoComplete="username" value={username} onChange={(e) => setUsername(e.target.value)} placeholder="admin" aria-invalid={Boolean(error) || undefined} aria-describedby={error ? 'sec-form-error' : undefined} />
                    </Field>
                    {isConfigured && (
                        <Field label="Current password" htmlFor="sec-current-pass">
                            <input id="sec-current-pass" type="password" className={INPUT} autoComplete="current-password" value={currentPassword} onChange={(e) => setCurrentPassword(e.target.value)} aria-invalid={Boolean(error) || undefined} aria-describedby={error ? 'sec-form-error' : undefined} />
                        </Field>
                    )}
                    <FieldGrid>
                        <Field label="New password" htmlFor="sec-pass">
                            <input id="sec-pass" type="password" className={INPUT} autoComplete="new-password" value={password} onChange={(e) => setPassword(e.target.value)} aria-invalid={Boolean(error) || undefined} aria-describedby={error ? 'sec-form-error' : undefined} />
                        </Field>
                        <Field label="Confirm password" htmlFor="sec-confirm">
                            <input id="sec-confirm" type="password" className={INPUT} autoComplete="new-password" value={confirm} onChange={(e) => setConfirm(e.target.value)} aria-invalid={Boolean(error) || undefined} aria-describedby={error ? 'sec-form-error' : undefined} />
                        </Field>
                    </FieldGrid>
                    <Toggle label="Generate a new API key" description="External apps and scripts using the old key stop working until you give them the new one." checked={regenerate} onChange={setRegenerate} />
                    {error && <Notice id="sec-form-error" tone="danger">{error}</Notice>}
                    <div className="flex justify-end">
                        <Button type="submit" variant="primary" loading={saving} disabled={!username.trim() || !password || (isConfigured && !currentPassword)}>Update login</Button>
                    </div>
                </form>
            </Card>

            {apiKey && (
                <Card title="API key" subtitle="Send it as the X-Api-Key header. External apps and scripts use it to call Omnisub.">
                    <div className="space-y-2">
                        <div className="flex items-center gap-2 rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 dark:border-gray-750 dark:bg-gray-900">
                            <code className="min-w-0 flex-1 truncate font-mono text-xs text-gray-800 dark:text-gray-200">{shown ? apiKey : '•'.repeat(32)}</code>
                            <button type="button" onClick={() => setShown(s => !s)} className="shrink-0 rounded-md px-2 py-1 text-xs font-medium text-gray-600 hover:bg-gray-100 dark:text-gray-300 dark:hover:bg-gray-800">{shown ? 'Hide' : 'Show'}</button>
                            <CopyButton text={apiKey} />
                        </div>
                        <p className="text-xs text-gray-500 dark:text-gray-400">This is the key this browser signed in with.</p>
                    </div>
                </Card>
            )}
        </div>
    );
}
