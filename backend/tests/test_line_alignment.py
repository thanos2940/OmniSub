"""
Wrong-line guard
================
A model that skips one line but keeps counting puts every later translation on the line before
it. ``utils.line_alignment`` scores how well a translation fits a source line (length, end
punctuation, questions, numbers, names, sentence breaks — learned from the library) and finds
such runs; ``repair_reply`` puts a short reply back in order. These tests pin that behaviour on a
small dialogue: aligned text is left alone, a shifted run is found, a duplicated answer is found,
and a reply that skipped a line is repaired.
"""

from utils import line_alignment as la

LINES = [
    "Where were you last night?", "I was at the station, waiting for Johnny.", "He never came.",
    "That's not like him at all!", "I know. I called him three times.", "Did he answer?", "No.",
    "We should go to his place at 9.", "It's late. Let's wait until morning, okay?", "Fine, but I'm not sleeping.",
    "Neither am I!", "Look! There's someone at the door.", "Who is it?", "Police. Open up!",
    "What do you want from us at 3 in the morning?", "Your friend Johnny Walker is in the hospital.",
    "Is he alive?", "Yes. He was hit by a car on Route 66, but he'll live.", "Oh, thank God!", "Can we see him?",
    "Tomorrow. Visiting hours start at 10.", "Thank you, officer.", "Get some sleep.", "Good night.",
]
GOOD = [f"Ελ: {s}" for s in LINES]   # stands in for a translation that keeps each line's shape


def test_aligned_translation_is_left_alone():
    assert la.misplaced(LINES, GOOD, "el") == {}


def test_shifted_run_is_found():
    shifted = list(GOOD)
    for i in range(8, 18):              # lines 9-18 carry the translation of the next line
        shifted[i] = GOOD[i + 1]
    found = la.misplaced(LINES, shifted, "el")
    assert sorted(found) == list(range(8, 18))
    assert all(v["belongs_to"] == i + 1 for i, v in found.items())


def test_untranslated_lines_are_not_evidence():
    partial = list(GOOD)
    for i in (3, 9, 15):
        partial[i] = None               # gaps: nothing to compare
    assert la.misplaced(LINES, partial, "el") == {}


def test_answer_written_twice_is_found():
    dup = list(GOOD)
    dup[15] = GOOD[17]
    assert la.misplaced(LINES, dup, "el") == {15: {"belongs_to": 17, "evidence": 0.0, "duplicate": True}}


def test_reply_that_skipped_a_line_is_repaired():
    order = list(range(1, len(LINES) + 1))
    reply = {n: (GOOD[n - 1] if n < 6 else GOOD[n]) for n in order[:-1]}   # line 6 skipped, numbering went on
    fixed, summary = la.repair_reply(order, reply, {n: LINES[n - 1] for n in order}, 0, "el")
    assert summary["from"] == 6 and summary["gap"] == 1 and summary["moved"] == 18
    assert all(fixed[n] == GOOD[n - 1] for n in fixed)
    assert set(order) - set(fixed) == {6}   # asked again


def test_complete_reply_is_untouched():
    order = list(range(1, len(LINES) + 1))
    reply = {n: GOOD[n - 1] for n in order}
    assert la.repair_reply(order, reply, {n: LINES[n - 1] for n in order}, 0, "el") == (reply, None)


def test_sentence_ends():
    assert la.complete_sentence("He never came.")
    assert not la.complete_sentence("I was going to...")
    assert not la.complete_sentence("and then")


def test_reply_with_blank_trailing_marker_is_repaired_identically():
    order = list(range(1, len(LINES) + 1))
    sources = {n: LINES[n - 1] for n in order}
    reply_no_blank = {n: (GOOD[n - 1] if n < 6 else GOOD[n]) for n in order[:-1]}
    reply_with_blank = {**reply_no_blank, order[-1]: ""}

    fixed_no_blank, summary_no_blank = la.repair_reply(order, reply_no_blank, sources, 0, "el")
    fixed_with_blank, summary_with_blank = la.repair_reply(order, reply_with_blank, sources, 0, "el")

    assert summary_with_blank is not None
    assert summary_with_blank == summary_no_blank
    assert summary_with_blank["gap"] == 1
    assert summary_with_blank["from"] == 6
    assert summary_with_blank["moved"] == 18
    assert summary_with_blank["dropped"] == 0
    assert summary_with_blank["dropped_ids"] == []
    assert fixed_with_blank == fixed_no_blank
    assert set(order) - set(fixed_with_blank) == {6}


def test_repair_reply_exposes_dropped_ids_for_intermediate_evidence(monkeypatch):
    order = list(range(1, 8))
    sources = {n: LINES[n - 1] for n in order}
    reply = {n: GOOD[n - 1] for n in order[:-1]}
    monkeypatch.setattr(
        la,
        "realign",
        lambda *a, **k: {"slipped": {4: 5, 5: 6, 6: 7}, "unsure": [3], "evidence": 12.0},
    )

    fixed, summary = la.repair_reply(order, reply, sources, 0, "el")
    assert summary is not None
    assert summary["moved"] == 0
    assert summary["dropped"] == 4
    assert summary["dropped_ids"] == [3, 4, 5, 6]
    assert set(fixed) == {1, 2}


