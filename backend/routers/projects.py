import asyncio
import inspect
import logging
from typing import Any, List, Dict, Optional, Tuple
from fastapi import APIRouter, HTTPException, BackgroundTasks, Request, Response
from pydantic import BaseModel
from utils import storage
from utils.http_etag import conditional_json_response, etag_matches
from utils.project_scan_cache import (
    collect_episode_data_stats,
    compute_fingerprint,
    get_scan_cache_entry,
    make_scan_etag,
    project_json_stat,
    put_scan_cache_entry,
    resolved_projects_root,
)
from utils.token_helper import estimate_tokens, estimate_glossary_tokens, get_base_instruction_tokens
from utils.model_resolver import resolve_model
from utils.structured_output import use_structured_output
from utils.cache_manager import (
    invalidate_cache_async as _invalidate_translation_cache,
    invalidate_project_tree_async,
)
from utils.jobs_manager import create_job
from services.translation_service import _process_targeted_retranslation
from adk_config import adk_session_manager
from routers.schemas import (
    CreateProjectRequest, ImportRequest, TestTranslationRequest, PromoteTermRequest,
    ArrSyncRequest, BatchPromoteTermsRequest, BatchSuppressTermsRequest,
    BatchRevertTermsRequest, HarvestTermsRequest
)
from routers.settings import validate_api_key

router = APIRouter()

class ProjectPriorityRequest(BaseModel):
    priority: str


class BulkProjectPriorityRequest(BaseModel):
    projects: List[str]
    priority: str


class ProjectArrDisabledRequest(BaseModel):
    arr_disabled: bool


def _get_projects_list():
    return storage.list_project_summaries()


@router.get("/projects")
@router.get("/api/projects")
async def list_projects():
    import asyncio
    return await asyncio.to_thread(_get_projects_list)


@router.get("/api/library")
async def library(request: Request = None):
    """The Library page in one small answer: every project grouped (series, movies, other, ignored) with only the
    fields a row shows and its episode counts (storage.get_library). Per-show queue counts come with the activity
    snapshot (``by_project``), so the page needs no queue listing."""
    payload, etag = await asyncio.to_thread(storage.get_library_with_etag)
    return conditional_json_response(request, payload, etag=etag)


@router.post("/projects")
@router.post("/api/projects")
async def create_project(request: CreateProjectRequest):
    is_anime = (bool(request.is_anime) or (request.type or "").lower() == "anime"
                or (request.is_anime is None and "anime" in request.name.lower()))
    metadata = {
        "show_name": request.name,
        "target_language": request.target_language,
        "parent_project": request.parent_project,
        "type": request.type,
        "series_type": "anime" if is_anime else "standard",
        "is_anime": is_anime,
        "translation_priority": "normal",
        "arr_disabled": False,
        "glossary": {"terms": []},
        "context_guide": ""
    }
    return storage.create_project(request.name, metadata)


@router.put("/projects/{project_name}/priority")
@router.put("/api/projects/{project_name}/priority")
async def update_project_priority_endpoint(project_name: str, payload: ProjectPriorityRequest):
    priority = (payload.priority or "").lower().strip()
    if priority not in {"high", "normal", "low", "ignored"}:
        raise HTTPException(status_code=400, detail=f"Invalid priority tier: {payload.priority}. Must be one of: high, normal, low, ignored")
    
    proj_meta = storage.load_project_metadata(project_name)
    if proj_meta is None:
        raise HTTPException(status_code=404, detail=f"Project '{project_name}' not found")
    
    proj_meta["translation_priority"] = priority
    proj_meta["arr_disabled"] = (priority == "ignored")
    storage.save_project_metadata(project_name, proj_meta)
    
    from utils.translation_queue import get_translation_queue
    queue_changes = get_translation_queue().update_project_priority(project_name, priority)
    
    return {
        "status": "success",
        "project": project_name,
        "translation_priority": priority,
        "arr_disabled": (priority == "ignored"),
        "queue_changes": queue_changes,
    }


@router.post("/projects/bulk-priority")
@router.post("/api/projects/bulk-priority")
def bulk_update_project_priority(payload: BulkProjectPriorityRequest):
    priority = (payload.priority or "").lower().strip()
    if priority not in {"high", "normal", "low", "ignored"}:
        raise HTTPException(status_code=400, detail=f"Invalid priority tier: {payload.priority}. Must be one of: high, normal, low, ignored")
    
    from utils.translation_queue import get_translation_queue
    queue = get_translation_queue()
    total_changes = {"updated": 0, "cancelled": 0}
    updated_count = 0
    
    for project_name in payload.projects:
        proj_meta = storage.load_project_metadata(project_name)
        if proj_meta is None:
            continue
        proj_meta["translation_priority"] = priority
        proj_meta["arr_disabled"] = (priority == "ignored")
        storage.save_project_metadata(project_name, proj_meta)
        changes = queue.update_project_priority(project_name, priority)
        total_changes["updated"] += changes.get("updated", 0)
        total_changes["cancelled"] += changes.get("cancelled", 0)
        updated_count += 1
        
    return {
        "status": "success",
        "updated_projects": updated_count,
        "translation_priority": priority,
        "queue_changes": total_changes,
    }


