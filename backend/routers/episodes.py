import asyncio
import inspect
import json
import re
from datetime import datetime, timezone
from io import BytesIO
from pathlib import PureWindowsPath
from urllib.parse import quote
from zipfile import ZipFile
from typing import Any, List, Dict, Optional
from fastapi import APIRouter, HTTPException, UploadFile, BackgroundTasks, Request, Response
from fastapi.responses import StreamingResponse, JSONResponse
from utils import storage
from utils.http_etag import conditional_json_response
from utils.executors import DEFAULT_EXPORT_MAX_WORKERS, run_in_export_executor
from utils.srt_parser import reconstruct_srt
from utils.subtitle_fixer import _call_se_cli, _run_se_cli, SubtitleEditUnavailable
from utils.jobs_manager import create_job
from services.translation_service import _record_user_edits, auto_export_translated_subtitle
from routers.schemas import SaveEpisodeRequest, TranslateRequest, MergeTranslationRequest, BatchDownloadRequest, DeleteLinesRequest, ApplyFixesRequest, BatchApplyFixesRequest
from routers.settings import validate_api_key, validate_llm_access

router = APIRouter()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Language-code helpers now live in utils.language_codes (single source of truth).
# Kept as module-level aliases for the download endpoints below.
from utils.language_codes import to_code as _lang_code, output_filename_from_original


def _content_disposition_attachment(filename: str, fallback: str = "subtitle.srt") -> str:
    """Build a safe RFC 5987 Content-Disposition attachment header.

    Strips control characters (including CR/LF) and path separators, provides a
    sanitized ASCII fallback ``filename="..."``, and appends an RFC 5987
    ``filename*=UTF-8''...`` parameter so special or non-ASCII characters cannot
    break header syntax or fail HTTP header encoding.
    """
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "", filename or "")
    cleaned = PureWindowsPath(cleaned).name if cleaned else ""
    cleaned = cleaned.replace("/", "").replace("\\", "").strip()
    if not cleaned or cleaned in (".", ".."):
        cleaned = fallback

    ascii_chars = []
    for ch in cleaned:
        if ch in ('"', "\\", ";"):
            ascii_chars.append("_")
        elif 0x20 <= ord(ch) <= 0x7E:
            ascii_chars.append(ch)
    ascii_name = "".join(ascii_chars).strip()
    if ascii_name != cleaned:
        ascii_name = ascii_name.lstrip(" _-")
    stem = ascii_name.split(".", 1)[0]
    if not ascii_name or ascii_name.startswith(".") or not stem.strip(" ._-"):
        ascii_name = fallback

    encoded = quote(cleaned, safe="")
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded}'


def _output_filename(ep_name: str, ep_metadata: Dict, lang_code: str) -> str:
    """Build the output .srt filename from the original source filename.

    Strips the source language tag (e.g. .en) and appends the target tag.
    Falls back to ep_name if no original_filename is stored.
    """
    from utils.language_codes import file_lang_tag
    orig = (ep_metadata or {}).get("original_filename") or f"{ep_name}.srt"
    return output_filename_from_original(orig, file_lang_tag(lang_code))


def _prepare_srt_content(
    project_name: str,
    episode_name: str,
    ep_data: Dict,
    global_config: Dict,
    target_lang_code: str,
    ep_meta: Optional[Dict] = None,
    proj_meta: Optional[Dict] = None,
) -> str:
    """Reconstruct SRT using reconstruct_cleaned_srt, then apply SubtitleEdit fixes if enabled."""
    lines = ep_data.get("data", [])
    if ep_meta is None:
        ep_meta = storage.load_episode_metadata(project_name, episode_name) or {}
    orig_ext = (ep_meta.get("original_extension") or ep_meta.get("original_format") or "").lstrip(".").lower()
    from utils.source_clean import reconstruct_cleaned_srt
    reconstruct_kwargs: Dict[str, Any] = {
        "ep_meta": ep_meta,
        "global_config": global_config,
    }
    if proj_meta is not None:
        reconstruct_kwargs["proj_meta"] = proj_meta
    try:
        se_target = getattr(reconstruct_cleaned_srt, "side_effect", None)
        sig_target = se_target if callable(se_target) else reconstruct_cleaned_srt
        params = inspect.signature(sig_target).parameters
        if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            reconstruct_kwargs = {k: v for k, v in reconstruct_kwargs.items() if k in params}
    except (ValueError, TypeError):
        pass
    srt_content = reconstruct_cleaned_srt(
        project_name, episode_name, lines, target_lang_code, **reconstruct_kwargs
    )
    if global_config.get("apply_subtitle_edit_fixes") and orig_ext not in ("ass", "ssa"):
        try:
            srt_content = _call_se_cli(_run_se_cli, srt_content, target_lang_code)
        except SubtitleEditUnavailable:
            pass  # non-critical; fall back to unprocessed
        except Exception:
            pass  # non-critical; fall back to unprocessed
    return srt_content


# ---------------------------------------------------------------------------
# Episode Listing / Read
# ---------------------------------------------------------------------------

@router.get("/projects/{project_name}/episodes")
async def list_episodes(project_name: str, request: Request = None):
    """List all episodes with metadata. Served from a per-project cache (invalidated on
    any episode save/delete); the cold build runs off the event loop."""
    import asyncio
    payload = await asyncio.to_thread(storage.list_episodes_with_metadata, project_name)
    return conditional_json_response(request, payload)


def _etag_for(stat) -> str:
    return f'W/"{stat.st_mtime_ns:x}-{stat.st_size:x}"'


@router.get("/projects/{project_name}/episodes/{episode_name}")
def get_episode(project_name: str, episode_name: str, request: Request):
    """The live editor polls this every few seconds while a translation is
    running (EpisodeView.jsx), refetching the entire (potentially
    thousands-of-lines) payload each time. An ETag derived from the backing
    data.json's mtime/size — no read, no hashing — lets an unchanged poll
    short-circuit to 304 instead of re-serializing and re-transferring the
    whole episode."""
    try:
        episode_dir = storage.episode_dir(project_name, episode_name)
        data_file = episode_dir / "data.json"
        if not data_file.exists():
            raise HTTPException(status_code=404, detail="Episode not found")

        pre_load_etag = _etag_for(data_file.stat())
        if request.headers.get("if-none-match") == pre_load_etag:
            return Response(status_code=304)

        data = storage.load_episode(project_name, episode_name)
        if not data:
            raise HTTPException(status_code=404, detail="Episode not found")

        # load_episode() can self-heal legacy entries (missing translations/
        # src_hash) and rewrite data.json as a side effect — stat again so the
        # ETag we hand back reflects what's actually on disk now, not the
        # pre-load snapshot. Otherwise the very next request's If-None-Match
        # would never match and every poll would pay full cost forever.
        etag = _etag_for(data_file.stat())
        return JSONResponse(content=data, headers={"ETag": etag})
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load episode: {str(e)})")


# ---------------------------------------------------------------------------
# Upload / Save / Delete / Clear
# ---------------------------------------------------------------------------

