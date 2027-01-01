"""
Export formatting, subtitle output conformance, and SubtitleEdit integration.
"""

import copy
import inspect
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, List, Dict, Optional, Tuple

from utils import storage
from utils.language_codes import to_code, output_filename_from_original
from utils.media_roots import strict_media_roots
from utils.paths import get_allowed_project_roots, resolve_contained_dir
from utils.subtitle_fixer import _run_se_cli, SubtitleEditUnavailable  # noqa: F401 — _run_se_cli: re-exported by translation_service
from utils.translation_lookup import get_entry_translation
import utils.source_clean as source_clean
import utils.subtitle_fixer as subtitle_fixer

logger = logging.getLogger(__name__)
_dir_listing_cache_lock = threading.Lock()
_output_path_locks_guard = threading.Lock()
_output_path_locks: Dict[str, threading.RLock] = {}


def _normalize_output_lock_key(path: Path) -> str:
    """Return an OS-normalized canonical key for serializing writes to the same output path."""
    try:
        resolved = os.path.abspath(os.fspath(path))
    except Exception:
        resolved = str(path)
    return os.path.normcase(os.path.normpath(resolved))


def _get_output_path_lock(path: Path) -> threading.RLock:
    """Return the persistent per-normalized-path re-entrant lock (never evicted)."""
    key = _normalize_output_lock_key(path)
    with _output_path_locks_guard:
        lock = _output_path_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _output_path_locks[key] = lock
        return lock


def _apply_output_conformance(
    rows: List[Dict],
    target_lang_code: str,
    global_config: Dict,
    primary_lang_code: Optional[str] = None,
) -> None:
    """Re-wrap over-long lines for OUTPUT only — mutates the given (copied) rows.

    Conformance wrapping is a formatting fix, so like SubtitleEdit fixes it belongs at
    export, never in the editor's 1:1 data.
    """
    try:
        from utils.subtitle_conformance import default_limits, apply_wrapping
        from utils.text_normalize import sanitize_translation_text
        limits = default_limits(global_config, target_lang_code=target_lang_code)
        had_text: List[bool] = []
        for line in rows:
            raw_trans = get_entry_translation(
                line,
                target_lang_code,
                primary_lang_code=primary_lang_code,
            )
            has_text = bool(raw_trans)
            had_text.append(has_text)
            sanitized = (
                sanitize_translation_text(
                    raw_trans,
                    source_text=line.get("original", ""),
                    target_lang_code=target_lang_code,
                )
                if raw_trans
                else ""
            )
            line["translated"] = sanitized
            if has_text:
                line.setdefault("translations", {})[target_lang_code] = sanitized
        apply_wrapping(rows, limits, target_lang_code=target_lang_code)
        for line, has_text in zip(rows, had_text):
            if has_text:
                line.setdefault("translations", {})[target_lang_code] = line.get("translated", "")
    except Exception as e:
        logger.warning(f"Output conformance wrapping failed: {e}")


def _scan_dir_1level_cached(
    dir_path: Path,
    dir_listing_cache: Dict[str, Any],
    video_exts: set,
) -> Optional[Tuple[List[Path], Dict[str, Path]]]:
    """Return cached (video_files, all_files_by_lower_path) for a single directory, or None if unreadable."""
    cache_key = f"dir1:{str(dir_path).lower()}"
    with _dir_listing_cache_lock:
        if cache_key in dir_listing_cache:
            return dir_listing_cache[cache_key]

        videos: List[Path] = []
        all_files: Dict[str, Path] = {}
        try:
            with os.scandir(dir_path) as it:
                for entry in it:
                    try:
                        if entry.is_file():
                            p = Path(entry.path)
                            all_files[str(p).lower()] = p
                            if os.path.splitext(entry.name)[1].lower() in video_exts:
                                videos.append(p)
                    except OSError:
                        continue
        except OSError:
            dir_listing_cache[cache_key] = None
            return None

        result = (videos, all_files)
        dir_listing_cache[cache_key] = result
        return result


