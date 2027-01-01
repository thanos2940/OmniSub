// P3-3, P3-4, P3-5, P3-11, P3-12: settings say what really happened and lose nothing.
import { render, renderHook, screen, fireEvent, act, waitFor } from '@testing-library/react';
import { Link, MemoryRouter, Routes, Route, useLocation } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const { SETTINGS } = vi.hoisted(() => ({
    SETTINGS: {
        translation_engine: 'agent', second_engine: 'refused', sonarr_url: 'http://sonarr', sonarr_api_key: '__SECRET_UNCHANGED__',
        radarr_url: 'http://radarr', secrets_set: { sonarr_api_key: true },
    },
}));
vi.mock('../api', () => ({
    AUTH_STORAGE_KEY: 'k',
    api: {
        getSettings: vi.fn(), getAgentRunner: vi.fn(), getSystemStatus: vi.fn(), getWebhookUrls: vi.fn(), getApiKeyStatus: vi.fn(),
        setApiKey: vi.fn(), fetchAllModels: vi.fn(), syncSonarr: vi.fn(), syncRadarr: vi.fn(), syncArrAll: vi.fn(), getLibrary: vi.fn(),
        updateProject: vi.fn(),
    },
}));
const jobs = { addJob: vi.fn() };
vi.mock('../context/JobContext', () => ({ useJobActions: () => jobs }));
const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
const dialogs = { confirm: vi.fn() };
vi.mock('../context/DialogContext', () => ({ useDialogs: () => dialogs }));

import { api } from '../api';
import SettingsPage from '../components/SettingsPage';
import useInDocker from '../components/settings/useInDocker';
import CommandPalette from '../components/CommandPalette';
import ProjectSettingsModal from '../components/ProjectSettingsModal';

const Where = () => { const l = useLocation(); return <output data-testid="where">{l.pathname + l.search}</output>; };
const where = () => screen.getByTestId('where').textContent;
const open = async (path) => {
    render(
        <MemoryRouter initialEntries={[path]}>
            <Where />
            <Link to="/activity">To activity</Link>
            <Link to="/settings?section=security">To login settings</Link>
            <CommandPalette />
            <Routes>
                <Route path="/settings" element={<SettingsPage />} />
                <Route path="*" element={<p>Another page</p>} />
            </Routes>
        </MemoryRouter>,
    );
    if (path.startsWith('/settings')) await screen.findByLabelText('Section');
    await act(async () => {});   // the page can show before the effects of that render ran
};
const click = async (el) => act(async () => { fireEvent.click(el); });

beforeEach(() => {
    vi.clearAllMocks();
    dialogs.confirm.mockResolvedValue(true);
    api.getSettings.mockResolvedValue({ data: SETTINGS });
    api.getAgentRunner.mockResolvedValue({ data: { engines: { antigravity: 'agy' }, config: {} } });
    api.getSystemStatus.mockResolvedValue({ data: {} });
    api.getWebhookUrls.mockResolvedValue({ data: {} });
    api.getApiKeyStatus.mockResolvedValue({ data: { has_key: false } });
    api.setApiKey.mockResolvedValue({ data: {} });
    api.fetchAllModels.mockResolvedValue({ data: { models: [] } });
    api.getLibrary.mockResolvedValue({ data: {} });
    api.syncSonarr.mockResolvedValue({ data: { job_id: 'j1' } });
    api.syncRadarr.mockResolvedValue({ data: { job_id: 'j2' } });
    api.syncArrAll.mockResolvedValue({ data: { job_id: 'j3' } });
    api.updateProject.mockResolvedValue({ data: {} });
});