@router.post("/projects/{project_name}/episodes/{episode_name}/upload")
async def upload_episode(project_name: str, episode_name: str, file: UploadFile):
    from routers.source_subs import read_subtitle_upload
    content = await read_subtitle_upload(file)
    from utils.source_clean import import_and_clean_srt
    try:
        res = await asyncio.to_thread(
            import_and_clean_srt, project_name, episode_name, content, filename=file.filename
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to import/clean subtitle: {e}")

    return {"status": "success", "line_count": res["line_count"]}


@router.put("/projects/{project_name}/episodes/{episode_name}")
@router.post("/projects/{project_name}/episodes/{episode_name}/save")
async def save_episode(project_name: str, episode_name: str, request: SaveEpisodeRequest, request_raw: Request = None):
    data_file = storage.episode_dir(project_name, episode_name) / "data.json"
    if request_raw and data_file.exists():
        if_match = request_raw.headers.get("if-match")
        if if_match and if_match != "*":
            current_etag = _etag_for(data_file.stat())
            if if_match != current_etag:
                raise HTTPException(status_code=409, detail=f"Conflict: ETag mismatch. Current: {current_etag}, If-Match: {if_match}")

    previous = await asyncio.to_thread(storage.load_episode, project_name, episode_name)

    proj_meta = await asyncio.to_thread(storage.load_project_metadata, project_name)
    primary_lang = proj_meta.get("target_language", "Greek") if proj_meta else "Greek"
    from utils.language_codes import to_code
    primary_code = to_code(primary_lang)
    lang_code = to_code(request.lang or primary_lang)

    for line in request.data:
        if "translations" not in line:
            line["translations"] = {}
        if lang_code == primary_code and "translated" in line:
            line["translations"][primary_code] = line["translated"]
        elif "translated" in line and not line["translations"].get(primary_code):
            # fallback for older format
            line["translations"][primary_code] = line["translated"]
            
        # Keep translated as mirror of primary
        if primary_code in line["translations"]:
            line["translated"] = line["translations"][primary_code]

    await asyncio.to_thread(storage.save_episode, project_name, episode_name, request.data)

    if previous and previous.get("data"):
        try:
            await asyncio.to_thread(_record_user_edits, project_name, episode_name, previous["data"], request.data, lang=request.lang)
        except Exception:
            pass

    # Auto-export if this save includes translated lines
    exported_path = None
    has_translated = any(line.get("translated") or line.get("translations", {}).get(lang_code) for line in request.data)
    if has_translated:
        try:
            metadata = (await asyncio.to_thread(storage.load_episode_metadata, project_name, episode_name)) or {}
            metadata["translated"] = True
            metadata["translation_status"] = "completed"
            metadata["last_translated_at"] = datetime.now(timezone.utc).isoformat()
            # A hand-made save may leave lines untranslated: count them like an agent submit does, so the
            # episode list says "Incomplete" instead of "Translated" for a partly filled episode.
            try:
                from services import agent_workspace as aw
                remaining = aw.build_units(request.data, lang_code, lang_code == primary_code, full=False)[1]
                metadata["translation_gaps"] = {
                    "dialogue": remaining["dialogue_units"], "signs": remaining["sign_units"],
                    "total_lines": remaining["distinct_units"],
                    "checked_at": datetime.now(timezone.utc).isoformat(),
                }
            except Exception:
                metadata.pop("translation_gaps", None)
            await asyncio.to_thread(storage.save_episode_metadata, project_name, episode_name, metadata)
            exported_path = await asyncio.to_thread(auto_export_translated_subtitle, project_name, episode_name, request.data, metadata, force=True)
        except Exception:
            pass

        try:
            from services.agent_task_service import agent_task_service
            await asyncio.to_thread(agent_task_service.mark_task_completed, project_name, episode_name)
        except Exception:
            try:
                from utils.translation_queue import TranslationQueue
                q = TranslationQueue()
                now_str = datetime.now(timezone.utc).isoformat()
                def _update_q():
                    with q._conn() as conn:
                        conn.execute("""
                            UPDATE translation_queue
                            SET status = 'completed', completed_at = COALESCE(completed_at, ?)
                            WHERE project_name = ? AND episode_name = ? AND status IN ('pending', 'running')
                        """, (now_str, project_name, episode_name))
                        conn.commit()
                await asyncio.to_thread(_update_q)
            except Exception:
                pass

    new_etag = _etag_for(data_file.stat()) if data_file.exists() else None
    headers = {"ETag": new_etag} if new_etag else {}
    return JSONResponse(
        content={"status": "success", "exported_path": exported_path, "etag": new_etag},
        headers=headers
    )


@router.post("/projects/{project_name}/episodes/{episode_name}/delete-lines")
async def delete_episode_lines(project_name: str, episode_name: str, request: DeleteLinesRequest):
    """Permanently remove subtitle lines from an episode.

    Keeps exports aligned by re-keying clean_to_orig_map for the surviving lines
    and recording the deleted original cue indexes in deleted_orig_indexes, which
    reconstruct_cleaned_srt skips entirely. Re-exports the on-disk subtitle so the
    deleted lines disappear there too.
    """
    ep = await asyncio.to_thread(storage.load_episode, project_name, episode_name)
    if not ep:
        raise HTTPException(status_code=404, detail="Episode not found")

    data = ep.get("data", [])
    deleted = {i for i in request.indexes if 0 <= i < len(data)}
    if not deleted:
        raise HTTPException(status_code=400, detail="No valid line indexes to delete")

    metadata = (await asyncio.to_thread(storage.load_episode_metadata, project_name, episode_name)) or {}

    from utils.source_clean import normalize_orig_indexes
    old_map = {int(k): normalize_orig_indexes(v) for k, v in (metadata.get("clean_to_orig_map") or {}).items()}
    deleted_orig = {int(i) for i in metadata.get("deleted_orig_indexes") or []}
    deleted_ass = {int(i) for i in metadata.get("deleted_ass_event_indexes") or []}

    new_data = []
    new_map = {}
    for idx, line in enumerate(data):
        if idx in deleted:
            if idx in old_map:
                deleted_orig.update(old_map[idx])
            ass_idx = (line.get("_ass") or {}).get("index")
            if ass_idx is not None:
                deleted_ass.add(int(ass_idx))
            continue
        if idx in old_map:
            new_map[str(len(new_data))] = old_map[idx]
        new_data.append(line)

    if old_map:
        metadata["clean_to_orig_map"] = new_map
    metadata["deleted_orig_indexes"] = sorted(deleted_orig)
    if deleted_ass:
        metadata["deleted_ass_event_indexes"] = sorted(deleted_ass)
    metadata["line_count"] = len(new_data)

    await asyncio.to_thread(storage.save_episode, project_name, episode_name, new_data, metadata)

    # Refresh the exported file on disk so the deleted lines disappear there too
    exported_path = None
    has_media = metadata.get("arr_media_path")
    if has_media and any(line.get("translated") for line in new_data):
        exported_path = await asyncio.to_thread(auto_export_translated_subtitle, project_name, episode_name, new_data, metadata, force=True)

    return {
        "status": "success",
        "deleted": len(deleted),
        "line_count": len(new_data),
        "exported_path": exported_path,
    }


def _apply_fixes_and_persist(project_name: str, episode_name: str, track: str,
                             lang_code: str, primary_code: str) -> Dict:
    """Run SubtitleEdit fixes on one track of one episode, persist the re-read cue list
    as authoritative, and re-export. Returns ``{"stats","line_count","exported_path"}``.

    Synchronous (subprocess + disk I/O) — call via ``asyncio.to_thread`` from handlers.
    Raises SubtitleEditUnavailable (SE not configured) or RuntimeError (bad output).
    """
    from utils.subtitle_fixer import apply_common_fixes
    ep = storage.load_episode(project_name, episode_name)
    if not ep or not ep.get("data"):
        raise RuntimeError("Episode not found or empty")

    # SubtitleEdit fixes are SRT-only; running them on an ASS/SSA episode would corrupt
    # styles/karaoke and desync the event mapping. Refuse rather than silently mangle.
    _fmt_meta = storage.load_episode_metadata(project_name, episode_name) or {}
    if (_fmt_meta.get("original_format") or _fmt_meta.get("original_extension") or "").lower() in ("ass", "ssa"):
        raise RuntimeError("SubtitleEdit fixes are not supported for ASS/SSA subtitles.")

    new_data, stats = apply_common_fixes(ep["data"], track, lang_code, primary_code)

    metadata = storage.load_episode_metadata(project_name, episode_name) or {}
    # Only take over the cue structure when SE actually re-segmented the episode or
    # when fixing the source track. apply_common_fixes already reports whether the cue
    # count changed (stats["changed"]) — trust that rather than re-deriving it. A
    # target-track fix that leaves the cue count unchanged must NOT wipe the
    # source-derived clean_to_orig_map / deleted_orig_indexes (that would destroy the
    # original raw mapping and any prior editor deletions).
    structure_changed = bool(stats.get("changed"))
    if track == "source" or structure_changed:
        # The re-segmented cue list is now the source of truth for this episode, so
        # export emits it directly (reconstruct_cleaned_srt honors
        # structure_authoritative) instead of rebuilding on the original raw file.
        metadata["structure_authoritative"] = True
        metadata["clean_to_orig_map"] = {str(i): [i] for i in range(len(new_data))}
        metadata["deleted_orig_indexes"] = []
    metadata["line_count"] = len(new_data)

    if track == "source":
        # The fixed source becomes the new pristine source file.
        new_source_rows = [
            {"id": str(i + 1), "timecode": e.get("timecode", ""), "original": e.get("original", ""), "translated": ""}
            for i, e in enumerate(new_data)
        ]
        storage.save_original_srt(project_name, episode_name, reconstruct_srt(new_source_rows))
        metadata["raw_line_count"] = len(new_data)
        if not any((e.get("translations") or {}) or e.get("translated") for e in new_data):
            metadata["translated"] = False
            metadata["translation_status"] = "pending"

    # The cue structure changed — a stale checkpoint would mis-map on resume.
    try:
        cp = storage.episode_dir(project_name, episode_name) / "checkpoint.json"
        if cp.exists():
            cp.unlink()
    except Exception:
        pass

    storage.save_episode(project_name, episode_name, new_data, metadata)

    exported_path = None
    if any(e.get("translated") or (e.get("translations") or {}) for e in new_data):
        try:
            exported_path = auto_export_translated_subtitle(project_name, episode_name, new_data, metadata, force=True)
        except Exception:
            pass

    return {"stats": stats, "line_count": len(new_data), "exported_path": exported_path}


@router.post("/projects/{project_name}/episodes/{episode_name}/apply-fixes")
async def apply_episode_fixes(project_name: str, episode_name: str, request: ApplyFixesRequest):
    """Run SubtitleEdit 'Fix common errors' + 'Split long lines' on one track and
    re-read the (possibly re-segmented) output.

    ``track="source"`` cleans the imported subtitles (run before translating);
    ``track="target"`` cleans the translation (run after, as a final polish). Because
    SE can split long lines into new cues, the re-read cue list becomes authoritative
    for this episode so the splits survive into exports.
    """
    import asyncio

    track = (request.track or "source").lower()
    if track not in ("source", "target"):
        raise HTTPException(status_code=400, detail="track must be 'source' or 'target'")

    ep = storage.load_episode(project_name, episode_name)
    if not ep or not ep.get("data"):
        raise HTTPException(status_code=404, detail="Episode not found or empty")

    proj_meta = storage.load_project_metadata(project_name) or {}
    primary_code = _lang_code(proj_meta.get("target_language", "Greek"))
    lang_code = _lang_code(request.lang) if request.lang else primary_code

    from utils.subtitle_fixer import SubtitleEditUnavailable
    try:
        res = await asyncio.to_thread(
            _apply_fixes_and_persist, project_name, episode_name, track, lang_code, primary_code
        )
    except SubtitleEditUnavailable as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"SubtitleEdit fixes failed: {e}")

    data_file = storage.episode_dir(project_name, episode_name) / "data.json"
    etag = _etag_for(data_file.stat()) if data_file.exists() else None
    headers = {"ETag": etag} if etag else {}
    return JSONResponse(content={"status": "success", "track": track, "etag": etag, **res}, headers=headers)


