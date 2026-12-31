"""
Glossary Enforcer — Non-Destructive Two-Pass Consistency Check & Diagnostic

After LLM translation, runs a fast morphology-aware check to detect and repair
glossary violations. Non-destructively avoids injecting raw nominative lemmas into
inflected Greek clauses (e.g. after oblique articles like 'τον', 'του', 'της'),
leaving inflected corrections to the zero-token QC validator and batched repair pass.

Usage:
    from utils.glossary_enforcer import enforce_glossary, detect_glossary_violations

    corrected_lines, count = enforce_glossary(translated_lines, glossary, source_lines)
"""

import re
import unicodedata
from typing import Dict, List, Optional, Sequence, Set, Tuple

from utils.language_codes import to_code


_GOVERNING_PREPOSITIONS = frozenset({
    "απο", "για", "με", "σε", "προσ", "χωρισ", "διπλα", "κατα", "μετα", "αντι", "περι",
})

# Immutable subtitle markup tokens: HTML tags (<i>, <font color="red">, </font>),
# ASS override blocks ({\i1}, {\move(10,20,30,40)}), and ASS escapes (\N, \n, \h).
_MARKUP_TOKEN_RE = re.compile(r"</?[a-zA-Z][^>]*>|\{\\[^}]*\}|\\[Nnh]")
_ASS_ESCAPE_TOKENS = frozenset(("\\N", "\\n", "\\h"))
_GREEK_CHAR_RE = re.compile(r"[\u0370-\u03FF\u1F00-\u1FFF]")
_TRAILING_OPEN_WRAP_RE = re.compile(r"[\s\"'«“‘(\[]+$")


def _segment_subtitle_line(text: str) -> List[Tuple[str, bool]]:
    """Split a subtitle line into ordered ``(segment_text, is_markup)`` tuples.

    HTML tags, ASS override blocks, and ASS line/space escapes (``\\N``, ``\\n``,
    ``\\h``) are marked ``is_markup=True`` so glossary enforcement treats them as
    immutable and only matches/replaces within visible dialogue segments.
    """
    if not text:
        return []
    segments: List[Tuple[str, bool]] = []
    pos = 0
    for match in _MARKUP_TOKEN_RE.finditer(text):
        start, end = match.span()
        if start > pos:
            segments.append((text[pos:start], False))
        segments.append((match.group(0), True))
        pos = end
    if pos < len(text):
        segments.append((text[pos:], False))
    return segments


def _visible_text(text: str) -> str:
    """Return only the visible dialogue text from a subtitle string.

    HTML tags and ASS override blocks are omitted; ASS line/space escapes
    (``\\N``, ``\\n``, ``\\h``) become spaces so adjacent words remain separated.
    """
    if not text:
        return ""
    parts: List[str] = []
    for seg_text, is_markup in _segment_subtitle_line(text):
        if is_markup:
            if seg_text in _ASS_ESCAPE_TOKENS:
                parts.append(" ")
        else:
            parts.append(seg_text)
    return "".join(parts)


def _normalize_greek_tokens(text: str) -> List[str]:
    from utils.text_normalize import strip_accents_and_normalize
    norm = strip_accents_and_normalize((text or "").strip()).lower().replace("ς", "σ")
    return re.findall(r"\b\w+\b", norm)


def _is_declinable_greek_token(norm_tok: str) -> bool:
    """Return True if a single normalized Greek token inflects across grammatical cases."""
    if len(norm_tok) < 2 or not _GREEK_CHAR_RE.search(norm_tok):
        return False
    if norm_tok.endswith(("οσ", "ησ", "ασ", "υσ", "α", "η", "ω", "ο", "μα", "σιμο", "ιμο")):
        return True
    if norm_tok.endswith("ι") and not norm_tok.endswith(("ει", "αι")):
        return True
    if norm_tok.endswith("υ") and not norm_tok.endswith(("ου", "αυ", "ευ")):
        return True
    return False


def _is_declinable_greek_term(lemma: str) -> bool:
    """Check if a Greek lemma (or any Greek word within a multi-word lemma) inflects across cases."""
    if not lemma:
        return False
    tokens = _normalize_greek_tokens(lemma)
    return any(_is_declinable_greek_token(tok) for tok in tokens)


