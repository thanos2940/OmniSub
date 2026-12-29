import '@testing-library/jest-dom/vitest';

// Node 25+ has its own experimental localStorage/sessionStorage globals: without --localstorage-file they are
// undefined, and they hide jsdom's (vitest does not replace a global Node already defines). Put jsdom's back.
if (globalThis.jsdom?.window) {
    for (const key of ['localStorage', 'sessionStorage']) {
        const storage = globalThis.jsdom.window[key];
        if (storage && globalThis[key] !== storage) {
            Object.defineProperty(globalThis, key, { configurable: true, enumerable: true, writable: true, value: storage });
        }
    }
}

// jsdom has <dialog> but not its modal methods: open/close it by the attribute, as a browser would show it.
if (typeof HTMLDialogElement !== 'undefined') {
    const proto = HTMLDialogElement.prototype;
    let polyfilled = false;
    if (typeof proto.showModal !== 'function') {
        polyfilled = true;
        proto.showModal = function showModal() { this.setAttribute('open', ''); };
    }
    if (typeof proto.show !== 'function') {
        proto.show = function show() { this.setAttribute('open', ''); };
    }
    if (typeof proto.close !== 'function') {
        proto.close = function close() {
            if (!this.hasAttribute('open')) return;
            this.removeAttribute('open');
            this.dispatchEvent(new Event('close'));
        };
    }
    // Mirror browser Escape -> cancel event on the topmost open <dialog> when showModal is polyfilled.
    if (polyfilled && typeof window !== 'undefined') {
        window.addEventListener('keydown', (e) => {
            if (e.key !== 'Escape' || e.defaultPrevented) return;
            const dialogs = document.querySelectorAll('dialog[open]');
            const top = dialogs[dialogs.length - 1];
            if (!top) return;
            const cancelEvent = new Event('cancel', { cancelable: true });
            const notPrevented = top.dispatchEvent(cancelEvent);
            if (notPrevented) top.close();
        });
    }
}
