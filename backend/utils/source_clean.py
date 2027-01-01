"""
Source Subtitle Cleaning Preprocess (Plan 25).
"""

import bisect
from collections import Counter
import os
import re
import hashlib
import logging
from pathlib import Path
from typing import Any, List, Dict, Tuple, Optional
from utils.srt_parser import timecode_to_ms
from utils.subtitle_io import detect_format, parse_subtitle, reconstruct_subtitle
from utils.text_normalize import sanitize_translation_text
from utils.translation_lookup import get_entry_translation
from utils.language_codes import to_code
from utils import storage

logger = logging.getLogger(__name__)


def normalize_orig_indexes(v) -> List[int]:
    """Normalize a ``clean_to_orig_map`` value to a list of ints.

    Production values are lists (a cleaned cue can map to several raw cues after the
    merge pass); older/test data may store a bare int. Single source of truth so the
    reader (reconstruct_cleaned_srt) and writer (delete-lines) agree on the shape.
    """
    if isinstance(v, list):
        return [int(x) for x in v]
    return [int(v)]


# "JOHN:" at the start of any line of a cue, also after a dialogue dash or an opening <i> (which stay).
_SPEAKER_LABEL_RE = re.compile(
    r"^([ \t]*(?:[-–—][ \t]*)?(?:<i>[ \t]*(?:[-–—][ \t]*)?)?)[A-Z][a-zA-Z ]{1,15}:", re.MULTILINE
)
_EMPTY_ITALICS_RE = re.compile(r"<i>(\s*)</i>")
_ITALIC_TAG_RE = re.compile(r"<(/?)i\s*>", re.IGNORECASE)
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")
_BARE_DASH_RE = re.compile(r"^\s*[-–—]\s*$")
# A line that opens with a dialogue dash (after an optional <i>): another speaker's line.
_DIALOGUE_LINE_RE = re.compile(r"^(?:<i>\s*)?[-–—]")


def _visible(text: str) -> str:
    return re.sub(r'<[^>]+>', '', text or "").strip()


def _fold_lines(text: str) -> str:
    """Wrapped prose on one line, with single blanks; a line that opens with a dialogue dash keeps its break."""
    out = ""
    for line in _LINE_BREAK_RE.split(text):
        line = re.sub(r"\s+", " ", line).strip()
        if not line:
            continue
        if not out:
            out = line
        elif _DIALOGUE_LINE_RE.match(line):
            out += f"\n{line}" if _visible(out) else line   # only an opening tag so far: no line of its own
        else:
            out += f" {line}"
    return out


def clean_srt(
    parsed: List[Dict],
    options: Optional[Dict] = None
) -> Tuple[List[Dict], Dict[int, int]]:
    """Clean the source subtitles based on provided options.

    Returns:
        A tuple: (cleaned_parsed_list, clean_to_orig_index_map)
    """
    if options is None:
        options = {}

    strip_sdh = options.get("strip_sdh", True)
    preserve_italics = options.get("preserve_italics", True)
    merge_split_cues = options.get("merge_split_cues", True)

    cleaned = []
    clean_to_orig = {}

    for idx, entry in enumerate(parsed):
        orig_text = entry.get("original") or ""
        
        # 1. Clean formatting tags
        text = orig_text
        if preserve_italics:
            # Strip all tags except <i> and </i> (<I> becomes <i>)
            text = _ITALIC_TAG_RE.sub(lambda m: "__I_END__" if m.group(1) else "__I_START__", text)
            text = re.sub(r'<[^>]+>', '', text)
            text = text.replace("__I_START__", "<i>").replace("__I_END__", "</i>")
        else:
            text = re.sub(r'<[^>]+>', '', text)

        # 2. Clean SDH cues
        if strip_sdh:
            before_sdh = text
            # Strip bracketed cues [...] and (...)
            text = re.sub(r'\[[^\]]*\]', '', text)
            text = re.sub(r'\([^\)]*\)', '', text)
            # Strip musical notes
            text = re.sub(r'[♪♫#]+', '', text)
            # Strip speaker labels
            text = _SPEAKER_LABEL_RE.sub(r'\1', text)
            if text != before_sdh:
                # What was removed may leave blanks next to an italic tag: move them outside it.
                text = _EMPTY_ITALICS_RE.sub(r'\1', text)
                text = re.sub(r'<i>(\s+)', r'\1<i>', text)
                text = re.sub(r'(\s+)</i>', r'</i>\1', text)

        text = _EMPTY_ITALICS_RE.sub(r'\1', text)
        if strip_sdh and text != before_sdh:
            # "- [sighs]" next to another speaker's line: its dash alone is no line.
            spoken = [line for line in _LINE_BREAK_RE.split(text) if not _BARE_DASH_RE.match(line)]
            if any(_visible(line) for line in spoken):
                text = "\n".join(spoken)

        # Clean whitespace
        text = _fold_lines(text)

        cleaned_entry = {**entry, "original": text}
        cleaned.append(cleaned_entry)
        clean_to_orig[len(cleaned) - 1] = [idx]

    # 3. Heuristic merge of split cues
    if merge_split_cues:
        merged = []
        merged_map = {}
        i = 0
        while i < len(cleaned):
            curr = cleaned[i]
            
            if not _visible(curr["original"]):
                i += 1
                continue
                
            merged_orig_indices = clean_to_orig[i].copy()
            while i + 1 < len(cleaned):
                nxt = cleaned[i + 1]
                if not _visible(nxt["original"]):
                    i += 1
                    continue
                
                curr_clean = _visible(curr["original"])
                ends_with_punctuation = curr_clean and curr_clean[-1] in (".", "?", "!", "\"", "”", "…")
                
                try:
                    curr_end_ms = _get_end_ms(curr.get("timecode", ""))
                    nxt_start_ms = _get_start_ms(nxt.get("timecode", ""))
                    gap_ms = nxt_start_ms - curr_end_ms
                except Exception:
                    gap_ms = 1000.0

                if not ends_with_punctuation and gap_ms < 500:
                    curr["original"] = f"{curr['original']} {nxt['original']}"
                    curr["timecode"] = _merge_timecodes(curr["timecode"], nxt["timecode"])
                    merged_orig_indices.extend(clean_to_orig[i + 1])
                    i += 1
                else:
                    break
            
            merged.append(curr)
            merged_map[len(merged) - 1] = merged_orig_indices
            i += 1
            
        cleaned = merged
        clean_to_orig = merged_map

    return cleaned, clean_to_orig


