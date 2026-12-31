"""Backup and Migration Service for Omnisub.

Handles creating and importing portable migration bundles (.zip) between
server instances (e.g. migrating from a Windows workstation to a dedicated server).
Supports:
  - Online consistent SQLite backups (WAL-safe without locking live server)
  - SHA-256 integrity verification
  - Compact (without original media/subtitles) vs Full export modes
  - UNC-to-local path normalization and custom path prefix remapping
  - Atomic restoration with safety pre-import backups
"""

import hashlib
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import stat
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Set, Tuple

from utils import paths

logger = logging.getLogger(__name__)

# Known SQLite database file names relative to DATA_DIR (canonical allowlist)
KNOWN_DB_NAMES = (
    "omnisub.db",
    "autopilot.db",
    "subtitle_ownership.db",
    "data/on_demand.db",
)

# Known top-level configuration / state files
CONFIG_FILES = (
    "config.json",
    "rate_limiter_state.json",
    "release_version.json",
    "agent_runner.json",     # the agent runner's engine, models, lanes and fallbacks
    "library_audit.json",
)

_ALLOWED_CONFIG_FILES = frozenset(CONFIG_FILES)
_ALLOWED_DB_RELS = frozenset(PurePosixPath(name.replace("\\", "/")).as_posix() for name in KNOWN_DB_NAMES)
_ALLOWED_SUBTREE_PREFIXES = ("projects", "translation_memory")
_ALLOWED_PROJECT_EXTENSIONS = frozenset({
    ".json",
    ".srt",
    ".ass",
    ".ssa",
    ".vtt",
    ".sub",
    ".smi",
    ".idx",
    ".txt",
    ".log",
    ".bak",
})
# Program and script types (and files with no extension, as Unix executables are): a bundle carrying
# one of these in projects/ is refused outright. Any other unknown type there is skipped
# (see _SkippedProjectFile).
_REFUSED_PROJECT_EXTENSIONS = frozenset({
    ".exe", ".dll", ".com", ".scr", ".msi", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jar",
    ".sh", ".py", ".pyc", ".so", ".dylib", ".app", ".lnk",
})
_DISALLOWED_LEAF_SUFFIXES = ("-wal", "-shm", "-journal", ".pre_import.bak")
_DRIVE_PREFIX_RE = re.compile(r"^[a-zA-Z]:")


class _SkippedProjectFile(ValueError):
    """A safe ``projects/`` entry with a file type Omnisub does not restore: left out, not fatal.

    A project folder can hold files Omnisub never wrote (a leftover ``*.json.tmpXXXX`` from an
    interrupted save, something the user dropped there). Refusing the whole bundle for one such file
    would make a good backup impossible to restore, so the import skips it with a warning instead.
    """


def _validate_bundle_member(member: str) -> str:
    """Normalize and validate a manifest member path against the canonical backup allowlist.

    Allowed targets:
      - Exact matches in ``CONFIG_FILES``
      - ``databases/<rel>`` where ``<rel>`` is in ``KNOWN_DB_NAMES``
      - Relative files under ``projects/`` with an allowed OmniSub data/subtitle extension
      - Relative files under ``translation_memory/`` (including LanceDB dataset files)
    """
    if not isinstance(member, str) or not member:
        raise ValueError("Migration bundle contains an empty or non-string member path")
    if "\x00" in member or "\\" in member:
        raise ValueError(f"Invalid path separator or character in bundle entry: {member!r}")
    if member.startswith("/") or member.endswith("/") or _DRIVE_PREFIX_RE.match(member):
        raise ValueError(f"Absolute or drive-qualified path not allowed in bundle entry: {member!r}")

    parts = member.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Invalid path segment in bundle entry: {member!r}")

    normalized = PurePosixPath(*parts).as_posix()
    if parts[-1].lower().endswith(_DISALLOWED_LEAF_SUFFIXES):
        raise ValueError(f"Disallowed sidecar or backup filename in bundle entry: {member!r}")

    if normalized in _ALLOWED_CONFIG_FILES:
        return normalized

    if parts[0] == "databases":
        db_rel = PurePosixPath(*parts[1:]).as_posix() if len(parts) > 1 else ""
        if db_rel in _ALLOWED_DB_RELS:
            return normalized
        raise ValueError(f"Unknown database path in migration bundle: {member!r}")

    if parts[0] == "projects" and len(parts) >= 2:
        suffix = PurePosixPath(parts[-1]).suffix.lower()
        if not suffix or suffix in _REFUSED_PROJECT_EXTENSIONS:  # no extension: a Unix executable
            raise ValueError(f"Disallowed file extension in projects/ bundle entry: {member!r}")
        if suffix not in _ALLOWED_PROJECT_EXTENSIONS:
            raise _SkippedProjectFile(f"Unrecognized file type in projects/ bundle entry: {member!r}")
        return normalized

    if parts[0] == "translation_memory" and len(parts) >= 2:
        return normalized

    raise ValueError(f"Path outside backup allowlist in migration bundle: {member!r}")


def _validate_zip_entry_info(info: zipfile.ZipInfo, member: str) -> None:
    """Reject directory and symlink entries inside migration bundles."""
    if info.is_dir():
        raise ValueError(f"Directory entry is not allowed in migration bundle: {member!r}")
    if stat.S_ISLNK(info.external_attr >> 16):
        raise ValueError(f"Symlink entry is not allowed in migration bundle: {member!r}")

# Import limits. Bundles are legitimately multi-GB, so the upload itself is not capped; what is
# capped is what a hostile archive could make us read into memory or write to disk.
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_BUNDLE_MEMBERS = 2_000_000
MAX_EXPANSION_RATIO = 200                 # uncompressed total vs the zip's size on disk
FREE_SPACE_MARGIN_BYTES = 512 * 1024 * 1024

# config.json keys that belong to the server receiving a bundle, never to the bundle: who may log
# in, how it is reached, and its translation pause switch (held on during the import).
TARGET_ONLY_CONFIG_KEYS = (
    "auth_enabled",
    "auth_username",
    "auth_password_hash",
    "auth_local_bypass",
    "api_key",
    "url_base",
    "trusted_proxies",
    "cors_allow_origins",
    "queue_worker_paused",
)


_STREAM_CHUNK_SIZE = 65536


