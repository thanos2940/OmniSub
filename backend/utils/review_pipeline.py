"""
Review Pipeline -- Selective quality review for translated episodes.

Architecture:
  1. Heuristic pre-filter selects ~20% of lines most likely to have issues
  2. Selected lines are sent to the Reviewer Agent (LLM-as-judge)
  3. Lines scoring below threshold get their suggestion applied
  4. Remaining flagged lines get needs_review=True for user review

This keeps review cost low (only ~20% of lines hit the LLM) while
catching the most common translation errors: wrong glossary terms,
gender mismatches, untranslated words, and overly long lines.
"""

import re
import json
import logging
from typing import Any, Callable, Iterable, List, Dict, Optional, Tuple
from dataclasses import dataclass, field, asdict

from utils.character_profiles import PERSON_TYPES
from utils.language_profiles import get_profile
from utils.llm_utils import strip_reasoning_blocks
from utils.qc_funnel import (
    _ASS_ESCAPE_RE,
    _TAG_RE,
    _build_glossary_index,
    _is_greek_code,
    normalize_post_repair_text,
    reconcile_review_flags,
    validate_line,
)
from utils.text_normalize import sanitize_translation_text
from utils.translation_lookup import get_entry_translation, set_entry_translation

logger = logging.getLogger(__name__)

_WHITESPACE_RE = re.compile(r"\s+")
_NON_LETTER_RE = re.compile(r"[0-9\s\W]")
_FENCED_BLOCK_RE = re.compile(r"```(?:[a-zA-Z0-9_-]+)?\s*(.*?)\s*```", re.DOTALL)


def _scan_json_arrays(text: str, decoder: json.JSONDecoder) -> Tuple[Optional[List], bool]:
    """Scan ``text`` for JSON arrays using ``raw_decode``.

    Returns ``(dict_list, saw_empty_list)`` where ``dict_list`` is the first
    decoded JSON list containing at least one ``dict`` entry, or ``None`` if
    none was found.
    """
    saw_empty_list = False
    pos = 0
    length = len(text)
    while pos < length:
        start = text.find("[", pos)
        if start == -1:
            break
        try:
            decoded, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            pos = start + 1
            continue
        if isinstance(decoded, list):
            if any(isinstance(item, dict) for item in decoded):
                return decoded, saw_empty_list
            if not decoded:
                saw_empty_list = True
        pos = end
    return None, saw_empty_list


def _extract_review_json_array(text: str) -> Optional[List]:
    """Extract the review JSON array from cleaned LLM output.

    Inspects fenced code blocks first, then scans the full text, selecting the
    first valid JSON list that contains dict entries. Returns ``[]`` if only an
    empty JSON array was decoded, or ``None`` if no valid JSON array exists.
    """
    decoder = json.JSONDecoder()
    saw_empty_list = False

    for match in _FENCED_BLOCK_RE.finditer(text):
        candidate, block_empty = _scan_json_arrays(match.group(1), decoder)
        if candidate is not None:
            return candidate
        saw_empty_list = saw_empty_list or block_empty

    candidate, full_empty = _scan_json_arrays(text, decoder)
    if candidate is not None:
        return candidate
    if saw_empty_list or full_empty:
        return []
    return None


def _is_person_term(term_entry: Dict) -> bool:
    """Return True when a glossary entry's normalized type is a person/character type."""
    term_type = term_entry.get("type") if isinstance(term_entry, dict) else None
    return isinstance(term_type, str) and term_type.strip().lower() in PERSON_TYPES


def _compile_person_pattern(glossary: Optional[Dict]) -> Optional[re.Pattern]:
    """Compile a single case-insensitive alternation regex for person/character glossary terms.

    Deduplicates terms case-insensitively, escapes them, and sorts longest-first so
    shorter prefixes do not shadow longer names. Returns ``None`` when no person
    or character terms exist.
    """
    unique_terms: Dict[str, str] = {}
    for t in ((glossary or {}).get("terms") or []):
        if _is_person_term(t):
            term = (t.get("term") or "").strip()
            if term:
                unique_terms.setdefault(term.casefold(), term)
    if not unique_terms:
        return None
    ordered = sorted(unique_terms.values(), key=lambda t: (-len(t), t.casefold(), t))
    return re.compile(
        rf"(?<!\w)(?:{'|'.join(re.escape(t) for t in ordered)})(?!\w)",
        re.IGNORECASE,
    )


