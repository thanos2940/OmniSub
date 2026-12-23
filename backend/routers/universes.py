"""Universes: shows of one franchise that share a glossary, a context guide and characters (services/universe.py)."""

import asyncio
from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from services import universe as uv
from utils.http_etag import conditional_json_response

router = APIRouter()


class CreateUniverseRequest(BaseModel):
    name: str
    target_language: Optional[str] = None
    members: List[str] = []


class MembersRequest(BaseModel):
    add: List[str] = []
    remove: List[str] = []


class ShareTermsRequest(BaseModel):
    terms: List[Dict]


def _run(fn, *args):
    try:
        return fn(*args)
    except uv.UniverseError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/api/universes")
async def list_universes():
    """Every universe with the projects linked to it."""
    return await asyncio.to_thread(uv.list_universes)


@router.post("/api/universes")
async def create_universe(request: CreateUniverseRequest):
    """A new universe, with the given projects linked to it."""
    return await asyncio.to_thread(_run, uv.create, request.name, request.target_language, request.members)


@router.get("/api/projects/{project_name}/universe")
async def universe_overview(project_name: str, lightweight: bool = False, request: Request = None):
    """The universe a project belongs to (or is): its shows, the terms worth sharing and the conflicts."""
    fn = uv.membership if lightweight else uv.overview
    payload = await asyncio.to_thread(_run, fn, project_name)
    return conditional_json_response(request, payload)


@router.post("/api/projects/{project_name}/universe/members")
async def change_members(project_name: str, request: MembersRequest):
    """Link projects to this universe (``add``) or take them out (``remove``)."""
    def change():
        linked = uv.link(project_name, request.add) if request.add else []
        removed = uv.unlink(project_name, request.remove) if request.remove else []
        return {"linked": linked, "removed": removed, "members": uv.members(project_name)}
    return await asyncio.to_thread(_run, change)


@router.post("/api/projects/{project_name}/universe/share-terms")
async def share_terms(project_name: str, request: ShareTermsRequest):
    """Put terms into this universe's glossary; the shows' identical copies are dropped so they inherit them."""
    return await asyncio.to_thread(_run, uv.share_terms, project_name, request.terms)
