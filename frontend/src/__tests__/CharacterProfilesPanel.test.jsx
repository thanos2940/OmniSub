import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

// Each card renders one Edit2 icon per render.
const cards = vi.hoisted(() => ({ renders: 0 }));
vi.mock('lucide-react', async (importOriginal) => {
    const actual = await importOriginal();
    return { ...actual, Edit2: (props) => { cards.renders += 1; return <actual.Edit2 {...props} />; } };
});
vi.mock('../api', () => ({
    api: { getCharacters: vi.fn(), updateCharacter: vi.fn(), deleteCharacter: vi.fn(), generateCharacters: vi.fn() },
}));
const toast = { success: vi.fn(), error: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
const dialogs = { confirm: vi.fn() };
vi.mock('../context/DialogContext', () => ({ useDialogs: () => dialogs }));
const jobActions = { addJob: vi.fn() };
const jobStore = { getSnapshot: () => ({ activeJobs: {} }), subscribe: () => () => {} };
vi.mock('../context/JobContext', () => ({ useJobActions: () => jobActions, useJobStore: () => jobStore }));

import { api } from '../api';
import CharacterProfilesPanel from '../components/CharacterProfilesPanel';

const profile = (over = {}) => ({ gender: 'feminine', formality: 'informal', speech_patterns: 'Dry', notes: 'Pilot', ...over });

const show = async (characters) => {
    api.getCharacters.mockImplementation(async () => ({ data: structuredClone(characters) }));
    render(<CharacterProfilesPanel projectName="Show" />);
    await screen.findByText(new RegExp(`^${Object.keys(characters).length} profile`));
};
const click = (name) => fireEvent.click(screen.getByRole('button', { name }));
const type = (label, value) => fireEvent.change(screen.getByLabelText(label), { target: { value } });

describe('CharacterProfilesPanel', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        api.updateCharacter.mockResolvedValue({ data: {} });
        api.deleteCharacter.mockResolvedValue({ data: {} });
        dialogs.confirm.mockResolvedValue(true);
    });

    it('renders none of 200 cards while the form opens, is typed in, and is saved without a change to them', async () => {
        await show(Object.fromEntries(Array.from({ length: 200 }, (_, i) => [`Person ${i + 1}`, profile()])));
        cards.renders = 0;
        // By selector: jsdom takes seconds for each query by role or label among 400 buttons.
        fireEvent.click(document.querySelector('[aria-label="Edit Person 7"]'));
        const speech = document.querySelector('#char-speech');
        expect(speech).toHaveValue('Dry');
        for (let i = 1; i <= 20; i += 1) fireEvent.change(speech, { target: { value: 'x'.repeat(i) } });
        expect(speech).toHaveValue('x'.repeat(20));
        expect(cards.renders).toBe(0);

        fireEvent.click(screen.getByText('Save'));
        await waitFor(() => expect(api.getCharacters).toHaveBeenCalledTimes(2));
        await screen.findByText(/^200 profiles/);
        expect(cards.renders).toBe(0);   // the reload answered with the same profiles
    });

    it('adds a character, by Enter too, and asks for a name first', async () => {
        await show({ Mira: profile() });
        click('Add character');
        const dialog = screen.getByRole('dialog', { name: 'New character' });
        expect(within(dialog).getByLabelText('Name')).toHaveAttribute('data-autofocus');
        click('Save');
        expect(toast.error).toHaveBeenCalledWith('Character name is required.');
        expect(api.updateCharacter).not.toHaveBeenCalled();

        type('Name', 'Tomas');
        type('Gender', 'masculine');
        fireEvent.submit(dialog.querySelector('form'));
        await waitFor(() => expect(api.updateCharacter).toHaveBeenCalledWith('Show', 'Tomas',
            { name: 'Tomas', gender: 'masculine', formality: 'informal', speech_patterns: '', notes: '' }, false));
        await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    });

    it('edits a local profile, and forgets what was typed after Cancel', async () => {
        await show({ Mira: profile() });
        click('Edit Mira');
        expect(screen.getByRole('dialog', { name: 'Edit Mira' })).toBeInTheDocument();
        expect(screen.getByLabelText('Name')).toBeDisabled();
        type('Notes', 'typed and dropped');
        click('Cancel');

        click('Edit Mira');
        expect(screen.getByLabelText('Notes')).toHaveValue('Pilot');
        type('Notes', 'Captain');
        click('Save');
        await waitFor(() => expect(api.updateCharacter).toHaveBeenCalledWith('Show', 'Mira', { ...profile({ notes: 'Captain' }), name: 'Mira' }, false));
    });

    it.each([['For the whole group', true], ['Only for this show', false]])('asks where to save an inherited profile: %s', async (choice, global) => {
        await show({ Mira: profile({ inherited: true, inherited_from: 'Harbour' }) });
        expect(screen.queryByRole('button', { name: 'Delete Mira' })).not.toBeInTheDocument();
        click('Edit Mira');
        type('Notes', 'Captain');
        click('Save');
        expect(screen.getByRole('dialog', { name: 'Save Mira where?' })).toBeInTheDocument();
        expect(api.updateCharacter).not.toHaveBeenCalled();
        click(choice);
        await waitFor(() => expect(api.updateCharacter).toHaveBeenCalledWith('Show', 'Mira', expect.objectContaining({ notes: 'Captain' }), global));
        await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    });

    it('deletes a profile after the question', async () => {
        await show({ Mira: profile() });
        dialogs.confirm.mockResolvedValueOnce(false);
        click('Delete Mira');
        await waitFor(() => expect(dialogs.confirm).toHaveBeenCalledTimes(1));
        expect(api.deleteCharacter).not.toHaveBeenCalled();
        click('Delete Mira');
        await waitFor(() => expect(api.deleteCharacter).toHaveBeenCalledWith('Show', 'Mira'));
    });
});
