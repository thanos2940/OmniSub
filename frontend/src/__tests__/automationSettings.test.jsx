import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

// 1.2.0 settings: translate what people start watching, the notification webhook (with a test), and the
// language code style of subtitle file names. API and toasts mocked.
const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../api', () => ({
    api: {
        testNotification: vi.fn(() => Promise.resolve({ data: { status: 'sent' } })),
        browseExecutable: vi.fn(),
    },
}));

import { api } from '../api';
import AutopilotSettings from '../components/settings/AutopilotSettings';
import SubtitlesSection from '../components/settings/SubtitlesSection';

beforeEach(() => vi.clearAllMocks());

const renderAutopilot = (settings, onChange = vi.fn()) => render(
    <MemoryRouter><AutopilotSettings settings={{ secrets_set: {}, ...settings }} onChange={onChange} /></MemoryRouter>,
);

describe('When someone starts watching', () => {
    it('switches on and then offers how many episodes ahead', () => {
        const onChange = vi.fn();
        const { rerender } = renderAutopilot({}, onChange);
        expect(screen.queryByLabelText('Episodes after the one being watched')).not.toBeInTheDocument();
        fireEvent.click(screen.getByRole('switch', { name: /Translate the episode being watched/ }));
        expect(onChange).toHaveBeenCalledWith('playback_queue_enabled', true);
        rerender(<MemoryRouter><AutopilotSettings settings={{ secrets_set: {}, playback_queue_enabled: true }} onChange={onChange} /></MemoryRouter>);
        fireEvent.change(screen.getByLabelText('Episodes after the one being watched'), { target: { value: '2' } });
        expect(onChange).toHaveBeenCalledWith('playback_queue_ahead', 2);
    });
});

describe('notification webhook', () => {
    it('sends a test to the typed URL in the chosen format', async () => {
        renderAutopilot({ notify_webhook_url: 'https://ntfy.sh/omnisub', notify_webhook_format: 'text' });
        fireEvent.click(screen.getByRole('button', { name: 'Send a test' }));
        await waitFor(() => expect(api.testNotification).toHaveBeenCalledWith({ url: 'https://ntfy.sh/omnisub', format: 'text' }));
        expect(toast.success).toHaveBeenCalled();
    });
});

describe('language code in file names', () => {
    it('offers the three styles', () => {
        const onChange = vi.fn();
        render(<SubtitlesSection settings={{}} onChange={onChange} />);
        fireEvent.change(screen.getByLabelText('Language code in file names'), { target: { value: 'iso639_2b' } });
        expect(onChange).toHaveBeenCalledWith('subtitle_lang_style', 'iso639_2b');
    });
});