def _article_matches_greek_lemma(article: str, lemma: str) -> bool:
    """Return True iff the normalized Greek definite ``article`` proves the exact nominative/matching
    case form of ``lemma`` (so inserting the uninflected dictionary lemma is grammatically valid)."""
    tokens = _normalize_greek_tokens(lemma)
    if not tokens:
        return False
    first = tokens[0]
    if article == "ο":
        return first.endswith(("οσ", "ησ", "ασ", "υσ"))
    if article == "η":
        return first.endswith(("α", "η", "ω", "οσ", "ησ"))
    if article in ("το", "στο"):
        if first.endswith(("ο", "μα")):
            return True
        if first.endswith("ι") and not first.endswith(("ει", "αι", "οι")):
            return True
        if first.endswith("υ") and not first.endswith(("ου", "αυ", "ευ")):
            return True
        return False
    if article == "οι":
        return first.endswith(("οι", "εσ", "εισ"))
    if article in ("τα", "στα"):
        return first.endswith(("ατα",))
    return False


def _is_destructive_in_greek(
    trans_line: str,
    match_start: int,
    lemma: str,
    *,
    match_end: Optional[int] = None,
) -> bool:
    """Strict allow-list guard for automatic Greek glossary replacement.

    Returns ``False`` (safe to auto-replace) ONLY when:
    (a) the matched term is a whole-cue match (no other visible dialogue words),
    (b) ``lemma`` is an indeclinable proper noun / foreign transliteration, or
    (c) an immediately preceding Greek definite article proves the exact nominative
        or matching case form (no intervening clause punctuation).

    Everything else (oblique articles, bare prepositions like ``για/με/από Peter``,
    vocatives like ``Έλα, Peter!``, oblique determiners ``αυτόν/κύριε``, genitive
    articles before neuter ``-ο/-ι/-υ`` lemmas like ``του Σπαθί``, or bare
    in-sentence positions) returns ``True`` so the line is left untouched for
    ``qc_funnel`` to flag for inflected repair.
    """
    # (b) Indeclinable proper noun / foreign transliteration
    if not _is_declinable_greek_term(lemma):
        return False

    vis_before = _visible_text(trans_line[:match_start])

    # (a) Whole-cue match: no other visible words outside the match span
    if match_end is not None:
        vis_after = _visible_text(trans_line[match_end:])
        if not re.search(r"\w", vis_before) and not re.search(r"\w", vis_after):
            return False
    elif not re.search(r"\w", vis_before):
        vis_from_start = _visible_text(trans_line[match_start:])
        words_after = re.findall(r"\b\w+\b", vis_from_start)
        lemma_word_count = max(1, len(re.findall(r"\b\w+\b", lemma)))
        if 1 <= len(words_after) <= lemma_word_count:
            return False

    # (c) Immediately preceding Greek definite article proving nominative/matching case
    # NFC first: a decomposed "ή" ends in a combining mark, which is no letter.
    trimmed_before = _TRAILING_OPEN_WRAP_RE.sub("", unicodedata.normalize("NFC", vis_before))
    if not trimmed_before or not trimmed_before[-1].isalnum():
        return True

    words_before = _normalize_greek_tokens(trimmed_before)
    if not words_before:
        return True

    last_word = words_before[-1]
    if (
        len(words_before) >= 2
        and words_before[-2] in _GOVERNING_PREPOSITIONS
        and last_word in ("ο", "η", "οι")
    ):
        return True

    # The article is matched with its accents: "ή" (or) is not the article "η".
    accented_words = re.findall(r"\b\w+\b", trimmed_before.lower())
    if accented_words and _article_matches_greek_lemma(accented_words[-1], lemma):
        return False

    return True


class _SharedGlossaryIndex:
    """Shared glossary matcher combining ``glossary_judgment.Matcher`` source matching
    (everyday-word & case-sensitivity filtering) with ``GlossaryTermIndex`` target checks."""

    def __init__(
        self,
        entries: List[Tuple[str, str]],
        matcher,
        target_index,
    ) -> None:
        self.entries = entries
        self._matcher = matcher
        self._target_index = target_index

    def match_source(self, text: str) -> List[int]:
        if not text:
            return []
        if self._matcher is None:
            return self._target_index.match_source(text)
        hits = self._matcher.find(
            text,
            allow_overlapping=True,
            enforce_case_sensitive=True,
        )
        matched_indices: List[int] = []
        seen: Set[int] = set()
        for hit in hits:
            idx = hit.get("_enforcer_index")
            if idx is not None and idx not in seen:
                seen.add(idx)
                matched_indices.append(idx)
        matched_indices.sort()
        return matched_indices

    def prepare_target(self, text: str):
        return self._target_index.prepare_target(text)

    def target_contains(self, prepared, term_idx: int) -> bool:
        return self._target_index.target_contains(prepared, term_idx)


