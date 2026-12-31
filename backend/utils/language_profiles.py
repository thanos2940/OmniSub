"""
Canonical language profiles — the single source of truth for all supported
languages and regional variants.

Replaces previously divergent ``_TARGET_SCRIPTS``, ``_NON_LATIN_TARGETS``,
``_COMPACT_TARGETS``, and code/variant tables across:

  - utils/language_codes.py
  - utils/script_guard.py
  - utils/qc_funnel.py
  - utils/text_repair.py
  - utils/subtitle_conformance.py
  - utils/line_alignment.py
  - utils/translation_rules.py
  - services/agent_workspace.py
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, FrozenSet, List, Optional, Tuple


@dataclass(frozen=True)
class LanguageProfile:
    """Metadata and linguistic/formatting defaults for a target language."""

    code: str
    iso639_1: str
    iso639_2: Tuple[str, ...]
    name: str
    native_names: Tuple[str, ...] = ()
    scripts: FrozenSet[str] = frozenset({"LATIN"})
    script_pattern: Optional[str] = None
    rtl: bool = False
    space_delimited: bool = True
    has_case: bool = True
    compact: bool = False
    max_cps: float = 17.0
    max_cpl: int = 42
    terminal_punct: str = ".!?…"
    break_punct: str = ".!?;:,…»\"')"
    codepages: Tuple[str, ...] = ("cp1252",)
    gendered: bool = False
    is_variant: bool = False


_L = frozenset({"LATIN"})

# Common script regex patterns for non-Latin targets
_RX_GREEK = r"[\u0370-\u03ff\u1f00-\u1fff]"
_RX_CYRILLIC = r"[\u0400-\u04ff]"
_RX_ARABIC = r"[\u0600-\u06ff]"
_RX_HEBREW = r"[\u0590-\u05ff]"
_RX_DEVANAGARI = r"[\u0900-\u097f]"
_RX_BENGALI = r"[\u0980-\u09ff]"
_RX_TAMIL = r"[\u0b80-\u0bff]"
_RX_TELUGU = r"[\u0c00-\u0c7f]"
_RX_MALAYALAM = r"[\u0d00-\u0d7f]"
_RX_SINHALA = r"[\u0d80-\u0dff]"
_RX_THAI = r"[\u0e00-\u0e7f]"
_RX_LAO = r"[\u0e80-\u0eff]"
_RX_MYANMAR = r"[\u1000-\u109f]"
_RX_GEORGIAN = r"[\u10a0-\u10ff]"
_RX_ETHIOPIC = r"[\u1200-\u137f]"
_RX_KHMER = r"[\u1780-\u17ff]"
_RX_ARMENIAN = r"[\u0530-\u058f]"
_RX_MONGOLIAN = r"[\u1800-\u18af\u0400-\u04ff]"
_RX_JAPANESE = r"[\u3040-\u30ff\u4e00-\u9fff]"
_RX_CHINESE = r"[\u4e00-\u9fff]"
_RX_KOREAN = r"[\uac00-\ud7af\u1100-\u11ff]"

_CJK_BREAK = ".!?;:,…»\"')。、！？，"
_AR_BREAK = ".!?;:,…»\"')،؟"

_PROFILE_LIST: Tuple[LanguageProfile, ...] = (
    # --- Major & European ---
    LanguageProfile(
        code="el", iso639_1="el", iso639_2=("ell", "gre"), name="Greek",
        native_names=("ελληνικά", "ελληνικα", "modern greek"),
        scripts=frozenset({"GREEK"}), script_pattern=_RX_GREEK,
        terminal_punct=".!?…;", codepages=("cp1253",), gendered=True,
    ),
    LanguageProfile(
        code="en", iso639_1="en", iso639_2=("eng",), name="English",
        native_names=("english",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="es", iso639_1="es", iso639_2=("spa",), name="Spanish",
        native_names=("español", "espanol", "castellano"),
        codepages=("cp1252",), gendered=True,
    ),
    LanguageProfile(
        code="es-419", iso639_1="es", iso639_2=("spa",), name="Spanish (Latin America)",
        native_names=("latin american spanish", "español latinoamericano"),
        codepages=("cp1252",), gendered=True, is_variant=True,
    ),
    LanguageProfile(
        code="fr", iso639_1="fr", iso639_2=("fra", "fre"), name="French",
        native_names=("français", "francais"),
        codepages=("cp1252",), gendered=True,
    ),
    LanguageProfile(
        code="de", iso639_1="de", iso639_2=("deu", "ger"), name="German",
        native_names=("deutsch",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="it", iso639_1="it", iso639_2=("ita",), name="Italian",
        native_names=("italiano",),
        codepages=("cp1252",), gendered=True,
    ),
    LanguageProfile(
        code="pt", iso639_1="pt", iso639_2=("por",), name="Portuguese",
        native_names=("português", "portugues"),
        codepages=("cp1252",), gendered=True,
    ),
    LanguageProfile(
        code="pt-BR", iso639_1="pt", iso639_2=("por",), name="Portuguese (Brazil)",
        native_names=("brazilian portuguese", "português do brasil"),
        codepages=("cp1252",), gendered=True, is_variant=True,
    ),
    LanguageProfile(
        code="ru", iso639_1="ru", iso639_2=("rus",), name="Russian",
        native_names=("русский",),
        scripts=frozenset({"CYRILLIC"}), script_pattern=_RX_CYRILLIC,
        codepages=("cp1251",), gendered=True,
    ),
    LanguageProfile(
        code="ja", iso639_1="ja", iso639_2=("jpn",), name="Japanese",
        native_names=("日本語",),
        scripts=frozenset({"HIRAGANA", "KATAKANA", "CJK"}), script_pattern=_RX_JAPANESE,
        space_delimited=False, has_case=False, compact=True,
        max_cps=7.0, max_cpl=16,
        terminal_punct=".!?…。！？", break_punct=_CJK_BREAK,
        codepages=("shift_jis",),
    ),
    LanguageProfile(
        code="ko", iso639_1="ko", iso639_2=("kor",), name="Korean",
        native_names=("한국어",),
        scripts=frozenset({"HANGUL", "CJK"}), script_pattern=_RX_KOREAN,
        space_delimited=True, has_case=False, compact=True,
        max_cps=12.0, max_cpl=20,
        terminal_punct=".!?…。！？", break_punct=_CJK_BREAK,
        codepages=("cp949",),
    ),
    LanguageProfile(
        code="zh", iso639_1="zh", iso639_2=("zho", "chi"), name="Chinese",
        native_names=("中文", "mandarin", "cantonese"),
        scripts=frozenset({"CJK", "BOPOMOFO"}), script_pattern=_RX_CHINESE,
        space_delimited=False, has_case=False, compact=True,
        max_cps=7.0, max_cpl=16,
        terminal_punct=".!?…。！？", break_punct=_CJK_BREAK,
        codepages=("gb18030",),
    ),
    LanguageProfile(
        code="zh-Hans", iso639_1="zh", iso639_2=("zho", "chi"), name="Chinese (Simplified)",
        native_names=("简体中文", "simplified chinese"),
        scripts=frozenset({"CJK", "BOPOMOFO"}), script_pattern=_RX_CHINESE,
        space_delimited=False, has_case=False, compact=True,
        max_cps=7.0, max_cpl=16,
        terminal_punct=".!?…。！？", break_punct=_CJK_BREAK,
        codepages=("gb18030",), is_variant=True,
    ),
    LanguageProfile(
        code="zh-Hant", iso639_1="zh", iso639_2=("zho", "chi"), name="Chinese (Traditional)",
        native_names=("繁體中文", "traditional chinese"),
        scripts=frozenset({"CJK", "BOPOMOFO"}), script_pattern=_RX_CHINESE,
        space_delimited=False, has_case=False, compact=True,
        max_cps=7.0, max_cpl=16,
        terminal_punct=".!?…。！？", break_punct=_CJK_BREAK,
        codepages=("gb18030", "big5"), is_variant=True,
    ),
    LanguageProfile(
        code="nl", iso639_1="nl", iso639_2=("nld", "dut"), name="Dutch",
        native_names=("nederlands", "flemish"),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="pl", iso639_1="pl", iso639_2=("pol",), name="Polish",
        native_names=("polski",),
        codepages=("cp1250",), gendered=True,
    ),
    LanguageProfile(
        code="sv", iso639_1="sv", iso639_2=("swe",), name="Swedish",
        native_names=("svenska",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="da", iso639_1="da", iso639_2=("dan",), name="Danish",
        native_names=("dansk",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="fi", iso639_1="fi", iso639_2=("fin",), name="Finnish",
        native_names=("suomi",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="no", iso639_1="no", iso639_2=("nor",), name="Norwegian",
        native_names=("norsk", "bokmål", "bokmal", "norwegian bokmål"),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="cs", iso639_1="cs", iso639_2=("ces", "cze"), name="Czech",
        native_names=("čeština", "cestina"),
        codepages=("cp1250",), gendered=True,
    ),
    LanguageProfile(
        code="hu", iso639_1="hu", iso639_2=("hun",), name="Hungarian",
        native_names=("magyar",),
        codepages=("cp1250",),
    ),
    LanguageProfile(
        code="ro", iso639_1="ro", iso639_2=("ron", "rum"), name="Romanian",
        native_names=("română", "romana"),
        codepages=("cp1250",), gendered=True,
    ),
    LanguageProfile(
        code="tr", iso639_1="tr", iso639_2=("tur",), name="Turkish",
        native_names=("türkçe", "turkce"),
        codepages=("cp1254",),
    ),
    LanguageProfile(
        code="ar", iso639_1="ar", iso639_2=("ara",), name="Arabic",
        native_names=("العربية",),
        scripts=frozenset({"ARABIC"}), script_pattern=_RX_ARABIC,
        rtl=True, has_case=False,
        terminal_punct=".!?…؟", break_punct=_AR_BREAK,
        codepages=("cp1256",), gendered=True,
    ),
    LanguageProfile(
        code="he", iso639_1="he", iso639_2=("heb",), name="Hebrew",
        native_names=("עברית",),
        scripts=frozenset({"HEBREW"}), script_pattern=_RX_HEBREW,
        rtl=True, has_case=False,
        codepages=("cp1255",), gendered=True,
    ),
    LanguageProfile(
        code="uk", iso639_1="uk", iso639_2=("ukr",), name="Ukrainian",
        native_names=("українська",),
        scripts=frozenset({"CYRILLIC"}), script_pattern=_RX_CYRILLIC,
        codepages=("cp1251",), gendered=True,
    ),
    LanguageProfile(
        code="bg", iso639_1="bg", iso639_2=("bul",), name="Bulgarian",
        native_names=("български",),
        scripts=frozenset({"CYRILLIC"}), script_pattern=_RX_CYRILLIC,
        codepages=("cp1251",), gendered=True,
    ),
    LanguageProfile(
        code="hr", iso639_1="hr", iso639_2=("hrv",), name="Croatian",
        native_names=("hrvatski",),
        codepages=("cp1250",), gendered=True,
    ),
    LanguageProfile(
        code="sr", iso639_1="sr", iso639_2=("srp",), name="Serbian",
        native_names=("српски", "srpski"),
        scripts=frozenset({"CYRILLIC", "LATIN"}), script_pattern=_RX_CYRILLIC,
        codepages=("cp1251", "cp1250"), gendered=True,
    ),
    LanguageProfile(
        code="sk", iso639_1="sk", iso639_2=("slk", "slo"), name="Slovak",
        native_names=("slovenčina",),
        codepages=("cp1250",), gendered=True,
    ),
    LanguageProfile(
        code="sl", iso639_1="sl", iso639_2=("slv",), name="Slovenian",
        native_names=("slovenščina", "slovene"),
        codepages=("cp1250",), gendered=True,
    ),
    LanguageProfile(
        code="lt", iso639_1="lt", iso639_2=("lit",), name="Lithuanian",
        native_names=("lietuvių",),
        codepages=("cp1257",), gendered=True,
    ),
    LanguageProfile(
        code="lv", iso639_1="lv", iso639_2=("lav",), name="Latvian",
        native_names=("latviešu",),
        codepages=("cp1257",), gendered=True,
    ),
    LanguageProfile(
        code="et", iso639_1="et", iso639_2=("est",), name="Estonian",
        native_names=("eesti",),
        codepages=("cp1257",),
    ),
    LanguageProfile(
        code="is", iso639_1="is", iso639_2=("isl", "ice"), name="Icelandic",
        native_names=("íslenska",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="sq", iso639_1="sq", iso639_2=("sqi", "alb"), name="Albanian",
        native_names=("shqip",),
        codepages=("cp1250",),
    ),
    LanguageProfile(
        code="mk", iso639_1="mk", iso639_2=("mkd", "mac"), name="Macedonian",
        native_names=("македонски",),
        scripts=frozenset({"CYRILLIC"}), script_pattern=_RX_CYRILLIC,
        codepages=("cp1251",), gendered=True,
    ),
    LanguageProfile(
        code="bs", iso639_1="bs", iso639_2=("bos",), name="Bosnian",
        native_names=("bosanski",),
        codepages=("cp1250",), gendered=True,
    ),
    LanguageProfile(
        code="ca", iso639_1="ca", iso639_2=("cat",), name="Catalan",
        native_names=("català",),
        codepages=("cp1252",), gendered=True,
    ),
    LanguageProfile(
        code="eu", iso639_1="eu", iso639_2=("eus", "baq"), name="Basque",
        native_names=("euskara",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="gl", iso639_1="gl", iso639_2=("glg",), name="Galician",
        native_names=("galego",),
        codepages=("cp1252",), gendered=True,
    ),
    LanguageProfile(
        code="ga", iso639_1="ga", iso639_2=("gle",), name="Irish",
        native_names=("gaeilge",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="cy", iso639_1="cy", iso639_2=("cym", "wel"), name="Welsh",
        native_names=("cymraeg",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="mt", iso639_1="mt", iso639_2=("mlt",), name="Maltese",
        native_names=("malti",),
        codepages=("utf-8",),
    ),
    LanguageProfile(
        code="be", iso639_1="be", iso639_2=("bel",), name="Belarusian",
        native_names=("беларуская",),
        scripts=frozenset({"CYRILLIC"}), script_pattern=_RX_CYRILLIC,
        codepages=("cp1251",), gendered=True,
    ),
    LanguageProfile(
        code="ka", iso639_1="ka", iso639_2=("kat", "geo"), name="Georgian",
        native_names=("ქართული",),
        scripts=frozenset({"GEORGIAN"}), script_pattern=_RX_GEORGIAN,
        has_case=False, codepages=("utf-8",),
    ),
    LanguageProfile(
        code="hy", iso639_1="hy", iso639_2=("hye", "arm"), name="Armenian",
        native_names=("հայերեն",),
        scripts=frozenset({"ARMENIAN"}), script_pattern=_RX_ARMENIAN,
        codepages=("utf-8",),
    ),
    LanguageProfile(
        code="az", iso639_1="az", iso639_2=("aze",), name="Azerbaijani",
        native_names=("azərbaycan",),
        codepages=("cp1254",),
    ),
    LanguageProfile(
        code="kk", iso639_1="kk", iso639_2=("kaz",), name="Kazakh",
        native_names=("қазақша",),
        scripts=frozenset({"CYRILLIC"}), script_pattern=_RX_CYRILLIC,
        codepages=("cp1251",),
    ),
    LanguageProfile(
        code="mn", iso639_1="mn", iso639_2=("mon",), name="Mongolian",
        native_names=("монгол",),
        scripts=frozenset({"CYRILLIC", "MONGOLIAN"}), script_pattern=_RX_MONGOLIAN,
        codepages=("cp1251",),
    ),
    # --- South & Southeast Asian ---
    LanguageProfile(
        code="hi", iso639_1="hi", iso639_2=("hin",), name="Hindi",
        native_names=("हिन्दी",),
        scripts=frozenset({"DEVANAGARI"}), script_pattern=_RX_DEVANAGARI,
        has_case=False, codepages=("utf-8",), gendered=True,
    ),
    LanguageProfile(
        code="bn", iso639_1="bn", iso639_2=("ben",), name="Bengali",
        native_names=("বাংলা",),
        scripts=frozenset({"BENGALI"}), script_pattern=_RX_BENGALI,
        has_case=False, codepages=("utf-8",),
    ),
    LanguageProfile(
        code="ta", iso639_1="ta", iso639_2=("tam",), name="Tamil",
        native_names=("தமிழ்",),
        scripts=frozenset({"TAMIL"}), script_pattern=_RX_TAMIL,
        has_case=False, codepages=("utf-8",),
    ),
    LanguageProfile(
        code="te", iso639_1="te", iso639_2=("tel",), name="Telugu",
        native_names=("తెలుగు",),
        scripts=frozenset({"TELUGU"}), script_pattern=_RX_TELUGU,
        has_case=False, codepages=("utf-8",),
    ),
    LanguageProfile(
        code="ml", iso639_1="ml", iso639_2=("mal",), name="Malayalam",
        native_names=("മലയാളം",),
        scripts=frozenset({"MALAYALAM"}), script_pattern=_RX_MALAYALAM,
        has_case=False, codepages=("utf-8",),
    ),
    LanguageProfile(
        code="mr", iso639_1="mr", iso639_2=("mar",), name="Marathi",
        native_names=("मराठी",),
        scripts=frozenset({"DEVANAGARI"}), script_pattern=_RX_DEVANAGARI,
        has_case=False, codepages=("utf-8",),
    ),
    LanguageProfile(
        code="ur", iso639_1="ur", iso639_2=("urd",), name="Urdu",
        native_names=("اردو",),
        scripts=frozenset({"ARABIC"}), script_pattern=_RX_ARABIC,
        rtl=True, has_case=False,
        terminal_punct=".!?…؟", break_punct=_AR_BREAK,
        codepages=("cp1256",), gendered=True,
    ),
    LanguageProfile(
        code="fa", iso639_1="fa", iso639_2=("fas", "per"), name="Persian",
        native_names=("فارسی", "farsi"),
        scripts=frozenset({"ARABIC"}), script_pattern=_RX_ARABIC,
        rtl=True, has_case=False,
        terminal_punct=".!?…؟", break_punct=_AR_BREAK,
        codepages=("cp1256",),
    ),
    LanguageProfile(
        code="th", iso639_1="th", iso639_2=("tha",), name="Thai",
        native_names=("ไทย",),
        scripts=frozenset({"THAI"}), script_pattern=_RX_THAI,
        space_delimited=False, has_case=False, compact=True,
        max_cps=12.0, max_cpl=36,
        codepages=("cp874",),
    ),
    LanguageProfile(
        code="vi", iso639_1="vi", iso639_2=("vie",), name="Vietnamese",
        native_names=("tiếng việt",),
        codepages=("cp1258",),
    ),
    LanguageProfile(
        code="id", iso639_1="id", iso639_2=("ind",), name="Indonesian",
        native_names=("bahasa indonesia",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="ms", iso639_1="ms", iso639_2=("msa", "may"), name="Malay",
        native_names=("bahasa melayu",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="tl", iso639_1="tl", iso639_2=("tgl", "fil"), name="Filipino",
        native_names=("tagalog",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="km", iso639_1="km", iso639_2=("khm",), name="Khmer",
        native_names=("ភាសាខ្មែរ",),
        scripts=frozenset({"KHMER"}), script_pattern=_RX_KHMER,
        space_delimited=False, has_case=False, compact=True,
        max_cps=12.0, max_cpl=36,
        codepages=("utf-8",),
    ),
    LanguageProfile(
        code="lo", iso639_1="lo", iso639_2=("lao",), name="Lao",
        native_names=("ລາວ",),
        scripts=frozenset({"LAO"}), script_pattern=_RX_LAO,
        space_delimited=False, has_case=False, compact=True,
        max_cps=12.0, max_cpl=36,
        codepages=("utf-8",),
    ),
    LanguageProfile(
        code="my", iso639_1="my", iso639_2=("mya", "bur"), name="Burmese",
        native_names=("မြန်မာ",),
        scripts=frozenset({"MYANMAR"}), script_pattern=_RX_MYANMAR,
        space_delimited=False, has_case=False, compact=True,
        max_cps=12.0, max_cpl=36,
        codepages=("utf-8",),
    ),
    LanguageProfile(
        code="ne", iso639_1="ne", iso639_2=("nep",), name="Nepali",
        native_names=("नेपाली",),
        scripts=frozenset({"DEVANAGARI"}), script_pattern=_RX_DEVANAGARI,
        has_case=False, codepages=("utf-8",),
    ),
    LanguageProfile(
        code="si", iso639_1="si", iso639_2=("sin",), name="Sinhala",
        native_names=("සිංහල",),
        scripts=frozenset({"SINHALA"}), script_pattern=_RX_SINHALA,
        has_case=False, codepages=("utf-8",),
    ),
    # --- African ---
    LanguageProfile(
        code="sw", iso639_1="sw", iso639_2=("swa",), name="Swahili",
        native_names=("kiswahili",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="af", iso639_1="af", iso639_2=("afr",), name="Afrikaans",
        native_names=("afrikaans",),
        codepages=("cp1252",),
    ),
    LanguageProfile(
        code="am", iso639_1="am", iso639_2=("amh",), name="Amharic",
        native_names=("አማርኛ",),
        scripts=frozenset({"ETHIOPIC"}), script_pattern=_RX_ETHIOPIC,
        has_case=False, codepages=("utf-8",),
    ),
)

PROFILES: Dict[str, LanguageProfile] = {p.code: p for p in _PROFILE_LIST}

_BY_CODE_LOWER: Dict[str, LanguageProfile] = {p.code.lower(): p for p in _PROFILE_LIST}
_BY_NAME_LOWER: Dict[str, LanguageProfile] = {}
for _p in _PROFILE_LIST:
    _BY_NAME_LOWER[_p.name.lower()] = _p
    for _n in _p.native_names:
        _BY_NAME_LOWER[_n.lower()] = _p
    for _c2 in _p.iso639_2:
        _BY_CODE_LOWER.setdefault(_c2.lower(), _p)
# Legacy codes accepted across subtitle/QC helpers without altering iso639_2 filename tags.
LEGACY_CODE_ALIASES: Dict[str, str] = {"grk": "el"}
for _alias, _code in LEGACY_CODE_ALIASES.items():
    _BY_CODE_LOWER[_alias] = PROFILES[_code]


def all_base_profiles() -> List[LanguageProfile]:
    """Return all non-variant base language profiles."""
    return [p for p in _PROFILE_LIST if not p.is_variant]


def all_variant_profiles() -> List[LanguageProfile]:
    """Return the regional variant profiles (``pt-BR``, ``zh-Hans``, ...)."""
    return [p for p in _PROFILE_LIST if p.is_variant]


def get_profile(code_or_name: Optional[str]) -> Optional[LanguageProfile]:
    """Resolve an ISO code, locale tag (e.g. ``pt-BR``), or language name to its profile.

    Falls back from a regional tag like ``el-GR`` to its base ``el`` profile when
    no dedicated regional variant exists. Returns ``None`` for unknown inputs.
    """
    if not code_or_name:
        return None
    raw = " ".join(code_or_name.strip().split())
    if not raw:
        return None
    norm_tag = raw.lower().replace("_", "-")

    if norm_tag in _BY_CODE_LOWER:
        return _BY_CODE_LOWER[norm_tag]
    if raw.lower() in _BY_NAME_LOWER:
        return _BY_NAME_LOWER[raw.lower()]

    m = re.match(r"^([a-z]{2,3})(?:-[a-z0-9]{2,8})+$", norm_tag)
    if m:
        base = m.group(1)
        if base in _BY_CODE_LOWER:
            return _BY_CODE_LOWER[base]

    return None


_DEFAULT_PROFILE = LanguageProfile(
    code="xx", iso639_1="xx", iso639_2=(), name="Unknown",
)


@lru_cache(maxsize=128)
def script_regex_for(code_or_name: Optional[str]) -> Optional[re.Pattern]:
    """Compiled regex matching the target's non-Latin script, or ``None`` for Latin/unknown."""
    p = get_profile(code_or_name)
    if not p or not p.script_pattern:
        return None
    return re.compile(p.script_pattern)


