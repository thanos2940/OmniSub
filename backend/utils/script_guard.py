"""Script guard — detect (and where provably safe, fix) characters from the wrong
writing system leaking into a translation.

Models occasionally emit a character from another script inside an otherwise
correct target-language word. Two distinct failure modes show up in practice, and
they need different treatment:

1. **Visual twins.** ``Δεv`` for ``Δεν``, ``Tόνι`` for ``Τόνι``, ``Σοk`` for
   ``Σοκ``, ``μπορούσáς`` for ``μπορούσάς`` — a Latin letter standing in for the
   Greek letter it looks identical to (the same artifact OCR'd subtitles carry, so
   imported targets have it too). The intended character is unambiguous, so these
   are repaired here deterministically, for zero tokens.

2. **Foreign-script fragments.** ``Ταγματάρχה`` (Hebrew he for eta),
   ``ακριبتώς``, ``ακούsheτε``, ``επαگردίσουμε`` — a stray Hebrew/Arabic/CJK
   character, or a transliteration fragment from another language, spliced into a
   word. Character-level mapping would guess wrong (``ακούsheτε`` is *ακούσετε*,
   not *ακούσηετε*), so these are only *detected* here and handed to the QC
   funnel's batched repair call, which has the source line to work from.

The rule that keeps (1) from turning into a silent corruption: a token is only
rewritten when it is majority target-script AND **every** foreign character in it
has an entry in the curated twin table. One unmapped character escalates the whole
token to (2).

Characters that also appear in the *source* line are always left alone — signs,
karaoke, and quoted foreign text legitimately pass through.
"""

import logging
import re
import unicodedata
from functools import lru_cache
from typing import Dict, List, Optional, Set, Tuple

from utils.language_profiles import get_profile

logger = logging.getLogger(__name__)

# Letters only (no digits/underscore), Unicode-aware.
_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)

# Contiguous Latin letter runs (Basic Latin, Latin-1 Supplement letters, Latin Extended-A/B/Additional, Fullwidth ASCII Latin).
_LATIN_RUN_RE = re.compile(
    r"[A-Za-z\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u024F\u1E00-\u1EFF\uFF21-\uFF3A\uFF41-\uFF5A]+"
)

# Subtitle presentation markup that must never be rewritten or counted as visible
# language text: ASS override blocks ({\an8…}), inline HTML tags (<i>…), and
# case-sensitive ASS escape sequences (\N, \n, \h).
_SUBTITLE_MARKUP_RE = re.compile(r"\{[^}]*\}|</?[a-zA-Z][^>]*>|\\[Nnh]")


def strip_subtitle_markup(text: str) -> str:
    """Replace ASS override blocks, inline HTML tags, and ASS escapes with spaces.

    Replacing each span with a single space keeps adjacent visible words separate
    (e.g. ``Πρώτη\\NΔεύτερη`` → ``Πρώτη Δεύτερη``).
    """
    if not text:
        return ""
    return _SUBTITLE_MARKUP_RE.sub(" ", text)

# Latin beyond this point (Extended-A and up: ł ś ę ầ ậ ƒ …) is not plausible in a
# non-Latin target unless the source has it. Basic Latin + Latin-1 Supplement stay
# allowed so ordinary proper nouns (Café, Müller, José) never trip the guard.
_PLAIN_LATIN_MAX = 0x0100

