"""
System & Updates API Router
===========================
Endpoints for checking version status, updates (channel ``main`` = origin/main, or GitHub Releases),
runtime status, log files and server lifecycle management.
Backup & migration lives in routers/backup.py.
"""

import asyncio
import inspect
import logging
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from services import system_info
from services.update_service import (DOCKER_UPDATE_COMMANDS, UPDATE_CHANNELS, docker_image, install_kind,
                                     update_service)
from utils import storage
from utils.http_etag import conditional_json_response, etag_matches
from version import __version__

logger = logging.getLogger("omnisub.routers.system")

router = APIRouter(tags=["system"])


class ApplyUpdateRequest(BaseModel):
    force: bool = False
    target_tag: Optional[str] = None


class AutoUpdateConfigRequest(BaseModel):
    enabled: bool
    channel: Optional[str] = "auto"
    interval_hours: Optional[int] = 6


def _update_payload(status: dict) -> dict:
    """The update status the UI renders: the check result plus the installed version, release notes
    (the commit subjects on the main channel) and the update settings."""
    config = storage.load_global_config()
    kind = install_kind()
    installed = update_service.get_installed_release()
    latest_rel = status.get("latest_release") or {}
    commits = status.get("commits") or []
    notes = latest_rel.get("body") or "\n".join(f"- {c.get('message', '')}" for c in commits)
    return {
        **status,
        "tag_name": installed.get("tag_name") or status.get("current_commit"),
        "commit_sha": installed.get("commit_sha") or status.get("current_commit_full"),
        "installed_release": installed,
        "release_notes": notes,
        "published_at": latest_rel.get("published_at") or "",
        "html_url": latest_rel.get("html_url") or "",
        "auto_update_enabled": config.get("auto_update_enabled", False),
        "auto_update_interval_hours": config.get("auto_update_interval_hours", 6),
        "update_channel": config.get("update_channel", "auto"),
        "github_webhook_enabled": config.get("github_webhook_enabled", True),
        "has_webhook_secret": bool(config.get("github_webhook_secret")),
        # An update that waits for the work in progress (update_service.request_update_when_idle), and how
        # the last one ended when it did not restart the server.
        "pending_update": update_service.pending_update_info(),
        "last_deferred_update": update_service.last_deferred_update(),
        # How this copy is updated: "docker" (pull the new image), "git" (installed in place) or "folder".
        "install_kind": kind,
        "version": __version__,
        "repo": update_service.github_repo,
        "image": f"ghcr.io/{update_service.github_repo.split('/')[0].lower()}/omnisub",
        "image_tag": docker_image()["tag"] if kind == "docker" else None,
        "update_commands": DOCKER_UPDATE_COMMANDS if kind == "docker" else [],
    }


# ---------------------------------------------------------------------------
# System Version & Updates Endpoints
# ---------------------------------------------------------------------------

def _build_status_and_payload() -> tuple[dict, dict]:
    status = update_service.cached_status()
    payload = {**_update_payload(status), "stale": update_service.is_stale(status)}
    return status, payload


def _schedule_refresh(status: dict) -> None:
    fn = update_service.schedule_refresh
    try:
        fn(status)
    except TypeError:
        if len(inspect.signature(fn).parameters) == 0:
            fn()
        else:
            raise


@router.get("/api/system/version")
@router.get("/api/system/updates/status")
async def get_version_and_update_status(request: Request = None):
    """The last update check, served from the cache: this is called on every page load, so it never waits
    for the network (an old or missing result is refreshed in the background, at most every few minutes)."""
    status, payload = await asyncio.to_thread(_build_status_and_payload)
    _schedule_refresh(status)
    return conditional_json_response(request, payload)


@router.post("/api/system/updates/check")
async def check_updates_now():
    """Check now: `git fetch` on the main channel, GitHub Releases on the releases channel."""
    status = await update_service.check_for_updates(force=True)
    return {**_update_payload(status), "stale": False}


