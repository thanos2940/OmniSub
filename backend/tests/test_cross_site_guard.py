"""
A web page on another site must not drive Omnisub through the user's browser (CSRF), and CORS is not a
wildcard by default: the built UI is same-origin, the Vite dev server is the only other origin let in.
Server-to-server callers (Sonarr/Radarr webhooks, MorpiceHub, curl) send no Fetch Metadata and pass.
"""
from fastapi.testclient import TestClient

from main import app

client = TestClient(app)


def test_a_cross_site_write_is_refused():
    r = client.post("/api/queue/cancel-all", headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"})
    assert r.status_code == 403


def test_same_origin_and_same_site_writes_pass_the_guard():
    for site in ("same-origin", "same-site", "none"):
        r = client.post("/api/settings", json={"setup_completed": True}, headers={"Sec-Fetch-Site": site})
        assert r.status_code != 403, site


def test_a_server_to_server_write_passes_the_guard():
    r = client.post("/api/settings", json={"setup_completed": True})   # no Sec-Fetch-Site at all
    assert r.status_code != 403


def test_reads_are_not_refused():
    r = client.get("/api/health", headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"})
    assert r.status_code == 200


def test_cors_is_not_a_wildcard():
    r = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert r.headers.get("access-control-allow-origin") is None
    r = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
    assert r.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_the_dev_server_may_still_write():
    r = client.post("/api/settings", json={"setup_completed": True},
                    headers={"Sec-Fetch-Site": "cross-site", "Origin": "http://localhost:5173"})
    assert r.status_code != 403


def test_another_site_cannot_open_the_event_feed():
    import pytest
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/api/ws", headers={"Sec-Fetch-Site": "cross-site",
                                                          "Origin": "https://evil.example"}) as ws:
            ws.send_text("ping")
            ws.receive_text()
    with client.websocket_connect("/api/ws", headers={"Sec-Fetch-Site": "same-origin"}) as ws:
        ws.send_text("ping")
        assert ws.receive_text() == "pong"


def test_same_site_with_mismatched_origin_is_refused():
    for origin in ("http://127.0.0.1:9999", "http://other.testserver", "https://evil.example"):
        r = client.post(
            "/api/queue/cancel-all",
            headers={"Sec-Fetch-Site": "same-site", "Origin": origin},
        )
        assert r.status_code == 403, origin


def test_missing_sec_fetch_site_with_mismatched_origin_is_refused():
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        r = client.request(
            method,
            "/api/settings",
            json={"setup_completed": True},
            headers={"Origin": "https://untrusted.example"},
        )
        assert r.status_code == 403, method


def test_null_and_malformed_origin_are_refused():
    for headers in (
        {"Origin": "null"},
        {"Origin": "null", "Sec-Fetch-Site": "same-origin"},
        {"Origin": "null", "Sec-Fetch-Site": "same-site"},
        {"Origin": ""},
        {"Origin": "http://testserver/extra-path"},
        {"Origin": "http://user@testserver"},
        {"Origin": "http://testserver:99999"},
    ):
        r = client.post("/api/queue/cancel-all", headers=headers)
        assert r.status_code == 403, headers


