"""Cross-episode consistency endpoints (Plan 12)."""

import asyncio
from typing import Any, Dict, List, Optional, Tuple
from fastapi import APIRouter, BackgroundTasks, Request, Response
from pydantic import BaseModel

from utils import storage, consistency
from utils.http_etag import conditional_json_response, etag_matches
from utils.jobs_manager import create_job
from utils.project_scan_cache import (
    collect_episode_data_stats,
    compute_fingerprint,
    get_scan_cache_entry,
    make_scan_etag,
    project_json_stat,
    put_scan_cache_entry,
    resolved_projects_root,
)

router = APIRouter()


class ConsistencyFix(BaseModel):
    terms: List[str]               # source terms to re-canonicalize
    model: Optional[str] = None


def _build_consistency_fingerprint(
    project: str,
    episodes: List[str],
    terms: List[Tuple[str, str, bool, bool, str]],
    target_lang: str,
    morphology_normalization: bool,
    morphology_stemming: bool,
) -> str:
    return compute_fingerprint(
        {
            "project_stat": project_json_stat(project),
            "meta_version": storage.get_metadata_cache_version(),
            "terms": terms,
            "target_language": target_lang,
            "morphology_normalization": morphology_normalization,
            "morphology_stemming": morphology_stemming,
            "episodes": collect_episode_data_stats(project, episodes),
        }
    )


def _get_consistency_cached(
    project: str,
    if_none_match: Optional[str],
) -> Tuple[Optional[Dict[str, Any]], str, bool]:
    projects_root = resolved_projects_root()
    meta = storage.load_effective_project_metadata(project)
    terms = [
        (
            t["term"],
            t["translation"],
            bool(t.get("case_sensitive", False)),
            bool(t.get("keep_original", False)),
            (t.get("sense") or "").strip(),
        )
        for t in (meta.get("glossary") or {}).get("terms", []) or []
        if t.get("term") and t.get("translation")
    ]
    target_lang = meta.get("target_language", "Greek")
    config = storage.load_global_config()
    morphology_normalization = bool(config.get("morphology_normalization", True))
    morphology_stemming = bool(config.get("morphology_stemming", True))
    episodes = storage.list_episodes(project)

    fingerprint = _build_consistency_fingerprint(
        project,
        episodes,
        terms,
        target_lang,
        morphology_normalization,
        morphology_stemming,
    )
    etag = make_scan_etag("consistency", fingerprint)

    if if_none_match and etag_matches(if_none_match, etag):
        return None, etag, True

    cached = get_scan_cache_entry(projects_root, project, "consistency", (), fingerprint)
    if cached is not None:
        cached_payload, cached_etag = cached
        return cached_payload, cached_etag, False

    payload = consistency.build_report(project)

    # Re-stat after load_episode in case legacy data.json self-healed on disk.
    post_fingerprint = _build_consistency_fingerprint(
        project,
        episodes,
        terms,
        target_lang,
        morphology_normalization,
        morphology_stemming,
    )
    post_etag = make_scan_etag("consistency", post_fingerprint)
    put_scan_cache_entry(projects_root, project, "consistency", (), post_fingerprint, post_etag, payload)
    return payload, post_etag, False


@router.get("/projects/{project}/consistency")
async def get_consistency(project: str, request: Request = None):
    if_none_match = request.headers.get("if-none-match") if request is not None else None
    payload, etag, not_modified = await asyncio.to_thread(
        _get_consistency_cached, project, if_none_match
    )
    if not_modified and request is not None:
        return Response(status_code=304, headers={"ETag": etag})
    return conditional_json_response(request, payload, etag=etag)


from utils.model_resolver import resolve_model

@router.post("/projects/{project}/consistency/fix")
async def fix_consistency(project: str, body: ConsistencyFix, background_tasks: BackgroundTasks):
    """Targeted retranslation of scenes containing the drifting terms.

    The glossary already holds the canonical target, so re-translating the affected
    scenes enforces it.
    """
    metadata = await asyncio.to_thread(storage.load_effective_project_metadata, project)
    model = body.model or resolve_model("translation", metadata)
    job_id = create_job("consistency_fix", project_name=project)
    from services.translation_service import _process_targeted_retranslation
    background_tasks.add_task(_process_targeted_retranslation, job_id, project, body.terms, model)
    return {"job_id": job_id}
