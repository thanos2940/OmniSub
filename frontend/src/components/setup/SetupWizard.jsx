import { useState, useEffect, useRef } from 'react';
import { motion } from 'framer-motion';
import { X } from 'lucide-react';
import { api } from '../../api';
import { DialogShell, IconButton } from '../ui';
import StepWelcome from './StepWelcome';
import StepProvider from './StepProvider';
import StepArr from './StepArr';
import StepPathCheck from './StepPathCheck';
import StepFinish from './StepFinish';

// First-run setup wizard (docs/PLAN_onboarding_wizard.md). Every step writes through the same endpoints
// Settings itself uses — an orchestration layer, not a parallel persistence path. Fresh installs go through it
// once (App.jsx gates on GET /api/setup/status) after creating their login (always required, App.jsx asks for
// it first); existing installs never see it unless the user re-opens it from Settings. It can be closed at
// any time: everything it sets is in Settings too.
const SetupWizard = ({ onFinished }) => {
    const [stepIndex, setStepIndex] = useState(0);
    const [arrConfiguredThisRun, setArrConfiguredThisRun] = useState(false);
    const [loading, setLoading] = useState(true);
    const stepContainerRef = useRef(null);
    const didMountRef = useRef(false);

    useEffect(() => {
        api.getSetupStatus()
            .catch(() => null)
            .finally(() => setLoading(false));
    }, []);

    useEffect(() => {
        if (loading) return;
        if (!didMountRef.current) {
            didMountRef.current = true;
            return;
        }
        const root = stepContainerRef.current;
        if (!root) return;
        const target = root.querySelector('input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [data-autofocus], h1, h2, h3');
        if (target) {
            if (/^H[1-6]$/.test(target.tagName) && !target.hasAttribute('tabindex')) {
                target.setAttribute('tabindex', '-1');
            }
            target.focus();
        } else {
            root.focus();
        }
    }, [stepIndex, loading]);

    const steps = [
        { key: 'welcome', Component: StepWelcome },
        { key: 'provider', Component: StepProvider },
        { key: 'arr', Component: StepArr },
        { key: 'path', Component: StepPathCheck },
        { key: 'finish', Component: StepFinish },
    ].filter(s => s.key !== 'path' || arrConfiguredThisRun); // path check only makes sense if arr was touched

    const goNext = () => setStepIndex(i => Math.min(i + 1, steps.length - 1));
    const goBack = () => setStepIndex(i => Math.max(i - 1, 0));

    const finish = async () => {
        try {
            await api.updateSettings({ setup_completed: true });
        } catch (e) {
            console.error('Failed to mark setup complete', e);
        }
        onFinished?.();
    };

    const handleSkipAll = async () => {
        try {
            await api.updateSettings({ setup_completed: true });
        } catch (e) {
            console.error('Failed to mark setup complete', e);
        }
        onFinished?.();
    };

    if (loading) return null;

    const { Component } = steps[stepIndex];
    const isLast = stepIndex === steps.length - 1;

    return (
        <DialogShell
            open
            onClose={handleSkipAll}
            variant="centered"
            closeOnBackdrop={false}
            aria-label="Omnisub setup wizard"
            className="max-w-xl max-h-[90vh] rounded-2xl bg-white dark:bg-gray-800 backdrop:bg-slate-50 dark:backdrop:bg-gray-900"
        >
            <div className="px-6 pt-5 pb-4 border-b border-gray-100 dark:border-gray-700 flex items-center justify-between shrink-0">
                <div className="flex items-center gap-1.5" aria-hidden="true">
                    {steps.map((s, i) => (
                        <div
                            key={s.key}
                            className={`h-1.5 rounded-full transition-all ${i === stepIndex ? 'w-6 bg-indigo-600' : i < stepIndex ? 'w-1.5 bg-indigo-300' : 'w-1.5 bg-gray-200 dark:bg-gray-600'}`}
                        />
                    ))}
                </div>
                <IconButton icon={X} label="Close setup" size={18} onClick={handleSkipAll} />
            </div>

            <div ref={stepContainerRef} tabIndex={-1} className="p-6 overflow-y-auto flex-1 min-h-0">
                <motion.div
                    key={steps[stepIndex].key}
                    initial={{ opacity: 0, x: 12 }}
                    animate={{ opacity: 1, x: 0 }}
                    transition={{ duration: 0.15 }}
                >
                    <Component
                        onNext={goNext}
                        onBack={stepIndex > 0 ? goBack : null}
                        onSkip={goNext}
                        onFinish={finish}
                        isLast={isLast}
                        setArrConfiguredThisRun={setArrConfiguredThisRun}
                    />
                </motion.div>
            </div>

            {stepIndex === 0 && (
                <div className="px-6 pb-5 text-center shrink-0">
                    <button type="button" onClick={handleSkipAll} className="text-sm text-muted hover:text-gray-600 dark:hover:text-gray-300 underline">
                        Skip setup — I’ll configure things myself
                    </button>
                </div>
            )}
        </DialogShell>
    );
};

export default SetupWizard;
