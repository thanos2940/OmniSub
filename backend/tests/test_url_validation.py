"""Unit and integration tests for centralized outbound URL validation (SSRF protection)."""

import asyncio
import ipaddress
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import httpcore
import httpx
import pytest
from fastapi.testclient import TestClient

from integrations import radarr as radarr_mod
from integrations import sonarr as sonarr_mod
from main import app
from services import discord_notifier, notify_webhook
from services.autopilot import jellyfin as jellyfin_mod
from services.autopilot import plex as plex_mod
from utils import url_validation
from utils.url_validation import (
    SafeAsyncHTTPTransport,
    SafeHTTPTransport,
    URLValidationError,
    create_safe_async_http_client,
    create_safe_discord_async_http_client,
    create_safe_discord_http_client,
    create_safe_http_client,
    validate_discord_webhook_url,
    validate_outbound_url,
)


# ------------------------------------------------------------------ unit tests: validator

class TestValidateOutboundUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost:8989",
            "http://127.0.0.1:8989",
            "http://[::1]:8989",
            "http://192.168.1.42:7878",
            "http://10.0.0.5:32400",
            "http://172.16.0.10:8096",
            "https://192.168.1.10/notify",
            "https://8.8.8.8/hook",
        ],
    )
    def test_allows_valid_http_https_and_lan_urls(self, url):
        assert validate_outbound_url(url, allow_private_lan=True) == url

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "   ",
            "ftp://127.0.0.1:9999/canary",
            "file:///etc/passwd",
            "gopher://127.0.0.1:6379/_INFO",
            "javascript:alert(1)",
            "http:///no-host",
            "http://user:pass@localhost:8989",
            "https://token@192.168.1.10:8989",
            "http://localhost:99999",
            "http://127.0.0.1:8080/\r\nX-Injected: 1",
        ],
    )
    def test_rejects_bad_schemes_credentials_and_malformed_urls(self, url):
        with pytest.raises(URLValidationError):
            validate_outbound_url(url, allow_private_lan=True)

    @pytest.mark.parametrize(
        "url",
        [
            "http://169.254.169.254/latest/meta-data/",
            "http://169.254.0.1/",
            "http://[fe80::1]/",
            "http://[::ffff:169.254.169.254]/latest/meta-data/",
            "http://[::ffff:0.0.0.0]/",
            "http://0.0.0.0/",
            "http://0.1.2.3/",
            "http://[::]/",
            "http://224.0.0.1/",
            "http://[ff02::1]/",
            "http://240.0.0.1/",
            "http://255.255.255.255/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://metadata.google.internal./computeMetadata/v1/",
        ],
    )
    def test_rejects_link_local_unspecified_multicast_reserved_and_metadata(self, url):
        with pytest.raises(URLValidationError):
            validate_outbound_url(url, allow_private_lan=True)

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:8080",
            "http://[::1]:8080",
            "http://[::ffff:127.0.0.1]:8080",
            "http://192.168.1.10:8080",
            "http://10.0.0.1:8080",
            "http://172.16.0.1:8080",
            "http://100.64.0.1:8080",
        ],
    )
    def test_rejects_private_and_loopback_when_allow_private_lan_is_false(self, url):
        with pytest.raises(URLValidationError):
            validate_outbound_url(url, allow_private_lan=False)

    def test_rejects_hostname_resolving_to_link_local_or_mapped_ipv6(self, monkeypatch):
        def fake_getaddrinfo(host, port, type=0):
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:169.254.169.254", port, 0, 0))]

        monkeypatch.setattr(url_validation.socket, "getaddrinfo", fake_getaddrinfo)
        with pytest.raises(URLValidationError):
            validate_outbound_url("http://rebind.example.test/", allow_private_lan=True)

    def test_handles_dns_resolution_failure_cleanly(self, monkeypatch):
        def fail_dns(host, port, type=0):
            raise socket.gaierror(-2, "Name or service not known (internal.corp)")

        monkeypatch.setattr(url_validation.socket, "getaddrinfo", fail_dns)
        with pytest.raises(URLValidationError) as exc_info:
            validate_outbound_url("http://nonexistent.invalid/", allow_private_lan=True)
        assert "internal.corp" not in str(exc_info.value)

    def test_discord_webhook_url_validation(self, monkeypatch):
        monkeypatch.setattr(
            url_validation,
            "_resolve_host",
            lambda host, port: [ipaddress.IPv4Address("162.159.137.232")],
        )
        assert validate_discord_webhook_url("https://discord.com/api/webhooks/123/abc") == (
            "https://discord.com/api/webhooks/123/abc"
        )
        assert validate_discord_webhook_url("https://discordapp.com/api/webhooks/123/abc") == (
            "https://discordapp.com/api/webhooks/123/abc"
        )
        assert validate_discord_webhook_url("https://canary.discord.com/api/webhooks/123/abc") == (
            "https://canary.discord.com/api/webhooks/123/abc"
        )

        for bad in (
            "http://discord.com/api/webhooks/123/abc",
            "https://evil-discord.com/api/webhooks/123/abc",
            "https://discord.com.evil.test/api/webhooks/123/abc",
            "https://127.0.0.1/api/webhooks/123/abc",
            "ftp://discord.com/api/webhooks/123/abc",
        ):
            with pytest.raises(URLValidationError):
                validate_discord_webhook_url(bad)

        # Even if discord.com resolves to a private IP (DNS rebinding), it must be rejected.
        monkeypatch.setattr(
            url_validation,
            "_resolve_host",
            lambda host, port: [ipaddress.IPv4Address("127.0.0.1")],
        )
        with pytest.raises(URLValidationError):
            validate_discord_webhook_url("https://discord.com/api/webhooks/123/abc")


