import os
import asyncio
import hmac
import logging
import time
import threading
from datetime import datetime
from typing import List, Dict, Optional, Any, Tuple

from fastapi import APIRouter, HTTPException, BackgroundTasks, Header, Query, Request

from utils import storage
from utils.jobs_manager import create_job, update_job
from utils.language_codes import to_code
from utils.url_validation import URLValidationError, validate_outbound_url
from integrations.sonarr import SonarrConfig, test_connection as sonarr_test_connection
from integrations.radarr import RadarrConfig, test_connection as radarr_test_connection
from integrations.media_sync_engine import MediaSyncEngine
from integrations.path_resolver import PathResolver

from routers.schemas import ArrTestRequest, MediaServerTestRequest, PathTestRequest, PlexTestRequest, ArrSyncRequest

router = APIRouter()
logger = logging.getLogger(__name__)


def _build_arr_engine(
    config: Dict,
    scan_ass: bool = True,
    extract_embedded_ass: Optional[bool] = None,
) -> MediaSyncEngine:
    """Build MediaSyncEngine from global settings with optional per-scan overrides."""
    resolver = PathResolver(config.get("arr_path_mappings", []))
    target_lang = config.get("default_target_language", "Greek")
    target_code = to_code(target_lang)
    source_code = config.get("arr_source_language", "en")

    sonarr_cfg = SonarrConfig(
        base_url=config.get("sonarr_url", "http://localhost:8989"),
        api_key=config.get("sonarr_api_key", ""),
        enabled=config.get("sonarr_enabled", False),
    )
    radarr_cfg = RadarrConfig(
        base_url=config.get("radarr_url", "http://localhost:7878"),
        api_key=config.get("radarr_api_key", ""),
        enabled=config.get("radarr_enabled", False),
    )

    embedded_enabled = (
        extract_embedded_ass
        if extract_embedded_ass is not None
        else config.get("embedded_extraction_enabled", True)
    )

    return MediaSyncEngine(
        sonarr_config=sonarr_cfg,
        radarr_config=radarr_cfg,
        resolver=resolver,
        source_lang_code=source_code,
        target_lang_code=target_code,
        target_language=target_lang,
        embedded_extraction=embedded_enabled,
        embedded_keywords=config.get("embedded_deprioritize_keywords"),
        scan_ass=scan_ass,
    )


@router.get("/integrations/arr/status")
def arr_status():
    """Return connection status for Sonarr and Radarr."""
    config = storage.load_global_config()
    return {
        "sonarr": {
            "enabled": config.get("sonarr_enabled", False),
            "configured": bool(config.get("sonarr_api_key")),
            "url": config.get("sonarr_url", "http://localhost:8989"),
        },
        "radarr": {
            "enabled": config.get("radarr_enabled", False),
            "configured": bool(config.get("radarr_api_key")),
            "url": config.get("radarr_url", "http://localhost:7878"),
        },
    }


@router.get("/integrations/webhooks")
def webhook_urls():
    """The Sonarr/Radarr webhook paths with the stored token, for Settings to show and copy.

    Settings masks ``webhook_secret``, so the page cannot build these itself. This route sits under
    ``/integrations`` and so behind the API key whenever login is on. Paths are relative; the page adds
    its own origin and URL base (only the browser knows how the server is reached)."""
    from urllib.parse import quote
    secret = (storage.load_global_config().get("webhook_secret") or "").strip()
    query = f"?token={quote(secret, safe='')}" if secret else ""
    return {
        "configured": bool(secret),
        "sonarr": f"/api/webhook/sonarr{query}",
        "radarr": f"/api/webhook/radarr{query}",
        # Playback started: translate what is about to be watched (services/playback.py)
        "plex": f"/api/webhook/plex{query}",
        "tautulli": f"/api/webhook/tautulli{query}",
        "jellyfin": f"/api/webhook/jellyfin{query}",
        "emby": f"/api/webhook/emby{query}",
    }


_DIFFERENT_ADDRESS_NEEDS_KEY = "Enter the API key to test a different address."


def _normalize_url(url: Optional[str]) -> str:
    """Compare-form of a URL: trimmed, scheme and host lower-cased, no trailing slash."""
    from urllib.parse import urlsplit, urlunsplit
    text = (url or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return text.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"),
                       parts.query, parts.fragment))


