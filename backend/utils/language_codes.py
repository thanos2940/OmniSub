"""
Centralized language-code utilities — the single source of truth.

Converts human-readable target-language names (e.g. "Greek") to ISO-639-1
codes (e.g. "el"), builds output subtitle filenames, and matches subtitle
files on disk by language. This replaces previously-divergent copies in:

  - routers/episodes.py            (LANG_CODES / _lang_code / _output_filename)
  - services/background_worker.py  (get_lang_code)
  - services/translation_service.py(auto_export inline mapping)
  - integrations/subtitle_scanner.py (_LANG_VARIANTS / _matches_language)
  - routers/integrations.py        (_build_arr_engine lang_codes dict)

The previous `name[:2]` fallback was the cause of a serious bug: e.g. for
"Spanish" it produced "sp" (writing `<stem>.sp.srt`) while the scanner looked
for `<stem>.es.srt`, so a translated subtitle was never detected as present
and the episode was re-translated forever.
"""

import re
from typing import Dict, Optional, Set, Tuple

from utils.language_profiles import (
    LEGACY_CODE_ALIASES,
    PROFILES,
    all_base_profiles,
    all_variant_profiles,
    get_profile,
)

# Human-readable name -> ISO-639-1 code. One English name per code: reverse lookups (code -> name) use it,
# and it is the name the settings store and the prompts say ("translating from English into Greek").
LANG_CODES: Dict[str, str] = {p.name: p.iso639_1 for p in all_base_profiles()}

# Other ways people write a language (native names, variants) -> code. Matched case-insensitively.
_ALIASES: Dict[str, str] = {
    alias: p.iso639_1
    for p in PROFILES.values()
    for alias in p.native_names
}
_ALIASES.update({
    "portuguese (brazil)": "pt",
    "brazilian portuguese": "pt",
    "latin american spanish": "es",
})

# Lowercase code -> set of lowercase filename variants used for on-disk
# matching. Includes the 639-1 code, common 639-2 (B/T) codes, legacy codes and the
# English name, mirroring how *arr names subtitle files. A regional variant ("pt-br")
# has only its own tags, so it never matches its base language or a sibling variant.
LANG_VARIANTS: Dict[str, Set[str]] = {
    p.iso639_1: {p.iso639_1, *p.iso639_2, p.name.lower()}
    for p in all_base_profiles()
}
for _alias, _code in LEGACY_CODE_ALIASES.items():
    LANG_VARIANTS[_code].add(_alias)
_REGIONAL_VARIANTS: Dict[str, Set[str]] = {
    p.code.lower(): {p.code.lower(), p.code.lower().replace("-", "_")}
    for p in all_variant_profiles()
}
LANG_VARIANTS.update(_REGIONAL_VARIANTS)

_LANG_TAG_RE = re.compile(
    r"\.(?:" + "|".join(sorted(re.escape(t) for tags in _REGIONAL_VARIANTS.values() for t in tags)) + r"|[a-z]{2,3})$",
    re.IGNORECASE,
)

# All known ISO-639-1 codes, for fast "is this already a code?" checks.
_KNOWN_CODES: Set[str] = set(LANG_CODES.values())


def to_code(name_or_code: str) -> str:
    """Resolve a language name ("Greek") or code ("el") to an ISO-639-1 code.

    Resolution order:
      1. Exact name match (case-insensitive) in LANG_CODES.
      2. The input is already a known 2-letter code.
      3. Substring/prefix match against known names.
      4. Last-resort fallback: first two characters lowercased.
    """
    if not name_or_code:
        return "xx"
    lower = " ".join(name_or_code.strip().lower().split())

    for name, code in LANG_CODES.items():
        if name.lower() == lower:
            return code

    if lower in _ALIASES:
        return _ALIASES[lower]

    if lower in _KNOWN_CODES:
        return lower

    # A locale tag ("el-GR", "pt_BR", "zh-Hant") or a three-letter code ("ell", "gre", "spa").
    m = re.match(r"^([a-z]{2,3})(?:[-_][a-z0-9]{2,8})*$", lower)
    if m:
        base = m.group(1)
        if base in _KNOWN_CODES:
            return base
        for code, variants in LANG_VARIANTS.items():
            if base in variants:
                return code

    # "Greek (Modern)", "Portuguese (Brazil)", "Ελληνικά (Greek)": the longest known name inside it.
    names = sorted([*((n.lower(), c) for n, c in LANG_CODES.items()), *_ALIASES.items()], key=lambda nc: -len(nc[0]))
    for name, code in names:
        if len(name) >= 4 and name in lower:
            return code
    for name, code in names:   # an abbreviation of a name ("Port", "Gree")
        if len(lower) >= 3 and name.startswith(lower):
            return code

    return lower[:2]


def resolve_target_language(
    project_target_language: Optional[str],
    requested_lang: Optional[str] = None,
    requested_name: Optional[str] = None,
    *,
    default_primary: str = "Greek",
) -> Tuple[str, str, bool]:
    """Resolve ``(target_code, target_name, is_primary)`` for a translation request or queue item.

    Backed by ``language_profiles.get_profile`` so secondary language codes
    without an explicit ``requested_name`` resolve to their canonical language
    name instead of silently falling back to the project's primary language.
    """
    primary_raw = (project_target_language or "").strip() or default_primary
    primary_profile = get_profile(primary_raw)
    primary_code = primary_profile.code if primary_profile is not None else to_code(primary_raw)
    primary_name = primary_raw

    raw_lang = (requested_lang or "").strip()
    raw_name = (requested_name or "").strip()

    if not raw_lang and not raw_name:
        return primary_code, primary_name, True

    if raw_lang:
        lang_profile = get_profile(raw_lang)
        target_code = lang_profile.code if lang_profile is not None else raw_lang
    else:
        lang_profile = get_profile(raw_name)
        target_code = lang_profile.code if lang_profile is not None else to_code(raw_name)

    is_primary = target_code.lower() == primary_code.lower()
    if is_primary:
        return primary_code, (raw_name or primary_name), True

    if raw_name:
        target_name = raw_name
    elif lang_profile is not None:
        target_name = lang_profile.name
    else:
        target_name = target_code

    return target_code, target_name, False


