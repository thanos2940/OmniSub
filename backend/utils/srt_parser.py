"""
SRT Subtitle File Parser and Reconstructor

Provides utilities for parsing, extracting, and reconstructing SRT subtitle files.
Converts between raw SRT format and structured data for AI processing.
"""

import re
from typing import List, Dict, Optional

from utils.translation_lookup import get_entry_translation

# Regex to validate SRT timecode format: H(H):MM:SS,MMM --> H(H):MM:SS,MMM (comma or dot ms)
TIMECODE_RE = re.compile(
    r'\d{1,2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{3}'
)

# Regex to parse a single SRT timecode token: H(H):MM:SS,MMM or H(H):MM:SS.MMM
_SINGLE_TIMECODE_RE = re.compile(r'^(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})$')


def parse_srt(content: str) -> List[Dict]:
    """
    Parse SRT subtitle content into structured entries.
    
    Args:
        content: Raw SRT file content (supports Windows/Unix/Mac line endings and BOM)
    
    Returns:
        List of dictionaries with id, timecode, original, translated, and flags
    """
    if not content:
        return []
    
    # Strip UTF-8 BOM if present
    if content.startswith('\ufeff'):
        content = content[1:]
    
    # Normalize line endings
    content = content.replace('\r\n', '\n').replace('\r', '\n')
    blocks = re.split(r'\n(?:[ \t]*\n)+', content.strip())
    
    parsed_data = []
    for block in blocks:
        lines = block.strip().split('\n')
        if len(lines) < 2:
            continue
        
        # Validate: first line should be a number, second should be a timecode
        index_line = lines[0].strip()
        timecode_line = lines[1].strip()
        
        if not index_line.isdigit():
            continue
        if not TIMECODE_RE.match(timecode_line):
            continue
        
        parsed_data.append({
            "id": index_line,
            "timecode": timecode_line,
            "original": "\n".join(lines[2:]).strip(),
            "translated": "",
            "is_edited": False,
            "needs_review": False
        })
    
    return parsed_data


def extract_text_only(parsed_data: List[Dict]) -> List[str]:
    """
    Extract original text from parsed subtitle data.
    
    Args:
        parsed_data: List of subtitle entries from parse_srt
    
    Returns:
        List of original text strings
    """
    return [entry.get("original", "") for entry in parsed_data]


def normalize_srt_cue_text(text: Optional[str]) -> str:
    """Normalize SRT cue text so internal blank lines never split cue blocks.

    Converts CRLF/CR line endings to LF, drops leading/trailing blank lines,
    and collapses internal blank or whitespace-only lines into a single newline.
    Returns ``""`` for empty or whitespace/newline-only cues.
    """
    if not text:
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line for line in normalized.split("\n") if line.strip()]
    return "\n".join(lines)


def reconstruct_srt(
    parsed_data: List[Dict],
    allow_source_fallback: bool = False,
    target_lang_code: Optional[str] = None,
    primary_lang_code: Optional[str] = None,
) -> str:
    """
    Reconstruct SRT content from parsed data.
    
    Prioritizes translated text over original. Does NOT silently fall back to English
    source text for untranslated cues when exporting translated subtitles.
    
    Args:
        parsed_data: List of subtitle entries
        allow_source_fallback: If True, falls back to original text when translated is empty.
        target_lang_code: Optional ISO language code to select from ``entry["translations"]``.
        primary_lang_code: Optional project primary language code for legacy fallback scoping.
    
    Returns:
        Complete SRT file content (with trailing newline for compatibility)
    """
    has_translations_dict = any(isinstance(entry.get("translations"), dict) for entry in parsed_data)
    has_any_translation = any(
        bool(entry.get("translated") or (isinstance(entry.get("translations"), dict) and any(entry["translations"].values())))
        for entry in parsed_data
    )
    has_review_flags = any(bool(entry.get("needs_review") or entry.get("review_issues")) for entry in parsed_data)
    is_pure_source = (
        not has_any_translation
        and not has_review_flags
        and not has_translations_dict
        and not target_lang_code
    )

    output = []
    for entry in parsed_data:
        translated_text = get_entry_translation(
            entry,
            target_lang_code=target_lang_code,
            primary_lang_code=primary_lang_code,
        )
        if allow_source_fallback:
            text = translated_text or entry.get("original", "")
        elif has_any_translation or has_translations_dict or has_review_flags or target_lang_code:
            # Translated subtitle dataset: never silently export English source text for untranslated cues
            text = translated_text
        elif is_pure_source:
            # Pure source subtitle dataset (e.g. saving reconstructed original srt)
            text = entry.get("original", "")
        else:
            text = translated_text
        text = normalize_srt_cue_text(text)
        output.append(f"{entry['id']}\n{entry['timecode']}\n{text}")
    
    # SRT files should end with a blank line for compatibility
    return "\n\n".join(output) + "\n"



