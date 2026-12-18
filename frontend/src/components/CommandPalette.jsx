import { useState, useEffect, useRef, useMemo, useCallback, memo } from 'react';
import { useNavigate } from 'react-router-dom';
import { motion, AnimatePresence } from 'framer-motion';
import {
    Search, Film, Tv, Settings, Library, ShieldAlert,
    Activity, Server, Plane, ScrollText, RefreshCw, Moon, Monitor, CornerDownLeft, X, Pause, Play
} from 'lucide-react';
import { api } from '../api';
import { useToast } from '../context/ToastContext';
import { setTheme } from '../utils/theme';
import { isMotionReduced, setMotion, subscribeMotion } from '../utils/motion';
import { getCachedLibraryProjects, fetchLibraryProjects } from '../utils/libraryCache';

const EMPTY_QUERY_PROJECT_LIMIT = 8;
const MAX_SEARCH_RESULTS = 50;

function withSearchFields(item) {
    return {
        ...item,
        titleLower: (item.title ?? '').toLowerCase(),
        subtitleLower: item.subtitle ? item.subtitle.toLowerCase() : '',
        categoryLower: (item.category ?? '').toLowerCase(),
    };
}

const CommandPaletteRow = memo(function CommandPaletteRow({
    item,
    index,
    isSelected,
    onSelect,
    onHover,
}) {
    const Icon = item.icon;
    return (
        <div
            onClick={() => onSelect(item)}
            onMouseEnter={() => onHover(index)}
            className={`flex items-center justify-between px-3 py-2.5 rounded-xl cursor-pointer transition-all ${
                isSelected
                    ? 'bg-indigo-600 text-white shadow-sm'
                    : 'hover:bg-gray-100 dark:hover:bg-gray-800 text-gray-700 dark:text-gray-200'
            }`}
        >
            <div className="flex items-center gap-3 min-w-0">
                <div className={`p-1.5 rounded-lg ${
                    isSelected
                        ? 'bg-white/20 text-white'
                        : 'bg-gray-100 dark:bg-gray-750 text-icon-muted dark:text-gray-200'
                }`}>
                    <Icon size={16} aria-hidden="true" />
                </div>
                <div className="min-w-0">
                    <div className="font-semibold text-sm truncate">
                        {item.title}
                    </div>
                    {item.subtitle && (
                        <div className={`text-xs truncate ${isSelected ? 'text-indigo-100' : 'text-muted'}`}>
                            {item.subtitle}
                        </div>
                    )}
                </div>
            </div>

            <div className="flex items-center gap-2 flex-shrink-0">
                <span className={`text-[10px] font-bold uppercase tracking-wider px-2 py-0.5 rounded-md ${
                    isSelected
                        ? 'bg-badge-selected text-white'
                        : 'bg-gray-100 dark:bg-gray-750 text-gray-700 dark:text-gray-200'
                }`}>
                    {item.category}
                </span>
                {isSelected && (
                    <CornerDownLeft size={14} className="text-white" aria-hidden="true" />
                )}
            </div>
        </div>
    );
});

