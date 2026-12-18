"""
Structured JSON output schema and parsing logic for translator agent (Plan 18).
"""

from collections import Counter
import json
import re
import logging
from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field
from utils.llm_utils import strip_reasoning_blocks, parse_translations_from_text
from utils.text_normalize import sanitize_translation_text

logger = logging.getLogger("omnisub.structured_output")


class TranslatedLine(BaseModel):
    i: int = Field(description="1-based source index matching the input line number")
    t: str = Field(description="Translated text for this line")


class SceneTranslationResponse(BaseModel):
    lines: List[TranslatedLine]


class NewTerm(BaseModel):
    """A term the model had to invent a rendering for that wasn't in the glossary
    (v2 plan, D7 — glossary growth piggybacked on the translation response)."""
    term: str = Field(description="The source-language term/name as it appears")
    translation: str = Field(description="The rendering used in this translation")
    type: str = Field(default="other", description="person|location|organization|object|technique|other")


class EpisodeTranslationResponse(BaseModel):
    lines: List[TranslatedLine]
    new_terms: List[NewTerm] = Field(
        default_factory=list,
        description="Recurring proper nouns/terms not in the provided glossary (max 10)",
    )


class VerifiedLine(BaseModel):
    """Translated line carrying a source echo for alignment verification (the
    source-echo guard, used on the whole-episode lane where drift is worst)."""
    i: int = Field(description="1-based source index matching the input line number")
    s: str = Field(description="First 3-4 words of the SOURCE line at this index, copied VERBATIM from the input — used only to verify alignment, never translated")
    t: str = Field(description="Translated text for this line")


class VerifiedEpisodeTranslationResponse(BaseModel):
    lines: List[VerifiedLine]
    new_terms: List[NewTerm] = Field(
        default_factory=list,
        description="Recurring proper nouns/terms not in the provided glossary (max 10)",
    )


def use_source_echo(model_name: str, force_echo: bool = False) -> bool:
    """Whether to request + verify a source echo for this model."""
    if not use_structured_output(model_name):
        return False
    if force_echo:
        return True
    try:
        from utils.storage import load_global_config
        return bool(load_global_config().get("source_echo_enabled", False))
    except Exception:
        return False


def parse_new_terms(text: str) -> List[Dict[str, str]]:
    """Best-effort extraction of the optional new_terms array from a response."""
    from utils.llm_utils import loads_tolerant
    try:
        parsed = loads_tolerant(strip_reasoning_blocks(text or ""))
        if isinstance(parsed, dict):
            terms = parsed.get("new_terms") or []
            out = []
            for t in terms:
                if isinstance(t, dict) and t.get("term") and t.get("translation"):
                    out.append({
                        "term": str(t["term"]).strip(),
                        "translation": str(t["translation"]).strip(),
                        "type": str(t.get("type", "other")),
                    })
            return out[:10]
    except Exception:
        pass
    return []


def use_structured_output(model_name: str) -> bool:
    """Check if structured output is enabled for the given model."""
    if not model_name:
        return False
    try:
        from utils.storage import load_global_config
        config = load_global_config()
        return bool(config.get("structured_output_enabled", True))
    except Exception as e:
        logger.warning(f"Failed to load global config: {e}")
        return True


