"""The language the Autopilot makes subtitles in.

It follows the settings: a title's own main target language when its project exists, else the default for new
projects (Settings › General), Greek when nothing is set. Everything that looks for "already has a subtitle in
our language", names the files it writes and words its notifications goes through here.

The stored state names keep their old spelling (``has_greek``, ``original_greek``, the
``autopilot_count_embedded_greek`` setting): they are identifiers in the database and the config, not text.
"""

from typing import Dict, Optional, Tuple

from utils import storage
from utils.language_codes import LANG_CODES, _ALIASES, to_code, variants_for

DEFAULT_NAME = "Greek"


def name_of(code: str, fallback: Optional[str] = None) -> str:
    """The English name of a language code ("el" -> "Greek")."""
    for name, c in LANG_CODES.items():
        if c == code:
            return name
    return fallback or code


def default_target(cfg: Optional[Dict] = None) -> Tuple[str, str]:
    """(code, name) of the default target language for new projects."""
    cfg = cfg if cfg is not None else (storage.load_global_config() or {})
    name = cfg.get("default_target_language") or DEFAULT_NAME
    code = to_code(name)
    return code, name_of(code, str(name))


def target(project_name: Optional[str] = None, cfg: Optional[Dict] = None) -> Tuple[str, str]:
    """(code, name) for one title: its project's main target language, else the default (blocking: reads the
    project's metadata)."""
    if project_name:
        try:
            meta = storage.load_project_metadata(project_name)
        except Exception:
            meta = None
        name = (meta or {}).get("target_language")
        if name:
            code = to_code(name)
            return code, name_of(code, str(name))
    return default_target(cfg)


def is_language(value: Optional[str], code: str) -> bool:
    """A language as Sonarr/Radarr write it ("Greek", "Greek (Modern)", "ell") that is this language. Unknown
    words never match by their first letters ("Elvish" is not Greek)."""
    text = " ".join((value or "").strip().lower().split())
    if not text:
        return False
    names = {v.lower() for v in variants_for(code)} | {code}
    names |= {n.lower() for n, c in LANG_CODES.items() if c == code}
    names |= {a for a, c in _ALIASES.items() if c == code}
    return text in names or any(text.startswith(n + " ") or text.startswith(n + "(") for n in names if len(n) > 3)