def _get_start_ms(timecode: str) -> int:
    a, _ = timecode.split("-->")
    return timecode_to_ms(a.strip())


def _get_end_ms(timecode: str) -> int:
    _, b = timecode.split("-->")
    return timecode_to_ms(b.strip())


def _merge_timecodes(t1: str, t2: str) -> str:
    a, _ = t1.split("-->")
    _, b = t2.split("-->")
    return f"{a.strip()} --> {b.strip()}"


def import_and_clean_srt(
    project_name: str,
    episode_name: str,
    raw_srt_content: str,
    filename: Optional[str] = None,
    options: Optional[Dict] = None,
    fingerprint: Optional[str] = None,
    target_srt_content: Optional[str] = None,
    extra_metadata: Optional[Dict] = None,
    update_stats: bool = True,
    global_config: Optional[Dict] = None,
) -> Dict:
    """Save raw SRT, parse, clean it based on config, save cleaned data and map,
    and return the metadata and line count.

    ``extra_metadata`` is merged into the episode metadata *before* it is persisted.
    Callers that enrich the result (the sync engine adding arr_media_path and friends)
    must use this rather than saving a second time: an interruption between the two
    writes leaves an episode that looks imported but has no media path, which no later
    sync heals and which prune skips because arr_source is absent too.
    """
    if global_config is None:
        global_config = storage.load_global_config()
    if options is None:
        options = {
            "strip_sdh": global_config.get("strip_sdh", True),
            "preserve_italics": global_config.get("preserve_italics", True),
            "merge_split_cues": global_config.get("merge_split_cues", True),
        }

    fmt = detect_format(filename=filename, content=raw_srt_content)
    ext = storage.save_original_subtitle(
        project_name,
        episode_name,
        raw_srt_content,
        filename=filename,
        write_metadata=False,
    ) or fmt
    parsed_raw = parse_subtitle(raw_srt_content, filename=filename or "")

    # ASS/SSA bypasses source cleaning + cue-merging (design decision D1): the SRT merge
    # pass folds adjacent events into one and drops the merged-away event, which
    # reconstruct_ass then leaves as untranslated source text. ASS keeps a strict 1:1
    # event mapping; styles/karaoke are preserved via the original document.
    is_ass = fmt in ("ass", "ssa")
    clean_enabled = global_config.get("source_clean_enabled", True) and not is_ass
    
    if clean_enabled:
        cleaned_data, clean_to_orig = clean_srt(parsed_raw, options)
    else:
        cleaned_data = parsed_raw
        clean_to_orig = {i: i for i in range(len(parsed_raw))}
        
    # Populate src_hash for new cleaned data
    for entry in cleaned_data:
        orig_text = entry.get("original", "").strip()
        entry["src_hash"] = hashlib.sha256(orig_text.encode("utf-8")).hexdigest()[:16]

    # Plan 26: Incremental carry-over
    old_data = storage.load_episode(project_name, episode_name)
    carried_over = False
    if old_data and global_config.get("incremental_retranslate_enabled", True):
        old_lines = old_data.get("data", [])
        for entry in old_lines:
            if "src_hash" not in entry:
                orig_text = entry.get("original", "").strip()
                entry["src_hash"] = hashlib.sha256(orig_text.encode("utf-8")).hexdigest()[:16]
        
        if clean_enabled:
            # An episode imported before dialogue breaks were kept has such a cue on one line: the same source
            # text, so its translation still carries over.
            new_hashes = {
                hashlib.sha256(" ".join(entry["original"].split()).encode("utf-8")).hexdigest()[:16]: entry["src_hash"]
                for entry in cleaned_data if "\n" in (entry.get("original") or "")
            }
            for entry in old_lines:
                entry["src_hash"] = new_hashes.get(entry["src_hash"], entry["src_hash"])

        min_ratio = global_config.get("incremental_min_unchanged_ratio", 0.5)
        cleaned_data, carried_over = align_and_carry_translations(old_lines, cleaned_data, min_ratio)
        
    if fingerprint is None:
        fingerprint = "clean_" + hashlib.sha1(raw_srt_content.encode("utf-8")).hexdigest()[:16]
    
    ep_meta = storage.load_episode_metadata(project_name, episode_name) or {}
    ep_meta["original_extension"] = ext
    ep_meta["original_format"] = "ass" if ext in ("ass", "ssa") else "srt"
    # Base name only ("/" and "\" both split): the name comes from an upload and is later joined to
    # export folders, so "..\..\x.srt" or an absolute name must not survive.
    from pathlib import PureWindowsPath
    safe_name = PureWindowsPath(filename).name if filename else ""
    if safe_name in (".", ".."):
        safe_name = ""
    ep_meta["original_filename"] = safe_name or ep_meta.get("original_filename") or f"{episode_name}.{fmt}"
    ep_meta["has_source_sub"] = True
    ep_meta["line_count"] = len(cleaned_data)
    ep_meta["raw_line_count"] = len(parsed_raw)
    ep_meta["arr_sub_fingerprint"] = fingerprint
    ep_meta["clean_to_orig_map"] = {str(k): v for k, v in clean_to_orig.items()}
    # A fresh import re-establishes the raw-based remap, so drop any prior
    # "authoritative cue list" flag left by a manual SubtitleEdit fix.
    ep_meta.pop("structure_authoritative", None)

    
    if target_srt_content:
        parsed_target = parse_subtitle(target_srt_content, fmt=None)
        n_aligned = align_target_subtitles(cleaned_data, parsed_target)
        # Only mark completed if timecode alignment actually placed translations.
        # A shifted/different-framerate target can overlap zero source cues, which
        # would otherwise flag the episode "completed" with an empty translation.
        if n_aligned > 0:
            ep_meta["translated"] = True
            ep_meta["translation_status"] = "completed"
        else:
            ep_meta["translated"] = False
            ep_meta["translation_status"] = "pending"
    else:
        ep_meta["translated"] = False
        ep_meta["translation_status"] = "pending"
        
    ep_meta.pop("translation_failed", None)
    ep_meta.pop("translation_error", None)

    if extra_metadata:
        ep_meta.update(extra_metadata)

    if (target_srt_content and n_aligned > 0) or (not target_srt_content and ep_meta.get("arr_has_target")):
        ep_meta["translated"] = True
        ep_meta["translation_status"] = "completed"
        try:
            from services.agent_task_service import agent_task_service
            agent_task_service.mark_task_completed(project_name, episode_name)
        except Exception:
            try:
                from utils.translation_queue import TranslationQueue
                from datetime import datetime, timezone
                q = TranslationQueue()
                now_str = datetime.now(timezone.utc).isoformat()
                with q._conn() as conn:
                    conn.execute("""
                        UPDATE translation_queue
                        SET status = 'completed', completed_at = COALESCE(completed_at, ?)
                        WHERE project_name = ? AND episode_name = ? AND status IN ('pending', 'running')
                    """, (now_str, project_name, episode_name))
                    conn.commit()
            except Exception:
                pass

    if update_stats:
        storage.save_episode(project_name, episode_name, cleaned_data, ep_meta)
    else:
        storage.save_episode(project_name, episode_name, cleaned_data, ep_meta, update_stats=False)

    
    for cp in storage.episode_dir(project_name, episode_name).glob("checkpoint*.json"):  # every language's resume file
        try:
            cp.unlink()
        except Exception:
            pass

    return {"line_count": len(cleaned_data), "raw_line_count": len(parsed_raw), "metadata": ep_meta}


