// Shared building blocks for every page, so the app reads as one thing: page header, cards, tabs,
// buttons, status chips, empty states, overflow menus and form fields. Light and dark (system setting).
import { forwardRef, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Link } from 'react-router-dom';
import { AlertTriangle, Check, CheckCircle2, ChevronRight, Copy, Info, Loader2, MoreHorizontal, X, XCircle } from 'lucide-react';
import { copyText } from '../../utils/clipboard';
import { FieldContext } from './fieldContext';

const cx = (...parts) => parts.filter(Boolean).join(' ');

// ------------------------------------------------------------------ buttons

const BUTTON_VARIANTS = {
    primary: 'bg-indigo-600 text-white hover:bg-indigo-500 active:bg-indigo-700 disabled:bg-indigo-600/50 shadow-sm',
    secondary: 'bg-white text-gray-800 border border-gray-250 hover:bg-gray-50 active:bg-gray-100 dark:bg-gray-800 dark:text-gray-100 dark:border-gray-700 dark:hover:bg-gray-750',
    ghost: 'text-gray-600 hover:bg-gray-100 hover:text-gray-900 active:bg-gray-150 dark:text-gray-300 dark:hover:bg-gray-800 dark:hover:text-white',
    danger: 'bg-white text-rose-600 border border-rose-200 hover:bg-rose-50 active:bg-rose-100 dark:bg-gray-800 dark:text-rose-400 dark:border-rose-900/60 dark:hover:bg-rose-950/40',
    dangerSolid: 'bg-badge-danger text-white hover:bg-rose-700 active:bg-rose-800 disabled:bg-badge-danger/50 shadow-sm',
};
const BUTTON_SIZES = {
    sm: 'h-8 px-2.5 text-xs gap-1.5',
    md: 'h-9 px-3.5 text-sm gap-2',
};

export const Button = forwardRef(function Button({ variant = 'secondary', size = 'md', icon: Icon, loading = false, className, children, type = 'button', ...rest }, ref) {
    return (
        <button
            ref={ref}
            type={type}
            className={cx(
                'inline-flex items-center justify-center rounded-lg font-medium transition-colors whitespace-nowrap',
                'focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 focus-visible:ring-offset-1 dark:focus-visible:ring-offset-gray-900',
                'disabled:cursor-not-allowed disabled:opacity-60',
                BUTTON_VARIANTS[variant] || BUTTON_VARIANTS.secondary, BUTTON_SIZES[size], className,
            )}
            disabled={loading || rest.disabled}
            aria-busy={loading || undefined}
            {...rest}
        >
            {loading ? <Loader2 className="motion-safe:animate-spin" size={size === 'sm' ? 14 : 16} aria-hidden="true" /> : Icon && <Icon size={size === 'sm' ? 14 : 16} aria-hidden="true" />}
            {children}
        </button>
    );
});

export const IconButton = forwardRef(function IconButton({ icon: Icon, label, className, size = 16, density = 'default', ...rest }, ref) {
    const dim = density === 'compact' ? 'h-6 w-6 rounded' : 'h-8 w-8 rounded-lg';
    return (
        <button
            ref={ref}
            type="button"
            aria-label={label}
            title={label}
            className={cx(
                'inline-flex items-center justify-center text-gray-500 transition-colors',
                'hover:bg-gray-100 hover:text-gray-900 active:bg-gray-150 dark:text-gray-400 dark:hover:bg-gray-800 dark:hover:text-white',
                'focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 disabled:opacity-50',
                dim,
                className,
            )}
            {...rest}
        >
            <Icon size={size} aria-hidden="true" />
        </button>
    );
});

// ------------------------------------------------------------------ page structure

export function Page({ children, width = 'wide', className }) {
    const max = width === 'narrow' ? 'max-w-4xl' : width === 'full' ? 'max-w-none' : 'max-w-7xl';
    return <div className={cx('mx-auto w-full px-4 py-6 sm:px-6 lg:px-8', max, className)}>{children}</div>;
}

