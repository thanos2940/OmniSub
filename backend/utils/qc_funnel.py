"""
QC funnel (v2 plan, D6) — quality control ordered by cost.

1. Deterministic validators (zero tokens) scan the translated episode and produce
   repair tickets: inline formatting tags dropped/added, suspicious Latin ratio in a
   non-Latin target (untranslated lines), empty translations for non-empty sources.
2. One **batched repair call** per episode (role="repair", thinking off) fixes all
   ticketed lines together — never one call per line.
3. Anything the repair pass can't fix stays flagged ``needs_review`` for the human.

The deterministic glossary enforcer (utils.glossary_enforcer) runs separately before
this, and conformance/condensation keep their existing passes; this module covers the
validators that previously existed only as ideas.
"""

import logging
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from utils import script_guard
from utils.cue_breaks import BREAK_NOTE, BREAK_TOKEN, escape_cue_breaks, restore_cue_breaks
from utils.language_profiles import get_profile, is_likely_english
from utils.text_normalize import greek_question_marks
from utils.translation_lookup import get_entry_translation, set_entry_translation

logger = logging.getLogger(__name__)

# Inline tags worth preserving verbatim: HTML-ish (<i>, <b>, <font …>) and ASS ({\an8…}).
_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>|\{\\[^}]*\}")
# Case-sensitive ASS line/space escapes (\N, \n, \h) that are markup, not Latin letters.
_ASS_ESCAPE_RE = re.compile(r"\\[Nnh]")

# Sentence-final punctuation across the scripts we target. ';' is the Greek question
# mark; the CJK/Arabic marks let a complete line read as "terminated".
_TERMINAL_CHARS = ".!?…;。！？؟"
_TRAILING_TRIM = "\"'»”’)]）」』 \t\r\n"

# Whole-clause patterns matching wrong-script review notes emitted by script_guard
# and script_repair_service so selective clearing only removes script-related flags.
FOREIGN_SCRIPT_NOTE_PATTERNS: Tuple[str, ...] = (
    r"Wrong-script characters in translation",
    r"contains characters from the wrong writing system \([^)]*\);\s*rewrite the line using only the target language's alphabet",
    r"the word '[^']*' mixes alphabets \(Latin letters inside a target-language word\);\s*write it entirely in the target alphabet",
)

# Every issue ``validate_line`` can report, as a whole clause. A line that gets a new translation loses the
# notes an earlier check left about the old one.
VALIDATOR_NOTE_PATTERNS: Tuple[str, ...] = FOREIGN_SCRIPT_NOTE_PATTERNS + (
    r"inline formatting tags were changed; copy the source tags verbatim around the translated text",
    r"line appears untranslated \([^)]*\)",
    r"translation appears truncated — it is much shorter than the source and stops mid-sentence; "
    r"translate the entire source line in full",
    r"(?:missing|untranslated) glossary term '.+?' (?:still present )?-> render (?:every occurrence )?as '.+?' "
    r"\(inflect case/article naturally for [^)]*\)",
)

# English words that are a whole line on their own, besides ``glossary_judgment.COMMON_WORDS``.
_ONE_WORD_ENGLISH = frozenset({
    "actually", "agreed", "amazing", "anyway", "attack", "awesome", "bye", "careful", "certainly", "congratulations",
    "damn", "enemies", "exactly", "excellent", "farewell", "finally", "finished", "goodbye", "greetings", "hello",
    "hurry", "idiot", "impossible", "incredible", "indeed", "interesting", "liar", "naturally", "nonsense",
    "nope", "obviously", "okay", "perfect", "ready", "retreat", "ridiculous", "seriously", "silence", "sorry",
    "stupid", "surely", "thanks", "understood", "welcome", "whatever", "wonderful", "yeah", "yep",
})
# Everyday words that are also people's names: a line of just that word may be somebody being called.
_NAME_HOMOGRAPHS = frozenset({
    "bill", "faith", "frank", "gene", "grace", "guy", "hope", "jack", "joy", "king", "mark", "may", "rich", "rose",
    "will", "young",
})
# Words other languages write the same way; a line made of nothing else is no English copy ("No, no.").
_SHARED_LATIN_WORDS = frozenset({
    "a", "ah", "alarm", "bar", "bravo", "doctor", "eh", "ha", "hey", "hm", "hmm", "hotel", "la", "no", "oh", "ok",
    "okay", "radio", "taxi", "uh", "video",
})
_LETTER_WORD_RE = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*")


def _is_greek_code(target_lang_code: Optional[str]) -> bool:
    raw = (target_lang_code or "").strip().lower()
    if not raw:
        return False
    profile = get_profile(raw)
    if profile is not None:
        return profile.iso639_1 == "el"
    return raw == "grk"


