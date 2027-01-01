import axios from 'axios';

// Resolve the API base at runtime:
//  1. VITE_API_URL build-time override, else
//  2. in production the path the backend says it is served under (window.__OMNISUB_BASE__, set from the
//     url_base setting; '' at the root), so the app talks to its own origin (reverse proxy), else
//  3. localhost:2945 in dev.
const API_URL =
    import.meta.env.VITE_API_URL ??
    (import.meta.env.DEV ? 'http://localhost:2945' : (window.__OMNISUB_BASE__ || ''));

// Auth (docs/PLAN_auth_security.md): every call in this file goes through the
// single global `axios` instance (verified — no other file imports axios
// directly), so registering interceptors here once covers the whole app.
// There's no dedicated `client` instance on purpose: the existing ~90 call
// sites below stay untouched.
export const AUTH_STORAGE_KEY = 'omnisub_api_key';

// Hand a file to the browser's downloads. The object URL is released a minute later: releasing it at once can
// cancel the download in some browsers.
export function saveBlob(data, filename) {
    const url = window.URL.createObjectURL(data instanceof Blob ? data : new Blob([data]));
    const link = document.createElement('a');
    link.href = url;
    link.setAttribute('download', filename);
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => window.URL.revokeObjectURL(url), 60000);
}

// Every request is bounded (docs/REVIEW_activity_runner_polling_2026-10-26.md, Step 3): a slow server
// fails a poll instead of parking it on one of the browser's six connections. Calls that start a job or
// do real work inside the request override the default below.
axios.defaults.timeout = 15000;
const JOB_START = { timeout: 60000 };       // a POST that creates a background job and returns its id
const LONG_CALL = { timeout: 300000 };      // work done inside the request (sync, fixes, harvest)
const VERY_LONG_CALL = { timeout: 600000 }; // uploads, bundle import/inspect, update apply

axios.interceptors.request.use((config) => {
    const key = localStorage.getItem(AUTH_STORAGE_KEY);
    if (key) {
        config.headers = config.headers || {};
        config.headers['X-Api-Key'] = key;
    }
    return config;
});

axios.interceptors.response.use(
    (response) => response,
    (error) => {
        if (error?.response?.status === 401) {
            window.dispatchEvent(new CustomEvent('omnisub:unauthorized'));
        }
        return Promise.reject(error);
    }
);

export const conditionalGet = (url, { etag = null, headers, ...config } = {}) => {
    const mergedHeaders = etag ? { ...headers, 'If-None-Match': etag } : (headers ? { ...headers } : {});
    return axios.get(url, {
        ...config,
        headers: mergedHeaders,
        validateStatus: (status) => (status >= 200 && status < 300) || status === 304,
    });
};

export const apiClient = {
    get: (url, config) => axios.get(url.startsWith('http') ? url : `${API_URL}${url.startsWith('/') ? url : '/' + url}`, config),
    post: (url, data, config) => axios.post(url.startsWith('http') ? url : `${API_URL}${url.startsWith('/') ? url : '/' + url}`, data, config),
    put: (url, data, config) => axios.put(url.startsWith('http') ? url : `${API_URL}${url.startsWith('/') ? url : '/' + url}`, data, config),
    delete: (url, config) => axios.delete(url.startsWith('http') ? url : `${API_URL}${url.startsWith('/') ? url : '/' + url}`, config),
    postponeQueueItem: (itemId) => apiClient.post(`/queue/${encodeURIComponent(itemId)}/postpone`),
    continueQueueItem: (itemId, boostPriority = true) => apiClient.post(`/queue/${encodeURIComponent(itemId)}/continue`, null, { params: { boost_priority: boostPriority } }),
    stopQueueItem: (itemId) => apiClient.post(`/queue/${encodeURIComponent(itemId)}/stop`),
    releaseQueueItem: (itemId) => apiClient.post(`/api/queue/${encodeURIComponent(itemId)}/release`),
};

