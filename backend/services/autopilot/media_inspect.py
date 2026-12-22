"""What does this video already have? Shared by on-demand requests and the autopilot.

One blocking function, ``inspect``: sidecars next to the video (target and source
language, any format and naming variant), the container's subtitle tracks (probe
cache first) and, from those, which source the autopilot would translate from.
"""

from bisect import bisect_left
import logging
import os
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

from utils import storage
from utils.language_codes import variants_for

logger = logging.getLogger(__name__)

# Formats a player may load as a Greek subtitle; the scanner only knows srt/ass/ssa.
SIDECAR_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub", ".smi")
_SIDECAR_EXTENSIONS_SET = frozenset(SIDECAR_EXTENSIONS)

# Tags (besides the language) a sidecar name may carry between stem and extension.
_EXTRA_LANGUAGE_TOKENS = {"el": {"gr"}}


def _list_dir_files(directory: Path) -> List[Path]:
    """List regular files in ``directory`` in one ``os.scandir`` pass.

    ``DirEntry.is_file()`` uses ``d_type`` when the filesystem provides it and
    falls back to ``stat()`` when ``d_type`` is unknown (e.g. some NAS mounts)
    or for symlinks.
    """
    files: List[Path] = []
    with os.scandir(directory) as entries:
        for entry in entries:
            try:
                if entry.is_file():
                    files.append(Path(entry.path))
            except OSError:
                continue
    return files


def scanner_for(engine, lang_code: str):
    """The engine's scanner when it already targets this language, else one that does."""
    if lang_code == engine.target_lang_code:
        return engine.scanner
    from integrations.subtitle_scanner import SubtitleScannerService
    return SubtitleScannerService(engine.source_lang_code, lang_code, include_ass=engine.scan_ass)


def no_track_reason(tracks) -> str:
    if not tracks:
        return "no_subtitles"
    if all(t.is_image for t in tracks):
        return "image_subtitles_only"
    return "no_source_language"


def probe_tracks(media_path: str, tools):
    """The container's subtitle tracks (probe cache first), or None without ffprobe.

    A probe that fails (timeout, ffprobe error) raises ``embedded_subs.ProbeFailed`` and is
    never cached: a share that hiccuped must not mark the file "no subtitle tracks" for good.
    """
    from utils import media_probe_cache

    if not tools:
        return None
    return media_probe_cache.get_or_probe_tracks(
        media_path, tools, raise_on_failure=True
    )


_NON_DIALOGUE_TOKENS = {"forced", "signs", "songs", "s&s"}


class SortedSidecars:
    """Pre-filtered, pre-sorted sidecar snapshot for a single directory.

    ``names`` holds lowercase filenames sorted ascending, parallel to ``paths``
    (full string paths) and ``suffix_lens`` (``len(suffix)``), enabling
    ``bisect_left`` prefix-range lookups without copying or re-sorting.
    """

    __slots__ = ("names", "paths", "suffix_lens")

    def __init__(
        self,
        names: Tuple[str, ...],
        paths: Tuple[str, ...],
        suffix_lens: Tuple[int, ...],
    ) -> None:
        self.names = names
        self.paths = paths
        self.suffix_lens = suffix_lens


def build_sorted_sidecars(dir_files: Sequence) -> SortedSidecars:
    """Filter ``dir_files`` to ``SIDECAR_EXTENSIONS`` and sort once by lowercase filename."""
    filtered: List[Tuple[str, str, int]] = []
    for entry in dir_files:
        p = entry if isinstance(entry, Path) else Path(entry.path if hasattr(entry, "path") else entry)
        suffix = p.suffix
        if suffix.lower() not in _SIDECAR_EXTENSIONS_SET:
            continue
        filtered.append((p.name.lower(), str(p), len(suffix)))
    if not filtered:
        return SortedSidecars((), (), ())
    filtered.sort(key=lambda item: item[0])
    names, paths, suffix_lens = zip(*filtered)
    return SortedSidecars(names, paths, suffix_lens)


