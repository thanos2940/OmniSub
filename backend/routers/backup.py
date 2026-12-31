"""Backup and Migration Router for Omnisub API.

Endpoints:
  - GET  /api/backup/estimate: estimates bundle size and item counts
  - GET/POST /api/backup/export: streams a generated .zip migration bundle
  - POST /api/backup/export-link + GET /api/backup/download/{token}: the same bundle through
    a one-time link, so a browser saves it straight to disk (no API key header needed)
  - POST /api/backup/inspect: validates uploaded bundle and returns manifest
  - POST /api/backup/import: restores bundle, pauses worker, updates metadata index
"""

import asyncio
import json
import logging
import secrets
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from services.backup_service import (
    create_migration_bundle,
    get_backup_estimate,
    import_migration_bundle,
    inspect_migration_bundle,
)
from utils.http_etag import conditional_json_response, etag_from_payload

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/backup", tags=["backup"])

DOWNLOAD_LINK_TTL = 600  # seconds a one-time download link stays valid
_download_links: Dict[str, Tuple[str, float]] = {}  # token -> (mode, expires at)

# Cache the backup estimate briefly so repeated visits to the Backup settings tab
# do not re-walk projects/ and translation_memory/ on every mount.
_ESTIMATE_TTL = 30.0
_estimate_cache: Dict[str, Any] = {"ts": 0.0, "data": None, "etag": None, "data_dir": None}
_estimate_cache_version: int = 0
_estimate_lock: Optional[asyncio.Lock] = None
_estimate_lock_loop: Optional[asyncio.AbstractEventLoop] = None


def _get_estimate_lock() -> asyncio.Lock:
    global _estimate_lock, _estimate_lock_loop
    loop = asyncio.get_running_loop()
    if _estimate_lock is None or _estimate_lock_loop is not loop:
        _estimate_lock = asyncio.Lock()
        _estimate_lock_loop = loop
    return _estimate_lock


def invalidate_estimate_cache() -> None:
    """Clear the cached backup estimate so the next request recomputes from disk."""
    global _estimate_cache_version
    _estimate_cache_version += 1
    _estimate_cache["ts"] = 0.0
    _estimate_cache["data"] = None
    _estimate_cache["etag"] = None
    _estimate_cache["data_dir"] = None


@router.get("/estimate")
async def estimate_backup(request: Request = None):
    """Return project/episode counts and estimated backup sizes."""
    from utils import paths

    current_data_dir = paths.DATA_DIR
    now = time.time()
    cached = _estimate_cache["data"]
    if (
        cached is not None
        and _estimate_cache["data_dir"] == current_data_dir
        and (now - _estimate_cache["ts"]) < _ESTIMATE_TTL
    ):
        return conditional_json_response(request, cached, etag=_estimate_cache["etag"])

    async with _get_estimate_lock():
        now = time.time()
        cached = _estimate_cache["data"]
        if (
            cached is not None
            and _estimate_cache["data_dir"] == current_data_dir
            and (now - _estimate_cache["ts"]) < _ESTIMATE_TTL
        ):
            return conditional_json_response(request, cached, etag=_estimate_cache["etag"])

        version = _estimate_cache_version
        result = await asyncio.to_thread(get_backup_estimate)
        etag = etag_from_payload(result)
        if _estimate_cache_version == version:
            _estimate_cache["data"] = result
            _estimate_cache["etag"] = etag
            _estimate_cache["ts"] = time.time()
            _estimate_cache["data_dir"] = current_data_dir
        return conditional_json_response(request, result, etag=etag)


@router.post("/export-link")
async def export_link(mode: str = Query("full")):
    """A one-time link to download the bundle.

    A library bundle is several GB: a browser fetching it through the API client would
    hold all of it in memory. Following this link instead streams it to disk, and the
    link itself needs no API key (the request that made it did)."""
    if mode not in ("compact", "full"):
        raise HTTPException(status_code=400, detail="mode must be 'compact' or 'full'")
    now = time.time()
    for token, (_, expires) in list(_download_links.items()):
        if expires < now:
            _download_links.pop(token, None)
    token = secrets.token_urlsafe(32)
    _download_links[token] = (mode, now + DOWNLOAD_LINK_TTL)
    return {"url": f"/api/backup/download/{token}", "mode": mode, "expires_in": DOWNLOAD_LINK_TTL}


@router.get("/download/{token}")
async def download_by_link(token: str):
    """Build and stream the bundle a link from ``/export-link`` stands for (once)."""
    mode, expires = _download_links.pop(token, ("", 0.0))
    if not mode or expires < time.time():
        raise HTTPException(status_code=404, detail="This download link is unknown or has expired.")
    return await _bundle_response(mode)


