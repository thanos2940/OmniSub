import { Profiler } from 'react';
import { render, screen, fireEvent, act, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

// The top-bar pill and the runner panel under the real JobProvider, while a background job that has nothing to do with
// them reports progress every 5 s.
vi.mock('../api', () => ({
    api: {
        getActivity: vi.fn(), getAgentRunner: vi.fn(), getJob: vi.fn(),
        getEvents: vi.fn(async () => ({ data: { events: [], latest_id: 0 } })),
    },
}));
const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));

import { api } from '../api';
import { JobProvider } from '../context/JobContext';
import ActivityIndicator from '../components/activity/ActivityIndicator';
import AgentRunnerPanel from '../components/queue/AgentRunnerPanel';

const tick = (ms) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

const runner = {
    status: 'running', running: true, paused: false, message: 'Translating', config: { engine: 'antigravity' },
    lanes: [{ lane: 1, task: 't1', project: 'Harbour', episode: 'S01E02', state: 'translating' }],
};
let snap;
let polls;
let commits;
const setSnapshot = (over) => { snap = { ...snap, ...over }; };

const mount = async (children) => {
    render(
        <MemoryRouter>
            <JobProvider>
                <Profiler id="view" onRender={() => { commits += 1; }}>{children}</Profiler>
            </JobProvider>
        </MemoryRouter>,
    );
    await tick(0);
};

const logLines = (count, from = 1) => Array.from({ length: count }, (_, i) => ({
    seq: from + i, t: '10:00:00', level: 'info', text: `line ${from + i}`,
}));

beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', undefined);
    localStorage.clear();
    vi.clearAllMocks();
    commits = 0;
    polls = 0;
    snap = {
        runner, queue: [], worker: { paused: false }, translation_engine: 'agent', engines: { second_engine: 'off', engines: {} },
        summary: { pending: 3, running: 1, completed_today: 5, failed: 0 },
    };
    api.getActivity.mockImplementation(async () => {
        polls += 1;
        // Parsed anew each time, like a real answer: nothing keeps its identity.
        return { status: 200, headers: {}, data: structuredClone({
            ts: polls,
            jobs: [{ id: 'arr_sync_1', type: 'arr_sync', status: 'running', progress: polls, message: `Reading ${polls}`, logs: ['first'] }],
            ...snap,
        }) };
    });
});

afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
});

describe('ActivityIndicator', () => {
    it('renders nothing over 20 job ticks while closed, and at once when the pill itself changes', async () => {
        await mount(<ActivityIndicator />);
        const pill = screen.getByRole('button', { name: /show what is running/i });
        expect(pill).toHaveTextContent('agy · translating 1');
        expect(pill).toHaveTextContent('+1');

        commits = 0;
        const before = polls;
        await tick(100000);
        expect(polls - before).toBe(20);
        expect(commits).toBe(0);

        setSnapshot({ runner: { ...runner, paused: true } });
        await tick(5000);
        expect(pill).toHaveTextContent('paused');
        expect(commits).toBe(1);
    });

    it('follows the work while open, and an open log outlives the panel', async () => {
        api.getJob.mockResolvedValue({ data: { logs: ['first', 'second'] } });
        await mount(<ActivityIndicator />);
        const pill = screen.getByRole('button', { name: /show what is running/i });
        fireEvent.click(pill);
        const panel = screen.getByRole('dialog', { name: 'What is running' });
        expect(panel).toHaveTextContent(`Reading ${polls}`);
        expect(panel).toHaveTextContent('3 waiting in the queue · 5 done today');
        await tick(5000);
        expect(panel).toHaveTextContent(`Reading ${polls}`);

        fireEvent.click(within(panel).getByRole('button', { name: /log/i }));
        await tick(0);
        const log = screen.getByRole('dialog', { name: /^Log:/ });
        expect(log).toHaveTextContent('second');
        fireEvent.click(pill);
        expect(screen.queryByRole('dialog', { name: 'What is running' })).not.toBeInTheDocument();
        expect(log).toBeInTheDocument();
        expect(log).toHaveTextContent('second');
    });
});

describe('AgentRunnerPanel', () => {
    const answer = (log) => ({ status: 200, headers: { etag: 'W/"r1"' }, data: { ...runner, log, log_seq: log.at(-1)?.seq || 0 } });
    const props = { queuePaused: false, onTogglePause: vi.fn(), toast };

    it('neither renders nor copies the log over 20 job ticks, with the log open and answering 304', async () => {
        api.getAgentRunner.mockResolvedValueOnce(answer(logLines(400))).mockResolvedValue({ status: 304, headers: {}, data: '' });
        await mount(<AgentRunnerPanel {...props} />);
        fireEvent.click(screen.getByRole('button', { name: 'Show log (400)' }));
        await tick(0);

        const reverse = vi.spyOn(Array.prototype, 'reverse');
        commits = 0;
        const before = polls;
        await tick(100000);
        const reversed = reverse.mock.calls.length;
        reverse.mockRestore();
        expect(polls - before).toBe(20);
        expect(commits).toBe(0);
        expect(reversed).toBe(0);
    });

    it('mounts only the log lines in view, with their time, and follows the end once scrolled there', async () => {
        api.getAgentRunner.mockResolvedValueOnce(answer(logLines(400))).mockResolvedValueOnce({ status: 304, headers: {}, data: '' });
        await mount(<AgentRunnerPanel {...props} />);
        fireEvent.click(screen.getByRole('button', { name: 'Show log (400)' }));
        await tick(0);
        const box = screen.getByRole('log');
        const rows = box.querySelectorAll('[data-log-line]');
        expect(rows.length).toBeGreaterThan(5);
        expect(rows.length).toBeLessThan(60);
        expect(rows[0]).toHaveTextContent('10:00:00 line 1');
        expect(rows[0]).toHaveClass('text-gray-300');
        expect(rows[0].querySelector('span')).toHaveClass('text-gray-400');

        let height = 8000;
        Object.defineProperty(box, 'scrollHeight', { configurable: true, get: () => height });
        Object.defineProperty(box, 'clientHeight', { configurable: true, value: 240 });
        const more = async (from) => {
            height += 400;   // a burst taller than the "near the end" margin
            api.getAgentRunner.mockResolvedValueOnce(answer(logLines(20, from)));
            await tick(3000);
        };
        box.scrollTop = 1000;
        fireEvent.scroll(box);
        await more(401);
        expect(box.scrollTop).toBe(1000);   // reading further up: left alone

        box.scrollTop = height - 240;
        fireEvent.scroll(box);
        await more(421);
        expect(box.scrollTop).toBe(height);
    });

    it('shows the last error until something goes right after it', async () => {
        const entry = (seq, level, text) => ({ seq, t: '10:00:00', level, text });
        api.getAgentRunner
            .mockResolvedValueOnce(answer([entry(1, 'ok', 'fine'), entry(2, 'error', 'agy broke'), entry(3, 'info', 'trying')]))
            .mockResolvedValueOnce(answer([entry(4, 'ok', 'submitted')]));
        await mount(<AgentRunnerPanel {...props} />);
        expect(screen.getByText(/Last error: agy broke/)).toBeInTheDocument();
        act(() => { window.dispatchEvent(new CustomEvent('omnisub:event', { detail: { type: 'agent_runner_log', level: 'ok' } })); });
        await tick(0);
        expect(screen.queryByText(/Last error/)).not.toBeInTheDocument();
    });
});
