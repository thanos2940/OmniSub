"""
Disk Sync Service
=================
Inspects physical disk directories for actual subtitle files (.el.ass, .el.srt, .en.ass, etc.)
and synchronizes Omnisub project status and translation queue items to reflect real filesystem state.

Capabilities:
1. Detects new or existing target translations (.el.ass / .el.srt / .greek.srt / etc.) on disk:
   - Updates episode metadata (arr_has_target=True, translated=True, status="completed")
   - Ingests translated cues into episode storage so the UI immediately shows them
   - Preserves source text integrity (never clobbers original English text with Greek text)
   - Marks translation queue items, agent manifests, and in-memory jobs as COMPLETED
2. Detects removed translations:
   - If a target subtitle file was deleted by the user from disk:
     - Updates episode metadata (arr_has_target=False, translated=False, status="untranslated")
     - Clears translated cues while preserving original source dialogue
     - Re-queues the episode into the translation queue so it can be re-translated
3. Detects new, updated, or removed source subtitles (.en.ass / .en.srt).
   - Ingests source cues via canonical import_and_clean_srt
4. Discovers new episode files added to media/season folders on disk.
5. Broadcasts real-time events to all connected clients.
"""

import bisect
from dataclasses import dataclass
import os
import re
import stat
import logging
from pathlib import Path
from typing import Callable, Dict, List, Optional, Any, Set, Tuple

from utils import storage
from utils.language_codes import to_code, matches_language, variants_for
from utils.translation_queue import TranslationQueue, KIND_TRANSLATION, PRIORITY_SYNC
from utils.event_broadcaster import broadcast_event
from utils.source_clean import import_and_clean_srt
from utils.subtitle_io import parse_subtitle
from utils.srt_parser import timecode_to_ms
from utils.text_repair import decode_subtitle_bytes, repair_mojibake
from services.agent_task_service import agent_task_service

logger = logging.getLogger("omnisub.disk_sync")

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov"}
SUB_EXTS = {".ass", ".srt", ".ssa"}

# Season folder name regex
SEASON_DIR_PATTERN = re.compile(
    r"^(?:season[._ -]?\d+|s\d+|specials|subs?|subtitles?|staffel[._ -]?\d+|part[._ -]?\d+|cour[._ -]?\d+|series[._ -]?\d+)$",
    re.IGNORECASE
)


# Importing a target file whose cue count differs from data.json: a row takes the
# file cue whose start lies within this many ms of its own (each cue used once), and
# nothing is imported unless at least this share of the rows found one.
CUE_ALIGN_START_TOLERANCE_MS = 400
CUE_ALIGN_MIN_MATCH_RATIO = 0.6


_TIMESTAMP_RE = re.compile(r"^\d{1,2}:\d{2}:\d{2},\d{1,3}$")


def _start_ms(cue: Dict[str, Any]) -> Optional[int]:
    """Start of a row / parsed cue in ms, or None when it carries no usable time.

    Rows and parsed files both use the SRT-style ``timecode`` string (the ASS parser
    renders one too, and keeps the exact ``_ass.start_ms``); a bare ``start`` stamp
    is accepted as a fallback.
    """
    ass_start = (cue.get("_ass") or {}).get("start_ms") if isinstance(cue.get("_ass"), dict) else None
    if isinstance(ass_start, int):
        return ass_start
    tc = cue.get("timecode") or ""
    stamp = tc.split("-->")[0] if "-->" in tc else (cue.get("start") or "")
    stamp = str(stamp).strip().replace(".", ",")
    if not _TIMESTAMP_RE.match(stamp):
        return None
    return timecode_to_ms(stamp)


def _align_cues_by_start(rows: List[Dict[str, Any]], cues: List[Dict[str, Any]]) -> List[Tuple[int, int]]:
    """(row index, file cue index) pairs whose starts are within the tolerance.

    Each file cue is used at most once; a row takes the nearest unused cue. Rows
    without a usable timecode, or with no cue close enough, are left out.
    """
    starts = sorted((s, j) for j, c in enumerate(cues) if (s := _start_ms(c)) is not None)
    keys = [s for s, _ in starts]
    used: Set[int] = set()
    pairs: List[Tuple[int, int]] = []
    for i, row in enumerate(rows):
        rs = _start_ms(row) if isinstance(row, dict) else None
        if rs is None:
            continue
        lo = bisect.bisect_left(keys, rs - CUE_ALIGN_START_TOLERANCE_MS)
        hi = bisect.bisect_right(keys, rs + CUE_ALIGN_START_TOLERANCE_MS)
        best = None
        for s, j in starts[lo:hi]:
            if j in used:
                continue
            if best is None or abs(s - rs) < abs(best[0] - rs):
                best = (s, j)
        if best is not None:
            used.add(best[1])
            pairs.append((i, best[1]))
    return pairs


def _clean_path(p: Path) -> Path:
    """Normalize path without slow network RPC calls on UNC shares."""
    return Path(os.path.normpath(str(p)))


def _path_key(p: Any) -> str:
    """Normalized case-insensitive key for path caches."""
    return os.path.normpath(str(p)).lower()


_EPISODE_TAG_RE = re.compile(r"(?:S(\d{1,3}))?[._ -]?E(\d{1,4})", re.IGNORECASE)


def _has_lang_variant(name_lower: str, stem_lower: str, suffix_lower: str, variants: Set[str]) -> bool:
    """Check whether a subtitle filename carries any of the given language variants."""
    return any(
        f".{v}." in name_lower
        or f"_{v}." in name_lower
        or f"-{v}." in name_lower
        or name_lower.endswith(f".{v}{suffix_lower}")
        or stem_lower.endswith(f".{v}")
        or stem_lower.endswith(f"_{v}")
        for v in variants
    )


@dataclass(slots=True)
class _SubtitleEntry:
    path: Path
    path_key: str
    name_lower: str
    stem_lower: str
    suffix_lower: str
    fmt_prio: int
    has_target_lang: bool
    has_source_lang: bool


