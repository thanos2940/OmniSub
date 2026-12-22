"""Optional Plex client: find the library section of a folder and ask Plex to scan it.

Nothing here raises to callers; failures are logged and reported as ``False`` / ``None`` / ``[]``.
"""

import logging
import os
import re
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Dict, List, Optional, Tuple

import httpx

from utils.url_validation import create_safe_http_client, validate_outbound_url

logger = logging.getLogger(__name__)


_FILE_SUFFIXES = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".ts", ".m2ts", ".webm",
                  ".srt", ".ass", ".ssa", ".sub", ".vtt"}


_WINDOWS_STYLE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|//)|\\")


def pure_path(path_str: str):
    """The path in the rules of how it is written, whatever system Omnisub runs on: ``D:\\Media`` and
    ``\\\\server\\share`` are Windows paths (also in a Linux container), ``/media/tv`` is a POSIX path."""
    s = str(path_str)
    return PureWindowsPath(s) if _WINDOWS_STYLE.search(s) else PurePosixPath(s)


def media_folder(path) -> str:
    """The folder a media server should rescan for ``path``: its parent when it names a file."""
    s = str(path)
    p = pure_path(s)
    is_file = p.suffix.lower() in _FILE_SUFFIXES and not os.path.isdir(s)
    return str(p.parent if is_file else p)


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(str(p))).replace("\\", "/").rstrip("/")


def apply_local_to_remote(path_str: str, mappings: List[Dict[str, str]]) -> Optional[str]:
    """Reverse-map a local Omnisub path to a remote/container path using ``{local, remote}`` mappings.

    Picks the longest matching ``local`` prefix. Returns ``None`` when no mapping matches.
    """
    if not path_str or not mappings:
        return None
    norm_path = _norm(path_str)
    best_match = None
    best_len = -1
    for m in mappings:
        local_p = (m.get("local") or "").strip()
        remote_p = (m.get("remote") or "").strip()
        if not local_p or not remote_p:
            continue
        norm_local = _norm(local_p)
        if not norm_local:
            continue
        if norm_path == norm_local or norm_path.startswith(norm_local + "/"):
            if len(norm_local) > best_len:
                best_len = len(norm_local)
                best_match = (local_p, remote_p)
    if best_match is None:
        return None
    local_p, remote_p = best_match
    local_slashes = os.path.normpath(local_p).replace("\\", "/").rstrip("/")
    raw_slashes = os.path.normpath(str(path_str)).replace("\\", "/")
    suffix = raw_slashes[len(local_slashes):].lstrip("/")
    if not suffix:
        return remote_p
    use_backslash = "\\" in remote_p and "/" not in remote_p
    sep = "\\" if use_backslash else "/"
    suffix = suffix.replace("/", "\\") if use_backslash else suffix.replace("\\", "/")
    if remote_p == "/":
        return "/" + suffix
    return remote_p.rstrip("/\\") + sep + suffix


