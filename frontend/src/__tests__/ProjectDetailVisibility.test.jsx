import { render, act } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const loadDataMock = vi.fn();

vi.mock('../hooks/useProjectDetail', () => ({
    useProjectDetail: () => ({
        project: { name: 'Show', type: 'show', target_language: 'English' },
        episodes: [],
        subprojects: [],
        universe: null,
        tokenSummary: null,
        loading: false,
        error: null,
        loadData: loadDataMock,
        handleSaveSettings: vi.fn(),
        handleUpload: vi.fn(),
        handleDeleteEpisode: vi.fn(),
        handleBatchExtractEmbedded: vi.fn(),
        handleBatchDelete: vi.fn(),
        handleAiAction: vi.fn(),
        handleBatchDownload: vi.fn(),
        handleBatchExportToPath: vi.fn(),
    }),
}));

vi.mock('../context/ToastContext', () => ({
    useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));

vi.mock('../context/JobContext', () => ({
    useJobs: () => ({ addJob: vi.fn(), activeJobs: {}, snapshot: {} }),
    useJobActions: () => ({ addJob: vi.fn() }),
    useJobSelector: (selector) => selector({ activeJobs: {}, snapshot: {} }),
}));

vi.mock('../hooks/useEpisodeSelection', () => ({
    useEpisodeSelection: () => ({
        selectedEpisodes: new Set(),
        setSelectedEpisodes: vi.fn(),
        toggleEpisode: vi.fn(),
        toggleMultiple: vi.fn(),
        selectAll: vi.fn(),
        clearSelection: vi.fn(),
        invertSelection: vi.fn(),
    }),
}));

vi.mock('../hooks/useTranslate', () => ({
    errorText: (_err, fallback) => fallback,
    useEpisodeQueue: () => ({ active: new Map(), refresh: vi.fn() }),
    useTranslate: () => ({ translate: vi.fn(), translateMissing: vi.fn(), busy: false, notice: null, clearNotice: vi.fn() }),
    useTranslationEngine: () => 'agent',
}));

vi.mock('../components/ProjectSettingsModal', () => ({ default: () => null }));
vi.mock('../components/project/modals/ApplyFixesModal', () => ({ default: () => null }));
vi.mock('../components/project/modals/CheckMissingModal', () => ({ default: () => null }));
vi.mock('../components/project/modals/ScriptFixModal', () => ({ default: () => null }));
vi.mock('../components/project/modals/EmbeddedTracksModal', () => ({ default: () => null }));
vi.mock('../components/project/modals/SyncOptionsModal', () => ({ default: () => null }));
vi.mock('../components/project/dialogs/TranslateDialog', () => ({ default: () => null }));
vi.mock('../components/project/dialogs/ExtractDialog', () => ({ default: () => null }));
vi.mock('../components/TermHarvestModal', () => ({ default: () => null }));
vi.mock('../components/project/PriorityControl', () => ({ default: () => null }));
vi.mock('../components/project/tabs/EpisodesTab', () => ({ default: () => null }));
vi.mock('../components/project/UniverseShows', () => ({ default: () => null }));
vi.mock('../components/project/tabs/ContextTab', () => ({ default: () => null }));
vi.mock('../components/project/tabs/GlossaryTab', () => ({ default: () => null }));
vi.mock('../components/project/tabs/HistoryTab', () => ({ default: () => null }));

import ProjectDetail from '../components/ProjectDetail';

const renderProjectDetail = (path = '/project/Show') => render(
    <MemoryRouter initialEntries={[path]}>
        <Routes>
            <Route path="/project/:projectName" element={<ProjectDetail />} />
        </Routes>
    </MemoryRouter>,
);

describe('ProjectDetail hidden-tab refresh deferral', () => {
    beforeEach(() => {
        loadDataMock.mockReset();
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
    });

    afterEach(() => {
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
    });

    it('defers omnisub:agent-submitted and omnisub:sync-completed while hidden and runs one coalesced refresh on visibilitychange', () => {
        renderProjectDetail();
        expect(loadDataMock).not.toHaveBeenCalled();

        // Hide the tab and dispatch multiple matching events -> zero refreshes while hidden.
        Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        act(() => {
            window.dispatchEvent(new CustomEvent('omnisub:agent-submitted', { detail: { project_name: 'Show' } }));
            window.dispatchEvent(new CustomEvent('omnisub:sync-completed', { detail: { project_name: 'Show' } }));
            window.dispatchEvent(new CustomEvent('omnisub:agent-submitted', { detail: {} }));
        });
        expect(loadDataMock).not.toHaveBeenCalled();

        // Visibility event while still hidden does nothing.
        act(() => {
            document.dispatchEvent(new Event('visibilitychange'));
        });
        expect(loadDataMock).not.toHaveBeenCalled();

        // Returning to visible triggers exactly one coalesced silent refresh.
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        act(() => {
            document.dispatchEvent(new Event('visibilitychange'));
        });
        expect(loadDataMock).toHaveBeenCalledTimes(1);
        expect(loadDataMock).toHaveBeenCalledWith(true);

        // Subsequent visibilitychange without new events does not refresh again.
        act(() => {
            document.dispatchEvent(new Event('visibilitychange'));
        });
        expect(loadDataMock).toHaveBeenCalledTimes(1);
    });

    it('ignores events for other projects while hidden and refreshes immediately when visible', () => {
        renderProjectDetail();

        Object.defineProperty(document, 'hidden', { configurable: true, value: true });
        act(() => {
            window.dispatchEvent(new CustomEvent('omnisub:agent-submitted', { detail: { project_name: 'OtherShow' } }));
        });
        Object.defineProperty(document, 'hidden', { configurable: true, value: false });
        act(() => {
            document.dispatchEvent(new Event('visibilitychange'));
        });
        expect(loadDataMock).not.toHaveBeenCalled();

        // Visible tab refreshes immediately.
        act(() => {
            window.dispatchEvent(new CustomEvent('omnisub:sync-completed', { detail: { project_name: 'Show' } }));
        });
        expect(loadDataMock).toHaveBeenCalledTimes(1);
        expect(loadDataMock).toHaveBeenCalledWith(true);
    });
});
