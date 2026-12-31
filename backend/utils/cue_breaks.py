"""Line breaks inside a cue, in prompts that number one cue per line.

A cue of two lines put into such a prompt as it is becomes two prompt lines, and the reply comes back
split or shifted. Its break is written as a literal ``\\n`` instead (as in the agent prompts), and put
back when the reply is parsed. An ASS cue already carries its breaks as a literal ``\\N``: they stay.
"""

import re
from typing import Callable, List

from utils.subtitle_conformance import (
    _TAG_RE,
    _detect_line_break,
    _visible_text,
    is_dash_dialogue,
    split_visual_lines,
)

BREAK_TOKEN = "\\n"
ASS_BREAK_TOKEN = "\\N"
BREAK_NOTE = ("A literal \\n inside a line is a line break within that one subtitle (for example between two "
              "speakers): keep it in the same place and never start a new line there.")

_TOKEN_RE = re.compile(r"[ \t]*\\[nN][ \t]*")
_ANY_BREAK_RE = re.compile(r"[ \t]*(?:\\[nN]|\r\n|\r|\n)[ \t]*")
_OPENING_DASH_RE = re.compile(r"^\s*[-–—]")
# The blanks and inline tags right before a dash that opens a phrase ("Ναι.</i> <i>- Όχι").
_BEFORE_DASH_RE = re.compile(r"(?:[ \t]|" + _TAG_RE.pattern + r")+(?=[-–—][ \t]*[^\s\d])")
_CLOSING_TAG_RE = re.compile(r"</[^>]*>|\{(?:\\[ibus]0|\\r)+\}")


def escape_cue_breaks(text: str) -> str:
    """The cue on one physical line, each of its line breaks as a literal ``\\n``."""
    return re.sub(r"\r\n|\r|\n", lambda _m: BREAK_TOKEN, text or "")


def _outside_tags(text: str, change: Callable[[str], str]) -> str:
    """``change`` applied to the text between inline tags; the tags themselves stay as they are."""
    return "".join(part if _TAG_RE.fullmatch(part) else change(part) for part in _TAG_RE.split(text) if part)


def _speaker_gaps(text: str) -> List[re.Match]:
    """The places in a one-line reply where a second speaker may start."""
    return [
        m for m in _BEFORE_DASH_RE.finditer(text)
        if re.search(r"[ \t]", _TAG_RE.sub("", m.group(0))) and _visible_text(text[:m.start()]).strip()
    ]


def _break_gap(gap: str, line_break: str) -> str:
    """The gap with ``line_break`` for its blanks: after the tags that close the first speaker's part."""
    tags = [m.group(0) for m in _TAG_RE.finditer(gap)]
    n = 0
    while n < len(tags) and _CLOSING_TAG_RE.fullmatch(tags[n]):
        n += 1
    return "".join(tags[:n]) + line_break + "".join(tags[n:])


def restore_cue_breaks(text: str, source: str) -> str:
    """Undo ``escape_cue_breaks`` in a reply for ``source``, with the kind of break the source uses.

    When the source is two speakers and the reply ran them together on one line ("- Ναι. - Όχι."), the
    break goes back before the second dash, provided the dashes match the source's speakers one to one.
    Anything else is returned as it came.
    """
    source = source or ""
    if not text:
        return text
    if _detect_line_break(source) == ASS_BREAK_TOKEN:
        line_break = ASS_BREAK_TOKEN
        text = _outside_tags(text, lambda part: _ANY_BREAK_RE.sub(lambda _m: ASS_BREAK_TOKEN, part))
    elif "\n" not in source and _TOKEN_RE.search(_TAG_RE.sub(" ", source)):
        return text   # the source itself is written with literal soft wraps: they are not ours to turn
    else:
        line_break = "\n"
        text = _outside_tags(text, lambda part: _TOKEN_RE.sub("\n", part))

    if line_break in _TAG_RE.sub(" ", text) or not is_dash_dialogue(source):
        return text
    if not _OPENING_DASH_RE.match(_visible_text(text)):
        return text
    speakers = [line for line in map(_visible_text, split_visual_lines(source)) if line.strip()]
    if not all(_OPENING_DASH_RE.match(line) for line in speakers):
        return text
    gaps = _speaker_gaps(text)
    if len(gaps) != len(speakers) - 1:
        return text   # a dash of the sentence itself among them: which one is the break is a guess
    for m in reversed(gaps):
        text = text[:m.start()] + _break_gap(m.group(0), line_break) + text[m.end():]
    return text
