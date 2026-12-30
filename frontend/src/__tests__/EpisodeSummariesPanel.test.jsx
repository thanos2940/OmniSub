import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

let trashIconRendersByLabel = new Map();
let totalButtonRenders = 0;

vi.mock('../components/ui', async () => {
    const actual = await vi.importActual('../components/ui');
    const OrigButton = actual.Button;
    return {
        ...actual,
        Button: (props) => {
            totalButtonRenders += 1;
            const label = props['aria-label'];
            if (label && label.startsWith('Delete summary of ')) {
                const ep = label.slice('Delete summary of '.length);
                trashIconRendersByLabel.set(ep, (trashIconRendersByLabel.get(ep) || 0) + 1);
            }
            return <OrigButton {...props} />;
        },
    };
});

vi.mock('../api', () => ({
    api: {
        getSummaries: vi.fn(),
        updateSummary: vi.fn(),
        generateSummary: vi.fn(),
        deleteSummary: vi.fn(),
        getEpisodes: vi.fn(),
    },
}));

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));

const dialogs = { confirm: vi.fn(async () => true) };
vi.mock('../context/DialogContext', () => ({ useDialogs: () => dialogs }));

const jobActions = { addJob: vi.fn() };
const jobStore = {
    getSnapshot: vi.fn(() => ({ activeJobs: {} })),
    subscribe: vi.fn(() => () => {}),
};
vi.mock('../context/JobContext', () => ({
    useJobActions: () => jobActions,
    useJobStore: () => jobStore,
}));

import { api } from '../api';
import EpisodeSummariesPanel from '../components/EpisodeSummariesPanel';

const makeSummaries = (count) => {
    const data = {};
    for (let i = 1; i <= count; i += 1) {
        const ep = `S01E${String(i).padStart(3, '0')}`;
        data[ep] = `Summary text for ${ep}.`;
    }
    return data;
};

const flush = () => act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
});

