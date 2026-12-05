"""The API-key gate covers every registered route.

The gate in main.py protects by path prefix, so a router that registers a path outside
``_PROTECTED_PREFIXES`` would be reachable without a key. These tests walk ``app.routes`` so that such a
route fails the suite instead of shipping.
"""
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import main
from main import app
from utils import storage
from utils.auth import generate_api_key, hash_password

pytestmark = pytest.mark.real_auth

# Routes that answer without a key on purpose.
PUBLIC_PATHS = {
    "/api/health",              # liveness probe
    "/api/auth/status",         # tells the web app whether to show the login
    "/api/auth/login",          # exchanges the password for the key
    "/api/webhook/sonarr",      # carries the webhook token
    "/api/webhook/radarr",
    "/api/webhook/{source}",    # playback started (Plex, Tautulli, Jellyfin, Emby): the webhook token
    "/api/webhooks/github",     # carries GitHub's HMAC signature
    "/api/backup/download/{token}",  # one-time link minted by an authenticated call
    "/{full_path:path}",        # the web app's own files
}


def _needs_api_key(path: str) -> bool:
    if not path.startswith(main._PROTECTED_PREFIXES):
        return False
    return path not in main._AUTH_EXEMPT_PATHS and not path.startswith(main._AUTH_EXEMPT_PREFIXES)


@pytest.fixture
def api_key():
    key = generate_api_key()
    storage.save_global_config({
        "auth_enabled": True,
        "auth_username": "admin",
        "auth_password_hash": hash_password("correct-horse-battery-staple"),
        "api_key": key,
    })
    return key


@pytest.fixture
def client():
    return TestClient(app)


def _http_routes():
    """Every HTTP route of the app. Newer FastAPI keeps included routers nested (their routes are not in
    ``app.routes`` itself), so walk into them."""
    found = []

    def walk(routes):
        for r in routes:
            nested = getattr(r, "effective_candidates", None)
            if callable(nested):
                walk(nested())
            elif isinstance(r, APIRoute) or type(r).__name__ == "_EffectiveRouteContext":
                found.append(r)

    walk(app.routes)
    return found


def test_every_route_is_gated_or_explicitly_public():
    ungated = sorted({r.path for r in _http_routes() if not _needs_api_key(r.path)} - PUBLIC_PATHS)
    assert ungated == [], f"routes reachable without an API key: {ungated}"


def test_public_list_has_no_stale_entries():
    registered = {r.path for r in _http_routes()}
    expected_public = PUBLIC_PATHS if main._STATIC_DIR.is_dir() else PUBLIC_PATHS - {"/{full_path:path}"}
    assert expected_public - registered == set()


@pytest.mark.parametrize("path", ["/docs", "/openapi.json", "/redoc"])
def test_openapi_docs_require_api_key_unless_debug(client, api_key, monkeypatch, path):
    monkeypatch.delenv("OMNISUB_DEBUG", raising=False)
    assert path not in main._AUTH_EXEMPT_PATHS
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"X-Api-Key": api_key}).status_code == 200

    monkeypatch.setenv("OMNISUB_DEBUG", "1")
    assert client.get(path).status_code == 200


@pytest.mark.parametrize("method,path", [
    ("GET", "/queue"),
    ("GET", "/queue/abc/logs"),
    ("POST", "/queue/abc/postpone"),
    ("POST", "/queue/abc/continue"),
    ("POST", "/queue/abc/stop"),
])
def test_queue_paths_need_a_key(client, api_key, method, path):
    assert client.request(method, path).status_code == 401


def test_github_webhook_is_outside_the_key_gate(client, api_key):
    """GitHub cannot send the API key; the HMAC signature is this endpoint's authentication."""
    resp = client.post("/api/webhooks/github", headers={"X-GitHub-Event": "ping"}, json={})
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Set github_webhook_secret before using the GitHub webhook."


def test_the_dev_server_may_read_the_etag_header(client):
    """The editor's save-conflict check reads ETag; cross-origin (Vite dev) it must be exposed."""
    resp = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
    assert "etag" in resp.headers.get("access-control-expose-headers", "").lower()
