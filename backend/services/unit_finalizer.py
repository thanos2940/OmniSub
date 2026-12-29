"""
The last step between a finished translation and the episode: a deterministic pass, no model involved.

Runs after the reviewer's corrections and before a translation is written to its cues and the Translation
Memory, in the agent lane (``services/agent_tasks/submission.py``) and the retranslation lanes
(``services/translation/batch_runner.py``, ``line_recovery.py``).

Only repairs that are safe on known-good text edit anything: the sanitizer, the script guard's look-alike
letters, the strict glossary allow-list and the two Greek tonos fixes. Everything ``qc_funnel.validate_line``
still objects to afterwards becomes a review flag. Nothing here rejects a submission, asks a model again or
empties a line.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Hashable, List, Mapping, Optional, Set, Tuple

from utils.qc_funnel import (
    VALIDATOR_NOTE_PATTERNS,
    build_validation_kwargs,
    reconcile_review_flags,
    validate_line,
)

logger = logging.getLogger(__name__)

LEAK_ISSUE = "the reply for this line was prompt text, not a translation"


def finalizer_options(project_meta: Optional[Dict], config: Optional[Dict] = None,
                      vocab: Optional[Set[str]] = None) -> Dict[str, Any]:
    """The project-dependent keyword arguments of ``finalize_units``, honouring the same switches as the API lane."""
    from utils.work_origin import is_japanese_work
    meta = project_meta if isinstance(project_meta, dict) else {}
    config = config if isinstance(config, dict) else {}
    return {
        "glossary": meta.get("glossary"),
        "vocab": vocab,
        "japanese_work": bool(is_japanese_work(meta)),
        "enforce_terms": bool(config.get("glossary_enforce_enabled", True)),
        "fix_script": bool(config.get("script_guard_enabled", True)),
    }


def finalize_units(
    sources: Mapping[Hashable, str],
    texts: Mapping[Hashable, str],
    target_code: str,
    target_name: str = "",
    *,
    glossary: Optional[Dict] = None,
    vocab: Optional[Set[str]] = None,
    japanese_work: bool = False,
    enforce_terms: bool = True,
    fix_script: bool = True,
) -> Tuple[Dict[Hashable, str], Dict[Hashable, List[str]]]:
    """Clean and check translations by key (a unit id, a cue index): ``(texts, issues)``.

    ``texts`` comes back with the same keys. A blank text stays blank and is not an issue (gaps are counted
    elsewhere). One that turns out to be leaked prompt text comes back blank with ``LEAK_ISSUE``: callers
    leave the line as it was rather than store it. ``issues`` holds only the keys that have some.
    """
    from utils.language_profiles import get_profile
    from utils.script_guard import normalize_confusables
    from utils.text_normalize import (
        fix_japanese_name_greek_tonos,
        prepare_glossary_tonos,
        sanitize_translation_text,
        sync_glossary_greek_tonos,
    )

    target_name = target_name or target_code
    profile = get_profile(target_code)
    greek = profile is not None and profile.iso639_1 == "el"
    has_terms = bool(glossary and glossary.get("terms"))
    out: Dict[Hashable, str] = {}
    issues: Dict[Hashable, List[str]] = {}

    for key, raw in texts.items():
        text = (raw or "").strip()
        if text:
            text = sanitize_translation_text(text, source_text=sources.get(key) or "", target_lang=target_name,
                                             target_lang_code=target_code).strip()
            if not text:
                issues[key] = [LEAK_ISSUE]
            elif fix_script:
                text, _ = normalize_confusables(text, target_code)
        out[key] = text

    keys = [key for key, text in out.items() if text]
    if has_terms and enforce_terms and keys:
        try:
            from utils.glossary_enforcer import enforce_glossary
            enforced, _ = enforce_glossary([out[k] for k in keys], glossary, [sources.get(k) or "" for k in keys],
                                           "Greek" if greek else target_name, vocab=vocab)
            out.update(zip(keys, enforced))
        except Exception as exc:
            logger.warning(f"Glossary enforcement skipped in the final pass: {exc}")

    check = build_validation_kwargs(glossary, target_code, vocab)
    accents = prepare_glossary_tonos(glossary) if greek and has_terms and enforce_terms else None
    for key in keys:
        source, text = sources.get(key) or "", out[key]
        if greek:
            if japanese_work:
                text = fix_japanese_name_greek_tonos(text)
            if accents is not None:   # last: the project's own spelling of a name wins
                text = sync_glossary_greek_tonos(source, text, glossary, target_code, prepared=accents)
            out[key] = text
        found = validate_line(source, text, target_code, **check)
        if found:
            issues[key] = found
    return out, issues


def flag_cue(cue: Dict, issues: Optional[List[str]]) -> None:
    """Put the findings about a cue's new translation on it (``needs_review`` + ``review_issues``), in place of
    what an earlier check of this kind found in the old one. Notes from elsewhere stay."""
    if issues or cue.get("review_issues"):
        reconcile_review_flags(cue, residual_issues=issues or [],
                               resolved_patterns=(*VALIDATOR_NOTE_PATTERNS, LEAK_ISSUE))
