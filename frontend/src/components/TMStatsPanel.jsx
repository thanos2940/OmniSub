import { useCallback, useEffect, useState } from 'react';
import { RefreshCw, Trash2 } from 'lucide-react';
import { api } from '../api';
import { useToast } from '../context/ToastContext';
import { Button, Card, ConfirmDialog, IconButton, Spinner, Stat } from './ui';

// The project's Translation Memory: what it holds and a way to empty it. Translation reuses these pairs (exact
// repeats of a line, and similar lines as examples), so a person's corrections carry over to later episodes.
const TMStatsPanel = ({ projectName }) => {
    const [stats, setStats] = useState(null);
    const [loading, setLoading] = useState(true);
    const [confirm, setConfirm] = useState(false);
    const [clearing, setClearing] = useState(false);
    const toast = useToast();

    const load = useCallback(async () => {
        setLoading(true);
        try {
            const res = await api.getTmStats(projectName);
            setStats(res.data || null);
        } catch {
            setStats(null);
        } finally {
            setLoading(false);
        }
    }, [projectName]);

    useEffect(() => { load(); }, [load]);

    const clear = async () => {
        setClearing(true);
        try {
            await api.clearTm(projectName);
            toast.success('Translation Memory cleared.');
            setConfirm(false);
            await load();
        } catch {
            toast.error('Could not clear the Translation Memory.');
        } finally {
            setClearing(false);
        }
    };

    const total = stats?.total_records || 0;
    return (
        <Card
            title="Translation Memory"
            subtitle="Line pairs from this show's translations and your corrections. Repeated lines reuse them; similar lines get them as examples."
            actions={(
                <>
                    <IconButton icon={RefreshCw} label="Refresh" onClick={load} />
                    <Button size="sm" variant="danger" icon={Trash2} disabled={!total} onClick={() => setConfirm(true)}>Clear</Button>
                </>
            )}
        >
            {loading && !stats ? (
                <Spinner label="Reading the memory…" />
            ) : stats ? (
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
                    <Stat label="Line pairs" value={total} hint="stored for this show" />
                    <Stat label="Episodes" value={stats.unique_episodes || 0} hint="they come from" />
                    <Stat label="Your corrections" value={stats.user_edited_count || 0} hint="preferred over the rest" tone={stats.user_edited_count ? 'success' : 'neutral'} />
                </div>
            ) : (
                <p className="text-sm text-gray-500 dark:text-gray-400">The Translation Memory could not be read.</p>
            )}
            <ConfirmDialog
                open={confirm}
                title="Clear the Translation Memory?"
                message={`All ${total} line pairs of ${projectName}, your corrections included, are deleted. Translations already made are not changed; later ones no longer reuse these.`}
                confirmLabel="Clear"
                danger
                busy={clearing}
                onConfirm={clear}
                onCancel={() => setConfirm(false)}
            />
        </Card>
    );
};

export default TMStatsPanel;
