import bisect
import copy
import inspect
import subprocess
import sys
import os
import tempfile
import hashlib
import logging
from pathlib import Path
from typing import List, Dict, Optional, Tuple
from utils.srt_parser import reconstruct_srt, parse_srt, timecode_to_ms
from utils.storage import load_global_config
from utils.text_normalize import sanitize_translation_text

logger = logging.getLogger("omnisub.subtitle_fixer")

_SUBPROCESS_FLAGS = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
SE_TIMEOUT_SECONDS = 180


class SubtitleEditUnavailable(Exception):
    """SubtitleEdit isn't configured/installed. Raised so callers can surface an
    actionable message instead of silently no-opping."""


# ---------------------------------------------------------------------------
# Auto-balance (done in-house)
#
# SubtitleEdit's command line only exposes /fixcommonerrors for line work; the
# GUI Batch-Convert actions "Auto balance lines", "Split/break long lines" and
# "Merge short lines" are NOT valid /convert parameters (see SubtitleEdit issue
# #7555). Passing them did nothing — and on some SE versions made the whole run
# exit non-zero, so NO fixes applied. We therefore run /fixcommonerrors via SE and
# perform the line balancing ourselves, here, so "Apply SubtitleEdit fixes" really
# does balance lines.
# ---------------------------------------------------------------------------

def _looks_like_dialogue(text: str) -> bool:
    """True for a multi-speaker cue (>=2 lines starting with a dash). Such cues must
    not be re-flattened/rebalanced or the speaker structure is destroyed."""
    from utils.subtitle_conformance import split_visual_lines, _visible_text
    lines = [_visible_text(l).strip() for l in split_visual_lines(text or "")]
    lines = [l for l in lines if l]
    return sum(1 for l in lines if l[:1] in ("-", "—", "–")) >= 2


def _balance_block(
    text: str,
    max_chars: int,
    max_lines: int,
    target_lang_code: Optional[str] = None,
) -> str:
    """Auto-balance one cue's text across up to ``max_lines`` lines. Short lines and
    dialogue cues are returned unchanged.

    For the common two-line case this picks the word boundary that minimises the
    longer line (then the line-length difference) — a true balance, unlike a greedy
    fill which overflows the last line. Non-space-delimited scripts (such as CJK
    and Thai) and the rare >2-line case delegate to ``subtitle_conformance.wrap_text``
    so character-unit wrapping and language limits are preserved without inserting
    spaces.
    """
    if not text or not text.strip():
        return text
    if _looks_like_dialogue(text):
        return text

    from utils.language_profiles import get_profile
    from utils.subtitle_conformance import (
        _detect_line_break,
        _visible_len,
        split_visual_lines,
        tokenize_tag_aware_words,
        wrap_text,
    )

    line_break = _detect_line_break(text)
    profile = get_profile(target_lang_code) if target_lang_code else None
    if profile and not profile.space_delimited:
        if max_lines <= 1:
            return "".join(l.strip() for l in split_visual_lines(text))
        return wrap_text(
            text,
            max_chars,
            max_lines,
            target_lang_code=target_lang_code,
            line_break=line_break,
        )

    words = tokenize_tag_aware_words(" ".join(split_visual_lines(text)))
    if not words:
        return text.strip()
    flat = " ".join(words)
    if _visible_len(flat) <= max_chars or max_lines <= 1:
        return flat

    if len(words) < 2:
        return flat

    if max_lines == 2:
        best = None  # (max_len, len_diff, rendered)
        for k in range(1, len(words)):
            l1 = " ".join(words[:k])
            l2 = " ".join(words[k:])
            len1 = _visible_len(l1)
            len2 = _visible_len(l2)
            cost = (max(len1, len2), abs(len1 - len2))
            if best is None or cost < best[0]:
                best = (cost, f"{l1}{line_break}{l2}")
        return best[1]

    return wrap_text(
        text,
        max_chars,
        max_lines,
        target_lang_code=target_lang_code,
        line_break=line_break,
    )