export function PageHeader({ title, subtitle, actions, breadcrumb, children }) {
    return (
        <header className="mb-6 space-y-3">
            {breadcrumb?.length > 0 && (
                <nav aria-label="Breadcrumb" className="flex items-center gap-1 text-sm text-gray-500 dark:text-gray-400">
                    {breadcrumb.map((crumb, i) => {
                        const isLast = i === breadcrumb.length - 1;
                        return (
                            <span key={crumb.label} className="flex items-center gap-1">
                                {i > 0 && <ChevronRight size={14} className="text-icon-muted" aria-hidden="true" />}
                                {crumb.to ? (
                                    <Link to={crumb.to} className="hover:text-gray-900 dark:hover:text-white">{crumb.label}</Link>
                                ) : (
                                    <span aria-current={isLast ? 'page' : undefined}>{crumb.label}</span>
                                )}
                            </span>
                        );
                    })}
                </nav>
            )}
            <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="min-w-0">
                    <h1 className="truncate text-2xl font-bold text-gray-900 dark:text-white">{title}</h1>
                    {subtitle && <p className="mt-1 text-sm text-gray-500 dark:text-gray-400">{subtitle}</p>}
                </div>
                {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
            </div>
            {children}
        </header>
    );
}

export function Card({ title, subtitle, actions, children, padded = true, className, bodyClassName }) {
    return (
        <section className={cx('rounded-xl border border-gray-200 bg-white dark:border-gray-750 dark:bg-gray-850', className)}>
            {(title || actions) && (
                <div className="flex flex-wrap items-start justify-between gap-3 border-b border-gray-100 px-4 py-3 dark:border-gray-750 sm:px-5">
                    <div className="min-w-0">
                        {title && <h2 className="text-sm font-semibold text-gray-900 dark:text-white">{title}</h2>}
                        {subtitle && <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">{subtitle}</p>}
                    </div>
                    {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
                </div>
            )}
            <div className={cx(padded && 'p-4 sm:p-5', bodyClassName)}>{children}</div>
        </section>
    );
}

export function Stat({ label, value, hint, tone = 'neutral' }) {
    const toneText = { neutral: 'text-gray-900 dark:text-white', success: 'text-emerald-600 dark:text-emerald-400', warning: 'text-amber-600 dark:text-amber-400', danger: 'text-rose-600 dark:text-rose-400', accent: 'text-indigo-600 dark:text-indigo-400' }[tone];
    return (
        <div className="min-w-0">
            <div className="text-xs font-medium uppercase tracking-wide text-gray-500 dark:text-gray-400">{label}</div>
            <div className={cx('mt-1 text-xl font-semibold tabular-nums', toneText)}>{value}</div>
            {hint && <div className="mt-0.5 truncate text-xs text-gray-500 dark:text-gray-400">{hint}</div>}
        </div>
    );
}

// ------------------------------------------------------------------ tabs

// Wraps instead of scrolling sideways; below `sm` it becomes a select. One Tab stop: the arrow keys, Home and End
// move between the tabs and Enter or Space opens one (selection waits for activation, since it changes the URL).
export function Tabs({ tabs, value, onChange, className, label = 'Sections', idPrefix }) {
    const visible = tabs.filter(t => !t.hidden);
    const selectId = useId();
    const generatedPrefix = useId();
    const prefix = idPrefix || generatedPrefix;
    const listRef = useRef(null);
    const onKeyDown = (e) => {
        const keys = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 };
        const buttons = [...(listRef.current?.querySelectorAll('[role="tab"]') || [])];
        const at = buttons.indexOf(document.activeElement);
        if (at < 0) return;
        let next = null;
        if (e.key in keys) next = (at + keys[e.key] + buttons.length) % buttons.length;
        else if (e.key === 'Home') next = 0;
        else if (e.key === 'End') next = buttons.length - 1;
        if (next == null) return;
        e.preventDefault();
        buttons[next].focus();
    };
    return (
        <div className={cx('mb-5', className)}>
            <label className="sr-only" htmlFor={selectId}>{label}</label>
            <select
                id={selectId}
                className={cx(INPUT, 'sm:hidden')}
                value={value}
                onChange={e => onChange(e.target.value)}
            >
                {visible.map(t => <option key={t.id} value={t.id}>{t.label}{t.count != null ? ` (${t.count})` : ''}</option>)}
            </select>
            <div ref={listRef} role="tablist" aria-label={label} onKeyDown={onKeyDown} className="hidden flex-wrap gap-1 border-b border-gray-200 dark:border-gray-750 sm:flex">
                {visible.map(t => {
                    const active = t.id === value;
                    const Icon = t.icon;
                    return (
                        <button
                            key={t.id}
                            id={`${prefix}-tab-${t.id}`}
                            type="button"
                            role="tab"
                            aria-selected={active}
                            aria-controls={`${prefix}-panel-${t.id}`}
                            tabIndex={active ? 0 : -1}
                            onClick={() => onChange(t.id)}
                            className={cx(
                                '-mb-px inline-flex items-center gap-2 rounded-t-md border-b-2 px-3 py-2 text-sm font-medium transition-colors',
                                'focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-indigo-500',
                                active
                                    ? 'border-indigo-600 text-indigo-600 dark:border-indigo-400 dark:text-indigo-400'
                                    : 'border-transparent text-gray-500 hover:border-gray-300 hover:text-gray-800 dark:text-gray-400 dark:hover:text-gray-200',
                            )}
                        >
                            {Icon && <Icon size={16} aria-hidden="true" />}
                            {t.label}
                            {t.count != null && (
                                <span className={cx('rounded-full px-1.5 text-xs tabular-nums', active ? 'bg-indigo-100 text-indigo-700 dark:bg-indigo-950 dark:text-indigo-300' : 'bg-gray-100 text-gray-600 dark:bg-gray-800 dark:text-gray-400')}>
                                    {t.count}
                                </span>
                            )}
                        </button>
                    );
                })}
            </div>
        </div>
    );
}

export function TabPanel({ idPrefix, tabId, id, labelledBy, className, children, ...rest }) {
    const panelId = id || (idPrefix && tabId ? `${idPrefix}-panel-${tabId}` : undefined);
    const labelId = labelledBy || (idPrefix && tabId ? `${idPrefix}-tab-${tabId}` : undefined);
    return (
        <div
            role="tabpanel"
            id={panelId}
            aria-labelledby={labelId}
            tabIndex={0}
            className={cx('focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 rounded-lg', className)}
            {...rest}
        >
            {children}
        </div>
    );
}

// ------------------------------------------------------------------ status

const CHIP_TONES = {
    neutral: 'bg-gray-100 text-gray-700 dark:bg-gray-800 dark:text-gray-300',
    success: 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300',
    warning: 'bg-amber-50 text-amber-700 dark:bg-amber-950/50 dark:text-amber-300',
    danger: 'bg-rose-50 text-rose-700 dark:bg-rose-950/50 dark:text-rose-300',
    info: 'bg-sky-50 text-sky-700 dark:bg-sky-950/50 dark:text-sky-300',
    accent: 'bg-indigo-50 text-indigo-700 dark:bg-indigo-950/50 dark:text-indigo-300',
};

const SOLID_CHIP_TONES = {
    neutral: 'bg-gray-700 text-white dark:bg-gray-600 dark:text-white',
    success: 'bg-emerald-700 text-white',
    warning: 'bg-badge-warning text-white',
    danger: 'bg-badge-danger text-white',
    info: 'bg-sky-700 text-white',
    accent: 'bg-indigo-700 text-white',
    selected: 'bg-badge-selected text-white',
};

export function StatusChip({ tone = 'neutral', variant = 'subtle', icon: Icon, spinning = false, children, title, className }) {
    const palette = variant === 'solid' ? SOLID_CHIP_TONES : CHIP_TONES;
    return (
        <span title={title} className={cx('inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium', palette[tone] || palette.neutral, className)}>
            {Icon && <Icon size={12} className={spinning ? 'motion-safe:animate-spin' : undefined} aria-hidden="true" />}
            {children}
        </span>
    );
}

export function CountBadge({ tone = 'danger', children, className, ...rest }) {
    return (
        <StatusChip
            tone={tone}
            variant="solid"
            className={cx('px-1.5 font-semibold tabular-nums', className)}
            {...rest}
        >
            {children}
        </StatusChip>
    );
}

export function ConformanceMetric({ label, value, limit, pass, className }) {
    const Icon = pass ? CheckCircle2 : AlertTriangle;
    const statusText = pass ? 'Pass' : 'Exceeds limit';
    return (
        <div className={cx('flex flex-col', className)}>
            <span className="text-muted text-[10px] uppercase font-bold tracking-wider">{label}</span>
            <span className={cx('inline-flex items-center gap-1 font-mono text-sm font-bold', pass ? 'text-status-pass' : 'text-status-fail')}>
                <Icon size={14} className="shrink-0" aria-hidden="true" />
                <span>{value} / {limit}</span>
                <span className="sr-only"> ({statusText})</span>
            </span>
        </div>
    );
}

export function ProgressBar({ value, max = 100, tone = 'accent', label, labelledBy, className }) {
    const pct = max > 0 ? Math.min(100, Math.max(0, (value / max) * 100)) : 0;
    const bar = { accent: 'bg-indigo-500', success: 'bg-emerald-500', warning: 'bg-amber-500', danger: 'bg-rose-500' }[tone];
    if (import.meta.env?.DEV && import.meta.env?.MODE !== 'test' && !label && !labelledBy) {
        console.warn('ProgressBar should receive a `label` or `labelledBy` prop for accessibility.');
    }
    return (
        <div
            className={cx('h-1.5 w-full overflow-hidden rounded-full bg-gray-100 dark:bg-gray-800', className)}
            role="progressbar"
            aria-label={label}
            aria-labelledby={labelledBy}
            aria-valuenow={Math.round(pct)}
            aria-valuemin={0}
            aria-valuemax={100}
        >
            <div className={cx('h-full rounded-full transition-all', bar)} style={{ width: `${pct}%` }} />
        </div>
    );
}

export function EmptyState({ icon: Icon, title, description, action, className }) {
    return (
        <div className={cx('flex flex-col items-center justify-center px-6 py-12 text-center', className)}>
            {Icon && <Icon size={32} className="mb-3 text-gray-300 dark:text-gray-600" />}
            <h3 className="text-sm font-semibold text-gray-900 dark:text-white">{title}</h3>
            {description && <p className="mt-1 max-w-md text-sm text-gray-500 dark:text-gray-400">{description}</p>}
            {action && <div className="mt-4">{action}</div>}
        </div>
    );
}

// ------------------------------------------------------------------ menus

// A "…" button with a short list of secondary actions. Items: {label, icon, onClick, danger, disabled, hidden}.
// Opens below its button, or above it when there is no room below (a bar docked at the bottom of the screen,
// the last rows of a list). Keyboard: Enter, Space or ArrowDown on the button opens it on the first item; the arrow
// keys, Home and End move; Escape closes it and returns to the button; Tab leaves it closed.
export function OverflowMenu({ items, label = 'More actions', align = 'right', icon = MoreHorizontal }) {
    const [open, setOpen] = useState(false);
    const [menuStyle, setMenuStyle] = useState(null);
    const [up, setUp] = useState(false);
    const ref = useRef(null);
    const menuRef = useRef(null);
    const triggerRef = useRef(null);
    const enterOnOpen = useRef(false);   // opened from the keyboard: focus goes into the menu
    const menuId = useId();
    const visible = items.filter(i => i && !i.hidden);

    const menuItems = () => [...(menuRef.current?.querySelectorAll('[role="menuitem"]:not(:disabled)') || [])];
    const close = (refocus) => {
        setOpen(false);
        if (refocus) triggerRef.current?.focus();
    };

    useLayoutEffect(() => {
        if (!open) { setUp(false); setMenuStyle(null); return; }
        const menu = menuRef.current?.getBoundingClientRect();
        const button = triggerRef.current?.getBoundingClientRect() || ref.current?.getBoundingClientRect();
        if (menu && button) {
            const roomBelow = window.innerHeight - button.bottom;
            const openUp = menu.height + 8 > roomBelow && button.top > roomBelow;
            setUp(openUp);
            const nextStyle = { position: 'fixed' };
            if (openUp) {
                nextStyle.bottom = Math.max(8, window.innerHeight - button.top + 4);
            } else {
                nextStyle.top = Math.max(8, button.bottom + 4);
            }
            if (align === 'right') {
                nextStyle.right = Math.max(8, window.innerWidth - button.right);
            } else {
                nextStyle.left = Math.max(8, Math.min(button.left, window.innerWidth - menu.width - 8));
            }
            setMenuStyle(nextStyle);
        }
        if (enterOnOpen.current) {
            enterOnOpen.current = false;
            menuItems()[0]?.focus();
        }
    }, [open, align]);

    useEffect(() => {
        if (!open) return undefined;
        const isInside = (target) => (ref.current && ref.current.contains(target)) || (menuRef.current && menuRef.current.contains(target));
        const onDown = e => { if (!isInside(e.target)) setOpen(false); };
        const onFocus = e => { if (!isInside(e.target)) setOpen(false); };
        const onScroll = e => { if (menuRef.current && menuRef.current.contains(e.target)) return; setOpen(false); };
        const onResize = () => setOpen(false);
        document.addEventListener('mousedown', onDown);
        document.addEventListener('focusin', onFocus);
        window.addEventListener('scroll', onScroll, true);
        window.addEventListener('resize', onResize);
        return () => {
            document.removeEventListener('mousedown', onDown);
            document.removeEventListener('focusin', onFocus);
            window.removeEventListener('scroll', onScroll, true);
            window.removeEventListener('resize', onResize);
        };
    }, [open]);

    const onTriggerKey = (e) => {
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            e.preventDefault();
            if (open) (e.key === 'ArrowDown' ? menuItems()[0] : menuItems().at(-1))?.focus();
            else { enterOnOpen.current = true; setOpen(true); }
        } else if (e.key === 'Escape' && open) {
            e.preventDefault();
            close(true);
        }
    };
    const onMenuKey = (e) => {
        const list = menuItems();
        const at = list.indexOf(document.activeElement);
        let next = null;
        if (e.key === 'ArrowDown') next = (at + 1) % list.length;
        else if (e.key === 'ArrowUp') next = (at - 1 + list.length) % list.length;
        else if (e.key === 'Home') next = 0;
        else if (e.key === 'End') next = list.length - 1;
        else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(true); return; }
        else if (e.key === 'Tab') { setOpen(false); return; }
        if (next == null) return;
        e.preventDefault();
        list[next]?.focus();
    };

    if (!visible.length) return null;
    const menuEl = open ? (
        <div
            id={menuId}
            ref={menuRef}
            role="menu"
            aria-label={label}
            onKeyDown={onMenuKey}
            style={menuStyle || { position: 'fixed', visibility: 'hidden' }}
            className={cx(
                'z-50 max-h-[70vh] min-w-[13rem] overflow-y-auto rounded-xl border border-gray-200 bg-white p-1 shadow-lg dark:border-gray-700 dark:bg-gray-850',
                'motion-safe:animate-[menu-in_120ms_ease-out]',
                up ? 'origin-bottom-right' : 'origin-top-right',
            )}
        >
            {visible.map(item => {
                const Icon = item.icon;
                return (
                    <button
                        key={item.label}
                        type="button"
                        role="menuitem"
                        tabIndex={-1}
                        disabled={item.disabled}
                        onClick={(e) => { close(e.detail === 0); item.onClick?.(); }}
                        onPointerMove={(e) => { if (document.activeElement !== e.currentTarget) e.currentTarget.focus({ preventScroll: true }); }}
                        className={cx(
                            'flex w-full items-center gap-2 rounded-lg px-3 py-2 text-left text-sm outline-none disabled:opacity-50',
                            item.danger
                                ? 'text-rose-600 hover:bg-rose-50 focus:bg-rose-50 dark:text-rose-400 dark:hover:bg-rose-950/40 dark:focus:bg-rose-950/40'
                                : 'text-gray-700 hover:bg-gray-100 focus:bg-gray-100 dark:text-gray-200 dark:hover:bg-gray-800 dark:focus:bg-gray-800',
                        )}
                    >
                        {Icon && <Icon size={15} className="shrink-0" aria-hidden="true" />}
                        {item.label}
                    </button>
                );
            })}
        </div>
    ) : null;
    return (
        <div className="relative inline-block" ref={ref}>
            <IconButton
                ref={triggerRef}
                icon={icon}
                label={label}
                aria-haspopup="menu"
                aria-expanded={open}
                aria-controls={open ? menuId : undefined}
                onKeyDown={onTriggerKey}
                // A click from the keyboard (Enter, Space) has no pointer position (detail 0): enter the menu then.
                onClick={(e) => { if (!open && e.detail === 0) enterOnOpen.current = true; setOpen(o => !o); }}
                className={open ? 'bg-gray-100 text-gray-900 dark:bg-gray-800 dark:text-white' : undefined}
            />
            {menuEl && (typeof document !== 'undefined' ? createPortal(menuEl, document.body) : menuEl)}
        </div>
    );
}

