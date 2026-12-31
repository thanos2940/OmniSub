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
import os
import re
import stat
import logging
from pathlib import Path
from typing import Dict, List, Optional, Any, Set, Tuple

from utils import storage
from utils.language_codes import to_code, matches_language, variants_for, NEUTRAL_SUBTITLE_TAGS
from utils.language_profiles import get_profile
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


_EPISODE_TAG_RE = re.compile(r"(?:S(\d{1,3}))?[._ -]?E(\d{1,4})", re.IGNORECASE)
_TRAILING_LANG_TAG_RE = re.compile(r"[._-][a-z]{2,3}$")
_EXTRA_STRIP_TAGS: Set[str] = NEUTRAL_SUBTITLE_TAGS | {"sdh", "forced"}


def _extract_normalized_stems(stem_lower: str, known_tags: Set[str]) -> Set[str]:
    """Return ``stem_lower`` and base stems with trailing language/neutral tags stripped."""
    stems: Set[str] = {stem_lower}
    cur = stem_lower
    while cur:
        stripped = None
        for sep in (".", "_", "-"):
            idx = cur.rfind(sep)
            if idx > 0:
                tail = cur[idx + 1:]
                if tail in known_tags:
                    stripped = cur[:idx]
                    break
        if stripped is None:
            m = _TRAILING_LANG_TAG_RE.search(cur)
            if m and m.start() > 0:
                stripped = cur[:m.start()]
        if not stripped or stripped == cur:
            break
        stems.add(stripped)
        cur = stripped
    return stems


class _SubtitleEntry:
    """Precomputed metadata for a single subtitle file on disk."""

    __slots__ = (
        "order_idx",
        "path",
        "name",
        "name_lower",
        "stem_lower",
        "suffix_lower",
        "fmt_prio",
        "is_target_sub",
        "has_target_variant",
        "has_source_variant",
    )

    def __init__(
        self,
        order_idx: int,
        path: Path,
        name: str,
        name_lower: str,
        stem_lower: str,
        suffix_lower: str,
        fmt_prio: int,
        is_target_sub: bool,
        has_target_variant: bool,
        has_source_variant: bool,
    ) -> None:
        self.order_idx = order_idx
        self.path = path
        self.name = name
        self.name_lower = name_lower
        self.stem_lower = stem_lower
        self.suffix_lower = suffix_lower
        self.fmt_prio = fmt_prio
        self.is_target_sub = is_target_sub
        self.has_target_variant = has_target_variant
        self.has_source_variant = has_source_variant


class _SubtitleBucket:
    """Indexed subtitle entries for either target or source matching."""

    __slots__ = ("all_entries", "by_stem", "by_tag", "untagged")

    def __init__(self) -> None:
        self.all_entries: List[_SubtitleEntry] = []
        self.by_stem: Dict[str, List[_SubtitleEntry]] = {}
        self.by_tag: Dict[str, List[_SubtitleEntry]] = {}
        self.untagged: List[_SubtitleEntry] = []

    def add(self, entry: _SubtitleEntry, stems: Set[str], tags: Set[str]) -> None:
        self.all_entries.append(entry)
        for s in stems:
            self.by_stem.setdefault(s, []).append(entry)
        if tags:
            for t in tags:
                self.by_tag.setdefault(t, []).append(entry)
        else:
            self.untagged.append(entry)


def _target_file_tags(target_code: str) -> Set[str]:
    """File tags of a project's target language: a regional code also accepts the base tags exports write."""
    return variants_for(target_code) | variants_for(target_code.split("-")[0])


class _SubtitleIndex:
    """Per-sync pre-indexed subtitle lookup table partitioned into target and source buckets."""

    __slots__ = ("target_code", "source_code", "total_entries", "target", "source")

    def __init__(self, target_code: str, source_code: str, total_entries: int) -> None:
        self.target_code = target_code
        self.source_code = source_code
        self.total_entries = total_entries
        self.target = _SubtitleBucket()
        self.source = _SubtitleBucket()


def _split_parent_and_name(path_str: str) -> Tuple[str, str]:
    """Split a POSIX or Windows/UNC file path into (parent, filename) without filesystem syscalls."""
    if not path_str:
        return "", ""
    idx = max(path_str.rfind("/"), path_str.rfind("\\"))
    if idx < 0:
        return "", path_str
    if idx == 0:
        return path_str[:1], path_str[1:]
    if idx == 2 and len(path_str) > 2 and path_str[1] == ":":
        return path_str[:3], path_str[3:]
    return path_str[:idx], path_str[idx + 1:]


def _may_be_link(entry: os.DirEntry) -> bool:
    """Whether a folder may lead outside its parent. A Windows junction does not count as a symlink, but is a reparse
    point like one; the directory listing already holds the attributes, so asking costs no disk access."""
    if entry.is_symlink():
        return True
    if os.name != "nt":
        return False
    try:
        attributes = entry.stat(follow_symlinks=False).st_file_attributes
    except (OSError, AttributeError):
        return True
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