def _resolve_test_target(requested_url: Optional[str], requested_key: Optional[str],
                         stored_url: str, stored_key: str) -> Tuple[str, str]:
    """URL and credential for a connection test.

    The stored credential is masked by GET /api/settings, so it is only sent to the stored
    address: a caller testing a different URL must type the key, otherwise anyone able to
    reach this endpoint could point it at their own host and receive the secret."""
    from routers.settings import SECRET_SENTINEL
    key = (requested_key or "").strip()
    if key == SECRET_SENTINEL:
        key = ""
    url = (requested_url or "").strip()
    target_url = url or stored_url
    if not key and url and _normalize_url(url) != _normalize_url(stored_url):
        raise HTTPException(status_code=400, detail=_DIFFERENT_ADDRESS_NEEDS_KEY)
    try:
        target_url = validate_outbound_url(target_url, allow_private_lan=True)
    except URLValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return target_url, (key if key else (stored_key or ""))


@router.post("/integrations/sonarr/test")
async def sonarr_test(request: Optional[ArrTestRequest] = None):
    """Test Sonarr connection with saved or provided settings."""
    config = await asyncio.to_thread(storage.load_global_config)
    target_url, target_key = await asyncio.to_thread(
        _resolve_test_target,
        request and (request.url or request.sonarr_url),
        request and (request.api_key or request.sonarr_api_key),
        config.get("sonarr_url") or "http://localhost:8989",
        config.get("sonarr_api_key", ""),
    )
    cfg = SonarrConfig(base_url=target_url, api_key=target_key)
    if not cfg.api_key:
        return {"connected": False, "success": False, "error": "Sonarr API key not configured"}
    res = await sonarr_test_connection(cfg)
    res["success"] = res.get("connected", False)
    return res


@router.post("/integrations/radarr/test")
async def radarr_test(request: Optional[ArrTestRequest] = None):
    """Test Radarr connection with saved or provided settings."""
    config = await asyncio.to_thread(storage.load_global_config)
    target_url, target_key = await asyncio.to_thread(
        _resolve_test_target,
        request and (request.url or request.radarr_url),
        request and (request.api_key or request.radarr_api_key),
        config.get("radarr_url") or "http://localhost:7878",
        config.get("radarr_api_key", ""),
    )
    cfg = RadarrConfig(base_url=target_url, api_key=target_key)
    if not cfg.api_key:
        return {"connected": False, "success": False, "error": "Radarr API key not configured"}
    res = await radarr_test_connection(cfg)
    res["success"] = res.get("connected", False)
    return res


@router.post("/integrations/plex/test")
async def plex_test(request: Optional[PlexTestRequest] = None):
    """Test the Plex connection with saved or provided settings; lists the server's libraries."""
    from services.autopilot.plex import check_connection
    config = await asyncio.to_thread(storage.load_global_config)
    url, token = await asyncio.to_thread(
        _resolve_test_target,
        request and (request.url or request.plex_url),
        request and (request.token or request.plex_token),
        config.get("plex_url") or "http://localhost:32400",
        config.get("plex_token") or "",
    )
    res = await asyncio.to_thread(check_connection, url, token)
    res["success"] = res["connected"]
    return res


@router.post("/integrations/jellyfin/test")
async def jellyfin_test(request: Optional[MediaServerTestRequest] = None):
    """Test the Jellyfin connection with saved or provided settings."""
    from services.autopilot.jellyfin import check_connection
    config = await asyncio.to_thread(storage.load_global_config)
    url, api_key = await asyncio.to_thread(
        _resolve_test_target,
        request and (request.url or request.jellyfin_url),
        request and (request.api_key or request.jellyfin_api_key),
        config.get("jellyfin_url") or "http://localhost:8096",
        config.get("jellyfin_api_key") or "",
    )
    res = await asyncio.to_thread(check_connection, url, api_key, "Jellyfin")
    res["success"] = res["connected"]
    return res


