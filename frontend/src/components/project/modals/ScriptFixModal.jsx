import { useEffect, useState } from 'react';
import { CheckCircle2, ShieldAlert, Wrench } from 'lucide-react';
import { api } from '../../../api';
import { Button, Modal, Notice, Spinner } from '../../ui';

// Letters of another alphabet that look the same (a Latin "o" in a Greek word, a Cyrillic "а"): invisible to the eye,
// but they break search, spell checking and some players' fonts. Lists them and repairs them in place.
const ScriptFixModal = ({ isOpen, onClose, projectName, episodeName, onSuccess, toast }) => {
    const [scanning, setScanning] = useState(true);
    const [scanData, setScanData] = useState(null);
    const [repairing, setRepairing] = useState(false);

    useEffect(() => {
        if (!isOpen || !projectName || !episodeName) return;
        setScanning(true);
        setScanData(null);
        api.scanScript(projectName, episodeName)
            .then(res => setScanData(res.data))
            .catch(err => {
                console.error('ScriptGuard scan failed', err);
                toast?.error?.('Could not check the letters of this episode.');
            })
            .finally(() => setScanning(false));
    }, [isOpen, projectName, episodeName, toast]);

    const handleRepair = async () => {
        setRepairing(true);
        try {
            const res = await api.fixScript(projectName, episodeName);
            const n = res.data?.repaired_count;
            toast?.success?.(n ? `Repaired ${n} letter${n === 1 ? '' : 's'}.` : 'Repaired the letters.');
            onSuccess?.();
            onClose();
        } catch (err) {
            console.error('ScriptGuard fix failed', err);
            toast?.error?.('Could not repair the letters.');
        } finally {
            setRepairing(false);
        }
    };

    const count = scanData?.violations_count || 0;
    return (
        <Modal
            open={isOpen}
            onClose={onClose}
            icon={ShieldAlert}
            title="Check for letters of the wrong alphabet"
            subtitle={episodeName}
            width="lg"
            footer={(
                <>
                    <Button variant="ghost" onClick={onClose}>Close</Button>
                    {count > 0 && (
                        <Button variant="primary" icon={Wrench} loading={repairing} onClick={handleRepair} data-autofocus="">
                            Repair {count} letter{count === 1 ? '' : 's'}
                        </Button>
                    )}
                </>
            )}
        >
            {scanning ? (
                <Spinner label="Looking for look-alike letters…" />
            ) : scanData ? (
                <div className="space-y-4">
                    {count === 0 ? (
                        <Notice tone="success" icon={CheckCircle2} title="No letters of the wrong alphabet">
                            Every word is written in one alphabet.
                        </Notice>
                    ) : (
                        <Notice tone="warning" icon={ShieldAlert} title={`${count} letter${count === 1 ? '' : 's'} of the wrong alphabet`}>
                            Latin or Cyrillic letters that look like the right ones were found inside words. Repairing replaces
                            them with the right letters; nothing else changes.
                        </Notice>
                    )}
                    {count > 0 && scanData.samples?.length > 0 && (
                        <div>
                            <div className="mb-1.5 text-xs font-medium text-gray-500 dark:text-gray-400">Examples</div>
                            <ul className="max-h-48 space-y-1 overflow-y-auto rounded-lg border border-gray-200 bg-gray-50 p-2 text-sm dark:border-gray-700 dark:bg-gray-900">
                                {scanData.samples.map((sample, i) => (
                                    <li key={i} className="rounded bg-white px-2 py-1 shadow-sm dark:bg-gray-800">
                                        <span className="font-medium text-rose-600 dark:text-rose-400">{sample.word}</span>
                                        <span className="mx-2 text-gray-400" aria-hidden="true">→</span>
                                        <span className="sr-only"> becomes </span>
                                        <span className="font-medium text-emerald-700 dark:text-emerald-400">{sample.fixed}</span>
                                    </li>
                                ))}
                            </ul>
                        </div>
                    )}
                </div>
            ) : (
                <p className="text-sm text-gray-500 dark:text-gray-400">The check did not complete.</p>
            )}
        </Modal>
    );
};

export default ScriptFixModal;