# Distinctively English function words / contractions (kept disjoint from common
# French/Spanish/German/Italian/Dutch/Danish/Turkish/Portuguese cognates like
# "no", "in", "is", "was", "a", "do", "me", "will", "her", "not", "we", "over",
# "had", "been", "for") for lightweight untranslated-sentence detection in
# Latin-script targets.
_ENGLISH_STOPWORDS: FrozenSet[str] = frozenset({
    "the", "and", "that", "this", "with", "have", "has",
    "but", "from", "are", "were", "would", "could", "should", "what",
    "when", "where", "which", "who", "why", "how", "you", "your", "they",
    "them", "their", "there", "here", "she", "his", "its", "our",
    "about", "just", "being", "some", "more", "very", "into",
    "after", "before", "because", "through", "don't", "can't",
    "won't", "didn't", "doesn't", "isn't", "aren't", "i'm", "it's", "you're",
    "that's", "there's", "we're", "they're",
})

_WORD_TOKEN_RE = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?")


def is_likely_english(text: str) -> bool:
    """True when ``text`` looks like a multi-word English sentence."""
    normalized = unicodedata.normalize("NFC", text or "")
    words = [w.lower() for w in _WORD_TOKEN_RE.findall(normalized)]
    if len(words) < 3:
        return False
    hits = sum(1 for w in words if w in _ENGLISH_STOPWORDS)
    return hits >= 2 and (hits / len(words)) >= 0.33
