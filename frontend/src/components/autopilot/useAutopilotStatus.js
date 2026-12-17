import { useState, useCallback, useRef } from 'react';
import { api } from '../../api';
import { usePoll } from '../../hooks/usePoll';
import { ACTIVE_STATES, isMissingEndpoint, errorText, setTargetLanguage } from './autopilotMeta';

const IDLE_INTERVAL_MS = 30000;

// Polls GET /api/autopilot/status through usePoll: fast while active or starting, slow when idle,
// and stopped immediately on HTTP 404 (`unsupported`: older backend without autopilot routes).
export default function useAutopilotStatus(intervalMs = 5000, idleIntervalMs = IDLE_INTERVAL_MS) {
    const [status, setStatus] = useState(null);
    const [unsupported, setUnsupported] = useState(false);
    const [error, setError] = useState('');
    const [loading, setLoading] = useState(true);
    const etagRef = useRef(null);
    const hasErrorRef = useRef(false);
    const loadingRef = useRef(true);

    const activeCount = ACTIVE_STATES.reduce((sum, s) => sum + (status?.counts?.[s] || 0), 0);
    const starting = Boolean(status?.enabled === true && status?.running === false);
    const pollIntervalMs = (!status || activeCount > 0 || starting) ? intervalMs : idleIntervalMs;

    const fetchStatus = useCallback(async ({ signal } = {}) => {
        try {
            const res = await api.getAutopilotStatus(signal, etagRef.current);
            if (signal?.aborted) return;
            if (res?.headers?.etag) etagRef.current = res.headers.etag;
            if (res?.status === 304) {
                if (hasErrorRef.current) {
                    hasErrorRef.current = false;
                    setError('');
                }
                return;
            }
            const data = res?.data || {};
            setTargetLanguage(data?.language?.name);
            setStatus(data);
            setUnsupported(false);
            if (hasErrorRef.current) {
                hasErrorRef.current = false;
                setError('');
            }
        } catch (e) {
            if (signal?.aborted || e?.code === 'ERR_CANCELED' || e?.name === 'CanceledError' || e?.name === 'AbortError') {
                return;
            }
            if (isMissingEndpoint(e)) {
                setUnsupported(true);
                if (hasErrorRef.current) {
                    hasErrorRef.current = false;
                    setError('');
                }
                return;
            }
            hasErrorRef.current = true;
            setError(errorText(e));
            throw e;
        } finally {
            if (!signal?.aborted && loadingRef.current) {
                loadingRef.current = false;
                setLoading(false);
            }
        }
    }, []);

    const { refresh } = usePoll(fetchStatus, {
        intervalMs: pollIntervalMs,
        enabled: !unsupported,
    });

    return { status, unsupported, error, loading, refresh, setStatus };
}