@router.api_route("/export", methods=["GET", "POST"])
async def export_backup(mode: str = Query("full"), request: Request = None):
    """Build and stream migration .zip bundle (compact or full)."""
    if request and request.method == "POST":
        try:
            body = await request.json()
            if isinstance(body, dict) and "mode" in body:
                mode = body["mode"]
        except Exception:
            pass

    return await _bundle_response(mode)


async def _bundle_response(mode: str) -> FileResponse:
    if mode not in ("compact", "full"):
        raise HTTPException(status_code=400, detail="mode must be 'compact' or 'full'")

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"omnisub-migration-{mode}-{timestamp}.zip"

    bundle_path = await asyncio.to_thread(create_migration_bundle, mode=mode)

    return FileResponse(
        path=str(bundle_path),
        media_type="application/zip",
        filename=filename,
        background=BackgroundTask(lambda: bundle_path.unlink(missing_ok=True)),
    )


def _unlink_temp_file(path: Path) -> None:
    """Best-effort removal of a temporary file."""
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass


def _spool_upload_to_temp(file_obj, suffix: str) -> Path:
    """Copy an uploaded file stream to a temporary file on disk.

    If copying fails partway through, remove the partial temporary file before
    re-raising so failed uploads do not leave large files behind.
    """
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = Path(tmp.name)
            shutil.copyfileobj(file_obj, tmp)
        return tmp_path
    except BaseException:
        if tmp_path is not None:
            _unlink_temp_file(tmp_path)
        raise


@router.post("/inspect")
async def inspect_backup(file: UploadFile = File(...)):
    """Inspect and verify checksums of an uploaded migration bundle."""
    suffix = Path(file.filename or "bundle.zip").suffix or ".zip"
    tmp_path = await asyncio.to_thread(_spool_upload_to_temp, file.file, suffix)

    try:
        manifest_info = await asyncio.to_thread(inspect_migration_bundle, tmp_path)
        return manifest_info
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        await asyncio.to_thread(_unlink_temp_file, tmp_path)


@router.post("/import")
async def import_backup(
    file: UploadFile = File(...),
    remap_unc_to_local: Optional[bool] = Form(None),
    convert_unc_paths: Optional[bool] = Form(None),
    path_replacements_json: str = Form("[]"),
):
    """Restore a migration bundle onto this server."""
    do_remap = (
        remap_unc_to_local
        if remap_unc_to_local is not None
        else (convert_unc_paths if convert_unc_paths is not None else True)
    )
    try:
        path_replacements = json.loads(path_replacements_json) if path_replacements_json else []
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid path_replacements_json format")

    # Databases and projects/ are replaced under the running server: refuse while work is in flight
    # (the updater's check), and keep translation claiming paused for the duration.
    from services.update_service import update_service
    if update_service.has_active_jobs():
        raise HTTPException(
            status_code=409,
            detail="A translation or sync job is running. Wait for it to finish (or stop the agent runner) and import again.",
        )

    suffix = Path(file.filename or "bundle.zip").suffix or ".zip"
    tmp_path = await asyncio.to_thread(_spool_upload_to_temp, file.file, suffix)

    from utils import storage
    was_paused = False
    paused = False
    try:
        cfg = await asyncio.to_thread(storage.load_global_config)
        was_paused = bool(cfg.get("queue_worker_paused", False))
        await asyncio.to_thread(storage.save_global_config, {"queue_worker_paused": True})
        paused = True

        try:
            # Import migration bundle (the staged config keeps this server's pause switch, see
            # backup_service.keep_target_server_settings, so claiming stays paused until the restore below)
            result = await asyncio.to_thread(
                import_migration_bundle,
                zip_path=tmp_path,
                remap_unc_to_local=do_remap,
                path_replacements=path_replacements,
            )

            # Invalidate the cached backup estimate immediately after restoring the bundle
            invalidate_estimate_cache()

            # Reload storage configuration and state
            try:
                if hasattr(storage, "load_config_and_state"):
                    await asyncio.to_thread(storage.load_config_and_state)
            except Exception:
                pass

            # Trigger metadata_index backfill if available
            try:
                from utils import metadata_index
                if hasattr(metadata_index, "backfill_from_disk"):
                    await asyncio.to_thread(metadata_index.backfill_from_disk)
                elif hasattr(metadata_index, "backfill"):
                    await asyncio.to_thread(metadata_index.backfill)
            except Exception:
                pass

            update_service.trigger_restart(delay_seconds=1.5)
            return result
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    finally:
        # Written into whichever config.json is live now (the imported one after a success).
        if paused:
            try:
                await asyncio.to_thread(storage.save_global_config, {"queue_worker_paused": was_paused})
            except Exception as e:
                logger.error(f"Could not restore queue_worker_paused={was_paused} after import: {e}")
        await asyncio.to_thread(_unlink_temp_file, tmp_path)