# Visually identical Latin & Cyrillic → Greek pairs. Deliberately conservative: only glyphs
# that are *the same shape*, so the substitution cannot change the reading.
_LATIN_TO_GREEK: Dict[str, str] = {
    # Basic Latin visual twins
    "A": "Α", "B": "Β", "E": "Ε", "Z": "Ζ", "H": "Η", "I": "Ι", "K": "Κ",
    "M": "Μ", "N": "Ν", "O": "Ο", "P": "Ρ", "T": "Τ", "X": "Χ", "Y": "Υ",
    "a": "α", "e": "ε", "i": "ι", "k": "κ", "o": "ο", "t": "τ", "u": "υ",
    "v": "ν", "x": "χ",
    # Accented Latin letters that models substitute for Greek vowels with tonos
    "á": "ά", "é": "έ", "í": "ί", "ó": "ό", "ú": "ύ", "ý": "ύ",
    "à": "ά", "è": "έ", "ì": "ί", "ò": "ό", "ù": "ύ",
    "Á": "Ά", "É": "Έ", "Í": "Ί", "Ó": "Ό", "Ú": "Ύ",
    # Cyrillic small homoglyphs (common tokenizer spillover in multilingual LLMs)
    "\u0430": "α",  # Cyrillic small a
    "\u0435": "ε",  # Cyrillic small e
    "\u043e": "ο",  # Cyrillic small o
    "\u0440": "ρ",  # Cyrillic small er
    "\u0441": "σ",  # Cyrillic small es
    "\u0443": "υ",  # Cyrillic small u
    "\u0445": "χ",  # Cyrillic small ha
    "\u0456": "ι",  # Cyrillic small i
    "\u0458": "ι",  # Cyrillic small je
    "\u0455": "ς",  # Cyrillic small dze
    # Cyrillic capital homoglyphs
    "\u0410": "Α",  # Cyrillic capital A
    "\u0412": "Β",  # Cyrillic capital Ve
    "\u0415": "Ε",  # Cyrillic capital Ie
    "\u041a": "Κ",  # Cyrillic capital Ka
    "\u041c": "Μ",  # Cyrillic capital Em
    "\u041d": "Ν",  # Cyrillic capital En
    "\u041e": "Ο",  # Cyrillic capital O
    "\u0420": "Ρ",  # Cyrillic capital Er
    "\u0421": "Σ",  # Cyrillic capital Es
    "\u0422": "Τ",  # Cyrillic capital Te
    "\u0425": "Χ",  # Cyrillic capital Ha
    "\u0406": "Ι",  # Cyrillic capital I
    "\u0408": "Ι",  # Cyrillic capital Je
}

# Per-target twin tables. Only Greek is populated; other targets get detection
# (which is language-agnostic) but no deterministic rewrite until their table is
# curated with the same "same shape or nothing" bar.
_CONFUSABLES: Dict[str, Dict[str, str]] = {"el": _LATIN_TO_GREEK}


@lru_cache(maxsize=4096)
def script_of(ch: str) -> str:
    """Unicode script family of a character ("GREEK", "LATIN", "CJK", …).

    Empty string for anything script-neutral (punctuation, digits, whitespace,
    symbols, spacing modifier letters, unit signs) — those are never a
    contamination signal.
    """
    if not ch.isalpha():
        return ""
    try:
        name = unicodedata.name(ch)
    except ValueError:
        return "UNKNOWN"
    parts = name.split()
    if parts and parts[0] in ("FULLWIDTH", "HALFWIDTH"):
        parts = parts[1:]
    head = parts[0] if parts else "UNKNOWN"
    if head in ("CJK", "IDEOGRAPHIC"):
        return "CJK"
    if head == "KATAKANA-HIRAGANA":
        return "KATAKANA"
    if head in ("MASCULINE", "FEMININE"):
        return "LATIN"
    if head in ("MICRO", "MODIFIER"):
        return ""
    return head


def allowed_scripts(target_lang_code: str) -> Set[str]:
    """Scripts a translation into ``target_lang_code`` may legitimately contain."""
    profile = get_profile(target_lang_code)
    base = set(profile.scripts) if profile else set()
    return base | {"LATIN"}


def _is_foreign(ch: str, allowed: Set[str], allow_extended_latin: bool = False) -> bool:
    """True if ``ch`` belongs to no allowed script, or is exotic Latin."""
    script = script_of(ch)
    if not script:
        return False
    if script not in allowed:
        return True
    if allow_extended_latin:
        return False
    if script != "LATIN":
        return False
    folded = unicodedata.normalize("NFKC", ch)
    codepoint = ord(folded) if len(folded) == 1 else ord(ch)
    return codepoint >= _PLAIN_LATIN_MAX


