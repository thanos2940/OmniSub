import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../context/DialogContext', () => ({ useDialogs: () => ({ confirm: vi.fn(() => Promise.resolve(true)) }) }));

vi.mock('../api', () => ({
    api: {
        shareUniverseTerms: vi.fn(() => Promise.resolve({ data: { shared: 1 } })),
        changeUniverseMembers: vi.fn(() => Promise.resolve({ data: { linked: ['Gundam Movie'], removed: [] } })),
        createUniverse: vi.fn(() => Promise.resolve({ data: { name: 'Gundam' } })),
        getLibrary: vi.fn(() => Promise.resolve({ data: {
            series: [{ name: 'Gundam 0079', parent_project: 'Gundam' }, { name: 'Code Geass' }],
            movies: [{ name: 'Gundam Movie', arr_media_type: 'movie', parent_project: 'Other Universe' }],
        } })),
    },
}));

import { api } from '../api';
import SharedTermsCard from '../components/project/SharedTermsCard';
import UniverseShows from '../components/project/UniverseShows';
import AddToUniverseModal from '../components/library/AddToUniverseModal';
import { getCachedLibraryProjects, invalidateLibraryCache, seedLibraryCache } from '../utils/libraryCache';

const overview = {
    candidates: [
        { term: 'Amuro', type: 'character', shows: 2, agreed: true, translations: [{ translation: 'Αμούρο', projects: ['Gundam 0079', 'Gundam Zeta'] }] },
        { term: 'Char', type: 'character', shows: 2, agreed: false, translations: [
            { translation: 'Σαρ', projects: ['Gundam 0079'] }, { translation: 'Τσαρ', projects: ['Gundam Zeta'] }] },
    ],
    conflicts: [{ term: 'Zeon', universe: 'Ζέον', projects: [{ name: 'Gundam Zeta', translation: 'Ζίον' }] }],
};

beforeEach(() => {
    vi.clearAllMocks();
    invalidateLibraryCache();
});

describe('SharedTermsCard', () => {
    it('shares a term with the rendering picked where the titles disagree', async () => {
        const onShared = vi.fn();
        render(<MemoryRouter><SharedTermsCard universe="Gundam" overview={overview} onShared={onShared} toast={toast} /></MemoryRouter>);
        fireEvent.click(screen.getByLabelText(/Τσαρ/));
        fireEvent.click(screen.getAllByRole('button', { name: 'Share' })[1]);
        await waitFor(() => expect(api.shareUniverseTerms).toHaveBeenCalledWith('Gundam', [{ term: 'Char', type: 'character', translation: 'Τσαρ' }]));
        expect(onShared).toHaveBeenCalled();
        expect(screen.getByText(/render a universe term their own way/)).toBeInTheDocument();
    });

    it('shows nothing when there is nothing to share', () => {
        const { container } = render(<MemoryRouter><SharedTermsCard universe="Gundam" overview={{ candidates: [], conflicts: [] }} onShared={vi.fn()} toast={toast} /></MemoryRouter>);
        expect(container).toBeEmptyDOMElement();
    });
});

describe('UniverseShows', () => {
    it('links titles picked from the library and says when one moves from another universe', async () => {
        const onChanged = vi.fn();
        render(<MemoryRouter><UniverseShows universe="Gundam" members={[{ name: 'Gundam 0079', episodes: 43, own_terms: 3, inherits: {} }]} onChanged={onChanged} toast={toast} /></MemoryRouter>);
        fireEvent.click(screen.getByRole('button', { name: 'Link titles' }));
        expect(await screen.findByText('moves from Other Universe')).toBeInTheDocument();
        expect(screen.queryByText('Gundam 0079', { selector: 'span' })).toBeNull();   // already in it: not offered
        fireEvent.click(screen.getByRole('checkbox', { name: /Gundam Movie/ }));
        fireEvent.click(screen.getByRole('button', { name: 'Link 1' }));
        await waitFor(() => expect(api.changeUniverseMembers).toHaveBeenCalledWith('Gundam', { add: ['Gundam Movie'] }));
        expect(onChanged).toHaveBeenCalled();
    });
});

describe('AddToUniverseModal', () => {
    it('creates a universe from the titles picked in the library', async () => {
        const onDone = vi.fn();
        render(<MemoryRouter><AddToUniverseModal titles={['Gundam 0079', 'Gundam Zeta']} universes={[]} onClose={vi.fn()} onDone={onDone} /></MemoryRouter>);
        fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Gundam' } });
        fireEvent.click(screen.getByRole('button', { name: 'Create universe' }));
        await waitFor(() => expect(api.createUniverse).toHaveBeenCalledWith('Gundam', ['Gundam 0079', 'Gundam Zeta']));
        expect(onDone).toHaveBeenCalled();
    });
});

describe('UniverseShows and the shared library list (#639)', () => {
    it('picks from the list another page already loaded, which is read again after linking', async () => {
        seedLibraryCache({ series: [{ name: 'Seeded show' }] }, 'W/"1"');
        render(<MemoryRouter><UniverseShows universe="Gundam" members={[]} onChanged={vi.fn()} toast={toast} /></MemoryRouter>);
        fireEvent.click(screen.getAllByRole('button', { name: 'Link titles' })[0]);
        fireEvent.click(await screen.findByRole('checkbox', { name: /Seeded show/ }));
        expect(api.getLibrary).not.toHaveBeenCalled();
        fireEvent.click(screen.getByRole('button', { name: 'Link 1' }));
        await waitFor(() => expect(getCachedLibraryProjects().projects).toBeNull());
    });
});