async def _process_batch_apply_fixes(job_id: str, project_name: str,
                                     episode_names: List[str], track: str, lang: Optional[str]):
    """Background job: apply SubtitleEdit fixes to many episodes' source, translation,
    or both. SE is a per-episode subprocess, so this runs off the request path."""
    import asyncio
    from utils.jobs_manager import update_job
    from utils.subtitle_fixer import SubtitleEditUnavailable

    proj_meta = storage.load_project_metadata(project_name) or {}
    primary_code = _lang_code(proj_meta.get("target_language", "Greek"))
    lang_code = _lang_code(lang) if lang else primary_code
    tracks = ["source", "target"] if track == "both" else [track]

    total = len(episode_names)
    update_job(job_id, status="running", progress=0.0,
               message=f"Applying SubtitleEdit fixes to {total} episode(s)...")

    results = []
    for i, ep_name in enumerate(episode_names):
        entry = {"name": ep_name, "tracks": {}, "skipped": [], "status": "ok"}
        try:
            for tr in tracks:
                if tr == "target":
                    ep = storage.load_episode(project_name, ep_name)
                    rows = (ep or {}).get("data", [])
                    has_target = any(
                        ((l.get("translations") or {}).get(lang_code))
                        or (lang_code == primary_code and l.get("translated"))
                        for l in rows
                    )
                    if not has_target:
                        entry["skipped"].append("translation (none yet)")
                        continue
                res = await asyncio.to_thread(
                    _apply_fixes_and_persist, project_name, ep_name, tr, lang_code, primary_code
                )
                s = res["stats"]
                entry["tracks"][tr] = {"before": s["before"], "after": s["after"]}
            applied = ", ".join(f"{t} {v['before']}→{v['after']}" for t, v in entry["tracks"].items()) or "nothing"
            skip = f" (skipped {', '.join(entry['skipped'])})" if entry["skipped"] else ""
            update_job(job_id, log=f"{ep_name}: {applied}{skip}")
        except SubtitleEditUnavailable as e:
            update_job(job_id, status="failed", message=str(e), log=str(e))
            return
        except Exception as e:
            entry["status"] = f"failed: {e}"
            update_job(job_id, log=f"{ep_name}: failed — {e}")
        results.append(entry)
        update_job(job_id, progress=((i + 1) / total) * 100.0, message=f"Fixed {i + 1}/{total} episode(s)")

    ok = sum(1 for r in results if r.get("status") == "ok")
    update_job(job_id, status="completed", progress=100.0,
               message=f"Applied SubtitleEdit fixes to {ok}/{total} episode(s)",
               result={"results": results, "ok": ok, "total": total})