def timecode_to_ms(timecode: str) -> int:
    """Convert SRT timecode H(H):MM:SS,MMM (or .MMM) to milliseconds."""
    if not timecode or not isinstance(timecode, str):
        return 0
    m = _SINGLE_TIMECODE_RE.match(timecode.strip())
    if not m:
        return 0
    h, mn, s, ms = (int(x) for x in m.groups())
    return (h * 3600 + mn * 60 + s) * 1000 + ms


def build_scene_ast(
    parsed_data: List[Dict],
    gap_threshold_ms: int = 3000,
    max_lines_per_scene: int = 250,
    min_lines_per_scene: int = 10,
) -> List[Dict]:
    """Group flat SRT entries into semantic Scene chunks.

    A new scene starts when:
    - The gap to the next subtitle exceeds gap_threshold_ms, OR
    - The current scene has reached max_lines_per_scene.

    Micro-scene merging: scenes with fewer than min_lines_per_scene lines are
    merged into their neighbour (prefer merging forward, else backward) to
    avoid wasting per-request overhead on tiny chunks.
    """
    if not parsed_data:
        return []

    # --- Pass 1: split by temporal gaps and size cap ---
    raw_scenes: List[List[Dict]] = []
    current: List[Dict] = []

    for entry in parsed_data:
        tc = entry.get("timecode", "")
        tc_parts = tc.split("-->")
        start_ms = end_ms = 0
        if len(tc_parts) == 2:
            start_ms = timecode_to_ms(tc_parts[0].strip())
            end_ms = timecode_to_ms(tc_parts[1].strip())
        entry["_start_ms"] = start_ms
        entry["_end_ms"] = end_ms

        if current:
            gap = start_ms - current[-1].get("_end_ms", 0)
            if gap > gap_threshold_ms or len(current) >= max_lines_per_scene:
                raw_scenes.append(current)
                current = []

        current.append(entry)

    if current:
        raw_scenes.append(current)

    # --- Pass 2: merge micro-scenes ---
    merged: List[List[Dict]] = []
    for chunk in raw_scenes:
        if merged and len(chunk) < min_lines_per_scene:
            # Absorb into the previous scene if it won't exceed the cap
            if len(merged[-1]) + len(chunk) <= max_lines_per_scene:
                merged[-1].extend(chunk)
                continue
        merged.append(chunk)

    # --- Pass 3: renumber and compute index offsets ---
    scenes: List[Dict] = []
    offset = 0
    for scene_id, lines in enumerate(merged, start=1):
        scenes.append({
            "scene_id": scene_id,
            "start_index": offset,
            "end_index": offset + len(lines),
            "lines": lines,
        })
        offset += len(lines)

    return scenes


