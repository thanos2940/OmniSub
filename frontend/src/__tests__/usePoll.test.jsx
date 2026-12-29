import { renderHook, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { usePoll } from '../hooks/usePoll';

const fire = (type) => window.dispatchEvent(new CustomEvent('omnisub:event', { detail: { type } }));

const setHidden = (hidden) => {
    Object.defineProperty(document, 'hidden', { value: hidden, configurable: true });
    document.dispatchEvent(new Event('visibilitychange'));
};

describe('usePoll', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
    });
    afterEach(() => {
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        vi.useRealTimers();
    });

    it('runs at once, then on the interval, and never overlaps itself', async () => {
        let release = null;
        const fn = vi.fn(() => new Promise(resolve => { release = resolve; }));
        renderHook(() => usePoll(fn, { intervalMs: 1000 }));
        expect(fn).toHaveBeenCalledTimes(1);

        // The first call is still in flight: ticks are skipped, not stacked.
        await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
        expect(fn).toHaveBeenCalledTimes(1);

        await act(async () => { release(); await vi.advanceTimersByTimeAsync(0); });
        await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
        expect(fn).toHaveBeenCalledTimes(2);
    });

    it('refreshes on a listed event, throttled to one call per second', async () => {
        const fn = vi.fn(() => Promise.resolve());
        renderHook(() => usePoll(fn, { intervalMs: 60000, refreshOn: ['queue_updated'] }));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        expect(fn).toHaveBeenCalledTimes(1);

        await act(async () => {
            for (let i = 0; i < 5; i++) fire('queue_updated');
            fire('something_else');
            await vi.advanceTimersByTimeAsync(0);
        });
        expect(fn).toHaveBeenCalledTimes(2); // one immediate call for the burst

        await act(async () => { await vi.advanceTimersByTimeAsync(1100); });
        expect(fn).toHaveBeenCalledTimes(3); // and one trailing call, coalescing the rest

        await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
        expect(fn).toHaveBeenCalledTimes(3); // nothing more until the next interval
    });

    it('backs off after errors and resumes at once when the tab becomes visible', async () => {
        const fn = vi.fn(() => Promise.reject(new Error('down')));
        renderHook(() => usePoll(fn, { intervalMs: 1000 }));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        expect(fn).toHaveBeenCalledTimes(1);
        await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
        expect(fn).toHaveBeenCalledTimes(1); // first retry waits 2 s, not 1
        await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
        expect(fn).toHaveBeenCalledTimes(2);
        await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
        expect(fn).toHaveBeenCalledTimes(2); // second retry waits 4 s

        await act(async () => {
            document.dispatchEvent(new Event('visibilitychange'));
            await vi.advanceTimersByTimeAsync(0);
        });
        expect(fn).toHaveBeenCalledTimes(3);
    });

    it('stops and aborts on unmount', async () => {
        const seen = [];
        const fn = vi.fn(({ signal }) => { seen.push(signal); return Promise.resolve(); });
        const { unmount } = renderHook(() => usePoll(fn, { intervalMs: 1000 }));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        unmount();
        await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
        expect(fn).toHaveBeenCalledTimes(1);
        expect(seen[0]).toBeDefined();
    });

    it('cancels armed visible timers and produces 0 requests while hidden', async () => {
        const fn = vi.fn(() => Promise.resolve());
        renderHook(() => usePoll(fn, { intervalMs: 1000, refreshOn: ['queue_updated'] }));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        expect(fn).toHaveBeenCalledTimes(1);

        // Hide the tab while the 1 s timer is armed
        act(() => { setHidden(true); });
        await act(async () => { await vi.advanceTimersByTimeAsync(300000); });
        expect(fn).toHaveBeenCalledTimes(1);

        // Events while hidden also do not fire periodic/background HTTP requests
        act(() => { fire('queue_updated'); });
        await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
        expect(fn).toHaveBeenCalledTimes(1);
    });

    it('triggers exactly one immediate refresh on visibility resume and resumes normal polling', async () => {
        const fn = vi.fn(() => Promise.resolve());
        renderHook(() => usePoll(fn, { intervalMs: 2000 }));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        expect(fn).toHaveBeenCalledTimes(1);

        act(() => { setHidden(true); });
        await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
        expect(fn).toHaveBeenCalledTimes(1);

        // Returning to visible triggers exactly one immediate refresh
        await act(async () => {
            setHidden(false);
            await vi.advanceTimersByTimeAsync(0);
        });
        expect(fn).toHaveBeenCalledTimes(2);

        // Normal 2 s polling resumes
        await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
        expect(fn).toHaveBeenCalledTimes(3);
    });

    it('supports intervalMs: null to keep omnisub:event listeners active without periodic ticks', async () => {
        const fn = vi.fn(() => Promise.resolve());
        renderHook(() => usePoll(fn, { intervalMs: null, refreshOn: ['queue_updated'] }));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        expect(fn).toHaveBeenCalledTimes(1);

        await act(async () => { await vi.advanceTimersByTimeAsync(120000); });
        expect(fn).toHaveBeenCalledTimes(1);

        await act(async () => {
            fire('queue_updated');
            await vi.advanceTimersByTimeAsync(0);
        });
        expect(fn).toHaveBeenCalledTimes(2);

        await act(async () => { await vi.advanceTimersByTimeAsync(120000); });
        expect(fn).toHaveBeenCalledTimes(2);
    });

    it('does not refetch on visibility resume when intervalMs is null and refreshOn is empty', async () => {
        const fn = vi.fn(() => Promise.resolve());
        renderHook(() => usePoll(fn, { intervalMs: null }));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        expect(fn).toHaveBeenCalledTimes(1);

        for (let i = 0; i < 3; i++) {
            act(() => { setHidden(true); });
            await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
            await act(async () => {
                setHidden(false);
                await vi.advanceTimersByTimeAsync(0);
            });
        }
        expect(fn).toHaveBeenCalledTimes(1);
    });

    it('still catches up on visibility resume when intervalMs is null but refreshOn is non-empty', async () => {
        const fn = vi.fn(() => Promise.resolve());
        renderHook(() => usePoll(fn, { intervalMs: null, refreshOn: ['queue_updated'] }));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        expect(fn).toHaveBeenCalledTimes(1);

        act(() => { setHidden(true); });
        act(() => { fire('queue_updated'); });
        await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
        expect(fn).toHaveBeenCalledTimes(1);

        await act(async () => {
            setHidden(false);
            await vi.advanceTimersByTimeAsync(0);
        });
        expect(fn).toHaveBeenCalledTimes(2);
    });

    it('performs deferred initial fetch once on first visibility resume when mounted while hidden', async () => {
        Object.defineProperty(document, 'hidden', { value: true, configurable: true });
        const fn = vi.fn(() => Promise.resolve());
        renderHook(() => usePoll(fn, { intervalMs: null }));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        expect(fn).toHaveBeenCalledTimes(0);

        // First reveal triggers the deferred initial fetch
        await act(async () => {
            setHidden(false);
            await vi.advanceTimersByTimeAsync(0);
        });
        expect(fn).toHaveBeenCalledTimes(1);

        // Subsequent tab switches stay silent
        act(() => { setHidden(true); });
        await act(async () => {
            setHidden(false);
            await vi.advanceTimersByTimeAsync(0);
        });
        expect(fn).toHaveBeenCalledTimes(1);
    });

    it('reschedules or cancels timers immediately when intervalMs changes', async () => {
        const fn = vi.fn(() => Promise.resolve());
        const { rerender } = renderHook(
            ({ intervalMs }) => usePoll(fn, { intervalMs }),
            { initialProps: { intervalMs: 60000 } },
        );
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        expect(fn).toHaveBeenCalledTimes(1);

        // Switching from 60s to 5s immediately cancels the 60s timer and arms a 5s timer
        rerender({ intervalMs: 5000 });
        await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
        expect(fn).toHaveBeenCalledTimes(2);

        // Switching to null cancels the armed 5s timer
        rerender({ intervalMs: null });
        await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
        expect(fn).toHaveBeenCalledTimes(2);
    });

    it('drops non-matching events via eventFilter before arming the 1s throttle timer', async () => {
        const fn = vi.fn(() => Promise.resolve());
        const eventFilter = vi.fn((detail) => detail?.data?.project_name === 'ShowA');
        renderHook(() => usePoll(fn, {
            intervalMs: 60000,
            refreshOn: ['job_updated'],
            eventFilter,
        }));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        expect(fn).toHaveBeenCalledTimes(1);

        // Non-matching events neither poll nor arm the 1000ms throttle timer.
        await act(async () => {
            window.dispatchEvent(new CustomEvent('omnisub:event', {
                detail: { type: 'job_updated', data: { project_name: 'ShowB' } },
            }));
            await vi.advanceTimersByTimeAsync(0);
        });
        expect(eventFilter).toHaveBeenCalledTimes(1);
        expect(fn).toHaveBeenCalledTimes(1);

        // A matching event right after (within 1000ms) fires immediately without waiting on a throttle timer.
        await act(async () => {
            window.dispatchEvent(new CustomEvent('omnisub:event', {
                detail: { type: 'job_updated', data: { project_name: 'ShowA' } },
            }));
            await vi.advanceTimersByTimeAsync(0);
        });
        expect(fn).toHaveBeenCalledTimes(2);
    });

    it('aborts in-flight requests, clears pending timers, and polls immediately when resetKey changes', async () => {
        const signals = [];
        let releaseFirst = null;
        const fn = vi.fn(({ signal }) => {
            signals.push(signal);
            if (signals.length === 1) {
                return new Promise(resolve => { releaseFirst = resolve; });
            }
            return Promise.resolve();
        });

        const { rerender } = renderHook(
            ({ resetKey }) => usePoll(fn, { intervalMs: 60000, refreshOn: ['queue_updated'], resetKey }),
            { initialProps: { resetKey: 'ShowA' } },
        );
        expect(fn).toHaveBeenCalledTimes(1);
        expect(signals[0].aborted).toBe(false);

        // Changing resetKey while the first call is still in flight aborts it and starts a new poll immediately.
        rerender({ resetKey: 'ShowB' });
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });

        expect(signals[0].aborted).toBe(true);
        expect(fn).toHaveBeenCalledTimes(2);
        expect(signals[1].aborted).toBe(false);

        // Late resolution of the superseded first call must not trigger extra polls.
        await act(async () => {
            releaseFirst?.();
            await vi.advanceTimersByTimeAsync(1000);
        });
        expect(fn).toHaveBeenCalledTimes(2);
    });
});