@router.post("/projects/{project_name}/batch-apply-fixes")
async def batch_apply_fixes(project_name: str, background_tasks: BackgroundTasks, request: BatchApplyFixesRequest):
    """Apply SubtitleEdit common fixes to many episodes' source, translation, or both,
    as a background job. ``request.track`` may be 'source', 'target', or 'both'."""
    track = (request.track or "source").lower()
    if track not in ("source", "target", "both"):
        raise HTTPException(status_code=400, detail="track must be 'source', 'target', or 'both'")
    episode_names = request.episode_names or []
    if not episode_names:
        raise HTTPException(status_code=400, detail="No episodes selected")

    from utils.subtitle_fixer import _se_executable
    if not _se_executable():
        raise HTTPException(status_code=400, detail="SubtitleEdit is not configured. Set its executable path in Settings.")

    job_id = create_job("apply_fixes", project_name=project_name)
    background_tasks.add_task(_process_batch_apply_fixes, job_id, project_name, episode_names, track, request.lang)
    return {"job_id": job_id}


def _configured_media_roots() -> List["Path"]:
    """Return resolved allowed root directories for episode subtitle disk deletion."""
    from utils.media_roots import configured_media_roots, runtime_roots

    return runtime_roots() or configured_media_roots(include_app_dirs=True)


def _is_path_within_roots(resolved_path: "Path", allowed_roots: List["Path"]) -> bool:
    from utils.media_roots import is_path_within_roots

    return is_path_within_roots(resolved_path, allowed_roots)


def _validate_deletable_subtitle_path(
    path_str: Any,
    allowed_roots: List["Path"],
    ownership_mod: Any = None,
    ledger_inst: Any = None,
) -> tuple:
    """Validate that *path_str* is a safe, regular subtitle file eligible for disk deletion.

    Rejects symlinks, non-regular files, files without an allowed subtitle extension
    (``.srt``, ``.ass``, ``.ssa``, ``.vtt``), and paths resolving outside ``DATA_DIR`` and
    configured media roots unless verified by ``ownership.is_ours`` with a matching content hash.
    """
    import os
    from pathlib import Path
    from utils.paths import ALLOWED_SUBTITLE_EXTENSIONS

    if not isinstance(path_str, str) or not path_str or "\x00" in path_str:
        return False, "empty or invalid path"

    try:
        if os.path.islink(path_str):
            return False, "path is a symlink"
        if not os.path.isfile(path_str):
            return False, "path is not an existing regular file"

        candidate = Path(path_str)
        if candidate.suffix.lower() not in ALLOWED_SUBTITLE_EXTENSIONS:
            return False, f"disallowed extension {candidate.suffix!r}"

        # Resolve symlinks on parent directories before checking root containment.
        resolved = candidate.resolve()
        if os.path.islink(resolved) or not resolved.is_file():
            return False, "resolved path is not a regular file"
        if resolved.suffix.lower() not in ALLOWED_SUBTITLE_EXTENSIONS:
            return False, f"resolved path has disallowed extension {resolved.suffix!r}"

        if _is_path_within_roots(resolved, allowed_roots):
            return True, "within allowed root"

        # Outside allowed roots: require hash-verified ownership (never legacy metadata fallback).
        hash_verified_ours = False
        if ledger_inst and hasattr(ledger_inst, "is_ours"):
            try:
                hash_verified_ours = bool(ledger_inst.is_ours(path_str))
            except Exception:
                hash_verified_ours = False
        elif ownership_mod and hasattr(ownership_mod, "is_ours"):
            try:
                hash_verified_ours = bool(ownership_mod.is_ours(path_str, None))
            except Exception:
                hash_verified_ours = False

        if hash_verified_ours:
            return True, "verified by ownership content hash"

        return False, "resolves outside allowed roots without verified ownership hash"
    except OSError as e:
        return False, f"os error: {e}"


def _delete_episode_translation(project_name: str, episode_name: str, delete_disk_file: Optional[bool] = None) -> Any:
    """Delete an episode's translation — clears in-app translated text and optionally deletes
    the exported target subtitles on disk. Returns False/None if episode not found.
    """
    import os
    import logging
    from pathlib import Path
    logger = logging.getLogger(__name__)

    data = storage.load_episode(project_name, episode_name)
    if not data:
        return False if delete_disk_file is None else None

    for line in data.get("data", []):
        line["translated"] = ""
        line["translations"] = {}
        line.pop("from_tm", None)
        line.pop("needs_review", None)
        line.pop("review_issues", None)
        line.pop("review_scores", None)

    metadata = storage.load_episode_metadata(project_name, episode_name) or {}
    metadata["translated"] = False
    metadata["translation_status"] = "pending"
    metadata.pop("translation_failed", None)
    metadata.pop("translation_error", None)
    metadata.pop("translation_warning", None)

    # Detect existing target subtitle files on disk
    proj_meta = storage.load_project_metadata(project_name) or {}
    target_lang_name = proj_meta.get("target_language", "Greek")
    tgt_code = _lang_code(target_lang_name) or "el"

    candidate_paths = []
    if isinstance(metadata.get("arr_target_path"), str) and metadata.get("arr_target_path"):
        candidate_paths.append(metadata.get("arr_target_path"))
    raw_targets = metadata.get("arr_targets")
    if isinstance(raw_targets, dict):
        target_entries = raw_targets.values()
    elif isinstance(raw_targets, list):
        target_entries = raw_targets
    else:
        target_entries = ()
    for t in target_entries:
        if isinstance(t, dict) and isinstance(t.get("target_path"), str) and t.get("target_path"):
            candidate_paths.append(t["target_path"])

    media_path = metadata.get("arr_media_path")
    if media_path:
        try:
            from services.path_resolver import path_resolver
            resolved_media = path_resolver.resolve(media_path)
            media_file = Path(resolved_media) if resolved_media else Path(media_path)
            from utils.language_codes import file_lang_tags
            for tag in sorted(file_lang_tags(tgt_code)):   # whichever file-name style wrote it
                for tail in ("srt", "ass", "default.srt", "forced.srt", "forced.ass"):
                    candidate_paths.append(str(media_file.parent / f"{media_file.stem}.{tag}.{tail}"))
        except Exception:
            pass

    for cp in list(candidate_paths):
        if isinstance(cp, str) and cp.lower().endswith(".ass"):
            candidate_paths.append(str(Path(cp).with_suffix(".srt")))

    candidate_paths.append(str(storage.episode_dir(project_name, episode_name) / f"{episode_name}.{tgt_code}.srt"))

    try:
        from services.autopilot import ownership
        ledger = getattr(ownership, "OwnershipLedger", None)
        ledger_inst = ledger() if ledger else None
    except Exception:
        ownership = None
        ledger_inst = None

    allowed_roots = _configured_media_roots()

    detected_disk_files = []
    seen = set()
    for cp in candidate_paths:
        if not cp:
            continue
        try:
            norm = os.path.normcase(os.path.abspath(str(cp)))
            if norm in seen:
                continue
            seen.add(norm)
            if os.path.lexists(str(cp)):
                is_valid, reason = _validate_deletable_subtitle_path(
                    str(cp), allowed_roots, ownership_mod=ownership, ledger_inst=ledger_inst
                )
                if is_valid:
                    detected_disk_files.append(str(cp))
                else:
                    logger.warning(f"Skipping unsafe disk deletion candidate {cp!r}: {reason}")
        except Exception:
            pass

    disk_file_ownership = {}
    for path_str in detected_disk_files:
        is_ours = False
        if ledger_inst and hasattr(ledger_inst, "is_ours"):
            try:
                is_ours = bool(ledger_inst.is_ours(path_str))
            except Exception:
                is_ours = False
        elif ownership and hasattr(ownership, "is_ours"):
            try:
                is_ours = bool(ownership.is_ours(path_str, metadata))
            except Exception:
                is_ours = False
        disk_file_ownership[path_str] = is_ours

    deleted_disk_files = []
    should_delete = bool(delete_disk_file) if delete_disk_file is not None else True
    if should_delete:
        for path_str in detected_disk_files:
            try:
                is_valid, reason = _validate_deletable_subtitle_path(
                    path_str, allowed_roots, ownership_mod=ownership, ledger_inst=ledger_inst
                )
                if not is_valid:
                    logger.warning(f"Refusing to delete unsafe path {path_str!r}: {reason}")
                    continue
                if os.path.exists(path_str):
                    os.remove(path_str)
                    deleted_disk_files.append(path_str)
                    if ownership and hasattr(ownership, "forget"):
                        try:
                            ownership.forget(path_str)
                        except Exception:
                            pass
                    logger.info(f"Deleted target subtitle file at {path_str}")
            except Exception as e:
                logger.error(f"Failed to delete target subtitle file {path_str}: {e}")

    # Remove target flags so background workers do not skip re-translation.
    metadata.pop("arr_has_target", None)
    metadata.pop("arr_target_path", None)
    metadata.pop("arr_targets", None)

    # Drop the checkpoint so a fresh translation starts clean.
    try:
        cp = storage.episode_dir(project_name, episode_name) / "checkpoint.json"
        if cp.exists():
            cp.unlink()
    except Exception:
        pass

    storage.save_episode(project_name, episode_name, data["data"], metadata)

    try:
        from utils import metadata_index
        from utils.storage_modules.atomic_io import _get_resolved_projects_dir
        metadata_index.set_review_count(project_name, episode_name, 0)
        metadata_index.remove_staged_tm_lines_for_episode(
            str(_get_resolved_projects_dir()), project_name, episode_name
        )
    except Exception:
        pass

    if delete_disk_file is None:
        return True

    return {
        "status": "translation-deleted",
        "detected_disk_files": detected_disk_files,
        "deleted_disk_files": deleted_disk_files,
        "disk_file_ownership": disk_file_ownership,
    }