describe('EpisodeSummariesPanel edit isolation and virtualization', () => {
    const OriginalResizeObserver = global.ResizeObserver;

    beforeEach(() => {
        trashIconRendersByLabel = new Map();
        totalButtonRenders = 0;

        api.getSummaries.mockReset();
        api.updateSummary.mockReset();
        api.generateSummary.mockReset();
        api.deleteSummary.mockReset();
        api.getEpisodes.mockReset();

        toast.success.mockReset();
        toast.error.mockReset();
        dialogs.confirm.mockReset();
        dialogs.confirm.mockResolvedValue(true);
        jobActions.addJob.mockReset();
        jobStore.getSnapshot.mockReturnValue({ activeJobs: {} });
        jobStore.subscribe.mockReturnValue(() => {});

        api.updateSummary.mockResolvedValue({ data: { ok: true } });
        api.generateSummary.mockResolvedValue({ data: { job_id: 'job-123' } });
        api.deleteSummary.mockResolvedValue({ data: { ok: true } });
        api.getEpisodes.mockResolvedValue({ data: [{ name: 'S01E001' }] });
    });

    afterEach(() => {
        global.ResizeObserver = OriginalResizeObserver;
    });

    it('re-renders only the active card when typing in a 300-episode list', async () => {
        api.getSummaries.mockResolvedValue({ data: makeSummaries(300) });

        render(<EpisodeSummariesPanel projectName="LongShow" embedded />);
        await flush();

        // Enter edit mode on S01E001
        fireEvent.click(screen.getByRole('button', { name: 'Edit summary of S01E001' }));
        const textarea = screen.getByPlaceholderText('Write the summary here…');
        expect(textarea).toHaveValue('Summary text for S01E001.');

        // Reset counters after entering edit mode
        trashIconRendersByLabel = new Map();
        totalButtonRenders = 0;

        // Type 5 keystrokes into S01E001's textarea
        for (let i = 1; i <= 5; i += 1) {
            fireEvent.change(textarea, { target: { value: `Summary text for S01E001. edit ${i}` } });
        }

        // Only S01E001 should have re-rendered (5 times); no sibling cards should re-render
        expect(trashIconRendersByLabel.size).toBe(1);
        expect(trashIconRendersByLabel.get('S01E001')).toBe(5);
        // Each render of the active card in edit mode renders 4 buttons (Rewrite, Delete, Cancel, Save)
        expect(totalButtonRenders).toBe(20);
    });

    it('bounds mounted cards at 300 episodes in JSDOM fallback and while scrolling', async () => {
        api.getSummaries.mockResolvedValue({ data: makeSummaries(300) });

        const { container } = render(<EpisodeSummariesPanel projectName="LongShow" />);
        await flush();

        const scrollEl = container.querySelector('.overflow-y-auto');
        expect(scrollEl).not.toBeNull();

        // With zero clientHeight in JSDOM, fallbackCount = 60 bounds initial mounted cards to 60
        expect(container.querySelectorAll('button[aria-label^="Delete summary of "]').length).toBe(60);
        expect(screen.getByText('S01E001')).toBeInTheDocument();
        expect(screen.getByText('S01E060')).toBeInTheDocument();
        expect(screen.queryByText('S01E300')).not.toBeInTheDocument();

        // Simulate a 600px viewport and scroll across top, middle, and bottom
        Object.defineProperty(scrollEl, 'clientHeight', { configurable: true, value: 600 });

        for (const top of [0, 12000, 24000, 35400]) {
            scrollEl.scrollTop = top;
            fireEvent.scroll(scrollEl);

            const mountedCards = container.querySelectorAll('button[aria-label^="Delete summary of "]').length;
            expect(mountedCards).toBeGreaterThan(0);
            expect(mountedCards).toBeLessThanOrEqual(25);
        }

        // At bottom, S01E300 is mounted and top spacer is present
        expect(screen.getByText('S01E300')).toBeInTheDocument();
        expect(container.querySelector('[data-virtual-spacer="top"]')).not.toBeNull();
    });

    it('preserves unsaved draft text when scrolling an edited card out of view and back', async () => {
        api.getSummaries.mockResolvedValue({ data: makeSummaries(300) });

        const { container } = render(<EpisodeSummariesPanel projectName="LongShow" embedded />);
        await flush();

        const scrollEl = container.querySelector('.overflow-y-auto');
        Object.defineProperty(scrollEl, 'clientHeight', { configurable: true, value: 600 });
        fireEvent.scroll(scrollEl);

        // Open edit on S01E001 and type unsaved text
        fireEvent.click(screen.getByRole('button', { name: 'Edit summary of S01E001' }));
        const textarea = screen.getByPlaceholderText('Write the summary here…');
        fireEvent.change(textarea, { target: { value: 'Unsaved draft for S01E001' } });

        // Scroll far away so S01E001 unmounts
        scrollEl.scrollTop = 24000;
        fireEvent.scroll(scrollEl);
        expect(screen.queryByPlaceholderText('Write the summary here…')).not.toBeInTheDocument();

        // Scroll back to top so S01E001 remounts
        scrollEl.scrollTop = 0;
        fireEvent.scroll(scrollEl);
        expect(screen.getByPlaceholderText('Write the summary here…')).toHaveValue('Unsaved draft for S01E001');
    });

    it('tracks card height changes via ResizeObserver when edit mode opens', async () => {
        const observedElements = new Set();
        let resizeCallback = null;
        global.ResizeObserver = class MockResizeObserver {
            constructor(cb) {
                resizeCallback = cb;
            }
            observe(el) {
                observedElements.add(el);
            }
            unobserve(el) {
                observedElements.delete(el);
            }
            disconnect() {
                observedElements.clear();
            }
        };

        api.getSummaries.mockResolvedValue({ data: makeSummaries(3) });
        const { container } = render(<EpisodeSummariesPanel projectName="ShowA" embedded />);
        await flush();

        const firstCard = screen.getByText('S01E001').closest('div.p-4');
        expect(observedElements.has(firstCard)).toBe(true);

        fireEvent.click(screen.getByRole('button', { name: 'Edit summary of S01E001' }));
        expect(screen.getByPlaceholderText('Write the summary here…')).toBeInTheDocument();

        // Trigger ResizeObserver height change on the edited card without throwing
        act(() => {
            resizeCallback?.([{ target: firstCard, borderBoxSize: [{ blockSize: 260 }] }]);
        });
        expect(container.querySelector('textarea')).toBeInTheDocument();
    });

    it('keeps edit, save, cancel, regenerate, and delete flows working with unchanged API contracts', async () => {
        let currentSummaries = {
            S01E01: 'Initial summary 1',
            S01E02: 'Initial summary 2',
        };
        api.getSummaries.mockImplementation(async () => ({ data: { ...currentSummaries } }));
        api.updateSummary.mockImplementation(async (_project, ep, content) => {
            currentSummaries = { ...currentSummaries, [ep]: content };
            return { data: { ok: true } };
        });
        api.deleteSummary.mockImplementation(async (_project, ep) => {
            const next = { ...currentSummaries };
            delete next[ep];
            currentSummaries = next;
            return { data: { ok: true } };
        });

        render(
            <EpisodeSummariesPanel
                projectName="ShowA"
                projectSettings={{ context_model: 'gemini-2.5-flash' }}
                embedded
            />
        );
        await flush();

        // Edit + Cancel resets draft on next edit
        fireEvent.click(screen.getByRole('button', { name: 'Edit summary of S01E01' }));
        fireEvent.change(screen.getByPlaceholderText('Write the summary here…'), {
            target: { value: 'Discarded draft' },
        });
        fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
        expect(screen.queryByPlaceholderText('Write the summary here…')).not.toBeInTheDocument();

        fireEvent.click(screen.getByRole('button', { name: 'Edit summary of S01E01' }));
        expect(screen.getByPlaceholderText('Write the summary here…')).toHaveValue('Initial summary 1');

        // Empty save shows validation error and does not call API
        fireEvent.change(screen.getByPlaceholderText('Write the summary here…'), {
            target: { value: '   ' },
        });
        fireEvent.click(screen.getByRole('button', { name: 'Save' }));
        expect(toast.error).toHaveBeenCalledWith('Summary cannot be empty.');
        expect(api.updateSummary).not.toHaveBeenCalled();

        // Valid save calls api.updateSummary with (projectName, epName, draftContent)
        fireEvent.change(screen.getByPlaceholderText('Write the summary here…'), {
            target: { value: 'Updated summary 1' },
        });
        fireEvent.click(screen.getByRole('button', { name: 'Save' }));
        await flush();

        expect(api.updateSummary).toHaveBeenCalledWith('ShowA', 'S01E01', 'Updated summary 1');
        expect(toast.success).toHaveBeenCalledWith('Summary for S01E01 saved.');
        expect(screen.getByText('Updated summary 1')).toBeInTheDocument();

        // Regenerate calls api.generateSummary with (projectName, epName, context_model)
        fireEvent.click(screen.getByRole('button', { name: 'Rewrite summary of S01E02' }));
        await flush();

        expect(api.generateSummary).toHaveBeenCalledWith('ShowA', 'S01E02', 'gemini-2.5-flash');
        expect(jobActions.addJob).toHaveBeenCalledWith(
            'job-123',
            'episode_summary',
            'Generating summary for S01E02 (ShowA)',
            expect.objectContaining({ projectId: 'ShowA', episodeName: 'S01E02' })
        );

        // Deleting an episode currently in edit mode clears editingEp
        fireEvent.click(screen.getByRole('button', { name: 'Edit summary of S01E02' }));
        expect(screen.getByPlaceholderText('Write the summary here…')).toBeInTheDocument();

        fireEvent.click(screen.getByRole('button', { name: 'Delete summary of S01E02' }));
        await flush();

        expect(api.deleteSummary).toHaveBeenCalledWith('ShowA', 'S01E02');
        expect(screen.queryByText('S01E02')).not.toBeInTheDocument();
        expect(screen.queryByPlaceholderText('Write the summary here…')).not.toBeInTheDocument();
    });
});
