"""
Text Normalization and Morphology-aware Matching utilities.
"""

from functools import lru_cache
import unicodedata
import re
from typing import Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

from utils.language_codes import to_code
from utils.language_profiles import get_profile
from utils.text_repair import _target_script, _visible, is_greek_code, salvage_leak

# Standard Modern Greek suffixes list, ordered from longest to shortest
GREEK_SUFFIXES = [
    # Length 7
    "σιματοσ", "σιματων",
    # Length 6
    "ουσατε", "ουσουν", "ουνται", "ουμουν", "ησουνε", "ομαστε", "ουνπαν",
    "ιματοσ", "ιματων", "σιματα", "μενουσ", "τερουσ",
    # Length 5
    "ησατε", "ησανε", "ησαμε", "αγανε", "αγατε", "αγαμε", "οτανε", "ατανε",
    "ουσεσ", "ησουν", "ιαδεσ", "ιαδων", "ιματα", "ουδεσ",
    "ουδων", "μενησ", "μενων", "μενοσ", "μενοι", "μενεσ", "μενου", "τερησ",
    "τερων", "τεροσ", "τεροι", "τερεσ", "τερου",
    # Length 4
    "αδεσ", "αδων", "ουσα", "εστε", "ιμου", "ηδεσ", "ηδων", "εδεσ",
    "εδων", "μενη", "μενο", "μενα", "τερη", "τερο", "τερα", "ιουσ",
    "ατοσ", "ατων",
    # Length 3
    "ιμο", "εωσ", "εων", "ιου", "ιων", "ιοσ", "ιοι", "ουσ", "εισ", "ατα",
    # Length 2
    "ια", "ιε", "ιο", "ου", "ων", "οσ", "οι", "ησ", "εσ", "ασ", "υσ",
    # Length 1
    "η", "ο", "ι", "ε", "α", "σ"
]


_GREEK_SUFFIX_MAX_LEN = max(len(s) for s in GREEK_SUFFIXES)
_GREEK_SUFFIX_BUCKETS: Tuple[frozenset, ...] = tuple(
    frozenset(s for s in GREEK_SUFFIXES if len(s) == length)
    for length in range(_GREEK_SUFFIX_MAX_LEN + 1)
)
# Matches tokens already lowercase, accent-free, and free of final sigma ('ς', U+03C2).
_PLAIN_LOWER_GREEK_RE = re.compile(r"[α-ρσ-ωa-z0-9_]*")


def strip_accents_and_normalize(s: str) -> str:
    """Unicode NFD accent/diacritic folding."""
    nfd_form = unicodedata.normalize('NFD', s)
    return "".join(c for c in nfd_form if unicodedata.category(c) != 'Mn')


@lru_cache(maxsize=16384)
def _stem_greek_cached(word: str) -> str:
    if _PLAIN_LOWER_GREEK_RE.fullmatch(word) is None:
        word = word.lower()
        word = strip_accents_and_normalize(word)
        word = word.replace('ς', 'σ')

    word_len = len(word)
    if word_len <= 3:
        return word

    max_suffix_len = word_len - 3
    if max_suffix_len > _GREEK_SUFFIX_MAX_LEN:
        max_suffix_len = _GREEK_SUFFIX_MAX_LEN

    for suffix_len in range(max_suffix_len, 0, -1):
        if word[-suffix_len:] in _GREEK_SUFFIX_BUCKETS[suffix_len]:
            stem = word[:-suffix_len]
            if "μμ" in stem:
                norm = stem.replace("μμ", "μ")
                if len(norm) >= 3:
                    stem = norm
            return stem

    if "μμ" in word:
        norm = word.replace("μμ", "μ")
        if len(norm) >= 3:
            return norm
    return word


def stem_greek(word: str) -> str:
    """Lightweight suffix-stripping rules for Greek."""
    return _stem_greek_cached(word)


# Inline HTML tags, ASS override blocks ({\an8...}), and case-sensitive ASS escapes (\N, \n, \h).
_SUBTITLE_MARKUP_RE = re.compile(r"</?[a-zA-Z][^>]*>|\{\\[^}]*\}|\\[Nnh]")
_GREEK_TOKEN_SPLIT_RE = re.compile(r"(\s+|[.,;:!?\"'“”‘’\-—–…«»()\[\]<>{}\\/])")


def _tokenize_preserving_markup(text: str) -> List[Tuple[str, bool]]:
    """Split text into ordered ``(token, is_markup)`` pairs.

    Subtitle markup (HTML tags, ASS override blocks, and ASS escapes) is isolated
    as intact ``(markup, True)`` tokens; plain-text spans are split on whitespace
    and Greek/subtitle punctuation into ``(token, False)`` tokens.
    """
    if not text:
        return []
    tokens: List[Tuple[str, bool]] = []
    pos = 0
    for match in _SUBTITLE_MARKUP_RE.finditer(text):
        start, end = match.span()
        if start > pos:
            tokens.extend((t, False) for t in _GREEK_TOKEN_SPLIT_RE.split(text[pos:start]) if t)
        tokens.append((match.group(0), True))
        pos = end
    if pos < len(text):
        tokens.extend((t, False) for t in _GREEK_TOKEN_SPLIT_RE.split(text[pos:]) if t)
    return tokens


def strip_subtitle_markup(text: str) -> str:
    """Remove HTML tags, ASS override blocks, and case-sensitive ASS escapes (\\N, \\n, \\h).

    Replaces each removed construct with a space so adjacent words never glue together.
    """
    if not text:
        return ""
    return _SUBTITLE_MARKUP_RE.sub(" ", text)


def tokenize_and_normalize(text: str, lang: str = "Greek", stem_tokens: bool = False) -> List[str]:
    """Tokenize and normalize text."""
    if not text:
        return []
    text = strip_subtitle_markup(text)
    text = text.lower()
    text = strip_accents_and_normalize(text)
    is_greek = to_code(lang) == "el"
    if is_greek:
        text = text.replace('ς', 'σ')
    
    # Extract word characters only
    tokens = re.findall(r'\w+', text)
    
    if stem_tokens and is_greek:
        tokens = [stem_greek(t) for t in tokens]
    return tokens


def is_sublist(sub: List[str], parent: List[str]) -> bool:
    if not sub:
        return True
    n = len(sub)
    for i in range(len(parent) - n + 1):
        if parent[i:i+n] == sub:
            return True
    return False


# ---------------------------------------------------------------------------
# Greek Tonismos for Japanese Names (First-Syllable Accent Rule)
# ---------------------------------------------------------------------------

_ACCENT_TO_PLAIN = {
    'ά': 'α', 'έ': 'ε', 'ή': 'η', 'ί': 'ι', 'ό': 'ο', 'ύ': 'υ', 'ώ': 'ω', 'ΐ': 'ϊ', 'ΰ': 'ϋ',
    'Ά': 'Α', 'Έ': 'Ε', 'Ή': 'Η', 'Ί': 'Ι', 'Ό': 'Ο', 'Ύ': 'Υ', 'Ώ': 'Ω',
}

_PLAIN_TO_ACCENT = {
    'α': 'ά', 'ε': 'έ', 'η': 'ή', 'ι': 'ί', 'ο': 'ό', 'υ': 'ύ', 'ω': 'ώ', 'ϊ': 'ΐ', 'ϋ': 'ΰ',
    'Α': 'Ά', 'Ε': 'Έ', 'Η': 'Ή', 'Ι': 'Ί', 'Ο': 'Ό', 'Υ': 'Ύ', 'Ω': 'Ώ',
}

_TONOS_MARKS = frozenset(("\u0301", "\u0300", "\u0342"))


def _strip_greek_tonos_only(word: str) -> str:
    """Strip only tonos combining marks while preserving diaeresis (ϊ/ϋ) and final sigma (ς)."""
    nfd = unicodedata.normalize("NFD", word)
    stripped = "".join(ch for ch in nfd if ch not in _TONOS_MARKS)
    return unicodedata.normalize("NFC", stripped)