# ------------------------------------------------------------------ integration tests: routers

class TestRouterUrlValidation:
    @pytest.mark.parametrize(
        "endpoint,payload",
        [
            ("/integrations/sonarr/test", {"url": "ftp://127.0.0.1:9999", "api_key": "probe-key"}),
            ("/integrations/sonarr/test", {"url": "http://169.254.169.254/", "api_key": "probe-key"}),
            ("/integrations/sonarr/test", {"url": "http://[::ffff:169.254.169.254]/", "api_key": "probe-key"}),
            ("/integrations/sonarr/test", {"url": "http://0.0.0.0:8989", "api_key": "probe-key"}),
            ("/integrations/radarr/test", {"url": "file:///etc/passwd", "api_key": "probe-key"}),
            ("/integrations/radarr/test", {"url": "http://169.254.169.254/", "api_key": "probe-key"}),
            ("/integrations/plex/test", {"url": "ftp://127.0.0.1:32400", "token": "probe-tok"}),
            ("/integrations/plex/test", {"url": "http://169.254.169.254:32400", "token": "probe-tok"}),
            ("/integrations/jellyfin/test", {"url": "ftp://127.0.0.1:8096", "api_key": "probe-key"}),
            ("/integrations/jellyfin/test", {"url": "http://0.0.0.0:8096", "api_key": "probe-key"}),
            ("/integrations/emby/test", {"url": "file:///etc/hosts", "api_key": "probe-key"}),
            ("/integrations/emby/test", {"url": "http://169.254.169.254:8096", "api_key": "probe-key"}),
        ],
    )
    def test_integration_test_endpoints_return_400_for_invalid_urls(self, monkeypatch, endpoint, payload):
        called = []
        monkeypatch.setattr(httpx.Client, "request", lambda *a, **kw: called.append((a, kw)))
        monkeypatch.setattr(httpx.AsyncClient, "get", lambda *a, **kw: called.append((a, kw)))

        resp = TestClient(app).post(endpoint, json=payload)
        assert resp.status_code == 400
        assert called == []

    def test_sonarr_test_allows_localhost_and_lan_urls(self, monkeypatch):
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {"version": "4.0.0"}
        mock_client = MagicMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        monkeypatch.setattr(sonarr_mod, "get_client", lambda: mock_client)

        client = TestClient(app)
        for ok_url in ("http://localhost:8989", "http://192.168.1.25:8989"):
            resp = client.post("/integrations/sonarr/test", json={"url": ok_url, "api_key": "valid-key"})
            assert resp.status_code == 200
            assert resp.json()["connected"] is True

    @pytest.mark.parametrize(
        "field,bad_url",
        [
            ("notify_webhook_url", "ftp://127.0.0.1:9999/hook"),
            ("notify_webhook_url", "http://169.254.169.254/latest/meta-data/"),
            ("discord_webhook_url", "https://evil.example.com/api/webhooks/1/2"),
            ("discord_webhook_url", "http://169.254.169.254/hook"),
            ("sonarr_url", "file:///etc/passwd"),
            ("radarr_url", "http://0.0.0.0:7878"),
            ("plex_url", "http://[::ffff:169.254.169.254]:32400"),
            ("jellyfin_url", "ftp://192.168.1.5:8096"),
            ("emby_url", "http://user:pass@192.168.1.5:8096"),
        ],
    )
    def test_settings_update_rejects_invalid_urls(self, field, bad_url):
        resp = TestClient(app).post("/api/settings", json={field: bad_url})
        assert resp.status_code == 400

    def test_settings_update_allows_valid_urls_and_clearing(self):
        client = TestClient(app)
        resp = client.post(
            "/api/settings",
            json={
                "sonarr_url": "http://localhost:8989",
                "radarr_url": "http://192.168.1.20:7878",
                "plex_url": "http://plex:32400",
                "jellyfin_url": "http://10.0.0.5:8096",
                "emby_url": "http://172.16.0.5:8096",
                "notify_webhook_url": "http://192.168.1.50:8080/message",
                "discord_webhook_url": "https://discord.com/api/webhooks/12345/secret",
            },
        )
        assert resp.status_code == 200
        # Clearing optional webhook URLs remains allowed.
        resp_clear = client.post(
            "/api/settings",
            json={"notify_webhook_url": "", "discord_webhook_url": ""},
        )
        assert resp_clear.status_code == 200