def _fix_line_count_mismatch(results: List[Dict[str, Any]], expected_count: int) -> List[Dict[str, Any]]:
    """Fix output when model produces more lines than expected by splitting translations.

    If the model outputs N+k lines for N input lines, it likely split some
    translations across multiple indices. We detect this by finding consecutive
    pairs where the first line ends with an incomplete clause (comma, conjunction)
    and merge them. This prevents the "shift-down" alignment bug.
    """
    if not results:
        return results

    index_counts = Counter(item["index"] for item in results)
    dup_indices = sorted(idx for idx, count in index_counts.items() if count > 1)
    if dup_indices:
        logger.warning(
            f"Duplicate line indices detected ({dup_indices}); "
            "skipping heuristic line-count merging and renumbering."
        )
        return results

    if expected_count <= 0 or len(results) <= expected_count:
        return results

    # Sort by index
    results = sorted(results, key=lambda x: x["index"])
    overflow = len(results) - expected_count
    logger.warning(f"Line-count mismatch: model output {len(results)} lines, expected {expected_count}. Attempting to merge {overflow} split translation(s).")

    # Try to merge overflow lines into their predecessor
    merged = []
    skip_next = False
    merges_done = 0

    for i, item in enumerate(results):
        if skip_next:
            skip_next = False
            continue

        if merges_done < overflow and i + 1 < len(results):
            current_text = item["text"].rstrip()
            next_item = results[i + 1]

            # Heuristic: merge if the current line ends with a comma, conjunction,
            # or the next line starts lowercase (continuation).
            # Exclude ';' because it is the Greek question mark (matching _COMPLETE
            # in line_alignment.py and terminal_punct in language_profiles.py).
            ends_incomplete = current_text and current_text[-1] in (',', '–', '—', '-', '…')
            next_text = next_item["text"].strip()
            next_starts_lower = next_text and next_text[0].islower()

            # Also check if consecutive indices share what should be one entry
            indices_consecutive = next_item["index"] == item["index"] + 1

            if indices_consecutive and (ends_incomplete or next_starts_lower):
                separator = " " if current_text and current_text[-1] != ' ' else ""
                merged.append({
                    "index": item["index"],
                    "text": current_text + separator + next_text,
                    "src_head": item.get("src_head", ""),
                    "source_text": item.get("source_text") or item.get("src_head", ""),
                })
                skip_next = True
                merges_done += 1
                continue

        merged.append(item)

    # Only renumber when the merges fully reconcile the overflow. A *partial*
    # reconciliation means we still can't account for every surplus line, so
    # renumbering 1..N would silently shift every line after the unaccounted
    # surplus — the exact drift this whole machinery exists to prevent. In that
    # case keep the model's echoed indices (callers map by index; any source left
    # unmapped stays a safe gap) and let the alignment audit catch the residual.
    if merges_done > 0 and merges_done == overflow:
        for i, item in enumerate(merged):
            item["index"] = i + 1
    elif merges_done > 0:
        logger.warning(
            f"Line-count mismatch only partially reconciled ({merges_done}/{overflow} "
            "merges); keeping echoed indices instead of renumbering to avoid a shift."
        )

    return merged