# Known canonical Japanese character name forms in Modern Greek anime localization
_CANONICAL_JAPANESE_NAMES_GREEK = {
    # Demon Slayer
    "ταντζίρο": "τάντζιρο", "ταντζίρου": "τάντζιρου", "ταντζιρό": "τάντζιρο", "ταντζιρο": "τάντζιρο", "ταντζιρου": "τάντζιρου",
    "νεζούκο": "νέζουκο", "νεζουκό": "νέζουκο", "νεζουκο": "νέζουκο",
    "ζενίτσου": "ζένιτσου", "ζενιτσού": "ζένιτσου", "ζενιτσου": "ζένιτσου",
    "ινοσούκε": "ινόσουκε", "ινοσουκέ": "ινόσουκε", "ινόσουκε": "ινόσουκε", "ινοσουκε": "ινόσουκε",
    "κιμπουτσούτζι": "κιμπούτσουτζι", "κιμπούτσουτζι": "κιμπούτσουτζι", "κιμπουτσουτζι": "κιμπούτσουτζι",
    "σινομπού": "σίνομπου", "σινόμπου": "σίνομπου", "σινομπου": "σίνομπου",
    "καναό": "κάναο", "καναο": "κάναο",
    "γκιγιού": "γκίγιου", "γκιγιου": "γκίγιου",
    "τομιοκά": "τόμιοκα", "τομιοκα": "τόμιοκα",
    "ρενγκοκού": "ρένγκοκου", "ρενγκοκου": "ρένγκοκου",
    "ακαζά": "άκαζα", "ακάζα": "άκαζα", "ακαζα": "άκαζα",
    "μουζάν": "μούζαν", "μουζαν": "μούζαν",
    "καμάντο": "κάμαντο", "καμαντο": "κάμαντο",
    # Naruto
    "ναρούτο": "νάρουτο", "ναρουτό": "νάρουτο", "ναρουτο": "νάρουτο",
    "σασούκε": "σάσουκε", "σασκέ": "σάσκε", "σασουκε": "σάσουκε", "σασκε": "σάσκε",
    "σακούρα": "σάκουρα", "σακουρά": "σάκουρα", "σακουρα": "σάκουρα",
    "κακάσι": "κάκασι", "κακασί": "κάκασι", "κακασι": "κάκασι",
    "ιτατσί": "ίτατσι", "ιτάτσι": "ίτατσι", "ιτατσι": "ίτατσι",
    "μαδάρα": "μάδαρα", "μαντάρα": "μάνταρα", "μαδαρα": "μάδαρα", "μανταρα": "μάνταρα",
    "χινάτα": "χίνατα", "χινατα": "χίνατα",
    "μπορούτο": "μπόρουτο", "μπορουτο": "μπόρουτο",
    # (not "σαράντα": that is the Greek word for "forty")
    "σαράδα": "σάραδα", "σαραδα": "σάραδα",
    "μιτσούκι": "μίτσουκι", "μιτσουκι": "μίτσουκι",
    "κανκουρό": "κάνκουρο", "κανκουρο": "κάνκουρο",
    "γκααρά": "γκάαρα", "γκααρα": "γκάαρα",
    "τσουναντέ": "τσούναντε", "τσουνάντε": "τσούναντε", "τσουναντε": "τσούναντε",
    "τζιραϊγιά": "τζίραγια", "τζιράγια": "τζίραγια", "τζιραγια": "τζίραγια",
    "οροτσιμαρού": "οροτσίμαρου", "οροτσιμάρου": "οροτσίμαρου", "οροτσιμαρου": "οροτσίμαρου",
    # One Piece
    "ζορό": "ζόρο", "ζορο": "ζόρο",
    "λουφί": "λούφι", "λουφι": "λούφι",
    "ναμί": "νάμι", "ναμι": "νάμι",
    "σαντζί": "σάντζι", "σαντζι": "σάντζι",
    "τσοπέρ": "τσόπερ", "τσοπερ": "τσόπερ",
    "ουσοπ": "ούσοπ", "ούσοπ": "ούσοπ",
    # My Hero Academia
    "ντεκού": "ντέκου", "ντεκου": "ντέκου",
    "μπακουγκό": "μπάκουγκο", "μπακουγκο": "μπάκουγκο",
    "τοντοροκί": "τοντόροκι", "τοντόροκι": "τοντόροκι", "τοντοροκι": "τοντόροκι", "τομοντόκι": "τοντόροκι",
    # Attack on Titan
    "μικασά": "μίκασα", "μικάσα": "μίκασα", "μικασα": "μίκασα",
    "αρμίν": "άρμιν", "αρμιν": "άρμιν",
    "έρεν": "έρεν", "ερεν": "έρεν", "ερέν": "έρεν",
    # Bleach / Dragon Ball / Jujutsu
    "ιτσιγκό": "ίτσιγκο", "ιτσιγκο": "ίτσιγκο",
    "ρεντζί": "ρέντζι", "ρεντζι": "ρέντζι",
    "γκοκού": "γκόκου", "γκοκου": "γκόκου",
    "βεγκετά": "βέγκετα", "βεγκέτα": "βέγκετα", "βεγκετα": "βέγκετα",
    "γκοντζό": "γκότζο", "γκοτζό": "γκότζο", "γκοτζο": "γκότζο",
    "σουνγκούρου": "σούγκουρου", "σουγκούρου": "σούγκουρου", "σουγκουρου": "σούγκουρου",
}

# The values follow shift_greek_accent_to_first_syllable (first syllable; third from the end for four or more
# syllables) and are recomputed with it below, so the table cannot drift from the rule. Older forms ("ίνοσουκε")
# are found through their unaccented key.


_DIGRAPH_PAIRS = ("ου", "αι", "ει", "οι", "αυ", "ευ", "υι")
_GREEK_VOWELS = "αεηιουωϊϋ"


def greek_syllable_nuclei(word: str) -> List[int]:
    """Per syllable of a Greek word, the index of the letter that carries its accent: the second letter of a
    digraph (ου, αι, ει, οι, αυ, ευ, υι), the vowel after a glide ι (consonant + ι + vowel is one syllable:
    "Κιο-το", "Ριουκ"), otherwise the vowel. ϊ and ϋ always start a syllable of their own."""
    w = "".join(_ACCENT_TO_PLAIN.get(c, c) for c in word).lower()
    out: List[int] = []
    i, n = 0, len(w)
    while i < n:
        if w[i] not in _GREEK_VOWELS:
            i += 1
            continue
        if (w[i] == "ι" and i > 0 and w[i - 1] not in _GREEK_VOWELS and i + 1 < n and w[i + 1] in "αεοω"):
            i += 1   # glide: the syllable's vowel is the next one
        if i + 1 < n and w[i:i + 2] in _DIGRAPH_PAIRS:
            out.append(i + 1)
            i += 2
        else:
            out.append(i)
            i += 1
    return out


def shift_greek_accent_to_first_syllable(word: str) -> str:
    """Put the accent of a transliterated Japanese name on its first syllable, the way Omnisub writes Japanese
    names in Greek (Tanjiro = Τάντζιρο, Nezuko = Νέζουκο, Kyojuro = Κιότζουρο). Greek never accents a syllable
    before the third from the end, so a name of four or more syllables takes it on the third from the end
    (Inosuke = Ινόσουκε, Kibutsuji = Κιμπούτσουτζι). A word of one syllable is left as it is ("ζει", "μου").

    Respects Greek digraphs (ου, αι, ει, οι, αυ, ευ) and the glide ι ("Κιό-", "Ριού-").
    """
    if not word or len(word) < 2:
        return word

    clean_word = _strip_greek_tonos_only(word)
    nuclei = greek_syllable_nuclei(clean_word)
    if len(nuclei) <= 1:
        return word
    target_idx = nuclei[0] if len(nuclei) < 4 else nuclei[-3]

    ch_to_accent = clean_word[target_idx]
    accented_ch = _PLAIN_TO_ACCENT.get(ch_to_accent, ch_to_accent)

    result = clean_word[:target_idx] + accented_ch + clean_word[target_idx + 1:]
    return result


# Common Greek words (stopwords, particles, pronouns, conjunctions, common verbs and nouns)
# that must NEVER be treated as Japanese names or have accents shifted.
_COMMON_GREEK_WORDS = {
    # Conjunctions, particles, prepositions, articles
    "και", "κι", "να", "για", "το", "τη", "την", "της", "του", "τον", "τα", "των", "τους", "τις",
    "σε", "στο", "στη", "στην", "στης", "στου", "στον", "στα", "στων", "στους", "στις",
    "με", "απο", "γιατι", "πως", "που", "οτι", "αν", "σαν", "αλλα", "ομως",
    "λοιπον", "ακομα", "τωρα", "ποτε", "παντα", "μαζι", "ξανα", "μετα", "πριν",
    "μεσα", "εξω", "εδω", "εκει", "πανω", "κατω", "πολυ", "λιγο",
    "ολος", "ολη", "ολο", "ολοι", "ολες", "ολα",
    "αλλος", "αλλη", "αλλο", "αλλοι", "αλλες", "αλλα",
    "αυτος", "αυτη", "αυτο", "αυτοι", "αυτες", "αυτα",
    "μου", "σου", "μας", "σας", "εγω", "εσυ", "εμεις", "εσεις",
    "τι", "ποιος", "ποια", "ποιο", "ποιοι", "ποιες",
    "καποιος", "καποια", "καποιο", "καποιοι", "καποιες",
    "κανενας", "κανεις", "καμια", "κανενα", "τιποτα",
    "καλα", "κακο", "καλος", "καλη",
    # Common verbs
    "ειμαι", "εισαι", "ειναι", "ειμαστε", "ειστε", "ηταν", "ησουν", "ημουν",
    "εχω", "εχεις", "εχει", "εχουμε", "εχετε", "εχουν", "ειχα", "ειχε",
    "κανω", "κανεις", "κανει", "κανουμε", "κανετε", "κανουν", "εκανα", "εκανε", "κανε",
    "λεω", "λες", "λεει", "λεμε", "λετε", "λενε", "ειπα", "ειπε", "πες",
    "παω", "πας", "παει", "παμε", "πατε", "πανε", "πηγα", "πηγε", "πηγαινε",
    "ξερω", "ξερεις", "ξερει", "ξερουμε", "ξερετε", "ξερουν",
    "θελω", "θελεις", "θες", "θελει", "θελουμε", "θελετε", "θελουν",
    "μπορω", "μπορεις", "μπορει", "μπορουμε", "μπορειτε", "μπορουν",
    "πρεπει", "επρεπε", "γεια", "ναι", "οχι", "ενταξει", "νερο",
    "παιδι", "παιδια", "ανθρωπος", "ανθρωποι", "σπιτι", "μερα", "νυχτα", "χρονος", "χρονια",
}