def align_target_subtitles(cleaned_source_data: List[Dict], parsed_target_data: List[Dict]) -> int:
    """Align parsed target subtitles to cleaned source subtitles using timecodes.
    Modifies cleaned_source_data in-place by updating the 'translated' field.

    Returns the number of source cues that received a translation, so callers can
    tell a real alignment from a zero-overlap one (e.g. a shifted/different-framerate
    target where nothing matched).
    """
    aligned = 0
    if not cleaned_source_data or not parsed_target_data:
        return aligned

    source_intervals: List[Tuple[int, int, int]] = []
    for orig_idx, src_cue in enumerate(cleaned_source_data):
        src_tc = src_cue.get("timecode", "")
        if not src_tc:
            continue
        try:
            src_start = _get_start_ms(src_tc)
            src_end = _get_end_ms(src_tc)
        except Exception:
            continue
        if src_end <= src_start:
            continue
        source_intervals.append((src_start, src_end, orig_idx))

    if not source_intervals:
        return aligned

    source_intervals.sort(key=lambda item: (item[0], item[2]))
    starts = [item[0] for item in source_intervals]
    prefix_max_end: List[int] = []
    running_max = source_intervals[0][1]
    for _, src_end, _ in source_intervals:
        if src_end > running_max:
            running_max = src_end
        prefix_max_end.append(running_max)

    for tgt_cue in parsed_target_data:
        tc = tgt_cue.get("timecode", "")
        if not tc:
            continue
        try:
            tgt_start = _get_start_ms(tc)
            tgt_end = _get_end_ms(tc)
        except Exception:
            continue
        if tgt_end <= tgt_start:
            continue

        best_match_idx = -1
        max_overlap = 0

        i = bisect.bisect_left(starts, tgt_end) - 1
        while i >= 0 and prefix_max_end[i] > tgt_start:
            src_start, src_end, orig_idx = source_intervals[i]
            overlap_start = tgt_start if tgt_start > src_start else src_start
            overlap_end = tgt_end if tgt_end < src_end else src_end
            overlap = overlap_end - overlap_start

            if overlap > max_overlap or (
                overlap > 0 and overlap == max_overlap and orig_idx < best_match_idx
            ):
                max_overlap = overlap
                best_match_idx = orig_idx
            i -= 1

        if best_match_idx != -1 and max_overlap > 0:
            existing = cleaned_source_data[best_match_idx].get("translated", "")
            new_text = tgt_cue.get("original", "").strip()
            # If a source cue spans multiple target cues, join them
            if existing:
                cleaned_source_data[best_match_idx]["translated"] = f"{existing} {new_text}"
            else:
                cleaned_source_data[best_match_idx]["translated"] = new_text
            aligned += 1

    return aligned


def _ass_font_scale(lang_code: Optional[str]) -> float:
    """Return the ASS font-size multiplier for the target language.

    Some scripts (Greek, CJK, Arabic, …) render visually larger than Latin at
    the same nominal font size. This map stores per-language scale factors so
    the exported .ass looks proportional to the original.
    """
    _SCALE = {
        "el": 0.85,  # Greek
    }
    return _SCALE.get(lang_code or "", 1.0)


# Splitting a cue below this per-part duration would just flash text at the viewer —
# such cues keep their (balanced) 3rd line instead.
_MIN_SPLIT_PART_MS = 700


def _split_row_for_export(
    row: Dict,
    parts: List[str],
    target_lang_code: Optional[str] = None,
) -> List[Dict]:
    """Turn one over-long cue into len(parts) cues sharing the original duration.

    The boundary is proportional to each part's visible text length (reading speed
    stays constant across the parts). Shallow-copies the row; for ASS also copies the
    ``_ass`` block with the new timings and a ``split`` flag so ``reconstruct_ass``
    knows to retime the original event and clone it for the extra parts.
    """
    from utils.subtitle_conformance import _visible_len
    from utils.ass_parser import _ms_to_srt_timecode

    start = _get_start_ms(row.get("timecode", ""))
    end = _get_end_ms(row.get("timecode", ""))
    total_ms = end - start
    weights = [max(1, _visible_len(p.replace("\n", " "))) for p in parts]
    total_w = sum(weights)

    out: List[Dict] = []
    t = start
    for i, (part, w) in enumerate(zip(parts, weights)):
        t2 = end if i == len(parts) - 1 else t + int(total_ms * w / total_w)
        new_row = dict(row)
        new_row["translated"] = part
        if isinstance(row.get("translations"), dict):
            new_translations = dict(row["translations"])
            if target_lang_code:
                new_translations[target_lang_code] = part
            new_row["translations"] = new_translations
        new_row["timecode"] = _ms_to_srt_timecode(t, t2)
        if isinstance(row.get("_ass"), dict):
            meta = dict(row["_ass"])
            meta["start_ms"], meta["end_ms"] = t, t2
            meta["split"] = True
            new_row["_ass"] = meta
        out.append(new_row)
        t = t2
    return out


