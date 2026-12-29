// P3-3, P3-12, P3-14: lists act on what they show, and messages match what happened.
import { render, renderHook, screen, fireEvent, act, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getLibrary: vi.fn(), getArrStatus: vi.fn(), getSettings: vi.fn(), syncArrAll: vi.fn(), bulkUpdateProjectPriority: vi.fn(),
        updateProjectPriority: vi.fn(), getAutopilotItems: vi.fn(), getQueue: vi.fn(), clearQueue: vi.fn(), deleteQueueItem: vi.fn(),
        stopAgentRunner: vi.fn(),
    },
}));
const jobs = { addJob: vi.fn(), refresh: vi.fn(), activeJobs: {}, snapshot: null };
vi.mock('../context/JobContext', () => ({
    useJobActions: () => jobs, useJobs: () => jobs, useWsConnected: () => true, useJobSelector: (selector) => selector(jobs),
}));
const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast, formatErrorMessage: String }));
const runner = { info: null, log: [], engine: 'agent', engines: null, queue: null, refresh: vi.fn() };
vi.mock('../components/activity/useRunnerStatus', async (importOriginal) => ({ ...(await importOriginal()), default: () => runner }));
vi.mock('../components/EpisodeSummariesPanel', () => ({ default: () => null }));
vi.mock('../components/project/useProjectJob', () => ({ useProjectJob: () => null }));
const copyText = vi.fn();
vi.mock('../utils/clipboard', () => ({ copyText: (...a) => copyText(...a) }));

import { api } from '../api';
import LibraryPage from '../components/library/LibraryPage';
import EpisodesTab from '../components/project/tabs/EpisodesTab';
import ContextTab from '../components/project/tabs/ContextTab';
import ItemsTable from '../components/autopilot/ItemsTable';
import AgentRunnerPanel from '../components/queue/AgentRunnerPanel';
import { useQueueData } from '../components/queue/useQueueData';

const title = (name) => ({ name, show_name: name, episode_count: 2, translated_count: 0, arr_source: 'sonarr' });
const click = async (el) => act(async () => { fireEvent.click(el); });
const type = (label, value) => fireEvent.change(screen.getByLabelText(label), { target: { value } });

beforeEach(() => {
    vi.clearAllMocks();
    jobs.activeJobs = {};
    api.getLibrary.mockResolvedValue({ data: { series: [title('Alpha'), title('Beta')], movies: [], universes: [], other: [], ignored: [] } });
    api.getArrStatus.mockResolvedValue({ data: { sonarr: { configured: true } } });
    api.getSettings.mockResolvedValue({ data: {} });
    api.getQueue.mockResolvedValue({ status: 200, data: { items: [] } });
});

describe('Library page', () => {
    const page = () => <MemoryRouter><LibraryPage /></MemoryRouter>;
    const open = async () => { const view = render(page()); await screen.findByText('Alpha'); return view; };

    it('keeps the unreachable paths of a finished sync until dismissed or the next sync (P3-3)', async () => {
        const { rerender } = await open();
        const heading = 'Some subtitle paths could not be reached';
        const finish = async (id) => {
            api.syncArrAll.mockResolvedValueOnce({ data: { job_id: id } });
            await click(screen.getByRole('button', { name: 'Sync now' }));
            expect(screen.queryByText(heading)).toBeNull();
            jobs.activeJobs = { [id]: { id, status: 'completed', progress: 100, message: 'Done', result: { unreachable_paths: ['/tv/a b'] } } };
            await act(async () => { rerender(page()); });
        };
        await finish('s1');
        expect(screen.getByText(heading)).toBeInTheDocument();
        expect(screen.getByRole('link', { name: '/tv/a b' })).toHaveAttribute('href', '/settings?section=connections&test_path=%2Ftv%2Fa%20b');
        await finish('s2');
        await click(screen.getByRole('button', { name: 'Dismiss' }));
        expect(screen.queryByText(heading)).toBeNull();
    });

    it('deselects titles a filter hides, so bulk actions leave them alone (P3-12)', async () => {
        await open();
        await click(screen.getByLabelText('Select all shown titles'));
        expect(screen.getByText('2 selected')).toBeInTheDocument();
        type('Search titles', 'alp');
        expect(await screen.findByText('1 selected')).toBeInTheDocument();
        type('Search titles', '');
        expect(screen.getByText('1 selected')).toBeInTheDocument();
        await click(screen.getByRole('button', { name: 'High' }));
        expect(api.updateProjectPriority).toHaveBeenCalledWith('Alpha', 'high');
        expect(api.bulkUpdateProjectPriority).not.toHaveBeenCalled();
    });

    it('offers Clear filters only when filters hide titles (P3-14)', async () => {
        await open();
        type('Search titles', 'zzz');
        type('Filter by status', 'translated');
        await click(screen.getByRole('button', { name: 'Clear filters' }));
        expect(screen.getByText('Alpha')).toBeInTheDocument();
        expect(screen.getByLabelText('Search titles')).toHaveValue('');

        type('Search titles', 'zzz');
        await click(screen.getByRole('tab', { name: /Movies/ }));   // an empty tab: clearing would show nothing
        expect(screen.queryByRole('button', { name: 'Clear filters' })).toBeNull();
    });
});

