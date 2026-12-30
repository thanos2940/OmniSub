import { useState, useEffect, useCallback, useRef } from 'react';
import { api } from '../api';
import { errorText } from './useTranslate';
import { useDialogs } from '../context/DialogContext';
import { useJobStore } from '../context/JobContext';

const SILENT_COALESCE_MS = 500;

const isCanceledError = (err, signal) =>
    Boolean(signal?.aborted || err?.code === 'ERR_CANCELED' || err?.name === 'CanceledError' || err?.name === 'AbortError');

const jobBelongsToProject = (job, projectName) =>
    !!projectName && (job.project_name === projectName || job.metadata?.projectId === projectName);

const buildLightweightUniverse = (projData) => {
    if (!projData) return null;
    const isUni = Boolean(projData.is_universe || projData.type === 'parent');
    const uniName = 'universe' in projData
        ? (projData.universe || null)
        : (isUni ? (projData.name || null) : (projData.parent_project || null));
    return {
        name: projData.name,
        universe: uniName,
        is_universe: isUni,
        universe_show_name: 'universe_show_name' in projData ? (projData.universe_show_name || null) : uniName,
        parent: projData.parent_project || null,
    };
};

const EMPTY_ETAGS = () => ({ project: null, tokenSummary: null, episodes: null, universe: null });
const getHeaderEtag = (res) => res?.headers?.etag ?? res?.headers?.ETag ?? null;