def _scan_root_2level_cached(
    root_path: Path,
    dir_listing_cache: Dict[str, Any],
    video_exts: set,
) -> Optional[Tuple[List[Path], Dict[str, Path]]]:
    """Return cached (video_files, all_files_by_lower_path) across root and its immediate subdirs, or None."""
    cache_key = f"tree2:{str(root_path).lower()}"
    with _dir_listing_cache_lock:
        if cache_key in dir_listing_cache:
            return dir_listing_cache[cache_key]

        videos: List[Path] = []
        all_files: Dict[str, Path] = {}
        try:
            with os.scandir(root_path) as it:
                for entry in it:
                    try:
                        if entry.is_file():
                            p = Path(entry.path)
                            all_files[str(p).lower()] = p
                            if os.path.splitext(entry.name)[1].lower() in video_exts:
                                videos.append(p)
                        elif entry.is_dir():
                            try:
                                with os.scandir(entry.path) as sub_it:
                                    for sub_entry in sub_it:
                                        try:
                                            if sub_entry.is_file():
                                                ep = Path(sub_entry.path)
                                                all_files[str(ep).lower()] = ep
                                                if os.path.splitext(sub_entry.name)[1].lower() in video_exts:
                                                    videos.append(ep)
                                        except OSError:
                                            continue
                            except OSError:
                                continue
                    except OSError:
                        continue
        except OSError:
            dir_listing_cache[cache_key] = None
            return None

        result = (videos, all_files)
        dir_listing_cache[cache_key] = result
        return result


def resolve_cross_share_media(
    media_path: Optional[str],
    episode_name: Optional[str] = None,
    metadata: Optional[Dict] = None,
    global_config: Optional[Dict] = None,
    project_name: Optional[str] = None,
    resolver: Optional[Any] = None,
    proj_meta: Optional[Dict] = None,
    dir_listing_cache: Optional[Dict[str, Any]] = None,
) -> Optional[Path]:
    """Re-resolve stale or cross-share media paths when direct path mapping fails.

    When mapped_media and its parent do not exist on disk, checks project_meta["arr_path"]
    and probes alternative path_mappings roots while preserving relative path tails.
    Updates metadata["arr_media_path"] if resolved to a new valid file path.
    """
    if not media_path:
        return None
    if metadata is None:
        metadata = {}
    if global_config is None:
        global_config = storage.load_global_config()
    if dir_listing_cache is None:
        dir_listing_cache = {}

    mappings = global_config.get("arr_path_mappings", [])
    if resolver is None:
        from integrations.path_resolver import PathResolver
        resolver = PathResolver(mappings)

    # 1. Direct check (find_media_file already calls resolver.resolve and verifies existence)
    found = resolver.find_media_file(media_path, episode_name=episode_name)
    if found:
        p = Path(found)
        if p.is_file():
            if str(p) != media_path:
                metadata["arr_media_path"] = str(p)
            return p

    video_exts = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov"}
    target_filename = Path(media_path).name
    target_filename_lower = target_filename.lower()
    ep_lower = episode_name.lower() if episode_name else None

    # 2. Check project_meta["arr_path"] / "path" / "media_path"
    if proj_meta is None:
        proj_name = project_name or metadata.get("project_name")
        proj_meta = storage.load_project_metadata(proj_name) if proj_name else None

    if proj_meta:
        strict = strict_media_roots(global_config)
        allowed_roots = get_allowed_project_roots(global_config=global_config) if strict else []
        parent_dir_name = Path(media_path).parent.name
        for pkey in ("arr_path", "path", "media_path", "root_folder_path"):
            cand_folder = proj_meta.get(pkey)
            if not cand_folder:
                continue
            res_key = f"resolved:{str(cand_folder).lower()}"
            with _dir_listing_cache_lock:
                if res_key in dir_listing_cache:
                    resolved_folder = dir_listing_cache[res_key]
                else:
                    resolved_folder = resolver.resolve(cand_folder)
                    dir_listing_cache[res_key] = resolved_folder
            if not resolved_folder:
                continue
            rf_path = Path(resolved_folder)
            if strict and pkey != "arr_path":
                contained = resolve_contained_dir(rf_path, allowed_roots=allowed_roots)
                if contained is None:
                    logger.warning(
                        f"Skipped uncontained fallback project {pkey} directory {cand_folder!r} "
                        f"during stale media resolution"
                    )
                    continue
                rf_path = contained

            scanned = _scan_root_2level_cached(rf_path, dir_listing_cache, video_exts)
            if scanned is None:
                continue
            videos, all_files = scanned

            if parent_dir_name:
                cand_in_season = rf_path / parent_dir_name / target_filename
                matched = all_files.get(str(cand_in_season).lower())
                if matched is not None:
                    metadata["arr_media_path"] = str(matched)
                    return matched

            cand_direct = rf_path / target_filename
            matched = all_files.get(str(cand_direct).lower())
            if matched is not None:
                metadata["arr_media_path"] = str(matched)
                return matched

            for v in videos:
                v_name_lower = v.name.lower()
                if v_name_lower == target_filename_lower or (ep_lower and ep_lower in v_name_lower):
                    metadata["arr_media_path"] = str(v)
                    return v

    # 3. Probe alternative path_mappings roots preserving relative tail
    norm_media = media_path.replace("\\", "/")
    tails_to_try = []
    for m in mappings:
        rem = (m.get("remote") or "").replace("\\", "/").rstrip("/")
        if rem and norm_media.lower().startswith(rem.lower()):
            tail = norm_media[len(rem):].lstrip("/")
            if tail and tail not in tails_to_try:
                tails_to_try.append(tail)

    parent_tail = Path(media_path).parent.name
    if parent_tail:
        season_tail = f"{parent_tail}/{target_filename}"
        if season_tail not in tails_to_try:
            tails_to_try.append(season_tail)
    if target_filename not in tails_to_try:
        tails_to_try.append(target_filename)

    import re
    ep_pattern = re.compile(rf"(?i)(?:\b|_){re.escape(episode_name)}(?:\b|_)") if episode_name else None

    for m in mappings:
        local_root_str = m.get("local")
        if not local_root_str:
            continue
        local_root = Path(local_root_str)
        root_ok_key = f"isdir:{str(local_root).lower()}"
        with _dir_listing_cache_lock:
            if root_ok_key in dir_listing_cache:
                root_ok = dir_listing_cache[root_ok_key]
            else:
                try:
                    root_ok = local_root.is_dir()
                except OSError:
                    root_ok = False
                dir_listing_cache[root_ok_key] = root_ok
        if not root_ok:
            continue

        for tail in tails_to_try:
            cand = local_root / tail
            dir_scanned = _scan_dir_1level_cached(cand.parent, dir_listing_cache, video_exts)
            if dir_scanned is None:
                continue
            dir_videos, dir_all_files = dir_scanned
            matched = dir_all_files.get(str(cand).lower())
            if matched is not None:
                metadata["arr_media_path"] = str(matched)
                return matched
            if ep_lower:
                for f in dir_videos:
                    if (ep_pattern and ep_pattern.search(f.name)) or ep_lower in f.name.lower():
                        metadata["arr_media_path"] = str(f)
                        return f

    return None


