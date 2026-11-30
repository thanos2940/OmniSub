import { useEffect, useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { getSavedSyncOptions, saveSyncOptions } from './library/syncOptions';
import { Button, Checkbox, ChoiceGroup, Modal } from './ui';

// How thoroughly a sync looks for subtitles: the three combinations of the two scan options that make sense.
const DEPTHS = [
    { id: 'quick', label: 'Quick', description: 'SRT files only', options: { scan_ass: false, extract_embedded_ass: false } },
    { id: 'standard', label: 'Standard', description: 'SRT and ASS files', options: { scan_ass: true, extract_embedded_ass: false } },
    { id: 'thorough', label: 'Thorough', description: 'Also inside the videos (slower)', options: { scan_ass: true, extract_embedded_ass: true } },
];
const depthOf = (o) => (o.extract_embedded_ass ? 'thorough' : o.scan_ass ? 'standard' : 'quick');

// "Sync options…" on the Library: which service to read and how thoroughly to look for subtitles. "Sync now" uses
// the remembered choice without asking.
const LibrarySyncModal = ({ isOpen, onClose, onConfirm, isProjectSpecific = false, projectName = null }) => {
    const [options, setOptions] = useState(getSavedSyncOptions);
    const [saveDefault, setSaveDefault] = useState(true);

    useEffect(() => {
        if (isOpen) setOptions(getSavedSyncOptions());
    }, [isOpen]);

    const handleStart = () => {
        if (saveDefault) saveSyncOptions(options);
        onConfirm(options);
        onClose();
    };

    const depth = DEPTHS.find(d => d.id === depthOf(options));
    return (
        <Modal
            open={isOpen}
            onClose={onClose}
            icon={RefreshCw}
            title="Sync the library"
            subtitle={projectName ? `Only ${projectName}` : 'Reads your titles from Sonarr and Radarr and the subtitle files next to the videos.'}
            width="lg"
            footer={(
                <>
                    <Button variant="ghost" onClick={onClose}>Cancel</Button>
                    <Button variant="primary" icon={RefreshCw} onClick={handleStart} data-autofocus="">Sync now</Button>
                </>
            )}
        >
            <div className="space-y-5">
                {!isProjectSpecific && (
                    <ChoiceGroup
                        label="From"
                        value={options.source}
                        onChange={(source) => setOptions(prev => ({ ...prev, source }))}
                        options={[
                            { id: 'both', label: 'Sonarr and Radarr' },
                            { id: 'sonarr', label: 'Sonarr', description: 'Series' },
                            { id: 'radarr', label: 'Radarr', description: 'Movies' },
                        ]}
                    />
                )}
                <ChoiceGroup
                    label="Look for"
                    value={depth.id}
                    onChange={(id) => setOptions(prev => ({ ...prev, ...DEPTHS.find(d => d.id === id).options }))}
                    options={DEPTHS}
                />
                <p className="text-xs text-gray-500 dark:text-gray-400">
                    {depth.id === 'thorough'
                        ? 'Videos without a subtitle file are opened with ffmpeg to find a text subtitle inside them. That reads every such video, so a first sync of a big library takes a while.'
                        : depth.id === 'standard'
                            ? 'ASS files keep the styling and signs of anime and fansubs. Subtitles inside videos are still found when an episode is translated.'
                            : 'Fastest. ASS files and subtitles inside videos are still found when an episode is translated.'}
                </p>
                <Checkbox checked={saveDefault} onChange={setSaveDefault} label="Use these for every sync" description="Sync now on the Library uses them too." />
            </div>
        </Modal>
    );
};

export default LibrarySyncModal;
