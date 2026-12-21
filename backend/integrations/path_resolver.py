"""
PathResolver — Standalone path translation utility.

Converts remote/*arr paths to local Omnisub-accessible paths using
a list of {remote, local} prefix mappings. Critical for LAN deployments
where Sonarr/Radarr run on a different machine.
"""

import os
import re
import socket
import time
from typing import List, Dict, Optional, Any, Tuple


class PathResolver:
    """Translate remote media paths to locally-accessible paths."""

    def __init__(self, mappings: List[Dict[str, str]] = None, root_cache_ttl: float = 30.0):
        self.mappings = mappings or []
        self._hostname_lower: Optional[str] = None
        self._root_cache_ttl = root_cache_ttl
        self._root_reachability_cache: Dict[str, Tuple[bool, float]] = {}

    def clear_cache(self) -> None:
        """Clear cached UNC share root and drive root reachability entries."""
        self._root_reachability_cache.clear()

    def _get_hostname_lower(self) -> str:
        """Return cached lowercase local hostname, resolving once per instance."""
        if self._hostname_lower is None:
            try:
                self._hostname_lower = socket.gethostname().lower()
            except Exception:
                self._hostname_lower = ""
        return self._hostname_lower

    @staticmethod
    def _extract_root(path_str: str) -> Optional[Tuple[str, str]]:
        """Extract (root_path, cache_key) for a UNC share or Windows drive path."""
        if not path_str:
            return None
        unc_m = re.match(r"^(\\\\|//)([^\\/]+)[\\/]([^\\/]+)", path_str)
        if unc_m:
            prefix, server, share = unc_m.group(1), unc_m.group(2), unc_m.group(3)
            sep = "\\" if prefix == "\\\\" else "/"
            root_path = f"{prefix}{server}{sep}{share}"
            cache_key = f"unc:{server.lower()}/{share.lower()}"
            return root_path, cache_key
        drive_m = re.match(r"^([a-zA-Z]):(?:[\\/]|$)", path_str)
        if drive_m:
            drive = drive_m.group(1).upper()
            return f"{drive}:\\", f"drive:{drive}"
        return None

    def _get_cached_root_reachability(self, cache_key: str) -> Optional[bool]:
        if self._root_cache_ttl <= 0:
            return None
        cached = self._root_reachability_cache.get(cache_key)
        if cached is not None:
            reachable, ts = cached
            if time.monotonic() - ts < self._root_cache_ttl:
                return reachable
        return None

    def _set_cached_root_reachability(self, cache_key: str, reachable: bool) -> None:
        if self._root_cache_ttl > 0:
            self._root_reachability_cache[cache_key] = (reachable, time.monotonic())

    def _is_root_reachable(self, root_path: str, cache_key: str, *, use_cache: bool = True) -> bool:
        """Check whether a UNC share root or drive root exists, with optional TTL caching."""
        if use_cache:
            cached = self._get_cached_root_reachability(cache_key)
            if cached is not None:
                return cached
        try:
            reachable = os.path.exists(root_path)
        except OSError:
            reachable = False
        if use_cache:
            self._set_cached_root_reachability(cache_key, reachable)
        return reachable

    def _path_exists(self, path_str: str) -> bool:
        """Check path existence, short-circuiting via cached UNC/drive root reachability."""
        root_info = self._extract_root(path_str)
        if root_info is not None:
            root_path, cache_key = root_info
            if not self._is_root_reachable(root_path, cache_key):
                return False
        try:
            return os.path.exists(path_str)
        except OSError:
            return False

    def _try_unc_local_fallback(self, path_str: str) -> Optional[str]:
        """Attempt automatic dual UNC <-> Local Drive resolution."""
        if not path_str:
            return None

        # Pattern A (UNC single-letter drive share -> Local drive):
        # Matches: \\server\e\... or //server/e/...
        unc_m = re.match(r"^(?:\\\\|//)([^\\/]+)[\\/]([a-zA-Z])(?:\$(?:[\\/](.*))?|[\\/](.*)|$)", path_str)
        if unc_m:
            server = unc_m.group(1)
            drive = unc_m.group(2).upper()
            rest = unc_m.group(3) if unc_m.group(3) is not None else (unc_m.group(4) or "")
            rest_clean = rest.replace("/", "\\").lstrip("\\")
            candidate = f"{drive}:\\{rest_clean}" if rest_clean else f"{drive}:\\"

            try:
                candidate_exists = os.path.exists(candidate)
            except OSError:
                candidate_exists = False

            is_server_host = self._get_hostname_lower() == server.lower()

            if candidate_exists or is_server_host:
                return candidate

            # A file not written yet (an export target) maps to the local drive only when
            # its folder is there and the share is not: the drive letter alone could be an
            # unrelated disk of this machine.
            try:
                folder_exists = os.path.isdir(os.path.dirname(candidate))
                if folder_exists and not self._path_exists(path_str):
                    return candidate
            except OSError:
                pass

        # Pattern B (Local drive -> UNC share from configured mappings):
        # Matches: E:\... or E:/...
        local_m = re.match(r"^([a-zA-Z]):[\\/](.*)$", path_str)
        if local_m:
            drive_letter = local_m.group(1).lower()
            rest = local_m.group(2).replace("/", "\\").lstrip("\\")

            local_exists = self._path_exists(path_str)

            if not local_exists:
                for m in self.mappings:
                    for key in ("remote", "local"):
                        prefix = m.get(key, "")
                        unc_match = re.match(r"^(?:\\\\|//)([^\\/]+)[\\/]([a-zA-Z])(?:\$(?:[\\/].*)?|[\\/].*|$)", prefix)
                        if unc_match:
                            srv = unc_match.group(1)
                            for d_cand in (drive_letter, drive_letter.upper()):
                                share_root = f"\\\\{srv}\\{d_cand}"
                                cache_key = f"unc:{srv.lower()}/{d_cand.lower()}"
                                if self._is_root_reachable(share_root, cache_key):
                                    return f"{share_root}\\{rest}" if rest else share_root

        return None

    def _apply_prefix_mapping(self, remote_path: str) -> Optional[str]:
        """Apply explicit remote->local prefix mappings without any filesystem I/O."""
        for mapping in self.mappings:
            remote_prefix = mapping.get("remote", "")
            local_prefix = mapping.get("local", "")
            if not remote_prefix or not local_prefix:
                continue

            # Normalize to forward slashes for comparison
            norm_path = remote_path.replace("\\", "/").lower()
            norm_remote = remote_prefix.replace("\\", "/").lower().rstrip("/")

            if norm_path == norm_remote or norm_path.startswith(norm_remote + "/"):
                suffix = remote_path[len(norm_remote):]

                has_local_sep = local_prefix.endswith("/") or local_prefix.endswith("\\")
                has_suffix_sep = suffix.startswith("/") or suffix.startswith("\\")

                if not suffix:
                    translated = local_prefix
                elif not has_local_sep and not has_suffix_sep:
                    sep = "\\" if "\\" in local_prefix or (os.name == "nt" and "/" not in local_prefix) else "/"
                    translated = local_prefix + sep + suffix
                else:
                    translated = local_prefix + suffix

                if "\\" in local_prefix or (os.name == "nt" and "/" not in local_prefix):
                    translated = translated.replace("/", "\\")
                else:
                    translated = translated.replace("\\", "/")

                return translated
        return None

    def map_prefix(self, remote_path: str) -> str:
        """Apply explicit prefix mappings without performing any filesystem calls."""
        if not remote_path:
            return ""
        mapped = self._apply_prefix_mapping(remote_path)
        return mapped if mapped is not None else remote_path

    def resolve(self, remote_path: str) -> str:
        """Apply explicit mappings first with fallback to dual UNC/Local Drive resolution."""
        if not remote_path:
            return ""

        mapped_path = self._apply_prefix_mapping(remote_path)

        if mapped_path is not None:
            if self._path_exists(mapped_path):
                return mapped_path

            # Fallback if mapped path does not exist on disk
            fallback = self._try_unc_local_fallback(mapped_path)
            if fallback and self._path_exists(fallback):
                return fallback

            fallback_remote = self._try_unc_local_fallback(remote_path)
            if fallback_remote and self._path_exists(fallback_remote):
                return fallback_remote

            return mapped_path

        # If no explicit mapping matched, try UNC/local fallback on remote_path
        fallback = self._try_unc_local_fallback(remote_path)
        if fallback:
            return fallback

        return remote_path

    def validate_mappings(self) -> Dict[str, Any]:
        """Validate configured mappings and check UNC <-> Local Drive auto-resolution health."""
        hostname = socket.gethostname()
        mapping_statuses = []
        for m in self.mappings:
            remote = m.get("remote", "")
            local = m.get("local", "")
            reachable = self.is_reachable(local, use_cache=False)
            mapping_statuses.append({
                "remote": remote,
                "local": local,
                "reachable": reachable,
            })

        drives_detected = []
        if os.name == "nt":
            for char in "CDEFGHIJKLMNOPQRSTUVWXYZ":
                drive_path = f"{char}:\\"
                try:
                    if os.path.exists(drive_path):
                        drives_detected.append(drive_path)
                except OSError:
                    pass

        unc_auto_status = {
            "active": True,
            "hostname": hostname,
            "drives_detected": drives_detected,
            "status": "healthy",
        }

        all_reachable = all(ms["reachable"] for ms in mapping_statuses) if mapping_statuses else True

        return {
            "valid": all_reachable,
            "mappings": mapping_statuses,
            "unc_auto_resolution": unc_auto_status,
        }

    def is_reachable(self, path: str, *, use_cache: bool = True) -> bool:
        """Quick check — path exists, its parent is accessible, or root UNC share/drive is reachable."""
        if not path:
            return False
        try:
            from pathlib import Path
            p = Path(path)
            # Windows UNC network share path (e.g. \\server\share\...)
            if str(p).startswith("\\\\"):
                parts = p.parts
                if parts:
                    root_info = self._extract_root(str(p))
                    cache_key = root_info[1] if root_info else None
                    if use_cache and cache_key:
                        cached = self._get_cached_root_reachability(cache_key)
                        if cached is not None:
                            return cached
                    reachable = Path(parts[0]).exists()
                    if use_cache and cache_key:
                        self._set_cached_root_reachability(cache_key, reachable)
                    return reachable
                return False
            # Standard existence check for local path or immediate parent
            if p.exists() or p.parent.exists():
                return True
            # Windows drive letter paths (e.g. Z:\media\...) - test drive root directly
            if p.drive and p.parts:
                cache_key = f"drive:{p.drive.rstrip(':').upper()}"
                if use_cache:
                    cached = self._get_cached_root_reachability(cache_key)
                    if cached is not None:
                        return cached
                reachable = Path(p.parts[0]).exists()
                if use_cache:
                    self._set_cached_root_reachability(cache_key, reachable)
                return reachable
            return False
        except OSError:
            return False

    def find_media_file(self, media_path: str, episode_name: str = None) -> str:
        """Resolve remote media_path, verifying existence or discovering renamed/upgraded files.

        If the file at the resolved path does not exist, but its parent directory exists,
        searches the parent directory for a video file matching episode_name.
        Returns the resolved file path string if found, or None.
        """
        if not media_path:
            return None

        resolved = self.resolve(media_path)
        from pathlib import Path
        try:
            p = Path(resolved)
            if p.exists() and p.is_file():
                return str(p)

            # If direct path doesn't exist, check parent directory for upgraded/renamed release matching episode
            if episode_name and p.parent.exists():
                import re
                video_exts = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov"}
                pattern = rf"(?i)(?:\b|_){re.escape(episode_name)}(?:\b|_)"
                for f in p.parent.iterdir():
                    if f.is_file() and f.suffix.lower() in video_exts:
                        if re.search(pattern, f.name) or episode_name.lower() in f.name.lower():
                            return str(f)
        except OSError:
            pass

        return None

