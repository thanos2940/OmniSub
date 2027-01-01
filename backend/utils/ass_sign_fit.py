"""
Fit translated on-screen text (signs, info cards, labels) inside the video frame.

Sign events are pinned with ``\\pos`` and the typesetter sized each line for the
*English* text. libass does not re-wrap text pinned that way to the room around the pin,
and Greek is typically 20-40 % longer, so lines run off the edge of the screen. This
runs on the export copy only (the editor's data is never touched):

* measure each translated sign with the export font (Arial for Greek, see
  ``ass_parser._ass_target_font``) at its real size;
* if it does not fit the horizontal room around its pin, break it into lines at word
  boundaries — unless the extra lines would run into another sign shown at the same
  time (card lines are separate events stacked at fixed positions), in which case the
  line is condensed horizontally (``\\fscx``) instead, down to a legibility floor and
  then by font size.
"""

from __future__ import annotations

import bisect
import re
from typing import Dict, List, Optional, Set, Tuple

_POS = re.compile(r"\\pos\(\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*\)")
_MOVE = re.compile(
    r"\\move\(\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)"
    r"(?:\s*,\s*-?[\d.]+\s*,\s*-?[\d.]+)?\s*\)"
)
_AN = re.compile(r"\\an([1-9])")
_FS = re.compile(r"\\fs([\d.]+)")
_FSCX = re.compile(r"\\fscx([\d.]+)")
_BOLD = re.compile(r"\\b(\d+)")

SAFE_MARGIN = 0.04       # fraction of the frame width kept clear on each side
LINE_HEIGHT = 1.2        # line pitch relative to font size
MAX_LINES = 4
MIN_FONT_FRACTION = 0.72  # smallest font size, as a fraction of the original
MIN_CONDENSE = 62        # never squeeze below this \fscx %
FALLBACK_EM = 0.60       # average glyph width / font size when no font can be loaded

_font_cache: Dict[bool, object] = {}


def _load_font(bold: bool):
    if bold in _font_cache:
        return _font_cache[bold]
    font = None
    try:
        from PIL import ImageFont
        names = (["arialbd.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"] if bold
                 else ["arial.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf"])
        for name in names:
            try:
                font = ImageFont.truetype(name, 100)
                break
            except OSError:
                continue
    except Exception:
        font = None
    _font_cache[bold] = font
    return font


def text_width(text: str, fs: float, bold: bool = False) -> float:
    """Rendered width in script pixels of one line at font size ``fs``."""
    if not text:
        return 0.0
    font = _load_font(bold)
    if font is not None:
        try:
            return font.getlength(text) * fs / 100.0
        except Exception:
            pass
    return len(text) * FALLBACK_EM * fs


_WidthCache = Dict[Tuple[str, float, bool], float]


def _cached_text_width(
    text: str,
    fs: float,
    bold: bool,
    width_cache: Optional[_WidthCache] = None,
) -> float:
    if width_cache is None:
        return text_width(text, fs, bold)
    key = (text, fs, bold)
    w = width_cache.get(key)
    if w is None:
        w = text_width(text, fs, bold)
        width_cache[key] = w
    return w


def _normalize_sign_text(text: str) -> str:
    """Normalize ASS line-break/space escapes and strip leaked override blocks.

    Converts ``\\r\\n``, ``\\N``, and ``\\n`` into literal ``\\n``, ``\\h`` into
    a space, and removes closed/unclosed ``{\\...}`` override blocks while keeping
    plain words inside non-override braces.
    """
    if not text:
        return ""
    from utils.ass_parser import _ass_text_to_plain, _plain_to_ass_text

    return _ass_text_to_plain(_plain_to_ass_text(text))


def _wrap_words(
    text: str,
    fs: float,
    bold: bool,
    limit: float,
    width_cache: Optional[_WidthCache] = None,
) -> Optional[List[str]]:
    out: List[str] = []
    for hard in _normalize_sign_text(text).split("\n"):
        words = hard.split()
        if not words:
            out.append("")
            continue
        line = words[0]
        if _cached_text_width(line, fs, bold, width_cache) > limit:
            return None
        for w in words[1:]:
            trial = f"{line} {w}"
            if _cached_text_width(trial, fs, bold, width_cache) <= limit:
                line = trial
            else:
                out.append(line)
                line = w
                if _cached_text_width(line, fs, bold, width_cache) > limit:
                    return None
        out.append(line)
    return out