@router.put("/projects/{project_name}/arr-disabled")
@router.put("/api/projects/{project_name}/arr-disabled")
async def set_project_arr_disabled_endpoint(project_name: str, payload: ProjectArrDisabledRequest):
    proj_meta = storage.load_project_metadata(project_name)
    if proj_meta is None:
        raise HTTPException(status_code=404, detail=f"Project '{project_name}' not found")
        
    is_disabled = bool(payload.arr_disabled)
    proj_meta["arr_disabled"] = is_disabled
    if is_disabled:
        proj_meta["ignored_by_user"] = True
    storage.save_project_metadata(project_name, proj_meta)  # re-enabling restores the earlier tier
    priority = proj_meta["translation_priority"]
    
    from utils.translation_queue import get_translation_queue
    queue_changes = get_translation_queue().update_project_priority(project_name, priority)
    
    return {
        "status": "success",
        "project": project_name,
        "arr_disabled": is_disabled,
        "translation_priority": priority,
        "queue_changes": queue_changes,
    }


@router.get("/projects/{project_name}/token-summary")
async def get_project_token_summary(project_name: str, request: Request = None):
    metadata = storage.load_project_metadata(project_name)
    if not metadata:
        raise HTTPException(status_code=404, detail="Project not found")
    
    glossary = metadata.get("glossary", {"terms": []})
    context = metadata.get("context_guide", "")
    target_language = metadata.get("target_language") or "English"
    model = resolve_model("translation", metadata)
    structured = use_structured_output(model)

    glossary_tokens = estimate_glossary_tokens(glossary)
    context_tokens = estimate_tokens(context)
    base_instructions = get_base_instruction_tokens(
        target_language=target_language,
        structured=structured,
    )
    
    payload = {
        "glossary_tokens": glossary_tokens,
        "context_tokens": context_tokens,
        "base_instruction_tokens": base_instructions,
        "total_static_tokens": glossary_tokens + context_tokens + base_instructions
    }
    return conditional_json_response(request, payload)


@router.get("/projects/{project_name}")
@router.get("/api/projects/{project_name}")
async def get_project(project_name: str, request: Request = None):
    metadata = storage.load_resolved_project_metadata(project_name)
    if not metadata:
        raise HTTPException(status_code=404, detail="Project not found")
    prio = getattr(storage, "resolve_project_priority", lambda m: m.get("translation_priority", "normal"))(metadata)
    metadata["translation_priority"] = prio
    metadata["arr_disabled"] = (prio == "ignored")
    metadata["skip_marker_folder"] = await asyncio.to_thread(_skip_marker_folder, metadata)
    try:
        from services import universe as uv
        u_info = await asyncio.to_thread(uv.membership, project_name)
        metadata["universe"] = u_info.get("universe")
        metadata["is_universe"] = bool(u_info.get("is_universe"))
        metadata["universe_show_name"] = u_info.get("universe_show_name")
    except Exception:
        metadata["universe"] = None
        metadata["is_universe"] = metadata.get("type") == "parent"
        metadata["universe_show_name"] = None
    return conditional_json_response(request, metadata)


def _skip_marker_folder(metadata: dict):
    """The folder of an .omnisub-skip file that applies to this show or movie (utils/skip_marker.py), or None."""
    try:
        from integrations.path_resolver import PathResolver
        from utils import skip_marker
        remote = metadata.get("arr_path")
        if not remote:
            return None
        local = PathResolver(storage.load_global_config().get("arr_path_mappings", [])).resolve(remote)
        return skip_marker.marked_folder(local)
    except Exception:
        return None


@router.post("/projects/{project_name}/test-translation")
async def test_project_translation(project_name: str, request: TestTranslationRequest):
    validate_api_key()
    metadata = storage.load_project_metadata(project_name)
    if not metadata:
        raise HTTPException(status_code=404, detail="Project not found")
    
    glossary = metadata.get("glossary", {"terms": []})
    target_lang = metadata.get("target_language", "English")
    context_guide = metadata.get("context_guide", "")
    
    model_name = request.model_name or resolve_model("translation", metadata)
    # Unset sampling stays unset: the model uses Google's defaults.
    temperature = request.temperature if request.temperature is not None else storage.get_project_setting(metadata, "temperature")
    top_k = request.top_k if request.top_k is not None else storage.get_project_setting(metadata, "top_k")
    top_p = request.top_p if request.top_p is not None else storage.get_project_setting(metadata, "top_p")
    
    from adk_agents.translator_agent import create_translator_agent
    from adk_agents import run_adk_agent_rate_limited
    from utils.translation_rules import resolve_style_preferences
    from utils.work_origin import is_japanese_work
    import re
    
    agent = create_translator_agent(
        model_name=model_name,
        glossary=glossary,
        target_language=target_lang,
        context_guide=context_guide,
        temperature=temperature,
        top_k=top_k,
        top_p=top_p,
        japanese_work=is_japanese_work(metadata),
        **resolve_style_preferences(metadata),
    )
    
    chunk_input = "\n".join([f"{j+1}: {line}" for j, line in enumerate(request.lines)])
    prompt = f"Translate these subtitles to {target_lang}:\n\n{chunk_input}"
    
    response_text = await run_adk_agent_rate_limited(
        agent,
        prompt,
        model_name=model_name,
        prefix="test",
        user_id="test_user",
    )

    reasoning = ""
    reasoning_match = re.search(
        r'(?:<internal_reasoning>|<\|channel>thought\s*)(.*?)(?:</internal_reasoning>|<channel\|>)',
        response_text,
        re.DOTALL
    )
    if reasoning_match:
        reasoning = reasoning_match.group(1).strip()
    
    lines_out = []
    line_matches = re.finditer(r'<line\s+index=["\']?(\d+)["\']?>\s*(.*?)\s*(?:</line>|(?=<line)|$)', response_text, re.DOTALL)
    for match in line_matches:
        lines_out.append({
            "index": int(match.group(1)),
            "text": match.group(2).strip()
        })
        
    return {
        "reasoning": reasoning,
        "translations": lines_out,
        "raw": response_text if not lines_out else None
    }