class PlexClient:
    def __init__(self, url: str, token: str, timeout: float = 10.0,
                 transport: Optional[httpx.BaseTransport] = None,
                 path_mappings: Optional[List[Dict[str, str]]] = None):
        self.url = (url or "").rstrip("/")
        self.token = token or ""
        self.timeout = timeout
        self._transport = transport
        self.path_mappings: List[Dict[str, str]] = list(path_mappings or [])
        self.last_error: Optional[str] = None

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Optional[httpx.Response]:
        headers = {"Accept": "application/json", "X-Plex-Token": self.token}
        try:
            base_url = validate_outbound_url(
                self.url,
                allow_private_lan=True,
                resolve_dns=(self._transport is None),
            )
            with create_safe_http_client(
                allow_private_lan=True,
                base_url=base_url,
                timeout=self.timeout,
                transport=self._transport,
            ) as client:
                resp = client.get(path, params=params, headers=headers)
            if resp.status_code >= 400:
                self.last_error = f"Plex answered HTTP {resp.status_code}"
                logger.warning("Plex GET %s failed: HTTP %s", path, resp.status_code)
                return None
            self.last_error = None
            return resp
        except Exception as e:
            self.last_error = str(e)
            logger.warning("Plex GET %s failed: %s", path, e)
            return None

    def sections(self) -> List[dict]:
        """Library sections: ``[{"key", "title", "type", "locations": [path, ...]}]``."""
        resp = self._get("/library/sections")
        if resp is None:
            return []
        try:
            directories = (resp.json().get("MediaContainer") or {}).get("Directory") or []
            out = []
            for d in directories:
                locations = [loc.get("path") for loc in (d.get("Location") or []) if loc.get("path")]
                out.append({"key": str(d.get("key")), "title": d.get("title", ""),
                            "type": d.get("type", ""), "locations": locations})
            return out
        except Exception as e:
            self.last_error = f"Unexpected answer from Plex: {e}"
            logger.warning("Plex sections could not be parsed: %s", e)
            return []

    def section_for(self, path) -> Optional[dict]:
        """The section with the longest location that contains ``path``."""
        target = _norm(path)
        best, best_len = None, -1
        for section in self.sections():
            for loc in section.get("locations", []):
                base = _norm(loc)
                if target == base or target.startswith(base + "/"):
                    if len(base) > best_len:
                        best, best_len = section, len(base)
        return best

    def _resolve_section(self, sections: List[dict], folder: str) -> Tuple[Optional[dict], str]:
        """Match ``folder`` directly against ``sections``, or via ``path_mappings`` if needed."""
        section = _section_of(sections, _norm(folder))
        if section is not None:
            return section, folder
        if self.path_mappings:
            mapped = apply_local_to_remote(folder, self.path_mappings)
            if mapped:
                section = _section_of(sections, _norm(mapped))
                if section is not None:
                    return section, mapped
        return None, folder

    def refresh_path(self, path) -> bool:
        """Ask Plex to scan the folder of ``path`` (a file path or a folder)."""
        try:
            folder = media_folder(path)
            self.last_error = None
            sections = self.sections()
            if not sections and self.last_error:
                return False
            section, target_folder = self._resolve_section(sections, folder)
            if not section:
                if not self.last_error:
                    self.last_error = f"No Plex library contains '{folder}'"
                logger.info("Plex refresh skipped for '%s': %s", folder, self.last_error)
                return False
            resp = self._get(f"/library/sections/{section['key']}/refresh", params={"path": target_folder})
            if resp is None:
                return False
            logger.info("Asked Plex to scan '%s' (library '%s').", target_folder, section.get("title"))
            return True
        except Exception as e:
            self.last_error = str(e)
            logger.warning("Plex refresh failed: %s", e)
            return False

    def refresh_paths(self, paths) -> bool:
        """Scan the folders of ``paths`` with one request per library section.

        One changed folder in a section is scanned by itself; several are scanned through
        their common parent, or the whole section when that parent is its root (or outside
        every library). True when every scan was accepted.
        """
        try:
            folders: Dict[str, str] = {}
            for path in paths:
                folder = media_folder(path)
                folders[_norm(folder)] = folder
            if not folders:
                return True
            self.last_error = None
            sections = self.sections()
            if not sections and self.last_error:
                return False
            by_section: Dict[str, Dict] = {}
            for _norm_key, folder in folders.items():
                section, target_folder = self._resolve_section(sections, folder)
                if section is None:
                    self.last_error = f"No Plex library contains '{folder}'"
                    logger.info("Plex refresh skipped for '%s': %s", folder, self.last_error)
                    continue
                entry = by_section.setdefault(section["key"], {"section": section, "folders": []})
                entry["folders"].append(target_folder)
            all_ok = bool(by_section)
            for entry in by_section.values():
                section, group = entry["section"], entry["folders"]
                target = group[0] if len(group) == 1 else _common_parent_str(group)
                at_root = target is None or any(_norm(target) == _norm(loc) for loc in section["locations"])
                resp = self._get(f"/library/sections/{section['key']}/refresh",
                                 params=None if at_root else {"path": target})
                if resp is None:
                    all_ok = False
                    continue
                logger.info("Asked Plex to scan %s (library '%s').",
                            "the whole library" if at_root else f"'{target}'", section.get("title"))
            return all_ok
        except Exception as e:
            self.last_error = str(e)
            logger.warning("Plex refresh failed: %s", e)
            return False

    def identity(self) -> Optional[dict]:
        """``{"name", "version"}`` of the server, or None when it does not answer."""
        resp = self._get("/")
        if resp is None:
            return None
        try:
            container = resp.json().get("MediaContainer") or {}
            return {"name": container.get("friendlyName") or "", "version": container.get("version") or ""}
        except Exception as e:
            self.last_error = f"Unexpected answer from Plex: {e}"
            return None