def wrap_words(text: str, fs: float, bold: bool, limit: float) -> Optional[List[str]]:
    """Greedy word wrap of ``text`` (existing newlines kept) to ``limit`` px, or None if a
    single word is wider than the limit."""
    return _wrap_words(text, fs, bold, limit)


class _Item:
    __slots__ = ("ev", "prefix", "text", "suffix", "x", "y", "x2", "y2", "an", "fs", "fscx", "bold", "start", "end", "lines")

    def __init__(self, ev, prefix, text, suffix, x, y, an, fs, fscx, bold, start, end, x2=None, y2=None):
        self.ev, self.prefix, self.text, self.suffix = ev, prefix, text, suffix
        self.x, self.y, self.x2, self.y2 = x, y, x2, y2
        self.an, self.fs, self.fscx, self.bold = an, fs, fscx, bold
        self.start, self.end = start, end
        self.lines = text.count("\n") + 1


def _anchor(an: int) -> str:
    return "left" if an in (1, 4, 7) else "right" if an in (3, 6, 9) else "center"


def _vband(it: _Item, lines: int) -> Tuple[float, float]:
    """Vertical extent (top, bottom) of ``lines`` lines of this item around its pin."""
    h = lines * it.fs * LINE_HEIGHT
    if it.an in (1, 2, 3):
        return it.y - h, it.y
    if it.an in (4, 5, 6):
        return it.y - h / 2, it.y + h / 2
    return it.y, it.y + h


def _hspan(it: _Item, width: float) -> Tuple[float, float]:
    a = _anchor(it.an)
    if a == "left":
        return it.x, it.x + width
    if a == "right":
        return it.x - width, it.x
    return it.x - width / 2, it.x + width / 2


def _room_at(x: float, an: int, frame_w: float) -> float:
    m = frame_w * SAFE_MARGIN
    a = _anchor(an)
    if a == "left":
        return frame_w - m - x
    if a == "right":
        return x - m
    return 2 * min(x - m, frame_w - m - x)


def _room(it: _Item, frame_w: float) -> float:
    r1 = _room_at(it.x, it.an, frame_w)
    if it.x2 is None:
        return r1
    r2 = _room_at(it.x2, it.an, frame_w)
    if r1 > 0 and r2 > 0:
        return min(r1, r2)
    return max(r1, r2)


def _widest(it: _Item, width_cache: Optional[_WidthCache] = None) -> float:
    return (
        max((_cached_text_width(l, it.fs, it.bold, width_cache) for l in it.text.split("\n")), default=0.0)
        * it.fscx
        / 100.0
    )


class _ItemIntervalIndex:
    """Start-sorted prefix-max-end interval index with precomputed item geometry.

    Preserves exact ``other.start < end and other.end > start`` overlap semantics,
    including nested, zero-duration, and inverted intervals.
    """

    __slots__ = ("_entries", "_starts", "_prefix_max_end", "_slots")

    def __init__(self, items: List[_Item], width_cache: Optional[_WidthCache] = None) -> None:
        sorted_items = sorted(items, key=lambda it: it.start)
        starts: List[float] = []
        prefix_max_end: List[float] = []
        entries: List[Tuple[_Item, float, float, float, float, float]] = []
        slots: Dict[_Item, int] = {}
        running_max = None
        for it in sorted_items:
            starts.append(it.start)
            end = it.end
            if running_max is None or end > running_max:
                running_max = end
            prefix_max_end.append(running_max)
            slots[it] = len(entries)
            entries.append(self._entry(it, width_cache))
        self._entries = entries
        self._slots = slots
        self._starts = starts
        self._prefix_max_end = prefix_max_end

    @staticmethod
    def _entry(
        it: _Item, width_cache: Optional[_WidthCache] = None
    ) -> Tuple[_Item, float, float, float, float, float]:
        o_top, o_bot = _vband(it, it.lines)
        ox0, ox1 = _hspan(it, _widest(it, width_cache))
        return it, it.end, o_top, o_bot, ox0, ox1

    def update_item(self, it: _Item, width_cache: Optional[_WidthCache] = None) -> None:
        """Refresh the cached box of a re-wrapped or condensed item. Its times never change while
        signs are fitted, so the interval arrays stay valid."""
        slot = self._slots.get(it)
        if slot is not None:
            self._entries[slot] = self._entry(it, width_cache)

    def collides(
        self,
        it: _Item,
        grown_strips: List[Tuple[float, float]],
        x0: float,
        x1: float,
        exclude: Optional[Set[_Item]] = None,
    ) -> bool:
        starts = self._starts
        if not starts:
            return False
        pos = bisect.bisect_left(starts, it.end) - 1
        if pos < 0:
            return False
        entries = self._entries
        prefix_max_end = self._prefix_max_end
        start = it.start
        while pos >= 0 and prefix_max_end[pos] > start:
            other, o_end, o_top, o_bot, ox0, ox1 = entries[pos]
            if (
                o_end > start
                and other is not it
                and (not exclude or other not in exclude)
            ):
                if ox1 > x0 and ox0 < x1:
                    for grew_top, grew_bot in grown_strips:
                        if o_bot > grew_top and o_top < grew_bot:
                            return True
            pos -= 1
        return False