# Project fields the server keeps for itself. A client's PUT may not set them: they carry the identity of
# the title (which Sonarr/Radarr entry and folder it is), sync bookkeeping and derived caches, and a wrong
# value sends later syncs and exports to the wrong place.
_SERVER_OWNED_PROJECT_KEYS = frozenset({
    "name", "episodes", "bootstrapped_at", "bootstrap_error", "bootstrap_error_at", "song_lyrics_memory",
    "priority_before_ignore",
    "path", "media_path", "root_folder_path", "series_path", "folder",
})
_SERVER_OWNED_PROJECT_PREFIXES = ("arr_", "context_cache_", "bazarr_")
_CLIENT_ARR_KEYS = frozenset({"arr_disabled"})


def _client_project_fields(data: Dict) -> Dict:
    """``data`` without the server-owned fields (dropped, not refused, so an old client that echoes the
    whole project back keeps working)."""
    kept, dropped = {}, []
    for key, value in (data or {}).items():
        owned = key in _SERVER_OWNED_PROJECT_KEYS or (
            str(key).startswith(_SERVER_OWNED_PROJECT_PREFIXES) and key not in _CLIENT_ARR_KEYS)
        if owned:
            dropped.append(key)
        else:
            kept[key] = value
    if dropped:
        logging.getLogger(__name__).info("update_project: ignored server-owned fields %s", sorted(dropped))
    return kept


def _validate_project_settings(settings_data: object) -> None:
    """Check ``settings.auto_export_dir``; in strict mode (``strict_media_roots``) it must be in an allowed folder."""
    if not isinstance(settings_data, dict) or "auto_export_dir" not in settings_data:
        return
    raw_dir = settings_data.get("auto_export_dir")
    if raw_dir is None:
        return
    if not isinstance(raw_dir, str):
        raise HTTPException(status_code=400, detail="settings.auto_export_dir must be a string path.")
    if not raw_dir.strip():
        return
    if "\x00" in raw_dir:
        raise HTTPException(status_code=400, detail="settings.auto_export_dir is not a valid path.")
    from utils.media_roots import strict_media_roots
    from utils.paths import resolve_contained_dir
    if strict_media_roots() and resolve_contained_dir(raw_dir) is None:
        raise HTTPException(
            status_code=400,
            detail="settings.auto_export_dir must be inside a path mapping or the data folder (strict_media_roots is on).",
        )


def _check_parent(project_name: str, parent: Optional[str]) -> None:
    """A universe (``parent_project``) must exist and must not be the project itself or one of the projects that
    share it (that would be a loop)."""
    if not parent:
        return
    if parent == project_name:
        raise HTTPException(status_code=400, detail="A title cannot be its own universe.")
    if not storage.load_project_metadata(parent):
        raise HTTPException(status_code=400, detail=f"No project named {parent!r}.")
    if parent in storage.get_descendant_projects(project_name):
        raise HTTPException(status_code=400, detail=f"{parent!r} already shares {project_name!r}; that would make a loop.")


