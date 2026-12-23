import { useEffect, useRef } from 'react';
import { useJobActions, useJobSelector, useJobStore } from '../../context/JobContext';

const belongsTo = (job, projectName) =>
    !!job && (job.project_name === projectName || job.id?.includes(projectName) || job.description?.includes(projectName)
        || job.metadata?.projectId === projectName);

const sameRunningJob = (a, b) => {
    if (a === b) return true;
    if (!a || !b) return false;
    return a.id === b.id
        && a.type === b.type
        && a.status === b.status
        && a.progress === b.progress
        && a.message === b.message;
};

// Follows the background jobs of one kind for this project: returns the one running now and calls
// onCompleted(job) / onFailed(job) once per finished job (a completed job is removed from the tracker).
export function useProjectJob(types, projectName, { onCompleted, onFailed } = {}) {
    const { removeJob } = useJobActions();
    const jobStore = useJobStore();
    const handled = useRef(new Set());
    const callbacks = useRef({});
    callbacks.current = { onCompleted, onFailed };
    const typeKey = types.join('|');

    const running = useJobSelector((state) => {
        const allowedTypes = typeKey.split('|');
        const jobs = state.activeJobs || {};
        for (const job of Object.values(jobs)) {
            if (!job || !allowedTypes.includes(job.type) || !belongsTo(job, projectName)) continue;
            if (job.status === 'running' || job.status === 'pending') return job;
        }
        return null;
    }, sameRunningJob);

    useEffect(() => {
        if (!jobStore) return undefined;
        const allowedTypes = typeKey.split('|');
        const checkFinished = () => {
            const jobs = jobStore.getSnapshot()?.activeJobs || {};
            Object.values(jobs).forEach(job => {
                if (!job || !allowedTypes.includes(job.type) || !belongsTo(job, projectName) || handled.current.has(job.id)) return;
                if (job.status === 'completed') {
                    handled.current.add(job.id);
                    callbacks.current.onCompleted?.(job);
                    removeJob?.(job.id);
                } else if (job.status === 'failed') {
                    handled.current.add(job.id);
                    callbacks.current.onFailed?.(job);
                }
            });
        };
        checkFinished();
        return jobStore.subscribe(checkFinished);
    }, [jobStore, projectName, removeJob, typeKey]);

    return running;
}