def _visible_text(text: str) -> str:
    """Strip HTML tags, ASS override blocks, and ASS escapes to visible text."""
    if not text:
        return ""
    no_tags = _TAG_RE.sub("", text)
    no_escapes = _ASS_ESCAPE_RE.sub(" ", no_tags)
    return _WHITESPACE_RE.sub(" ", no_escapes).strip()


def _merge_review_note(row: Dict, note: str, scores: Optional[Dict] = None) -> None:
    """Merge a review note into row['review_issues'] without clobbering prior QC flags."""
    note_clean = (note or "").strip()
    residual = [note_clean] if note_clean else []
    reconcile_review_flags(row, resolved_issues=[], residual_issues=residual)
    row["needs_review"] = True
    if scores is not None:
        row["review_scores"] = scores


@dataclass
class ReviewResult:
    """Result of reviewing a single translated line."""
    line_index: int           # Global index into parsed_srt
    scores: Dict[str, float] = field(default_factory=dict)
    avg_score: float = 1.0
    issues: str = ""
    suggestion: str = ""
    needs_retranslation: bool = False

    def to_dict(self) -> Dict:
        return asdict(self)


def select_lines_for_review(
    parsed_srt: List[Dict],
    glossary: Dict,
    tm_fuzzy_indices: Optional[List[int]] = None,
    max_review_pct: float = 0.25,
    target_lang_code: Optional[str] = None,
    primary_code: Optional[str] = None,
    translate_lyrics: bool = True,
) -> List[int]:
    """Heuristic filter to select lines worth reviewing.

    Scoring criteria (higher = more likely to have issues):
      +3  Proper noun (person) from glossary is present
      +3  High Latin character ratio in target text (untranslated words, non-Latin targets only)
      +2  Target text >50% longer than source (CPS risk)
      +2  TM fuzzy match was used (0.80-0.94 similarity)
      +1  Dialogue marker (question/exclamation)
      +1  First or last line of an episode (context boundary)

    Args:
        parsed_srt: Full parsed subtitle data with 'original' and 'translated'.
        glossary: Project glossary dict with 'terms' list.
        tm_fuzzy_indices: Optional list of global indices that used fuzzy TM matches.
        max_review_pct: Maximum percentage of lines to review (0.0-1.0).
        translate_lyrics: When off, songs keep their source text on purpose and are not reviewed.

    Returns:
        Sorted list of global indices to send to the reviewer.
    """
    if not parsed_srt:
        return []

    from services.translation.cue_dedup import is_song_cue

    # Compile a single word-boundary alternation pattern for person names from glossary
    person_pattern = _compile_person_pattern(glossary)

    profile = get_profile(target_lang_code)
    check_latin = profile is not None and "LATIN" not in profile.scripts

    tm_fuzzy_set = set(tm_fuzzy_indices or [])
    total_lines = len(parsed_srt)

    candidates = []
    for i, line in enumerate(parsed_srt):
        original = (line.get("original") or "").strip()
        translated = get_entry_translation(
            line,
            target_lang_code=target_lang_code,
            primary_lang_code=primary_code,
        ).strip()

        if not original or not translated:
            continue
        if not translate_lyrics and is_song_cue(line):
            continue

        visible_original = _visible_text(original)
        visible_translated = _visible_text(translated)
        if not visible_original or not visible_translated:
            continue

        score = 0

        # Proper noun present in visible source text (word-boundary match)
        if person_pattern is not None and person_pattern.search(visible_original):
            score += 3

        # High Latin character ratio in target (potential untranslated words)
        # Only applicable when the target language does not use the Latin script.
        if check_latin:
            cleaned_trans = _NON_LETTER_RE.sub("", visible_translated)
            if cleaned_trans:
                latin_chars = sum(1 for c in cleaned_trans if 'A' <= c <= 'Z' or 'a' <= c <= 'z')
                latin_ratio = latin_chars / len(cleaned_trans)
                if latin_ratio > 0.3:
                    score += 3

        # Length ratio on visible text (Greek is typically 10-20% longer, >50% is suspicious)
        if len(visible_original) > 0 and len(visible_translated) > len(visible_original) * 1.5:
            score += 2

        # TM fuzzy match was used for this line
        if i in tm_fuzzy_set:
            score += 2

        # Dialogue markers (questions, exclamations — formality/tone risk)
        stripped = visible_original.rstrip()
        if stripped.endswith("?") or stripped.endswith("!"):
            score += 1

        # First and last lines of the episode (context boundary errors)
        if i == 0 or i == total_lines - 1:
            score += 1

        if score >= 2:
            candidates.append((i, score))

    # Sort by score descending, cap at max_review_pct of total (max 100 lines)
    candidates.sort(key=lambda x: -x[1])
    max_count = min(100, max(1, int(total_lines * max_review_pct)))
    selected = [idx for idx, _ in candidates[:max_count]]

    logger.info(
        f"Review heuristic: {len(candidates)} candidates from {total_lines} lines, "
        f"selected top {len(selected)} (max {max_review_pct:.0%})"
    )

    return selected


