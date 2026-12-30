"""Regression tests for ASS sign fitting transforms and bidirectional collision checks."""

import re

import pysubs2
import pytest

from utils.ass_parser import reconstruct_ass
from utils.ass_sign_fit import (
    MIN_CONDENSE,
    MIN_FONT_FRACTION,
    SAFE_MARGIN,
    _strip_transforms,
    fit_sign_events,
    text_width,
    wrap_words,
)


def _make_subs(play_res_x: int = 1920, fontsize: float = 60.0, alignment: int = 5) -> pysubs2.SSAFile:
    subs = pysubs2.SSAFile()
    subs.info["PlayResX"] = str(play_res_x)
    subs.info["PlayResY"] = "1080"
    style = pysubs2.SSAStyle(fontname="Arial", fontsize=fontsize, alignment=alignment)
    subs.styles["Sign"] = style
    return subs


class TestStripTransforms:
    def test_strips_simple_transform(self):
        prefix = r"{\pos(960,540)\fs60\fscx100\t(0,300,\fscx0)}"
        assert _strip_transforms(prefix) == r"{\pos(960,540)\fs60\fscx100}"

    def test_strips_nested_parentheses_inside_transform(self):
        prefix = r"{\pos(960,540)\fs60\t(0,300,\clip(0,0,100,100)\fscx0)\b1}"
        assert _strip_transforms(prefix) == r"{\pos(960,540)\fs60\b1}"

    def test_strips_multiple_transforms(self):
        prefix = r"{\pos(960,540)\fs60\t(0,150,\fs80)\t(150,300,\fs0)}"
        assert _strip_transforms(prefix) == r"{\pos(960,540)\fs60}"

    def test_handles_unclosed_transform_without_error(self):
        prefix = r"{\pos(960,540)\fs60\t(0,300,\fscx0}"
        assert _strip_transforms(prefix) == r"{\pos(960,540)\fs60}"

    def test_handles_unclosed_transform_at_eof(self):
        prefix = r"{\pos(960,540)\fs60\t(0,300,\clip(0,0,100,100)"
        assert _strip_transforms(prefix) == r"{\pos(960,540)\fs60"

    def test_preserves_prefix_without_transforms(self):
        prefix = r"{\pos(960,540)\an5\fs60\fscx100\b1}"
        assert _strip_transforms(prefix) == prefix


class TestTransformTagExtraction:
    @pytest.mark.parametrize(
        "transform",
        [
            r"\t(0,300,\fscx0)",
            r"\t(0,300,\fs0)",
            r"\t(0,300,\clip(0,0,100,100)\fscx0)",
            r"\t(0,300,\clip(0,0,100,100)\fs0\b0)",
        ],
    )
    def test_animated_zero_target_does_not_abort_fitting(self, transform):
        subs = _make_subs(play_res_x=1920, fontsize=80.0, alignment=5)
        text = "Πολύ Μεγάλη Μεταφρασμένη Επιγραφή Που Ξεπερνάει Το Πλάτος Της Οθόνης Κατά Πολύ"
        prefix = rf"{{\pos(960,540)\an5\fs80\fscx100{transform}}}"
        ev = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=prefix + text)
        subs.events = [ev]

        changed = fit_sign_events(subs, [(ev, prefix, text, "", 0, 3000)])

        assert changed == 1
        # Original animation prefix must be preserved verbatim.
        assert ev.text.startswith(prefix)
        assert transform in ev.text
        # Sign must have been fitted (either wrapped or condensed).
        body = ev.text[len(prefix):]
        assert (r"\N" in body) or (r"\fscx" in body)

    def test_unclosed_transform_still_fits_and_does_not_raise(self):
        subs = _make_subs(play_res_x=1920, fontsize=80.0, alignment=5)
        text = "Πολύ Μεγάλη Μεταφρασμένη Επιγραφή Που Ξεπερνάει Το Πλάτος Της Οθόνης Κατά Πολύ"
        prefix = r"{\pos(960,540)\an5\fs80\t(0,300,\fscx0}"
        ev = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=prefix + text)
        subs.events = [ev]

        changed = fit_sign_events(subs, [(ev, prefix, text, "", 0, 3000)])

        assert changed == 1
        assert ev.text.startswith(prefix)

    @pytest.mark.parametrize("zero_tag", [r"\fs0", r"\fscx0"])
    def test_static_zero_width_remains_untouched(self, zero_tag):
        subs = _make_subs(play_res_x=1920, fontsize=80.0, alignment=5)
        text = "Πολύ Μεγάλη Μεταφρασμένη Επιγραφή Που Ξεπερνάει Το Πλάτος Της Οθόνης Κατά Πολύ"
        prefix = rf"{{\pos(960,540)\an5{zero_tag}}}"
        ev = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=prefix + text)
        subs.events = [ev]

        changed = fit_sign_events(subs, [(ev, prefix, text, "", 0, 3000)])

        assert changed == 0
        assert ev.text == prefix + text