def _current_media_file(
    episode_name: str,
    metadata: Dict,
    global_config: Dict,
    project_name: Optional[str] = None,
    proj_meta: Optional[Dict] = None,
    dir_listing_cache: Optional[Dict[str, Any]] = None,
) -> Optional[Path]:
    """The episode's video file as it is named on disk *now*.

    Sonarr/Radarr upgrades and renames replace the file behind ``arr_media_path``
    ("... AAC 2.0.mkv" -> "... Opus 2.0.mkv"). Naming the subtitle after the stale
    path would leave it orphaned for Plex, so look the episode up in its folder
    and remember the new path.
    """
    media_path = metadata.get("arr_media_path")
    if not media_path:
        return None
    from integrations.path_resolver import PathResolver
    resolver = PathResolver(global_config.get("arr_path_mappings", []))
    found = resolver.find_media_file(media_path, episode_name=episode_name)
    if found:
        if found != media_path:
            logger.info(f"Media file for {episode_name} is now '{Path(found).name}' (was '{Path(media_path).name}').")
            metadata["arr_media_path"] = found
        return Path(found)

    resolved_cross = resolve_cross_share_media(
        media_path=media_path,
        episode_name=episode_name,
        metadata=metadata,
        global_config=global_config,
        project_name=project_name or metadata.get("project_name"),
        resolver=resolver,
        proj_meta=proj_meta,
        dir_listing_cache=dir_listing_cache,
    )
    if resolved_cross:
        return resolved_cross

    resolved = resolver.resolve(media_path)
    return Path(resolved) if resolved else None


def _process_umask() -> int:
    """The umask this process creates files with (Docker: UMASK), read once."""
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


_FILE_MODE = 0o666 & ~_process_umask()