class _SubtitleIndex:
    """Pre-indexed subtitle entries for a project disk sync (populated without stat())."""

    def __init__(
        self,
        target_code: str,
        source_code: str,
        size_cache: Dict[str, Optional[int]],
        extract_tags_fn: Callable[[str], Set[str]],
        format_priority_fn: Callable[[str], int],
    ) -> None:
        self.target_code = target_code
        self.source_code = source_code
        self.target_variants = variants_for(target_code)
        self.source_variants = variants_for(source_code)
        self.size_cache = size_cache
        self._extract_tags = extract_tags_fn
        self._format_priority = format_priority_fn

        self.all_entries: List[_SubtitleEntry] = []
        self.by_tag: Dict[str, List[_SubtitleEntry]] = {}
        self.untagged: List[_SubtitleEntry] = []

    def _build_entry(self, path: Path) -> _SubtitleEntry:
        name_lower = path.name.lower()
        stem_lower = path.stem.lower()
        suffix_lower = path.suffix.lower()
        return _SubtitleEntry(
            path=path,
            path_key=_path_key(path),
            name_lower=name_lower,
            stem_lower=stem_lower,
            suffix_lower=suffix_lower,
            fmt_prio=self._format_priority(suffix_lower),
            has_target_lang=_has_lang_variant(name_lower, stem_lower, suffix_lower, self.target_variants),
            has_source_lang=_has_lang_variant(name_lower, stem_lower, suffix_lower, self.source_variants),
        )

    def add_file(self, path: Path) -> Optional[_SubtitleEntry]:
        if path.suffix.lower() not in SUB_EXTS:
            return None
        entry = self._build_entry(path)
        self.all_entries.append(entry)
        tags = self._extract_tags(entry.name_lower)
        if tags:
            for tag in tags:
                self.by_tag.setdefault(tag, []).append(entry)
        else:
            self.untagged.append(entry)
        return entry

    def make_local_entry(self, path: Path) -> Optional[_SubtitleEntry]:
        if path.suffix.lower() not in SUB_EXTS:
            return None
        return self._build_entry(path)

    def query(
        self,
        ep_name: str,
        ep_tag: Optional[str],
        media_stem: Optional[str],
        extra_entries: Optional[List[_SubtitleEntry]] = None,
    ) -> List[_SubtitleEntry]:
        ep_tag_lower = ep_tag.lower() if ep_tag else None
        can_use_tag_bucket = bool(
            ep_tag_lower
            and ep_tag_lower in ep_name.lower()
            and (media_stem is None or ep_tag_lower in media_stem)
        )
        if can_use_tag_bucket:
            bucket = self.by_tag.get(ep_tag_lower, [])
            if not self.untagged and not extra_entries:
                return bucket
            result = list(bucket)
            if self.untagged:
                result.extend(self.untagged)
            if extra_entries:
                result.extend(extra_entries)
            return result
        if not extra_entries:
            return self.all_entries
        return [*self.all_entries, *extra_entries]