class TestMiddleAlignedBidirectionalCollisions:
    @pytest.mark.parametrize(
        "an,x",
        [
            (4, 120),   # middle-left
            (5, 960),   # middle-center
            (6, 1800),  # middle-right
        ],
    )
    @pytest.mark.parametrize("neighbor_offset_y", [-90, 90])
    def test_middle_aligned_sign_condenses_when_colliding_above_or_below(self, an, x, neighbor_offset_y):
        """Middle-aligned signs expand both up and down; a simultaneous neighbor in either
        growth strip must block wrapping and force horizontal condensing instead."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=an)
        # Single-line height = 60 * 1.2 = 72px -> 1-line band around y=500 is [464, 536].
        # 2-line band around y=500 is [428, 572], so growth strips are [428, 464] (up)
        # and [536, 572] (down). A neighbor at y=500 ± 90 with 1-line band [y-36, y+36]
        # occupies [374, 446] (overlapping [428, 464]) or [554, 626] (overlapping [536, 572]).
        long_text = (
            "Αυτή Είναι Μια Πολύ Μεγάλη Μεταφρασμένη Επιγραφή Που Δεν Χωράει Σε Μία Γραμμή "
            "Και Θα Τυλιγόταν Αν Δεν Υπήρχε Άλλη Επιγραφή Δίπλα"
        )
        neighbor_text = "Γειτονική Επιγραφή Στην Ίδια Στήλη"

        main_prefix = rf"{{\pos({x},500)\an{an}\fs60}}"
        neighbor_prefix = rf"{{\pos({x},{500 + neighbor_offset_y})\an{an}\fs60}}"

        ev_main = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=main_prefix + long_text)
        ev_neighbor = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=neighbor_prefix + neighbor_text)
        subs.events = [ev_main, ev_neighbor]

        raw_items = [
            (ev_main, main_prefix, long_text, "", 0, 3000),
            (ev_neighbor, neighbor_prefix, neighbor_text, "", 0, 3000),
        ]

        changed = fit_sign_events(subs, raw_items)

        assert changed >= 1
        main_body = ev_main.text[len(main_prefix):]
        assert r"\N" not in main_body, f"Expected condense instead of wrap for \\an{an}, offset={neighbor_offset_y}"
        assert r"\fscx" in main_body

    def test_middle_aligned_sign_wraps_when_neighbor_only_overlaps_original_band(self):
        """A simultaneous sign occupying only the original single-line vertical band
        does not overlap either newly occupied growth strip and must not block wrapping."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=5)
        long_text = (
            "Αυτή Είναι Μια Πολύ Μεγάλη Μεταφρασμένη Επιγραφή Που Δεν Χωράει Σε Μία Γραμμή "
            "Και Πρέπει Να Τυλιχτεί Κανονικά Σε Δύο Γραμμές"
        )
        # Main sign at y=500, fs=60 -> original 1-line band [464, 536].
        # Small sign at y=500, fs=20 -> 1-line band [488, 512], strictly inside [464, 536].
        main_prefix = r"{\pos(960,500)\an5\fs60}"
        inner_prefix = r"{\pos(960,500)\an5\fs20}"

        ev_main = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=main_prefix + long_text)
        ev_inner = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=inner_prefix + "Μικρό")
        subs.events = [ev_main, ev_inner]

        changed = fit_sign_events(
            subs,
            [
                (ev_main, main_prefix, long_text, "", 0, 3000),
                (ev_inner, inner_prefix, "Μικρό", "", 0, 3000),
            ],
        )

        assert changed == 1
        main_body = ev_main.text[len(main_prefix):]
        assert r"\N" in main_body
        assert r"\fscx" not in main_body

    def test_middle_aligned_sign_wraps_when_below_neighbor_is_horizontally_disjoint(self):
        """A simultaneous sign below a middle-aligned sign that does not overlap
        horizontally must still allow wrapping."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=5)
        # Center-anchored at x=1400 -> room = 2 * (1920 * 0.96 - 1400) = 886.4px,
        # so any wrapped line stays strictly within [956.8, 1843.2] regardless of font.
        # Neighbor is left-anchored at x=100 with short text, staying well left of x=956.8.
        long_text = "Μεγάλη Μεταφρασμένη Επιγραφή Που Τυλίγεται Σε Δύο Γραμμές"
        main_prefix = r"{\pos(1400,500)\an5\fs60}"
        disjoint_prefix = r"{\pos(100,590)\an4\fs60}"

        ev_main = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=main_prefix + long_text)
        ev_disjoint = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=disjoint_prefix + "ΟΚ")
        subs.events = [ev_main, ev_disjoint]

        changed = fit_sign_events(
            subs,
            [
                (ev_main, main_prefix, long_text, "", 0, 3000),
                (ev_disjoint, disjoint_prefix, "ΟΚ", "", 0, 3000),
            ],
        )

        assert changed == 1
        main_body = ev_main.text[len(main_prefix):]
        assert r"\N" in main_body
        assert r"\fscx" not in main_body


class TestCondensingFloorBelowMinCondense:
    def test_fscx50_does_not_widen_and_falls_back_to_bounded_fs(self):
        """A sign authored below MIN_CONDENSE (\\fscx50) must never widen to \\fscx62
        and should fall back to \\fs bounded by MIN_FONT_FRACTION."""
        subs = _make_subs(play_res_x=640, fontsize=60.0, alignment=5)
        # Single long token cannot wrap at word boundaries, forcing the condense path.
        text = "ΑΔΙΑΣΠΑΣΤΗΠΟΛΥΜΕΓΑΛΗΕΠΙΓΡΑΦΗΠΟΥΔΕΝΧΩΡΑΕΙΣΕΜΙΑΓΡΑΜΜΗ"
        prefix = r"{\pos(320,200)\an5\fs60\fscx50}"
        ev = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=prefix + text)
        subs.events = [ev]

        changed = fit_sign_events(subs, [(ev, prefix, text, "", 0, 3000)])

        assert changed == 1
        assert ev.text.startswith(prefix)
        body = ev.text[len(prefix):]
        fscx_m = re.search(r"\\fscx(\d+)", body)
        fs_m = re.search(r"\\fs(\d+)", body)
        assert fscx_m is not None
        assert int(fscx_m.group(1)) <= 50
        assert int(fscx_m.group(1)) < MIN_CONDENSE
        assert fs_m is not None
        assert int(fs_m.group(1)) >= int(60 * MIN_FONT_FRACTION)
        assert int(fs_m.group(1)) < 60

    def test_zero_fscx_frame_in_group_preserves_authored_text(self):
        """A frame with \\fscx0 in an overflowing group keeps its exact authored text."""
        subs = _make_subs(play_res_x=640, fontsize=60.0, alignment=5)
        text = "ΑΔΙΑΣΠΑΣΤΗΠΟΛΥΜΕΓΑΛΗΕΠΙΓΡΑΦΗΠΟΥΔΕΝΧΩΡΑΕΙ"
        p0 = r"{\pos(320,200)\an5\fs60\fscx0}"
        p1 = r"{\pos(320,200)\an5\fs60\fscx100}"
        ev0 = pysubs2.SSAEvent(start=0, end=100, style="Sign", text=p0 + text)
        ev1 = pysubs2.SSAEvent(start=100, end=200, style="Sign", text=p1 + text)
        subs.events = [ev0, ev1]

        changed = fit_sign_events(
            subs,
            [
                (ev0, p0, text, "", 0, 100),
                (ev1, p1, text, "", 100, 200),
            ],
        )

        assert changed == 1
        assert ev0.text == p0 + text
        assert r"\fscx" in ev1.text[len(p1):]


class TestPanningAndZoomingGroups:
    def test_panning_group_with_offscreen_edge_frames_still_fits(self):
        """An off-screen frame (room <= 0) must not abort fitting for on-screen frames."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=5)
        text = "Πολύ Μεγάλη Μεταφρασμένη Επιγραφή Που Ξεπερνάει Το Πλάτος Της Οθόνης Κατά Πολύ"
        # x=20 and x=1900 are outside SAFE_MARGIN (76.8px on each side), so room <= 0.
        # x=960 is centered on-screen and overflows horizontally.
        xs = [20, 960, 1900]
        raw_items = []
        events = []
        for idx, x in enumerate(xs):
            prefix = rf"{{\pos({x},540)\an5\fs60}}"
            ev = pysubs2.SSAEvent(start=idx * 100, end=(idx + 1) * 100, style="Sign", text=prefix + text)
            events.append(ev)
            raw_items.append((ev, prefix, text, "", ev.start, ev.end))
        subs.events = events

        changed = fit_sign_events(subs, raw_items)

        assert changed == 3
        bodies = [ev.text[ev.text.find("}") + 1:] for ev in events]
        assert len(set(bodies)) == 1
        assert (r"\N" in bodies[0]) or (r"\fscx" in bodies[0])

    def test_panning_group_all_offscreen_remains_untouched(self):
        """If every frame in a panning group lies off-screen (room <= 0), preserve authored text."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=5)
        text = "Πολύ Μεγάλη Μεταφρασμένη Επιγραφή Που Ξεπερνάει Το Πλάτος Της Οθόνης Κατά Πολύ"
        xs = [-50, 20, 1900, 2000]
        raw_items = []
        originals = []
        events = []
        for idx, x in enumerate(xs):
            prefix = rf"{{\pos({x},540)\an5\fs60}}"
            ev = pysubs2.SSAEvent(start=idx * 100, end=(idx + 1) * 100, style="Sign", text=prefix + text)
            events.append(ev)
            originals.append(ev.text)
            raw_items.append((ev, prefix, text, "", ev.start, ev.end))
        subs.events = events

        changed = fit_sign_events(subs, raw_items)

        assert changed == 0
        assert [ev.text for ev in events] == originals

    def test_zooming_group_wraps_for_largest_scale(self):
        """A zooming group (\\fscx50 -> \\fscx150) must compute wrap limit from the worst-case
        (\\fscx150) frame rather than only the first (\\fscx50) frame."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=5)
        # Room at x=960 is 1920 * (1 - 2 * SAFE_MARGIN) = 1766.4px.
        # Choose text that fits comfortably at fscx=50 and fscx=100, but overflows at fscx=150.
        text = "Κεντρική Επιγραφή Σταθμού Τρένων Βόρειας Πόλης"
        room = 1920.0 * (1.0 - 2.0 * SAFE_MARGIN)
        w100 = text_width(text, 60.0, False)
        while w100 * 1.5 <= room:
            text += " Επιπλέον"
            w100 = text_width(text, 60.0, False)
        assert w100 * 0.5 < room < w100 * 1.5

        p1 = r"{\pos(960,540)\an5\fs60\fscx50}"
        p2 = r"{\pos(960,540)\an5\fs60\fscx150}"
        ev1 = pysubs2.SSAEvent(start=0, end=100, style="Sign", text=p1 + text)
        ev2 = pysubs2.SSAEvent(start=100, end=200, style="Sign", text=p2 + text)
        subs.events = [ev1, ev2]

        changed = fit_sign_events(
            subs,
            [
                (ev1, p1, text, "", 0, 100),
                (ev2, p2, text, "", 100, 200),
            ],
        )

        assert changed == 2
        body1 = ev1.text[len(p1):]
        body2 = ev2.text[len(p2):]
        assert body1 == body2
        assert r"\N" in body1
        assert r"\fscx" not in body1
        # Every wrapped line must fit inside room even at the fscx=150 frame.
        for line in body1.split(r"\N"):
            assert text_width(line, 60.0, False) * 1.5 <= room