@router.post("/api/system/updates/apply")
async def apply_update_now(payload: Optional[ApplyUpdateRequest] = None):
    """Download latest release tag or commits, sync dependencies, and restart. While work is in progress the
    update waits for it instead (202, ``status: deferred``): new work is held at once, the work in hand is
    finished, then the update is installed. ``force`` installs now and cuts off what is in progress."""
    force = payload.force if payload else False
    target_tag = payload.target_tag if payload else None

    if target_tag is not None:
        result = await update_service.apply_update(force=force, target_tag=target_tag)
    else:
        result = await update_service.apply_update(force=force)
    if not result.get("success") and result.get("status") == "busy":
        if target_tag is not None:   # a release picked by tag is installed now or not at all
            raise HTTPException(status_code=409, detail=result.get("message"))
        answer = update_service.request_update_when_idle(source="Install button", hold_now=True, automatic=False)
        return JSONResponse(status_code=202, content={
            "success": False, "status": "deferred", "message": answer["message"], "busy": answer["busy"],
            "pending_update": answer["pending_update"],
        })
    if not result.get("success") and result.get("status") in ("local_changes", "local_commits", "wrong_branch",
                                                               "already_updating", "docker", "not_git", "up_to_date"):
        raise HTTPException(status_code=409, detail=result.get("message"))
    if not result.get("success"):
        raise HTTPException(
            status_code=500,
            detail=result.get("message", "Failed to apply update.")
        )
    return result


@router.delete("/api/system/updates/pending")
async def cancel_pending_update():
    """Drop the update that waits for the work in progress, and let new work start again."""
    result = update_service.cancel_pending_update()
    if not result["cancelled"] and update_service.pending_update_info() is not None:
        raise HTTPException(status_code=409, detail=result["message"])
    return result


@router.get("/api/system/auto-update")
async def get_auto_update_config():
    """Get auto-update settings."""
    config = storage.load_global_config()
    return {
        "auto_update_enabled": config.get("auto_update_enabled", False),
        "auto_update_interval_hours": config.get("auto_update_interval_hours", 6),
        "update_channel": config.get("update_channel", "auto"),
    }


@router.post("/api/system/auto-update")
async def set_auto_update_config(payload: AutoUpdateConfigRequest):
    """Update auto-update settings."""
    channel = (payload.channel or "auto").strip().lower()
    if channel not in UPDATE_CHANNELS:
        raise HTTPException(status_code=422, detail=f"channel must be one of: {', '.join(UPDATE_CHANNELS)}")
    storage.save_global_config({
        "auto_update_enabled": payload.enabled,
        "update_channel": channel,
        "auto_update_interval_hours": payload.interval_hours or 6,
    })
    return {
        "success": True,
        "auto_update_enabled": payload.enabled,
        "update_channel": channel,
        "auto_update_interval_hours": payload.interval_hours or 6,
    }


@router.post("/api/system/restart")
async def restart_server(background_tasks: BackgroundTasks):
    """Manually restart the Omnisub server (exit code 42 under the supervisor, which starts it again)."""
    background_tasks.add_task(update_service.trigger_restart, 1.0)
    return {"status": "restarting", "message": "Server restart initiated."}


# ---------------------------------------------------------------------------
# Runtime status & logs
# ---------------------------------------------------------------------------

@router.get("/api/system/status")
async def system_status(request: Request):
    """Version, uptime, port, URL base, data dir, supervisor, tools, agent runner and free disk space."""
    app = request.app
    return await asyncio.to_thread(
        system_info.collect_status, getattr(app, "version", ""), getattr(app.state, "url_base", None)
    )


@router.get("/api/system/logs/list")
async def list_log_files():
    return {"logs": system_info.list_logs()}


@router.get("/api/system/logs")
async def get_log(name: str = "omnisub", lines: int = system_info.DEFAULT_LINES, request: Request = None):
    """The last ``lines`` (1..5000) of a whitelisted log file."""
    if name not in system_info.LOG_FILES:
        raise HTTPException(status_code=404, detail=f"Unknown log '{name}'. Available: {', '.join(system_info.LOG_FILES)}")
    try:
        etag: Optional[str] = None
        if request is not None:
            etag = await asyncio.to_thread(system_info.log_etag, name, lines)
            if etag_matches(request.headers.get("if-none-match"), etag):
                return Response(status_code=304, headers={"ETag": etag})
        body = await asyncio.to_thread(system_info.read_log, name, lines)
        return conditional_json_response(request, body, etag=etag)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"The log '{name}' has not been written yet.")


@router.get("/api/system/metrics")
async def get_release_metrics(days: int = 30):
    """Per-release, per-engine (Gemini API & agy) efficiency, cost, quality, and quota metrics."""
    from utils import telemetry
    clamped_days = max(1, min(365, int(days)))
    return await asyncio.to_thread(telemetry.release_metrics, clamped_days)