async def run_review(
    parsed_srt: List[Dict],
    line_indices: List[int],
    glossary: Dict,
    target_language: str,
    model_name: str = "gemini-flash-lite-latest",
    retranslation_threshold: float = 0.70,
    rate_limiter=None,
    target_lang_code: Optional[str] = None,
    primary_code: Optional[str] = None,
    cache_name: Optional[str] = None,
    on_cache_invalidated: Optional[Callable[[str], Any]] = None,
) -> List[ReviewResult]:
    """Send selected lines to the Reviewer Agent and parse results.

    Args:
        parsed_srt: Full parsed subtitle data.
        line_indices: Global indices of lines to review.
        glossary: Project glossary for the reviewer's reference.
        target_language: Target language name.
        model_name: Model to use for review (typically Flash for cost).
        retranslation_threshold: Average score below this → needs_retranslation.
        rate_limiter: Optional RateLimiter instance for API call wrapping.
        cache_name: Optional active Gemini context cache handle to reuse.
        on_cache_invalidated: Optional callback invoked when ``cache_name`` is stale.

    Returns:
        List of ReviewResult objects for lines that have issues.
    """
    from adk_agents.reviewer_agent import (
        build_review_prompt,
        build_reviewer_instruction,
        create_reviewer_agent,
    )
    from adk_agents.operations import run_adk_agent_rate_limited

    if not line_indices:
        return []

    # Build line pairs for the prompt
    line_pairs = []
    requested_indices = []
    for idx in line_indices:
        if 0 <= idx < len(parsed_srt):
            tr_val = get_entry_translation(
                parsed_srt[idx],
                target_lang_code=target_lang_code,
                primary_lang_code=primary_code,
            )
            if not tr_val.strip():
                continue
            requested_indices.append(idx)
            line_pairs.append({
                "index": idx + 1,  # 1-based for the LLM
                "original": parsed_srt[idx].get("original", ""),
                "translated": tr_val,
            })

    if not line_pairs:
        return []

    from utils.rate_limiter import active_model_var
    from utils.translation_memory import filter_glossary_for_chunk
    active_model_var.set(model_name)

    filtered_glossary = filter_glossary_for_chunk(
        glossary,
        [p["original"] for p in line_pairs],
    )

    prompt = build_review_prompt(line_pairs, target_language)

    if cache_name:
        from adk_agents.llm_factory import generate
        from adk_agents.translator_agent import SYSTEM_GLOSSARY_LIMIT
        from utils.structured_output import ReviewResponse, use_structured_output

        structured = use_structured_output(model_name)
        fallback_sys_inst = build_reviewer_instruction(
            target_language=target_language,
            glossary=filtered_glossary,
            include_glossary=True,
            structured=structured,
        )
        # A glossary past SYSTEM_GLOSSARY_LIMIT is not in the cached instruction: send the lines' own terms.
        glossary_not_cached = len((glossary or {}).get("terms") or []) > SYSTEM_GLOSSARY_LIMIT
        review_rules = build_reviewer_instruction(
            target_language=target_language,
            glossary=filtered_glossary if glossary_not_cached else None,
            include_glossary=glossary_not_cached,
            structured=structured,
        )
        gen_kwargs: Dict[str, Any] = {
            "model_name": model_name,
            "prompt": prompt,
            "system_instruction": fallback_sys_inst,
            "cache_name": cache_name,
            "request_rules": review_rules,
            "role": "review",
            "response_schema": ReviewResponse if structured else None,
        }
        if on_cache_invalidated is not None:
            gen_kwargs["on_cache_invalidated"] = on_cache_invalidated
        response = await generate(**gen_kwargs)
    else:
        agent = create_reviewer_agent(
            model_name=model_name,
            target_language=target_language,
            glossary=filtered_glossary,
        )

        response = await run_adk_agent_rate_limited(
            agent,
            prompt,
            model_name=model_name,
            prefix="review",
            rate_limiter=rate_limiter,
        )

    # Parse the JSON response, restricting to requested indices
    results = _parse_review_response(
        response,
        retranslation_threshold,
        allowed_indices=requested_indices,
    )
    return results