export const api = {
    // Auth
    getAuthStatus: () => axios.get(`${API_URL}/api/auth/status`),
    login: (username, password) => axios.post(`${API_URL}/api/auth/login`, { username, password }),
    setCredentials: (username, password, regenerateApiKey = false, currentPassword = null) =>
        axios.post(`${API_URL}/api/auth/credentials`, {
            username,
            password,
            regenerate_api_key: regenerateApiKey,
            ...(currentPassword ? { current_password: currentPassword } : {}),
        }),
    setLocalBypass: (enabled) => axios.post(`${API_URL}/api/auth/local-bypass`, { enabled }),

    // Setup wizard (docs/PLAN_onboarding_wizard.md)
    getSetupStatus: () => axios.get(`${API_URL}/api/setup/status`),

    // Projects
    getProjects: () => axios.get(`${API_URL}/projects`),
    createProject: (name, targetLanguage, parentProject = null, type = 'show', isAnime = null) => axios.post(`${API_URL}/projects`, { name, target_language: targetLanguage, parent_project: parentProject, type, is_anime: isAnime }),
    getProject: (name, signal = undefined, etag = null) => conditionalGet(`${API_URL}/projects/${encodeURIComponent(name)}`, { etag, signal }),
    getProjectTokenSummary: (name, signal = undefined, etag = null) => conditionalGet(`${API_URL}/projects/${encodeURIComponent(name)}/token-summary`, { etag, signal }),
    testTranslation: (name, data) => axios.post(`${API_URL}/projects/${encodeURIComponent(name)}/test-translation`, data),
    updateProject: (name, data, globalSave = false) => axios.put(`${API_URL}/projects/${encodeURIComponent(name)}`, data, { params: { global_save: globalSave } }),
    updateProjectPriority: (name, priority) => axios.put(`${API_URL}/projects/${encodeURIComponent(name)}/priority`, { priority }),
    bulkUpdateProjectPriority: (projects, priority) => axios.post(`${API_URL}/projects/bulk-priority`, { projects, priority }),
    updateGlossary: (projectName, glossary, globalSave = false, suppressedTerms = null) => {
        const payload = { glossary };
        if (suppressedTerms !== null) {
            // The project metadata key the backend reads (project_store, suppress-terms-batch).
            payload.suppressed_terms = suppressedTerms;
        }
        return axios.put(`${API_URL}/projects/${encodeURIComponent(projectName)}`, payload, { params: { global_save: globalSave } });
    },
    syncProject: (projectName, options = {}) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/sync`, options, JOB_START),
    syncProjectDisk: (projectName, options = {}) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/sync-disk`, options, LONG_CALL),
    renameProjectSubtitles: (projectName, apply = true) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/rename-subtitles`, null, { params: { apply } }),
    // Universes: shows of one franchise sharing a glossary, a context guide and characters (services/universe.py).
    getUniverses: () => axios.get(`${API_URL}/api/universes`),
    createUniverse: (name, members = [], targetLanguage = null) => axios.post(`${API_URL}/api/universes`, { name, members, target_language: targetLanguage }),
    getUniverse: (projectName, signal = undefined, etagOrOptions = null) => {
        const isOpts = etagOrOptions !== null && typeof etagOrOptions === 'object';
        const etag = isOpts ? (etagOrOptions.etag ?? null) : etagOrOptions;
        const lightweight = isOpts ? Boolean(etagOrOptions.lightweight) : false;
        return conditionalGet(
            `${API_URL}/api/projects/${encodeURIComponent(projectName)}/universe`,
            { etag, signal, ...(lightweight ? { params: { lightweight: true } } : {}) },
        );
    },
    changeUniverseMembers: (universe, { add = [], remove = [] }) => axios.post(`${API_URL}/api/projects/${encodeURIComponent(universe)}/universe/members`, { add, remove }),
    shareUniverseTerms: (universe, terms) => axios.post(`${API_URL}/api/projects/${encodeURIComponent(universe)}/universe/share-terms`, { terms }),
    promoteTerm: (projectName, termData) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/promote-term`, termData),
    promoteTermsBatch: (projectName, terms) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/promote-terms-batch`, { terms }),
    suppressTermsBatch: (projectName, terms) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/suppress-terms-batch`, { terms }),
    revertTermsBatch: (projectName, terms) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/revert-terms-batch`, { terms }),
    harvestEpisodeTerms: (projectName, episodeName, model = null) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/harvest-terms`, { model }, LONG_CALL),
    // Terms a person picked (e.g. found in chosen episodes) join the glossary with judgment: existing renderings stay.
    mergeGlossaryTerms: (projectName, terms) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/glossary/merge-terms`, { terms }, LONG_CALL),
    harvestProjectTerms: (projectName, episodeNames = null, model = null) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/harvest-terms`, { episode_names: episodeNames, model }, LONG_CALL),
    checkProjectMissing: (name) => axios.get(`${API_URL}/projects/${encodeURIComponent(name)}/check-missing`),
    translateProjectMissing: (name) => axios.post(`${API_URL}/projects/${encodeURIComponent(name)}/translate-missing`, null, JOB_START),
    // One episode: its untranslated lines and how many lines it has (`total_lines`).
    checkMissingLines: async (projectName, episodeName = null) => {
        const res = await axios.get(`${API_URL}/projects/${encodeURIComponent(projectName)}/check-missing`,
            episodeName ? { params: { episode: episodeName } } : undefined);
        if (episodeName && res.data?.results) {
            const epMatch = res.data.results.find(r => r.episode_name === episodeName);
            return {
                data: {
                    missing_count: 0, total_lines: 0, ...(epMatch || {}),
                    missing_indices: [...new Set((epMatch?.lines || []).map(l => l.line_index))],
                },
            };
        }
        return res;
    },
    translateMissingLines: (projectName) =>
        axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/translate-missing`, null, JOB_START),

    // AI Enhancement
    enhanceContext: (name, model) => axios.post(`${API_URL}/projects/${encodeURIComponent(name)}/context/enhance`, null, { params: { model }, ...JOB_START }),
    createContext: (name, model) => axios.post(`${API_URL}/projects/${encodeURIComponent(name)}/context/create`, null, { params: { model }, ...JOB_START }),
    deleteContext: (name) => axios.delete(`${API_URL}/projects/${encodeURIComponent(name)}/context`),
    enhanceGlossary: (name, data, model, enableResearch = false) => axios.post(`${API_URL}/projects/${encodeURIComponent(name)}/glossary/enhance`, data, { params: { model, enable_research: enableResearch }, ...JOB_START }),
    createGlossary: (name, model) => axios.post(`${API_URL}/projects/${encodeURIComponent(name)}/glossary/create`, null, { params: { model }, ...JOB_START }),
    deleteGlossary: (name) => axios.delete(`${API_URL}/projects/${encodeURIComponent(name)}/glossary`),

    // Episodes
    getEpisodes: (projectName, signal = undefined, etag = null) => conditionalGet(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes`, { etag, signal }),
    // `etag` is optional — pass the value of a previous response's ETag header
    // to let an unchanged episode short-circuit to a 304 (EpisodeView.jsx's
    // live-view poll does this; see docs/PLAN_structural_polish.md Part A).
    getEpisode: (projectName, episodeName, etag = null, signal = undefined) => conditionalGet(
        `${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}`,
        { etag, signal }
    ),
    // `lang`: the target language the edits are in (null = the primary one). `etag`: the ETag of the copy
    // being edited, sent as If-Match so the server answers 409 when the episode changed meanwhile
    // ('*' overwrites regardless). The response carries the new ETag (header and body).
    saveEpisode: (projectName, episodeName, data, { lang = null, etag = null } = {}) => axios.post(
        `${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/save`,
        { data, lang },
        etag ? { headers: { 'If-Match': etag } } : undefined
    ),
    updateEpisodeMetadata: (projectName, episodeName, metadata) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/metadata`, { metadata }),
    deleteEpisode: (projectName, episodeName, deleteDiskFile = false) => apiClient.delete(`/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/translation`, { params: { delete_disk_file: deleteDiskFile } }),
    deleteEpisodeTranslation: (projectName, episodeName, deleteDiskFile = false) => apiClient.delete(`/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/translation`, { params: { delete_disk_file: deleteDiskFile } }),
    deleteLines: (projectName, episodeName, indexes) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/delete-lines`, { indexes }),
    applyCommonFixes: (projectName, episodeName, track = 'source', lang = null) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/apply-fixes`, { track, lang }, LONG_CALL),
    applyEpisodeFixes: (projectName, episodeName, options = {}) => {
        const track = (typeof options === 'string' ? options : (options.target_track || options.track)) || 'source';
        const lang = (typeof options === 'object' ? options.lang : null) || null;
        return axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/apply-fixes`, { track, lang }, LONG_CALL);
    },
    batchApplyCommonFixes: (projectName, episodeNames, track = 'source', lang = null) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/batch-apply-fixes`, { episode_names: episodeNames, track, lang }, LONG_CALL),
    browseExecutable: () => axios.post(`${API_URL}/settings/browse-executable`),

    // Actions
    uploadEpisode: (projectName, episodeName, file) => {
        const formData = new FormData();
        formData.append('file', file);
        return axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/upload`, formData, {
            headers: { 'Content-Type': 'multipart/form-data' },
            ...VERY_LONG_CALL,
        });
    },
    scanEpisode: (projectName, episodeName, model) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/scan`, { model }, JOB_START),
    translateEpisode: (projectName, episodeName, modelOrOptions, enhanceGlossary = false, force = false, translationType = 'saved') => {
        let payload;
        if (modelOrOptions && typeof modelOrOptions === 'object') {
            payload = {
                model: modelOrOptions.model || modelOrOptions.model_name,
                enhance_glossary: modelOrOptions.enhance_glossary ?? modelOrOptions.enhanceGlossary ?? false,
                force: modelOrOptions.force ?? false,
                translation_type: modelOrOptions.translation_type ?? modelOrOptions.translationType ?? 'saved',
                target_language_name: modelOrOptions.target_language_name,
                lang: modelOrOptions.lang,
                overwrite: !!modelOrOptions.overwrite,
            };
        } else {
            payload = {
                model: modelOrOptions,
                enhance_glossary: enhanceGlossary,
                force,
                translation_type: translationType,
            };
        }
        return axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/translate`, payload, JOB_START);
    },
    clearTranslation: (projectName, episodeName, deleteDiskFile = false) => apiClient.delete(`/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/translation`, { params: { delete_disk_file: deleteDiskFile } }),
    retranslateEpisode: (projectName, episodeName, model) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/retranslate`, { model }, JOB_START),
    mergeTranslation: (projectName, episodeName, selectedLines) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/merge`, { selected_lines: selectedLines }, JOB_START),

    // Batch Operations
    batchTranslate: (projectName, episodeNamesOrOptions, model, enhanceGlossary = false, force = false, translationType = 'saved') => {
        let payload;
        if (episodeNamesOrOptions && typeof episodeNamesOrOptions === 'object' && !Array.isArray(episodeNamesOrOptions)) {
            payload = {
                episode_names: episodeNamesOrOptions.episode_names || episodeNamesOrOptions.episodes || [],
                model: episodeNamesOrOptions.model || episodeNamesOrOptions.model_name || model,
                enhance_glossary: episodeNamesOrOptions.enhance_glossary ?? episodeNamesOrOptions.enhanceGlossary ?? enhanceGlossary,
                force: episodeNamesOrOptions.force ?? force,
                translation_type: episodeNamesOrOptions.translation_type ?? episodeNamesOrOptions.translationType ?? translationType,
                overwrite: !!episodeNamesOrOptions.overwrite,
            };
        } else {
            payload = {
                episode_names: episodeNamesOrOptions,
                model,
                enhance_glossary: enhanceGlossary,
                force,
                translation_type: translationType,
            };
        }
        return axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/batch-translate`, payload, JOB_START);
    },
    batchDownload: async (projectName, episodeNames = null) => {
        const response = await axios.post(
            `${API_URL}/projects/${encodeURIComponent(projectName)}/batch-download`,
            { episodes: episodeNames },
            { responseType: 'blob', ...VERY_LONG_CALL }
        );
        saveBlob(response.data, `${projectName}_export.zip`);
    },

    exportToPath: (projectName, episodeName) =>
        axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/export-to-path`, null, JOB_START),

    batchExportToPath: (projectName, episodeNames = null) =>
        axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/batch-export-to-path`, { episodes: episodeNames }, LONG_CALL),

    // Jobs
    getJob: (jobId, signal = undefined, etag = null) => conditionalGet(`${API_URL}/jobs/${jobId}`, { signal, etag }),
    cancelJob: (jobId) => axios.post(`${API_URL}/jobs/${jobId}/cancel`),
    // One snapshot of everything live on the server (jobs, running queue rows, runner, worker, summary).
    // JobContext polls this; nothing else polls jobs.
    getActivity: (signal = undefined, etag = null) => conditionalGet(`${API_URL}/api/activity`, { signal, etag }),

    // Simplified Pipeline
    startSimplePipeline: (name, model) => axios.post(`${API_URL}/projects/${encodeURIComponent(name)}/simple-pipeline/start`, { model }, JOB_START),
    confirmPipelineContext: (name, jobId, contextGuide) => axios.post(`${API_URL}/projects/${encodeURIComponent(name)}/simple-pipeline/${jobId}/confirm-context`, { context_guide: contextGuide }),
    confirmPipelineGlossary: (name, jobId, glossary) => axios.post(`${API_URL}/projects/${encodeURIComponent(name)}/simple-pipeline/${jobId}/confirm-glossary`, { glossary }),
    
    // Pipeline
    startPipeline: (projectName, options = {}) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/pipeline/start`, options, JOB_START),
    startFullIngestPipeline: (projectName) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/pipeline/full-ingest`, null, JOB_START),
    continuePipeline: (projectName, jobId) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/pipeline/${jobId}/continue`),

    // Downloads
    // `lang`: one of the project's other target languages (default: the primary one).
    downloadEpisode: async (projectName, episodeName, lang = null) => {
        const response = await axios.get(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/download`, { responseType: 'blob', params: lang ? { lang } : undefined, ...LONG_CALL });
        // Prefer the server-provided filename (correct language tag AND extension, e.g.
        // .el.ass for ASS sources); a blob URL drops Content-Disposition so we parse it.
        let filename = `${episodeName}.srt`;
        const cd = response.headers['content-disposition'] || response.headers['Content-Disposition'];
        if (cd) {
            const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
            if (m && m[1]) {
                try { filename = decodeURIComponent(m[1]); } catch { filename = m[1]; }
            }
        }
        saveBlob(response.data, filename);
    },

    // Global Settings
    getSettings: () => axios.get(`${API_URL}/api/settings`),
    updateSettings: (settings) => axios.post(`${API_URL}/api/settings`, settings),

    // API Key Management
    getApiKeyStatus: () => axios.get(`${API_URL}/api/config/api-key`),
    setApiKey: (apiKey) => axios.post(`${API_URL}/api/config/api-key`, { api_key: apiKey }),
    deleteApiKey: () => axios.delete(`${API_URL}/api/config/api-key`),
    testGeminiKey: (apiKey = null) => axios.post(`${API_URL}/api/config/test-gemini-key`, apiKey ? { api_key: apiKey } : {}, JOB_START),
    // Translates one line with a Gemini model through the real request path (one small request of quota).
    testGeminiModel: (model = null, apiKey = null) => axios.post(`${API_URL}/api/config/test-gemini-model`, { model: model || null, api_key: apiKey || null }, LONG_CALL),

    // Model Registry (Google Gemini)
    fetchAllModels: () => axios.get(`${API_URL}/api/models`),

    // Auto-translate (fire-and-forget, no review gates)
    autoTranslate: (projectName, options = {}) =>
        axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/auto-translate`, options, JOB_START),

    // Rate Limiting
    getRateLimitStats: () => axios.get(`${API_URL}/rate-limit/stats`),
    updateRateLimitConfig: (config) => axios.post(`${API_URL}/rate-limit/configure`, config),
    estimateBatchTranslate: (projectName, episodeNames) => axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/batch-translate/estimate`, { episode_names: episodeNames }),

    // Translation Memory
    getTmStats: (project) => axios.get(`${API_URL}/projects/${encodeURIComponent(project)}/tm/stats`),
    clearTm: (project) => axios.delete(`${API_URL}/projects/${encodeURIComponent(project)}/tm`),
    // /edit-stats returns { total_records, user_edited_records, edit_ratio }
    getEditStats: (project) => axios.get(`${API_URL}/projects/${encodeURIComponent(project)}/edit-stats`),

    // Character Profiles
    getCharacters: (project) => axios.get(`${API_URL}/projects/${encodeURIComponent(project)}/characters`),
    updateCharacter: (project, name, data, globalSave = false) => axios.put(`${API_URL}/projects/${encodeURIComponent(project)}/characters/${encodeURIComponent(name)}`, data, { params: { global_save: globalSave } }),
    deleteCharacter: (project, name) => axios.delete(`${API_URL}/projects/${encodeURIComponent(project)}/characters/${encodeURIComponent(name)}`),
    // Returns { job_id } — use getJob() to poll for completion
    generateCharacters: (project, model) => axios.post(`${API_URL}/projects/${encodeURIComponent(project)}/characters/generate`, null, { params: { model }, ...JOB_START }),

    // Review Queue
    // GET returns { items: [...], count: N } (or { items, count, total, limit, offset, has_more } when paginated)
    getReviewQueue: (project, episode = null, options = {}) => {
        const isOptionsObj = episode !== null && typeof episode === 'object';
        const ep = isOptionsObj ? (episode.episode ?? null) : episode;
        const opts = isOptionsObj ? episode : (options || {});
        const { limit = null, offset = null, etag = null, signal = undefined } = opts;
        const params = {};
        if (ep) params.episode = ep;
        if (limit != null) params.limit = limit;
        if (offset != null) params.offset = offset;
        return conditionalGet(`${API_URL}/projects/${encodeURIComponent(project)}/review-queue`, { params, etag, signal });
    },
    getGlobalReviewQueue: (params = {}, options = {}) => {
        const { etag: paramEtag, signal: paramSignal, ...queryParams } = params || {};
        const etag = options?.etag ?? paramEtag ?? null;
        const signal = options?.signal ?? paramSignal;
        return conditionalGet(`${API_URL}/projects/review-queue`, { params: queryParams, etag, signal });
    },
    // Lightweight badge count — no flagged-line data, just the number.
    getGlobalReviewCount: (signal = undefined, etag = null) => conditionalGet(`${API_URL}/projects/review-queue/count`, { signal, etag }),
    // POST /review-queue/resolve?episode_name=X&line_index=N&translated_text=...
    resolveReviewItem: (project, episode, index, translatedText) => axios.post(`${API_URL}/projects/${encodeURIComponent(project)}/review-queue/resolve`, null, { params: { episode_name: episode, line_index: index, ...(translatedText != null ? { translated_text: translatedText } : {}) } }),
    resolveAllReviewItems: (project, episode = null) => axios.post(
        `${API_URL}/projects/${encodeURIComponent(project)}/review-queue/resolve-all`,
        null,
        episode ? { params: { episode }, ...LONG_CALL } : LONG_CALL,
    ),
    // POST /review-queue/save-line?episode_name=X&line_index=N&translated_text=...
    saveReviewLine: (project, episode, index, translatedText) => axios.post(`${API_URL}/projects/${encodeURIComponent(project)}/review-queue/save-line`, null, { params: { episode_name: episode, line_index: index, translated_text: translatedText } }),
    // Wrong-alphabet contamination. The scan is a read-only preview; the repair runs as
    // a job — free look-alike fixes first, then the rest in batched requests (~60 lines
    // per call across the whole project, not one call per episode).
    scanScriptGuard: (project) => axios.get(`${API_URL}/projects/${encodeURIComponent(project)}/script-guard/scan`),
    scanScript: (project) => axios.get(`${API_URL}/projects/${encodeURIComponent(project)}/script-guard/scan`),
    repairScriptGuard: (project, { model = null, useLlm = true, exportFiles = true } = {}) => axios.post(`${API_URL}/projects/${encodeURIComponent(project)}/script-guard/repair`, { model, use_llm: useLlm, export: exportFiles }, JOB_START),
    fixScript: (projectName, episodes = null, options = {}) => {
        const opts = (!Array.isArray(episodes) && episodes && typeof episodes === 'object') ? episodes : options;
        const payload = {
            ...(typeof opts === 'object' && opts !== null ? opts : {}),
            ...(Array.isArray(episodes) ? { episodes } : (typeof episodes === 'string' && episodes ? { episodes: [episodes] } : {})),
        };
        return axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/script-guard/repair`, payload, JOB_START);
    },

    // Episode Summaries
    // GET /summaries returns { episode_name: summary_text, ... }
    getSummaries: (project) => axios.get(`${API_URL}/projects/${encodeURIComponent(project)}/summaries`),
    // PUT /summaries/{episode} expects { summary: "text" }
    updateSummary: (project, episode, summary) => axios.put(`${API_URL}/projects/${encodeURIComponent(project)}/summaries/${encodeURIComponent(episode)}`, { summary }),
    deleteSummary: (project, episode) => axios.delete(`${API_URL}/projects/${encodeURIComponent(project)}/summaries/${encodeURIComponent(episode)}`),
    // POST /summaries/{episode}/generate?model=X — returns { job_id }
    generateSummary: (project, episode, model) => axios.post(`${API_URL}/projects/${encodeURIComponent(project)}/summaries/${encodeURIComponent(episode)}/generate`, null, { params: { model }, ...JOB_START }),

    // Arr Integration (Sonarr & Radarr)
    getArrStatus: () => axios.get(`${API_URL}/integrations/arr/status`),
    // Webhook paths with the stored token (settings mask it): { configured, sonarr, radarr }.
    getWebhookUrls: () => axios.get(`${API_URL}/integrations/webhooks`),
    testSonarr: (settings) => axios.post(`${API_URL}/integrations/sonarr/test`, settings, JOB_START),
    testRadarr: (settings) => axios.post(`${API_URL}/integrations/radarr/test`, settings, JOB_START),
    testPath: (remotePath, pathMappings) => axios.post(`${API_URL}/integrations/arr/test-path`, { remote_path: remotePath, path_mappings: pathMappings }),
    syncSonarr: (options = {}) => axios.post(`${API_URL}/integrations/sonarr/sync`, options, LONG_CALL),
    syncRadarr: (options = {}) => axios.post(`${API_URL}/integrations/radarr/sync`, options, LONG_CALL),
    syncArrAll: (options = {}) => axios.post(`${API_URL}/integrations/arr/sync`, options, LONG_CALL),
    syncMediaLibrary: (options = {}) => axios.post(`${API_URL}/integrations/arr/sync`, options, LONG_CALL),

    // Arr Library & Sync
    getArrLibrary: () => axios.get(`${API_URL}/integrations/arr/library`, JOB_START),
    // The Library page in one small answer: every project grouped, only what a row shows.
    getLibrary: ({ etag = null, signal = undefined } = {}) => conditionalGet(
        `${API_URL}/api/library`,
        { ...JOB_START, etag, signal },
    ),
    disableLibraryEntry: (project) => axios.post(`${API_URL}/integrations/arr/library/${encodeURIComponent(project)}/disable`),
    enableLibraryEntry: (project) => axios.post(`${API_URL}/integrations/arr/library/${encodeURIComponent(project)}/enable`),
    
    // Background Queue & Sync
    // `project` narrows the list to one project's items, past the 100-row cap of the full list.
    // `etag`: a previous response's ETag (an unchanged queue answers 304). `activeOnly`: only running/queued
    // rows, without the summaries (a project page's live episode states).
    getQueue: (reconcile = false, project = undefined, signal = undefined, etag = null, activeOnly = false) => conditionalGet(
        `${API_URL}/api/queue`,
        { params: activeOnly ? { reconcile, project, active_only: true } : { reconcile, project }, signal, etag },
    ),
    syncDisk: (options = {}) => axios.post(`${API_URL}/api/sync/disk`, null, { params: options, ...LONG_CALL }),
    getEvents: (since = 0, signal = undefined, etag = null) => conditionalGet(
        `${API_URL}/api/events/poll`,
        { params: { since }, signal, etag },
    ),
    retryQueueItem: (itemId) => axios.post(`${API_URL}/api/queue/${itemId}/retry`),
    cancelQueueItem: (itemId) => axios.post(`${API_URL}/api/queue/${itemId}/cancel`),
    postponeQueueItem: (itemId) => apiClient.post(`/queue/${encodeURIComponent(itemId)}/postpone`),
    continueQueueItem: (itemId, boostPriority = true) => apiClient.post(`/queue/${encodeURIComponent(itemId)}/continue`, null, { params: { boost_priority: boostPriority } }),
    stopQueueItem: (itemId) => apiClient.post(`/queue/${encodeURIComponent(itemId)}/stop`),
    // status: 'active' (waiting and running; work in progress stops) or 'pending' (waiting only).
    cancelAllQueueItems: (status = 'active') => axios.post(`${API_URL}/api/queue/cancel-all`, null, { params: { status }, ...JOB_START }),
    // A row marked running that nothing works on (an orphan) goes back to the queue.
    releaseQueueItem: (itemId) => axios.post(`${API_URL}/api/queue/${encodeURIComponent(itemId)}/release`),
    deleteQueueItem: (itemId) => axios.delete(`${API_URL}/api/queue/${itemId}`),
    prioritizeQueueItem: (itemId) => axios.post(`${API_URL}/api/queue/${itemId}/prioritize`),
    getQueueItemLogs: (itemId, signal = undefined, etag = null) => conditionalGet(`${API_URL}/api/queue/${itemId}/logs`, { signal, etag }),
    enqueueMissing: (project) => axios.post(`${API_URL}/integrations/arr/library/${encodeURIComponent(project)}/enqueue-missing`, null, LONG_CALL),
    enqueueAllMissing: () => axios.post(`${API_URL}/api/queue/enqueue-missing`, null, JOB_START),
    pauseQueue: () => axios.post(`${API_URL}/api/queue/pause`),
    resumeQueue: () => axios.post(`${API_URL}/api/queue/resume`),
    checkDailyLimit: () => axios.post(`${API_URL}/api/queue/check-daily-limit`, null, JOB_START),
    enqueueEpisodes: (project, episodes) => axios.post(`${API_URL}/api/queue/enqueue`, { project, episodes }, JOB_START),
    clearQueue: (status = 'history') => axios.delete(`${API_URL}/api/queue/clear`, { params: { status }, ...JOB_START }),
    clearQueueHistory: () => axios.delete(`${API_URL}/api/queue/clear`, { params: { status: 'history' }, ...JOB_START }),

    // Dashboard (Plan 08) & Health (Plan 16)
    getDashboard: (signal = undefined, etag = null) => conditionalGet(`${API_URL}/api/dashboard`, { ...JOB_START, signal, etag }),
    getFullHealth: () => axios.get(`${API_URL}/api/health/full`, JOB_START),

    // Consistency (Plan 12)
    getConsistency: (project) => axios.get(`${API_URL}/projects/${encodeURIComponent(project)}/consistency`, JOB_START),
    fixConsistency: (project, terms) => axios.post(`${API_URL}/projects/${encodeURIComponent(project)}/consistency/fix`, { terms }, LONG_CALL),

    // Blacklist (Plan 14)
    getBlacklist: (project) => axios.get(`${API_URL}/projects/${encodeURIComponent(project)}/blacklist`),
    addBlacklist: (project, episode, lineIndex, badTarget, reason) => axios.post(`${API_URL}/projects/${encodeURIComponent(project)}/episodes/${encodeURIComponent(episode)}/blacklist`, { line_index: lineIndex, bad_target: badTarget, reason }),
    clearBlacklist: (project) => axios.delete(`${API_URL}/projects/${encodeURIComponent(project)}/blacklist`),

    // Source subtitle replace/search (Plan 17)
    uploadSourceSub: (project, episode, file) => {
        const fd = new FormData();
        fd.append('file', file);
        return axios.post(`${API_URL}/projects/${encodeURIComponent(project)}/episodes/${encodeURIComponent(episode)}/source/upload`, fd, { headers: { 'Content-Type': 'multipart/form-data' }, ...VERY_LONG_CALL });
    },
    
    // Feedback and Conformance (Plan 28/29)
    getFeedbackSuggestions: (project, minFreq = 2) => axios.get(`${API_URL}/projects/${encodeURIComponent(project)}/feedback/suggestions`, { params: { min_freq: minFreq } }),
    acceptFeedbackSuggestion: (project, data) => axios.post(`${API_URL}/projects/${encodeURIComponent(project)}/feedback/suggestions/accept`, data),
    measureConformance: (project, text, timecode, signal = undefined) =>
        axios.post(
            `${API_URL}/projects/${encodeURIComponent(project)}/conformance/measure`,
            { text, timecode },
            signal ? { signal } : undefined
        ),
    measureConformanceBatch: (project, items, signal = undefined) =>
        axios.post(
            `${API_URL}/projects/${encodeURIComponent(project)}/conformance/measure-batch`,
            { items },
            signal ? { signal } : undefined
        ),
    blacklistAndRetry: (project, episode, data) => axios.post(`${API_URL}/projects/${encodeURIComponent(project)}/episodes/${encodeURIComponent(episode)}/blacklist-retry`, data, LONG_CALL),

    // Embedded ASS Subtitle Lookup & Extraction
    probeEpisodeEmbedded: (project, episode, forceRefresh = false) =>
        axios.get(`${API_URL}/projects/${encodeURIComponent(project)}/episodes/${encodeURIComponent(episode)}/embedded/probe`, { params: { force_refresh: forceRefresh }, timeout: 120000 }),
    getEmbeddedTracks: (project, episode, forceRefresh = false) =>
        axios.get(`${API_URL}/projects/${encodeURIComponent(project)}/episodes/${encodeURIComponent(episode)}/embedded/probe`, { params: { force_refresh: forceRefresh }, timeout: 120000 }),
    extractEpisodeEmbedded: (project, episode, options = {}) =>
        axios.post(`${API_URL}/projects/${encodeURIComponent(project)}/episodes/${encodeURIComponent(episode)}/embedded/extract`, options, { timeout: 600000 }),
    extractEmbeddedTrack: (project, episode, trackIndex, options = {}) => {
        const payload = typeof trackIndex === 'object' ? trackIndex : { track_index: trackIndex, ...options };
        return axios.post(`${API_URL}/projects/${encodeURIComponent(project)}/episodes/${encodeURIComponent(episode)}/embedded/extract`, payload, { timeout: 600000 });
    },
    getProjectEmbeddedStatus: (project) =>
        axios.get(`${API_URL}/projects/${encodeURIComponent(project)}/embedded/status`),
    batchExtractEmbedded: (project, options = {}) =>
        axios.post(`${API_URL}/projects/${encodeURIComponent(project)}/embedded/extract-all`, options, { timeout: 600000 }),
    testMediaProbe: (mediaPath) =>
        axios.post(`${API_URL}/api/settings/test-media-probe`, { media_path: mediaPath }, { timeout: 120000 }),

    // System & Updates
    getUpdateStatus: (signal = undefined, etag = null) =>
        conditionalGet(`${API_URL}/api/system/updates/status`, { signal, etag }),
    checkForUpdates: () => axios.post(`${API_URL}/api/system/updates/check`, null, JOB_START),
    applyUpdate: (force = false) => axios.post(`${API_URL}/api/system/updates/apply`, { force }, VERY_LONG_CALL),
    // The update that waits for the work in progress (202 from applyUpdate, or a push / scheduled check).
    cancelPendingUpdate: () => axios.delete(`${API_URL}/api/system/updates/pending`),
    restartServer: () => axios.post(`${API_URL}/api/system/restart`, null, JOB_START),
    getBackupEstimate: () => axios.get(`${API_URL}/api/backup/estimate`, LONG_CALL),
    // A one-time link the browser downloads straight to disk (bundles are several GB).
    backupDownloadLink: async (mode = 'full') => {
        const res = await axios.post(`${API_URL}/api/backup/export-link`, null, { params: { mode } });
        return `${API_URL}${res.data.url}`;
    },
    inspectBackupBundle: (formData) => axios.post(`${API_URL}/api/backup/inspect`, formData, { headers: { 'Content-Type': 'multipart/form-data' }, ...VERY_LONG_CALL }),
    importBackupBundle: (formData) => axios.post(`${API_URL}/api/backup/import`, formData, { headers: { 'Content-Type': 'multipart/form-data' }, ...VERY_LONG_CALL }),

    // Agent Tasks
    getPendingAgentTasks: () => axios.get(`${API_URL}/api/agent/tasks/pending`),
    claimNextAgentTask: () => axios.post(`${API_URL}/api/agent/tasks/next`, null, JOB_START),
    prepareAgentTask: (queueId) => axios.post(`${API_URL}/api/agent/tasks/${encodeURIComponent(queueId)}/prepare`, null, JOB_START),
    prepareTargetAgentTask: (projectName, episodeName, lang = null) => axios.post(`${API_URL}/api/agent/tasks/target`, { project_name: projectName, episode_name: episodeName, lang }, JOB_START),
    enqueueForAgent: (projectName, episodeNames = null, priority = 1, options = {}) => axios.post(`${API_URL}/api/agent/enqueue`, { project_name: projectName, episode_names: episodeNames, priority, ...options }, JOB_START),
    getActiveAgentTasks: () => axios.get(`${API_URL}/api/agent/tasks/active`),
    checkAgentTask: (taskId) => axios.post(`${API_URL}/api/agent/tasks/${encodeURIComponent(taskId)}/check`, {}, JOB_START),
    releaseAgentTask: (taskId) => axios.post(`${API_URL}/api/agent/tasks/${encodeURIComponent(taskId)}/release`),
    // `options` carries the optional audit flags: { repair, misplaced, full }. requeue=true implies repair.
    auditProjectTranslations: (projectName, requeue = false, options = {}) => axios.post(`${API_URL}/api/agent/audit`, { project_name: projectName, requeue, ...options }, LONG_CALL),
    // Library-wide translation check (background job on the server). POST starts it (HTTP 409 + the
    // current state if one is already running); GET returns { status, progress, result, ... } to poll.
    startLibraryAudit: (options = {}) => axios.post(`${API_URL}/api/agent/library-audit`, options, JOB_START),
    getLibraryAudit: (signal = undefined, etag = null) =>
        conditionalGet(`${API_URL}/api/agent/library-audit`, { signal, etag }),
    submitAgentTask: (taskId, payload = {}) => axios.post(`${API_URL}/api/agent/tasks/${encodeURIComponent(taskId)}/submit`, payload, LONG_CALL),
    syncAgentTasks: () => axios.post(`${API_URL}/api/agent/tasks/sync`, null, JOB_START),
    cancelAgentTask: (taskId) => axios.post(`${API_URL}/api/agent/tasks/${encodeURIComponent(taskId)}/cancel`),
    cancelAllAgentTasks: (status = 'pending') => axios.post(`${API_URL}/api/agent/tasks/cancel-all`, null, { params: { status } }),
    clearAgentTasks: (status = 'finished') => axios.post(`${API_URL}/api/agent/tasks/clear`, null, { params: { status } }),
    // Direct agent runner (translates the queue through an agent CLI)
    getAgentRunner: (since = 0, quota = false, signal = undefined, etag = null) => conditionalGet(`${API_URL}/api/agent/runner`, { params: { since, quota }, signal, etag }),
    startAgentRunner: (config = {}) => axios.post(`${API_URL}/api/agent/runner/start`, config, JOB_START),
    stopAgentRunner: (now = false) => axios.post(`${API_URL}/api/agent/runner/stop`, null, { params: { now } }),
    resumeAgentRunnerNow: () => axios.post(`${API_URL}/api/agent/runner/resume-now`),
    // Autopilot (docs/PLAN_autopilot.md 4.10)
    getAutopilotStatus: (signal = undefined, etag = null) => conditionalGet(`${API_URL}/api/autopilot/status`, { signal, etag }),
    getAutopilotItems: ({ state, q, limit = 50, offset = 0 } = {}, signal = undefined, etag = null) => conditionalGet(`${API_URL}/api/autopilot/items`, { params: { state: state || undefined, q: q || undefined, limit, offset }, signal, etag }),
    getAutopilotItem: (id, signal = undefined, etag = null) => conditionalGet(`${API_URL}/api/autopilot/items/${encodeURIComponent(id)}`, { signal, etag }),
    retryAutopilotItem: (id) => axios.post(`${API_URL}/api/autopilot/items/${encodeURIComponent(id)}/retry`),
    skipAutopilotItem: (id) => axios.post(`${API_URL}/api/autopilot/items/${encodeURIComponent(id)}/skip`),
    autopilotItemNow: (id) => axios.post(`${API_URL}/api/autopilot/items/${encodeURIComponent(id)}/now`),
    autopilotPollNow: () => axios.post(`${API_URL}/api/autopilot/poll`, null, JOB_START),
    autopilotReconcileNow: () => axios.post(`${API_URL}/api/autopilot/reconcile`, null, LONG_CALL),

    // --- F2a: project & episode ---
    // One line through the runner's agent (10-30 s). `lang` only for a non-primary target language.
    retranslateLine: (projectName, episodeName, lineIndex, lang = null) =>
        axios.post(`${API_URL}/projects/${encodeURIComponent(projectName)}/episodes/${encodeURIComponent(episodeName)}/retranslate-line`,
            { line_index: lineIndex, ...(lang ? { lang } : {}) }, { timeout: 180000 }),

    // --- F1: system & activity ---
    getSystemStatus: () => axios.get(`${API_URL}/api/system/status`),
    // A one-time ticket for the event WebSocket (the API key never goes in its URL).
    getWsTicket: () => axios.post(`${API_URL}/api/ws-ticket`),
    testNotification: (body) => axios.post(`${API_URL}/api/settings/test-notification`, body),
    getSystemLogList: () => axios.get(`${API_URL}/api/system/logs/list`),
    getSystemLog: (name, lines = 500, signal = undefined, etag = null) =>
        conditionalGet(`${API_URL}/api/system/logs`, { params: { name, lines }, signal, etag }),
    getAutoUpdateConfig: () => axios.get(`${API_URL}/api/system/auto-update`),
    setAutoUpdateConfig: ({ enabled, channel, intervalHours }) =>
        axios.post(`${API_URL}/api/system/auto-update`, { enabled, channel, interval_hours: intervalHours }),
    getHealth: () => axios.get(`${API_URL}/api/health`),

    // --- F2b: settings ---
    saveAgentRunnerConfig: (config) => axios.put(`${API_URL}/api/agent/runner/config`, config),
    testPlexConnection: (payload = {}) => axios.post(`${API_URL}/integrations/plex/test`, payload),
    testJellyfinConnection: (payload = {}) => axios.post(`${API_URL}/integrations/jellyfin/test`, payload),
    testEmbyConnection: (payload = {}) => axios.post(`${API_URL}/integrations/emby/test`, payload),
};