@router.post("/integrations/emby/test")
async def emby_test(request: Optional[MediaServerTestRequest] = None):
    """Test the Emby connection with saved or provided settings."""
    from services.autopilot.jellyfin import check_connection
    config = await asyncio.to_thread(storage.load_global_config)
    url, api_key = await asyncio.to_thread(
        _resolve_test_target,
        request and (request.url or request.emby_url),
        request and (request.api_key or request.emby_api_key),
        config.get("emby_url") or "http://localhost:8096",
        config.get("emby_api_key") or "",
    )
    res = await asyncio.to_thread(check_connection, url, api_key, "Emby")
    res["success"] = res["connected"]
    return res


_OUTSIDE_MEDIA_ROOT_DETAIL = "Path is outside configured media roots. Save your path mappings before testing."


def _probe_path_sync(resolver: PathResolver, remote_path: str):
    """Synchronous filesystem probing offloaded to worker thread (INT-P1-01)."""
    from utils.media_roots import mapped_roots, resolve_within_roots

    allowed_roots = mapped_roots()  # None: no restriction (strict_media_roots off)
    candidate = resolver.map_prefix(remote_path)
    if candidate is None:
        candidate = remote_path

    if resolve_within_roots(candidate, allowed_roots) is None:
        raise HTTPException(status_code=400, detail=_OUTSIDE_MEDIA_ROOT_DETAIL)

    resolved = resolver.resolve(remote_path)
    canonical = resolve_within_roots(resolved, allowed_roots)
    if canonical is None:
        raise HTTPException(status_code=400, detail=_OUTSIDE_MEDIA_ROOT_DETAIL)

    exists = resolver.is_reachable(str(canonical))
    is_file = False
    readable = False
    if exists:
        try:
            is_file = canonical.is_file()
            readable = os.access(canonical, os.R_OK)
        except Exception:
            pass
    return resolved, exists, is_file, readable


@router.post("/integrations/arr/test-path")
async def arr_test_path(request: PathTestRequest):
    """Test path mapping: resolve a remote path and check local accessibility."""
    resolver = PathResolver(request.path_mappings)
    try:
        resolved_path, exists, is_file, readable = await asyncio.wait_for(
            asyncio.to_thread(_probe_path_sync, resolver, request.remote_path),
            timeout=5.0,
        )
        return {
            "remote_path": request.remote_path,
            "resolved_path": resolved_path,
            "exists": exists,
            "is_file": is_file,
            "readable": readable,
            "error": None if exists else f"Path does not exist or is unreachable: {resolved_path}",
        }
    except asyncio.TimeoutError:
        resolved_path = resolver.map_prefix(request.remote_path) or request.remote_path
        return {
            "remote_path": request.remote_path,
            "resolved_path": resolved_path,
            "exists": False,
            "is_file": False,
            "readable": False,
            "error": f"Path probe timed out after 5.0s (SMB share or network host may be offline): {resolved_path}",
        }


_active_sync_lock = threading.Lock()
_active_sync_jobs: Dict[Tuple[str, bool, Optional[bool]], str] = {}


def _sync_key(source: str, request: Optional[ArrSyncRequest]) -> Tuple[str, bool, Optional[bool]]:
    scan_ass = request.scan_ass if request is not None else True
    extract_embedded = request.extract_embedded_ass if request is not None else None
    return (source, bool(scan_ass), extract_embedded)


def _find_coalesced_sync_job(key: Tuple[str, bool, Optional[bool]]) -> Optional[str]:
    """Return an in-flight sync job_id matching the same source and options, if still running."""
    from utils.jobs_manager import jobs
    with _active_sync_lock:
        existing_id = _active_sync_jobs.get(key)
        if not existing_id:
            return None
        job = jobs.get(existing_id)
        if job is not None and job.status in ("pending", "running"):
            return existing_id
        _active_sync_jobs.pop(key, None)
        return None


@router.post("/integrations/sonarr/sync")
def sonarr_sync(
    background_tasks: BackgroundTasks,
    request: Optional[ArrSyncRequest] = None,
):
    """Trigger a full Sonarr -> Omnisub sync as a background job."""
    config = storage.load_global_config()
    if not config.get("sonarr_api_key"):
        raise HTTPException(status_code=400, detail="Sonarr API key not configured")
    existing = _find_coalesced_sync_job(_sync_key("sonarr", request))
    if existing:
        return {"job_id": existing, "coalesced": True}
    job_id = create_job("sonarr_sync", project_name="Sonarr Integration")
    background_tasks.add_task(_run_arr_sync, job_id, "sonarr", request)
    return {"job_id": job_id}