class DiskSyncService:
    """Synchronizes Omnisub project status with actual files on disk."""

    def _get_project_directories(
        self,
        project_name: str,
        proj_meta: Dict[str, Any],
        episodes: List[str],
        episode_metadata: Optional[Dict[str, Dict[str, Any]]] = None,
        resolver: Optional[Any] = None,
        global_config: Optional[Dict[str, Any]] = None,
        cross_share_cache: Optional[Dict[Tuple[str, str], Optional[Path]]] = None,
        dir_listing_cache: Optional[Dict[str, Any]] = None,
        resolved_parent_cache: Optional[Dict[str, str]] = None,
    ) -> List[Path]:
        """Find all candidate disk directories where media or subtitle files might reside."""
        seen_dirs: Set[str] = set()
        result_dirs: List[Path] = []
        parent_exists_cache: Dict[str, bool] = {}
        if resolved_parent_cache is None:
            resolved_parent_cache = {}
        if dir_listing_cache is None:
            dir_listing_cache = {}

        def add_dir(d_path: Path, *, known_exists: bool = False):
            normalized = str(d_path).lower()
            if normalized not in seen_dirs:
                seen_dirs.add(normalized)
                result_dirs.append(d_path)
            if known_exists:
                parent_exists_cache[normalized] = True
                clean_norm = str(_clean_path(d_path)).lower()
                if clean_norm != normalized:
                    parent_exists_cache[clean_norm] = True

        from integrations.path_resolver import PathResolver
        from services.translation.export_formatter import resolve_cross_share_media
        gc = global_config if global_config is not None else storage.load_global_config()
        if resolver is None:
            resolver = PathResolver(gc.get("arr_path_mappings", []))

        # 1. Project-level path metadata
        from utils.media_roots import strict_media_roots
        from utils.paths import get_allowed_project_roots, resolve_contained_dir
        strict = strict_media_roots(gc)
        allowed_roots = get_allowed_project_roots(global_config=gc) if strict else []
        for key in ("path", "media_path", "root_folder_path", "arr_path", "series_path", "folder"):
            p_val = proj_meta.get(key)
            if p_val:
                try:
                    resolved_p_val = resolver.resolve(p_val)
                    p = Path(resolved_p_val) if resolved_p_val else Path(p_val)
                    if strict and key != "arr_path":
                        contained = resolve_contained_dir(p, allowed_roots=allowed_roots)
                        if contained is None:
                            logger.warning(
                                f"Skipping uncontained fallback project {key} directory {p_val!r} for {project_name}"
                            )
                            continue
                        p = contained
                    if p.is_dir():
                        add_dir(p, known_exists=True)
                        # Look for season and media subdirectories
                        with os.scandir(p) as it:
                            for sub_entry in it:
                                if not sub_entry.is_dir() or sub_entry.name.startswith(".") or sub_entry.name in ("__pycache__", "node_modules"):
                                    continue
                                sub = Path(sub_entry.path)
                                if strict and key != "arr_path" and _may_be_link(sub_entry):
                                    contained_sub = resolve_contained_dir(sub, allowed_roots=allowed_roots)
                                    if contained_sub is None:
                                        continue
                                    sub = contained_sub
                                if SEASON_DIR_PATTERN.search(sub_entry.name) or re.search(r"season\s*\d+|specials", sub_entry.name, re.IGNORECASE):
                                    add_dir(sub, known_exists=True)
                                    with os.scandir(sub) as it2:
                                        for sub2_entry in it2:
                                            if sub2_entry.is_dir() and not sub2_entry.name.startswith("."):
                                                sub2 = Path(sub2_entry.path)
                                                if strict and key != "arr_path" and _may_be_link(sub2_entry):
                                                    contained_sub2 = resolve_contained_dir(sub2, allowed_roots=allowed_roots)
                                                    if contained_sub2 is None:
                                                        continue
                                                    sub2 = contained_sub2
                                                add_dir(sub2, known_exists=True)
                                else:
                                    add_dir(sub, known_exists=True)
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
                        raw_parent, _ = _split_parent_and_name(val)
                        if raw_parent:
                            raw_parent_key = raw_parent.lower()
                            if parent_exists_cache.get(raw_parent_key) is True:
                                add_dir(Path(raw_parent))
                                continue
                            if raw_parent_key in resolved_parent_cache:
                                resolved_parent = resolved_parent_cache[raw_parent_key]
                            else:
                                resolved_parent = resolver.resolve(raw_parent) or raw_parent
                                resolved_parent_cache[raw_parent_key] = resolved_parent
                            p_parent = Path(resolved_parent)
                        else:
                            resolved_val = resolver.resolve(val)
                            p_parent = (Path(resolved_val) if resolved_val else Path(val)).parent

                        parent_key = str(p_parent).lower()
                        clean_parent_key = str(_clean_path(p_parent)).lower()
                        if parent_key in parent_exists_cache:
                            parent_exists = parent_exists_cache[parent_key]
                        elif clean_parent_key in parent_exists_cache:
                            parent_exists = parent_exists_cache[clean_parent_key]
                        else:
                            parent_exists = p_parent.exists()
                            parent_exists_cache[parent_key] = parent_exists
                            if clean_parent_key != parent_key:
                                parent_exists_cache[clean_parent_key] = parent_exists

                        if not parent_exists and path_key == "arr_media_path":
                            cache_key = (ep_name, val)
                            if cross_share_cache is not None and cache_key in cross_share_cache:
                                re_resolved = cross_share_cache[cache_key]
                            else:
                                # Pass a shallow copy when cross_share_cache is active so sync_project_disk
                                # still observes the path change and persists metadata with meta_changed=True.
                                meta_arg = dict(ep_meta) if cross_share_cache is not None else ep_meta
                                re_resolved = resolve_cross_share_media(
                                    val,
                                    episode_name=ep_name,
                                    metadata=meta_arg,
                                    global_config=gc,
                                    project_name=project_name,
                                    resolver=resolver,
                                    proj_meta=proj_meta,
                                    dir_listing_cache=dir_listing_cache,
                                )
                                if cross_share_cache is not None:
                                    cross_share_cache[cache_key] = re_resolved
                            if re_resolved:
                                p_parent = re_resolved.parent
                                add_dir(p_parent, known_exists=True)
                                continue
                        add_dir(p_parent, known_exists=parent_exists)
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
    def _is_nonempty_file(
        p: Path,
        size_cache: Optional[Dict[str, int]] = None,
        scandir_entries: Optional[Dict[str, Any]] = None,
        dir_files: Optional[Dict[str, List[Path]]] = None,
        dir_reachable_cache: Optional[Dict[str, bool]] = None,
    ) -> bool:
        """Return True if ``p`` is an existing file with ``st_size > 0``, reusing per-sync caches."""
        key = str(_clean_path(p)).lower()
        if size_cache is not None and key in size_cache:
            return size_cache[key] > 0
        raw_key = str(p).lower()
        if size_cache is not None and raw_key in size_cache:
            return size_cache[raw_key] > 0

        size = -1
        entry = None
        if scandir_entries is not None:
            entry = scandir_entries.get(key) or scandir_entries.get(raw_key)
        try:
            if entry is not None:
                size = entry.stat().st_size
            else:
                skip_stat = False
                if scandir_entries is not None and dir_reachable_cache is not None:
                    p_parent = p.parent
                    pp_key = str(p_parent).lower()
                    pp_clean_key = str(_clean_path(p_parent)).lower()
                    if dir_files is not None and (pp_key in dir_files or pp_clean_key in dir_files):
                        parent_ok = True
                    elif pp_key in dir_reachable_cache:
                        parent_ok = dir_reachable_cache[pp_key]
                    elif pp_clean_key in dir_reachable_cache:
                        parent_ok = dir_reachable_cache[pp_clean_key]
                    else:
                        parent_ok = DiskSyncService._dir_reachable(p_parent)
                        dir_reachable_cache[pp_key] = parent_ok
                        if pp_clean_key != pp_key:
                            dir_reachable_cache[pp_clean_key] = parent_ok
                    if not parent_ok:
                        skip_stat = True
                if not skip_stat and p.is_file():
                    size = p.stat().st_size
        except Exception:
            size = -1

        if size_cache is not None:
            size_cache[key] = size
            if raw_key != key:
                size_cache[raw_key] = size
        return size > 0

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

    def _format_priority(self, suffix: str) -> int:
        """Format priority: .ass is richest (0), .ssa (1), .srt (2)."""
        s = suffix.lower()
        if s == ".ass":
            return 0
        if s == ".ssa":
            return 1
        return 2

    def _make_subtitle_entry(
        self,
        order_idx: int,
        path: Path,
        target_variants: Set[str],
        source_variants: Set[str],
    ) -> Optional[_SubtitleEntry]:
        """Build a precomputed ``_SubtitleEntry`` for ``path`` if it has a subtitle suffix."""
        suffix_lower = path.suffix.lower()
        if suffix_lower not in SUB_EXTS:
            return None

        name = path.name
        name_lower = name.lower()
        stem_lower = path.stem.lower()
        fmt_prio = self._format_priority(suffix_lower)

        is_target_sub = any(
            f".{v}." in name_lower
            or f"_{v}." in name_lower
            or f"-{v}." in name_lower
            or name_lower.endswith(f".{v}{suffix_lower}")
            for v in target_variants
        )
        has_target_variant = is_target_sub or any(
            stem_lower.endswith(f".{v}") or stem_lower.endswith(f"_{v}")
            for v in target_variants
        )
        has_source_variant = any(
            f".{v}." in name_lower
            or f"_{v}." in name_lower
            or f"-{v}." in name_lower
            or name_lower.endswith(f".{v}{suffix_lower}")
            or stem_lower.endswith(f".{v}")
            or stem_lower.endswith(f"_{v}")
            for v in source_variants
        )
        return _SubtitleEntry(
            order_idx=order_idx,
            path=path,
            name=name,
            name_lower=name_lower,
            stem_lower=stem_lower,
            suffix_lower=suffix_lower,
            fmt_prio=fmt_prio,
            is_target_sub=is_target_sub,
            has_target_variant=has_target_variant,
            has_source_variant=has_source_variant,
        )

    def _build_subtitle_index(
        self,
        all_disk_files: List[Path],
        target_code: str,
        source_code: str = "en",
    ) -> _SubtitleIndex:
        """Index subtitle files once per project sync for near-linear per-episode matching."""
        target_variants = _target_file_tags(target_code)
        source_variants = variants_for(source_code)
        known_tags = target_variants | source_variants | _EXTRA_STRIP_TAGS

        index = _SubtitleIndex(
            target_code=target_code,
            source_code=source_code,
            total_entries=len(all_disk_files),
        )

        for order_idx, f in enumerate(all_disk_files):
            entry = self._make_subtitle_entry(order_idx, f, target_variants, source_variants)
            if entry is None:
                continue

            in_target = entry.has_target_variant or target_code == "en"
            in_source = not entry.is_target_sub
            if not in_target and not in_source:
                continue

            stems = _extract_normalized_stems(entry.stem_lower, known_tags)
            tags: Set[str] = set()
            for m in _EPISODE_TAG_RE.finditer(entry.name_lower):
                s_val = m.group(1)
                e_val = int(m.group(2))
                tags.add(f"e{e_val:02d}")
                if s_val:
                    tags.add(f"s{int(s_val):02d}e{e_val:02d}")

            if in_target:
                index.target.add(entry, stems, tags)
            if in_source:
                index.source.add(entry, stems, tags)

        return index

    def _gather_indexed_candidates(
        self,
        bucket: _SubtitleBucket,
        media_stem: Optional[str],
        ep_tag: Optional[str],
        ep_name_lower: str,
        extra_entries: Optional[List[_SubtitleEntry]] = None,
    ) -> Tuple[List[_SubtitleEntry], Set[int]]:
        """Collect deduplicated candidate entries from ``bucket`` and ``extra_entries``."""
        seen_orders: Set[int] = set()
        gathered: List[_SubtitleEntry] = []

        def _add_all(entries: List[_SubtitleEntry]) -> None:
            for e in entries:
                if e.order_idx not in seen_orders:
                    seen_orders.add(e.order_idx)
                    gathered.append(e)

        if media_stem:
            if media_stem in bucket.by_stem:
                _add_all(bucket.by_stem[media_stem])
            if not ep_tag:
                media_tag = self._extract_episode_tag(media_stem)
                if media_tag:
                    media_tag_lower = media_tag.lower()
                    if media_tag_lower in bucket.by_tag:
                        _add_all(bucket.by_tag[media_tag_lower])
        if ep_name_lower in bucket.by_stem:
            _add_all(bucket.by_stem[ep_name_lower])
        if ep_tag:
            ep_tag_lower = ep_tag.lower()
            if ep_tag_lower in bucket.by_tag:
                _add_all(bucket.by_tag[ep_tag_lower])
        if bucket.untagged:
            _add_all(bucket.untagged)
        if extra_entries:
            _add_all(extra_entries)

        gathered.sort(key=lambda e: e.order_idx)
        return gathered, seen_orders

    def _find_matching_target_sub(
        self,
        ep_name: str,
        ep_meta: Dict[str, Any],
        candidate_files: List[Path],
        target_code: str,
        size_cache: Optional[Dict[str, int]] = None,
        scandir_entries: Optional[Dict[str, Any]] = None,
        subtitle_index: Optional[_SubtitleIndex] = None,
        extra_files: Optional[List[Path]] = None,
        dir_files: Optional[Dict[str, List[Path]]] = None,
        dir_reachable_cache: Optional[Dict[str, bool]] = None,
    ) -> Optional[Path]:
        """Find a target language subtitle file matching this episode."""
        target_variants = _target_file_tags(target_code)

        # Normalize episode name tag (e.g. S01E02)
        ep_tag = self._extract_episode_tag(ep_name)
        ep_tag_lower = ep_tag.lower() if ep_tag else None
        ep_name_lower = ep_name.lower()

        # Candidate stem to match against
        media_path = ep_meta.get("arr_media_path")
        media_stem = Path(media_path).stem if media_path else None
        if media_stem:
            media_stem = re.sub(r'\.[a-z]{2,3}$', '', media_stem, flags=re.IGNORECASE).lower()

        matched_files: List[Tuple[int, int, Path]] = []  # (score, order_idx, path)

        if subtitle_index is not None and subtitle_index.target_code == target_code:
            source_variants = variants_for(subtitle_index.source_code)
            extra_entries: Optional[List[_SubtitleEntry]] = None
            if extra_files:
                extra_entries = []
                base_idx = subtitle_index.total_entries
                for offset, ef in enumerate(extra_files):
                    entry = self._make_subtitle_entry(base_idx + offset, ef, target_variants, source_variants)
                    if entry is not None:
                        extra_entries.append(entry)

            candidates, seen_orders = self._gather_indexed_candidates(
                subtitle_index.target,
                media_stem=media_stem,
                ep_tag=ep_tag,
                ep_name_lower=ep_name_lower,
                extra_entries=extra_entries,
            )

            def _score_target_entries(entries: List[_SubtitleEntry]) -> None:
                for entry in entries:
                    has_lang = entry.has_target_variant or bool(
                        media_stem and matches_language(entry.name, media_stem, target_code)
                    )
                    if not has_lang:
                        continue

                    score: Optional[int] = None
                    if media_stem and media_stem in entry.stem_lower:
                        score = 0 + entry.fmt_prio
                    elif ep_tag_lower and ep_tag_lower in entry.name_lower:
                        score = 10 + entry.fmt_prio
                    elif ep_name_lower in entry.name_lower:
                        score = 20 + entry.fmt_prio

                    if score is None:
                        continue

                    if not self._is_nonempty_file(entry.path, size_cache, scandir_entries, dir_files, dir_reachable_cache):
                        continue

                    matched_files.append((score, entry.order_idx, entry.path))

            _score_target_entries(candidates)
            if ep_tag is None and not matched_files:
                remaining = [e for e in subtitle_index.target.all_entries if e.order_idx not in seen_orders]
                _score_target_entries(remaining)
        else:
            for order_idx, f in enumerate(candidate_files):
                if f.suffix.lower() not in SUB_EXTS:
                    continue

                f_name_lower = f.name.lower()
                f_stem = f.stem.lower()

                # Check if file has target language variant tag
                is_media_lang = bool(media_stem and matches_language(f.name, media_stem, target_code))
                has_lang = is_media_lang or any(
                    f".{v}." in f_name_lower
                    or f"_{v}." in f_name_lower
                    or f"-{v}." in f_name_lower
                    or f_name_lower.endswith(f".{v}{f.suffix.lower()}")
                    or f_stem.endswith(f".{v}")
                    or f_stem.endswith(f"_{v}")
                    for v in target_variants
                )

                if not has_lang:
                    continue

                fmt_prio = self._format_priority(f.suffix)

                # Match filename before calling stat()
                score: Optional[int] = None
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

                if not self._is_nonempty_file(f, size_cache, scandir_entries, dir_files, dir_reachable_cache):
                    continue

                matched_files.append((score, order_idx, f))

        if matched_files:
            matched_files.sort(key=lambda x: (x[0], x[1]))
            best_candidate = _clean_path(matched_files[0][2])

            # If existing arr_target_path exists on disk, check if candidate has better format
            existing_tgt = ep_meta.get("arr_target_path")
            if existing_tgt:
                try:
                    p = Path(existing_tgt)
                    if self._is_nonempty_file(p, size_cache, scandir_entries, dir_files, dir_reachable_cache):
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
                if p_has_lang and self._is_nonempty_file(p, size_cache, scandir_entries, dir_files, dir_reachable_cache):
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
        size_cache: Optional[Dict[str, int]] = None,
        scandir_entries: Optional[Dict[str, Any]] = None,
        subtitle_index: Optional[_SubtitleIndex] = None,
        extra_files: Optional[List[Path]] = None,
        dir_files: Optional[Dict[str, List[Path]]] = None,
        dir_reachable_cache: Optional[Dict[str, bool]] = None,
    ) -> Optional[Path]:
        """Find a source language subtitle file matching this episode."""
        source_variants = variants_for(source_code)
        target_variants = _target_file_tags(target_code)

        ep_tag = self._extract_episode_tag(ep_name)
        ep_tag_lower = ep_tag.lower() if ep_tag else None
        ep_name_lower = ep_name.lower()
        media_path = ep_meta.get("arr_media_path")
        media_stem = Path(media_path).stem if media_path else None
        if media_stem:
            media_stem = re.sub(r'\.[a-z]{2,3}$', '', media_stem, flags=re.IGNORECASE).lower()

        matched_files: List[Tuple[int, int, Path]] = []

        if (
            subtitle_index is not None
            and subtitle_index.target_code == target_code
            and subtitle_index.source_code == source_code
        ):
            extra_entries: Optional[List[_SubtitleEntry]] = None
            if extra_files:
                extra_entries = []
                base_idx = subtitle_index.total_entries
                for offset, ef in enumerate(extra_files):
                    entry = self._make_subtitle_entry(base_idx + offset, ef, target_variants, source_variants)
                    if entry is not None and not entry.is_target_sub:
                        extra_entries.append(entry)

            candidates, seen_orders = self._gather_indexed_candidates(
                subtitle_index.source,
                media_stem=media_stem,
                ep_tag=ep_tag,
                ep_name_lower=ep_name_lower,
                extra_entries=extra_entries,
            )

            def _score_source_entries(entries: List[_SubtitleEntry]) -> None:
                for entry in entries:
                    if entry.is_target_sub:
                        continue

                    has_lang = entry.has_source_variant or bool(
                        media_stem and matches_language(entry.name, media_stem, source_code)
                    )
                    if not has_lang:
                        if media_stem and entry.stem_lower == media_stem:
                            has_lang = True
                        elif ep_tag_lower and (ep_tag_lower == entry.stem_lower or ep_tag_lower in entry.name_lower):
                            has_lang = True

                    if not has_lang:
                        continue

                    score: Optional[int] = None
                    if media_stem and media_stem in entry.stem_lower:
                        score = 0 + entry.fmt_prio
                    elif ep_tag_lower and ep_tag_lower in entry.name_lower:
                        score = 10 + entry.fmt_prio
                    elif ep_name_lower in entry.name_lower:
                        score = 20 + entry.fmt_prio

                    if score is None:
                        continue

                    if not self._is_nonempty_file(entry.path, size_cache, scandir_entries, dir_files, dir_reachable_cache):
                        continue

                    matched_files.append((score, entry.order_idx, entry.path))

            _score_source_entries(candidates)
            if ep_tag is None and not matched_files:
                remaining = [e for e in subtitle_index.source.all_entries if e.order_idx not in seen_orders]
                _score_source_entries(remaining)
        else:
            for order_idx, f in enumerate(candidate_files):
                if f.suffix.lower() not in SUB_EXTS:
                    continue

                f_name_lower = f.name.lower()
                f_stem = f.stem.lower()

                # Reject target subtitles
                is_target_sub = any(
                    f".{v}." in f_name_lower
                    or f"_{v}." in f_name_lower
                    or f"-{v}." in f_name_lower
                    or f_name_lower.endswith(f".{v}{f.suffix.lower()}")
                    for v in target_variants
                )
                if is_target_sub:
                    continue

                is_media_lang = bool(media_stem and matches_language(f.name, media_stem, source_code))
                has_lang = is_media_lang or any(
                    f".{v}." in f_name_lower
                    or f"_{v}." in f_name_lower
                    or f"-{v}." in f_name_lower
                    or f_name_lower.endswith(f".{v}{f.suffix.lower()}")
                    or f_stem.endswith(f".{v}")
                    or f_stem.endswith(f"_{v}")
                    for v in source_variants
                )

                # Bare subtitle without language tag matching media stem or episode tag
                if not has_lang:
                    if media_stem and f_stem == media_stem:
                        has_lang = True
                    elif ep_tag_lower and (ep_tag_lower == f_stem or ep_tag_lower in f_name_lower):
                        has_lang = True

                if not has_lang:
                    continue

                fmt_prio = self._format_priority(f.suffix)

                # Match filename before calling stat()
                score: Optional[int] = None
                if media_stem and media_stem in f_stem:
                    score = 0 + fmt_prio
                elif ep_tag_lower and ep_tag_lower in f_name_lower:
                    score = 10 + fmt_prio
                elif ep_name_lower in f_name_lower:
                    score = 20 + fmt_prio

                if score is None:
                    continue

                if not self._is_nonempty_file(f, size_cache, scandir_entries, dir_files, dir_reachable_cache):
                    continue

                matched_files.append((score, order_idx, f))

        if matched_files:
            matched_files.sort(key=lambda x: (x[0], x[1]))
            best_candidate = _clean_path(matched_files[0][2])

            existing_src = ep_meta.get("arr_sub_path")
            if existing_src:
                try:
                    p = Path(existing_src)
                    if self._is_nonempty_file(p, size_cache, scandir_entries, dir_files, dir_reachable_cache):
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
                if self._is_nonempty_file(p, size_cache, scandir_entries, dir_files, dir_reachable_cache):
                    return _clean_path(p)
            except Exception:
                pass

        return None

    def _import_cues_from_file(
        self, project_name: str, episode_name: str, sub_file: Path, target_code: str,
        report: Optional[Dict[str, Any]] = None,
        existing_cues: Optional[List[Dict[str, Any]]] = None,
        update_stats: bool = True,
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
                storage.save_episode(project_name, episode_name, existing_cues, update_stats=update_stats)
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
                    storage.save_episode(project_name, episode_name, existing_cues, update_stats=update_stats)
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
                storage.save_episode(project_name, episode_name, cues, update_stats=update_stats)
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
        resolver: Optional[Any] = None,
        global_config: Optional[Dict[str, Any]] = None,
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
        # Stored rows are keyed by the base code; files on disk may also carry the region ("pt-BR").
        target_profile = get_profile(target_lang)
        file_code = target_profile.code if target_profile and target_profile.is_variant else target_code
        source_code = "en"
        gc = global_config if global_config is not None else storage.load_global_config()
        if resolver is None:
            from integrations.path_resolver import PathResolver
            resolver = PathResolver(gc.get("arr_path_mappings", []))
        from services.translation.export_formatter import resolve_cross_share_media

        # Per-sync ephemeral caches (never persist across sync runs)
        cross_share_cache: Dict[Tuple[str, str], Optional[Path]] = {}
        dir_listing_cache: Dict[str, Any] = {}
        resolved_parent_cache: Dict[str, str] = {}
        dir_reachable_cache: Dict[str, bool] = {}

        # Pre-load episodes and metadata once, and discover candidate directories once
        episodes = storage.list_episodes(project_name)
        episode_metadata: Dict[str, Dict[str, Any]] = {
            ep_name: (storage.load_episode_metadata(project_name, ep_name) or {})
            for ep_name in episodes
        }
        candidate_dirs = self._get_project_directories(
            project_name,
            proj_meta,
            episodes,
            episode_metadata=episode_metadata,
            resolver=resolver,
            global_config=gc,
            cross_share_cache=cross_share_cache,
            dir_listing_cache=dir_listing_cache,
            resolved_parent_cache=resolved_parent_cache,
        )

        # Scan each candidate directory once with os.scandir
        all_disk_files: List[Path] = []
        seen_paths: Set[str] = set()
        failed_dirs: Set[Path] = set()
        dir_files: Dict[str, List[Path]] = {}
        scandir_entries: Dict[str, Any] = {}
        file_size_cache: Dict[str, int] = {}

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
                            p_str = str(item).lower()
                            clean_key = str(_clean_path(item)).lower()
                            scandir_entries[p_str] = entry
                            if clean_key != p_str:
                                scandir_entries[clean_key] = entry
                            files_in_dir.append(item)
                            if p_str not in seen_paths:
                                seen_paths.add(p_str)
                                all_disk_files.append(item)
                        except OSError:
                            continue
                dir_files[d_key] = files_in_dir
                d_clean_key = str(_clean_path(d)).lower()
                if d_clean_key != d_key:
                    dir_files[d_clean_key] = files_in_dir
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
                moved_paths[str(_clean_path(old_p)).lower()] = new_p

            updated_all: List[Path] = []
            seen_paths.clear()
            for f in all_disk_files:
                new_f = moved_paths.get(str(f).lower()) or moved_paths.get(str(_clean_path(f)).lower()) or f
                new_k = str(new_f).lower()
                if new_k not in seen_paths:
                    seen_paths.add(new_k)
                    updated_all.append(new_f)
            all_disk_files = updated_all

            for r in renamed_files:
                old_p = Path(r["old_path"])
                new_p = Path(r["path"])
                old_k = str(old_p).lower()
                old_ck = str(_clean_path(old_p)).lower()
                new_k = str(new_p).lower()
                new_ck = str(_clean_path(new_p)).lower()
                scandir_entries.pop(old_k, None)
                scandir_entries.pop(old_ck, None)
                cached_size = file_size_cache.pop(old_k, None)
                cached_clean_size = file_size_cache.pop(old_ck, None)
                size_val = cached_size if cached_size is not None else cached_clean_size
                if size_val is not None:
                    file_size_cache[new_k] = size_val
                    file_size_cache[new_ck] = size_val

        # Pre-index all subtitle files once for O(F + M) per-episode matching
        subtitle_index = self._build_subtitle_index(
            all_disk_files, target_code=file_code, source_code=source_code
        )

        translations_found = 0
        translations_removed = 0
        queue_completed = 0
        queue_requeued = 0
        cues_imported_total = 0
        new_episodes_added = 0
        project_mutated = renamed_count > 0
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

        pending_export_retry_episodes: Optional[Set[str]] = None
        try:
            pending_export_retry_episodes = q.get_pending_export_retry_episodes(project_name)
        except Exception as e:
            logger.debug(f"Error querying pending export retry episodes for {project_name}: {e}")
            pending_export_retry_episodes = None

        episodes_to_complete: List[str] = []
        episodes_to_requeue: List[str] = []

        for ep_name in episodes:
            ep_meta = episode_metadata.get(ep_name) or {}
            ep_dir = storage.episode_dir(project_name, ep_name)
            data_file = ep_dir / "data.json"
            has_data_file = data_file.is_file()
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
            raw_media_path = ep_meta.get("arr_media_path")
            if raw_media_path:
                p_media = Path(raw_media_path)
                raw_key = str(p_media).lower()
                clean_key = str(_clean_path(p_media)).lower()
                media_in_snapshot = (
                    raw_key in scandir_entries
                    or clean_key in scandir_entries
                    or raw_key in seen_paths
                    or clean_key in seen_paths
                )
                if not media_in_snapshot:
                    mapped_media_str: Optional[str] = None
                    raw_parent, fname = _split_parent_and_name(raw_media_path)
                    if raw_parent and raw_parent.lower() in resolved_parent_cache:
                        mapped_parent = resolved_parent_cache[raw_parent.lower()]
                        if mapped_parent and fname:
                            mapped_media_str = str(Path(mapped_parent) / fname)
                    if mapped_media_str is None:
                        mapped_media_str = resolver.resolve(raw_media_path)
                    if mapped_media_str and mapped_media_str != raw_media_path:
                        p_mapped = Path(mapped_media_str)
                        m_raw_key = str(p_mapped).lower()
                        m_clean_key = str(_clean_path(p_mapped)).lower()
                        if (
                            m_raw_key in scandir_entries
                            or m_clean_key in scandir_entries
                            or m_raw_key in seen_paths
                            or m_clean_key in seen_paths
                        ):
                            media_in_snapshot = True
                            ep_meta["arr_media_path"] = str(p_mapped)
                            meta_changed = True

                if not media_in_snapshot:
                    cache_key = (ep_name, raw_media_path)
                    if cache_key in cross_share_cache:
                        resolved_media = cross_share_cache[cache_key]
                    else:
                        p_media_parent_key = str(p_media.parent).lower()
                        p_media_parent_clean_key = str(_clean_path(p_media.parent)).lower()
                        parent_was_scanned = (
                            p_media_parent_key in dir_files
                            or p_media_parent_clean_key in dir_files
                        )
                        media_exists = False if parent_was_scanned else p_media.exists()
                        if not media_exists:
                            resolved_media = resolve_cross_share_media(
                                raw_media_path,
                                episode_name=ep_name,
                                metadata=dict(ep_meta),
                                global_config=gc,
                                project_name=project_name,
                                resolver=resolver,
                                proj_meta=proj_meta,
                                dir_listing_cache=dir_listing_cache,
                            )
                            cross_share_cache[cache_key] = resolved_media
                        else:
                            resolved_media = None
                    if resolved_media and str(resolved_media) != ep_meta.get("arr_media_path"):
                        ep_meta["arr_media_path"] = str(resolved_media)
                        meta_changed = True

            ep_extra_subs: Optional[List[Path]] = None
            if ep_dir.exists():
                ep_extra_subs = [
                    f for f in ep_dir.iterdir()
                    if f.suffix.lower() in SUB_EXTS and str(f).lower() not in seen_paths and f.is_file()
                ]

            # Discover Subtitles on Disk
            source_sub = self._find_matching_source_sub(
                ep_name, ep_meta, all_disk_files,
                target_code=file_code, source_code=source_code,
                size_cache=file_size_cache, scandir_entries=scandir_entries,
                subtitle_index=subtitle_index, extra_files=ep_extra_subs,
                dir_files=dir_files, dir_reachable_cache=dir_reachable_cache,
            )
            target_sub = self._find_matching_target_sub(
                ep_name, ep_meta, all_disk_files, file_code,
                size_cache=file_size_cache, scandir_entries=scandir_entries,
                subtitle_index=subtitle_index, extra_files=ep_extra_subs,
                dir_files=dir_files, dir_reachable_cache=dir_reachable_cache,
            )

            # Only a folder we can actually see and list without OSError can prove a
            # subtitle was deleted; an unreachable or failing share must never clear metadata.
            expected_dir = next((Path(p).parent for p in (ep_meta.get("arr_target_path"), ep_meta.get("arr_media_path")) if p), None)
            if expected_dir:
                exp_key = str(expected_dir).lower()
                exp_clean_key = str(_clean_path(expected_dir)).lower()
                if exp_key in dir_files or exp_clean_key in dir_files:
                    folder_visible = True
                elif exp_key in dir_reachable_cache:
                    folder_visible = dir_reachable_cache[exp_key]
                elif exp_clean_key in dir_reachable_cache:
                    folder_visible = dir_reachable_cache[exp_clean_key]
                else:
                    folder_visible = self._dir_reachable(expected_dir)
                    dir_reachable_cache[exp_key] = folder_visible
                    if exp_clean_key != exp_key:
                        dir_reachable_cache[exp_clean_key] = folder_visible
            else:
                folder_visible = False
            dir_healthy = folder_visible and (expected_dir not in failed_dirs)

            # 1. Source Subtitle Handling
            if source_sub and self._is_nonempty_file(source_sub, file_size_cache, scandir_entries):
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
                            if target_sub and self._is_nonempty_file(target_sub, file_size_cache, scandir_entries):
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
                                },
                                update_stats=False,
                            )
                            existing_cues = storage.load_episode_data(project_name, episode_name=ep_name) or []
                            has_data_file = bool(existing_cues) or data_file.is_file()
                            line_count = len(existing_cues)
                            cues_imported_total += len(existing_cues)
                            meta_changed = True
                            project_mutated = True
                        except Exception as e:
                            logger.warning(f"Failed to import source sub {source_sub}: {e}")
            else:
                if dir_healthy and ep_meta.get("arr_sub_path"):
                    p = Path(ep_meta["arr_sub_path"])
                    if not p.is_file():
                        ep_meta["arr_sub_path"] = None
                        ep_meta["has_source_sub"] = False
                        meta_changed = True

            # 2. Target Subtitle Handling
            if target_sub and self._is_nonempty_file(target_sub, file_size_cache, scandir_entries):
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
                    if existing_cues is None and was_completed and line_count > 0 and has_data_file:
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
                            update_stats=False,
                        )
                        cues_imported_total += c_count
                        if c_count > 0:
                            project_mutated = True
                        if cue_report:
                            cue_imports_mismatched.append(cue_report)

                if meta_changed:
                    storage.save_episode_metadata(project_name, ep_name, ep_meta, update_stats=False)
                    project_mutated = True

                # Complete queue items the file satisfies (explicit agent/user requests
                # such as gap-filling are left alone — a file existing isn't their goal).
                if ep_name in active_queue_episodes:
                    episodes_to_complete.append(ep_name)

            else:
                # Target DOES NOT exist on disk
                was_marked_translated = bool(
                    ep_meta.get("arr_has_target")
                    or ep_meta.get("arr_target_path")
                    or ep_meta.get("translated")
                    or ep_meta.get("translation_status") == "completed"
                )

                has_export_retry = (
                    ep_name.lower() in pending_export_retry_episodes
                    if pending_export_retry_episodes is not None
                    else q.has_pending_export_retry(project_name, ep_name)
                )
                if was_marked_translated and dir_healthy and not has_export_retry:
                    logger.info(f"Target subtitle for {project_name} - {ep_name} was removed from disk.")
                    ep_meta["arr_has_target"] = False
                    ep_meta["arr_target_path"] = None

                    storage.save_episode_metadata(project_name, ep_name, ep_meta, update_stats=False)
                    translations_removed += 1
                    project_mutated = True

                    # Re-queue in translation queue if requested
                    if re_queue_removed:
                        episodes_to_requeue.append(ep_name)
                elif meta_changed:
                    storage.save_episode_metadata(project_name, ep_name, ep_meta, update_stats=False)
                    project_mutated = True

        if episodes_to_complete:
            queue_completed += agent_task_service.mark_tasks_completed(project_name, episodes_to_complete)

        if episodes_to_requeue:
            unique_requeue = list(dict.fromkeys(episodes_to_requeue))
            chunk_size = 500
            existing_by_ep: Dict[str, str] = {}
            with q._conn() as conn:
                for i in range(0, len(unique_requeue), chunk_size):
                    ep_chunk = unique_requeue[i:i + chunk_size]
                    ep_placeholders = ",".join("?" * len(ep_chunk))
                    rows = conn.execute(
                        f"SELECT id, episode_name FROM translation_queue "
                        f"WHERE project_name = ? AND episode_name IN ({ep_placeholders}) AND kind = ?",
                        (project_name, *ep_chunk, KIND_TRANSLATION),
                    ).fetchall()
                    for r in rows:
                        existing_by_ep.setdefault(r["episode_name"], r["id"])

                ids_to_reset = [existing_by_ep[ep] for ep in unique_requeue if ep in existing_by_ep]
                if ids_to_reset:
                    if conn.in_transaction:
                        conn.rollback()
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        for i in range(0, len(ids_to_reset), chunk_size):
                            id_chunk = ids_to_reset[i:i + chunk_size]
                            id_placeholders = ",".join("?" * len(id_chunk))
                            conn.execute(
                                f"UPDATE translation_queue "
                                f"SET status = 'pending', completed_at = NULL, last_error = NULL "
                                f"WHERE id IN ({id_placeholders})",
                                tuple(id_chunk),
                            )
                        conn.commit()
                    except Exception:
                        if conn.in_transaction:
                            conn.rollback()
                        raise
                    queue_requeued += len(ids_to_reset)

            missing_episodes = [ep for ep in unique_requeue if ep not in existing_by_ep]
            if missing_episodes:
                from services.queue_service import enqueue_translations
                enqueue_translations(
                    [
                        {
                            "project_name": project_name,
                            "episode_name": ep,
                            "priority": PRIORITY_SYNC,
                        }
                        for ep in missing_episodes
                    ],
                    project_metadata={project_name: proj_meta},
                    queue=q,
                )
                queue_requeued += len(missing_episodes)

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
                    target_code=file_code, source_code=source_code,
                    size_cache=file_size_cache, scandir_entries=scandir_entries,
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
                project_mutated = True

        # Re-index project and refresh stats only when mutations occurred or stored counts are missing/invalid
        stored_total = proj_meta.get("arr_total_episodes")
        stored_translated = proj_meta.get("arr_translated_episodes")
        stats_missing_or_invalid = (
            not (isinstance(stored_total, int) and not isinstance(stored_total, bool))
            or not (isinstance(stored_translated, int) and not isinstance(stored_translated, bool))
        )
        if project_mutated or stats_missing_or_invalid:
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
        from integrations.path_resolver import PathResolver

        gc = storage.load_global_config()
        resolver = PathResolver(gc.get("arr_path_mappings", []))
        projects = storage.list_projects()
        results: Dict[str, Any] = {}
        total_found = 0
        total_removed = 0
        total_requeued = 0

        for p_name in projects:
            res = self.sync_project_disk(
                p_name,
                re_queue_removed=re_queue_removed,
                resolver=resolver,
                global_config=gc,
            )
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