def _compute_sha256_and_size(path: Path) -> Tuple[str, int]:
    """Compute sha256 hexdigest and size in bytes for a file on disk."""
    hasher = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(_STREAM_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
            size += len(chunk)
    return hasher.hexdigest(), size


def _sqlite_copy(src_conn: sqlite3.Connection, dst_path: Path) -> None:
    """Copy a database through SQLite's backup API (WAL-aware), closing the source connection."""
    try:
        dst_conn = sqlite3.connect(str(dst_path), timeout=30.0)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _backup_sqlite_db(src_path: Path, dst_temp_path: Path) -> None:
    """Safely snapshot a live SQLite database including WAL state using sqlite3 backup API."""
    dst_temp_path.parent.mkdir(parents=True, exist_ok=True)
    src = src_path.resolve()
    try:
        _sqlite_copy(sqlite3.connect(f"{src.as_uri()}?mode=ro", uri=True, timeout=30.0), dst_temp_path)
    except sqlite3.Error:
        # A read-only connection cannot open a WAL database whose -shm file is missing.
        _sqlite_copy(sqlite3.connect(str(src), timeout=30.0), dst_temp_path)


def _find_databases(data_dir: Path) -> List[Path]:
    """Find canonical database files in data_dir."""
    found: List[Path] = []
    seen_resolved: Set[Path] = set()

    for rel_name in KNOWN_DB_NAMES:
        candidate = data_dir / rel_name
        if candidate.is_file() and candidate.resolve() not in seen_resolved:
            found.append(candidate)
            seen_resolved.add(candidate.resolve())

    return found


def normalize_path_for_local_server(
    path_str: str,
    remap_unc_to_local: bool = True,
    path_replacements: Optional[List[Dict[str, str]]] = None,
) -> str:
    r"""Normalize a path for the local server.

    1. Applies explicit prefix replacements ([{"from": old, "to": new}]) case-insensitively.
    2. If remap_unc_to_local is True, converts \\<server>\<drive>\<rest> -> <DRIVE>:\<rest>.
    """
    if not path_str or not isinstance(path_str, str):
        return path_str

    result = path_str

    # 1. Apply explicit path replacements
    if path_replacements:
        norm_result = result.replace("/", "\\")
        for rep in path_replacements:
            old_pfx = rep.get("from") or ""
            new_pfx = rep.get("to") or ""
            if not old_pfx:
                continue

            norm_old = old_pfx.replace("/", "\\").rstrip("\\")
            if norm_result.lower() == norm_old.lower():
                result = new_pfx
                norm_result = result.replace("/", "\\")
                break
            elif norm_result.lower().startswith(norm_old.lower() + "\\"):
                suffix = norm_result[len(norm_old) + 1:]
                sep = "\\" if ("\\" in new_pfx or ":" in new_pfx or "/" not in new_pfx) else "/"
                if new_pfx.endswith(("\\", "/")):
                    result = f"{new_pfx}{suffix}"
                else:
                    result = f"{new_pfx}{sep}{suffix}"
                norm_result = result.replace("/", "\\")
                break

    # 2. Remap UNC share drive to local drive letter if requested
    if remap_unc_to_local:
        # Matches: \\server\e\rest, //server/e/rest, \\server\e$\rest, etc.
        unc_pattern = re.compile(r'^[\\/]{2}([^\\/]+)[\\/]([a-zA-Z])\$?(?:[\\/](.*))?$')
        m = unc_pattern.match(result)
        if m:
            drive_letter = m.group(2).upper()
            rest = m.group(3) or ""
            rest_clean = rest.replace("/", "\\")
            if rest_clean:
                result = f"{drive_letter}:\\{rest_clean}"
            else:
                result = f"{drive_letter}:\\"

    return result


def _scan_projects(projects_dir: Path) -> Tuple[int, int, List[Tuple[Path, bool]]]:
    """Walk projects/ once, returning (project_count, episode_count, files).

    Counts direct project folders and ``<project>/episodes/<episode>`` subfolders while
    pruning ``agent_workspace`` directories and excluding ``*.bak`` files. Each entry in
    ``files`` is ``(path, is_source_subtitle)`` where ``is_source_subtitle`` marks an
    episode's ``original.*`` / ``original_backup.*``, which a compact bundle leaves out.
    """
    project_count = 0
    episode_count = 0
    collected: List[Tuple[Path, bool]] = []
    for root, dirs, files in os.walk(projects_dir):
        here = Path(root)
        if here == projects_dir:
            project_count = len(dirs)
        elif here.name == "episodes" and here.parent.parent == projects_dir:
            episode_count += len(dirs)
        dirs[:] = sorted(d for d in dirs if d != "agent_workspace")
        in_episode = here.parent.name == "episodes" and here.parent.parent.parent == projects_dir
        for f in sorted(files):
            name = f.lower()
            if name.endswith(".bak"):
                continue
            collected.append((here / f, in_episode and name.startswith(("original.", "original_backup."))))
    return project_count, episode_count, collected


def _project_files(projects_dir: Path):
    """Every file under projects/ that belongs in a bundle, as (path, is_source_subtitle).

    The whole tree goes (project.json, glossary, episode summaries, character profiles,
    suggestions, episode files and their backup folders) except ``*.bak`` files and agent
    workspaces. ``is_source_subtitle`` marks an episode's ``original.*`` /
    ``original_backup.*``, which a compact bundle leaves out.
    """
    yield from _scan_projects(projects_dir)[2]


def _format_size(size_bytes: int) -> str:
    """Format bytes into a human-readable string."""
    val = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0:
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


def _estimate_projects(projects_dir: Path) -> Tuple[int, int, int, int]:
    """Walk projects/ once for estimation, returning (project_count, episode_count, compact_bytes, full_bytes).

    Skips directory/file sorting and Path tuple list allocation while preserving the exact
    counting, pruning (``agent_workspace``, ``*.bak``), and source-subtitle
    (``original.*``, ``original_backup.*``) rules used by ``_scan_projects``.
    """
    project_count = 0
    episode_count = 0
    compact_bytes = 0
    full_bytes = 0

    projects_root = os.fspath(projects_dir)
    prefix = projects_root if projects_root.endswith(os.sep) else projects_root + os.sep
    prefix_len = len(prefix)
    os_stat = os.stat
    os_path_join = os.path.join

    for root, dirs, files in os.walk(projects_dir):
        if root == projects_root:
            project_count = len(dirs)
            in_episode = False
        else:
            parts = root[prefix_len:].split(os.sep)
            n_parts = len(parts)
            if n_parts == 2 and parts[1] == "episodes":
                episode_count += len(dirs)
                in_episode = False
            else:
                in_episode = n_parts == 3 and parts[1] == "episodes"

        if "agent_workspace" in dirs:
            dirs[:] = [d for d in dirs if d != "agent_workspace"]

        for f in files:
            name = f.lower()
            if name.endswith(".bak"):
                continue
            sz = os_stat(os_path_join(root, f)).st_size
            full_bytes += sz
            if not (in_episode and name.startswith(("original.", "original_backup."))):
                compact_bytes += sz

    return project_count, episode_count, compact_bytes, full_bytes


def get_backup_estimate(data_dir: Optional[Path] = None, include_tm: bool = False) -> dict:
    """Estimate size and counts for a migration bundle."""
    base_dir = Path(data_dir) if data_dir else paths.DATA_DIR
    projects_dir = base_dir / "projects"
    tm_dir = base_dir / "translation_memory"

    project_count = 0
    episode_count = 0
    compact_bytes = 0
    full_bytes = 0

    # Count projects and episodes in a single lightweight pass
    if projects_dir.is_dir():
        project_count, episode_count, compact_bytes, full_bytes = _estimate_projects(projects_dir)

    # Databases
    databases = _find_databases(base_dir)
    db_rel_names = []
    for db in databases:
        try:
            rel = db.relative_to(base_dir).as_posix()
        except ValueError:
            rel = db.name
        db_rel_names.append(rel)
        sz = db.stat().st_size
        compact_bytes += sz
        full_bytes += sz

    # Configs and state files
    for cf in CONFIG_FILES:
        candidate = base_dir / cf
        if candidate.is_file():
            sz = candidate.stat().st_size
            compact_bytes += sz
            full_bytes += sz

    # Translation memory
    has_tm = False
    if tm_dir.is_dir():
        if include_tm:
            os_stat = os.stat
            os_path_join = os.path.join
            for root, _, files in os.walk(tm_dir):
                for f in files:
                    has_tm = True
                    sz = os_stat(os_path_join(root, f)).st_size
                    compact_bytes += sz
                    full_bytes += sz
        else:
            for _, _, files in os.walk(tm_dir):
                if files:
                    has_tm = True
                    break

    return {
        "project_count": project_count,
        "episode_count": episode_count,
        "compact_bytes_estimate": compact_bytes,
        "compact_size_bytes": compact_bytes,
        "compact_size_human": _format_size(compact_bytes),
        "full_bytes_estimate": full_bytes,
        "full_size_bytes": full_bytes,
        "full_size_human": _format_size(full_bytes),
        "databases": db_rel_names,
        "has_translation_memory": has_tm,
        "hostname": socket.gethostname(),
    }


def create_migration_bundle(
    output_path: Optional[Path] = None,
    mode: str = "full",
    data_dir: Optional[Path] = None,
    include_tm: bool = False,
) -> Path:
    """Create a .zip migration bundle."""
    if mode not in ("compact", "full"):
        raise ValueError(f"Invalid mode '{mode}'. Must be 'compact' or 'full'.")

    base_dir = Path(data_dir) if data_dir else paths.DATA_DIR
    projects_dir = base_dir / "projects"
    tm_dir = base_dir / "translation_memory"

    if output_path is None:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        output_path = Path(tempfile.gettempdir()) / f"omnisub-migration-{mode}-{timestamp}.zip"
    else:
        output_path = Path(output_path)

    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Temporary directory to stage WAL-consistent database snapshots
    temp_dir = Path(tempfile.mkdtemp(prefix="omnisub_migration_"))
    try:
        # Map of zip_rel_path -> local disk Path
        files_to_pack: Dict[str, Path] = {}

        # 1. Consistent SQLite DB snapshots
        db_files = _find_databases(base_dir)
        for db in db_files:
            try:
                rel = db.relative_to(base_dir).as_posix()
            except ValueError:
                rel = db.name
            snap_file = temp_dir / "db_snaps" / rel
            _backup_sqlite_db(db, snap_file)
            zip_rel = f"databases/{rel}"
            files_to_pack[zip_rel] = snap_file

        # 2. Config & state files
        for cf in CONFIG_FILES:
            cand = base_dir / cf
            if cand.is_file():
                files_to_pack[cf] = cand

        # 3. Translation memory (excluded by default to avoid multi-GB LanceDB bundles)
        if include_tm and tm_dir.is_dir():
            for root, _, files in os.walk(tm_dir):
                for f in files:
                    fp = Path(root) / f
                    rel_tm = fp.relative_to(base_dir).as_posix()
                    files_to_pack[rel_tm] = fp

        # 4. Projects & Episodes (single pass)
        project_count = 0
        episode_count = 0
        if projects_dir.is_dir():
            project_count, episode_count, project_files = _scan_projects(projects_dir)
            for fp, is_source in project_files:
                if is_source and mode == "compact":
                    continue
                files_to_pack[fp.relative_to(base_dir).as_posix()] = fp

        # Stream each file once into the zip while computing its SHA-256 and byte size,
        # then write manifest.json last.
        files_manifest: Dict[str, Dict[str, Any]] = {}
        with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            for zip_rel, disk_path in files_to_pack.items():
                info = zipfile.ZipInfo.from_file(disk_path, arcname=zip_rel)
                info.compress_type = zipfile.ZIP_DEFLATED
                needs_zip64 = info.file_size >= zipfile.ZIP64_LIMIT
                hasher = hashlib.sha256()
                size = 0
                with open(disk_path, "rb") as src_f, zf.open(info, "w", force_zip64=needs_zip64) as dst_f:
                    while True:
                        chunk = src_f.read(_STREAM_CHUNK_SIZE)
                        if not chunk:
                            break
                        dst_f.write(chunk)
                        hasher.update(chunk)
                        size += len(chunk)
                files_manifest[zip_rel] = {"size": size, "sha256": hasher.hexdigest()}

            manifest = {
                "schema_version": 1,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "hostname": socket.gethostname(),
                "mode": mode,
                "project_count": project_count,
                "episode_count": episode_count,
                "files": files_manifest,
            }
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))

        return output_path
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _open_bundle_zip(zip_path: Path) -> zipfile.ZipFile:
    """Open a migration bundle zip archive, raising ValueError if missing or corrupt."""
    zip_path = Path(zip_path)
    if not zip_path.is_file():
        raise ValueError(f"Migration bundle file does not exist: {zip_path}")
    try:
        return zipfile.ZipFile(zip_path, "r")
    except Exception as e:
        raise ValueError(f"Corrupt or invalid zip archive: {e}")


