import { StrictMode } from 'react';
import { render, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import WaitingCountdown from '../components/autopilot/WaitingCountdown';

const NOW = new Date('2026-12-30T10:00:00Z').getTime();
const at = (seconds) => new Date(NOW + seconds * 1000).toISOString();

const tick = (ms) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const setHidden = (hidden) => act(() => {
    Object.defineProperty(document, 'hidden', { value: hidden, configurable: true });
    document.dispatchEvent(new Event('visibilitychange'));
});

describe('WaitingCountdown shared clock', () => {
    let add;
    let remove;
    const visibilityListeners = () => [add, remove]
        .map(spy => spy.mock.calls.filter(([type]) => type === 'visibilitychange').length)
        .reduce((added, removed) => added - removed);

    beforeEach(() => {
        vi.useFakeTimers();
        vi.setSystemTime(NOW);
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        add = vi.spyOn(document, 'addEventListener');
        remove = vi.spyOn(document, 'removeEventListener');
    });

    afterEach(() => {
        vi.restoreAllMocks();
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        vi.useRealTimers();
    });

    const page = (due) => (
        <>
            {Array.from({ length: 25 }, (_, i) => <WaitingCountdown key={i} dueAt={due} />)}
            <WaitingCountdown dueAt={due} variant="drawer" />
        </>
    );

    it('runs one interval for 25 rows and the drawer, none while hidden, and catches up on return', async () => {
        const { container } = render(page(at(120)));
        expect(vi.getTimerCount()).toBe(1);
        expect(container).toHaveTextContent('checks in 2:00');
        await tick(1000);
        expect(container.textContent.match(/checks in 1:59/g)).toHaveLength(25);
        expect(container).toHaveTextContent('(in 1:59)');

        setHidden(true);
        expect(vi.getTimerCount()).toBe(0);
        await tick(30000);
        expect(container).toHaveTextContent('checks in 1:59');

        setHidden(false);
        expect(container).toHaveTextContent('checks in 1:29');
        expect(vi.getTimerCount()).toBe(1);
    });

    it('stops the clock once everything is due, also when that happened while hidden', async () => {
        const { container, unmount } = render(page(at(3)));
        await tick(3000);
        expect(container.textContent.match(/checks any moment/g)).toHaveLength(25);
        expect(container).toHaveTextContent('(in now)');
        expect(vi.getTimerCount()).toBe(0);
        expect(visibilityListeners()).toBe(0);
        unmount();

        const later = render(<WaitingCountdown dueAt={at(10)} />);
        setHidden(true);
        await tick(60000);
        setHidden(false);
        expect(later.container).toHaveTextContent('checks any moment');
        expect(vi.getTimerCount()).toBe(0);
        expect(visibilityListeners()).toBe(0);
    });

    it('counts from the present moment when the item is rescheduled', async () => {
        const { container, rerender } = render(<WaitingCountdown dueAt={at(1)} />);
        await tick(60000);
        expect(container).toHaveTextContent('checks any moment');
        rerender(<WaitingCountdown dueAt={at(90)} />);
        expect(container).toHaveTextContent('checks in 0:30');
        await tick(1000);
        expect(container).toHaveTextContent('checks in 0:29');
    });

    it('never subscribes without a usable time, and leaves nothing behind after StrictMode and unmount', () => {
        const empty = render(<><WaitingCountdown dueAt={null} /><WaitingCountdown dueAt="soon" /></>);
        expect(empty.container).toBeEmptyDOMElement();
        expect(vi.getTimerCount()).toBe(0);

        const strict = render(<StrictMode>{page(at(60))}</StrictMode>);
        expect(vi.getTimerCount()).toBe(1);
        expect(visibilityListeners()).toBe(1);
        strict.unmount();
        expect(vi.getTimerCount()).toBe(0);
        expect(visibilityListeners()).toBe(0);
    });
});
