"""
Unified health/status endpoint (Plan 16).

Aggregates the checks that are otherwise scattered across the integration test
endpoints into one pass/fail view: Gemini API key, Sonarr, Radarr, path mappings + media
write access, the background worker, disk space, and webhook configuration.
"""

import asyncio
import shutil
import logging
from pathlib import Path
from typing import Dict, Any, List, Optional

from fastapi import APIRouter

from utils import storage
from utils.media_roots import runtime_roots, validate_runtime_path_in_roots
from routers.settings import get_api_key, has_api_key, verify_gemini_key
from integrations.sonarr import SonarrConfig, test_connection as sonarr_test
from integrations.radarr import RadarrConfig, test_connection as radarr_test
from integrations.path_resolver import PathResolver

router = APIRouter()
logger = logging.getLogger("omnisub.health")


async def _verify_api_key() -> Dict[str, Any]:
    key = get_api_key()
    if not key:
        return {"valid": None, "error": None}
    return await verify_gemini_key(key)


def _ok(passed: bool, detail: str = "", hint: str = "") -> Dict[str, Any]:
    return {"status": "pass" if passed else "fail", "detail": detail, "hint": hint}


_MAX_MEDIA_DIR_PROBES = 10
_MAX_MEDIA_EPISODES_PER_PROJECT = 5
_MAX_MEDIA_EPISODE_READS = 50


def _sample_media_dir(
    allowed_roots: Optional[List[Path]] = None,
    *,
    max_dir_probes: int = _MAX_MEDIA_DIR_PROBES,
    max_episodes_per_project: int = _MAX_MEDIA_EPISODES_PER_PROJECT,
    max_episode_reads: int = _MAX_MEDIA_EPISODE_READS,
) -> str:
    """Find one resolved media directory from synced episodes (for a write test).

    With *allowed_roots* (strict media roots) a folder outside them is skipped, not returned."""
    probed_dirs: set[str] = set()
    total_reads = 0

    for p in storage.list_projects():
        if total_reads >= max_episode_reads or len(probed_dirs) >= max_dir_probes:
            break
        project_reads = 0
        for ep in storage.list_episodes(p):
            if (
                project_reads >= max_episodes_per_project
                or total_reads >= max_episode_reads
                or len(probed_dirs) >= max_dir_probes
            ):
                break
            project_reads += 1
            total_reads += 1
            meta = storage.load_episode_metadata(p, ep) or {}
            mp = meta.get("arr_media_path")
            if not mp:
                continue
            parent = str(Path(mp).parent)
            if parent in probed_dirs:
                continue
            probed_dirs.add(parent)
            ok, _, _ = validate_runtime_path_in_roots(
                parent, allowed_roots, must_exist=True, expect_dir=True
            )
            if ok and Path(parent).exists():
                return parent
    return ""


def _write_test(media_dir: str, allowed_roots: Optional[List[Path]]) -> Dict[str, Any]:
    """Write and remove a probe file in *media_dir*, unless the folder or the probe path is unsafe."""
    probe = Path(media_dir) / ".omnisub_write_test"
    try:
        ok, _, reason = validate_runtime_path_in_roots(media_dir, allowed_roots, must_exist=True, expect_dir=True)
        if ok:
            ok, _, reason = validate_runtime_path_in_roots(probe, allowed_roots, must_exist=False, expect_dir=False)
        if ok and probe.is_symlink():
            ok, reason = False, "path is a symlink"
        if not ok:
            return _ok(
                False,
                f"write test refused: {reason}",
                "Check the path mappings, and remove a linked .omnisub_write_test from the media folder.",
            )
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return _ok(True, f"writable: {media_dir}")
    except Exception as e:
        return _ok(
            False,
            f"cannot write to {media_dir}: {e}",
            "The worker must write .srt next to media — fix permissions/mount.",
        )


def _check_paths(config: Dict[str, Any]) -> Dict[str, Any]:
    mappings = config.get("arr_path_mappings", []) or []
    resolver = PathResolver(mappings)
    results = []
    for m in mappings:
        remote = m.get("remote", "")
        local = m.get("local", "")
        reachable = resolver.is_reachable(local) if local else False
        results.append({
            "remote": remote,
            "local": local,
            "status": "pass" if reachable else "fail",
            "hint": "" if reachable else "Local path unreachable — check the mapping/mount.",
        })
    # Write test in a real media directory
    write = {"status": "skip", "detail": "no synced media directory found", "hint": ""}
    allowed_roots = runtime_roots(config)
    media_dir = _sample_media_dir(allowed_roots)
    if media_dir:
        write = _write_test(media_dir, allowed_roots)
    return {"mappings": results, "write_test": write}