def _atomic_write_text(path: Path, content: str, encoding: str = "utf-8-sig") -> None:
    """Write ``content`` to ``path`` via a temp file in the same folder + ``os.replace``.

    Readers (Plex, players) therefore see either the old file or the complete new one,
    never a half-written file. The temp file is removed on failure. The file gets the usual
    permissions (0666 less the umask), not the temp file's owner-only 0600: a media server that
    runs as another user must be able to read it.

    Serialized per normalized output path so concurrent parallel batch exports never collide
    on ``os.replace`` to the same destination file.
    """
    path = Path(path)
    with _get_output_path_lock(path):
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
                f.write(content)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            try:
                os.chmod(tmp_name, _FILE_MODE)
            except OSError:
                pass   # a share that ignores modes (SMB, some NAS mounts)
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def _foreign_blocked(path: Path, metadata: Dict, protect: bool, force: bool) -> bool:
    """True when ``path`` exists, is not Omnisub's own file and must not be overwritten."""
    if force or not protect:
        return False
    try:
        if not path.exists():
            return False
    except OSError:
        return False
    from services.autopilot import ownership
    return not ownership.is_ours(path, metadata)


def _register_written(path: Path, project_name: Optional[str], episode_name: Optional[str]) -> None:
    """Record ``path`` as Omnisub's own and let Plex know it is there (debounced, off-thread)."""
    from services.autopilot import ownership
    ownership.register_file(str(path), project_name, episode_name)
    from services.plex_refresh import request_refresh
    request_refresh(path)


def _remove_superseded_target(previous: Optional[str], current: Path, metadata: Optional[Dict] = None,
                              source_is_srt: bool = False) -> None:
    """Delete our previous export when it was written under an outdated video name, or as ASS for an episode
    whose source is now an SRT (``source_is_srt``: it was extracted again in that format): left there, it would
    keep an older translation that nothing updates. Only a file Omnisub wrote and nobody changed since goes."""
    if not previous:
        return
    from utils.subtitle_naming import split_subtitle_name
    old = Path(previous)
    old_stem, old_suffix = split_subtitle_name(old.name)
    new_stem, new_suffix = split_subtitle_name(current.name)
    old_tag = old_suffix[: len(old_suffix) - len(old.suffix)].lower()
    new_tag = new_suffix[: len(new_suffix) - len(current.suffix)].lower()
    now_srt = (source_is_srt and old_tag == new_tag and old.suffix.lower() in (".ass", ".ssa")
               and current.suffix.lower() == ".srt")
    # Otherwise: the same kind of file (e.g. ".el.ass") under an outdated stem; a different kind beside it is
    # not something this export replaces.
    if not now_srt and (old_suffix.lower() != new_suffix.lower() or old_stem.lower() == new_stem.lower()):
        return
    try:
        if old.parent == current.parent and old.is_file():
            video_exts = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov"}
            if not now_srt and any(
                f.is_file() and f.stem.lower() == old_stem.lower() and f.suffix.lower() in video_exts
                for f in current.parent.iterdir()
            ):
                return
            from services.autopilot import ownership
            if not ownership.is_ours(old, metadata):
                logger.info(f"Kept '{old.name}': it is not a file Omnisub wrote.")
                return
            old.unlink()
            ownership.forget(old)
            logger.info(f"Removed superseded subtitle '{old.name}' (now '{current.name}').")
    except OSError as e:
        logger.warning(f"Could not remove superseded subtitle '{old}': {e}")


# Sidecar flavours that are a different track, not another copy of the dialogue.
_FLAVOUR_TOKENS = {"forced", "sdh", "hi", "cc", "signs"}


def _remove_replaced_siblings(media_file: Path, tgt_lang: str, keep: set) -> None:
    """After a retranslation, delete the other same-language dialogue sidecars of this video.

    A replaced ``.el.srt`` next to a new ``.el.ass`` would leave the player with two Greek
    tracks, one of them the bad one the viewer asked to replace.
    """
    from services.autopilot import media_inspect, ownership
    for path in media_inspect.find_language_sidecars(str(media_file), tgt_lang):
        p = Path(path)
        if p.name.lower() in keep:
            continue
        middle = p.name.lower()[len(media_file.stem) + 1:-len(p.suffix)] if p.name.lower().startswith(
            media_file.stem.lower() + ".") else ""
        if any(tok in _FLAVOUR_TOKENS for tok in middle.split(".")):
            continue
        try:
            p.unlink()
            ownership.forget(p)
            logger.info(f"Removed replaced subtitle '{p.name}' after retranslation.")
        except OSError as e:
            logger.warning(f"Could not remove replaced subtitle '{p}': {e}")


