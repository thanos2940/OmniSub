import { useId, useState } from 'react';
import { FolderOpen, CheckCircle2, XCircle, Loader2, X } from 'lucide-react';
import { api } from '../../api';
import { Field, IconButton, INPUT } from '../ui';

// Only shown when the previous step actually connected to Sonarr or Radarr
// (SetupWizard filters this step out otherwise — see arrConfiguredThisRun).
const StepPathCheck = ({ onNext, onBack, onSkip }) => {
    const idPrefix = useId();
    const [samplePath, setSamplePath] = useState('');
    const [testing, setTesting] = useState(false);
    const [result, setResult] = useState(null);
    const [mappings, setMappings] = useState([]);
    const [saving, setSaving] = useState(false);

    const runTest = async () => {
        if (!samplePath.trim()) return;
        setTesting(true);
        try {
            const validMappings = mappings.filter(m => m.remote.trim() && m.local.trim());
            const res = await api.testPath(samplePath.trim(), validMappings);
            setResult(res.data);
        } catch (err) {
            const detail = err?.response?.data?.detail;
            setResult({ exists: false, error: detail || true });
        } finally {
            setTesting(false);
        }
    };

    const addMapping = () => setMappings(m => [...m, { remote: '', local: '' }]);
    const updateMapping = (i, field, value) => setMappings(m => m.map((row, idx) => idx === i ? { ...row, [field]: value } : row));
    const removeMapping = (i) => setMappings(m => m.filter((_, idx) => idx !== i));

    const handleNext = async () => {
        setSaving(true);
        try {
            if (mappings.some(m => m.remote.trim() && m.local.trim())) {
                await api.updateSettings({ arr_path_mappings: mappings.filter(m => m.remote.trim() && m.local.trim()) });
            }
        } catch (e) {
            console.error('Failed to save path mappings', e);
        } finally {
            setSaving(false);
            onNext();
        }
    };

    return (
        <div className="space-y-5">
            <div>
                <h2 className="text-lg font-bold text-gray-900 dark:text-white">Check your media paths</h2>
                <p className="text-sm text-gray-500 dark:text-gray-400">
                    Sonarr/Radarr often see a different path than this machine does (e.g. Docker’s
                    <code className="mx-1 px-1 bg-gray-100 dark:bg-gray-700 rounded text-xs">/tv/Show/...</code>
                    vs. <code className="mx-1 px-1 bg-gray-100 dark:bg-gray-700 rounded text-xs">D:\Media\...</code> here).
                    Paste one path Sonarr/Radarr reports to check it resolves.
                </p>
            </div>

            <Field label="Sample media path" htmlFor={`${idPrefix}-sample`}>
                <div className="flex gap-2">
                    <div className="relative flex-1">
                        <FolderOpen className="absolute left-3 top-1/2 -translate-y-1/2 text-icon-muted w-4 h-4" aria-hidden="true" />
                        <input
                            id={`${idPrefix}-sample`}
                            type="text"
                            value={samplePath}
                            onChange={(e) => { setSamplePath(e.target.value); setResult(null); }}
                            placeholder="/tv/My Show/Season 01"
                            className={`${INPUT} pl-10 font-mono`}
                        />
                    </div>
                    <button type="button" onClick={runTest} disabled={!samplePath.trim() || testing} className="px-4 py-2 rounded-lg bg-gray-100 dark:bg-gray-700 text-sm font-medium flex items-center gap-1.5 disabled:opacity-50">
                        {testing && <Loader2 size={14} className="motion-safe:animate-spin" aria-hidden="true" />}
                        Test
                    </button>
                </div>
            </Field>

            {result && (
                <div role={result.exists ? 'status' : 'alert'} className={`flex items-start gap-2 text-sm rounded-lg p-3 ${result.exists ? 'bg-emerald-50 dark:bg-emerald-900/20 text-emerald-700 dark:text-emerald-400' : 'bg-red-50 dark:bg-red-900/20 text-red-700 dark:text-red-400'}`}>
                    {result.exists ? <CheckCircle2 size={16} className="flex-shrink-0 mt-0.5" aria-hidden="true" /> : <XCircle size={16} className="flex-shrink-0 mt-0.5" aria-hidden="true" />}
                    <div>
                        <p>{result.exists ? 'Resolved successfully.' : (typeof result.error === 'string' ? result.error : "Couldn't find that path from this server.")}</p>
                        {result.resolved_path && <code className="text-xs block mt-1 opacity-80">{result.resolved_path}</code>}
                    </div>
                </div>
            )}

            {result && !result.exists && (
                <div className="space-y-2">
                    <p className="text-sm font-medium text-gray-700 dark:text-gray-300">Add a path mapping and try again:</p>
                    {mappings.map((m, i) => (
                        <div key={i} className="flex gap-2 items-end">
                            <div className="flex-1 space-y-1">
                                <label htmlFor={`${idPrefix}-remote-${i}`} className="block text-xs font-medium text-gray-600 dark:text-gray-400">Remote prefix</label>
                                <input id={`${idPrefix}-remote-${i}`} type="text" value={m.remote} onChange={(e) => updateMapping(i, 'remote', e.target.value)} placeholder="e.g. /tv" className={`${INPUT} px-2 py-1.5 text-xs font-mono`} />
                            </div>
                            <div className="flex-1 space-y-1">
                                <label htmlFor={`${idPrefix}-local-${i}`} className="block text-xs font-medium text-gray-600 dark:text-gray-400">Local prefix</label>
                                <input id={`${idPrefix}-local-${i}`} type="text" value={m.local} onChange={(e) => updateMapping(i, 'local', e.target.value)} placeholder="e.g. D:\Media\TV" className={`${INPUT} px-2 py-1.5 text-xs font-mono`} />
                            </div>
                            <IconButton icon={X} label={`Remove path mapping ${i + 1}`} onClick={() => removeMapping(i)} className="shrink-0 hover:text-rose-600 dark:hover:text-rose-400" />
                        </div>
                    ))}
                    <div className="flex gap-2">
                        <button onClick={addMapping} className="text-xs text-indigo-600 dark:text-indigo-400 hover:underline">+ Add mapping</button>
                        {mappings.length > 0 && <button onClick={runTest} className="text-xs text-indigo-600 dark:text-indigo-400 hover:underline">Re-test</button>}
                    </div>
                </div>
            )}

            <div className="flex items-center justify-between pt-2">
                <button onClick={onBack} disabled={!onBack} className="text-sm text-muted hover:text-gray-600 dark:hover:text-gray-300 disabled:opacity-0">Back</button>
                <div className="flex gap-3">
                    <button onClick={onSkip} className="text-sm text-muted hover:text-gray-600 dark:hover:text-gray-300">Skip</button>
                    <button onClick={handleNext} disabled={saving} className="px-5 py-2 bg-indigo-600 hover:bg-indigo-700 text-white rounded-lg text-sm font-medium disabled:opacity-50">
                        {saving ? 'Saving...' : 'Continue'}
                    </button>
                </div>
            </div>
        </div>
    );
};

export default StepPathCheck;