def _autobalance_for_export(
    rows: List[Dict],
    fmt: str,
    target_lang_code: Optional[str] = None,
    global_config: Optional[Dict] = None,
) -> None:
    """SubtitleEdit-style auto-balance + long-cue splitting on the EXPORT rows.

    Runs here — inside the shared reconstruction path — so every export seam (live
    worker, batch lane, downloads, delete re-export) emits balanced lines, not just
    ``auto_export_translated_subtitle``. Two passes:
      1. auto-balance: re-wrap violating cues into balanced lines;
      2. auto-split: cues that would still need more than ``max_lines`` lines are cut
         into extra cues sharing the original duration (proportional to text length).
    For ASS only plain dialogue events are touched; positioned signs and karaoke
    passthrough keep their exact text and timing. Mutates ``rows`` in place (the
    callers pass freshly-built export copies, never the editor data).
    """
    try:
        gc = (global_config if global_config is not None else storage.load_global_config()) or {}
        if not gc.get("autobalance_export_lines", True):
            return
        from utils.subtitle_conformance import (
            default_limits, autobalance_rows, split_text_parts, is_dash_dialogue,
            _get_row_text, split_visual_lines, _visible_text,
        )
        limits = default_limits(gc, target_lang_code=target_lang_code)
        max_lines = limits["max_lines"]

        def eligible(r: Dict) -> bool:
            if fmt in ("ass", "ssa"):
                a = r.get("_ass") or {}
                return a.get("kind") == "dialogue" and a.get("translatable") is not False
            return True

        targets = [r for r in rows if eligible(r)]
        autobalance_rows(targets, limits, target_lang_code=target_lang_code)

        # Pass 2 — split cues that still exceed the line cap into extra cues.
        new_rows: List[Dict] = []
        split_any = False
        for r in rows:
            t = _get_row_text(r, target_lang_code)
            if (
                eligible(r) and t.strip() and not is_dash_dialogue(t)
                and len([l for l in split_visual_lines(t) if _visible_text(l).strip()]) > max_lines
            ):
                dur = _get_end_ms(r.get("timecode", "")) - _get_start_ms(r.get("timecode", ""))
                parts = split_text_parts(
                    t,
                    limits["max_chars_per_line"],
                    max_lines,
                    target_lang_code=target_lang_code,
                )
                if len(parts) > 1 and dur >= _MIN_SPLIT_PART_MS * len(parts):
                    new_rows.extend(_split_row_for_export(r, parts, target_lang_code=target_lang_code))
                    split_any = True
                    continue
            new_rows.append(r)

        if split_any:
            for i, r in enumerate(new_rows):
                r["id"] = str(i + 1)
            rows[:] = new_rows
    except Exception:
        # Balancing is cosmetic — a failure must never block writing the subtitle.
        pass


def export_ass(
    entries: List[Dict],
    original_content: Optional[str] = None,
    font_scale: float = 1.0,
    target_lang: Optional[str] = None,
    deleted_event_indices: Optional[set[int]] = None,
    primary_lang_code: Optional[str] = None,
    _preparsed: Any = None,
    **kwargs
) -> str:
    """Export ASS subtitle entries using reconstruct_subtitle with font remapping and scaling."""
    if deleted_event_indices is not None:
        from utils.ass_parser import reconstruct_ass
        return reconstruct_ass(
            entries,
            original_content=original_content,
            font_scale=font_scale,
            target_lang_code=target_lang,
            deleted_event_indices=deleted_event_indices,
            primary_lang_code=primary_lang_code,
            _preparsed=_preparsed,
        )
    from utils.subtitle_io import reconstruct_subtitle
    return reconstruct_subtitle(
        entries,
        fmt="ass",
        original_content=original_content,
        font_scale=font_scale,
        target_lang_code=target_lang,
        primary_lang_code=primary_lang_code,
        _preparsed=_preparsed,
        **kwargs
    )


