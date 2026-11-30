import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { AlertCircle, AlertTriangle, CheckCircle2, Download, Film, Layers, RefreshCw, Sparkles } from 'lucide-react';
import { api } from '../../../api';
import { useToast } from '../../../context/ToastContext';
import { Button, Checkbox, EmptyState, IconButton, Modal, Notice, Spinner, StatusChip } from '../../ui';

const FORMAT_TONE = { ass: 'accent', ssa: 'accent', subrip: 'success', srt: 'success', mov_text: 'success', webvtt: 'success' };

// The subtitle tracks inside an episode's video: pick one (the best is preselected) and extract it as the episode's
// English source.
const EmbeddedTracksModal = ({ isOpen, onClose, projectName, episodeName, onExtractionComplete, onSuccess, toast: toastProp }) => {
    const contextToast = useToast();
    const toast = toastProp || contextToast;

    const [loading, setLoading] = useState(true);
    const [probeData, setProbeData] = useState(null);
    const [selected, setSelected] = useState(null);
    const [migrateSrt, setMigrateSrt] = useState(true);
    const [forceOverwrite, setForceOverwrite] = useState(false);
    const [extracting, setExtracting] = useState(false);
    const [result, setResult] = useState(null);   // {ok, text}

    const load = async (forceRefresh = false) => {
        if (!projectName || !episodeName) return;
        setLoading(true);
        setResult(null);
        if (forceRefresh) setProbeData(null);
        try {
            const res = await api.probeEpisodeEmbedded(projectName, episodeName, forceRefresh);
            setProbeData(res.data);
            const recommended = res.data?.recommended_stream_index;
            setSelected(recommended ?? res.data?.tracks?.find(t => !t.is_image)?.index ?? null);
        } catch (err) {
            console.error('Failed to probe media container', err);
            toast?.error?.(err.response?.data?.detail || 'Could not read the subtitle tracks of the video.');
        } finally {
            setLoading(false);
        }
    };

    useEffect(() => {
        setProbeData(null);
        setSelected(null);
        setResult(null);
        if (isOpen) load(false);
    }, [isOpen, projectName, episodeName]);   // eslint-disable-line react-hooks/exhaustive-deps

    const handleExtract = async () => {
        setExtracting(true);
        setResult(null);
        try {
            const res = await api.extractEpisodeEmbedded(projectName, episodeName, {
                stream_index: selected,
                force: forceOverwrite,
                migrate_srt: migrateSrt,
                auto_translate: false,
            });
            const data = res.data;
            const moved = data.migrated_sibling ? ` The earlier SRT translation is kept as ${data.migrated_sibling}.` : '';
            setResult({ ok: true, text: `Track ${data.stream_index} is the episode's source now: ${data.line_count} lines.${moved}` });
            toast?.success?.(`Extracted ${data.line_count} lines from track ${data.stream_index}.`);
            onExtractionComplete?.(data);
            onSuccess?.(data);
        } catch (err) {
            console.error('Extraction failed', err);
            const msg = err.response?.data?.detail || err.message || 'The extraction failed.';
            setResult({ ok: false, text: msg });
        } finally {
            setExtracting(false);
        }
    };

    const tracks = probeData?.tracks || [];
    const recommended = probeData?.recommended_stream_index;
    const textTracks = probeData?.text_tracks_count ?? ((probeData?.ass_tracks_count || 0) + (probeData?.srt_tracks_count || 0));
    const ready = !loading && probeData?.has_media && probeData?.tools_available && tracks.length > 0;

    return (
        <Modal
            open={isOpen}
            onClose={onClose}
            dismissible={!extracting}
            icon={Film}
            title="Subtitles inside the video"
            subtitle={probeData?.media_filename || episodeName}
            width="2xl"
            headerActions={<IconButton icon={RefreshCw} label="Read the video again" onClick={() => load(true)} disabled={loading || extracting} />}
            footerStart={ready ? `${textTracks} text track${textTracks === 1 ? '' : 's'} of ${probeData.total_tracks}` : null}
            footer={(
                <>
                    <Button variant="ghost" onClick={onClose} disabled={extracting}>Close</Button>
                    {ready && (
                        <Button variant="primary" icon={Download} loading={extracting} disabled={selected == null} onClick={handleExtract} data-autofocus="">
                            {extracting ? 'Extracting…' : `Extract track ${selected ?? ''}`}
                        </Button>
                    )}
                </>
            )}
        >
            {loading ? (
                <Spinner label="Reading the subtitle tracks of the video…" />
            ) : !probeData?.has_media ? (
                <Notice tone="danger" icon={AlertCircle} title="No video to read">
                    {probeData?.error || 'This episode is not linked to a video file, or the file cannot be reached.'} Sync the show
                    with Sonarr or Radarr, or check the path mappings in Settings › Connections.
                </Notice>
            ) : !probeData?.tools_available ? (
                <Notice tone="warning" icon={AlertTriangle} title="ffmpeg is not installed">
                    Omnisub reads subtitles inside videos with ffmpeg. Install it, or set its location in{' '}
                    <Link to="/settings?section=subtitles" className="font-medium underline" onClick={onClose}>Settings › Subtitles</Link>.
                </Notice>
            ) : tracks.length === 0 ? (
                <EmptyState icon={Layers} title="No subtitle tracks in this video" description="Add an English subtitle file next to the video, or upload one on the show's page." />
            ) : (
                <div className="space-y-5">
                    <fieldset>
                        <legend className="mb-2 text-sm font-medium text-gray-700 dark:text-gray-300">Track to use as the English source</legend>
                        <div className="space-y-2">
                            {tracks.map(track => {
                                const active = selected === track.index;
                                const codec = (track.codec || '').toLowerCase();
                                return (
                                    <label
                                        key={track.index}
                                        className={`flex cursor-pointer items-start gap-3 rounded-lg border px-3 py-2.5 transition-colors has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-indigo-500 ${
                                            track.is_image ? 'cursor-not-allowed opacity-60' : ''
                                        } ${active
                                            ? 'border-indigo-500 bg-indigo-50/60 dark:border-indigo-400 dark:bg-indigo-950/40'
                                            : 'border-gray-200 hover:bg-gray-50 dark:border-gray-700 dark:hover:bg-gray-800'}`}
                                    >
                                        <input type="radio" name="embedded-track" className="mt-1 h-4 w-4 text-indigo-600 focus:ring-indigo-500"
                                            checked={active} disabled={track.is_image} onChange={() => setSelected(track.index)} />
                                        <div className="min-w-0 flex-1">
                                            <div className="flex flex-wrap items-center gap-1.5">
                                                <span className="text-sm font-medium text-gray-900 dark:text-white">{track.title || `Track ${track.index}`}</span>
                                                <StatusChip tone={track.is_image ? 'warning' : (FORMAT_TONE[codec] || 'neutral')}>{(track.codec || 'unknown').toUpperCase()}</StatusChip>
                                                <StatusChip>{(track.language || 'und').toUpperCase()}</StatusChip>
                                                {track.default && <StatusChip tone="info">Default</StatusChip>}
                                                {track.forced && <StatusChip tone="warning">Forced</StatusChip>}
                                            </div>
                                            <div className="mt-1 flex flex-wrap gap-x-3 text-xs text-gray-500 dark:text-gray-400">
                                                <span>Track {track.index}</span>
                                                {track.frames > 0 && <span>{track.frames} lines</span>}
                                                {track.is_image && <span>Pictures of text: cannot be translated</span>}
                                                {track.penalty_reasons?.length > 0 && <span className="text-amber-600 dark:text-amber-400">Probably signs only ({track.penalty_reasons.join(', ')})</span>}
                                            </div>
                                        </div>
                                        {track.index === recommended && (
                                            <StatusChip tone="success" icon={Sparkles} className="shrink-0">Best match</StatusChip>
                                        )}
                                    </label>
                                );
                            })}
                        </div>
                    </fieldset>

                    <div className="space-y-3">
                        <Checkbox
                            checked={migrateSrt}
                            onChange={setMigrateSrt}
                            label="Keep the current SRT translation"
                            description="If the episode was translated from an SRT file, that translation stays as a second version of it."
                        />
                        <Checkbox
                            checked={forceOverwrite}
                            onChange={setForceOverwrite}
                            label="Extract again"
                            description={probeData?.sidecar_exists ? `A ${(probeData.current_format || 'subtitle').toUpperCase()} file from this video is already next to it.` : 'Even if a subtitle file from this video is already next to it.'}
                        />
                    </div>

                    {result && (
                        <Notice tone={result.ok ? 'success' : 'danger'} icon={result.ok ? CheckCircle2 : AlertCircle} title={result.ok ? 'Extracted' : 'The extraction failed'}>
                            {result.text}
                        </Notice>
                    )}
                </div>
            )}
        </Modal>
    );
};

export default EmbeddedTracksModal;
