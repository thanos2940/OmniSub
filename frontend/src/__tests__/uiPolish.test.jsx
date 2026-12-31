import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));

vi.mock('../api', () => ({
    AUTH_STORAGE_KEY: 'omnisub_api_key',
    api: {
        getSystemStatus: vi.fn(() => Promise.resolve({ data: { supervisor: 'none' } })),
        getAuthStatus: vi.fn(() => Promise.resolve({ data: { credentials_set: true, username: 'admin', local_bypass: false } })),
        setCredentials: vi.fn(() => Promise.resolve({ data: { status: 'success', api_key: 'k1' } })),
        setLocalBypass: vi.fn(() => Promise.resolve({ data: {} })),
        getAgentRunner: vi.fn(() => Promise.resolve({ data: { engines: { antigravity: '/usr/bin/agy' }, config: { engine: 'antigravity' } } })),
        getSettings: vi.fn(() => Promise.resolve({ data: { translation_engine: '', daily_budget_usd: 2.5 } })),
        updateSettings: vi.fn(() => Promise.resolve({ data: {} })),
        saveAgentRunnerConfig: vi.fn(() => Promise.resolve({ data: {} })),
        getApiKeyStatus: vi.fn(() => Promise.resolve({ data: { configured: true, masked_key: 'AIza...1234' } })),
        fetchAllModels: vi.fn(() => Promise.resolve({ data: { models: [] } })),
        estimateBatchTranslate: vi.fn(() => Promise.resolve({
            data: {
                total_episodes: 2,
                total_lines: 350,
                estimated_api_calls: 2,
                estimated_input_tokens: 4200,
                estimated_output_tokens: 1800,
                estimated_cost_usd: 3.25,
                estimated_cost_usd_batch_lane: 1.625,
                model: 'gemini-2.5-flash',
            },
        })),
        getProjectTokenSummary: vi.fn(() => Promise.resolve({ data: { total_static_tokens: 950 } })),
    },
}));

import { api } from '../api';
import SecuritySettings from '../components/settings/SecuritySettings';
import GeneralSection from '../components/settings/GeneralSection';
import StepProvider from '../components/setup/StepProvider';
import TranslationSection from '../components/settings/TranslationSection';
import TranslateDialog from '../components/project/dialogs/TranslateDialog';

beforeEach(() => {
    vi.clearAllMocks();
});

describe('SecuritySettings', () => {
    it('requires current password and passes it to api.setCredentials without MorpiceHub text', async () => {
        const { container } = render(<SecuritySettings />);
        await waitFor(() => expect(api.getAuthStatus).toHaveBeenCalled());

        expect(container.textContent).not.toMatch(/MorpiceHub/i);

        fireEvent.change(screen.getByLabelText('Current password'), { target: { value: 'old-pass-123' } });
        fireEvent.change(screen.getByLabelText('New password'), { target: { value: 'new-pass-456' } });
        fireEvent.change(screen.getByLabelText('Confirm password'), { target: { value: 'new-pass-456' } });
        fireEvent.click(screen.getByRole('button', { name: 'Update login' }));

        await waitFor(() => {
            expect(api.setCredentials).toHaveBeenCalledWith('admin', 'new-pass-456', false, 'old-pass-123');
        });
    });
});

describe('GeneralSection', () => {
    it('does not contain MorpiceHub references', () => {
        const { container } = render(
            <MemoryRouter>
                <GeneralSection settings={{ url_base: '' }} onChange={vi.fn()} status={{ url_base: '', url_base_active: '' }} />
            </MemoryRouter>,
        );
        expect(container.textContent).not.toMatch(/MorpiceHub/i);
    });
});

describe('StepProvider', () => {
    it('defaults to The Gemini API first even when an agent CLI is found', async () => {
        render(<StepProvider onNext={vi.fn()} onBack={vi.fn()} onSkip={vi.fn()} />);

        await waitFor(() => {
            expect(screen.getByRole('radio', { name: /The Gemini API/i })).toBeChecked();
        });

        const radios = screen.getAllByRole('radio');
        expect(radios[0].closest('label')).toHaveTextContent(/The Gemini API/i);
        expect(radios[0].closest('label')).toHaveTextContent(/Recommended/i);
        expect(radios[1].closest('label')).toHaveTextContent(/An agent CLI on this machine/i);
        expect(radios[1].closest('label')).toHaveTextContent(/Advanced/i);
    });
});

describe('TranslationSection', () => {
    it('surfaces daily_budget_usd safety cap and calls onChange', async () => {
        const onChange = vi.fn();
        render(
            <MemoryRouter>
                <TranslationSection
                    settings={{ translation_engine: 'model', daily_budget_usd: 5 }}
                    onChange={onChange}
                    runner={{ form: {}, info: null, set: vi.fn() }}
                    savedEngine="model"
                />
            </MemoryRouter>,
        );

        const input = await screen.findByLabelText('Daily budget cap (USD)');
        expect(input).toHaveValue(5);
        fireEvent.change(input, { target: { value: '12.5' } });
        expect(onChange).toHaveBeenCalledWith('daily_budget_usd', 12.5);
    });
});

describe('TranslateDialog', () => {
    it('surfaces pre-run USD spend, token estimate, and daily budget cap warning', async () => {
        render(
            <MemoryRouter initialEntries={['/projects/MyShow']}>
                <Routes>
                    <Route
                        path="/projects/:projectName"
                        element={
                            <TranslateDialog
                                open
                                names={['S01E01', 'S01E02']}
                                onCancel={vi.fn()}
                                onConfirm={vi.fn()}
                            />
                        }
                    />
                </Routes>
            </MemoryRouter>,
        );

        await waitFor(() => {
            expect(api.estimateBatchTranslate).toHaveBeenCalledWith('MyShow', ['S01E01', 'S01E02']);
            expect(api.getProjectTokenSummary).toHaveBeenCalledWith('MyShow');
        });

        expect(await screen.findByText(/~\$3\.2500/)).toBeInTheDocument();
        expect(screen.getByText(/~\$1\.6250 with Batch API/)).toBeInTheDocument();
        expect(screen.getByText(/Daily cap: \$2\.50/)).toBeInTheDocument();
        expect(screen.getByText(/Estimated spend exceeds your \$2\.50 daily budget cap\./)).toBeInTheDocument();
        expect(screen.getByText(/6,000 tokens/)).toBeInTheDocument();
        expect(screen.getByText(/~950 tokens\/call/)).toBeInTheDocument();
    });
});
