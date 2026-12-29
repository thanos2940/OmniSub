import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, CheckCircle2, Info, X, XCircle } from 'lucide-react';

const ToastContext = createContext(null);

export const useToast = () => {
    const context = useContext(ToastContext);
    if (!context) {
        throw new Error('useToast must be used within a ToastProvider');
    }
    return context;
};

export const formatErrorMessage = (err) => {
    if (!err) return '';
    if (typeof err === 'string') return err;
    if (Array.isArray(err)) {
        return err.map(e => (typeof e === 'object' && e?.msg ? `${e.loc ? e.loc.join('.') + ': ' : ''}${e.msg}` : String(e))).join(', ');
    }
    if (typeof err === 'object') {
        if (err.message && typeof err.message === 'string') return err.message;
        if (err.detail) return formatErrorMessage(err.detail);
        if (err.error && typeof err.error === 'string') return err.error;
        try {
            return JSON.stringify(err);
        } catch {
            return String(err);
        }
    }
    return String(err);
};

const MAX_VISIBLE = 4;
const STYLE = {
    success: { icon: CheckCircle2, iconClass: 'text-emerald-500 dark:text-emerald-400' },
    error: { icon: XCircle, iconClass: 'text-rose-500 dark:text-rose-400' },
    warning: { icon: AlertTriangle, iconClass: 'text-amber-500 dark:text-amber-400' },
    info: { icon: Info, iconClass: 'text-sky-500 dark:text-sky-400' },
};
const supportsPopover = typeof HTMLElement !== 'undefined' && Object.hasOwn(HTMLElement.prototype, 'popover');

let toastId = 0;