def test_repair_reply_exposes_dropped_ids_for_unsure_and_clashed_targets(monkeypatch):
    order = list(range(1, 7))
    sources = {n: LINES[n - 1] for n in order}
    reply = {n: GOOD[n - 1] for n in order}
    # gap=-1 (extra=1): line 4 wants to move onto 3 (clashes with out[3]), line 5 moves cleanly onto 4, line 2 is unsure
    monkeypatch.setattr(
        la,
        "realign",
        lambda *a, **k: {"slipped": {4: 3, 5: 4}, "unsure": [2], "evidence": 25.0},
    )

    fixed, summary = la.repair_reply(order, reply, sources, 1, "el")
    assert summary is not None
    assert summary["moved"] == 1
    assert summary["dropped"] == 2
    assert summary["dropped_ids"] == [2, 3]
    assert fixed[4] == reply[5]
    assert 2 not in fixed and 3 not in fixed


def test_repair_reply_skips_unsure_slipped_cues_and_records_dropped_targets(monkeypatch):
    order = list(range(1, 17))
    sources = {n: LINES[n - 1] for n in order}
    reply = {n: GOOD[n - 1] for n in order[:-2]}  # gap=2 (two lines skipped)
    # Multi-skip: cues 5..13 shifted by +1 (12 moves onto 13, 13 is unsure targeting 14), cue 14 shifted by +2 onto 16
    slipped = {**{n: n + 1 for n in range(5, 14)}, 14: 16}
    monkeypatch.setattr(
        la,
        "realign",
        lambda *a, **k: {
            "slipped": slipped,
            "unsure": [4, 13],
            "evidence": 35.0,
        },
    )

    fixed, summary = la.repair_reply(order, reply, sources, 0, "el")
    assert summary is not None
    assert summary["moved"] == len(slipped) - 1
    assert summary["dropped"] == 2
    assert summary["dropped_ids"] == [4, 14]
    assert fixed[13] == reply[12]
    assert fixed[16] == reply[14]
    assert 4 not in fixed
    assert 14 not in fixed


def test_repair_reply_unsure_slipped_cue_does_not_clash_with_confident_slot(monkeypatch):
    order = list(range(1, 8))
    sources = {n: LINES[n - 1] for n in order}
    reply = {n: GOOD[n - 1] for n in order}
    # gap=-2 (extra=2): cue 5 is unsure and targets 4 (already occupied by confident out[4]),
    # cue 6 moves confidently onto 5, cue 7 moves confidently onto 6.
    monkeypatch.setattr(
        la,
        "realign",
        lambda *a, **k: {
            "slipped": {5: 4, 6: 5, 7: 6},
            "unsure": [5],
            "evidence": 30.0,
        },
    )

    fixed, summary = la.repair_reply(order, reply, sources, 2, "el")
    assert summary is not None
    assert summary["moved"] == 2
    assert summary["dropped"] == 0
    assert summary["dropped_ids"] == []
    assert fixed[4] == reply[4]
    assert fixed[5] == reply[6]
    assert fixed[6] == reply[7]


def test_repair_reply_two_skip_end_to_end_skips_overlapping_unsure_cue():
    order = list(range(1, len(LINES) + 1))
    sources = {n: LINES[n - 1] for n in order}
    reply = {}
    src_idx = 0
    for n in order:
        while src_idx + 1 in (5, 15):
            src_idx += 1
        if src_idx >= len(GOOD):
            break
        reply[n] = GOOD[src_idx]
        src_idx += 1
    # Make boundary cues before the two skips ambiguous so realign flags an unsure cue that also slipped
    reply[4] = "Ελ: Εντάξει."
    reply[13] = "Ελ: Ανοίξτε."

    model = la.default_model()
    src_sig = {n: la.signature(sources[n]) for n in order}
    ans_sig = {n: la.signature(reply[n], True, True) for n in reply}
    res = la.realign(order, ans_sig, src_sig, 2, model)
    overlap = set(res["slipped"]) & set(res["unsure"])
    assert overlap, "expected two-skip dialogue to produce overlap between slipped and unsure"
    assert res["evidence"] >= la.REALIGN_EVIDENCE

    fixed, summary = la.repair_reply(order, reply, sources, 0, "el", model=model)
    assert summary is not None
    for n in overlap:
        target = res["slipped"][n]
        assert target not in fixed
        assert target in summary["dropped_ids"]
        assert fixed.get(target) != reply[n]
    assert summary["dropped"] == len(summary["dropped_ids"])
    assert summary["moved"] == len(res["slipped"]) - len(overlap)


