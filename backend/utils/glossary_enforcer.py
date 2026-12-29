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
from typing import Dict, List, Tuple

from utils.language_codes import to_code


_OBLIQUE_GREEK_MARKERS = {
    # Masculine oblique
    "τον", "του", "στον", "στου", "εναν", "ενος",
    # Feminine oblique
    "τη", "την", "τησ", "στη", "στην", "στησ", "μιασ",
    # Plural oblique
    "των", "τουσ", "τισ", "στων", "στουσ", "στισ",
}

_GOVERNING_PREPOSITIONS = {
    "απο", "για", "με", "σε", "προσ", "χωρισ", "διπλα", "κατα", "μετα", "αντι", "περι"
}

# Immutable subtitle markup tokens: HTML tags (<i>, <font color="red">, </font>),
# ASS override blocks ({\i1}, {\move(10,20,30,40)}), and ASS escapes (\N, \n, \h).
_MARKUP_TOKEN_RE = re.compile(r"</?[a-zA-Z][^>]*>|\{\\[^}]*\}|\\[Nnh]")
_ASS_ESCAPE_TOKENS = frozenset(("\\N", "\\n", "\\h"))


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


def _is_declinable_greek_term(lemma: str) -> bool:
    """Check if a Greek lemma inflects across grammatical cases."""
    if not lemma:
        return False
    from utils.text_normalize import strip_accents_and_normalize
    norm = strip_accents_and_normalize(lemma.strip()).lower().replace('ς', 'σ')
    declinable_endings = ("οσ", "ησ", "ασ", "υσ", "α", "η", "μα", "σιμο", "ιμο")
    return any(norm.endswith(end) for end in declinable_endings)


def _is_destructive_in_greek(trans_line: str, match_start: int, lemma: str) -> bool:
    """Detect if substituting the raw nominative lemma into trans_line would break Greek syntax.
    
    If the match is in an oblique case context (e.g. after 'τον', 'του', 'της', 'στον', etc.)
    and the lemma is declinable, injecting the uninflected nominative is destructive.
    """
    if not _is_declinable_greek_term(lemma):
        return False

    prefix = _visible_text(trans_line[:match_start]).strip()
    if not prefix:
        return False

    from utils.text_normalize import strip_accents_and_normalize
    norm_prefix = strip_accents_and_normalize(prefix).lower().replace('ς', 'σ')
    words_before = re.findall(r'\b\w+\b', norm_prefix)
    if not words_before:
        return False

    last_word = words_before[-1]
    if last_word in _OBLIQUE_GREEK_MARKERS:
        return True

    if len(words_before) >= 2:
        second_last = words_before[-2]
        if second_last in _GOVERNING_PREPOSITIONS and last_word in ("τον", "του", "τη", "την", "τησ", "το", "τα", "τουσ", "τισ", "των"):
            return True

    return False


def enforce_glossary(
    translated_lines: List[str],
    glossary: Dict,
    source_lines: List[str],
    target_lang: str = "Greek",
) -> Tuple[List[str], int]:
    """Apply glossary consistency corrections to translated subtitle lines non-destructively.

    For each active glossary term (where keep_original=False), checks if:
    1. The source line contains the original term
    2. The translated line does NOT contain the expected translation (even inflected)

    If both conditions are true:
    - If the raw term leaked into translated_lines, checks whether replacement is safe.
    - If the leaked term is in an inflected oblique context in Greek (e.g. 'τον Peter'),
      avoids destructive raw nominative replacement ('τον Πέτρος') and leaves the line
      to be repaired with correct case declension in the QC repair pass.
    - If safe (nominative / indeclinable), replaces the leak with exact word boundaries.

    Args:
        translated_lines: List of translated subtitle strings.
        glossary: Project glossary dict with {"terms": [...]} structure.
        source_lines: Original (pre-translation) subtitle strings for reference.
        target_lang: Target language for morphology checks.

    Returns:
        Tuple of (corrected_lines, correction_count)
    """
    terms = glossary.get("terms", []) if glossary else []
    if not terms:
        return translated_lines, 0

    from utils import storage
    from utils.text_normalize import GlossaryTermIndex

    config = storage.load_global_config()
    morphology_normalization = config.get("morphology_normalization", True)
    morphology_stemming = config.get("morphology_stemming", True)

    active_terms = []
    index_entries = []
    case_sensitive_flags = []
    for term_def in terms:
        term = term_def.get("term", "")
        translation = term_def.get("translation", "")
        keep_original = term_def.get("keep_original", False)
        case_sensitive = bool(term_def.get("case_sensitive", True))
        sense = (term_def.get("sense") or "").strip()

        # Skip terms that shouldn't be translated, are sense-scoped, or have no translation
        if keep_original or sense or not term or not translation:
            continue

        # Build word-boundary regex for safe replacement
        flags = 0 if case_sensitive else re.IGNORECASE
        pattern = re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", flags=flags)
        active_terms.append((term, translation, pattern))
        index_entries.append((term, translation))
        case_sensitive_flags.append(case_sensitive)

    if not active_terms:
        return translated_lines, 0

    term_index = GlossaryTermIndex(
        index_entries,
        source_lang="English",
        target_lang=target_lang,
        normalization=morphology_normalization,
        stemming=morphology_stemming,
        case_sensitive=case_sensitive_flags,
    )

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
                    # In Greek, avoid destructive raw nominative replacement in oblique inflected clauses
                    if is_greek_target:
                        visible_prefix = "".join(visible_prefix_parts) + "".join(out_parts)
                        if _is_destructive_in_greek(visible_prefix, len(visible_prefix), translation):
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
    from utils.text_normalize import GlossaryTermIndex

    config = storage.load_global_config()
    morphology_normalization = config.get("morphology_normalization", True)
    morphology_stemming = config.get("morphology_stemming", True)

    active_entries = []
    case_sensitive_flags = []
    for term_def in terms:
        src_term = term_def.get("term", "")
        tgt_term = term_def.get("translation", "")
        keep_original = term_def.get("keep_original", False)
        sense = (term_def.get("sense") or "").strip()

        if keep_original or sense or not src_term or not tgt_term:
            continue
        active_entries.append((src_term, tgt_term))
        case_sensitive_flags.append(bool(term_def.get("case_sensitive", False)))

    if not active_entries:
        return violations

    term_index = GlossaryTermIndex(
        active_entries,
        source_lang="English",
        target_lang=target_lang,
        normalization=morphology_normalization,
        stemming=morphology_stemming,
        case_sensitive=case_sensitive_flags,
    )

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
            src_term, tgt_term = active_entries[term_idx]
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
