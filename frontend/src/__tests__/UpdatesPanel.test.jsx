import { render, screen, fireEvent, waitFor, within, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

// The Updates panel with an update that waits for the work in progress: the panel says what it waits for
// and offers Cancel, and Install pressed during work answers "deferred" instead of failing. API mocked.

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../api', () => ({
    api: {
        getUpdateStatus: vi.fn(),
        checkForUpdates: vi.fn(),
        applyUpdate: vi.fn(),
        cancelPendingUpdate: vi.fn(),
        getSystemStatus: vi.fn(() => Promise.resolve({ data: { started_at: 1 } })),
        setAutoUpdateConfig: vi.fn(() => Promise.resolve({ data: {} })),
    },
}));

import { api } from '../api';
import UpdatesPanel from '../components/system/UpdatesPanel';

const pendingUpdate = (over = {}) => ({
    state: 'holding', source: 'GitHub push abcdef1', commit: 'abcdef1', requested_at: '2026-10-31T12:00:00+00:00',
    holding: true, holding_since: '2026-10-31T12:10:00+00:00', hold_at: null, hold_lifted: false,
    busy: ['Harbour Lights S01E02 (agy runner)'], attempts: 0, next_try: null, last_result: null, cancellable: true,
    message: 'Waiting for the work in hand to finish (Harbour Lights S01E02 (agy runner)). No new work starts until the update is installed and Omnisub has restarted.',
    ...over,
});

const status = (over = {}) => ({
    checked: true, channel: 'main', update_available: true, behind: 2, ahead: 0,
    commits: [{ hash: 'abcdef1', message: 'New things' }], current_commit: '1111111', current_commit_full: '1111111aaaa',
    latest_commit: 'abcdef1', installed_release: { tag_name: 'untagged' }, auto_update_enabled: true,
    auto_update_interval_hours: 6, update_channel: 'auto', pending_update: null, last_deferred_update: null,
    ...over,
});

beforeEach(() => {
    vi.clearAllMocks();
});

