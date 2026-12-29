import { useEffect } from 'react';
import { useHref, useLocation, useNavigate } from 'react-router-dom';

// Asks before unsaved edits are left behind inside the app (closing the tab is `beforeunload`'s job). BrowserRouter has
// no useBlocker, so while `dirty` this catches clicks on in-app links (top bar, breadcrumbs, notices), and code that
// navigates by itself goes through confirmLeave(). `ask({ samePage })` answers true or a promise of it.
let guard = null;

export function confirmLeave(to, go) {
    if (!guard) {
        go();
        return;
    }
    const samePage = to.split(/[?#]/)[0] === guard.pathname;
    Promise.resolve(guard.ask({ samePage })).then((ok) => { if (ok) go(); });
}

export function useUnsavedChangesGuard(dirty, ask) {
    const navigate = useNavigate();
    const { pathname } = useLocation();
    const root = useHref('/').replace(/\/$/, '');   // the reverse-proxy path the app is served under, if any

    useEffect(() => {
        if (!dirty) return undefined;
        const mine = { ask, pathname };
        guard = mine;
        const onClick = (e) => {
            if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
            const link = e.target.closest?.('a[href]');
            if (!link || (link.target && link.target !== '_self') || link.hasAttribute('download')) return;
            if (link.getAttribute('href').startsWith('#') || link.protocol !== window.location.protocol || link.host !== window.location.host) return;
            if (root && link.pathname !== root && !link.pathname.startsWith(`${root}/`)) return;
            e.preventDefault();
            e.stopPropagation();
            const to = `${link.pathname.slice(root.length) || '/'}${link.search}${link.hash}`;
            confirmLeave(to, () => navigate(to));
        };
        document.addEventListener('click', onClick, true);
        return () => {
            document.removeEventListener('click', onClick, true);
            if (guard === mine) guard = null;
        };
    }, [dirty, ask, navigate, pathname, root]);
}