@router.put("/projects/{project_name}")
async def update_project(project_name: str, data: Dict, background_tasks: BackgroundTasks, global_save: bool = False):
    metadata = storage.load_project_metadata(project_name)
    if not metadata:
        raise HTTPException(status_code=404, detail="Project not found")
    data = _client_project_fields(data)
    if "parent_project" in data:
        _check_parent(project_name, data.get("parent_project"))
    if "settings" in data:
        _validate_project_settings(data.get("settings"))

    old_glossary = metadata.get("glossary", {}).get("terms", [])

    glossary_changed = "glossary" in data
    context_changed = "context_guide" in data

    # GET /projects returns the RESOLVED context (child + an appended
    # "--- Universe Context (parent) ---" block). If a client saves that back
    # verbatim, the child's stored context would compound the parent block on every
    # save and double-feed it to the translator. Strip the appended block here so
    # only the child's own context is persisted (this also self-heals any
    # already-compounded data). Inheritance is re-applied at read time by
    # load_resolved_project_metadata.
    if context_changed and metadata.get("parent_project"):
        data["context_guide"] = storage.strip_inherited_context(data.get("context_guide"))

    if glossary_changed:
        new_glossary = data.get("glossary", {})
        new_terms = new_glossary.get("terms", [])
        
        parent_name = metadata.get("parent_project")
        if parent_name:
            parent_meta = storage.load_project_metadata(parent_name)
            if parent_meta:
                parent_glossary = parent_meta.get("glossary", {})
                parent_terms = parent_glossary.get("terms", [])
                parent_term_map = {t.get("term", "").lower(): t for t in parent_terms if t.get("term")}
                
                child_local_terms = []
                parent_modified_terms = []
                
                for term_entry in new_terms:
                    term_name = term_entry.get("term", "")
                    if not term_name:
                        continue
                    term_lower = term_name.lower()
                    is_inherited = term_entry.get("inherited", False)
                    
                    if is_inherited and term_lower in parent_term_map:
                        parent_version = parent_term_map[term_lower]
                        modified = (
                            term_entry.get("translation") != parent_version.get("translation") or
                            term_entry.get("type") != parent_version.get("type") or
                            term_entry.get("gender") != parent_version.get("gender") or
                            term_entry.get("description") != parent_version.get("description") or
                            term_entry.get("keep_original") != parent_version.get("keep_original") or
                            term_entry.get("case_sensitive") != parent_version.get("case_sensitive") or
                            (term_entry.get("sense") or "") != (parent_version.get("sense") or "")
                        )
                        
                        if modified:
                            if global_save:
                                updated_parent_term = dict(term_entry)
                                updated_parent_term.pop("inherited", None)
                                updated_parent_term.pop("inherited_from", None)
                                parent_modified_terms.append(updated_parent_term)
                            else:
                                local_term = dict(term_entry)
                                local_term.pop("inherited", None)
                                local_term.pop("inherited_from", None)
                                child_local_terms.append(local_term)
                        # If not modified, it remains parent-only (not stored in child)
                    else:
                        local_term = dict(term_entry)
                        local_term.pop("inherited", None)
                        local_term.pop("inherited_from", None)
                        child_local_terms.append(local_term)
                        
                if global_save and parent_modified_terms:
                    updated_parent_terms = []
                    modified_map = {t["term"].lower(): t for t in parent_modified_terms}
                    for pt in parent_terms:
                        pt_lower = pt.get("term", "").lower()
                        if pt_lower in modified_map:
                            updated_parent_terms.append(modified_map[pt_lower])
                        else:
                            updated_parent_terms.append(pt)
                    parent_meta["glossary"] = {"terms": updated_parent_terms}
                    await _invalidate_translation_cache(parent_meta)
                    storage.save_project_metadata(parent_name, parent_meta)
                    await adk_session_manager.update_glossary(parent_name, parent_meta["glossary"])
                    
                data["glossary"] = {"terms": child_local_terms}
            else:
                for t in new_terms:
                    t.pop("inherited", None)
                    t.pop("inherited_from", None)
        else:
            for t in new_terms:
                t.pop("inherited", None)
                t.pop("inherited_from", None)
                
    if "settings" in data and "settings" in metadata:
        metadata["settings"].update(data["settings"])
        del data["settings"]
        
    metadata.update(data)
    
    affected_terms = set()
    if glossary_changed:
        new_glossary = metadata.get("glossary", {}).get("terms", [])
        old_map = {t.get("term", "").lower(): t for t in old_glossary if t.get("term")}
        
        for nt in new_glossary:
            term = nt.get("term", "")
            if not term:
                continue
            key = term.lower()
            if key not in old_map:
                affected_terms.add(term)
            else:
                ot = old_map[key]
                if (ot.get("translation") != nt.get("translation") or 
                    ot.get("gender") != nt.get("gender") or
                    ot.get("case_sensitive") != nt.get("case_sensitive") or
                    ot.get("keep_original") != nt.get("keep_original")):
                    affected_terms.add(term)
                    
    if glossary_changed or context_changed:
        # Clear parent cache metadata and cascade invalidation to all child and grandchild
        # descendant projects off the event loop, batching remote deletes in background threads.
        invalidated_descendants = await invalidate_project_tree_async(
            project_name,
            root_metadata=metadata,
        )
        for desc_name in invalidated_descendants:
            resolved_desc = await asyncio.to_thread(storage.load_resolved_project_metadata, desc_name)
            if resolved_desc:
                await adk_session_manager.update_glossary(desc_name, resolved_desc.get("glossary", {"terms": []}))
        
    storage.save_project_metadata(project_name, metadata)
    await adk_session_manager.update_glossary(project_name, metadata.get("glossary", {"terms": []}))

    if "translation_priority" in data or "arr_disabled" in data:
        prio = metadata.get("translation_priority", "normal")
        try:
            from utils.translation_queue import get_translation_queue
            get_translation_queue().update_project_priority(project_name, prio)
        except Exception:
            pass
    
    if affected_terms:
        # "Does this project have any translated episodes?" — answer from the index
        # (one query) instead of loading every episode's data.json on the event loop.
        has_translated_subs = False
        try:
            from utils import metadata_index
            cnt = metadata_index.count_translated(project_name)
            if cnt is None:
                # Index not populated for this project — fall back to a cheap metadata scan.
                has_translated_subs = any(
                    (storage.load_episode_metadata(project_name, ep) or {}).get("translated")
                    for ep in storage.list_episodes(project_name)
                )
            else:
                has_translated_subs = cnt > 0
        except Exception:
            has_translated_subs = True  # safe default: allow the retranslation to proceed

        if has_translated_subs:
            model = resolve_model("translation", metadata)
            job_id = create_job("retranslate_invalidated", project_name=project_name)
            background_tasks.add_task(
                _process_targeted_retranslation,
                job_id,
                project_name,
                list(affected_terms),
                model
            )
            metadata["job_id"] = job_id
        
    return metadata


