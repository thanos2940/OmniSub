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
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Type, Union

from utils import storage
from utils.text_normalize import (
    _LEADING_ASS_PREFIX_RE,
    _OUTER_HTML_WRAP_RE,
    _SUBTITLE_MARKUP_RE,
    strip_subtitle_markup,
)
from services import agent_workspace as aw

logger = logging.getLogger(__name__)

_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_TRAILING_ASS_CLOSING_RE = re.compile(r"((?:\{(?:\\[ibus]0|\\r[^\\{}]*)+\})+)$")


def _is_single_outer_html_wrap(tag_name: str, inner: str) -> bool:
    """Return True only when ``<tag_name>inner</tag_name>`` is a single whole-line wrapper."""
    tag_pat = re.compile(rf"<(/?){re.escape(tag_name)}(?:\s+[^>]*)?>", re.IGNORECASE)
    depth = 0
    for match in tag_pat.finditer(inner):
        if match.group(1):
            depth -= 1
            if depth < 0:
                return False
        else:
            depth += 1
    return depth == 0


def _split_outer_wrappers(text: str) -> Tuple[str, str, str]:
    """Peel leading ASS override blocks, paired trailing ASS closing/reset blocks, and whole-line outer HTML tags.

    Returns ``(prefix, inner, suffix)`` so whole-line wrappers can be transferred
    cleanly without touching mid-line inline markup.
    """
    prefix_parts: List[str] = []
    suffix_parts: List[str] = []
    current = (text or "").strip()

    while current:
        ass_match = _LEADING_ASS_PREFIX_RE.match(current)
        if ass_match:
            prefix_parts.append(ass_match.group(1))
            current = current[ass_match.end():].lstrip()
            trailing_ass = _TRAILING_ASS_CLOSING_RE.search(current)
            if trailing_ass:
                suffix_parts.append(trailing_ass.group(1))
                current = current[:trailing_ass.start()].rstrip()
            continue

        html_match = _OUTER_HTML_WRAP_RE.match(current)
        if html_match:
            tag_name = html_match.group(1)
            inner = html_match.group(2)
            if not _is_single_outer_html_wrap(tag_name, inner):
                break
            close_len = len(tag_name) + 3
            open_len = len(current) - len(inner) - close_len
            prefix_parts.append(current[:open_len])
            suffix_parts.append(current[len(current) - close_len:])
            current = inner
            continue

        break

    return "".join(prefix_parts), current, "".join(reversed(suffix_parts))


def _markup_signature(text: str) -> Tuple[Tuple[str, str], ...]:
    """Sequence of normalized text and raw markup tokens for mid-line comparison."""
    from utils.translation_memory import _normalize_line

    parts: List[Tuple[str, str]] = []
    pos = 0
    raw = text or ""
    for match in _SUBTITLE_MARKUP_RE.finditer(raw):
        if match.start() > pos:
            norm = _normalize_line(raw[pos:match.start()])
            if norm:
                parts.append(("text", norm))
        parts.append(("tag", match.group(0)))
        pos = match.end()
    if pos < len(raw):
        norm = _normalize_line(raw[pos:])
        if norm:
            parts.append(("text", norm))
    return tuple(parts)