def normalize_post_repair_text(text: str, target_lang_code: str) -> str:
    """Scrub confusables/invisible artifacts and normalize target-language punctuation before validation."""
    if not text:
        return text
    text, _ = script_guard.normalize_confusables(text, target_lang_code)
    if _is_greek_code(target_lang_code):
        text = greek_question_marks(text)
    return text


def _kept_term_patterns(term: str) -> Tuple[re.Pattern, re.Pattern]:
    """Patterns that find a kept term as whole words in a source line and in its translation. Kana, an Arabic
    prefix or a Greek ending may touch the term in a translation: there only a Latin letter or a digit makes it
    part of a longer word."""
    body = r"\s+".join(re.escape(word) for word in term.split()).replace("'", "['’]")
    latin = r"[0-9A-Za-z\u00C0-\u024F_]"
    return (re.compile(rf"(?<!\w){body}(?!\w)", re.IGNORECASE),
            re.compile(rf"(?<!{latin}){body}(?!{latin})", re.IGNORECASE))


def _mostly_latin(visible_orig: str, visible_trans: str, glossary_index) -> bool:
    """More than 60% Latin letters, not counting the terms the glossary leaves in the source's spelling."""
    if _latin_ratio(visible_trans) <= 0.6:
        return False
    if not getattr(glossary_index, "kept_terms", ()):
        return True
    return _latin_ratio(glossary_index.strip_kept_terms(visible_orig, visible_trans)) > 0.6


class _QCGlossaryIndex:
    """Combines glossary_judgment.Matcher for source-side matching with
    GlossaryTermIndex for target-side normalization and Greek stemming."""

    def __init__(
        self,
        entries: List[Tuple[str, str]],
        matcher,
        target_index,
        source_leak_patterns: Optional[List[Optional[re.Pattern]]] = None,
        kept_terms: Iterable[str] = (),
    ) -> None:
        # Terms the glossary leaves in the source's spelling, casefolded: their Latin letters are right.
        self.kept_terms = frozenset(kept_terms)
        self._kept_patterns: Optional[List[Tuple[re.Pattern, re.Pattern]]] = None
        self.entries = entries
        self._matcher = matcher
        self._target_index = target_index
        self._source_leak_patterns = source_leak_patterns or []

    def match_source(self, text: str) -> List[int]:
        """Return glossary entry indices whose source term appears in ``text``, in glossary order."""
        if not text:
            return []
        hits = self._matcher.find(
            text,
            allow_overlapping=True,
            enforce_case_sensitive=True,
        )
        matched_indices: List[int] = []
        seen: Set[int] = set()
        for hit in hits:
            idx = hit.get("_qc_index")
            if idx is not None and idx not in seen:
                seen.add(idx)
                matched_indices.append(idx)
        matched_indices.sort()
        return matched_indices

    def strip_kept_terms(self, visible_orig: str, visible_trans: str) -> str:
        """``visible_trans`` without the kept terms that ``visible_orig`` has, the longest first."""
        if self._kept_patterns is None:
            self._kept_patterns = [_kept_term_patterns(term)
                                   for term in sorted(self.kept_terms, key=lambda t: (-len(t), t))]
        for in_source, in_target in self._kept_patterns:
            if in_source.search(visible_orig):
                visible_trans = in_target.sub(" ", visible_trans)
        return visible_trans

    def prepare_target(self, text: str):
        return self._target_index.prepare_target(text)

    def target_contains(self, prepared, term_idx: int) -> bool:
        return self._target_index.target_contains(prepared, term_idx)

    def has_leaked_source(self, visible_text: str, term_idx: int) -> bool:
        """Return True if ``visible_text`` still contains an untranslated leaked source term."""
        if not visible_text or term_idx >= len(self._source_leak_patterns):
            return False
        pattern = self._source_leak_patterns[term_idx]
        return bool(pattern is not None and pattern.search(visible_text))


