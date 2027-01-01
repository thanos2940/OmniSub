"""
ASS / SSA Subtitle Adapter (first version)

Advanced SubStation Alpha (.ass) tangles the spoken text together with
presentation markup (override tags in ``{...}``, positioning, karaoke timing,
vector drawings) inside a single ``Text`` field. This adapter normalises an
.ass file into the *same* entry shape the rest of the pipeline already uses for
SRT — ``{id, timecode, original, translated, is_edited, needs_review}`` with an
SRT-format timecode string — so scene chunking (``build_scene_ast``), the
translation memory, glossary enforcement and the review UI all work unchanged.

What this first version handles:
  * Plain spoken dialogue.
  * In-scene text / "signs" (still translated, just classified differently).
  * Leading/trailing override-tag blocks (``{\\pos(...)}``, ``{\\fad(...)}``,
    italics that wrap the whole line, etc.) — preserved verbatim around the
    translated text.
  * Hard line breaks (``\\N``) <-> newlines for the model.

What it deliberately does NOT translate (passed through untouched and flagged):
  * Karaoke lines (``\\k`` / ``\\kf`` / ``\\ko``) — per-syllable timing cannot
    survive translation.
  * Vector drawing blocks (``\\p1`` ... ``\\p0``) — those are coordinates.
  * ``Comment:`` events — kept in the file but not surfaced for translation.

Known v1 limitation: override tags that sit *inside* a line (e.g. a single
italicised word in the middle of a sentence) are dropped from the translated
output and the line is flagged ``needs_review`` so a human can re-apply them.

Reconstruction preserves the original ``[Script Info]`` and ``[V4+ Styles]``
sections by re-injecting translations into the original document
(``reconstruct_ass(data, original_content)``). When the original is not
available it falls back to building a minimal self-contained document from the
per-entry metadata.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
import copy as _copy
from dataclasses import dataclass
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pysubs2

from utils.translation_lookup import get_entry_translation, set_entry_translation

# A single override block: ``{ ... }`` (non-greedy, never spans a closing brace).
_TAG_BLOCK_RE = re.compile(r"\{[^}]*\}")

# Closed ASS override block(s): one or more ``{``, optional blanks or comment text, then ``\``
# (``{\i1}``, ``{ \i1}``, ``{sign\an8}``). Plain non-override braces like ``a {b} c`` do not
# match because they hold no ``\``, and matching stops at an intervening ``{`` so an unclosed
# override before a braced word (e.g. ``{\i1Hello {world}``) does not swallow the text between them.
_CLOSED_OVERRIDE_RE = re.compile(r"\{+[^}{\\]*\\[^}{]*\}")

# Single ASS override command inside an unclosed ``{\...`` tail:
#   * parenthesized tags (including one level of nested parens, e.g. \t(0,500,\clip(0,0,100,100))),
#     or truncated parenthesized tags at EOL (e.g. \t(0,500,\clip(0,0)
#   * hex colour/alpha tags: \c&H00FF00&, \1a&H80&, or truncated hex
#   * \fn font tags: multi-word font names when bounded by another override command (excluding
#     ASS text escapes \N/\n/\h), closing brace, or nested override block; or single-token
#     font names before whitespace or EOL (so trailing ``{\fnArial Hello world`` keeps dialogue)
#   * numeric tags: \i1, \i0, \an8, \fs40, \fscx80, \frz-10.5 (stops before following letters!)
#   * bare word tags (\r, \fn, or truncated \an) before \, whitespace, or EOL
_ASS_SINGLE_CMD = (
    r"\\(?:"
    r"[a-zA-Z]+\([^()]*(?:\([^()]*\)[^()]*)*\)"
    r"|[a-zA-Z]+\([0-9,.\-+a-zA-Z\\&()]*$"
    r"|[1-4]?(?:c|a|alpha)&H[0-9A-Fa-f]*&?"
    r"|fn[^\\{}\r\n]+(?=\\(?![Nnh])|\}|\{+\\)"
    r"|fn[^\s\\{}]+(?=\s|$)"
    r"|[a-zA-Z]+-?\d+(?:\.\d+)?"
    r"|[a-zA-Z]+(?=[\\{\s]|$)"
    r"|(?=$)"
    r")"
)
_UNCLOSED_OVERRIDE_RE = re.compile(
    rf"\{{+(?:{_ASS_SINGLE_CMD})(?:\{{*{_ASS_SINGLE_CMD})*"
)

# Closed ASS override block for tokenization, optionally preceded by pure nested
# unclosed override prefixes with no intervening visible text (e.g. ``{{\i1}``,
# ``{\an8{\i1}``, ``{\pos(960,540){\i1}``). Stops at intervening ``{`` when
# visible text sits between an unclosed override and a later closed block.
_TOKEN_TAG_RE = re.compile(
    rf"(?:{_UNCLOSED_OVERRIDE_RE.pattern})?\{{+[^}}{{\\]*\\[^}}{{]*\}}"
)

# Karaoke timing tags: \k, \K, \kf, \ko (followed by a duration digit).
_KARAOKE_RE = re.compile(r"\\(?:[kK]o?|kf)\d", re.IGNORECASE)

# Drawing mode turned ON: \p1, \p2, ... (\p0 turns it off). The text that
# follows is vector drawing commands, not words.
_DRAWING_ON_RE = re.compile(r"\\p[1-9]\d*\b", re.IGNORECASE)

# The ASS ``Effect`` field is the most precise karaoke signal: Aegisub's kara-templater
# tags every generated syllable line "fx" (some setups use "karaoke"/"template"/"code"/
# "furigana"). This is what distinguishes thousands of animated syllable events from real
# text. IMPORTANT: the standard readable-motion effects ("Scroll up/down", "Banner",
# "Movement") are NOT karaoke — they are moving on-screen text that must still be
# translated — so they are deliberately excluded from this pattern.
_KARAOKE_EFFECT_RE = re.compile(
    r"^\s*(?:k(?:ara)?fx|fx|karaoke|template|code|furi(?:gana)?)\b", re.IGNORECASE
)

# Style names that signal KARAOKE / song-lyric typesetting whose text is NOT
# translatable — romanised Japanese ("romaji"), on-screen kanji syllables, and
# generic karaoke layers. These are usually rendered as thousands of per-syllable
# animated events (single letters positioned with \pos/\t), so without this they get
# misread as translatable "signs" and blow up the line count. Note: matching is on the
# STYLE name, not the visible text, so a real sign that happens to say "karaoke" is
# unaffected. OP/ED lyric layers written in the target-alphabet ("...-English"/plain)
# are intentionally NOT matched here — those are readable and stay translatable.
_KARAOKE_STYLE_RE = re.compile(
    # "ROM" is the common abbreviation of romaji ("OP-ROM", "ED_Rom"); the letter
    # lookarounds keep it from matching inside words like "Romance" or "from".
    r"roma[jn]i|(?<![a-z])rom(?![a-z])|\bkanji\b|karaoke|\bkara\b|\bk-?fx\b|\bkfx\b", re.IGNORECASE
)

# Style names that signal non-dialogue typesetting (signs, titles, captions).
_SIGN_STYLE_RE = re.compile(
    r"sign|title|caption|note", re.IGNORECASE
)

# Style names that mark song typesetting (OP/ED/insert songs, lyrics).
_SONG_STYLE_RE = re.compile(r"(?<![a-z])(?:op|ed|song|lyrics?|insert)(?![a-z])", re.IGNORECASE)

# Positioning/clipping override tags used to identify on-screen positioned events.
_POSITIONED_RE = re.compile(r"\\(?:pos|move|clip)\b")


# Typesetting filler such as "bbbbbbbb" (a placeholder glyph repeated, e.g. redaction bars).
_FILLER_RE = re.compile(r"(\w)\1{3,}")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def is_untranslatable_text(text: str, kind: Optional[str] = None) -> bool:
    """Text that is typesetting rather than words: placeholder filler ("bbbbbbbb"),
    punctuation-only cues without letters, or single-letter ASCII sign animations
    (``kind == "sign"``). Such events keep their authored text on export, whatever
    translation may be stored for them."""
    text = _HTML_TAG_RE.sub(" ", text or "").strip()
    if _FILLER_RE.fullmatch(text):
        return True
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return True
    if kind == "sign" and len(letters) == 1 and letters[0].isascii():
        return True
    return False


def _ms_to_srt_timecode(start_ms: int, end_ms: int) -> str:
    """Render an ASS start/end pair (milliseconds) as an SRT timecode string."""

    def fmt(ms: int) -> str:
        ms = max(0, int(ms))
        h, ms = divmod(ms, 3600_000)
        m, ms = divmod(ms, 60_000)
        s, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    return f"{fmt(start_ms)} --> {fmt(end_ms)}"


# Inline ``\fn`` override tag value inside a sanitized ``{...}`` block.
# Stops before ``\``, ``}``, or ``)`` so ``\fn`` inside ``\t(0,500,\fnImpact)``
# preserves the closing parenthesis of the transform.
_INLINE_FONT_RE = re.compile(r"\\fn[^}\\)]+")


def _remap_inline_font_tags(prefix: str, chosen_font: Optional[str]) -> str:
    """Remap inline ``\\fn...`` overrides in ``prefix`` to ``chosen_font``."""
    if not chosen_font or not prefix or "\\fn" not in prefix:
        return prefix
    return _INLINE_FONT_RE.sub(lambda _m: f"\\fn{chosen_font}", prefix)


def _sanitize_tag_blocks(tags: str) -> str:
    """Normalize ASS tag block strings so every emitted block has balanced braces.

    Strips nested ``{`` inside ``{...}`` blocks (e.g. ``{{\\i1}`` -> ``{\\i1}``,
    ``{\\an8{\\i1}`` -> ``{\\an8\\i1}``) and drops any unbalanced stray braces.
    """
    if not tags:
        return ""
    cleaned: List[str] = []
    for m in _TAG_BLOCK_RE.finditer(tags):
        inner = m.group(0)[1:-1].replace("{", "").replace("}", "")
        if inner:
            cleaned.append(f"{{{inner}}}")
    return "".join(cleaned)


# ASS override commands that apply line-wide and persist across mid-line resets.
_LINE_WIDE_ASS_COMMANDS = frozenset({
    "pos",
    "move",
    "org",
    "an",
    "a",
    "fad",
    "fade",
    "clip",
    "iclip",
    "q",
})

_NUMBERED_COLOR_ALPHA_RE = re.compile(r"^([1-4][ca])", re.IGNORECASE)
_ALPHA_CMD_NAME_RE = re.compile(r"^([a-zA-Z]+)")


def _split_ass_commands(inner: str) -> List[str]:
    """Split the body of a sanitized ``{...}`` block into individual ASS commands.

    Keeps parenthesized arguments (such as ``\\t(0,500,\\fscx120\\alpha&H00&)``)
    and spaces inside ``\\fn...`` font names intact, while preserving any leading
    non-command comment text before the first top-level ``\\``.
    """
    if not inner:
        return []
    parts: List[str] = []
    start = 0
    paren_depth = 0
    for i, ch in enumerate(inner):
        if ch == "(":
            paren_depth += 1
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
        elif ch == "\\" and paren_depth == 0:
            if i > start:
                parts.append(inner[start:i])
            start = i
    if start < len(inner):
        parts.append(inner[start:])
    return parts


def _extract_ass_command_name(cmd: str) -> Optional[str]:
    """Return the lowercased ASS command name for a command starting with ``\\``."""
    if not cmd or not cmd.startswith("\\"):
        return None
    body = cmd[1:]
    if not body:
        return None
    m_num = _NUMBERED_COLOR_ALPHA_RE.match(body)
    if m_num:
        return m_num.group(1).lower()
    if body[:2].lower() == "fn":
        return "fn"
    if body[0].lower() == "r":
        return "r"
    m_alpha = _ALPHA_CMD_NAME_RE.match(body)
    if m_alpha:
        return m_alpha.group(1).lower()
    return None


def _ass_command_groups(cmd: str, name: str) -> set[str]:
    """Map an ASS override command to its canonical state group(s)."""
    if name in ("c", "1c"):
        return {"1c"}
    if name == "alpha":
        return {"1a", "2a", "3a", "4a"}
    if name in ("fr", "frz"):
        return {"frz"}
    if name == "bord":
        return {"xbord", "ybord"}
    if name == "shad":
        return {"xshad", "yshad"}
    if name == "t":
        groups: set[str] = {"t"}
        open_idx = cmd.find("(")
        close_idx = cmd.rfind(")")
        if open_idx != -1 and close_idx > open_idx:
            arg_body = cmd[open_idx + 1:close_idx]
            first_slash = arg_body.find("\\")
            if first_slash != -1:
                for sub_cmd in _split_ass_commands(arg_body[first_slash:]):
                    sub_name = _extract_ass_command_name(sub_cmd)
                    if sub_name and sub_name != "t":
                        groups.update(_ass_command_groups(sub_cmd, sub_name))
        return groups
    return {name}


def _reconcile_prefix_tags(prefix_tags: str, inline_tags: Optional[List[str]]) -> str:
    """Strip scoped opening overrides from ``prefix_tags`` when ``inline_tags`` resets
    or overrides them, while preserving line-wide commands and untouched styles.

    Always returns balanced, non-empty ``{...}`` blocks.
    """
    sanitized_prefix = _sanitize_tag_blocks(prefix_tags)
    if not sanitized_prefix or not inline_tags:
        return sanitized_prefix

    has_reset = False
    inline_groups: set[str] = set()
    for raw_block in inline_tags:
        if not raw_block or not isinstance(raw_block, str):
            continue
        sanitized_block = _sanitize_tag_blocks(raw_block)
        for m in _TAG_BLOCK_RE.finditer(sanitized_block):
            inner = m.group(0)[1:-1]
            for cmd in _split_ass_commands(inner):
                if not cmd.startswith("\\"):
                    continue
                name = _extract_ass_command_name(cmd)
                if not name:
                    continue
                if name == "r":
                    has_reset = True
                else:
                    inline_groups.update(_ass_command_groups(cmd, name))

    if not has_reset and not inline_groups:
        return sanitized_prefix

    rebuilt_blocks: List[str] = []
    for m in _TAG_BLOCK_RE.finditer(sanitized_prefix):
        inner = m.group(0)[1:-1]
        kept_parts: List[str] = []
        for part in _split_ass_commands(inner):
            if not part.startswith("\\"):
                kept_parts.append(part)
                continue
            name = _extract_ass_command_name(part)
            if not name or name in _LINE_WIDE_ASS_COMMANDS:
                kept_parts.append(part)
                continue
            if has_reset:
                continue
            if _ass_command_groups(part, name) & inline_groups:
                continue
            kept_parts.append(part)
        if kept_parts:
            rebuilt_blocks.append("{" + "".join(kept_parts) + "}")
    return "".join(rebuilt_blocks)


def _strip_unclosed_override_tags(text: str) -> str:
    """Remove unclosed ``{\\...`` override command prefixes while keeping visible text."""
    if not text or "{" not in text:
        return text
    return _UNCLOSED_OVERRIDE_RE.sub("", text)


def _clean_text_segment(segment: str) -> str:
    """Strip unclosed override prefixes and stray braces from a non-tag text segment."""
    cleaned = _strip_unclosed_override_tags(segment)
    if "{" in cleaned or "}" in cleaned:
        cleaned = cleaned.replace("{", "").replace("}", "")
    return cleaned


def _tokenize(text: str) -> List[Tuple[str, str]]:
    """Split a Text field into ordered ('tag'|'text', value) tokens."""
    tokens: List[Tuple[str, str]] = []
    pos = 0
    for m in _TOKEN_TAG_RE.finditer(text):
        if m.start() > pos:
            gap = _clean_text_segment(text[pos:m.start()])
            if gap:
                tokens.append(("text", gap))
        inner = m.group(0)[1:-1].replace("{", "").replace("}", "")
        if inner:
            tokens.append(("tag", f"{{{inner}}}"))
        pos = m.end()
    if pos < len(text):
        tail = _clean_text_segment(text[pos:])
        if tail:
            tokens.append(("text", tail))
    return tokens


def _split_tags(text: str) -> Tuple[str, str, str, List[str]]:
    """Separate a Text field into (prefix_tags, suffix_tags, visible, inline_tags).

    ``prefix_tags`` / ``suffix_tags`` are the leading/trailing tag runs at the
    start/end of the line (positioning, fades, line-wide italics), ignoring
    intervening whitespace-only text tokens. ``visible`` is the human-readable
    text with ``\\N`` converted to newlines and ``\\h`` to spaces.
    ``inline_tags`` are any tag blocks left in the middle — dropped in this
    first version but reported so the caller can flag the line.
    """
    tokens = _tokenize(text)

    start = 0
    while start < len(tokens) and (tokens[start][0] == "tag" or not tokens[start][1].strip()):
        start += 1
    end = len(tokens)
    while end > start and (tokens[end - 1][0] == "tag" or not tokens[end - 1][1].strip()):
        end -= 1

    prefix = "".join(t[1] for t in tokens[:start] if t[0] == "tag")
    suffix = "".join(t[1] for t in tokens[end:] if t[0] == "tag")

    middle = tokens[start:end]
    inline_tags = [t[1] for t in middle if t[0] == "tag"]
    prefix = _reconcile_prefix_tags(prefix, inline_tags)
    visible_raw = "".join(t[1] for t in middle if t[0] == "text")

    visible = _ass_text_to_plain(visible_raw)
    return prefix, suffix, visible, inline_tags


def _ass_text_to_plain(text: str) -> str:
    """Convert ASS escapes to plain display text for the model."""
    text = text.replace("\\N", "\n").replace("\\n", "\n")
    text = text.replace("\\h", " ")
    return text.strip()


def strip_ass_overrides_to_plain_text(text: str) -> str:
    """Strip closed and unclosed ASS overrides and convert ASS escapes to plain text.

    Preserves visible words inside non-override curly braces (e.g. ``Keep {this} word``)
    and strips unclosed override prefixes (e.g. ``{\\i1Hello {world}`` -> ``Hello world``)
    before removing stray braces and converting ``\\N``, ``\\n``, and ``\\h`` escapes.
    """
    if not text:
        return ""
    clean_text = _CLOSED_OVERRIDE_RE.sub("", text)
    clean_text = _strip_unclosed_override_tags(clean_text)
    clean_text = clean_text.replace("{", "").replace("}", "")
    return _ass_text_to_plain(clean_text)


def _plain_to_ass_text(text: str) -> str:
    """Convert plain (possibly multi-line) text back to an ASS Text field body.

    Strips closed ``{\\...}`` override blocks and unclosed ``{\\...`` command
    prefixes before removing stray curly braces, so neither leaked override
    commands nor accidental override blocks can appear in ASS renderers while
    preserving plain words inside non-override braces (e.g. ``a {b} c``).
    """
    clean_text = _CLOSED_OVERRIDE_RE.sub("", text)
    clean_text = _strip_unclosed_override_tags(clean_text)
    clean_text = clean_text.replace("{", "").replace("}", "")
    return clean_text.replace("\r\n", "\n").replace("\n", "\\N")


def _classify(style: str, raw_text: str, effect: str = "") -> str:
    """Return the kind of event: dialogue | sign | karaoke | drawing.

    Ordering matters. Karaoke/effect detection runs first because templaters emit
    thousands of per-syllable events that carry ``\\pos``/``\\t`` but no ``\\k`` tag —
    keying off the tag alone would let them fall through to the ``\\pos``→"sign" rule and
    be (mis)translated. Three independent karaoke signals, most precise first:
      1. the ``Effect`` field ("fx"/"karaoke"/"template"/…) — the templater's own marker;
      2. the style name ("...Romaji...", "...Kanji...", "Karaoke");
      3. ``\\k``/``\\kf``/``\\ko`` timing tags in the text.
    Everything positioned but readable — signs, moving text (``\\move``/Banner/Scroll),
    typeset text on books/panels/screens — is classified "sign" and stays translatable.
    """
    if effect and _KARAOKE_EFFECT_RE.search(effect):
        return "karaoke"
    if style and _KARAOKE_STYLE_RE.search(style):
        return "karaoke"
    if _KARAOKE_RE.search(raw_text):
        return "karaoke"
    if _DRAWING_ON_RE.search(raw_text):
        return "drawing"
    if style and _SONG_STYLE_RE.search(style):
        return "lyrics"
    if style and _SIGN_STYLE_RE.search(style):
        return "sign"
    # Positioned / moving events are on-screen signs (books, panels, moving text)
    # rather than dialogue — readable, so translatable.
    if _POSITIONED_RE.search(raw_text):
        return "sign"
    return "dialogue"


@dataclass
class _PreparsedAss:
    """Internal handoff carrying a parsed SSAFile and its single-pass classifications."""

    subs: pysubs2.SSAFile
    # event index -> (kind, prefix, suffix, visible, inline_tags) for non-comment events
    event_meta: Dict[int, Tuple[str, str, str, str, List[str]]]
    fragmented_styles: set


def parse_ass_with_context(
    content: str,
    include_passthrough: bool = True,
    translate_lyrics: bool = True,
) -> Tuple[List[Dict], Optional[_PreparsedAss]]:
    """Parse .ass/.ssa content once, returning entries and a reusable ``_PreparsedAss``."""
    if not content:
        return [], None

    subs = pysubs2.SSAFile.from_string(content)

    raw_entries: List[Dict] = []
    event_meta: Dict[int, Tuple[str, str, str, str, List[str]]] = {}
    for idx, ev in enumerate(subs.events):
        # Comments stay in the file but are never offered for translation.
        if ev.is_comment:
            continue

        raw_text = ev.text or ""
        kind = _classify(ev.style or "", raw_text, getattr(ev, "effect", "") or "")
        prefix, suffix, visible, inline_tags = _split_tags(raw_text)
        event_meta[idx] = (kind, prefix, suffix, visible, inline_tags)

        reason = kind
        if kind == "drawing":
            translatable = False
        elif kind == "karaoke":
            translatable = False
        elif not visible.strip():
            translatable = False
            reason = "empty"
        elif kind == "lyrics":
            translatable = bool(translate_lyrics)
            reason = "lyrics"
        else:
            translatable = True
            reason = kind

        raw_entries.append({
            "id": "",  # assigned after sort
            "timecode": _ms_to_srt_timecode(ev.start, ev.end),
            "original": visible if translatable else _ass_text_to_plain(raw_text),
            "translated": "",
            "is_edited": False,
            # Flag lines where mid-line tags were dropped so a human re-applies them.
            "needs_review": bool(inline_tags) and translatable,
            "_ass": {
                "index": idx,
                "kind": kind,
                "reason": reason,
                "translatable": translatable,
                "prefix_tags": prefix,
                "suffix_tags": suffix,
                "inline_tags_dropped": inline_tags,
                "raw_text": raw_text,
                "start_ms": int(ev.start),
                "end_ms": int(ev.end),
                "style": ev.style,
                "name": ev.name,
                "layer": int(getattr(ev, "layer", 0) or 0),
                "margin_l": int(getattr(ev, "marginl", 0) or 0),
                "margin_r": int(getattr(ev, "marginr", 0) or 0),
                "margin_v": int(getattr(ev, "marginv", 0) or 0),
                "effect": getattr(ev, "effect", "") or "",
            },
        })

    # Sort by start time (ASS events are frequently out of order / overlapping),
    # then renumber so ids match display order — the reconstruction mapping uses
    # the stored event index, so reordering entries is safe.
    raw_entries.sort(key=lambda e: (e["_ass"]["start_ms"], e["_ass"]["index"]))
    fragmented_styles = find_fragmented_styles(raw_entries)
    if fragmented_styles:
        for e in raw_entries:
            meta = e.get("_ass") or {}
            if meta.get("translatable") is not False and (meta.get("style") or "") in fragmented_styles:
                meta["kind"] = "karaoke"
                meta["translatable"] = False
                e["needs_review"] = False

    if not include_passthrough:
        raw_entries = [e for e in raw_entries if e["_ass"].get("translatable", True)]

    for i, entry in enumerate(raw_entries, start=1):
        entry["id"] = str(i)

    preparsed = _PreparsedAss(
        subs=subs,
        event_meta=event_meta,
        fragmented_styles=fragmented_styles,
    )
    return raw_entries, preparsed


def parse_ass(
    content: str,
    include_passthrough: bool = True,
    translate_lyrics: bool = True,
) -> List[Dict]:
    """Parse .ass/.ssa content into pipeline-compatible subtitle entries.

    Entries are sorted by start time and assigned sequential string ids, exactly
    like ``parse_srt`` output. Each entry carries a private ``_ass`` block with
    everything ``reconstruct_ass`` needs to rebuild that event.
    """
    entries, _ = parse_ass_with_context(
        content,
        include_passthrough=include_passthrough,
        translate_lyrics=translate_lyrics,
    )
    return entries


def find_fragmented_styles(entries: List[Dict]) -> set:
    """Style names whose events are word-by-word animated lyrics, not readable lines.

    Song typesetting often splits every lyric into one positioned event per word or
    syllable ("Like", "the", "scar", ...) with no ``\\k`` tag and a style name like
    "OP-ENG" that none of the karaoke signals catch. Each fragment is meaningless on
    its own, so translating them produces word salad ("the" -> "την") while
    multiplying the line count. A style is fragmented when it is almost entirely
    positioned events (so never a dialogue style) and most of its many distinct texts
    are single words. Plain sign styles are exempt unless they are also song styles,
    so a map full of one-word place names keeps being translated.
    """
    by_style: Dict[str, List[Dict]] = {}
    for e in entries:
        meta = e.get("_ass") or {}
        if meta.get("translatable") is False:
            continue
        by_style.setdefault(meta.get("style") or "", []).append(e)

    def _is_positioned(entry: Dict) -> bool:
        meta = entry.get("_ass") or {}
        if meta.get("kind") == "sign":
            return True
        if _POSITIONED_RE.search(meta.get("raw_text") or ""):
            return True
        if _POSITIONED_RE.search(meta.get("prefix_tags") or ""):
            return True
        return False

    fragmented = set()
    for style, members in by_style.items():
        if _SIGN_STYLE_RE.search(style) and not _SONG_STYLE_RE.search(style):
            continue
        positioned = sum(1 for m in members if _is_positioned(m))
        if positioned < 0.8 * len(members):
            continue
        distinct = {(m.get("original") or "").strip() for m in members} - {""}
        # A style already named as a song needs less evidence than an anonymous one.
        if len(distinct) < (5 if _SONG_STYLE_RE.search(style) else 12):
            continue
        single_words = sum(1 for t in distinct if len(t) <= 12 and not re.search(r"\s", t))
        if single_words < 0.75 * len(distinct):
            continue
        word_counts = sorted(len(t.split()) for t in distinct)
        char_counts = sorted(len(t) for t in distinct)
        if word_counts[len(word_counts) // 2] > 2 and char_counts[len(char_counts) // 2] > 8:
            continue
        # Lyrics fragments appear one after another; labels on a map or diagram appear
        # together. Only a style whose events mostly start at different moments is
        # word-by-word text — unless it is explicitly named as a song.
        starts = {(m.get("_ass") or {}).get("start_ms") for m in members}
        if not _SONG_STYLE_RE.search(style) and len(starts) < 0.6 * len(members):
            continue
        fragmented.add(style)
    return fragmented


def _classify_ssa_events(
    subs: pysubs2.SSAFile,
) -> Tuple[Dict[int, Tuple[str, str, str, str, List[str]]], set]:
    """Single-pass event classification and fragmented style detection over ``subs.events``.

    Invokes ``_classify`` once per non-comment event and skips ``_split_tags`` for
    karaoke/drawing events whose visible text is never needed during reconstruction.
    """
    event_meta: Dict[int, Tuple[str, str, str, str, List[str]]] = {}
    frag_candidates: List[Dict] = []
    for idx, ev in enumerate(subs.events):
        if ev.is_comment:
            continue
        raw_text = ev.text or ""
        style = ev.style or ""
        kind = _classify(style, raw_text, getattr(ev, "effect", "") or "")
        if kind in ("karaoke", "drawing"):
            event_meta[idx] = (kind, "", "", "", [])
            continue
        prefix, suffix, visible, inline_tags = _split_tags(raw_text)
        event_meta[idx] = (kind, prefix, suffix, visible, inline_tags)
        if visible.strip():
            frag_candidates.append({
                "original": visible,
                "_ass": {
                    "style": style,
                    "kind": kind,
                    "translatable": True,
                    "raw_text": raw_text,
                    "prefix_tags": prefix,
                    "start_ms": int(ev.start),
                },
            })
    return event_meta, find_fragmented_styles(frag_candidates)


def _find_fragmented_styles_in_subs(subs: pysubs2.SSAFile) -> set:
    """Compute fragmented style names directly from a parsed SSAFile.

    Mirrors ``parse_ass`` filtering (comments, karaoke, drawings, and empty
    visible text are excluded) and delegates to ``find_fragmented_styles``.
    """
    _, fragmented_styles = _classify_ssa_events(subs)
    return fragmented_styles


def _find_best_slot_indexed(
    tc_start: int,
    tc_end: int,
    slot_starts: List[int],
    slot_ends: List[int],
    prefix_max_end: List[int],
    slot_event_indices: List[int],
    used_slots: set[int],
) -> int:
    """Return the index into sorted ``translatable_slots`` minimizing
    ``(-overlap, abs(tc_start - slot_start), used_flag, s_pos)``.

    Uses binary search over ``slot_starts`` and ``prefix_max_end`` to avoid an
    O(M) scan per cue while preserving exact tie-breaking semantics.
    """
    best_slot_idx = -1
    best_key = None

    if tc_start < tc_end:
        hi = bisect_left(slot_starts, tc_end)
        lo = bisect_right(prefix_max_end, tc_start)
        for s_pos in range(lo, hi):
            s_end = slot_ends[s_pos]
            if s_end <= tc_start:
                continue
            s_start = slot_starts[s_pos]
            overlap = (tc_end if tc_end < s_end else s_end) - (tc_start if tc_start > s_start else s_start)
            if overlap <= 0:
                continue
            key = (
                -overlap,
                abs(tc_start - s_start),
                1 if slot_event_indices[s_pos] in used_slots else 0,
                s_pos,
            )
            if best_key is None or key < best_key:
                best_key = key
                best_slot_idx = s_pos

    if best_slot_idx != -1:
        return best_slot_idx

    # Zero overlap for every slot: minimize (abs(tc_start - slot_start), used_flag, s_pos).
    n_slots = len(slot_starts)
    p = bisect_left(slot_starts, tc_start)
    d_left = tc_start - slot_starts[p - 1] if p > 0 else None
    d_right = slot_starts[p] - tc_start if p < n_slots else None

    if d_right is None or (d_left is not None and d_left < d_right):
        cand_lo = bisect_left(slot_starts, slot_starts[p - 1])
        cand_hi = p
    elif d_left is None or d_right < d_left:
        cand_lo = p
        cand_hi = bisect_right(slot_starts, slot_starts[p])
    else:
        cand_lo = bisect_left(slot_starts, slot_starts[p - 1])
        cand_hi = bisect_right(slot_starts, slot_starts[p])

    for s_pos in range(cand_lo, cand_hi):
        if slot_event_indices[s_pos] not in used_slots:
            return s_pos
    return cand_lo


def refresh_passthrough(entries: List[Dict]) -> int:
    """Re-apply the current karaoke rules to entries parsed by an older version (in place).

    Episodes are parsed once at import, so rule improvements (e.g. recognising
    "OP-ROM" as romaji) would otherwise never reach existing projects. Only ever
    turns translatable events into passthrough, never the reverse. Returns how many
    entries changed; non-ASS rows are ignored.
    """
    changed = 0
    for e in entries:
        meta = e.get("_ass")
        if not isinstance(meta, dict) or meta.get("translatable") is False:
            continue
        effect = meta.get("effect") or ""
        if _KARAOKE_STYLE_RE.search(meta.get("style") or "") or (effect and _KARAOKE_EFFECT_RE.search(effect)):
            meta["kind"] = "karaoke"
            meta["translatable"] = False
            e["needs_review"] = False
            changed += 1
    return changed + demote_fragmented_styles(entries)


def demote_fragmented_styles(entries: List[Dict]) -> int:
    """Mark events of fragmented lyric styles as karaoke passthrough (in place).

    They then export exactly as authored instead of being translated word by word.
    Returns how many entries were demoted.
    """
    styles = find_fragmented_styles(entries)
    if not styles:
        return 0
    demoted = 0
    for e in entries:
        meta = e.get("_ass") or {}
        if meta.get("translatable") is not False and (meta.get("style") or "") in styles:
            meta["kind"] = "karaoke"
            meta["translatable"] = False
            e["needs_review"] = False
            demoted += 1
    return demoted


# ASS "Name" values that label a kind of line rather than a speaker.
_NOT_SPEAKERS = {"sign", "signs", "ts", "typeset", "typesetting", "title", "titles", "op", "ed", "insert", "song",
                 "songs", "lyrics", "karaoke", "kfx", "tl", "tlc", "tl note", "tn", "note", "notes", "credit",
                 "credits", "staff", "default", "main", "top", "italics", "flashback", "eyecatch", "next episode",
                 "preview", "logo", "text", "caption", "captions", "sfx", "fx", "music", "bgm", "on screen", "narrator",
                 "unknown", "none", "n/a"}


def speaker_of(meta: Optional[Dict]) -> str:
    """The character an ASS event's Name field names ("" for none, or for labels such as "Signs" or "OP")."""
    name = " ".join(str((meta or {}).get("name") or "").split())
    if not name or len(name) > 40 or name.lower() in _NOT_SPEAKERS or not any(c.isalpha() for c in name):
        return ""
    return name


def layer_key(slots: Dict[tuple, List[str]], base: tuple, speaker: str) -> tuple:
    """The dedup key of a spoken line at ``base`` (its times and text). Stacked typesetting layers are one line,
    but two *named* speakers saying the same thing at the same moment are two: the translation may differ with
    their gender. A layer that names nobody belongs with one that does. ``slots``: this episode's lines so far."""
    who = " ".join((speaker or "").split()).casefold()
    known = slots.setdefault(base, [])
    for i, name in enumerate(known):
        if not who or not name or name == who:
            known[i] = name or who
            return (*base, i)
    known.append(who)
    return (*base, len(known) - 1)


def is_song_meta(meta: Optional[Dict]) -> bool:
    """True when an ASS event's metadata marks it as song lyrics (OP/ED/insert)."""
    if not isinstance(meta, dict) or not meta:
        return False
    return (
        meta.get("kind") == "lyrics"
        or meta.get("reason") == "lyrics"
        or bool(_SONG_STYLE_RE.search(meta.get("style") or ""))
    )


def cue_speaker(cue: Dict) -> str:
    """The character a spoken ASS cue's Name field names ("" for none, for labels such as "Default" or
    "Sign", and for signs and songs)."""
    meta = cue.get("_ass") if isinstance(cue.get("_ass"), dict) else None
    if not meta or meta.get("kind") == "sign" or is_song_meta(meta):
        return ""
    return speaker_of(meta)


def unify_layer_duplicates(
    entries: List[Dict],
    lang_code: Optional[str] = None,
    primary_lang_code: Optional[str] = None,
) -> int:
    """Make layered typesetting share ONE translation (mutates ``entries`` in place).

    Typesetters draw a single on-screen sign/lyric as several stacked events — a border
    layer, a glow/shadow layer, a fill layer — each an identical visible string at the
    same timecode but a different style. Translated independently they can diverge (the
    border says one thing, the fill another), which renders as a broken sign. Group the
    translatable events by ``(start_ms, end_ms, visible original)`` and, for every group
    with more than one member, copy the first non-empty translation onto all of them.
    Two *named* speakers saying the same words at the same moment are two lines
    (``layer_key``), as in the translation-time deduplication.

    ``lang_code`` scopes reads and writes to one language. With ``primary_lang_code`` the
    primary ``translated`` field is only read or written when it holds that language.

    This is an OUTPUT-level fix, so it runs on the export copy in ``reconstruct_*`` — the
    editor's 1:1 ``data.json`` keeps each layer as its own row. Returns how many entries
    were rewritten (for logging/tests).
    """
    groups: Dict[Tuple, List[Dict]] = {}
    speaker_slots: Dict[Tuple, List[str]] = {}
    for e in entries:
        meta = e.get("_ass") or {}
        if meta.get("translatable") is False:
            continue  # karaoke / drawing — never translated, so nothing to unify
        original = (e.get("original") or "").strip()
        if not original:
            continue
        base = (meta.get("start_ms"), meta.get("end_ms"), original)
        key = layer_key(speaker_slots, base, cue_speaker(e))
        groups.setdefault(key, []).append(e)

    def _text(entry: Dict) -> str:
        return get_entry_translation(entry, lang_code, primary_lang_code=primary_lang_code)

    rewritten = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        winner = next((_text(m) for m in members if _text(m).strip()), "")
        if not winner:
            continue
        for m in members:
            if _text(m) != winner:
                set_entry_translation(m, winner, lang_code, primary_lang_code=primary_lang_code)
                rewritten += 1
    return rewritten


def _ass_target_font(lang_code: Optional[str], custom_font: Optional[str] = None) -> Optional[str]:
    """Return the preferred font for the target language in ASS styling.

    Greek (and other non-Latin scripts) require fonts with complete Unicode glyph
    coverage. Custom fansub fonts in English releases (e.g. 'Fontin Sans Rg') lack
    Greek letters like 'π' and 'μ', causing them to render as blank spaces in video players.
    'Arial' is universally available across all operating systems, smart TVs, MPV,
    VLC, MPC-HC, Plex, and Jellyfin with 100% Greek Unicode coverage and clean styling.
    """
    if custom_font:
        return custom_font
    if lang_code and str(lang_code).lower().strip() in ("el", "gre", "ell", "greek"):
        return "Arial"
    return None


def reconstruct_ass(
    parsed_data: List[Dict],
    original_content: Optional[str] = None,
    font_scale: float = 1.0,
    target_font: Optional[str] = None,
    target_lang_code: Optional[str] = None,
    deleted_event_indices: Optional[set[int]] = None,
    primary_lang_code: Optional[str] = None,
    _preparsed: Optional[_PreparsedAss] = None,
) -> str:
    """Rebuild an .ass file, re-injecting translations into translatable events.

    When ``original_content`` is provided the original document (script info,
    styles, comments, karaoke, drawings) is preserved and only translatable
    events are rewritten. Otherwise a minimal self-contained document is built
    from the per-entry metadata.

    ``font_scale`` (default 1.0) multiplies every style's Fontsize. Use a value
    below 1.0 (e.g. 0.85) for target scripts like Greek that render visually
    larger than Latin at the same nominal size.

    ``target_lang_code`` / ``target_font`` remaps style font families to a font
    with full Unicode coverage (e.g. Arial for Greek), fixing missing characters
    like 'π' and 'μ' in players.

    ``primary_lang_code`` scopes legacy ``entry["translated"]`` fallbacks via
    ``get_entry_translation`` so secondary-language exports never leak
    primary-language text.
    """
    chosen_font = _ass_target_font(target_lang_code, target_font)

    if original_content or _preparsed is not None:
        if _preparsed is not None:
            subs = _preparsed.subs
            event_meta = _preparsed.event_meta
            fragmented_styles = _preparsed.fragmented_styles
        else:
            subs = pysubs2.SSAFile.from_string(original_content)
            event_meta, fragmented_styles = _classify_ssa_events(subs)

        # --- Scale style font sizes for the target language ---------------
        if font_scale != 1.0:
            for style in subs.styles.values():
                style.fontsize = max(1, round(style.fontsize * font_scale))

        # --- Remap styles to target font if language requires Unicode replacement ---
        if chosen_font:
            for style in subs.styles.values():
                style.fontname = chosen_font
                style.encoding = 1

        deleted_event_indices: set[int] = {int(i) for i in (deleted_event_indices or ())}
        for e in parsed_data:
            if e.get("deleted") is True:
                for k in ("ass_event_idx", "index"):
                    v = e.get(k)
                    if isinstance(v, int):
                        deleted_event_indices.add(v)
                ass_meta = e.get("_ass")
                if isinstance(ass_meta, dict):
                    for k in ("ass_event_idx", "index"):
                        v = ass_meta.get(k)
                        if isinstance(v, int):
                            deleted_event_indices.add(v)

        # An index can map to SEVERAL entries: export auto-splitting cuts an over-long
        # cue into parts that share the source event's duration. The first part reuses
        # (and, when flagged ``split``, retimes) the original event; extra parts become
        # cloned events inserted right after it.
        by_index: Dict[int, List[Dict]] = {}
        for e in parsed_data:
            if e.get("deleted") is True:
                continue
            if isinstance(e.get("_ass"), dict) and "index" in e["_ass"]:
                by_index.setdefault(e["_ass"]["index"], []).append(e)
        # ``parse_ass`` surfaces *every* non-comment event, so when the entries carry
        # ``_ass`` indexes a non-comment event missing from ``by_index`` was deleted in
        # the editor and must be dropped — otherwise its untranslated source text would
        # leak into the styled output. Comments are never surfaced, so they are always
        # kept untouched. If no entry carries an index (e.g. a structure-authoritative
        # rebuild with plain rows) we can't tell deletions from never-surfaced events,
        # so every event is preserved as before.
        has_any_translation = any(
            bool(
                get_entry_translation(
                    e,
                    target_lang_code=target_lang_code,
                    primary_lang_code=primary_lang_code,
                )
            )
            for e in parsed_data
            if not e.get("deleted")
        )
        can_prune = bool(by_index)
        kept_events = []
        sign_items = []

        if not by_index and has_any_translation:
            # Fallback for plain rows (e.g. structure-authoritative or index-less rebuilds):
            # match translatable non-comment events in chronological (start_ms, index) order
            # to align with parse_ass() output, and clone the nearest template event for any
            # excess split rows instead of dropping them.
            translatable_slots: List[Tuple[int, pysubs2.SSAEvent, str, str, str, str, List[str]]] = []
            for idx, ev in enumerate(subs.events):
                if deleted_event_indices and idx in deleted_event_indices:
                    continue
                if ev.is_comment:
                    continue
                kind, prefix, suffix, visible, inline_tags = event_meta[idx]
                translatable = (
                    kind not in ("karaoke", "drawing")
                    and bool(visible.strip())
                    and (ev.style or "") not in fragmented_styles
                )
                if translatable:
                    translatable_slots.append((idx, ev, kind, prefix, suffix, visible, inline_tags))

            translatable_slots.sort(key=lambda item: (int(item[1].start), item[0]))

            slot_entries: Dict[int, List[Dict]] = {}
            dropped_slots: set[int] = set()
            orphan_entries: List[Dict] = []

            if not translatable_slots:
                orphan_entries = [e for e in parsed_data if e.get("deleted") is not True]
            elif len(parsed_data) <= len(translatable_slots):
                for slot_pos, entry in enumerate(parsed_data):
                    slot_idx = translatable_slots[slot_pos][0]
                    if entry.get("deleted") is True:
                        dropped_slots.add(slot_idx)
                    else:
                        slot_entries.setdefault(slot_idx, []).append(entry)
            else:
                slot_starts = [int(item[1].start) for item in translatable_slots]
                slot_ends = [int(item[1].end) for item in translatable_slots]
                slot_event_indices = [item[0] for item in translatable_slots]
                prefix_max_end: List[int] = []
                running_max = -1
                for s_end in slot_ends:
                    if not prefix_max_end or s_end > running_max:
                        running_max = s_end
                    prefix_max_end.append(running_max)

                used_slots: set[int] = set()
                for row_pos, entry in enumerate(parsed_data):
                    if entry.get("deleted") is True:
                        continue
                    tc_pair = _parse_srt_timecode_ms(entry.get("timecode", ""))
                    if tc_pair is not None:
                        tc_start, tc_end = tc_pair
                        best_slot_idx = _find_best_slot_indexed(
                            tc_start,
                            tc_end,
                            slot_starts,
                            slot_ends,
                            prefix_max_end,
                            slot_event_indices,
                            used_slots,
                        )
                        slot_idx = slot_event_indices[best_slot_idx]
                    else:
                        slot_idx = slot_event_indices[min(row_pos, len(translatable_slots) - 1)]
                    used_slots.add(slot_idx)
                    slot_entries.setdefault(slot_idx, []).append(entry)

            slot_meta_by_idx = {
                idx: (kind, prefix, suffix, visible, inline_tags)
                for idx, _ev, kind, prefix, suffix, visible, inline_tags in translatable_slots
            }

            for idx, ev in enumerate(subs.events):
                if deleted_event_indices and idx in deleted_event_indices:
                    continue
                if idx in dropped_slots:
                    continue
                mapped = slot_entries.get(idx)
                if not mapped:
                    kept_events.append(ev)
                    continue
                kind, raw_prefix, raw_suffix, visible, raw_inline_tags = slot_meta_by_idx[idx]
                for part_no, entry in enumerate(mapped):
                    target = ev if part_no == 0 else _copy.copy(ev)
                    tc_pair = _parse_srt_timecode_ms(entry.get("timecode", ""))
                    if tc_pair is not None:
                        target.start, target.end = tc_pair
                    text = get_entry_translation(
                        entry,
                        target_lang_code=target_lang_code,
                        primary_lang_code=primary_lang_code,
                    )
                    if text and not is_untranslatable_text(visible):
                        prefix = _reconcile_prefix_tags(raw_prefix, raw_inline_tags)
                        suffix = _sanitize_tag_blocks(raw_suffix)
                        prefix = _remap_inline_font_tags(prefix, chosen_font)
                        ass_body = _plain_to_ass_text(text)
                        target.text = prefix + ass_body + suffix
                        if kind == "sign" and text.strip() != visible.strip() and text.strip() != (entry.get("original") or "").strip():
                            sign_items.append((target, prefix, _ass_text_to_plain(ass_body), suffix,
                                               int(target.start), int(target.end)))
                    kept_events.append(target)

            if orphan_entries:
                fallback_style = "Default" if "Default" in subs.styles else (next(iter(subs.styles), "Default"))
                for entry in orphan_entries:
                    text = get_entry_translation(
                        entry,
                        target_lang_code=target_lang_code,
                        primary_lang_code=primary_lang_code,
                    )
                    if not text:
                        text = entry.get("original") or ""
                    tc_pair = _parse_srt_timecode_ms(entry.get("timecode", ""))
                    start_ms, end_ms = tc_pair if tc_pair is not None else (0, 0)
                    kept_events.append(pysubs2.SSAEvent(
                        start=start_ms,
                        end=end_ms,
                        text=_plain_to_ass_text(text),
                        style=fallback_style,
                    ))

            if sign_items:
                from utils.ass_sign_fit import fit_sign_events
                try:
                    fit_sign_events(subs, sign_items)
                except Exception:
                    pass
            subs.events = kept_events
            return subs.to_string("ass")

        has_lyrics_in_parsed = any(
            (e.get("_ass") or {}).get("reason") == "lyrics" or (e.get("_ass") or {}).get("kind") == "lyrics"
            for e in parsed_data
        )
        for idx, ev in enumerate(subs.events):
            if idx in deleted_event_indices:
                continue
            entries = by_index.get(idx)
            if not entries:
                if ev.is_comment or not can_prune:
                    kept_events.append(ev)  # comment or non-pruning pass — leave untouched
                    continue
                # Check why it's not in by_index: passthrough events (drawing, karaoke,
                # empty, fragmented styles, or non-translated lyrics) are omitted from
                # zero-duplication storage.
                kind, _, _, visible, _ = event_meta[idx]
                is_passthrough = (
                    kind in ("karaoke", "drawing")
                    or not visible.strip()
                    or is_untranslatable_text(visible, kind=kind)
                    or (kind == "lyrics" and not has_lyrics_in_parsed)
                    or (ev.style or "") in fragmented_styles
                )

                if is_passthrough:
                    kept_events.append(ev)  # passthrough — leave untouched
                    continue

                continue  # translatable dialogue/sign/lyrics deleted in editor — drop
            orig_start, orig_end = int(ev.start), int(ev.end)
            for part_no, entry in enumerate(entries):
                if entry.get("deleted") is True:
                    continue
                meta = entry["_ass"]
                target = ev if part_no == 0 else _copy.copy(ev)
                resolved_start, resolved_end = _resolve_event_timing(entry, meta, orig_start, orig_end)
                if (
                    len(entries) > 1
                    or meta.get("split")
                    or (resolved_start, resolved_end) != (orig_start, orig_end)
                ):
                    target.start = resolved_start
                    target.end = resolved_end
                if meta.get("translatable"):
                    text = ""
                    if has_any_translation:
                        text = get_entry_translation(
                            entry,
                            target_lang_code=target_lang_code,
                            primary_lang_code=primary_lang_code,
                        )
                    # An event nobody translated keeps its authored text — blanking it
                    # would silently delete signs and info cards from the output.
                    if text and not is_untranslatable_text(entry.get("original", ""), kind=meta.get("kind")):
                        prefix = _reconcile_prefix_tags(
                            meta.get("prefix_tags", ""),
                            meta.get("inline_tags_dropped"),
                        )
                        suffix = _sanitize_tag_blocks(meta.get("suffix_tags", ""))
                        prefix = _remap_inline_font_tags(prefix, chosen_font)
                        ass_body = _plain_to_ass_text(text)
                        target.text = (
                            prefix
                            + ass_body
                            + suffix
                        )
                        # Text left as authored keeps the typesetter's layout; only real
                        # translations need to be fitted to the frame.
                        if meta.get("kind") == "sign" and text.strip() != (entry.get("original") or "").strip():
                            sign_items.append((target, prefix, _ass_text_to_plain(ass_body), suffix,
                                               int(target.start),
                                               int(target.end)))
                    # else: pure round trip without translation — target.text remains untouched (ev.text)
                # else karaoke / drawing — leave raw
                kept_events.append(target)
        if sign_items:
            # Greek is longer than the English the signs were sized for: keep it inside the frame.
            from utils.ass_sign_fit import fit_sign_events
            try:
                fit_sign_events(subs, sign_items)
            except Exception:
                pass  # layout polish must never break an export
        subs.events = kept_events
        return subs.to_string("ass")

    # --- Fallback: no original document available -------------------------
    subs = pysubs2.SSAFile()
    default_style = pysubs2.SSAStyle()
    if chosen_font:
        default_style.fontname = chosen_font
        default_style.encoding = 1
    if font_scale != 1.0:
        default_style.fontsize = max(1, round(default_style.fontsize * font_scale))
    subs.styles["Default"] = default_style

    for entry in parsed_data:
        if entry.get("deleted") is True:
            continue
        meta = entry.get("_ass", {}) or {}
        text = ""
        if meta.get("translatable", True):
            text = get_entry_translation(
                entry,
                target_lang_code=target_lang_code,
                primary_lang_code=primary_lang_code,
            )
        if meta.get("translatable", True) and (text or "raw_text" not in meta):
            prefix = _reconcile_prefix_tags(
                meta.get("prefix_tags", ""),
                meta.get("inline_tags_dropped"),
            )
            suffix = _sanitize_tag_blocks(meta.get("suffix_tags", ""))
            prefix = _remap_inline_font_tags(prefix, chosen_font)
            body = (
                prefix
                + _plain_to_ass_text(text)
                + suffix
            )
        else:
            body = meta.get("raw_text", entry.get("original", ""))

        # Derive timing from metadata, falling back to the SRT timecode string.
        start_ms = meta.get("start_ms")
        end_ms = meta.get("end_ms")
        if start_ms is None or end_ms is None:
            start_ms, end_ms = _srt_timecode_to_ms(entry.get("timecode", ""))

        subs.events.append(pysubs2.SSAEvent(
            start=start_ms,
            end=end_ms,
            text=body,
            style=meta.get("style") or "Default",
            name=meta.get("name") or "",
            layer=meta.get("layer", 0) or 0,
            marginl=meta.get("margin_l", 0) or 0,
            marginr=meta.get("margin_r", 0) or 0,
            marginv=meta.get("margin_v", 0) or 0,
            effect=meta.get("effect", "") or "",
        ))
    return subs.to_string("ass")


def _parse_srt_timecode_ms(timecode: str) -> Optional[Tuple[int, int]]:
    """Parse an ``HH:MM:SS,mmm --> HH:MM:SS,mmm`` string into (start_ms, end_ms), or None if invalid."""
    if not timecode or "-->" not in timecode:
        return None
    parts = timecode.split("-->")
    if len(parts) != 2:
        return None

    def one(tc: str) -> Optional[int]:
        tc = tc.strip().replace(".", ",")
        m = re.match(r"^(\d{1,2}):(\d{2}):(\d{2}),(\d{3})$", tc)
        if not m:
            return None
        h, mn, s, ms = (int(x) for x in m.groups())
        return ((h * 60 + mn) * 60 + s) * 1000 + ms

    start_ms = one(parts[0])
    end_ms = one(parts[1])
    if start_ms is None or end_ms is None or end_ms < start_ms:
        return None
    if start_ms == 0 and end_ms == 0:
        return None
    return start_ms, end_ms


def _resolve_event_timing(
    entry: Dict,
    meta: Dict,
    orig_start: int,
    orig_end: int,
) -> Tuple[int, int]:
    """Resolve authoritative (start_ms, end_ms) for an indexed ASS entry.

    Prefers a modified ``entry["timecode"]`` over ``orig_start``/``orig_end``,
    otherwise falls back to modified ``meta["start_ms"]``/``meta["end_ms"]``.
    """
    tc_pair = _parse_srt_timecode_ms(entry.get("timecode", ""))
    meta_start = meta.get("start_ms")
    meta_end = meta.get("end_ms")
    meta_pair = (
        (int(meta_start), int(meta_end))
        if meta_start is not None and meta_end is not None
        else None
    )
    orig_pair = (orig_start, orig_end)
    if tc_pair is not None and tc_pair != orig_pair:
        return tc_pair
    if meta_pair is not None and meta_pair != orig_pair:
        return meta_pair
    return orig_pair


def _srt_timecode_to_ms(timecode: str) -> Tuple[int, int]:
    """Parse an ``HH:MM:SS,mmm --> HH:MM:SS,mmm`` string into (start_ms, end_ms)."""
    def one(tc: str) -> int:
        tc = tc.strip().replace(".", ",")
        m = re.match(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})", tc)
        if not m:
            return 0
        h, mn, s, ms = (int(x) for x in m.groups())
        return ((h * 60 + mn) * 60 + s) * 1000 + ms

    parts = timecode.split("-->")
    if len(parts) != 2:
        return 0, 0
    return one(parts[0]), one(parts[1])


export_ass = reconstruct_ass


def _norm_lyric(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _lyric_key(text: str) -> str:
    return _norm_lyric(text).casefold()


def _is_lyric_entry(entry: Dict) -> bool:
    meta = entry.get("_ass") if isinstance(entry.get("_ass"), dict) else {}
    if meta.get("translatable") is False:
        return False
    if meta.get("kind") in ("karaoke", "drawing"):
        return False
    if meta.get("reason") in ("karaoke", "drawing", "empty"):
        return False
    return (
        meta.get("reason") == "lyrics"
        or meta.get("kind") == "lyrics"
        or bool(_SONG_STYLE_RE.search(meta.get("style") or ""))
    )


def _normalize_lyric_bucket(bucket: Dict[Any, Any]) -> Dict[str, str]:
    normalized: Dict[str, str] = {}
    for raw_k, raw_v in bucket.items():
        if isinstance(raw_k, str) and isinstance(raw_v, str):
            norm_k = _lyric_key(raw_k)
            val = raw_v.strip()
            if norm_k and val:
                normalized[norm_k] = val
    return normalized


def _extract_legacy_flat_lyrics(raw_memory: Dict[Any, Any]) -> Dict[str, str]:
    legacy: Dict[str, str] = {}
    for raw_k, raw_v in raw_memory.items():
        if isinstance(raw_k, str) and isinstance(raw_v, str):
            norm_k = _lyric_key(raw_k)
            val = raw_v.strip()
            if norm_k and val:
                legacy[norm_k] = val
    return legacy


def apply_song_lyrics_memory(
    entries: List[Dict],
    project_meta: Dict,
    target_lang_code: str = "el",
    is_primary: bool = True,
) -> int:
    """Pre-fill recurring OP/ED lyrics across episodes from project lyrics memory."""
    if project_meta is None or not entries:
        return 0
    raw_memory = project_meta.get("song_lyrics_memory")
    if not isinstance(raw_memory, dict) or not raw_memory:
        return 0

    lang_code = (target_lang_code or "el").strip() or "el"
    primary_lang_code = lang_code if is_primary else ""

    lookup: Dict[str, str] = {}
    if is_primary:
        lookup.update(_extract_legacy_flat_lyrics(raw_memory))
    lang_bucket = raw_memory.get(lang_code)
    if isinstance(lang_bucket, dict):
        lookup.update(_normalize_lyric_bucket(lang_bucket))
    if not lookup:
        return 0

    applied = 0
    for entry in entries:
        if not _is_lyric_entry(entry):
            continue

        existing = get_entry_translation(
            entry,
            target_lang_code=lang_code,
            primary_lang_code=primary_lang_code,
        )
        if existing.strip():
            continue

        orig_key = _lyric_key(entry.get("original", ""))
        if not orig_key:
            continue
        translation = lookup.get(orig_key)
        if translation:
            set_entry_translation(
                entry,
                translation,
                target_lang_code=lang_code,
                primary_lang_code=primary_lang_code,
            )
            entry["from_lyrics_memory"] = True
            applied += 1

    return applied


def record_song_lyrics_memory(
    entries: List[Dict],
    project_meta: Dict,
    target_lang_code: str = "el",
    is_primary: bool = True,
) -> bool:
    """Store translated song lyrics in project metadata scoped by target language."""
    if project_meta is None or not entries:
        return False

    lang_code = (target_lang_code or "el").strip() or "el"
    primary_lang_code = lang_code if is_primary else ""

    raw_memory = project_meta.get("song_lyrics_memory")
    if not isinstance(raw_memory, dict):
        raw_memory = {}
        project_meta["song_lyrics_memory"] = raw_memory

    existing_bucket = raw_memory.get(lang_code)
    bucket = _normalize_lyric_bucket(existing_bucket) if isinstance(existing_bucket, dict) else {}
    modified = False

    for entry in entries:
        if not _is_lyric_entry(entry):
            continue

        trans = get_entry_translation(
            entry,
            target_lang_code=lang_code,
            primary_lang_code=primary_lang_code,
        ).strip()
        orig_key = _lyric_key(entry.get("original", ""))
        if trans and orig_key:
            if bucket.get(orig_key) != trans:
                bucket[orig_key] = trans
                modified = True

    if modified:
        if is_primary:
            legacy_entries = _extract_legacy_flat_lyrics(raw_memory)
            for legacy_k, legacy_v in legacy_entries.items():
                bucket.setdefault(legacy_k, legacy_v)
            for flat_k in [k for k, v in raw_memory.items() if isinstance(k, str) and isinstance(v, str)]:
                del raw_memory[flat_k]
        raw_memory[lang_code] = bucket

    return modified


def merge_song_lyrics_memory(
    target_meta: Dict,
    source_memory: Optional[Dict],
    *,
    lang_codes: Optional[Iterable[str]] = None,
    primary_lang_code: Optional[str] = None,
) -> Dict[str, Any]:
    """Deep-merge per-language song lyrics maps into ``target_meta['song_lyrics_memory']``.

    Preserves sibling language buckets and existing entries within merged buckets.
    When ``primary_lang_code`` is provided, promotes legacy flat string entries
    into that primary language bucket and removes stale top-level flat keys.
    """
    if target_meta is None:
        return {}

    target_mem = target_meta.get("song_lyrics_memory")
    if not isinstance(target_mem, dict):
        target_mem = {}
        target_meta["song_lyrics_memory"] = target_mem

    primary_code = (primary_lang_code or "").strip() or None

    if primary_code:
        legacy_target = _extract_legacy_flat_lyrics(target_mem)
        if legacy_target:
            existing_primary = target_mem.get(primary_code)
            primary_bucket = (
                _normalize_lyric_bucket(existing_primary)
                if isinstance(existing_primary, dict)
                else {}
            )
            for legacy_k, legacy_v in legacy_target.items():
                primary_bucket.setdefault(legacy_k, legacy_v)
            for flat_k in [k for k, v in target_mem.items() if isinstance(k, str) and isinstance(v, str)]:
                del target_mem[flat_k]
            target_mem[primary_code] = primary_bucket

    if not isinstance(source_memory, dict) or not source_memory:
        return target_mem

    if lang_codes is not None:
        codes_to_merge: List[str] = []
        for raw_code in lang_codes:
            code = (raw_code or "").strip()
            if code and code not in codes_to_merge:
                codes_to_merge.append(code)
    else:
        codes_to_merge = [
            k for k, v in source_memory.items() if isinstance(k, str) and isinstance(v, dict)
        ]

    if primary_code and (lang_codes is None or primary_code in codes_to_merge):
        legacy_source = _extract_legacy_flat_lyrics(source_memory)
        if legacy_source:
            existing_primary = target_mem.get(primary_code)
            primary_bucket = (
                _normalize_lyric_bucket(existing_primary)
                if isinstance(existing_primary, dict)
                else {}
            )
            for legacy_k, legacy_v in legacy_source.items():
                primary_bucket.setdefault(legacy_k, legacy_v)
            target_mem[primary_code] = primary_bucket

    for code in codes_to_merge:
        src_bucket = source_memory.get(code)
        if not isinstance(src_bucket, dict):
            continue
        normalized_src = _normalize_lyric_bucket(src_bucket)
        if not normalized_src:
            continue
        existing_dst = target_mem.get(code)
        dst_bucket = (
            _normalize_lyric_bucket(existing_dst)
            if isinstance(existing_dst, dict)
            else {}
        )
        dst_bucket.update(normalized_src)
        target_mem[code] = dst_bucket

    return target_mem


def ass_text_to_dialogue_srt(ass_text: str) -> str:
    """Convert an ASS/SSA document to plain SRT containing only deduplicated spoken dialogue cues."""
    from utils.srt_parser import normalize_srt_cue_text

    rows = parse_ass(ass_text)
    cues, seen = [], set()
    for r in rows:
        meta = r.get("_ass") or {}
        if meta.get("kind") != "dialogue":
            continue
        if meta.get("translatable") is False and meta.get("reason") != "empty":
            continue
        raw_source = meta.get("raw_text")
        if raw_source is None:
            raw_source = r.get("original") or ""
        cue_text = normalize_srt_cue_text(strip_ass_overrides_to_plain_text(raw_source))
        if not cue_text:
            continue
        tc = r.get("timecode") or ""
        start, end = _srt_timecode_to_ms(tc)
        key = (start, end, cue_text)
        if key in seen:
            continue
        seen.add(key)
        cues.append((start, end, tc, cue_text))
    cues.sort(key=lambda c: (c[0], c[1]))
    return "\n".join(f"{i}\n{tc}\n{t}\n" for i, (_, _, tc, t) in enumerate(cues, start=1))