def _fit_translated_sign_group(
    group: List[_Item],
    frame_w: float,
    all_items: List[_Item],
    *,
    item_index: Optional[_ItemIntervalIndex] = None,
    width_cache: Optional[_WidthCache] = None,
) -> int:
    if not group:
        return 0

    on_screen: List[Tuple[_Item, float]] = []
    ratios: List[float] = []
    for it in group:
        room = _room(it, frame_w)
        if room <= 0:
            continue
        on_screen.append((it, room))
        widest = _widest(it, width_cache)
        if widest > 0:
            ratios.append(room / widest)

    if not ratios:
        return 0
    min_ratio = min(ratios)
    if min_ratio >= 1.0:
        return 0

    from utils.ass_parser import _plain_to_ass_text

    # 1. Wrap into extra lines if that stays clear of simultaneous signs.
    active = [(it, room) for it, room in on_screen if it.fs > 0 and it.fscx > 0]
    if not active:
        return 0
    ref = active[0][0]
    limit = min(
        room / ((it.fscx / 100.0) * (it.fs / ref.fs))
        for it, room in active
    )
    lines = _wrap_words(ref.text, ref.fs, ref.bold, limit, width_cache)
    if lines and len(lines) <= MAX_LINES and len(lines) > ref.lines:
        group_set = set(group)
        collides = any(
            _collides(
                it,
                all_items,
                len(lines),
                lines,
                frame_w,
                exclude=group_set,
                item_index=item_index,
                width_cache=width_cache,
            )
            for it in group
            if it.fscx > 0 and it.fs > 0
        )
        if not collides:
            wrapped_plain = "\n".join(lines)
            wrapped_text = _plain_to_ass_text(wrapped_plain)
            changed = 0
            for it in group:
                if it.fscx <= 0 or it.fs <= 0:
                    continue
                it.ev.text = it.prefix + wrapped_text + it.suffix
                # Later signs on screen at the same time must see the box as it is now.
                it.text = wrapped_plain
                it.lines = len(lines)
                if item_index is not None:
                    item_index.update_item(it, width_cache)
                changed += 1
            return changed

    # 2. Scale each frame's fscx (and fs if needed) proportionally by min_ratio.
    changed = 0
    plain_text = _plain_to_ass_text(ref.text)
    for it in group:
        if it.fscx <= 0 or it.fs <= 0:
            continue
        floor_fscx = min(MIN_CONDENSE, int(it.fscx))
        new_fscx = max(floor_fscx, int(it.fscx * min_ratio))
        extra = f"\\fscx{new_fscx}"
        new_fs = None
        actual_fscx_ratio = new_fscx / it.fscx
        if actual_fscx_ratio > min_ratio:
            fs_ratio = min_ratio / actual_fscx_ratio
            new_fs = max(int(it.fs * MIN_FONT_FRACTION), int(it.fs * fs_ratio))
            extra += f"\\fs{new_fs}"
        it.ev.text = it.prefix + "{" + extra + "}" + plain_text + it.suffix
        it.fscx = float(new_fscx)
        if new_fs is not None:
            it.fs = float(new_fs)
        if item_index is not None:
            item_index.update_item(it, width_cache)
        changed += 1
    return changed


def fit_translated_sign_group(
    group: List[_Item],
    frame_w: float,
    all_items: List[_Item],
) -> int:
    """Fit a group of frames belonging to the same animated/panning sign consistently.
    All frames in the group receive the identical line wrap or proportional fscx/fs scaling
    based on the most constrained frame (``min_ratio``) to prevent visual jitter while
    preserving per-frame zoom/scale animations."""
    return _fit_translated_sign_group(group, frame_w, all_items)