@router.post("/projects/{project_name}/promote-term")
async def promote_term_to_parent(project_name: str, request: PromoteTermRequest):
    """Share one of a show's terms with its universe (services/universe.share_terms): the universe gets it, and the
    shows in it whose own copy says the same thing inherit it from now on."""
    term_dict = {
        "term": request.term.strip(),
        "translation": request.translation.strip(),
        "type": request.type or "other",
        "gender": request.gender or "unknown",
        "case_sensitive": True if request.case_sensitive is None else bool(request.case_sensitive),
        "keep_original": bool(request.keep_original),
        "description": request.description or "",
    }
    parent_name = await _share_with_parent(project_name, [term_dict])
    return {"status": "promoted", "parent_project": parent_name, "term": term_dict}


@router.post("/projects/{project_name}/promote-terms-batch")
async def promote_terms_batch(project_name: str, request: BatchPromoteTermsRequest):
    """Share several of a show's terms with its universe (see promote-term)."""
    terms = []
    for term_data in request.terms:
        term_name = str(term_data.get("term", "")).strip()
        if not term_name:
            continue
        terms.append({
            "term": term_name,
            "translation": term_data.get("translation", ""),
            "type": term_data.get("type", "other"),
            "gender": term_data.get("gender", "n/a"),
            "description": term_data.get("description", ""),
            "case_sensitive": term_data.get("case_sensitive", True),
            "keep_original": term_data.get("keep_original", False),
        })
    parent_name = await _share_with_parent(project_name, terms)
    return {"status": "promoted", "parent_project": parent_name, "count": len(terms)}


async def _share_with_parent(project_name: str, terms: List[Dict]) -> str:
    import asyncio
    from services import universe
    child_meta = storage.load_project_metadata(project_name)
    if not child_meta:
        raise HTTPException(status_code=404, detail="Project not found")
    parent_name = child_meta.get("parent_project")
    if not parent_name:
        raise HTTPException(status_code=400, detail="This show is not part of a universe")
    if not storage.load_project_metadata(parent_name):
        raise HTTPException(status_code=404, detail=f"The universe '{parent_name}' was not found")
    if terms:
        await asyncio.to_thread(universe.share_terms, parent_name, terms)
        parent_meta = storage.load_project_metadata(parent_name) or {}
        await adk_session_manager.update_glossary(parent_name, parent_meta.get("glossary") or {"terms": []})
    return parent_name


@router.post("/projects/{project_name}/suppress-terms-batch")
async def suppress_terms_batch(project_name: str, request: BatchSuppressTermsRequest):
    """Add a batch of terms to a project's suppressed_terms list."""
    meta = storage.load_project_metadata(project_name)
    if not meta:
        raise HTTPException(status_code=404, detail="Project not found")
        
    suppressed = set(meta.get("suppressed_terms", []))
    for t in request.terms:
        t_clean = t.strip()
        if t_clean:
            suppressed.add(t_clean)
            
    meta["suppressed_terms"] = sorted(list(suppressed), key=str.lower)
    await _invalidate_translation_cache(meta)
    storage.save_project_metadata(project_name, meta)
    return {"status": "suppressed", "suppressed_terms": meta["suppressed_terms"]}


@router.post("/projects/{project_name}/revert-terms-batch")
async def revert_terms_batch(project_name: str, request: BatchRevertTermsRequest):
    """Revert local overrides and/or unsuppress terms for a project."""
    meta = storage.load_project_metadata(project_name)
    if not meta:
        raise HTTPException(status_code=404, detail="Project not found")
        
    terms_to_revert = {t.lower().strip() for t in request.terms if t}
    
    # 1. Remove from local glossary terms
    local_terms = meta.get("glossary", {}).get("terms", [])
    filtered_terms = [t for t in local_terms if t.get("term", "").lower().strip() not in terms_to_revert]
    meta["glossary"] = {"terms": filtered_terms}
    
    # 2. Remove from suppressed_terms if present
    suppressed = set(meta.get("suppressed_terms", []))
    suppressed = {s for s in suppressed if s.lower().strip() not in terms_to_revert}
    meta["suppressed_terms"] = sorted(list(suppressed), key=str.lower)
    
    await _invalidate_translation_cache(meta)
    storage.save_project_metadata(project_name, meta)
    return {"status": "reverted", "reverted_count": len(terms_to_revert)}


