// Reduced motion is controlled via the `reduce-motion` class on <html>. index.html sets it before the
// first paint so a reload never flashes animations; this module keeps it following the OS setting
// (`prefers-reduced-motion: reduce`) until the user chooses otherwise, and notifies listeners on change.

const KEY = 'motion';
const listeners = new Set();

function storedMotion() {
    try {
        const motion = localStorage.getItem(KEY);
        return motion === 'reduce' || motion === 'no-preference' ? motion : null;
    } catch {
        return null; // storage blocked (private window): follow the system
    }
}

function systemReducedMotion() {
    return typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

function notify(reduced) {
    for (const listener of listeners) {
        try {
            listener(reduced);
        } catch {
            // isolate subscriber errors
        }
    }
}

// Returns true when reduced motion is currently active (user preference or OS setting).
export function isMotionReduced() {
    const motion = storedMotion();
    return motion ? motion === 'reduce' : systemReducedMotion();
}

// Puts the `reduce-motion` class on <html> for the chosen preference (or the system's). Returns true when reduced.
export function applyMotion() {
    const reduced = isMotionReduced();
    document.documentElement.classList.toggle('reduce-motion', reduced);
    notify(reduced);
    return reduced;
}

// motion: 'reduce' | 'no-preference', or null to follow the system again. Returns true when reduced.
export function setMotion(motion) {
    try {
        if (motion === 'reduce' || motion === 'no-preference') localStorage.setItem(KEY, motion);
        else localStorage.removeItem(KEY);
    } catch {
        // not remembered, but still applied below
    }
    const reduced = motion === 'reduce' ? true : motion === 'no-preference' ? false : systemReducedMotion();
    document.documentElement.classList.toggle('reduce-motion', reduced);
    notify(reduced);
    return reduced;
}

// While no preference is stored, a change of the OS setting is followed at once. Returns the unsubscribe.
export function followSystemMotion() {
    if (typeof window.matchMedia !== 'function') return () => {};
    const query = window.matchMedia('(prefers-reduced-motion: reduce)');
    const onChange = () => {
        if (!storedMotion()) applyMotion();
    };
    query.addEventListener?.('change', onChange);
    return () => query.removeEventListener?.('change', onChange);
}

// Subscribe to reduced-motion state changes. Returns the unsubscribe.
export function subscribeMotion(listener) {
    listeners.add(listener);
    return () => listeners.delete(listener);
}