# ------------------------------------------------------------------ client defense-in-depth tests

class TestOutboundClientDefenseInDepth:
    def test_notify_webhook_sync_blocks_disallowed_url(self, monkeypatch):
        called = []
        monkeypatch.setattr(httpx.Client, "post", lambda *a, **kw: called.append(a))
        assert notify_webhook.send_sync("test", "T", "M", url="http://169.254.169.254/hook") is False
        assert notify_webhook.send_sync("test", "T", "M", url="ftp://127.0.0.1/hook") is False
        assert called == []

    @pytest.mark.asyncio
    async def test_notify_webhook_async_blocks_disallowed_url(self, monkeypatch):
        called = []
        monkeypatch.setattr(httpx.AsyncClient, "post", lambda *a, **kw: called.append(a))
        ok = await notify_webhook.send(
            "test", "T", "M", config={"notify_webhook_url": "http://169.254.169.254/hook"}
        )
        assert ok is False
        assert called == []

    def test_discord_send_embed_sync_blocks_non_discord_and_disallowed_urls(self, monkeypatch):
        called = []
        monkeypatch.setattr(httpx.Client, "post", lambda *a, **kw: called.append(a))
        embed = discord_notifier.build_embed("Title", "Desc")
        assert discord_notifier.send_embed_sync("http://169.254.169.254/hook", embed) is False
        assert discord_notifier.send_embed_sync("https://evil.test/api/webhooks/1/2", embed) is False
        assert called == []

    @pytest.mark.asyncio
    async def test_discord_notifier_async_blocks_non_discord_url(self, monkeypatch):
        called = []
        monkeypatch.setattr(httpx.AsyncClient, "post", lambda *a, **kw: called.append(a))
        notifier = discord_notifier.DiscordNotifier("http://169.254.169.254/hook")
        await notifier.notify("translation_completed", {"message": "done"})
        assert called == []

    @pytest.mark.asyncio
    async def test_sonarr_and_radarr_clients_disable_redirects_and_block_bad_urls(self):
        await sonarr_mod.close_client()
        await radarr_mod.close_client()
        try:
            assert sonarr_mod.get_client().follow_redirects is False
            assert radarr_mod.get_client().follow_redirects is False

            with patch.object(sonarr_mod, "get_client") as mock_s:
                res = await sonarr_mod.test_connection(
                    sonarr_mod.SonarrConfig(base_url="http://169.254.169.254", api_key="k")
                )
                assert res["connected"] is False
                mock_s.assert_not_called()

            with patch.object(radarr_mod, "get_client") as mock_r:
                res = await radarr_mod.test_connection(
                    radarr_mod.RadarrConfig(base_url="ftp://127.0.0.1:7878", api_key="k")
                )
                assert res["connected"] is False
                mock_r.assert_not_called()
        finally:
            await sonarr_mod.close_client()
            await radarr_mod.close_client()

    def test_plex_and_jellyfin_clients_block_bad_urls_without_opening_sockets(self):
        called = []
        transport = httpx.MockTransport(lambda req: called.append(req) or httpx.Response(200))

        plex_client = plex_mod.PlexClient("http://169.254.169.254:32400", "tok", transport=transport)
        assert plex_client.sections() == []
        assert plex_client.last_error
        assert called == []

        jf_client = jellyfin_mod.MediaServerClient("ftp://127.0.0.1:8096", "key", transport=transport)
        assert jf_client.identity() is None
        assert jf_client.last_error
        assert called == []


