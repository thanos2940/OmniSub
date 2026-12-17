"""Jellyfin and Emby library refresh, connection tests, secret masking, and refresher fan-out."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from main import app
from routers.settings import SECRET_SENTINEL
from services.autopilot import jellyfin as jf_module
from services.autopilot.jellyfin import (
    MediaServerClient,
    check_connection,
    emby_from_config,
    jellyfin_from_config,
)
from services.plex_refresh import PlexRefresher
from utils import storage


def media_server_transport(requests, status=200, name="MyJellyfin", version="10.9.11"):
    def handler(request: httpx.Request):
        requests.append(request)
        if status != 200:
            return httpx.Response(status)
        if request.url.path == "/System/Info":
            return httpx.Response(200, json={"ServerName": name, "Version": version})
        if request.url.path == "/Library/Media/Updated":
            return httpx.Response(204)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


class TestMediaServerClient:
    def test_refresh_paths_sends_updates_with_emby_token_and_deduplicates(self):
        reqs = []
        client = MediaServerClient(
            "http://jellyfin:8096",
            "secret-key",
            server_name="Jellyfin",
            transport=media_server_transport(reqs),
        )
        ok = client.refresh_paths([
            "D:\\Media\\TV\\Show\\S01\\a.el.srt",
            "D:\\Media\\TV\\Show\\S01\\b.el.srt",
            "D:\\Media\\TV\\Show\\S02\\c.el.srt",
        ])
        assert ok is True
        assert len(reqs) == 1
        req = reqs[0]
        assert req.method == "POST"
        assert req.url.path == "/Library/Media/Updated"
        assert req.headers["X-Emby-Token"] == "secret-key"
        body = json.loads(req.content)
        assert body == {
            "Updates": [
                {"Path": "D:\\Media\\TV\\Show\\S01", "UpdateType": "Modified"},
                {"Path": "D:\\Media\\TV\\Show\\S02", "UpdateType": "Modified"},
            ]
        }

    def test_refresh_paths_applies_path_mappings(self):
        reqs = []
        client = MediaServerClient(
            "http://emby:8096",
            "emby-key",
            server_name="Emby",
            transport=media_server_transport(reqs),
            path_mappings=[{"remote": "/media/tv", "local": "D:\\Media\\TV"}],
        )
        ok = client.refresh_path("D:\\Media\\TV\\Show\\S01\\ep.el.srt")
        assert ok is True
        body = json.loads(reqs[0].content)
        assert body == {"Updates": [{"Path": "/media/tv/Show/S01", "UpdateType": "Modified"}]}

    def test_http_error_returns_false_and_sets_last_error(self):
        reqs = []
        client = MediaServerClient(
            "http://jellyfin:8096",
            "bad",
            server_name="Jellyfin",
            transport=media_server_transport(reqs, status=500),
        )
        assert client.refresh_path("D:\\Media\\TV\\a.el.srt") is False
        assert "500" in client.last_error

    def test_from_config_helpers(self):
        assert jellyfin_from_config({}) is None
        assert emby_from_config({"emby_refresh_enabled": True}) is None

        jf = jellyfin_from_config({
            "jellyfin_refresh_enabled": True,
            "jellyfin_url": "http://jf:8096",
            "jellyfin_api_key": "jf-key",
            "arr_path_mappings": [{"remote": "/tv", "local": "D:\\TV"}],
        })
        assert jf is not None and jf.server_name == "Jellyfin"
        assert jf.path_mappings == [{"remote": "/tv", "local": "D:\\TV"}]

        em = emby_from_config({
            "emby_refresh_enabled": True,
            "emby_url": "http://em:8096",
            "emby_api_key": "em-key",
            "plex_path_mappings": [{"remote": "/em/tv", "local": "D:\\TV"}],
        })
        assert em is not None and em.server_name == "Emby"
        assert em.path_mappings == [{"remote": "/em/tv", "local": "D:\\TV"}]


class TestRefresherMultiServer:
    def test_flushes_jellyfin_and_emby_without_plex(self, monkeypatch):
        jf_reqs = []
        em_reqs = []
        monkeypatch.setattr(
            jf_module,
            "jellyfin_from_config",
            lambda cfg: MediaServerClient("http://jf:8096", "k1", "Jellyfin", transport=media_server_transport(jf_reqs))
            if cfg.get("jellyfin_refresh_enabled") else None,
        )
        monkeypatch.setattr(
            jf_module,
            "emby_from_config",
            lambda cfg: MediaServerClient("http://em:8096", "k2", "Emby", transport=media_server_transport(em_reqs))
            if cfg.get("emby_refresh_enabled") else None,
        )

        cfg = {"jellyfin_refresh_enabled": True, "emby_refresh_enabled": True}
        refresher = PlexRefresher(delay=3600, config_provider=lambda: cfg)
        assert refresher.request("D:\\Media\\TV\\Show\\a.el.srt") is True
        refresher.flush()
        assert len(jf_reqs) == 1 and len(em_reqs) == 1
        assert refresher.state == {"ok": True, "error": None}


@pytest.fixture
def media_server_http(monkeypatch):
    import ipaddress
    from utils import url_validation

    monkeypatch.setattr(url_validation, "_resolve_host", lambda host, port: [ipaddress.IPv4Address("192.168.1.60")])
    state = type("State", (), {"requests": [], "status": 200})()
    real = jf_module.MediaServerClient
    monkeypatch.setattr(
        jf_module,
        "MediaServerClient",
        lambda url, api_key, server_name="Jellyfin", **kw: real(
            url, api_key, server_name=server_name, transport=media_server_transport(state.requests, state.status)
        ),
    )
    return state


class TestConnectionEndpoints:
    def test_check_connection_success_and_auth_error(self, media_server_http):
        res = check_connection("http://jf:8096", "tok", server_name="Jellyfin")
        assert res == {"connected": True, "name": "MyJellyfin", "version": "10.9.11", "error": None}
        assert media_server_http.requests[0].headers["X-Emby-Token"] == "tok"

        media_server_http.status = 401
        res = check_connection("http://em:8096", "bad", server_name="Emby")
        assert res["connected"] is False and res["error"] == "Invalid Emby API key"

    def test_jellyfin_and_emby_endpoints_and_ssrf_guard(self, media_server_http):
        storage.save_global_config({
            "jellyfin_url": "http://saved-jf:8096",
            "jellyfin_api_key": "saved-jf-key",
            "emby_url": "http://saved-em:8096",
            "emby_api_key": "saved-em-key",
        })
        client = TestClient(app)

        # Uses saved key with sentinel on same URL
        r1 = client.post("/integrations/jellyfin/test", json={"url": "http://saved-jf:8096", "api_key": SECRET_SENTINEL})
        assert r1.status_code == 200 and r1.json()["connected"] is True
        assert media_server_http.requests[-1].headers["X-Emby-Token"] == "saved-jf-key"

        # Different URL without new key is rejected (SSRF secret guard)
        r2 = client.post("/integrations/emby/test", json={"url": "http://attacker:8096", "api_key": SECRET_SENTINEL})
        assert r2.status_code == 400

        # Explicit URL + key works
        r3 = client.post("/integrations/emby/test", json={"url": "http://other-em:8096", "api_key": "typed-key"})
        assert r3.status_code == 200 and r3.json()["success"] is True
        assert media_server_http.requests[-1].headers["X-Emby-Token"] == "typed-key"

    def test_settings_masks_jellyfin_and_emby_api_keys(self):
        storage.save_global_config({
            "jellyfin_api_key": "jf-secret",
            "emby_api_key": "em-secret",
        })
        body = TestClient(app).get("/api/settings").json()
        assert body["jellyfin_api_key"] == SECRET_SENTINEL
        assert body["emby_api_key"] == SECRET_SENTINEL
        assert body["secrets_set"]["jellyfin_api_key"] is True
        assert body["secrets_set"]["emby_api_key"] is True