def reconstruct_cleaned_srt(
    project_name: Any = None,
    episode_name: Any = None,
    cleaned_data: Any = None,
    target_lang_code: Optional[str] = None,
    *args,
    clean_to_orig_map: Any = None,
    original_srt_path: Any = None,
    source_ass_path: Optional[str] = None,
    video_dims: Any = None,
    target_lang: Optional[str] = None,
    **kwargs
) -> str:
    """Reconstruct SRT/ASS using the original timing/structure, filling in
    translations from the cleaned/translated data.
    """
    target_lang_code = target_lang_code or target_lang

    if isinstance(project_name, list):
        cleaned_data_arg = project_name
        clean_to_orig_map_arg = episode_name if isinstance(episode_name, dict) else clean_to_orig_map
        orig_path = cleaned_data if isinstance(cleaned_data, (str, Path)) else original_srt_path
        ass_path = target_lang_code if isinstance(target_lang_code, (str, Path)) else source_ass_path
        if isinstance(target_lang_code, (str, Path)) and str(target_lang_code).endswith((".ass", ".ssa", ".srt")):
            target_lang_code = target_lang

        raw_content = ""
        fmt = "srt"
        if ass_path and os.path.exists(str(ass_path)):
            raw_content = Path(ass_path).read_text(encoding="utf-8-sig", errors="replace")
            fmt = "ass"
        elif orig_path and os.path.exists(str(orig_path)):
            raw_content = Path(orig_path).read_text(encoding="utf-8-sig", errors="replace")
            fmt = Path(orig_path).suffix.lstrip(".").lower() or "srt"

        metadata = {
            "clean_to_orig_map": clean_to_orig_map_arg or {},
        }
        cleaned_data = cleaned_data_arg
        project_name = "direct"
        episode_name = "direct"
        primary_lang_code: Optional[str] = None
    else:
        metadata = kwargs.get("ep_meta")
        if metadata is None:
            metadata = storage.load_episode_metadata(project_name, episode_name) or {}
        if "original_content" in kwargs or "original_ext" in kwargs:
            raw_content = kwargs.get("original_content")
            ext = kwargs.get("original_ext")
        else:
            raw_content, ext = storage.load_original_subtitle(project_name, episode_name)
        fmt = ext.lstrip('.') if ext else "srt"
        proj_meta = kwargs.get("proj_meta")
        if proj_meta is None:
            proj_meta = storage.load_project_metadata(project_name) or {}
        primary_lang_code = to_code(proj_meta.get("target_language", "Greek"))

    global_config = kwargs.get("global_config")

    # Font-size scaling for ASS targets whose glyphs are wider than Latin.
    font_scale = _ass_font_scale(target_lang_code) if fmt in ("ass", "ssa") else 1.0

    def _rows_from_cleaned():
        rows = []
        for i, entry in enumerate(cleaned_data):
            txt = get_entry_translation(
                entry,
                target_lang_code=target_lang_code,
                primary_lang_code=primary_lang_code,
            )
            orig_txt = entry.get("original", "")
            txt = sanitize_translation_text(txt, source_text=orig_txt, target_lang_code=target_lang_code)
            row = {
                "id": str(i + 1),
                "timecode": entry.get("timecode", ""),
                "translated": txt,
                "original": orig_txt,
            }
            if "_ass" in entry:
                row["_ass"] = dict(entry["_ass"]) if isinstance(entry["_ass"], dict) else entry["_ass"]
            rows.append(row)
        return rows

    # After manual SubtitleEdit fixes, the cleaned cue list is authoritative — its
    # line count/timecodes may no longer match the original raw file (long lines were
    # split into new cues), so the raw-based remap below can't represent it. Emit the
    # cue list directly instead, so the splits survive into the exported file.
    if metadata.get("structure_authoritative"):
        rows = _rows_from_cleaned()
        if fmt in ("ass", "ssa"):
            from utils.ass_parser import unify_layer_duplicates
            unify_layer_duplicates(rows)
        _autobalance_for_export(rows, fmt, target_lang_code=target_lang_code or primary_lang_code, global_config=global_config)
        if fmt in ("ass", "ssa"):
            deleted_ass_events = {int(i) for i in (metadata.get("deleted_ass_event_indexes") or [])}
            return export_ass(
                rows,
                original_content=raw_content,
                font_scale=font_scale,
                target_lang=target_lang_code,
                deleted_event_indices=deleted_ass_events or None,
            )
        return reconstruct_subtitle(
            rows,
            fmt=fmt,
            original_content=raw_content,
            font_scale=font_scale,
            target_lang_code=target_lang_code,
            primary_lang_code=target_lang_code,
        )

    if not raw_content:
        # New rows (cleaned_data is the caller's live row list, often the editor data, and export-only balancing
        # must not leak back into it), with the text of the language asked for (not always the primary one).
        rows = _rows_from_cleaned()
        if fmt in ("ass", "ssa"):
            from utils.ass_parser import unify_layer_duplicates
            unify_layer_duplicates(rows)
        _autobalance_for_export(rows, fmt, target_lang_code=target_lang_code or primary_lang_code, global_config=global_config)
        if fmt in ("ass", "ssa"):
            deleted_ass_events = {int(i) for i in (metadata.get("deleted_ass_event_indexes") or [])}
            return export_ass(
                rows,
                font_scale=font_scale,
                target_lang=target_lang_code,
                deleted_event_indices=deleted_ass_events or None,
            )
        return reconstruct_subtitle(
            rows,
            fmt=fmt,
            font_scale=font_scale,
            target_lang_code=target_lang_code,
            primary_lang_code=target_lang_code,
        )

    clean_to_orig_str = metadata.get("clean_to_orig_map", {})

    # No map at all (episode imported before the map existed), or compacted ASS episode
    # where drawing/karaoke passthrough rows were stripped from data.json (D-02) and each
    # row maps back to original.ass via its own _ass["index"].
    if not clean_to_orig_str or (fmt in ("ass", "ssa") and len(clean_to_orig_str) != len(cleaned_data)):
        deleted_orig = {int(i) for i in metadata.get("deleted_orig_indexes") or []}
        deleted_ass_events = {int(i) for i in (metadata.get("deleted_ass_event_indexes") or [])}
        rows = _rows_from_cleaned()
        preparsed_ass = None
        if deleted_orig and fmt in ("ass", "ssa"):
            from utils.ass_parser import parse_ass_with_context
            parsed_raw, preparsed_ass = parse_ass_with_context(raw_content)
            deleted_ass_idx = {
                (parsed_raw[i].get("_ass") or {}).get("index")
                for i in deleted_orig
                if 0 <= i < len(parsed_raw) and isinstance(parsed_raw[i].get("_ass"), dict)
            }
            rows = [r for r in rows if (r.get("_ass") or {}).get("index") not in deleted_ass_idx]
        if fmt in ("ass", "ssa"):
            from utils.ass_parser import unify_layer_duplicates
            unify_layer_duplicates(rows)
        _autobalance_for_export(rows, fmt, target_lang_code=target_lang_code or primary_lang_code, global_config=global_config)
        if fmt in ("ass", "ssa"):
            return export_ass(
                rows,
                original_content=raw_content,
                font_scale=font_scale,
                target_lang=target_lang_code,
                deleted_event_indices=deleted_ass_events or None,
                _preparsed=preparsed_ass,
            )
        return reconstruct_subtitle(
            rows,
            fmt=fmt,
            original_content=raw_content,
            font_scale=font_scale,
            target_lang_code=target_lang_code,
            primary_lang_code=target_lang_code,
        )

    preparsed_ass = None
    if fmt in ("ass", "ssa"):
        from utils.ass_parser import parse_ass_with_context
        parsed_raw, preparsed_ass = parse_ass_with_context(raw_content)
    else:
        parsed_raw = parse_subtitle(raw_content, fmt=fmt)

    clean_to_orig = {int(k): normalize_orig_indexes(v) for k, v in clean_to_orig_str.items()}

    orig_to_clean = {}
    for c_idx, o_indices in clean_to_orig.items():
        for idx_in_list, o_idx in enumerate(o_indices):
            orig_to_clean[o_idx] = {"clean_idx": c_idx, "is_primary": idx_in_list == 0}

    # Cues the user deleted in the editor — dropped from the output entirely
    deleted_orig = {int(i) for i in metadata.get("deleted_orig_indexes") or []}

    kept_entries = []
    untranslated_cues = 0
    for orig_idx, orig_entry in enumerate(parsed_raw):
        if orig_idx in deleted_orig:
            continue

        mapping = orig_to_clean.get(orig_idx)
        if mapping is None:
            # This original cue has no cleaned counterpart: it was removed by source
            # cleaning (SDH, karaoke/lyrics stripped to nothing) or absorbed into a
            # merged cue by an older import whose map only recorded the primary index.
            # DROP it. Keeping it would resurrect the untranslated English source text
            # inside the translated subtitle — and for merged-away fragments, overlap
            # the already-translated merged cue on screen (mixed EN+target output).
            continue

        clean_idx = mapping["clean_idx"]
        is_primary = mapping["is_primary"]

        if not is_primary:
            # This original cue was merged into the primary cue, so skip it
            continue

        if clean_idx >= len(cleaned_data):
            # Stale map pointing past the cleaned data — nothing trustworthy to
            # emit for this cue; dropping beats exporting untranslated source text.
            continue

        clean_entry = cleaned_data[clean_idx]

        # Apply merged timecode
        if "timecode" in clean_entry:
            orig_entry["timecode"] = clean_entry["timecode"]

        translation = get_entry_translation(
            clean_entry,
            target_lang_code=target_lang_code,
            primary_lang_code=primary_lang_code,
        )
        translation = sanitize_translation_text(
            translation,
            source_text=orig_entry.get("original", "") or clean_entry.get("original", ""),
            target_lang_code=target_lang_code
        )
        orig_entry["translated"] = translation
        if (not translation and target_lang_code and str(target_lang_code).lower() not in ("en", "eng")
                and (orig_entry.get("_ass") or {}).get("translatable") is not False):
            untranslated_cues += 1

        kept_entries.append(orig_entry)

    if untranslated_cues:
        # Karaoke/drawings are passthrough by design and not counted.
        logger.warning(f"{project_name}/{episode_name}: {untranslated_cues} translatable cue(s) have no "
                       f"{target_lang_code} translation; no English fallback was written for them.")

    # Renumber sequentially so deletions don't leave gaps in cue numbering
    for i, entry in enumerate(kept_entries):
        entry["id"] = str(i + 1)

    # Output-level fix (export copy only): make layered ASS typesetting — the same sign
    # drawn on several stacked layers — share one translation so the layers can't diverge.
    if fmt in ("ass", "ssa"):
        from utils.ass_parser import unify_layer_duplicates
        unify_layer_duplicates(kept_entries)

    # Output-level fix: SE-style auto-balance of over-long / over-stacked lines.
    # kept_entries are freshly parsed from the raw file, so mutation is export-only.
    _autobalance_for_export(kept_entries, fmt, target_lang_code=target_lang_code or primary_lang_code, global_config=global_config)

    if fmt in ("ass", "ssa"):
        deleted_ass_events = {int(i) for i in (metadata.get("deleted_ass_event_indexes") or [])}
        return export_ass(
            kept_entries,
            original_content=raw_content,
            font_scale=font_scale,
            target_lang=target_lang_code,
            deleted_event_indices=deleted_ass_events or None,
            _preparsed=preparsed_ass,
        )

    return reconstruct_subtitle(
        kept_entries,
        fmt=fmt,
        original_content=raw_content,
        font_scale=font_scale,
        target_lang_code=target_lang_code,
        primary_lang_code=target_lang_code,
    )


