import { Profiler } from 'react';
import { render, act, fireEvent, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const toastMock = {
    success: vi.fn(),
    warning: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
};

vi.mock('../api', () => ({
    api: {
        getLibraryAudit: vi.fn(),
        startLibraryAudit: vi.fn(),
    },
}));

vi.mock('../context/ToastContext', () => ({
    useToast: () => toastMock,
    formatErrorMessage: (err) => (typeof err === 'string' ? err : err?.message || ''),
}));

import { api } from '../api';
const audit = vi.hoisted(() => ({ brokenGroups: 0, repairParts: 0 }));
vi.mock('../utils/translationAudit', async (importOriginal) => {
    const actual = await importOriginal();
    return {
        ...actual,
        brokenGroups: (...args) => { audit.brokenGroups += 1; return actual.brokenGroups(...args); },
        repairParts: (...args) => { audit.repairParts += 1; return actual.repairParts(...args); },
    };
});

// Each project renders one of these two icons per render, on its toggle.
const groupIcons = vi.hoisted(() => ({ renders: 0 }));
vi.mock('lucide-react', async (importOriginal) => {
    const actual = await importOriginal();
    const counted = (Icon) => function CountedIcon(props) { groupIcons.renders += 1; return <Icon {...props} />; };
    return { ...actual, ChevronDown: counted(actual.ChevronDown), ChevronRight: counted(actual.ChevronRight) };
});

import LibraryTranslationCheck from '../components/health/LibraryTranslationCheck';

const tick = async (ms) => {
    await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
    });
};

const setHidden = (hidden) => {
    Object.defineProperty(document, 'hidden', { configurable: true, value: hidden });
    document.dispatchEvent(new Event('visibilitychange'));
};

const runningState = (done = 1, total = 4, project = 'Show A') => ({
    status: 'running',
    started_at: '2026-10-01T10:00:00Z',
    finished_at: null,
    options: { repair: false, requeue: false, misplaced: true },
    progress: { done, total, project },
    result: null,
    error: null,
});

const doneState = () => ({
    status: 'done',
    started_at: '2026-10-01T10:00:00Z',
    finished_at: '2026-10-01T10:00:10Z',
    options: { repair: false, requeue: false, misplaced: true },
    progress: { done: 4, total: 4, project: 'Show D' },
    result: { success: true, projects: [], totals: { projects: 4, episodes_checked: 12 } },
    error: null,
});