def _load_and_validate_manifest(
    zf: zipfile.ZipFile,
) -> Tuple[dict, List[Tuple[str, str, dict, zipfile.ZipInfo]]]:
    """Load manifest.json and validate all recorded bundle members against the allowlist."""
    if len(zf.infolist()) > MAX_BUNDLE_MEMBERS:
        raise ValueError(
            f"Migration bundle has too many entries ({len(zf.infolist())}; the limit is {MAX_BUNDLE_MEMBERS})."
        )
    try:
        manifest_info = zf.getinfo("manifest.json")
    except KeyError:
        raise ValueError("Missing manifest.json in migration bundle")
    if manifest_info.file_size > MAX_MANIFEST_BYTES:
        raise ValueError(
            f"manifest.json is larger than {MAX_MANIFEST_BYTES // (1024 * 1024)} MB; this is not an Omnisub bundle."
        )

    try:
        manifest_raw = zf.read("manifest.json").decode("utf-8")
        manifest = json.loads(manifest_raw)
    except Exception as e:
        raise ValueError(f"Could not parse manifest.json: {e}")

    if not isinstance(manifest, dict):
        raise ValueError("manifest.json must be a JSON object")

    files_meta = manifest.get("files", {})
    if not isinstance(files_meta, dict):
        raise ValueError("manifest.json 'files' must be a JSON object")

    validated_entries: List[Tuple[str, str, dict, zipfile.ZipInfo]] = []
    for zip_rel, expected in files_meta.items():
        try:
            normalized_rel = _validate_bundle_member(zip_rel)
        except _SkippedProjectFile as skip:
            logger.warning(f"Migration import: skipping {skip}")
            continue
        if not isinstance(expected, dict):
            raise ValueError(f"Invalid manifest metadata for {zip_rel!r}")
        try:
            info = zf.getinfo(normalized_rel)
        except KeyError:
            raise ValueError(f"Bundle is missing file recorded in manifest: {zip_rel}")
        _validate_zip_entry_info(info, normalized_rel)
        validated_entries.append((zip_rel, normalized_rel, expected, info))

    return manifest, validated_entries


def _verify_entry_digest(zip_rel: str, expected: dict, actual_size: int, actual_sha: str) -> None:
    """Verify an extracted or read entry's byte size and SHA-256 against manifest metadata."""
    expected_sha = expected.get("sha256")
    expected_sz = expected.get("size")
    if expected_sz is not None and actual_size != expected_sz:
        raise ValueError(f"Size mismatch for {zip_rel}: expected {expected_sz}, got {actual_size}")
    if expected_sha and actual_sha.lower() != expected_sha.lower():
        raise ValueError(
            f"Checksum mismatch for {zip_rel}: expected {expected_sha}, got {actual_sha}"
        )


