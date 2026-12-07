import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../context/DialogContext', () => ({ useDialogs: () => ({ confirm: vi.fn(() => Promise.resolve(true)) }) }));

vi.mock('../api', () => ({
    AUTH_STORAGE_KEY: 'omnisub_api_key',
    api: {
        getSystemStatus: vi.fn(() => Promise.resolve({ data: { supervisor: 'none' } })),
        getApiKeyStatus: vi.fn(() => Promise.resolve({ data: { has_key: false } })),
        fetchAllModels: vi.fn(() => Promise.resolve({ data: { models: [] } })),
        testGeminiKey: vi.fn(),
        testGeminiModel: vi.fn(),
    },
}));

import TranslationSection from '../components/settings/TranslationSection';
import { describeRunner } from '../components/activity/useRunnerStatus';

const runner = (found = true) => ({
    form: { engine: 'antigravity', model: '', fallback_models: '', lanes: 3, per_show: 2, chunk_lines: 250, fix_rounds: 2, rescue_model: '' },
    info: { engines: { antigravity: found ? '/usr/bin/agy' : null }, config: { engine: 'antigravity' } },
    set: vi.fn(),
});

const renderSection = (settings, saved = settings, r = runner()) => {
    const onChange = vi.fn();
    render(
        <MemoryRouter>
            <TranslationSection settings={settings} onChange={onChange} runner={r} saved={saved} />
        </MemoryRouter>,
    );
    return onChange;
};

beforeEach(() => vi.clearAllMocks());

describe('Who translates', () => {
    it('offers the four roles of the second engine, named after the first', async () => {
        const onChange = renderSection({ translation_engine: 'agent', second_engine: 'refused' });
        expect(await screen.findByText('The Gemini API as the second engine')).toBeInTheDocument();
        expect(screen.getByText(/translates only the lines the agent CLI refuses or leaves out/)).toBeInTheDocument();
        fireEvent.click(screen.getByLabelText(/Standby/));
        expect(onChange).toHaveBeenCalledWith('second_engine', 'standby');
    });

    it('says what saving will do and warns when the second engine cannot work', async () => {
        renderSection({ translation_engine: 'model', second_engine: 'both' },
            { translation_engine: 'model', second_engine: 'refused' }, runner(false));
        expect(await screen.findByText(/the agent CLI runner starts and watches the queue/)).toBeInTheDocument();
        expect(screen.getByText(/No agent CLI was found on this server/)).toBeInTheDocument();
    });

    it('shows the settings of an engine that is not used folded away', async () => {
        renderSection({ translation_engine: 'model', second_engine: 'off' });
        expect(await screen.findByText('Agent CLI settings')).toBeInTheDocument();
        expect(screen.queryByText('Agent CLI', { selector: 'h3' })).toBeNull();
    });
});

describe('describeRunner', () => {
    it('adds the second engine when it takes episodes now', () => {
        const engines = { second_engine: 'both', engines: { model: { role: 'second', takes_queue: true, available: true } } };
        const info = { running: true, status: 'running', lanes: [{ task: 't' }], config: { engine: 'antigravity' } };
        expect(describeRunner(info, 'agent', null, engines).label).toBe('agy · translating 1 + Gemini');
        expect(describeRunner(info, 'agent', null, null).label).toBe('agy · translating 1');
    });
});
