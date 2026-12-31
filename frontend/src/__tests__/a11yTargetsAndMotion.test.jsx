import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { Loader2 } from 'lucide-react';

const jobsState = { current: null };
vi.mock('../context/JobContext', () => ({
    useJobs: () => jobsState.current,
    useJobActions: () => ({
        cancelJob: (...args) => jobsState.current?.cancelJob?.(...args),
        removeJob: (...args) => jobsState.current?.removeJob?.(...args),
        refresh: (...args) => jobsState.current?.refresh?.(...args),
    }),
    useJobSelector: (selector) => selector({
        snapshot: jobsState.current?.snapshot ?? null,
        activeJobs: jobsState.current?.activeJobs ?? {},
    }),
}));
vi.mock('../api', () => ({
    api: {
        getSetupStatus: vi.fn(() => Promise.resolve({ data: { setup_completed: false } })),
        getSettings: vi.fn(() => Promise.resolve({ data: {} })),
        updateSettings: vi.fn(() => Promise.resolve({ data: {} })),
        testSonarr: vi.fn(() => Promise.resolve({ data: { connected: true } })),
        getWebhookUrls: vi.fn(() => Promise.resolve({ data: { configured: true, sonarr: '/api/webhooks/sonarr?token=abc', radarr: '/api/webhooks/radarr?token=def' } })),
        testPath: vi.fn(() => Promise.resolve({ data: { exists: false } })),
        getLibrary: vi.fn(() => Promise.resolve({
            data: { universes: [], series: [], movies: [], other: [], ignored: [] },
        })),
        harvestEpisodeTerms: vi.fn(() => Promise.resolve({
            data: {
                terms: [
                    { term: 'Ghibli', translation: 'Ghibli', type: 'location', description: 'Studio', context_snippet: 'Visit Ghibli' },
                ],
            },
        })),
        cancelQueueItem: vi.fn(() => Promise.resolve({ data: {} })),
        releaseQueueItem: vi.fn(() => Promise.resolve({ data: {} })),
        getJob: vi.fn(() => Promise.resolve({ data: { logs: [] } })),
    },
}));

import { applyMotion, setMotion, followSystemMotion, isMotionReduced, subscribeMotion } from '../utils/motion';
import { CopyText, StatusChip } from '../components/ui';
import { ToastProvider, useToast } from '../context/ToastContext';
import SetupWizard from '../components/setup/SetupWizard';
import StepArr from '../components/setup/StepArr';
import StepPathCheck from '../components/setup/StepPathCheck';
import TermHarvestModal from '../components/TermHarvestModal';
import ActivityIndicator from '../components/activity/ActivityIndicator';
import CommandPalette from '../components/CommandPalette';
import GlossaryTable from '../components/glossary/GlossaryTable';

function mockMatchMedia(matches) {
    const listeners = new Set();
    const mql = {
        matches,
        media: '(prefers-reduced-motion: reduce)',
        addEventListener: vi.fn((_, fn) => listeners.add(fn)),
        removeEventListener: vi.fn((_, fn) => listeners.delete(fn)),
        addListener: vi.fn((fn) => listeners.add(fn)),
        removeListener: vi.fn((fn) => listeners.delete(fn)),
        dispatch(next) {
            mql.matches = next;
            for (const fn of listeners) fn({ matches: next });
        },
    };
    window.matchMedia = vi.fn(() => mql);
    return mql;
}

describe('motion preference utility', () => {
    beforeEach(() => {
        localStorage.clear();
        document.documentElement.classList.remove('reduce-motion');
        mockMatchMedia(false);
    });

    it('follows OS prefers-reduced-motion when no preference is stored', () => {
        const mql = mockMatchMedia(true);
        expect(applyMotion()).toBe(true);
        expect(document.documentElement.classList.contains('reduce-motion')).toBe(true);

        const unsub = followSystemMotion();
        mql.dispatch(false);
        expect(document.documentElement.classList.contains('reduce-motion')).toBe(false);
        unsub();
    });

    it('persists explicit preference, notifies subscribers, and resets to system on null', () => {
        const seen = [];
        const unsub = subscribeMotion((v) => seen.push(v));

        expect(setMotion('reduce')).toBe(true);
        expect(localStorage.getItem('motion')).toBe('reduce');
        expect(document.documentElement.classList.contains('reduce-motion')).toBe(true);
        expect(isMotionReduced()).toBe(true);

        expect(setMotion(null)).toBe(false);
        expect(localStorage.getItem('motion')).toBeNull();
        expect(document.documentElement.classList.contains('reduce-motion')).toBe(false);
        expect(seen).toEqual([true, false]);
        unsub();
    });

    it('falls back cleanly to OS preference when localStorage throws', () => {
        mockMatchMedia(true);
        const spy = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new Error('blocked'); });
        expect(applyMotion()).toBe(true);
        expect(document.documentElement.classList.contains('reduce-motion')).toBe(true);
        spy.mockRestore();
    });
});

