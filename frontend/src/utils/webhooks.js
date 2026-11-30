// Where Sonarr and Radarr can reach this server: this page's own origin plus the URL base, as the browser sees it
// (in `npm run dev` the API is on :8000, not the dev server). GET /integrations/webhooks answers the paths with the
// stored token; only the browser knows the origin.
export const webhookOrigin = () => {
    const origin = import.meta.env.DEV ? window.location.origin.replace(/:\d+$/, ':8000') : window.location.origin;
    return origin + (window.__OMNISUB_BASE__ || '');
};

export const webhookUrl = (path) => (path ? `${webhookOrigin()}${path}` : '');