def _balance_srt(srt_content: str, target_lang_code: Optional[str] = None) -> str:
    """Apply dialogue-aware auto-balancing to every cue of an SRT string and
    re-serialize. Cue count and timecodes are preserved (balancing only inserts
    line breaks within a cue)."""
    from utils.subtitle_conformance import default_limits
    limits = default_limits(load_global_config(), target_lang_code=target_lang_code)
    cues = parse_srt(srt_content)
    if not cues:
        return srt_content
    parts = []
    for i, c in enumerate(cues, start=1):
        # parse_srt stores the cue text in 'original'.
        txt = _balance_block(
            c.get("original", "") or "",
            limits["max_chars_per_line"],
            limits["max_lines"],
            target_lang_code=target_lang_code,
        )
        parts.append(f"{i}\n{c.get('timecode', '')}\n{txt}")
    return "\n\n".join(parts) + "\n"


def _infer_is_primary_lang(parsed_data: List[Dict], target_lang_code: Optional[str]) -> bool:
    """Return False when ``target_lang_code`` is clearly a secondary language
    (i.e. ``translated`` mirrors a different language in ``translations``)."""
    if not target_lang_code:
        return True
    for entry in parsed_data:
        tr_dict = entry.get("translations") or {}
        translated = (entry.get("translated") or "").strip()
        if not translated or not tr_dict:
            continue
        if (tr_dict.get(target_lang_code) or "").strip() == translated:
            return True
        if any(
            k != target_lang_code and (v or "").strip() == translated
            for k, v in tr_dict.items()
        ):
            return False
    return True


def fix_subtitles_with_se(parsed_data: List[Dict], target_lang_code: Optional[str] = None) -> List[Dict]:
    """
    Run SubtitleEdit fixes on parsed subtitle data.

    This runs SubtitleEdit 'Fix common errors' (the only line-fix action SE exposes
    on the command line) and then balances long lines in-house via ``_run_se_cli``.
    The fixes operate on ``target_lang_code`` (falling back to ``translated`` when
    omitted), and output cues are rebuilt by timecode overlap while preserving all
    existing cue metadata and other-language translations.
    """
    if not parsed_data:
        return parsed_data

    config = load_global_config()
    if not _se_executable(config):
        return parsed_data  # Skip if SE not configured, missing, or invalid

    srt_content = reconstruct_srt(parsed_data, target_lang_code=target_lang_code)

    try:
        fixed_content = _call_se_cli(_run_se_cli, srt_content, target_lang_code)
    except SubtitleEditUnavailable:
        return parsed_data
    except subprocess.TimeoutExpired:
        logger.warning(
            "SubtitleEdit did not finish within %d seconds; skipping fix.",
            SE_TIMEOUT_SECONDS,
        )
        return parsed_data
    except Exception as e:
        logger.error(f"Error running SubtitleEdit: {e}")
        if hasattr(e, 'stderr'):
            logger.error(f"SE Stderr: {e.stderr}")
        return parsed_data

    fixed_data = parse_srt(fixed_content)
    if not fixed_data:
        return parsed_data

    is_primary = _infer_is_primary_lang(parsed_data, target_lang_code)
    rebuilt, _changed = _rebuild_cues_from_se(
        parsed_data=parsed_data,
        fixed=fixed_data,
        sent_indices=list(range(len(parsed_data))),
        skipped_cues=[],
        track="target",
        lang_code=target_lang_code,
        primary_code=target_lang_code if is_primary else None,
        require_existing_target=False,
    )
    return rebuilt


# ---------------------------------------------------------------------------
# Manual per-track "Apply common fixes"
# ---------------------------------------------------------------------------

