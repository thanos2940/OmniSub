import { useCallback, useMemo, useState } from 'react';
import { api } from '../../api';
import { useJobActions, useJobSelector } from '../../context/JobContext';
import { useToast } from '../../context/ToastContext';
import { createEtagCache } from '../../utils/etagCache';
import { backgroundJobs, jobTitle, liveQueueRows } from './liveWork';

const errorText = (err) => err?.response?.data?.detail || err?.response?.data?.message || err?.message || 'unknown error';

const liveRowEqual = (a, b) => (
    a === b
    || (
        !!a && !!b
        && a.id === b.id
        && a.project === b.project
        && a.episode === b.episode
        && a.kind === b.kind
        && a.engine === b.engine
        && a.status === b.status
        && a.orphaned === b.orphaned
        && a.message === b.message
        && a.progress === b.progress
        && a.unitsDone === b.unitsDone
        && a.unitsTotal === b.unitsTotal
        && a.link === b.link
    )
);

const liveQueueRowsEqual = (a, b) => {
    if (a === b) return true;
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
        if (!liveRowEqual(a[i], b[i])) return false;
    }
    return true;
};

const bgJobEqual = (a, b) => (
    a === b
    || (
        !!a && !!b
        && a.id === b.id
        && a.type === b.type
        && a.status === b.status
        && a.progress === b.progress
        && a.message === b.message
        && a.project_name === b.project_name
        && a.episode_name === b.episode_name
        && a.metadata?.link === b.metadata?.link
        && a.started_at === b.started_at
        && a.finished_at === b.finished_at
    )
);

const bgJobListEqual = (a, b) => {
    if (a === b) return true;
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
        if (!bgJobEqual(a[i], b[i])) return false;
    }
    return true;
};

const backgroundJobsEqual = (a, b) => (
    a === b
    || (!!a && !!b && bgJobListEqual(a.live, b.live) && bgJobListEqual(a.finished, b.finished))
);

const summaryEqual = (a, b) => {
    if (a === b) return true;
    if (!a || !b) return false;
    return (
        (a.pending || 0) === (b.pending || 0)
        && (a.completed_today || 0) === (b.completed_today || 0)
        && (a.failed || 0) === (b.failed || 0)
    );
};

// The log of one background job for QueueLogsModal: `logs` is { title, lines }, null while closed.
export function useJobLogs() {
    const [logs, setLogs] = useState(null);
    const [answers] = useState(createEtagCache);

    // The snapshot carries the last 50 log lines; the job itself has them all.
    const showLogs = useCallback(async (job) => {
        const title = jobTitle(job);
        setLogs({ title, lines: job.logs || [] });
        try {
            const data = await answers.fetch(job.id, etag => (
                etag ? api.getJob(job.id, undefined, etag) : api.getJob(job.id)
            ));
            if (Array.isArray(data?.logs)) setLogs({ title, lines: data.logs });
        } catch {
            // keep the lines the snapshot had
        }
    }, [answers]);

    const closeLogs = useCallback(() => setLogs(null), []);

    return { logs, showLogs, closeLogs };
}

// The live work from the shared activity snapshot (no request of its own) and what can be done about it:
// cancel or put back an episode, cancel or dismiss a background job, read a job's log.
export function useLiveWork({ includeSummary = true } = {}) {
    const { cancelJob, removeJob, refresh } = useJobActions();
    const toast = useToast();
    const { logs, showLogs, closeLogs } = useJobLogs();

    const rows = useJobSelector(
        (state) => liveQueueRows(state.snapshot, state.activeJobs),
        liveQueueRowsEqual,
    );
    const { live: jobs, finished } = useJobSelector(
        (state) => backgroundJobs(state.activeJobs),
        backgroundJobsEqual,
    );
    const summary = useJobSelector(
        (state) => (includeSummary ? (state.snapshot?.summary || null) : null),
        summaryEqual,
    );
    const snapshot = useMemo(() => (summary ? { summary } : null), [summary]);

    const cancelRow = useCallback(async (id) => {
        try {
            await api.cancelQueueItem(id);
            toast.success('Cancelled.');
        } catch (err) {
            toast.error(`Could not cancel it: ${errorText(err)}`);
        }
        refresh();
    }, [toast, refresh]);

    const releaseRow = useCallback(async (id) => {
        try {
            await api.releaseQueueItem(id);
            toast.success('Put back in the queue.');
        } catch (err) {
            toast.error(errorText(err));
        }
        refresh();
    }, [toast, refresh]);

    const cancelBackgroundJob = useCallback(async (id) => {
        await cancelJob(id);
        toast.info('Cancel requested.');
    }, [cancelJob, toast]);

    return {
        snapshot, rows, jobs, finished, logs,
        closeLogs,
        cancelRow, releaseRow, cancelJob: cancelBackgroundJob, dismissJob: removeJob, showLogs,
    };
}