def _adapt_tm_target_markup(
    cue_source: str,
    tm_source: Optional[str],
    tm_target: str,
) -> Optional[str]:
    """Transfer whole-line outer HTML/ASS wrappers from ``cue_source`` onto ``tm_target``.

    Returns the adapted translation text, or ``None`` when exact prefill should be
    skipped because mid-line inline markup or ASS line-break escapes differ.
    """
    cue_prefix, cue_inner, cue_suffix = _split_outer_wrappers(cue_source)
    tgt_prefix, tgt_inner, tgt_suffix = _split_outer_wrappers(tm_target)

    if not tgt_inner.strip():
        return None

    cue_has_inner_markup = bool(_SUBTITLE_MARKUP_RE.search(cue_inner))
    tgt_has_inner_markup = bool(_SUBTITLE_MARKUP_RE.search(tgt_inner))

    if tm_source is None:
        if cue_has_inner_markup or tgt_has_inner_markup:
            if not cue_prefix and not cue_suffix and not tgt_prefix and not tgt_suffix and not cue_has_inner_markup:
                return tm_target
            return None
        return f"{cue_prefix}{tgt_inner}{cue_suffix}"

    src_prefix, src_inner, src_suffix = _split_outer_wrappers(tm_source)
    src_has_inner_markup = bool(_SUBTITLE_MARKUP_RE.search(src_inner))

    if cue_has_inner_markup or src_has_inner_markup:
        if _markup_signature(cue_inner) != _markup_signature(src_inner):
            return None
        if (cue_prefix, cue_suffix) == (src_prefix, src_suffix):
            return tm_target
        if tgt_has_inner_markup and _HTML_TAG_RE.search(tgt_inner) and (cue_prefix or cue_suffix):
            return None
        return f"{cue_prefix}{tgt_inner}{cue_suffix}"

    if (cue_prefix, cue_suffix) == (src_prefix, src_suffix):
        return tm_target

    if tgt_has_inner_markup:
        return None

    return f"{cue_prefix}{tgt_inner}{cue_suffix}"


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