_CANONICAL_JAPANESE_NAMES_GREEK = {k: shift_greek_accent_to_first_syllable(v)
                                  for k, v in _CANONICAL_JAPANESE_NAMES_GREEK.items()}


def fix_japanese_name_greek_tonos(name: str, guess: bool = False) -> str:
    """Ensure Japanese names in Greek place the accent (τόνος) on the first syllable.

    Translates misaccented and unaccented forms like:
        Tanjiro: Ταντζίρο / Ταντζιρο -> Τάντζιρο
        Nezuko:  Νεζούκο / Νεζουκο   -> Νέζουκο
        Zenitsu: Ζενίτσου / Ζενιτσου -> Ζένιτσου
        Inosuke: Ινοσούκε / Ίνοσουκε -> Ινόσουκε (four syllables)
        Naruto:  Ναρούτο / Ναρουτο   -> Νάρουτο
        Sasuke:  Σασούκε / Σασκέ     -> Σάσουκε / Σάσκε

    By default only the known names (``_CANONICAL_JAPANESE_NAMES_GREEK``) change, so a whole subtitle
    line is safe. ``guess=True`` also moves the accent of other words that look like a transliterated
    Japanese name; it rewrites ordinary Greek words and Western names just as readily ("Περίμενε",
    "Μαρία", "Λονδίνο"), so it is only for the Greek rendering of a single glossary term whose English
    source is romaji, in a Japanese work (``normalize_japanese_term``).
    """
    if not name or not isinstance(name, str):
        return name

    tokens = _tokenize_preserving_markup(name)
    out_tokens = []
    is_standalone_term = len([t for t, is_markup in tokens if not is_markup and t and any(c.isalpha() for c in t)]) <= 2

    for token, is_markup in tokens:
        if is_markup or not token or not any(c.isalpha() for c in token):
            out_tokens.append(token)
            continue

        lower_token = token.lower()
        clean_lower = _strip_greek_tonos_only(lower_token)

        corrected_lower = None
        # 1. Direct canonical lookup (covers accented and unaccented variants)
        if lower_token in _CANONICAL_JAPANESE_NAMES_GREEK:
            corrected_lower = _CANONICAL_JAPANESE_NAMES_GREEK[lower_token]
        elif clean_lower in _CANONICAL_JAPANESE_NAMES_GREEK:
            corrected_lower = _CANONICAL_JAPANESE_NAMES_GREEK[clean_lower]
        elif clean_lower in _COMMON_GREEK_WORDS:
            # Never mutate regular Greek words (e.g. "και", "νερό", "καλά", "πρέπει")
            corrected_lower = None
        elif guess and (token[0].isupper() or is_standalone_term) and len(clean_lower) >= 3 and any(clean_lower.endswith(sfx) for sfx in ("ο", "ου", "ε", "ι", "α", "ν", "ρ")):
            # Heuristic for Japanese proper nouns (capitalized in sentences, or standalone term)
            has_jp_clusters = any(cl in clean_lower for cl in (
                "τζ", "τσ", "κα", "κι", "κου", "κε", "κο",
                "ρο", "ρου", "ρα", "ρι", "σο", "σου", "σα",
                "το", "τσι", "νο", "νε", "να", "ζο", "ζε",
                "μπο", "μπου", "μπα", "μπι", "μπε", "γκ"
            ))
            if has_jp_clusters:
                corrected_lower = shift_greek_accent_to_first_syllable(clean_lower)

        if corrected_lower:
            # Modern Greek orthography: All-caps words do NOT take tonos accents
            if token.isupper():
                clean_upper = _strip_greek_tonos_only(token)
                out_tokens.append(clean_upper)
            elif token and token[0].isupper():
                out_tokens.append(corrected_lower.capitalize())
            else:
                out_tokens.append(corrected_lower)
        else:
            out_tokens.append(token)

    return "".join(out_tokens)


# A romanised Japanese word (Hepburn or Kunrei) is a run of these syllables: an optional consonant
# (cluster) and a vowel, a syllabic n, or the first half of a doubled consonant ("Hattori", "Ippo").
_ROMAJI_WORD = re.compile(
    r"^(?:(?:ky|gy|sh|ch|ny|hy|by|py|my|ry|ts|dz|ty|zy|dy|sy|jy|[kgsztdnhbpmrwyfvj])?[aeiou]"
    r"|n(?![aeiouy])|([kgsztdbpmhjfr])(?=\1)|t(?=ch))+$")
_LONG_VOWELS = str.maketrans("āīūēōâîûêôàáèéìíòóùú", "aiueoaiueoaaeeiioouu")


def looks_like_romaji(text: str) -> bool:
    """True when every word of ``text`` reads as romanised Japanese ("Tanjiro", "Kamado Nezuko",
    "Ken'ichi", "Kyōjurō"); "London", "Daniel", "Demon Slayer" do not."""
    words = re.findall(r"[^\W\d_]+(?:['’-][^\W\d_]+)*", (text or "").lower())
    if not words:
        return False
    for word in words:
        plain = re.sub(r"['’-]", "", word).translate(_LONG_VOWELS)
        if len(plain) < 2 or not plain.isascii() or not _ROMAJI_WORD.match(plain):
            return False
    return True


# Greek spelling -> a rough Latin one, to tell whether a Greek word transliterates a romaji word.
_GREEK_TO_LATIN = (("ντ", "d"), ("μπ", "b"), ("γκ", "g"), ("γγ", "g"), ("τσ", "ts"), ("τζ", "j"), ("ου", "u"),
                   ("αι", "e"), ("ει", "i"), ("οι", "i"), ("θ", "th"), ("χ", "h"), ("ψ", "ps"), ("ξ", "x"),
                   ("φ", "f"), ("β", "v"), ("γ", "g"), ("δ", "d"), ("ζ", "z"), ("κ", "k"), ("λ", "l"), ("μ", "m"),
                   ("ν", "n"), ("π", "p"), ("ρ", "r"), ("σ", "s"), ("ς", "s"), ("τ", "t"), ("α", "a"), ("ε", "e"),
                   ("η", "i"), ("ι", "i"), ("ο", "o"), ("υ", "i"), ("ω", "o"), ("ϊ", "i"), ("ΐ", "i"), ("ϋ", "i"))


def _rough_latin(word: str) -> str:
    out = "".join(_ACCENT_TO_PLAIN.get(c, c) for c in word.lower())
    for greek, latin in _GREEK_TO_LATIN:
        out = out.replace(greek, latin)
    return out


def _rough_romaji(word: str) -> str:
    w = re.sub(r"['’-]", "", word.lower()).translate(_LONG_VOWELS)
    return w.replace("ch", "ts").replace("sh", "s").replace("y", "i").replace("ou", "o").replace("uu", "u")


def _transliterates(greek_word: str, romaji: List[str]) -> bool:
    """Whether a Greek word spells one of the romaji words. A word with a Greek inflection (-ς, -ων) is a Greek
    word, even when it shares its root with the English one ("Demon" = "Δαίμονας", "Titan" = "Τιτάνας")."""
    from difflib import SequenceMatcher
    plain = "".join(_ACCENT_TO_PLAIN.get(c, c) for c in greek_word.lower())
    if plain.endswith(("ς", "ων")):
        return False
    latin = _rough_latin(plain).replace("ou", "o")
    return len(latin) >= 3 and any(SequenceMatcher(None, latin, r).ratio() >= 0.75 for r in romaji)


def normalize_japanese_term(source: str, translation: str, japanese_work: bool) -> str:
    """The Greek rendering of a glossary term, with the accent on the first syllable for Japanese names: the
    known names always; in a Japanese work (utils/work_origin.py) also every word of the rendering that
    transliterates a romaji word of the English source ("Nichirin Blade" = "Σπαθί Νίτσιριν": "Σπαθί" stays).
    Everything else is returned as it was."""
    if not translation:
        return translation
    fixed = fix_japanese_name_greek_tonos(translation) or translation
    if not japanese_work:
        return fixed
    romaji = [_rough_romaji(w) for w in re.findall(r"[^\W\d_]+(?:['’-][^\W\d_]+)*", source or "")
              if len(w) >= 3 and looks_like_romaji(w)]
    if not romaji:
        return fixed
    out = []
    for token, is_markup in _tokenize_preserving_markup(fixed):
        if not is_markup and token and any(c.isalpha() for c in token) and _GREEK_LETTER.search(token) and _transliterates(token, romaji):
            shifted = shift_greek_accent_to_first_syllable(token.lower())
            if token.isupper():
                token = _strip_greek_tonos_only(token)
            elif token[0].isupper():
                token = shifted.capitalize()
            else:
                token = shifted
        out.append(token)
    return "".join(out)


_ASCII_BOUNDARY_PREFIX = r"(?<![A-Za-z0-9_])"
_ASCII_BOUNDARY_SUFFIX = r"(?![A-Za-z0-9_])"


def _resolve_language_mode(lang: str) -> Tuple[str, bool, bool]:
    """Resolve ``(target_code, is_non_space_delimited, is_korean)`` via ``get_profile``."""
    profile = get_profile(lang)
    target_code = profile.code if profile is not None else to_code(lang)
    is_non_space_delimited = profile is not None and not profile.space_delimited
    is_korean = target_code == "ko"
    return target_code, is_non_space_delimited, is_korean