def _align_windowed(
    old_translatable: List[Tuple[int, Dict]],
    new_translatable: List[Tuple[int, Dict]],
    old_hashes: List[str],
    new_hashes: List[str],
) -> List[Tuple[int, int]]:
    """Fast linear windowed matcher for very large or high-duplication cue lists."""
    n = len(old_translatable)
    m = len(new_translatable)
    matches: List[Tuple[int, int]] = []
    used_old = set()
    last_matched_pos = 0
    ratio_scale = n / m

    old_texts = [(l[1].get("original") or "").strip() for l in old_translatable]
    old_ass_indices = [(l[1].get("_ass") or {}).get("index") for l in old_translatable]
    old_timecodes = [l[1].get("timecode") for l in old_translatable]

    for j, (new_orig_idx, new_line) in enumerate(new_translatable):
        new_h = new_hashes[j]
        new_text = (new_line.get("original") or "").strip()
        new_ass_idx = (new_line.get("_ass") or {}).get("index")
        new_timecode = new_line.get("timecode")

        approx_i = int(j * ratio_scale)
        win_start = max(last_matched_pos, approx_i - 50)
        win_end = min(n, approx_i + 51)

        best_match = None
        best_score = -1

        for pos in range(win_start, win_end):
            if pos in used_old:
                continue
            old_h = old_hashes[pos]
            old_text = old_texts[pos]

            if old_h == new_h or (new_text and old_text == new_text):
                score = 10
                # Proximity bonuses
                if new_ass_idx is not None and old_ass_indices[pos] == new_ass_idx:
                    score += 20
                if new_timecode and old_timecodes[pos] == new_timecode:
                    score += 15
                # Distance penalty
                dist = abs(pos - approx_i)
                score -= dist * 0.1

                if score > best_score:
                    best_score = score
                    best_match = (pos, old_translatable[pos][0], new_orig_idx)
                    if score >= 45:
                        break

        if best_match:
            pos, old_orig_idx, new_orig_idx = best_match
            used_old.add(pos)
            matches.append((old_orig_idx, new_orig_idx))
            last_matched_pos = pos

    return matches


