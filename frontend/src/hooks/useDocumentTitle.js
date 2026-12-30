import { useEffect } from 'react';

export function useDocumentTitle(title, enabled = true) {
    useEffect(() => {
        if (!enabled) return;
        document.title = title ? `${title} - Omnisub` : 'Omnisub';
    }, [title, enabled]);
}