// Short messages about the outcome of an action. They sit in one "Notifications" region at the bottom right, are read
// out by screen readers, stay while the pointer or the focus is on them, and can be dismissed with their own button.
// The region is a manual popover, so it shows above an open dialog too (a dialog's own error would otherwise be
// hidden behind it).
export const ToastProvider = ({ children }) => {
    const [toasts, setToasts] = useState([]);
    const timers = useRef(new Map());        // id -> { timeout, remaining, started }
    const paused = useRef(false);
    const regionRef = useRef(null);
    const politeLiveRef = useRef(null);
    const assertiveLiveRef = useRef(null);
    const politeTimerRef = useRef(null);
    const assertiveTimerRef = useRef(null);

    const removeToast = useCallback((id) => {
        const timer = timers.current.get(id);
        if (timer) clearTimeout(timer.timeout);
        timers.current.delete(id);
        setToasts(prev => prev.filter(t => t.id !== id));
    }, []);

    const schedule = useCallback((id, ms) => {
        const timer = { remaining: ms, started: Date.now(), timeout: null };
        if (!paused.current) timer.timeout = setTimeout(() => removeToast(id), ms);
        timers.current.set(id, timer);
    }, [removeToast]);

    const announce = useCallback((text, urgent) => {
        if (typeof document !== 'undefined' && typeof document.ariaNotify === 'function') {
            document.ariaNotify(text, { priority: urgent ? 'high' : 'normal' });
            return;
        }
        const live = urgent ? assertiveLiveRef.current : politeLiveRef.current;
        const timerRef = urgent ? assertiveTimerRef : politeTimerRef;
        if (!live) return;
        if (timerRef.current) clearTimeout(timerRef.current);
        live.textContent = '';
        timerRef.current = setTimeout(() => {
            live.textContent = text;
            timerRef.current = null;
        }, 50);   // a change, so it is read even when the text repeats
    }, []);

    const addToast = useCallback((rawMessage, type = 'info', duration = 4000) => {
        const id = ++toastId;
        const message = formatErrorMessage(rawMessage);
        setToasts(prev => [...prev, { id, message, type }].slice(-MAX_VISIBLE));
        if (duration > 0) schedule(id, duration);
        announce(message, type === 'error');
        return id;
    }, [schedule, announce]);

    // Hovering or focusing a toast holds every timer; leaving starts them again with the time they had left.
    const pause = useCallback(() => {
        if (paused.current) return;
        paused.current = true;
        for (const timer of timers.current.values()) {
            clearTimeout(timer.timeout);
            timer.remaining -= Date.now() - timer.started;
        }
    }, []);
    const resume = useCallback(() => {
        if (!paused.current) return;
        paused.current = false;
        for (const [id, timer] of timers.current.entries()) {
            timer.started = Date.now();
            timer.timeout = setTimeout(() => removeToast(id), Math.max(1500, timer.remaining));
        }
    }, [removeToast]);

    useEffect(() => () => {
        for (const t of timers.current.values()) clearTimeout(t.timeout);
        if (politeTimerRef.current) clearTimeout(politeTimerRef.current);
        if (assertiveTimerRef.current) clearTimeout(assertiveTimerRef.current);
    }, []);

    // Shown on top of everything (including a modal dialog opened earlier) while there is something to show.
    const count = toasts.length;
    const lastId = toasts.at(-1)?.id;
    useLayoutEffect(() => {
        const region = regionRef.current;
        if (!region || !supportsPopover) return;
        try {
            if (count === 0) {
                if (region.matches(':popover-open')) region.hidePopover();
            } else {
                if (region.matches(':popover-open')) region.hidePopover();   // re-show: above whatever opened since
                region.showPopover();
            }
        } catch {
            // an old browser without the popover API keeps the fixed-position fallback
        }
    }, [count, lastId]);

    const toast = useMemo(() => ({
        success: (msg, duration) => addToast(msg, 'success', duration),
        error: (msg, duration) => addToast(msg, 'error', duration ?? 7000),
        info: (msg, duration) => addToast(msg, 'info', duration),
        warning: (msg, duration) => addToast(msg, 'warning', duration ?? 6000),
        dismiss: removeToast,
    }), [addToast, removeToast]);

    return (
        <ToastContext.Provider value={toast}>
            {children}
            <div ref={politeLiveRef} className="sr-only" role="status" aria-live="polite" aria-atomic="true" />
            <div ref={assertiveLiveRef} className="sr-only" role="alert" aria-live="assertive" aria-atomic="true" />
            <div
                ref={regionRef}
                role="region"
                aria-label="Notifications"
                {...(supportsPopover ? { popover: 'manual' } : {})}
                onMouseEnter={pause}
                onMouseLeave={resume}
                onFocus={pause}
                onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget)) resume(); }}
                className={`${supportsPopover ? '[&:popover-open]:flex' : 'fixed z-[100] flex'} inset-auto bottom-4 right-4 m-0 w-[min(24rem,calc(100vw-2rem))] flex-col gap-2 overflow-visible border-0 bg-transparent p-0`}
            >
                {toasts.map(t => {
                    const { icon: Icon, iconClass } = STYLE[t.type] || STYLE.info;
                    return (
                        <div
                            key={t.id}
                            className="flex items-start gap-3 rounded-xl border border-gray-200 bg-white px-4 py-3 text-gray-900 shadow-lg motion-safe:animate-[toast-in_180ms_ease-out] dark:border-gray-700 dark:bg-gray-850 dark:text-white"
                        >
                            <Icon size={18} className={`mt-0.5 shrink-0 ${iconClass}`} aria-hidden="true" />
                            <p className="min-w-0 flex-1 break-words text-sm leading-5">{t.message}</p>
                            <button
                                type="button"
                                onClick={() => removeToast(t.id)}
                                aria-label="Dismiss notification"
                                className="-m-1.5 inline-flex h-7 w-7 min-h-6 min-w-6 shrink-0 items-center justify-center rounded-lg text-icon-muted transition-colors hover:bg-gray-100 hover:text-gray-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 dark:hover:bg-gray-800 dark:hover:text-gray-200"
                            >
                                <X size={14} aria-hidden="true" />
                            </button>
                        </div>
                    );
                })}
            </div>
        </ToastContext.Provider>
    );
};