@router.post("/projects/{project_name}/episodes/{episode_name}/harvest-terms")
async def harvest_episode_terms_endpoint(
    project_name: str,
    episode_name: str,
    request: Optional[HarvestTermsRequest] = None,
):
    """Harvest new named entities and specialized terms from a translated episode."""
    from services.term_harvester import harvest_terms_for_episode
    model = request.model if request else None
    discovered = await harvest_terms_for_episode(project_name, episode_name, model_name=model)
    return {"episode_name": episode_name, "terms": discovered}


HARVEST_PROJECT_MAX_CONCURRENCY = 3


def _select_translated_episodes_for_harvest(
    project_name: str,
    limit: int = 3,
) -> List[Tuple[str, List[Dict[str, Any]]]]:
    """Scan translated episodes off the event loop and return (episode_name, episode_data) pairs."""
    episodes = storage.list_translated_episodes(project_name)
    selected: List[Tuple[str, List[Dict[str, Any]]]] = []
    for ep in episodes:
        ep_data = storage.load_episode_data(project_name, ep)
        if ep_data and any(x.get("translated") or x.get("translations") or x.get("translation") for x in ep_data):
            selected.append((ep, ep_data))
            if len(selected) >= limit:
                break
    return selected


def _supports_preloaded_kwargs(fn: Any) -> bool:
    """Return True if ``fn`` (or its mock side_effect) accepts preloaded metadata/episode kwargs."""
    target = getattr(fn, "side_effect", None)
    if not callable(target):
        target = fn
    try:
        params = inspect.signature(target).parameters
    except (TypeError, ValueError):
        return False
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return True
    return "project_metadata" in params and "episode_data" in params


