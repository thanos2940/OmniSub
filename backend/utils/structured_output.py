"""
Structured JSON output schema and parsing logic for translator agent (Plan 18).
"""

from collections import Counter
import logging
from typing import List, Dict, Any, Optional, Tuple
from pydantic import BaseModel, Field
from utils.llm_utils import (
    iter_parsed_json_spans,
    iter_top_level_json_spans,
    parse_translations_from_text,
    strip_reasoning_blocks,
)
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
    episode_summary: str = Field(
        default="",
        description="2-3 plain English sentences (max 50 words) summarizing key events, character developments, and new terms introduced in this episode",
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
    episode_summary: str = Field(
        default="",
        description="2-3 plain English sentences (max 50 words) summarizing key events, character developments, and new terms introduced in this episode",
    )


class ReviewScores(BaseModel):
    """Per-dimension quality scores (0.0 to 1.0) emitted by the reviewer agent."""
    glossary: float = Field(description="Glossary term accuracy and grammatical agreement (0.0-1.0)")
    naturalness: float = Field(description="Spoken target-language fluency and idiomatic naturalness (0.0-1.0)")
    gender: float = Field(description="Grammatical gender and number agreement (0.0-1.0)")
    length: float = Field(description="Subtitle length and reading speed suitability (0.0-1.0)")
    tone: float = Field(description="Formality, register, and character voice fidelity (0.0-1.0)")


class ReviewIssueItem(BaseModel):
    """A single flagged subtitle line returned by the reviewer agent."""
    index: int = Field(description="1-based line number from the input batch")
    scores: ReviewScores
    issues: str = Field(default="", description="Brief description of the problem")
    suggestion: str = Field(default="", description="Complete corrected translation")


class ReviewResponse(BaseModel):
    """Structured response payload for the reviewer agent."""
    items: List[ReviewIssueItem] = Field(
        default_factory=list,
        description="Flagged lines with any score below 0.85; empty list if all lines pass",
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
    try:
        for parsed in iter_parsed_json_spans(strip_reasoning_blocks(text or "")):
            terms = parsed.get("new_terms") if isinstance(parsed, dict) else None
            if not isinstance(terms, list):
                continue
            out = []
            for t in terms:
                if isinstance(t, dict) and t.get("term") and t.get("translation"):
                    out.append({
                        "term": str(t["term"]).strip(),
                        "translation": str(t["translation"]).strip(),
                        "type": str(t.get("type", "other")),
                    })
            if out:
                return out[:10]
    except Exception:
        pass
    return []


def parse_episode_summary(text: str) -> str:
    """Best-effort extraction of the optional episode_summary string from a response."""
    try:
        for parsed in iter_parsed_json_spans(strip_reasoning_blocks(text or "")):
            summary = parsed.get("episode_summary") if isinstance(parsed, dict) else None
            if isinstance(summary, str) and summary.strip():
                return summary.strip()
    except Exception:
        pass
    return ""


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
    """Log duplicate-index and line-count overflow anomalies without mutating indices.

    When the model produces more lines than expected (N+k for N input lines),
    greedily merging on punctuation/lowercase heuristics and renumbering 1..N
    risks merging unrelated early cues and silently shifting every subsequent
    cue onto the wrong timestamp. Instead, preserve the model's raw parsed
    indices so callers can detect out-of-range indices (e.g. triggering a
    whole-episode force_echo retry) or safely exclude out-of-range entries via
    bounds checks.
    """
    if not results:
        return results

    index_counts = Counter(item["index"] for item in results)
    dup_indices = sorted(idx for idx, count in index_counts.items() if count > 1)
    if dup_indices:
        logger.warning(
            f"Duplicate line indices detected ({dup_indices}); "
            "preserving raw parsed indices without merging or renumbering."
        )
        return results

    if expected_count <= 0 or len(results) <= expected_count:
        return results

    overflow = len(results) - expected_count
    logger.warning(
        f"Line-count mismatch: model output {len(results)} lines, expected {expected_count} "
        f"(+{overflow} overflow); preserving raw parsed indices without heuristic merging or renumbering."
    )
    return results


_INDEX_KEYS = ("i", "index", "line", "line_number")
_TEXT_KEYS = ("t", "text", "translation", "target")
_AUXILIARY_KEYS = frozenset({"new_terms"})


def _is_translation_item(item: Any) -> bool:
    """True for a dict that names a line number and its text, whether or not the text is blank."""
    if not isinstance(item, dict):
        return False
    keys = {k.lower(): v for k, v in item.items() if isinstance(k, str)}
    index = next((keys[k] for k in _INDEX_KEYS if k in keys), None)
    if index is None or isinstance(index, bool) or not any(k in keys for k in _TEXT_KEYS):
        return False
    try:
        int(index)
    except (ValueError, TypeError):
        return False
    return True


def _lines_from_span(
    parsed: Any,
    source_lines: Optional[Any] = None,
    target_lang: Optional[str] = None,
    target_lang_code: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], bool]:
    """The translated lines in one JSON value of a response, and whether it is an answer even without any
    (an explicit empty list, or only blank lines) rather than a stray bracket in the text."""
    lines_data = None
    explicit = False   # the payload said "these are the lines", even when there are none
    if isinstance(parsed, dict):
        if "lines" in parsed and isinstance(parsed["lines"], list):
            lines_data = parsed["lines"]
            explicit = True
        elif "translations" in parsed and isinstance(parsed["translations"], list):
            lines_data = parsed["translations"]
            explicit = True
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
                for key, val in parsed.items():
                    if key in _AUXILIARY_KEYS or not isinstance(val, list):
                        continue
                    if any(_is_translation_item(item) for item in val):
                        lines_data = val
                        break
    elif isinstance(parsed, list):
        lines_data = parsed

    results = []
    for item in (lines_data or []):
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
                line_text = sanitize_translation_text(
                    str(translated_text).replace("<br>", "\n"),
                    source_text=src_for_item or None,
                    target_lang=target_lang,
                    target_lang_code=target_lang_code,
                )
                if not line_text or not line_text.strip():
                    continue
                results.append({
                    "index": parsed_idx,
                    "text": line_text,
                    "src_head": src_head_str,
                    "source_text": src_head_str,
                })

    # A stray "[]" or a list of something else is no answer: the lines may be in the text around it.
    answered = (
        (explicit and (not lines_data or any(isinstance(item, dict) for item in lines_data)))
        or any(_is_translation_item(item) for item in (lines_data or []))
    )
    return results, answered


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
            logs warnings for duplicate indices or line-count overflow while
            preserving raw parsed indices.
    """
    if not text or not text.strip():
        return []

    clean_text = strip_reasoning_blocks(text)

    try:
        found_json = False
        answered = False
        # The payload may follow other brackets ("Translated lines [1, 2]:"): the first span with lines counts.
        for parsed in iter_top_level_json_spans(clean_text):
            found_json = True
            results, span_answered = _lines_from_span(parsed, source_lines, target_lang, target_lang_code)
            if results:
                return _fix_line_count_mismatch(results, expected_count) if expected_count > 0 else results
            answered = answered or span_answered
        if answered:
            return []
        if not found_json:
            logger.warning("Failed to parse structured JSON, falling back to text parsing: no valid JSON found")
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
