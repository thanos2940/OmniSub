import { render, screen, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

// Launch hardening in the web app: the first login only from the local network, the agent option shown as
// unavailable in Docker, and the setup wizard not guessing Greek for everyone. API mocked.
vi.mock('../api', () => ({
    AUTH_STORAGE_KEY: 'omnisub_api_key',
    api: {
        setCredentials: vi.fn(),
        login: vi.fn(),
        getSystemStatus: vi.fn(() => Promise.resolve({ data: { supervisor: 'docker' } })),
        getSettings: vi.fn(() => Promise.resolve({ data: { default_target_language: 'Greek', setup_completed: false } })),
        updateSettings: vi.fn(() => Promise.resolve({ data: {} })),
    },
}));

import LoginPage from '../components/LoginPage';
import StepWelcome from '../components/setup/StepWelcome';

beforeEach(() => vi.clearAllMocks());

describe('first login', () => {
    it('explains why it cannot be created from outside the local network', () => {
        render(<LoginPage create setupAllowed={false} />);
        expect(screen.getByRole('alert')).toHaveTextContent(/only be created from this server or your local network/);
        expect(screen.getByText('OMNISUB_ALLOW_REMOTE_SETUP=1')).toBeInTheDocument();
    });

    it('shows no warning where it is allowed', () => {
        render(<LoginPage create setupAllowed />);
        expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    });
});

describe('setup wizard language', () => {
    it('does not preselect the built-in Greek on a fresh install with an English browser', async () => {
        Object.defineProperty(window.navigator, 'languages', { value: ['en-US', 'en'], configurable: true });
        render(<StepWelcome onNext={() => {}} onSkip={() => {}} />);
        await waitFor(() => expect(screen.getByRole('combobox')).toHaveValue(''));
    });

    it('offers the browser language on a fresh install', async () => {
        Object.defineProperty(window.navigator, 'languages', { value: ['es-ES', 'en'], configurable: true });
        render(<StepWelcome onNext={() => {}} onSkip={() => {}} />);
        await waitFor(() => expect(screen.getByRole('combobox')).toHaveValue('Spanish'));
    });
});
