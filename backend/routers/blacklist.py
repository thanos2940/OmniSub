"""Blacklist endpoints (Plan 14)."""

import asyncio
from typing import Optional
from fastapi import APIRouter
from pydantic import BaseModel

from utils import blacklist

router = APIRouter()


class BlacklistAdd(BaseModel):
    line_index: int
    bad_target: str
    reason: Optional[str] = ""
    source_text: Optional[str] = ""


def _clear_review_flag_and_export_sync(project: str, episode: str, line_index: int) -> None:
    from utils import storage
    from services.translation_service import auto_export_translated_subtitle

    ep = storage.load_episode(project, episode)
    if ep and ep.get("data") and 0 <= line_index < len(ep["data"]):
        cue = ep["data"][line_index]
        if cue.get("needs_review"):
            cue.pop("needs_review", None)
            cue.pop("review_issues", None)
            cue.pop("review_scores", None)
            ep_meta = storage.load_episode_metadata(project, episode) or {}
            storage.save_episode(project, episode, ep["data"], ep_meta)
            try:
                auto_export_translated_subtitle(project, episode, ep["data"], ep_meta, force=True)
            except Exception:
                pass


@router.get("/projects/{project}/blacklist")
async def get_blacklist(project: str):
    items = await asyncio.to_thread(blacklist.for_project, project)
    return {"items": items}


@router.post("/projects/{project}/episodes/{episode}/blacklist")
async def add_blacklist(project: str, episode: str, body: BlacklistAdd):
    await asyncio.to_thread(
        blacklist.add,
        project,
        episode,
        body.line_index,
        body.source_text,
        body.bad_target,
        body.reason,
    )
    return {"status": "success"}


@router.post("/projects/{project}/episodes/{episode}/blacklist-retry")
async def blacklist_and_retry(project: str, episode: str, body: BlacklistAdd):
    """Record the bad target and retranslate only the affected line."""
    await asyncio.to_thread(
        blacklist.add,
        project,
        episode,
        body.line_index,
        body.source_text,
        body.bad_target,
        body.reason,
    )
    from routers.episodes import retranslate_single_line

    resp = await retranslate_single_line(project, episode, {"line_index": body.line_index})
    await asyncio.to_thread(_clear_review_flag_and_export_sync, project, episode, body.line_index)
    return resp


@router.delete("/projects/{project}/blacklist")
async def clear_blacklist(project: str, episode: Optional[str] = None):
    removed = await asyncio.to_thread(blacklist.clear, project, episode)
    return {"status": "success", "removed": removed}