@router.post("/projects/{project_name}/harvest-terms")
async def harvest_project_terms_endpoint(
    project_name: str,
    request: Optional[HarvestTermsRequest] = None,
):
    """Harvest terms across multiple episodes or dialogue text in a project."""
    from services.term_harvester import harvest_terms_for_episode

    meta = await asyncio.to_thread(storage.load_resolved_project_metadata, project_name)
    if not meta:
        raise HTTPException(status_code=404, detail="Project not found")

    model = request.model if request else None

    if request and request.episode_names:
        targets: List[Tuple[str, Optional[List[Dict[str, Any]]]]] = [
            (ep_name, None) for ep_name in request.episode_names
        ]
    else:
        # Scan recent/all translated episodes up to 3 off the event loop and reuse loaded episode data
        targets = await asyncio.to_thread(_select_translated_episodes_for_harvest, project_name, 3)

    semaphore = asyncio.Semaphore(HARVEST_PROJECT_MAX_CONCURRENCY)
    pass_preloaded = _supports_preloaded_kwargs(harvest_terms_for_episode)

    async def _harvest_one(ep_name: str, ep_data: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
        async with semaphore:
            if pass_preloaded:
                return await harvest_terms_for_episode(
                    project_name,
                    ep_name,
                    model_name=model,
                    project_metadata=meta,
                    episode_data=ep_data,
                )
            return await harvest_terms_for_episode(project_name, ep_name, model_name=model)

    per_episode_terms = await asyncio.gather(
        *(_harvest_one(ep_name, ep_data) for ep_name, ep_data in targets)
    )

    seen = set()
    unique_terms = []
    for ep_terms in per_episode_terms:
        for t in ep_terms:
            k = t.get("term", "").lower().strip()
            if k and k not in seen:
                seen.add(k)
                unique_terms.append(t)

    return {"project_name": project_name, "terms": unique_terms}


class MergeTermsRequest(BaseModel):
    terms: List[Dict[str, Any]]


@router.post("/projects/{project_name}/glossary/merge-terms")
async def merge_glossary_terms(project_name: str, request: MergeTermsRequest):
    """Add terms (found in chosen episodes and checked by a person) to the project's glossary the way a translated
    episode's new terms are added: new terms join, an existing term keeps its rendering (a different one comes back
    as a conflict), and a single everyday word without a sense is left out."""
    from services.agent_task_service import agent_task_service
    from utils.language_codes import to_code
    meta = storage.load_project_metadata(project_name)
    if not meta:
        raise HTTPException(status_code=404, detail="Project not found")
    terms = [{**t, "notes": t.get("notes") or t.get("description") or ""} for t in request.terms if isinstance(t, dict)]
    result = await asyncio.to_thread(agent_task_service._merge_terms, project_name, terms,
                                     to_code(meta.get("target_language", "Greek")))
    return {"status": "success", **result}


@router.delete("/projects/{project_name}")
def delete_project(project_name: str):
    if storage.delete_project(project_name):
        return {"status": "deleted"}
    raise HTTPException(status_code=404, detail="Project not found")


@router.post("/projects/{project_name}/import")
async def import_project_data(project_name: str, request: ImportRequest):
    target = storage.load_project_metadata(project_name)
    source = storage.load_project_metadata(request.source_project)
    
    if not target or not source:
        raise HTTPException(status_code=404, detail="Project not found")
    
    if request.import_glossary:
        target["glossary"] = source.get("glossary", {"terms": []})
    if request.import_context:
        target["context_guide"] = source.get("context_guide", "")
    
    await _invalidate_translation_cache(target)
    storage.save_project_metadata(project_name, target)
    return target


@router.post("/projects/{project_name}/sync")
async def sync_project(
    project_name: str,
    background_tasks: BackgroundTasks,
    request: Optional[ArrSyncRequest] = None,
):
    """Trigger a media file sync for a specific project as a background job."""
    metadata = storage.load_project_metadata(project_name)
    if not metadata:
        raise HTTPException(status_code=404, detail="Project not found")
        
    job_id = create_job("project_sync", project_name=project_name)
    background_tasks.add_task(_run_project_sync, job_id, project_name, request)
    return {"job_id": job_id}


async def _run_project_sync(
    job_id: str,
    project_name: str,
    sync_req: Optional[ArrSyncRequest] = None,
):
    import logging
    logger = logging.getLogger(__name__)
    from utils.jobs_manager import update_job
    from routers.integrations import _build_arr_engine
    
    try:
        scan_ass = sync_req.scan_ass if sync_req is not None else True
        extract_embedded = sync_req.extract_embedded_ass if (sync_req is not None and sync_req.extract_embedded_ass is not None) else None

        update_job(
            job_id,
            status="running",
            progress=5.0,
            message=f"Starting project sync (ASS: {'enabled' if scan_ass else 'skipped'}, Embedded probe: {'disabled' if extract_embedded is False else 'enabled'})...",
        )
        config = storage.load_global_config()
        engine = _build_arr_engine(config, scan_ass=scan_ass, extract_embedded_ass=extract_embedded)

        def progress_cb(progress=None, message=None):
            update_job(job_id, progress=progress, message=message, log=message)

        try:
            result = await engine.sync_project(project_name, progress_callback=progress_cb)
        except ValueError as ve:
            # Fall back to direct disk synchronization if Sonarr/Radarr is not configured
            logger.info(f"Arr sync skipped ({ve}), falling back to direct disk sync for '{project_name}'...")
            from services.disk_sync_service import disk_sync_service
            disk_res = await asyncio.to_thread(disk_sync_service.sync_project_disk, project_name)
            update_job(
                job_id,
                status="completed",
                progress=100.0,
                message=(
                    f"Disk sync complete: {disk_res.get('translations_found', 0)} translations found, "
                    f"{disk_res.get('translations_removed', 0)} removed, "
                    f"{disk_res.get('new_episodes_added', 0)} new episodes."
                ),
                result=disk_res,
            )
            return

        # Also run disk sync to catch manual files and deletions
        try:
            from services.disk_sync_service import disk_sync_service
            await asyncio.to_thread(disk_sync_service.sync_project_disk, project_name)
        except Exception:
            pass

        if result.errors:
            for err in result.errors:
                update_job(job_id, log=f"ERROR: {err}")

        update_job(
            job_id,
            status="completed",
            progress=100.0,
            message=(
                f"Project sync complete: {result.new_episodes} new episodes, "
                f"{result.updated_episodes} updated, {result.removed_episodes} removed."
            ),
            result=result.to_dict(),
        )
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        logger.error(f"Project sync failed: {e}\n{tb}")
        update_job(job_id, status="failed", message=f"Sync failed: {str(e)}", log=f"{str(e)}\n{tb}")


class DiskSyncRequest(BaseModel):
    re_queue_removed: bool = True
    import_cues: bool = True
    auto_add_new_episodes: bool = True
    auto_rename_matching_media: bool = True


@router.post("/projects/{project_name}/sync-disk")
async def sync_project_disk_endpoint(project_name: str, payload: Optional[DiskSyncRequest] = None):
    """Scan physical disk for subtitle files and reconcile project & translation queue status."""
    from services.disk_sync_service import disk_sync_service
    req = payload or DiskSyncRequest()
    result = await asyncio.to_thread(
        disk_sync_service.sync_project_disk,
        project_name,
        re_queue_removed=req.re_queue_removed,
        import_cues=req.import_cues,
        auto_add_new_episodes=req.auto_add_new_episodes,
        auto_rename_matching_media=req.auto_rename_matching_media,
    )
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result.get("error", "Disk sync failed"))
    return result


@router.post("/projects/{project_name}/rename-subtitles")
async def rename_project_subtitles_endpoint(project_name: str, apply: bool = True):
    """Find subtitles named after an outdated video file (e.g. after a Sonarr upgrade)
    and, with ``apply``, rename them to the current video name so Plex/Jellyfin/Emby
    attach them. ``apply=false`` only reports the mismatches.
    """
    from services.disk_sync_service import disk_sync_service
    result = await asyncio.to_thread(
        disk_sync_service.rename_subtitles_to_match_media,
        project_name,
        apply,
    )
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result.get("error", "Rename failed"))
    return result