def _ass_rows_to_srt(
    rows: List[Dict],
    tgt_lang: str,
    primary_lang_code: Optional[str] = None,
) -> str:
    """Plain SRT of the spoken dialogue of an ASS episode, for players without ASS support.

    Only translated dialogue events are included (signs, karaoke and drawings are
    typesetting and have no place in a plain-text track); stacked layers with the same
    timing and text collapse to one cue.
    """
    from utils.ass_parser import _srt_timecode_to_ms, strip_ass_overrides_to_plain_text
    from utils.srt_parser import normalize_srt_cue_text

    cues, seen = [], set()
    for r in rows:
        meta = r.get("_ass") or {}
        if meta.get("kind") != "dialogue" or meta.get("translatable") is False:
            continue
        text = normalize_srt_cue_text(
            strip_ass_overrides_to_plain_text(
                get_entry_translation(r, tgt_lang, primary_lang_code=primary_lang_code)
            )
        )
        if not text:
            continue
        start, end = _srt_timecode_to_ms(r.get("timecode", ""))
        key = (start, end, text)
        if key in seen:
            continue
        seen.add(key)
        cues.append((start, end, r.get("timecode"), text))
    cues.sort(key=lambda c: (c[0], c[1]))
    return "\n".join(f"{i}\n{tc}\n{t}\n" for i, (_, _, tc, t) in enumerate(cues, start=1))


def _write_plain_srt_companion(rows: List[Dict], media_file: Path, tgt_lang: str,
                               metadata: Optional[Dict] = None, project_name: Optional[str] = None,
                               episode_name: Optional[str] = None, protect: bool = True,
                               force: bool = False, global_config: Optional[Dict] = None,
                               primary_lang_code: Optional[str] = None) -> Optional[str]:
    """Write ``<video stem>.<lang>.srt`` beside the styled ``.ass`` export.

    Applies output conformance (sanitization & line wrapping) on a copy of the
    dialogue rows so plain SRT companions stay readable on TV/mobile players.
    Atomic, guarded against foreign files and registered like the main export.
    Returns the path written, else None.
    """
    from utils.ass_parser import _srt_timecode_to_ms, strip_ass_overrides_to_plain_text, unify_layer_duplicates
    from utils.language_codes import file_lang_tag
    gc = global_config if global_config is not None else (storage.load_global_config() or {})
    if primary_lang_code is None and project_name:
        proj_meta = storage.load_project_metadata(project_name) or {}
        primary_lang_code = to_code(proj_meta.get("target_language", "Greek"))
    path = media_file.parent / f"{media_file.stem}.{file_lang_tag(tgt_lang, gc.get('subtitle_lang_style'))}.srt"
    try:
        dialogue_rows: List[Dict] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            meta = r.get("_ass") or {}
            if meta.get("kind") != "dialogue" or meta.get("translatable") is False:
                continue
            cleaned_row = copy.deepcopy(r)
            raw_text = get_entry_translation(cleaned_row, tgt_lang, primary_lang_code=primary_lang_code)
            plain_text = strip_ass_overrides_to_plain_text(raw_text)
            cleaned_row["translated"] = plain_text
            if plain_text:
                cleaned_row.setdefault("translations", {})[tgt_lang] = plain_text
            elif isinstance(cleaned_row.get("translations"), dict):
                cleaned_row["translations"][tgt_lang] = ""
            ass_meta = cleaned_row["_ass"]
            if cleaned_row.get("timecode") and (ass_meta.get("start_ms") is None or ass_meta.get("end_ms") is None):
                # Without its times, a repeated line elsewhere in the episode would count as a layer of this one.
                ass_meta["start_ms"], ass_meta["end_ms"] = _srt_timecode_to_ms(cleaned_row["timecode"])
            dialogue_rows.append(cleaned_row)
        if dialogue_rows:
            # Stacked layers whose translations diverged become one cue, as in the styled export.
            unify_layer_duplicates(dialogue_rows, lang_code=tgt_lang, primary_lang_code=primary_lang_code)
            _apply_output_conformance(dialogue_rows, tgt_lang, gc, primary_lang_code=primary_lang_code)
        content = _ass_rows_to_srt(dialogue_rows, tgt_lang, primary_lang_code=primary_lang_code)
        if not content.strip():
            return None
        from services.subtitle_timing import apply_export_offset
        content = apply_export_offset(content, "srt", (metadata or {}).get("timing_offset_ms"))
        with _get_output_path_lock(path):
            if _foreign_blocked(path, metadata or {}, protect, force):
                logger.warning(f"Not writing SRT companion '{path}': a subtitle Omnisub did not write is already there.")
                return None
            _atomic_write_text(path, content, "utf-8-sig")
            _register_written(path, project_name, episode_name)
        return str(path)
    except Exception as e:
        logger.error(f"Could not write plain SRT companion '{path}': {e}")
        return None