class TestMoveAndOverrideTagParsing:
    @pytest.mark.parametrize(
        "move_tag",
        [
            r"\move(960,540,1750,540)",
            r"\move(960,540,1750,540,0,2000)",
        ],
    )
    def test_move_destination_overflow_fits_and_preserves_prefix(self, move_tag):
        """\\move must evaluate horizontal room at both start and destination positions."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=5)
        # At x1=960 room is 1766.4px (fits easily); at x2=1750 room is 2*(1843.2-1750)=186.4px (overflows).
        text = "Επιγραφή Που Μετακινείται"
        prefix = rf"{{{move_tag}\an5\fs60}}"
        ev = pysubs2.SSAEvent(start=0, end=2000, style="Sign", text=prefix + text)
        subs.events = [ev]

        changed = fit_sign_events(subs, [(ev, prefix, text, "", 0, 2000)])

        assert changed == 1
        assert ev.text.startswith(prefix)
        body = ev.text[len(prefix):]
        assert (r"\N" in body) or (r"\fscx" in body)

    def test_multiple_an_tags_use_last_alignment(self):
        """With multiple \\an tags (e.g. {\\an7\\an9}), the last tag governs alignment."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=5)
        text = "Πινακίδα Δεξιάς Στοίχισης"
        # At x=1750:
        #   \an7 (left)  -> room = 1843.2 - 1750 = 93.2px (overflows!)
        #   \an9 (right) -> room = 1750 - 76.8 = 1673.2px (fits easily!)
        prefix_fits = r"{\pos(1750,100)\an7\an9\fs60}"
        ev_fits = pysubs2.SSAEvent(start=0, end=2000, style="Sign", text=prefix_fits + text)
        subs.events = [ev_fits]

        changed_fits = fit_sign_events(subs, [(ev_fits, prefix_fits, text, "", 0, 2000)])
        assert changed_fits == 0
        assert ev_fits.text == prefix_fits + text

        # Reversed order {\an9\an7} at x=1750 -> last tag is \an7 (room 93.2px -> must fit).
        prefix_overflow = r"{\pos(1750,100)\an9\an7\fs60}"
        ev_overflow = pysubs2.SSAEvent(start=0, end=2000, style="Sign", text=prefix_overflow + text)
        subs.events = [ev_overflow]

        changed_overflow = fit_sign_events(subs, [(ev_overflow, prefix_overflow, text, "", 0, 2000)])
        assert changed_overflow == 1
        assert ev_overflow.text.startswith(prefix_overflow)

    @pytest.mark.parametrize(
        "bold_tag,expected_bold",
        [
            (r"\b0", False),
            (r"\b1", True),
            (r"\b400", False),
            (r"\b600", True),
            (r"\b700", True),
            (r"\b700\b400", False),
            (r"\b400\b700", True),
        ],
    )
    def test_numeric_bold_weights_evaluated_correctly(self, monkeypatch, bold_tag, expected_bold):
        """\\b1 and numeric weights >= 600 (e.g. \\b700) evaluate as bold; \\b0 and \\b400 as regular."""
        import utils.ass_sign_fit as mod

        seen_bold = []

        def fake_text_width(text: str, fs: float, bold: bool = False) -> float:
            seen_bold.append(bold)
            # Make bold measurably wider than regular so overflow depends on bold flag.
            return len(text) * fs * (0.75 if bold else 0.50)

        monkeypatch.setattr(mod, "text_width", fake_text_width)

        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        text = "ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥ"  # 20 chars -> reg=600px, bold=900px
        # Room for left-aligned x=1100 is 1920*0.96 - 1100 = 743.2px (between 600 and 900).
        prefix = rf"{{\pos(1100,100)\an7\fs60{bold_tag}}}"
        ev = pysubs2.SSAEvent(start=0, end=2000, style="Sign", text=prefix + text)
        subs.events = [ev]

        changed = fit_sign_events(subs, [(ev, prefix, text, "", 0, 2000)])

        assert seen_bold and all(b is expected_bold for b in seen_bold)
        assert changed == (1 if expected_bold else 0)


