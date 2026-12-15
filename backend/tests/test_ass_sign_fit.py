"""Regression tests for ASS sign fitting transforms and bidirectional collision checks."""

import pysubs2
import pytest

from utils.ass_sign_fit import _strip_transforms, fit_sign_events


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