def _extract_and_verify_entries(
    zf: zipfile.ZipFile,
    entries: List[Tuple[str, str, dict, zipfile.ZipInfo]],
    zip_path: Path,
    staging: Path,
) -> List[str]:
    """Check expansion limits, then extract and SHA-256-verify each member into staging in one pass."""
    staging_resolved = staging.resolve()
    members = [normalized_rel for _, normalized_rel, _, _ in entries]
    _check_expansion(zf, members, zip_path, staging)

    db_rels: List[str] = []
    for zip_rel, member, expected, info in entries:
        _validate_zip_entry_info(info, member)
        rel = member[len("databases/"):] if member.startswith("databases/") else member
        dest = staging / rel
        try:  # Zip Slip: every entry must land inside the staging folder
            dest.resolve().relative_to(staging_resolved)
        except ValueError:
            raise ValueError(f"Path traversal detected in zip entry: {member}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        hasher = hashlib.sha256()
        size = 0
        with zf.open(member, "r") as src_f, open(dest, "wb") as dst_f:
            while True:
                chunk = src_f.read(_STREAM_CHUNK_SIZE)
                if not chunk:
                    break
                dst_f.write(chunk)
                hasher.update(chunk)
                size += len(chunk)
        _verify_entry_digest(zip_rel, expected, size, hasher.hexdigest())
        if member.startswith("databases/"):
            db_rels.append(rel)
    return db_rels


def inspect_migration_bundle(zip_path: Path) -> dict:
    """Validate zip & manifest.json, verify SHA-256 checksums of recorded entries."""
    zip_path = Path(zip_path)
    with _open_bundle_zip(zip_path) as zf:
        manifest, entries = _load_and_validate_manifest(zf)
        for zip_rel, normalized_rel, expected, _ in entries:
            with zf.open(normalized_rel, "r") as f:
                hasher = hashlib.sha256()
                size = 0
                while True:
                    chunk = f.read(_STREAM_CHUNK_SIZE)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    size += len(chunk)
            _verify_entry_digest(zip_rel, expected, size, hasher.hexdigest())

        bundle_sha, _ = _compute_sha256_and_size(zip_path)
        return {
            "valid": True,
            "manifest": manifest,
            "hostname": manifest.get("hostname", "unknown"),
            "created_at": manifest.get("created_at", ""),
            "project_count": manifest.get("project_count", 0),
            "episode_count": manifest.get("episode_count", 0),
            "mode": manifest.get("mode", "compact"),
            "sha256": bundle_sha[:16],
            "sha256_verified": True,
        }


def import_migration_bundle(
    zip_path: Path,
    remap_unc_to_local: bool = True,
    path_replacements: Optional[List[Dict[str, str]]] = None,
    target_data_dir: Optional[Path] = None,
) -> dict:
    """Import a migration bundle into target_data_dir.

    The bundle is unpacked into a staging folder inside target_data_dir while verifying
    each entry's size and SHA-256 checksum in a single decompression pass, and its paths
    are remapped there; the live data is only touched once all of that worked. Every
    database the bundle replaces is first snapshotted to ``<name>.pre_import.bak``,
    then restored through SQLite's backup API, so a database the running server holds
    open (WAL mode) is replaced consistently rather than overwritten under it.
    """
    target_dir = Path(target_data_dir) if target_data_dir else paths.DATA_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    zip_path = Path(zip_path)

    staging: Optional[Path] = None
    try:
        with _open_bundle_zip(zip_path) as zf:
            manifest, entries = _load_and_validate_manifest(zf)
            staging = Path(tempfile.mkdtemp(prefix=".migration_import_", dir=target_dir))
            db_rels = _extract_and_verify_entries(zf, entries, zip_path, staging)

        remapped_count = 0
        if remap_unc_to_local or path_replacements:
            remapped_count = _remap_staged_paths(staging, remap_unc_to_local, path_replacements)
        sanitized_cfg = _sanitize_staged_config(staging, target_dir)
        _sanitize_staged_project_metadata(staging, target_dir, sanitized_cfg)
        _sanitize_staged_episode_metadata(staging, target_dir, sanitized_cfg)
        _install_staged(staging, target_dir, db_rels)
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)

    # Count restored projects & episodes
    projects_restored = 0
    episodes_restored = 0
    target_projects = target_dir / "projects"
    if target_projects.is_dir():
        for p in target_projects.iterdir():
            if p.is_dir():
                projects_restored += 1
                ep_dir = p / "episodes"
                if ep_dir.is_dir():
                    episodes_restored += sum(1 for e in ep_dir.iterdir() if e.is_dir())

    return {
        "status": "success",
        "success": True,
        "message": "Server restored and migrated successfully.",
        "source_hostname": manifest.get("hostname", "unknown"),
        "projects_restored": projects_restored,
        "restored_projects": projects_restored,
        "episodes_restored": episodes_restored,
        "restored_episodes": episodes_restored,
        "paths_remapped": remapped_count,
        "mode": manifest.get("mode", "compact"),
        "restart_required": True,
    }


def _check_expansion(zf: zipfile.ZipFile, members: List[str], zip_path: Path, staging: Path) -> None:
    """Zip-bomb guard: refuse when the entries would expand far beyond the archive AND beyond the
    free space of the staging volume (a legitimate, well-compressed bundle with room passes)."""
    total = 0
    for member in members:
        try:
            total += zf.getinfo(member).file_size
        except KeyError:
            raise ValueError(f"Bundle is missing file recorded in manifest: {member}")
    zip_size = max(zip_path.stat().st_size, 1)
    free = shutil.disk_usage(staging).free - FREE_SPACE_MARGIN_BYTES
    if total > zip_size * MAX_EXPANSION_RATIO and total > free:
        raise ValueError(
            f"The bundle would unpack to {total / 1e9:.1f} GB ({total // zip_size}x its size), more than the "
            f"{max(free, 0) / 1e9:.1f} GB free beside the data folder. Free some space or check the bundle."
        )


def _blank_invalid_executable_paths(cfg: dict, data_dir: Optional[Path] = None) -> None:
    """Run the executable paths through the same checks POST /api/settings applies; a value that
    fails (unrelated program, symlink bypass, DATA_DIR path, or simply not present on this server)
    is blanked."""
    from utils.executable_validation import (
        validate_alass_path,
        validate_ffmpeg_path,
        validate_subtitle_edit_path,
    )
    for key, validate in (("subtitle_edit_path", validate_subtitle_edit_path),
                          ("ffmpeg_path", validate_ffmpeg_path),
                          ("alass_path", validate_alass_path)):
        value = cfg.get(key)
        if not value:
            continue
        try:
            if not isinstance(value, str):
                raise ValueError("not a string")
            validate(value, data_dir=data_dir)
        except Exception as e:
            logger.warning(f"Migration import: blanked {key}={value!r} from the bundle "
                           f"({getattr(e, 'detail', None) or e})")
            cfg[key] = ""


# The login of a server: these travel with a bundle only to a server that has no login yet.
AUTH_CONFIG_KEYS = ("auth_enabled", "auth_username", "auth_password_hash", "api_key")


def keep_target_server_settings(cfg: dict, live_cfg: dict) -> None:
    """Settings of the receiving server that a bundle must not change.

    How the server is reached (url_base, trusted_proxies, cors_allow_origins), its local-bypass
    switch, and its translation pause switch are always its own. Its login is its own once it has
    one: an import can neither switch login off on a server that has it on, nor replace its
    password or API key. A server with no login yet (a new install receiving a migration) takes
    the bundle's login, so the move keeps the username, the password and the API key other tools
    already use."""
    has_login = bool(live_cfg.get("auth_enabled"))
    for key in TARGET_ONLY_CONFIG_KEYS:
        if key in AUTH_CONFIG_KEYS and not has_login:
            continue
        if key in live_cfg:
            cfg[key] = live_cfg[key]
        else:
            cfg.pop(key, None)


def _collect_import_allowed_roots(target_dir: Path, cfg: Optional[dict]) -> Tuple[Optional[List[Path]], List[str]]:
    """Return ``(resolved_local_roots, raw_root_strings)`` permitted during backup import.

    The roots are ``None`` when ``strict_media_roots`` is off: paths are then checked for their form only,
    because a library mounted at the same path everywhere needs no mapping."""
    from utils.media_roots import (
        MAPPING_CONFIG_KEYS,
        is_native_local_path,
        strict_media_roots,
        validate_mapping_root_path,
    )

    if not strict_media_roots(cfg or {}):
        return None, []

    local_roots: List[Path] = []
    raw_roots: List[str] = []
    seen_local = set()

    for base in (target_dir, target_dir / "projects"):
        try:
            r = Path(base).resolve()
        except OSError:
            continue
        if r == r.parent:
            continue
        k = str(r)
        if k not in seen_local:
            seen_local.add(k)
            local_roots.append(r)
            raw_roots.append(k)

    if isinstance(cfg, dict):
        for key in MAPPING_CONFIG_KEYS:
            mappings = cfg.get(key)
            if not isinstance(mappings, list):
                continue
            for entry in mappings:
                if not isinstance(entry, dict):
                    continue
                for lk in ("local", "local_path"):
                    val = entry.get(lk)
                    if not isinstance(val, str) or not val.strip():
                        continue
                    ok, _ = validate_mapping_root_path(val, require_existing_dir=False)
                    if not ok:
                        continue
                    raw_roots.append(val.strip())
                    if is_native_local_path(val):
                        try:
                            r = Path(val.rstrip("/\\")).resolve()
                            if r != r.parent and str(r) not in seen_local:
                                seen_local.add(str(r))
                                local_roots.append(r)
                        except OSError:
                            pass

    return local_roots, raw_roots