def _se_executable(config: Optional[Dict] = None) -> Optional[str]:
    from utils.executable_validation import validate_subtitle_edit_path

    cfg = config if config is not None else load_global_config()
    se_path = cfg.get("subtitle_edit_path")
    if not se_path:
        return None
    try:
        resolved = validate_subtitle_edit_path(se_path)
    except ValueError as exc:
        logger.warning("Ignoring invalid configured subtitle_edit_path %r: %s", se_path, exc)
        return None
    return str(resolved) if resolved is not None else None


def _accepts_target_lang_code(fn) -> bool:
    """Return True when ``fn`` accepts a ``target_lang_code`` keyword argument.

    Inspects ``fn.side_effect`` when ``fn`` is a mock wrapping a custom callable so
    single-argument monkeypatched callables remain backward compatible.
    """
    target = getattr(fn, "side_effect", None)
    check_fn = target if callable(target) else fn
    try:
        sig = inspect.signature(check_fn)
    except (TypeError, ValueError):
        return False
    for name, param in sig.parameters.items():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if name == "target_lang_code" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _call_se_cli(se_fn, srt_content: str, target_lang_code: Optional[str] = None) -> str:
    """Invoke ``se_fn`` forwarding ``target_lang_code`` when supported."""
    if _accepts_target_lang_code(se_fn):
        return se_fn(srt_content, target_lang_code=target_lang_code)
    return se_fn(srt_content)


def _run_se_cli(srt_content: str, target_lang_code: Optional[str] = None) -> str:
    """Run SubtitleEdit 'Fix common errors' on ``srt_content``, auto-balance long
    lines in-house, and return the re-read/fixed SRT text.

    Only /fixcommonerrors is passed to SE — its other line actions (split/balance/
    merge) are GUI-only and not valid CLI parameters (SubtitleEdit#7555). Balancing
    is therefore done by _balance_srt.

    Raises SubtitleEditUnavailable if SE isn't configured, RuntimeError if it
    produced no readable output.
    """
    se_path = _se_executable()
    if not se_path:
        raise SubtitleEditUnavailable(
            "SubtitleEdit is not configured. Set its executable path in Settings "
            "to use 'Apply common fixes'."
        )

    with tempfile.TemporaryDirectory() as tmpdir:
        input_file = Path(tmpdir) / "input.srt"
        output_dir = Path(tmpdir) / "output"
        output_dir.mkdir()
        input_file.write_text(srt_content, encoding="utf-8")

        # SubtitleEdit batch syntax: /convert <input-pattern> <format> [/options].
        # The input file (pattern) MUST come before the format name, and options that
        # take a value use colon syntax (/outputfolder:<dir>), not a separate arg.
        # Only /fixcommonerrors is a valid CLI action (see _balance_srt / SubtitleEdit#7555).
        cmd = [
            se_path, "/convert", str(input_file), "subrip",
            "/fixcommonerrors",
            f"/outputfolder:{output_dir}", "/overwrite",
        ]
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_SUBPROCESS_FLAGS,
                timeout=SE_TIMEOUT_SECONDS,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            logger.warning(
                "SubtitleEdit did not finish within %d seconds; skipping fix.",
                SE_TIMEOUT_SECONDS,
            )
            raise SubtitleEditUnavailable(
                f"SubtitleEdit did not finish within {SE_TIMEOUT_SECONDS} seconds."
            ) from exc
        if result.returncode != 0:
            raise RuntimeError(
                f"SubtitleEdit exited with code {result.returncode}. "
                f"stdout={result.stdout!r} stderr={result.stderr!r}"
            )

        out_file = output_dir / "input.srt"
        if not out_file.exists():
            # SE occasionally varies the output filename; take the first .srt it wrote.
            cands = sorted(output_dir.glob("*.srt"))
            if cands:
                out_file = cands[0]
        if not out_file.exists():
            raise RuntimeError(
                "SubtitleEdit produced no output file "
                f"(stdout={result.stdout!r} stderr={result.stderr!r})."
            )
        return _balance_srt(
            out_file.read_text(encoding="utf-8-sig"),
            target_lang_code=target_lang_code,
        )