describe('Clear filters elsewhere (P3-14)', () => {
    it('brings the episodes back', async () => {
        const selection = { selected: new Set(), toggleEpisode: vi.fn(), toggleMultiple: vi.fn(), clearSelection: vi.fn() };
        const tab = (episodes) => (
            <MemoryRouter>
                <EpisodesTab projectName="Show" episodes={episodes} selection={selection} queue={new Map()} />
            </MemoryRouter>
        );
        const { rerender } = render(tab([]));
        expect(screen.queryByRole('button', { name: 'Clear filters' })).toBeNull();
        rerender(tab([{ name: 'S01E01', line_count: 3 }]));
        type('Search episodes', 'zzz');
        await click(screen.getByRole('button', { name: /^Translated/ }));
        await click(screen.getByRole('button', { name: 'Clear filters' }));
        expect(await screen.findByLabelText('Select S01E01')).toBeInTheDocument();
    });

    it('clears the state filter of the Autopilot items', async () => {
        api.getAutopilotItems.mockResolvedValue({ status: 200, data: { items: [], total: 0 } });
        const onStateChange = vi.fn();
        const { rerender } = render(<ItemsTable state="failed" onStateChange={onStateChange} toast={toast} />);
        await click(await screen.findByRole('button', { name: 'Clear filters' }));
        expect(onStateChange).toHaveBeenCalledWith('');
        rerender(<ItemsTable state="" onStateChange={onStateChange} toast={toast} />);
        expect(await screen.findByText('Nothing here yet')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Clear filters' })).toBeNull();
    });
});

describe('Context guide copy (P3-14)', () => {
    it('says Copied only when it was', async () => {
        render(<ContextTab project={{ context_guide: 'Guide' }} projectName="Show" engine="agent" toast={toast} />);
        copyText.mockResolvedValueOnce(false);
        await click(screen.getByRole('button', { name: 'Copy' }));
        expect(toast.error).toHaveBeenCalled();
        copyText.mockResolvedValueOnce(true);
        await click(screen.getByRole('button', { name: 'Copy' }));
        expect(copyText).toHaveBeenLastCalledWith('Guide');
        expect(screen.getByRole('button', { name: 'Copied' })).toBeInTheDocument();
    });
});

describe('Queue messages (P3-12)', () => {
    const hook = () => renderHook(() => useQueueData({ toast, activeJobs: {} })).result;

    it('names the cancelled items it cleared', async () => {
        const q = hook();
        api.clearQueue.mockResolvedValue({ data: { cleared_count: 3 } });
        await act(() => q.current.handleClearQueue('cancelled'));
        expect(toast.success).toHaveBeenCalledWith('Cleared 3 cancelled items');
    });

    it('counts what a bulk delete could not delete', async () => {
        vi.spyOn(console, 'error').mockImplementation(() => {});
        const q = hook();
        api.deleteQueueItem.mockImplementation(id => (id === 2 ? Promise.reject(new Error('busy')) : Promise.resolve({})));
        await act(() => q.current.handleBulkDelete([1, 2, 3]));
        expect(toast.warning).toHaveBeenCalledWith('Deleted 2 item(s); 1 could not be deleted.');
        await act(() => q.current.handleBulkDelete([2]));
        expect(toast.error).toHaveBeenCalledTimes(1);
        expect(toast.success).not.toHaveBeenCalled();
        await act(() => q.current.handleBulkDelete([1, 3]));
        expect(toast.success).toHaveBeenCalledWith('Deleted 2 item(s)');
    });
});

describe('Stop now (P3-12)', () => {
    it.each([[false, 'Start runner'], [true, 'Resume translations']])('stops at once and says how to carry on (paused: %s)', async (paused, button) => {
        runner.info = { running: true, status: 'running', paused, config: { engine: 'claude' }, lanes: [], engines: { claude: 'claude' } };
        api.stopAgentRunner.mockResolvedValue({});
        render(<MemoryRouter><AgentRunnerPanel toast={toast} /></MemoryRouter>);
        await click(screen.getByRole('button', { name: 'More runner actions' }));
        await click(screen.getByRole('menuitem', { name: 'Stop now' }));
        await waitFor(() => expect(api.stopAgentRunner).toHaveBeenCalledWith(true));
        expect(toast.success).toHaveBeenCalledWith(expect.stringContaining(`Press ${button} to carry on`), 8000);
        expect(screen.queryByRole('dialog')).toBeNull();
    });
});
