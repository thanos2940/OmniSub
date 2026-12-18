"""Unit and integration tests for centralized outbound URL validation (SSRF protection)."""

import ipaddress
import socket
from unittest.mock import AsyncMock, MagicMock, patch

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
    URLValidationError,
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
        monkeypatch.setattr(notify_webhook.httpx, "post", lambda *a, **kw: called.append(a))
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
        monkeypatch.setattr(discord_notifier.httpx, "post", lambda *a, **kw: called.append(a))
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
