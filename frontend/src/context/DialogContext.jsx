import { createContext, useCallback, useContext, useMemo, useRef, useState } from 'react';
import { Button, ConfirmDialog, INPUT, Modal } from '../components/ui';

// In-app questions instead of the browser's confirm() and prompt(): styled like the rest, in dark mode too, with the
// safe answer focused for destructive ones. Both return a promise:
//
//   const { confirm, prompt } = useDialogs();
//   if (!(await confirm({ title: 'Delete the profile?', message: '…', confirmLabel: 'Delete', danger: true }))) return;
//   const { confirmed, checked } = await confirm({ …, checkbox: { label: 'Also delete the file', defaultChecked: false } });
//   const text = await prompt({ title: 'Add to the glossary', label: 'English term', defaultValue: line.original });  // null: cancelled
const DialogContext = createContext(null);

export function DialogProvider({ children }) {
    const [question, setQuestion] = useState(null);
    const [text, setText] = useState('');
    const resolver = useRef(null);

    const ask = useCallback((kind, options) => new Promise((resolve) => {
        resolver.current?.(kind === 'prompt' ? null : false);   // a question still open is answered "no"
        resolver.current = resolve;
        if (kind === 'prompt') setText(options.defaultValue ?? '');
        setQuestion({ kind, ...options });
    }), []);

    const finish = useCallback((answer) => {
        const resolve = resolver.current;
        resolver.current = null;
        setQuestion(null);
        resolve?.(answer);
    }, []);

    const api = useMemo(() => ({
        confirm: (options) => ask('confirm', options),
        prompt: (options) => ask('prompt', options),
    }), [ask]);

    const withOption = !!question?.checkbox;
    return (
        <DialogContext.Provider value={api}>
            {children}
            <ConfirmDialog
                open={question?.kind === 'confirm'}
                title={question?.title}
                message={question?.message}
                confirmLabel={question?.confirmLabel}
                cancelLabel={question?.cancelLabel}
                danger={question?.danger}
                checkbox={question?.checkbox}
                onConfirm={(checked) => finish(withOption ? { confirmed: true, checked } : true)}
                onCancel={() => finish(withOption ? { confirmed: false, checked: false } : false)}
            >
                {question?.detail}
            </ConfirmDialog>
            <Modal
                open={question?.kind === 'prompt'}
                title={question?.title}
                onClose={() => finish(null)}
                width="md"
                footer={(
                    <>
                        <Button variant="ghost" onClick={() => finish(null)}>{question?.cancelLabel || 'Cancel'}</Button>
                        <Button variant="primary" type="submit" form="omnisub-prompt" disabled={!text.trim()}>{question?.confirmLabel || 'OK'}</Button>
                    </>
                )}
            >
                <form id="omnisub-prompt" onSubmit={(e) => { e.preventDefault(); if (text.trim()) finish(text.trim()); }} className="space-y-3">
                    {question?.message && <p className="text-sm text-gray-600 dark:text-gray-300">{question.message}</p>}
                    <label className="block space-y-1.5">
                        <span className="block text-sm font-medium text-gray-700 dark:text-gray-300">{question?.label || 'Text'}</span>
                        <input className={INPUT} value={text} onChange={(e) => setText(e.target.value)} placeholder={question?.placeholder} data-autofocus="" />
                    </label>
                </form>
            </Modal>
        </DialogContext.Provider>
    );
}

// Outside the provider (a test rendering one component) the browser's own dialogs stand in.
const FALLBACK = {
    confirm: async (o) => {
        const ok = window.confirm([o.title, o.message].filter(Boolean).join('\n\n'));
        return o.checkbox ? { confirmed: ok, checked: ok && !!o.checkbox.defaultChecked } : ok;
    },
    prompt: async (o) => window.prompt(o.label || o.title, o.defaultValue ?? '') || null,
};

export const useDialogs = () => useContext(DialogContext) || FALLBACK;