class DiskSyncService:
    """Synchronizes Omnisub project status with actual files on disk."""

    def _get_project_directories(
        self,
        project_name: str,
        proj_meta: Dict[str, Any],
        episodes: List[str],
        episode_metadata: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> List[Path]:
        """Find all candidate disk directories where media or subtitle files might reside."""
        seen_dirs: Set[str] = set()
        result_dirs: List[Path] = []

        def add_dir(d_path: Path):
            normalized = str(d_path).lower()
            if normalized not in seen_dirs:
                seen_dirs.add(normalized)
                result_dirs.append(d_path)

        from integrations.path_resolver import PathResolver
        from services.translation.export_formatter import resolve_cross_share_media
        gc = storage.load_global_config()
        resolver = PathResolver(gc.get("arr_path_mappings", []))

        # 1. Project-level path metadata
        for key in ("path", "media_path", "root_folder_path", "arr_path", "series_path", "folder"):
            p_val = proj_meta.get(key)
            if p_val:
                try:
                    resolved_p_val = resolver.resolve(p_val)
                    p = Path(resolved_p_val) if resolved_p_val else Path(p_val)
                    if p.exists() and p.is_dir():
                        add_dir(p)
                        # Look for season and media subdirectories
                        with os.scandir(p) as it:
                            for sub_entry in it:
                                if not sub_entry.is_dir() or sub_entry.name.startswith(".") or sub_entry.name in ("__pycache__", "node_modules"):
                                    continue
                                sub = Path(sub_entry.path)
                                if SEASON_DIR_PATTERN.search(sub_entry.name) or re.search(r"season\s*\d+|specials", sub_entry.name, re.IGNORECASE):
                                    add_dir(sub)
                                    with os.scandir(sub) as it2:
                                        for sub2_entry in it2:
                                            if sub2_entry.is_dir() and not sub2_entry.name.startswith("."):
                                                add_dir(Path(sub2_entry.path))
                                else:
                                    add_dir(sub)
                except Exception as e:
                    logger.debug(f"Error checking project path {p_val}: {e}")

        # 2. Episode-level metadata paths (avoid redundant network calls)
        for ep_name in episodes:
            if episode_metadata is not None and ep_name in episode_metadata:
                ep_meta = episode_metadata[ep_name] or {}
            else:
                ep_meta = storage.load_episode_metadata(project_name, ep_name) or {}
            for path_key in ("arr_media_path", "arr_sub_path", "arr_target_path", "media_path"):
                val = ep_meta.get(path_key)
                if val:
                    try:
                        resolved_val = resolver.resolve(val)
                        p = Path(resolved_val) if resolved_val else Path(val)
                        if not p.parent.exists() and path_key == "arr_media_path":
                            re_resolved = resolve_cross_share_media(
                                val,
                                episode_name=ep_name,
                                metadata=ep_meta,
                                global_config=gc,
                                project_name=project_name,
                            )
                            if re_resolved:
                                p = re_resolved
                        add_dir(p.parent)
                    except Exception:
                        pass

        # 3. Internal episode directories under DATA_DIR / projects
        proj_dir = storage.project_dir(project_name)
        if proj_dir.exists():
            add_dir(proj_dir)

        return result_dirs

    @staticmethod
    def _dir_reachable(d: Path) -> bool:
        try:
            return d.is_dir()
        except OSError:
            return False

    @staticmethod
    def _get_file_size(
        p: Path,
        size_cache: Optional[Dict[str, Optional[int]]] = None,
        scandir_entries: Optional[Dict[str, Any]] = None,
    ) -> Optional[int]:
        """Return regular file size in bytes, or None if missing / not a regular file."""
        key = _path_key(p)
        raw_key = str(p).lower()
        if size_cache is not None:
            if key in size_cache:
                return size_cache[key]
            if raw_key != key and raw_key in size_cache:
                return size_cache[raw_key]

        entry = None
        if scandir_entries is not None:
            entry = scandir_entries.get(key) or scandir_entries.get(raw_key)

        try:
            st = entry.stat() if entry is not None else p.stat()
            size: Optional[int] = st.st_size if stat.S_ISREG(st.st_mode) else None
        except OSError:
            size = None

        if size_cache is not None:
            size_cache[key] = size
            if raw_key != key:
                size_cache[raw_key] = size
        return size

    @classmethod
    def _is_nonempty_file(
        cls,
        p: Path,
        size_cache: Optional[Dict[str, Optional[int]]] = None,
        scandir_entries: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Return True if ``p`` is an existing regular file with ``st_size > 0``, reusing per-sync caches."""
        size = cls._get_file_size(p, size_cache, scandir_entries)
        return size is not None and size > 0

    def _extract_episode_tag(self, text: str) -> Optional[str]:
        """Extract standard SxxExx or Exx from filename or string."""
        m = _EPISODE_TAG_RE.search(text)
        if m:
            s_val = m.group(1)
            e_val = int(m.group(2))
            if s_val:
                return f"S{int(s_val):02d}E{e_val:02d}"
            return f"E{e_val:02d}"
        return None

    def _extract_episode_tags(self, text: str) -> Set[str]:
        """Extract all lowercase episode tags (including multi-episode chains) from a filename."""
        tags: Set[str] = set()
        last_season: Optional[int] = None
        for m in _EPISODE_TAG_RE.finditer(text):
            s_val = m.group(1)
            e_val = int(m.group(2))
            if s_val is not None:
                last_season = int(s_val)
                tags.add(f"s{last_season:02d}e{e_val:02d}")
                tags.add(f"e{e_val:02d}")
            else:
                tags.add(f"e{e_val:02d}")
                if last_season is not None:
                    tags.add(f"s{last_season:02d}e{e_val:02d}")
        return tags

    def _format_priority(self, suffix: str) -> int:
        """Format priority: .ass is richest (0), .ssa (1), .srt (2)."""
        s = suffix.lower()
        if s == ".ass":
            return 0
        if s == ".ssa":
            return 1
        return 2

    def _find_matching_target_sub(
        self,
        ep_name: str,
        ep_meta: Dict[str, Any],
        candidate_files: List[Path],
        target_code: str,
        subtitle_index: Optional[_SubtitleIndex] = None,
        extra_entries: Optional[List[_SubtitleEntry]] = None,
        size_cache: Optional[Dict[str, Optional[int]]] = None,
        scandir_entries: Optional[Dict[str, Any]] = None,
    ) -> Optional[Path]:
        """Find a target language subtitle file matching this episode."""
        target_variants = variants_for(target_code)
        active_size_cache = size_cache if size_cache is not None else (
            subtitle_index.size_cache if subtitle_index is not None else None
        )

        # Normalize episode name tag (e.g. S01E02)
        ep_tag = self._extract_episode_tag(ep_name)
        ep_tag_lower = ep_tag.lower() if ep_tag else None
        ep_name_lower = ep_name.lower()

        # Candidate stem to match against
        media_path = ep_meta.get("arr_media_path")
        media_stem = Path(media_path).stem if media_path else None
        if media_stem:
            media_stem = re.sub(r'\.[a-z]{2,3}$', '', media_stem, flags=re.IGNORECASE).lower()

        matched_files: List[Tuple[int, Path]] = []  # (score, path)

        if subtitle_index is not None and subtitle_index.target_code == target_code:
            for entry in subtitle_index.query(ep_name, ep_tag, media_stem, extra_entries):
                has_lang = entry.has_target_lang or bool(
                    media_stem and matches_language(entry.path.name, media_stem, target_code)
                )
                if not has_lang:
                    continue

                # Match filename before calling stat()
                score: Optional[int] = None
                # Priority 0: Exact match with media stem
                if media_stem and media_stem in entry.stem_lower:
                    score = 0 + entry.fmt_prio
                # Priority 1: Exact match with episode tag (SxxExx)
                elif ep_tag_lower and ep_tag_lower in entry.name_lower:
                    score = 10 + entry.fmt_prio
                # Priority 2: Episode name in filename
                elif ep_name_lower in entry.name_lower:
                    score = 20 + entry.fmt_prio

                if score is None:
                    continue
                if not self._is_nonempty_file(entry.path, active_size_cache, scandir_entries):
                    continue
                matched_files.append((score, entry.path))
        else:
            for f in candidate_files:
                f_suffix = f.suffix.lower()
                if f_suffix not in SUB_EXTS:
                    continue

                f_name_lower = f.name.lower()
                f_stem = f.stem.lower()

                # Check if file has target language variant tag
                is_media_lang = bool(media_stem and matches_language(f.name, media_stem, target_code))
                has_lang = is_media_lang or _has_lang_variant(f_name_lower, f_stem, f_suffix, target_variants)

                if not has_lang:
                    continue

                fmt_prio = self._format_priority(f_suffix)

                # Match filename before calling stat()
                score = None
                # Priority 0: Exact match with media stem
                if media_stem and media_stem in f_stem:
                    score = 0 + fmt_prio
                # Priority 1: Exact match with episode tag (SxxExx)
                elif ep_tag_lower and ep_tag_lower in f_name_lower:
                    score = 10 + fmt_prio
                # Priority 2: Episode name in filename
                elif ep_name_lower in f_name_lower:
                    score = 20 + fmt_prio

                if score is None:
                    continue
                if not self._is_nonempty_file(f, active_size_cache, scandir_entries):
                    continue
                matched_files.append((score, f))

        if matched_files:
            matched_files.sort(key=lambda x: x[0])
            best_candidate = _clean_path(matched_files[0][1])

            # If existing arr_target_path exists on disk, check if candidate has better format
            existing_tgt = ep_meta.get("arr_target_path")
            if existing_tgt:
                try:
                    p = Path(existing_tgt)
                    if self._is_nonempty_file(p, active_size_cache, scandir_entries):
                        p_resolved = _clean_path(p)
                        if p_resolved == best_candidate:
                            return best_candidate
                        # If existing is .srt and candidate is .ass, upgrade to candidate
                        p_prio = self._format_priority(p.suffix)
                        cand_prio = self._format_priority(best_candidate.suffix)
                        if cand_prio < p_prio:
                            return best_candidate
                        return p_resolved
                except Exception:
                    pass

            return best_candidate

        # Check existing arr_target_path if no new candidates matched
        existing_tgt = ep_meta.get("arr_target_path")
        if existing_tgt:
            try:
                p = Path(existing_tgt)
                p_name_lower = p.name.lower()
                p_has_lang = any(
                    f".{v}." in p_name_lower or f"_{v}." in p_name_lower or p_name_lower.endswith(f".{v}{p.suffix.lower()}")
                    for v in target_variants
                )
                if p_has_lang and self._is_nonempty_file(p, active_size_cache, scandir_entries):
                    return _clean_path(p)
            except Exception:
                pass

        return None

    def _find_matching_source_sub(
        self,
        ep_name: str,
        ep_meta: Dict[str, Any],
        candidate_files: List[Path],
        target_code: str = "el",
        source_code: str = "en",
        subtitle_index: Optional[_SubtitleIndex] = None,
        extra_entries: Optional[List[_SubtitleEntry]] = None,
        size_cache: Optional[Dict[str, Optional[int]]] = None,
        scandir_entries: Optional[Dict[str, Any]] = None,
    ) -> Optional[Path]:
        """Find a source language subtitle file matching this episode."""
        source_variants = variants_for(source_code)
        target_variants = variants_for(target_code)
        active_size_cache = size_cache if size_cache is not None else (
            subtitle_index.size_cache if subtitle_index is not None else None
        )

        ep_tag = self._extract_episode_tag(ep_name)
        ep_tag_lower = ep_tag.lower() if ep_tag else None
        ep_name_lower = ep_name.lower()
        media_path = ep_meta.get("arr_media_path")
        media_stem = Path(media_path).stem if media_path else None
        if media_stem:
            media_stem = re.sub(r'\.[a-z]{2,3}$', '', media_stem, flags=re.IGNORECASE).lower()

        matched_files: List[Tuple[int, Path]] = []

        if (
            subtitle_index is not None
            and subtitle_index.target_code == target_code
            and subtitle_index.source_code == source_code
        ):
            for entry in subtitle_index.query(ep_name, ep_tag, media_stem, extra_entries):
                # Reject target subtitles
                if entry.has_target_lang:
                    continue

                has_lang = entry.has_source_lang or bool(
                    media_stem and matches_language(entry.path.name, media_stem, source_code)
                )

                # Bare subtitle without language tag matching media stem or episode tag
                if not has_lang:
                    if media_stem and entry.stem_lower == media_stem:
                        has_lang = True
                    elif ep_tag_lower and (ep_tag_lower == entry.stem_lower or ep_tag_lower in entry.name_lower):
                        has_lang = True

                if not has_lang:
                    continue

                # Match filename before calling stat()
                score: Optional[int] = None
                if media_stem and media_stem in entry.stem_lower:
                    score = 0 + entry.fmt_prio
                elif ep_tag_lower and ep_tag_lower in entry.name_lower:
                    score = 10 + entry.fmt_prio
                elif ep_name_lower in entry.name_lower:
                    score = 20 + entry.fmt_prio

                if score is None:
                    continue
                if not self._is_nonempty_file(entry.path, active_size_cache, scandir_entries):
                    continue
                matched_files.append((score, entry.path))
        else:
            for f in candidate_files:
                f_suffix = f.suffix.lower()
                if f_suffix not in SUB_EXTS:
                    continue

                f_name_lower = f.name.lower()
                f_stem = f.stem.lower()

                # Reject target subtitles
                if _has_lang_variant(f_name_lower, f_stem, f_suffix, target_variants):
                    continue

                is_media_lang = bool(media_stem and matches_language(f.name, media_stem, source_code))
                has_lang = is_media_lang or _has_lang_variant(f_name_lower, f_stem, f_suffix, source_variants)

                # Bare subtitle without language tag matching media stem or episode tag
                if not has_lang:
                    if media_stem and f_stem == media_stem:
                        has_lang = True
                    elif ep_tag_lower and (ep_tag_lower == f_stem or ep_tag_lower in f_name_lower):
                        has_lang = True

                if not has_lang:
                    continue

                fmt_prio = self._format_priority(f_suffix)

                # Match filename before calling stat()
                score = None
                if media_stem and media_stem in f_stem:
                    score = 0 + fmt_prio
                elif ep_tag_lower and ep_tag_lower in f_name_lower:
                    score = 10 + fmt_prio
                elif ep_name_lower in f_name_lower:
                    score = 20 + fmt_prio

                if score is None:
                    continue
                if not self._is_nonempty_file(f, active_size_cache, scandir_entries):
                    continue
                matched_files.append((score, f))

        if matched_files:
            matched_files.sort(key=lambda x: x[0])
            best_candidate = _clean_path(matched_files[0][1])

            existing_src = ep_meta.get("arr_sub_path")
            if existing_src:
                try:
                    p = Path(existing_src)
                    if self._is_nonempty_file(p, active_size_cache, scandir_entries):
                        p_resolved = _clean_path(p)
                        if p_resolved == best_candidate:
                            return best_candidate
                        p_prio = self._format_priority(p.suffix)
                        cand_prio = self._format_priority(best_candidate.suffix)
                        if cand_prio < p_prio:
                            return best_candidate
                        return p_resolved
                except Exception:
                    pass

            return best_candidate

        existing_src = ep_meta.get("arr_sub_path")
        if existing_src:
            try:
                p = Path(existing_src)
                if self._is_nonempty_file(p, active_size_cache, scandir_entries):
                    return _clean_path(p)
            except Exception:
                pass

        return None

    def _import_cues_from_file(
        self, project_name: str, episode_name: str, sub_file: Path, target_code: str,
        report: Optional[Dict[str, Any]] = None,
        existing_cues: Optional[List[Dict[str, Any]]] = None,
    ) -> int:
        """Parse subtitle file and merge translations into episode data.

        When the file's cue count differs from the episode's, cues are aligned by
        start time and ``report`` (if given) is filled with what happened.
        """
        try:
            try:
                content = decode_subtitle_bytes(sub_file.read_bytes())
            except Exception:
                content = sub_file.read_text(encoding="utf-8", errors="replace")

            cues = parse_subtitle(content, filename=sub_file.name)
            if not cues:
                return 0
            if target_code == "el":
                # Safety net for Greek mojibake the whole-file repair left (a few lines of a mostly fine file).
                for c in cues:
                    for key in ("translated", "original"):
                        fixed = repair_mojibake(c.get(key) or "")
                        if fixed is not None:
                            c[key] = fixed

            if existing_cues is None:
                existing_cues = storage.load_episode_data(project_name, episode_name) or []
            if existing_cues and len(existing_cues) == len(cues):
                for i, c in enumerate(existing_cues):
                    trans_text = cues[i].get("translated") or cues[i].get("original", "").strip()
                    c["translated"] = trans_text
                    c.setdefault("translations", {})[target_code] = trans_text
                storage.save_episode(project_name, episode_name, existing_cues)
                return len(existing_cues)
            elif existing_cues:
                # Different cue counts (another release, another tool, an ASS file whose
                # drawings are not in data.json): position means nothing, align by start
                # time and only touch rows that found their own cue.
                pairs = _align_cues_by_start(existing_cues, cues)
                matched = len(pairs)
                ratio = matched / len(existing_cues)
                if ratio < CUE_ALIGN_MIN_MATCH_RATIO:
                    reason = (
                        f"cue counts differ ({len(existing_cues)} rows, {len(cues)} in file) and only "
                        f"{matched} rows ({ratio:.0%}) match by timing; nothing imported"
                    )
                    imported = 0
                else:
                    for row_idx, cue_idx in pairs:
                        c = existing_cues[row_idx]
                        trans_text = cues[cue_idx].get("translated") or cues[cue_idx].get("original", "").strip()
                        c["translated"] = trans_text
                        c.setdefault("translations", {})[target_code] = trans_text
                    storage.save_episode(project_name, episode_name, existing_cues)
                    reason = (
                        f"cue counts differ ({len(existing_cues)} rows, {len(cues)} in file); "
                        f"imported {matched} rows aligned by timing, {len(existing_cues) - matched} left as they were"
                    )
                    imported = matched
                logger.warning(f"Disk sync {project_name} - {episode_name} ({sub_file.name}): {reason}")
                if report is not None:
                    report.update({
                        "episode": episode_name,
                        "file": str(sub_file),
                        "rows": len(existing_cues),
                        "file_cues": len(cues),
                        "matched": matched,
                        "imported": imported,
                        "reason": reason,
                    })
                return imported
            else:
                for c in cues:
                    t = c.get("translated") or c.get("original", "").strip()
                    c["translated"] = t
                    c.setdefault("translations", {})[target_code] = t
                storage.save_episode(project_name, episode_name, cues)
                return len(cues)
        except Exception as e:
            logger.warning(f"Could not import cues from {sub_file}: {e}")
            return 0

    def sync_project_disk(
        self,
        project_name: str,
        re_queue_removed: bool = False,
        import_cues: bool = True,
        auto_add_new_episodes: bool = True,
        auto_rename_matching_media: bool = True,
    ) -> Dict[str, Any]:
        """Perform disk-level synchronization for a single project.
        Scans all files on disk, updates translation status, handles additions and removals,
        and synchronizes queue items.

        A translation whose subtitle was deleted from disk is queued again only when the
        caller asks (``re_queue_removed``, the explicit sync buttons): a sync that runs on its
        own never mass-enqueues.
        """
        proj_meta = storage.load_project_metadata(project_name)
        if not proj_meta:
            return {"success": False, "error": f"Project '{project_name}' not found."}

        target_lang = proj_meta.get("target_language", "Greek")
        target_code = to_code(target_lang) or "el"
        source_code = "en"
        gc = storage.load_global_config()
        from services.translation.export_formatter import resolve_cross_share_media

        # Pre-load episodes and metadata once, and discover candidate directories once
        episodes = storage.list_episodes(project_name)
        episode_metadata: Dict[str, Dict[str, Any]] = {
            ep_name: (storage.load_episode_metadata(project_name, ep_name) or {})
            for ep_name in episodes
        }
        candidate_dirs = self._get_project_directories(
            project_name, proj_meta, episodes, episode_metadata=episode_metadata
        )

        # Scan each candidate directory once with os.scandir (zero stat() calls here)
        all_disk_files: List[Path] = []
        seen_paths: Set[str] = set()
        failed_dirs: Set[Path] = set()
        dir_files: Dict[str, List[Path]] = {}
        scandir_entries: Dict[str, Any] = {}
        size_cache: Dict[str, Optional[int]] = {}
        dir_reachable_cache: Dict[str, bool] = {}

        for d in candidate_dirs:
            d_key = str(d).lower()
            files_in_dir: List[Path] = []
            try:
                with os.scandir(d) as it:
                    for entry in it:
                        try:
                            if not entry.is_file():
                                continue
                            item = Path(entry.path)
                            p_key = _path_key(item)
                            raw_key = str(item).lower()
                            scandir_entries[p_key] = entry
                            if raw_key != p_key:
                                scandir_entries[raw_key] = entry
                            files_in_dir.append(item)
                            if p_key not in seen_paths:
                                seen_paths.add(p_key)
                                all_disk_files.append(item)
                        except OSError:
                            continue
                dir_files[d_key] = files_in_dir
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as e:
                logger.warning(f"Error listing files in {d}: {e}")
                failed_dirs.add(d)
            except Exception as e:
                logger.debug(f"Error listing files in {d}: {e}")

        # 0. Automatically reconcile and rename subtitles to match current video file stems
        renamed_count = 0
        mismatched: List[Dict[str, str]] = []
        renamed_files: List[Dict[str, str]] = []
        try:
            rename_res = self.rename_subtitles_to_match_media(
                project_name,
                apply=auto_rename_matching_media,
                proj_meta=proj_meta,
                episodes=episodes,
                episode_metadata=episode_metadata,
                candidate_dirs=candidate_dirs,
                dir_files=dir_files,
            )
            renamed_count = rename_res.get("renamed_count", 0)
            renamed_files = rename_res.get("renamed_files") or []
            if not auto_rename_matching_media:
                mismatched = rename_res.get("mismatched", [])
        except Exception as ren_e:
            logger.debug(f"Error checking subtitle names for {project_name}: {ren_e}")

        # Update in-memory file snapshot and caches in place when renames occurred
        if renamed_files:
            moved_paths: Dict[str, Path] = {}
            for r in renamed_files:
                old_p = Path(r["old_path"])
                new_p = Path(r["path"])
                moved_paths[str(old_p).lower()] = new_p
                moved_paths[_path_key(old_p)] = new_p

            updated_all: List[Path] = []
            seen_paths.clear()
            for f in all_disk_files:
                new_f = moved_paths.get(_path_key(f)) or moved_paths.get(str(f).lower()) or f
                new_k = _path_key(new_f)
                if new_k not in seen_paths:
                    seen_paths.add(new_k)
                    updated_all.append(new_f)
            all_disk_files = updated_all

            for r in renamed_files:
                old_p = Path(r["old_path"])
                new_p = Path(r["path"])
                old_k = str(old_p).lower()
                old_ck = _path_key(old_p)
                new_k = str(new_p).lower()
                new_ck = _path_key(new_p)
                scandir_entries.pop(old_k, None)
                scandir_entries.pop(old_ck, None)
                cached_size = size_cache.pop(old_k, None)
                cached_clean_size = size_cache.pop(old_ck, None)
                size_val = cached_size if cached_size is not None else cached_clean_size
                if size_val is not None:
                    size_cache[new_k] = size_val
                    size_cache[new_ck] = size_val

        # Pre-index all subtitle files once (without calling stat()) for O(1) per-episode lookup
        subtitle_index = _SubtitleIndex(
            target_code=target_code,
            source_code=source_code,
            size_cache=size_cache,
            extract_tags_fn=self._extract_episode_tags,
            format_priority_fn=self._format_priority,
        )
        for item in all_disk_files:
            if item.suffix.lower() in SUB_EXTS:
                subtitle_index.add_file(item)

        translations_found = 0
        translations_removed = 0
        queue_completed = 0
        queue_requeued = 0
        cues_imported_total = 0
        new_episodes_added = 0
        cue_imports_mismatched: List[Dict[str, Any]] = []

        q = TranslationQueue()

        # Batch-query active translation queue rows once per project sync
        from services.agent_tasks.common import _ACTIVE as ACTIVE_QUEUE_STATUSES
        active_queue_episodes: Set[str] = set()
        try:
            with q._conn() as conn:
                placeholders = ",".join("?" * len(ACTIVE_QUEUE_STATUSES))
                rows = conn.execute(
                    f"SELECT DISTINCT episode_name FROM translation_queue "
                    f"WHERE project_name = ? AND kind = ? AND status IN ({placeholders})",
                    (project_name, KIND_TRANSLATION, *ACTIVE_QUEUE_STATUSES),
                ).fetchall()
                active_queue_episodes = {r["episode_name"] for r in rows}
        except Exception as e:
            logger.debug(f"Error querying active queue episodes for {project_name}: {e}")
            active_queue_episodes = set(episodes)

        for ep_name in episodes:
            ep_meta = episode_metadata.get(ep_name) or {}
            ep_dir = storage.episode_dir(project_name, ep_name)
            data_file = ep_dir / "data.json"
            has_data_file = False
            line_count = int(ep_meta.get("line_count") or 0)
            was_completed = bool(
                ep_meta.get("arr_has_target")
                and ep_meta.get("translated")
                and ep_meta.get("translation_status") == "completed"
            )

            existing_cues: Optional[List[Dict[str, Any]]] = None

            def _ensure_existing_cues() -> List[Dict[str, Any]]:
                nonlocal existing_cues
                if existing_cues is None:
                    if not has_data_file:
                        existing_cues = []
                    else:
                        existing_cues = storage.load_episode_data(project_name, ep_name) or []
                return existing_cues

            meta_changed = False

            # Check if arr_media_path is stale or missing on disk, and re-resolve it
            if ep_meta.get("arr_media_path"):
                p_media = Path(ep_meta["arr_media_path"])
                if _path_key(p_media) not in seen_paths and not p_media.exists():
                    resolved_media = resolve_cross_share_media(
                        ep_meta["arr_media_path"],
                        episode_name=ep_name,
                        metadata=ep_meta,
                        global_config=gc,
                        project_name=project_name,
                    )
                    if resolved_media and str(resolved_media) != ep_meta.get("arr_media_path"):
                        ep_meta["arr_media_path"] = str(resolved_media)
                        meta_changed = True

            ep_local_entries: List[_SubtitleEntry] = []
            try:
                with os.scandir(ep_dir) as ep_it:
                    for entry in ep_it:
                        try:
                            if not entry.is_file():
                                continue
                        except OSError:
                            continue
                        if entry.name == "data.json":
                            has_data_file = True
                            continue
                        f = Path(entry.path)
                        if f.suffix.lower() not in SUB_EXTS:
                            continue
                        p_key = _path_key(f)
                        if p_key in seen_paths:
                            continue
                        scandir_entries[p_key] = entry
                        local_entry = subtitle_index.make_local_entry(f)
                        if local_entry is not None:
                            ep_local_entries.append(local_entry)
            except (FileNotFoundError, NotADirectoryError, OSError):
                pass

            # Discover Subtitles on Disk
            source_sub = self._find_matching_source_sub(
                ep_name,
                ep_meta,
                all_disk_files,
                target_code=target_code,
                source_code=source_code,
                subtitle_index=subtitle_index,
                extra_entries=ep_local_entries,
                size_cache=size_cache,
                scandir_entries=scandir_entries,
            )
            target_sub = self._find_matching_target_sub(
                ep_name,
                ep_meta,
                all_disk_files,
                target_code,
                subtitle_index=subtitle_index,
                extra_entries=ep_local_entries,
                size_cache=size_cache,
                scandir_entries=scandir_entries,
            )

            # Only a folder we can actually see and list without OSError can prove a
            # subtitle was deleted; an unreachable or failing share must never clear metadata.
            expected_dir = next((Path(p).parent for p in (ep_meta.get("arr_target_path"), ep_meta.get("arr_media_path")) if p), None)
            if expected_dir is not None:
                expected_dir_key = _path_key(expected_dir)
                if expected_dir_key not in dir_reachable_cache:
                    dir_reachable_cache[expected_dir_key] = self._dir_reachable(expected_dir)
                folder_visible = dir_reachable_cache[expected_dir_key]
            else:
                folder_visible = False
            dir_healthy = folder_visible and (expected_dir not in failed_dirs)

            has_source_sub_file = bool(source_sub and self._is_nonempty_file(source_sub, size_cache, scandir_entries))
            has_target_sub_file = bool(target_sub and self._is_nonempty_file(target_sub, size_cache, scandir_entries))
            target_unchanged = has_target_sub_file and (ep_meta.get("arr_target_path") == str(target_sub))

            # 1. Source Subtitle Handling
            if has_source_sub_file:
                new_src = str(source_sub)
                if ep_meta.get("arr_sub_path") != new_src or not ep_meta.get("has_source_sub"):
                    ep_meta["arr_sub_path"] = new_src
                    ep_meta["has_source_sub"] = True
                    meta_changed = True

                # If episode has no stored cues, import source subtitle properly
                if import_cues and not (line_count > 0 and has_data_file):
                    if not _ensure_existing_cues():
                        try:
                            src_content = decode_subtitle_bytes(source_sub.read_bytes())
                            tgt_content = None
                            if has_target_sub_file:
                                tgt_content = decode_subtitle_bytes(target_sub.read_bytes())
                            import_and_clean_srt(
                                project_name,
                                ep_name,
                                src_content,
                                filename=source_sub.name,
                                target_srt_content=tgt_content,
                                extra_metadata={
                                    "arr_sub_path": str(source_sub),
                                    "has_source_sub": True,
                                }
                            )
                            existing_cues = storage.load_episode_data(project_name, episode_name=ep_name) or []
                            has_data_file = bool(existing_cues) or data_file.is_file()
                            line_count = len(existing_cues)
                            if existing_cues and not ep_meta.get("line_count"):
                                ep_meta["line_count"] = line_count
                            cues_imported_total += line_count
                            meta_changed = True
                        except Exception as e:
                            logger.warning(f"Failed to import source sub {source_sub}: {e}")
            else:
                if dir_healthy and ep_meta.get("arr_sub_path"):
                    p = Path(ep_meta["arr_sub_path"])
                    if self._get_file_size(p, size_cache, scandir_entries) is None:
                        ep_meta["arr_sub_path"] = None
                        ep_meta["has_source_sub"] = False
                        meta_changed = True

            # 2. Target Subtitle Handling
            if has_target_sub_file:
                new_tgt = str(target_sub)
                if not was_completed or ep_meta.get("arr_target_path") != new_tgt:
                    ep_meta["arr_has_target"] = True
                    ep_meta["arr_target_path"] = new_tgt
                    ep_meta["translated"] = True
                    ep_meta["translation_status"] = "completed"
                    meta_changed = True
                    if not was_completed:
                        translations_found += 1

                # Ingest cues if missing
                if import_cues:
                    if existing_cues is None and was_completed and target_unchanged and line_count > 0 and has_data_file:
                        has_translations = True
                    else:
                        cues_for_check = _ensure_existing_cues()
                        has_translations = bool(cues_for_check) and any(
                            (c.get("translated") or (c.get("translations") and c.get("translations").get(target_code)))
                            for c in cues_for_check if isinstance(c, dict)
                        )
                    if not has_translations:
                        cue_report: Dict[str, Any] = {}
                        c_count = self._import_cues_from_file(
                            project_name,
                            ep_name,
                            target_sub,
                            target_code,
                            report=cue_report,
                            existing_cues=_ensure_existing_cues(),
                        )
                        cues_imported_total += c_count
                        if c_count > 0 and not ep_meta.get("line_count"):
                            ep_meta["line_count"] = c_count
                            meta_changed = True
                        if cue_report:
                            cue_imports_mismatched.append(cue_report)

                if meta_changed:
                    storage.save_episode_metadata(project_name, ep_name, ep_meta, update_stats=False)

                # Complete queue items the file satisfies (explicit agent/user requests
                # such as gap-filling are left alone — a file existing isn't their goal).
                if ep_name in active_queue_episodes:
                    queue_completed += agent_task_service.mark_task_completed(project_name, ep_name)

            else:
                # Target DOES NOT exist on disk
                was_marked_translated = bool(
                    ep_meta.get("arr_has_target")
                    or ep_meta.get("arr_target_path")
                    or ep_meta.get("translated")
                    or ep_meta.get("translation_status") == "completed"
                )

                if was_marked_translated and dir_healthy and not q.has_pending_export_retry(project_name, ep_name):
                    logger.info(f"Target subtitle for {project_name} - {ep_name} was removed from disk.")
                    ep_meta["arr_has_target"] = False
                    ep_meta["arr_target_path"] = None

                    storage.save_episode_metadata(project_name, ep_name, ep_meta, update_stats=False)
                    translations_removed += 1

                    # Re-queue in translation queue if requested
                    if re_queue_removed:
                        row = None
                        with q._conn() as conn:
                            row = conn.execute("""
                                SELECT id, status FROM translation_queue
                                WHERE project_name = ? AND episode_name = ? AND kind = ?
                            """, (project_name, ep_name, KIND_TRANSLATION)).fetchone()

                            if row:
                                conn.execute("""
                                    UPDATE translation_queue
                                    SET status = 'pending', completed_at = NULL, last_error = NULL
                                    WHERE id = ?
                                """, (row["id"],))
                                conn.commit()

                        if row:
                            queue_requeued += 1
                        else:
                            from services.queue_service import enqueue_translation
                            enqueue_translation(project_name, ep_name, priority=PRIORITY_SYNC)
                            queue_requeued += 1
                elif meta_changed:
                    storage.save_episode_metadata(project_name, ep_name, ep_meta, update_stats=False)

        # 3. Discover untracked episodes on disk. All of an episode's files are looked at together: the video and
        # its source-language subtitle are both recorded whichever the folder lists first (a Linux listing put the
        # .mkv first and lost the .en.srt; Windows' put the .srt first and lost the video), and a subtitle already
        # in the target language is not taken for the source.
        if auto_add_new_episodes:
            existing_ep_set = set(episodes)
            untracked: Dict[str, List[Path]] = {}
            for f in sorted(all_disk_files, key=lambda p: p.name.lower()):
                if f.suffix.lower() in VIDEO_EXTS or f.suffix.lower() in SUB_EXTS:
                    tag = self._extract_episode_tag(f.name)
                    if tag and tag not in existing_ep_set:
                        untracked.setdefault(tag, []).append(f)
            for tag, files in untracked.items():
                video = next((f for f in files if f.suffix.lower() in VIDEO_EXTS), None)
                source = self._find_matching_source_sub(
                    tag, {"arr_media_path": str(video) if video else None}, files,
                    target_code=target_code, source_code=source_code,
                    size_cache=size_cache, scandir_entries=scandir_entries,
                )
                if video is None and source is None:
                    continue   # only target-language subtitles: nothing to translate from, nothing to add
                storage.create_project(project_name, {"target_language": target_lang})
                new_meta = {
                    "episode_name": tag,
                    "original_filename": (source or video).name,
                    "arr_media_path": str(video) if video else None,
                    "arr_sub_path": str(source) if source else None,
                    "has_source_sub": source is not None,
                    "arr_has_target": False,
                    "translated": False,
                    "translation_status": "untranslated",
                }
                storage.save_episode_metadata(project_name, tag, new_meta, update_stats=False)
                existing_ep_set.add(tag)
                new_episodes_added += 1

        # Re-index project and refresh stats
        try:
            from utils.storage_modules.stats_and_index import update_project_stats_on_change
            update_project_stats_on_change(project_name)
        except Exception:
            pass

        result = {
            "success": True,
            "project_name": project_name,
            "scanned_episodes": len(episodes),
            "translations_found": translations_found,
            "translations_removed": translations_removed,
            "queue_completed": queue_completed,
            "queue_requeued": queue_requeued,
            "cues_imported": cues_imported_total,
            "new_episodes_added": new_episodes_added,
            "subtitles_renamed": renamed_count,
            # Subtitles named after an old video file (reported when renaming is off).
            "subtitles_mismatched": mismatched,
            # Target files whose cue count differed from the episode's: aligned by
            # timing (or skipped when too few rows matched).
            "cue_imports_mismatched": cue_imports_mismatched,
        }

        # Broadcast sync result to UI clients
        broadcast_event("sync_completed", result)
        broadcast_event("queue_updated", {"project_name": project_name, "reason": "disk_sync"})

        logger.info(
            f"Disk sync completed for '{project_name}': {translations_found} translations found, "
            f"{translations_removed} removed, {queue_requeued} re-queued, {new_episodes_added} new eps."
        )

        return result

    def sync_all_projects_disk(self, re_queue_removed: bool = False) -> Dict[str, Any]:
        """Perform disk sync across all projects."""
        projects = storage.list_projects()
        results: Dict[str, Any] = {}
        total_found = 0
        total_removed = 0
        total_requeued = 0

        for p_name in projects:
            res = self.sync_project_disk(p_name, re_queue_removed=re_queue_removed)
            results[p_name] = res
            total_found += res.get("translations_found", 0)
            total_removed += res.get("translations_removed", 0)
            total_requeued += res.get("queue_requeued", 0)

        summary = {
            "success": True,
            "total_projects": len(projects),
            "total_translations_found": total_found,
            "total_translations_removed": total_removed,
            "total_queue_requeued": total_requeued,
            "project_results": results,
        }

        broadcast_event("sync_completed", summary)
        broadcast_event("queue_updated", {"reason": "library_disk_sync"})

        return summary


    def rename_subtitles_to_match_media(
        self,
        project_name: str,
        apply: bool = True,
        proj_meta: Optional[Dict[str, Any]] = None,
        episodes: Optional[List[str]] = None,
        episode_metadata: Optional[Dict[str, Dict[str, Any]]] = None,
        candidate_dirs: Optional[List[Path]] = None,
        dir_files: Optional[Dict[str, List[Path]]] = None,
    ) -> Dict[str, Any]:
        """Find subtitles in the project's media folders whose name no longer matches
        their video (e.g. after a Sonarr upgrade renamed "... AAC 2.0.mkv" to
        "... Opus 2.0.mkv") and, with ``apply``, rename them to the current video
        stem, keeping language/forced/SDH tags. Never overwrites an existing file.
        Episode metadata pointing at a renamed file is updated.
        """
        from utils.subtitle_naming import plan_directory, apply_plan

        if proj_meta is None:
            proj_meta = storage.load_project_metadata(project_name)
        if not proj_meta:
            return {"success": False, "error": f"Project '{project_name}' not found."}

        if episodes is None:
            episodes = storage.list_episodes(project_name)
        internal = str(storage.project_dir(project_name)).lower()
        dirs = (
            candidate_dirs
            if candidate_dirs is not None
            else self._get_project_directories(project_name, proj_meta, episodes, episode_metadata=episode_metadata)
        )
        plan: List[Dict[str, str]] = []
        for d in dirs:
            if str(d).lower().startswith(internal):
                continue
            try:
                if dir_files is not None:
                    prelisted = dir_files.get(str(d).lower())
                    if prelisted is not None:
                        plan.extend(plan_directory(d, files=prelisted))
                elif d.is_dir():
                    plan.extend(plan_directory(d))
            except OSError as e:
                logger.debug(f"Cannot inspect {d} for subtitle names: {e}")

        mismatched = [e for e in plan if e["status"] == "rename"]
        renamed: List[Dict[str, str]] = []
        errors: List[str] = []
        if apply and mismatched:
            renamed, errors = apply_plan(mismatched)
            moved = {r["old_path"].lower(): r["path"] for r in renamed}
            for ep_name in episodes:
                ep_meta = (
                    episode_metadata[ep_name]
                    if episode_metadata is not None and ep_name in episode_metadata
                    else storage.load_episode_metadata(project_name, ep_name)
                )
                if not ep_meta:
                    continue
                changed = False
                for key in ("arr_target_path", "arr_sub_path"):
                    new_path = moved.get(str(ep_meta.get(key) or "").lower())
                    if new_path:
                        ep_meta[key] = new_path
                        changed = True
                if changed:
                    storage.save_episode_metadata(project_name, ep_name, ep_meta, update_stats=False)
            for r in renamed:
                logger.info(f"Renamed subtitle to match its video: '{r['old_name']}' -> '{r['new_name']}'")

        res = {
            "success": True,
            "project_name": project_name,
            "applied": apply,
            "mismatched_count": len(mismatched),
            "mismatched": [{"old_name": Path(e["old"]).name, "new_name": Path(e["new"]).name} for e in mismatched],
            "renamed_count": len(renamed),
            "renamed_files": renamed,
            "conflicts": [Path(e["old"]).name for e in plan if e["status"] == "conflict"],
            "unmatched": [Path(e["old"]).name for e in plan if e["status"] in ("unmatched", "ambiguous")],
            "errors": errors,
        }
        if renamed:
            broadcast_event("subtitles_renamed", {k: res[k] for k in ("project_name", "renamed_count")})
        return res


disk_sync_service = DiskSyncService()