describe('LibraryTranslationCheck polling via usePoll and ETag 304', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        api.getLibraryAudit.mockReset();
        api.startLibraryAudit.mockReset();
        toastMock.success.mockReset();
        toastMock.warning.mockReset();
        toastMock.error.mockReset();
        toastMock.info.mockReset();
    });

    afterEach(() => {
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        vi.useRealTimers();
    });

    it('reuses ETag via If-None-Match and triggers zero React commits on 10 unchanged HTTP 304 polls', async () => {
        api.getLibraryAudit
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"library-audit-v1"' }, data: runningState(1, 4) })
            .mockResolvedValue({ status: 304, headers: { etag: 'W/"library-audit-v1"' }, data: '' });

        let commits = 0;
        render(
            <MemoryRouter>
                <Profiler id="library-check" onRender={() => { commits += 1; }}>
                    <LibraryTranslationCheck />
                </Profiler>
            </MemoryRouter>
        );

        await tick(0);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(1);
        expect(api.getLibraryAudit.mock.calls[0][1]).toBeNull();
        expect(api.getLibraryAudit.mock.calls[0][0]).toBeInstanceOf(AbortSignal);

        const commitsBefore304 = commits;
        // 10 polls over 20 seconds, all returning HTTP 304 -> 0 React commits
        await tick(20000);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(11);
        for (let i = 1; i < 11; i += 1) {
            expect(api.getLibraryAudit.mock.calls[i][1]).toBe('W/"library-audit-v1"');
        }
        expect(commits).toBe(commitsBefore304);
    });

    it('pauses timers completely while tab is hidden (0 wakeups in 60s) and resumes immediately on visible', async () => {
        api.getLibraryAudit
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"library-audit-v1"' }, data: runningState(1, 4) })
            .mockResolvedValue({ status: 304, headers: { etag: 'W/"library-audit-v1"' }, data: '' });

        render(
            <MemoryRouter>
                <LibraryTranslationCheck />
            </MemoryRouter>
        );

        await tick(0);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(1);

        await act(async () => {
            setHidden(true);
        });

        // 60 seconds while hidden -> zero timer wakeups and zero network calls
        await tick(60000);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(1);
        expect(vi.getTimerCount()).toBe(0);

        // Becoming visible triggers an immediate catch-up poll
        await act(async () => {
            setHidden(false);
        });
        await tick(0);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(2);
        expect(api.getLibraryAudit.mock.calls[1][1]).toBe('W/"library-audit-v1"');
    });

    it('applies 2x exponential backoff up to 60s on HTTP 500 errors and clears loadFailed on subsequent 304', async () => {
        const err500 = Object.assign(new Error('Request failed with status code 500'), {
            response: { status: 500 },
        });
        api.getLibraryAudit
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"library-audit-v1"' }, data: runningState(1, 4) })
            .mockRejectedValueOnce(err500) // t = 2s -> next in 4s (t = 6s)
            .mockRejectedValueOnce(err500) // t = 6s -> next in 8s (t = 14s)
            .mockRejectedValueOnce(err500) // t = 14s -> next in 16s (t = 30s)
            .mockResolvedValue({ status: 304, headers: { etag: 'W/"library-audit-v1"' }, data: '' });

        render(
            <MemoryRouter>
                <LibraryTranslationCheck />
            </MemoryRouter>
        );

        await tick(0);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(1);

        // Over 30s of failures, backed-off cadence fires at 2s, 6s, 14s, 30s (4 retries instead of 15 fixed-2s retries)
        await tick(2000);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(2); // 1st error -> backoff 4s
        await tick(3999);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(2);
        await tick(1);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(3); // 2nd error -> backoff 8s
        await tick(7999);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(3);
        await tick(1);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(4); // 3rd error -> backoff 16s
        await tick(15999);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(4);
        await tick(1);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(5); // HTTP 304 recovery -> resets backoff to 2s

        // Normal 2s cadence resumes after 304 recovery
        await tick(2000);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(6);
    });

    it('aborts in-flight request on unmount without setting loadFailed or showing a toast', async () => {
        let capturedSignal = null;
        let rejectRequest = null;
        api.getLibraryAudit.mockImplementation((signal) => {
            capturedSignal = signal;
            return new Promise((_resolve, reject) => {
                rejectRequest = reject;
            });
        });

        const { unmount } = render(
            <MemoryRouter>
                <LibraryTranslationCheck />
            </MemoryRouter>
        );

        await tick(0);
        expect(capturedSignal).toBeInstanceOf(AbortSignal);
        expect(capturedSignal.aborted).toBe(false);

        unmount();
        expect(capturedSignal.aborted).toBe(true);

        // Rejecting with CanceledError after unmount must not throw or trigger toasts
        await act(async () => {
            rejectRequest?.(Object.assign(new Error('canceled'), { name: 'CanceledError', code: 'ERR_CANCELED' }));
            await Promise.resolve();
        });
        expect(toastMock.error).not.toHaveBeenCalled();
        expect(toastMock.warning).not.toHaveBeenCalled();
    });

    it('clears cached ETag in startRun and stops polling once the run finishes', async () => {
        api.getLibraryAudit
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"library-audit-idle"' }, data: { status: 'idle', options: {}, progress: { done: 0, total: 0, project: null }, result: null, error: null } })
            .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"library-audit-v2"' }, data: doneState() });
        api.startLibraryAudit.mockResolvedValueOnce({ status: 200, data: runningState(0, 4, null) });

        render(
            <MemoryRouter>
                <LibraryTranslationCheck />
            </MemoryRouter>
        );

        await tick(0);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(1);

        // Idle state does not poll
        await tick(10000);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(1);

        // Click "Check library" -> startRun clears ETag and starts 2s polling
        await act(async () => {
            fireEvent.click(screen.getByRole('button', { name: /check library/i }));
        });
        expect(api.startLibraryAudit).toHaveBeenCalledTimes(1);

        await tick(2000);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(2);
        // ETag was cleared in startRun, so the first poll after starting sends null
        expect(api.getLibraryAudit.mock.calls[1][1]).toBeNull();
        expect(toastMock.success).toHaveBeenCalledTimes(1);

        // Once status is 'done', polling stops
        await tick(10000);
        expect(api.getLibraryAudit).toHaveBeenCalledTimes(2);
    });
});