def _build_glossary_index(
    glossary: Optional[Dict],
    target_lang_name: str,
    vocab: Optional[Set[str]] = None,
):
    """Build (glossary_entries, _QCGlossaryIndex) once for a glossary dict."""
    glossary_entries: List[Tuple[str, str]] = []
    matcher_terms: List[Dict] = []
    source_leak_patterns: List[Optional[re.Pattern]] = []
    kept_terms: Set[str] = set()
    glossary_index = None
    if glossary and glossary.get("terms"):
        from utils.glossary_judgment import COMMON_WORDS, Matcher, is_ambiguous
        from utils.text_normalize import GlossaryTermIndex

        effective_vocab = COMMON_WORDS if vocab is None else vocab
        for term_def in glossary.get("terms", []):
            if not isinstance(term_def, dict):
                continue
            src_term = (term_def.get("term") or "").strip()
            tgt_term = (term_def.get("translation") or "").strip()
            keep_orig = bool(term_def.get("keep_original", False))
            sense = (term_def.get("sense") or "").strip()
            if src_term and (keep_orig or src_term.casefold() == tgt_term.casefold()):
                kept_terms.add(" ".join(src_term.split()).casefold())
            if keep_orig or sense or not src_term or not tgt_term:
                continue
            case_sensitive = bool(term_def.get("case_sensitive", False))
            if not case_sensitive and is_ambiguous(term_def, effective_vocab):
                continue
            idx = len(glossary_entries)
            glossary_entries.append((src_term, tgt_term))
            matcher_terms.append({
                "term": src_term,
                "translation": tgt_term,
                "case_sensitive": case_sensitive,
                "_qc_index": idx,
            })
            flags = 0 if case_sensitive else re.IGNORECASE
            leak_pattern = re.compile(rf"(?<!\w){re.escape(src_term)}(?!\w)", flags=flags)
            # Skip leaked-source checks when the expected translation itself contains the source term.
            source_leak_patterns.append(
                None if leak_pattern.search(_strip_tags(tgt_term)) else leak_pattern
            )
        if glossary_entries:
            matcher = Matcher(matcher_terms, effective_vocab)
            target_index = GlossaryTermIndex(
                glossary_entries,
                source_lang="English",
                target_lang=target_lang_name,
                normalization=True,
                stemming=True,
            )
            glossary_index = _QCGlossaryIndex(
                glossary_entries,
                matcher,
                target_index,
                source_leak_patterns=source_leak_patterns,
                kept_terms=kept_terms,
            )
        elif kept_terms:   # nothing to check the rendering of, but these lines may stay as they are
            glossary_index = _QCGlossaryIndex([], None, None, kept_terms=kept_terms)
    return glossary_entries, glossary_index


def _strip_tags(text: str) -> str:
    """Remove inline HTML/ASS override tags, replace ASS escapes with spaces, and trim."""
    if not text:
        return ""
    cleaned = _TAG_RE.sub("", text)
    return _ASS_ESCAPE_RE.sub(" ", cleaned).strip()


def _is_common_english(word: str) -> bool:
    from utils.glossary_judgment import COMMON_WORDS
    word = word.lower().replace("’", "'")
    return word in COMMON_WORDS or word in _ONE_WORD_ENGLISH


def _one_word_left_in_english(source: str, translated: str, profile, kept_terms: Iterable[str]) -> bool:
    """A one-word English line ("Wait.", "Really?") with no letter of a non-Latin target's script in its
    translation. Only everyday English words count: a name, an acronym, a sound or a term the glossary keeps
    may well stay in Latin letters."""
    words = _LETTER_WORD_RE.findall(source)
    if len(words) != 1 or len(source.split()) != 1 or any(ch.isdigit() for ch in source):
        return False
    word = words[0]
    if word.lower() in _NAME_HOMOGRAPHS or word.casefold() in kept_terms or not _is_common_english(word):
        return False
    if word.isupper() and not source.rstrip("\"'»”’)").endswith(("!", "?", ".", "…")):
        return False   # "US", "IT": an acronym rather than a shout
    letters = [script_guard.script_of(ch) for ch in translated if ch.isalpha()]
    return "LATIN" in letters and not any(script in profile.scripts for script in letters)


def _verbatim_english_copy(source: str, translated: str, kept_terms: Iterable[str]) -> bool:
    """The source line again as its own "translation" into another Latin-script language. Two words or more:
    a single one may be a name or a cognate. A line of names, kept terms and words both languages share is
    no copy."""
    src = " ".join(source.split()).casefold()
    if src != " ".join(translated.split()).casefold() or src.strip(" .!?…,") in kept_terms:
        return False
    words = _LETTER_WORD_RE.findall(source)
    if len(words) < 2:
        return False
    return any(
        (word[0].islower() or (_is_common_english(word) and word.lower() not in _NAME_HOMOGRAPHS))
        and word.lower() not in _SHARED_LATIN_WORDS and word.casefold() not in kept_terms
        for word in words
    )


def _latin_ratio(text: str) -> float:
    visible = _strip_tags(text)
    cleaned = re.sub(r"[0-9\s\W]", "", visible, flags=re.UNICODE)
    if not cleaned:
        return 0.0
    latin = sum(1 for c in cleaned if "A" <= c <= "Z" or "a" <= c <= "z")
    return latin / len(cleaned)


def _ends_terminal(text: str) -> bool:
    """True if the text ends in sentence-final punctuation (ignoring trailing
    quotes/brackets/whitespace) — i.e. it reads as a complete utterance."""
    t = _strip_tags(text).rstrip(_TRAILING_TRIM)
    return bool(t) and t[-1] in _TERMINAL_CHARS


def _script_issues(original: str, translated: str, target_lang_code: str) -> List[str]:
    """Wrong-writing-system issues for this line (never raises)."""
    try:
        from utils.script_guard import foreign_issues
        return foreign_issues(original, translated, target_lang_code)
    except Exception as e:
        logger.warning(f"Script guard failed (non-critical): {e}")
        return []


