import { useState } from 'react';
import { Wrench } from 'lucide-react';
import { api } from '../../../api';
import { Button, Checkbox, ChoiceGroup, Modal } from '../../ui';

// SubtitleEdit's command-line fixes for one or more episodes: common errors, and lines too long to read.
const ApplyFixesModal = ({ isOpen, onClose, projectName, episodeName = null, isBatch = false, selectedEpisodes = [], onSuccess, toast }) => {
    const [targetTrack, setTargetTrack] = useState('target'); // 'target' | 'source' | 'both'
    const [fixErrors, setFixErrors] = useState(true);
    const [splitLines, setSplitLines] = useState(true);
    const [running, setRunning] = useState(false);

    const episodes = isBatch ? selectedEpisodes : (episodeName ? [episodeName] : []);
    const count = episodes.length;

    const handleApply = async () => {
        setRunning(true);
        try {
            let done = 0;
            for (const ep of episodes) {
                await api.applyEpisodeFixes(projectName, ep, {
                    target_track: targetTrack,
                    fix_common_errors: fixErrors,
                    split_long_lines: splitLines,
                });
                done++;
            }
            toast?.success?.(`SubtitleEdit fixed ${done} episode${done === 1 ? '' : 's'}.`);
            onSuccess?.();
            onClose();
        } catch (err) {
            console.error('Failed to apply fixes', err);
            toast?.error?.('SubtitleEdit could not fix the subtitles. Check its location in Settings › Subtitles.');
        } finally {
            setRunning(false);
        }
    };

    return (
        <Modal
            open={isOpen}
            onClose={onClose}
            dismissible={!running}
            icon={Wrench}
            title="Apply SubtitleEdit fixes"
            subtitle={count === 1 ? episodes[0] : `${count} episodes`}
            width="md"
            footer={(
                <>
                    <Button variant="ghost" onClick={onClose} disabled={running}>Cancel</Button>
                    <Button variant="primary" icon={Wrench} loading={running} disabled={!fixErrors && !splitLines} onClick={handleApply} data-autofocus="">
                        {running ? 'Fixing…' : 'Apply fixes'}
                    </Button>
                </>
            )}
        >
            <div className="space-y-5">
                <ChoiceGroup
                    label="Which subtitle"
                    value={targetTrack}
                    onChange={setTargetTrack}
                    options={[
                        { id: 'target', label: 'Translation' },
                        { id: 'source', label: 'English source' },
                        { id: 'both', label: 'Both' },
                    ]}
                />
                <div className="space-y-3">
                    <Checkbox checked={fixErrors} onChange={setFixErrors} label="Fix common errors"
                        description="OCR typos, punctuation and tags that were never closed." />
                    <Checkbox checked={splitLines} onChange={setSplitLines} label="Split long lines"
                        description="Lines longer than the characters-per-line limit in Settings › Subtitles." />
                </div>
            </div>
        </Modal>
    );
};

export default ApplyFixesModal;
