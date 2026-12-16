import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../context/DialogContext', () => ({ useDialogs: () => ({ confirm: vi.fn(), prompt: vi.fn() }) }));

vi.mock('../api', () => ({
    api: {
        getLibrary: vi.fn(() => Promise.resolve({
            data: {
                universes: [],
                series: [
                    { name: 'my-show', show_name: 'My Show', type: 'series', target_language: 'Spanish', episode_count: 12 },
                ],
                movies: [],
                other: [],
                ignored: [],
            },
        })),
        measureConformance: vi.fn(() => Promise.resolve({
            data: {
                is_conformant: false,
                metrics: { cps: 24.5, max_line_len: 38, line_count: 2 },
                limits: { max_cps: 20, max_chars_per_line: 42, max_lines: 2 },
                issues: ['CPS exceeds 20'],
            },
        })),
        syncArrAll: vi.fn(() => Promise.resolve({ data: {} })),
    },
}));

import { StatusChip, CountBadge, ConformanceMetric } from '../components/ui';
import ReviewLineResolver from '../components/ReviewLineResolver';
import CommandPalette from '../components/CommandPalette';
import { Slider } from '../components/settings/parts';

beforeEach(() => {
    vi.clearAllMocks();
});

describe('StatusChip and CountBadge', () => {
    it('renders StatusChip solid variant with semantic AA-safe badge classes', () => {
        const { rerender } = render(<StatusChip variant="solid" tone="danger">3</StatusChip>);
        expect(screen.getByText('3')).toHaveClass('bg-badge-danger', 'text-white');

        rerender(<StatusChip variant="solid" tone="warning">High</StatusChip>);
        expect(screen.getByText('High')).toHaveClass('bg-badge-warning', 'text-white');

        rerender(<StatusChip variant="solid" tone="selected">Navigation</StatusChip>);
        expect(screen.getByText('Navigation')).toHaveClass('bg-badge-selected', 'text-white');
    });

    it('renders CountBadge with solid danger fill and tabular numbers by default', () => {
        render(<CountBadge>7</CountBadge>);
        const badge = screen.getByText('7');
        expect(badge).toHaveClass('bg-badge-danger', 'text-white', 'tabular-nums');
    });
});

describe('ConformanceMetric', () => {
    it('pairs high-contrast semantic text with an aria-hidden icon and screen-reader status text for pass and fail states', () => {
        const { container, rerender } = render(
            <ConformanceMetric label="CPS" value={15} limit={20} pass={true} />,
        );
        expect(screen.getByText('CPS')).toHaveClass('text-muted');
        expect(screen.getByText('15 / 20').parentElement).toHaveClass('text-status-pass');
        expect(screen.getByText(/\(Pass\)/)).toHaveClass('sr-only');
        const passSvg = container.querySelector('svg');
        expect(passSvg).toHaveAttribute('aria-hidden', 'true');

        rerender(<ConformanceMetric label="CPS" value={25} limit={20} pass={false} />);
        expect(screen.getByText('25 / 20').parentElement).toHaveClass('text-status-fail');
        expect(screen.getByText(/\(Exceeds limit\)/)).toHaveClass('sr-only');
        const failSvg = container.querySelector('svg');
        expect(failSvg).toHaveAttribute('aria-hidden', 'true');
    });
});

describe('ReviewLineResolver conformance metrics', () => {
    it('renders CPS, Max Line Length, and Line Count with icons and pass/fail cues', async () => {
        const { container } = render(
            <ReviewLineResolver
                projectName="Demo"
                episodeName="S01E01"
                line={{ index: 0, timecode: '00:00:01,000 --> 00:00:03,000', original: 'Hello', translated: 'Hola mundo' }}
            />,
        );

        await waitFor(() => {
            expect(screen.getByText('24.5 / 20')).toBeInTheDocument();
        });

        expect(screen.getByText('38 / 42')).toBeInTheDocument();
        expect(screen.getByText('2 / 2')).toBeInTheDocument();
        expect(screen.getByText('24.5 / 20').parentElement).toHaveClass('text-status-fail');
        expect(screen.getByText('38 / 42').parentElement).toHaveClass('text-status-pass');
        expect(screen.getByText('2 / 2').parentElement).toHaveClass('text-status-pass');
        expect(screen.getAllByText(/\(Pass\)/)).toHaveLength(2);
        expect(screen.getAllByText(/\(Exceeds limit\)/)).toHaveLength(1);
        expect(container.querySelectorAll('svg[aria-hidden="true"]').length).toBeGreaterThanOrEqual(3);
    });
});

describe('CommandPalette semantic contrast tokens', () => {
    it('renders selected category badge with solid semantic token and muted footer hints', async () => {
        render(
            <MemoryRouter>
                <CommandPalette />
            </MemoryRouter>,
        );

        fireEvent(window, new CustomEvent('omnisub:open-command-palette'));

        const input = await screen.findByPlaceholderText('Search titles, pages and actions...');
        expect(input).toHaveClass('placeholder-muted');

        const closeBtn = screen.getByRole('button', { name: 'Close command palette' });
        expect(closeBtn).toHaveClass('text-icon-muted');

        const navBadges = screen.getAllByText('Navigation');
        expect(navBadges[0]).toHaveClass('bg-badge-selected', 'text-white');
    });
});

describe('Settings Slider unset contrast', () => {
    it('renders unset chip with semantic text-muted and range input without opacity-70', () => {
        render(
            <Slider
                label="Temperature"
                value={null}
                min={0}
                max={2}
                step={0.1}
                onChange={vi.fn()}
                unsetLabel="Google default"
                unsetAt={1}
            />,
        );

        const chip = screen.getByText('Google default');
        expect(chip).toHaveClass('text-muted');

        const range = screen.getByRole('slider', { name: 'Temperature' });
        expect(range).not.toHaveClass('opacity-70');
        expect(range).toHaveClass('accent-gray-600');
    });
});