@router.post("/integrations/radarr/sync")
def radarr_sync(
    background_tasks: BackgroundTasks,
    request: Optional[ArrSyncRequest] = None,
):
    """Trigger a full Radarr -> Omnisub sync as a background job."""
    config = storage.load_global_config()
    if not config.get("radarr_api_key"):
        raise HTTPException(status_code=400, detail="Radarr API key not configured")
    existing = _find_coalesced_sync_job(_sync_key("radarr", request))
    if existing:
        return {"job_id": existing, "coalesced": True}
    job_id = create_job("radarr_sync", project_name="Radarr Integration")
    background_tasks.add_task(_run_arr_sync, job_id, "radarr", request)
    return {"job_id": job_id}


@router.post("/integrations/arr/sync")
def arr_sync_all(
    background_tasks: BackgroundTasks,
    request: Optional[ArrSyncRequest] = None,
):
    """Trigger a full sync against both Sonarr and Radarr."""
    source = (request and request.source) or "both"
    existing = _find_coalesced_sync_job(_sync_key(source, request))
    if existing:
        return {"job_id": existing, "coalesced": True}
    job_id = create_job("arr_sync", project_name="Arr Integration")
    background_tasks.add_task(_run_arr_sync, job_id, source, request)
    return {"job_id": job_id}


async def _run_arr_sync(job_id: str, source: str = "both", sync_req: Optional[ArrSyncRequest] = None):
    """Background task: run MediaSyncEngine.full_sync()."""
    key = _sync_key(source, sync_req)
    with _active_sync_lock:
        _active_sync_jobs[key] = job_id
    try:
        scan_ass = sync_req.scan_ass if sync_req is not None else True
        extract_embedded = sync_req.extract_embedded_ass if sync_req is not None else None

        update_job(
            job_id,
            status="running",
            progress=5.0,
            message=f"Starting {source} sync (ASS: {'enabled' if scan_ass else 'skipped'}, Embedded probe: {'enabled' if extract_embedded else 'disabled'})...",
        )
        config = await asyncio.to_thread(storage.load_global_config)
        engine = _build_arr_engine(config, scan_ass=scan_ass, extract_embedded_ass=extract_embedded)

        # Override enabled flags based on requested source
        if source == "sonarr":
            engine.radarr = None
        elif source == "radarr":
            engine.sonarr = None

        def progress_cb(progress=None, message=None):
            update_job(job_id, progress=progress, message=message, log=message)

        result = await engine.full_sync(progress_callback=progress_cb)

        if result.errors:
            for err in result.errors:
                update_job(job_id, log=f"ERROR: {err}")

        update_job(
            job_id,
            status="completed",
            progress=100.0,
            message=(
                f"Sync complete: {result.new_projects} new projects, "
                f"{result.new_episodes} new episodes, "
                f"{result.updated_episodes} updated, "
                f"{result.disabled_projects} disabled"
            ),
            result=result.to_dict(),
        )
        try:
            from utils import metadata_index
            await asyncio.to_thread(metadata_index.ensure_populated)
        except Exception:
            pass
    except Exception as e:
        update_job(job_id, status="failed", message=f"Sync failed: {str(e)}", log=str(e))
    finally:
        with _active_sync_lock:
            if _active_sync_jobs.get(key) == job_id:
                _active_sync_jobs.pop(key, None)


@router.get("/integrations/arr/library")
async def arr_library():
    """Return the full media library grouped by series/movies/disabled.

    Reads locally-stored project metadata — does NOT contact Sonarr/Radarr. In a thread: a cold cache reads
    every project's metadata.
    """
    return await asyncio.to_thread(storage.get_arr_library)


