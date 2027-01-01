import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('../api', () => ({
    api: { getLibrary: vi.fn(), getSettings: vi.fn(async () => ({ data: {} })), updateProject: vi.fn(async () => ({ data: {} })) },
}));
vi.mock('../components/project/QualityTools', () => ({ default: () => null }));

import { api } from '../api';
import ProjectSettingsModal from '../components/ProjectSettingsModal';
import { getCachedLibraryProjects, invalidateLibraryCache, seedLibraryCache } from '../utils/libraryCache';

const project = { name: 'Show', target_language: 'Greek', target_languages: ['Greek'], parent_project: 'Universe 1', settings: {} };

describe('ProjectSettingsModal universe options', () => {
    let reads;
    beforeEach(() => {
        reads = 0;
        invalidateLibraryCache();
        // Titles that count every look at their name or type.
        const title = (name, type) => ({ get name() { reads += 1; return name; }, get type() { reads += 1; return type; } });
        api.getLibrary.mockResolvedValue({ data: {
            universes: [title('Universe 1', 'parent'), title('Universe 2', 'parent')],
            series: Array.from({ length: 500 }, (_, i) => title(`Title ${i + 1}`, 'series')),
        } });
    });

    it('goes through none of 500 titles while another field is typed in, and keeps the choice', async () => {
        const onSave = vi.fn(async () => true);
        render(<ProjectSettingsModal isOpen project={project} onClose={vi.fn()} onSave={onSave} />);
        const select = screen.getByLabelText('Part of');
        await waitFor(() => expect(select.querySelectorAll('option')).toHaveLength(503));
        expect([...select.querySelectorAll('optgroup')].map(g => [g.label, g.children.length])).toEqual([
            ['Universes', 2], ['Another title (its glossary becomes the shared one)', 500],
        ]);
        expect(select).toHaveValue('Universe 1');

        reads = 0;
        const input = screen.getByLabelText('Also translate into');
        for (let i = 1; i <= 20; i += 1) fireEvent.change(input, { target: { value: 'S'.repeat(i) } });
        expect(input).toHaveValue('S'.repeat(20));
        expect(reads).toBe(0);
        expect(select).toHaveValue('Universe 1');

        fireEvent.change(select, { target: { value: 'Title 42' } });
        expect(select).toHaveValue('Title 42');
        fireEvent.click(screen.getByRole('button', { name: 'Save' }));
        await waitFor(() => expect(onSave).toHaveBeenCalledWith(expect.anything(), 'Title 42'));
    });

    it('still offers no universe when the library cannot be read', async () => {
        api.getLibrary.mockRejectedValue(new Error('offline'));
        render(<ProjectSettingsModal isOpen project={{ ...project, parent_project: null }} onClose={vi.fn()} onSave={vi.fn()} />);
        await waitFor(() => expect(api.getLibrary).toHaveBeenCalled());
        const options = screen.getByLabelText('Part of').querySelectorAll('option');
        expect(options).toHaveLength(1);
        expect(options[0]).toHaveTextContent('No universe: this title stands alone');
    });
});

describe('ProjectSettingsModal and the shared library list (#639)', () => {
    it('uses the list another page already loaded, and has it read again after saving', async () => {
        api.getLibrary.mockReset();
        seedLibraryCache({ universes: [{ name: 'Seeded universe', type: 'parent' }], series: [{ name: 'Seeded show' }] }, 'W/"1"');
        render(<ProjectSettingsModal isOpen project={{ ...project, parent_project: null }} onClose={vi.fn()} onSave={vi.fn(async () => true)} />);
        await waitFor(() => expect(screen.getByLabelText('Part of').querySelectorAll('option')).toHaveLength(3));
        expect(api.getLibrary).not.toHaveBeenCalled();
        fireEvent.click(screen.getByRole('button', { name: 'Save' }));
        await waitFor(() => expect(getCachedLibraryProjects().projects).toBeNull());
    });
});
