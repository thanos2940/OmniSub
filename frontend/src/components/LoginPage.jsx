import { useState } from 'react';
import { motion } from 'framer-motion';
import { Lock, AlertCircle, ShieldCheck } from 'lucide-react';
import { api, AUTH_STORAGE_KEY } from '../api';
import { useDocumentTitle } from '../hooks/useDocumentTitle';

const FIELD = 'w-full px-4 py-2.5 rounded-lg border border-gray-300 dark:border-gray-600 dark:bg-gray-700 dark:text-white focus:ring-2 focus:ring-indigo-500 focus:border-transparent outline-none text-sm';

// Login is always required. `create`: no login exists yet (a fresh install), so this screen makes the first one;
// nothing else of the server answers until then.
const LoginPage = ({ onLoggedIn, create = false, setupAllowed = true }) => {
    useDocumentTitle(create ? 'Create login' : 'Sign in');
    const [username, setUsername] = useState('');
    const [password, setPassword] = useState('');
    const [confirm, setConfirm] = useState('');
    const [loading, setLoading] = useState(false);
    const [error, setError] = useState('');

    const handleSubmit = async (e) => {
        e.preventDefault();
        if (!username.trim() || !password) {
            setError(create ? 'Choose a username and a password.' : 'Enter your username and password.');
            return;
        }
        if (create && password.length < 8) {
            setError('Use at least 8 characters for the password.');
            return;
        }
        if (create && password !== confirm) {
            setError('The two passwords do not match.');
            return;
        }
        setLoading(true);
        setError('');
        try {
            const res = create
                ? await api.setCredentials(username.trim(), password)
                : await api.login(username.trim(), password);
            try {
                localStorage.setItem(AUTH_STORAGE_KEY, res.data.api_key);
            } catch {
                setError('This browser blocks site storage, so Omnisub cannot keep you signed in. Allow storage for this site, or leave private browsing.');
                return;
            }
            onLoggedIn?.();
        } catch (err) {
            if (err.response?.status === 429) {
                setError('Too many failed attempts. Wait a minute and try again.');
            } else if (create && err.response?.status === 401) {
                setError('Someone has just created the login on this server. Sign in with it instead.');
            } else {
                setError(err.response?.data?.detail || (create ? 'Could not create the login.' : 'Invalid username or password.'));
            }
        } finally {
            setLoading(false);
        }
    };

    return (
        <main className="min-h-screen flex items-center justify-center bg-slate-50 dark:bg-gray-900 p-4">
            <motion.div
                initial={{ opacity: 0, y: 12 }}
                animate={{ opacity: 1, y: 0 }}
                className="w-full max-w-sm bg-white dark:bg-gray-800 rounded-2xl shadow-xl overflow-hidden"
            >
                <div className="bg-gradient-to-r from-indigo-500 to-purple-600 p-6 text-white text-center">
                    <div className="mx-auto w-12 h-12 rounded-xl bg-white/20 flex items-center justify-center mb-3">
                        {create ? <ShieldCheck size={22} /> : <Lock size={22} />}
                    </div>
                    <h1 className="text-xl font-bold">Omnisub</h1>
                    <p className="text-sm text-white/80">{create ? 'Create your login' : 'Sign in to continue'}</p>
                </div>

                <form onSubmit={handleSubmit} className="p-6 space-y-4" noValidate>
                    {create && !setupAllowed && (
                        <div role="alert" className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-200">
                            For safety, the first login can only be created from this server or your local network, not
                            through a reverse proxy or from the internet. Open Omnisub directly at
                            <code className="mx-1 font-mono text-xs">http://&lt;server address&gt;:2945</code>
                            on your network, or start it once with
                            <code className="ml-1 font-mono text-xs">OMNISUB_ALLOW_REMOTE_SETUP=1</code>.
                        </div>
                    )}
                    {create && (
                        <p className="text-sm text-gray-600 dark:text-gray-300">
                            Omnisub always asks for a login. Choose the username and password you will sign in with; scripts
                            and other tools use the API key shown later in Settings › Security.
                        </p>
                    )}
                    <div>
                        <label htmlFor="login-user" className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-2">Username</label>
                        <input id="login-user" type="text" autoFocus value={username}
                            onChange={(e) => { setUsername(e.target.value); setError(''); }}
                            aria-invalid={Boolean(error) || undefined}
                            aria-describedby={error ? 'login-error' : undefined}
                            className={FIELD} autoComplete="username" />
                    </div>
                    <div>
                        <label htmlFor="login-pass" className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-2">Password</label>
                        <input id="login-pass" type="password" value={password}
                            onChange={(e) => { setPassword(e.target.value); setError(''); }}
                            aria-invalid={Boolean(error) || undefined}
                            aria-describedby={error ? 'login-error' : undefined}
                            className={FIELD} autoComplete={create ? 'new-password' : 'current-password'} />
                    </div>
                    {create && (
                        <div>
                            <label htmlFor="login-confirm" className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-2">Confirm password</label>
                            <input id="login-confirm" type="password" value={confirm}
                                onChange={(e) => { setConfirm(e.target.value); setError(''); }}
                                aria-invalid={Boolean(error) || undefined}
                                aria-describedby={error ? 'login-error' : undefined}
                                className={FIELD} autoComplete="new-password" />
                        </div>
                    )}

                    {error && (
                        <div id="login-error" className="flex items-start gap-2 text-sm text-red-600 dark:text-red-400" role="alert">
                            <AlertCircle size={16} className="flex-shrink-0 mt-0.5" aria-hidden="true" />
                            <span>{error}</span>
                        </div>
                    )}

                    <button
                        type="submit"
                        disabled={loading}
                        className="w-full px-4 py-2.5 bg-indigo-600 hover:bg-indigo-700 text-white rounded-lg font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed flex items-center justify-center gap-2"
                    >
                        {loading ? (
                            <>
                                <div className="w-4 h-4 border-2 border-white/30 border-t-white rounded-full animate-spin" />
                                {create ? 'Creating...' : 'Signing in...'}
                            </>
                        ) : (create ? 'Create login' : 'Sign in')}
                    </button>
                </form>
            </motion.div>
        </main>
    );
};

export default LoginPage;