@router.post("/integrations/arr/library/{project_name}/disable")
def arr_disable_entry(project_name: str):
    """Manually disable a synced library entry."""
    meta = storage.load_project_metadata(project_name)
    if not meta:
        raise HTTPException(status_code=404, detail="Project not found")
    if not meta.get("arr_source"):
        raise HTTPException(status_code=400, detail="Not an arr-synced project")
    meta["arr_disabled"] = True
    meta["ignored_by_user"] = True
    meta["arr_disabled_at"] = datetime.now().isoformat()
    storage.save_project_metadata(project_name, meta)
    from utils.translation_queue import get_translation_queue
    get_translation_queue().update_project_priority(project_name, "ignored")
    return {"status": "disabled", "project": project_name}


@router.post("/integrations/arr/library/{project_name}/enable")
def arr_enable_entry(project_name: str):
    """Re-enable a previously disabled library entry."""
    meta = storage.load_project_metadata(project_name)
    if not meta:
        raise HTTPException(status_code=404, detail="Project not found")
    meta["arr_disabled"] = False
    meta.pop("arr_disabled_at", None)
    storage.save_project_metadata(project_name, meta)  # restores the tier it had before
    from utils.translation_queue import get_translation_queue
    get_translation_queue().update_project_priority(project_name, meta["translation_priority"])
    return {"status": "enabled", "project": project_name}


@router.post("/integrations/arr/library/{project_name}/enqueue-missing")
async def enqueue_project_missing(project_name: str):
    """Queue everything a show/movie still lacks. A person asked for this title, so it is queued like a
    Translate button (manual priority), ahead of the library-wide "Translate all missing" backlog.

    Episodes Omnisub has never imported are created from their media file and sent to
    extraction and translation (``services.on_demand.translate_missing``); the counts say
    what went where and which episodes have no usable source.
    """
    from services import on_demand
    from utils.translation_queue import PRIORITY_MANUAL
    try:
        return await on_demand.translate_missing(project_name, priority=PRIORITY_MANUAL)
    except on_demand.OnDemandError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