def _strip_transforms(prefix: str) -> str:
    """Remove ``\\t(...)`` animation blocks using balanced parenthesis scanning."""
    if "\\t(" not in prefix:
        return prefix
    out: List[str] = []
    i = 0
    n = len(prefix)
    while i < n:
        if prefix.startswith("\\t(", i):
            depth = 1
            j = i + 3
            while j < n and depth > 0:
                ch = prefix[j]
                if ch == "}":
                    break
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                j += 1
            i = j
        else:
            out.append(prefix[i])
            i += 1
    return "".join(out)


def fit_sign_events(subs, raw_items: List[Tuple]) -> int:
    """Wrap / condense translated sign events so they fit the frame.

    ``raw_items``: ``(event, prefix_tags, plain_text, suffix_tags, start_ms, end_ms)``
    for each translated sign event. Rewrites ``event.text`` where needed and returns how
    many events were changed. Multi-frame panning/animated signs share consistent fitting.
    """
    try:
        frame_w = float(subs.info.get("PlayResX") or 384)
    except (TypeError, ValueError):
        frame_w = 384.0

    items: List[_Item] = []
    for ev, prefix, text, suffix, start, end in raw_items:
        norm_text = _normalize_sign_text(text)
        static_prefix = _strip_transforms(prefix)
        pos_m = _POS.search(static_prefix)
        move_m = None if pos_m else _MOVE.search(static_prefix)
        if (not pos_m and not move_m) or not norm_text.strip():
            continue  # un-pinned events are wrapped by the player inside the margins
        if pos_m:
            x, y = float(pos_m.group(1)), float(pos_m.group(2))
            x2, y2 = None, None
        else:
            x, y = float(move_m.group(1)), float(move_m.group(2))
            x2, y2 = float(move_m.group(3)), float(move_m.group(4))
        style = subs.styles.get(ev.style)
        an_all = _AN.findall(static_prefix)
        an = int(an_all[-1]) if an_all else int(getattr(style, "alignment", 2) or 2)
        fs_all = _FS.findall(static_prefix)
        fs = float(fs_all[-1]) if fs_all else float(getattr(style, "fontsize", 40) or 40)
        fx = _FSCX.findall(static_prefix)
        fscx = float(fx[-1]) if fx else float(getattr(style, "scalex", 100) or 100)
        b = _BOLD.findall(static_prefix)
        if b:
            b_val = int(b[-1])
            bold = b_val == 1 or b_val >= 600
        else:
            bold = bool(getattr(style, "bold", False))
        items.append(_Item(ev, prefix, norm_text, suffix, x, y, an, fs, fscx, bold, start, end, x2=x2, y2=y2))

    sign_groups: Dict[Tuple[str, str], List[_Item]] = {}
    for it in items:
        sign_groups.setdefault((it.ev.style or "", it.text.strip()), []).append(it)

    runs_by_text: Dict[str, List[List[_Item]]] = {}
    for (_style, text_key), group in sign_groups.items():
        group.sort(key=lambda it: (it.start, it.end))
        run: List[_Item] = []
        run_end = 0
        for it in group:
            if run and it.start - run_end > 150:
                runs_by_text.setdefault(text_key, []).append(run)
                run = [it]
                run_end = it.end
            else:
                run.append(it)
                run_end = max(run_end, it.end)
        if run:
            runs_by_text.setdefault(text_key, []).append(run)

    width_cache: _WidthCache = {}
    item_index = _ItemIntervalIndex(items, width_cache)
    changed = 0
    for runs in runs_by_text.values():
        for merged_group in _merge_colocated_runs(runs, width_cache):
            changed += _fit_translated_sign_group(
                merged_group,
                frame_w,
                items,
                item_index=item_index,
                width_cache=width_cache,
            )
    return changed


def _items_colocated(
    a: _Item,
    b: _Item,
    width_cache: Optional[_WidthCache] = None,
) -> bool:
    """Return True if two sign items overlap in time and share co-located initial geometry."""
    if a.start >= b.end or b.start >= a.end:
        return False
    wa = _widest(a, width_cache)
    wb = _widest(b, width_cache)
    if (wa <= 0 or wb <= 0) and a.x == b.x and a.y == b.y:
        return True
    ax0, ax1 = _hspan(a, wa)
    bx0, bx1 = _hspan(b, wb)
    if not (ax1 > bx0 and bx1 > ax0):
        return False
    a_top, a_bot = _vband(a, a.lines)
    b_top, b_bot = _vband(b, b.lines)
    min_h = min(a_bot - a_top, b_bot - b_top)
    if min_h <= 0:
        return False
    v_overlap = min(a_bot, b_bot) - max(a_top, b_top)
    return v_overlap >= 0.5 * min_h