def variants_for(code: str) -> Set[str]:
    """Return the lowercase filename variants for a language code."""
    normalized = (code or "").strip().lower().replace("_", "-")
    return LANG_VARIANTS.get(normalized, {normalized})


def strip_lang_tag(stem: str) -> str:
    """Remove a trailing language tag from a filename stem: 2-3 letters, or a known regional tag.

    e.g. "Show.S01E01.en" -> "Show.S01E01", "Show.S01E01.pt-BR" -> "Show.S01E01"
    (a release token such as ".WEB-DL" stays)
    """
    return _LANG_TAG_RE.sub("", stem)


# ISO 639-2/B codes that differ from the 639-2/T ones (the bibliographic codes some players and libraries prefer).
_ISO639_2B = {"el": "gre", "de": "ger", "fr": "fre", "zh": "chi", "nl": "dut", "cs": "cze", "sk": "slo",
              "ro": "rum", "fa": "per", "sq": "alb", "hy": "arm", "eu": "baq", "ka": "geo", "is": "ice",
              "mk": "mac", "ms": "may", "my": "bur", "cy": "wel", "bo": "tib", "mi": "mao"}
LANG_STYLES = ("iso639_1", "iso639_2b", "iso639_2t")


def file_lang_tag(code: str, style: str = None) -> str:
    """The language part of a subtitle file name written next to a video, in the chosen style (setting
    ``subtitle_lang_style``): ``el`` (ISO 639-1, the default; regional variants keep their region, ``pt-BR``),
    ``gre`` (ISO 639-2/B) or ``ell`` (ISO 639-2/T). Detection on disk accepts every style (LANG_VARIANTS), so
    changing it never makes Omnisub translate an episode again."""
    if style is None:
        try:
            from utils.storage import load_global_config
            style = load_global_config().get("subtitle_lang_style") or "iso639_1"
        except Exception:
            style = "iso639_1"
    if not code or style not in ("iso639_2b", "iso639_2t"):
        return code
    base = code.split("-")[0].lower()
    profile = next((p for p in all_base_profiles() if p.iso639_1 == base), None)
    if profile is None or not profile.iso639_2:
        return code
    t_code = next((c for c in profile.iso639_2 if c != _ISO639_2B.get(base)), profile.iso639_2[0])
    return _ISO639_2B.get(base, t_code) if style == "iso639_2b" else t_code


def file_lang_tags(code: str) -> set:
    """Every style's tag for ``code`` (to find a file Omnisub may have written under another style)."""
    return {file_lang_tag(code, s) for s in LANG_STYLES}


def output_filename(stem: str, code: str, ext: str = "srt") -> str:
    """Build "<stem>.<code>.<ext>", stripping any existing language tag on the stem."""
    return f"{strip_lang_tag(stem)}.{code}.{ext}"


def output_filename_from_original(original_filename: str, code: str) -> str:
    """Convert a source subtitle filename to the target-language filename.

    e.g. "Show.S01E01.en.srt" + "el" -> "Show.S01E01.el.srt"
         "Show.S01E01.srt"    + "el" -> "Show.S01E01.el.srt"
         "Show.S01E01.ass"    + "el" -> "Show.S01E01.el.ass"
    """
    lower = original_filename.lower()
    ext = "srt"
    base = original_filename
    for supported_ext in [".srt", ".ass", ".ssa"]:
        if lower.endswith(supported_ext):
            ext = supported_ext[1:]
            base = original_filename[:-len(supported_ext)]
            break
    return f"{strip_lang_tag(base)}.{code}.{ext}"


NEUTRAL_SUBTITLE_TAGS: Set[str] = {"default", "full", "dialogue", "clean", "hi", "cc"}


def matches_language(filename: str, stem: str, code: str) -> bool:
    """Check if a subtitle filename matches a media stem and language code.

    Matches "<stem>.<variant>[.<neutral>].<ext>" for any known variant of ``code``,
    optional neutral/HI tags (``default``, ``full``, ``dialogue``, ``clean``, ``hi``, ``cc``),
    and supported extension (.srt, .ass, .ssa). A bare "<stem>.<ext>" (no language tag)
    is accepted only when matching English, preserving the historic source-language convention.
    """
    filename_lower = filename.lower()
    stem_lower = stem.lower()

    if not filename_lower.startswith(stem_lower):
        return False

    matched_ext = None
    for ext in [".srt", ".ass", ".ssa"]:
        if filename_lower.endswith(ext):
            matched_ext = ext
            break

    if not matched_ext:
        return False

    remaining = filename_lower[len(stem_lower):-len(matched_ext)]  # part between stem and extension
    if code == "en" and remaining == "":
        return True
    if not remaining.startswith("."):
        return False

    tokens = [t for t in remaining[1:].split(".") if t]
    if not tokens:
        return False

    variants = variants_for(code)
    has_lang = any(t in variants for t in tokens)
    if not has_lang:
        return False
    allowed = variants | NEUTRAL_SUBTITLE_TAGS
    return all(t in allowed for t in tokens)