class TestStackedSignLayers:
    def test_offset_multi_style_stacked_pair_wraps_identically(self):
        """A 3px-offset Sign-Border and Sign-Fill pair must merge into one group,
        ignore each other in collision checks, and wrap identically."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        subs.styles["Sign-Border"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)
        subs.styles["Sign-Fill"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)

        text = "Department of Strategic Operations"
        # Left-aligned at x=1300 -> room = 1920*0.96 - 1300 = 543.2px, forcing a 2-3 line wrap (<= MAX_LINES).
        # 3px vertical/horizontal offset previously caused Sign-Border to collide with Sign-Fill.
        p_border = r"{\pos(1300,200)\an7\fs60}"
        p_fill = r"{\pos(1303,203)\an7\fs60}"
        ev_border = pysubs2.SSAEvent(start=0, end=3000, style="Sign-Border", text=p_border + text)
        ev_fill = pysubs2.SSAEvent(start=0, end=3000, style="Sign-Fill", text=p_fill + text)
        subs.events = [ev_border, ev_fill]

        changed = fit_sign_events(
            subs,
            [
                (ev_border, p_border, text, "", 0, 3000),
                (ev_fill, p_fill, text, "", 0, 3000),
            ],
        )

        assert changed == 2
        body_border = ev_border.text[len(p_border):]
        body_fill = ev_fill.text[len(p_fill):]
        assert body_border == body_fill
        assert r"\N" in body_border
        assert r"\fscx" not in body_border

    def test_three_layer_stacked_sign_wraps_identically(self):
        """A 3-layer sign (border, shadow, fill) with distinct styles and offsets
        must merge into a single group and wrap identically."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        for name in ("Sign-Border", "Sign-Shadow", "Sign-Fill"):
            subs.styles[name] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)

        text = "Κεντρική Διεύθυνση Στρατηγικών Επιχειρήσεων"
        p_border = r"{\pos(1000,200)\an7\fs60}"
        p_fill = r"{\pos(1002,202)\an7\fs60}"
        p_shadow = r"{\pos(1006,206)\an7\fs60}"
        ev_border = pysubs2.SSAEvent(start=0, end=3000, style="Sign-Border", text=p_border + text)
        ev_fill = pysubs2.SSAEvent(start=0, end=3000, style="Sign-Fill", text=p_fill + text)
        ev_shadow = pysubs2.SSAEvent(start=0, end=3000, style="Sign-Shadow", text=p_shadow + text)
        subs.events = [ev_border, ev_fill, ev_shadow]

        changed = fit_sign_events(
            subs,
            [
                (ev_border, p_border, text, "", 0, 3000),
                (ev_fill, p_fill, text, "", 0, 3000),
                (ev_shadow, p_shadow, text, "", 0, 3000),
            ],
        )

        assert changed == 3
        bodies = [
            ev_border.text[len(p_border):],
            ev_fill.text[len(p_fill):],
            ev_shadow.text[len(p_shadow):],
        ]
        assert len(set(bodies)) == 1
        assert r"\N" in bodies[0]
        assert r"\fscx" not in bodies[0]

    def test_stacked_sign_condenses_together_when_blocked_by_third_sign(self):
        """When an unrelated third simultaneous sign occupies the wrap growth strip,
        all stacked layers must condense together consistently."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        subs.styles["Sign-Border"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)
        subs.styles["Sign-Fill"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)
        subs.styles["Sign-Other"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)

        text = "Department of Strategic Operations"
        # 1-line height = 72px -> band [200, 272]; wrapping grows into [272, 344+].
        # Unrelated sign at y=280 occupies [280, 352] directly in the growth strip.
        p_border = r"{\pos(1300,200)\an7\fs60}"
        p_fill = r"{\pos(1303,203)\an7\fs60}"
        p_other = r"{\pos(1300,280)\an7\fs60}"
        ev_border = pysubs2.SSAEvent(start=0, end=3000, style="Sign-Border", text=p_border + text)
        ev_fill = pysubs2.SSAEvent(start=0, end=3000, style="Sign-Fill", text=p_fill + text)
        ev_other = pysubs2.SSAEvent(start=0, end=3000, style="Sign-Other", text=p_other + "Άλλη Γραμμή")
        subs.events = [ev_border, ev_fill, ev_other]

        changed = fit_sign_events(
            subs,
            [
                (ev_border, p_border, text, "", 0, 3000),
                (ev_fill, p_fill, text, "", 0, 3000),
                (ev_other, p_other, "Άλλη Γραμμή", "", 0, 3000),
            ],
        )

        assert changed == 2
        body_border = ev_border.text[len(p_border):]
        body_fill = ev_fill.text[len(p_fill):]
        assert body_border == body_fill
        assert r"\N" not in body_border
        assert r"\fscx" in body_border

    def test_stacked_multi_layer_panning_runs_merge_and_match(self):
        """Multi-frame panning runs across border and fill styles must merge into one
        group so every frame of every layer gets the exact same layout."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        subs.styles["Sign-Border"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)
        subs.styles["Sign-Fill"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)

        text = "Department of Strategic Operations"
        xs = [900, 1050, 1200, 1300]
        raw_items = []
        events = []
        for idx, x in enumerate(xs):
            start, end = idx * 100, (idx + 1) * 100
            p_b = rf"{{\pos({x},200)\an7\fs60}}"
            p_f = rf"{{\pos({x + 3},203)\an7\fs60}}"
            ev_b = pysubs2.SSAEvent(start=start, end=end, style="Sign-Border", text=p_b + text)
            ev_f = pysubs2.SSAEvent(start=start, end=end, style="Sign-Fill", text=p_f + text)
            events.extend([ev_b, ev_f])
            raw_items.append((ev_b, p_b, text, "", start, end))
            raw_items.append((ev_f, p_f, text, "", start, end))
        subs.events = events

        changed = fit_sign_events(subs, raw_items)

        assert changed == len(events)
        bodies = [ev.text[ev.text.find("}") + 1:] for ev in events]
        assert len(set(bodies)) == 1
        assert r"\N" in bodies[0]
        assert r"\fscx" not in bodies[0]

    def test_distant_identical_text_signs_remain_independent(self):
        """Two distinct simultaneous signs with identical text at separate screen
        positions (or adjacent table rows) must not merge into one fitting group."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        subs.styles["Sign-Left"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)
        subs.styles["Sign-Right"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)

        # Text fits comfortably at x=100 (room ~1743px) but overflows at x=1300 (room ~543px).
        text = "Department of Strategic Operations"
        p_left = r"{\pos(100,100)\an7\fs60}"
        p_right = r"{\pos(1300,600)\an7\fs60}"
        ev_left = pysubs2.SSAEvent(start=0, end=3000, style="Sign-Left", text=p_left + text)
        ev_right = pysubs2.SSAEvent(start=0, end=3000, style="Sign-Right", text=p_right + text)
        subs.events = [ev_left, ev_right]

        changed = fit_sign_events(
            subs,
            [
                (ev_left, p_left, text, "", 0, 3000),
                (ev_right, p_right, text, "", 0, 3000),
            ],
        )

        assert changed == 1
        assert ev_left.text == p_left + text
        right_body = ev_right.text[len(p_right):]
        assert r"\N" in right_body

    def test_adjacent_table_rows_with_identical_text_do_not_merge(self):
        """Two stacked table rows with identical text and vertical overlap < 50%
        must stay separate so the upper row detects the lower row as a collision."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        subs.styles["Row-1"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)
        subs.styles["Row-2"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)

        text = "Department of Strategic Operations"
        # 1-line height = 72px: Row-1 at y=200 -> [200, 272], Row-2 at y=280 -> [280, 352] (0% overlap).
        # Row-1 cannot wrap without colliding into Row-2, while Row-2 has open space below and can wrap.
        p_row1 = r"{\pos(1300,200)\an7\fs60}"
        p_row2 = r"{\pos(1300,280)\an7\fs60}"
        ev_row1 = pysubs2.SSAEvent(start=0, end=3000, style="Row-1", text=p_row1 + text)
        ev_row2 = pysubs2.SSAEvent(start=0, end=3000, style="Row-2", text=p_row2 + text)
        subs.events = [ev_row1, ev_row2]

        changed = fit_sign_events(
            subs,
            [
                (ev_row1, p_row1, text, "", 0, 3000),
                (ev_row2, p_row2, text, "", 0, 3000),
            ],
        )

        assert changed == 2
        row1_body = ev_row1.text[len(p_row1):]
        row2_body = ev_row2.text[len(p_row2):]
        assert r"\N" not in row1_body
        assert r"\fscx" in row1_body
        assert r"\N" in row2_body
        assert r"\fscx" not in row2_body

    @pytest.mark.parametrize(
        "zero_prefix",
        [
            r"{\pos(1300,200)\an7\fs60\fscx0}",
            r"{\pos(1303,203)\an7\fs60\fscx0}",
            r"{\pos(1300,200)\an7\fs0}",
        ],
    )
    def test_zero_width_stacked_layer_untouched_and_does_not_block_sibling(self, zero_prefix):
        """A stacked layer with \\fscx0 or \\fs0 must remain untouched while being
        excluded from blocking its visible sibling layer from wrapping."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        subs.styles["Sign-Hidden"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)
        subs.styles["Sign-Fill"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)

        text = "Department of Strategic Operations"
        p_fill = r"{\pos(1300,200)\an7\fs60}"
        ev_hidden = pysubs2.SSAEvent(start=0, end=3000, style="Sign-Hidden", text=zero_prefix + text)
        ev_fill = pysubs2.SSAEvent(start=0, end=3000, style="Sign-Fill", text=p_fill + text)
        subs.events = [ev_hidden, ev_fill]

        changed = fit_sign_events(
            subs,
            [
                (ev_hidden, zero_prefix, text, "", 0, 3000),
                (ev_fill, p_fill, text, "", 0, 3000),
            ],
        )

        assert changed == 1
        assert ev_hidden.text == zero_prefix + text
        fill_body = ev_fill.text[len(p_fill):]
        assert r"\N" in fill_body
        assert r"\fscx" not in fill_body


class TestAssTextNormalizationBeforeSignFit:
    @staticmethod
    def _sample_ass_doc(
        event_text: str,
        *,
        play_res_x: int = 1920,
        fontsize: int = 60,
        alignment: int = 5,
    ) -> str:
        return (
            "[Script Info]\n"
            "ScriptType: v4.00+\n"
            f"PlayResX: {play_res_x}\n"
            "PlayResY: 1080\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
            "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            f"Style: Sign,Arial,{fontsize},&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
            f"0,0,0,0,100,100,0,0,1,2,0,{alignment},10,10,10,1\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            f"Dialogue: 0,0:00:01.00,0:00:04.00,Sign,,0,0,0,,{event_text}\n"
        )

    @pytest.mark.parametrize("sep", [r"\N", r"\n", "\r\n", "\n"])
    def test_wrap_words_normalizes_line_breaks_identically(self, sep):
        text = f"Alpha Beta{sep}Gamma Delta"
        expected = wrap_words("Alpha Beta\nGamma Delta", 60.0, False, 1000.0)
        assert wrap_words(text, 60.0, False, 1000.0) == expected == ["Alpha Beta", "Gamma Delta"]

    def test_wrap_words_normalizes_hard_space_and_leaked_tags(self):
        # \h must act as a word separator so wrapping can split across it.
        limit = text_width("Department", 60.0, False) + 10.0
        assert wrap_words(r"Department\hOperations", 60.0, False, limit) == ["Department", "Operations"]

        # Closed and unclosed override tags must be stripped before measuring;
        # plain non-override braces must preserve their inner word.
        assert wrap_words(r"{\c&H00FF00&\fs90}Alpha Beta", 60.0, False, 1000.0) == ["Alpha Beta"]
        assert wrap_words(r"{\fs90\c&H00FF00&Alpha Beta", 60.0, False, 1000.0) == ["Alpha Beta"]
        assert wrap_words("a {b} c", 60.0, False, 1000.0) == ["a b c"]

    @pytest.mark.parametrize("sep", [r"\N", r"\n", "\r\n"])
    def test_fit_sign_events_multiline_escapes_that_fit_remain_untouched(self, sep):
        """A two-line sign whose lines each fit individually must not be re-wrapped or
        condensed just because the input uses \\N, \\n, or \\r\\n."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=5)
        line1 = "Central Station"
        line2 = "North Entrance"
        # Room at x=1500 is 2 * (1920*0.96 - 1500) = 686.4px:
        # each line fits individually, while combined on one line they overflow.
        room = 2.0 * (1920.0 * (1.0 - SAFE_MARGIN) - 1500.0)
        assert text_width(line1, 60.0, False) < room
        assert text_width(line2, 60.0, False) < room
        assert text_width(f"{line1} {line2}", 60.0, False) > room

        prefix = r"{\pos(1500,540)\an5\fs60}"
        raw_text = f"{line1}{sep}{line2}"
        ev = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=prefix + raw_text)
        subs.events = [ev]

        changed = fit_sign_events(subs, [(ev, prefix, raw_text, "", 0, 3000)])

        assert changed == 0
        assert ev.text == prefix + raw_text

    def test_fit_sign_events_hard_space_wraps_instead_of_condensing(self):
        """Words separated by \\h must be treated as space-separated words for wrapping."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        # Room at x=1400 is 1920*0.96 - 1400 = 443.2px; each word fits, together they overflow.
        text_h = r"Department\hOperations"
        prefix = r"{\pos(1400,200)\an7\fs60}"
        ev = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=prefix + text_h)
        subs.events = [ev]

        changed = fit_sign_events(subs, [(ev, prefix, text_h, "", 0, 3000)])

        assert changed == 1
        body = ev.text[len(prefix):]
        assert body == r"Department\NOperations"
        assert r"\fscx" not in body

    def test_fit_sign_events_parity_between_literal_newline_and_ass_newline(self):
        """Literal \\n and ASS \\N inputs must produce identical fitting outcomes."""
        line1 = "Department of Strategic Operations"
        line2 = "Central Command"
        prefix = r"{\pos(1150,200)\an7\fs60}"

        subs_nl = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        ev_nl = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=prefix + f"{line1}\\N{line2}")
        subs_nl.events = [ev_nl]
        changed_nl = fit_sign_events(subs_nl, [(ev_nl, prefix, f"{line1}\n{line2}", "", 0, 3000)])

        subs_ass = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        ev_ass = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=prefix + f"{line1}\\N{line2}")
        subs_ass.events = [ev_ass]
        changed_ass = fit_sign_events(subs_ass, [(ev_ass, prefix, f"{line1}\\N{line2}", "", 0, 3000)])

        assert changed_nl == changed_ass == 1
        assert ev_nl.text == ev_ass.text
        assert r"\fscx" not in ev_nl.text

    @pytest.mark.parametrize(
        "leaked_text",
        [
            r"{\pos(960,540)\an5\fs80\c&H00FF00&\fnSomeVeryLongFontName}OPEN",
            r"{\fs80\c&H00FF00&\bord4\shad2\fscx120OPEN",
        ],
    )
    def test_fit_sign_events_leaked_override_tags_do_not_trigger_false_condense(self, leaked_text):
        """Leaked closed or unclosed override tags must be stripped before measuring width."""
        subs = _make_subs(play_res_x=640, fontsize=60.0, alignment=5)
        # Room at x=320 is 640 * 0.92 = 588.8px: "OPEN" fits easily, whereas the raw tag
        # string is a single long token that would previously trigger {\fscx62\fs43}.
        prefix = r"{\pos(320,200)\an5\fs60}"
        ev = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=prefix + "OPEN")
        subs.events = [ev]

        changed = fit_sign_events(subs, [(ev, prefix, leaked_text, "", 0, 3000)])

        assert changed == 0
        assert ev.text == prefix + "OPEN"

    @pytest.mark.parametrize(
        "tags_only",
        [
            r"{\i1}{\b1}",
            r"  {\an5\fs60\c&HFFFFFF&}  ",
            r"{\fs60\c&H00FF00&",
        ],
    )
    def test_fit_sign_events_skips_tags_only_text_without_injecting_scale(self, tags_only):
        """If stripping leaked override tags leaves empty or whitespace-only text,
        fit_sign_events must skip the item without injecting \\fscx or \\fs."""
        subs = _make_subs(play_res_x=640, fontsize=60.0, alignment=5)
        prefix = r"{\pos(320,200)\an5\fs60}"
        ev = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=prefix)
        subs.events = [ev]

        changed = fit_sign_events(subs, [(ev, prefix, tags_only, "", 0, 3000)])

        assert changed == 0
        assert ev.text == prefix
        assert r"\fscx" not in ev.text
        assert ev.text.count(r"\fs") == 1

    def test_fit_sign_events_preserves_words_in_non_override_braces(self):
        """Plain non-override braces like 'a {b} c' must keep their inner words."""
        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        # Room at x=1400 is 443.2px; text overflows so it wraps and rewrites ev.text.
        text = "Department {Special} Operations"
        prefix = r"{\pos(1400,200)\an7\fs60}"
        ev = pysubs2.SSAEvent(start=0, end=3000, style="Sign", text=prefix + text)
        subs.events = [ev]

        changed = fit_sign_events(subs, [(ev, prefix, text, "", 0, 3000)])

        assert changed == 1
        body = ev.text[len(prefix):]
        assert "Special" in body
        assert "{" not in body and "}" not in body
        assert r"\N" in body

    @pytest.mark.parametrize("use_metadata", [True, False])
    @pytest.mark.parametrize("sep", [r"\N", r"\n", "\r\n", "\n"])
    def test_reconstruct_ass_fitting_two_line_sign_not_oversplit(self, use_metadata, sep):
        """Both reconstruct_ass branches must pass sanitized plain text to sign fitting so a
        fitting two-line sign with \\N, \\n, or \\r\\n stays two lines instead of splitting."""
        prefix = r"{\pos(1500,540)\an5\fs60}"
        orig_doc = self._sample_ass_doc(f"{prefix}Original Sign")
        line1 = "Central Station"
        line2 = "North Entrance"
        translated = f"{line1}{sep}{line2}"

        entry = {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:04,000",
            "original": "Original Sign",
            "translated": translated,
        }
        if use_metadata:
            entry["_ass"] = {
                "index": 0,
                "translatable": True,
                "kind": "sign",
                "prefix_tags": prefix,
                "suffix_tags": "",
                "start_ms": 1000,
                "end_ms": 4000,
            }

        out = reconstruct_ass([entry], original_content=orig_doc)
        subs = pysubs2.SSAFile.from_string(out, format_="ass")
        assert len(subs.events) == 1
        ev_text = subs.events[0].text
        assert ev_text.startswith(prefix)
        body = ev_text[len(prefix):]
        expected_sep = r"\n" if sep == r"\n" else r"\N"
        assert body == f"{line1}{expected_sep}{line2}"
        assert r"\fscx" not in body

    @pytest.mark.parametrize("use_metadata", [True, False])
    @pytest.mark.parametrize(
        "leaked_translated",
        [
            r"{\pos(320,200)\an5\fs80\c&H00FF00&\fnSomeVeryLongFontName}OPEN",
            r"{\fs80\c&H00FF00&\bord4\shad2\fscx120OPEN",
        ],
    )
    def test_reconstruct_ass_leaked_override_tags_do_not_shrink_fitting_sign(
        self, use_metadata, leaked_translated
    ):
        """Both reconstruct_ass branches must strip leaked override tags before sign fitting
        so a short fitting sign is not shrunk with \\fscx / \\fs."""
        prefix = r"{\pos(320,200)\an5\fs60}"
        orig_doc = self._sample_ass_doc(f"{prefix}Sign", play_res_x=640)

        entry = {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:04,000",
            "original": "Sign",
            "translated": leaked_translated,
        }
        if use_metadata:
            entry["_ass"] = {
                "index": 0,
                "translatable": True,
                "kind": "sign",
                "prefix_tags": prefix,
                "suffix_tags": "",
                "start_ms": 1000,
                "end_ms": 4000,
            }

        out = reconstruct_ass([entry], original_content=orig_doc)
        subs = pysubs2.SSAFile.from_string(out, format_="ass")
        assert len(subs.events) == 1
        assert subs.events[0].text == prefix + "OPEN"

    @pytest.mark.parametrize("use_metadata", [True, False])
    def test_reconstruct_ass_tags_only_sign_does_not_inject_scale(self, use_metadata):
        """Tags-only translation must leave empty body without injecting \\fscx or \\fs."""
        prefix = r"{\pos(320,200)\an5\fs60}"
        orig_doc = self._sample_ass_doc(f"{prefix}Sign", play_res_x=640)

        entry = {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:04,000",
            "original": "Sign",
            "translated": r"{\c&H00FF00&\fs80}",
        }
        if use_metadata:
            entry["_ass"] = {
                "index": 0,
                "translatable": True,
                "kind": "sign",
                "prefix_tags": prefix,
                "suffix_tags": "",
                "start_ms": 1000,
                "end_ms": 4000,
            }

        out = reconstruct_ass([entry], original_content=orig_doc)
        subs = pysubs2.SSAFile.from_string(out, format_="ass")
        assert len(subs.events) == 1
        assert subs.events[0].text == prefix

    def test_reconstruct_ass_parity_between_literal_newline_and_ass_newline(self):
        """reconstruct_ass must produce identical output for literal \\n and ASS \\N signs."""
        prefix = r"{\pos(1150,200)\an7\fs60}"
        orig_doc = self._sample_ass_doc(f"{prefix}Original Sign", alignment=7)
        line1 = "Department of Strategic Operations"
        line2 = "Central Command"

        def _run(translated: str) -> str:
            entry = {
                "id": "1",
                "timecode": "00:00:01,000 --> 00:00:04,000",
                "original": "Original Sign",
                "translated": translated,
                "_ass": {
                    "index": 0,
                    "translatable": True,
                    "kind": "sign",
                    "prefix_tags": prefix,
                    "suffix_tags": "",
                    "start_ms": 1000,
                    "end_ms": 4000,
                },
            }
            out = reconstruct_ass([entry], original_content=orig_doc)
            subs = pysubs2.SSAFile.from_string(out, format_="ass")
            return subs.events[0].text

        out_nl = _run(f"{line1}\n{line2}")
        out_ass = _run(f"{line1}\\N{line2}")
        assert out_nl == out_ass
        assert out_nl.startswith(prefix)
        assert r"\fscx" not in out_nl


class TestSignFitIndexingSweepAndCaching:
    @staticmethod
    def _run_unindexed_reference(subs: pysubs2.SSAFile, raw_items):
        """Run fit_sign_events with unindexed O(N^2) collision and run-merge helpers."""
        import utils.ass_sign_fit as mod

        orig_merge = mod._merge_colocated_runs
        orig_fit_group = mod._fit_translated_sign_group

        def _naive_merge(runs, _width_cache=None):
            n = len(runs)
            if n <= 1:
                return runs
            spans = [(run[0].start, max(it.end for it in run)) for run in runs]
            parent = list(range(n))

            def find(i: int) -> int:
                while parent[i] != i:
                    parent[i] = parent[parent[i]]
                    i = parent[i]
                return i

            for i in range(n):
                si, ei = spans[i]
                for j in range(i + 1, n):
                    sj, ej = spans[j]
                    if si >= ej or sj >= ei:
                        continue
                    ri, rj = find(i), find(j)
                    if ri != rj and any(mod._items_colocated(a, b) for a in runs[i] for b in runs[j]):
                        parent[rj] = ri

            comps = {}
            for i, run in enumerate(runs):
                comps.setdefault(find(i), []).extend(run)
            return list(comps.values())

        def _unindexed_fit_group(group, frame_w, all_items, *, item_index=None, width_cache=None):
            return orig_fit_group(group, frame_w, all_items, item_index=None, width_cache=None)

        mod._merge_colocated_runs = _naive_merge
        mod._fit_translated_sign_group = _unindexed_fit_group
        try:
            return mod.fit_sign_events(subs, raw_items)
        finally:
            mod._merge_colocated_runs = orig_merge
            mod._fit_translated_sign_group = orig_fit_group

    def test_public_signatures_unchanged(self):
        import inspect
        import utils.ass_sign_fit as mod

        assert list(inspect.signature(mod.fit_sign_events).parameters) == ["subs", "raw_items"]
        assert list(inspect.signature(mod.fit_translated_sign_group).parameters) == [
            "group",
            "frame_w",
            "all_items",
        ]
        assert list(inspect.signature(mod.wrap_words).parameters) == ["text", "fs", "bold", "limit"]
        assert list(inspect.signature(mod.text_width).parameters) == ["text", "fs", "bold"]

    def test_per_call_width_cache_reuses_measurements_and_respects_monkeypatch(self, monkeypatch):
        """Identical (text, fs, bold) measurements are cached within one fit_sign_events call
        and never leak across separate calls when text_width is monkeypatched."""
        import utils.ass_sign_fit as mod

        calls = []

        def fake_width_v1(text: str, fs: float, bold: bool = False) -> float:
            calls.append((text, fs, bold))
            return len(text) * fs * 0.6

        monkeypatch.setattr(mod, "text_width", fake_width_v1)

        subs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=5)
        text = "Department of Strategic Operations Center Alpha"
        raw_items = []
        for idx in range(50):
            prefix = rf"{{\pos({1200 + (idx % 10)},500)\an5\fs60}}"
            ev = pysubs2.SSAEvent(start=idx * 40, end=(idx + 1) * 40, style="Sign", text=prefix + text)
            subs.events.append(ev)
            raw_items.append((ev, prefix, text, "", ev.start, ev.end))

        changed_v1 = fit_sign_events(subs, raw_items)
        assert changed_v1 == 50
        # Full sign text should only be measured once across all 50 frames (plus wrap candidate strings).
        full_text_calls = [c for c in calls if c[0] == text]
        assert len(full_text_calls) == 1

        # A second call with a different monkeypatched text_width must NOT reuse stale widths.
        calls.clear()

        def fake_width_v2(text: str, fs: float, bold: bool = False) -> float:
            calls.append((text, fs, bold))
            return 1.0  # everything fits easily

        monkeypatch.setattr(mod, "text_width", fake_width_v2)
        subs2 = _make_subs(play_res_x=1920, fontsize=60.0, alignment=5)
        prefix = r"{\pos(1200,500)\an5\fs60}"
        ev2 = pysubs2.SSAEvent(start=0, end=1000, style="Sign", text=prefix + text)
        subs2.events = [ev2]
        changed_v2 = fit_sign_events(subs2, [(ev2, prefix, text, "", 0, 1000)])
        assert changed_v2 == 0
        assert ev2.text == prefix + text
        assert len(calls) == 1

    def test_short_circuits_collides_when_wrap_exceeds_max_lines_or_does_not_grow(self, monkeypatch):
        """_collides must not run when wrap_words exceeds MAX_LINES or stays <= ref.lines."""
        import utils.ass_sign_fit as mod

        collide_calls = []
        orig_collides = mod._collides

        def spy_collides(*args, **kwargs):
            collide_calls.append(args)
            return orig_collides(*args, **kwargs)

        monkeypatch.setattr(mod, "_collides", spy_collides)

        # Case 1: Wrapping into > MAX_LINES (6+ lines needed) must skip _collides and condense.
        subs = _make_subs(play_res_x=640, fontsize=60.0, alignment=7)
        long_text = "One Two Three Four Five Six Seven Eight Nine Ten Eleven Twelve"
        prefix = r"{\pos(420,200)\an7\fs60}"
        ev = pysubs2.SSAEvent(start=0, end=2000, style="Sign", text=prefix + long_text)
        subs.events = [ev]
        changed = fit_sign_events(subs, [(ev, prefix, long_text, "", 0, 2000)])
        assert changed == 1
        assert r"\fscx" in ev.text[len(prefix):]
        assert collide_calls == []

        # Case 2: Unbreakable single word (wrap_words returns None) must skip _collides.
        unbreakable = "SUPERLONGUNBREAKABLESIGNWORDTHATCANNOTWRAP"
        ev2 = pysubs2.SSAEvent(start=0, end=2000, style="Sign", text=prefix + unbreakable)
        subs2 = _make_subs(play_res_x=640, fontsize=60.0, alignment=7)
        subs2.events = [ev2]
        changed2 = fit_sign_events(subs2, [(ev2, prefix, unbreakable, "", 0, 2000)])
        assert changed2 == 1
        assert r"\fscx" in ev2.text[len(prefix):]
        assert collide_calls == []

    def test_exact_parity_nested_zero_duration_and_inverted_intervals(self):
        """Indexed collision checks and swept run merges must match unindexed reference output
        byte-for-byte across nested, zero-duration, inverted, and multi-layer stacked signs."""
        import random

        rng = random.Random(2026)
        texts = [
            "Department of Strategic Operations Center",
            "Central Station North Platform",
            "OPEN",
            "Line One\nLine Two Long Text Here",
            "UnbreakableSingleTokenForCondensing",
        ]

        for _trial in range(15):
            subs_opt = _make_subs(play_res_x=1920, fontsize=60.0, alignment=5)
            subs_ref = _make_subs(play_res_x=1920, fontsize=60.0, alignment=5)
            for st in ("SignA", "SignB", "SignC"):
                subs_opt.styles[st] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=5)
                subs_ref.styles[st] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=5)

            raw_opt = []
            raw_ref = []
            for _ in range(70):
                st = rng.choice(["SignA", "SignB", "SignC"])
                txt = rng.choice(texts)
                x = rng.choice([100, 500, 960, 1400, 1750]) + rng.randint(-3, 3)
                y = rng.choice([200, 275, 500, 590, 800]) + rng.randint(-3, 3)
                an = rng.choice([1, 2, 3, 4, 5, 6, 7, 8, 9])
                fs = rng.choice([30, 50, 60, 80])
                fscx = rng.choice([0, 50, 100, 130])
                b = rng.choice([0, 1, 700])
                kind = rng.random()
                if kind < 0.18:
                    t0 = rng.randint(0, 4000)
                    t1 = t0  # zero-duration
                elif kind < 0.30:
                    t0 = rng.randint(100, 4000)
                    t1 = t0 - rng.randint(10, 400)  # inverted
                elif kind < 0.50:
                    t0 = rng.randint(0, 800)
                    t1 = rng.randint(2500, 5000)  # long nested span
                else:
                    t0 = rng.randint(0, 4000)
                    t1 = t0 + rng.randint(40, 500)
                prefix = rf"{{\pos({x},{y})\an{an}\fs{fs}\fscx{fscx}\b{b}}}"
                ev_o = pysubs2.SSAEvent(start=t0, end=t1, style=st, text=prefix + txt)
                ev_r = pysubs2.SSAEvent(start=t0, end=t1, style=st, text=prefix + txt)
                subs_opt.events.append(ev_o)
                subs_ref.events.append(ev_r)
                raw_opt.append((ev_o, prefix, txt, "", t0, t1))
                raw_ref.append((ev_r, prefix, txt, "", t0, t1))

            c_opt = fit_sign_events(subs_opt, raw_opt)
            c_ref = self._run_unindexed_reference(subs_ref, raw_ref)
            assert c_opt == c_ref
            assert [e.text for e in subs_opt.events] == [e.text for e in subs_ref.events]

    def test_exact_parity_long_spanning_item_inside_colocated_runs(self):
        """A long-duration item early in one run must still merge with a later short item
        in another run, matching the naive pairwise check."""
        subs_opt = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        subs_ref = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        for subs in (subs_opt, subs_ref):
            subs.styles["Sign-Border"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)
            subs.styles["Sign-Fill"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)

        text = "Department of Strategic Operations"
        # Run 1 (Sign-Border): long item (0, 5000) + short item (100, 200) -> same run.
        # Run 2 (Sign-Fill): short item (3500, 3600) colocated with the long item!
        specs = [
            ("Sign-Border", r"{\pos(1300,200)\an7\fs60}", 0, 5000),
            ("Sign-Border", r"{\pos(1300,200)\an7\fs60}", 100, 200),
            ("Sign-Fill", r"{\pos(1303,203)\an7\fs60}", 3500, 3600),
        ]
        raw_opt, raw_ref = [], []
        for st, prefix, t0, t1 in specs:
            ev_o = pysubs2.SSAEvent(start=t0, end=t1, style=st, text=prefix + text)
            ev_r = pysubs2.SSAEvent(start=t0, end=t1, style=st, text=prefix + text)
            subs_opt.events.append(ev_o)
            subs_ref.events.append(ev_r)
            raw_opt.append((ev_o, prefix, text, "", t0, t1))
            raw_ref.append((ev_r, prefix, text, "", t0, t1))

        c_opt = fit_sign_events(subs_opt, raw_opt)
        c_ref = self._run_unindexed_reference(subs_ref, raw_ref)
        assert c_opt == c_ref == 3
        assert [e.text for e in subs_opt.events] == [e.text for e in subs_ref.events]
        # Merged stacked layers must wrap identically instead of blocking each other.
        bodies = [e.text[e.text.find("}") + 1:] for e in subs_opt.events]
        assert len(set(bodies)) == 1
        assert r"\N" in bodies[0]

    def test_subquadratic_scaling_panning_and_repeated_runs(self, monkeypatch):
        """Large panning and repeated-run sign workloads must scale sub-quadratically
        in both _items_colocated calls and wall-clock runtime."""
        import time
        import utils.ass_sign_fit as mod

        colocated_calls = 0
        orig_colocated = mod._items_colocated

        def spy_colocated(*args, **kwargs):
            nonlocal colocated_calls
            colocated_calls += 1
            return orig_colocated(*args, **kwargs)

        monkeypatch.setattr(mod, "_items_colocated", spy_colocated)

        # 1. 1200-frame panning sign (100% overlapping-free frames)
        subs_pan = _make_subs(play_res_x=1920, fontsize=60.0, alignment=5)
        txt = "Department of Strategic Operations Center Alpha"
        raw_pan = []
        for idx in range(1200):
            t0, t1 = idx * 40, (idx + 1) * 40
            prefix = rf"{{\pos({1200 + (idx % 200)},500)\an5\fs60}}"
            ev = pysubs2.SSAEvent(start=t0, end=t1, style="Sign", text=prefix + txt)
            subs_pan.events.append(ev)
            raw_pan.append((ev, prefix, txt, "", t0, t1))

        t_start = time.perf_counter()
        changed_pan = fit_sign_events(subs_pan, raw_pan)
        dt_pan = time.perf_counter() - t_start
        assert changed_pan == 1200
        assert dt_pan < 1.0, f"1200-frame panning took {dt_pan:.3f}s (expected < 1.0s)"

        # 2. 1200 repeated 2-layer colocated run events (100 disjoint time windows x 6 frames x 2 styles)
        subs_runs = _make_subs(play_res_x=1920, fontsize=60.0, alignment=7)
        subs_runs.styles["Sign-Border"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)
        subs_runs.styles["Sign-Fill"] = pysubs2.SSAStyle(fontname="Arial", fontsize=60.0, alignment=7)
        raw_runs = []
        for r in range(100):
            base = r * 1000
            for f in range(6):
                t0, t1 = base + f * 40, base + (f + 1) * 40
                for st, dx in (("Sign-Border", 0), ("Sign-Fill", 3)):
                    prefix = rf"{{\pos({1300 + dx},{200 + dx})\an7\fs60}}"
                    ev = pysubs2.SSAEvent(start=t0, end=t1, style=st, text=prefix + txt)
                    subs_runs.events.append(ev)
                    raw_runs.append((ev, prefix, txt, "", t0, t1))

        colocated_calls = 0
        t_start = time.perf_counter()
        changed_runs = fit_sign_events(subs_runs, raw_runs)
        dt_runs = time.perf_counter() - t_start
        assert changed_runs == 1200
        # 100 disjoint overlapping pairs -> ~100 colocated checks (vs 100*99/2 = 4950 run pairs * 36 item pairs).
        assert colocated_calls <= 200, f"Expected <= 200 _items_colocated calls, got {colocated_calls}"
        assert dt_runs < 1.0, f"1200-event repeated runs took {dt_runs:.3f}s (expected < 1.0s)"




