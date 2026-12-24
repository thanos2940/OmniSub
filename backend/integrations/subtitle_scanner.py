import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from utils.language_codes import (
    NEUTRAL_SUBTITLE_TAGS,
    matches_language as _matches_language,
    variants_for,
)

logger = logging.getLogger(__name__)

# Common subtitle file extensions
_SRT_EXTENSIONS = (".srt", ".ass", ".ssa")

# Common video file extensions indexed by scan_directory_index
_VIDEO_EXTENSIONS = frozenset({
    ".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov",
    ".webm", ".wmv", ".flv", ".mpg", ".mpeg", ".m2ts", ".vob", ".ogm",
})
# Subtitle formats scan_directory lists in ``files`` whatever the scanner indexes
# (kept in step with media_inspect.SIDECAR_EXTENSIONS).
_LISTED_SIDECAR_EXTENSIONS = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub", ".smi"})

# Precompiled regex for stripping trailing 2-3 letter language code from media stems
_TRAILING_LANG_RE = re.compile(r"\.[a-z]{2,3}$", re.IGNORECASE)


class _DirectoryIndex(dict):
    """Backward-compatible dict subclass returned by ``scan_directory_index``.

    Stores exact-case ``stem -> ScanResult`` mappings in the dict itself, plus:
    - ``lower_map``: lowercase ``stem -> ScanResult`` for case-insensitive lookups
    - ``subs_by_stem``: lowercase ``stem -> list[str]`` subtitle candidates for
      in-memory resolution of unlisted video extensions
    - ``reachable``: False when the scanned directory was missing or unreachable
    """

    def __init__(
        self,
        *args,
        lower_map: Optional[Dict[str, "ScanResult"]] = None,
        subs_by_stem: Optional[Dict[str, List[str]]] = None,
        reachable: bool = True,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.lower_map: Dict[str, "ScanResult"] = (
            lower_map if lower_map is not None else {k.lower(): v for k, v in self.items()}
        )
        self.subs_by_stem: Dict[str, List[str]] = (
            subs_by_stem if subs_by_stem is not None else {}
        )
        self.reachable: bool = reachable

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        if isinstance(key, str):
            self.lower_map[key.lower()] = value


@dataclass
class ScanResult:
    """Result of scanning a single media file for subtitles."""
    media_path: str
    has_source_sub: bool          # English .en.srt found
    has_target_sub: bool          # Target language .el.srt found
    source_sub_path: Optional[str] = None      # primary source (richest format)
    target_sub_path: Optional[str] = None
    source_subs: List[str] = field(default_factory=list)  # ALL source-language files, primary first


@dataclass
class DirectoryScanResult:
    """Result of a single-pass directory scan."""
    accessible: bool
    files: List[Path] = field(default_factory=list)
    index: dict = field(default_factory=dict)
    entries: Dict[str, os.DirEntry] = field(default_factory=dict)

class SubtitleScannerService:
    """Detect subtitle presence by inspecting the filesystem directly.

    Args:
        source_lang_code: ISO 639-1 code for source language (default "en")
        target_lang_code: ISO 639-1 code for target language (default "el")
        include_ass: Whether to scan for .ass / .ssa subtitle files alongside .srt
    """

    def __init__(
        self,
        source_lang_code: str = "en",
        target_lang_code: str = "el",
        include_ass: bool = True,
    ):
        self.source_lang_code = source_lang_code
        self.target_lang_code = target_lang_code
        self.include_ass = include_ass

        self._target_lang_lower = self.target_lang_code.lower()
        self._target_exact_re = re.compile(
            rf"[._]{re.escape(self._target_lang_lower)}[._]"
        )
        self._source_variants = frozenset(
            t.lower() for t in variants_for(self.source_lang_code)
        )
        self._target_variants = frozenset(
            t.lower() for t in variants_for(self.target_lang_code)
        )
        self._allowed_sub_tokens = frozenset(
            self._source_variants | self._target_variants | NEUTRAL_SUBTITLE_TAGS
        )

    @property
    def supported_extensions(self):
        return (".srt", ".ass", ".ssa") if self.include_ass else (".srt",)


    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def scan_media_file(
        self,
        media_path: str,
        dir_index: Optional[dict] = None,
        dir_files: Optional[Sequence] = None,
    ) -> ScanResult:
        """Scan for subtitles adjacent to a specific media file.

        Looks for files matching the stem and source/target language variants.
        If dir_index is provided (a mapping of stem -> ScanResult), it attempts
        to resolve from the pre-computed index first.
        If dir_files is provided (a pre-listed sequence of files in media.parent),
        it reuses them without listing the directory again.
        """
        if dir_index is not None:
            media = Path(media_path)
            stem = self._get_clean_stem(media)
            if stem in dir_index:
                # Return the pre-scanned result (using the correct media_path from dir_index)
                return dir_index[stem]
            if isinstance(dir_index, _DirectoryIndex):
                lower_stem = stem.lower()
                hit = dir_index.lower_map.get(lower_stem)
                if hit is not None:
                    return hit
                result = ScanResult(media_path=media_path, has_source_sub=False, has_target_sub=False)
                if not dir_index.reachable:
                    return result
                candidates = dir_index.subs_by_stem.get(lower_stem)
                if candidates:
                    src_path, _src_ext, tgt_path, src_all = self._match_source_target(candidates, stem)
                    if src_path:
                        result.has_source_sub = True
                        result.source_sub_path = src_path
                        result.source_subs = src_all
                    if tgt_path:
                        result.has_target_sub = True
                        result.target_sub_path = tgt_path
                return result

        result = ScanResult(media_path=media_path, has_source_sub=False, has_target_sub=False)

        try:
            media = Path(media_path)
            if dir_files is None:
                supported_exts = self.supported_extensions
                files = []
                try:
                    with os.scandir(media.parent) as it:
                        for entry in it:
                            ext = os.path.splitext(entry.name)[1].lower()
                            if ext not in supported_exts:
                                continue
                            try:
                                if entry.is_file(follow_symlinks=True):
                                    files.append(entry.path)
                            except OSError:
                                continue
                except (FileNotFoundError, NotADirectoryError):
                    logger.debug(f"Media directory unreachable: {media.parent}")
                    return result
            else:
                files = list(dir_files)

            stem = self._get_clean_stem(media)
            src_path, _src_ext, tgt_path, src_all = self._match_source_target(files, stem)
            if src_path:
                result.has_source_sub = True
                result.source_sub_path = src_path
                result.source_subs = src_all
            if tgt_path:
                result.has_target_sub = True
                result.target_sub_path = tgt_path

        except Exception as e:
            logger.warning(f"Subtitle scan failed for {media_path}: {e}")

        return result

    def _build_directory_index(
        self,
        video_entries: List[Tuple[str, str]],
        subs_by_stem: Dict[str, List[str]],
    ) -> _DirectoryIndex:
        results = _DirectoryIndex(subs_by_stem=subs_by_stem, reachable=True)
        for vpath, vname in video_entries:
            raw_stem = os.path.splitext(vname)[0]
            stem = _TRAILING_LANG_RE.sub("", raw_stem)
            res = ScanResult(media_path=vpath, has_source_sub=False, has_target_sub=False)

            candidates = subs_by_stem.get(stem.lower(), ())
            if candidates:
                src_path, _src_ext, tgt_path, src_all = self._match_source_target(candidates, stem)
                if src_path:
                    res.has_source_sub = True
                    res.source_sub_path = src_path
                    res.source_subs = src_all
                if tgt_path:
                    res.has_target_sub = True
                    res.target_sub_path = tgt_path
            results[stem] = res
        return results

    def scan_directory(self, dir_path: str) -> DirectoryScanResult:
        """Scan a directory once, returning accessibility, video and subtitle files (every sidecar
        format), and the stem index of the formats this scanner reads."""
        supported_exts = self.supported_extensions
        files: List[Path] = []
        entries: Dict[str, os.DirEntry] = {}
        subs_by_stem: Dict[str, List[str]] = {}
        video_entries: List[Tuple[str, str]] = []  # (full_path, filename)

        try:
            with os.scandir(dir_path) as it:
                for entry in it:
                    name = entry.name
                    ext = os.path.splitext(name)[1].lower()
                    is_video = ext in _VIDEO_EXTENSIONS
                    is_sub = ext in supported_exts
                    # ``files`` stands in for a directory listing (media_inspect's sidecar lookup,
                    # secondary formats), so it keeps every subtitle format, not only the indexed ones.
                    if not is_video and not is_sub and ext not in _LISTED_SIDECAR_EXTENSIONS:
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=True):
                            continue
                    except OSError:
                        continue
                    files.append(Path(entry.path))
                    entries[entry.path] = entry
                    if is_video:
                        video_entries.append((entry.path, name))
                    elif is_sub:
                        self._index_subtitle(subs_by_stem, entry.path, name, ext)
        except OSError as e:
            logger.debug(f"Directory scan inaccessible for {dir_path}: {e}")
            return DirectoryScanResult(accessible=False)
        except Exception as e:
            logger.debug(f"Directory scan inaccessible for {dir_path}: {e}")
            return DirectoryScanResult(accessible=False)

        index = self._build_directory_index(video_entries, subs_by_stem)
        return DirectoryScanResult(accessible=True, files=files, index=index, entries=entries)

    def scan_directory_index(self, dir_path: str, files: Optional[List[Path]] = None) -> dict:
        """Scan a directory once and build a mapping of clean stems to ScanResults."""
        supported_exts = self.supported_extensions
        subs_by_stem: Dict[str, List[str]] = {}
        video_entries: List[Tuple[str, str]] = []  # (full_path, filename)

        try:
            if files is None:
                try:
                    with os.scandir(dir_path) as it:
                        for entry in it:
                            name = entry.name
                            ext = os.path.splitext(name)[1].lower()
                            is_video = ext in _VIDEO_EXTENSIONS
                            is_sub = ext in supported_exts
                            if not is_video and not is_sub:
                                continue
                            try:
                                if not entry.is_file(follow_symlinks=True):
                                    continue
                            except OSError:
                                continue
                            if is_video:
                                video_entries.append((entry.path, name))
                            elif is_sub:
                                self._index_subtitle(subs_by_stem, entry.path, name, ext)
                except (FileNotFoundError, NotADirectoryError):
                    return _DirectoryIndex(reachable=False)
            else:
                for f in files:
                    path_str = str(f)
                    name = os.path.basename(path_str)
                    ext = os.path.splitext(name)[1].lower()
                    if ext in _VIDEO_EXTENSIONS:
                        video_entries.append((path_str, name))
                    elif ext in supported_exts:
                        self._index_subtitle(subs_by_stem, path_str, name, ext)

            return self._build_directory_index(video_entries, subs_by_stem)
        except Exception as e:
            logger.error(f"Directory index scan failed for {dir_path}: {e}")
            return _DirectoryIndex(reachable=False)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    # Format preference for the "primary" source when several formats coexist for one
    # media file. Richest-first so the deterministic single pick keeps the typeset track;
    # also the order in which secondaries are returned for dual-format import.
    _EXT_PRIORITY = {".ass": 0, ".ssa": 1, ".srt": 2}

    def _index_subtitle(
        self,
        subs_by_stem: Dict[str, List[str]],
        path_str: str,
        name: str,
        ext: str,
    ) -> None:
        """Bucket a subtitle path under every candidate lowercase stem it could match."""
        base = name[:-len(ext)].lower()
        if not base:
            return
        allowed = self._allowed_sub_tokens

        bucket = subs_by_stem.get(base)
        if bucket is None:
            subs_by_stem[base] = [path_str]
        else:
            bucket.append(path_str)

        cur = base
        while "." in cur:
            prefix, _, tail = cur.rpartition(".")
            if tail != "" and tail not in allowed:
                break
            cur = prefix
            if not cur:
                break
            bucket = subs_by_stem.get(cur)
            if bucket is None:
                subs_by_stem[cur] = [path_str]
            else:
                bucket.append(path_str)

    def _pick_best_target(self, candidates: Sequence[Tuple[str, str]]) -> Optional[str]:
        """Select the preferred target subtitle from ``(filepath, ext)`` pairs.

        Prefers filenames containing the exact target language code tag, breaking ties
        alphabetically (case-insensitive).
        """
        if not candidates:
            return None
        target_exact_re = self._target_exact_re
        target_lang_lower = self._target_lang_lower

        def _sort_key(item: Tuple[str, str]):
            filepath, f_ext = item
            name = os.path.basename(filepath).lower()
            exact_match = bool(
                target_exact_re.search(name)
                or name.endswith(f".{target_lang_lower}{f_ext}")
            )
            return (0 if exact_match else 1, filepath.lower())

        return min(candidates, key=_sort_key)[0]

    def same_format_target(
        self,
        files,
        stem,
        ext: str,
        dir_index: Optional[dict] = None,
    ) -> Optional[str]:
        """Find the target-language file whose extension matches the provided ext."""
        if not ext.startswith('.'):
            ext = "." + ext
        ext = ext.lower()
        subs_by_stem = getattr(dir_index, "subs_by_stem", None)
        if isinstance(subs_by_stem, dict) and ext in self.supported_extensions:
            candidates = subs_by_stem.get(stem.lower(), ())
        else:
            candidates = files or ()
        matched: List[Tuple[str, str]] = []
        for f in candidates:
            path_str = str(f)
            name = os.path.basename(path_str)
            if (
                os.path.splitext(name)[1].lower() == ext
                and _matches_language(name, stem, self.target_lang_code)
            ):
                matched.append((path_str, ext))
        return self._pick_best_target(matched)

    def _match_source_target(self, files, stem):
        """Resolve (primary_source, primary_ext, target_path, all_source_paths).

        Source: every file matching the source language, ordered richest-format-first
        (.ass > .ssa > .srt) so the pick is deterministic when multiple source formats
        coexist for one media file (previously it was filesystem-iteration order).
        Target detection prefers the SAME format as the primary source (decision D2): a
        .ass source only counts a .ass target as already-translated, so a leftover .srt
        can't suppress the .ass translation. With no source present, any target ext works.
        """
        source_matches: List[Tuple[str, str]] = []
        target_matches: List[Tuple[str, str]] = []
        supported_exts = self.supported_extensions
        for f in files:
            path_str = str(f)
            name = os.path.basename(path_str)
            ext = os.path.splitext(name)[1].lower()
            if ext not in supported_exts:
                continue
            if _matches_language(name, stem, self.source_lang_code):
                source_matches.append((path_str, ext))
            if _matches_language(name, stem, self.target_lang_code):
                target_matches.append((path_str, ext))

        source_matches.sort(key=lambda pe: (self._EXT_PRIORITY.get(pe[1], 99), pe[0].lower()))
        source_paths = [p for p, _ in source_matches]
        source_path = source_paths[0] if source_paths else None
        source_ext = source_matches[0][1] if source_matches else None

        if source_ext:
            same_fmt = [(p, e) for p, e in target_matches if e == source_ext]
            target_path = self._pick_best_target(same_fmt)
        else:
            target_path = self._pick_best_target(target_matches)
        return source_path, source_ext, target_path, source_paths

    @staticmethod
    def _get_clean_stem(media: Path) -> str:
        """Extract subtitle-compatible stem from a media filename.

        Strips the video extension and any existing language suffix so that:
            Show.S01E01.mkv         → Show.S01E01
            Show.S01E01.en.mkv      → Show.S01E01   (edge case, rare)
        """
        return _TRAILING_LANG_RE.sub("", media.stem)