def normalize_confusables(text: str, target_lang_code: str) -> Tuple[str, int]:
    """Rewrite visual-twin characters back into the target script and clean invisible/NFD artifacts.

    Returns ``(text, n_chars_fixed)``. A token is only touched when it is majority
    target-script and every non-target letter in it has a curated twin — otherwise
    it is left exactly as-is for the repair pass to handle.
    """
    if not text:
        return text, 0

    profile = get_profile(target_lang_code)
    fixed = 0

    # 1. Normalize Unicode to standard precomposed NFC (merges decomposed combining accents)
    clean_text = unicodedata.normalize("NFC", text)
    if clean_text != text:
        fixed += max(abs(len(text) - len(clean_text)), 1)

    # Strip invisible zero-width characters; preserve BiDi marks (\u200E, \u200F, \u202A-\u202E) for RTL targets
    if profile and profile.rtl:
        clean_text, n_stripped = re.subn(r'[\u200B-\u200D\uFEFF]', '', clean_text)
    else:
        clean_text, n_stripped = re.subn(r'[\u200B-\u200F\uFEFF\u202A-\u202E]', '', clean_text)
    fixed += n_stripped

    code_key = (profile.iso639_1 if profile else (target_lang_code or "").lower())
    table = _CONFUSABLES.get(code_key)
    if not table:
        return clean_text, fixed

    target_scripts = set(profile.scripts) if profile else set()

    def _fix_token(m: re.Match) -> str:
        nonlocal fixed
        token = m.group(0)
        if len(token) < 2:
            return token
        native = [c for c in token if script_of(c) in target_scripts]
        alien = [c for c in token if c not in native and script_of(c)]
        if not native or not alien:
            return token
        if len(native) <= len(alien):
            return token          # ties and Latin-majority tokens are never rewritten
        if any(c not in table for c in alien):
            return token          # one unmapped character → escalate the whole token
        fixed += len(alien)
        return "".join(table.get(c, c) for c in token)

    parts: List[str] = []
    last = 0
    for match in _SUBTITLE_MARKUP_RE.finditer(clean_text):
        start, end = match.span()
        if start > last:
            parts.append(_WORD_RE.sub(_fix_token, clean_text[last:start]))
        parts.append(match.group(0))
        last = end
    if last < len(clean_text):
        parts.append(_WORD_RE.sub(_fix_token, clean_text[last:]))
    return "".join(parts), fixed


def foreign_issues(original: str, translated: str, target_lang_code: str) -> List[str]:
    """Describe wrong-script contamination in ``translated``, for repair tickets.

    Characters that also occur in ``original`` are ignored (legitimate pass-through
    of signs, karaoke and quoted foreign text). Returns an empty list when clean.
    """
    if not translated:
        return []
    profile = get_profile(target_lang_code)
    if not profile:
        return []          # unknown target: nothing reliable to assert

    allowed = allowed_scripts(target_lang_code)
    target_scripts = set(profile.scripts)
    allow_extended_latin = "LATIN" in target_scripts
    non_latin_scripts = target_scripts - {"LATIN"}

    src = unicodedata.normalize("NFC", strip_subtitle_markup(original or ""))
    visible_translated = unicodedata.normalize("NFC", strip_subtitle_markup(translated))
    issues: List[str] = []

    src_chars_folded = {ch.casefold() for ch in src}
    stray = {
        c for c in visible_translated
        if _is_foreign(c, allowed, allow_extended_latin=allow_extended_latin)
        and c not in src
        and c.casefold() not in src_chars_folded
    }
    if stray:
        scripts = sorted({script_of(c) for c in stray})
        sample = "".join(sorted(stray))[:12]
        issues.append(
            f"contains characters from the wrong writing system "
            f"({', '.join(s.title() for s in scripts)}: {sample}); "
            f"rewrite the line using only the target language's alphabet"
        )

    if non_latin_scripts:
        # In non-space-delimited scripts (ja, zh, th, …), agglutinative Korean, and
        # RTL scripts with proclitic prefixes (ar, he, …), native text attaches
        # directly to valid source Latin acronyms/terms without spaces.
        allow_attached_source_latin = (
            (not profile.space_delimited) or profile.iso639_1 == "ko" or profile.rtl
        )
        src_latin_tokens: Set[str] = set()
        if allow_attached_source_latin:
            for run in _LATIN_RUN_RE.findall(src):
                norm_run = unicodedata.normalize("NFKC", run)
                src_latin_tokens.add(norm_run.casefold())
                if len(norm_run) >= 3 and norm_run.endswith("s") and norm_run[:-1].isupper():
                    src_latin_tokens.add(norm_run[:-1].casefold())

        # Latin spliced into a target-script word (ακούsheτε) — only where the word is
        # mostly target-script, so real Latin names and acronyms are not flagged.
        for token in _WORD_RE.findall(visible_translated):
            if len(token) < 2 or token in src:
                continue
            native = [c for c in token if script_of(c) in non_latin_scripts]
            latin = [c for c in token if script_of(c) == "LATIN"]
            if latin and len(native) > len(latin):
                if allow_attached_source_latin:
                    latin_runs = _LATIN_RUN_RE.findall(token)
                    if (
                        latin_runs
                        and sum(len(run) for run in latin_runs) == len(latin)
                        and all(
                            unicodedata.normalize("NFKC", run).casefold() in src_latin_tokens
                            for run in latin_runs
                        )
                    ):
                        continue
                issues.append(
                    f"the word '{token}' mixes alphabets (Latin letters inside a "
                    f"target-language word); write it entirely in the target alphabet"
                )
                break

    return issues