def _build_run_interval_lookup(
    run: List[_Item],
) -> Tuple[List[_Item], List[float], List[float]]:
    """Build start-sorted items, starts, and prefix-max-end arrays for a run."""
    if all(run[k].start <= run[k + 1].start for k in range(len(run) - 1)):
        ordered = run
    else:
        ordered = sorted(run, key=lambda it: (it.start, it.end))
    starts: List[float] = []
    prefix_max_end: List[float] = []
    running_max = None
    for it in ordered:
        starts.append(it.start)
        end = it.end
        if running_max is None or end > running_max:
            running_max = end
        prefix_max_end.append(running_max)
    return ordered, starts, prefix_max_end


def _merge_colocated_runs(
    runs: List[List[_Item]],
    width_cache: Optional[_WidthCache] = None,
) -> List[List[_Item]]:
    """Merge runs with identical text when any item pair overlaps in time and geometry."""
    n = len(runs)
    if n <= 1:
        return runs

    spans = [(min(it.start for it in run), max(it.end for it in run)) for run in runs]
    order = sorted(range(n), key=lambda idx: (spans[idx][0], spans[idx][1]))
    parent = list(range(n))
    run_lookups: Dict[int, Tuple[List[_Item], List[float], List[float]]] = {}

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def _get_lookup(idx: int) -> Tuple[List[_Item], List[float], List[float]]:
        lookup = run_lookups.get(idx)
        if lookup is None:
            lookup = _build_run_interval_lookup(runs[idx])
            run_lookups[idx] = lookup
        return lookup

    def _runs_colocated(i: int, j: int) -> bool:
        if len(runs[i]) <= len(runs[j]):
            small_run = runs[i]
            large_items, large_starts, large_prefix_max_end = _get_lookup(j)
        else:
            small_run = runs[j]
            large_items, large_starts, large_prefix_max_end = _get_lookup(i)
        for a in small_run:
            pos = bisect.bisect_left(large_starts, a.end) - 1
            while pos >= 0 and large_prefix_max_end[pos] > a.start:
                b = large_items[pos]
                if b.end > a.start and _items_colocated(a, b, width_cache):
                    return True
                pos -= 1
        return False

    for oi in range(n):
        i = order[oi]
        start_i, end_i = spans[i]
        for oj in range(oi + 1, n):
            j = order[oj]
            start_j, end_j = spans[j]
            if start_j >= end_i:
                break
            if start_i >= end_j:
                continue
            ri, rj = find(i), find(j)
            if ri != rj and _runs_colocated(i, j):
                parent[rj] = ri

    components: Dict[int, List[_Item]] = {}
    for i, run in enumerate(runs):
        components.setdefault(find(i), []).extend(run)
    return list(components.values())


def _collides(
    it: _Item,
    items: List[_Item],
    n_lines: int,
    lines: List[str],
    frame_w: float,
    exclude: Optional[Set[_Item]] = None,
    *,
    item_index: Optional[_ItemIntervalIndex] = None,
    width_cache: Optional[_WidthCache] = None,
) -> bool:
    """Would ``n_lines`` lines of ``it`` land on another sign visible at the same time?"""
    if n_lines <= it.lines:
        return False
    old_top, old_bot = _vband(it, it.lines)
    new_top, new_bot = _vband(it, n_lines)
    grown_strips: List[Tuple[float, float]] = []
    if new_top < old_top:
        grown_strips.append((new_top, old_top))
    if new_bot > old_bot:
        grown_strips.append((old_bot, new_bot))
    if not grown_strips:
        return False
    width = max(_cached_text_width(l, it.fs, it.bold, width_cache) for l in lines) * it.fscx / 100.0
    x0, x1 = _hspan(it, width)
    if item_index is not None:
        return item_index.collides(it, grown_strips, x0, x1, exclude=exclude)
    for other in items:
        if other is it or (exclude and other in exclude) or other.start >= it.end or other.end <= it.start:
            continue
        o_top, o_bot = _vband(other, other.lines)
        # only the newly occupied strip(s) matter
        if not any(o_bot > grew_top and o_top < grew_bot for grew_top, grew_bot in grown_strips):
            continue
        ox0, ox1 = _hspan(other, _widest(other, width_cache))
        if ox1 > x0 and ox0 < x1:
            return True
    return False