// ------------------------------------------------------------------ forms

export const INPUT = 'block w-full rounded-lg border border-gray-250 bg-white px-3 py-2 text-sm text-gray-900 placeholder-muted '
    + 'focus:border-indigo-500 focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-indigo-600 '
    + 'dark:border-gray-700 dark:bg-gray-900 dark:text-white dark:focus-visible:ring-indigo-400 disabled:opacity-60';

export function Field({ label, hint, error, children, htmlFor, className }) {
    const autoId = useId();
    const controlId = htmlFor || autoId;
    const errorId = error ? `${controlId}-error` : undefined;
    const hintId = !error && hint ? `${controlId}-hint` : undefined;
    const describedBy = errorId || hintId;
    const invalid = Boolean(error);
    const contextValue = { id: controlId, errorId, hintId, describedBy, invalid };
    const controlProps = {
        id: controlId,
        'aria-describedby': describedBy,
        'aria-invalid': invalid || undefined,
    };

    return (
        <FieldContext.Provider value={contextValue}>
            <div className={cx('space-y-1.5', className)}>
                {label && <label htmlFor={controlId} className="block text-sm font-medium text-gray-700 dark:text-gray-300">{label}</label>}
                {typeof children === 'function' ? children(controlProps) : children}
                {error ? <p id={errorId} role="alert" className="text-xs text-rose-600 dark:text-rose-400">{error}</p>
                    : hint && <p id={hintId} className="text-xs text-gray-500 dark:text-gray-400">{hint}</p>}
            </div>
        </FieldContext.Provider>
    );
}

