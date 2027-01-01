// #610, #634: when a snapshot is idle, and when two of them say the same.
import { describe, it, expect } from 'vitest';
import { isRunnerBusy, snapshotsSemanticallyEqual } from '../context/activitySnapshot';

describe('isRunnerBusy', () => {
    it.each([
        [null, false],
        [{ running: false, status: 'running' }, false],
        [{ running: true, status: 'idle', lanes: [] }, false],
        [{ running: true, status: 'waiting', lanes: [{ lane: 1, task: null }, null] }, false],
        [{ running: true, status: 'waiting', lanes: [{ lane: 1, task: 't1' }] }, true],
        [{ running: true, status: 'running', lanes: [] }, true],
        [{ running: true, status: 'stopping' }, true],
        [{ running: true, status: 'something new' }, true],
    ])('%j -> %s', (runner, busy) => expect(isRunnerBusy(runner)).toBe(busy));
});

describe('snapshotsSemanticallyEqual', () => {
    const snap = (over = {}) => ({ ts: 1, jobs: [{ id: 1, logs: ['a'] }], runner: { status: 'idle', throughput: 1, eta_minutes: 2, lanes: [] }, ...over });

    it('ignores ts, runner throughput and ETA, key order and undefined keys', () => {
        const other = { runner: { lanes: [], eta_minutes: 9, throughput: 8, status: 'idle' }, jobs: [{ logs: ['a'], id: 1, x: undefined }], ts: 2 };
        expect(snapshotsSemanticallyEqual(snap(), other)).toBe(true);
        expect(snapshotsSemanticallyEqual(other, snap())).toBe(true);
    });

    it.each([
        ['a log line', { jobs: [{ id: 1, logs: ['b'] }] }],
        ['a new job', { jobs: [{ id: 1, logs: ['a'] }, { id: 2 }] }],
        ['the runner status', { runner: { status: 'running', lanes: [] } }],
        ['a new key', { paused: true }],
        ['a throughput that is not the runner\'s', { jobs: [{ id: 1, logs: ['a'], throughput: 5 }] }],
        ['null instead of a list', { jobs: null }],
    ])('notices %s', (_name, over) => {
        expect(snapshotsSemanticallyEqual(snap(), snap(over))).toBe(false);
        expect(snapshotsSemanticallyEqual(snap(over), snap())).toBe(false);
    });
});