def _looks_truncated(original: str, translated: str, target_lang_code: str) -> bool:
    """Detect the 'half-translated long line' symptom.

    When the whole-episode model splits a long cue across two JSON entries and
    renumbers the rest, the original cue keeps only its first clause: a long,
    self-contained source ends up as a target that is far shorter AND stops
    mid-clause. We require all three signals so it stays conservative:

    * the source is long enough that truncation is meaningful (>=60 chars),
    * the source is a complete utterance (ends in terminal punctuation) but the
      target is not (a complete translation almost always mirrors the source's
      terminal punctuation), and
    * the target is far shorter than the source warrants.

    Skipped for compact scripts where char count is not a reliable length proxy.
    """
    profile = get_profile(target_lang_code)
    if profile and profile.compact:
        return False
    orig_visible = _strip_tags(original)
    trans_visible = _strip_tags(translated)
    if len(orig_visible) < 60:
        return False
    if not _ends_terminal(orig_visible) or _ends_terminal(trans_visible):
        return False
    return len(trans_visible) < 0.6 * len(orig_visible)


def validate_line(
    original: str,
    translated: str,
    target_lang_code: str,
    glossary: Optional[Dict] = None,
    *,
    vocab: Optional[Set[str]] = None,
    _glossary_entries: Optional[List[Tuple[str, str]]] = None,
    _glossary_index=None,
) -> List[str]:
    """Run all deterministic per-line checks on a single (original, translated) pair.

    Returns a list of issue descriptions (empty when the line passes all checks).
    """
    orig = (original or "").strip()
    trans = (translated or "").strip()
    if not orig or not trans:
        return []

    profile = get_profile(target_lang_code)
    check_latin = profile is not None and "LATIN" not in profile.scripts
    is_english_target = profile is not None and profile.iso639_1 == "en"
    is_latin_target = profile is not None and not check_latin and not is_english_target
    target_lang_name = "Greek" if _is_greek_code(target_lang_code) else target_lang_code

    glossary_entries = _glossary_entries
    glossary_index = _glossary_index
    if glossary_index is None and glossary and glossary.get("terms"):
        glossary_entries, glossary_index = _build_glossary_index(glossary, target_lang_name, vocab=vocab)

    issues: List[str] = []

    # Inline tag preservation: same multiset of tags in source and target.
    src_tags = sorted(_TAG_RE.findall(orig))
    tgt_tags = sorted(_TAG_RE.findall(trans))
    if src_tags != tgt_tags:
        issues.append("inline formatting tags were changed; copy the source tags verbatim around the translated text")

    # Untranslated detection for non-Latin targets, or multi-word English in Latin targets.
    kept_terms = getattr(glossary_index, "kept_terms", ())
    visible_orig, visible_trans = _strip_tags(orig), _strip_tags(trans)
    if check_latin and len(visible_orig.split()) >= 2 and _mostly_latin(visible_orig, visible_trans, glossary_index):
        issues.append("line appears untranslated (mostly Latin characters)")
    elif check_latin and _one_word_left_in_english(visible_orig, visible_trans, profile, kept_terms):
        issues.append("line appears untranslated (mostly Latin characters)")
    elif is_latin_target and (is_likely_english(visible_trans)
                              or _verbatim_english_copy(visible_orig, visible_trans, kept_terms)):
        issues.append("line appears untranslated (English text in target language)")

    # Wrong writing system: a stray Hebrew/Arabic/CJK character or a
    # transliteration fragment spliced into a target-language word. The
    # unambiguous visual-twin cases were already repaired for free by the
    # script-guard scrub, so whatever reaches here genuinely needs the source.
    issues.extend(_script_issues(orig, trans, target_lang_code))

    # Half-translated long line: a complete source rendered as a short
    # fragment that stops mid-clause (whole-episode split/shift bug).
    if _looks_truncated(orig, trans, target_lang_code):
        issues.append(
            "translation appears truncated — it is much shorter than the source and "
            "stops mid-sentence; translate the entire source line in full"
        )

    # Zero-token morphology-aware glossary validation
    if glossary_index is not None and glossary_entries:
        matched_indices = glossary_index.match_source(orig)
        if matched_indices:
            prepared_tgt = glossary_index.prepare_target(trans)
            visible_tgt = _strip_tags(trans)
            for term_idx in matched_indices:
                src_term, tgt_term = glossary_entries[term_idx]
                if not glossary_index.target_contains(prepared_tgt, term_idx):
                    issues.append(
                        f"missing glossary term '{src_term}' -> render as '{tgt_term}' "
                        f"(inflect case/article naturally for {target_lang_name} syntax)"
                    )
                elif glossary_index.has_leaked_source(visible_tgt, term_idx):
                    issues.append(
                        f"untranslated glossary term '{src_term}' still present -> render every occurrence as '{tgt_term}' "
                        f"(inflect case/article naturally for {target_lang_name} syntax)"
                    )

    return issues


