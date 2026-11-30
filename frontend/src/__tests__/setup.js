import '@testing-library/jest-dom/vitest';

// jsdom has <dialog> but not its modal methods: open/close it by the attribute, as a browser would show it.
if (typeof HTMLDialogElement !== 'undefined') {
    const proto = HTMLDialogElement.prototype;
    if (typeof proto.showModal !== 'function') {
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
}
