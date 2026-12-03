import { renderHook, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        getProject: vi.fn(() => Promise.resolve({ data: { name: 'Show', type: 'show' } })),
        getProjectTokenSummary: vi.fn(() => Promise.resolve({ data: null })),
        getEpisodes: vi.fn(() => Promise.resolve({ data: [] })),
    },
}));

import { api } from '../api';
import { useProjectDetail } from '../hooks/useProjectDetail';

const flush = () => act(async () => { await Promise.resolve(); await Promise.resolve(); });

describe('useProjectDetail', () => {
    beforeEach(() => api.getProject.mockClear());

    it('reloads only for a completed job of this project', async () => {
        const { rerender } = renderHook(({ activeJobs }) => useProjectDetail({ projectName: 'Show', activeJobs }), {
            initialProps: { activeJobs: {} },
        });
        await flush();
        expect(api.getProject).toHaveBeenCalledTimes(1);

        // Another project's glossary job (a listed type, and "Show" is a substring of its name).
        rerender({ activeJobs: { a: { id: 'a', type: 'create_glossary', status: 'completed', project_name: 'Show 2', description: 'Generating Glossary for Show 2', metadata: { projectId: 'Show 2' } } } });
        await flush();
        expect(api.getProject).toHaveBeenCalledTimes(1);

        rerender({ activeJobs: { b: { id: 'b', type: 'create_glossary', status: 'completed', project_name: 'Show', metadata: { projectId: 'Show' } } } });
        await flush();
        expect(api.getProject).toHaveBeenCalledTimes(2);
    });
});