def _align_hunt_szymanski(
    old_translatable: List[Tuple[int, Dict]],
    new_translatable: List[Tuple[int, Dict]],
    old_hashes: List[str],
    new_hashes: List[str],
    max_candidate_pairs: int = 1_000_000,
) -> List[Tuple[int, int]]:
    """Exact LCS via prefix/suffix trimming and Hunt-Szymanski patience tails.

    Falls back to ``_align_windowed`` if the number of candidate hash pairs across
    the untrimmed middle slice exceeds ``max_candidate_pairs``.
    """
    n = len(old_hashes)
    m = len(new_hashes)

    # 1. Trim common prefix
    prefix = 0
    limit = min(n, m)
    while prefix < limit and old_hashes[prefix] == new_hashes[prefix]:
        prefix += 1

    # 2. Trim common suffix (without overlapping prefix)
    old_end = n
    new_end = m
    while (
        old_end > prefix
        and new_end > prefix
        and old_hashes[old_end - 1] == new_hashes[new_end - 1]
    ):
        old_end -= 1
        new_end -= 1

    # Fast path when one or both middle slices are empty
    if prefix == old_end or prefix == new_end:
        matches: List[Tuple[int, int]] = [
            (old_translatable[i][0], new_translatable[i][0])
            for i in range(prefix)
        ]
        for offset in range(n - old_end):
            matches.append(
                (old_translatable[old_end + offset][0], new_translatable[new_end + offset][0])
            )
        return matches

    # 3. Index middle slice of new_hashes in descending position order
    new_positions: Dict[str, List[int]] = {}
    for j in range(new_end - 1, prefix - 1, -1):
        h = new_hashes[j]
        positions = new_positions.get(h)
        if positions is None:
            new_positions[h] = [j]
        else:
            positions.append(j)

    # 4. Guard against worst-case O(n * m log m) on heavily duplicated filler lines
    total_pairs = 0
    for i in range(prefix, old_end):
        positions = new_positions.get(old_hashes[i])
        if positions is not None:
            total_pairs += len(positions)
            if total_pairs > max_candidate_pairs:
                return _align_windowed(
                    old_translatable, new_translatable, old_hashes, new_hashes
                )

    # 5. Hunt-Szymanski patience tails + predecessor reconstruction
    tails: List[int] = []
    tail_nodes: List[int] = []
    node_old: List[int] = []
    node_new: List[int] = []
    node_prev: List[int] = []

    bisect_left = bisect.bisect_left
    for i in range(prefix, old_end):
        positions = new_positions.get(old_hashes[i])
        if positions is None:
            continue
        for j in positions:
            k = bisect_left(tails, j)
            if k < len(tails) and tails[k] == j:
                continue
            prev_node = tail_nodes[k - 1] if k > 0 else -1
            node_idx = len(node_old)
            node_old.append(i)
            node_new.append(j)
            node_prev.append(prev_node)
            if k == len(tails):
                tails.append(j)
                tail_nodes.append(node_idx)
            else:
                tails[k] = j
                tail_nodes[k] = node_idx

    matches = [
        (old_translatable[i][0], new_translatable[i][0])
        for i in range(prefix)
    ]
    if tail_nodes:
        middle_matches: List[Tuple[int, int]] = []
        curr = tail_nodes[-1]
        while curr != -1:
            middle_matches.append(
                (old_translatable[node_old[curr]][0], new_translatable[node_new[curr]][0])
            )
            curr = node_prev[curr]
        middle_matches.reverse()
        matches.extend(middle_matches)
    for offset in range(n - old_end):
        matches.append(
            (old_translatable[old_end + offset][0], new_translatable[new_end + offset][0])
        )
    return matches


_GAP_LCS_CELL_BUDGET = 100_000
_LOCAL_FALLBACK_WINDOW = 256


def _lcs_align_slice(
    old_keys: List[str],
    new_keys: List[str],
    o_start: int,
    o_end: int,
    n_start: int,
    n_end: int,
) -> List[Tuple[int, int]]:
    """Exact LCS alignment on old_keys[o_start:o_end] and new_keys[n_start:n_end]."""
    rows = o_end - o_start
    cols = n_end - n_start
    if rows <= 0 or cols <= 0:
        return []

    dp = [[0] * (cols + 1) for _ in range(rows + 1)]
    for i in range(1, rows + 1):
        h_i = old_keys[o_start + i - 1]
        row = dp[i]
        prev_row = dp[i - 1]
        for j in range(1, cols + 1):
            if h_i == new_keys[n_start + j - 1]:
                row[j] = prev_row[j - 1] + 1
            else:
                up = prev_row[j]
                left = row[j - 1]
                row[j] = up if up >= left else left

    matched: List[Tuple[int, int]] = []
    i, j = rows, cols
    while i > 0 and j > 0:
        if old_keys[o_start + i - 1] == new_keys[n_start + j - 1]:
            matched.append((o_start + i - 1, n_start + j - 1))
            i -= 1
            j -= 1
        elif dp[i - 1][j] >= dp[i][j - 1]:
            i -= 1
        else:
            j -= 1
    matched.reverse()
    return matched


def _find_unique_lis_anchors(
    old_keys: List[str],
    new_keys: List[str],
    o_start: int,
    o_end: int,
    n_start: int,
    n_end: int,
) -> List[Tuple[int, int]]:
    """Find unique-cue anchors in a slice and return their Longest Increasing Subsequence."""
    old_counts = Counter(old_keys[o_start:o_end])
    new_counts = Counter(new_keys[n_start:n_end])

    old_unique_pos: Dict[str, int] = {}
    for i in range(o_start, o_end):
        key = old_keys[i]
        if old_counts[key] == 1 and new_counts.get(key) == 1:
            old_unique_pos[key] = i

    if not old_unique_pos:
        return []

    anchor_pairs: List[Tuple[int, int]] = []
    for j in range(n_start, n_end):
        old_i = old_unique_pos.get(new_keys[j])
        if old_i is not None:
            anchor_pairs.append((old_i, j))

    if not anchor_pairs:
        return []

    # O(U log U) patience-sorting LIS over old_i (new_j is already strictly increasing)
    tails: List[int] = []
    tail_indices: List[int] = []
    prev_idx: List[int] = [-1] * len(anchor_pairs)

    for idx, (old_i, _new_j) in enumerate(anchor_pairs):
        pos = bisect.bisect_left(tails, old_i)
        if pos == len(tails):
            tails.append(old_i)
            tail_indices.append(idx)
        else:
            tails[pos] = old_i
            tail_indices[pos] = idx
        if pos > 0:
            prev_idx[idx] = tail_indices[pos - 1]

    lis_anchors: List[Tuple[int, int]] = []
    cur = tail_indices[-1]
    while cur != -1:
        lis_anchors.append(anchor_pairs[cur])
        cur = prev_idx[cur]
    lis_anchors.reverse()
    return lis_anchors


def _bounded_local_align_slice(
    old_keys: List[str],
    new_keys: List[str],
    o_start: int,
    o_end: int,
    n_start: int,
    n_end: int,
    window: int = _LOCAL_FALLBACK_WINDOW,
) -> List[Tuple[int, int]]:
    """Monotonic O((N+M) log N) fallback for huge unanchored slices with heavy repetition."""
    len_o = o_end - o_start
    len_n = n_end - n_start
    if len_o <= 0 or len_n <= 0:
        return []

    pos_by_key: Dict[str, List[int]] = {}
    for i in range(o_start, o_end):
        key = old_keys[i]
        if key in pos_by_key:
            pos_by_key[key].append(i)
        else:
            pos_by_key[key] = [i]

    matched: List[Tuple[int, int]] = []
    next_old = o_start
    ratio_scale = len_o / len_n

    for offset_j in range(len_n):
        j = n_start + offset_j
        positions = pos_by_key.get(new_keys[j])
        if not positions:
            continue

        approx_i = o_start + int(offset_j * ratio_scale)
        win_start = approx_i - window
        if win_start < next_old:
            win_start = next_old
        win_end = approx_i + window + 1
        if win_end > o_end:
            win_end = o_end
        if win_start >= win_end:
            continue

        idx = bisect.bisect_left(positions, win_start)
        if idx < len(positions) and positions[idx] < win_end:
            old_i = positions[idx]
            matched.append((old_i, j))
            next_old = old_i + 1
            if next_old >= o_end:
                break

    return matched


