import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('axios', () => {
    const ok = () => Promise.resolve({ data: {} });
    const axios = {
        get: vi.fn(ok), post: vi.fn(ok), put: vi.fn(ok), delete: vi.fn(ok),
        defaults: {},
        interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    };
    return { default: axios };
});

import axios from 'axios';
import { api, conditionalGet } from '../api';

describe('api', () => {
    beforeEach(() => {
        axios.get.mockClear();
        axios.post.mockClear();
        axios.put.mockClear();
    });

    it('getProject and getEpisode forward optional AbortSignal to axios.get', async () => {
        const controller = new AbortController();
        await api.getProject('Show', controller.signal);
        expect(axios.get.mock.calls[0][0]).toMatch(/\/projects\/Show$/);
        expect(axios.get.mock.calls[0][1]).toMatchObject({
            headers: {},
            signal: controller.signal,
        });
        expect(axios.get.mock.calls[0][1].validateStatus(304)).toBe(true);

        await api.getEpisode('Show', 'S01E01', 'W/"e1"', controller.signal);
        expect(axios.get.mock.calls[1][0]).toMatch(/\/projects\/Show\/episodes\/S01E01$/);
        expect(axios.get.mock.calls[1][1]).toMatchObject({
            headers: { 'If-None-Match': 'W/"e1"' },
            signal: controller.signal,
        });
        expect(axios.get.mock.calls[1][1].validateStatus(304)).toBe(true);
    });

    it('updateGlossary sends suppressed_terms, the key the backend stores', async () => {
        await api.updateGlossary('Show', { terms: [] }, false, ['Ghoul']);
        const [url, body, config] = axios.put.mock.calls[0];
        expect(url).toMatch(/\/projects\/Show$/);
        expect(body).toEqual({ glossary: { terms: [] }, suppressed_terms: ['Ghoul'] });
        expect(body).not.toHaveProperty('suppressed_glossary_terms');
        expect(config).toEqual({ params: { global_save: false } });
    });

    it('updateGlossary leaves suppressed_terms out when none are given', async () => {
        await api.updateGlossary('Show', { terms: [] });
        expect(axios.put.mock.calls[0][1]).toEqual({ glossary: { terms: [] } });
    });

    it('saveEpisode sends lang in the body and If-Match when an etag is given', async () => {
        await api.saveEpisode('Show', 'S01E01', [{ id: 1 }], { lang: 'French', etag: 'W/"abc-1"' });
        const [url, body, config] = axios.post.mock.calls[0];
        expect(url).toMatch(/\/projects\/Show\/episodes\/S01E01\/save$/);
        expect(body).toEqual({ data: [{ id: 1 }], lang: 'French' });
        expect(config.headers).toEqual({ 'If-Match': 'W/"abc-1"' });
    });

    it('saveEpisode without an etag sends no If-Match and lang null', async () => {
        await api.saveEpisode('Show', 'S01E01', []);
        const [, body, config] = axios.post.mock.calls[0];
        expect(body).toEqual({ data: [], lang: null });
        expect(config).toBeUndefined();
    });

    it('body-less POSTs send no body and keep their timeout', async () => {
        await api.exportToPath('Show', 'S01E01');
        await api.checkForUpdates();
        await api.restartServer();
        await api.claimNextAgentTask();
        for (const [, body, config] of axios.post.mock.calls) {
            expect(body).toBeNull();
            expect(config).toEqual({ timeout: 60000 });
        }
    });

    it('a POST with params also keeps its timeout', async () => {
        await api.createContext('Show', 'm1');
        const [, body, config] = axios.post.mock.calls[0];
        expect(body).toBeNull();
        expect(config).toEqual({ params: { model: 'm1' }, timeout: 60000 });
    });

    it('setCredentials omits current_password when not provided and includes it when provided', async () => {
        await api.setCredentials('admin', 'new-secret-123');
        expect(axios.post.mock.calls[0][1]).toEqual({
            username: 'admin',
            password: 'new-secret-123',
            regenerate_api_key: false,
        });

        await api.setCredentials('admin', 'new-secret-123', true, 'old-secret');
        expect(axios.post.mock.calls[1][1]).toEqual({
            username: 'admin',
            password: 'new-secret-123',
            regenerate_api_key: true,
            current_password: 'old-secret',
        });
    });

    it('getLibrary supports zero arguments and forwards optional etag and AbortSignal via conditionalGet', async () => {
        await api.getLibrary();
        expect(axios.get.mock.calls[0][0]).toMatch(/\/api\/library$/);
        expect(axios.get.mock.calls[0][1]).toMatchObject({
            timeout: 60000,
            headers: {},
            signal: undefined,
        });
        expect(axios.get.mock.calls[0][1].validateStatus(304)).toBe(true);

        const controller = new AbortController();
        await api.getLibrary({ etag: 'W/"lib-1"', signal: controller.signal });
        expect(axios.get.mock.calls[1][0]).toMatch(/\/api\/library$/);
        expect(axios.get.mock.calls[1][1]).toMatchObject({
            timeout: 60000,
            headers: { 'If-None-Match': 'W/"lib-1"' },
            signal: controller.signal,
        });
        expect(axios.get.mock.calls[1][1].validateStatus(304)).toBe(true);
    });

    it.each([
        ['getJob', ['j1'], /\/jobs\/j1$/],
        ['getQueueItemLogs', [7], /\/api\/queue\/7\/logs$/],
        ['getDashboard', [], /\/api\/dashboard$/],
    ])('%s forwards an optional AbortSignal and ETag and accepts a 304 (#636)', async (name, args, url) => {
        await api[name](...args);
        expect(axios.get.mock.calls[0][0]).toMatch(url);
        expect(axios.get.mock.calls[0][1].headers).toEqual({});

        const { signal } = new AbortController();
        await api[name](...args, signal, 'W/"1"');
        expect(axios.get.mock.calls[1][1]).toMatchObject({ signal, headers: { 'If-None-Match': 'W/"1"' } });
        expect(axios.get.mock.calls[1][1].validateStatus(304)).toBe(true);
        expect(axios.get.mock.calls[1][1].validateStatus(404)).toBe(false);
    });

    it('getQueue omits active_only by default and sends active_only: true when enabled', async () => {
        const controller = new AbortController();
        await api.getQueue(false, 'ShowA', controller.signal);
        expect(axios.get.mock.calls[0][0]).toMatch(/\/api\/queue$/);
        expect(axios.get.mock.calls[0][1].params).toEqual({ reconcile: false, project: 'ShowA' });
        expect(axios.get.mock.calls[0][1].signal).toBe(controller.signal);
        expect(axios.get.mock.calls[0][1].params).not.toHaveProperty('active_only');

        await api.getQueue(false, 'ShowA', controller.signal, null, true);
        expect(axios.get.mock.calls[1][1].params).toEqual({ reconcile: false, project: 'ShowA', active_only: true });
        expect(axios.get.mock.calls[1][1].signal).toBe(controller.signal);
    });

    it('conditionalGet attaches If-None-Match when etag is provided and allows status 304', async () => {
        const controller = new AbortController();
        await conditionalGet('/api/test', { etag: 'W/"abc"', signal: controller.signal, params: { a: 1 } });
        const [url, config] = axios.get.mock.calls[0];
        expect(url).toBe('/api/test');
        expect(config.headers).toEqual({ 'If-None-Match': 'W/"abc"' });
        expect(config.signal).toBe(controller.signal);
        expect(config.params).toEqual({ a: 1 });
        expect(config.validateStatus(200)).toBe(true);
        expect(config.validateStatus(304)).toBe(true);
        expect(config.validateStatus(404)).toBe(false);
        expect(config.validateStatus(500)).toBe(false);
    });

    it('conditionalGet omits If-None-Match when etag is null', async () => {
        await conditionalGet('/api/test', { etag: null });
        const [, config] = axios.get.mock.calls[0];
        expect(config.headers).toEqual({});
        expect(config.validateStatus(304)).toBe(true);
    });

    it('getActivity forwards optional etag and allows status 304', async () => {
        const controller = new AbortController();
        await api.getActivity(controller.signal);
        expect(axios.get.mock.calls[0][0]).toMatch(/\/api\/activity$/);
        expect(axios.get.mock.calls[0][1].headers).toEqual({});
        expect(axios.get.mock.calls[0][1].signal).toBe(controller.signal);
        expect(axios.get.mock.calls[0][1].validateStatus(304)).toBe(true);

        await api.getActivity(controller.signal, 'W/"act-1"');
        expect(axios.get.mock.calls[1][1].headers).toEqual({ 'If-None-Match': 'W/"act-1"' });
    });

    it('getGlobalReviewCount forwards optional etag and allows status 304', async () => {
        const controller = new AbortController();
        await api.getGlobalReviewCount(controller.signal);
        expect(axios.get.mock.calls[0][0]).toMatch(/\/projects\/review-queue\/count$/);
        expect(axios.get.mock.calls[0][1].headers).toEqual({});
        expect(axios.get.mock.calls[0][1].validateStatus(304)).toBe(true);

        await api.getGlobalReviewCount(controller.signal, 'W/"count-3"');
        expect(axios.get.mock.calls[1][1].headers).toEqual({ 'If-None-Match': 'W/"count-3"' });
    });

    it('resolveAllReviewItems sends episode param only when episode filter is provided', async () => {
        await api.resolveAllReviewItems('ShowA');
        expect(axios.post.mock.calls[0][0]).toMatch(/\/projects\/ShowA\/review-queue\/resolve-all$/);
        expect(axios.post.mock.calls[0][2].params).toBeUndefined();

        await api.resolveAllReviewItems('ShowA', 'S01E01');
        expect(axios.post.mock.calls[1][0]).toMatch(/\/projects\/ShowA\/review-queue\/resolve-all$/);
        expect(axios.post.mock.calls[1][2].params).toEqual({ episode: 'S01E01' });
    });

    it('getQueue forwards optional etag while keeping existing signature', async () => {
        const controller = new AbortController();
        await api.getQueue(true, 'Show', controller.signal, 'W/"q-1"');
        const [url, config] = axios.get.mock.calls[0];
        expect(url).toMatch(/\/api\/queue$/);
        expect(config.params).toEqual({ reconcile: true, project: 'Show' });
        expect(config.signal).toBe(controller.signal);
        expect(config.headers).toEqual({ 'If-None-Match': 'W/"q-1"' });
        expect(config.validateStatus(304)).toBe(true);
    });

    it('getAgentRunner forwards optional etag while keeping existing signature', async () => {
        const controller = new AbortController();
        await api.getAgentRunner(12, true, controller.signal, 'W/"r-1"');
        const [url, config] = axios.get.mock.calls[0];
        expect(url).toMatch(/\/api\/agent\/runner$/);
        expect(config.params).toEqual({ since: 12, quota: true });
        expect(config.signal).toBe(controller.signal);
        expect(config.headers).toEqual({ 'If-None-Match': 'W/"r-1"' });
        expect(config.validateStatus(304)).toBe(true);
    });

    it('getAutopilotStatus forwards optional signal and etag while preserving zero-arg calls', async () => {
        await api.getAutopilotStatus();
        expect(axios.get.mock.calls[0][0]).toMatch(/\/api\/autopilot\/status$/);
        expect(axios.get.mock.calls[0][1].headers).toEqual({});
        expect(axios.get.mock.calls[0][1].validateStatus(304)).toBe(true);

        const controller = new AbortController();
        await api.getAutopilotStatus(controller.signal, 'W/"ap-status-1"');
        const [url, config] = axios.get.mock.calls[1];
        expect(url).toMatch(/\/api\/autopilot\/status$/);
        expect(config.signal).toBe(controller.signal);
        expect(config.headers).toEqual({ 'If-None-Match': 'W/"ap-status-1"' });
        expect(config.validateStatus(304)).toBe(true);
    });

    it('getAutopilotItems forwards optional signal and etag while preserving params-only calls', async () => {
        await api.getAutopilotItems({ state: 'waiting', q: 'Show', limit: 25, offset: 50 });
        expect(axios.get.mock.calls[0][0]).toMatch(/\/api\/autopilot\/items$/);
        expect(axios.get.mock.calls[0][1].params).toEqual({ state: 'waiting', q: 'Show', limit: 25, offset: 50 });
        expect(axios.get.mock.calls[0][1].headers).toEqual({});
        expect(axios.get.mock.calls[0][1].validateStatus(304)).toBe(true);

        const controller = new AbortController();
        await api.getAutopilotItems({ state: '', q: '', limit: 25, offset: 0 }, controller.signal, 'W/"ap-items-1"');
        const [url, config] = axios.get.mock.calls[1];
        expect(url).toMatch(/\/api\/autopilot\/items$/);
        expect(config.params).toEqual({ state: undefined, q: undefined, limit: 25, offset: 0 });
        expect(config.signal).toBe(controller.signal);
        expect(config.headers).toEqual({ 'If-None-Match': 'W/"ap-items-1"' });
        expect(config.validateStatus(304)).toBe(true);
    });

    it('getAutopilotItem forwards optional signal and etag while preserving id-only calls', async () => {
        await api.getAutopilotItem('item/1');
        expect(axios.get.mock.calls[0][0]).toMatch(/\/api\/autopilot\/items\/item%2F1$/);
        expect(axios.get.mock.calls[0][1].headers).toEqual({});
        expect(axios.get.mock.calls[0][1].validateStatus(304)).toBe(true);

        const controller = new AbortController();
        await api.getAutopilotItem('item-42', controller.signal, 'W/"ap-item-42"');
        const [url, config] = axios.get.mock.calls[1];
        expect(url).toMatch(/\/api\/autopilot\/items\/item-42$/);
        expect(config.signal).toBe(controller.signal);
        expect(config.headers).toEqual({ 'If-None-Match': 'W/"ap-item-42"' });
        expect(config.validateStatus(304)).toBe(true);
    });

    it('getSystemLog forwards optional signal and etag and allows status 304', async () => {
        const controller = new AbortController();
        await api.getSystemLog('omnisub', 500, controller.signal);
        expect(axios.get.mock.calls[0][0]).toMatch(/\/api\/system\/logs$/);
        expect(axios.get.mock.calls[0][1].params).toEqual({ name: 'omnisub', lines: 500 });
        expect(axios.get.mock.calls[0][1].signal).toBe(controller.signal);
        expect(axios.get.mock.calls[0][1].headers).toEqual({});
        expect(axios.get.mock.calls[0][1].validateStatus(304)).toBe(true);

        await api.getSystemLog('agent_runner', 2000, controller.signal, 'W/"log-1"');
        const [url, config] = axios.get.mock.calls[1];
        expect(url).toMatch(/\/api\/system\/logs$/);
        expect(config.params).toEqual({ name: 'agent_runner', lines: 2000 });
        expect(config.signal).toBe(controller.signal);
        expect(config.headers).toEqual({ 'If-None-Match': 'W/"log-1"' });
        expect(config.validateStatus(304)).toBe(true);
    });

    it('measureConformance omits config when no signal is given and forwards { signal } when provided', async () => {
        await api.measureConformance('Show', 'Hello world', '00:00:01,000 --> 00:00:03,000');
        const [url1, body1, config1] = axios.post.mock.calls[0];
        expect(url1).toMatch(/\/projects\/Show\/conformance\/measure$/);
        expect(body1).toEqual({ text: 'Hello world', timecode: '00:00:01,000 --> 00:00:03,000' });
        expect(config1).toBeUndefined();

        const controller = new AbortController();
        await api.measureConformance('Show', 'Hello world', '00:00:01,000 --> 00:00:03,000', controller.signal);
        const [url2, body2, config2] = axios.post.mock.calls[1];
        expect(url2).toMatch(/\/projects\/Show\/conformance\/measure$/);
        expect(body2).toEqual({ text: 'Hello world', timecode: '00:00:01,000 --> 00:00:03,000' });
        expect(config2).toEqual({ signal: controller.signal });
    });

    it('measureConformanceBatch omits config when no signal is given and forwards { signal } when provided', async () => {
        const items = [
            { text: 'Hello world', timecode: '00:00:01,000 --> 00:00:03,000' },
            { text: 'Second line', timecode: '00:00:04,000 --> 00:00:06,000' },
        ];
        await api.measureConformanceBatch('My Show', items);
        const [url1, body1, config1] = axios.post.mock.calls[0];
        expect(url1).toMatch(/\/projects\/My%20Show\/conformance\/measure-batch$/);
        expect(body1).toEqual({ items });
        expect(config1).toBeUndefined();

        const controller = new AbortController();
        await api.measureConformanceBatch('My Show', items, controller.signal);
        const [url2, body2, config2] = axios.post.mock.calls[1];
        expect(url2).toMatch(/\/projects\/My%20Show\/conformance\/measure-batch$/);
        expect(body2).toEqual({ items });
        expect(config2).toEqual({ signal: controller.signal });
    });

    it('getUpdateStatus uses conditionalGet with optional signal and etag', async () => {
        const controller = new AbortController();
        await api.getUpdateStatus(controller.signal, 'W/"upd-42"');
        const [url, config] = axios.get.mock.calls[0];
        expect(url).toMatch(/\/api\/system\/updates\/status$/);
        expect(config.signal).toBe(controller.signal);
        expect(config.headers).toEqual({ 'If-None-Match': 'W/"upd-42"' });
        expect(config.validateStatus(304)).toBe(true);

        await api.getUpdateStatus();
        const [url2, config2] = axios.get.mock.calls[1];
        expect(url2).toMatch(/\/api\/system\/updates\/status$/);
        expect(config2.headers).toEqual({});
        expect(config2.validateStatus(304)).toBe(true);
    });

    it('project detail getters forward optional etag via conditionalGet and allow status 304', async () => {
        const controller = new AbortController();

        await api.getProject('Show', controller.signal, 'W/"proj-1"');
        expect(axios.get.mock.calls[0][0]).toMatch(/\/projects\/Show$/);
        expect(axios.get.mock.calls[0][1]).toMatchObject({
            headers: { 'If-None-Match': 'W/"proj-1"' },
            signal: controller.signal,
        });
        expect(axios.get.mock.calls[0][1].validateStatus(304)).toBe(true);

        await api.getProjectTokenSummary('Show', controller.signal, 'W/"tok-1"');
        expect(axios.get.mock.calls[1][0]).toMatch(/\/projects\/Show\/token-summary$/);
        expect(axios.get.mock.calls[1][1]).toMatchObject({
            headers: { 'If-None-Match': 'W/"tok-1"' },
            signal: controller.signal,
        });
        expect(axios.get.mock.calls[1][1].validateStatus(304)).toBe(true);

        await api.getEpisodes('Show', controller.signal, 'W/"eps-1"');
        expect(axios.get.mock.calls[2][0]).toMatch(/\/projects\/Show\/episodes$/);
        expect(axios.get.mock.calls[2][1]).toMatchObject({
            headers: { 'If-None-Match': 'W/"eps-1"' },
            signal: controller.signal,
        });
        expect(axios.get.mock.calls[2][1].validateStatus(304)).toBe(true);

        await api.getUniverse('Show', controller.signal, 'W/"uni-1"');
        expect(axios.get.mock.calls[3][0]).toMatch(/\/api\/projects\/Show\/universe$/);
        expect(axios.get.mock.calls[3][1]).toMatchObject({
            headers: { 'If-None-Match': 'W/"uni-1"' },
            signal: controller.signal,
        });
        expect(axios.get.mock.calls[3][1].validateStatus(304)).toBe(true);

        // Preserve backwards compatibility with options object { lightweight: true }
        await api.getUniverse('Show', controller.signal, { lightweight: true, etag: 'W/"uni-light"' });
        expect(axios.get.mock.calls[4][0]).toMatch(/\/api\/projects\/Show\/universe$/);
        expect(axios.get.mock.calls[4][1]).toMatchObject({
            headers: { 'If-None-Match': 'W/"uni-light"' },
            params: { lightweight: true },
            signal: controller.signal,
        });
        expect(axios.get.mock.calls[4][1].validateStatus(304)).toBe(true);
    });

    it('getEvents forwards optional signal and etag while preserving single-arg calls', async () => {
        await api.getEvents(12);
        const [url1, config1] = axios.get.mock.calls[0];
        expect(url1).toMatch(/\/api\/events\/poll$/);
        expect(config1.params).toEqual({ since: 12 });
        expect(config1.headers).toEqual({});
        expect(config1.validateStatus(304)).toBe(true);

        const controller = new AbortController();
        await api.getEvents(42, controller.signal, 'W/"events-42-50-42"');
        const [url2, config2] = axios.get.mock.calls[1];
        expect(url2).toMatch(/\/api\/events\/poll$/);
        expect(config2.params).toEqual({ since: 42 });
        expect(config2.signal).toBe(controller.signal);
        expect(config2.headers).toEqual({ 'If-None-Match': 'W/"events-42-50-42"' });
        expect(config2.validateStatus(304)).toBe(true);
    });

    it('getLibraryAudit uses conditionalGet with optional signal and etag', async () => {
        const controller = new AbortController();
        await api.getLibraryAudit(controller.signal, 'W/"library-audit-v1"');
        const [url, config] = axios.get.mock.calls[0];
        expect(url).toMatch(/\/api\/agent\/library-audit$/);
        expect(config.signal).toBe(controller.signal);
        expect(config.headers).toEqual({ 'If-None-Match': 'W/"library-audit-v1"' });
        expect(config.validateStatus(304)).toBe(true);

        await api.getLibraryAudit();
        const [url2, config2] = axios.get.mock.calls[1];
        expect(url2).toMatch(/\/api\/agent\/library-audit$/);
        expect(config2.headers).toEqual({});
        expect(config2.validateStatus(304)).toBe(true);
    });
});