def _tc_ms_range(timecode: str):
    try:
        a, b = timecode.split("-->")
        return timecode_to_ms(a.strip()), timecode_to_ms(b.strip())
    except Exception:
        return 0, 0


def _best_overlap_index(start: int, end: int, ranges) -> Optional[int]:
    """Index of the old cue with the greatest temporal overlap; falls back to the
    nearest start time when nothing overlaps (e.g. SE nudged a timecode)."""
    best_idx, best_ov = None, 0
    for idx, rs, re_ in ranges:
        ov = min(end, re_) - max(start, rs)
        if ov > best_ov:
            best_ov, best_idx = ov, idx
    if best_idx is None and ranges:
        nearest, ndist = None, None
        for idx, rs, _re in ranges:
            d = abs(rs - start)
            if ndist is None or d < ndist:
                ndist, nearest = d, idx
        best_idx = nearest
    return best_idx


class _CueRangeIndex:
    """Sorted start-time + prefix-max end-time index for cue overlap matching.

    Equivalent to ``_best_overlap_index`` with earliest original ``idx``
    tie-breaking, avoiding quadratic scans when matching many cues.
    """

    __slots__ = ("_entries", "_starts", "_prefix_max_end")

    def __init__(self, ranges) -> None:
        sorted_entries = sorted(ranges, key=lambda item: (item[1], item[0]))
        self._entries = sorted_entries
        self._starts = [rs for _, rs, _ in sorted_entries]
        prefix_max_end = []
        running_max = None
        for _, _, re_ in sorted_entries:
            if running_max is None or re_ > running_max:
                running_max = re_
            prefix_max_end.append(running_max)
        self._prefix_max_end = prefix_max_end

    def best_overlap_index(self, start: int, end: int) -> Optional[int]:
        entries = self._entries
        if not entries:
            return None

        starts = self._starts
        best_idx: Optional[int] = None

        if end > start:
            prefix_max_end = self._prefix_max_end
            best_ov = 0
            pos = bisect.bisect_left(starts, end) - 1
            while pos >= 0 and prefix_max_end[pos] > start:
                idx, rs, re_ = entries[pos]
                if re_ > start:
                    ov = (end if end < re_ else re_) - (start if start > rs else rs)
                    if ov > best_ov or (ov == best_ov and best_ov > 0 and idx < best_idx):
                        best_ov = ov
                        best_idx = idx
                pos -= 1

        if best_idx is None:
            pos = bisect.bisect_left(starts, start)
            n = len(entries)
            if pos < n and starts[pos] == start:
                return entries[pos][0]

            right_idx: Optional[int] = None
            right_dist: Optional[int] = None
            if pos < n:
                right_idx = entries[pos][0]
                right_dist = starts[pos] - start

            if pos > 0:
                left_start = starts[pos - 1]
                left_first = bisect.bisect_left(starts, left_start)
                left_idx = entries[left_first][0]
                left_dist = start - left_start
                if right_dist is None or left_dist < right_dist or (
                    left_dist == right_dist and left_idx < right_idx
                ):
                    return left_idx
            return right_idx

        return best_idx


def _entry_target_text(entry: Dict, lang_code: Optional[str], primary_code: Optional[str]) -> str:
    if lang_code:
        t = (entry.get("translations") or {}).get(lang_code)
        if not t and lang_code == primary_code:
            t = entry.get("translated")
        return t or ""
    return entry.get("translated") or ""


def _compute_src_hash(text: str) -> str:
    return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()[:16]