def _section_of(sections: List[dict], norm_folder: str) -> Optional[dict]:
    best, best_len = None, -1
    for section in sections:
        for loc in section.get("locations", []):
            base = _norm(loc)
            if norm_folder == base or norm_folder.startswith(base + "/"):
                if len(base) > best_len:
                    best, best_len = section, len(base)
    return best


def _common_parent(folders: List) -> Optional[Any]:
    """The deepest folder containing all of ``folders`` (original spelling of the first), or None."""
    first = folders[0].parts
    depth = len(first)
    for other in folders[1:]:
        parts = other.parts
        depth = min(depth, len(parts))
        for i in range(depth):
            if os.path.normcase(first[i]) != os.path.normcase(parts[i]):
                depth = i
                break
    return type(folders[0])(*first[:depth]) if depth else None


def _common_parent_str(folders: List[str]) -> Optional[str]:
    """The deepest folder containing all of ``folders``, preserving POSIX vs Windows style."""
    if not folders:
        return None
    if folders[0].startswith("/") and not folders[0].startswith("//"):
        split_all = [f.rstrip("/").split("/") for f in folders]
        first = split_all[0]
        depth = len(first)
        for other in split_all[1:]:
            depth = min(depth, len(other))
            for i in range(depth):
                if first[i] != other[i]:
                    depth = i
                    break
        if depth <= 1:
            return "/" if first and first[0] == "" else None
        return "/".join(first[:depth])
    parent = _common_parent([pure_path(f) for f in folders])
    return str(parent) if parent is not None else None


def plex_from_config(cfg: Optional[Dict]) -> Optional[PlexClient]:
    """A client when ``plex_refresh_enabled`` and a token are set, else None."""
    cfg = cfg or {}
    token = (cfg.get("plex_token") or "").strip()
    if not cfg.get("plex_refresh_enabled", False) or not token:
        return None
    mappings = cfg.get("plex_path_mappings") or cfg.get("arr_path_mappings") or []
    return PlexClient(
        (cfg.get("plex_url") or "http://localhost:32400").strip(),
        token,
        path_mappings=mappings,
    )


def check_connection(url: str, token: str, transport: Optional[httpx.BaseTransport] = None) -> Dict[str, Any]:
    """Reach Plex and list its libraries (blocking).

    Returns ``{connected, name, version, sections: [{key, title, type, locations}], error}`` in
    the shape of the Sonarr/Radarr tests.
    """
    client = PlexClient((url or "http://localhost:32400").strip(), (token or "").strip(), transport=transport)
    if not client.token:
        return {"connected": False, "name": "", "version": "", "sections": [], "error": "Plex token not configured"}
    info = client.identity()
    if info is None:
        error = client.last_error or "Cannot connect to Plex"
        if "401" in error:
            error = "Invalid Plex token"
        return {"connected": False, "name": "", "version": "", "sections": [], "error": error}
    sections = client.sections()
    return {"connected": True, **info, "sections": sections, "error": client.last_error}