def _is_safe_imported_dir_path(
    value: Any,
    allowed_roots: Optional[List[Path]],
    allowed_raw_roots: List[str],
    *,
    require_contained: bool = True,
) -> Tuple[bool, str]:
    """Validate an imported directory path (e.g. ``auto_export_dir`` or project path)."""
    from utils.media_roots import (
        is_cross_platform_path_within_raw_roots,
        is_native_local_path,
        is_path_within_roots,
        validate_mapping_root_path,
        validate_runtime_path_in_roots,
    )

    if allowed_roots is None:
        return validate_mapping_root_path(value, allow_symlink=True, allow_drive_root=True)

    ok, reason = validate_mapping_root_path(value, require_existing_dir=False)
    if not ok:
        return False, reason

    if is_native_local_path(value):
        if require_contained:
            rt_ok, _, rt_reason = validate_runtime_path_in_roots(
                value, allowed_roots, must_exist=False, expect_dir=True
            )
            if not rt_ok:
                return False, rt_reason
        else:
            # Checked even when nothing exists there yet: the folder may be created after the import.
            p = Path(value.rstrip("/\\"))
            try:
                if not is_path_within_roots(p.resolve(), allowed_roots):
                    return False, "resolves outside allowed roots"
            except (OSError, RuntimeError, ValueError) as e:
                return False, f"os error: {e}"
    elif require_contained:
        if not is_cross_platform_path_within_raw_roots(value, allowed_raw_roots):
            return False, "outside configured media roots"

    return True, ""