describe('Connections', () => {
    const original = Element.prototype.scrollIntoView;
    afterEach(() => { Element.prototype.scrollIntoView = original; });

    it('opens on the path the Library page could not reach (P3-3)', async () => {
        const scrolled = [];
        Element.prototype.scrollIntoView = function scrollIntoView() { scrolled.push(this.id); };
        await open(`/settings?section=connections&test_path=${encodeURIComponent('/media/tv/A & B')}`);
        expect(screen.getByLabelText('Try a path')).toHaveValue('/media/tv/A & B');
        expect(scrolled).toContain('path-test');
    });

    it('registers every sync as the background job it is (P3-4)', async () => {
        await open('/settings?section=connections');
        const [sonarr, radarr] = screen.getAllByRole('button', { name: 'Sync now' });
        await click(sonarr);
        await click(radarr);
        await click(screen.getByRole('button', { name: 'Sync everything now' }));
        expect(jobs.addJob.mock.calls.map(c => c.slice(0, 3))).toEqual([
            ['j1', 'arr_sync', 'Syncing Sonarr...'],
            ['j2', 'arr_sync', 'Syncing Radarr...'],
            ['j3', 'arr_sync', 'Syncing Sonarr and Radarr...'],
        ]);
        expect(toast.success.mock.calls).toEqual([['Sync started'], ['Sync started'], ['Sync started']]);
    });

    it('reports a sync that did not start (P3-4)', async () => {
        await open('/settings?section=connections');
        api.syncSonarr.mockRejectedValueOnce({ response: { data: { detail: 'Sonarr API key not configured' } } });
        await click(screen.getAllByRole('button', { name: 'Sync now' })[0]);
        expect(toast.error).toHaveBeenCalledWith('Could not start the sync: Sonarr API key not configured');
        expect(toast.success).not.toHaveBeenCalled();
        expect(jobs.addJob).not.toHaveBeenCalled();
    });

    it('holds Sync now while the URL or key typed is not saved (P3-4)', async () => {
        await open('/settings?section=connections');
        const [sonarr, radarr] = screen.getAllByRole('button', { name: 'Sync now' });
        const url = document.getElementById('sonarr-url');
        fireEvent.change(url, { target: { value: 'http://other' } });
        expect(sonarr).toBeDisabled();
        expect(radarr).toBeEnabled();
        expect(screen.getByText('Save your changes before you sync.')).toBeInTheDocument();
        fireEvent.change(url, { target: { value: 'http://sonarr' } });
        expect(sonarr).toBeEnabled();
        fireEvent.change(document.getElementById('sonarr-key'), { target: { value: 'new' } });
        expect(sonarr).toBeDisabled();
    });
});

describe('unsaved settings (P3-5)', () => {
    it('does not ask when nothing is edited', async () => {
        await open('/settings?section=connections');
        await click(screen.getByText('To activity'));
        expect(where()).toBe('/activity');   // nothing edited: no question
        expect(dialogs.confirm).not.toHaveBeenCalled();
    });

    it('asks before another page, by link or command palette, and stays when told to', async () => {
        await open('/settings?section=connections');
        fireEvent.change(document.getElementById('sonarr-url'), { target: { value: 'http://other' } });
        dialogs.confirm.mockResolvedValue(false);
        await click(screen.getByText('To activity'));
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
        await click(await screen.findByText('System: logs'));
        expect(dialogs.confirm).toHaveBeenCalledTimes(2);
        expect(dialogs.confirm).toHaveBeenLastCalledWith(expect.objectContaining({ title: 'Discard your changes?' }));
        expect(where()).toBe('/settings?section=connections');

        dialogs.confirm.mockResolvedValue(true);
        await click(screen.getByText('To activity'));
        expect(where()).toBe('/activity');
    });

    it('asks before another section too, and keeps the edits there', async () => {
        await open('/settings?section=connections');
        fireEvent.change(document.getElementById('sonarr-url'), { target: { value: 'http://other' } });
        dialogs.confirm.mockResolvedValueOnce(false);
        await click(screen.getByRole('button', { name: 'General' }));
        expect(where()).toBe('/settings?section=connections');
        await click(screen.getByRole('button', { name: 'General' }));
        expect(where()).toBe('/settings?section=general');
        await click(screen.getByRole('button', { name: 'Connections' }));
        expect(document.getElementById('sonarr-url')).toHaveValue('http://other');
        expect(dialogs.confirm).toHaveBeenLastCalledWith(expect.objectContaining({ title: 'Switch section with unsaved changes?' }));
    });
});