def _normalize_for_substring(text: str) -> str:
    """Strip subtitle markup, fold case and accents, and collapse whitespace."""
    if not text:
        return ""
    cleaned = strip_subtitle_markup(text).lower()
    cleaned = strip_accents_and_normalize(cleaned)
    return " ".join(cleaned.split())


def _is_ascii_or_latin_term(norm_term: str) -> bool:
    """Return True when ``norm_term`` consists solely of ASCII or Latin characters."""
    if not norm_term:
        return False
    if norm_term.isascii():
        return True
    return all(ch.isascii() or "LATIN" in unicodedata.name(ch, "") for ch in norm_term)


@lru_cache(maxsize=512)
def _compile_ascii_boundary_pattern(norm_term: str) -> re.Pattern:
    """Compile an ASCII word-boundary regex for Latin/ASCII terms in unspaced text."""
    return re.compile(
        rf"{_ASCII_BOUNDARY_PREFIX}{re.escape(norm_term)}{_ASCII_BOUNDARY_SUFFIX}"
    )


def _match_non_space_delimited(
    norm_haystack: str,
    norm_term: str,
    pattern: Optional[re.Pattern] = None,
) -> bool:
    """Match ``norm_term`` inside ``norm_haystack`` for ``space_delimited=False`` targets."""
    if not norm_haystack or not norm_term:
        return False
    if pattern is not None:
        return bool(pattern.search(norm_haystack))
    if _is_ascii_or_latin_term(norm_term):
        return bool(_compile_ascii_boundary_pattern(norm_term).search(norm_haystack))
    return norm_term in norm_haystack


def _is_hangul_syllable(ch: str) -> bool:
    return "\uac00" <= ch <= "\ud7a3"


def _korean_token_matches(token_nfc: str, term_nfc: str) -> bool:
    """Match an exact NFC token or a Hangul-suffixed token prefix (e.g. attached particle)."""
    if token_nfc == term_nfc:
        return True
    if len(token_nfc) <= len(term_nfc) or not token_nfc.startswith(term_nfc):
        return False
    suffix = token_nfc[len(term_nfc):]
    return all(_is_hangul_syllable(ch) for ch in suffix)


def _korean_tokens_contain(haystack_nfc: List[str], term_nfc: List[str]) -> bool:
    """Check if ``haystack_nfc`` contains ``term_nfc`` with optional Hangul particle on the final token."""
    n = len(term_nfc)
    if n == 0 or len(haystack_nfc) < n:
        return False
    if n == 1:
        target = term_nfc[0]
        return any(_korean_token_matches(tok, target) for tok in haystack_nfc)
    prefix = term_nfc[:-1]
    last = term_nfc[-1]
    prefix_len = n - 1
    for i in range(len(haystack_nfc) - n + 1):
        if haystack_nfc[i:i + prefix_len] == prefix and _korean_token_matches(haystack_nfc[i + prefix_len], last):
            return True
    return False


def contains_term(
    haystack: str,
    term: str,
    lang: str = "Greek",
    normalization: bool = True,
    stemming: bool = True
) -> bool:
    """Check if haystack contains term, considering language profile and morphology."""
    if not haystack or not term:
        return False

    if not normalization:
        return term.lower() in strip_subtitle_markup(haystack).lower()

    target_code, is_non_space_delimited, is_korean = _resolve_language_mode(lang)

    if is_non_space_delimited:
        norm_haystack = _normalize_for_substring(haystack)
        norm_term = _normalize_for_substring(term)
        return _match_non_space_delimited(norm_haystack, norm_term)

    haystack_tokens = tokenize_and_normalize(haystack, lang, stem_tokens=False)
    term_tokens = tokenize_and_normalize(term, lang, stem_tokens=False)

    if not term_tokens:
        return False

    if is_sublist(term_tokens, haystack_tokens):
        return True

    if is_korean:
        haystack_nfc = [unicodedata.normalize("NFC", t) for t in haystack_tokens]
        term_nfc = [unicodedata.normalize("NFC", t) for t in term_tokens]
        if _korean_tokens_contain(haystack_nfc, term_nfc):
            return True

    if stemming and target_code == "el":
        haystack_stems = [stem_greek(t) for t in haystack_tokens]
        term_stems = [stem_greek(t) for t in term_tokens]
        if is_sublist(term_stems, haystack_stems):
            return True

    return False


class PreparedTarget:
    """Per-line tokenized/stemmed cache for target-language glossary checks."""

    __slots__ = ("lower", "normalized", "tokens", "token_set", "nfc_tokens", "stems", "stem_set")

    def __init__(
        self,
        lower: str = "",
        tokens: Optional[List[str]] = None,
        token_set: Optional[Set[str]] = None,
        normalized: str = "",
        nfc_tokens: Optional[List[str]] = None,
    ) -> None:
        self.lower = lower
        self.normalized = normalized
        self.tokens: List[str] = tokens if tokens is not None else []
        self.token_set: Set[str] = token_set if token_set is not None else set()
        self.nfc_tokens: Optional[List[str]] = nfc_tokens
        self.stems: Optional[List[str]] = None
        self.stem_set: Optional[Set[str]] = None


def _tokenize_preserving_case(text: str) -> List[str]:
    """Strip subtitle markup and combining accents, then extract word tokens preserving letter case."""
    if not text:
        return []
    text = strip_subtitle_markup(text)
    text = strip_accents_and_normalize(text)
    return re.findall(r'\w+', text)


def _strip_case_preserving_inflection(expected: str, source: str) -> str:
    """Strip English possessive/plural suffixes from ``source`` while preserving base-token case."""
    exp_low = expected.lower()
    cand = source
    cand_low = cand.lower()

    if cand_low.endswith("'s"):
        cand = cand[:-2]
        cand_low = cand.lower()
        if cand_low == exp_low:
            return cand

    if cand_low.endswith("ies") and len(cand_low) > 4:
        if cand_low[:-3] + "y" == exp_low:
            y_char = "Y" if cand[-3:].isupper() else "y"
            return cand[:-3] + y_char
    elif cand_low.endswith("es") and len(cand_low) > 4:
        if cand_low[:-2] == exp_low:
            return cand[:-2]
        if cand_low[:-1] == exp_low:
            return cand[:-1]
    elif cand_low.endswith("s") and not cand_low.endswith("ss") and len(cand_low) >= 3:
        if cand_low[:-1] == exp_low:
            return cand[:-1]

    return source


def _token_case_matches(expected: str, source_base: str) -> bool:
    """Accept exact case match or all-caps shouting when the glossary token has an uppercase letter."""
    if source_base == expected:
        return True
    return source_base.isupper() and any(ch.isupper() for ch in expected)


def tokens_match_case(
    expected_tokens: Sequence[str],
    source_tokens: Sequence[str],
    *,
    allow_inflection: bool = False,
) -> bool:
    """Compare full tokens for case-sensitive glossary matching.

    Accepts each token pair when the source base token matches the glossary token
    exactly, or when the source base token is all uppercase and the glossary token
    contains at least one uppercase letter (preserving shouting cues like ``WILL!``).
    When ``allow_inflection=True``, English possessive/plural suffixes on the source
    token are stripped before comparing base tokens.
    """
    if len(expected_tokens) != len(source_tokens):
        return False
    for expected_raw, source_raw in zip(expected_tokens, source_tokens):
        expected = expected_raw.replace("’", "'")
        source = source_raw.replace("’", "'")
        exp_norm = expected.lower().replace("ς", "σ")
        src_norm = source.lower().replace("ς", "σ")
        if src_norm == exp_norm:
            source_base = source
        elif allow_inflection:
            source_base = _strip_case_preserving_inflection(expected, source)
            if source_base.lower().replace("ς", "σ") != exp_norm:
                return False
        else:
            return False
        if not _token_case_matches(expected, source_base):
            return False
    return True


