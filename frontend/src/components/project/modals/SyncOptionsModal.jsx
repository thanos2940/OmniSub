import { useState, useEffect, useCallback } from 'react';
import { CheckCircle2, FileWarning, Languages, RefreshCw, RotateCcw, Wrench } from 'lucide-react';
import { api } from '../../../api';
import { brokenGroups, repairSummary } from '../../../utils/translationAudit';
import { Button, Checkbox, Modal, Notice } from '../../ui';

// "3 translations found, 1 deleted, 1 queued again, 2 renamed": what a read of the files changed.
const fileSummary = (d) => {
    const parts = [`${d.translations_found || 0} translation(s) found`];
    if (d.translations_removed) parts.push(`${d.translations_removed} deleted outside Omnisub`);
    if (d.queue_requeued) parts.push(`${d.queue_requeued} queued again`);
    if (d.subtitles_renamed) parts.push(`${d.subtitles_renamed} renamed after their video`);
    if (d.new_episodes_added) parts.push(`${d.new_episodes_added} new episode(s)`);
    return parts.join(', ') + '.';
};

const SyncOptionsModal = ({
    isOpen,
    onClose,
    projectName,
    onSuccess,
    toast,
}) => {
    const [syncing, setSyncing] = useState(false);
    const [extractAss, setExtractAss] = useState(true);
    const [scanMissing, setScanMissing] = useState(true);
    const [scanDiskSubs, setScanDiskSubs] = useState(true);
    const [reQueueRemoved, setReQueueRemoved] = useState(true);

    const [autoRenameMatchingMedia, setAutoRenameMatchingMedia] = useState(true);
    const [renaming, setRenaming] = useState(false);
    // Subtitles named after an outdated video file (dry run on open).
    const [nameCheck, setNameCheck] = useState(null);
    // Episodes whose stored translation still has English lines / untranslated signs.
    const [audit, setAudit] = useState(null);
    const [auditing, setAuditing] = useState(false);
    const [repairing, setRepairing] = useState(false);
    // A repair changed the project's data. The page behind the dialog is refreshed when the dialog closes:
    // refreshing right away would reload the whole page and reset the dialog, hiding what is left to fix.
    const [repaired, setRepaired] = useState(false);

    const checkNames = useCallback(async () => {
        try {
            const res = await api.renameProjectSubtitles(projectName, false);
            setNameCheck(res.data || null);
        } catch {
            setNameCheck(null);
        }
    }, [projectName]);

    useEffect(() => {
        if (isOpen) {
            setAudit(null);
            setRepaired(false);
            checkNames();
        }
    }, [isOpen, checkNames]);

    const handleClose = () => {
        if (repaired && onSuccess) onSuccess();
        onClose();
    };

    const handleAudit = async (requeue = false) => {
        setAuditing(true);
        try {
            const res = await api.auditProjectTranslations(projectName, requeue);
            setAudit(res.data);
            if (requeue && toast?.success) {
                // Queuing repairs first, so say what it changed along with what it queued.
                const changes = repairSummary(res.data);
                toast.success((res.data?.enqueue?.message || 'Queued the episodes: only their problem lines are translated again.') + (changes ? ` ${changes}.` : ''));
                if (onSuccess) onSuccess();
            }
        } catch (err) {
            if (toast?.error) toast.error(err.response?.data?.message || 'Could not check the translations.');
        } finally {
            setAuditing(false);
        }
    };

    // Fixes garbled encoding and leftover prompt text in place (nothing is queued), then checks again so the
    // list shows what is left (lines with mixed alphabets, lines the repair cleared).
    const handleRepair = async () => {
        setRepairing(true);
        try {
            const res = await api.auditProjectTranslations(projectName, false, { repair: true });
            const summary = repairSummary(res.data);
            if (toast?.success) toast.success(summary ? `Repaired. ${summary}.` : 'Nothing needed repairing.');
            let next = res.data;
            try {
                next = (await api.auditProjectTranslations(projectName, false)).data;
            } catch {
                // keep the repair response; "Check again" refreshes the list
            }
            setAudit(next);
            setRepaired(true);
        } catch (err) {
            if (toast?.error) toast.error(err.response?.data?.message || err.response?.data?.detail || 'Could not repair the episodes.');
        } finally {
            setRepairing(false);
        }
    };

    // Episodes with lines that carry another line's translation (by the audit), with their line counts.
    const misplacedList = (eps) => eps.slice(0, 8).map((ep) => {
        const n = audit?.episodes?.find((e) => e.episode_name === ep)?.misplaced || 0;
        return `${ep} (${n})`;
    }).join(', ') + (eps.length > 8 ? '…' : '');
    const wrongEps = audit?.misplaced || [];
    const importedEps = audit?.misplaced_imported || [];
    // Episodes with broken text, split into what a repair can fix (garbled encoding, leftover prompt text)
    // and lines with mixed alphabets, which only a retranslation fixes. Without per-kind detail an episode
    // counts as repairable.
    const brokenRows = (audit?.broken || []).map((ep) => ({
        ep,
        ...brokenGroups(audit?.episodes?.find((e) => e.episode_name === ep)?.broken),
    }));
    const fixableEps = brokenRows.filter((r) => r.fixable > 0 || r.total === 0);
    const mixedEps = brokenRows.filter((r) => r.mixed > 0);
    const brokenList = (rows, pick) => rows.slice(0, 8).map((r) => (pick(r) > 0 ? `${r.ep} (${pick(r)})` : r.ep)).join(', ') + (rows.length > 8 ? '…' : '');
    const brokenCount = Math.max(audit?.broken_count || 0, brokenRows.length);
    const auditActionable = !!audit && (audit.incomplete_count > 0 || wrongEps.length > 0 || brokenCount > 0);

    const handleSync = async () => {
        setSyncing(true);
        try {
            await api.syncProject(projectName, {
                extract_ass: extractAss,
                scan_missing: scanMissing,
            });
            if (scanDiskSubs) {
                const diskRes = await api.syncProjectDisk(projectName, {
                    re_queue_removed: reQueueRemoved,
                    import_cues: true,
                    auto_add_new_episodes: scanMissing,
                    auto_rename_matching_media: autoRenameMatchingMedia,
                });
                const d = diskRes.data || {};
                if (toast?.success) {
                    toast.success(`Synced. ${fileSummary(d)}`);
                }
            } else {
                if (toast?.success) toast.success('Synced with Sonarr / Radarr.');
            }
            if (onSuccess) onSuccess();
            onClose();
        } catch (err) {
            console.error("Sync failed", err);
            // If arr sync failed, attempt direct disk sync
            if (scanDiskSubs) {
                try {
                    const diskRes = await api.syncProjectDisk(projectName, {
                        re_queue_removed: reQueueRemoved,
                        import_cues: true,
                        auto_add_new_episodes: scanMissing,
                        auto_rename_matching_media: autoRenameMatchingMedia,
                    });
                    const d = diskRes.data || {};
                    if (toast?.success) {
                        toast.success(`Sonarr / Radarr did not answer, so only the files were read. ${fileSummary(d)}`);
                    }
                    if (onSuccess) onSuccess();
                    onClose();
                    return;
                } catch {
                    // fall through to error
                }
            }
            if (toast?.error) toast.error('Could not sync the show.');
        } finally {
            setSyncing(false);
        }
    };

    const handleDiskSyncOnly = async () => {
        setSyncing(true);
        try {
            const diskRes = await api.syncProjectDisk(projectName, {
                re_queue_removed: reQueueRemoved,
                import_cues: true,
                auto_add_new_episodes: scanMissing,
                auto_rename_matching_media: autoRenameMatchingMedia,
            });
            const d = diskRes.data || {};
            if (toast?.success) {
                toast.success(`Read the files. ${fileSummary(d)}`);
            }
            if (onSuccess) onSuccess();
            onClose();
        } catch (err) {
            console.error("Disk sync failed", err);
            if (toast?.error) toast.error('Could not read the subtitle files.');
        } finally {
            setSyncing(false);
        }
    };

    const handleRenameSubtitlesOnly = async () => {
        setRenaming(true);
        try {
            const res = await api.renameProjectSubtitles(projectName, true);
            const data = res.data || {};
            if (toast?.success) {
                toast.success(`Renamed ${data.renamed_count || 0} subtitle file(s) after their video.` +
                    (data.conflicts?.length ? ` ${data.conflicts.length} left as they are: a file with the new name exists.` : ''));
            }
            await checkNames();
            if (onSuccess) onSuccess();
        } catch (err) {
            console.error("Rename subtitles failed", err);
            if (toast?.error) toast.error(err.response?.data?.detail || 'Could not rename the subtitles.');
        } finally {
            setRenaming(false);
        }
    };

    const busy = syncing || renaming;
    const mismatched = nameCheck?.mismatched_count || 0;
    const line = (label, value, tip) => (
        <li title={tip}><span className="font-medium">{label}</span> <span className="font-mono text-xs text-gray-500 dark:text-gray-400">{value}</span></li>
    );
    return (
        <Modal
            open={isOpen}
            onClose={handleClose}
            dismissible={!busy}
            icon={RefreshCw}
            title="Sync this show"
            subtitle={projectName}
            width="xl"
            footerStart={(
                <Button variant="ghost" size="sm" onClick={handleDiskSyncOnly} disabled={busy}
                    title="Read the subtitle files next to the videos without asking Sonarr or Radarr">
                    Only read the files
                </Button>
            )}
            footer={(
                <>
                    <Button variant="ghost" onClick={handleClose} disabled={busy}>Cancel</Button>
                    <Button variant="primary" icon={RefreshCw} loading={syncing} disabled={busy} onClick={handleSync} data-autofocus="">
                        {syncing ? 'Syncing…' : 'Sync'}
                    </Button>
                </>
            )}
        >
            <div className="space-y-5">
                <p className="text-sm text-gray-600 dark:text-gray-300">
                    Asks Sonarr or Radarr for the show&rsquo;s episodes and reads the subtitle files next to the videos: new episodes,
                    translations added or deleted outside Omnisub, and subtitles still named after an older video file.
                </p>

                {mismatched > 0 || nameCheck?.conflicts?.length > 0 ? (
                    <Notice tone="warning" icon={FileWarning}
                        title={`${mismatched} subtitle file${mismatched === 1 ? ' is' : 's are'} named after an older video`}
                        actions={mismatched > 0 && <Button size="sm" loading={renaming} disabled={busy} onClick={handleRenameSubtitlesOnly}>Rename to match</Button>}
                    >
                        <p>Plex only shows a subtitle named like its video (after an upgrade the video name changes).</p>
                        <ul className="mt-1.5 max-h-24 space-y-0.5 overflow-y-auto font-mono text-[11px] opacity-90">
                            {(nameCheck.mismatched || []).slice(0, 20).map((m) => (
                                <li key={m.old_name} className="truncate" title={`${m.old_name} → ${m.new_name}`}>{m.old_name} → {m.new_name}</li>
                            ))}
                            {(nameCheck.conflicts || []).map((c) => (
                                <li key={c} className="truncate text-rose-700 dark:text-rose-300" title={c}>{c}: a file with the new name already exists</li>
                            ))}
                        </ul>
                    </Notice>
                ) : null}

                <section className="space-y-3 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
                    <div className="flex flex-wrap items-start justify-between gap-2">
                        <div className="min-w-0">
                            <h2 className="flex items-center gap-1.5 text-sm font-semibold text-gray-900 dark:text-white">
                                <Languages size={15} className="text-indigo-500" aria-hidden="true" /> Check the translations
                            </h2>
                            <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                                English lines or signs left in translated episodes, lines that carry another line&rsquo;s translation,
                                and garbled or leftover prompt text.
                            </p>
                        </div>
                        <Button size="sm" loading={auditing} disabled={repairing} onClick={() => handleAudit(false)}>
                            {audit ? 'Check again' : 'Check'}
                        </Button>
                    </div>
                    {audit && (!auditActionable && importedEps.length === 0 ? (
                        <p className="flex items-center gap-1.5 text-sm font-medium text-emerald-700 dark:text-emerald-400">
                            <CheckCircle2 size={15} aria-hidden="true" /> Every translated episode is complete.
                        </p>
                    ) : (
                        <div className="space-y-3">
                            <ul className="space-y-1 text-sm text-gray-700 dark:text-gray-300">
                                {audit.incomplete_count > 0 && line(`${audit.incomplete_count} incomplete:`, audit.incomplete.slice(0, 8).join(', ') + (audit.incomplete.length > 8 ? '…' : ''))}
                                {wrongEps.length > 0 && line(`${wrongEps.length} with lines on the wrong line:`, misplacedList(wrongEps),
                                    'Translating again clears these lines (the old text is kept in misplaced_backup.json next to the episode)')}
                                {fixableEps.length > 0 && line(`${fixableEps.length} with garbled or leftover prompt text:`, brokenList(fixableEps, (r) => r.fixable),
                                    'Repair fixes garbled encoding without losing anything and clears leftover prompt text so it is translated again')}
                                {mixedEps.length > 0 && line(`${mixedEps.length} with mixed alphabets:`, brokenList(mixedEps, (r) => r.mixed),
                                    'Letters of another alphabet inside words: only translating again fixes these lines')}
                                {importedEps.length > 0 && line(`${importedEps.length} imported subtitle(s) that do not match the source:`, misplacedList(importedEps),
                                    'Files from elsewhere for another cut or timing: left as they are; retranslate them in full if needed')}
                            </ul>
                            {auditActionable && (
                                <div className="flex flex-wrap gap-2">
                                    {fixableEps.length > 0 && (
                                        <Button size="sm" icon={Wrench} loading={repairing} disabled={auditing} onClick={handleRepair}
                                            title="Fix garbled encoding and clear leftover prompt text in place; nothing is queued">
                                            Repair in place
                                        </Button>
                                    )}
                                    <Button size="sm" variant="primary" icon={RotateCcw} disabled={auditing || repairing} onClick={() => handleAudit(true)}
                                        title="Repair first, then queue these episodes so only their missing, misplaced and broken lines are translated again">
                                        Translate the problem lines again
                                    </Button>
                                </div>
                            )}
                        </div>
                    ))}
                </section>

                <section className="space-y-3">
                    <h2 className="text-sm font-semibold text-gray-900 dark:text-white">What a sync does</h2>
                    <Checkbox checked={scanDiskSubs} onChange={setScanDiskSubs}
                        label="Read the subtitle files next to the videos"
                        description="Translations found there are imported and their episodes marked done." />
                    {scanDiskSubs && (
                        <div className="space-y-3 border-l-2 border-gray-200 pl-4 dark:border-gray-700">
                            <Checkbox checked={autoRenameMatchingMedia} onChange={setAutoRenameMatchingMedia}
                                label="Rename subtitles after their video"
                                description="For subtitles still named after an older release. An existing file is never overwritten." />
                            <Checkbox checked={reQueueRemoved} onChange={setReQueueRemoved}
                                label="Translate again what was deleted"
                                description="A translation deleted from a reachable folder is marked untranslated and queued." />
                        </div>
                    )}
                    <Checkbox checked={extractAss} onChange={setExtractAss}
                        label="Take subtitles from inside the videos"
                        description="Episodes without a subtitle file get their English ASS track extracted." />
                    <Checkbox checked={scanMissing} onChange={setScanMissing}
                        label="Add new episodes"
                        description="Episodes downloaded since the last sync." />
                </section>
            </div>
        </Modal>
    );
};

export default SyncOptionsModal;
