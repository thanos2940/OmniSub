import { Profiler } from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));

vi.mock('../api', () => ({
    api: {
        getSystemLogList: vi.fn(),
        getSystemLog: vi.fn(),
    },
    saveBlob: vi.fn(),
}));

import { api } from '../api';
import LogsPanel from '../components/system/LogsPanel';

const tick = async (ms = 0) => {
    await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
    });
};

const LOG_LIST = [
    { name: 'ombisub', file: 'ombisub.log', size: 120, modified: '2026-12-17T00:00:00Z' },
    { name: 'agent_runner', file: 'agent_runner.log', size: 80, modified: '2026-12-17T00:00:00Z' },
];

const logResponse = (name, lines, etag) => ({
    status: 200,
    headers: { etag },
    data: { name, path: `/logs/${name}.log`, lines, size: 120, modified: '2026-12-17T00:00:00Z' },
});

describe('LogsPanel polling with usePoll and ETag', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        toast.success.mockClear();
        toast.error.mockClear();
        toast.info.mockClear();
        api.getSystemLogList.mockReset();
        api.getSystemLog.mockReset();
        api.getSystemLogList.mockResolvedValue({ data: { logs: LOG_LIST } });
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
    });

    afterEach(() => {
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        vi.useRealTimers();
    });

    it('forwards If-None-Match ETag on auto-refresh and performs zero re-renders on HTTP 304', async () => {
        api.getSystemLog
            .mockResolvedValueOnce(logResponse('ombisub', ['line 1', 'line 2'], 'W/"log-1"'))
            .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"log-1"' }, data: '' })
            .mockResolvedValueOnce(logResponse('ombisub', ['line 1', 'line 2', 'line 3'], 'W/"log-2"'));

        let commitCount = 0;
        render(
            <Profiler id="logs" onRender={() => { commitCount += 1; }}>
                <LogsPanel />
            </Profiler>
        );

        await tick(0);
        expect(api.getSystemLog).toHaveBeenCalledTimes(1);
        expect(api.getSystemLog.mock.calls[0][0]).toBe('ombisub');
        expect(api.getSystemLog.mock.calls[0][1]).toBe(500);
        expect(api.getSystemLog.mock.calls[0][2]).toBeInstanceOf(AbortSignal);
        expect(api.getSystemLog.mock.calls[0][3]).toBeNull();
        expect(screen.getByText('line 1')).toBeTruthy();

        // Enable auto-refresh (5s interval).
        fireEvent.click(screen.getByRole('switch', { name: /refresh every 5 seconds/i }));
        const commitsBefore304 = commitCount;

        // First 5s poll sends W/"log-1" and receives 304 -> zero state updates / zero re-renders.
        await tick(5000);
        expect(api.getSystemLog).toHaveBeenCalledTimes(2);
        expect(api.getSystemLog.mock.calls[1][3]).toBe('W/"log-1"');
        expect(commitCount).toBe(commitsBefore304);
        expect(screen.getByText('line 1')).toBeTruthy();

        // Next 5s poll returns 200 with new lines -> UI updates and stores new ETag.
        await tick(5000);
        expect(api.getSystemLog).toHaveBeenCalledTimes(3);
        expect(api.getSystemLog.mock.calls[2][3]).toBe('W/"log-1"');
        expect(screen.getByText('line 3')).toBeTruthy();
    });

    it('cancels in-flight requests and resets ETag when switching logs or line counts', async () => {
        const signals = [];
        let resolveFirst;

        api.getSystemLog
            .mockImplementationOnce((_name, _lines, signal) => {
                signals.push(signal);
                return new Promise((resolve, reject) => {
                    resolveFirst = resolve;
                    signal?.addEventListener('abort', () => {
                        reject(Object.assign(new Error('canceled'), { code: 'ERR_CANCELED', name: 'CanceledError' }));
                    });
                });
            })
            .mockImplementationOnce((name, _lines, signal) => {
                signals.push(signal);
                return Promise.resolve(logResponse(name, ['runner line'], 'W/"runner-1"'));
            })
            .mockImplementationOnce((name, _lines, signal) => {
                signals.push(signal);
                return Promise.resolve(logResponse(name, ['runner 2000'], 'W/"runner-2000"'));
            });

        render(<LogsPanel />);
        await tick(0);
        expect(api.getSystemLog).toHaveBeenCalledTimes(1);
        expect(signals[0].aborted).toBe(false);

        // Switch log while first request is still in flight.
        fireEvent.change(screen.getByLabelText('Log'), { target: { value: 'agent_runner' } });
        expect(signals[0].aborted).toBe(true);

        // Let the coalesced follow-up run.
        await tick(0);
        expect(api.getSystemLog).toHaveBeenCalledTimes(2);
        expect(api.getSystemLog.mock.calls[1][0]).toBe('agent_runner');
        expect(api.getSystemLog.mock.calls[1][3]).toBeNull();
        expect(screen.getByText('runner line')).toBeTruthy();
        expect(toast.error).not.toHaveBeenCalled();

        // Changing line count also resets ETag to null and fetches immediately.
        fireEvent.change(screen.getByLabelText('Last lines'), { target: { value: '2000' } });
        await tick(0);
        expect(api.getSystemLog).toHaveBeenCalledTimes(3);
        expect(api.getSystemLog.mock.calls[2][0]).toBe('agent_runner');
        expect(api.getSystemLog.mock.calls[2][1]).toBe(2000);
        expect(api.getSystemLog.mock.calls[2][3]).toBeNull();
        expect(screen.getByText('runner 2000')).toBeTruthy();

        // Guard against unused var
        expect(typeof resolveFirst).toBe('function');
    });

    it('applies 2x error backoff via usePoll and recovers cleanly', async () => {
        api.getSystemLog
            .mockResolvedValueOnce(logResponse('ombisub', ['initial'], 'W/"ok-1"'))
            .mockRejectedValueOnce(new Error('boom 1'))
            .mockRejectedValueOnce(new Error('boom 2'))
            .mockResolvedValueOnce(logResponse('ombisub', ['recovered'], 'W/"ok-2"'));

        render(<LogsPanel />);
        await tick(0);
        expect(screen.getByText('initial')).toBeTruthy();

        fireEvent.click(screen.getByRole('switch', { name: /refresh every 5 seconds/i }));

        // 5s: first error -> backs off to 10s (5000 * 2^1)
        await tick(5000);
        expect(api.getSystemLog).toHaveBeenCalledTimes(2);
        expect(screen.getByText(/Could not load the log: boom 1/)).toBeTruthy();
        expect(toast.error).toHaveBeenCalledTimes(1);

        // At +5s (total 10s since enable), must NOT have retried yet.
        await tick(5000);
        expect(api.getSystemLog).toHaveBeenCalledTimes(2);

        // At +10s after first error: second error -> backs off to 20s (5000 * 2^2)
        await tick(5000);
        expect(api.getSystemLog).toHaveBeenCalledTimes(3);
        // ETag was cleared on error so retry sends null.
        expect(api.getSystemLog.mock.calls[2][3]).toBeNull();
        // Suppresses repeated background error toasts.
        expect(toast.error).toHaveBeenCalledTimes(1);

        // At +15s after second error, still waiting for 20s backoff.
        await tick(15000);
        expect(api.getSystemLog).toHaveBeenCalledTimes(3);

        // At +20s after second error, recovers and clears inline error.
        await tick(5000);
        expect(api.getSystemLog).toHaveBeenCalledTimes(4);
        expect(screen.getByText('recovered')).toBeTruthy();
        expect(screen.queryByText(/Could not load the log/)).toBeNull();
    });

    it('pauses polling while the tab is hidden and catches up on visibilitychange', async () => {
        api.getSystemLog
            .mockResolvedValueOnce(logResponse('ombisub', ['before hide'], 'W/"h-1"'))
            .mockResolvedValueOnce(logResponse('ombisub', ['after visible'], 'W/"h-2"'));

        render(<LogsPanel />);
        await tick(0);
        expect(api.getSystemLog).toHaveBeenCalledTimes(1);

        fireEvent.click(screen.getByRole('switch', { name: /refresh every 5 seconds/i }));

        // Hide the tab.
        Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        act(() => {
            document.dispatchEvent(new Event('visibilitychange'));
        });

        await tick(30000);
        expect(api.getSystemLog).toHaveBeenCalledTimes(1);

        // Become visible again -> immediate catch-up poll with cached ETag.
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        await act(async () => {
            document.dispatchEvent(new Event('visibilitychange'));
            await Promise.resolve();
        });
        expect(api.getSystemLog).toHaveBeenCalledTimes(2);
        expect(api.getSystemLog.mock.calls[1][3]).toBe('W/"h-1"');
        expect(screen.getByText('after visible')).toBeTruthy();
    });

    it('preserves 404 missing-log handling and wires the Refresh button to poller refresh()', async () => {
        api.getSystemLog
            .mockRejectedValueOnce({ response: { status: 404, data: { detail: 'not written' } } })
            .mockResolvedValueOnce(logResponse('ombisub', ['now written'], 'W/"w-1"'));

        render(<LogsPanel />);
        await tick(0);
        expect(screen.getByText(/This log has not been written yet/i)).toBeTruthy();
        expect(toast.error).not.toHaveBeenCalled();

        fireEvent.click(screen.getByRole('button', { name: /refresh/i }));
        await tick(0);
        expect(api.getSystemLog).toHaveBeenCalledTimes(2);
        expect(screen.getByText('now written')).toBeTruthy();
    });
});