describe('target size primitives and accessible controls', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        localStorage.clear();
        document.documentElement.classList.remove('reduce-motion');
        mockMatchMedia(false);
    });

    it('renders CopyText with a 28x28 target and focus-visible ring', () => {
        render(<CopyText text="/workspaces/demo" label="workspace path" />);
        const btn = screen.getByRole('button', { name: 'Copy workspace path' });
        expect(btn.className).toContain('h-7');
        expect(btn.className).toContain('w-7');
        expect(btn.className).toContain('min-h-6');
        expect(btn.className).toContain('min-w-6');
        expect(btn.className).toContain('focus-visible:ring-2');
    });

    it('renders Toast dismiss button at 28x28 with negative margin compensation', () => {
        function Trigger() {
            const toast = useToast();
            return <button type="button" onClick={() => toast.info('Saved')}>Notify</button>;
        }
        render(<ToastProvider><Trigger /></ToastProvider>);
        fireEvent.click(screen.getByRole('button', { name: 'Notify' }));
        const dismiss = screen.getByRole('button', { name: 'Dismiss notification' });
        expect(dismiss.className).toContain('h-7');
        expect(dismiss.className).toContain('w-7');
        expect(dismiss.className).toContain('-m-1.5');
        expect(dismiss.className).toContain('focus-visible:ring-2');
    });

    it('uses IconButton for SetupWizard close control', async () => {
        render(<SetupWizard onFinished={vi.fn()} />);
        const closeBtn = await screen.findByRole('button', { name: 'Close setup' });
        expect(closeBtn.className).toContain('h-8');
        expect(closeBtn.className).toContain('w-8');
        expect(closeBtn.className).toContain('focus-visible:ring-2');
    });

    it('uses CopyText for StepArr webhook URL copy control', async () => {
        render(<StepArr onNext={vi.fn()} onBack={vi.fn()} onSkip={vi.fn()} setArrConfiguredThisRun={vi.fn()} />);
        const inputs = screen.getAllByPlaceholderText('API key');
        fireEvent.change(inputs[0], { target: { value: 'secret-key' } });
        fireEvent.click(screen.getAllByRole('button', { name: 'Test connection' })[0]);

        const copyBtn = await screen.findByRole('button', { name: 'Copy Sonarr webhook URL' });
        expect(copyBtn.className).toContain('h-7');
        expect(copyBtn.className).toContain('w-7');
    });

    it('uses IconButton for StepPathCheck mapping remove control', async () => {
        render(<StepPathCheck onNext={vi.fn()} onBack={vi.fn()} onSkip={vi.fn()} />);
        fireEvent.change(screen.getByPlaceholderText('/tv/My Show/Season 01'), { target: { value: '/tv/Test' } });
        fireEvent.click(screen.getByRole('button', { name: 'Test' }));
        fireEvent.click(await screen.findByRole('button', { name: '+ Add mapping' }));

        const removeBtn = screen.getByRole('button', { name: 'Remove path mapping 1' });
        expect(removeBtn.className).toContain('h-8');
        expect(removeBtn.className).toContain('w-8');
        expect(removeBtn.className).toContain('focus-visible:ring-2');
    });

    it('wraps TermHarvestModal row checkboxes in 28x28 accessible labels', async () => {
        render(
            <ToastProvider>
                <TermHarvestModal
                    isOpen
                    onClose={vi.fn()}
                    projectName="Show"
                    episodeName="S01E01"
                    onTermsAdded={vi.fn()}
                />
            </ToastProvider>,
        );

        const checkbox = await screen.findByRole('checkbox', { name: 'Select Ghibli' });
        const label = checkbox.closest('label');
        expect(label).not.toBeNull();
        expect(label.className).toContain('h-7');
        expect(label.className).toContain('w-7');
        expect(label.className).toContain('min-h-6');
        expect(label.className).toContain('min-w-6');
    });
});