@router.get("/projects/{project_name}/check-missing")
def check_missing_translations(project_name: str, episode: Optional[str] = None, request: Request = None):
    """Scan all episodes in a project for missing translations of non-empty source lines. With ``episode``, only that
    one, and it is reported even when nothing is missing, with ``total_lines`` (its non-empty source lines)."""
    proj_meta = storage.load_project_metadata(project_name)
    if not proj_meta:
        raise HTTPException(status_code=404, detail="Project not found")

    from utils.language_codes import to_code
    target_names = storage.project_target_languages(proj_meta)
    primary_lang = proj_meta.get("target_language", "Greek")
    primary_code = to_code(primary_lang)

    # We want to check all target languages
    lang_codes = [to_code(name) for name in target_names]
    if not lang_codes:
        lang_codes = [primary_code]

    episodes = [episode] if episode else storage.list_episodes(project_name)
    projects_root = resolved_projects_root()
    params_key = (episode,)

    def _fingerprint() -> str:
        return compute_fingerprint(
            {
                "project_stat": project_json_stat(project_name),
                "primary_code": primary_code,
                "lang_codes": lang_codes,
                "episode": episode,
                "episodes": collect_episode_data_stats(project_name, episodes),
            }
        )

    fingerprint = _fingerprint()
    etag = make_scan_etag("check-missing", fingerprint)
    if request is not None and etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers={"ETag": etag})

    cached = get_scan_cache_entry(projects_root, project_name, "check_missing", params_key, fingerprint)
    if cached is not None:
        cached_payload, cached_etag = cached
        return conditional_json_response(request, cached_payload, etag=cached_etag)

    results = []
    for ep_name in episodes:
        ep_data = storage.load_episode(project_name, ep_name)
        if not ep_data or "data" not in ep_data:
            continue

        missing_lines = []
        total_lines = 0
        for i, line in enumerate(ep_data["data"]):
            original = line.get("original", "").strip()
            if not original:
                continue
            total_lines += 1

            for code in lang_codes:
                translated = (line.get("translations", {}).get(code)
                              or (line.get("translated") if code == primary_code else None)
                              or "").strip()
                if not translated:
                    missing_lines.append({
                        "line_index": i,
                        "timecode": line.get("timecode", ""),
                        "original": line.get("original", ""),
                        "lang_code": code,
                    })

        if missing_lines or episode:
            results.append({
                "episode_name": ep_name,
                "missing_count": len(missing_lines),
                "total_lines": total_lines,
                "lines": missing_lines,
            })

    payload = {"project": project_name, "results": results, "total_missing": sum(r["missing_count"] for r in results)}
    post_fingerprint = _fingerprint()
    post_etag = make_scan_etag("check-missing", post_fingerprint)
    put_scan_cache_entry(projects_root, project_name, "check_missing", params_key, post_fingerprint, post_etag, payload)
    return conditional_json_response(request, payload, etag=post_etag)


def _queue_episodes_with_gaps(job_id: str, project_name: str) -> None:
    """Agent engine: the translated episodes that still lack lines go to the runner, whose gap mode
    translates only those lines (with the translated dialogue around each)."""
    from utils.jobs_manager import update_job
    from utils.language_codes import to_code
    from utils.translation_queue import PRIORITY_MANUAL
    from services import agent_workspace as aw
    from services.agent_task_service import agent_task_service
    try:
        meta = storage.load_project_metadata(project_name) or {}
        code = to_code(meta.get("target_language") or "Greek")
        names = storage.list_translated_episodes(project_name)
        update_job(job_id, status="running", progress=5.0, message="Looking for lines without a translation...")
        gaps = []
        for i, ep in enumerate(names, 1):
            cues = storage.load_episode_data(project_name, ep) or []
            if cues:
                units, stats = aw.build_units(cues, code, True, full=False)
                if units and stats.get("already_translated_units", 0) > 0:
                    gaps.append(ep)
            update_job(job_id, progress=5.0 + 90.0 * i / max(1, len(names)))
        queued = 0
        if gaps:
            res = agent_task_service.enqueue_target_project(project_name, gaps, PRIORITY_MANUAL, full=False,
                                                            include_translated=True)
            queued = int(res.get("enqueued_count") or 0)
        message = (f"Queued {queued} episode(s) with missing lines; the runner translates only those lines."
                   if queued else "No translated episode has missing lines.")
        update_job(job_id, status="completed", progress=100.0, message=message,
                   result={"episodes": gaps, "queued": queued})
    except Exception as e:
        update_job(job_id, status="failed", message=f"Could not queue the missing lines: {e}")


@router.post("/projects/{project_name}/translate-missing")
async def translate_project_missing_endpoint(project_name: str, background_tasks: BackgroundTasks):
    """Translate the lines a project's translated episodes still lack (a background job, ``job_id``).
    Agent engine: those episodes are queued for the runner's gap mode. Model engine: the lines are
    translated one by one through the model."""
    metadata = storage.load_project_metadata(project_name)
    if not metadata:
        raise HTTPException(status_code=404, detail="Project not found")

    from services.agy_llm import agent_mode
    job_id = create_job("translate_missing", project_name=project_name)
    if agent_mode():
        background_tasks.add_task(_queue_episodes_with_gaps, job_id, project_name)
    else:
        from services.translation_service import translate_project_missing_lines
        background_tasks.add_task(translate_project_missing_lines, job_id, project_name)
    return {"job_id": job_id}



