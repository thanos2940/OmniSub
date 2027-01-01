"""Omnisub's version: the release this code belongs to.

A new version pushed to main is released by .github/workflows/release.yml: it tags the commit ``vX.Y.Z`` and
publishes the release and its Docker images, so a release, its image and what the app says about itself agree.
A release whose tests failed is not published; the next push to main that changes this file (or the release
workflow), or running the workflow by hand from the Actions tab, publishes it once the tests pass.
"""
import re
from typing import Tuple

__version__ = "1.10.2"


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
