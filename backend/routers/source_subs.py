"""
Manual source-subtitle replace / search (Plan 17).

Phase A (implemented): upload a better source .srt for an episode, which replaces the
source, clears old translations, refreshes the fingerprint (so staleness forces a fresh
translation even if an old target is on disk), and enqueues a re-translation.

Phase B (stub): provider search — returns empty unless a provider is configured.
"""

import asyncio

from fastapi import APIRouter, UploadFile, HTTPException

from utils import storage
from utils.text_repair import decode_subtitle_bytes

router = APIRouter()


MAX_SUBTITLE_BYTES = 20 * 1024 * 1024   # a subtitle file is kilobytes; anything near this is not one


async def read_subtitle_upload(file: UploadFile) -> str:
    """An uploaded subtitle file as text, whatever its encoding (UTF-8, UTF-16, Windows code pages); 413 when it is
    far too large to be a subtitle, 400 when it cannot be decoded."""
    raw = await file.read(MAX_SUBTITLE_BYTES + 1)
    if len(raw) > MAX_SUBTITLE_BYTES:
        raise HTTPException(status_code=413, detail="That file is too large to be a subtitle (the limit is 20 MB).")
    return _decode(raw)


def _decode(raw: bytes) -> str:
    try:
        return decode_subtitle_bytes(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="Could not decode subtitle file (unknown encoding)")


def _finalize_source_upload_sync(project: str, episode: str, ep_meta: dict) -> str:
    ep_meta["arr_source_origin"] = "manual"
    storage.save_episode_metadata(project, episode, ep_meta)

    cp = storage.episode_dir(project, episode) / "checkpoint.json"
    if cp.exists():
        try:
            cp.unlink()
        except Exception:
            pass

    from services.queue_service import enqueue_translation, PRIORITY_MANUAL
    return enqueue_translation(project, episode, PRIORITY_MANUAL, {"force": True, "translation_type": "original"})


@router.post("/projects/{project}/episodes/{episode}/source/upload")
async def upload_source(project: str, episode: str, file: UploadFile):
    text = await read_subtitle_upload(file)
    from utils.source_clean import import_and_clean_srt
    try:
        res = await asyncio.to_thread(import_and_clean_srt, project, episode, text, filename=file.filename)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to import/clean subtitle: {e}")

    item_id = await asyncio.to_thread(_finalize_source_upload_sync, project, episode, res["metadata"])
    return {"status": "success", "line_count": res["line_count"], "job_id": f"bg_{item_id}"}


@router.get("/projects/{project}/episodes/{episode}/source/search")
async def search_source(project: str, episode: str):
    """Phase B stub — returns empty until a source-subtitle provider is configured."""
    config = storage.load_global_config()
    if not config.get("opensubtitles_api_key"):
        return {"candidates": [], "configured": False,
                "message": "No source-subtitle provider configured. Add an API key in Settings."}
    # Provider implementations plug in here (see plan 17, Phase B).
    return {"candidates": [], "configured": True}