def _extract_review_items(text: str) -> Optional[List]:
    """Decode a structured ``{"items": [...]}`` object first, then fall back to raw JSON arrays."""
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
            return parsed["items"]
    except json.JSONDecodeError:
        pass

    for match in _FENCED_BLOCK_RE.finditer(text):
        block = match.group(1).strip()
        try:
            parsed = json.loads(block)
            if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
                return parsed["items"]
        except json.JSONDecodeError:
            continue

    return _extract_review_json_array(text)


def _parse_review_response(
    response: str,
    retranslation_threshold: float = 0.70,
    allowed_indices: Optional[Iterable[int]] = None,
) -> List[ReviewResult]:
    """Parse the reviewer's JSON output into ReviewResult objects.

    Accepts either a structured ``{"items": [...]}`` object or a raw JSON array.
    Each item has:
      - index (positive 1-based integer)
      - scores (dict of dimension -> 0.0-1.0)
      - issues (string)
      - suggestion (string — corrected translation)

    Entries with missing, non-integer, non-positive, or unrequested indices are
    dropped rather than mapped to cue 0.
    Lines with avg score < retranslation_threshold get needs_retranslation=True.
    """
    # Strip reasoning blocks emitted by thinking models before scanning for JSON
    cleaned = strip_reasoning_blocks(response or "").strip()
    if not cleaned:
        return []

    # Decode structured {"items": [...]} first, falling back to raw/fenced JSON arrays
    items = _extract_review_items(cleaned)
    if items is None:
        logger.warning("Reviewer response contained no valid JSON array")
        return []
    if not items:
        return []

    allowed_set = set(allowed_indices) if allowed_indices is not None else None

    results = []
    for item in items:
        if not isinstance(item, dict):
            continue

        # Require a positive integer 1-based index (reject missing, bool, float, str, <= 0)
        raw_index = item.get("index")
        if isinstance(raw_index, bool) or not isinstance(raw_index, int) or raw_index <= 0:
            logger.warning(f"Dropping reviewer entry with invalid index: {raw_index!r}")
            continue

        line_index = raw_index - 1
        if allowed_set is not None and line_index not in allowed_set:
            logger.warning(f"Dropping reviewer entry for unrequested line_index={line_index}")
            continue

        scores = item.get("scores", {})
        if not isinstance(scores, dict) or not scores:
            continue

        # Calculate average score
        score_values = [
            v for v in scores.values()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        ]
        if not score_values:
            continue
        avg = sum(score_values) / len(score_values)

        raw_issues = item.get("issues", "")
        issues_str = raw_issues if isinstance(raw_issues, str) else ""
        raw_suggestion = item.get("suggestion", "")
        suggestion_str = raw_suggestion if isinstance(raw_suggestion, str) else ""

        results.append(ReviewResult(
            line_index=line_index,
            scores=scores,
            avg_score=round(avg, 3),
            issues=issues_str,
            suggestion=suggestion_str,
            needs_retranslation=avg < retranslation_threshold,
        ))

    return results


