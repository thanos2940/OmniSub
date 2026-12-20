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
from typing import Iterable, List, Dict, Optional
from dataclasses import dataclass, field, asdict

from utils.language_profiles import get_profile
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

logger = logging.getLogger(__name__)

_WHITESPACE_RE = re.compile(r"\s+")
_NON_LETTER_RE = re.compile(r"[0-9\s\W]")


def _compile_person_pattern(glossary: Optional[Dict]) -> Optional[re.Pattern]:
    """Compile a single case-insensitive alternation regex for person glossary terms.

    Deduplicates terms case-insensitively, escapes them, and sorts longest-first so
    shorter prefixes do not shadow longer names. Returns ``None`` when no person
    terms exist.
    """
    unique_terms: Dict[str, str] = {}
    for t in ((glossary or {}).get("terms") or []):
        if t.get("type") == "person":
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

    Returns:
        Sorted list of global indices to send to the reviewer.
    """
    if not parsed_srt:
        return []

    # Compile a single word-boundary alternation pattern for person names from glossary
    person_pattern = _compile_person_pattern(glossary)

    profile = get_profile(target_lang_code)
    check_latin = profile is not None and "LATIN" not in profile.scripts

    tm_fuzzy_set = set(tm_fuzzy_indices or [])
    total_lines = len(parsed_srt)

    candidates = []
    for i, line in enumerate(parsed_srt):
        original = (line.get("original") or "").strip()
        translated = (
            ((line.get("translations") or {}).get(target_lang_code) if target_lang_code else None)
            or line.get("translated")
            or ""
        ).strip()

        if not original or not translated:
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

    Returns:
        List of ReviewResult objects for lines that have issues.
    """
    from adk_agents.reviewer_agent import create_reviewer_agent, build_review_prompt
    from adk_agents.operations import _create_session_and_runner, _collect_response_text

    if not line_indices:
        return []

    from utils.rate_limiter import active_model_var
    active_model_var.set(model_name)

    agent = create_reviewer_agent(
        model_name=model_name,
        target_language=target_language,
        glossary=glossary,
    )

    runner, session_id = await _create_session_and_runner(agent, "review")

    # Build line pairs for the prompt
    line_pairs = []
    requested_indices = []
    for idx in line_indices:
        if 0 <= idx < len(parsed_srt):
            requested_indices.append(idx)
            tr_val = (
                ((parsed_srt[idx].get("translations") or {}).get(target_lang_code) if target_lang_code else None)
                or parsed_srt[idx].get("translated", "")
            )
            line_pairs.append({
                "index": idx + 1,  # 1-based for the LLM
                "original": parsed_srt[idx].get("original", ""),
                "translated": tr_val,
            })

    if not line_pairs:
        return []

    prompt = build_review_prompt(line_pairs, target_language)

    # Optionally wrap with rate limiter
    async def _do_review():
        return await _collect_response_text(runner, session_id, prompt)

    if rate_limiter is not None:
        from utils.api_call_wrapper import rate_limited_call
        response = await rate_limited_call(_do_review, rate_limiter=rate_limiter)
    else:
        response = await _do_review()

    # Parse the JSON response, restricting to requested indices
    results = _parse_review_response(
        response,
        retranslation_threshold,
        allowed_indices=requested_indices,
    )
    return results


def _parse_review_response(
    response: str,
    retranslation_threshold: float = 0.70,
    allowed_indices: Optional[Iterable[int]] = None,
) -> List[ReviewResult]:
    """Parse the reviewer's JSON output into ReviewResult objects.

    The reviewer outputs a JSON array. Each item has:
      - index (positive 1-based integer)
      - scores (dict of dimension -> 0.0-1.0)
      - issues (string)
      - suggestion (string — corrected translation)

    Entries with missing, non-integer, non-positive, or unrequested indices are
    dropped rather than mapped to cue 0.
    Lines with avg score < retranslation_threshold get needs_retranslation=True.
    """
    # Strip any markdown fencing the LLM might have added
    cleaned = response.strip()
    cleaned = re.sub(r'^```(?:json)?\s*', '', cleaned)
    cleaned = re.sub(r'\s*```$', '', cleaned)

    # Find the JSON array
    json_match = re.search(r'\[.*\]', cleaned, re.DOTALL)
    if not json_match:
        logger.warning("Reviewer response contained no JSON array")
        return []

    try:
        items = json.loads(json_match.group())
    except json.JSONDecodeError as e:
        logger.warning(f"Failed to parse reviewer JSON: {e}")
        return []

    if not isinstance(items, list):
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
    glossary_entries, glossary_index = _build_glossary_index(glossary, target_lang_name)

    for result in results:
        idx = result.line_index
        if idx < 0 or idx >= len(parsed_srt):
            continue
        if requested_set is not None and idx not in requested_set:
            continue

        if result.needs_retranslation and result.suggestion:
            original = parsed_srt[idx].get("original", "") or ""
            old_trans = (
                ((parsed_srt[idx].get("translations") or {}).get(lang_code) if lang_code else None)
                or parsed_srt[idx].get("translated")
                or ""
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
            if not lang_code or primary_code is None or lang_code == primary_code:
                parsed_srt[idx]["translated"] = normalized

            if "translations" not in parsed_srt[idx]:
                parsed_srt[idx]["translations"] = {}
            if lang_code:
                parsed_srt[idx]["translations"][lang_code] = normalized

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