def _verify_webhook_token(token: Optional[str], header_token: Optional[str]) -> None:
    """Enforce the configured webhook secret.

    main.py's lifespan generates a secret on first boot, so this should always
    be set on a running instance; if it's ever empty (e.g. manually cleared),
    reject rather than fall open — an unauthenticated webhook is a way to make
    this server enqueue translation work or import media for anyone who finds
    the URL.
    """
    secret = (storage.load_global_config().get("webhook_secret") or "").strip()
    if not secret:
        raise HTTPException(
            status_code=401,
            detail="No webhook secret configured — set one in Settings before using webhooks.",
        )
    supplied = (token or header_token or "").strip()
    if not hmac.compare_digest(supplied.encode("utf-8"), secret.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid or missing webhook token")


class WebhookDeduplicator:
    """In-memory sliding window deduplicator for rapid-fire *arr webhooks (INT-P1-02)."""

    def __init__(self, window_seconds: float = 60.0):
        self.window_seconds = window_seconds
        self._seen: Dict[Tuple[str, str, str], float] = {}
        self._lock = threading.Lock()

    def is_duplicate(self, service: str, entity_id: Any, file_id: Any) -> bool:
        if entity_id is None or file_id is None:
            return False
        key = (service, str(entity_id), str(file_id))
        now = time.monotonic()
        with self._lock:
            # Evict entries older than sliding window
            expired = [k for k, ts in self._seen.items() if now - ts > self.window_seconds]
            for k in expired:
                del self._seen[k]

            if key in self._seen:
                return True
            self._seen[key] = now
            return False

    def clear(self):
        with self._lock:
            self._seen.clear()


_webhook_deduplicator = WebhookDeduplicator(window_seconds=60.0)

_AUTOPILOT_EXTRA_EVENTS = {"sonarr": ("EpisodeFileDelete",), "radarr": ("MovieFileDelete",)}


def _autopilot_enabled() -> bool:
    return bool(storage.load_global_config().get("autopilot_enabled", False))


async def _autopilot_ingest(source: str, payload: Dict) -> Dict:
    """Hand a validated webhook to the autopilot's watcher (it deduplicates by arr file id)."""
    from services.autopilot.service import get_service
    item = await asyncio.to_thread(get_service().watcher.ingest_webhook, source, payload)
    return {"status": "queued", "autopilot": True, "item_id": item["id"] if item else None}


# The real *arr rename webhook (eventType "Rename"): the title plus one entry per renamed file.
# "EpisodeFileRenamed" / "MovieFileRenamed" are history event names, still accepted in their old shape.
_RENAMED_FILES = {"sonarr": ("series", "renamedEpisodeFiles"), "radarr": ("movie", "renamedMovieFiles")}


async def _validate_webhook_paths(source: str, payload: Dict) -> None:
    """Refuse a webhook with an unacceptable path (outside the mapped folders in strict mode)."""
    from utils.media_roots import validate_webhook_media_paths
    cfg = await asyncio.to_thread(storage.load_global_config) or {}
    path_err = await asyncio.to_thread(validate_webhook_media_paths, source, payload, cfg)
    if path_err:
        label = source.capitalize()
        logger.warning(f"{label} webhook path containment rejected: {path_err}")
        raise HTTPException(
            status_code=400,
            detail={"error": f"Invalid {label} webhook path", "details": path_err},
        )


async def _rename_webhook(source: str, payload: Dict, background_tasks: BackgroundTasks, autopilot: bool) -> Dict:
    """Handle a ``Rename`` webhook: every renamed file, as the old single-file rename did one."""
    await _validate_webhook_paths(source, payload)
    parent_key, list_key = _RENAMED_FILES[source]
    files = [f for f in payload.get(list_key) or [] if isinstance(f, dict) and f.get("path")]
    if not files:
        return {"status": "ignored", "eventType": "Rename", "files": 0}
    entity_id = (payload.get(parent_key) or {}).get("id")
    file_ids = ",".join(sorted(str(f.get("id")) for f in files))
    # Keyed apart from the Download of the same file, which a rename usually follows within seconds.
    if not autopilot and _webhook_deduplicator.is_duplicate(f"{source}:rename", entity_id, file_ids):
        logger.info(f"{source} rename webhook deduplicated (sliding window 60s): id={entity_id}, files={file_ids}")
        return {
            "status": "ignored",
            "reason": "duplicate",
            "message": f"Deduplicated rename within 60s window for {parent_key} {entity_id}, files {file_ids}",
            "eventType": "Rename",
            "files": len(files),
        }
    if autopilot:
        from services.autopilot.service import get_service
        items = await asyncio.to_thread(get_service().watcher.ingest_rename_webhook, source, payload)
        return {"status": "queued", "autopilot": True, "item_id": items[-1]["id"] if items else None,
                "files": len(files), "renamed": len(items)}
    background_tasks.add_task(_process_sonarr_rename if source == "sonarr" else _process_radarr_rename, payload)
    return {"status": "queued", "files": len(files)}


@router.post("/api/webhook/sonarr")
async def sonarr_webhook(
    payload: Dict,
    background_tasks: BackgroundTasks,
    token: Optional[str] = Query(None),
    x_omnisub_token: Optional[str] = Header(None),
):
    """Receive Sonarr events: the Autopilot takes them when it is on, otherwise the library entry is refreshed."""
    await asyncio.to_thread(_verify_webhook_token, token, x_omnisub_token)

    # INT-P1-06: Synchronous webhook payload validation
    val_err = MediaSyncEngine.validate_sonarr_payload(payload)
    if val_err:
        logger.warning(f"Sonarr webhook validation rejected: {val_err}")
        raise HTTPException(
            status_code=400,
            detail={"error": "Invalid Sonarr webhook payload", "details": val_err},
        )

    event_type = payload.get("eventType", "")
    logger.info(f"Sonarr webhook: {event_type}")
    if event_type == "Test":
        return {"status": "success", "message": "Webhook connection verified"}
    autopilot = await asyncio.to_thread(_autopilot_enabled)
    if event_type not in ("Download", "EpisodeFileRenamed", "Rename")             and not (autopilot and event_type in _AUTOPILOT_EXTRA_EVENTS["sonarr"]):
        return {"status": "ignored", "eventType": event_type}
    if event_type == "Rename":
        return await _rename_webhook("sonarr", payload, background_tasks, autopilot)

    await _validate_webhook_paths("sonarr", payload)

    # INT-P1-02: Extract deduplication keys (series_id, episode_file_id)
    series = payload.get("series") or {}
    episode_file = payload.get("episodeFile") or {}
    series_id = series.get("id")
    episode_file_id = episode_file.get("id")
    if not episode_file_id:
        episodes = payload.get("episodes") or []
        if episodes and isinstance(episodes, list) and isinstance(episodes[0], dict):
            episode_file_id = episodes[0].get("episodeFileId") or episodes[0].get("id")

    # Autopilot: only the import event is a duplicate worth dropping here (its store deduplicates
    # by file id anyway); a rename or delete of that file seconds later must still get through.
    if series_id is not None and episode_file_id is not None and not (autopilot and event_type != "Download"):
        if _webhook_deduplicator.is_duplicate("sonarr", series_id, episode_file_id):
            logger.info(
                f"Sonarr webhook deduplicated (sliding window 60s): "
                f"series_id={series_id}, episode_file_id={episode_file_id}, eventType={event_type}"
            )
            return {
                "status": "ignored",
                "reason": "duplicate",
                "message": f"Deduplicated event within 60s window for series {series_id}, episode file {episode_file_id}",
                "eventType": event_type,
            }

    if autopilot:
        return await _autopilot_ingest("sonarr", payload)

    background_tasks.add_task(_process_sonarr_webhook, payload)
    return {"status": "queued"}


@router.post("/api/webhook/radarr")
async def radarr_webhook(
    payload: Dict,
    background_tasks: BackgroundTasks,
    token: Optional[str] = Query(None),
    x_omnisub_token: Optional[str] = Header(None),
):
    """Receive Radarr events: the Autopilot takes them when it is on, otherwise the library entry is refreshed."""
    await asyncio.to_thread(_verify_webhook_token, token, x_omnisub_token)

    # INT-P1-06: Synchronous webhook payload validation
    val_err = MediaSyncEngine.validate_radarr_payload(payload)
    if val_err:
        logger.warning(f"Radarr webhook validation rejected: {val_err}")
        raise HTTPException(
            status_code=400,
            detail={"error": "Invalid Radarr webhook payload", "details": val_err},
        )

    event_type = payload.get("eventType", "")
    logger.info(f"Radarr webhook: {event_type}")
    if event_type == "Test":
        return {"status": "success", "message": "Webhook connection verified"}
    autopilot = await asyncio.to_thread(_autopilot_enabled)
    if event_type not in ("Download", "MovieFileRenamed", "Rename")             and not (autopilot and event_type in _AUTOPILOT_EXTRA_EVENTS["radarr"]):
        return {"status": "ignored", "eventType": event_type}
    if event_type == "Rename":
        return await _rename_webhook("radarr", payload, background_tasks, autopilot)

    await _validate_webhook_paths("radarr", payload)

    # INT-P1-02: Extract deduplication keys (movie_id, movie_file_id)
    movie = payload.get("movie") or {}
    movie_file = payload.get("movieFile") or {}
    movie_id = movie.get("id")
    movie_file_id = movie_file.get("id")

    if movie_id is not None and movie_file_id is not None and not (autopilot and event_type != "Download"):
        if _webhook_deduplicator.is_duplicate("radarr", movie_id, movie_file_id):
            logger.info(
                f"Radarr webhook deduplicated (sliding window 60s): "
                f"movie_id={movie_id}, movie_file_id={movie_file_id}, eventType={event_type}"
            )
            return {
                "status": "ignored",
                "reason": "duplicate",
                "message": f"Deduplicated event within 60s window for movie {movie_id}, movie file {movie_file_id}",
                "eventType": event_type,
            }

    if autopilot:
        return await _autopilot_ingest("radarr", payload)

    background_tasks.add_task(_process_radarr_webhook, payload)
    return {"status": "queued"}


async def _process_sonarr_webhook(payload: Dict):
    """Background, Autopilot off: import the downloaded episode into the library. Never translates."""
    try:
        from utils.srt_parser import parse_srt
        config = await asyncio.to_thread(storage.load_global_config)
        engine = _build_arr_engine(config)
        await engine.process_sonarr_webhook(payload, storage, parse_srt)
    except Exception as e:
        logger.error(f"Sonarr webhook processing failed: {e}", exc_info=True)


async def _process_radarr_webhook(payload: Dict):
    """Background, Autopilot off: import the downloaded movie into the library. Never translates."""
    try:
        from utils.srt_parser import parse_srt
        config = await asyncio.to_thread(storage.load_global_config)
        engine = _build_arr_engine(config)
        await engine.process_radarr_webhook(payload, storage, parse_srt)
    except Exception as e:
        logger.error(f"Radarr webhook processing failed: {e}", exc_info=True)


async def _process_sonarr_rename(payload: Dict):
    """Background, Autopilot off: re-import each renamed episode file at its new path, as the
    single-file rename does. The ``Rename`` payload names no episodes, so Sonarr is asked which
    episodes each file holds."""
    try:
        from utils.srt_parser import parse_srt
        from integrations import sonarr as sonarr_api
        config = await asyncio.to_thread(storage.load_global_config)
        engine = _build_arr_engine(config)
        series = payload.get("series") or {}
        if not (engine.sonarr.enabled and engine.sonarr.api_key) or series.get("id") is None:
            logger.warning("Sonarr rename webhook: Sonarr is not configured; the renamed files wait for the next sync")
            return
        by_file: Dict[Any, List[Dict]] = {}
        for ep in await sonarr_api.get_episodes(engine.sonarr, series["id"]):
            by_file.setdefault(ep.get("episodeFileId"), []).append(ep)
        for f in payload.get("renamedEpisodeFiles") or []:
            episodes = sorted(by_file.get(f.get("id")) or [],
                              key=lambda e: (e.get("seasonNumber") or 0, e.get("episodeNumber") or 0))
            if not episodes:
                logger.info(f"Sonarr rename webhook: no episode holds file {f.get('id')} ({f.get('path')})")
                continue
            try:
                await engine.process_sonarr_webhook(
                    {"eventType": "Rename", "series": series, "episodes": episodes,
                     "episodeFile": {"id": f.get("id"), "path": f.get("path")}},
                    storage, parse_srt)
            except Exception as e:
                logger.error(f"Sonarr rename webhook: {f.get('path')} failed: {e}", exc_info=True)
    except Exception as e:
        logger.error(f"Sonarr rename webhook processing failed: {e}", exc_info=True)


async def _process_radarr_rename(payload: Dict):
    """Background, Autopilot off: re-import each renamed movie file at its new path, as the
    single-file rename does."""
    try:
        from utils.srt_parser import parse_srt
        config = await asyncio.to_thread(storage.load_global_config)
        engine = _build_arr_engine(config)
        movie = payload.get("movie") or {}
        for f in payload.get("renamedMovieFiles") or []:
            try:
                await engine.process_radarr_webhook(
                    {"eventType": "Rename", "movie": movie,
                     "movieFile": {"id": f.get("id"), "path": f.get("path")}},
                    storage, parse_srt)
            except Exception as e:
                logger.error(f"Radarr rename webhook: {f.get('path')} failed: {e}", exc_info=True)
    except Exception as e:
        logger.error(f"Radarr rename webhook processing failed: {e}", exc_info=True)


@router.post("/api/webhook/{source}")
async def playback_webhook(
    source: str,
    request: Request,
    token: Optional[str] = Query(None),
    x_omnisub_token: Optional[str] = Header(None),
):
    """Playback started in Plex, Tautulli, Jellyfin or Emby: queue the episode being watched and the next ones
    (services/playback.py). Carries the webhook token like the Sonarr/Radarr webhooks."""
    if source not in ("plex", "tautulli", "jellyfin", "emby"):
        raise HTTPException(status_code=404, detail="Not found")
    await asyncio.to_thread(_verify_webhook_token, token, x_omnisub_token)
    from services import playback
    content_type = request.headers.get("content-type", "")
    form = None
    if content_type.startswith("multipart/") or content_type.startswith("application/x-www-form-urlencoded"):
        raw_form = await request.form()
        form = {k: v for k, v in raw_form.items() if isinstance(v, str)}
        body = b""
    else:
        body = await request.body()
    payload = playback.payload_from_body(body, content_type, form)
    result = await asyncio.to_thread(playback.handle, source, payload)
    return result