@router.delete("/projects/{project_name}/episodes/{episode_name}/translation")
async def delete_episode_translation(project_name: str, episode_name: str, delete_disk_file: bool = False):
    res = await asyncio.to_thread(_delete_episode_translation, project_name, episode_name, delete_disk_file=delete_disk_file)
    if res is None or res is False:
        raise HTTPException(status_code=404, detail="Episode not found")
    if isinstance(res, dict):
        return res
    return {
        "status": "translation-deleted",
        "detected_disk_files": [],
        "deleted_disk_files": [],
        "disk_file_ownership": {},
    }


@router.delete("/projects/{project_name}/episodes/{episode_name}")
async def delete_episode(project_name: str, episode_name: str, delete_disk_file: bool = False):
    """Dashboard delete = translation-only. The original subtitle stays intact (in-app
    and on disk); only the translation and its exported file are removed."""
    res = await asyncio.to_thread(_delete_episode_translation, project_name, episode_name, delete_disk_file=delete_disk_file)
    if res is None or res is False:
        raise HTTPException(status_code=404, detail="Episode not found")
    if isinstance(res, dict):
        return res
    return {"status": "translation-deleted"}


@router.post("/projects/{project_name}/episodes/{episode_name}/clear")
async def clear_episode_translation(project_name: str, episode_name: str, delete_disk_file: bool = False):
    res = await asyncio.to_thread(_delete_episode_translation, project_name, episode_name, delete_disk_file=delete_disk_file)
    if res is None or res is False:
        raise HTTPException(status_code=404, detail="Episode not found")
    if isinstance(res, dict):
        return res
    return {"status": "cleared"}


# ---------------------------------------------------------------------------
# Translate / Retranslate / Merge
# ---------------------------------------------------------------------------

def _retranslate_episode_sync(
    project_name: str,
    episode_name: str,
    request: TranslateRequest,
):
    validate_api_key()
    metadata = storage.load_project_metadata(project_name) or {}
    global_config = storage.load_global_config()
    from utils.model_resolver import resolve_model
    model = (
        request.model
        or resolve_model("translation", metadata)
    )
    
    timestamp = int(datetime.now(timezone.utc).timestamp())
    safe_model_tag = model.replace("/", "_").replace(":", "_").replace(".", "_")
    comparison_key = f"compare_{timestamp}_{safe_model_tag}"
    from utils.language_codes import resolve_target_language
    target_code, target_lang_name, is_primary = resolve_target_language(
        metadata.get("target_language") or "Greek",
        request.lang,
        request.target_language_name,
    )
    lang_param = "" if is_primary else target_code

    options = {
        "model": model,
        "comparison_mode": True,
        "comparison_key": comparison_key,
        "translation_type": "comparison",
        "target_language_name": target_lang_name,
        "enhance_glossary": request.enhance_glossary,
        "temperature": storage.get_project_setting(metadata, "temperature") or global_config.get("temperature"),
        "top_k": storage.get_project_setting(metadata, "top_k") or global_config.get("top_k"),
        "top_p": storage.get_project_setting(metadata, "top_p") or global_config.get("top_p")
    }
    
    from routers.pipeline import _episode_enqueue_lock
    from utils.translation_queue import (
        KIND_TRANSLATION,
        TranslationQueue,
        episode_lookup_key,
    )
    from services.queue_service import enqueue_translation, PRIORITY_MANUAL

    tq = TranslationQueue()
    with _episode_enqueue_lock:
        found = tq.find_items_by_episodes(
            [(project_name, episode_name)],
            kinds=(KIND_TRANSLATION,),
            columns=("id", "project_name", "episode_name", "status", "options"),
        )
        item = found.get(episode_lookup_key(project_name, episode_name), {}).get(KIND_TRANSLATION)
        if item and item.get("status") in ("pending", "queued", "running"):
            active_id = item["id"]
            raw_opts = item.get("options")
            if isinstance(raw_opts, str):
                try:
                    existing_opts = json.loads(raw_opts) or {}
                except Exception:
                    existing_opts = {}
            elif isinstance(raw_opts, dict):
                existing_opts = raw_opts
            else:
                existing_opts = {}
            return {
                "job_id": f"bg_{active_id}",
                "item_id": active_id,
                "comparison_key": (
                    existing_opts.get("comparison_key")
                    if isinstance(existing_opts, dict)
                    else None
                ) or comparison_key,
                "already_active": True
            }

        item_id = enqueue_translation(project_name, episode_name, PRIORITY_MANUAL, options, lang=lang_param)
    
    return {
        "job_id": f"bg_{item_id}",
        "item_id": item_id,
        "comparison_key": comparison_key
    }