def _issue_key(issue: str) -> str:
    # The wrong-script note samples the characters it found: a different sample is the same failure.
    return re.sub(r"\([^)]*\)", "", issue) if issue.startswith("contains characters") else issue


def new_validator_issues(original: str, before: str, after: str, target_lang_code: str, **validate_kwargs) -> List[str]:
    """What ``validate_line`` finds in ``after`` that it did not already find in ``before``.

    Both are normalized first, so an artifact the script guard repairs for free is not held against either.
    """
    known = {_issue_key(issue) for issue in validate_line(
        original, normalize_post_repair_text(before or "", target_lang_code), target_lang_code, **validate_kwargs)}
    return [issue for issue in validate_line(
        original, normalize_post_repair_text(after or "", target_lang_code), target_lang_code, **validate_kwargs)
        if _issue_key(issue) not in known]


def build_validation_kwargs(glossary: Optional[Dict], target_lang_code: str,
                            vocab: Optional[Set[str]] = None) -> Dict[str, Any]:
    """The glossary index as ``validate_line`` keyword arguments: built once, reused for every line."""
    target_lang_name = "Greek" if _is_greek_code(target_lang_code) else target_lang_code
    entries, index = _build_glossary_index(glossary, target_lang_name, vocab=vocab)
    return {"_glossary_entries": entries, "_glossary_index": index}


def issue_severity(issue: str) -> int:
    """0: another line's text or no translation at all; 1: broken tags or wrong alphabet; 2: cut short;
    3: glossary wording and the rest."""
    issue = issue or ""
    if "untranslated (" in issue or "translation missing" in issue or "mis-aligned" in issue:
        return 0
    if "formatting tags" in issue or "writing system" in issue or "mixes alphabets" in issue:
        return 1
    if "truncated" in issue:
        return 2
    return 3


def _strip_clause_from_segment(segment: str, pattern: str) -> str:
    """Remove whole semicolon-delimited clauses matching ``pattern`` from ``segment``."""
    regex = re.compile(rf"(?:^|;\s*)(?:{pattern})(?=\s*;|$)")
    cleaned = regex.sub("", segment)
    cleaned = re.sub(r"^\s*;\s*|\s*;\s*$", "", cleaned)
    cleaned = re.sub(r"\s*;\s*;\s*", "; ", cleaned)
    return cleaned.strip()


def _segment_contains_clause(segment: str, clause: str) -> bool:
    regex = re.compile(rf"(?:^|;\s*){re.escape(clause)}(?=\s*;|$)")
    return bool(regex.search(segment))


def reconcile_review_flags(
    row: Dict,
    resolved_issues: Optional[Iterable[str]] = None,
    residual_issues: Optional[Iterable[str]] = None,
    resolved_patterns: Optional[Iterable[str]] = None,
) -> bool:
    """Selectively reconcile ``needs_review`` and ``review_issues`` on ``row`` in place.

    Parses existing ``review_issues`` joined with ``" | "`` or legacy ``"; "`` without
    corrupting intact clauses that contain internal semicolons (e.g. ``Conformance: a; b``).
    Removes only clauses matching ``resolved_issues`` or ``resolved_patterns``, merges any
    ``residual_issues`` without duplicates, and pops ``needs_review`` / ``review_issues``
    only when zero issues remain.

    Returns True if the row remains flagged ``needs_review``, False if cleared.
    """
    raw_existing = row.get("review_issues")
    if isinstance(raw_existing, list):
        raw_segments = [str(item).strip() for item in raw_existing if str(item).strip()]
    elif isinstance(raw_existing, str) and raw_existing.strip():
        raw_segments = [seg.strip() for seg in raw_existing.split(" | ") if seg.strip()]
    else:
        raw_segments = []

    exact_clauses = sorted(
        {c.strip() for c in (resolved_issues or []) if c and c.strip()},
        key=len,
        reverse=True,
    )
    removal_patterns = [re.escape(c) for c in exact_clauses]
    if resolved_patterns:
        removal_patterns.extend(p for p in resolved_patterns if p)

    kept_segments: List[str] = []
    for seg in raw_segments:
        cleaned = seg
        for pattern in removal_patterns:
            cleaned = _strip_clause_from_segment(cleaned, pattern)
            if not cleaned:
                break
        if cleaned and cleaned not in kept_segments:
            kept_segments.append(cleaned)

    for res in (residual_issues or []):
        clause = (res or "").strip()
        if not clause:
            continue
        if not any(_segment_contains_clause(seg, clause) for seg in kept_segments):
            kept_segments.append(clause)

    if kept_segments:
        row["needs_review"] = True
        row["review_issues"] = " | ".join(kept_segments)
        return True

    row.pop("needs_review", None)
    row.pop("review_issues", None)
    return False