def _find_language_sidecars_sorted(
    media_path: str,
    lang_code: str,
    sidecars: SortedSidecars,
    include_non_dialogue: bool = False,
) -> List[str]:
    """Match target-language sidecars using ``bisect_left`` prefix lookup on ``SortedSidecars``."""
    names = sidecars.names
    if not names:
        return []
    media = Path(media_path)
    tags = {v.lower() for v in variants_for(lang_code)} | _EXTRA_LANGUAGE_TOKENS.get(lang_code, set())
    from integrations.subtitle_scanner import SubtitleScannerService
    raw_stem = media.stem.lower()
    clean_stem = SubtitleScannerService._get_clean_stem(media).lower()
    paths = sidecars.paths
    suffix_lens = sidecars.suffix_lens
    n = len(names)

    if raw_stem == clean_stem:
        prefix = raw_stem + "."
        prefix_len = len(prefix)
        found: List[str] = []
        idx = bisect_left(names, prefix)
        while idx < n:
            name = names[idx]
            if not name.startswith(prefix):
                break
            middle = name[prefix_len:-suffix_lens[idx]]
            tokens = middle.split(".")
            if not include_non_dialogue and any(tok in _NON_DIALOGUE_TOKENS for tok in tokens):
                idx += 1
                continue
            if any(tok in tags for tok in tokens):
                found.append(paths[idx])
            idx += 1
        return found

    matched_indices: Set[int] = set()
    for stem in (raw_stem, clean_stem):
        prefix = stem + "."
        prefix_len = len(prefix)
        idx = bisect_left(names, prefix)
        while idx < n:
            name = names[idx]
            if not name.startswith(prefix):
                break
            if idx not in matched_indices:
                middle = name[prefix_len:-suffix_lens[idx]]
                tokens = middle.split(".")
                if (
                    (include_non_dialogue or not any(tok in _NON_DIALOGUE_TOKENS for tok in tokens))
                    and any(tok in tags for tok in tokens)
                ):
                    matched_indices.add(idx)
            idx += 1
    return [paths[i] for i in sorted(matched_indices)]


def find_language_sidecars(
    media_path: str,
    lang_code: str,
    include_non_dialogue: bool = False,
    dir_files: Optional[Sequence] = None,
    dir_entries: Optional[Sequence] = None,
) -> List[str]:
    """Every subtitle file beside the video tagged with this language, in any supported format.

    Matches ``<stem>.<tag>[.<more tags>].<ext>`` for any variant of the language (``el``,
    ``ell``, ``gre``, ``greek``, ``gr``). When ``include_non_dialogue`` is False (default),
    non-dialogue flavours (``forced``, ``signs``, ``songs``, ``s&s``) are excluded.
    When ``dir_files`` is supplied, those pre-listed file entries (or a pre-sorted
    ``SortedSidecars`` snapshot) are reused without re-walking ``media.parent``.
    ``dir_entries`` is an alias of ``dir_files``.
    """
    if dir_files is None:
        dir_files = dir_entries
    if isinstance(dir_files, SortedSidecars):
        return _find_language_sidecars_sorted(
            media_path, lang_code, dir_files, include_non_dialogue=include_non_dialogue
        )
    if dir_files is None:
        media = Path(media_path)
        try:
            raw_files: Sequence = _list_dir_files(media.parent)
        except OSError as e:
            logger.warning(f"Could not list {media.parent}: {e}")
            return []
    else:
        raw_files = dir_files
    sidecars = build_sorted_sidecars(raw_files)
    return _find_language_sidecars_sorted(
        media_path, lang_code, sidecars, include_non_dialogue=include_non_dialogue
    )


def _external_choice_from_paths(source_paths: Sequence[str]) -> Optional[Dict]:
    """The best external sidecar from a richest-first list of paths."""
    for path in source_paths or []:
        ext = Path(path).suffix.lower()
        if ext in (".ass", ".ssa"):
            return {"kind": "external_ass", "path": path}
        if ext == ".srt":
            return {"kind": "external_srt", "path": path}
    return None


def _external_choice(scan) -> Optional[Dict]:
    """The best English sidecar: ASS before SRT (the scanner lists them richest first)."""
    return _external_choice_from_paths(scan.source_subs or [])