export default function CommandPalette() {
    const [isOpen, setIsOpen] = useState(false);
    const [query, setQuery] = useState('');
    const [selectedIndex, setSelectedIndex] = useState(0);
    const [projects, setProjects] = useState(() => getCachedLibraryProjects().projects || []);
    const [titlesError, setTitlesError] = useState(false);
    const [motionReduced, setMotionReduced] = useState(() => isMotionReduced());
    const inputRef = useRef(null);
    const fetchIdRef = useRef(0);
    const navigate = useNavigate();
    const toast = useToast();

    useEffect(() => subscribeMotion(setMotionReduced), []);

    // Global Keybindings (Cmd+K / Ctrl+K / Escape)
    useEffect(() => {
        const handleKeyDown = (e) => {
            if ((e.metaKey || e.ctrlKey) && (e.key === 'k' || e.key === 'K')) {
                e.preventDefault();
                setIsOpen((prev) => !prev);
            } else if (e.key === 'Escape' && isOpen) {
                e.preventDefault();
                setIsOpen(false);
            }
        };

        const handleCustomOpen = () => setIsOpen(true);

        window.addEventListener('keydown', handleKeyDown);
        window.addEventListener('omnisub:open-command-palette', handleCustomOpen);
        return () => {
            window.removeEventListener('keydown', handleKeyDown);
            window.removeEventListener('omnisub:open-command-palette', handleCustomOpen);
        };
    }, [isOpen]);

    // Focus input on open & load project list with short SWR cache reuse
    useEffect(() => {
        if (!isOpen) return;

        let cancelled = false;
        setQuery('');
        setSelectedIndex(0);
        setTitlesError(false);
        const focusTimer = setTimeout(() => inputRef.current?.focus(), 50);

        const cached = getCachedLibraryProjects();
        if (cached.projects !== null) {
            setProjects(cached.projects);
        }

        if (!cached.isFresh) {
            const fetchId = ++fetchIdRef.current;
            fetchLibraryProjects()
                .then((list) => {
                    if (cancelled || fetchIdRef.current !== fetchId) return;
                    setProjects(list);
                    setTitlesError(false);
                })
                .catch((err) => {
                    if (cancelled || fetchIdRef.current !== fetchId) return;
                    console.error('Failed to load projects for command palette', err);
                    setTitlesError(true);
                });
        }

        return () => {
            cancelled = true;
            clearTimeout(focusTimer);
        };
    }, [isOpen]);

    // Build Searchable Items
    const defaultPages = useMemo(() => [
        { id: 'page-library', title: 'Library', category: 'Navigation', icon: Library, action: () => navigate('/') },
        { id: 'page-activity', title: 'Activity: queue and translation runner', category: 'Navigation', icon: Activity, action: () => navigate('/activity') },
        { id: 'page-autopilot', title: 'Activity: Autopilot items', category: 'Navigation', icon: Plane, action: () => navigate('/activity?tab=autopilot') },
        { id: 'page-review', title: 'Review: flagged lines', category: 'Navigation', icon: ShieldAlert, action: () => navigate('/review') },
        { id: 'page-settings', title: 'Settings', category: 'Navigation', icon: Settings, action: () => navigate('/settings') },
        { id: 'page-system', title: 'System: status and health', category: 'Navigation', icon: Server, action: () => navigate('/system') },
        { id: 'page-logs', title: 'System: logs', category: 'Navigation', icon: ScrollText, action: () => navigate('/system?tab=logs') },
    ].map(withSearchFields), [navigate]);

    const quickActions = useMemo(() => [
        {
            id: 'action-sync-arr',
            title: 'Sync library with Sonarr and Radarr',
            category: 'Action',
            icon: RefreshCw,
            action: async () => {
                try {
                    await api.syncArrAll();
                    toast.success('Library sync started.');
                } catch (e) {
                    toast.error('Could not start the library sync.');
                }
            }
        },
        {
            id: 'action-theme-toggle',
            title: 'Toggle dark / light theme',
            category: 'Action',
            icon: Moon,
            action: () => {
                const dark = setTheme(document.documentElement.classList.contains('dark') ? 'light' : 'dark');
                toast.info(`Switched to ${dark ? 'dark' : 'light'} mode`);
            }
        },
        {
            id: 'action-theme-system',
            title: 'Use the system theme',
            category: 'Action',
            icon: Monitor,
            action: () => {
                const dark = setTheme(null);
                toast.info(`Following the system theme (${dark ? 'dark' : 'light'} now)`);
            }
        },
        {
            id: 'action-motion-toggle',
            title: motionReduced ? 'Resume animations' : 'Pause animations',
            category: 'Action',
            icon: motionReduced ? Play : Pause,
            action: () => {
                const reduced = setMotion(motionReduced ? 'no-preference' : 'reduce');
                toast.info(reduced ? 'Animations paused across Omnisub' : 'Animations resumed');
            }
        },
        {
            id: 'action-motion-system',
            title: 'Use system motion setting',
            category: 'Action',
            icon: Monitor,
            action: () => {
                const reduced = setMotion(null);
                toast.info(`Following system motion setting (${reduced ? 'reduced' : 'full'} now)`);
            }
        }
    ].map(withSearchFields), [toast, motionReduced]);

    const projectItems = useMemo(() => {
        return projects.map((p) => {
            const isMovie = p.type === 'movie' || p.arr_media_type === 'movie';
            return withSearchFields({
                id: `project-${p.name}`,
                title: p.show_name || p.name,
                subtitle: `${p.target_language ? `→ ${p.target_language}` : ''} (${p.episode_count ?? 0} eps)`,
                category: isMovie ? 'Movies' : 'Series',
                icon: isMovie ? Film : Tv,
                action: () => navigate(`/project/${encodeURIComponent(p.name)}`)
            });
        });
    }, [projects, navigate]);

    // Filter Items by query
    const filteredItems = useMemo(() => {
        const q = query.trim().toLowerCase();
        if (!q) {
            return [...defaultPages, ...quickActions, ...projectItems.slice(0, EMPTY_QUERY_PROJECT_LIMIT)];
        }
        const matches = [];
        const groups = [defaultPages, quickActions, projectItems];
        for (const group of groups) {
            for (let i = 0; i < group.length; i += 1) {
                const item = group[i];
                if (
                    item.titleLower.includes(q) ||
                    item.subtitleLower.includes(q) ||
                    item.categoryLower.includes(q)
                ) {
                    matches.push(item);
                    if (matches.length >= MAX_SEARCH_RESULTS) {
                        return matches;
                    }
                }
            }
        }
        return matches;
    }, [query, defaultPages, quickActions, projectItems]);

    const activeSelectedIndex = filteredItems.length === 0
        ? 0
        : Math.min(selectedIndex, filteredItems.length - 1);

    // Handle Item Selection
    const handleSelect = useCallback((item) => {
        if (!item) return;
        setIsOpen(false);
        item.action();
    }, []);

    // Keyboard navigation within list
    const handleInputKeyDown = (e) => {
        if (e.key === 'ArrowDown') {
            e.preventDefault();
            if (filteredItems.length === 0) return;
            setSelectedIndex((prev) => {
                const current = Math.min(prev, filteredItems.length - 1);
                return (current + 1) % filteredItems.length;
            });
        } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            if (filteredItems.length === 0) return;
            setSelectedIndex((prev) => {
                const current = Math.min(prev, filteredItems.length - 1);
                return (current - 1 + filteredItems.length) % filteredItems.length;
            });
        } else if (e.key === 'Enter') {
            e.preventDefault();
            const selectedItem = filteredItems[activeSelectedIndex];
            if (selectedItem) {
                handleSelect(selectedItem);
            }
        }
    };

    return (
        <AnimatePresence>
            {isOpen && (
                <div className="fixed inset-0 z-50 flex items-start justify-center pt-20 sm:pt-28 px-4">
                    {/* Backdrop */}
                    <motion.div
                        initial={{ opacity: 0 }}
                        animate={{ opacity: 1 }}
                        exit={{ opacity: 0 }}
                        onClick={() => setIsOpen(false)}
                        className="fixed inset-0 bg-black/60 backdrop-blur-sm"
                    />

                    {/* Modal Palette */}
                    <motion.div
                        initial={{ opacity: 0, scale: 0.96, y: -10 }}
                        animate={{ opacity: 1, scale: 1, y: 0 }}
                        exit={{ opacity: 0, scale: 0.96, y: -10 }}
                        transition={{ duration: 0.15 }}
                        className="relative w-full max-w-xl bg-white dark:bg-gray-850 rounded-2xl shadow-2xl border border-gray-200 dark:border-gray-700 overflow-hidden z-10"
                    >
                        {/* Search Input Bar */}
                        <div className="flex items-center px-4 py-3.5 border-b border-gray-100 dark:border-gray-750 gap-3">
                            <Search className="w-5 h-5 text-icon-muted flex-shrink-0" aria-hidden="true" />
                            <input
                                ref={inputRef}
                                type="text"
                                value={query}
                                onChange={(e) => {
                                    setQuery(e.target.value);
                                    setSelectedIndex(0);
                                }}
                                onKeyDown={handleInputKeyDown}
                                placeholder="Search titles, pages and actions..."
                                aria-label="Search titles, pages and actions"
                                className="w-full text-base bg-transparent border-none outline-none text-gray-900 dark:text-white placeholder-muted"
                            />
                            <button
                                type="button"
                                aria-label="Close command palette"
                                onClick={() => setIsOpen(false)}
                                className="p-1 text-icon-muted hover:text-gray-900 dark:hover:text-white rounded-lg"
                            >
                                <X size={18} aria-hidden="true" />
                            </button>
                        </div>

                        {/* Items List */}
                        <div className="max-h-80 overflow-y-auto p-2 space-y-1">
                            {titlesError && (
                                <div className="px-3 py-2 text-xs text-amber-700 dark:text-amber-400">
                                    Could not load your titles. Pages and commands still work.
                                </div>
                            )}
                            {filteredItems.length === 0 ? (
                                <div className="text-center py-8 text-muted text-sm">
                                    No results found for &ldquo;{query}&rdquo;
                                </div>
                            ) : (
                                filteredItems.map((item, idx) => (
                                    <CommandPaletteRow
                                        key={item.id}
                                        item={item}
                                        index={idx}
                                        isSelected={idx === activeSelectedIndex}
                                        onSelect={handleSelect}
                                        onHover={setSelectedIndex}
                                    />
                                ))
                            )}
                        </div>

                        {/* Footer Hints */}
                        <div className="px-4 py-2 bg-gray-50 dark:bg-gray-800/80 border-t border-gray-100 dark:border-gray-750 flex items-center justify-between text-[11px] text-muted">
                            <div className="flex items-center gap-3">
                                <span><kbd className="font-mono bg-white dark:bg-gray-750 text-gray-700 dark:text-gray-200 px-1.5 py-0.5 rounded border border-gray-300 dark:border-gray-600">↑↓</kbd> to navigate</span>
                                <span><kbd className="font-mono bg-white dark:bg-gray-750 text-gray-700 dark:text-gray-200 px-1.5 py-0.5 rounded border border-gray-300 dark:border-gray-600">↵</kbd> to select</span>
                                <span><kbd className="font-mono bg-white dark:bg-gray-750 text-gray-700 dark:text-gray-200 px-1.5 py-0.5 rounded border border-gray-300 dark:border-gray-600">esc</kbd> to close</span>
                            </div>
                            <span className="font-semibold text-indigo-700 dark:text-indigo-300">Omnisub</span>
                        </div>
                    </motion.div>
                </div>
            )}
        </AnimatePresence>
    );
}