def _has_translated_srt_sibling(
    project_name: str,
    episode_name: str,
    tgt_lang: str,
    proj_meta: Optional[Dict] = None,
) -> bool:
    """True when the project holds a translated SRT sibling of this ASS episode.

    The dual-format sync keeps an episode's plain ``.srt`` as ``"<episode> [srt]"`` with its
    own translation; that sibling exports the real ``<video>.el.srt``, which is a better file
    than the dialogue-only companion derived from the ASS rows -- so the companion stands down.
    """
    try:
        from integrations.media_sync_engine import secondary_episode_name
        sibling = secondary_episode_name(episode_name, "srt")
        data = (storage.load_episode(project_name, sibling) or {}).get("data") or []
        pm = proj_meta if proj_meta is not None else (storage.load_project_metadata(project_name) or {})
        primary_lang_code = to_code(pm.get("target_language", "Greek"))
        return any(
            bool(get_entry_translation(row, tgt_lang, primary_lang_code=primary_lang_code))
            for row in data
        )
    except Exception as e:
        logger.debug(f"SRT sibling lookup failed for {project_name}/{episode_name}: {e}")
        return False


def _auto_export_dir_path(export_dir: str, original_filename: Optional[str], fallback_name: str,
                          tgt_lang: str) -> Optional[Path]:
    """Target path inside the project's auto-export folder, or None when it would land outside it.

    Only the base name of the stored source name is used ("/" and "\\" both split, so an
    uploaded "..\\..\\x.srt" or an absolute name cannot escape the folder)."""
    from pathlib import PureWindowsPath
    base = PureWindowsPath(original_filename or "").name
    if base in ("", ".", ".."):
        base = PureWindowsPath(fallback_name).name
    path = Path(export_dir) / output_filename_from_original(base, tgt_lang)
    try:
        path.resolve().relative_to(Path(export_dir).resolve())
    except ValueError:
        return None
    return path