def _sanitize_staged_config(staging: Path, target_dir: Path) -> dict:
    """Make the staged config.json safe to install on target_dir's server."""
    from utils.media_roots import MAPPING_CONFIG_KEYS, strict_media_roots, validate_mapping_root_path

    live_cfg: dict = {}
    live = target_dir / "config.json"
    if live.is_file():
        try:
            with open(live, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            live_cfg = loaded if isinstance(loaded, dict) else {}
        except Exception as e:
            # Unreadable live config: refuse rather than install one with the bundle's credentials.
            raise ValueError(f"Could not read this server's config.json ({e}); fix it before importing.")

    staged = staging / "config.json"
    if not staged.is_file():
        return live_cfg
    try:
        with open(staged, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as e:
        raise ValueError(f"Could not parse config.json in the bundle: {e}")
    if not isinstance(cfg, dict):
        raise ValueError("config.json in the bundle is not a JSON object")

    _blank_invalid_executable_paths(cfg, data_dir=target_dir)
    keep_target_server_settings(cfg, live_cfg)
    if "strict_media_roots" in live_cfg:
        cfg["strict_media_roots"] = live_cfg["strict_media_roots"]  # a bundle cannot lift the restriction
    strict = strict_media_roots(cfg)

    # Preserve host-local path mappings if already configured on this server; otherwise
    # validate every imported mapping entry and strip unsafe roots (/ and ..; in strict mode also C:\ and symlinks).
    for key in MAPPING_CONFIG_KEYS:
        live_val = live_cfg.get(key)
        if isinstance(live_val, list) and len(live_val) > 0:
            if cfg.get(key) != live_val:
                logger.info("Migration import: preserved live host %s (%d entries)", key, len(live_val))
            cfg[key] = live_val
            continue

        if key not in cfg:
            continue
        raw_mappings = cfg.get(key)
        if not isinstance(raw_mappings, list):
            logger.warning("Migration import: stripped non-list %s from config.json", key)
            cfg[key] = []
            continue

        sanitized_entries = []
        for idx, entry in enumerate(raw_mappings):
            if not isinstance(entry, dict):
                logger.warning("Migration import: stripped non-object %s[%d] from config.json", key, idx)
                continue
            entry_ok = True
            for lk in ("local", "local_path"):
                if lk in entry and entry[lk] is not None and entry[lk] != "":
                    ok, reason = validate_mapping_root_path(
                        entry[lk], allow_symlink=not strict, allow_drive_root=not strict
                    )
                    if not ok:
                        logger.warning(
                            "Migration import: stripped unsafe %s[%d].%s=%r from config.json (%s)",
                            key,
                            idx,
                            lk,
                            entry[lk],
                            reason,
                        )
                        entry_ok = False
                        break
            if entry_ok:
                sanitized_entries.append(entry)
        cfg[key] = sanitized_entries

    allowed_roots, allowed_raw_roots = _collect_import_allowed_roots(target_dir, cfg)

    auto_export_key = "auto_export_dir"
    live_export_dir = live_cfg[auto_export_key] if auto_export_key in live_cfg else None
    if isinstance(live_export_dir, str) and live_export_dir.strip():
        if cfg.get(auto_export_key) != live_export_dir:
            logger.info("Migration import: preserved live host auto_export_dir=%r", live_export_dir)
        cfg[auto_export_key] = live_export_dir
    elif auto_export_key in cfg and cfg[auto_export_key]:
        val = cfg[auto_export_key]
        ok, reason = _is_safe_imported_dir_path(val, allowed_roots, allowed_raw_roots, require_contained=True)
        if not ok:
            logger.warning("Migration import: blanked unsafe config.json auto_export_dir=%r (%s)", val, reason)
            cfg[auto_export_key] = ""

    with open(staged, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    return cfg


_UNC_ABSOLUTE_RE = re.compile(r"^(?:\\\\|//)[^\\/]+[\\/][^\\/]+")
_DRIVE_ABSOLUTE_RE = re.compile(r"^[a-zA-Z]:[\\/]")
_SOURCE_SUBTITLE_EXTENSIONS = paths.ALLOWED_SUBTITLE_EXTENSIONS | frozenset({".sub", ".smi", ".idx"})


def _is_safe_imported_file_path(
    value: Any,
    *,
    allowed_extensions: Optional[frozenset] = None,
    allowed_roots: Optional[List[Path]] = None,
    allow_symlink: bool = False,
) -> Tuple[bool, str]:
    """Check whether an imported episode metadata file path is a safe absolute file path."""
    from utils.media_roots import is_filesystem_root, is_native_local_path, is_path_within_roots

    if not isinstance(value, str):
        return False, "not a string"
    if not value or not value.strip():
        return False, "empty path"
    if "\x00" in value or "\r" in value or "\n" in value:
        return False, "contains control or NUL characters"
    if value.endswith(("/", "\\")):
        return False, "ends with path separator"

    is_posix_abs = value.startswith("/") and not value.startswith("//")
    is_unc_abs = bool(_UNC_ABSOLUTE_RE.match(value))
    is_drive_abs = bool(_DRIVE_ABSOLUTE_RE.match(value))
    if not (is_posix_abs or is_unc_abs or is_drive_abs):
        return False, "path is not absolute"
    if is_filesystem_root(value):
        return False, "points to a filesystem root"

    parts = [p for p in re.split(r"[\\/]+", value) if p]
    if any(part == ".." for part in parts):
        return False, "contains path traversal segment"

    filename = parts[-1] if parts else ""
    if not filename or filename in (".", ".."):
        return False, "invalid filename"
    if allowed_extensions is not None:
        dot_idx = filename.rfind(".")
        ext = filename[dot_idx:].lower() if dot_idx > 0 else ""
        if ext not in allowed_extensions:
            return False, f"disallowed subtitle extension {ext!r}"

    if is_native_local_path(value):
        try:
            if not allow_symlink and os.path.islink(value):
                return False, "points to a local symlink"
            if os.path.isdir(value):
                return False, "points to a local directory"
            if allowed_roots is not None:
                # Checked even when nothing exists there yet: the folder may be created after the import.
                if not is_path_within_roots(Path(value).resolve(), allowed_roots):
                    return False, "resolves outside allowed roots"
        except (OSError, RuntimeError, ValueError) as e:
            if allowed_roots is not None:
                return False, f"os error: {e}"

    return True, ""


def _is_safe_subtitle_target_path(value: Any, allowed_roots: Optional[List[Path]] = None) -> Tuple[bool, str]:
    """Check whether an imported episode metadata target path is a safe absolute subtitle path."""
    return _is_safe_imported_file_path(
        value,
        allowed_extensions=paths.ALLOWED_SUBTITLE_EXTENSIONS,
        allowed_roots=allowed_roots,
    )


def _sanitize_staged_project_metadata(
    staging: Path,
    target_dir: Optional[Path] = None,
    sanitized_cfg: Optional[dict] = None,
) -> None:
    """Validate and strip unsafe export/media paths from staged ``projects/*/project.json`` files."""
    projects_dir = staging / "projects"
    if not projects_dir.is_dir():
        return

    base_dir = target_dir if target_dir is not None else paths.DATA_DIR
    allowed_roots, allowed_raw_roots = _collect_import_allowed_roots(base_dir, sanitized_cfg)

    for proj_dir in projects_dir.iterdir():
        if not proj_dir.is_dir():
            continue
        proj_json = proj_dir / "project.json"
        if not proj_json.is_file():
            continue
        try:
            with open(proj_json, "r", encoding="utf-8") as f:
                proj = json.load(f)
        except Exception as e:
            logger.warning("Migration import: could not parse %s (%s)", proj_json, e)
            continue
        if not isinstance(proj, dict):
            continue

        modified = False
        rel_label = proj_json.relative_to(staging).as_posix()

        for export_key in ("auto_export_dir", "export_dir"):
            if export_key in proj and proj[export_key] not in (None, ""):
                val = proj[export_key]
                ok, reason = _is_safe_imported_dir_path(val, allowed_roots, allowed_raw_roots, require_contained=True)
                if not ok:
                    logger.warning(
                        "Migration import: blanked %s=%r from %s (%s)",
                        export_key,
                        val,
                        rel_label,
                        reason,
                    )
                    proj[export_key] = ""
                    modified = True

        for path_key in ("arr_path", "media_path", "local_path"):
            if path_key in proj and proj[path_key] not in (None, ""):
                val = proj[path_key]
                ok, reason = _is_safe_imported_dir_path(val, allowed_roots, allowed_raw_roots, require_contained=False)
                if not ok:
                    logger.warning(
                        "Migration import: stripped %s=%r from %s (%s)",
                        path_key,
                        val,
                        rel_label,
                        reason,
                    )
                    proj.pop(path_key, None)
                    modified = True

        proj_settings = proj.get("settings")
        if isinstance(proj_settings, dict):
            for export_key in ("auto_export_dir", "export_dir"):
                if export_key in proj_settings and proj_settings[export_key] not in (None, ""):
                    val = proj_settings[export_key]
                    ok, reason = _is_safe_imported_dir_path(
                        val, allowed_roots, allowed_raw_roots, require_contained=True
                    )
                    if not ok:
                        logger.warning(
                            "Migration import: blanked settings.%s=%r from %s (%s)",
                            export_key,
                            val,
                            rel_label,
                            reason,
                        )
                        proj_settings[export_key] = ""
                        modified = True

            for path_key in ("arr_path", "media_path", "local_path"):
                if path_key in proj_settings and proj_settings[path_key] not in (None, ""):
                    val = proj_settings[path_key]
                    ok, reason = _is_safe_imported_dir_path(
                        val, allowed_roots, allowed_raw_roots, require_contained=False
                    )
                    if not ok:
                        logger.warning(
                            "Migration import: stripped settings.%s=%r from %s (%s)",
                            path_key,
                            val,
                            rel_label,
                            reason,
                        )
                        proj_settings.pop(path_key, None)
                        modified = True

        if modified:
            with open(proj_json, "w", encoding="utf-8") as f:
                json.dump(proj, f, indent=2)


def _sanitize_staged_episode_metadata(
    staging: Path,
    target_dir: Optional[Path] = None,
    sanitized_cfg: Optional[dict] = None,
) -> None:
    """Strip unsafe subtitle and media paths from staged episode metadata."""
    projects_dir = staging / "projects"
    if not projects_dir.is_dir():
        return

    base_dir = target_dir if target_dir is not None else paths.DATA_DIR
    allowed_roots, _ = _collect_import_allowed_roots(base_dir, sanitized_cfg)

    for proj_dir in projects_dir.iterdir():
        if not proj_dir.is_dir():
            continue
        episodes_dir = proj_dir / "episodes"
        if not episodes_dir.is_dir():
            continue
        for ep_dir in episodes_dir.iterdir():
            if not ep_dir.is_dir():
                continue
            meta_path = ep_dir / "metadata.json"
            if not meta_path.is_file():
                continue
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception as e:
                logger.warning("Migration import: could not parse %s (%s)", meta_path, e)
                continue
            if not isinstance(meta, dict):
                continue

            modified = False
            rel_label = meta_path.relative_to(staging).as_posix()

            if "arr_target_path" in meta:
                val = meta["arr_target_path"]
                if val is not None and val != "":
                    ok, reason = _is_safe_subtitle_target_path(val, allowed_roots=allowed_roots)
                    if not ok:
                        logger.warning(
                            "Migration import: stripped arr_target_path=%r from %s (%s)",
                            val,
                            rel_label,
                            reason,
                        )
                        meta.pop("arr_target_path", None)
                        modified = True

            for media_key in ("arr_media_path", "media_path"):
                if media_key in meta:
                    val = meta[media_key]
                    if val is not None and val != "":
                        ok, reason = _is_safe_imported_file_path(
                            val, allowed_extensions=None, allowed_roots=allowed_roots,
                            allow_symlink=allowed_roots is None,
                        )
                        if not ok:
                            logger.warning(
                                "Migration import: stripped %s=%r from %s (%s)",
                                media_key,
                                val,
                                rel_label,
                                reason,
                            )
                            meta.pop(media_key, None)
                            modified = True

            if "arr_sub_path" in meta:
                val = meta["arr_sub_path"]
                if val is not None and val != "":
                    ok, reason = _is_safe_imported_file_path(
                        val,
                        allowed_extensions=_SOURCE_SUBTITLE_EXTENSIONS,
                        allowed_roots=allowed_roots,
                        allow_symlink=allowed_roots is None,
                    )
                    if not ok:
                        logger.warning(
                            "Migration import: stripped arr_sub_path=%r from %s (%s)",
                            val,
                            rel_label,
                            reason,
                        )
                        meta.pop("arr_sub_path", None)
                        modified = True

            raw_target_paths = meta.get("arr_target_paths")
            if isinstance(raw_target_paths, dict):
                for lang_key in list(raw_target_paths.keys()):
                    val = raw_target_paths[lang_key]
                    if val is not None and val != "":
                        ok, reason = _is_safe_subtitle_target_path(val, allowed_roots=allowed_roots)
                        if not ok:
                            logger.warning(
                                "Migration import: stripped arr_target_paths[%r]=%r from %s (%s)",
                                lang_key,
                                val,
                                rel_label,
                                reason,
                            )
                            raw_target_paths.pop(lang_key, None)
                            modified = True
            elif isinstance(raw_target_paths, list):
                cleaned_list = []
                for idx, val in enumerate(raw_target_paths):
                    if val is None or val == "":
                        continue
                    ok, reason = _is_safe_subtitle_target_path(val, allowed_roots=allowed_roots)
                    if not ok:
                        logger.warning(
                            "Migration import: stripped arr_target_paths[%d]=%r from %s (%s)",
                            idx,
                            val,
                            rel_label,
                            reason,
                        )
                        modified = True
                    else:
                        cleaned_list.append(val)
                if modified:
                    meta["arr_target_paths"] = cleaned_list
            elif "arr_target_paths" in meta and raw_target_paths is not None:
                logger.warning(
                    "Migration import: stripped invalid arr_target_paths from %s (not a dict or list)",
                    rel_label,
                )
                meta.pop("arr_target_paths", None)
                modified = True

            raw_targets = meta.get("arr_targets")
            if isinstance(raw_targets, dict):
                for lang_key, entry in raw_targets.items():
                    if isinstance(entry, dict):
                        for tk in ("target_path", "sub_path", "path"):
                            if tk in entry:
                                val = entry[tk]
                                if val is not None and val != "":
                                    exts = _SOURCE_SUBTITLE_EXTENSIONS if tk == "sub_path" else paths.ALLOWED_SUBTITLE_EXTENSIONS
                                    ok, reason = _is_safe_imported_file_path(
                                        val, allowed_extensions=exts, allowed_roots=allowed_roots
                                    )
                                    if not ok:
                                        logger.warning(
                                            "Migration import: stripped arr_targets[%r].%s=%r from %s (%s)",
                                            lang_key,
                                            tk,
                                            val,
                                            rel_label,
                                            reason,
                                        )
                                        entry.pop(tk, None)
                                        modified = True
            elif isinstance(raw_targets, list):
                for idx, entry in enumerate(raw_targets):
                    if isinstance(entry, dict):
                        for tk in ("target_path", "sub_path", "path"):
                            if tk in entry:
                                val = entry[tk]
                                if val is not None and val != "":
                                    exts = _SOURCE_SUBTITLE_EXTENSIONS if tk == "sub_path" else paths.ALLOWED_SUBTITLE_EXTENSIONS
                                    ok, reason = _is_safe_imported_file_path(
                                        val, allowed_extensions=exts, allowed_roots=allowed_roots
                                    )
                                    if not ok:
                                        logger.warning(
                                            "Migration import: stripped arr_targets[%d].%s=%r from %s (%s)",
                                            idx,
                                            tk,
                                            val,
                                            rel_label,
                                            reason,
                                        )
                                        entry.pop(tk, None)
                                        modified = True

            if modified:
                with open(meta_path, "w", encoding="utf-8") as f:
                    json.dump(meta, f, indent=2)


def _extract_bundle(zip_path: Path, manifest: dict, staging: Path) -> List[str]:
    """Unpack the manifest's (checksum-verified) entries into staging; return the database paths."""
    staging_resolved = staging.resolve()
    files_meta = manifest.get("files", {})
    if not isinstance(files_meta, dict):
        raise ValueError("manifest.json 'files' must be a JSON object")
    members: List[str] = []
    for member in files_meta:
        try:
            members.append(_validate_bundle_member(member))
        except _SkippedProjectFile:
            continue  # already logged when the manifest was verified
    db_rels: List[str] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        _check_expansion(zf, members, Path(zip_path), staging)
        for member in members:
            info = zf.getinfo(member)
            _validate_zip_entry_info(info, member)
            rel = member[len("databases/"):] if member.startswith("databases/") else member
            dest = staging / rel
            try:  # Zip Slip: every entry must land inside the staging folder
                dest.resolve().relative_to(staging_resolved)
            except ValueError:
                raise ValueError(f"Path traversal detected in zip entry: {member}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member, "r") as src_f, open(dest, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
            if member.startswith("databases/"):
                db_rels.append(rel)
    return db_rels


def _replace_file(src: Path, dest: Path, attempts: int = 5) -> None:
    """os.replace with a short retry: on Windows a reader holding the file blocks it briefly."""
    for i in range(attempts):
        try:
            os.replace(src, dest)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.2 * (i + 1))


def _install_staged(staging: Path, target_dir: Path, db_rels: List[str]) -> None:
    """Move the staged bundle into target_dir (databases through SQLite, after a snapshot)."""
    target_resolved = target_dir.resolve()
    normalized_db_rels: List[str] = []
    for rel in db_rels:
        if not isinstance(rel, str) or "\\" in rel or rel.startswith("/") or _DRIVE_PREFIX_RE.match(rel):
            raise ValueError(f"Disallowed database path in staged bundle: {rel!r}")
        rel_posix = PurePosixPath(rel).as_posix()
        if rel_posix not in _ALLOWED_DB_RELS:
            raise ValueError(f"Disallowed database path in staged bundle: {rel!r}")
        dest = (target_dir / rel_posix).resolve()
        try:
            dest.relative_to(target_resolved)
        except ValueError:
            raise ValueError(f"Database path escapes target directory: {rel!r}")
        normalized_db_rels.append(rel_posix)

    db_set = {Path(r) for r in normalized_db_rels}
    staged_files: List[Tuple[Path, Path]] = []
    for src in sorted(staging.rglob("*")):
        if src.is_symlink():
            raise ValueError(
                f"Symlink is not allowed in staged bundle: {src.relative_to(staging).as_posix()!r}"
            )
        if not src.is_file():
            continue
        rel = src.relative_to(staging)
        if rel in db_set or src.name.endswith(("-wal", "-shm", "-journal")):
            continue
        rel_posix = rel.as_posix()
        _validate_bundle_member(rel_posix)
        dest = target_dir / rel
        try:
            dest.resolve().relative_to(target_resolved)
        except ValueError:
            raise ValueError(f"Staged file path escapes target directory: {rel_posix!r}")
        staged_files.append((src, dest))

    # Translation memory is one LanceDB dataset: swap the whole folder, never merge two.
    staged_tm = staging / "translation_memory"
    live_tm = target_dir / "translation_memory"
    if staged_tm.is_dir() and live_tm.exists():
        old_tm = target_dir / "translation_memory.pre_import.bak"
        shutil.rmtree(old_tm, ignore_errors=True)
        try:
            os.replace(live_tm, old_tm)
        except OSError as e:
            raise RuntimeError(
                f"The translation memory is in use ({e}); stop Omnisub and import again."
            ) from e

    cfg = target_dir / "config.json"
    if cfg.is_file() and (staging / "config.json").is_file():
        shutil.copy2(cfg, target_dir / "config.json.pre_import.bak")
    for rel in normalized_db_rels:
        dest = target_dir / rel
        if dest.is_file():
            _backup_sqlite_db(dest, dest.with_name(dest.name + ".pre_import.bak"))
    for rel in normalized_db_rels:
        dest = target_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        _sqlite_copy(sqlite3.connect(str(staging / rel), timeout=30.0), dest)

    for src, dest in staged_files:
        dest.parent.mkdir(parents=True, exist_ok=True)
        _replace_file(src, dest)


def _remap_staged_paths(
    staged_dir: Path,
    remap_unc_to_local: bool,
    path_replacements: Optional[List[Dict[str, str]]],
) -> int:
    """Rewrite media/subtitle paths in the staged config, episode metadata and databases."""
    remapped_count = 0

    def _remap(path_val: Any) -> Any:
        nonlocal remapped_count
        if not path_val or not isinstance(path_val, str):
            return path_val
        new_val = normalize_path_for_local_server(
            path_val,
            remap_unc_to_local=remap_unc_to_local,
            path_replacements=path_replacements,
        )
        if new_val != path_val:
            remapped_count += 1
        return new_val

    def _remap_json_value(val: Any) -> Tuple[Any, bool]:
        changed = False

        def _walk(node: Any) -> Any:
            nonlocal changed
            if isinstance(node, str):
                nv = _remap(node)
                if nv != node:
                    changed = True
                return nv
            if isinstance(node, list):
                return [_walk(x) for x in node]
            if isinstance(node, dict):
                return {k: _walk(v) for k, v in node.items()}
            return node

        return _walk(val), changed

    # A. config.json
    cfg_file = staged_dir / "config.json"
    if cfg_file.is_file():
        try:
            with open(cfg_file, "r", encoding="utf-8") as f:
                cfg_data = json.load(f)
            cfg_modified = False
            for pkey in ("arr_path_mappings", "path_mappings"):
                if pkey in cfg_data and isinstance(cfg_data[pkey], list):
                    for mapping in cfg_data[pkey]:
                        if isinstance(mapping, dict):
                            for lk in ("local", "local_path"):
                                if lk in mapping and isinstance(mapping[lk], str):
                                    orig = mapping[lk]
                                    mapping[lk] = _remap(orig)
                                    if mapping[lk] != orig:
                                        cfg_modified = True
            if isinstance(cfg_data.get("auto_export_dir"), str):
                orig = cfg_data["auto_export_dir"]
                cfg_data["auto_export_dir"] = _remap(orig)
                if cfg_data["auto_export_dir"] != orig:
                    cfg_modified = True
            if isinstance(cfg_data.get("library_folders"), list):
                new_folders, folders_changed = _remap_json_value(cfg_data["library_folders"])
                if folders_changed:
                    cfg_data["library_folders"] = new_folders
                    cfg_modified = True
            if cfg_modified:
                with open(cfg_file, "w", encoding="utf-8") as f:
                    json.dump(cfg_data, f, indent=2)
        except Exception as e:
            logger.warning(f"Error remapping paths in config.json: {e}")

    # B. Walk projects/*/project.json & projects/*/episodes/*/metadata.json
    projects_dir = staged_dir / "projects"
    if projects_dir.is_dir():
        for p in projects_dir.iterdir():
            if not p.is_dir():
                continue
            proj_json = p / "project.json"
            if proj_json.is_file():
                try:
                    with open(proj_json, "r", encoding="utf-8") as f:
                        proj_data = json.load(f)
                    if isinstance(proj_data, dict) and isinstance(proj_data.get("arr_path"), str):
                        orig = proj_data["arr_path"]
                        remapped = _remap(orig)
                        if remapped != orig:
                            proj_data["arr_path"] = remapped
                            with open(proj_json, "w", encoding="utf-8") as f:
                                json.dump(proj_data, f, indent=2)
                except Exception as e:
                    logger.warning(f"Error remapping paths in {proj_json}: {e}")
            ep_dir = p / "episodes"
            if not ep_dir.is_dir():
                continue
            for e in ep_dir.iterdir():
                if not e.is_dir():
                    continue
                meta_path = e / "metadata.json"
                if meta_path.is_file():
                    try:
                        with open(meta_path, "r", encoding="utf-8") as f:
                            meta = json.load(f)
                        meta_modified = False
                        for k in ("arr_media_path", "arr_sub_path", "arr_target_path", "media_path"):
                            if k in meta and isinstance(meta[k], str):
                                orig = meta[k]
                                meta[k] = _remap(orig)
                                if meta[k] != orig:
                                    meta_modified = True

                        if "arr_targets" in meta and isinstance(meta["arr_targets"], list):
                            for tgt in meta["arr_targets"]:
                                if isinstance(tgt, dict):
                                    for tk in ("target_path", "sub_path", "path"):
                                        if tk in tgt and isinstance(tgt[tk], str):
                                            orig = tgt[tk]
                                            tgt[tk] = _remap(orig)
                                            if tgt[tk] != orig:
                                                meta_modified = True
                        if meta_modified:
                            with open(meta_path, "w", encoding="utf-8") as f:
                                json.dump(meta, f, indent=2)
                    except Exception as e:
                        logger.warning(f"Error remapping paths in {meta_path}: {e}")

    # C. Update SQLite databases
    for db_file in _find_databases(staged_dir):
        try:
            conn = sqlite3.connect(str(db_file), timeout=30.0)
            try:
                tables = [
                    r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                ]

                # 1) autopilot items table (either 'items' or 'autopilot_items')
                for item_tbl in ("items", "autopilot_items"):
                    if item_tbl in tables:
                        cols = [
                            r[1] for r in conn.execute(f"PRAGMA table_info({item_tbl})").fetchall()
                        ]
                        if "media_path" in cols:
                            rows = conn.execute(
                                f"SELECT id, media_path FROM {item_tbl} WHERE media_path IS NOT NULL"
                            ).fetchall()
                            for r_id, old_mp in rows:
                                new_mp = _remap(old_mp)
                                if new_mp != old_mp:
                                    conn.execute(
                                        f"UPDATE {item_tbl} SET media_path = ? WHERE id = ?",
                                        (new_mp, r_id),
                                    )

                        out_col = "outputs" if "outputs" in cols else ("outputs_json" if "outputs_json" in cols else None)
                        if out_col:
                            rows = conn.execute(
                                f"SELECT id, {out_col} FROM {item_tbl} WHERE {out_col} IS NOT NULL"
                            ).fetchall()
                            for r_id, raw_out in rows:
                                if not raw_out:
                                    continue
                                try:
                                    data = json.loads(raw_out)
                                    new_data, obj_changed = _remap_json_value(data)
                                    if obj_changed:
                                        conn.execute(
                                            f"UPDATE {item_tbl} SET {out_col} = ? WHERE id = ?",
                                            (json.dumps(new_data), r_id),
                                        )
                                except Exception:
                                    pass

                # 2) subtitle_ownership.db ('owned_files'): the key is ownership.norm_path of
                #    the file (case-folded on Windows), so a remapped path gets a fresh key.
                if "owned_files" in tables:
                    from services.autopilot.ownership import norm_path
                    cols = [r[1] for r in conn.execute("PRAGMA table_info(owned_files)").fetchall()]
                    if "path" in cols:
                        has_disp = "display_path" in cols
                        query = (
                            "SELECT path, display_path, sha1, size, project_name, episode_name, written_at FROM owned_files"
                            if has_disp
                            else "SELECT path, sha1, size, project_name, episode_name, written_at FROM owned_files"
                        )
                        rows = conn.execute(query).fetchall()
                        for r in rows:
                            if has_disp:
                                old_p, disp_p, sha1, sz, prj, ep, wrt = r
                                new_disp = _remap(disp_p)
                                new_p = norm_path(new_disp or _remap(old_p))
                                if new_p != old_p or new_disp != disp_p:
                                    conn.execute("DELETE FROM owned_files WHERE path = ?", (old_p,))
                                    conn.execute(
                                        "INSERT OR REPLACE INTO owned_files "
                                        "(path, display_path, sha1, size, project_name, episode_name, written_at) "
                                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                                        (new_p, new_disp, sha1, sz, prj, ep, wrt),
                                    )
                            else:
                                old_p, sha1, sz, prj, ep, wrt = r
                                new_p = norm_path(_remap(old_p))
                                if new_p != old_p:
                                    conn.execute("DELETE FROM owned_files WHERE path = ?", (old_p,))
                                    conn.execute(
                                        "INSERT OR REPLACE INTO owned_files "
                                        "(path, sha1, size, project_name, episode_name, written_at) "
                                        "VALUES (?, ?, ?, ?, ?, ?)",
                                        (new_p, sha1, sz, prj, ep, wrt),
                                    )

                # 3) media_probe_cache ('media_path')
                if "media_probe_cache" in tables:
                    cols = [r[1] for r in conn.execute("PRAGMA table_info(media_probe_cache)").fetchall()]
                    if "media_path" in cols:
                        rows = conn.execute("SELECT media_path, fingerprint FROM media_probe_cache").fetchall()
                        for old_mp, fp in rows:
                            new_mp = _remap(old_mp)
                            if new_mp != old_mp:
                                conn.execute(
                                    "UPDATE media_probe_cache SET media_path = ? WHERE media_path = ? AND fingerprint = ?",
                                    (new_mp, old_mp, fp),
                                )

                # 4) translation_blacklist ('file_path')
                if "translation_blacklist" in tables:
                    cols = [r[1] for r in conn.execute("PRAGMA table_info(translation_blacklist)").fetchall()]
                    if "file_path" in cols:
                        rows = conn.execute("SELECT file_path FROM translation_blacklist").fetchall()
                        for (old_fp,) in rows:
                            new_fp = _remap(old_fp)
                            if new_fp != old_fp:
                                conn.execute(
                                    "UPDATE translation_blacklist SET file_path = ? WHERE file_path = ?",
                                    (new_fp, old_fp),
                                )

                # 5) translation_queue ('options' JSON)
                if "translation_queue" in tables:
                    cols = [r[1] for r in conn.execute("PRAGMA table_info(translation_queue)").fetchall()]
                    if "options" in cols:
                        rows = conn.execute(
                            "SELECT id, options FROM translation_queue WHERE options IS NOT NULL"
                        ).fetchall()
                        for r_id, raw_opts in rows:
                            if not raw_opts:
                                continue
                            try:
                                opts = json.loads(raw_opts)
                                new_opts, opts_changed = _remap_json_value(opts)
                                if opts_changed:
                                    conn.execute(
                                        "UPDATE translation_queue SET options = ? WHERE id = ?",
                                        (json.dumps(new_opts), r_id),
                                    )
                            except Exception:
                                pass

                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            logger.warning(f"Error remapping database {db_file}: {e}")

    return remapped_count
