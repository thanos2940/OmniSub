import { useEffect, useState } from 'react';
import { useParams } from 'react-router-dom';
import { AlertTriangle, Languages } from 'lucide-react';
import { api } from '../../../api';
import { Button, Modal } from '../../ui';

const OPTION = 'flex cursor-pointer items-start gap-3 rounded-lg border p-3 text-sm transition-colors';
const ON = 'border-indigo-500 bg-indigo-50/60 dark:border-indigo-400 dark:bg-indigo-950/30';
const OFF = 'border-gray-200 hover:bg-gray-50 dark:border-gray-700 dark:hover:bg-gray-800';

// One place to say how selected episodes are translated: only what is missing, or everything again, and whether
// the subtitle file next to the video may be replaced even when Omnisub did not write it.
export default function TranslateDialog({ open, names = [], defaultMode = 'gaps', projectName: projectNameProp, onCancel, onConfirm }) {
    const params = useParams();
    const projectName = projectNameProp || params?.projectName || params?.name;
    const [mode, setMode] = useState(defaultMode);
    const [overwrite, setOverwrite] = useState(false);
    const [estimating, setEstimating] = useState(false);
    const [estimate, setEstimate] = useState(null);
    const [tokenSummary, setTokenSummary] = useState(null);
    const [dailyBudget, setDailyBudget] = useState(null);

    useEffect(() => {
        if (open) { setMode(defaultMode); setOverwrite(false); }
    }, [open, defaultMode]);

    useEffect(() => {
        if (!open || !projectName || !names.length) {
            setEstimate(null);
            setTokenSummary(null);
            return;
        }
        let cancelled = false;
        setEstimating(true);
        Promise.all([
            api.estimateBatchTranslate(projectName, names).catch(() => null),
            api.getProjectTokenSummary(projectName).catch(() => null),
            api.getSettings().catch(() => null),
        ]).then(([estRes, tokRes, setRes]) => {
            if (cancelled) return;
            setEstimate(estRes?.data || null);
            setTokenSummary(tokRes?.data || null);
            const cap = setRes?.data?.daily_budget_usd;
            setDailyBudget(cap != null ? Number(cap) : null);
        }).finally(() => {
            if (!cancelled) setEstimating(false);
        });
        return () => { cancelled = true; };
    }, [open, projectName, names]);

    const count = names.length;
    const what = count === 1 ? names[0] : `${count} episodes`;
    const totalTokens = estimate ? (estimate.estimated_input_tokens || 0) + (estimate.estimated_output_tokens || 0) : 0;
    const estCost = estimate?.estimated_cost_usd;
    const batchCost = estimate?.estimated_cost_usd_batch_lane;
    const exceedsBudget = dailyBudget > 0 && estCost != null && estCost > dailyBudget;

    return (
        <Modal
            open={open}
            title={`Translate ${what}`}
            onClose={onCancel}
            footer={(
                <>
                    <Button variant="ghost" onClick={onCancel}>Cancel</Button>
                    <Button variant="primary" icon={Languages} onClick={() => onConfirm({ full: mode === 'full', overwrite })}>
                        {mode === 'full' ? 'Translate again' : 'Translate'}
                    </Button>
                </>
            )}
        >
            <div className="space-y-4">
                <div role="radiogroup" aria-label="What to translate" className="space-y-2">
                    <label className={`${OPTION} ${mode === 'gaps' ? ON : OFF}`}>
                        <input type="radio" name="translate-mode" className="mt-0.5" checked={mode === 'gaps'} onChange={() => setMode('gaps')} />
                        <span>
                            <span className="block font-medium text-gray-900 dark:text-white">Only what is missing</span>
                            <span className="block text-xs text-gray-500 dark:text-gray-400">Episodes without a translation are translated; translated ones only get their missing lines.</span>
                        </span>
                    </label>
                    <label className={`${OPTION} ${mode === 'full' ? ON : OFF}`}>
                        <input type="radio" name="translate-mode" className="mt-0.5" checked={mode === 'full'} onChange={() => setMode('full')} />
                        <span>
                            <span className="block font-medium text-gray-900 dark:text-white">Everything again</span>
                            <span className="block text-xs text-gray-500 dark:text-gray-400">A new translation replaces the current one, lines you edited by hand included.</span>
                        </span>
                    </label>
                </div>
                <label className="flex cursor-pointer items-start gap-3 text-sm text-gray-700 dark:text-gray-300">
                    <input type="checkbox" className="mt-0.5 rounded border-gray-300 text-indigo-600" checked={overwrite} onChange={(e) => setOverwrite(e.target.checked)} />
                    <span>
                        Replace the subtitle file next to the video
                        <span className="block text-xs text-gray-500 dark:text-gray-400">
                            Even one Omnisub did not write (from Bazarr or a download). Without this, such a file is left as it is and the episode is marked “not exported”.
                        </span>
                    </span>
                </label>
                {estimating && (
                    <p className="text-xs text-gray-500 dark:text-gray-400">Estimating tokens and expected USD spend…</p>
                )}
                {!estimating && estimate && (
                    <div className="space-y-1.5 rounded-lg border border-gray-200 bg-gray-50 p-3 text-xs text-gray-600 dark:border-gray-700 dark:bg-gray-800/50 dark:text-gray-300">
                        <div className="flex flex-wrap items-center justify-between gap-2 font-medium text-gray-900 dark:text-white">
                            <span>
                                Estimated spend: {estCost != null ? `~$${Number(estCost).toFixed(4)}` : '—'}
                                {batchCost != null && (
                                    <span className="ml-1.5 font-normal text-gray-500 dark:text-gray-400">
                                        (~${Number(batchCost).toFixed(4)} with Batch API)
                                    </span>
                                )}
                            </span>
                            {dailyBudget != null && (
                                <span className="font-normal text-gray-500 dark:text-gray-400">
                                    {dailyBudget > 0 ? `Daily cap: $${dailyBudget.toFixed(2)}` : 'No daily cap'}
                                </span>
                            )}
                        </div>
                        <p>
                            ~{totalTokens.toLocaleString()} tokens ({(estimate.estimated_input_tokens || 0).toLocaleString()} in / {(estimate.estimated_output_tokens || 0).toLocaleString()} out)
                            {estimate.total_lines != null && ` · ${estimate.total_lines.toLocaleString()} lines`}
                            {estimate.model && ` · ${estimate.model}`}
                        </p>
                        {tokenSummary?.total_static_tokens != null && (
                            <p className="text-gray-500 dark:text-gray-400">
                                Context & glossary: ~{tokenSummary.total_static_tokens.toLocaleString()} tokens/call
                            </p>
                        )}
                        {exceedsBudget && (
                            <p className="flex items-center gap-1.5 pt-0.5 font-medium text-amber-700 dark:text-amber-300">
                                <AlertTriangle size={14} className="shrink-0" />
                                Estimated spend exceeds your ${dailyBudget.toFixed(2)} daily budget cap.
                            </p>
                        )}
                    </div>
                )}
            </div>
        </Modal>
    );
}
