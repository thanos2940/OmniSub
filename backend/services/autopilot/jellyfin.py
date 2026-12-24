"""Optional Jellyfin / Emby client: notify the media server when subtitles are written.

Nothing here raises to callers; failures are logged and reported as ``False`` / ``None``.
"""

import logging
import threading
from typing import Any, Dict, List, Optional

import httpx

from services.autopilot.plex import _norm, apply_local_to_remote, media_folder
from utils.url_validation import create_safe_http_client, validate_outbound_url

logger = logging.getLogger(__name__)


_POOL_LIMITS = httpx.Limits(
    max_connections=4,
    max_keepalive_connections=2,
    keepalive_expiry=60.0,
)


class MediaServerClient:
    """Client for Jellyfin and Emby (shared Emby-compatible REST API)."""

    def __init__(
        self,
        url: str,
        api_key: str,
        server_name: str = "Jellyfin",
        timeout: float = 10.0,
        transport: Optional[httpx.BaseTransport] = None,
        path_mappings: Optional[List[Dict[str, str]]] = None,
    ):
        self.url = (url or "").rstrip("/")
        self.api_key = api_key or ""
        self.server_name = server_name
        self.timeout = timeout
        self._transport = transport
        self.path_mappings: List[Dict[str, str]] = list(path_mappings or [])
        self.last_error: Optional[str] = None
        self._http_lock = threading.Lock()
        self._http_client: Optional[httpx.Client] = None

    def close(self) -> None:
        """Close the pooled HTTP client, if one has been created."""
        with self._http_lock:
            client, self._http_client = self._http_client, None
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass

    def _get_http_client(self) -> httpx.Client:
        """Return (or lazily create) the pooled HTTP client. Caller must hold ``_http_lock``."""
        base_url = validate_outbound_url(
            self.url,
            allow_private_lan=True,
            resolve_dns=False,
        )
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = create_safe_http_client(
                allow_private_lan=True,
                base_url=base_url,
                timeout=self.timeout,
                limits=_POOL_LIMITS,
                transport=self._transport,
            )
        return self._http_client

    def _request(
        self,
        method: str,
        path: str,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Optional[httpx.Response]:
        headers = {"Accept": "application/json", "X-Emby-Token": self.api_key}
        try:
            with self._http_lock:
                client = self._get_http_client()
                resp = client.request(method, path, json=json_body, headers=headers)
            if resp.status_code >= 400:
                self.last_error = f"{self.server_name} answered HTTP {resp.status_code}"
                logger.warning("%s %s %s failed: HTTP %s", self.server_name, method, path, resp.status_code)
                return None
            self.last_error = None
            return resp
        except Exception as e:
            self.last_error = str(e)
            logger.warning("%s %s %s failed: %s", self.server_name, method, path, e)
            return None

    def identity(self) -> Optional[dict]:
        """``{"name", "version"}`` of the server, or None when it does not answer."""
        resp = self._request("GET", "/System/Info")
        if resp is None:
            return None
        try:
            data = resp.json() or {}
            return {
                "name": data.get("ServerName") or "",
                "version": data.get("Version") or "",
            }
        except Exception as e:
            self.last_error = f"Unexpected answer from {self.server_name}: {e}"
            return None

    def _map_folder(self, path) -> str:
        folder = media_folder(path)
        if self.path_mappings:
            mapped = apply_local_to_remote(folder, self.path_mappings)
            if mapped:
                return mapped
        return folder

    def refresh_paths(self, paths) -> bool:
        """Notify Jellyfin/Emby of modified media folders via ``POST /Library/Media/Updated``."""
        try:
            seen: Dict[str, str] = {}
            for path in paths:
                mapped = self._map_folder(path)
                seen[_norm(mapped)] = mapped
            if not seen:
                return True
            self.last_error = None
            updates = [{"Path": mapped_path, "UpdateType": "Modified"} for mapped_path in seen.values()]
            resp = self._request("POST", "/Library/Media/Updated", json_body={"Updates": updates})
            if resp is None:
                return False
            logger.info("Notified %s of %d updated folder(s).", self.server_name, len(updates))
            return True
        except Exception as e:
            self.last_error = str(e)
            logger.warning("%s refresh failed: %s", self.server_name, e)
            return False

    def refresh_path(self, path) -> bool:
        """Notify Jellyfin/Emby of a single updated file or folder."""
        return self.refresh_paths([path])


def _from_config(cfg: Optional[Dict], prefix: str, server_name: str) -> Optional[MediaServerClient]:
    cfg = cfg or {}
    api_key = (cfg.get(f"{prefix}_api_key") or "").strip()
    if not cfg.get(f"{prefix}_refresh_enabled", False) or not api_key:
        return None
    url = (cfg.get(f"{prefix}_url") or "http://localhost:8096").strip()
    mappings = cfg.get("plex_path_mappings") or cfg.get("arr_path_mappings") or []
    return MediaServerClient(url, api_key, server_name=server_name, path_mappings=mappings)


def jellyfin_from_config(cfg: Optional[Dict]) -> Optional[MediaServerClient]:
    """A Jellyfin client when ``jellyfin_refresh_enabled`` and an API key are set, else None."""
    return _from_config(cfg, "jellyfin", "Jellyfin")


def emby_from_config(cfg: Optional[Dict]) -> Optional[MediaServerClient]:
    """An Emby client when ``emby_refresh_enabled`` and an API key are set, else None."""
    return _from_config(cfg, "emby", "Emby")


def check_connection(
    url: str,
    api_key: str,
    server_name: str = "Jellyfin",
    transport: Optional[httpx.BaseTransport] = None,
) -> Dict[str, Any]:
    """Reach Jellyfin/Emby via ``GET /System/Info`` (blocking)."""
    client = MediaServerClient(
        (url or "http://localhost:8096").strip(),
        (api_key or "").strip(),
        server_name=server_name,
        transport=transport,
    )
    try:
        if not client.api_key:
            return {"connected": False, "name": "", "version": "", "error": f"{server_name} API key not configured"}
        info = client.identity()
        if info is None:
            error = client.last_error or f"Cannot connect to {server_name}"
            if "401" in error or "403" in error:
                error = f"Invalid {server_name} API key"
            return {"connected": False, "name": "", "version": "", "error": error}
        return {"connected": True, **info, "error": None}
    finally:
        client.close()
