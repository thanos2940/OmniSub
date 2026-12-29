import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));

vi.mock('../api', () => ({
    api: {
        getSystemStatus: vi.fn(() => Promise.resolve({ data: { supervisor: 'none' } })),
        getLibrary: vi.fn(() => Promise.resolve({
            data: { universes: [], series: [], movies: [], other: [], ignored: [] },
        })),
        getSettings: vi.fn(() => Promise.resolve({
            data: {
                translation_engine: 'model',
                formality_preference: 'formal',
                custom_translation_instructions: 'Global note',
            },
        })),
        updateSettings: vi.fn(() => Promise.resolve({ data: {} })),
        updateProject: vi.fn(() => Promise.resolve({ data: {} })),
        getApiKeyStatus: vi.fn(() => Promise.resolve({ data: { configured: true, masked_key: 'AIza...1234' } })),
        fetchAllModels: vi.fn(() => Promise.resolve({ data: { models: [] } })),
    },
}));

import { LANGUAGES, languageCode, browserTargetLanguage } from '../utils/languages';
import LanguageSelect from '../components/common/LanguageSelect';
import TranslationSection from '../components/settings/TranslationSection';
import SubtitlesSection from '../components/settings/SubtitlesSection';
import ProjectSettingsModal from '../components/ProjectSettingsModal';
import StepWelcome from '../components/setup/StepWelcome';

beforeEach(() => {
    vi.clearAllMocks();
});

describe('languages utility and LanguageSelect', () => {
    it('includes regional variants pt-BR, es-419, zh-Hans, and zh-Hant', () => {
        const byCode = Object.fromEntries(LANGUAGES.map(l => [l.code, l]));
        expect(byCode['pt-BR']?.name).toBe('Portuguese (Brazil)');
        expect(byCode['es-419']?.name).toBe('Spanish (Latin America)');
        expect(byCode['zh-Hans']?.name).toBe('Chinese (Simplified)');
        expect(byCode['zh-Hant']?.name).toBe('Chinese (Traditional)');

        expect(languageCode('Portuguese (Brazil)')).toBe('pt-BR');
        expect(languageCode('pt-br')).toBe('pt-BR');
        expect(languageCode('es-419')).toBe('es-419');
        expect(languageCode('zh-hans')).toBe('zh-Hans');
        expect(languageCode('zh-Hant')).toBe('zh-Hant');
    });

    it('matches regional browser tags before falling back to base language', () => {
        expect(browserTargetLanguage(['en-US', 'pt-BR'])).toBe('Portuguese (Brazil)');
        expect(browserTargetLanguage(['es_419'])).toBe('Spanish (Latin America)');
        expect(browserTargetLanguage(['zh-Hant'])).toBe('Chinese (Traditional)');
        expect(browserTargetLanguage(['fr-FR'])).toBe('French');
    });

    it('renders regional variants cleanly in LanguageSelect and preserves unknown stored values', () => {
        const onChange = vi.fn();
        render(<LanguageSelect id="lang" value="Klingon" onChange={onChange} />);

        const select = screen.getByRole('combobox');
        expect(screen.getByRole('option', { name: 'Klingon' })).toBeInTheDocument();
        expect(screen.getByRole('option', { name: /Portuguese \(Brazil\)/ })).toBeInTheDocument();
        expect(screen.getByRole('option', { name: /Spanish \(Latin America\)/ })).toBeInTheDocument();
        expect(screen.getByRole('option', { name: /Chinese \(Simplified\)/ })).toBeInTheDocument();
        expect(screen.getByRole('option', { name: /Chinese \(Traditional\)/ })).toBeInTheDocument();

        fireEvent.change(select, { target: { value: 'Portuguese (Brazil)' } });
        expect(onChange).toHaveBeenCalledWith('Portuguese (Brazil)');
    });
});

describe('TranslationSection formality and custom instructions', () => {
    it('renders formality_preference and custom_translation_instructions and calls onChange', async () => {
        const onChange = vi.fn();
        render(
            <MemoryRouter>
                <TranslationSection
                    settings={{ translation_engine: 'model', formality_preference: 'auto', custom_translation_instructions: '' }}
                    onChange={onChange}
                    runner={{ form: {}, info: null, set: vi.fn() }}
                    savedEngine="model"
                />
            </MemoryRouter>,
        );

        const formality = await screen.findByLabelText('Formality preference');
        expect(formality).toHaveValue('auto');
        fireEvent.change(formality, { target: { value: 'informal' } });
        expect(onChange).toHaveBeenCalledWith('formality_preference', 'informal');

        const instructions = screen.getByLabelText('Custom translation instructions');
        fireEvent.change(instructions, { target: { value: 'Keep honorifics' } });
        expect(onChange).toHaveBeenCalledWith('custom_translation_instructions', 'Keep honorifics');
    });
});

describe('ProjectSettingsModal per-project style overrides', () => {
    it('allows overriding formality_preference and custom_translation_instructions', async () => {
        const onSave = vi.fn();
        const onClose = vi.fn();
        render(
            <ProjectSettingsModal
                isOpen
                onClose={onClose}
                onSave={onSave}
                project={{ name: 'ShowA', target_language: 'Japanese', settings: {} }}
            />,
        );

        const formality = await screen.findByLabelText('Formality preference');
        await waitFor(() => {
            expect(screen.getByRole('option', { name: /Follow Settings \(formal\)/ })).toBeInTheDocument();
        });

        fireEvent.change(formality, { target: { value: 'informal' } });
        const instructions = screen.getByLabelText('Custom translation instructions');
        fireEvent.change(instructions, { target: { value: 'Use casual Kansai dialect' } });

        fireEvent.click(screen.getByRole('button', { name: 'Save' }));
        await waitFor(() => expect(onSave).toHaveBeenCalled());
        expect(onSave).toHaveBeenCalledWith(
            expect.objectContaining({
                formality_preference: 'informal',
                custom_translation_instructions: 'Use casual Kansai dialect',
            }),
            null,
        );
    });
});

describe('SubtitlesSection adaptive reading limits note & StepWelcome wording', () => {
    it('explains automatic CPS/CPL adaptation for European vs CJK languages', () => {
        render(<SubtitlesSection settings={{ conformance_enabled: true }} onChange={vi.fn()} />);
        expect(screen.getByText(/17 CPS \/ 42 chars for European languages, 7 CPS \/ 16 chars for CJK/i)).toBeInTheDocument();
    });

    it('StepWelcome has no Greek-centric copy', async () => {
        const { container } = render(<StepWelcome onNext={vi.fn()} />);
        const copy = Array.from(container.querySelectorAll('h2, p, label')).map(el => el.textContent).join(' ');
        expect(copy).not.toMatch(/Greek/i);
        await waitFor(() => expect(screen.getByRole('combobox')).toBeInTheDocument());
    });
});