def _accepts_kwarg(fn: Any, kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == kwarg_name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _accepts_characters_kwarg(fn: Any) -> bool:
    return _accepts_kwarg(fn, "characters")


def _accepts_episode_names_kwarg(fn: Any) -> bool:
    return _accepts_kwarg(fn, "episode_names")


def _resolve_tm_cls(tm_cls: Optional[Type[Any]] = None) -> Type[Any]:
    if tm_cls is not None:
        return tm_cls
    from utils.translation_memory import TranslationMemory

    return TranslationMemory


def _projects_root() -> str:
    from utils.storage_modules.atomic_io import _get_resolved_projects_dir

    return str(_get_resolved_projects_dir())


def _stage_single_occurrence_rows(
    project_name: str,
    target_code: str,
    episode_name: str,
    staged_rows: List[Tuple[str, str, str, str, str]],
) -> int:
    """Best-effort staging of clean >3-word single-occurrence lines into SQLite."""
    if not project_name or not target_code or not episode_name:
        return 0
    try:
        from utils import metadata_index

        return metadata_index.upsert_staged_tm_lines(
            _projects_root(),
            project_name,
            target_code,
            episode_name,
            staged_rows,
        )
    except Exception as exc:
        logger.debug(
            f"TM staging skipped for {project_name}/{episode_name} ({target_code}): {exc}"
        )
        return 0


def _promote_staged_matches(
    cues: List[Dict[str, Any]],
    *,
    project_name: str,
    target_code: str,
    is_primary: bool,
    tm_instance: Any,
    skip: Set[int],
    episode_name: Optional[str] = None,
) -> int:
    """Promote staged SQLite lines from other episodes into LanceDB before exact-match lookup.

    Best-effort and non-fatal: any SQLite or promotion error is swallowed so prefill
    always proceeds cleanly.
    """
    if tm_instance is None or not project_name or not target_code:
        return 0
    if not hasattr(tm_instance, "add_translations"):
        return 0

    try:
        from utils import metadata_index
        from utils.translation_memory import _normalize_line

        norm_lines: List[str] = []
        seen_norms: Set[str] = set()
        for idx, cue in enumerate(cues):
            if idx in skip:
                continue
            if _is_passthrough(cue):
                continue
            if _has_translation(cue, target_code, is_primary):
                continue
            src_clean = str(cue.get("original") or "").strip()
            if not src_clean:
                continue
            norm = _normalize_line(src_clean)
            if norm and norm not in seen_norms:
                seen_norms.add(norm)
                norm_lines.append(norm)

        if not norm_lines:
            return 0

        projects_root = _projects_root()
        matched = metadata_index.find_staged_tm_lines(
            projects_root,
            project_name,
            target_code,
            norm_lines,
            exclude_episode=episode_name,
        )
        if not matched:
            return 0

        accepts_chars = _accepts_characters_kwarg(tm_instance.add_translations)
        accepts_episodes = _accepts_kwarg(tm_instance.add_translations, "episodes")
        accepts_episode_names = _accepts_episode_names_kwarg(tm_instance.add_translations)
        if accepts_episodes or accepts_episode_names:
            fallback_episode = episode_name or ""
            sources = [str(r["source"]) for r in matched]
            targets = [str(r["target"]) for r in matched]
            speakers = [str(r.get("character") or "") for r in matched]
            episodes = [str(r.get("episode") or "").strip() or fallback_episode for r in matched]
            keys = list(
                dict.fromkeys(
                    (str(r["norm_line"]), str(r.get("norm_speaker") or ""))
                    for r in matched
                )
            )
            batch_episode = episodes[0] if len(set(episodes)) == 1 else (fallback_episode or episodes[0])
            try:
                add_kwargs: Dict[str, Any] = {}
                if accepts_episodes:
                    add_kwargs["episodes"] = episodes
                else:
                    add_kwargs["episode_names"] = episodes
                if accepts_chars:
                    add_kwargs["characters"] = speakers
                added = tm_instance.add_translations(
                    sources,
                    targets,
                    batch_episode,
                    **add_kwargs,
                )
                added_count = int(added) if added is not None else len(sources)
                embedder_unavailable = (
                    added_count == 0
                    and callable(getattr(tm_instance, "_get_embedder", None))
                    and tm_instance._get_embedder() is None
                )
                if not embedder_unavailable:
                    metadata_index.remove_staged_tm_lines(
                        projects_root, project_name, target_code, keys
                    )
                return added_count
            except Exception as exc:
                logger.debug(
                    f"TM staged promotion failed for {project_name} ({target_code}): {exc}"
                )
                return 0

        by_episode: Dict[str, List[Dict[str, Any]]] = {}
        for row in matched:
            by_episode.setdefault(str(row.get("episode") or ""), []).append(row)

        promoted_total = 0
        for src_episode, group_rows in by_episode.items():
            sources = [str(r["source"]) for r in group_rows]
            targets = [str(r["target"]) for r in group_rows]
            speakers = [str(r.get("character") or "") for r in group_rows]
            keys = [(str(r["norm_line"]), str(r.get("norm_speaker") or "")) for r in group_rows]
            try:
                if accepts_chars:
                    added = tm_instance.add_translations(
                        sources,
                        targets,
                        src_episode or (episode_name or ""),
                        characters=speakers,
                    )
                else:
                    added = tm_instance.add_translations(
                        sources,
                        targets,
                        src_episode or (episode_name or ""),
                    )
                added_count = int(added) if added is not None else len(sources)
                embedder_unavailable = (
                    added_count == 0
                    and callable(getattr(tm_instance, "_get_embedder", None))
                    and tm_instance._get_embedder() is None
                )
                if not embedder_unavailable:
                    metadata_index.remove_staged_tm_lines(
                        projects_root, project_name, target_code, keys
                    )
                promoted_total += added_count
            except Exception as exc:
                logger.debug(
                    f"TM staged promotion failed for {project_name}/{src_episode} ({target_code}): {exc}"
                )
        return promoted_total
    except Exception as exc:
        logger.debug(f"TM staged promotion skipped for {project_name} ({target_code}): {exc}")
        return 0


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
    episode_name: Optional[str] = None,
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

        require_same_speaker = bool(cfg.get("tm_exact_reuse_require_same_speaker", False))
        eligible_indices: List[int] = []
        eligible_originals: List[str] = []
        eligible_speakers: Optional[List[str]] = [] if require_same_speaker else None
        for idx, cue in enumerate(cues):
            if idx in skip:
                continue
            if _is_passthrough(cue):
                continue
            if _has_translation(cue, target_code, is_primary):
                continue
            original = str(cue.get("original") or "")
            if not original.strip():
                continue
            eligible_indices.append(idx)
            eligible_originals.append(original)
            if eligible_speakers is not None:
                eligible_speakers.append(_cue_speaker(cue))

        if not eligible_indices:
            return TMPrefillResult(
                tm=tm_instance,
                enabled=True,
                prefilled_indices=[],
                count=0,
                error=None,
            )

        _promote_staged_matches(
            cues,
            project_name=project_name,
            target_code=target_code,
            is_primary=is_primary,
            tm_instance=tm_instance,
            skip=skip,
            episode_name=episode_name,
        )

        tm_threshold = float(cfg.get("tm_exact_match_threshold", 0.95))
        max_words = cfg.get("tm_exact_reuse_max_words", None)

        exact_matches = tm_instance.get_exact_matches(
            eligible_originals,
            threshold=tm_threshold,
            max_words=max_words,
            require_same_speaker=require_same_speaker,
            speakers=eligible_speakers,
        )

        prefilled_indices: List[int] = []
        for local_idx, match_info in (exact_matches or {}).items():
            if not isinstance(local_idx, int) or not (0 <= local_idx < len(eligible_indices)):
                continue
            idx = eligible_indices[local_idx]
            cue = cues[idx]
            trans_text = match_info.get("target") if isinstance(match_info, dict) else match_info
            if not trans_text or not str(trans_text).strip():
                continue
            tm_source = match_info.get("source") if isinstance(match_info, dict) else None
            adapted_text = _adapt_tm_target_markup(
                str(cue.get("original") or ""),
                tm_source,
                str(trans_text),
            )
            if not adapted_text or not adapted_text.strip():
                continue
            cue.setdefault("translations", {})[target_code] = adapted_text
            if is_primary:
                cue["translated"] = adapted_text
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


def _partition_writeback_pairs(
    cues: List[Dict[str, Any]],
    *,
    project_name: str,
    target_code: str,
    is_primary: bool = True,
    frequencies: Optional[Dict[str, int]] = None,
) -> Tuple[List[str], List[str], List[str], List[Tuple[str, str, str, str, str]]]:
    """Partition clean translated cues into LanceDB writeback pairs and SQLite staging rows.

    LanceDB writeback retains pairs where ``normalized_src in duplicate_lines``
    (project frequency >= 2) or ``0 < word_count <= 3``. Clean translated pairs
    skipped *only* by the frequency gate (``word_count > 3`` and not in
    ``duplicate_lines``) are returned as ``(norm_line, norm_speaker, src, tgt, speaker)``
    tuples for SQLite staging.
    """
    from utils.translation_memory import _normalize_line, _normalize_speaker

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
    staged_rows: List[Tuple[str, str, str, str, str]] = []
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
        visible_src = strip_subtitle_markup(src_clean).strip()
        word_count = len(visible_src.split())
        speaker = _cue_speaker(cue)
        if (normalized_src and normalized_src in duplicate_lines) or (0 < word_count <= 3):
            filtered_sources.append(str(src))
            filtered_targets.append(str(tgt))
            filtered_speakers.append(speaker)
        elif normalized_src and word_count > 3:
            staged_rows.append(
                (normalized_src, _normalize_speaker(speaker), str(src), str(tgt), speaker)
            )

    return filtered_sources, filtered_targets, filtered_speakers, staged_rows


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
    filtered_sources, filtered_targets, filtered_speakers, _staged = _partition_writeback_pairs(
        cues,
        project_name=project_name,
        target_code=target_code,
        is_primary=is_primary,
        frequencies=frequencies,
    )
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
        filtered_sources, filtered_targets, filtered_speakers, staged_rows = (
            _partition_writeback_pairs(
                cues,
                project_name=project_name,
                target_code=target_code,
                is_primary=is_primary,
            )
        )
        _stage_single_occurrence_rows(project_name, target_code, episode_name, staged_rows)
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
            filtered_sources, filtered_targets, filtered_speakers, staged_rows = (
                _partition_writeback_pairs(
                    cues,
                    project_name=project_name,
                    target_code=target_code,
                    is_primary=is_primary,
                    frequencies=freq_map,
                )
            )
            _stage_single_occurrence_rows(project_name, target_code, episode_name, staged_rows)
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

