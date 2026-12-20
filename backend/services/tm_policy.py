"""Shared Translation Memory (TM) lane policy for live, batch, and agent translation lanes.

Centralizes two canonical rules so all lanes stay in lockstep:
1. Exact-match pre-filling on cue lists via ``TranslationMemory.get_exact_matches``
   honoring ``tm_enabled``, ``disable_tm``, ``tm_exact_match_threshold``,
   ``tm_exact_reuse_max_words``, and ``tm_exact_reuse_require_same_speaker``.
2. Filtered TM writeback using ``storage.get_project_line_frequencies`` so only
   recurring lines (``normalized_src in duplicate_lines``) or short lines
   (``word_count <= 3``) are written back to LanceDB, excluding ``from_tm``,
   ASS passthrough, ``needs_review``, and untranslated cues.
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Type, Union

from utils import storage
from services import agent_workspace as aw

logger = logging.getLogger(__name__)


@dataclass
class TMPrefillResult:
    """Outcome of exact-match TM pre-filling for a cue list."""

    tm: Any = None
    enabled: bool = False
    prefilled_indices: List[int] = field(default_factory=list)
    count: int = 0
    error: Optional[str] = None


@dataclass
class TMWritebackResult:
    """Outcome of filtered TM writeback for a cue list."""

    enabled: bool = False
    stored_count: int = 0
    candidate_count: int = 0
    total_cues: int = 0
    error: Optional[str] = None


def is_tm_enabled(config: Optional[Dict[str, Any]], *, disable_tm: bool = False) -> bool:
    """Return True when TM is globally enabled and not disabled for this task/run."""
    cfg = config if config is not None else (storage.load_global_config() or {})
    return bool(cfg.get("tm_enabled", True)) and not bool(disable_tm)


def _is_passthrough(cue: Dict[str, Any]) -> bool:
    meta = cue.get("_ass")
    return isinstance(meta, dict) and meta.get("translatable") is False


def _cue_target_text(cue: Dict[str, Any], target_code: str, is_primary: bool) -> str:
    tgt = (cue.get("translations") or {}).get(target_code)
    if not str(tgt or "").strip() and is_primary:
        tgt = cue.get("translated") or ""
    return str(tgt or "")


def _has_translation(cue: Dict[str, Any], target_code: str, is_primary: bool) -> bool:
    return bool(_cue_target_text(cue, target_code, is_primary).strip())


def _cue_speaker(cue: Dict[str, Any]) -> str:
    return str(cue.get("character") or aw.speaker_of(cue.get("_ass")) or "")


def _accepts_characters_kwarg(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == "characters" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _resolve_tm_cls(tm_cls: Optional[Type[Any]] = None) -> Type[Any]:
    if tm_cls is not None:
        return tm_cls
    from utils.translation_memory import TranslationMemory

    return TranslationMemory


def prefill_exact_matches(
    cues: List[Dict[str, Any]],
    *,
    project_name: str,
    target_code: str,
    is_primary: bool = True,
    config: Optional[Dict[str, Any]] = None,
    disable_tm: bool = False,
    tm: Any = None,
    tm_cls: Optional[Type[Any]] = None,
    skip_indices: Optional[Iterable[int]] = None,
) -> TMPrefillResult:
    """Pre-fill exact TM matches onto ``cues`` in place.

    Honors ``tm_enabled``, ``disable_tm``, ``tm_exact_match_threshold``,
    ``tm_exact_reuse_max_words``, and ``tm_exact_reuse_require_same_speaker``.
    Marks pre-filled cues with ``from_tm = True`` and skips passthrough or
    already-translated cues. Non-fatal: TM errors are captured on ``result.error``.
    """
    cfg = config if config is not None else (storage.load_global_config() or {})
    if not is_tm_enabled(cfg, disable_tm=disable_tm):
        return TMPrefillResult(tm=None, enabled=False)

    skip: Set[int] = set(skip_indices) if skip_indices is not None else set()
    tm_instance = tm
    try:
        if tm_instance is None:
            cls = _resolve_tm_cls(tm_cls)
            tm_instance = cls(project_name, lang_code=target_code)

        tm_threshold = float(cfg.get("tm_exact_match_threshold", 0.95))
        max_words = cfg.get("tm_exact_reuse_max_words", None)
        require_same_speaker = bool(cfg.get("tm_exact_reuse_require_same_speaker", False))
        speakers = (
            [_cue_speaker(r) for r in cues]
            if require_same_speaker
            else None
        )

        exact_matches = tm_instance.get_exact_matches(
            [r.get("original", "") for r in cues],
            threshold=tm_threshold,
            max_words=max_words,
            require_same_speaker=require_same_speaker,
            speakers=speakers,
        )

        prefilled_indices: List[int] = []
        for idx, match_info in (exact_matches or {}).items():
            if not isinstance(idx, int) or not (0 <= idx < len(cues)):
                continue
            if idx in skip:
                continue
            cue = cues[idx]
            if _is_passthrough(cue):
                continue
            if _has_translation(cue, target_code, is_primary):
                continue
            trans_text = match_info.get("target") if isinstance(match_info, dict) else match_info
            if not trans_text or not str(trans_text).strip():
                continue
            cue.setdefault("translations", {})[target_code] = trans_text
            if is_primary:
                cue["translated"] = trans_text
            cue["from_tm"] = True
            prefilled_indices.append(idx)

        return TMPrefillResult(
            tm=tm_instance,
            enabled=True,
            prefilled_indices=prefilled_indices,
            count=len(prefilled_indices),
            error=None,
        )
    except Exception as exc:
        return TMPrefillResult(
            tm=tm_instance,
            enabled=True,
            prefilled_indices=[],
            count=0,
            error=str(exc),
        )


def filter_writeback_pairs(
    cues: List[Dict[str, Any]],
    *,
    project_name: str,
    target_code: str,
    is_primary: bool = True,
    frequencies: Optional[Dict[str, int]] = None,
    include_speakers: bool = False,
) -> Union[Tuple[List[str], List[str]], Tuple[List[str], List[str], List[str]]]:
    """Return eligible pairs for TM writeback (with optional per-cue speakers).

    Retains only translated pairs where ``normalized_src in duplicate_lines``
    (project frequency >= 2, normalized via ``_normalize_line``) or
    ``word_count <= 3``. Excludes cues marked ``from_tm``, ASS passthrough,
    ``needs_review``, or untranslated.
    """
    from utils.translation_memory import _normalize_line

    freq_map = (
        frequencies
        if frequencies is not None
        else (storage.get_project_line_frequencies(project_name) or {})
    )
    duplicate_lines: Set[str] = set()
    norm_counts: Dict[str, int] = {}
    for line, count in freq_map.items():
        norm_key = _normalize_line(str(line))
        if not norm_key:
            continue
        new_count = norm_counts.get(norm_key, 0) + int(count or 0)
        norm_counts[norm_key] = new_count
        if new_count >= 2:
            duplicate_lines.add(norm_key)

    filtered_sources: List[str] = []
    filtered_targets: List[str] = []
    filtered_speakers: List[str] = []
    for cue in cues:
        if cue.get("from_tm"):
            continue
        if _is_passthrough(cue):
            continue
        if cue.get("needs_review"):
            continue

        src = cue.get("original") or ""
        tgt = _cue_target_text(cue, target_code, is_primary)
        src_clean = str(src).strip()
        tgt_clean = str(tgt).strip()
        if not src_clean or not tgt_clean:
            continue
        if aw.looks_untranslated(src_clean, tgt_clean, target_code):
            continue

        normalized_src = _normalize_line(src_clean)
        word_count = len(src_clean.split())
        if (normalized_src and normalized_src in duplicate_lines) or word_count <= 3:
            filtered_sources.append(str(src))
            filtered_targets.append(str(tgt))
            filtered_speakers.append(_cue_speaker(cue))

    if include_speakers:
        return filtered_sources, filtered_targets, filtered_speakers
    return filtered_sources, filtered_targets


def writeback_filtered_translations(
    cues: List[Dict[str, Any]],
    *,
    project_name: str,
    episode_name: str,
    target_code: str,
    is_primary: bool = True,
    config: Optional[Dict[str, Any]] = None,
    disable_tm: bool = False,
    tm: Any = None,
    tm_cls: Optional[Type[Any]] = None,
) -> TMWritebackResult:
    """Filter eligible cue translations and store them in ``TranslationMemory``.

    Respects ``tm_enabled`` and ``disable_tm``. Non-fatal: errors are captured
    on ``result.error`` so LanceDB or embedder issues never block completion.
    """
    total_cues = len(cues)
    cfg = config if config is not None else (storage.load_global_config() or {})
    if not is_tm_enabled(cfg, disable_tm=disable_tm):
        return TMWritebackResult(enabled=False, total_cues=total_cues)

    try:
        filtered_sources, filtered_targets, filtered_speakers = filter_writeback_pairs(
            cues,
            project_name=project_name,
            target_code=target_code,
            is_primary=is_primary,
            include_speakers=True,
        )
        if not filtered_sources:
            return TMWritebackResult(
                enabled=True,
                stored_count=0,
                candidate_count=0,
                total_cues=total_cues,
            )

        tm_instance = tm
        if tm_instance is None:
            cls = _resolve_tm_cls(tm_cls)
            tm_instance = cls(project_name, lang_code=target_code)

        if _accepts_characters_kwarg(tm_instance.add_translations):
            added = tm_instance.add_translations(
                filtered_sources,
                filtered_targets,
                episode_name,
                characters=filtered_speakers,
            )
        else:
            added = tm_instance.add_translations(filtered_sources, filtered_targets, episode_name)
        stored_count = int(added) if added is not None else len(filtered_sources)
        return TMWritebackResult(
            enabled=True,
            stored_count=stored_count,
            candidate_count=len(filtered_sources),
            total_cues=total_cues,
        )
    except Exception as exc:
        return TMWritebackResult(
            enabled=True,
            stored_count=0,
            candidate_count=0,
            total_cues=total_cues,
            error=str(exc),
        )


def writeback_batch_translations(
    episode_batches: List[Tuple[str, List[Dict[str, Any]], bool]],
    *,
    project_name: str,
    target_code: str,
    config: Optional[Dict[str, Any]] = None,
    disable_tm: bool = False,
    tm: Any = None,
    tm_cls: Optional[Type[Any]] = None,
    frequencies: Optional[Dict[str, int]] = None,
) -> TMWritebackResult:
    """Filter eligible cue translations across multiple episodes and store in one TM call.

    Each entry in ``episode_batches`` is ``(episode_name, cues, is_primary)``.
    Fetches ``storage.get_project_line_frequencies`` once (unless ``frequencies``
    is provided), filters all episodes against that frequency map, and executes
    a single ``tm.add_translations`` call for the entire batch. Non-fatal: errors
    are captured on ``result.error``.
    """
    total_cues = sum(len(cues) for _, cues, _ in episode_batches)
    cfg = config if config is not None else (storage.load_global_config() or {})
    if not is_tm_enabled(cfg, disable_tm=disable_tm):
        return TMWritebackResult(enabled=False, total_cues=total_cues)
    if not episode_batches:
        return TMWritebackResult(enabled=True, total_cues=0)

    try:
        freq_map = (
            frequencies
            if frequencies is not None
            else (storage.get_project_line_frequencies(project_name) or {})
        )

        combined_sources: List[str] = []
        combined_targets: List[str] = []
        combined_speakers: List[str] = []
        contributing_episodes: List[str] = []

        for episode_name, cues, is_primary in episode_batches:
            if not cues:
                continue
            filtered_sources, filtered_targets, filtered_speakers = filter_writeback_pairs(
                cues,
                project_name=project_name,
                target_code=target_code,
                is_primary=is_primary,
                frequencies=freq_map,
                include_speakers=True,
            )
            if filtered_sources:
                combined_sources.extend(filtered_sources)
                combined_targets.extend(filtered_targets)
                combined_speakers.extend(filtered_speakers)
                contributing_episodes.append(episode_name)

        if not combined_sources:
            return TMWritebackResult(
                enabled=True,
                stored_count=0,
                candidate_count=0,
                total_cues=total_cues,
            )

        tm_instance = tm
        if tm_instance is None:
            cls = _resolve_tm_cls(tm_cls)
            tm_instance = cls(project_name, lang_code=target_code)

        batch_label = (
            contributing_episodes[0]
            if len(contributing_episodes) == 1
            else f"{contributing_episodes[0]}+{len(contributing_episodes) - 1}"
        )

        if _accepts_characters_kwarg(tm_instance.add_translations):
            added = tm_instance.add_translations(
                combined_sources,
                combined_targets,
                batch_label,
                characters=combined_speakers,
            )
        else:
            added = tm_instance.add_translations(
                combined_sources,
                combined_targets,
                batch_label,
            )
        stored_count = int(added) if added is not None else len(combined_sources)
        return TMWritebackResult(
            enabled=True,
            stored_count=stored_count,
            candidate_count=len(combined_sources),
            total_cues=total_cues,
        )
    except Exception as exc:
        return TMWritebackResult(
            enabled=True,
            stored_count=0,
            candidate_count=0,
            total_cues=total_cues,
            error=str(exc),
        )