def _patience_align_large(
    old_keys: List[str],
    new_keys: List[str],
    lcs_cell_budget: int = _GAP_LCS_CELL_BUDGET,
) -> List[Tuple[int, int]]:
    """Patience-style unique-anchor LIS alignment with bounded local LCS gap filling.

    Maintains O(N + M) peak memory and produces strictly monotonic (old_i, new_j) pairs.
    """
    n = len(old_keys)
    m = len(new_keys)
    if n == 0 or m == 0:
        return []

    def _push_anchored_segments(
        stack: List[Tuple],
        o_s: int,
        o_e: int,
        n_s: int,
        n_e: int,
        anchors: List[Tuple[int, int]],
    ) -> None:
        # Push in reverse order so popping from stack visits segments left-to-right.
        cur_o_end = o_e
        cur_n_end = n_e
        for a_o, a_n in reversed(anchors):
            if a_o + 1 < cur_o_end and a_n + 1 < cur_n_end:
                stack.append(("gap", a_o + 1, cur_o_end, a_n + 1, cur_n_end, True))
            stack.append(("anchor", a_o, a_n))
            cur_o_end = a_o
            cur_n_end = a_n
        if o_s < cur_o_end and n_s < cur_n_end:
            stack.append(("gap", o_s, cur_o_end, n_s, cur_n_end, True))

    matched: List[Tuple[int, int]] = []
    stack: List[Tuple] = []

    top_anchors = _find_unique_lis_anchors(old_keys, new_keys, 0, n, 0, m)
    if top_anchors:
        _push_anchored_segments(stack, 0, n, 0, m, top_anchors)
    else:
        stack.append(("gap", 0, n, 0, m, False))

    while stack:
        item = stack.pop()
        kind = item[0]
        if kind == "anchor":
            matched.append((item[1], item[2]))
            continue
        if kind == "emit":
            matched.extend(item[1])
            continue

        _, o_s, o_e, n_s, n_e, can_anchor = item
        orig_o_s, orig_o_e, orig_n_s, orig_n_e = o_s, o_e, n_s, n_e

        # Linear-time exact prefix peeling
        while o_s < o_e and n_s < n_e and old_keys[o_s] == new_keys[n_s]:
            matched.append((o_s, n_s))
            o_s += 1
            n_s += 1

        # Linear-time exact suffix peeling
        suffix: List[Tuple[int, int]] = []
        while o_s < o_e and n_s < n_e and old_keys[o_e - 1] == new_keys[n_e - 1]:
            o_e -= 1
            n_e -= 1
            suffix.append((o_e, n_e))

        if suffix:
            suffix.reverse()
            stack.append(("emit", suffix))

        rem_o = o_e - o_s
        rem_n = n_e - n_s
        if rem_o <= 0 or rem_n <= 0:
            continue

        if rem_o * rem_n <= lcs_cell_budget:
            matched.extend(_lcs_align_slice(old_keys, new_keys, o_s, o_e, n_s, n_e))
            continue

        shrank = (
            o_s != orig_o_s
            or o_e != orig_o_e
            or n_s != orig_n_s
            or n_e != orig_n_e
        )
        sub_anchors = (
            _find_unique_lis_anchors(old_keys, new_keys, o_s, o_e, n_s, n_e)
            if (can_anchor or shrank)
            else []
        )
        if sub_anchors:
            _push_anchored_segments(stack, o_s, o_e, n_s, n_e, sub_anchors)
        else:
            matched.extend(_bounded_local_align_slice(old_keys, new_keys, o_s, o_e, n_s, n_e))

    return matched


def align_and_carry_translations(
    old_lines: List[Dict],
    new_lines: List[Dict],
    min_unchanged_ratio: float = 0.5
) -> Tuple[List[Dict], bool]:
    """Align old and new lines by src_hash / normalized text using LCS or Patience anchor LIS.
    Carries over translations for unchanged lines.
    Returns: (new_lines_with_carried_translations, is_incremental)
    """
    if not old_lines or not new_lines:
        return new_lines, False

    def _is_translatable(line: Dict) -> bool:
        if line.get("translatable") is False:
            return False
        if (line.get("_ass") or {}).get("translatable") is False:
            return False
        return True

    def _get_hash(entry: Dict) -> str:
        h = entry.get("src_hash")
        if h:
            return h
        text = (entry.get("original") or "").strip()
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

    old_translatable = [(idx, line) for idx, line in enumerate(old_lines) if _is_translatable(line)]
    new_translatable = [(idx, line) for idx, line in enumerate(new_lines) if _is_translatable(line)]

    n = len(old_translatable)
    m = len(new_translatable)

    if n == 0 or m == 0:
        return new_lines, False

    old_hashes = [_get_hash(l[1]) for l in old_translatable]
    new_hashes = [_get_hash(l[1]) for l in new_translatable]

    # If N * M > 4,000,000 (e.g. > 2000 x 2000), use Patience unique-anchor LIS + bounded gap LCS
    if n * m > 4_000_000:
        aligned_pairs = _patience_align_large(old_hashes, new_hashes)
        matches = [
            (old_translatable[old_i][0], new_translatable[new_j][0])
            for old_i, new_j in aligned_pairs
        ]
    else:
        matches = _align_hunt_szymanski(old_translatable, new_translatable, old_hashes, new_hashes)

    match_count = len(matches)
    ratio = match_count / m if m > 0 else 0.0

    if ratio < min_unchanged_ratio:
        return new_lines, False

    for old_idx, new_idx in matches:
        old_line = old_lines[old_idx]
        new_line = new_lines[new_idx]

        new_line["translations"] = dict(old_line.get("translations", {}))
        if old_line.get("translated"):
            new_line["translated"] = old_line["translated"]

        new_line["from_tm"] = old_line.get("from_tm", False)
        new_line["tm_user_edited"] = old_line.get("tm_user_edited", False)
        new_line["tm_origin_episode"] = old_line.get("tm_origin_episode", "")

        if "needs_review" in old_line:
            new_line["needs_review"] = old_line["needs_review"]
        if "review_issues" in old_line:
            new_line["review_issues"] = old_line["review_issues"]
        if "previous_translated" in old_line:
            new_line["previous_translated"] = old_line["previous_translated"]

    return new_lines, True