@router.post("/projects/{project_name}/episodes/{episode_name}/retranslate")
async def retranslate_episode(
    project_name: str,
    episode_name: str,
    request: TranslateRequest
):
    return await asyncio.to_thread(
        _retranslate_episode_sync,
        project_name,
        episode_name,
        request,
    )


def _load_retranslate_line_context_sync(
    project_name: str,
    episode_name: str,
    line_index_raw: Any,
    if_match: Optional[str],
):
    validate_llm_access()
    data_file = storage.episode_dir(project_name, episode_name) / "data.json"
    if if_match and if_match != "*" and data_file.exists():
        current_etag = _etag_for(data_file.stat())
        if if_match != current_etag:
            raise HTTPException(
                status_code=409,
                detail=f"Conflict: ETag mismatch. Current: {current_etag}, If-Match: {if_match}",
            )

    line_index = int(line_index_raw)
    ep = storage.load_episode(project_name, episode_name)
    if not ep or not ep.get("data"):
        raise HTTPException(status_code=404, detail="Episode not found")

    data = ep["data"]
    if line_index < 0 or line_index >= len(data):
        raise HTTPException(status_code=400, detail="Invalid line_index")

    resolved_meta = (
        storage.load_resolved_project_metadata(project_name)
        or storage.load_project_metadata(project_name)
        or {}
    )
    global_config = storage.load_global_config() or {}
    from services import agy_llm
    is_agent_mode = agy_llm.agent_mode()
    return line_index, data, resolved_meta, is_agent_mode, global_config


def _save_retranslated_line_sync(project_name: str, episode_name: str, data: List[Dict[str, Any]]):
    ep_meta = storage.load_episode_metadata(project_name, episode_name) or {}
    storage.save_episode(project_name, episode_name, data, ep_meta)
    data_file = storage.episode_dir(project_name, episode_name) / "data.json"
    etag = _etag_for(data_file.stat()) if data_file.exists() else None
    return ep_meta, etag


@router.post("/projects/{project_name}/episodes/{episode_name}/retranslate-line")
async def retranslate_single_line(
    project_name: str,
    episode_name: str,
    request: Dict[str, Any],
    request_raw: Request = None,
):
    if_match = request_raw.headers.get("if-match") if request_raw else None
    line_index, data, proj_meta, is_agent_mode, global_config = await asyncio.to_thread(
        _load_retranslate_line_context_sync,
        project_name,
        episode_name,
        request.get("line_index", 0),
        if_match,
    )
    new_text = request.get("new_text")
    model = request.get("model")

    entry = data[line_index]
    primary_code = _lang_code(proj_meta.get("target_language", "Greek"))
    lang_code = _lang_code(request.get("lang")) if request.get("lang") else primary_code

    from services import agy_llm
    if new_text is None and is_agent_mode:
        # Agent mode: the agent CLI translates the line with its surroundings; the Gemini API only
        # answers when the CLI's safety filter refuses it (see services/agy_llm.py).
        try:
            new_text = await agy_llm.aretranslate_line(project_name, episode_name, data, line_index, lang_code,
                                                       is_primary=lang_code == primary_code)
        except agy_llm.AgyError as e:
            status = {"unavailable": 503, "busy": 503, "timeout": 504}.get(e.kind, 502)
            raise HTTPException(status_code=status, detail=str(e))

    if new_text is None:
        from adk_agents import llm_factory
        from adk_agents.translator_agent import SYSTEM_GLOSSARY_LIMIT
        from services.prompt_assembler import assemble_scene_request, compile_bible
        from utils.cache_manager import (
            get_active_cache_name,
            invalidate_cache_slot,
            persist_cache_metadata_async,
        )
        from utils.llm_utils import strip_reasoning_blocks
        from utils.model_resolver import resolve_model
        from utils.structured_output import parse_structured, use_structured_output
        from utils.telemetry import usage_ctx
        from utils.text_normalize import sanitize_translation_text
        from utils.translation_memory import (
            build_priority_glossary_block,
            build_priority_glossary_reminder_block,
            filter_glossary_for_chunk,
        )
        from utils.work_origin import is_japanese_work

        effective_model = model or resolve_model("translation", proj_meta)
        target_lang_name = proj_meta.get("target_language", "Greek")

        use_context_cache = bool(global_config.get("context_cache_enabled", True))
        active_cache_name = None
        bible = None
        if use_context_cache and (proj_meta.get("context_cache_slots") or proj_meta.get("context_cache_name")):
            # The cache fingerprint covers the exact instruction it was created with (the full-glossary one).
            bible = compile_bible(
                project_name,
                proj_meta,
                effective_model,
                target_language=target_lang_name,
                explicit_cache=True,
            )
            active_cache_name = get_active_cache_name(
                proj_meta,
                effective_model,
                target_language=target_lang_name,
                structured=use_structured_output(effective_model),
                ttl_seconds=global_config.get("context_cache_ttl_seconds"),
                japanese_work=is_japanese_work(proj_meta),
                system_instruction=bible.system_instruction,
            )

        if not active_cache_name:
            bible = compile_bible(
                project_name,
                proj_meta,
                effective_model,
                target_language=target_lang_name,
                explicit_cache=False,
            )
        glossary = bible.glossary

        priority_block = ""
        if len((glossary or {}).get("terms") or []) > SYSTEM_GLOSSARY_LIMIT:
            filtered = filter_glossary_for_chunk(glossary, [entry.get("original", "")])
            if filtered.get("terms"):
                if active_cache_name:
                    priority_block = build_priority_glossary_reminder_block(filtered)
                else:
                    priority_block = build_priority_glossary_block(filtered)

        prev_lines = [
            f"{d.get('original', '')} -> {d.get('translated', '')}"
            if d.get("translated") else d.get("original", "")
            for d in data[max(0, line_index - 5):line_index]
            if d.get("original")
        ]
        next_lines = [
            d.get("original", "")
            for d in data[line_index + 1:min(len(data), line_index + 6)]
            if d.get("original")
        ]

        req = assemble_scene_request(
            bible,
            [entry.get("original", "")],
            [line_index],
            context_hint="\n".join(prev_lines),
            priority_block=priority_block,
            lookahead_hint="\n".join(next_lines),
        )

        async def _on_cache_invalidated(stale_name: Optional[str] = None) -> None:
            try:
                if isinstance(proj_meta, dict):
                    meta_copy = dict(proj_meta)
                    invalidate_cache_slot(
                        meta_copy,
                        effective_model,
                        target_language=target_lang_name,
                        structured=bible.structured,
                        stale_cache_name=stale_name or active_cache_name,
                    )
                    await persist_cache_metadata_async(project_name, meta_copy)
            except Exception:
                pass

        usage_token = usage_ctx.set({
            "project": project_name,
            "episode": episode_name,
            "lane": "retranslate_line",
        })
        try:
            resp_text = await llm_factory.generate(
                model_name=effective_model,
                prompt=req.prompt,
                system_instruction=req.system_instruction,
                temperature=storage.get_project_setting(proj_meta, "temperature"),
                top_k=storage.get_project_setting(proj_meta, "top_k"),
                top_p=storage.get_project_setting(proj_meta, "top_p"),
                response_schema=req.response_schema,
                cache_name=active_cache_name,
                request_rules=req.request_rules,
                role="translation",
                on_cache_invalidated=_on_cache_invalidated if active_cache_name else None,
            )
        finally:
            usage_ctx.reset(usage_token)

        source_text = entry.get("original", "")
        clean_resp = strip_reasoning_blocks(resp_text or "")
        parsed = parse_structured(
            clean_resp,
            expected_count=1,
            source_lines=[source_text],
            target_lang=target_lang_name,
            target_lang_code=lang_code,
        )
        if parsed and len(parsed) > 0:
            new_text = parsed[0]["text"]
        else:
            new_text = sanitize_translation_text(
                clean_resp.strip(),
                source_text=source_text or None,
                target_lang=target_lang_name,
                target_lang_code=lang_code,
            )

    old_translated = entry.get("translated", "")
    if old_translated and old_translated != new_text:
        entry["previous_translated"] = old_translated
    entry["translated"] = new_text
    entry["retranslated_text"] = new_text

    if "translations" not in entry:
        entry["translations"] = {}
    entry["translations"][lang_code] = new_text
    if lang_code == primary_code:
        entry["translations"][primary_code] = new_text

    ep_meta, etag = await asyncio.to_thread(_save_retranslated_line_sync, project_name, episode_name, data)

    try:
        from services.translation_service import auto_export_translated_subtitle as _auto_export
        await run_in_export_executor(_auto_export, project_name, episode_name, data, ep_meta, force=True)
    except Exception:
        pass

    return JSONResponse(
        content={
            "status": "success",
            "line_index": line_index,
            "translated": new_text,
            "previous_translated": entry.get("previous_translated"),
            "etag": etag
        },
        headers={"ETag": etag} if etag else {}
    )