@router.get("/api/health/full")
async def full_health() -> Dict[str, Any]:
    config = await asyncio.to_thread(storage.load_global_config)
    out: Dict[str, Any] = {}

    # API Key check: strictly required for Google Gemini cloud architecture
    async def _check_api_key() -> Dict[str, Any]:
        try:
            key_ok = has_api_key()
            if key_ok:
                # Present is not the same as working: a revoked or mistyped key passed this
                # check while every translation failed. The verdict is cached (10 min).
                verdict = await _verify_api_key()
                if verdict.get("valid") is False:
                    return {
                        "status": "fail",
                        "detail": "rejected by Gemini",
                        "hint": f"Gemini refused the key ({verdict.get('error')}). Replace it in Settings.",
                    }
                elif verdict.get("valid") is None:
                    return _ok(True, "configured (Gemini unreachable — could not verify)")
                else:
                    return _ok(True, "configured")
            else:
                return {
                    "status": "fail",
                    "detail": "missing",
                    "hint": "Set the Google Gemini API key in Settings (Required for translation pipelines).",
                }
        except Exception as e:
            return _ok(False, str(e))

    # Sonarr / Radarr (concurrent, guarded)
    async def _arr(test_fn, cfg_cls, url_key, key_key, enabled_key, default_url):
        if not config.get(key_key):
            return {"status": "skip", "detail": "not configured", "enabled": config.get(enabled_key, False)}
        try:
            res = await test_fn(cfg_cls(base_url=config.get(url_key, default_url), api_key=config.get(key_key, "")))
            return {
                "status": "pass" if res.get("connected") else "fail",
                "detail": res.get("version") or res.get("error", ""),
                "enabled": config.get(enabled_key, False),
                "hint": "" if res.get("connected") else "Check URL/API key/reachability.",
            }
        except Exception as e:
            return _ok(False, str(e))

    async def _check_paths_async() -> Dict[str, Any]:
        try:
            return await asyncio.to_thread(_check_paths, config)
        except Exception as e:
            return _ok(False, str(e))

    # Worker + queue
    async def _check_worker() -> Dict[str, Any]:
        try:
            from services.background_worker import worker
            from utils.translation_queue import TranslationQueue
            summary = await asyncio.to_thread(lambda: TranslationQueue().get_summary())
            running = bool(worker.running_task and not worker.running_task.done())
            return {
                "status": "pass" if running else "fail",
                "running": running,
                "paused": config.get("queue_worker_paused", False),
                "queue": summary,
                "hint": "" if running else "Background worker is not running — restart the backend.",
            }
        except Exception as e:
            return _ok(False, str(e))

    # ffmpeg (embedded subtitle extraction)
    async def _check_ffmpeg() -> Dict[str, Any]:
        try:
            from integrations.embedded_subs import tools_status
            if not config.get("embedded_extraction_enabled", False):
                return {
                    "status": "skip",
                    "detail": "embedded extraction disabled",
                    "hint": "Enable it in Settings to extract subtitles muxed into media files.",
                }
            status = await asyncio.to_thread(tools_status, config)
            return {
                "status": "pass" if status["available"] else "fail",
                "detail": status["ffmpeg"] or "ffmpeg/ffprobe not found",
                "hint": "" if status["available"] else "Install ffmpeg or set ffmpeg_path in Settings — extraction is skipped without it.",
            }
        except Exception as e:
            return _ok(False, str(e))

    # Disk
    async def _check_disk() -> Dict[str, Any]:
        try:
            usage = await asyncio.to_thread(shutil.disk_usage, str(storage.PROJECTS_DIR))
            free_gb = round(usage.free / (1024 ** 3), 1)
            return _ok(
                free_gb > 1.0,
                f"{free_gb} GB free",
                "" if free_gb > 1.0 else "Low disk space for translations/checkpoints.",
            )
        except Exception as e:
            return _ok(False, str(e))

    (
        out["api_key"],
        out["sonarr"],
        out["radarr"],
        out["paths"],
        out["worker"],
        out["ffmpeg"],
        out["disk"],
    ) = await asyncio.gather(
        _check_api_key(),
        _arr(sonarr_test, SonarrConfig, "sonarr_url", "sonarr_api_key", "sonarr_enabled", "http://localhost:8989"),
        _arr(radarr_test, RadarrConfig, "radarr_url", "radarr_api_key", "radarr_enabled", "http://localhost:7878"),
        _check_paths_async(),
        _check_worker(),
        _check_ffmpeg(),
        _check_disk(),
    )

    # Webhooks
    secret = (config.get("webhook_secret") or "").strip()
    out["webhooks"] = {
        "status": "pass" if secret else "warn",
        "secured": bool(secret),
        "webhook_secret_configured": bool(secret),
        "sonarr_url": "/api/webhook/sonarr",
        "radarr_url": "/api/webhook/radarr",
        "hint": "" if secret else "No webhook_secret set — Sonarr/Radarr webhooks will be rejected until you set one in Settings.",
    }
    out["webhook_secret_configured"] = bool(secret)

    statuses = [v.get("status") for v in out.values() if isinstance(v, dict)]
    out["overall"] = "fail" if "fail" in statuses else ("warn" if "warn" in statuses else "pass")
    return out
