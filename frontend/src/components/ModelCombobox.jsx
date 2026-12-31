import { useState, useRef, useEffect, useCallback, useId, useMemo } from 'react';
import { ChevronDown, Sparkles } from 'lucide-react';
import { api } from '../api';
import { INPUT } from './ui';
import { useFieldControl } from './ui/fieldContext';

const DEFAULT_GEMINI_MODELS = [
    { value: 'gemini-2.5-flash', label: 'Gemini 2.5 Flash' },
    { value: 'gemini-2.5-pro', label: 'Gemini 2.5 Pro' },
    { value: 'gemini-flash-latest', label: 'Gemini Flash (latest)' },
    { value: 'gemini-flash-lite-latest', label: 'Gemini Flash Lite' },
    { value: 'gemma-4-31b-it', label: 'Gemma 4 31B IT' },
    { value: 'gemma-4-26b-a4b-it', label: 'Gemma 4 26B IT' },
];

const ModelCombobox = ({
    id,
    value,
    onChange,
    label,
    placeholder = 'Select or type model name...',
    inheritLabel,
    className = '',
    'aria-describedby': ariaDescribedBy,
    'aria-invalid': ariaInvalid,
}) => {
    const autoId = useId();
    const field = useFieldControl();
    const inputId = id || field?.id || autoId;
    const listboxId = `${inputId}-listbox`;
    const describedBy = ariaDescribedBy ?? field?.describedBy;
    const invalid = ariaInvalid ?? (field?.invalid || undefined);

    const [isOpen, setIsOpen] = useState(false);
    const [inputValue, setInputValue] = useState(value || '');
    const [activeIndex, setActiveIndex] = useState(-1);
    const [geminiModels, setGeminiModels] = useState([]);
    const [, setLoading] = useState(false);
    const containerRef = useRef(null);
    const inputRef = useRef(null);

    useEffect(() => {
        setInputValue(value || '');
    }, [value]);

    const dedupeModels = (models) => {
        const seen = new Set();
        return (models || []).filter(m => {
            if (!m || !m.value || seen.has(m.value)) return false;
            seen.add(m.value);
            return true;
        });
    };

    const loadModels = useCallback(async () => {
        try {
            setLoading(true);
            const { data } = await api.fetchAllModels();
            const models = dedupeModels(data.gemini || data.models || data || []);
            if (models.length > 0) {
                setGeminiModels(models);
            } else {
                setGeminiModels(DEFAULT_GEMINI_MODELS);
            }
        } catch {
            setGeminiModels(DEFAULT_GEMINI_MODELS);
        } finally {
            setLoading(false);
        }
    }, []);

    useEffect(() => {
        if (isOpen && geminiModels.length === 0) {
            loadModels();
        }
    }, [isOpen, geminiModels.length, loadModels]);

    useEffect(() => {
        if (!isOpen) return undefined;
        const handler = (e) => {
            if (containerRef.current && !containerRef.current.contains(e.target)) {
                setIsOpen(false);
            }
        };
        document.addEventListener('mousedown', handler);
        return () => document.removeEventListener('mousedown', handler);
    }, [isOpen]);

    const trimmedInput = (inputValue || '').trim();
    const query = (inputValue || '').toLowerCase();
    const modelsList = geminiModels.length > 0 ? geminiModels : DEFAULT_GEMINI_MODELS;

    const options = useMemo(() => {
        const list = [];
        if (inheritLabel) {
            const q = query.trim();
            if (!q || inheritLabel.toLowerCase().includes(q) || 'inherit'.includes(q) || 'default'.includes(q) || 'settings'.includes(q)) {
                list.push({
                    kind: 'inherit',
                    key: '__inherit__',
                    value: '',
                    label: inheritLabel,
                    sublabel: 'Inherit global default',
                });
            }
        }
        const filteredGemini = modelsList.filter(m =>
            m.value.toLowerCase().includes(query) || (m.label && m.label.toLowerCase().includes(query))
        );
        for (const model of filteredGemini) {
            list.push({
                kind: 'model',
                key: model.value,
                value: model.value,
                label: model.label || model.value,
                sublabel: model.label && model.label !== model.value ? model.value : '',
            });
        }
        const isCustom = trimmedInput && !modelsList.some(m => m.value === trimmedInput);
        if (isCustom) {
            list.push({
                kind: 'custom',
                key: `__custom__:${trimmedInput}`,
                value: trimmedInput,
                label: `Use custom model “${trimmedInput}”`,
                sublabel: 'Custom Gemini Model Identifier',
            });
        }
        return list;
    }, [inheritLabel, modelsList, query, trimmedInput]);

    // Reset active highlight when list closes or option set changes
    useEffect(() => {
        if (!isOpen) {
            setActiveIndex(-1);
            return;
        }
        setActiveIndex(-1);
    }, [isOpen, query, modelsList.length]);

    const activeOptionId = isOpen && activeIndex >= 0 && activeIndex < options.length
        ? `${listboxId}-opt-${activeIndex}`
        : undefined;

    useEffect(() => {
        if (!isOpen || !activeOptionId) return;
        const el = document.getElementById(activeOptionId);
        el?.scrollIntoView?.({ block: 'nearest' });
    }, [isOpen, activeOptionId]);

    const commitTrimmed = () => {
        const trimmed = (inputValue || '').trim();
        if (trimmed !== (value || '')) {
            onChange(trimmed);
        }
    };

    const handleSelect = (modelValue) => {
        setInputValue(modelValue);
        onChange(modelValue);
        setIsOpen(false);
        setActiveIndex(-1);
    };

    const handleInputChange = (e) => {
        setInputValue(e.target.value);
        setIsOpen(true);
    };

    const handleInputBlur = (e) => {
        if (containerRef.current && e.relatedTarget && containerRef.current.contains(e.relatedTarget)) {
            return;
        }
        commitTrimmed();
        setIsOpen(false);
    };

    const handleKeyDown = (e) => {
        if (e.key === 'ArrowDown') {
            e.preventDefault();
            if (!isOpen) {
                setIsOpen(true);
                setActiveIndex(options.length > 0 ? 0 : -1);
            } else if (options.length > 0) {
                setActiveIndex((prev) => (prev + 1) % options.length);
            }
        } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            if (!isOpen) {
                setIsOpen(true);
                setActiveIndex(options.length > 0 ? options.length - 1 : -1);
            } else if (options.length > 0) {
                setActiveIndex((prev) => (prev <= 0 ? options.length - 1 : prev - 1));
            }
        } else if (e.key === 'Enter') {
            if (isOpen && activeIndex >= 0 && activeIndex < options.length) {
                e.preventDefault();
                handleSelect(options[activeIndex].value);
            } else {
                commitTrimmed();
                setIsOpen(false);
            }
        } else if (e.key === 'Escape') {
            if (isOpen) {
                e.preventDefault();
                e.stopPropagation();
                setIsOpen(false);
                setActiveIndex(-1);
            }
        } else if (e.key === 'Tab') {
            commitTrimmed();
            setIsOpen(false);
        }
    };

    const currentVal = value || '';
    const hasModelOptions = options.some(o => o.kind === 'model' || o.kind === 'inherit');

    return (
        <div ref={containerRef} className={`relative ${className}`}>
            {label && (
                <label htmlFor={inputId} className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
                    {label}
                </label>
            )}
            <div className="relative">
                <input
                    ref={inputRef}
                    id={inputId}
                    type="text"
                    role="combobox"
                    aria-expanded={isOpen}
                    aria-autocomplete="list"
                    aria-haspopup="listbox"
                    aria-controls={isOpen ? listboxId : undefined}
                    aria-activedescendant={activeOptionId}
                    aria-describedby={describedBy}
                    aria-invalid={invalid}
                    value={inputValue}
                    onChange={handleInputChange}
                    onFocus={() => setIsOpen(true)}
                    onBlur={handleInputBlur}
                    onKeyDown={handleKeyDown}
                    placeholder={placeholder}
                    className={`${INPUT} pr-10`}
                />
                <button
                    type="button"
                    tabIndex={-1}
                    aria-label="Toggle model list"
                    aria-expanded={isOpen}
                    aria-controls={isOpen ? listboxId : undefined}
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => {
                        setIsOpen((prev) => !prev);
                        inputRef.current?.focus();
                    }}
                    className="absolute right-2 top-1/2 -translate-y-1/2 p-1 text-icon-muted hover:text-gray-600 dark:hover:text-gray-200"
                >
                    <ChevronDown size={16} aria-hidden="true" className={`transition-transform ${isOpen ? 'rotate-180' : ''}`} />
                </button>
            </div>

            {isOpen && (
                <div
                    id={listboxId}
                    role="listbox"
                    aria-label={label ? `${label} options` : 'Model options'}
                    className="absolute z-50 mt-1 w-full max-h-72 overflow-auto rounded-lg border border-gray-200 bg-white shadow-lg dark:border-gray-700 dark:bg-gray-850"
                >
                    <div className="px-4 py-1.5 text-xs font-semibold text-muted uppercase tracking-wider bg-gray-50 dark:bg-gray-700/50 sticky top-0 flex items-center gap-1.5">
                        <Sparkles size={12} aria-hidden="true" className="text-indigo-500" />
                        Google Gemini Models
                    </div>

                    {!hasModelOptions && (
                        <div className="px-4 py-2.5 text-xs text-muted">
                            No matching models
                        </div>
                    )}

                    {options.map((opt, idx) => {
                        const isSelected = opt.value === currentVal;
                        const isActive = idx === activeIndex;
                        const isCustomOpt = opt.kind === 'custom';
                        const isInheritOpt = opt.kind === 'inherit';
                        return (
                            <div
                                key={opt.key}
                                id={`${listboxId}-opt-${idx}`}
                                role="option"
                                aria-selected={isSelected}
                                tabIndex={-1}
                                onMouseDown={(e) => e.preventDefault()}
                                onMouseEnter={() => setActiveIndex(idx)}
                                onClick={() => handleSelect(opt.value)}
                                className={`w-full cursor-pointer text-left px-4 py-2.5 transition-colors ${
                                    isCustomOpt ? 'border-t border-gray-200 dark:border-gray-600' : ''
                                } ${
                                    isInheritOpt ? 'border-b border-gray-100 dark:border-gray-750' : ''
                                } ${
                                    isActive
                                        ? 'bg-indigo-50 dark:bg-indigo-900/40 ring-1 ring-inset ring-indigo-500/40'
                                        : isSelected
                                            ? 'bg-indigo-50/70 dark:bg-indigo-900/30 font-semibold'
                                            : 'hover:bg-gray-50 dark:hover:bg-gray-700'
                                }`}
                            >
                                <div className={`text-sm font-medium ${
                                    isCustomOpt
                                        ? 'text-indigo-600 dark:text-indigo-400'
                                        : isInheritOpt
                                            ? 'text-gray-700 dark:text-gray-200 italic'
                                            : 'text-gray-900 dark:text-white'
                                }`}>
                                    {opt.label}
                                </div>
                                {opt.sublabel && (
                                    <div className={`text-xs text-gray-500 dark:text-gray-400 ${opt.kind === 'model' ? 'font-mono' : ''}`}>
                                        {opt.sublabel}
                                    </div>
                                )}
                            </div>
                        );
                    })}
                </div>
            )}
        </div>
    );
};

export default ModelCombobox;