class GlossaryTermIndex:
    """Pre-indexed glossary matcher with exact `contains_term` semantics.

    Indexes source terms into a token-tuple n-gram map and pre-tokenizes /
    pre-stems target terms once, allowing subtitle lines to be tokenized once
    instead of once per (line, term) pair.
    """

    def __init__(
        self,
        entries: Sequence[Tuple[str, str]],
        source_lang: str = "English",
        target_lang: str = "Greek",
        normalization: bool = True,
        stemming: bool = True,
        case_sensitive: Optional[Sequence[bool]] = None,
    ) -> None:
        if case_sensitive is not None and len(case_sensitive) != len(entries):
            raise ValueError(
                f"case_sensitive length ({len(case_sensitive)}) must match entries length ({len(entries)})"
            )

        self.source_lang = source_lang
        self.target_lang = target_lang
        self.normalization = normalization
        self.stemming = stemming
        target_code, is_non_space_delimited, is_korean = _resolve_language_mode(target_lang)
        self._is_non_space_delimited = is_non_space_delimited
        self._is_korean = is_korean
        self._use_target_stemming = stemming and target_code == "el"
        self._is_greek_source = to_code(source_lang) == "el"
        self._size = len(entries)
        self._case_sensitive: Tuple[bool, ...] = (
            tuple(bool(flag) for flag in case_sensitive)
            if case_sensitive is not None
            else (False,) * self._size
        )
        self._has_case_sensitive = any(self._case_sensitive)

        self._src_ngram_index: Dict[Tuple[str, ...], List[int]] = {}
        self._src_case_tokens: Dict[int, Tuple[str, ...]] = {}
        self._src_lengths: Tuple[int, ...] = ()
        self._src_substrings: List[Tuple[int, str, bool]] = []

        self._tgt_tokens: List[List[str]] = []
        self._tgt_nfc_tokens: List[List[str]] = []
        self._tgt_stems: List[List[str]] = []
        self._tgt_lower: List[str] = []
        self._tgt_normalized: List[str] = []
        self._tgt_patterns: List[Optional[re.Pattern]] = []

        if not normalization:
            for idx, (src_term, tgt_term) in enumerate(entries):
                if src_term:
                    is_cs = self._case_sensitive[idx]
                    self._src_substrings.append((idx, src_term if is_cs else src_term.lower(), is_cs))
                self._tgt_lower.append(tgt_term.lower() if tgt_term else "")
            return

        src_lengths: Set[int] = set()
        for idx, (src_term, tgt_term) in enumerate(entries):
            if src_term:
                raw_src_toks = _tokenize_preserving_case(src_term)
                if self._is_greek_source:
                    src_toks = tuple(t.lower().replace('ς', 'σ') for t in raw_src_toks)
                else:
                    src_toks = tuple(t.lower() for t in raw_src_toks)
                if src_toks:
                    bucket = self._src_ngram_index.get(src_toks)
                    if bucket is None:
                        self._src_ngram_index[src_toks] = [idx]
                    else:
                        bucket.append(idx)
                    if self._case_sensitive[idx]:
                        self._src_case_tokens[idx] = tuple(raw_src_toks)
                    src_lengths.add(len(src_toks))

            if self._is_non_space_delimited:
                norm_tgt = _normalize_for_substring(tgt_term) if tgt_term else ""
                self._tgt_normalized.append(norm_tgt)
                if norm_tgt and _is_ascii_or_latin_term(norm_tgt):
                    self._tgt_patterns.append(_compile_ascii_boundary_pattern(norm_tgt))
                else:
                    self._tgt_patterns.append(None)
                self._tgt_tokens.append([])
                self._tgt_nfc_tokens.append([])
                self._tgt_stems.append([])
                continue

            if tgt_term:
                tgt_toks = tokenize_and_normalize(tgt_term, target_lang, stem_tokens=False)
            else:
                tgt_toks = []
            self._tgt_tokens.append(tgt_toks)

            if self._is_korean and tgt_toks:
                self._tgt_nfc_tokens.append([unicodedata.normalize("NFC", t) for t in tgt_toks])
            else:
                self._tgt_nfc_tokens.append([])

            if self._use_target_stemming and tgt_toks:
                self._tgt_stems.append([stem_greek(t) for t in tgt_toks])
            else:
                self._tgt_stems.append([])

        self._src_lengths = tuple(sorted(src_lengths))

    def __len__(self) -> int:
        return self._size

    def match_source(self, text: str) -> List[int]:
        """Return glossary entry indices whose source term appears in `text`, in glossary order."""
        if not text or self._size == 0:
            return []

        if not self.normalization:
            text_plain = strip_subtitle_markup(text)
            text_lower = text_plain.lower()
            return [
                idx
                for idx, src_needle, is_cs in self._src_substrings
                if (src_needle in text_plain if is_cs else src_needle in text_lower)
            ]

        if not self._src_ngram_index:
            return []

        if self._has_case_sensitive:
            raw_tokens = _tokenize_preserving_case(text)
            if self._is_greek_source:
                tokens = tuple(t.lower().replace('ς', 'σ') for t in raw_tokens)
            else:
                tokens = tuple(t.lower() for t in raw_tokens)
        else:
            raw_tokens = []
            tokens = tuple(tokenize_and_normalize(text, self.source_lang, stem_tokens=False))

        num_tokens = len(tokens)
        if num_tokens == 0:
            return []

        matched: Set[int] = set()
        ngram_index = self._src_ngram_index
        case_sensitive = self._case_sensitive
        case_tokens = self._src_case_tokens
        for n in self._src_lengths:
            if n > num_tokens:
                break
            for i in range(num_tokens - n + 1):
                hits = ngram_index.get(tokens[i:i + n])
                if hits is None:
                    continue
                if not self._has_case_sensitive:
                    matched.update(hits)
                    continue
                raw_span = raw_tokens[i:i + n]
                for idx in hits:
                    if idx in matched:
                        continue
                    if case_sensitive[idx] and not tokens_match_case(case_tokens[idx], raw_span):
                        continue
                    matched.add(idx)

        if not matched:
            return []
        return sorted(matched)

    def prepare_target(self, text: str) -> PreparedTarget:
        """Prepare a target line once; Korean NFC tokens and Greek stems are computed lazily."""
        if not text:
            return PreparedTarget()
        if not self.normalization:
            return PreparedTarget(lower=strip_subtitle_markup(text).lower())
        if self._is_non_space_delimited:
            return PreparedTarget(normalized=_normalize_for_substring(text))
        tokens = tokenize_and_normalize(text, self.target_lang, stem_tokens=False)
        return PreparedTarget(tokens=tokens, token_set=set(tokens))

    def target_contains(self, prepared: PreparedTarget, term_idx: int) -> bool:
        """Check whether `prepared` contains the expected target term for `term_idx`."""
        if not self.normalization:
            if not prepared.lower:
                return False
            tgt_lower = self._tgt_lower[term_idx]
            return bool(tgt_lower) and (tgt_lower in prepared.lower)

        if self._is_non_space_delimited:
            return _match_non_space_delimited(
                prepared.normalized,
                self._tgt_normalized[term_idx],
                pattern=self._tgt_patterns[term_idx],
            )

        tgt_tokens = self._tgt_tokens[term_idx]
        if not tgt_tokens or not prepared.tokens:
            return False

        if len(tgt_tokens) == 1:
            if tgt_tokens[0] in prepared.token_set:
                return True
        else:
            if tgt_tokens[0] in prepared.token_set and is_sublist(tgt_tokens, prepared.tokens):
                return True

        if self._is_korean:
            if prepared.nfc_tokens is None:
                prepared.nfc_tokens = [unicodedata.normalize("NFC", t) for t in prepared.tokens]
            if _korean_tokens_contain(prepared.nfc_tokens, self._tgt_nfc_tokens[term_idx]):
                return True

        if self._use_target_stemming:
            tgt_stems = self._tgt_stems[term_idx]
            if prepared.stems is None:
                prepared.stems = [stem_greek(t) for t in prepared.tokens]
                prepared.stem_set = set(prepared.stems)
            if len(tgt_stems) == 1:
                if tgt_stems[0] in prepared.stem_set:
                    return True
            else:
                if tgt_stems[0] in prepared.stem_set and is_sublist(tgt_stems, prepared.stems):
                    return True

        return False
 
 
_SHORT_CODE_LABEL_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,4})?$")
_LEADING_ASS_PREFIX_RE = re.compile(r"^((?:\{\\[^{}]+\})+)")
_OUTER_HTML_WRAP_RE = re.compile(r'^<([a-zA-Z0-9]+)(?:\s+[^>]*)?>(.*)</\1>$', re.DOTALL)
_SOURCE_SHORT_CODE_LABELS = ("EN", "SRC", "ORIG")
_SOURCE_PROSE_LABELS = ("English", "Source", "Original")


_OuterWrapper = Tuple[str, str, str]  # (kind: "html" | "ass", prefix, suffix)


def _strip_outer_html_and_ass(text: str) -> Tuple[str, List[_OuterWrapper]]:
    """Strip outer HTML wrappers (when not closed internally) and leading ASS override tags in any order.

    Returns ``(inner_text, wrappers)`` where ``wrappers`` records each stripped layer from outermost
    to innermost as ``(kind, prefix, suffix)``.
    """
    s = text.strip()
    wrappers: List[_OuterWrapper] = []
    while s:
        html_wrap = _OUTER_HTML_WRAP_RE.match(s)
        if html_wrap:
            tag_name = html_wrap.group(1)
            # Only treat as outer wrap if not closed inside (e.g. not <i>A</i>\n<i>B</i> or <i>A</i> -> <i>B</i>)
            if f"</{tag_name}>" not in html_wrap.group(2):
                tag_prefix = s[:html_wrap.start(2)]
                tag_suffix = s[html_wrap.end(2):]
                wrappers.append(("html", tag_prefix, tag_suffix))
                s = html_wrap.group(2).strip()
                continue

        pos_m = _LEADING_ASS_PREFIX_RE.match(s)
        if pos_m:
            ass_prefix = pos_m.group(1)
            wrappers.append(("ass", ass_prefix, ""))
            s = s[pos_m.end():].lstrip()
            continue

        break

    return s, wrappers


def _reattach_outer_html_and_ass(
    text: str,
    wrappers: Sequence[_OuterWrapper],
) -> str:
    """Re-attach stripped outer HTML and ASS wrappers in reverse order (innermost to outermost)."""
    s = text
    for kind, prefix, suffix in reversed(wrappers):
        if kind == "ass":
            if prefix and not s.startswith(prefix):
                s = f"{prefix}{s}"
        elif kind == "html":
            if prefix and suffix and not s.startswith(prefix) and not s.endswith(suffix):
                s = f"{prefix}{s}{suffix}"
    return s


