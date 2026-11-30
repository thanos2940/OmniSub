"""Omnisub's version: the release this code belongs to.

Raise it in the commit a release is tagged from: the release workflow refuses a tag ``vX.Y.Z`` that does not
match ``__version__``, so a release, its Docker image and what the app says about itself always agree.
"""
import re
from typing import Tuple

__version__ = "1.0.0"


def parse_version(text: str) -> Tuple[int, ...]:
    """``v1.2.3`` / ``1.2.3`` / ``1.2`` -> (1, 2, 3) / (1, 2, 0); anything else -> () (sorts first)."""
    m = re.match(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", str(text or ""))
    if not m:
        return ()
    return tuple(int(part or 0) for part in m.groups())


def is_newer(candidate: str, current: str = __version__) -> bool:
    """True when the release ``candidate`` is a later version than ``current``."""
    new, old = parse_version(candidate), parse_version(current)
    return bool(new) and (not old or new > old)
