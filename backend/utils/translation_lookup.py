"""
Shared language-scoped translation lookup for subtitle entries.

Prevents secondary-language exports, conformance, audits, and recovery passes
from silently falling back to the primary-language ``entry["translated"]`` field.
"""

from typing import Any, Dict, Optional


def get_entry_translation(
    entry: Dict[str, Any],
    target_lang_code: Optional[str] = None,
    primary_lang_code: Optional[str] = None,
) -> str:
    """Resolve the translation text for ``entry`` scoped to ``target_lang_code``.

    Resolution rules:
    1. When ``target_lang_code`` is omitted, return ``entry.get("translated") or ""``.
    2. When ``entry`` has a ``translations`` dictionary:
       - Return ``translations[target_lang_code]`` when present and non-empty.
       - Otherwise fall back to ``entry.get("translated") or ""`` only when
         ``primary_lang_code`` is provided and matches ``target_lang_code``;
         otherwise return ``""``.
    3. For legacy single-language entries without a ``translations`` dictionary:
       - When ``primary_lang_code`` is provided, return ``entry.get("translated") or ""``
         only when ``target_lang_code == primary_lang_code``; otherwise return ``""``.
       - When ``primary_lang_code`` is omitted, return ``entry.get("translated") or ""``
         to preserve backward compatibility for single-language callers.
    """
    if not isinstance(entry, dict):
        return ""

    if not target_lang_code:
        return entry.get("translated") or ""

    translations = entry.get("translations")
    if isinstance(translations, dict):
        lang_text = translations.get(target_lang_code)
        if lang_text:
            return lang_text
        if primary_lang_code and target_lang_code == primary_lang_code:
            return entry.get("translated") or ""
        return ""

    if primary_lang_code is not None:
        if target_lang_code == primary_lang_code:
            return entry.get("translated") or ""
        return ""
    return entry.get("translated") or ""
