import { useState, useEffect, lazy, Suspense } from 'react';
import { BrowserRouter as Router, Routes, Route, Navigate, useParams, useLocation } from 'react-router-dom';
import { MotionConfig } from 'framer-motion';
// Eagerly loaded: always on screen (chrome + always-mounted widgets).
import CommandPalette from './components/CommandPalette';
import TopBar from './components/TopBar';
import LoginPage from './components/LoginPage';
import ErrorBoundary from './components/common/ErrorBoundary';
import LoadingFallback from './components/common/LoadingFallback';
import { Page, PageHeader } from './components/ui';
import { isMotionReduced, subscribeMotion } from './utils/motion';
import { useDocumentTitle } from './hooks/useDocumentTitle';

// Route components are code-split with automatic reload retry on stale Vite/HMR chunks
const lazyWithRetry = (componentImport) =>
    lazy(async () => {
        try {
            const component = await componentImport();
            window.sessionStorage.removeItem('retry-lazy-refreshed');
            return component;
        } catch (error) {
            const alreadyRefreshed = window.sessionStorage.getItem('retry-lazy-refreshed');
            if (!alreadyRefreshed) {
                window.sessionStorage.setItem('retry-lazy-refreshed', 'true');
                window.location.reload();
                return new Promise(() => {});
            }
            throw error;
        }
    });

const SetupWizard = lazyWithRetry(() => import('./components/setup/SetupWizard'));
const LibraryPage = lazyWithRetry(() => import('./components/library/LibraryPage'));
const ProjectDetail = lazyWithRetry(() => import('./components/ProjectDetail'));
const SettingsPage = lazyWithRetry(() => import('./components/SettingsPage'));
const EpisodeView = lazyWithRetry(() => import('./components/EpisodeView'));
const ReviewQueuePanel = lazyWithRetry(() => import('./components/ReviewQueuePanel'));
const ActivityPage = lazyWithRetry(() => import('./components/activity/ActivityPage'));
const SystemPage = lazyWithRetry(() => import('./components/system/SystemPage'));
import { JobProvider } from './context/JobContext';
import { ToastProvider } from './context/ToastContext';
import { DialogProvider } from './context/DialogContext';
import { api, AUTH_STORAGE_KEY } from './api';

// A different project or episode mounts a fresh editor, so nothing of the previous episode (state, refs,
// a late response) carries over to the next one.
function KeyedEpisodeView() {
    const { projectName, episodeName } = useParams();
    return <EpisodeView key={`${projectName}/${episodeName}`} />;
}

const STATIC_ROUTE_TITLES = {
    '/': 'Library',
    '/library': 'Library',
    '/activity': 'Activity',
    '/queue': 'Activity',
    '/autopilot': 'Activity',
    '/review': 'Review',
    '/settings': 'Settings',
    '/system': 'System',
    '/health': 'System',
    '/dashboard': 'System',
};

function RouteTitleManager({ needsSetup }) {
    const { pathname } = useLocation();
    const isDynamic = pathname.startsWith('/project/');
    const staticTitle = needsSetup ? 'Setup' : STATIC_ROUTE_TITLES[pathname];
    useDocumentTitle(staticTitle, needsSetup || !isDynamic);
    return null;
}


