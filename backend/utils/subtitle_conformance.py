"""
Subtitle conformance (Plan 13) — reading-speed (CPS), line length, line count.

Measures translated lines against configurable limits, can re-wrap over-long lines
(balanced split, timings untouched), and flags residual violations for review.
"""

import re
from typing import Dict, List, Optional, Tuple

from utils.language_profiles import get_profile
from utils.srt_parser import timecode_to_ms
from utils.translation_lookup import get_entry_translation, set_entry_translation

_TAG_RE = re.compile(
    r"(</?[A-Za-z][A-Za-z0-9]*(?:[ \t][^<>\r\n]*?)?[ \t]*/?>|\{\\[^}\r\n]*\})"
)
_VISUAL_LINE_BREAK_RE = re.compile(r"\r?\n|\\[Nn]")
_CLOSING_HTML_TAG_RE = re.compile(r"^(?:</[A-Za-z][A-Za-z0-9]*[ \t]*>)+$")
# An ASS block that only switches formatting off ({\i0}, {\b0\i0}, a bare {\r}).
_CLOSING_ASS_BLOCK_RE = re.compile(r"^\{(?:\\(?:[ibus]0|r)[ \t]*)+\}$")
_VOID_HTML_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
_BALANCE_TOKEN_RE = re.compile(
    r"\{[^{}\r\n]*\\(?![Nnh])[^{}\r\n]*\}|<(/?)([A-Za-z][A-Za-z0-9]*)(?:[ \t][^<>\r\n]*?)?[ \t]*(/?)>"
)
_TOGGLE_ASS_COMMANDS = frozenset({"i", "b", "u", "s"})
_NON_CARRIED_ASS_COMMANDS = frozenset({"t", "fad", "fade", "k", "kf", "ko"})


def split_visual_lines(text: str) -> List[str]:
    """Split subtitle text into visual lines on literal newlines and ASS ``\\N``/``\\n``
    breaks without splitting inside HTML or ASS override tags."""
    if not text:
        return [""]
    lines: List[str] = []
    cur: List[str] = []
    for part in _TAG_RE.split(text):
        if not part:
            continue
        if _TAG_RE.fullmatch(part):
            cur.append(part)
        else:
            segs = _VISUAL_LINE_BREAK_RE.split(part)
            cur.append(segs[0])
            for seg in segs[1:]:
                lines.append("".join(cur))
                cur = [seg]
    lines.append("".join(cur))
    return lines


def _detect_line_break(text: str) -> str:
    """Return ``'\\N'`` when the cue uses ASS ``\\N`` line breaks outside tags, else ``'\\n'``."""
    if not text or "\\N" not in text:
        return "\n"
    for part in _TAG_RE.split(text):
        if part and not _TAG_RE.fullmatch(part) and "\\N" in part:
            return "\\N"
    return "\n"


def _visible_text(s: str) -> str:
    """Visible text as the viewer sees it (strip tags, map ASS ``\\h`` to space, drop breaks)."""
    plain = _TAG_RE.sub("", s or "")
    plain = plain.replace("\\h", " ")
    plain = _VISUAL_LINE_BREAK_RE.sub("", plain)
    return plain


def _duration_seconds(timecode: str) -> float:
    try:
        a, b = timecode.split("-->")
        ms = timecode_to_ms(b.strip()) - timecode_to_ms(a.strip())
        return max(0.001, ms / 1000.0)
    except Exception:
        return 0.0


def measure_line(text: str, timecode: str) -> Dict:
    visual_lines = [_visible_text(l) for l in split_visual_lines(text or "")]
    char_count = sum(len(l) for l in visual_lines)
    dur = _duration_seconds(timecode)
    cps = (char_count / dur) if dur > 0 else 0.0
    return {
        "char_count": char_count,
        "cps": round(cps, 1),
        "line_count": len([l for l in visual_lines if l.strip()]),
        "max_line_len": max((len(l) for l in visual_lines), default=0),
        "duration": round(dur, 2),
    }


def default_limits(config: Dict, target_lang_code: Optional[str] = None) -> Dict:
    profile = get_profile(target_lang_code) if target_lang_code else None
    base_cps = profile.max_cps if profile else 17.0
    base_cpl = profile.max_cpl if profile else 42
    max_cps = config.get("max_cps")
    max_cpl = config.get("max_chars_per_line")
    max_lines = config.get("max_lines")
    return {
        "max_cps": base_cps if max_cps is None else max_cps,
        "max_chars_per_line": base_cpl if max_cpl is None else max_cpl,
        "max_lines": 2 if max_lines is None else max_lines,
    }