def _build_label_token_pattern(
    all_pattern: str,
    short_pattern: str,
    prose_pattern: str,
) -> str:
    """Build a case-sensitive label token regex:
    - Bracketed labels match case-insensitively with optional ':' or '='.
    - Unbracketed short codes require exact UPPERCASE and ':'/'=' or spaced ' - '.
    - Unbracketed prose labels match case-insensitively with ':'/'=' or spaced ' - '.
    """
    parts: List[str] = []
    if all_pattern:
        parts.append(rf"(?i:\[(?:{all_pattern})\])\s*[:=]?\s*")
    if short_pattern:
        parts.append(rf"(?:{short_pattern})(?:\s*[:=]\s*|\s+-\s+)")
    if prose_pattern:
        parts.append(rf"(?i:(?:{prose_pattern}))(?:\s*[:=]\s*|\s+-\s+)")
    return "(?:" + "|".join(parts) + ")"


def _build_labeled_pair_pattern(
    src_label_pat: str,
    tgt_label_pat: str,
    *,
    multiline: bool,
) -> re.Pattern:
    """Compile a shared source/target labeled-pair matcher for Step 1 or Step D."""
    if multiline:
        return re.compile(
            rf"(?:^|[\r\n])\s*{src_label_pat}(.*?)(?:\s*\|\s*|\s+){tgt_label_pat}(.*)$",
            re.DOTALL,
        )
    return re.compile(
        rf"(?:^|\s*\|\s*|\s+){src_label_pat}(.*?)(?:\s*\|\s*|\s+){tgt_label_pat}(.*)$",
    )


def _source_guards_labeled_pair(
    src_text: Optional[str],
    candidate_text: str,
    pair_pattern: re.Pattern,
) -> bool:
    """Return True when source text matches the candidate or itself contains a labeled pair."""
    if not src_text:
        return False
    src_clean, _ = _strip_outer_html_and_ass(src_text)
    if not src_clean:
        return False
    if _norm_segment_for_compare(src_clean) == _norm_segment_for_compare(candidate_text):
        return True
    return bool(pair_pattern.search(src_clean))


_WHITESPACE_RE = re.compile(r"\s+")
_SRT_TIMECODE_RE = re.compile(r'^\s*\d{2}:\d{2}:\d{2}[,\.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,\.]\d{3}')
_ARROW_DELIMITER_RE = re.compile(r'(?<!\d{2}:\d{2}:\d{2})\s*(?:->|=>|→)\s*(?!\d{2}:\d{2}:\d{2})')
_SOURCE_SEP_RE = re.compile(r'^(?:\s*(?:->|=>|→)\s*|\s+[:=/|\-]\s+)(.*)$')
_LEADING_COLON_EQ_RE = re.compile(r'^[:=]+\s*')


class _TargetLangSanitizerPatterns(NamedTuple):
    has_target_lang: bool
    leak_code: str
    active_target_script: Optional[re.Pattern]
    step_g_expected_script: Optional[re.Pattern]
    labeled_block_pattern: re.Pattern
    line_labeled_pattern: re.Pattern
    bracket_label_pattern: re.Pattern
    short_code_label_pattern: Optional[re.Pattern]
    prose_label_pattern: Optional[re.Pattern]


@lru_cache(maxsize=128)
def _get_target_lang_sanitizer_patterns(
    clean_target_lang: str,
    clean_target_code: str,
) -> _TargetLangSanitizerPatterns:
    """Build and cache target-language label regexes for ``sanitize_translation_text``."""
    has_target_lang = bool(clean_target_lang or clean_target_code)
    if clean_target_code:
        leak_code = "el" if is_greek_code(clean_target_code) else to_code(clean_target_code)
    elif clean_target_lang:
        leak_code = to_code(clean_target_lang)
    else:
        leak_code = ""

    # Build language labels scoped to the active target language (Greek fallback only when unspecified)
    if has_target_lang:
        raw_labels: List[str] = ["Target", "Translation", "TGT"]
        if clean_target_lang:
            raw_labels.append(clean_target_lang)
        if clean_target_code:
            raw_labels.append(clean_target_code)
        elif leak_code:
            raw_labels.append(leak_code)
        profile = get_profile(leak_code or clean_target_code or clean_target_lang)
        if profile is not None and profile.name:
            raw_labels.append(profile.name)
            if "(" in profile.name:
                raw_labels.append(profile.name.split("(", 1)[0].strip())
    else:
        raw_labels = ["EL", "Greek", "Target", "Translation", "TGT"]

    lang_labels = [re.escape(lbl) for lbl in dict.fromkeys(raw_labels) if lbl]
    lang_labels_pattern = "|".join(lang_labels)

    # Partition labels for Step G: short codes require exact uppercase unless bracketed
    short_code_labels: List[str] = []
    prose_labels: List[str] = []
    for lbl in dict.fromkeys(raw_labels):
        if not lbl:
            continue
        if _SHORT_CODE_LABEL_RE.fullmatch(lbl):
            short_code_labels.append(lbl.upper())
        else:
            prose_labels.append(lbl)
    short_code_labels = list(dict.fromkeys(short_code_labels))
    prose_labels = list(dict.fromkeys(prose_labels))

    short_code_pattern = "|".join(re.escape(lbl) for lbl in short_code_labels)
    prose_pattern = "|".join(re.escape(lbl) for lbl in prose_labels)

    # Expected non-Latin target script (None for Latin-script targets like Spanish/German/Italian)
    active_target_script = _target_script(leak_code) if has_target_lang else None
    step_g_expected_script = active_target_script if has_target_lang else _target_script("el")

    src_all_pattern = "|".join(
        re.escape(lbl) for lbl in (*_SOURCE_SHORT_CODE_LABELS, *_SOURCE_PROSE_LABELS)
    )
    src_short_pattern = "|".join(re.escape(lbl) for lbl in _SOURCE_SHORT_CODE_LABELS)
    src_prose_pattern = "|".join(re.escape(lbl) for lbl in _SOURCE_PROSE_LABELS)

    src_label_token = _build_label_token_pattern(src_all_pattern, src_short_pattern, src_prose_pattern)
    tgt_label_token = _build_label_token_pattern(lang_labels_pattern, short_code_pattern, prose_pattern)

    # 1. Block-level labeled pairs (e.g. EN: ... \n EL: ...)
    labeled_block_pattern = _build_labeled_pair_pattern(src_label_token, tgt_label_token, multiline=True)
    line_labeled_pattern = _build_labeled_pair_pattern(src_label_token, tgt_label_token, multiline=False)
    bracket_label_pattern = re.compile(
        rf'^(\[(?:{lang_labels_pattern})\]\s*[:=]?\s*)(.+)$',
        flags=re.IGNORECASE,
    )
    short_code_label_pattern = (
        re.compile(rf'^((?:{short_code_pattern})(?:\s*[:=]\s*|\s+-\s+))(.+)$')
        if short_code_pattern
        else None
    )
    prose_label_pattern = (
        re.compile(
            rf'^((?:{prose_pattern}))(?:\s*[:=]\s*|\s+-\s+)(.+)$',
            flags=re.IGNORECASE,
        )
        if prose_pattern
        else None
    )

    return _TargetLangSanitizerPatterns(
        has_target_lang=has_target_lang,
        leak_code=leak_code,
        active_target_script=active_target_script,
        step_g_expected_script=step_g_expected_script,
        labeled_block_pattern=labeled_block_pattern,
        line_labeled_pattern=line_labeled_pattern,
        bracket_label_pattern=bracket_label_pattern,
        short_code_label_pattern=short_code_label_pattern,
        prose_label_pattern=prose_label_pattern,
    )


def _has_latin_letter(text: str) -> bool:
    for ch in text:
        if ch.isalpha():
            name = unicodedata.name(ch, "")
            if "LATIN" in name:
                return True
    return False


def _has_non_latin_letter(text: str) -> bool:
    for ch in text:
        if ch.isalpha():
            name = unicodedata.name(ch, "")
            if name and "LATIN" not in name:
                return True
    return False


def _norm_segment_for_compare(text: str) -> str:
    """Normalize a line or arrow segment for source/duplicate comparison."""
    vis = _visible(text or "").strip()
    for q_open, q_close in (('"', '"'), ("'", "'"), ('“', '”')):
        if len(vis) >= 2 and vis.startswith(q_open) and vis.endswith(q_close):
            vis = vis[1:-1].strip()
    return _WHITESPACE_RE.sub(" ", vis).casefold()


_OUTER_QUOTE_PAIRS = (('"', '"'), ("'", "'"), ('“', '”'), ('‘', '’'), ('«', '»'))
_APOSTROPHE_RE = re.compile(r"(?<=\w)['’](?=\w)")


def _has_outer_quotes(text: Optional[str]) -> bool:
    """True when one pair of quotation marks wraps the whole line (inside its outer markup), rather than two
    quotes that only start and end it ('"Yes", he said, "no"')."""
    if not text:
        return False
    s, _ = _strip_outer_html_and_ass(text)
    for q_open, q_close in _OUTER_QUOTE_PAIRS:
        if len(s) > 2 and s.startswith(q_open) and s.endswith(q_close):
            inner = _APOSTROPHE_RE.sub("", s[1:-1])
            return bool(inner.strip()) and q_open not in inner and q_close not in inner
    return False


