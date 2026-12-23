import asyncio
from typing import List
from fastapi import APIRouter, HTTPException

from utils import storage
from utils.language_codes import to_code
from utils.storage_modules.project_store import project_target_languages
from utils import translation_memory as tm_module
from utils.translation_memory import TranslationMemory

router = APIRouter()


def _memories(project_name: str) -> List[TranslationMemory]:
    """The project's memories on disk: one per target language (``<project>_<code>``, what translation writes
    and reads), plus the unsuffixed one older versions wrote. Folders that do not exist are not created."""
    meta = storage.load_project_metadata(project_name) or {}
    codes = list(dict.fromkeys(to_code(name) for name in project_target_languages(meta) if name))
    root = tm_module.TM_DIR
    out = [TranslationMemory(project_name, lang_code=code) for code in codes
           if (root / f"{project_name}_{code}").is_dir()]
    if (root / project_name).is_dir():
        out.append(TranslationMemory(project_name))
    return out


def _primary(project_name: str) -> TranslationMemory:
    """The memory translation into the project's main language uses."""
    meta = storage.load_project_metadata(project_name) or {}
    return TranslationMemory(project_name, lang_code=to_code(project_target_languages(meta)[0]))


def _stats(project_name: str) -> dict:
    total = episodes = edited = 0
    for tm in _memories(project_name):
        s = tm.get_stats()
        total += s.get("total_records", 0)
        episodes += s.get("unique_episodes", 0)
        edited += s.get("user_edited_count", 0)
    return {"total_records": total, "unique_episodes": episodes, "user_edited_count": edited, "project": project_name}


@router.get("/projects/{project_name}/tm/stats")
async def tm_stats(project_name: str):
    """Get Translation Memory statistics for a project (every target language together)."""
    try:
        return await asyncio.to_thread(_stats, project_name)
    except Exception as e:
        return {"error": str(e), "total_records": 0}


@router.get("/projects/{project_name}/edit-stats")
async def get_edit_stats(project_name: str):
    """Show how many user edits have been recorded and their impact."""
    stats = await asyncio.to_thread(_stats, project_name)
    return {
        "total_records": stats.get("total_records", 0),
        "user_edited_records": stats.get("user_edited_count", 0),
        "edit_ratio": stats.get("user_edited_count", 0) / max(stats.get("total_records", 1), 1),
    }


@router.delete("/projects/{project_name}/tm")
async def tm_clear(project_name: str):
    """Clear all Translation Memory records for a project, in every target language."""
    try:
        def clear_all():
            for tm in _memories(project_name):
                tm.clear()
            from utils import metadata_index
            from utils.storage_modules.atomic_io import _get_resolved_projects_dir
            metadata_index.clear_staged_tm_lines(
                str(_get_resolved_projects_dir()), project_name
            )
        await asyncio.to_thread(clear_all)
        return {"status": "cleared"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to clear TM: {e}")


@router.post("/projects/{project_name}/tm/search")
async def tm_search(project_name: str, lines: List[str], top_k: int = 3, threshold: float = 0.80):
    """Search Translation Memory for similar translations (the project's main language)."""
    try:
        tm = _primary(project_name)
        results = await asyncio.to_thread(tm.search, lines, top_k=top_k, similarity_threshold=threshold)
        return {"results": {str(k): v for k, v in results.items()}}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"TM search failed: {e}")