function App() {
    // Auth gate (docs/PLAN_auth_security.md): resolved before anything else
    // mounts, so TopBar/JobContext/etc. never start polling — and
    // therefore never 401-storm the console — while a login is pending.
    const [authChecked, setAuthChecked] = useState(false);
    const [needsLogin, setNeedsLogin] = useState(false);
    const [noLoginYet, setNoLoginYet] = useState(false);   // a fresh install: the first login is created first
    const [setupAllowed, setSetupAllowed] = useState(true); // ... from the local network only

    // First-run setup wizard (docs/PLAN_onboarding_wizard.md) — checked once
    // auth is resolved (it's a protected /api/ endpoint once auth is enabled).
    const [setupChecked, setSetupChecked] = useState(false);
    const [needsSetup, setNeedsSetup] = useState(false);
    const [motionReduced, setMotionReduced] = useState(() => isMotionReduced());

    useEffect(() => subscribeMotion(setMotionReduced), []);

    useEffect(() => {
        checkAuthStatus();
        const handleUnauthorized = () => {
            localStorage.removeItem(AUTH_STORAGE_KEY);
            checkAuthStatus();
        };
        window.addEventListener('omnisub:unauthorized', handleUnauthorized);
        return () => {
            window.removeEventListener('omnisub:unauthorized', handleUnauthorized);
        };
    }, []);

    const checkAuthStatus = async () => {
        try {
            const res = await api.getAuthStatus();
            // Login is always required (older servers answer without credentials_set: treat them as before).
            const created = res.data.credentials_set ?? true;
            setNoLoginYet(!created);
            setSetupAllowed(res.data.setup_allowed ?? true);
            setNeedsLogin(!created || (!!res.data.auth_enabled && !res.data.authenticated));
        } catch (error) {
            console.error('Failed to check auth status:', error);
            // The protected calls that follow get a 401 and bring the login form back if one is needed.
            setNeedsLogin(false);
        } finally {
            setAuthChecked(true);
        }
    };

    // Only probe the setup status (a protected endpoint) once we know the caller is actually
    // authenticated, otherwise it fires a doomed request before the user has seen the login form.
    // A Gemini key is optional now (only lines the agent refuses use it), so nothing asks for one here.
    useEffect(() => {
        if (authChecked && !needsLogin) {
            checkSetupStatus();
        }
    }, [authChecked, needsLogin]);

    const checkSetupStatus = async () => {
        try {
            const res = await api.getSetupStatus();
            setNeedsSetup(!res.data.setup_completed);
        } catch (error) {
            console.error('Failed to check setup status:', error);
            setNeedsSetup(false); // fail open — don't trap an existing install behind a broken check
        } finally {
            setSetupChecked(true);
        }
    };

    if (!authChecked || (!needsLogin && !setupChecked)) {
        return <LoadingFallback fullScreen message="Connecting to Omnisub..." />;
    }

    if (needsLogin) {
        return (
            <ErrorBoundary title="Authentication Error" standalone headingAs="h1">
                <LoginPage create={noLoginYet} setupAllowed={setupAllowed} onLoggedIn={() => { setNoLoginYet(false); setNeedsLogin(false); }} />
            </ErrorBoundary>
        );
    }

    return (
        <MotionConfig reducedMotion={motionReduced ? 'always' : 'user'}>
        <ErrorBoundary title="Application Error" standalone headingAs="h1">
            <Router basename={window.__OMNISUB_BASE__ || undefined}>
                <RouteTitleManager needsSetup={needsSetup} />
                <JobProvider>
                    <ToastProvider>
                      <DialogProvider>
                        {needsSetup && (
                            <Suspense fallback={<LoadingFallback fullScreen message="Loading setup wizard..." />}>
                                <SetupWizard onFinished={() => setNeedsSetup(false)} />
                            </Suspense>
                        )}
                        <div className="flex flex-col min-h-screen bg-slate-50 dark:bg-gray-900 font-sans text-gray-900 dark:text-white">
                            <a
                                href="#main-content"
                                className="sr-only focus:not-sr-only focus:fixed focus:left-4 focus:top-3 focus:z-[120] focus:inline-flex focus:items-center focus:rounded-lg focus:bg-indigo-600 focus:px-4 focus:py-2 focus:text-sm focus:font-semibold focus:text-white focus:shadow-lg focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-300 focus-visible:ring-offset-2"
                            >
                                Skip to main content
                            </a>
                            <TopBar />
                            <main id="main-content" tabIndex={-1} className="flex-1 relative focus:outline-none">
                                <ErrorBoundary title="Page Load Error" headingAs="h2">
                                    <Suspense fallback={<LoadingFallback message="Loading view..." />}>
                                        <Routes>
                                            <Route path="/" element={<LibraryPage />} />
                                            <Route path="/activity" element={<ActivityPage />} />
                                            <Route path="/review" element={
                                                <Page width="narrow">
                                                    <PageHeader title="Review" subtitle="Translated lines the quality check flagged, across all projects." />
                                                    <ReviewQueuePanel />
                                                </Page>
                                            } />
                                            <Route path="/settings" element={<SettingsPage />} />
                                            <Route path="/system" element={<SystemPage />} />
                                            <Route path="/project/:projectName/*" element={<ProjectDetail />} />
                                            <Route path="/project/:projectName/episode/:episodeName" element={<KeyedEpisodeView />} />

                                            {/* Old addresses */}
                                            <Route path="/library" element={<Navigate to="/" replace />} />
                                            <Route path="/queue" element={<Navigate to="/activity" replace />} />
                                            <Route path="/autopilot" element={<Navigate to="/activity?tab=autopilot" replace />} />
                                            <Route path="/health" element={<Navigate to="/system" replace />} />
                                            <Route path="/dashboard" element={<Navigate to="/system" replace />} />
                                        </Routes>
                                    </Suspense>
                                </ErrorBoundary>
                            </main>
                        </div>

                        <CommandPalette />
                      </DialogProvider>
                    </ToastProvider>
                </JobProvider>
            </Router>
        </ErrorBoundary>
        </MotionConfig>
    );
}

export default App;