def parse_structured(
    text: str,
    expected_count: int = 0,
    source_lines: Optional[Any] = None,
    target_lang: Optional[str] = None,
    target_lang_code: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Parse JSON translation response with tolerant fallback.

    If parsing fails, falls back to parse_translations_from_text.

    Args:
        text: Raw model response text.
        expected_count: Number of input lines sent to the model. When > 0,
            triggers post-processing to fix line-count mismatches from split
            translations.
    """
    if not text or not text.strip():
        return []

    clean_text = strip_reasoning_blocks(text)
    
    # Extract JSON content
    json_candidate = clean_text.strip()
    if json_candidate.startswith("```json"):
        json_candidate = json_candidate[7:]
    elif json_candidate.startswith("```"):
        json_candidate = json_candidate[3:]
    if json_candidate.endswith("```"):
        json_candidate = json_candidate[:-3]
    json_candidate = json_candidate.strip()

    # Find the outermost braces/brackets if any
    match = re.search(r'(\{.*\})|(\[.*\])', json_candidate, re.DOTALL)
    if match:
        json_candidate = match.group(0)

    try:
        from utils.llm_utils import loads_tolerant
        json_candidate_clean = re.sub(r',\s*([\]}])', r'\1', json_candidate)
        parsed = loads_tolerant(json_candidate_clean)
        if parsed is None:
            parsed = json.loads(json_candidate_clean)
        
        lines_data = []
        if isinstance(parsed, dict):
            if "lines" in parsed and isinstance(parsed["lines"], list):
                lines_data = parsed["lines"]
            elif "translations" in parsed and isinstance(parsed["translations"], list):
                lines_data = parsed["translations"]
            else:
                # Check if parsed is a map from numeric string key to translation: {"1": "...", "2": "..."}
                valid_num_keys = [k for k in parsed.keys() if isinstance(k, str) and k.strip().isdigit()]
                if valid_num_keys and len(valid_num_keys) >= len(parsed) * 0.5:
                    lines_data = []
                    for k, v in parsed.items():
                        if str(k).strip().isdigit():
                            if isinstance(v, dict):
                                item_dict = dict(v)
                                item_dict.setdefault("i", int(k))
                                lines_data.append(item_dict)
                            elif isinstance(v, str):
                                lines_data.append({"i": int(k), "t": v})
                else:
                    # If model returned a list of dicts directly under a different key
                    for val in parsed.values():
                        if isinstance(val, list):
                            lines_data = val
                            break
        elif isinstance(parsed, list):
            lines_data = parsed

        results = []
        for item in lines_data:
            if isinstance(item, dict):
                # Normalize keys to lower case for tolerant lookup
                lower_keys = {k.lower(): v for k, v in item.items() if isinstance(k, str)}
                idx = None
                if "i" in lower_keys:
                    idx = lower_keys["i"]
                elif "index" in lower_keys:
                    idx = lower_keys["index"]
                elif "line" in lower_keys:
                    idx = lower_keys["line"]
                elif "line_number" in lower_keys:
                    idx = lower_keys["line_number"]

                translated_text = None
                if "t" in lower_keys:
                    translated_text = lower_keys["t"]
                elif "text" in lower_keys:
                    translated_text = lower_keys["text"]
                elif "translation" in lower_keys:
                    translated_text = lower_keys["translation"]
                elif "target" in lower_keys:
                    translated_text = lower_keys["target"]

                src_head = lower_keys.get("s") or lower_keys.get("src") or lower_keys.get("source") or lower_keys.get("source_text") or ""
                if idx is not None and translated_text is not None:
                    if isinstance(idx, bool):
                        continue
                    try:
                        parsed_idx = int(idx)
                    except (ValueError, TypeError):
                        continue
                    from utils.llm_utils import _lookup_source_line
                    src_head_str = str(src_head)
                    src_for_item = _lookup_source_line(source_lines, parsed_idx) or (src_head_str if src_head_str.strip() else "")
                    clean_text = sanitize_translation_text(
                        str(translated_text).replace("<br>", "\n"),
                        source_text=src_for_item or None,
                        target_lang=target_lang,
                        target_lang_code=target_lang_code,
                    )
                    results.append({
                        "index": parsed_idx,
                        "text": clean_text,
                        "src_head": src_head_str,
                        "source_text": src_head_str,
                    })
                        
        if results:
            return _fix_line_count_mismatch(results, expected_count) if expected_count > 0 else results
    except Exception as e:
        logger.warning(f"Failed to parse structured JSON, falling back to text parsing: {e}")

    # Fallback to standard text parser
    fallback = parse_translations_from_text(
        text,
        expected_count=expected_count,
        source_lines=source_lines,
        target_lang=target_lang,
        target_lang_code=target_lang_code,
    )
    return _fix_line_count_mismatch(fallback, expected_count) if expected_count > 0 else fallback


def parse_translation_response(
    raw_text: str,
    expected_indices: Optional[Any] = None,
    verify_echo: bool = False,
    source_lines: Optional[List[Any]] = None,
    target_lang: Optional[str] = None,
    target_lang_code: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Parse raw translation response text with optional echo verification.

    Args:
        raw_text: Model output text (JSON or plain text).
        expected_indices: List of expected indices, or expected count integer.
        verify_echo: If True and source_lines provided, drops or flags mismatched items.
        source_lines: Source line texts for echo verification.
        target_lang: Optional target language name for sanitizer context.
        target_lang_code: Optional target language code for sanitizer context.
    """
    expected_count = 0
    if isinstance(expected_indices, int):
        expected_count = expected_indices
    elif expected_indices is not None:
        try:
            expected_count = len(expected_indices)
        except Exception:
            expected_count = 0

    parsed = parse_structured(
        raw_text,
        expected_count=expected_count,
        source_lines=source_lines,
        target_lang=target_lang,
        target_lang_code=target_lang_code,
    )

    if verify_echo and source_lines:
        from utils.alignment_audit import filter_by_source_echo
        src_texts = [
            s.get("original", "") if isinstance(s, dict) else str(s)
            for s in source_lines
        ]
        kept, dropped = filter_by_source_echo(parsed, src_texts)
        return kept

    return parsed