def _get_row_text(
    row: Dict,
    target_lang_code: Optional[str] = None,
    primary_code: Optional[str] = None,
) -> str:
    return get_entry_translation(
        row,
        target_lang_code=target_lang_code,
        primary_lang_code=primary_code,
    )


def _set_row_text(
    row: Dict,
    text: str,
    target_lang_code: Optional[str] = None,
    primary_code: Optional[str] = None,
) -> None:
    set_entry_translation(
        row,
        text,
        target_lang_code=target_lang_code,
        primary_lang_code=primary_code,
    )


def measure(
    parsed_srt: List[Dict],
    limits: Dict,
    target_lang_code: Optional[str] = None,
    primary_code: Optional[str] = None,
) -> Dict:
    max_cps = limits["max_cps"]
    max_chars = limits["max_chars_per_line"]
    max_lines = limits["max_lines"]
    violations = []
    for i, line in enumerate(parsed_srt):
        text = _get_row_text(line, target_lang_code, primary_code)
        if not text.strip():
            continue
        m = measure_line(text, line.get("timecode", ""))
        issues = []
        if m["cps"] > max_cps:
            issues.append(f"reading speed {m['cps']} CPS > {max_cps}")
        if m["max_line_len"] > max_chars:
            issues.append(f"line {m['max_line_len']} > {max_chars} chars")
        if m["line_count"] > max_lines:
            issues.append(f"{m['line_count']} > {max_lines} lines")
        if issues:
            violations.append({"index": i, "metrics": m, "issues": issues})
    return {"violations": violations, "count": len(violations)}


# Characters that make a good break point when they end the word/unit before the break
# (SubtitleEdit's auto-balance prefers splitting after clause punctuation too).
_BREAK_PUNCT = ".!?;:,…»\"')。、！？，،؟"
_NO_LEADING_PUNCT = set(_BREAK_PUNCT) | {"」", "』", "）", "]", "}"}

# Greek proclitics (articles, particles, short prepositions, conjunctions) that should
# not be left dangling at the end of a line when a nearby balanced break exists.
_GREEK_PROCLITICS = frozenset({
    "ο", "η", "το", "οι", "τα", "τον", "την", "τη", "του", "της", "των", "τους", "τις",
    "ένα", "έναν", "μια", "μία",
    "να", "θα", "δεν", "μην", "δε", "μη",
    "σε", "στο", "στη", "στον", "στην", "στα", "στου", "στης", "στους", "στις",
    "από", "για", "με", "προς", "χωρίς",
    "και", "κι", "ή", "μα", "αλλά", "που", "πως", "ότι",
})
_GREEK_PROCLITIC_PENALTY = 5.0
_LEADING_WRAP_PUNCT = "-\u2013\u2014\"'«“‘(["

# A line that opens with a dialogue dash — two-speaker cues keep their breaks.
_DASH_LINE_RE = re.compile(r"^\s*[-–—]")


def _visible_len(s: str) -> int:
    """Length of a string as the viewer sees it (formatting tags don't count)."""
    return len(_visible_text(s))


def tokenize_tag_aware_words(text: str) -> List[str]:
    """Split space-delimited text into word units while keeping HTML/ASS tags atomic.

    Tags containing internal spaces (e.g. ``{\\fnArial Unicode MS\\fs24}`` or
    ``<font color="#FFFF00">``) are never split, and standalone leading/trailing
    tags are attached to their adjacent word unit so wrapping never strands them.
    """
    raw_tokens: List[str] = []
    cur: List[str] = []
    for part in _TAG_RE.split(text or ""):
        if not part:
            continue
        if _TAG_RE.fullmatch(part):
            cur.append(part)
        else:
            pieces = re.split(r"\s+", part)
            for idx, piece in enumerate(pieces):
                if idx > 0 and cur:
                    raw_tokens.append("".join(cur))
                    cur = []
                if piece:
                    cur.append(piece)
    if cur:
        raw_tokens.append("".join(cur))

    units: List[str] = []
    pending_prefix: List[str] = []
    for tok in raw_tokens:
        if _visible_len(tok) == 0:
            if _CLOSING_HTML_TAG_RE.fullmatch(tok) and units and not pending_prefix:
                units[-1] = f"{units[-1]} {tok}"
            else:
                pending_prefix.append(tok)
        else:
            if pending_prefix:
                tok = f"{' '.join(pending_prefix)} {tok}"
                pending_prefix = []
            units.append(tok)

    if pending_prefix:
        trailing = " ".join(pending_prefix)
        if units:
            units[-1] = f"{units[-1]} {trailing}"
        else:
            units.append(trailing)
    return units