def sanitize_translation_text(
    text: str,
    source_text: Optional[str] = None,
    target_lang: Optional[str] = None,
    target_lang_code: Optional[str] = None,
) -> str:
    """Detect and strip any dual source/target formatting from translation output.
    
    Protects against LLM prompt leaks where translations are emitted as:
    - 'How are you -> Πως είσαι'
    - 'source => target' or 'source → target'
    - 'EN: How are you EL: Πως είσαι' or 'EN: ... \\n EL: ...'
    - 'English: How are you | Greek: Πως είσαι'
    - 'Source: How are you - Target: Πως είσαι'
    - 'EL: Πως είσαι' or 'Target: Πως είσαι'
    - '<i>An E-rank hunter...</i> -> <i>Ένας κυνηγός...</i>'
    - '{\\an8}Source -> {\\an8}Target'

    Also strips prompt text that leaked in place of a translation (``utils.text_repair.salvage_leak``):
    a work-file prefix ('12| Γεια'), an echoed '[prev] ...' marker, a 'EN: ... CORRECTED: ...' reviewer
    block, an episode summary. What is salvageable is kept; a leak with nothing of a translation in it
    gives "", which every caller treats as an untranslated line (the model path retries it, the export
    leaves it blank, the agent audit lists it as a gap) rather than storing another line's text.
    """
    if not text or not isinstance(text, str):
        return text or ""

    val = text.strip()
    if not val:
        return ""

    # Guard: Do not modify valid subtitle timecodes
    if _SRT_TIMECODE_RE.match(val):
        return val

    # Leaked prompt text is no translation. Without a source line the checks that need it are skipped.
    clean_target_lang = (target_lang or "").strip()
    clean_target_code = (target_lang_code or "").strip()
    lang_patterns = _get_target_lang_sanitizer_patterns(clean_target_lang, clean_target_code)
    has_target_lang = lang_patterns.has_target_lang
    leak_code = lang_patterns.leak_code

    # Unwrap cue-wide outer HTML and ASS markup before leak salvage, Step 1, and multi-line splitting
    cue_val, cue_wrappers = _strip_outer_html_and_ass(val)
    cue_source: Optional[str] = None
    if source_text is not None:
        cue_source, _ = _strip_outer_html_and_ass(source_text)

    leak = salvage_leak(cue_val, cue_source, leak_code)
    if leak:
        cue_val = leak[1].strip()
        if not cue_val:
            return ""
        cue_val, extra_wrappers = _strip_outer_html_and_ass(cue_val)
        if extra_wrappers:
            cue_wrappers.extend(extra_wrappers)

    active_target_script = lang_patterns.active_target_script
    step_g_expected_script = lang_patterns.step_g_expected_script

    # 1. Block-level labeled pairs (e.g. EN: ... \n EL: ...)
    m = lang_patterns.labeled_block_pattern.search(cue_val)
    if m and not _source_guards_labeled_pair(cue_source, cue_val, lang_patterns.labeled_block_pattern):
        target_cand = m.group(2).strip()
        if target_cand:
            cue_val = target_cand

    def _sanitize_line(line: str, s_line: Optional[str] = None) -> str:
        s = line.strip()
        if not s:
            return ""
        if _SRT_TIMECODE_RE.match(s):
            return s

        source_quoted = _has_outer_quotes(s_line)
        source_has_arrow = bool(s_line) and any(arrow in s_line for arrow in ("->", "=>", "→"))
        outer_quotes: Optional[Tuple[str, str]] = None   # taken off in Step A, put back when the source has them

        # A. Strip outer quotes wrapping the whole line first
        # Only if the opening quote is not closed before an arrow (or inside the line when there is no arrow)
        for q_open, q_close in (('"', '"'), ("'", "'"), ('“', '”')):
            if source_quoted and source_has_arrow:
                break   # the arrow is the source's own: Step E compares the line with the quoted source
            if s.startswith(q_open) and s.endswith(q_close) and len(s) >= 2:
                inner = s[1:-1]
                arrow_indices = [inner.find(a) for a in ("->", "=>", "→") if inner.find(a) != -1]
                if arrow_indices:
                    first_arrow = min(arrow_indices)
                    if inner.find(q_close, 0, first_arrow) != -1:
                        break
                elif q_open in inner or q_close in inner:
                    break
                s = inner.strip()
                if source_quoted and s:
                    outer_quotes = (q_open, q_close)
                break

        # B & C. Outer HTML tag wrapping and ASS override tag prefixes in any order
        s, line_wrappers = _strip_outer_html_and_ass(s)
        before_leak_steps = s

        s_line_clean = s_line.strip() if s_line else ""
        if s_line_clean:
            s_line_clean = _LEADING_ASS_PREFIX_RE.sub("", s_line_clean).strip()

        # D. In-line labeled pair: EN: ... EL: ...
        lm = lang_patterns.line_labeled_pattern.search(s)
        if lm and not _source_guards_labeled_pair(s_line_clean, s, lang_patterns.line_labeled_pattern):
            cand = lm.group(2).strip()
            if cand:
                s = cand

        # E. Arrow delimiters: '->', '=>', '→'
        # Split only when positive leak evidence exists.
        s_has_arrow = any(arrow in s_line_clean for arrow in ("->", "=>", "→")) if s_line_clean else False

        if _ARROW_DELIMITER_RE.search(s):
            if s_has_arrow:
                # Source itself contains an arrow: split only if the line literally starts with
                # the echoed source followed by an arrow delimiter.
                echo_m = re.match(
                    rf'^{re.escape(s_line_clean)}\s*(?:->|=>|→)\s*(.+)$',
                    s,
                    re.IGNORECASE,
                )
                if echo_m and echo_m.group(1).strip():
                    s = echo_m.group(1).strip()
            else:
                parts = _ARROW_DELIMITER_RE.split(s)
                if len(parts) >= 2:
                    left_part = parts[0].strip()
                    right_part = parts[-1].strip()
                    if right_part:
                        left_norm = _norm_segment_for_compare(left_part)
                        right_norm = _norm_segment_for_compare(right_part)
                        src_norm = _norm_segment_for_compare(s_line_clean) if s_line_clean else ""

                        left_matches_source = bool(src_norm and left_norm and left_norm == src_norm)
                        identical_segments = bool(left_norm and left_norm == right_norm)

                        # Cross-script transition (Latin -> non-Latin target script)
                        left_vis = _visible(left_part)
                        right_vis = _visible(right_part)
                        if has_target_lang and active_target_script is None:
                            # Explicitly Latin-script target (es/de/it/fr/en): no cross-script transition expected
                            cross_script = False
                        elif active_target_script is not None:
                            cross_script = (
                                _has_latin_letter(left_vis)
                                and not _has_non_latin_letter(left_vis)
                                and bool(active_target_script.search(right_vis))
                            )
                        else:
                            cross_script = (
                                _has_latin_letter(left_vis)
                                and not _has_non_latin_letter(left_vis)
                                and _has_non_latin_letter(right_vis)
                            )

                        if left_matches_source or identical_segments or cross_script:
                            s = right_part

        # F. If s_line_clean is provided and matches the start of s
        if s_line_clean and not s_has_arrow:
            s_norm = s_line_clean.strip('"\'').strip()
            if len(s_norm) >= 3 and s.lower().startswith(s_norm.lower()):
                rem = s[len(s_norm):]
                sep_m = _SOURCE_SEP_RE.match(rem)
                if sep_m and sep_m.group(1).strip():
                    s = sep_m.group(1).strip()

        # G. Strip leading single target labels:
        #   - Bracketed labels ([EL], [es], [Target]) match case-insensitively and preserve trailing '-' dialogue dashes.
        #   - Unbracketed short codes (EL, ES, DE, IT, TGT) require exact UPPERCASE matching.
        #   - Hyphen delimiters require whitespace on BOTH sides so hyphenated words/stutters never match.
        #   - Unbracketed prose labels (Target:, Greek:, Translation:) are guarded against valid dialogue prefixes.
        bracket_m = lang_patterns.bracket_label_pattern.match(s)
        if bracket_m:
            prefix_txt, rem_txt = bracket_m.group(1), bracket_m.group(2).strip()
            if rem_txt and not (s_line_clean and s_line_clean.lower().startswith(prefix_txt.strip().lower())):
                s = rem_txt
        else:
            stripped_short = False
            if lang_patterns.short_code_label_pattern is not None:
                short_m = lang_patterns.short_code_label_pattern.match(s)
                if short_m:
                    prefix_txt, rem_txt = short_m.group(1), short_m.group(2).strip()
                    if rem_txt and not (s_line_clean and s_line_clean.lower().startswith(prefix_txt.strip().lower())):
                        s = rem_txt
                        stripped_short = True

            if not stripped_short and lang_patterns.prose_label_pattern is not None:
                prose_m = lang_patterns.prose_label_pattern.match(s)
                if prose_m:
                    label_txt = prose_m.group(1)
                    rem_txt = prose_m.group(2).strip()
                    source_has_same_prefix = bool(
                        s_line_clean and (
                            s_line_clean.casefold() == s.casefold()
                            or re.match(
                                rf'^{re.escape(label_txt)}(?:\s*[:=]|\s+-\s+)',
                                s_line_clean,
                                flags=re.IGNORECASE,
                            )
                        )
                    )
                    if rem_txt and not source_has_same_prefix:
                        if step_g_expected_script is not None:
                            if step_g_expected_script.search(_visible(rem_txt)):
                                s = rem_txt
                        elif s_line_clean:
                            s = rem_txt

        # H. Strip stray leading colons or equals (PRESERVING leading '-' for dialogue dashes!)
        s = _LEADING_COLON_EQ_RE.sub('', s).strip()

        # I. Clean up matched outer quotes around target candidate (preserving multi-phrase quotes and unmatched edge
        # quotes), unless the source line is quoted too
        for q_open, q_close in () if source_quoted else (('"', '"'), ("'", "'"), ('“', '”')):
            if s.startswith(q_open) and s.endswith(q_close) and len(s) >= 2:
                inner = s[1:-1]
                if q_open not in inner and q_close not in inner:
                    s = inner.strip()

        # J. Re-attach stripped wrappers in reverse order (inverse of Steps B/C)
        candidate = s
        s = _reattach_outer_html_and_ass(s, line_wrappers)

        # K. Put back the quotes of Step A, unless what a leak left behind came with its own
        if outer_quotes and candidate and (candidate == before_leak_steps or not _has_outer_quotes(candidate)):
            s = f"{outer_quotes[0]}{s}{outer_quotes[1]}"

        return s

    # 2. Multi-line support: sanitize each line independently
    if "\n" in cue_val:
        lines = cue_val.split("\n")
        src_lines = cue_source.split("\n") if cue_source and "\n" in cue_source else [cue_source] * len(lines) if cue_source else [None] * len(lines)
        cleaned_lines = []
        for i, l in enumerate(lines):
            sl = src_lines[i] if i < len(src_lines) else None
            cleaned_lines.append(_sanitize_line(l, s_line=sl))
        out = "\n".join(cleaned_lines)
    else:
        out = _sanitize_line(cue_val, s_line=cue_source)
    out = _reattach_outer_html_and_ass(out, cue_wrappers)
    if is_greek_code(leak_code):
        out = greek_question_marks(out)
    return out


