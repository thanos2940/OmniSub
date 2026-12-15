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
import { api } from '../api';

describe('api', () => {
    beforeEach(() => {
        axios.post.mockClear();
        axios.put.mockClear();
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
});