def _rebuild_cues_from_se(
    parsed_data: List[Dict],
    fixed: List[Dict],
    sent_indices: List[int],
    skipped_cues: List[Tuple[int, Dict]],
    track: str,
    lang_code: Optional[str],
    primary_code: Optional[str],
    require_existing_target: bool = True,
) -> Tuple[List[Dict], bool]:
    """Rebuild cue dicts from SubtitleEdit output using timecode overlap,
    preserving all existing metadata keys, reinserting held skipped cues in
    order, and computing whether cue structure changed."""
    is_source = (track == "source")
    ranges = [
        (idx, *_tc_ms_range(parsed_data[idx].get("timecode", "")))
        for idx in sent_indices
    ]
    range_index = _CueRangeIndex(ranges)

    rebuilt_with_pos: List[Tuple[Optional[int], Dict]] = []
    matched_orig_indices: List[Optional[int]] = []
    old_used = set()  # >1 fixed cue mapping to one old cue => that old cue was split

    for nc in fixed:
        s, en = _tc_ms_range(nc["timecode"])
        m = range_index.best_overlap_index(s, en)
        old = parsed_data[m] if (m is not None and 0 <= m < len(parsed_data)) else {}
        fixed_text = (nc.get("original") or "").strip()  # parse_srt stores text in 'original'
        first_for_old = (m is not None and m not in old_used)
        if m is not None:
            old_used.add(m)
        matched_orig_indices.append(m)

        entry = copy.deepcopy(old) if old else {}
        entry["id"] = nc["id"]
        entry["timecode"] = nc["timecode"]

        if is_source:
            old_original = old.get("original", "") if old else ""
            entry["original"] = fixed_text
            had_translation = bool((old.get("translations") or {}) or old.get("translated"))
            carry = had_translation and first_for_old
            flagged = had_translation and not first_for_old
            if carry:
                entry["translated"] = old.get("translated") or ""
                entry["translations"] = dict(old.get("translations") or {})
                entry.setdefault("is_edited", False)
                entry.setdefault("needs_review", False)
            else:
                entry["translated"] = ""
                entry["translations"] = {}
                if flagged:
                    entry["is_edited"] = False
                    entry["needs_review"] = True
                    entry["review_issues"] = "New line from a SubtitleEdit split — needs translation"
                else:
                    entry.setdefault("is_edited", False)
                    entry.setdefault("needs_review", False)

            if fixed_text != old_original or not entry.get("src_hash"):
                entry["src_hash"] = _compute_src_hash(entry["original"])
        else:
            fixed_text = sanitize_translation_text(
                fixed_text,
                source_text=(old.get("original") or "") if old else "",
                target_lang_code=lang_code,
            )
            entry["original"] = old.get("original", "") if old else fixed_text
            if require_existing_target:
                had_target = bool(_entry_target_text(old, lang_code, primary_code).strip())
            else:
                had_target = bool(fixed_text) or bool(_entry_target_text(old, lang_code, primary_code).strip())

            is_primary = (lang_code is None) or (primary_code is not None and lang_code == primary_code)

            if first_for_old or not old:
                translations = dict(old.get("translations") or {})
                if lang_code:
                    if had_target:
                        translations[lang_code] = fixed_text
                    else:
                        translations.pop(lang_code, None)
                entry["translations"] = translations
                if is_primary:
                    entry["translated"] = fixed_text if had_target else ""
                else:
                    entry["translated"] = (
                        translations.get(primary_code)
                        if primary_code and primary_code in translations
                        else (old.get("translated") or "")
                    )
                entry.setdefault("is_edited", False)
                entry.setdefault("needs_review", False)
            else:
                # Secondary half of a split cue: do not duplicate other languages.
                translations = {}
                if lang_code and had_target:
                    translations[lang_code] = fixed_text
                entry["translations"] = translations
                entry["translated"] = fixed_text if (is_primary and had_target) else ""
                entry.setdefault("is_edited", False)
                entry["needs_review"] = True
                entry["review_issues"] = "New line from a SubtitleEdit split — needs review"

            if not entry.get("src_hash"):
                entry["src_hash"] = _compute_src_hash(entry["original"])

        rebuilt_with_pos.append((m, entry))

    # Reinsert skipped cues (empty text or missing timecode) in original relative order.
    new_data: List[Dict] = []
    skip_ptr = 0
    for m, entry in rebuilt_with_pos:
        if m is not None:
            while skip_ptr < len(skipped_cues) and skipped_cues[skip_ptr][0] < m:
                new_data.append(copy.deepcopy(skipped_cues[skip_ptr][1]))
                skip_ptr += 1
        new_data.append(entry)
    while skip_ptr < len(skipped_cues):
        new_data.append(copy.deepcopy(skipped_cues[skip_ptr][1]))
        skip_ptr += 1

    # Renumber sequentially after reinsertion/splits.
    for idx, entry in enumerate(new_data, start=1):
        entry["id"] = str(idx)

    structure_changed = (
        len(new_data) != len(parsed_data)
        or matched_orig_indices != sent_indices
        or any(
            (new_c.get("timecode") or "").strip() != (old_c.get("timecode") or "").strip()
            for new_c, old_c in zip(new_data, parsed_data)
        )
    )
    return new_data, structure_changed


