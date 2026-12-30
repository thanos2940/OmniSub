"""Shared intra-episode cue filtering and deduplication planner.

Mirrors the proven filtering and grouping rules from ``services.agent_workspace``
so that the live lane (``atomic_runner``), Gemini Batch API lane
(``batch_translator``), and retranslation lane (``batch_runner``) all:

1. Skip untranslatable cues (``_ass.translatable is False``, blank cues, and
   ``is_untranslatable_text`` filler/symbol/single-ASCII-letter-sign cues) before
   LLM dispatch, seeding passthrough cues with their authored text so gap checks
   never flag them.
2. Collapse duplicate ASS signs across the episode by normalized casefolded text.
3. Merge stacked ASS typesetting layers (same ``(start_ms, end_ms, normalized_text)``), unless they
   name two different speakers.
4. Collapse repeated in-episode song lyrics across the episode by normalized
   casefolded text.
5. Preserve spoken dialogue at distinct timestamps (and all plain SRT cues)
   ungrouped so context-sensitive phrasing and speaker nuance stay intact.
6. Fan translated representative indices back out to all follower indices while
   preserving the 1:1 row layout in ``data.json``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set, Tuple

from services.agent_workspace import layer_key, speaker_of
from utils.ass_parser import (
    _SONG_STYLE_RE,
    _srt_timecode_to_ms,
    is_untranslatable_text,
)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _cue_times(cue: Dict) -> Tuple[int, int]:
    meta = cue.get("_ass") if isinstance(cue.get("_ass"), dict) else None
    if meta and meta.get("start_ms") is not None:
        return int(meta.get("start_ms") or 0), int(meta.get("end_ms") or 0)
    tc = cue.get("timecode") or f"{cue.get('start', '')} --> {cue.get('end', '')}"
    return _srt_timecode_to_ms(tc)


def resolve_translate_lyrics(project_meta: Optional[Dict]) -> bool:
    """Return whether song lyrics should be translated for a project (default True).

    Uses the same fallback order as ``services.agent_workspace.build_units``:
    ``project_meta["settings"]["translate_lyrics"]`` -> ``project_meta["translate_lyrics"]`` -> ``True``.
    """
    if not isinstance(project_meta, dict):
        return True
    settings = project_meta.get("settings")
    if isinstance(settings, dict) and "translate_lyrics" in settings:
        val = settings.get("translate_lyrics")
        if val is not None:
            return bool(val)
    val = project_meta.get("translate_lyrics")
    if val is not None:
        return bool(val)
    return True


def is_song_cue(cue: Dict) -> bool:
    """Return True if an ASS cue represents song lyrics (OP/ED/insert)."""
    meta = cue.get("_ass") if isinstance(cue.get("_ass"), dict) else None
    if not meta:
        return False
    return (
        meta.get("kind") == "lyrics"
        or meta.get("reason") == "lyrics"
        or bool(_SONG_STYLE_RE.search(meta.get("style") or ""))
    )


def is_passthrough_cue(cue: Dict, translate_lyrics: bool = True) -> bool:
    """Return True if a non-blank cue must pass through with authored text."""
    meta = cue.get("_ass") if isinstance(cue.get("_ass"), dict) else {}
    if meta.get("translatable") is False:
        return True
    orig = (cue.get("original") or "").strip()
    if not orig:
        return False
    if not translate_lyrics and is_song_cue(cue):
        return True
    return is_untranslatable_text(orig, kind=meta.get("kind"))


def is_translatable_cue(cue: Dict, translate_lyrics: bool = True) -> bool:
    """Return True if a cue has translatable text suitable for LLM dispatch."""
    meta = cue.get("_ass") if isinstance(cue.get("_ass"), dict) else {}
    if meta.get("translatable") is False:
        return False
    if not translate_lyrics and is_song_cue(cue):
        return False
    orig = (cue.get("original") or "").strip()
    if not orig:
        return False
    return not is_untranslatable_text(orig, kind=meta.get("kind"))


def cue_speaker(cue: Dict) -> str:
    """The character a spoken ASS cue's Name field names ("" for none, for labels such as "Default" or
    "Sign", and for signs and songs)."""
    meta = cue.get("_ass") if isinstance(cue.get("_ass"), dict) else None
    if not meta or meta.get("kind") == "sign" or is_song_cue(cue):
        return ""
    return speaker_of(meta)


def cross_episode_dedup_key(
    cue: Dict,
    *,
    translate_lyrics: bool = True,
) -> Optional[Tuple[str, str]]:
    """Return a cross-episode deduplication key for recurring song lyrics or ASS signs.

    Returns ``("lyrics", norm_text.casefold())`` for translatable song cues (when
    ``translate_lyrics`` is ``True``) and ``("sign", norm_text.casefold())`` for
    translatable ASS sign cues. Returns ``None`` for spoken dialogue, stacked ASS
    layer cues, plain SRT cues, blank cues, and untranslatable/passthrough cues.
    """
    meta = cue.get("_ass") if isinstance(cue.get("_ass"), dict) else {}
    if not meta or meta.get("translatable") is False:
        return None
    stripped = (cue.get("original") or "").strip()
    if not stripped:
        return None
    if is_untranslatable_text(stripped, kind=meta.get("kind")):
        return None

    norm_text = _norm(stripped)
    if is_song_cue(cue):
        if not translate_lyrics:
            return None
        return ("lyrics", norm_text.casefold())
    if meta.get("kind") == "sign":
        return ("sign", norm_text.casefold())
    return None


@dataclass
class CueDedupPlan:
    """Intra-episode pre-dispatch filtering and deduplication plan."""

    representatives: List[int] = field(default_factory=list)
    followers_by_rep: Dict[int, List[int]] = field(default_factory=dict)
    passthrough_indices: List[int] = field(default_factory=list)
    blank_indices: List[int] = field(default_factory=list)

    def followers_for(self, rep_idx: int) -> List[int]:
        """Return follower cue indices (excluding ``rep_idx``) for a representative."""
        return self.followers_by_rep.get(rep_idx, [])

    def group_for(self, rep_idx: int) -> List[int]:
        """Return ``[rep_idx, *followers]`` for a representative."""
        followers = self.followers_by_rep.get(rep_idx)
        return [rep_idx, *followers] if followers else [rep_idx]

    @property
    def all_followers(self) -> Set[int]:
        """Set of all follower cue indices across all deduplicated groups."""
        out: Set[int] = set()
        for followers in self.followers_by_rep.values():
            out.update(followers)
        return out

    @property
    def deduplicated_count(self) -> int:
        """Total number of follower cues collapsed into canonical representatives."""
        return sum(len(f) for f in self.followers_by_rep.values())


def plan_episode_cues(
    cues: List[Dict],
    *,
    skip_indices: Optional[Iterable[int]] = None,
    translate_lyrics: bool = True,
) -> CueDedupPlan:
    """Filter untranslatable cues and group duplicate cues into canonical representatives.

    Indices in ``skip_indices`` (for example cues already pre-filled from checkpoints,
    Translation Memory exact matches, or ``song_lyrics_memory``) are left untouched
    and excluded from representatives, followers, and passthrough lists.

    When ``translate_lyrics`` is ``False``, non-blank cues matched by ``is_song_cue``
    are routed into ``passthrough_indices`` instead of ``representatives`` or
    ``followers_by_rep``.

    Representative indices are returned in strictly ascending chronological order.
    """
    skip: Set[int] = set(skip_indices) if skip_indices else set()
    representatives: List[int] = []
    followers_by_rep: Dict[int, List[int]] = {}
    passthrough_indices: List[int] = []
    blank_indices: List[int] = []
    key_to_rep: Dict[Tuple, int] = {}
    speaker_slots: Dict[Tuple, List[str]] = {}

    for i, cue in enumerate(cues):
        if i in skip:
            continue

        meta = cue.get("_ass") if isinstance(cue.get("_ass"), dict) else {}
        orig = cue.get("original") or ""
        stripped = orig.strip()

        if meta.get("translatable") is False:
            passthrough_indices.append(i)
            continue

        if not stripped:
            blank_indices.append(i)
            continue

        if not translate_lyrics and is_song_cue(cue):
            passthrough_indices.append(i)
            continue

        if is_untranslatable_text(stripped, kind=meta.get("kind")):
            passthrough_indices.append(i)
            continue

        shared_key = cross_episode_dedup_key(cue, translate_lyrics=translate_lyrics)
        if shared_key is not None:
            key: Tuple = shared_key
        elif meta:
            norm_text = _norm(stripped)
            start_ms, end_ms = _cue_times(cue)
            key = layer_key(speaker_slots, ("layer", start_ms, end_ms, norm_text), cue_speaker(cue))
        else:
            key = ("cue", i)

        rep = key_to_rep.get(key)
        if rep is None:
            key_to_rep[key] = i
            representatives.append(i)
        else:
            followers_by_rep.setdefault(rep, []).append(i)

    return CueDedupPlan(
        representatives=representatives,
        followers_by_rep=followers_by_rep,
        passthrough_indices=passthrough_indices,
        blank_indices=blank_indices,
    )


def layer_duplicates(rows: List[Dict], idx: int) -> List[int]:
    """The other rows that are the same spoken line as ``rows[idx]`` drawn again: an ASS event with the same
    start, end and text, and no other speaker. Never the same words at another moment."""
    if not (0 <= idx < len(rows)) or not isinstance(rows[idx].get("_ass"), dict):
        return []
    here = rows[idx]
    times, text, who = _cue_times(here), _norm(here.get("original") or ""), cue_speaker(here).casefold()
    if not text:
        return []
    out = []
    for i, row in enumerate(rows):
        if i == idx or not isinstance(row.get("_ass"), dict) or row["_ass"].get("translatable") is False:
            continue
        if _norm(row.get("original") or "") != text or _cue_times(row) != times:
            continue
        other = cue_speaker(row).casefold()
        if not who or not other or who == other:
            out.append(i)
    return out


def fan_out_map(
    translated_map: Dict[int, str],
    followers_by_rep: Dict[int, List[int]],
) -> int:
    """Propagate representative entries in ``translated_map`` to all follower indices.

    Returns the number of follower indices populated or updated.
    """
    if not followers_by_rep:
        return 0
    updated = 0
    for rep_idx, followers in followers_by_rep.items():
        if rep_idx not in translated_map:
            continue
        text = translated_map[rep_idx]
        if not str(text).strip():
            continue
        for f_idx in followers:
            if translated_map.get(f_idx) != text:
                translated_map[f_idx] = text
                updated += 1
    return updated


def fan_out_row_translation(
    rows: List[Dict],
    rep_idx: int,
    text: str,
    followers_by_rep: Dict[int, List[int]],
    *,
    target_code: str,
    is_primary: bool,
    translated_map: Optional[Dict[int, str]] = None,
) -> int:
    """Write ``text`` to all follower rows of ``rep_idx`` (and optionally ``translated_map``).

    Skips any out-of-range or ``_ass.translatable is False`` row. Returns the
    number of follower rows updated.
    """
    followers = followers_by_rep.get(rep_idx)
    if not followers:
        return 0
    count = 0
    n_rows = len(rows)
    for f_idx in followers:
        if not (0 <= f_idx < n_rows):
            continue
        row = rows[f_idx]
        if isinstance(row.get("_ass"), dict) and row["_ass"].get("translatable") is False:
            continue
        if translated_map is not None:
            translated_map[f_idx] = text
        row.setdefault("translations", {})[target_code] = text
        if is_primary:
            row["translated"] = text
        count += 1
    return count