def build_glossary_matcher_index(
    terms: Sequence[Dict],
    target_lang: str = "Greek",
    *,
    normalization: bool = True,
    stemming: bool = True,
    vocab: Optional[Set[str]] = None,
) -> Tuple[List[Tuple[str, str, bool]], Optional[_SharedGlossaryIndex]]:
    """Filter active glossary entries via ``glossary_judgment`` and build a shared index.

    Aligns ``case_sensitive`` default to ``False`` (matching ``qc_funnel._build_glossary_index``)
    and skips ambiguous everyday words unless ``case_sensitive=True``.
    """
    if not terms:
        return [], None

    from utils.glossary_judgment import COMMON_WORDS, Matcher, is_ambiguous
    from utils.text_normalize import GlossaryTermIndex

    effective_vocab = COMMON_WORDS if vocab is None else vocab
    active_entries: List[Tuple[str, str, bool]] = []
    index_entries: List[Tuple[str, str]] = []
    case_sensitive_flags: List[bool] = []
    matcher_terms: List[Dict] = []

    for term_def in terms:
        if not isinstance(term_def, dict):
            continue
        src_term = (term_def.get("term") or "").strip()
        tgt_term = (term_def.get("translation") or "").strip()
        keep_original = bool(term_def.get("keep_original", False))
        sense = (term_def.get("sense") or "").strip()
        if keep_original or sense or not src_term or not tgt_term:
            continue

        case_sensitive = bool(term_def.get("case_sensitive", False))
        if not case_sensitive and is_ambiguous(term_def, effective_vocab):
            continue

        idx = len(index_entries)
        active_entries.append((src_term, tgt_term, case_sensitive))
        index_entries.append((src_term, tgt_term))
        case_sensitive_flags.append(case_sensitive)
        matcher_terms.append({
            "term": src_term,
            "translation": tgt_term,
            "case_sensitive": case_sensitive,
            "_enforcer_index": idx,
        })

    if not index_entries:
        return [], None

    target_index = GlossaryTermIndex(
        index_entries,
        source_lang="English",
        target_lang=target_lang,
        normalization=normalization,
        stemming=stemming,
        case_sensitive=case_sensitive_flags,
    )
    matcher = Matcher(matcher_terms, effective_vocab) if normalization else None
    return active_entries, _SharedGlossaryIndex(index_entries, matcher, target_index)