def build_macro_chunks(
    parsed_data: List[Dict],
    max_lines_per_chunk: int = 450,
    gap_threshold_ms: int = 3000,
) -> List[Dict]:
    """Group subtitle cues into macro-chunks optimized for API call efficiency and context.

    Sizing:
    - Standard TV episodes (300-800 cues) -> <= 2 macro-chunks (<= 2 API calls)
    - Full-length movies (800-1800 cues) -> <= 5 macro-chunks (~350-450 cues per chunk)
    - Small episodes (<= 450 cues) -> 1 macro-chunk (1 API call)

    Splits are chosen at the largest natural scene/time gaps near the target boundaries.
    """
    total = len(parsed_data)
    if total == 0:
        return []

    import math
    if total <= max_lines_per_chunk:
        chunk_count = 1
    elif total <= 850:
        chunk_count = 2
    elif total <= 1300:
        chunk_count = 3
    elif total <= 1750:
        chunk_count = 4
    elif total <= 2200:
        chunk_count = 5
    else:
        chunk_count = max(5, math.ceil(total / max_lines_per_chunk))

    chunk_count = max(chunk_count, math.ceil(total / max(1, max_lines_per_chunk)))

    if chunk_count <= 1:
        return [{
            "scene_id": 1,
            "start_index": 0,
            "end_index": total,
            "lines": parsed_data,
        }]

    cues_meta = []
    for entry in parsed_data:
        tc = entry.get("timecode", "")
        tc_parts = tc.split("-->")
        start_ms = end_ms = 0
        if len(tc_parts) == 2:
            start_ms = timecode_to_ms(tc_parts[0].strip())
            end_ms = timecode_to_ms(tc_parts[1].strip())
        cues_meta.append((start_ms, end_ms))

    min_chunk_size = min(10, max(1, max_lines_per_chunk))
    split_indices = [0]
    for k in range(1, chunk_count):
        remaining_chunks = chunk_count - k
        target_idx = round(k * total / chunk_count)
        window_radius = min(75, max(10, total // (2 * chunk_count)))
        w_start = max(
            split_indices[-1] + min_chunk_size,
            target_idx - window_radius,
            total - remaining_chunks * max_lines_per_chunk,
        )
        w_end = min(
            total - remaining_chunks * min_chunk_size,
            target_idx + window_radius,
            split_indices[-1] + max_lines_per_chunk,
        )

        if w_start > w_end:
            best_split = min(split_indices[-1] + max_lines_per_chunk, total - remaining_chunks)
        else:
            best_split = min(max(target_idx, w_start), w_end)
            best_gap = -1

            for j in range(w_start, min(w_end, total - 1) + 1):
                prev_end = cues_meta[j - 1][1]
                curr_start = cues_meta[j][0]
                gap = curr_start - prev_end
                if gap > best_gap:
                    best_gap = gap
                    best_split = j

        split_indices.append(best_split)

    split_indices.append(total)

    chunks = []
    for scene_id in range(1, len(split_indices)):
        s_idx = split_indices[scene_id - 1]
        e_idx = split_indices[scene_id]
        chunks.append({
            "scene_id": scene_id,
            "start_index": s_idx,
            "end_index": e_idx,
            "lines": parsed_data[s_idx:e_idx],
        })

    return chunks


def get_scene_context_hint(scene_lines: List[Dict]) -> str:
    """Return the last subtitle text from a scene as a one-line context hint.

    Used to give the translator minimal context about what came just before
    the current scene, without sending full overlap lines that waste tokens.
    """
    for entry in reversed(scene_lines):
        text = entry.get("translated") or entry.get("original", "")
        if text:
            # Collapse multi-line subtitles into a single line
            return text.replace("\n", " ").strip()
    return ""


def get_scene_lookahead_hint(scene_lines: List[Dict], k: int = 2) -> str:
    """Return the first k original lines of the next scene as a lookahead hint.

    Used to help the model make grammatically correct decisions at scene boundaries.
    """
    if not scene_lines or k <= 0:
        return ""
    parts = []
    for entry in scene_lines[:k]:
        txt = entry.get("original", "").replace("\n", " ").strip()
        if txt:
            parts.append(txt)
    if not parts:
        return ""
    return " | ".join(parts)


def get_boundary_context_hint(
    all_cues: List[Dict],
    first_global_idx: int,
    translated_map: Optional[Dict[int, str]] = None,
    target_lang_code: Optional[str] = None,
    is_primary: bool = True,
) -> str:
    """Return a one-line context hint from the full episode timeline before ``first_global_idx``.

    Includes already-translated neighbors (checkpoint-resumed, TM-prefilled, lyrics-prefilled,
    or previously translated scenes) as well as untranslated source lines when no translation
    is available yet.
    """
    if not all_cues or first_global_idx <= 0:
        return ""
    start = min(first_global_idx, len(all_cues)) - 1
    for idx in range(start, -1, -1):
        entry = all_cues[idx]
        translated_val = ""
        if translated_map is not None and idx in translated_map:
            translated_val = str(translated_map.get(idx) or "")
        if not translated_val.strip() and target_lang_code:
            translated_val = str((entry.get("translations") or {}).get(target_lang_code) or "")
        if not translated_val.strip() and is_primary:
            translated_val = str(entry.get("translated") or "")
        original_val = str(entry.get("original") or "")
        if translated_val.strip() or original_val.strip():
            return get_scene_context_hint([{"translated": translated_val, "original": original_val}])
    return ""


def get_boundary_lookahead_hint(
    all_cues: List[Dict],
    last_global_idx: int,
    k: int = 2,
) -> str:
    """Return the first ``k`` lines after ``last_global_idx`` in the full episode timeline."""
    if not all_cues or k <= 0:
        return ""
    next_start = last_global_idx + 1
    if next_start < 0 or next_start >= len(all_cues):
        return ""
    return get_scene_lookahead_hint(all_cues[next_start : next_start + k], k)