# ------------------------------------------------------------------ safe transport & DNS rebinding tests

class _RecordingSyncStream(httpcore.NetworkStream):
    def __init__(self, response_bytes: bytes, tls_hostnames: list, written: list):
        self._buf = response_bytes
        self._tls_hostnames = tls_hostnames
        self._written = written

    def read(self, max_bytes: int, timeout=None) -> bytes:
        chunk, self._buf = self._buf[:max_bytes], self._buf[max_bytes:]
        return chunk

    def write(self, buffer: bytes, timeout=None) -> None:
        self._written.append(buffer)

    def close(self) -> None:
        pass

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self._tls_hostnames.append(server_hostname)
        return self


class _RecordingSyncBackend(httpcore.NetworkBackend):
    def __init__(self, response_bytes: bytes = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"):
        self.connect_calls: list = []
        self.tls_hostnames: list = []
        self.written: list = []
        self._response_bytes = response_bytes

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connect_calls.append((host, port))
        return _RecordingSyncStream(self._response_bytes, self.tls_hostnames, self.written)


class _RecordingAsyncStream(httpcore.AsyncNetworkStream):
    def __init__(self, response_bytes: bytes, tls_hostnames: list, written: list):
        self._buf = response_bytes
        self._tls_hostnames = tls_hostnames
        self._written = written

    async def read(self, max_bytes: int, timeout=None) -> bytes:
        chunk, self._buf = self._buf[:max_bytes], self._buf[max_bytes:]
        return chunk

    async def write(self, buffer: bytes, timeout=None) -> None:
        self._written.append(buffer)

    async def aclose(self) -> None:
        pass

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self._tls_hostnames.append(server_hostname)
        return self


class _RecordingAsyncBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, response_bytes: bytes = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"):
        self.connect_calls: list = []
        self.tls_hostnames: list = []
        self.written: list = []
        self._response_bytes = response_bytes

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connect_calls.append((host, port))
        return _RecordingAsyncStream(self._response_bytes, self.tls_hostnames, self.written)


class TestSafeHttpTransportAndDnsRebinding:
    def test_sync_safe_transport_pins_ip_and_preserves_host_and_sni(self, monkeypatch):
        dns_calls = []

        def fake_getaddrinfo(host, port, type=0):
            dns_calls.append((host, port))
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("162.159.137.232", port))]

        monkeypatch.setattr(url_validation.socket, "getaddrinfo", fake_getaddrinfo)
        backend = _RecordingSyncBackend()
        transport = SafeHTTPTransport(
            allow_private_lan=False,
            allowed_hosts=("discord.com",),
            allowed_schemes=("https",),
            network_backend=backend,
        )
        with create_safe_http_client(transport=transport) as client:
            assert client.follow_redirects is False
            resp = client.post("https://discord.com/api/webhooks/123/abc", json={"content": "hi"})

        assert resp.status_code == 200
        assert dns_calls == [("discord.com", 443)]
        assert backend.connect_calls == [("162.159.137.232", 443)]
        assert backend.tls_hostnames == ["discord.com"]
        raw_http = b"".join(backend.written)
        assert b"Host: discord.com\r\n" in raw_http

    @pytest.mark.asyncio
    async def test_async_safe_transport_pins_ip_and_preserves_host_and_sni(self, monkeypatch):
        dns_calls = []

        def fake_getaddrinfo(host, port, type=0):
            dns_calls.append((host, port))
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        monkeypatch.setattr(url_validation.socket, "getaddrinfo", fake_getaddrinfo)
        backend = _RecordingAsyncBackend()
        transport = SafeAsyncHTTPTransport(
            allow_private_lan=True,
            network_backend=backend,
        )
        async with create_safe_async_http_client(transport=transport) as client:
            assert client.follow_redirects is False
            resp = await client.get("https://media.example.test:8443/api/v3/system/status")

        assert resp.status_code == 200
        assert dns_calls == [("media.example.test", 8443)]
        assert backend.connect_calls == [("93.184.216.34", 8443)]
        assert backend.tls_hostnames == ["media.example.test"]
        raw_http = b"".join(backend.written)
        assert b"Host: media.example.test:8443\r\n" in raw_http

    @pytest.mark.parametrize(
        "rebound_ip,family",
        [
            ("169.254.169.254", socket.AF_INET),
            ("::ffff:169.254.169.254", socket.AF_INET6),
            ("fe80::1", socket.AF_INET6),
        ],
    )
    def test_sync_safe_transport_blocks_dns_rebinding(self, monkeypatch, rebound_ip, family):
        # First lookup (pre-flight validate_outbound_url) returns a public IP;
        # connect-time lookup flips to a blocked link-local / IPv4-mapped IPv6 address.
        lookups = iter([
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))],
            [(family, socket.SOCK_STREAM, 6, "", (rebound_ip, 80, 0, 0) if family == socket.AF_INET6 else (rebound_ip, 80))],
        ])
        monkeypatch.setattr(url_validation.socket, "getaddrinfo", lambda host, port, type=0: next(lookups))

        assert validate_outbound_url("http://rebind.test/hook", allow_private_lan=True) == "http://rebind.test/hook"

        backend = _RecordingSyncBackend()
        transport = SafeHTTPTransport(allow_private_lan=True, network_backend=backend)
        with create_safe_http_client(transport=transport) as client:
            with pytest.raises(URLValidationError):
                client.post("http://rebind.test/hook", json={"ping": 1})

        assert backend.connect_calls == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "rebound_ip,family",
        [
            ("169.254.169.254", socket.AF_INET),
            ("::ffff:169.254.169.254", socket.AF_INET6),
            ("fe80::1", socket.AF_INET6),
        ],
    )
    async def test_async_safe_transport_blocks_dns_rebinding(self, monkeypatch, rebound_ip, family):
        lookups = iter([
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))],
            [(family, socket.SOCK_STREAM, 6, "", (rebound_ip, 80, 0, 0) if family == socket.AF_INET6 else (rebound_ip, 80))],
        ])
        monkeypatch.setattr(url_validation.socket, "getaddrinfo", lambda host, port, type=0: next(lookups))

        assert validate_outbound_url("http://rebind.test/api/v3/system/status", allow_private_lan=True) == (
            "http://rebind.test/api/v3/system/status"
        )

        backend = _RecordingAsyncBackend()
        transport = SafeAsyncHTTPTransport(allow_private_lan=True, network_backend=backend)
        async with create_safe_async_http_client(transport=transport) as client:
            with pytest.raises(URLValidationError):
                await client.get("http://rebind.test/api/v3/system/status")

        assert backend.connect_calls == []

    def test_safe_client_factories_enforce_defaults(self):
        with create_safe_http_client() as c_sync:
            assert c_sync.follow_redirects is False
            assert isinstance(c_sync._transport, SafeHTTPTransport)

        with create_safe_discord_http_client() as c_discord:
            assert c_discord.follow_redirects is False
            assert isinstance(c_discord._transport, SafeHTTPTransport)
            with pytest.raises(URLValidationError):
                c_discord.post("http://discord.com/api/webhooks/1/2")
            with pytest.raises(URLValidationError):
                c_discord.post("https://evil.example/api/webhooks/1/2")

        c_async = create_safe_async_http_client()
        assert c_async.follow_redirects is False
        assert isinstance(c_async._transport, SafeAsyncHTTPTransport)

        c_discord_async = create_safe_discord_async_http_client()
        assert c_discord_async.follow_redirects is False
        assert isinstance(c_discord_async._transport, SafeAsyncHTTPTransport)

    def test_endpoints_never_connect_to_rebound_link_local_ip(self, monkeypatch):
        """Regression test for DNS rebinding across test-notification, sonarr/test, and radarr/test."""
        connect_ips: list = []

        def fake_sync_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
            connect_ips.append(host)
            raise httpcore.ConnectError(f"blocked in test: {host}:{port}")

        async def fake_async_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
            connect_ips.append(host)
            raise httpcore.ConnectError(f"blocked in test: {host}:{port}")

        monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", fake_sync_connect)
        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", fake_async_connect)

        # Every call after the first validation lookup flips rebind.test -> 169.254.169.254.
        state = {"count": 0}

        def rebinding_getaddrinfo(host, port, type=0):
            if host == "rebind.test":
                state["count"] += 1
                ip = "93.184.216.34" if state["count"] == 1 else "169.254.169.254"
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        monkeypatch.setattr(socket, "getaddrinfo", rebinding_getaddrinfo)

        client = TestClient(app)

        # Control: direct link-local IP is rejected with 400.
        ctrl = client.post(
            "/api/settings/test-notification",
            json={"url": "http://169.254.169.254:8080/latest/meta-data/"},
        )
        assert ctrl.status_code == 400

        # Rebinding test-notification
        state["count"] = 0
        resp_notify = client.post(
            "/api/settings/test-notification",
            json={"url": "http://rebind.test:8080/latest/meta-data/"},
        )
        assert resp_notify.status_code != 200
        assert "169.254.169.254" not in connect_ips

        # Rebinding sonarr/test
        state["count"] = 0
        resp_sonarr = client.post(
            "/integrations/sonarr/test",
            json={"url": "http://rebind.test:8989", "api_key": "probe-key"},
        )
        assert resp_sonarr.json().get("connected") is False
        assert "169.254.169.254" not in connect_ips

        # Rebinding radarr/test
        state["count"] = 0
        resp_radarr = client.post(
            "/integrations/radarr/test",
            json={"url": "http://rebind.test:7878", "api_key": "probe-key"},
        )
        assert resp_radarr.json().get("connected") is False
        assert "169.254.169.254" not in connect_ips


