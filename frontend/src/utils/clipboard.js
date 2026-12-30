// Copies text to the clipboard, falling back to a hidden textarea + document.execCommand('copy')
// on non-HTTPS LAN origins where navigator.clipboard is unavailable or rejected.
export async function copyText(str) {
    if (str == null || str === '') return false;
    const text = String(str);
    if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        try {
            await navigator.clipboard.writeText(text);
            return true;
        } catch {
            // Fall through to execCommand fallback on insecure HTTP LAN origins.
        }
    }
    if (typeof document === 'undefined' || !document.body) return false;
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-9999px';
    ta.style.left = '-9999px';
    ta.style.opacity = '0';
    const prevFocus = document.activeElement;
    // An open modal dialog makes the rest of the page inert: text outside it cannot be selected, so nothing would be copied.
    const host = prevFocus?.closest?.('dialog[open]') || [...document.querySelectorAll('dialog[open]')].pop() || document.body;
    host.appendChild(ta);
    let ok = false;
    try {
        ta.select();
        ta.setSelectionRange(0, text.length);
        ok = typeof document.execCommand === 'function' && document.execCommand('copy') === true;
    } catch {
        ok = false;
    } finally {
        ta.remove();
        if (prevFocus && typeof prevFocus.focus === 'function' && prevFocus.isConnected) {
            prevFocus.focus({ preventScroll: true });
        }
    }
    return ok;
}