def _char_units(text: str) -> List[str]:
    """Split non-space-delimited text into atomic characters with their inline tags attached.

    A tag that only closes formatting belongs to the character before it, any other tag to the
    character after it, so a break never strands a tag on the wrong line.
    """
    units: List[str] = []
    pending_prefix = ""
    for part in _TAG_RE.split(text or ""):
        if not part:
            continue
        if _TAG_RE.fullmatch(part):
            closing = _CLOSING_HTML_TAG_RE.match(part) or _CLOSING_ASS_BLOCK_RE.match(part)
            if closing and units and not pending_prefix:
                units[-1] += part
            else:
                pending_prefix += part
        else:
            chars = list(part)
            chars[0] = pending_prefix + chars[0]
            pending_prefix = ""
            units.extend(chars)
    if pending_prefix:
        if units:
            units[-1] += pending_prefix
        else:
            units.append(pending_prefix)
    return units


def _balanced_split(units: List[str], n: int, total: int, sep: str = " ") -> List[str]:
    """Split ``units`` into ``n`` lines of roughly equal visible length.

    Greedy: each of the n-1 breaks goes after the unit whose cumulative length is
    closest to the k/n fraction of the total, with a bonus for breaking after clause
    punctuation. Every line keeps at least one unit.
    """
    cum: List[int] = []
    c = 0
    sep_len = len(sep)
    for i, u in enumerate(units):
        c += _visible_len(u) + (sep_len if i else 0)
        cum.append(c)

    breaks: List[int] = []
    start = 0
    for k in range(1, n):
        target = total * k / n
        best_i, best_score = None, None
        # leave at least one unit per remaining line
        for i in range(start, len(units) - (n - k)):
            score = abs(cum[i] - target)
            vis_u = _visible_text(units[i])
            if vis_u and vis_u[-1] in _BREAK_PUNCT:
                score -= 3.0
            elif sep == " " and vis_u:
                clean_u = vis_u.lstrip(_LEADING_WRAP_PUNCT).lower()
                if clean_u in _GREEK_PROCLITICS:
                    score += _GREEK_PROCLITIC_PENALTY
            if sep == "" and i + 1 < len(units):
                vis_next = _visible_text(units[i + 1])
                if vis_next and vis_next[0] in _NO_LEADING_PUNCT:
                    score += 5.0
            if best_score is None or score < best_score:
                best_i, best_score = i, score
        if best_i is None:
            return [sep.join(units)]
        breaks.append(best_i)
        start = best_i + 1

    lines: List[str] = []
    s = 0
    for b in breaks:
        lines.append(sep.join(units[s:b + 1]))
        s = b + 1
    lines.append(sep.join(units[s:]))
    return lines


def _prepare_wrap_units(text: str, target_lang_code: Optional[str]) -> tuple:
    profile = get_profile(target_lang_code) if target_lang_code else None
    visual_lines = split_visual_lines(text or "")
    if profile and not profile.space_delimited:
        flat = "".join(l.strip() for l in visual_lines)
        return flat, _char_units(flat), ""
    units = tokenize_tag_aware_words(" ".join(visual_lines))
    flat = " ".join(units)
    return flat, units, " "