class _KeepAliveAsyncStream(httpcore.AsyncNetworkStream):
    def __init__(self, response_bytes: bytes, yield_on_read: bool = False):
        self._response_bytes = response_bytes
        self._yield_on_read = yield_on_read
        self._req_buf = bytearray()
        self._resp_buf = bytearray()

    async def read(self, max_bytes: int, timeout=None) -> bytes:
        if self._yield_on_read:
            await asyncio.sleep(0)
        chunk = bytes(self._resp_buf[:max_bytes])
        del self._resp_buf[:max_bytes]
        return chunk

    async def write(self, buffer: bytes, timeout=None) -> None:
        self._req_buf.extend(buffer)
        while b"\r\n\r\n" in self._req_buf:
            idx = self._req_buf.index(b"\r\n\r\n") + 4
            del self._req_buf[:idx]
            self._resp_buf.extend(self._response_bytes)

    async def aclose(self) -> None:
        self._req_buf.clear()
        self._resp_buf.clear()

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self


class _KeepAliveAsyncBackend(httpcore.AsyncNetworkBackend):
    def __init__(
        self,
        response_bytes: bytes = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: keep-alive\r\n\r\n[]",
        yield_on_read: bool = False,
    ):
        self.connect_calls: list = []
        self._response_bytes = response_bytes
        self._yield_on_read = yield_on_read

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connect_calls.append((host, port))
        return _KeepAliveAsyncStream(self._response_bytes, yield_on_read=self._yield_on_read)


