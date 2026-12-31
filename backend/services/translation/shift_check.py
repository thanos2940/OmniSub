"""Did a reply lose its place? The check the API lane runs on a whole-episode or scene reply before storing it.

``utils.alignment_audit`` needs anchors (digits, names) to notice shifted lines. ``utils.line_alignment`` also
sees a run of plain dialogue that fits the lines a fixed distance away better than its own. Both run here. Zero
tokens.
"""

import logging
from typing import Dict, Iterable, List, Mapping, Optional, Sequence

from services.translation.cue_dedup import _cue_times, is_song_cue

logger = logging.getLogger(__name__)

SHIFT_ISSUE = "possible line shift: the translation may belong to a neighbouring line"
MIN_COVERAGE = 0.90   # a retry must answer at least this share of the lines the first reply answered

STRICT_ALIGNMENT_NOTE = (
    "STRICT ALIGNMENT: number N in the answer is the translation of number N above, and of nothing else. "
    "Never merge, split, skip or move lines, even when a sentence continues on the next one."
)


def shifted_rows(rows: Sequence[Dict], indices: Iterable[int], texts: Mapping[int, str], target_code: str,
                 glossary: Optional[Dict] = None) -> List[int]:
    """The rows of a misplaced run among ``indices`` (row numbers) translated as ``texts`` (by row number).

    Only spoken lines are compared, in time order: signs and lyrics repeat and overlap. An answer given to two
    lines is no run and is not reported.
    """
    spoken = []
    for i in indices:
        meta = rows[i].get("_ass")
        if (isinstance(meta, dict) and meta.get("kind") == "sign") or is_song_cue(rows[i]):
            continue
        spoken.append(i)
    spoken.sort(key=lambda i: (_cue_times(rows[i])[0], i))
    if len(spoken) < 4:
        return []
    found = set()
    try:
        from utils import line_alignment
        hits = line_alignment.misplaced([rows[i].get("original") or "" for i in spoken],
                                        [texts.get(i) for i in spoken], target_code)
        found.update(spoken[p] for p, hit in hits.items() if not hit.get("duplicate"))
        from utils.alignment_audit import _verbatim_terms, audit_alignment
        drift = audit_alignment([{"original": rows[i].get("original") or "",
                                  "translations": {target_code: texts.get(i) or ""}} for i in spoken],
                                target_code, _verbatim_terms(glossary))
        found.update(spoken[p] for finding in drift for p in finding["lines"])
    except Exception as exc:   # a check never breaks a translation
        logger.warning(f"Line shift check failed (non-critical): {exc}")
    return sorted(found)


def retry_is_better(first: Mapping[int, str], retry: Mapping[int, str], still_shifted: Sequence[int]) -> bool:
    """Whether a retry replaces a shifted reply: no run left, and not at the price of dropped lines."""
    answered = sum(1 for t in retry.values() if (t or "").strip())
    before = sum(1 for t in first.values() if (t or "").strip())
    return not still_shifted and answered >= MIN_COVERAGE * before