_GREEK_LETTER = re.compile(r"[\u0370-\u03FF\u1F00-\u1FFF]")
_GREEK_WORD_FULL_RE = re.compile(r"^[\u0370-\u03FF\u1F00-\u1FFF]+$")
_TAG_OR_OVERRIDE = re.compile(r"(\{[^}]*\}|<[^>]+>)")
_PROPER_NOUN_GLOSSARY_TYPES = frozenset({"character", "person", "name", "location", "place"})


def _count_greek_tonos(word: str) -> int:
    """Count tonos/accent combining marks in a Greek token (2+ indicates enclitic double stress)."""
    nfd = unicodedata.normalize("NFD", word)
    return sum(1 for ch in nfd if ch in _TONOS_MARKS)


def _is_proper_noun_glossary_entry(entry: Dict, src: str, tgt: str) -> bool:
    """Return True if a single-word Greek glossary entry represents a proper noun/name
    eligible for deterministic tonos sync (never common lowercase nouns)."""
    if not src or not tgt:
        return False
    if not (tgt[0].isupper() and not tgt.isupper()):
        return False
    if len(tgt) < 2 or not _GREEK_WORD_FULL_RE.fullmatch(tgt):
        return False
    # Require a properly single-accented multi-syllable Greek target
    if _count_greek_tonos(tgt) != 1 or len(greek_syllable_nuclei(tgt)) < 2:
        return False

    unaccented_tgt = strip_accents_and_normalize(tgt).lower()
    if unaccented_tgt in _COMMON_GREEK_WORDS:
        return False

    entry_type = (entry.get("type") or "").strip().lower()
    if entry_type:
        return entry_type in _PROPER_NOUN_GLOSSARY_TYPES

    # When type is omitted, require capitalized non-everyday source term
    from utils.glossary_judgment import COMMON_WORDS
    src_words = re.findall(r"[A-Za-z]+", src)
    if not src_words or not src[0].isupper():
        return False
    if len(src_words) == 1 and src_words[0].lower() in COMMON_WORDS:
        return False
    return True


def prepare_glossary_tonos(glossary: Optional[Dict]) -> Tuple[Dict[str, Set[str]], List[Tuple[str, str, str, bool]]]:
    """What ``sync_glossary_greek_tonos`` needs from the glossary, once for many lines: every single-word Greek
    target by its unaccented form (to detect collisions), and the proper nouns ``(key, source, target, case_sensitive)``."""
    targets_by_key: Dict[str, Set[str]] = {}
    candidates: List[Tuple[str, str, str, bool]] = []
    for entry in (glossary or {}).get("terms") or []:
        if not isinstance(entry, dict) or entry.get("keep_original", False):
            continue
        src = (entry.get("term") or "").strip()
        tgt = unicodedata.normalize("NFC", (entry.get("translation") or "").strip())
        if not src or not tgt or not _GREEK_WORD_FULL_RE.fullmatch(tgt):
            continue
        key = _strip_greek_tonos_only(tgt).lower()
        targets_by_key.setdefault(key, set()).add(tgt.lower())
        if _is_proper_noun_glossary_entry(entry, src, tgt):
            candidates.append((key, src, tgt, bool(entry.get("case_sensitive", False))))
    return targets_by_key, candidates


def sync_glossary_greek_tonos(
    source_text: str,
    target_text: str,
    glossary: Optional[Dict],
    target_lang: str = "el",
    prepared: Optional[Tuple[Dict[str, Set[str]], List[Tuple[str, str, str, bool]]]] = None,
) -> str:
    """Deterministically snap Greek proper-noun tonos in ``target_text`` to the project glossary.

    Pure and idempotent. Strictly guarded to avoid corrupting Greek minimal pairs
    (e.g. ``νόμος``/``νομός``) or enclitic double-stress forms (``ο δάσκαλός μου``):
    - Active ONLY for Greek targets (``is_greek_code(target_lang)``).
    - Applies ONLY to single-word proper-noun/name glossary targets (never common lowercase nouns).
    - Applies ONLY when:
      (i) ``source_text`` contains the glossary source term on whole-word boundaries,
      (ii) the candidate token in ``target_text`` differs from the glossary target ONLY in
           tonos placement (identical unaccented lowercase letters),
      (iii) exactly ONE glossary target maps to that unaccented form (no ambiguity),
      (iv) the candidate token is NOT ALL-CAPS (and is capitalized), and
      (v) the candidate token does NOT carry a double accent (enclitic stress).

    ``prepared``: ``prepare_glossary_tonos(glossary)``, for callers with many lines.
    """
    if not source_text or not target_text or not glossary:
        return target_text
    if not is_greek_code(target_lang):
        return target_text

    targets_by_key, candidates = prepared if prepared is not None else prepare_glossary_tonos(glossary)
    if not candidates:
        return target_text

    plain_source = strip_subtitle_markup(source_text)
    if not plain_source:
        return target_text

    # Build active map for unambiguous proper-noun targets whose source term appears in source_text
    active_map: Dict[str, str] = {}
    source_lower = plain_source.lower()
    for key, src, canonical_tgt, cs in candidates:
        if src.isascii() and src.lower() not in source_lower:
            continue   # cheap: spares a regex per glossary term and line
        if len(targets_by_key.get(key, ())) != 1:
            continue
        flags = 0 if cs else re.IGNORECASE
        src_pat = re.compile(rf"(?<!\w){re.escape(src)}(?:['’]s)?(?!\w)", flags=flags)
        if src_pat.search(plain_source):
            active_map[key] = canonical_tgt

    if not active_map:
        return target_text

    tokens = _tokenize_preserving_markup(target_text)
    changed = False
    out_tokens: List[str] = []

    for token, is_markup in tokens:
        if is_markup or not token or not _GREEK_WORD_FULL_RE.fullmatch(token):
            out_tokens.append(token)
            continue
        # (iv) Skip ALL-CAPS and non-capitalized common tokens
        if token.isupper() or not token[0].isupper():
            out_tokens.append(token)
            continue
        # (v) Skip double-accented enclitic forms (e.g. "δάσκαλός")
        if _count_greek_tonos(token) >= 2:
            out_tokens.append(token)
            continue

        norm_tok = unicodedata.normalize("NFC", token)
        key = _strip_greek_tonos_only(norm_tok).lower()
        canonical = active_map.get(key)
        if canonical and norm_tok != canonical:
            out_tokens.append(canonical)
            changed = True
        else:
            out_tokens.append(token)

    return "".join(out_tokens) if changed else target_text


def greek_question_marks(text: str) -> str:
    """Greek writes the question mark as ';'. A Latin '?' in a line that is mostly Greek becomes ';' (ASS
    override blocks and HTML tags are left alone); a line that is mostly Latin letters is not touched."""
    if not text or "?" not in text:
        return text
    parts = _TAG_OR_OVERRIDE.split(text)
    plain = "".join(p for p in parts if p[:1] not in ("{", "<"))
    greek = len(_GREEK_LETTER.findall(plain))
    if not greek or greek <= len(re.findall(r"[A-Za-z]", plain)):
        return text
    return "".join(part if part[:1] in ("{", "<") else part.replace("?", ";") for part in parts)
