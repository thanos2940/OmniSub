import { useState } from 'react';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('../api', () => ({
    api: {
        fetchAllModels: vi.fn(),
    },
}));

import { api } from '../api';
import ModelCombobox from '../components/ModelCombobox';
import { Field, Modal } from '../components/ui';

const MODELS = [
    { value: 'gemini-2.5-flash', label: 'Gemini 2.5 Flash' },
    { value: 'gemini-2.5-pro', label: 'Gemini 2.5 Pro' },
];

beforeEach(() => {
    vi.clearAllMocks();
    api.fetchAllModels.mockResolvedValue({ data: { gemini: MODELS } });
});

describe('ModelCombobox WAI-ARIA and keyboard navigation', () => {
    it('wires internal label via htmlFor and exposes closed/open combobox ARIA attributes', async () => {
        const onChange = vi.fn();
        render(<ModelCombobox label="Translation model" value="" onChange={onChange} />);

        const input = screen.getByRole('combobox', { name: 'Translation model' });
        expect(input).toHaveAttribute('aria-expanded', 'false');
        expect(input).toHaveAttribute('aria-autocomplete', 'list');
        expect(input).toHaveAttribute('aria-haspopup', 'listbox');
        expect(input).not.toHaveAttribute('aria-controls');
        expect(input).not.toHaveAttribute('aria-activedescendant');

        const toggle = screen.getByRole('button', { name: 'Toggle model list' });
        expect(toggle).toHaveAttribute('tabindex', '-1');
        expect(toggle).toHaveAttribute('aria-expanded', 'false');

        fireEvent.click(toggle);
        const listbox = await screen.findByRole('listbox', { name: 'Translation model options' });
        expect(input).toHaveAttribute('aria-expanded', 'true');
        expect(input).toHaveAttribute('aria-controls', listbox.id);
        expect(toggle).toHaveAttribute('aria-controls', listbox.id);

        await waitFor(() => {
            expect(screen.getAllByRole('option').length).toBe(2);
        });
    });

    it('consumes FieldContext id, aria-describedby, and aria-invalid automatically', () => {
        render(
            <Field label="Fallback model" hint="Used when quota is exhausted." error="Invalid model name">
                <ModelCombobox value="bad" onChange={vi.fn()} />
            </Field>,
        );
        const input = screen.getByRole('combobox', { name: 'Fallback model' });
        expect(input).toHaveAttribute('aria-invalid', 'true');
        expect(input).toHaveAccessibleDescription('Invalid model name');
    });

    it('navigates with ArrowDown, ArrowUp, Enter, and Tab, and supports custom model selection', async () => {
        const onChange = vi.fn();
        render(<ModelCombobox label="Model" value="" onChange={onChange} />);

        const input = screen.getByRole('combobox', { name: 'Model' });
        fireEvent.focus(input);
        await waitFor(() => {
            expect(screen.getAllByRole('option').length).toBe(2);
        });

        fireEvent.keyDown(input, { key: 'ArrowDown' });
        const options = screen.getAllByRole('option');
        expect(input).toHaveAttribute('aria-activedescendant', options[0].id);

        fireEvent.keyDown(input, { key: 'ArrowDown' });
        expect(input).toHaveAttribute('aria-activedescendant', options[1].id);

        fireEvent.keyDown(input, { key: 'ArrowUp' });
        expect(input).toHaveAttribute('aria-activedescendant', options[0].id);

        fireEvent.keyDown(input, { key: 'Enter' });
        expect(onChange).toHaveBeenCalledWith('gemini-2.5-flash');
        expect(input).toHaveAttribute('aria-expanded', 'false');

        // Type custom model and select via keyboard
        fireEvent.change(input, { target: { value: 'gemini-custom-preview' } });
        const customOpt = await screen.findByRole('option', { name: /Use custom model/i });
        fireEvent.keyDown(input, { key: 'ArrowDown' });
        expect(input).toHaveAttribute('aria-activedescendant', customOpt.id);
        fireEvent.keyDown(input, { key: 'Enter' });
        expect(onChange).toHaveBeenLastCalledWith('gemini-custom-preview');
    });

    it('stops Escape propagation while open so parent Modal stays open', async () => {
        const onClose = vi.fn();
        render(
            <Modal open title="Show settings" onClose={onClose}>
                <ModelCombobox label="Model" value="" onChange={vi.fn()} />
            </Modal>,
        );
        const input = screen.getByRole('combobox', { name: 'Model' });
        fireEvent.focus(input);
        expect(await screen.findByRole('listbox')).toBeInTheDocument();

        fireEvent.keyDown(input, { key: 'Escape' });
        expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
        expect(onClose).not.toHaveBeenCalled();
    });

    it('listens for outside clicks only while the list is open', async () => {
        const add = vi.spyOn(document, 'addEventListener');
        const remove = vi.spyOn(document, 'removeEventListener');
        const count = (spy) => spy.mock.calls.filter(([type]) => type === 'mousedown').length;
        const listening = () => count(add) - count(remove);
        try {
            render(<><ModelCombobox label="Model" value="" onChange={vi.fn()} /><ModelCombobox label="Other" value="" onChange={vi.fn()} /><p>outside</p></>);
            expect(count(add)).toBe(0);

            fireEvent.focus(screen.getByRole('combobox', { name: 'Model' }));
            expect(await screen.findByRole('listbox')).toBeInTheDocument();
            await waitFor(() => expect(screen.getAllByRole('option')).toHaveLength(2));
            expect(listening()).toBe(1);

            fireEvent.mouseDown(screen.getByRole('listbox'));
            expect(screen.getByRole('listbox')).toBeInTheDocument();
            fireEvent.mouseDown(screen.getByText('outside'));
            expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
            expect(listening()).toBe(0);
        } finally {
            add.mockRestore();
            remove.mockRestore();
        }
    });

    it('supports explicit empty inherit-global option and reverts override to empty string', async () => {
        function Controlled() {
            const [val, setVal] = useState('gemini-2.5-pro');
            return (
                <>
                    <ModelCombobox
                        label="Translation"
                        value={val}
                        onChange={setVal}
                        placeholder="From Settings: gemini-2.5-flash"
                        inheritLabel="From Settings: gemini-2.5-flash"
                    />
                    <output data-testid="val">{val}</output>
                </>
            );
        }

        render(<Controlled />);
        const input = screen.getByRole('combobox', { name: 'Translation' });
        expect(input).toHaveValue('gemini-2.5-pro');

        fireEvent.change(input, { target: { value: '' } });
        const inheritOption = await screen.findByRole('option', { name: /From Settings: gemini-2\.5-flash/i });
        fireEvent.click(inheritOption);

        expect(screen.getByTestId('val')).toHaveTextContent('');
        expect(input).toHaveValue('');
    });
});