class TestArrPooledDnsDelegation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("arr_mod,port", [(sonarr_mod, 8989), (radarr_mod, 7878)])
    async def test_arr_pooled_gets_skip_to_thread_and_resolve_dns_only_on_new_socket(
        self, monkeypatch, arr_mod, port
    ):
        dns_calls = []
        validate_calls = []

        def fake_getaddrinfo(host, p, type=0):
            dns_calls.append((host, p))
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", p))]

        def spy_validate(url, **kwargs):
            validate_calls.append((url, kwargs))
            return validate_outbound_url(url, **kwargs)

        async def forbid_to_thread(*args, **kwargs):
            raise AssertionError("asyncio.to_thread must not be called in _get_with_retry")

        monkeypatch.setattr(url_validation.socket, "getaddrinfo", fake_getaddrinfo)
        monkeypatch.setattr(arr_mod, "validate_outbound_url", spy_validate)
        monkeypatch.setattr(arr_mod.asyncio, "to_thread", forbid_to_thread)

        backend = _KeepAliveAsyncBackend()
        transport = SafeAsyncHTTPTransport(
            allow_private_lan=True,
            limits=arr_mod.HTTPX_LIMITS,
            network_backend=backend,
        )
        await arr_mod.close_client()
        arr_mod._client = create_safe_async_http_client(
            allow_private_lan=True,
            limits=arr_mod.HTTPX_LIMITS,
            timeout=30.0,
            transport=transport,
        )
        try:
            url = f"http://arr.lan.test:{port}/api/v3/system/status"
            for _ in range(10):
                resp = await arr_mod._get_with_retry(url)
                assert resp.status_code == 200

            assert len(validate_calls) == 10
            assert all(kw.get("resolve_dns") is False for _, kw in validate_calls)
            assert backend.connect_calls == [("192.168.1.50", port)]
            assert dns_calls == [("arr.lan.test", port)]
        finally:
            await arr_mod.close_client()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("arr_mod,port", [(sonarr_mod, 8989), (radarr_mod, 7878)])
    async def test_arr_concurrent_pooled_gets_resolve_dns_once_per_opened_socket(
        self, monkeypatch, arr_mod, port
    ):
        dns_calls = []
        validate_calls = []

        def fake_getaddrinfo(host, p, type=0):
            dns_calls.append((host, p))
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", p))]

        def spy_validate(url, **kwargs):
            validate_calls.append((url, kwargs))
            return validate_outbound_url(url, **kwargs)

        async def forbid_to_thread(*args, **kwargs):
            raise AssertionError("asyncio.to_thread must not be called in _get_with_retry")

        monkeypatch.setattr(url_validation.socket, "getaddrinfo", fake_getaddrinfo)
        monkeypatch.setattr(arr_mod, "validate_outbound_url", spy_validate)
        monkeypatch.setattr(arr_mod.asyncio, "to_thread", forbid_to_thread)

        backend = _KeepAliveAsyncBackend(yield_on_read=True)
        transport = SafeAsyncHTTPTransport(
            allow_private_lan=True,
            limits=arr_mod.HTTPX_LIMITS,
            network_backend=backend,
        )
        await arr_mod.close_client()
        arr_mod._client = create_safe_async_http_client(
            allow_private_lan=True,
            limits=arr_mod.HTTPX_LIMITS,
            timeout=30.0,
            transport=transport,
        )
        try:
            url = f"http://arr.lan.test:{port}/api/v3/series"
            sem = asyncio.Semaphore(8)

            async def one_get():
                async with sem:
                    resp = await arr_mod._get_with_retry(url)
                    assert resp.status_code == 200

            await asyncio.gather(*(one_get() for _ in range(32)))

            assert len(validate_calls) == 32
            assert all(kw.get("resolve_dns") is False for _, kw in validate_calls)
            assert 1 <= len(backend.connect_calls) <= 8
            assert len(dns_calls) == len(backend.connect_calls)
        finally:
            await arr_mod.close_client()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("arr_mod,port", [(sonarr_mod, 8989), (radarr_mod, 7878)])
    @pytest.mark.parametrize(
        "rebound_ip,family",
        [
            ("169.254.169.254", socket.AF_INET),
            ("::ffff:169.254.169.254", socket.AF_INET6),
            ("fe80::1", socket.AF_INET6),
        ],
    )
    async def test_arr_get_with_retry_blocks_dns_rebinding_without_retries(
        self, monkeypatch, arr_mod, port, rebound_ip, family
    ):
        dns_calls = []
        close_calls = 0
        orig_close = arr_mod.close_client

        def fake_getaddrinfo(host, p, type=0):
            dns_calls.append((host, p))
            sockaddr = (rebound_ip, p, 0, 0) if family == socket.AF_INET6 else (rebound_ip, p)
            return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]

        async def forbid_to_thread(*args, **kwargs):
            raise AssertionError("asyncio.to_thread must not be called in _get_with_retry")

        async def spy_close_client():
            nonlocal close_calls
            close_calls += 1
            await orig_close()

        monkeypatch.setattr(url_validation.socket, "getaddrinfo", fake_getaddrinfo)
        monkeypatch.setattr(arr_mod.asyncio, "to_thread", forbid_to_thread)

        backend = _KeepAliveAsyncBackend()
        transport = SafeAsyncHTTPTransport(
            allow_private_lan=True,
            limits=arr_mod.HTTPX_LIMITS,
            network_backend=backend,
        )
        await orig_close()
        arr_mod._client = create_safe_async_http_client(
            allow_private_lan=True,
            limits=arr_mod.HTTPX_LIMITS,
            timeout=30.0,
            transport=transport,
        )
        monkeypatch.setattr(arr_mod, "close_client", spy_close_client)
        try:
            url = f"http://rebind.arr.test:{port}/api/v3/system/status"
            with pytest.raises(URLValidationError):
                await arr_mod._get_with_retry(url, max_retries=2)

            assert backend.connect_calls == []
            assert dns_calls == [("rebind.arr.test", port)]
            assert close_calls == 0
        finally:
            await orig_close()