def validate_lines(
    parsed_srt: List[Dict],
    target_lang_code: str,
    max_tickets: int = 40,
    glossary: Optional[Dict] = None,
    vocab: Optional[Set[str]] = None,
    primary_code: Optional[str] = None,
    translate_lyrics: bool = True,
    skip_indices: Optional[Iterable[int]] = None,
    overflow: Optional[List[Dict]] = None,
) -> List[Dict]:
    """Scan translated lines and return repair tickets.

    At most ``max_tickets`` come back, the most severe first in line for a place (``issue_severity``) and
    listed in episode order. The rest are not repaired, so their rows are flagged ``needs_review`` with what
    was found, and their tickets are added to ``overflow`` when the caller passes a list. ``skip_indices``:
    rows that get no ticket of their own (copies that follow another row's translation).

    Each ticket: ``{"index": global_idx, "issues": [str, ...]}``. Zero LLM cost.

    Covers per-line issues (tags, untranslated-Latin, truncation) and, across the
    whole episode, *alignment drift* — lines whose translation belongs to a
    neighbouring source line. A drift ticket re-translates the line from its own
    source via the repair pass, which corrects the shift regardless of the wrong
    text currently there. ``glossary`` (optional) lets the drift audit use
    verbatim proper nouns as extra anchors alongside digits. Passthrough cues
    (untranslatable ASS cues, filler/symbol cues, and songs when
    ``translate_lyrics`` is off) keep their source text on purpose and never
    get a ticket.
    """
    from services.translation.cue_dedup import is_passthrough_cue
    issues_by_index: Dict[int, List[str]] = {}
    target_lang_name = "Greek" if _is_greek_code(target_lang_code) else target_lang_code
    glossary_entries, glossary_index = _build_glossary_index(glossary, target_lang_name, vocab=vocab)

    for i, line in enumerate(parsed_srt):
        original = (line.get("original") or "").strip()
        if not original:
            continue
        if is_passthrough_cue(line, translate_lyrics=translate_lyrics):
            continue
        translated = get_entry_translation(
            line,
            target_lang_code,
            primary_lang_code=primary_code,
        ).strip()
        if not translated:
            continue  # gaps are handled by the gap-fill/flag logic, not repair

        issues = validate_line(
            original,
            translated,
            target_lang_code,
            _glossary_entries=glossary_entries,
            _glossary_index=glossary_index,
        )
        if issues:
            issues_by_index.setdefault(i, []).extend(issues)

    # Alignment drift (zero-token, whole-episode): lines whose translation belongs
    # to a neighbour. Merged into the same tickets so they ride the one repair call.
    try:
        from utils.alignment_audit import alignment_tickets, _verbatim_terms
        for t in alignment_tickets(
            parsed_srt,
            target_lang_code,
            _verbatim_terms(glossary),
            primary_lang_code=primary_code,
        ):
            if is_passthrough_cue(parsed_srt[t["index"]], translate_lyrics=translate_lyrics):
                continue
            issues_by_index.setdefault(t["index"], []).extend(t["issues"])
    except Exception as e:  # detection must never break the pipeline
        logger.warning(f"Alignment audit failed (non-critical): {e}")

    skip = set(skip_indices or ())
    tickets = [{"index": i, "issues": issues_by_index[i]} for i in sorted(issues_by_index) if i not in skip]
    if len(tickets) <= max_tickets:
        return tickets
    ranked = sorted(tickets, key=lambda t: (min(issue_severity(issue) for issue in t["issues"]), t["index"]))
    dropped = sorted(ranked[max_tickets:], key=lambda t: t["index"])
    for ticket in dropped:
        reconcile_review_flags(parsed_srt[ticket["index"]], residual_issues=ticket["issues"])
    if overflow is not None:
        overflow.extend(dropped)
    logger.info(f"QC: {len(tickets)} tickets, {len(dropped)} over the limit of {max_tickets} flagged for review.")
    return sorted(ranked[:max_tickets], key=lambda t: t["index"])


def _collect_matched_glossary_terms(
    sources: Iterable[str],
    glossary_entries: Optional[List[Tuple[str, str]]],
    glossary_index,
) -> List[Tuple[str, str]]:
    """Collect deduplicated ``(src, tgt)`` glossary terms matched across ``sources``."""
    if glossary_index is None or not glossary_entries:
        return []
    matched_indices: Set[int] = set()
    for source in sources:
        if source:
            matched_indices.update(glossary_index.match_source(source))
    return [glossary_entries[ti] for ti in sorted(matched_indices)]