def enforce_glossary(
    translated_lines: List[str],
    glossary: Dict,
    source_lines: List[str],
    target_lang: str = "Greek",
    vocab: Optional[Set[str]] = None,
) -> Tuple[List[str], int]:
    """Apply glossary consistency corrections to translated subtitle lines non-destructively.

    For each active glossary term (where keep_original=False and not filtered as an
    ambiguous everyday word by ``glossary_judgment``), checks if:
    1. The source line contains the original term
    2. The translated line does NOT contain the expected translation (even inflected)

    If both conditions are true:
    - Searches all visible dialogue segments for leaked source occurrences (preserving
      HTML/ASS markup).
    - For Greek targets, applies the strict allow-list in ``_is_destructive_in_greek``:
      replaces ONLY whole-cue matches, indeclinable targets, or matches immediately
      preceded by a Greek definite article proving the matching case. Everything else
      is left untouched for ``qc_funnel`` to flag for inflected repair.

    Args:
        translated_lines: List of translated subtitle strings.
        glossary: Project glossary dict with {"terms": [...]} structure.
        source_lines: Original (pre-translation) subtitle strings for reference.
        target_lang: Target language for morphology checks.
        vocab: Optional project vocabulary set for everyday-word filtering.

    Returns:
        Tuple of (corrected_lines, correction_count)
    """
    terms = glossary.get("terms", []) if glossary else []
    if not terms:
        return translated_lines, 0

    from utils import storage

    config = storage.load_global_config()
    morphology_normalization = config.get("morphology_normalization", True)
    morphology_stemming = config.get("morphology_stemming", True)

    active_entries, term_index = build_glossary_matcher_index(
        terms,
        target_lang=target_lang,
        normalization=morphology_normalization,
        stemming=morphology_stemming,
        vocab=vocab,
    )
    if not active_entries or term_index is None:
        return translated_lines, 0

    active_terms = [
        (
            term,
            translation,
            re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", flags=0 if cs else re.IGNORECASE),
        )
        for term, translation, cs in active_entries
    ]

    lines = list(translated_lines)
    correction_count = 0
    is_greek_target = to_code(target_lang) == "el"

    for i, (src_line, trans_line) in enumerate(zip(source_lines, lines)):
        if not src_line or not trans_line:
            continue

        matched_indices = term_index.match_source(src_line)
        if not matched_indices:
            continue

        segments = _segment_subtitle_line(trans_line)
        prepared_target = None
        for term_idx in matched_indices:
            if prepared_target is None:
                prepared_target = term_index.prepare_target(trans_line)

            # Check: does the translated line already contain the expected translation (including inflections)?
            if term_index.target_contains(prepared_target, term_idx):
                continue

            _, translation, pattern = active_terms[term_idx]
            seg_visible = [
                (" " if seg_text in _ASS_ESCAPE_TOKENS else "") if is_markup else seg_text
                for seg_text, is_markup in segments
            ]

            # Violation detected — search and replace all safe leaks across visible dialogue segments
            visible_prefix_parts: List[str] = []
            term_replacements = 0
            for seg_idx, (seg_text, is_markup) in enumerate(segments):
                if is_markup:
                    if seg_text in _ASS_ESCAPE_TOKENS:
                        visible_prefix_parts.append(" ")
                    continue

                out_parts: List[str] = []
                last_end = 0
                seg_replacements = 0
                for match in pattern.finditer(seg_text):
                    out_parts.append(seg_text[last_end:match.start()])
                    # In Greek, allow auto-replacement only on strict allow-list contexts
                    if is_greek_target:
                        vis_before = "".join(visible_prefix_parts) + "".join(out_parts)
                        vis_after = seg_text[match.end():] + "".join(seg_visible[seg_idx + 1:])
                        cur_visible = vis_before + match.group(0) + vis_after
                        m_start = len(vis_before)
                        m_end = m_start + len(match.group(0))
                        if _is_destructive_in_greek(cur_visible, m_start, translation, match_end=m_end):
                            out_parts.append(match.group(0))
                            last_end = match.end()
                            continue

                    out_parts.append(translation)
                    seg_replacements += 1
                    last_end = match.end()

                if last_end == 0:
                    visible_prefix_parts.append(seg_text)
                    continue

                out_parts.append(seg_text[last_end:])
                new_seg_text = "".join(out_parts)
                visible_prefix_parts.append(new_seg_text)
                if seg_replacements > 0:
                    segments[seg_idx] = (new_seg_text, False)
                    seg_visible[seg_idx] = new_seg_text
                    term_replacements += seg_replacements

            if term_replacements > 0:
                trans_line = "".join(text for text, _ in segments)
                lines[i] = trans_line
                correction_count += term_replacements
                # Invalidate cached target tokens/stems so later terms see updated text
                prepared_target = None

    return lines, correction_count


def detect_glossary_violations(
    source_lines: List[str],
    translated_lines: List[str],
    glossary: Dict,
    target_lang: str = "Greek",
    vocab: Optional[Set[str]] = None,
) -> List[Dict]:
    """Non-destructively inspect and return structured glossary violations.

    Returns a list of dicts:
    [{"index": line_idx, "term": src_term, "expected": tgt_term, "source_line": src, "translated_line": tgt}]
    """
    violations = []
    terms = glossary.get("terms", []) if glossary else []
    if not terms:
        return violations

    from utils import storage

    config = storage.load_global_config()
    morphology_normalization = config.get("morphology_normalization", True)
    morphology_stemming = config.get("morphology_stemming", True)

    active_entries, term_index = build_glossary_matcher_index(
        terms,
        target_lang=target_lang,
        normalization=morphology_normalization,
        stemming=morphology_stemming,
        vocab=vocab,
    )
    if not active_entries or term_index is None:
        return violations

    # Bucket violations by term index to preserve exact (term_idx, line_idx) ordering
    violations_by_term: List[List[Dict]] = [[] for _ in range(len(active_entries))]

    for i, (src_line, trans_line) in enumerate(zip(source_lines, translated_lines)):
        if not src_line or not trans_line:
            continue

        matched_indices = term_index.match_source(src_line)
        if not matched_indices:
            continue

        prepared_target = term_index.prepare_target(trans_line)
        for term_idx in matched_indices:
            if term_index.target_contains(prepared_target, term_idx):
                continue
            src_term, tgt_term, _ = active_entries[term_idx]
            violations_by_term[term_idx].append({
                "index": i,
                "term": src_term,
                "expected": tgt_term,
                "source_line": src_line,
                "translated_line": trans_line,
            })

    for bucket in violations_by_term:
        violations.extend(bucket)

    return violations
