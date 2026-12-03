"""Blacklist endpoints (Plan 14)."""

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


@router.get("/projects/{project}/blacklist")
async def get_blacklist(project: str):
    return {"items": blacklist.for_project(project)}


@router.post("/projects/{project}/episodes/{episode}/blacklist")
async def add_blacklist(project: str, episode: str, body: BlacklistAdd):
    blacklist.add(project, episode, body.line_index, body.source_text, body.bad_target, body.reason)
    return {"status": "success"}


@router.post("/projects/{project}/episodes/{episode}/blacklist-retry")
async def blacklist_and_retry(project: str, episode: str, body: BlacklistAdd):
    """Record the bad target and retranslate only the affected line."""
    blacklist.add(project, episode, body.line_index, body.source_text, body.bad_target, body.reason)
    from routers.episodes import retranslate_single_line
    from utils import storage
    from services.translation_service import auto_export_translated_subtitle

    resp = await retranslate_single_line(project, episode, {"line_index": body.line_index})
    ep = storage.load_episode(project, episode)
    if ep and ep.get("data") and 0 <= body.line_index < len(ep["data"]):
        cue = ep["data"][body.line_index]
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
    return resp


@router.delete("/projects/{project}/blacklist")
async def clear_blacklist(project: str, episode: Optional[str] = None):
    removed = blacklist.clear(project, episode)
    return {"status": "success", "removed": removed}