def _merge_episode_save_sync(project_name: str, episode_name: str, selected_lines: Dict[str, str]):
    data = storage.load_episode(project_name, episode_name)
    if not data:
        raise HTTPException(status_code=404, detail="Episode not found")

    for idx_str, text in selected_lines.items():
        try:
            idx = int(idx_str)
            if 0 <= idx < len(data["data"]):
                data["data"][idx]["translated"] = text
        except (ValueError, TypeError):
            continue

    metadata = storage.load_episode_metadata(project_name, episode_name) or {}
    metadata["translated"] = True

    storage.save_episode(project_name, episode_name, data["data"], metadata)
    return data["data"], metadata


@router.post("/projects/{project_name}/episodes/{episode_name}/merge")
async def merge_episode_translation(project_name: str, episode_name: str, request: MergeTranslationRequest):
    lines, metadata = await asyncio.to_thread(
        _merge_episode_save_sync, project_name, episode_name, request.selected_lines
    )
    await run_in_export_executor(
        auto_export_translated_subtitle, project_name, episode_name, lines, metadata, force=True
    )

    try:
        from services.agent_task_service import agent_task_service
        await asyncio.to_thread(agent_task_service.mark_task_completed, project_name, episode_name)
    except Exception:
        pass

    return {"status": "merged"}


# ---------------------------------------------------------------------------
# Export to Original Path (manual trigger)
# ---------------------------------------------------------------------------

def _export_episode_to_path_sync(project_name: str, episode_name: str) -> Dict[str, Any]:
    ep_data = storage.load_episode(project_name, episode_name)
    if not ep_data:
        raise HTTPException(status_code=404, detail="Episode not found")

    ep_meta = storage.load_episode_metadata(project_name, episode_name) or {}
    if not any(line.get("translated") for line in ep_data.get("data", [])):
        raise HTTPException(status_code=400, detail="Episode has no translated content")

    media_path = ep_meta.get("arr_media_path")
    if not media_path:
        raise HTTPException(status_code=400, detail="No media path recorded for this episode — cannot determine export location")

    try:
        exported_path = auto_export_translated_subtitle(project_name, episode_name, ep_data["data"], ep_meta, force=True)
        if not exported_path:
            # The exporter logs the cause and swallows it (background paths must not die on
            # one bad episode) — but a manual export must never report a success that
            # didn't happen. The usual cause is a stale/unreachable arr_media_path.
            raise HTTPException(
                status_code=500,
                detail=f"Export failed — could not write next to {media_path}. "
                       "The media path may be stale or unreachable; re-sync the project.",
            )
        return {"status": "exported", "path": exported_path}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Export failed: {str(e)}")


@router.post("/projects/{project_name}/episodes/{episode_name}/export-to-path")
async def export_episode_to_path(project_name: str, episode_name: str):
    """Manually trigger export of the translated subtitle next to its source media file."""
    return await run_in_export_executor(_export_episode_to_path_sync, project_name, episode_name)


