"""Regression tests for ASS sign fitting transforms and bidirectional collision checks."""

import re

import pysubs2
import pytest

from utils.ass_sign_fit import (
    MIN_CONDENSE,
    MIN_FONT_FRACTION,
    SAFE_MARGIN,
    _strip_transforms,
    fit_sign_events,
    text_width,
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