def probe_into(
    info: Dict,
    media_path: str,
    target_code: str = "el",
    source_code: str = "en",
    engine=None,
    force_probe: bool = True,
) -> Dict:
    """Enrich an existing inspection dict with container subtitle probe facts without rescanning."""
    from integrations import embedded_subs

    if not info.get("reachable"):
        return info
    if not force_probe and info.get("has_target"):
        return info

    track = None
    info["probe_failed"] = False
    info["probe_error"] = None
    try:
        if engine is not None:
            tools = engine._get_embedded_tools()
            keywords = engine.embedded_keywords
            src = engine.source_lang_code
        else:
            config = storage.load_global_config()
            tools = embedded_subs.resolve_tools(config)
            keywords = embedded_subs.parse_keywords(config.get("embedded_deprioritize_keywords"))
            src = source_code
        tracks = probe_tracks(media_path, tools)
    except Exception as e:
        logger.warning(f"Probe failed for {media_path}: {e}")
        tracks = None
        info["reason"] = "probe_failed"
        info["probe_failed"] = True
        info["probe_error"] = str(e) or type(e).__name__

    if tracks is None:
        info["reason"] = info["reason"] or "ffmpeg_unavailable"
    else:
        wanted = {v.lower() for v in variants_for(target_code)}
        target_tracks = [t for t in tracks if (t.language or "").strip().lower() in wanted]
        if target_tracks:
            kind = "text" if any(t.is_supported_text for t in target_tracks) else "image"
            info["embedded_target"] = kind
            info["embedded_target_kind"] = kind
            if kind == "text":
                best_target = embedded_subs.select_track(tracks, target_code, keywords)
                if best_target is not None:
                    info["embedded_target_track"] = best_target.to_dict()
        track = embedded_subs.select_track(tracks, src, keywords)
        info["tracks"] = list(tracks)
        info["candidates"] = embedded_subs.describe_candidates(tracks)
        info["embedded_source"] = bool(track)
        if not track:
            info["reason"] = no_track_reason(tracks)

    if track is not None:
        info["source_choice"] = {"kind": "embedded_ass" if track.is_ass else "embedded_srt", "track": track.to_dict()}
    else:
        scan = info.get("scan")
        info["source_choice"] = _external_choice(scan) if scan is not None else _external_choice_from_paths(info.get("source_paths") or [])
    return info


def _media_in_dir_files(media_path: str, dir_files: Optional[Sequence]) -> bool:
    """Confirm ``media_path`` is present in a pre-listed ``dir_files`` snapshot."""
    if not dir_files or isinstance(dir_files, SortedSidecars):
        return False
    target = str(Path(media_path))
    norm_target = os.path.normcase(target) if os.name == "nt" else None
    for entry in dir_files:
        if isinstance(entry, Path):
            candidate = str(entry)
        elif hasattr(entry, "path"):
            candidate = entry.path
        else:
            candidate = str(entry)
        if candidate == media_path or candidate == target:
            return True
        if norm_target is not None and os.path.normcase(os.path.normpath(candidate)) == norm_target:
            return True
        if os.path.normpath(candidate) == target:
            return True
    return False