def build_repair_prompt_items(
    items: List[Dict],
    target_lang_name: str,
    glossary: Optional[Dict] = None,
    vocab: Optional[Set[str]] = None,
    *,
    cache_name: Optional[str] = None,
    _glossary_entries: Optional[List[Tuple[str, str]]] = None,
    _glossary_index=None,
) -> str:
    """One prompt fixing every item in ``items``.

    Each item is ``{"source": str, "current": str, "issues": [str, ...]}``. Item
    numbering starts at 1 and is what the response is mapped back by, so the items
    need no shared origin — the caller may gather them from one episode or from a
    whole project, and either way they cost a single request. A line break inside a cue is written
    as a literal ``\\n`` (``utils.cue_breaks``); parse the reply with ``restore_cue_breaks``.
    """
    from utils.translation_memory import build_batch_glossary_prompt_block

    glossary_entries = _glossary_entries
    glossary_index = _glossary_index
    if glossary_index is None and glossary and glossary.get("terms"):
        glossary_entries, glossary_index = _build_glossary_index(
            glossary,
            target_lang_name,
            vocab=vocab,
        )

    matched_terms = _collect_matched_glossary_terms(
        (item.get("source", "") or "" for item in items),
        glossary_entries,
        glossary_index,
    )
    glossary_block = build_batch_glossary_prompt_block(
        matched_terms,
        target_lang_name,
        cached=bool(cache_name),
    )
    glossary_section = f"{glossary_block}\n\n" if glossary_block else ""

    blocks = []
    for n, item in enumerate(items, start=1):
        source = item.get("source", "") or ""
        issues = list(item.get("issues") or [])
        blocks.append(
            f"{n}| EN: {escape_cue_breaks(source)}\n"
            f"   CURRENT: {escape_cue_breaks(item.get('current') or '')}\n"
            f"   ISSUES: {'; '.join(issues)}"
        )
    listing = "\n".join(blocks)
    break_note = f" {BREAK_NOTE}" if BREAK_TOKEN in listing else ""
    return (
        f"Fix the following {target_lang_name} subtitle lines. For each numbered item, "
        f"produce a corrected translation that resolves the listed issues while staying "
        f"faithful to the EN source. Preserve any inline tags exactly as in the source.{break_note}\n\n"
        f"{glossary_section}"
        f"{listing}\n\n"
        f"Output ONLY numbered corrected lines, one per item:\n1| corrected line one\n2| corrected line two"
    )


def build_repair_prompt(
    parsed_srt: List[Dict],
    tickets: List[Dict],
    target_lang_code: str,
    target_lang_name: str,
    primary_code: Optional[str] = None,
    glossary: Optional[Dict] = None,
    vocab: Optional[Set[str]] = None,
    *,
    cache_name: Optional[str] = None,
    _glossary_entries: Optional[List[Tuple[str, str]]] = None,
    _glossary_index=None,
) -> str:
    """One prompt fixing every ticketed line of an episode."""
    items = []
    for t in tickets:
        line = parsed_srt[t["index"]]
        items.append({
            "source": line.get("original", ""),
            "current": get_entry_translation(
                line,
                target_lang_code,
                primary_lang_code=primary_code,
            ),
            "issues": t["issues"],
        })
    return build_repair_prompt_items(
        items,
        target_lang_name,
        glossary=glossary,
        vocab=vocab,
        cache_name=cache_name,
        _glossary_entries=_glossary_entries,
        _glossary_index=_glossary_index,
    )


def _is_alignment_ticket(ticket: Dict) -> bool:
    return any("mis-aligned" in (issue or "") for issue in (ticket.get("issues") or []))


def _has_foreign_script_issue(issues: Iterable[str]) -> bool:
    return any(
        re.search(pattern, issue or "")
        for issue in (issues or [])
        for pattern in FOREIGN_SCRIPT_NOTE_PATTERNS
    )


