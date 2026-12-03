import { Profiler } from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';

vi.mock('../api', () => ({ api: {} }));
const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../components/TermHarvestModal', () => ({ default: () => null }));

import GlossaryEditor from '../components/GlossaryEditor';

const term = (over = {}) => ({ term: 'Ghoul', translation: 'Γκουλ', type: 'concept', gender: 'neuter', ...over });

describe('GlossaryEditor', () => {
    it('settles when rendered without suppressedTerms (no render loop)', async () => {
        let renders = 0;
        await act(async () => {
            render(
                <Profiler id="g" onRender={() => { renders += 1; }}>
                    <GlossaryEditor glossary={{ terms: [term()] }} onSave={() => {}} />
                </Profiler>
            );
        });
        await act(async () => { await new Promise(r => setTimeout(r, 50)); });
        expect(renders).toBeLessThan(5);
    });

    it('keeps an edited term when the parent passes a new glossary, and offers a reload', async () => {
        const { rerender } = render(<GlossaryEditor glossary={{ terms: [term()] }} onSave={() => {}} />);
        const input = screen.getByDisplayValue('Γκουλ');
        fireEvent.change(input, { target: { value: 'Βρικόλακας' } });
        expect(screen.getByDisplayValue('Βρικόλακας')).toBeInTheDocument();

        // Same content, new identity (a refetch): nothing happens.
        rerender(<GlossaryEditor glossary={{ terms: [term()] }} onSave={() => {}} />);
        expect(screen.getByDisplayValue('Βρικόλακας')).toBeInTheDocument();
        expect(screen.queryByText('The glossary changed on the server.')).toBeNull();

        // The server copy really changed: the edit stays, a notice appears.
        rerender(<GlossaryEditor glossary={{ terms: [term(), term({ term: 'Titan', translation: 'Τιτάνας' })] }} onSave={() => {}} />);
        expect(screen.getByDisplayValue('Βρικόλακας')).toBeInTheDocument();
        expect(screen.getByText('The glossary changed on the server.')).toBeInTheDocument();

        fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
        expect(screen.getByDisplayValue('Γκουλ')).toBeInTheDocument();
        expect(screen.getByDisplayValue('Τιτάνας')).toBeInTheDocument();
        expect(screen.queryByText('The glossary changed on the server.')).toBeNull();
    });

    it('keeps the edits unsaved when the save fails, and sends the suppressed terms', async () => {
        const onSave = vi.fn(() => Promise.resolve(false));
        const { rerender } = render(<GlossaryEditor glossary={{ terms: [term()] }} onSave={onSave} suppressedTerms={['Elf']} />);
        fireEvent.change(screen.getByDisplayValue('Γκουλ'), { target: { value: 'Βρικόλακας' } });
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Save glossary/ })); });
        expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ terms: [expect.objectContaining({ translation: 'Βρικόλακας' })] }), false, ['Elf']);

        // Still dirty: a refetch with other content does not wipe the edit.
        rerender(<GlossaryEditor glossary={{ terms: [term({ description: 'x' })] }} onSave={onSave} suppressedTerms={['Elf']} />);
        expect(screen.getByDisplayValue('Βρικόλακας')).toBeInTheDocument();
    });
});