def inspect(media_path: str, target_code: str = "el", source_code: str = "en", probe: bool = True,
            engine=None, dir_index: Optional[dict] = None, force_probe: bool = False,
            dir_files: Optional[Sequence] = None) -> Dict:
    """Filesystem (+ optional container probe) facts for one media file. Blocking.

    Keys: ``reachable``, ``has_target`` (the scanner's same-format test), ``target_file``,
    ``target_paths`` (all target-language sidecars), ``has_source``, ``source_paths`` (source-language sidecars, ASS first), ``embedded_target`` /
    ``embedded_target_kind`` (``text``/``image``/None), ``embedded_source`` (a usable track),
    ``source_choice`` (``{"kind": embedded_ass|embedded_srt|external_ass|external_srt,
    "track"|"path"}`` or None) and ``reason`` (why there is nothing to translate from).
    ``probe_failed`` / ``probe_error``: the container probe did not answer (try again later;
    nothing was cached). ``force_probe`` probes the container even when the scanner already sees a target sidecar
    (the autopilot does so when that sidecar is Omnisub's own and a new source is needed).
    ``dir_files`` reuses a pre-listed sequence of regular files in ``media.parent`` without
    re-walking the directory.
    ``scan``, ``tracks``, and ``candidates`` retain the computed scan and probe results for
    downstream callers.
    """
    info: Dict = {
        "reachable": False, "has_target": False, "target_file": None, "target_paths": [],
        "has_source": False, "source_paths": [], "embedded_target": None, "embedded_target_kind": None,
        "embedded_target_track": None, "embedded_source": None, "source_choice": None, "reason": None,
        "probe_failed": False, "probe_error": None,
        "scan": None, "tracks": None, "candidates": None,
    }
    if not media_path or (not _media_in_dir_files(media_path, dir_files) and not Path(media_path).exists()):
        info["reason"] = "media_unreachable"
        return info
    info["reachable"] = True

    if engine is not None:
        scanner = scanner_for(engine, target_code)
    else:
        from integrations.subtitle_scanner import SubtitleScannerService
        scanner = SubtitleScannerService(source_code, target_code, include_ass=True)

    media = Path(media_path)
    if dir_files is None:
        try:
            dir_files = _list_dir_files(media.parent)
        except OSError as e:
            logger.warning(f"Could not list {media.parent}: {e}")
            dir_files = []

    scan = scanner.scan_media_file(media_path, dir_index, dir_files=dir_files)
    info["scan"] = scan
    info["has_target"] = bool(scan.has_target_sub)
    info["target_file"] = Path(scan.target_sub_path).name if scan.target_sub_path else None
    info["has_source"] = bool(scan.has_source_sub)
    info["source_paths"] = list(scan.source_subs or [])
    info["target_paths"] = find_language_sidecars(media_path, target_code, dir_files=dir_files)
    info["source_choice"] = _external_choice(scan)

    if probe and (force_probe or not scan.has_target_sub):
        probe_into(
            info, media_path, target_code=target_code, source_code=source_code,
            engine=engine, force_probe=True,
        )
    return info


def _resolve_ffmpeg(tools=None, config: Optional[Dict] = None) -> Optional[str]:
    """Resolve the ffmpeg executable from pre-resolved tools, config, or PATH."""
    import shutil
    from integrations import embedded_subs

    ffmpeg = getattr(tools, "ffmpeg", None) if tools is not None else None
    if ffmpeg:
        return ffmpeg

    cfg = config if config is not None else (storage.load_global_config() or {})
    resolved = embedded_subs.resolve_tools(cfg)
    if resolved and resolved.ffmpeg:
        return resolved.ffmpeg

    # Extraction only invokes ffmpeg (not ffprobe): allow configured ffmpeg_path or PATH
    # even when ffprobe is absent.
    configured = (cfg.get("ffmpeg_path") or "").strip()
    if configured:
        p = Path(configured)
        directory = p if p.is_dir() else p.parent
        ffmpeg = str(p) if p.is_file() else embedded_subs._find_beside(directory, "ffmpeg")
        if ffmpeg:
            return ffmpeg
    return shutil.which("ffmpeg")


def _ass_text_to_dialogue_srt(ass_text: str) -> str:
    """Convert an ASS document to plain SRT containing only deduplicated spoken dialogue cues."""
    from utils.ass_parser import ass_text_to_dialogue_srt

    return ass_text_to_dialogue_srt(ass_text)