def scrub_rows(
    rows: List[Dict],
    target_lang_code: str,
    primary_code: Optional[str] = None,
    translate_lyrics: bool = True,
) -> int:
    """Apply :func:`normalize_confusables` across an episode in place.

    Returns the number of characters fixed. Rows whose translation is untouched are
    left alone, so this is safe to run repeatedly. Passthrough cues (karaoke, drawings,
    filler, and songs when ``translate_lyrics`` is off) keep their authored text.
    """
    from services.translation.cue_dedup import is_passthrough_cue
    total = 0
    for row in rows:
        if is_passthrough_cue(row, translate_lyrics=translate_lyrics):
            continue
        current = (row.get("translations", {}) or {}).get(target_lang_code)
        if current is None and target_lang_code == primary_code:
            current = row.get("translated")
        if not current:
            continue
        fixed_text, n = normalize_confusables(current, target_lang_code)
        if fixed_text != current:
            row.setdefault("translations", {})[target_lang_code] = fixed_text
            if primary_code and target_lang_code == primary_code:
                row["translated"] = fixed_text
            total += max(n, 1)
    return total


def flag_rows(rows: List[Dict], target_lang_code: str, primary_code: Optional[str] = None,
              translate_lyrics: bool = True) -> int:
    """Flag rows still carrying wrong-script text as ``needs_review``.

    For lanes with no repair pass (the Batch API path), so the contamination at
    least surfaces in the review queue instead of shipping silently. ``translated``
    is only read when the target is the primary language: in a secondary run a row
    without its own translation is a gap, not wrong-script text. Passthrough cues are
    skipped, as in :func:`scrub_rows`.
    """
    from services.translation.cue_dedup import is_passthrough_cue
    flagged = 0
    for row in rows:
        if is_passthrough_cue(row, translate_lyrics=translate_lyrics):
            continue
        translated = (row.get("translations", {}) or {}).get(target_lang_code) or ""
        if not translated and target_lang_code == primary_code:
            translated = row.get("translated") or ""
        if not translated:
            continue
        issues = foreign_issues(row.get("original") or "", translated, target_lang_code)
        if not issues:
            continue
        row["needs_review"] = True
        existing = row.get("review_issues") or ""
        note = "Wrong-script characters in translation"
        if note not in existing:            # keep re-runs idempotent
            row["review_issues"] = f"{existing}; {note}" if existing else note
        flagged += 1
    return flagged


def latin_ratio(text: str) -> float:
    """Compute the ratio of Latin alphabetic characters to total alphabetic characters."""
    visible = strip_subtitle_markup(text)
    if not visible:
        return 0.0
    letters = [c for c in visible if c.isalpha()]
    if not letters:
        return 0.0
    latin = sum(1 for c in letters if script_of(c) == "LATIN")
    return latin / len(letters)


def detect_latin_leakage(
    original: str,
    translated: str,
    target_lang_code: str,
    threshold: float = 0.6,
    min_words: int = 3,
) -> bool:
    """Detect if a translation into a non-Latin target has high Latin leakage (e.g. untranslated text)."""
    profile = get_profile(target_lang_code)
    target_scripts = set(profile.scripts) if profile else set()
    if not target_scripts or "LATIN" in target_scripts:
        return False
    visible_translated = strip_subtitle_markup(translated or "")
    words = _WORD_RE.findall(visible_translated)
    if len(words) < min_words:
        return False
    visible_original = strip_subtitle_markup(original or "")
    if (
        visible_original
        and visible_translated
        and visible_original.strip().lower() == visible_translated.strip().lower()
    ):
        return True
    return latin_ratio(visible_translated) >= threshold