describe('LibraryTranslationCheck result view', () => {
    const libraryOf = (projects, episodes) => ({
        ...doneState(),
        result: {
            totals: { projects, episodes_checked: projects * episodes },
            projects: Array.from({ length: projects }, (_, p) => ({
                project_name: `Show ${String(p + 1).padStart(3, '0')}`,
                repaired_lines: p === 0 ? 3 : 0,
                episodes: Array.from({ length: episodes }, (_e, e) => ({
                    episode_name: `S01E${String(e + 1).padStart(2, '0')}`,
                    dialogue: 2, signs: 1, broken: { mojibake: 1, mixed_script: 2 }, total_lines: 300, translated_lines: 297,
                })),
            })),
        },
    });

    const show = async (state) => {
        api.getLibraryAudit.mockReset();
        api.getLibraryAudit.mockResolvedValue({ status: 200, headers: {}, data: state });
        const view = render(<MemoryRouter><LibraryTranslationCheck /></MemoryRouter>);
        await screen.findByText(/^Projects with issues/);
        return view;
    };

    // By text: a query by role works out the name of each of 100 buttons.
    const group = (name) => screen.getByText(name).closest('button');

    it('toggling one of 100 projects renders that project only and scans nothing again', async () => {
        audit.brokenGroups = 0;
        await show(libraryOf(100, 20));
        expect(audit.brokenGroups).toBe(2000);   // once per row
        fireEvent.click(group('Show 001'));

        audit.brokenGroups = 0;
        audit.repairParts = 0;
        groupIcons.renders = 0;
        fireEvent.click(group('Show 002'));
        expect(group('Show 002')).toHaveAttribute('aria-expanded', 'true');
        expect(groupIcons.renders).toBe(1);
        expect(audit).toEqual({ brokenGroups: 0, repairParts: 0 });

        fireEvent.click(group('Show 002'));
        expect(group('Show 002')).toHaveAttribute('aria-expanded', 'false');
        expect(group('Show 001')).toHaveAttribute('aria-expanded', 'true');
    });

    it('mounts only the rows in view of long episode lists, as list items that know their place', async () => {
        const { container } = await show(libraryOf(5, 200));
        fireEvent.click(screen.getByRole('button', { name: 'Expand all' }));
        const lists = container.querySelectorAll('ul');
        expect(lists).toHaveLength(5);
        for (const list of lists) {
            expect(list.children.length).toBeGreaterThan(5);
            expect(list.children.length).toBeLessThan(30);
        }
        const first = lists[0].children[0];
        expect(first).toHaveTextContent('S01E01');
        expect(first).toHaveTextContent('3 untranslated');
        expect(first).toHaveTextContent('1 garbled encoding');
        expect(first).toHaveAttribute('aria-posinset', '1');
        expect(first).toHaveAttribute('aria-setsize', '200');

        const box = lists[0].parentElement;
        box.scrollTop = 3300;
        fireEvent.scroll(box);
        expect(lists[0]).toHaveTextContent('S01E101');
        expect(lists[0]).not.toHaveTextContent('S01E01 ');
        expect(lists[0].children.length).toBeLessThan(30);
    });

    it('renders short lists whole, opens a single project at once and keeps its repair summary', async () => {
        const { container } = await show(libraryOf(1, 10));
        expect(group('Show 001')).toHaveAttribute('aria-expanded', 'true');
        expect(container.querySelectorAll('ul > li')).toHaveLength(10);
        expect(container.querySelector('li')).not.toHaveAttribute('aria-posinset');
        expect(screen.getByText('Repaired 3 line(s)')).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Repair garbled text' })).toBeInTheDocument();

        fireEvent.click(group('Show 001'));
        expect(group('Show 001')).toHaveAttribute('aria-expanded', 'false');
    });
});