export const useProjectDetail = ({ projectName, addJob, activeJobs, toast }) => {
    const { confirm } = useDialogs();
    const jobStore = useJobStore();
    const [project, setProject] = useState(null);
    const [episodes, setEpisodes] = useState([]);
    const [subprojects, setSubprojects] = useState([]);
    // The universe this page is about (services/universe.py overview): its shows, terms worth sharing, conflicts.
    const [universe, setUniverse] = useState(null);
    const [tokenSummary, setTokenSummary] = useState(null);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState(null);
    const isMounted = useRef(true);
    const completedJobsRef = useRef(new Set());
    const loadGenRef = useRef(0);
    const abortControllerRef = useRef(null);
    const inFlightRef = useRef(null);
    const lastSilentCompletedRef = useRef(0);
    const etagsRef = useRef(EMPTY_ETAGS());
    const projectTypeRef = useRef(null);
    const isUniverseRef = useRef(false);
    const aiActionInFlightRef = useRef({});
    const isBatchExtractingRef = useRef(false);
    const isBatchDownloadingRef = useRef(false);
    const isBatchExportingRef = useRef(false);
    const isBatchDeletingRef = useRef(false);

    useEffect(() => {
        isMounted.current = true;
        return () => {
            isMounted.current = false;
        };
    }, []);

    const loadData = useCallback(async (silent = false) => {
        if (!projectName) return;
        if (silent) {
            if (inFlightRef.current) {
                return inFlightRef.current.promise;
            }
            if (lastSilentCompletedRef.current > 0 && Date.now() - lastSilentCompletedRef.current < SILENT_COALESCE_MS) {
                return;
            }
        } else {
            abortControllerRef.current?.abort();
            abortControllerRef.current = null;
            etagsRef.current = EMPTY_ETAGS();
        }

        const controller = typeof AbortController === 'function' ? new AbortController() : null;
        abortControllerRef.current = controller;
        const signal = controller?.signal;
        const gen = ++loadGenRef.current;

        if (!silent) {
            setLoading(true);
        }
        setError(null);

        const entry = { gen, promise: null };
        inFlightRef.current = entry;

        const projEtag = silent ? etagsRef.current.project : null;
        const tokenEtag = silent ? etagsRef.current.tokenSummary : null;
        const epEtag = silent ? etagsRef.current.episodes : null;

        const run = (async () => {
            try {
                const [projRes, tokenRes, epRes] = await Promise.all([
                    api.getProject(projectName, signal, projEtag),
                    api.getProjectTokenSummary(projectName, signal, tokenEtag).catch((err) => {
                        if (isCanceledError(err, signal)) throw err;
                        return { data: null };
                    }),
                    api.getEpisodes(projectName, signal, epEtag).catch((err) => {
                        if (isCanceledError(err, signal)) throw err;
                        return { data: [] };
                    }),
                ]);

                if (!isMounted.current || signal?.aborted || gen !== loadGenRef.current) return;

                const projUnchanged = projRes?.status === 304;
                if (projUnchanged) {
                    const nextProjEtag = getHeaderEtag(projRes);
                    if (nextProjEtag) etagsRef.current.project = nextProjEtag;
                } else {
                    const projData = projRes.data;
                    etagsRef.current.project = getHeaderEtag(projRes);
                    projectTypeRef.current = projData?.type ?? null;
                    isUniverseRef.current = Boolean(projData?.is_universe || projData?.type === 'parent');
                }

                const isUni = isUniverseRef.current;
                let uniRes = null;

                if (isUni) {
                    const uniEtag = silent ? etagsRef.current.universe : null;
                    uniRes = await api.getUniverse(projectName, signal, uniEtag).catch((err) => {
                        if (isCanceledError(err, signal)) throw err;
                        return { data: null };
                    });
                    if (!isMounted.current || signal?.aborted || gen !== loadGenRef.current) return;
                } else {
                    etagsRef.current.universe = null;
                }

                if (!projUnchanged) {
                    setProject(projRes.data);
                }

                if (tokenRes?.status === 304) {
                    const nextTokenEtag = getHeaderEtag(tokenRes);
                    if (nextTokenEtag) etagsRef.current.tokenSummary = nextTokenEtag;
                } else {
                    etagsRef.current.tokenSummary = getHeaderEtag(tokenRes);
                    setTokenSummary(tokenRes.data);
                }

                if (isUni) {
                    if (uniRes?.status === 304) {
                        const nextUniEtag = getHeaderEtag(uniRes);
                        if (nextUniEtag) etagsRef.current.universe = nextUniEtag;
                    } else {
                        etagsRef.current.universe = getHeaderEtag(uniRes);
                        if (uniRes?.data) {
                            setUniverse(uniRes.data);
                            setSubprojects(uniRes.data.is_universe ? (uniRes.data.members || []) : []);
                        } else if (!projUnchanged) {
                            const fallbackUni = buildLightweightUniverse(projRes.data);
                            setUniverse(fallbackUni);
                            setSubprojects(fallbackUni?.is_universe ? (fallbackUni.members || []) : []);
                        }
                    }
                } else if (!projUnchanged) {
                    const lightUni = buildLightweightUniverse(projRes.data);
                    setUniverse(lightUni);
                    setSubprojects([]);
                }

                if (epRes?.status === 304) {
                    const nextEpEtag = getHeaderEtag(epRes);
                    if (nextEpEtag) etagsRef.current.episodes = nextEpEtag;
                } else {
                    etagsRef.current.episodes = getHeaderEtag(epRes);
                    if (projectTypeRef.current !== 'parent') setEpisodes(epRes.data || []);
                }

                if (silent) {
                    lastSilentCompletedRef.current = Date.now();
                }
            } catch (err) {
                if (isCanceledError(err, signal) || gen !== loadGenRef.current) return;
                console.error("Failed to load project data", err);
                if (isMounted.current) {
                    setError("Failed to load project. It might not exist.");
                }
            } finally {
                if (inFlightRef.current === entry) {
                    inFlightRef.current = null;
                }
                if (abortControllerRef.current === controller) {
                    abortControllerRef.current = null;
                }
                if (isMounted.current && !silent && gen === loadGenRef.current) {
                    setLoading(false);
                }
            }
        })();

        entry.promise = run;
        return run;
    }, [projectName]);

    useEffect(() => {
        lastSilentCompletedRef.current = 0;
        etagsRef.current = EMPTY_ETAGS();
        projectTypeRef.current = null;
        isUniverseRef.current = false;
        loadData(false);
        return () => {
            loadGenRef.current += 1;
            abortControllerRef.current?.abort();
            abortControllerRef.current = null;
            inFlightRef.current = null;
        };
    }, [loadData]);

    // Auto-reload project data when relevant background jobs complete (silent reload to prevent flicker)
    const checkCompletedJobs = useCallback((jobsMap) => {
        if (!jobsMap) return;
        let shouldReload = false;
        Object.values(jobsMap).forEach(job => {
            if (!job || !job.id) return;
            if (job.status === 'completed' && !completedJobsRef.current.has(job.id)) {
                completedJobsRef.current.add(job.id);
                // Only a job of THIS project (JobContext sets project_name and metadata.projectId); the
                // job type alone matched every project's jobs, and a substring match on the id or the
                // description matched "Show" inside "Show 2".
                if (jobBelongsToProject(job, projectName)) {
                    shouldReload = true;
                }
            }
        });
        if (shouldReload) {
            loadData(true);
        }
    }, [projectName, loadData]);

    useEffect(() => {
        if (activeJobs !== undefined) {
            checkCompletedJobs(activeJobs);
        }
    }, [activeJobs, checkCompletedJobs]);

    useEffect(() => {
        if (activeJobs !== undefined || !jobStore) return undefined;
        const check = () => checkCompletedJobs(jobStore.getSnapshot()?.activeJobs);
        check();
        return jobStore.subscribe(check);
    }, [activeJobs, jobStore, checkCompletedJobs]);



    // Returns true when saved, so the settings dialog closes only then.
    const handleSaveSettings = useCallback(async (newSettings, newParentProject) => {
        try {
            const payload = { settings: newSettings };
            if (newParentProject !== undefined) {
                payload.parent_project = newParentProject;
            }
            await api.updateProject(projectName, payload);
            if (toast?.success) toast.success("Project settings saved!");
            loadData();
            return true;
        } catch (e) {
            console.error("Failed to save project settings", e);
            if (toast?.error) toast.error("Failed to save project settings.");
            return false;
        }
    }, [projectName, loadData, toast]);

    const handleUpload = useCallback(async (e) => {
        const files = Array.from(e.target.files || []);
        if (files.length === 0) return;

        let successCount = 0;
        for (const file of files) {
            const epName = file.name.replace(/\.[^/.]+$/, '');
            try {
                await api.uploadEpisode(projectName, epName, file);
                successCount++;
            } catch (err) {
                console.error(`Failed to upload ${file.name}`, err);
                if (toast?.error) toast.error(`Failed to upload ${file.name}`);
            }
        }

        if (successCount > 0) {
            if (toast?.success) toast.success(`Uploaded ${successCount} episode file(s).`);
            loadData();
        }
        e.target.value = null;
    }, [projectName, loadData, toast]);

    const handleDeleteEpisode = useCallback(async (epName, deleteDiskFile) => {
        let shouldDeleteDisk;
        if (typeof deleteDiskFile === 'boolean') {
            shouldDeleteDisk = deleteDiskFile;
        } else {
            const answer = await confirm({
                title: `Delete the translation of ${epName}?`,
                message: 'The translated lines are removed from Omnisub. The English source stays.',
                confirmLabel: 'Delete translation', danger: true,
                checkbox: { label: 'Also delete the subtitle file Omnisub wrote next to the video', defaultChecked: false },
            });
            if (!answer.confirmed) return;
            shouldDeleteDisk = answer.checked;
        }
        try {
            await api.deleteEpisode(projectName, epName, shouldDeleteDisk);
            if (toast?.success) toast.success(`Deleted the translation of "${epName}".`);
            loadData();
        } catch (err) {
            console.error("Failed to delete episode", err);
            if (toast?.error) toast.error(errorText(err, "Could not delete the translation."));
        }
    }, [projectName, loadData, toast, confirm]);

    const handleBatchDownload = useCallback(async (selectedList = null) => {
        if (isBatchDownloadingRef.current) {
            if (toast?.warning) toast.warning("Subtitle ZIP export is already in preparation.");
            return;
        }
        isBatchDownloadingRef.current = true;

        try {
            if (toast?.info) toast.info("Preparing subtitle ZIP export...");
            await api.batchDownload(projectName, selectedList);
            if (toast?.success) toast.success("Download started!");
        } catch (e) {
            console.error("Batch download failed", e);
            if (toast?.error) toast.error("Failed to download subtitles.");
        } finally {
            isBatchDownloadingRef.current = false;
        }
    }, [projectName, toast]);

    const handleBatchExportToPath = useCallback(async (selectedList = null) => {
        if (isBatchExportingRef.current) {
            if (toast?.warning) toast.warning("Disk export is already running.");
            return;
        }
        isBatchExportingRef.current = true;

        try {
            const res = await api.batchExportToPath(projectName, selectedList);
            const exported = res.data?.exported?.length || 0;
            const failed = res.data?.failed || [];
            if (exported && toast?.success) toast.success(`Wrote ${exported} subtitle file${exported === 1 ? '' : 's'} next to the videos.`);
            if (failed.length && toast?.error) {
                const first = failed.slice(0, 2).map(f => `${f.name}: ${f.reason}`).join(' · ');
                toast.error(`${failed.length} not written — ${first}${failed.length > 2 ? ' …' : ''}`);
            }
        } catch (e) {
            console.error("Batch export to path failed", e);
            if (toast?.error) toast.error("Failed to export subtitles to disk.");
        } finally {
            isBatchExportingRef.current = false;
        }
    }, [projectName, toast]);

    // `prefer`: 'ass' | 'srt' (null: the project's choice); `translateAfter`: queue each extracted episode.
    const handleBatchExtractEmbedded = useCallback(async (episodeNames = null, force = false, { prefer = null, translateAfter = false } = {}) => {
        if (isBatchExtractingRef.current) {
            if (toast?.warning) toast.warning("Batch subtitle extraction is already in progress.");
            return null;
        }
        isBatchExtractingRef.current = true;

        try {
            const res = await api.batchExtractEmbedded(projectName, {
                episode_names: episodeNames || undefined,
                force: force,
                migrate_srt: true,
                prefer: prefer || undefined,
                translate_after: translateAfter,
            });
            const jid = res.data?.job_id;
            if (jid && addJob) {
                addJob(jid, 'batch_extract_embedded', `Extracting subtitles: ${projectName}`, {
                    projectId: projectName,
                    link: `/project/${encodeURIComponent(projectName)}`
                });
            }
            const what = episodeNames?.length === 1 ? `Extracting the subtitle of ${episodeNames[0]}` : 'Extraction started';
            if (toast?.success) toast.success(translateAfter ? `${what}; each episode is translated once its subtitle is in.` : `${what}.`);
            return res.data;
        } catch (err) {
            console.error("Failed to start batch extraction", err);
            if (toast?.error) toast.error(errorText(err, "Could not start the extraction."));
            return null;
        } finally {
            isBatchExtractingRef.current = false;
        }
    }, [projectName, addJob, toast]);

    const handleBatchDelete = useCallback(async (selectedList, deleteDiskFile) => {
        if (!selectedList || (Array.isArray(selectedList) && selectedList.length === 0) || (selectedList.size !== undefined && selectedList.size === 0)) return false;
        if (isBatchDeletingRef.current) {
            if (toast?.warning) toast.warning("Batch deletion is already in progress.");
            return false;
        }

        const epList = Array.isArray(selectedList) ? selectedList : Array.from(selectedList);

        let shouldDeleteDisk = deleteDiskFile;
        if (typeof deleteDiskFile !== 'boolean') {
            const answer = await confirm({
                title: `Delete the translations of ${epList.length} episode${epList.length === 1 ? '' : 's'}?`,
                message: 'The translated lines are removed from Omnisub. The English sources stay. This cannot be undone.',
                confirmLabel: 'Delete translations', danger: true,
                checkbox: { label: 'Also delete the subtitle files Omnisub wrote next to the videos', defaultChecked: false },
            });
            if (!answer.confirmed) return false;
            shouldDeleteDisk = answer.checked;
        }

        isBatchDeletingRef.current = true;

        try {
            let successCount = 0;
            let failCount = 0;

            await Promise.all(
                epList.map(async (epName) => {
                    try {
                        await api.deleteEpisode(projectName, epName, shouldDeleteDisk);
                        successCount++;
                    } catch (err) {
                        console.error(`Failed to delete episode "${epName}"`, err);
                        failCount++;
                    }
                })
            );

            if (successCount > 0) {
                if (toast?.success) toast.success(`Deleted the translation of ${successCount} episode(s).`);
            }
            if (failCount > 0) {
                if (toast?.error) toast.error(`Failed to delete ${failCount} episode(s).`);
            }

            await loadData(true);
            return true;
        } catch (err) {
            console.error("Batch delete error", err);
            if (toast?.error) toast.error("Failed to complete batch delete.");
            return false;
        } finally {
            isBatchDeletingRef.current = false;
        }
    }, [projectName, loadData, toast, confirm]);

    const handleAiAction = useCallback(async (actionType, model = null, extraParams = {}) => {
        if (aiActionInFlightRef.current[actionType]) {
            if (toast?.warning) toast.warning('That is already running.');
            return null;
        }
        aiActionInFlightRef.current[actionType] = true;

        const projectLink = `/project/${encodeURIComponent(projectName)}`;
        try {
            let res;
            if (actionType === 'enhance_context') {
                res = await api.enhanceContext(projectName, model);
                if (res.data?.job_id && addJob) {
                    addJob(res.data.job_id, 'enhance_context', `Enhancing Context Guide for ${projectName}`, {
                        projectId: projectName,
                        link: projectLink
                    });
                }
            } else if (actionType === 'create_context') {
                res = await api.createContext(projectName, model);
                if (res.data?.job_id && addJob) {
                    addJob(res.data.job_id, 'create_context', `Generating Context Guide for ${projectName}`, {
                        projectId: projectName,
                        link: projectLink
                    });
                }
            } else if (actionType === 'enhance_glossary') {
                res = await api.enhanceGlossary(projectName, extraParams.data || {}, model, extraParams.enableResearch || false);
                if (res.data?.job_id && addJob) {
                    addJob(res.data.job_id, 'enhance_glossary', `Enhancing Glossary for ${projectName}`, {
                        projectId: projectName,
                        link: projectLink
                    });
                }
            } else if (actionType === 'create_glossary') {
                res = await api.createGlossary(projectName, model);
                if (res.data?.job_id && addJob) {
                    addJob(res.data.job_id, 'create_glossary', `Generating Glossary for ${projectName}`, {
                        projectId: projectName,
                        link: projectLink
                    });
                }
            }
            if (toast?.success) toast.success("Started. It runs in the background.");
            return res?.data;
        } catch (e) {
            console.error(`AI Action ${actionType} failed`, e);
            if (toast?.error) toast.error(errorText(e, 'Could not start this.'));
            return null;
        } finally {
            aiActionInFlightRef.current[actionType] = false;
        }
    }, [projectName, addJob, toast]);

    return {
        project,
        setProject,
        episodes,
        setEpisodes,
        subprojects,
        universe,
        tokenSummary,
        loading,
        error,
        loadData,
        handleSaveSettings,
        handleUpload,
        handleDeleteEpisode,
        handleBatchDownload,
        handleBatchExportToPath,
        handleBatchExtractEmbedded,
        handleBatchDelete,
        handleAiAction,
    };
};