async def run_repair_pass(
    parsed_srt: List[Dict],
    tickets: List[Dict],
    target_lang_code: str,
    target_lang_name: str,
    primary_code: str,
    model_name: str,
    rate_limiter,
    glossary: Optional[Dict] = None,
    vocab: Optional[Set[str]] = None,
    cache_name: Optional[str] = None,
    on_cache_invalidated: Optional[Callable[[str], Any]] = None,
    translate_lyrics: bool = True,
) -> int:
    """Apply one batched LLM repair call for all tickets. Returns lines fixed.

    Every candidate reply is revalidated against the full deterministic per-line
    validator (plus alignment revalidation for alignment-ticketed lines). Replies
    that fail validation or are missing are rejected without wiping unrelated
    review flags.
    """
    if not tickets:
        return 0

    from services.translation.cue_dedup import is_passthrough_cue

    tickets = [
        t
        for t in tickets
        if not is_passthrough_cue(parsed_srt[t["index"]], translate_lyrics=translate_lyrics)
    ]
    if not tickets:
        return 0

    from adk_agents.llm_factory import generate
    from utils.llm_utils import parse_translations_from_text, strip_reasoning_blocks
    from utils.translation_memory import build_batch_glossary_prompt_block

    glossary_entries, glossary_index = _build_glossary_index(glossary, target_lang_name, vocab=vocab)

    prompt = build_repair_prompt(
        parsed_srt,
        tickets,
        target_lang_code,
        target_lang_name,
        primary_code=primary_code,
        glossary=glossary,
        vocab=vocab,
        cache_name=cache_name,
        _glossary_entries=glossary_entries,
        _glossary_index=glossary_index,
    )

    base_sys_inst = f"You are a meticulous {target_lang_name} subtitle corrector."
    repair_sys_inst = base_sys_inst
    if cache_name:
        matched_terms = _collect_matched_glossary_terms(
            (parsed_srt[t["index"]].get("original") or "" for t in tickets),
            glossary_entries,
            glossary_index,
        )
        full_glossary_block = build_batch_glossary_prompt_block(
            matched_terms,
            target_lang_name,
            cached=False,
        )
        if full_glossary_block:
            repair_sys_inst = f"{base_sys_inst}\n\n{full_glossary_block}"

    gen_kwargs: Dict[str, Any] = {
        "model_name": model_name,
        "prompt": prompt,
        "system_instruction": repair_sys_inst,
        "temperature": 0.2,
        "role": "repair",
    }
    if cache_name:
        gen_kwargs["cache_name"] = cache_name
        gen_kwargs["request_rules"] = (
            f"{base_sys_inst} Follow the repair instructions and numbered output format in this request."
        )
        if on_cache_invalidated is not None:
            gen_kwargs["on_cache_invalidated"] = on_cache_invalidated

    response = await generate(**gen_kwargs)
    source_lines = [parsed_srt[t["index"]].get("original") or "" for t in tickets]
    from utils.text_normalize import sanitize_translation_text
    parsed = parse_translations_from_text(
        strip_reasoning_blocks(response or ""),
        source_lines=source_lines,
        target_lang=target_lang_name,
        target_lang_code=target_lang_code,
    )
    by_item = {p["index"]: p["text"] for p in parsed}

    candidates: Dict[int, Tuple[Dict, str]] = {}
    for n, t in enumerate(tickets, start=1):
        idx = t["index"]
        source = parsed_srt[idx].get("original") or ""
        raw_text = sanitize_translation_text(
            restore_cue_breaks((by_item.get(n) or "").strip(), source),
            source_text=source,
            target_lang=target_lang_name,
            target_lang_code=target_lang_code,
        ).strip()
        if not raw_text:
            reconcile_review_flags(
                parsed_srt[idx],
                resolved_issues=[],
                residual_issues=t.get("issues") or [],
            )
            continue

        new_text = normalize_post_repair_text(raw_text, target_lang_code)
        residual = validate_line(
            source,
            new_text,
            target_lang_code,
            _glossary_entries=glossary_entries,
            _glossary_index=glossary_index,
        )
        if residual:
            reconcile_review_flags(
                parsed_srt[idx],
                resolved_issues=[],
                residual_issues=t.get("issues") or [],
            )
            continue

        candidates[idx] = (t, new_text)

    residual_drift_by_idx: Dict[int, List[str]] = {}
    alignment_candidate_indices = {
        idx for idx, (t, _) in candidates.items() if _is_alignment_ticket(t)
    }
    if alignment_candidate_indices:
        try:
            from utils.alignment_audit import alignment_tickets, _verbatim_terms

            candidate_srt = list(parsed_srt)
            for idx, (_, new_text) in candidates.items():
                row_copy = dict(parsed_srt[idx])
                existing_translations = row_copy.get("translations")
                row_copy["translations"] = (
                    dict(existing_translations)
                    if isinstance(existing_translations, dict)
                    else {}
                )
                set_entry_translation(
                    row_copy,
                    new_text,
                    target_lang_code=target_lang_code,
                    primary_lang_code=primary_code,
                )
                candidate_srt[idx] = row_copy

            for dt in alignment_tickets(
                candidate_srt,
                target_lang_code,
                _verbatim_terms(glossary),
                primary_lang_code=primary_code,
            ):
                residual_drift_by_idx.setdefault(dt["index"], []).extend(dt["issues"])
        except Exception as e:
            logger.warning(f"Post-repair alignment revalidation failed (non-critical): {e}")

    fixed = 0
    for idx, (t, new_text) in candidates.items():
        if idx in alignment_candidate_indices and idx in residual_drift_by_idx:
            reconcile_review_flags(
                parsed_srt[idx],
                resolved_issues=[],
                residual_issues=t.get("issues") or [],
            )
            continue

        if is_passthrough_cue(parsed_srt[idx], translate_lyrics=translate_lyrics):
            continue

        set_entry_translation(
            parsed_srt[idx],
            new_text,
            target_lang_code=target_lang_code,
            primary_lang_code=primary_code,
        )
        reconcile_review_flags(
            parsed_srt[idx],
            resolved_issues=t.get("issues") or [],
            residual_issues=[],
            resolved_patterns=(
                FOREIGN_SCRIPT_NOTE_PATTERNS
                if _has_foreign_script_issue(t.get("issues") or [])
                else None
            ),
        )
        fixed += 1

    return fixed