def _call_auto_export_with_context(
    export_fn,
    project_name: str,
    episode_name: str,
    parsed_srt: List[Dict],
    ep_meta: Dict,
    *,
    force: bool = True,
    proj_meta: Optional[Dict] = None,
    global_config: Optional[Dict] = None,
    dir_listing_cache: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Invoke ``export_fn`` forwarding shared batch context kwargs when supported."""
    extra_kwargs = {
        "proj_meta": proj_meta,
        "global_config": global_config,
        "dir_listing_cache": dir_listing_cache,
    }
    try:
        params = inspect.signature(export_fn).parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if not accepts_var_kw:
            extra_kwargs = {k: v for k, v in extra_kwargs.items() if k in params}
    except (ValueError, TypeError):
        pass
    return export_fn(project_name, episode_name, parsed_srt, ep_meta, force=force, **extra_kwargs)


def _export_single_batch_item_sync(
    project_name: str,
    ep_name: str,
    proj_meta: Optional[Dict] = None,
    global_config: Optional[Dict] = None,
    dir_listing_cache: Optional[Dict[str, Any]] = None,
) -> tuple[bool, Optional[str]]:
    try:
        ep_data = storage.load_episode(project_name, ep_name)
        if not ep_data:
            return False, "not found"

        ep_meta = storage.load_episode_metadata(project_name, ep_name) or {}
        if not any(line.get("translated") for line in ep_data.get("data", [])):
            return False, "no translation"

        media_path = ep_meta.get("arr_media_path")
        if not media_path:
            return False, "no media path"

        exported_path = _call_auto_export_with_context(
            auto_export_translated_subtitle,
            project_name,
            ep_name,
            ep_data["data"],
            ep_meta,
            force=True,
            proj_meta=proj_meta,
            global_config=global_config,
            dir_listing_cache=dir_listing_cache,
        )
        if not exported_path:
            return False, f"could not write next to {media_path} (stale/unreachable media path)"
        return True, None
    except Exception as e:
        return False, str(e)


def _preload_batch_export_context_sync(
    project_name: str,
    episodes: Optional[List[str]],
) -> tuple[List[str], Dict[str, Any], Dict[str, Any]]:
    episode_names = episodes or storage.list_episodes(project_name)
    proj_meta = storage.load_project_metadata(project_name) or {}
    global_config = storage.load_global_config() or {}
    return episode_names, proj_meta, global_config


@router.post("/projects/{project_name}/batch-export-to-path")
async def batch_export_to_path(project_name: str, request: BatchDownloadRequest):
    """Manually trigger export for multiple episodes to their original media paths."""
    episode_names, proj_meta, global_config = await asyncio.to_thread(
        _preload_batch_export_context_sync, project_name, request.episodes
    )
    if not episode_names:
        return {"exported": [], "failed": [], "total": 0}

    dir_listing_cache: Dict[str, Any] = {}
    semaphore = asyncio.Semaphore(DEFAULT_EXPORT_MAX_WORKERS)

    async def _run_one(ep_name: str) -> tuple[bool, Optional[str]]:
        async with semaphore:
            return await run_in_export_executor(
                _export_single_batch_item_sync,
                project_name,
                ep_name,
                proj_meta,
                global_config,
                dir_listing_cache,
            )

    results = await asyncio.gather(*(_run_one(ep_name) for ep_name in episode_names))

    exported = []
    failed = []
    for ep_name, (ok, reason) in zip(episode_names, results):
        if ok:
            exported.append(ep_name)
        else:
            failed.append({"name": ep_name, "reason": reason})

    return {
        "exported": exported,
        "failed": failed,
        "total": len(episode_names)
    }


# ---------------------------------------------------------------------------
# Browser Download (single + batch ZIP)
# ---------------------------------------------------------------------------

def _build_single_download_sync(
    project_name: str,
    episode_name: str,
    lang: Optional[str],
    global_config: Dict[str, Any],
) -> tuple[str, bytes]:
    proj_meta = storage.load_project_metadata(project_name)
    ep_data = storage.load_episode(project_name, episode_name)
    if not proj_meta or not ep_data:
        raise HTTPException(status_code=404, detail="Project or episode not found")

    ep_meta = storage.load_episode_metadata(project_name, episode_name) or {}

    lang_code = _lang_code(lang) if lang else _lang_code(proj_meta.get("target_language", "English"))
    filename = _output_filename(episode_name, ep_meta, lang_code)
    srt_content = _prepare_srt_content(project_name, episode_name, ep_data, global_config, lang_code, ep_meta=ep_meta)
    from services.subtitle_timing import apply_export_offset
    srt_content = apply_export_offset(srt_content, ".srt", int(ep_meta.get("timing_offset_ms") or 0))
    return filename, srt_content.encode("utf-8-sig")


@router.get("/projects/{project_name}/episodes/{episode_name}/download")
async def download_single_episode(project_name: str, episode_name: str, lang: Optional[str] = None):
    """Download a single translated episode as a subtitle file, the same way the export writes it (ASS stays
    ASS, long lines balanced). ``lang``: one of the project's other target languages (default: the primary one).

    Uses the original source filename (adjusted language tag).
    Applies SubtitleEdit fixes if enabled.
    """
    global_config = await asyncio.to_thread(storage.load_global_config) or {}
    if global_config.get("apply_subtitle_edit_fixes"):
        filename, payload = await run_in_export_executor(
            _build_single_download_sync, project_name, episode_name, lang, global_config
        )
    else:
        filename, payload = await asyncio.to_thread(
            _build_single_download_sync, project_name, episode_name, lang, global_config
        )

    return StreamingResponse(
        BytesIO(payload),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": _content_disposition_attachment(filename)}
    )


def _preload_batch_download_context_sync(
    project_name: str,
    episodes: Optional[List[str]],
) -> tuple[Dict[str, Any], Dict[str, Any], List[str], str]:
    global_config = storage.load_global_config() or {}
    proj_meta = storage.load_project_metadata(project_name)
    if not proj_meta:
        raise HTTPException(status_code=404, detail="Project not found")
    episode_names = episodes or storage.list_episodes(project_name)
    lang_code = _lang_code(proj_meta.get("target_language", "English"))
    return global_config, proj_meta, episode_names, lang_code


def _prepare_batch_download_item_sync(
    project_name: str,
    ep_name: str,
    lang_code: str,
    global_config: Dict[str, Any],
    proj_meta: Optional[Dict[str, Any]] = None,
) -> Optional[tuple[str, bytes]]:
    ep_data = storage.load_episode(project_name, ep_name)
    if not ep_data:
        return None
    ep_meta = storage.load_episode_metadata(project_name, ep_name) or {}
    # Base name only: a stored name with "..\" or a drive would make a path-traversal zip member.
    filename = PureWindowsPath(_output_filename(ep_name, ep_meta, lang_code)).name or f"{ep_name}.srt"
    prepare_kwargs: Dict[str, Any] = {"ep_meta": ep_meta}
    if proj_meta is not None:
        prepare_kwargs["proj_meta"] = proj_meta
    try:
        se_target = getattr(_prepare_srt_content, "side_effect", None)
        sig_target = se_target if callable(se_target) else _prepare_srt_content
        params = inspect.signature(sig_target).parameters
        if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            prepare_kwargs = {k: v for k, v in prepare_kwargs.items() if k in params}
    except (ValueError, TypeError):
        pass
    srt_content = _prepare_srt_content(
        project_name,
        ep_name,
        ep_data,
        global_config,
        lang_code,
        **prepare_kwargs,
    )
    return filename, srt_content.encode("utf-8-sig")


def _assemble_batch_download_zip_sync(items: List[Optional[tuple[str, bytes]]]) -> BytesIO:
    buffer = BytesIO()
    with ZipFile(buffer, 'w') as zf:
        for item in items:
            if item is None:
                continue
            filename, encoded = item
            zf.writestr(filename, encoded)
    buffer.seek(0)
    return buffer


@router.post("/projects/{project_name}/batch-download")
async def batch_download(project_name: str, request: BatchDownloadRequest):
    """Download multiple translated episodes as a ZIP archive.

    Each file inside the ZIP uses the original source filename with the target
    language tag.  SubtitleEdit fixes are applied per-file if enabled.
    """
    global_config, proj_meta, episode_names, lang_code = await asyncio.to_thread(
        _preload_batch_download_context_sync, project_name, request.episodes
    )

    use_export_executor = bool(global_config.get("apply_subtitle_edit_fixes"))
    semaphore = asyncio.Semaphore(DEFAULT_EXPORT_MAX_WORKERS)

    async def _prepare_one(ep_name: str) -> Optional[tuple[str, bytes]]:
        async with semaphore:
            if use_export_executor:
                return await run_in_export_executor(
                    _prepare_batch_download_item_sync,
                    project_name,
                    ep_name,
                    lang_code,
                    global_config,
                    proj_meta,
                )
            return await asyncio.to_thread(
                _prepare_batch_download_item_sync,
                project_name,
                ep_name,
                lang_code,
                global_config,
                proj_meta,
            )

    prepared_items = await asyncio.gather(*(_prepare_one(ep_name) for ep_name in episode_names))
    buffer = await asyncio.to_thread(_assemble_batch_download_zip_sync, prepared_items)

    return StreamingResponse(
        buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": _content_disposition_attachment(
                f"{project_name}_export.zip", fallback="export.zip"
            )
        }
    )
