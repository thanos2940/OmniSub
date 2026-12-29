"""Line breaks inside a cue, in prompts that number one cue per line.

A cue of two lines put into such a prompt as it is becomes two prompt lines, and the reply comes back
split or shifted. Its break is written as a literal ``\\n`` instead (as in the agent prompts), and put
back when the reply is parsed.
"""

import re

from utils.subtitle_conformance import is_dash_dialogue, split_visual_lines

BREAK_TOKEN = "\\n"
BREAK_NOTE = ("A literal \\n inside a line is a line break within that one subtitle (for example between two "
              "speakers): keep it in the same place and never start a new line there.")

_TOKEN_RE = re.compile(r"[ \t]*\\[nN][ \t]*")
_INNER_DASH_RE = re.compile(r"[ \t]+(?=[-–—][ \t]*[^\s\d])")
_OPENING_DASH_RE = re.compile(r"^\s*[-–—]")


def escape_cue_breaks(text: str) -> str:
    """The cue on one physical line, each of its line breaks as a literal ``\\n``."""
    return re.sub(r"\r\n|\r|\n", lambda _m: BREAK_TOKEN, text or "")


def restore_cue_breaks(text: str, source: str) -> str:
    """Undo ``escape_cue_breaks`` in a reply for ``source``.

    When the source is two speakers and the reply ran them together on one line ("- Ναι. - Όχι."), the
    break goes back before the second dash, provided the dashes match the source's speakers one to one.
    Anything else is returned as it came.
    """
    if not text or _TOKEN_RE.search(source or ""):
        return text   # the source itself is written with literal escapes: they are not ours to turn
    text = _TOKEN_RE.sub("\n", text)
    if "\n" in text or not is_dash_dialogue(source or "") or not _OPENING_DASH_RE.match(text):
        return text
    speakers = [line for line in split_visual_lines(source) if line.strip()]
    if not all(_OPENING_DASH_RE.match(line) for line in speakers):
        return text
    if len(_INNER_DASH_RE.findall(text)) != len(speakers) - 1:
        return text   # a dash of the sentence itself among them: which one is the break is a guess
    return _INNER_DASH_RE.sub("\n", text)