def auto_export_translated_subtitle(
    project_name: str,
    episode_name: str,
    parsed_srt: List[Dict],
    metadata: Dict,
    force: bool = False,
    lang_code: Optional[str] = None,
    proj_meta: Optional[Dict] = None,
    global_config: Optional[Dict] = None,
    dir_listing_cache: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Export the translated subtitle next to its media file (and to the optional
    auto-export dir). Returns the media-adjacent target path if written, else None.

    All output-level fixes (conformance wrapping, SubtitleEdit FixCommonErrors +
    SplitLongLines) are applied HERE, on a copy / on the written file — never to the
    editor's ``parsed_srt`` / data.json, which must stay 1:1 with the source.

    Files are written atomically and registered as Omnisub's own. With the setting
    ``autopilot_protect_foreign_subs`` (default on) an existing subtitle Omnisub did not
    write is never overwritten unless ``force`` is true (explicit user exports); the
    episode then gets a ``translation_warning`` and None is returned.

    An on-demand retranslation marks the episode ``replace_target_once``: its next
    successful export replaces whatever Greek sidecar is there (foreign or not), removes
    the same-language sidecars of other formats so the player shows one track, and clears
    the mark. Forced/SDH flavours and tracks inside the video are never touched.
    """
    exported_path: Optional[str] = None
    replace = bool(metadata.get("replace_target_once"))
    force = force or replace
    try:
        # Map target language name to code
        if proj_meta is None:
            proj_meta = storage.load_project_metadata(project_name) or {}
        target_lang_name = proj_meta.get("target_language", "Greek")
        primary_lang = to_code(target_lang_name)
        tgt_lang = to_code(lang_code) if lang_code else primary_lang
        is_primary_lang = (tgt_lang == primary_lang)

        gc = (global_config if global_config is not None else storage.load_global_config()) or {}
        protect = bool(gc.get("autopilot_protect_foreign_subs", True))

        # 1. Export next to the media file, named after the video as it is named now
        media_file = _current_media_file(
            episode_name,
            metadata,
            gc,
            project_name=project_name,
            proj_meta=proj_meta,
            dir_listing_cache=dir_listing_cache,
        )

        original_content, original_ext = storage.load_original_subtitle(project_name, episode_name)
        ext = original_ext.lstrip('.') if original_ext else "srt"

        export_rows = parsed_srt
        if not is_primary_lang:
            export_rows = [
                {**c, "translated": get_entry_translation(c, tgt_lang, primary_lang_code=primary_lang)} if isinstance(c, dict) else c
                for c in parsed_srt
            ]
        if gc.get("conformance_enabled", False) and ext not in ("ass", "ssa"):
            export_rows = copy.deepcopy(export_rows)
            _apply_output_conformance(export_rows, tgt_lang, gc, primary_lang_code=primary_lang)

        reconstruct_fn = source_clean.reconstruct_cleaned_srt
        reconstruct_kwargs: Dict[str, Any] = {
            "ep_meta": metadata,
            "proj_meta": proj_meta,
            "global_config": gc,
            "original_content": original_content,
            "original_ext": original_ext,
        }
        try:
            se_target = getattr(reconstruct_fn, "side_effect", None)
            sig_target = se_target if callable(se_target) else reconstruct_fn
            params = inspect.signature(sig_target).parameters
            if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                reconstruct_kwargs = {k: v for k, v in reconstruct_kwargs.items() if k in params}
        except (ValueError, TypeError):
            pass
        translated_srt_content = reconstruct_fn(
            project_name, episode_name, export_rows, tgt_lang, **reconstruct_kwargs
        )

        se_applied = False
        if gc.get("apply_subtitle_edit_fixes") and ext not in ["ass", "ssa"]:
            try:
                import services.translation_service as ts
                se_fn = getattr(ts, "_run_se_cli", subtitle_fixer._run_se_cli)
                translated_srt_content = subtitle_fixer._call_se_cli(
                    se_fn, translated_srt_content, tgt_lang
                )
                se_applied = True
            except SubtitleEditUnavailable:
                pass
            except Exception as e:
                logger.warning(f"SubtitleEdit fixes failed at export for {project_name}/{episode_name}: {e}")

        from services.subtitle_timing import apply_export_offset
        from utils.media_roots import runtime_roots, validate_runtime_path_in_roots

        translated_srt_content = apply_export_offset(translated_srt_content, ext, metadata.get("timing_offset_ms"))
        allowed_roots = runtime_roots(gc)  # None: no restriction (strict_media_roots off)

        if media_file:
            from utils.language_codes import file_lang_tag
            lang_tag = file_lang_tag(tgt_lang, (gc or {}).get("subtitle_lang_style"))
            target_filename = f"{media_file.stem}.{lang_tag}.{ext}"
            target_srt_path = media_file.parent / target_filename
            media_ok, _, media_reason = validate_runtime_path_in_roots(
                media_file, allowed_roots, must_exist=False, expect_dir=False
            )
            target_ok, _, target_reason = validate_runtime_path_in_roots(
                target_srt_path, allowed_roots, must_exist=False, expect_dir=False
            )
            if not media_ok or not target_ok:
                logger.warning(
                    "Blocked auto-export next to unsafe or out-of-root media path %r for %s/%s (%s)",
                    str(media_file),
                    project_name,
                    episode_name,
                    media_reason if not media_ok else target_reason,
                )
            else:
                try:
                    if not target_srt_path.parent.exists():
                        raise FileNotFoundError(f"Output directory does not exist or is unreachable: '{target_srt_path.parent}'.")
                    with _get_output_path_lock(target_srt_path):
                        if _foreign_blocked(target_srt_path, metadata, protect, force):
                            msg = (f"Not exported: '{target_srt_path.name}' already exists and was not written by Omnisub "
                                   f"(protected). Export manually to replace it.")
                            logger.warning(f"{msg} [{project_name}/{episode_name}]")
                            metadata["translation_warning"] = msg
                            storage.save_episode_metadata(project_name, episode_name, metadata)
                            main_written = False
                        else:
                            _atomic_write_text(target_srt_path, translated_srt_content, "utf-8-sig")
                            _register_written(target_srt_path, project_name, episode_name)
                            logger.info(f"Auto-exported translated subtitle next to media: {target_srt_path}")
                            prev_path = metadata.get("arr_target_path") if is_primary_lang else (metadata.get("arr_target_paths") or {}).get(tgt_lang)
                            _remove_superseded_target(prev_path, target_srt_path, metadata,
                                                      source_is_srt=(original_ext or "").lstrip(".").lower() == "srt")
                            main_written = True

                    if ext in ("ass", "ssa") and not _has_translated_srt_sibling(
                        project_name, episode_name, tgt_lang, proj_meta=proj_meta
                    ):
                        _write_plain_srt_companion(
                            export_rows, media_file, tgt_lang, metadata, project_name, episode_name, protect, force,
                            global_config=gc, primary_lang_code=primary_lang)

                    if main_written and replace:
                        _remove_replaced_siblings(media_file, tgt_lang, keep={target_srt_path.name.lower(),
                            f"{media_file.stem}.{lang_tag}.srt".lower()}
                            if ext in ("ass", "ssa") else {target_srt_path.name.lower()})
                        metadata.pop("replace_target_once", None)

                    if main_written:
                        if is_primary_lang:
                            metadata["arr_has_target"] = True
                            metadata["arr_target_path"] = str(target_srt_path)
                        else:
                            metadata.setdefault("arr_target_paths", {})[tgt_lang] = str(target_srt_path)
                        metadata.pop("translation_warning", None)
                        storage.save_episode_metadata(project_name, episode_name, metadata)
                        exported_path = str(target_srt_path)
                        try:
                            from services import subtitle_archive
                            subtitle_archive.archive_subtitle(
                                project_name=project_name,
                                episode_name=episode_name,
                                lang=tgt_lang,
                                target_path=target_srt_path,
                                target_content=translated_srt_content,
                                cue_count=None if se_applied else len(export_rows),
                                source_content=original_content,
                                source_ext=original_ext,
                                proj_meta=proj_meta,
                                ep_meta=metadata,
                            )
                        except Exception as arch_err:
                            logger.debug(f"Subtitle archive skipped for {project_name}/{episode_name}: {arch_err}")
                except (OSError, FileNotFoundError) as write_err:
                    logger.error(f"Failed to auto-export subtitle to '{target_srt_path}': {write_err}")
                    try:
                        from services.queue_service import enqueue_export_retry
                        enqueue_export_retry(
                            project_name=project_name,
                            episode_name=episode_name,
                            target_path=str(target_srt_path),
                            lang=tgt_lang,
                            error=str(write_err),
                        )
                    except Exception as q_err:
                        logger.error(f"Failed to enqueue export retry from auto_export: {q_err}")
                    metadata["translation_warning"] = f"Export scheduled for retry: {target_srt_path} ({write_err})"
                    storage.save_episode_metadata(project_name, episode_name, metadata)
            
        # 2. Export to settings-defined auto_export_dir if enabled
        project_settings = proj_meta.get("settings", {})
        if project_settings.get("auto_export_enabled") and project_settings.get("auto_export_dir"):
            export_dir = project_settings.get("auto_export_dir")
            dir_ok, resolved_export_dir, dir_reason = validate_runtime_path_in_roots(
                export_dir, allowed_roots, must_exist=False, expect_dir=True
            )
            if not dir_ok or resolved_export_dir is None:
                logger.warning(
                    "Blocked auto-export to unsafe or out-of-root directory %r for %s/%s (%s)",
                    export_dir,
                    project_name,
                    episode_name,
                    dir_reason,
                )
            else:
                os.makedirs(resolved_export_dir, exist_ok=True)
                export_path = _auto_export_dir_path(str(resolved_export_dir), metadata.get("original_filename"),
                                                    f"{episode_name}.{ext}", tgt_lang)
                if export_path is None:
                    logger.warning(f"Skipped auto-export for {project_name}/{episode_name}: the file name "
                                   f"{metadata.get('original_filename')!r} would land outside {export_dir!r}")
                else:
                    out_ok, _, out_reason = validate_runtime_path_in_roots(
                        export_path, allowed_roots, must_exist=False, expect_dir=False
                    )
                    if not out_ok:
                        logger.warning(
                            "Blocked auto-export file write to unsafe path %r for %s/%s (%s)",
                            str(export_path),
                            project_name,
                            episode_name,
                            out_reason,
                        )
                    else:
                        _atomic_write_text(export_path, translated_srt_content, "utf-8")
                        logger.info(f"Auto-exported translated subtitle to dir: {export_path}")
            
    except Exception as e:
        logger.error(f"Error auto-exporting translated subtitle for {project_name}/{episode_name}: {e}", exc_info=True)
    return exported_path
