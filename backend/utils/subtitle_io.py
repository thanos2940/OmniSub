"""
Subtitle format router.

A thin dispatch layer over the SRT and ASS adapters so the rest of the pipeline
can parse / reconstruct a subtitle file without branching on its extension. Both
adapters return entries in the same shape
(``{id, timecode, original, translated, is_edited, needs_review}``), so every
downstream consumer — scene chunking, translation memory, glossary, review UI —
works regardless of source format.
"""

from __future__ import annotations

from typing import Any, List, Dict, Optional

from utils import srt_parser
from utils import ass_parser

SRT = "srt"
ASS = "ass"


def _normalize_format(fmt: Optional[str]) -> str:
    """Normalize an explicit subtitle format string.

    Trims whitespace, strips leading dots, lowercases, and maps both ``"ass"``
    and ``"ssa"`` to ``ASS``. Returns an empty string for blank input so
    callers fall back to ``detect_format``.
    """
    normalized = (fmt or "").strip().lstrip(".").strip().lower()
    if normalized in (ASS, "ssa"):
        return ASS
    return normalized


def detect_format(filename: str = "", content: str = "") -> str:
    """Determine the subtitle format from a filename and/or its content.

    The filename extension wins when recognised; otherwise we sniff the content
    for an ASS section header. Defaults to SRT.
    """
    name = (filename or "").lower()
    if name.endswith((".ass", ".ssa")):
        return ASS
    if name.endswith(".srt"):
        return SRT

    head = (content or "").lstrip("﻿").lstrip()
    if head.startswith("[Script Info]") or "\n[Events]" in (content or ""):
        return ASS
    return SRT


def parse_subtitle(content: str, filename: str = "", fmt: Optional[str] = None) -> List[Dict]:
    """Parse subtitle content into pipeline entries, auto-detecting the format."""
    resolved_fmt = _normalize_format(fmt) or detect_format(filename, content)
    if resolved_fmt == ASS:
        return ass_parser.parse_ass(content)
    return srt_parser.parse_srt(content)


def reconstruct_subtitle(
    parsed_data: List[Dict],
    fmt: Optional[str] = None,
    filename: str = "",
    original_content: Optional[str] = None,
    font_scale: float = 1.0,
    target_font: Optional[str] = None,
    target_lang_code: Optional[str] = None,
    primary_lang_code: Optional[str] = None,
    _preparsed: Any = None,
) -> str:
    """Reconstruct a subtitle file from pipeline entries.

    For ASS, pass ``original_content`` (the source .ass) to preserve styles,
    script info, comments and untranslated karaoke/drawing events.

    ``font_scale`` is forwarded to ``reconstruct_ass`` to adjust style font
    sizes for target languages whose glyphs render larger (e.g. Greek).
    ``target_lang_code`` / ``target_font`` remap style font families to a font
    with full Unicode coverage (e.g. Arial for Greek).
    """
    resolved_fmt = _normalize_format(fmt) or detect_format(filename, original_content or "")
    if resolved_fmt == ASS:
        return ass_parser.reconstruct_ass(
            parsed_data,
            original_content,
            font_scale=font_scale,
            target_font=target_font,
            target_lang_code=target_lang_code,
            primary_lang_code=primary_lang_code,
            _preparsed=_preparsed,
        )
    return srt_parser.reconstruct_srt(
        parsed_data,
        target_lang_code=target_lang_code,
        primary_lang_code=primary_lang_code,
    )