def extract_embedded_target(
    media_path: str,
    track: Dict,
    target_code: str = "el",
    lang_style: Optional[str] = None,
    tools=None,
    config: Optional[Dict] = None,
    status: Optional[Dict] = None,
) -> List[str]:
    """Extract an embedded text target-language subtitle track directly to a sidecar file (0 AI tokens).

    Returns the list of written sidecar paths (e.g. ``[...el.srt]`` or ``[...el.ass, ...el.srt]``).
    When ``status`` (a mutable dict) is supplied, ``status["reason"]`` is populated on failure
    (e.g. ``"unusable"``, ``"ffmpeg_failed"``, ``"ffmpeg_missing"``).
    """
    import os
    import subprocess
    import uuid
    from integrations import embedded_subs
    from utils import text_repair
    from utils.language_codes import file_lang_tag, to_code

    media = Path(media_path)
    if not media.is_file():
        return []
    stream_idx = track.get("stream_index") if track.get("stream_index") is not None else track.get("index")
    if stream_idx is None:
        return []
    ffmpeg = _resolve_ffmpeg(tools=tools, config=config)
    if not ffmpeg:
        if status is not None:
            status["reason"] = "ffmpeg_missing"
        return []

    codec = str(track.get("codec") or track.get("codec_name") or "").lower()
    is_ass = bool(track.get("is_ass")) or codec in ("ass", "ssa")
    ext = ".ass" if is_ass else ".srt"
    lang_tag = file_lang_tag(to_code(target_code) or "el", lang_style)
    out_main = media.parent / f"{media.stem}.{lang_tag}{ext}"
    if out_main.is_file():
        try:
            existing_text = text_repair.decode_subtitle_bytes(out_main.read_bytes())
        except OSError:
            existing_text = ""
        if embedded_subs.looks_like_usable_sub(existing_text, ext=ext):
            return [str(out_main)]

    tmp = out_main.with_name(f"{out_main.name}.omnisub-tmp-{uuid.uuid4().hex[:8]}{ext}")
    try:
        res = subprocess.run(
            [ffmpeg, "-y", "-nostdin", "-i", str(media), "-map", f"0:{stream_idx}", str(tmp)],
            capture_output=True,
            timeout=90,
            check=False,
        )
        if res.returncode != 0:
            if status is not None:
                status["reason"] = "ffmpeg_failed"
            return []
        if not tmp.is_file() or tmp.stat().st_size == 0:
            if status is not None:
                status["reason"] = "unusable"
            return []
        # Decode unconditionally through text_repair so UTF-8-encoded CP1253 mojibake is repaired.
        raw = tmp.read_bytes()
        text = text_repair.decode_subtitle_bytes(raw)
        if not embedded_subs.looks_like_usable_sub(text, ext=ext):
            if status is not None:
                status["reason"] = "unusable"
            logger.warning(
                f"Extracted embedded {target_code} track from {media.name} failed usability validation; skipping."
            )
            return []
        tmp.write_text(text, encoding="utf-8-sig")
        os.replace(tmp, out_main)
    except Exception as e:
        if status is not None:
            status["reason"] = "error"
        logger.warning(f"Failed to extract embedded {target_code} track from {media.name}: {e}")
        return []
    finally:
        tmp.unlink(missing_ok=True)

    outputs = [str(out_main)]
    if is_ass:
        out_srt = media.parent / f"{media.stem}.{lang_tag}.srt"
        if not out_srt.is_file():
            tmp_srt = out_srt.with_name(f"{out_srt.name}.omnisub-tmp-{uuid.uuid4().hex[:8]}.srt")
            try:
                srt_content = _ass_text_to_dialogue_srt(text)
                if srt_content.strip():
                    tmp_srt.write_text(srt_content, encoding="utf-8-sig")
                    os.replace(tmp_srt, out_srt)
                    outputs.append(str(out_srt))
            except Exception as e:
                logger.debug(f"Could not write SRT companion for extracted {out_main.name}: {e}")
            finally:
                tmp_srt.unlink(missing_ok=True)
    logger.info(f"Extracted embedded {target_code} subtitle (0 AI tokens) -> {out_main.name}")
    return outputs


def should_bypass_embedded_target(options: Optional[Dict]) -> bool:
    """True when request options explicitly require AI translation instead of embedded target reuse."""
    opts = options or {}
    translation_type = str(opts.get("translation_type") or "").strip().lower()
    mode = str(opts.get("mode") or "").strip().lower()
    return bool(
        opts.get("force")
        or opts.get("comparison_mode")
        or mode == "full"
        or translation_type in ("full", "original", "comparison")
    )