describe('Translation', () => {
    it('drops the "no key" warning as soon as a key is saved (P3-12)', async () => {
        await open('/settings?section=translation');
        const warning = /No Gemini API key is stored, so nothing goes/;
        expect(await screen.findByText(warning)).toBeInTheDocument();
        api.getApiKeyStatus.mockResolvedValue({ data: { has_key: true } });
        fireEvent.change(screen.getByLabelText('Gemini API key'), { target: { value: 'AIza1' } });
        await click(screen.getByRole('button', { name: 'Save key' }));
        await waitFor(() => expect(screen.queryByText(warning)).toBeNull());
    });
});

describe('Command palette', () => {
    it('registers the library sync it starts (P3-4)', async () => {
        await open('/');
        fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
        await click(await screen.findByText('Sync library with Sonarr and Radarr'));
        expect(jobs.addJob).toHaveBeenCalledWith('j3', 'arr_sync', expect.any(String), { link: '/' });
    });
});

describe('Show settings (P3-11)', () => {
    const project = { name: 'ShowA', target_language: 'Greek', settings: {} };
    const openShow = async (onSave) => {
        const onClose = vi.fn();
        render(<ProjectSettingsModal isOpen onClose={onClose} onSave={onSave} project={project} toast={toast} />);
        fireEvent.change(await screen.findByLabelText('Also translate into'), { target: { value: 'Spanish' } });
        return onClose;
    };

    it('saves the languages, then the settings, then closes', async () => {
        let languagesSaved;
        api.updateProject.mockReturnValueOnce(new Promise(r => { languagesSaved = r; }));
        const onSave = vi.fn(() => Promise.resolve(true));
        const onClose = await openShow(onSave);
        await click(screen.getByRole('button', { name: 'Save' }));
        await waitFor(() => expect(api.updateProject).toHaveBeenCalledWith('ShowA', { target_languages: ['Greek', 'Spanish'] }));
        expect(onSave).not.toHaveBeenCalled();
        expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
        await act(async () => { languagesSaved({ data: {} }); });
        expect(onSave).toHaveBeenCalledTimes(1);
        expect(onClose).toHaveBeenCalledTimes(1);
    });

    it('stays open when either save fails', async () => {
        const onSave = vi.fn(() => Promise.resolve(false));
        const onClose = await openShow(onSave);
        api.updateProject.mockRejectedValueOnce(new Error('offline'));
        await click(screen.getByRole('button', { name: 'Save' }));
        await waitFor(() => expect(toast.error).toHaveBeenCalledWith('offline'));
        expect(onSave).not.toHaveBeenCalled();

        await waitFor(() => expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled());
        await click(screen.getByRole('button', { name: 'Save' }));
        await waitFor(() => expect(onSave).toHaveBeenCalled());
        await waitFor(() => expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled());
        expect(onClose).not.toHaveBeenCalled();
    });
});

describe('System status on the settings page (#639)', () => {
    it.each(['translation', 'general'])('is asked for once (%s)', async (section) => {
        api.getSystemStatus.mockResolvedValue({ data: { supervisor: 'docker' } });
        await open(`/settings?section=${section}`);
        expect(api.getSystemStatus).toHaveBeenCalledTimes(1);
    });

    it('is asked for by a section that is shown on its own, and not by one that was given it', async () => {
        api.getSystemStatus.mockResolvedValue({ data: { supervisor: 'docker' } });
        const { result, rerender } = renderHook(({ status }) => useInDocker(status), { initialProps: { status: null } });
        await act(async () => {});
        expect(result.current).toBe(false);
        rerender({ status: { supervisor: 'docker' } });
        expect(result.current).toBe(true);
        expect(api.getSystemStatus).not.toHaveBeenCalled();

        const alone = renderHook(() => useInDocker(undefined));
        await waitFor(() => expect(alone.result.current).toBe(true));
        expect(api.getSystemStatus).toHaveBeenCalledTimes(1);
    });
});