def apply_review_results(
    parsed_srt: List[Dict],
    results: List[ReviewResult],
    flag_threshold: float = 0.85,
    project: Optional[str] = None,
    episode: Optional[str] = None,
    lang_code: Optional[str] = None,
    primary_code: Optional[str] = None,
    glossary: Optional[Dict] = None,
    requested_indices: Optional[Iterable[int]] = None,
) -> Dict[str, int]:
    """Apply review results to the parsed subtitle data.

    - Lines below retranslation threshold: sanitize, normalize, and validate the
      reviewer's suggestion through ``validate_line`` before applying; rejected
      suggestions leave existing text intact and flag the line for human review.
    - Lines between retranslation and flag thresholds: merge review notes via
      ``reconcile_review_flags`` so prior QC flags are preserved.
    - Lines above flag threshold: no action.

    Args:
        parsed_srt: Mutable list — will be modified in place.
        results: ReviewResult objects from run_review().
        flag_threshold: Lines with min score below this get flagged.
        project: Project name.
        episode: Episode name.
        lang_code: Target language code.
        primary_code: Primary target language code.
        glossary: Optional episode/project glossary for ``validate_line``.
        requested_indices: Optional iterable of 0-based indices requested for review.

    Returns:
        Stats dict with counts.
    """
    retranslated = 0
    flagged = 0
    rejected = 0
    feedback_items: List[Dict] = []

    requested_set = set(requested_indices) if requested_indices is not None else None
    effective_lang_code = lang_code or primary_code or ""
    target_lang_name = "Greek" if _is_greek_code(effective_lang_code) else effective_lang_code
    vocab = None
    if glossary and glossary.get("terms") and project:
        try:
            from utils.glossary_judgment import project_vocabulary
            vocab = project_vocabulary(project)
        except Exception:
            vocab = None
    glossary_entries, glossary_index = _build_glossary_index(glossary, target_lang_name, vocab=vocab)

    for result in results:
        idx = result.line_index
        if idx < 0 or idx >= len(parsed_srt):
            continue
        if requested_set is not None and idx not in requested_set:
            continue

        if result.needs_retranslation and result.suggestion:
            original = parsed_srt[idx].get("original", "") or ""
            old_trans = get_entry_translation(
                parsed_srt[idx],
                target_lang_code=lang_code,
                primary_lang_code=primary_code,
            )

            sanitized = sanitize_translation_text(
                result.suggestion,
                source_text=original,
                target_lang_code=effective_lang_code or None,
            ).strip()
            normalized = (
                normalize_post_repair_text(sanitized, effective_lang_code).strip()
                if sanitized
                else ""
            )

            validation_issues = (
                validate_line(
                    original,
                    normalized,
                    effective_lang_code,
                    _glossary_entries=glossary_entries,
                    _glossary_index=glossary_index,
                )
                if normalized
                else ["empty after sanitization"]
            )

            if not normalized or validation_issues:
                logger.warning(
                    f"Rejecting reviewer suggestion for line {idx}: {validation_issues}"
                )
                _merge_review_note(parsed_srt[idx], result.issues, scores=result.scores)
                rejected += 1
                flagged += 1
                continue

            # Apply the validated reviewer correction
            set_entry_translation(
                parsed_srt[idx],
                normalized,
                target_lang_code=lang_code,
                primary_lang_code=primary_code,
            )

            _merge_review_note(parsed_srt[idx], result.issues, scores=result.scores)

            if project and episode:
                feedback_items.append({
                    "project": project,
                    "episode": episode,
                    "line_index": idx,
                    "source": original,
                    "bad_target": old_trans,
                    "corrected_target": normalized,
                    "reason": f"LLM Reviewer correction: {result.issues}",
                    "lang_code": lang_code,
                    "is_human_approved": False,
                })
            retranslated += 1
        elif result.scores:
            # Check if any individual dimension is below the flag threshold
            numeric_scores = [
                v for v in result.scores.values()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            ]
            min_score = min(numeric_scores) if numeric_scores else 1.0
            if min_score < flag_threshold:
                _merge_review_note(parsed_srt[idx], result.issues, scores=result.scores)
                flagged += 1

    if feedback_items:
        try:
            from utils.review_feedback import record_feedback_batch
            record_feedback_batch(feedback_items)
        except Exception:
            pass

    return {
        "retranslated": retranslated,
        "flagged": flagged,
        "rejected": rejected,
        "total_issues": len(results),
    }