def try_extract_embedded_target_for_episode(
    project_name: str,
    episode_name: str,
    *,
    options: Optional[Dict] = None,
    lang: str = "",
    proj_meta: Optional[Dict] = None,
    ep_meta: Optional[Dict] = None,
    media_path: Optional[str] = None,
    global_config: Optional[Dict] = None,
    is_primary: Optional[bool] = None,
) -> Optional[str]:
    """Extract an embedded text target-language subtitle for an episode if eligible (0 AI tokens).

    Checks bypass rules, autopilot config flags, existing target metadata/sidecars, probes the
    container tracks, extracts the best matching text track, and persists updated episode metadata.
    Any probe or extraction error is logged and swallowed so callers fall through to normal
    translation without failing the job.
    """
    if should_bypass_embedded_target(options):
        return None

    try:
        gc = global_config if global_config is not None else (storage.load_global_config() or {})
        if not gc.get("autopilot_count_embedded_greek", True) or not gc.get("autopilot_extract_embedded_target", True):
            return None

        resolved_proj_meta = proj_meta if proj_meta is not None else (storage.load_project_metadata(project_name) or {})
        resolved_ep_meta = ep_meta if ep_meta is not None else (storage.load_episode_metadata(project_name, episode_name) or {})

        from integrations import embedded_subs
        from utils.language_codes import to_code

        primary_code = to_code(
            resolved_proj_meta.get("target_language")
            or gc.get("default_target_language")
            or "Greek"
        )
        tgt_code = to_code(lang) if lang else primary_code
        is_primary_lang = is_primary if is_primary is not None else (not lang or tgt_code == primary_code)
        lang_meta_key = None if is_primary_lang else tgt_code

        if storage.episode_has_target(resolved_ep_meta, lang_meta_key):
            return None

        resolved_media_path = media_path or resolved_ep_meta.get("arr_media_path")
        if not resolved_media_path:
            return None
        if not Path(resolved_media_path).is_file():
            try:
                from integrations.path_resolver import PathResolver
                found = PathResolver(gc.get("arr_path_mappings", [])).find_media_file(
                    resolved_media_path, episode_name=episode_name
                )
                if found:
                    resolved_media_path = found
            except Exception:
                pass
        if not resolved_media_path or not Path(resolved_media_path).is_file():
            return None

        tools = embedded_subs.resolve_tools(gc)
        tracks = probe_tracks(resolved_media_path, tools)
        if not tracks:
            return None

        wanted = {v.lower() for v in variants_for(tgt_code)}
        has_target_text = any(
            t.is_supported_text and (t.language or "").strip().lower() in wanted
            for t in tracks
        )
        if not has_target_text:
            return None

        keywords = embedded_subs.parse_keywords(gc.get("embedded_deprioritize_keywords"))
        best_target = embedded_subs.select_track(tracks, tgt_code, keywords)
        if best_target is None or find_language_sidecars(resolved_media_path, tgt_code):
            return None

        extracted = extract_embedded_target(
            resolved_media_path,
            best_target.to_dict(),
            tgt_code,
            gc.get("subtitle_lang_style"),
            tools=tools,
            config=gc,
        )
        if not extracted:
            return None

        target_path = str(extracted[0])
        src_fp = resolved_ep_meta.get("arr_sub_fingerprint")
        if is_primary_lang:
            resolved_ep_meta["arr_has_target"] = True
            resolved_ep_meta["arr_target_path"] = target_path
            if src_fp is not None:
                resolved_ep_meta["arr_translated_from_fingerprint"] = src_fp
        else:
            targets = resolved_ep_meta.setdefault("arr_targets", {})
            targets[tgt_code] = {
                "has_target": True,
                "target_path": target_path,
                "translated_from_fingerprint": src_fp,
            }
        storage.save_episode_metadata(project_name, episode_name, resolved_ep_meta)
        logger.info(
            f"Skipped AI translation for {project_name}/{episode_name}: "
            f"extracted embedded {tgt_code} track -> {Path(target_path).name}"
        )
        return target_path
    except Exception as emb_err:
        logger.debug(f"Embedded target extraction skipped for {project_name}/{episode_name}: {emb_err}")
        return None