describe('motion controls and status chip spinning', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        localStorage.clear();
        document.documentElement.classList.remove('reduce-motion');
        mockMatchMedia(false);
        jobsState.current = {
            snapshot: {
                jobs: [],
                queue: [],
                runner: { status: 'running', running: true, paused: false, message: '', config: { engine: 'antigravity' }, lanes: [{ lane: 1, task: 't1' }] },
                worker: { paused: false },
                summary: { pending: 1, running: 1, completed_today: 2, failed: 0 },
                translation_engine: 'agent',
            },
            activeJobs: {},
            cancelJob: vi.fn(),
            removeJob: vi.fn(),
            refresh: vi.fn(),
        };
    });

    afterEach(() => {
        document.documentElement.classList.remove('reduce-motion');
    });

    it('toggles reduce-motion from ActivityIndicator popover header', () => {
        render(
            <MemoryRouter>
                <ToastProvider>
                    <ActivityIndicator />
                </ToastProvider>
            </MemoryRouter>,
        );
        fireEvent.click(screen.getByRole('button', { name: /show what is running/i }));
        const toggle = screen.getByRole('button', { name: 'Pause motion' });
        expect(toggle).toHaveAttribute('aria-pressed', 'false');

        fireEvent.click(toggle);
        expect(document.documentElement.classList.contains('reduce-motion')).toBe(true);
        expect(localStorage.getItem('motion')).toBe('reduce');
        expect(screen.getByRole('button', { name: 'Motion paused' })).toHaveAttribute('aria-pressed', 'true');
    });

    it('exposes Pause/Resume animations and Use system motion setting in CommandPalette', async () => {
        render(
            <MemoryRouter>
                <ToastProvider>
                    <CommandPalette />
                </ToastProvider>
            </MemoryRouter>,
        );

        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
        const pauseItem = await screen.findByText('Pause animations');
        expect(screen.getByText('Use system motion setting')).toBeInTheDocument();

        fireEvent.click(pauseItem);
        expect(document.documentElement.classList.contains('reduce-motion')).toBe(true);
        expect(localStorage.getItem('motion')).toBe('reduce');

        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
        expect(await screen.findByText('Resume animations')).toBeInTheDocument();
        fireEvent.click(screen.getByText('Use system motion setting'));
        await waitFor(() => expect(localStorage.getItem('motion')).toBeNull());
        expect(document.documentElement.classList.contains('reduce-motion')).toBe(false);
    });

    it('applies motion-safe:animate-spin on StatusChip only when spinning is true', () => {
        const { rerender, container } = render(<StatusChip icon={Loader2} spinning>Translating</StatusChip>);
        expect(container.querySelector('svg').getAttribute('class')).toContain('motion-safe:animate-spin');

        rerender(<StatusChip icon={Loader2}>Queued</StatusChip>);
        expect(container.querySelector('svg').getAttribute('class') || '').not.toContain('animate-spin');
    });

    it('renders GlossaryTable Upstream Changed badge without animate-pulse', () => {
        render(
            <GlossaryTable
                filteredTerms={[{ index: 0, term: { _uid: '1', term: 'Hero', translation: 'Héroe', upstream_modified: true } }]}
                selectedTerms={new Set()}
                toggleSelectTerm={vi.fn()}
                toggleSelectAllFiltered={vi.fn()}
                expandedDiffUid={null}
                setExpandedDiffUid={vi.fn()}
                handleTermChange={vi.fn()}
                handleAdoptUpstream={vi.fn()}
                handleRevertToUniverse={vi.fn()}
                handleSilenceUpstreamDiff={vi.fn()}
                handleInlinePromote={vi.fn()}
                handleRemoveTerm={vi.fn()}
                promotingTerm={null}
                parentProject="Universe"
                readOnly={false}
            />,
        );
        const btn = screen.getByRole('button', { name: /Upstream Changed/i });
        expect(btn.className).not.toContain('animate-pulse');
    });
});
