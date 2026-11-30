import { useEffect, useState } from 'react';
import { AlertTriangle, CheckCircle2, Languages, Search } from 'lucide-react';
import { api } from '../../../api';
import { Button, Modal, Notice, Spinner } from '../../ui';

// Which lines of one translated episode are still untranslated, and a way to translate just those.
const CheckMissingModal = ({ isOpen, onClose, projectName, episodeName, onSuccess, toast }) => {
    const [scanning, setScanning] = useState(true);
    const [report, setReport] = useState(null);
    const [translating, setTranslating] = useState(false);

    useEffect(() => {
        if (!isOpen || !projectName || !episodeName) return;
        setScanning(true);
        setReport(null);
        api.checkMissingLines(projectName, episodeName)
            .then(res => setReport(res.data))
            .catch(err => {
                console.error('Check missing failed', err);
                toast?.error?.('Could not check the episode for missing lines.');
            })
            .finally(() => setScanning(false));
    }, [isOpen, projectName, episodeName, toast]);

    const handleTranslateMissing = async () => {
        setTranslating(true);
        try {
            await api.translateMissingLines(projectName, episodeName);
            toast?.success?.('The missing lines are queued for translation.');
            onSuccess?.();
            onClose();
        } catch (err) {
            console.error('Failed to translate missing lines', err);
            toast?.error?.('Could not queue the missing lines.');
        } finally {
            setTranslating(false);
        }
    };

    const missing = report?.missing_count || 0;
    const total = report?.total_lines || 0;
    const indices = report?.missing_indices || [];

    return (
        <Modal
            open={isOpen}
            onClose={onClose}
            icon={Search}
            title="Check for missing lines"
            subtitle={episodeName}
            width="lg"
            footer={(
                <>
                    <Button variant="ghost" onClick={onClose}>Close</Button>
                    {missing > 0 && (
                        <Button variant="primary" icon={Languages} loading={translating} onClick={handleTranslateMissing} data-autofocus="">
                            Translate the missing lines
                        </Button>
                    )}
                </>
            )}
        >
            {scanning ? (
                <Spinner label="Comparing the translation with the English lines…" />
            ) : report ? (
                <div className="space-y-4">
                    {missing === 0 ? (
                        <Notice tone="success" icon={CheckCircle2} title="Every line is translated">
                            {total ? `All ${total} lines of the English source have a translation.` : 'The English source has no lines to translate.'}
                        </Notice>
                    ) : (
                        <Notice tone="warning" icon={AlertTriangle} title={`${missing} line${missing === 1 ? '' : 's'} not translated yet`}>
                            {total ? `${total - indices.length} of ${total} lines are translated.` : null}
                        </Notice>
                    )}
                    {indices.length > 0 && (
                        <div>
                            <div className="mb-1.5 text-xs font-medium text-gray-500 dark:text-gray-400">Lines without a translation</div>
                            <div className="flex max-h-48 flex-wrap gap-1 overflow-y-auto rounded-lg border border-gray-200 bg-gray-50 p-2 dark:border-gray-700 dark:bg-gray-900">
                                {indices.slice(0, 80).map(idx => (
                                    <span key={idx} className="rounded bg-white px-1.5 py-0.5 font-mono text-xs tabular-nums text-gray-700 shadow-sm dark:bg-gray-800 dark:text-gray-300">
                                        {idx + 1}
                                    </span>
                                ))}
                                {indices.length > 80 && <span className="px-1 text-xs text-gray-500">and {indices.length - 80} more</span>}
                            </div>
                        </div>
                    )}
                </div>
            ) : (
                <p className="text-sm text-gray-500 dark:text-gray-400">The check did not complete.</p>
            )}
        </Modal>
    );
};

export default CheckMissingModal;