def test_same_origin_matching_host_passes_http_guard():
    for headers in (
        {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        {"Origin": "http://testserver:80", "Sec-Fetch-Site": "same-origin"},
        {"Origin": "HTTP://TESTSERVER", "Sec-Fetch-Site": "same-origin"},
        {"Origin": "http://testserver"},
        # TLS-terminating reverse proxy forwarding HTTP to backend with matching Host
        {"Origin": "https://testserver", "Sec-Fetch-Site": "same-origin"},
        {"Origin": "https://testserver:443", "Sec-Fetch-Site": "same-origin"},
    ):
        r = client.post("/api/settings", json={"setup_completed": True}, headers=headers)
        assert r.status_code != 403, headers


def test_ipv6_and_port_normalization_in_cross_site_helper():
    from starlette.datastructures import Headers, URL
    from main import _cross_site

    # Matching IPv6 host + port (HTTP and WebSocket)
    assert not _cross_site(
        Headers({"origin": "http://[::1]:2945", "host": "[::1]:2945", "sec-fetch-site": "same-origin"}),
        URL("http://[::1]:2945/api/queue/pause"),
    )
    assert not _cross_site(
        Headers({"origin": "http://[::1]:2945", "host": "[::1]:2945", "sec-fetch-site": "same-origin"}),
        URL("ws://[::1]:2945/api/ws"),
    )
    assert not _cross_site(
        Headers({"origin": "https://[::1]", "host": "[::1]:443", "sec-fetch-site": "same-origin"}),
        URL("wss://[::1]:443/api/ws"),
    )
    # Different port on IPv6 loopback must be refused
    assert _cross_site(
        Headers({"origin": "http://[::1]:9999", "host": "[::1]:2945", "sec-fetch-site": "same-site"}),
        URL("http://[::1]:2945/api/queue/pause"),
    )
    # Default port normalization (:80 for http, :443 for https)
    assert not _cross_site(
        Headers({"origin": "http://example.com:80", "host": "example.com"}),
        URL("http://example.com/api/settings"),
    )
    assert not _cross_site(
        Headers({"origin": "https://example.com", "host": "example.com:443"}),
        URL("https://example.com:443/api/settings"),
    )
    # HTTP origin must never match an HTTPS target (no downgrade)
    assert _cross_site(
        Headers({"origin": "http://example.com", "host": "example.com"}),
        URL("https://example.com/api/settings"),
    )
    # TLS-terminated reverse proxy (backend sees http, browser sends https for same host)
    assert not _cross_site(
        Headers({"origin": "https://example.com", "host": "example.com", "sec-fetch-site": "same-origin"}),
        URL("http://example.com/api/settings"),
    )
    # Explicit port mismatch must still fail under TLS-termination fallback
    assert _cross_site(
        Headers({"origin": "https://example.com", "host": "example.com:2945"}),
        URL("http://example.com:2945/api/settings"),
    )


def test_custom_allowed_origin_passes_http_and_ws(monkeypatch):
    import main as main_module

    monkeypatch.setattr(main_module, "_allowed_origins", {"https://ui.example.com"})
    r = client.post(
        "/api/settings",
        json={"setup_completed": True},
        headers={"Origin": "https://ui.example.com", "Sec-Fetch-Site": "cross-site"},
    )
    assert r.status_code != 403

    with client.websocket_connect(
        "/api/ws",
        headers={"Origin": "https://ui.example.com", "Sec-Fetch-Site": "cross-site"},
    ) as ws:
        ws.send_text("ping")
        assert ws.receive_text() == "pong"


def test_websocket_refuses_mismatched_and_null_origins():
    import pytest
    from starlette.websockets import WebSocketDisconnect

    for headers in (
        {"Sec-Fetch-Site": "same-site", "Origin": "http://127.0.0.1:9999"},
        {"Origin": "https://untrusted.example"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "same-origin", "Origin": "null"},
    ):
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/api/ws", headers=headers) as ws:
                ws.send_text("ping")
                ws.receive_text()
        assert exc_info.value.code == 1008, headers


def test_websocket_allows_same_origin_dev_origin_and_headerless():
    for headers in (
        {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        {"Origin": "http://testserver:80"},
        {"Origin": "http://localhost:5173", "Sec-Fetch-Site": "cross-site"},
        {},
    ):
        with client.websocket_connect("/api/ws", headers=headers) as ws:
            ws.send_text("ping")
            assert ws.receive_text() == "pong"



def test_same_origin_fetch_metadata_is_trusted_behind_host_rewriting_proxy():
    """nginx's default proxy_set_header Host $proxy_host: Origin is the public address, Host the upstream."""
    from starlette.datastructures import Headers, URL
    from main import _cross_site

    assert not _cross_site(
        Headers({"origin": "https://subs.example.com", "host": "omnisub:2945", "sec-fetch-site": "same-origin"}),
        URL("http://omnisub:2945/api/settings"),
    )
    # Without Fetch Metadata the Origin/Host comparison still applies.
    assert _cross_site(
        Headers({"origin": "https://subs.example.com", "host": "omnisub:2945"}),
        URL("http://omnisub:2945/api/settings"),
    )
    # same-site is not same-origin: a sibling subdomain is still refused.
    assert _cross_site(
        Headers({"origin": "https://other.example.com", "host": "omnisub:2945", "sec-fetch-site": "same-site"}),
        URL("http://omnisub:2945/api/settings"),
    )