describe('UpdatesPanel and a waiting update', () => {
    it('shows what the update waits for, and Cancel lifts it', async () => {
        // The update waits until Cancel is pressed, however often the panel reads the status meanwhile.
        let pending = pendingUpdate();
        api.getUpdateStatus.mockImplementation(() => Promise.resolve({ data: status({ pending_update: pending }) }));
        api.cancelPendingUpdate.mockImplementation(() => {
            pending = null;
            return Promise.resolve({ data: { cancelled: true, message: 'The waiting update was cancelled; new work goes on as usual.' } });
        });
        render(<UpdatesPanel />);

        expect(await screen.findByText(/Update waiting: no new work starts/)).toBeInTheDocument();
        expect(await screen.findByText(/Harbour Lights S01E02 \(agy runner\)/)).toBeInTheDocument();
        fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }));
        await waitFor(() => expect(api.cancelPendingUpdate).toHaveBeenCalledTimes(1));
        await waitFor(() => expect(screen.queryByText(/Update waiting/)).not.toBeInTheDocument());
        expect(toast.info).toHaveBeenCalledWith('The waiting update was cancelled; new work goes on as usual.');
    });

    it('offers no Cancel once the install has begun', async () => {
        api.getUpdateStatus.mockResolvedValue({ data: status({ pending_update: pendingUpdate({ state: 'installing', cancellable: false, message: 'Installing the update now.' }) }) });
        render(<UpdatesPanel />);
        expect(await screen.findByText(/Installing the update \(/)).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Cancel' })).not.toBeInTheDocument();
    });

    it('Install pressed during work shows the update as waiting instead of an error', async () => {
        // The first status has nothing waiting; once Install was pressed the server reports the waiting update.
        api.getUpdateStatus.mockResolvedValueOnce({ data: status() })
            .mockResolvedValue({ data: status({ pending_update: pendingUpdate({ source: 'Install button' }) }) });
        api.applyUpdate.mockResolvedValue({ data: { status: 'deferred', message: 'Waiting for the work in hand to finish.', pending_update: pendingUpdate({ source: 'Install button' }) } });
        render(<UpdatesPanel />);
        fireEvent.click(await screen.findByRole('button', { name: /Install and restart/ }));
        const dialog = await screen.findByRole('dialog', { name: 'Install the update?' });
        expect(within(dialog).getByText(/no new work starts and the update goes in once they are finished/)).toBeInTheDocument();
        fireEvent.click(within(dialog).getByRole('button', { name: 'Install and restart' }));
        await waitFor(() => expect(api.applyUpdate).toHaveBeenCalledWith(false));
        expect(await screen.findByText(/Update waiting: no new work starts \(Install button/)).toBeInTheDocument();
        expect(toast.info).toHaveBeenCalledWith('Waiting for the work in hand to finish.');
        expect(toast.error).not.toHaveBeenCalled();
    });

    it('says why the last waiting update was not installed', async () => {
        api.getUpdateStatus.mockResolvedValue({ data: status({ last_deferred_update: {
            status: 'local_changes', message: '2 file(s) have uncommitted changes that an update would erase.',
            source: 'GitHub push abcdef1', requested_at: '2026-10-31T12:00:00+00:00', ended_at: '2026-10-31T12:20:00+00:00' } }) });
        render(<UpdatesPanel />);
        expect(await screen.findByText(/was not installed/)).toBeInTheDocument();
        expect(screen.getByText(/uncommitted changes/)).toBeInTheDocument();
    });

    it('followPending forwards ETag, skips state update on 304, refreshes on 200, and resets ETag on cancelPending', async () => {
        vi.useFakeTimers();
        try {
            const p1 = pendingUpdate({ message: 'Waiting on episode 1.' });
            const p2 = pendingUpdate({ message: 'Waiting on episode 2.' });
            api.getUpdateStatus
                // Initial load(false)
                .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"up-1"' }, data: status({ pending_update: p1 }) })
                // First followPending immediate poll -> sends W/"up-1", gets 304
                .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"up-1"' }, data: '' })
                // Next followPending poll at +10s -> sends W/"up-1", gets 200 with W/"up-2"
                .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"up-2"' }, data: status({ pending_update: p2 }) })
                // Next followPending poll at +10s -> sends W/"up-2", gets 304
                .mockResolvedValueOnce({ status: 304, headers: { etag: 'W/"up-2"' }, data: '' })
                // load(false) triggered by cancelPending -> called without ETag
                .mockResolvedValueOnce({ status: 200, headers: { etag: 'W/"up-3"' }, data: status({ pending_update: null }) });
            api.cancelPendingUpdate.mockResolvedValueOnce({
                data: { cancelled: true, message: 'Cancelled.' },
            });

            render(<UpdatesPanel />);

            // Initial load resolves and starts followPending poll
            await act(async () => { await vi.advanceTimersByTimeAsync(0); });
            expect(screen.getByText('Waiting on episode 1.')).toBeInTheDocument();
            expect(api.getUpdateStatus).toHaveBeenCalledTimes(2);
            // Call 1 was load(false) with no ETag; Call 2 was followPending with W/"up-1" -> 304 preserved state
            expect(api.getUpdateStatus.mock.calls[0][1]).toBeUndefined();
            expect(api.getUpdateStatus.mock.calls[1][1]).toBe('W/"up-1"');
            expect(screen.getByText('Waiting on episode 1.')).toBeInTheDocument();

            // +10s poll receives 200 with W/"up-2" -> updates state to episode 2
            await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
            expect(api.getUpdateStatus).toHaveBeenCalledTimes(3);
            expect(api.getUpdateStatus.mock.calls[2][1]).toBe('W/"up-1"');
            expect(screen.getByText('Waiting on episode 2.')).toBeInTheDocument();

            // +10s poll forwards updated ETag W/"up-2", gets 304 -> state preserved
            await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
            expect(api.getUpdateStatus).toHaveBeenCalledTimes(4);
            expect(api.getUpdateStatus.mock.calls[3][1]).toBe('W/"up-2"');
            expect(screen.getByText('Waiting on episode 2.')).toBeInTheDocument();

            // Cancel resets ETag and reloads unconditionally
            await act(async () => {
                fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
                await Promise.resolve();
            });
            expect(api.cancelPendingUpdate).toHaveBeenCalledTimes(1);
            expect(api.getUpdateStatus).toHaveBeenCalledTimes(5);
            expect(api.getUpdateStatus.mock.calls[4][1]).toBeUndefined();
            expect(screen.queryByText(/Update waiting/)).not.toBeInTheDocument();
        } finally {
            vi.useRealTimers();
        }
    });
});

describe('UpdatesPanel in Docker', () => {
    const docker = (over = {}) => status({
        install_kind: 'docker', channel: 'releases', version: '1.0.0', image: 'ghcr.io/thanos2940/omnisub', image_tag: 'latest',
        update_commands: ['docker compose pull', 'docker compose up -d'], behind: 1, commits: [],
        latest_release: { tag_name: 'v1.1.0', name: 'Omnisub 1.1.0', published_at: '2026-12-01T10:00:00Z' },
        release_status: 'new_release_available', ...over,
    });

    it('says to pull the new image and offers no in-place install', async () => {
        api.getUpdateStatus.mockResolvedValue({ data: docker() });
        render(<UpdatesPanel />);
        expect(await screen.findByText('Omnisub v1.1.0 is out')).toBeInTheDocument();
        expect(screen.getByText('docker compose pull')).toBeInTheDocument();
        expect(screen.getByText('docker compose up -d')).toBeInTheDocument();
        expect(screen.getByText('ghcr.io/thanos2940/omnisub:latest')).toBeInTheDocument();
        expect(screen.getByText('v1.0.0')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /Install and restart/ })).not.toBeInTheDocument();
        expect(screen.queryByLabelText('Update channel')).not.toBeInTheDocument();
    });

    it('is quiet when the image is the newest', async () => {
        api.getUpdateStatus.mockResolvedValue({ data: docker({ update_available: false, release_status: 'up_to_date', latest_release: { tag_name: 'v1.0.0' } }) });
        render(<UpdatesPanel />);
        expect(await screen.findByText('Up to date')).toBeInTheDocument();
        expect(screen.queryByText('docker compose pull')).not.toBeInTheDocument();
    });
});