def wrap_text(
    text: str,
    max_chars: int,
    max_lines: int = 2,
    target_lang_code: Optional[str] = None,
    line_break: Optional[str] = None,
) -> str:
    """Re-flow a block of text into the minimal number of balanced lines.

    SubtitleEdit-style auto-balance: join any existing breaks, then split into the
    fewest lines that keep every line within ``max_chars``, balanced around equal
    lengths and preferring breaks after punctuation. ``max_lines`` is the preferred
    cap — when the text simply cannot fit ``max_lines`` × ``max_chars``, more lines
    are used rather than emitting an over-long line (a 3rd line beats a marquee).
    """
    break_sep = _detect_line_break(text) if line_break is None else line_break
    flat, units, sep = _prepare_wrap_units(text, target_lang_code)
    if max_chars <= 0 or _visible_len(flat) <= max_chars:
        return flat
    if len(units) < 2:
        return flat

    total = _visible_len(flat)
    n0 = max(2, -(-total // max_chars))  # ceil division
    best: List[str] = []
    best_overflow = None
    # A balanced split can overshoot max_chars when a long word lands on a boundary —
    # try one extra line before settling for the least-overflowing attempt.
    for n in range(n0, min(n0 + 2, len(units)) + 1):
        lines = _balanced_split(units, n, total, sep=sep)
        overflow = max(0, max(_visible_len(l) for l in lines) - max_chars)
        if overflow == 0:
            return break_sep.join(lines)
        if best_overflow is None or overflow < best_overflow:
            best, best_overflow = lines, overflow
    return break_sep.join(best) if best else flat


def is_dash_dialogue(text: str) -> bool:
    """True when a cue holds two speakers (>=2 lines opening with a dialogue dash)."""
    return sum(1 for l in split_visual_lines(text or "") if _DASH_LINE_RE.match(_visible_text(l))) >= 2


def _update_active_ass_commands(
    active: List[Tuple[str, set[str], str]],
    block_inner: str,
) -> None:
    """Update ``active`` ASS override commands from the body of a ``{...}`` block.

    Reuses ``utils.ass_parser`` command parsers lazily to avoid circular imports.
    """
    from utils.ass_parser import (
        _LINE_WIDE_ASS_COMMANDS,
        _ass_command_groups,
        _extract_ass_command_name,
        _split_ass_commands,
    )

    cleaned_inner = block_inner.replace("{", "")
    for cmd in _split_ass_commands(cleaned_inner):
        if not cmd.startswith("\\"):
            continue
        name = _extract_ass_command_name(cmd)
        if not name or name in _NON_CARRIED_ASS_COMMANDS:
            continue

        arg = cmd[1 + len(name):].strip()
        if name == "r":
            active[:] = [
                entry for entry in active
                if entry[0] in _LINE_WIDE_ASS_COMMANDS
            ]
            if arg:
                active.append((name, {"r"}, cmd))
            continue

        groups = _ass_command_groups(cmd, name)
        active[:] = [
            entry for entry in active
            if not (entry[1] <= groups)
        ]

        if name in _TOGGLE_ASS_COMMANDS:
            if arg and arg != "0":
                active.append((name, groups, cmd))
            continue

        if not arg:
            continue

        active.append((name, groups, cmd))


def _balance_html_tags_across_parts(parts: List[str]) -> List[str]:
    """Balance paired HTML tags and carry active ASS overrides across split parts.

    Preserves exact original opening HTML tags (including attributes like
    ``<font color="#ffff00">``), ignores void/self-closing HTML tags, non-tag angle
    brackets, and orphan closing tags, and never appends synthetic closing tags after
    the final part. Active ASS override commands are prepended as a single ``{...}``
    block onto continuation parts without appending synthetic closing ASS tags to
    earlier parts.
    """
    if len(parts) < 2:
        return parts

    balanced: List[str] = []
    open_stack: List[Tuple[str, str]] = []
    active_ass: List[Tuple[str, set[str], str]] = []
    last_idx = len(parts) - 1

    for idx, part in enumerate(parts):
        ass_prefix = (
            "{" + "".join(cmd for _, _, cmd in active_ass) + "}"
            if active_ass
            else ""
        )
        html_prefix = "".join(open_tag for _, open_tag in open_stack)
        prefix = f"{ass_prefix}{html_prefix}"

        for match in _BALANCE_TOKEN_RE.finditer(part):
            tag_name = match.group(2)
            if not tag_name:
                _update_active_ass_commands(active_ass, match.group(0)[1:-1])
                continue
            is_closing = bool(match.group(1))
            is_self_closing = bool(match.group(3))
            name_lower = tag_name.lower()

            if is_self_closing or name_lower in _VOID_HTML_TAGS:
                continue

            if is_closing:
                for stack_idx in range(len(open_stack) - 1, -1, -1):
                    if open_stack[stack_idx][0] == name_lower:
                        open_stack.pop(stack_idx)
                        break
            else:
                open_stack.append((name_lower, match.group(0)))

        suffix = (
            "".join(f"</{name}>" for name, _ in reversed(open_stack))
            if idx < last_idx
            else ""
        )
        balanced.append(f"{prefix}{part}{suffix}")

    return balanced


def split_text_parts(
    text: str,
    max_chars: int,
    max_lines: int = 2,
    target_lang_code: Optional[str] = None,
) -> List[str]:
    """Split a cue's text into parts that each fit ``max_lines`` × ``max_chars``.

    SubtitleEdit's SplitLongLines equivalent, text side: when balanced wrapping would
    still need more than ``max_lines`` lines, cut the text into the fewest balanced
    parts (preferring cuts after punctuation) and re-wrap each part. Returns a list
    with one element when no split is needed — callers turn multi-part results into
    extra cues sharing the original duration.
    """
    break_sep = _detect_line_break(text)
    flat, units, sep = _prepare_wrap_units(text, target_lang_code)
    wrapped = wrap_text(text, max_chars, max_lines, target_lang_code=target_lang_code, line_break=break_sep)
    n_lines = len(split_visual_lines(wrapped))
    if n_lines <= max_lines:
        return [wrapped]

    parts_n = -(-n_lines // max_lines)  # ceil: 3-4 lines -> 2 parts, 5-6 -> 3, ...
    if parts_n >= len(units):
        return [wrapped]
    parts = _balanced_split(units, parts_n, _visible_len(flat), sep=sep)
    wrapped_parts = [
        wrap_text(p, max_chars, max_lines, target_lang_code=target_lang_code, line_break=break_sep)
        for p in parts
    ]
    return _balance_html_tags_across_parts(wrapped_parts)


def autobalance_rows(
    rows: List[Dict],
    limits: Dict,
    target_lang_code: Optional[str] = None,
    primary_code: Optional[str] = None,
) -> int:
    """Auto-balance / auto-split translated lines for OUTPUT (mutates ``rows``).

    Equivalent of SubtitleEdit's batch auto-balance: cues whose visual lines exceed
    the char limit, or that use more lines than allowed, are re-flowed into balanced
    lines. Compliant cues and two-speaker dash-dialogue cues are left untouched.
    Only line breaks change — timings and cue structure never do. Returns the number
    of cues rewritten.
    """
    max_chars = limits["max_chars_per_line"]
    max_lines = limits["max_lines"]
    changed = 0
    for row in rows:
        t = _get_row_text(row, target_lang_code, primary_code)
        if not t.strip():
            continue
        lines = split_visual_lines(t)
        # Two speakers in one cue — their break is semantic, keep it.
        if is_dash_dialogue(t):
            continue
        too_long = any(_visible_len(l) > max_chars for l in lines)
        too_many = len([l for l in lines if _visible_text(l).strip()]) > max_lines
        if not (too_long or too_many):
            continue
        new = wrap_text(t, max_chars, max_lines, target_lang_code=target_lang_code)
        if new != t:
            _set_row_text(row, new, target_lang_code, primary_code)
            changed += 1
    return changed


def apply_wrapping(
    parsed_srt: List[Dict],
    limits: Dict,
    target_lang_code: Optional[str] = None,
    primary_code: Optional[str] = None,
) -> int:
    """Re-wrap translated lines whose visual lines exceed the char or line-count limit.

    Two-speaker dash-dialogue cues are left untouched so speaker line breaks
    are preserved. Returns count changed.
    """
    max_chars = limits["max_chars_per_line"]
    max_lines = limits["max_lines"]
    changed = 0
    for line in parsed_srt:
        t = _get_row_text(line, target_lang_code, primary_code)
        if not t.strip():
            continue
        # Two speakers in one cue — their break is semantic, keep it.
        if is_dash_dialogue(t):
            continue
        visual_lines = split_visual_lines(t)
        too_long = any(_visible_len(vl) > max_chars for vl in visual_lines)
        too_many = len([vl for vl in visual_lines if _visible_text(vl).strip()]) > max_lines
        if too_long or too_many:
            new = wrap_text(t, max_chars, max_lines, target_lang_code=target_lang_code)
            if new != t:
                _set_row_text(line, new, target_lang_code, primary_code)
                changed += 1
    return changed


def flag_violations(
    parsed_srt: List[Dict],
    limits: Dict,
    target_lang_code: Optional[str] = None,
    primary_code: Optional[str] = None,
) -> int:
    """Flag residual conformance violations as needs_review. Returns count flagged."""
    res = measure(
        parsed_srt,
        limits,
        target_lang_code=target_lang_code,
        primary_code=primary_code,
    )
    for v in res["violations"]:
        line = parsed_srt[v["index"]]
        line["needs_review"] = True
        msg = "Conformance: " + "; ".join(v["issues"])
        prev = line.get("review_issues") or ""
        line["review_issues"] = f"{prev} | {msg}" if prev else msg
    return res["count"]