def apply_common_fixes(parsed_data: List[Dict], track: str, lang_code: str, primary_code: str):
    """Apply SubtitleEdit common fixes to one track and rebuild the cue list from the
    re-read output. The line count may change (long lines get split into new cues).

    track == "source": fixed text becomes each cue's ``original``. Existing
        translations are carried onto the unchanged cues; cues newly created by a
        split are left untranslated and flagged for review.
    track == "target": fixed text becomes the cue's translation for ``lang_code``;
        the source ``original`` is re-attached by timecode overlap for editor context.

    Returns ``(new_data, stats)``. Raises SubtitleEditUnavailable if SE isn't set up.
    """
    base_stats = {"before": len(parsed_data), "after": len(parsed_data), "changed": False, "track": track}
    if not parsed_data:
        return list(parsed_data), base_stats

    is_source = (track == "source")

    # 1. Render the chosen track to a valid SRT (timecodes preserved). Cues with empty
    #    text or missing timecodes are held aside with their original positions and
    #    reinserted in order after SubtitleEdit completes. For the target track,
    #    untranslated cues fall back to source text so the SRT stays valid and no cue
    #    is dropped; the source-fallback text is discarded again on rebuild.
    in_cues = []
    sent_indices: List[int] = []
    skipped_cues: List[Tuple[int, Dict]] = []
    for idx, e in enumerate(parsed_data):
        tc = (e.get("timecode") or "").strip()
        if not tc:
            skipped_cues.append((idx, e))
            continue
        text = (
            e.get("original", "")
            if is_source
            else (_entry_target_text(e, lang_code, primary_code) or e.get("original", ""))
        )
        text = (text or "").replace("\r", "").strip()
        if not text:
            skipped_cues.append((idx, e))
            continue
        sent_indices.append(idx)
        in_cues.append((tc, text))
    if not in_cues:
        return [copy.deepcopy(e) for e in parsed_data], base_stats

    srt_in = "\n\n".join(f"{i + 1}\n{tc}\n{txt}" for i, (tc, txt) in enumerate(in_cues)) + "\n"

    # 2. Run SubtitleEdit, re-read the (possibly re-segmented) output.
    se_lang_code = None if is_source else lang_code
    fixed_content = _call_se_cli(_run_se_cli, srt_in, se_lang_code)
    fixed = parse_srt(fixed_content)
    if not fixed:
        raise RuntimeError("SubtitleEdit output could not be parsed into cues.")

    # 3. Rebuild, re-attaching the counterpart track by timecode overlap, preserving
    #    metadata, reinserting skipped cues, and computing structural diff stats.
    new_data, structure_changed = _rebuild_cues_from_se(
        parsed_data=parsed_data,
        fixed=fixed,
        sent_indices=sent_indices,
        skipped_cues=skipped_cues,
        track=track,
        lang_code=lang_code,
        primary_code=primary_code,
        require_existing_target=True,
    )

    stats = {
        "before": len(parsed_data),
        "after": len(new_data),
        "changed": structure_changed,
        "track": track,
    }
    return new_data, stats