export function Toggle({ checked, onChange, label, description, disabled }) {
    const id = useId();
    return (
        <div className="flex items-start justify-between gap-4">
            <div className="min-w-0">
                <label htmlFor={id} className="text-sm font-medium text-gray-900 dark:text-white">{label}</label>
                {description && <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">{description}</p>}
            </div>
            <button
                id={id}
                type="button"
                role="switch"
                aria-checked={!!checked}
                disabled={disabled}
                onClick={() => onChange(!checked)}
                className={cx(
                    'relative inline-flex h-6 w-11 shrink-0 rounded-full transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 disabled:opacity-50',
                    checked ? 'bg-indigo-600' : 'bg-gray-300 dark:bg-gray-700',
                )}
            >
                <span className={cx('inline-block h-5 w-5 translate-y-0.5 rounded-full bg-white shadow transition-transform', checked ? 'translate-x-5' : 'translate-x-0.5')} />
            </button>
        </div>
    );
}

// Exclusive choices built on native <fieldset> + sr-only <input type="radio"> so browsers handle
// single-Tab-stop focus, arrow-key navigation, disabled-option skipping, and radio semantics automatically.
// Variants: 'grid' (default), 'cards', 'stack', 'segmented'.
// Options: { id, label, description, disabled, title, icon, activeClassName, render }.
export function ChoiceGroup({
    label,
    ariaLabel,
    hideLegend = false,
    value,
    onChange,
    options,
    variant = 'grid',
    columns,
    disabled = false,
    className,
    listClassName,
}) {
    const name = useId();
    const legendText = label || ariaLabel;

    if (variant === 'segmented') {
        return (
            <fieldset className={cx('inline-block', className)} disabled={disabled}>
                {legendText && (
                    <legend className={hideLegend || !label ? 'sr-only' : 'mb-1.5 text-sm font-medium text-gray-700 dark:text-gray-300'}>
                        {legendText}
                    </legend>
                )}
                <div className={cx('inline-flex flex-wrap gap-0.5 rounded-lg border border-gray-200 bg-gray-50 p-0.5 dark:border-gray-700 dark:bg-gray-900/50', listClassName)}>
                    {options.map(o => {
                        const active = o.id === value;
                        const isDisabled = disabled || !!o.disabled;
                        const Icon = o.icon;
                        return (
                            <label
                                key={o.id}
                                title={o.title}
                                className={cx(
                                    'inline-flex cursor-pointer items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
                                    'focus-within:ring-2 focus-within:ring-indigo-500 has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-indigo-500',
                                    isDisabled && 'cursor-not-allowed opacity-60',
                                    active
                                        ? (o.activeClassName || 'bg-indigo-600 text-white')
                                        : 'text-gray-600 hover:bg-white hover:text-gray-900 dark:text-gray-300 dark:hover:bg-gray-800 dark:hover:text-white',
                                )}
                            >
                                <input
                                    type="radio"
                                    className="sr-only"
                                    name={name}
                                    value={o.id}
                                    checked={active}
                                    disabled={isDisabled}
                                    onChange={() => !active && onChange(o.id)}
                                />
                                {Icon && <Icon size={13} aria-hidden="true" />}
                                <span>{o.label}</span>
                            </label>
                        );
                    })}
                </div>
            </fieldset>
        );
    }

    const defaultLayout = variant === 'stack'
        ? 'space-y-2'
        : cx(
            'grid grid-cols-1 gap-2',
            columns || (
                options.length === 2
                    ? (variant === 'cards' ? 'md:grid-cols-2' : 'sm:grid-cols-2')
                    : options.length === 3
                        ? 'sm:grid-cols-3'
                        : options.length >= 4
                            ? 'sm:grid-cols-2 xl:grid-cols-4'
                            : ''
            ),
        );

    return (
        <fieldset className={className} disabled={disabled}>
            {legendText && (
                <legend className={hideLegend || !label ? 'sr-only' : 'mb-2 text-sm font-medium text-gray-700 dark:text-gray-300'}>
                    {legendText}
                </legend>
            )}
            <div className={cx(defaultLayout, listClassName)}>
                {options.map(o => {
                    const active = o.id === value;
                    const isDisabled = disabled || !!o.disabled;
                    return (
                        <label
                            key={o.id}
                            title={o.title}
                            className={cx(
                                variant === 'cards' || variant === 'stack'
                                    ? 'flex w-full cursor-pointer rounded-xl border p-3 text-left transition-colors'
                                    : 'flex cursor-pointer flex-col rounded-lg border px-3 py-2 text-sm transition-colors',
                                'focus-within:ring-2 focus-within:ring-indigo-500 has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-indigo-500 has-[:disabled]:cursor-not-allowed has-[:disabled]:opacity-60',
                                isDisabled && 'cursor-not-allowed opacity-60',
                                active
                                    ? (variant === 'cards' || variant === 'stack'
                                        ? 'border-indigo-500 bg-indigo-50/60 dark:border-indigo-400 dark:bg-indigo-950/30'
                                        : 'border-indigo-500 bg-indigo-50 text-indigo-800 dark:border-indigo-400 dark:bg-indigo-950/50 dark:text-indigo-200')
                                    : (variant === 'cards' || variant === 'stack'
                                        ? 'border-gray-200 hover:bg-gray-50 dark:border-gray-700 dark:hover:bg-gray-800'
                                        : 'border-gray-200 text-gray-700 hover:bg-gray-50 dark:border-gray-700 dark:text-gray-300 dark:hover:bg-gray-800'),
                                o.className,
                            )}
                        >
                            <input
                                type="radio"
                                className="sr-only"
                                name={name}
                                value={o.id}
                                checked={active}
                                disabled={isDisabled}
                                onChange={() => onChange(o.id)}
                            />
                            {typeof o.render === 'function' ? o.render(o, active) : (
                                <>
                                    <span className="font-medium">{o.label}</span>
                                    {o.description && <span className="mt-0.5 text-xs opacity-80">{o.description}</span>}
                                </>
                            )}
                        </label>
                    );
                })}
            </div>
        </fieldset>
    );
}

// A keyboard-accessible file picker built on an sr-only <input type="file"> inside a styled <label>,
// exposing a visible focus ring via :has(:focus-visible) with a focus-within fallback.
export function FileUploadButton({
    id,
    inputRef,
    accept,
    multiple = false,
    disabled = false,
    onChange,
    icon: Icon,
    variant = 'button',
    className,
    children,
    ...rest
}) {
    const autoId = useId();
    const inputId = id || autoId;
    const baseStyle = variant === 'dropzone'
        ? cx(
            'block rounded-lg border-2 border-dashed border-gray-300 p-6 text-center transition-colors dark:border-gray-700',
            'focus-within:ring-2 focus-within:ring-indigo-500 has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-indigo-500 has-[:focus-visible]:border-indigo-500',
            disabled ? 'cursor-not-allowed opacity-60' : 'cursor-pointer hover:border-indigo-400 dark:hover:border-indigo-500',
        )
        : cx(
            'inline-flex h-8 items-center gap-1.5 rounded-lg border border-gray-250 bg-white px-2.5 text-xs font-medium text-gray-800 transition-colors',
            'dark:border-gray-700 dark:bg-gray-800 dark:text-gray-100',
            'focus-within:ring-2 focus-within:ring-indigo-500 has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-indigo-500 has-[:focus-visible]:ring-offset-1 dark:has-[:focus-visible]:ring-offset-gray-900',
            disabled ? 'cursor-not-allowed opacity-60' : 'cursor-pointer hover:bg-gray-50 dark:hover:bg-gray-750',
        );

    return (
        <label htmlFor={inputId} className={cx(baseStyle, className)}>
            <input
                id={inputId}
                ref={inputRef}
                type="file"
                accept={accept}
                multiple={multiple}
                disabled={disabled}
                onChange={onChange}
                className="sr-only"
                {...rest}
            />
            {Icon && <Icon size={14} aria-hidden="true" />}
            {children}
        </label>
    );
}

// A checkbox with its label (and an optional line under it).
export function Checkbox({ checked, onChange, label, description, disabled, className }) {
    const id = useId();
    return (
        <div className={cx('flex items-start gap-2.5', className)}>
            <input
                id={id}
                type="checkbox"
                checked={!!checked}
                disabled={disabled}
                onChange={(e) => onChange(e.target.checked)}
                aria-describedby={description ? `${id}-d` : undefined}
                className="mt-0.5 h-4 w-4 shrink-0 rounded border-gray-300 text-indigo-600 focus:ring-indigo-500 disabled:opacity-50 dark:border-gray-600 dark:bg-gray-900"
            />
            <div className="min-w-0">
                <label htmlFor={id} className="text-sm font-medium text-gray-800 dark:text-gray-200">{label}</label>
                {description && <p id={`${id}-d`} className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">{description}</p>}
            </div>
        </div>
    );
}

// ------------------------------------------------------------------ notices

const NOTICE_TONES = {
    info: 'border-sky-200 bg-sky-50 text-sky-900 dark:border-sky-900/60 dark:bg-sky-950/40 dark:text-sky-200',
    success: 'border-emerald-200 bg-emerald-50 text-emerald-900 dark:border-emerald-900/60 dark:bg-emerald-950/40 dark:text-emerald-200',
    warning: 'border-amber-200 bg-amber-50 text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-200',
    danger: 'border-rose-200 bg-rose-50 text-rose-900 dark:border-rose-900/60 dark:bg-rose-950/40 dark:text-rose-200',
    accent: 'border-indigo-200 bg-indigo-50 text-indigo-900 dark:border-indigo-900/60 dark:bg-indigo-950/40 dark:text-indigo-200',
};
const NOTICE_DEFAULT_ICONS = {
    info: Info,
    success: CheckCircle2,
    warning: AlertTriangle,
    danger: XCircle,
    accent: Info,
};

function resolveNoticeRole(tone, live) {
    if (live === 'off') return undefined;
    if (live === 'alert' || live === 'assertive') return 'alert';
    if (live === 'status' || live === 'polite') return 'status';
    return tone === 'danger' ? 'alert' : 'status';
}

// An inline message strip: what happened, what is going on, or what needs attention.
export function Notice({ tone = 'info', icon, title, children, actions, live = 'auto', className, id }) {
    const Icon = icon === undefined ? NOTICE_DEFAULT_ICONS[tone] : icon;
    const role = resolveNoticeRole(tone, live);
    return (
        <div id={id} className={cx('flex flex-wrap items-start justify-between gap-3 rounded-xl border px-4 py-3 text-sm', NOTICE_TONES[tone] || NOTICE_TONES.info, className)} role={role}>
            <div className="flex min-w-0 items-start gap-3">
                {Icon && <Icon size={18} className="mt-0.5 shrink-0" aria-hidden="true" />}
                <div className="min-w-0">
                    {title && <div className="font-medium">{title}</div>}
                    {children && <div className={cx(title && 'mt-0.5 text-[13px] opacity-90')}>{children}</div>}
                </div>
            </div>
            {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
        </div>
    );
}

// ------------------------------------------------------------------ feedback

// A line to copy (a path or a command) with its own copy button.
export function CopyText({ text, label = 'this', className }) {
    const [copied, setCopied] = useState(false);
    const [announcement, setAnnouncement] = useState('');
    const timerRef = useRef(null);

    useEffect(() => () => { if (timerRef.current) clearTimeout(timerRef.current); }, []);

    const copy = async () => {
        if (!text) return;
        const ok = await copyText(text);
        if (!ok) return;
        if (timerRef.current) clearTimeout(timerRef.current);
        setCopied(true);
        setAnnouncement(`Copied ${label}`);
        timerRef.current = setTimeout(() => {
            setCopied(false);
            setAnnouncement('');
            timerRef.current = null;
        }, 2000);
    };
    return (
        <div className={cx('flex items-center gap-2 rounded-lg border border-gray-200 bg-gray-50 py-1.5 pl-3 pr-1.5 dark:border-gray-700 dark:bg-gray-900', className)}>
            <code className="min-w-0 flex-1 truncate font-mono text-xs text-gray-800 dark:text-gray-200" title={text}>{text}</code>
            <button type="button" onClick={copy} aria-label={copied ? 'Copied' : `Copy ${label}`} title={copied ? 'Copied' : `Copy ${label}`}
                className="inline-flex h-7 w-7 min-h-6 min-w-6 shrink-0 items-center justify-center rounded-md text-icon-muted transition-colors hover:bg-gray-200 hover:text-gray-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 dark:hover:bg-gray-800 dark:hover:text-gray-200">
                {copied ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
            </button>
            <span className="sr-only" role="status" aria-live="polite">{announcement}</span>
        </div>
    );
}

export function Spinner({ label, className }) {
    return (
        <div className={cx('flex items-center justify-center gap-2 py-10 text-sm text-gray-500 dark:text-gray-400', className)} role="status">
            <Loader2 className="motion-safe:animate-spin" size={18} aria-hidden="true" />
            {label && <span>{label}</span>}
        </div>
    );
}

// Headless native <dialog> shell (showModal): the page behind it is inert, focus stays inside, Escape closes
// it and focus goes back to the control that opened it - the browser does all of that. A click outside closes it
// too unless `dismissible` or `closeOnBackdrop` is false (work in progress, unsaved edits). Optional `dirty` or
// `onBeforeClose` guards unsaved-edit dismissal. The element marked `data-autofocus` gets focus when it opens.
const DIALOG_VARIANTS = {
    centered: 'm-auto max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] overflow-hidden rounded-xl border border-gray-200 bg-white p-0 text-gray-900 shadow-2xl backdrop:bg-gray-950/50 open:flex open:flex-col dark:border-gray-700 dark:bg-gray-850 dark:text-white motion-safe:open:animate-[dialog-in_160ms_ease-out]',
    top: 'mx-auto mt-20 mb-auto max-h-[calc(100dvh-6rem)] w-[calc(100%-2rem)] overflow-hidden rounded-2xl border border-gray-200 bg-white p-0 text-gray-900 shadow-2xl backdrop:bg-black/60 backdrop:backdrop-blur-sm open:flex open:flex-col dark:border-gray-700 dark:bg-gray-850 dark:text-white motion-safe:open:animate-[dialog-in_160ms_ease-out] sm:mt-28',
    'drawer-right': 'm-0 ml-auto h-dvh max-h-dvh w-full max-w-lg overflow-hidden rounded-none border-l border-gray-200 bg-white p-0 text-gray-900 shadow-2xl backdrop:bg-black/40 open:flex open:flex-col dark:border-gray-800 dark:bg-gray-900 dark:text-white motion-safe:open:animate-[drawer-in_160ms_ease-out]',
    fullscreen: 'm-0 h-dvh max-h-dvh w-screen max-w-none overflow-hidden rounded-none border-0 bg-slate-50 p-0 text-gray-900 backdrop:bg-slate-50 open:flex open:flex-col dark:bg-gray-900 dark:text-white dark:backdrop:bg-gray-900',
};

function confirmBeforeClose(dirty, onBeforeClose, onProceed) {
    if (typeof onBeforeClose === 'function') {
        const result = onBeforeClose();
        if (result && typeof result.then === 'function') {
            return result.then((allowed) => {
                if (allowed !== false) onProceed();
                return allowed !== false;
            });
        }
        if (result !== false) {
            onProceed();
            return true;
        }
        return false;
    }
    if (dirty && typeof window !== 'undefined' && typeof window.confirm === 'function') {
        if (!window.confirm('You have unsaved changes. Discard them?')) return false;
    }
    onProceed();
    return true;
}

export function DialogShell({
    open,
    onClose,
    variant = 'centered',
    dismissible = true,
    closeOnBackdrop = true,
    dirty = false,
    onBeforeClose,
    className,
    children,
    'aria-labelledby': ariaLabelledBy,
    'aria-label': ariaLabel,
    'aria-describedby': ariaDescribedBy,
    ...rest
}) {
    const ref = useRef(null);
    const closingRef = useRef(false);
    const latest = useRef({});
    latest.current = { open, onClose, dismissible, dirty, onBeforeClose };

    useLayoutEffect(() => {
        const dialog = ref.current;
        if (!dialog) return;
        if (open && !dialog.open) {
            if (typeof dialog.showModal === 'function') dialog.showModal();
            else dialog.setAttribute('open', '');   // no modal dialogs in this browser: at least show it
            const target = dialog.querySelector('[data-autofocus]');
            if (target) target.focus();
        } else if (!open && dialog.open) {
            if (typeof dialog.close === 'function') dialog.close();
            else dialog.removeAttribute('open');
        }
    }, [open]);

    // Unmounted while open (its parent renders nothing once closed): close it first, so focus returns to the page.
    useLayoutEffect(() => {
        const dialog = ref.current;
        return () => { if (dialog?.open && typeof dialog.close === 'function') dialog.close(); };
    }, []);

    const requestClose = () => {
        const { dismissible: canClose, onClose: close, dirty: isDirty, onBeforeClose: beforeClose } = latest.current;
        if (!canClose || !close || closingRef.current) return;
        closingRef.current = true;
        const done = () => { closingRef.current = false; };
        const res = confirmBeforeClose(isDirty, beforeClose, () => close());
        if (res && typeof res.then === 'function') {
            res.finally(done);
        } else {
            done();
        }
    };
    const onCancel = (e) => {   // Escape, the back gesture: the open prop decides, not the browser
        e.preventDefault();
        requestClose();
    };
    const onNativeClose = () => {   // closed by the browser after all (a repeated Escape): keep the prop in step
        const { open: stillOpen, dismissible: canClose, onClose: close, dirty: isDirty, onBeforeClose: beforeClose } = latest.current;
        if (!stillOpen) return;
        if (!canClose || !close) {
            ref.current?.showModal?.();
            return;
        }
        if (isDirty || typeof beforeClose === 'function') {
            ref.current?.showModal?.();
            requestClose();
            return;
        }
        close();
    };
    // Light dismiss: the press and the release both on the backdrop (a text selection that ends there does not close).
    const pressedOutside = useRef(false);
    const outside = (e) => {
        const r = ref.current?.getBoundingClientRect();
        return !!r && e.target === ref.current && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom);
    };

    const dialogEl = (
        <dialog
            ref={ref}
            aria-labelledby={ariaLabelledBy}
            aria-label={ariaLabel}
            aria-describedby={ariaDescribedBy}
            onCancel={onCancel}
            onClose={onNativeClose}
            onPointerDown={closeOnBackdrop ? (e) => { pressedOutside.current = outside(e); } : undefined}
            onPointerUp={closeOnBackdrop ? (e) => { if (pressedOutside.current && outside(e)) requestClose(); pressedOutside.current = false; } : undefined}
            className={cx(DIALOG_VARIANTS[variant] || DIALOG_VARIANTS.centered, className)}
            {...rest}
        >
            {open && children}
        </dialog>
    );

    return typeof document !== 'undefined' ? createPortal(dialogEl, document.body) : dialogEl;
}

const MODAL_WIDTHS = {
    sm: 'max-w-sm', md: 'max-w-md', lg: 'max-w-lg', xl: 'max-w-2xl', '2xl': 'max-w-3xl', '3xl': 'max-w-4xl', full: 'max-w-6xl',
};

export function Modal({
    open, title, subtitle, icon: Icon, onClose, children, footer, footerStart, headerActions,
    width = 'md', dismissible = true, dirty = false, onBeforeClose, bodyClassName, className, label,
}) {
    const titleId = useId();
    const handleCloseClick = () => {
        if (!dismissible || !onClose) return;
        confirmBeforeClose(dirty, onBeforeClose, () => onClose());
    };

    return (
        <DialogShell
            open={open}
            onClose={onClose}
            variant="centered"
            dismissible={dismissible}
            dirty={dirty}
            onBeforeClose={onBeforeClose}
            aria-labelledby={title ? titleId : undefined}
            aria-label={title ? undefined : label}
            className={cx(MODAL_WIDTHS[width] || MODAL_WIDTHS.md, className)}
        >
            <header className="flex shrink-0 items-start gap-3 border-b border-gray-100 px-5 py-4 dark:border-gray-750">
                {Icon && (
                    <span className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-indigo-50 text-indigo-600 dark:bg-indigo-950/60 dark:text-indigo-300" aria-hidden="true">
                        <Icon size={18} />
                    </span>
                )}
                <div className="min-w-0 flex-1 self-center">
                    {title && <h2 id={titleId} className="text-base font-semibold leading-6 text-gray-900 dark:text-white">{title}</h2>}
                    {subtitle && <p className="mt-0.5 text-sm text-gray-500 dark:text-gray-400">{subtitle}</p>}
                </div>
                {headerActions && <div className="flex shrink-0 items-center gap-1">{headerActions}</div>}
                {onClose && dismissible && <IconButton icon={X} label="Close" onClick={handleCloseClick} className="-mr-1.5 shrink-0" />}
            </header>
            <div className={cx('min-h-0 flex-1 overflow-y-auto overscroll-contain px-5 py-4', bodyClassName)}>{children}</div>
            {(footer || footerStart) && (
                <footer className="flex shrink-0 flex-wrap items-center justify-end gap-2 border-t border-gray-100 bg-gray-50/70 px-5 py-3 dark:border-gray-750 dark:bg-gray-900/40">
                    {footerStart && <div className="mr-auto min-w-0 text-sm text-gray-500 dark:text-gray-400">{footerStart}</div>}
                    {footer}
                </footer>
            )}
        </DialogShell>
    );
}

// Confirmation before something that is hard to undo. `children` carries extra detail under the message;
// `checkbox` ({label, defaultChecked}) adds one option whose value is passed to onConfirm(checked). The safe button
// has the focus in a destructive question, the confirming one otherwise.
export function ConfirmDialog({ open, title, message, confirmLabel = 'Confirm', cancelLabel = 'Cancel', danger = false, busy = false, checkbox, onConfirm, onCancel, children }) {
    const [checked, setChecked] = useState(false);
    useEffect(() => {
        if (open) setChecked(!!checkbox?.defaultChecked);
    }, [open, checkbox?.defaultChecked]);

    return (
        <Modal
            open={open}
            title={title}
            onClose={onCancel}
            width="sm"
            dismissible={!busy}
            footer={(
                <>
                    <Button variant="ghost" onClick={onCancel} disabled={busy} data-autofocus={danger ? '' : undefined}>{cancelLabel}</Button>
                    <Button variant={danger ? 'dangerSolid' : 'primary'} loading={busy} onClick={() => onConfirm?.(checked)} data-autofocus={danger ? undefined : ''}>{confirmLabel}</Button>
                </>
            )}
        >
            <div className="space-y-3 text-sm leading-6 text-gray-600 dark:text-gray-300">
                {message && <p className="whitespace-pre-line">{message}</p>}
                {children}
            </div>
            {checkbox && (
                <label className="mt-4 flex cursor-pointer items-start gap-2 text-sm text-gray-700 dark:text-gray-200">
                    <input type="checkbox" checked={checked} onChange={(e) => setChecked(e.target.checked)} className="mt-0.5 h-4 w-4 rounded border-gray-300 text-indigo-600 dark:border-gray-600 dark:bg-gray-900" />
                    <span>{checkbox.label}</span>
                </label>
            )}
        </Modal>
    );
}
