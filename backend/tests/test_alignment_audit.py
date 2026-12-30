"""Alignment audit — deterministic, zero-token detection of translation/source drift."""

import time

import pytest

from utils.alignment_audit import (
    _anchors,
    _compile_verbatim_pattern,
    _echo_consistent,
    _echo_tokens,
    _expanded_finding_indices,
    audit_alignment,
    alignment_tickets,
    filter_by_source_echo,
    flag_drift,
)
from utils.structured_output import _fix_line_count_mismatch


def _line(orig, trans):
    return {"original": orig, "translated": trans, "translations": {"el": trans}}


# --- no false positives -------------------------------------------------------

def test_aligned_digits_produce_no_findings():
    rows = [
        _line("It happened in 1985", "Συνέβη το 1985"),
        _line("He scored 3 goals", "Σκόραρε 3 γκολ"),
        _line("Room 207 is locked", "Το δωμάτιο 207 είναι κλειδωμένο"),
    ]
    assert audit_alignment(rows, "el") == []
    assert alignment_tickets(rows, "el") == []


def test_anchorless_episode_produces_no_findings():
    rows = [
        _line("How are you", "Πώς είσαι"),
        _line("I am fine", "Είμαι καλά"),
        _line("See you soon", "Τα λέμε σύντομα"),
    ]
    assert audit_alignment(rows, "el") == []


def test_latin_target_with_aligned_numbers_is_clean():
    rows = [
        _line("Chapter 12 begins", "Hoofdstuk 12 begint"),
        _line("It cost 50 euros", "Het kostte 50 euro"),
    ]
    assert audit_alignment(rows, "nl") == []


# --- shift detection ----------------------------------------------------------

def test_detects_shift_up_as_negative_delta():
    # "Everything shifted up": the translation assigned to a line actually belongs
    # to the *next* source line, so each correct translation sits one slot EARLIER.
    rows = [
        _line("Year 1985 was cold", "Χρονιά 1990 ζεστή"),   # leaked 1990 (src 1)
        _line("Year 1990 was warm", "Χρονιά 2001 νέα"),     # leaked 2001 (src 2)
        _line("Year 2001 was new", "Χρονιά 2010 άλλη"),     # leaked from beyond
    ]
    findings = audit_alignment(rows, "el")
    assert len(findings) == 1
    f = findings[0]
    assert f["delta"] == -1
    assert set(f["lines"]) >= {1, 2}


def test_detects_shift_down_as_positive_delta():
    # Correct translation sits one slot LATER.
    rows = [
        _line("1985 here", "Κάτι άσχετο"),       # src 0's 1985 leaked forward
        _line("1990 here", "Ήταν το 1985"),      # holds src 0's translation
        _line("2001 here", "Ήταν το 1990"),      # holds src 1's translation
    ]
    findings = audit_alignment(rows, "el")
    assert len(findings) == 1
    assert findings[0]["delta"] == 1
    assert set(findings[0]["lines"]) >= {0, 1}


def test_single_strong_anchor_year_is_enough():
    # One line, no neighbouring votes, but a 4-digit year matched exclusively to a
    # neighbour is conclusive on its own.
    rows = [
        _line("Nothing here", "Τίποτα εδώ"),
        _line("It was 1985 exactly", "Κάτι άλλο χωρίς αριθμό"),  # 1985 missing here
        _line("Nothing there", "Ήταν ακριβώς το 1985"),         # 1985 leaked here
    ]
    findings = audit_alignment(rows, "el")
    assert len(findings) == 1
    assert findings[0]["delta"] == 1
    assert findings[0]["lines"] == [1]


def test_single_weak_anchor_is_not_enough():
    # A lone single-digit coincidence must NOT trip a finding.
    rows = [
        _line("I want 2 of them", "Τα θέλω όλα"),   # "2" dropped (rephrased)
        _line("Give me more", "Δώσε μου 2 ακόμη"),  # coincidental "2"
        _line("Thanks a lot", "Ευχαριστώ πολύ"),
    ]
    assert audit_alignment(rows, "el") == []


def test_aligned_line_breaks_the_shift_run():
    # A correctly-aligned anchored line in the middle splits one span into two
    # separate (here sub-threshold) candidates, so neither survives.
    rows = [
        _line("Year 1985", "Έτος 1990"),   # would vote -1 (1990 at idx1)
        _line("Year 1990", "Έτος 1990"),   # self-aligned (1990 present) -> breaks run
        _line("Year 2001", "Έτος 2010"),   # would vote -1 but isolated
    ]
    findings = audit_alignment(rows, "el")
    # idx0's 1990 is at idx1 (delta -1, single line, weak) and idx2's 2001 absent.
    assert findings == []


# --- glossary verbatim anchors ------------------------------------------------

def test_verbatim_glossary_term_used_as_anchor():
    rows = [
        _line("Sephiroth appears now", "Εμφανίζεται τώρα"),         # name missing
        _line("Then he vanishes", "Ο Sephiroth εξαφανίζεται"),      # name leaked here
    ]
    # Without the glossary anchor there is nothing to key on.
    assert audit_alignment(rows, "el") == []
    findings = audit_alignment(rows, "el", verbatim_terms=["Sephiroth"])
    assert len(findings) == 1
    assert findings[0]["delta"] == 1
    assert findings[0]["lines"] == [0]


# --- ticket / flag surfaces ---------------------------------------------------

def test_tickets_cover_every_line_in_the_span():
    # A clean one-slot "shift up" (each line holds the next line's translation),
    # with an anchorless source line sitting between two same-delta voters. The
    # span — and its ticket coverage — must include that anchorless middle line.
    rows = [
        _line("Hello there friend", "Η χρονιά 1985 ήταν κρύα"),  # holds line 1's translation
        _line("Year 1985 was cold", "Μια ήσυχη στιγμή πέρασε"),  # holds line 2's (anchorless)
        _line("A quiet moment passed", "Η χρονιά 1990 ήταν ζεστή"),  # holds line 3's
        _line("Year 1990 was warm", "Η χρονιά 2001 ήταν νέα"),   # junk leaked from beyond
    ]
    tickets = alignment_tickets(rows, "el")
    covered = {t["index"] for t in tickets}
    # Voters at 1 and 3 (delta -1); anchorless line 2 between them is in the span.
    assert {1, 2, 3} <= covered
    assert all("mis-aligned" in t["issues"][0] for t in tickets)


def test_flag_drift_marks_needs_review_without_repair():
    rows = [
        _line("Year 1985 was cold", "Χρονιά 1990 ζεστή"),
        _line("Year 1990 was warm", "Χρονιά 2001 νέα"),
        _line("Year 2001 was new", "Χρονιά 2010 άλλη"),
    ]
    n = flag_drift(rows, "el")
    assert n >= 2
    assert rows[1].get("needs_review") is True
    assert "alignment shift" in rows[1]["review_issues"]


def test_negative_shift_includes_leaked_start_boundary_cue():
    # Voters at 1 and 3 with delta=-1; slot 0 holds line 1's leaked translation.
    rows = [
        _line("Hello there friend", "Η χρονιά 1985 ήταν κρύα"),
        _line("Year 1985 was cold", "Μια ήσυχη στιγμή πέρασε"),
        _line("A quiet moment passed", "Η χρονιά 1990 ήταν ζεστή"),
        _line("Year 1990 was warm", "Η χρονιά 2001 ήταν νέα"),
    ]
    findings = audit_alignment(rows, "el")
    assert findings == [{"start": 1, "end": 3, "delta": -1, "lines": [1, 3], "strength": 4}]

    tickets = alignment_tickets(rows, "el")
    assert [t["index"] for t in tickets] == [0, 1, 2, 3]

    flagged = flag_drift(rows, "el")
    assert flagged == 4
    assert all(r.get("needs_review") is True for r in rows)


def test_positive_shift_includes_leaked_end_boundary_cue():
    # Voters at 0, 1, 2 with delta=+1; slot 3 holds line 2's leaked translation.
    rows = [
        _line("Year 1985 begins", "Κάτι άσχετο στην αρχή"),
        _line("Year 1990 follows", "Η χρονιά 1985 ξεκινά"),
        _line("Year 2001 arrives", "Η χρονιά 1990 ακολουθεί"),
        _line("Plain closing line", "Η χρονιά 2001 φτάνει"),
    ]
    findings = audit_alignment(rows, "el")
    assert findings == [{"start": 0, "end": 2, "delta": 1, "lines": [0, 1, 2], "strength": 4}]

    tickets = alignment_tickets(rows, "el")
    assert [t["index"] for t in tickets] == [0, 1, 2, 3]

    flagged = flag_drift(rows, "el")
    assert flagged == 4
    assert all(r.get("needs_review") is True for r in rows)


def test_expanded_spans_clamp_and_deduplicate_overlapping_findings():
    # Two adjacent findings whose expanded boundaries overlap on cues 1 and 2:
    # line 1 votes delta=+1 (1985 leaked to 2) -> expanded [1, 2]
    # line 2 votes delta=-1 (1990 leaked to 1) -> expanded [1, 2]
    rows = [
        _line("Intro line", "Εισαγωγή"),
        _line("Year 1985 here", "Έτος 1990 εδώ"),
        _line("Year 1990 here", "Έτος 1985 εδώ"),
        _line("Outro line", "Επίλογος"),
    ]
    findings = audit_alignment(rows, "el")
    assert len(findings) == 2
    assert [(f["start"], f["end"], f["delta"]) for f in findings] == [(1, 1, 1), (2, 2, -1)]

    tickets = alignment_tickets(rows, "el")
    assert [t["index"] for t in tickets] == [1, 2]

    flagged = flag_drift(rows, "el")
    assert flagged == 2
    assert rows[1]["review_issues"].count("possible alignment shift") == 1
    assert rows[2]["review_issues"].count("possible alignment shift") == 1

    # Direct clamping checks at start == 0 and end == n - 1
    assert _expanded_finding_indices(
        [{"start": 0, "end": 1, "delta": -2}, {"start": 2, "end": 3, "delta": 2}],
        n=4,
    ) == [0, 1, 2, 3]
    assert _expanded_finding_indices([{"start": 0, "end": 0, "delta": -1}], n=0) == []


def test_ass_override_tags_excluded_from_digit_anchors():
    # ASS positioning coordinates must not be treated as spoken digits or cause
    # false alignment drift when neighbouring lines share tags.
    rows = [
        _line(r"{\pos(320,240)}Hello there", "Γεια σου"),
        _line("How are you", r"{\pos(320,240)}Πώς είσαι"),
        _line(r"{\fs24}See you soon", "Τα λέμε σύντομα"),
    ]
    assert audit_alignment(rows, "el") == []
    assert alignment_tickets(rows, "el") == []


def test_ass_inline_tags_replaced_with_space_preserve_word_boundaries():
    # Stripping inline ASS tags with a space keeps adjacent words separated so
    # verbatim glossary terms remain detectable across shifts.
    rows = [
        _line(r"Meet{\i1}Art{\i0}today", "Κάτι άλλο"),
        _line("Plain line", r"Γνώρισε τον{\i1}Art{\i0}σήμερα"),
    ]
    findings = audit_alignment(rows, "el", verbatim_terms=["Art"])
    assert len(findings) == 1
    assert findings[0]["delta"] == 1
    assert findings[0]["lines"] == [0]


def test_html_tags_excluded_from_digit_anchors():
    # HTML attribute values (e.g. hex color codes, font sizes) must not become
    # digit anchors or trigger false alignment drift findings.
    assert _anchors('<font color="#009900">Hello there</font>') == set()
    assert _anchors('<font size="24" color="#009900">Year 1985</font>') == {("d", "1985")}

    rows = [
        _line('<font color="#009900">Hello there</font>', "Γεια σου"),
        _line("How are you", '<font color="#009900">Πώς είσαι</font>'),
        _line('<font size="24">See you soon</font>', "Τα λέμε σύντομα"),
    ]
    assert audit_alignment(rows, "el") == []
    assert alignment_tickets(rows, "el") == []

    # Spoken digits wrapped in HTML tags still trigger drift detection.
    shifted_rows = [
        _line('<font color="#009900">Year 1985 arrived</font>', "Κάτι άσχετο"),
        _line("Plain neighbour", '<font color="#009900">Έφτασε το 1985</font>'),
    ]
    findings = audit_alignment(shifted_rows, "el")
    assert len(findings) == 1
    assert findings[0]["delta"] == 1
    assert findings[0]["lines"] == [0]


def test_html_inline_tags_replaced_with_space_preserve_word_boundaries():
    # Stripping inline HTML tags with a space keeps adjacent words separated so
    # verbatim glossary terms remain detectable across shifts.
    pattern = _compile_verbatim_pattern(["Art"])
    assert _anchors("Meet<i>Art</i>today", pattern) == {("g", "art")}

    rows = [
        _line("Meet<i>Art</i>today", "Κάτι άλλο"),
        _line("Plain line", "Γνώρισε τον<i>Art</i>σήμερα"),
    ]
    findings = audit_alignment(rows, "el", verbatim_terms=["Art"])
    assert len(findings) == 1
    assert findings[0]["delta"] == 1
    assert findings[0]["lines"] == [0]


def test_verbatim_glossary_matching_uses_word_boundaries():
    # "Art" must NOT match inside "Start" (no false positive).
    false_pos_rows = [
        _line("Start the engine now", "Ξεκίνα τη μηχανή τώρα"),
        _line("Keep going", "Start τώρα"),
    ]
    assert audit_alignment(false_pos_rows, "el", verbatim_terms=["Art"]) == []

    # "Art" MUST still match possessive/punctuated forms like "Art's".
    real_shift_rows = [
        _line("That is Art's jacket", "Κάτι εντελώς άσχετο"),
        _line("Plain follow-up", "Αυτό είναι το μπουφάν του Art's"),
    ]
    findings = audit_alignment(real_shift_rows, "el", verbatim_terms=["Art"])
    assert len(findings) == 1
    assert findings[0]["delta"] == 1
    assert findings[0]["lines"] == [0]


def test_compile_verbatim_pattern_handles_empty_and_short_glossaries():
    assert _compile_verbatim_pattern(None) is None
    assert _compile_verbatim_pattern([]) is None
    assert _compile_verbatim_pattern(["", "a", "ab"]) is None
    assert _anchors("Year 1985 arrived", None) == {("d", "1985")}

    rows = [
        _line("Go to ab now", "Πήγαινε τώρα"),
        _line("Stay here", "Πήγαινε στο ab"),
    ]
    assert audit_alignment(rows, "el", verbatim_terms=[]) == []
    assert audit_alignment(rows, "el", verbatim_terms=["", "ab"]) == []


def test_verbatim_glossary_case_insensitive_and_deduplicated():
    terms = ["Sephiroth", "sephiroth", "SEPHIROTH", "Midgar", "midgar"]
    pattern = _compile_verbatim_pattern(terms)
    assert pattern is not None
    assert pattern.pattern.count("sephiroth") == 1
    assert pattern.pattern.count("midgar") == 1

    assert _anchors("SEPHIROTH enters midgar!", pattern) == {
        ("g", "sephiroth"),
        ("g", "midgar"),
    }

    rows = [
        _line("SEPHIROTH arrives now", "Φτάνει τώρα"),
        _line("Then silence", "Ο sephiroth φτάνει τώρα"),
    ]
    findings = audit_alignment(rows, "el", verbatim_terms=terms)
    assert findings == [{"start": 0, "end": 0, "delta": 1, "lines": [0], "strength": 9}]


def test_verbatim_glossary_escapes_regex_metacharacters():
    terms = ["C++", "Mr. Smith", "A.I. (v2)", "Unit[7]"]
    pattern = _compile_verbatim_pattern(terms)
    assert pattern is not None

    # Literal punctuation matches, while unescaped regex wildcard behaviour does not.
    assert _anchors("Hello Mr. Smith, we use C++ and A.I. (v2).", pattern) == {
        ("d", "2"),
        ("g", "mr. smith"),
        ("g", "c++"),
        ("g", "a.i. (v2)"),
    }
    assert ("g", "mr. smith") not in _anchors("Hello MrX Smith today", pattern)
    assert _anchors("Deploy Unit[7] immediately", pattern) == {
        ("d", "7"),
        ("g", "unit[7]"),
    }

    rows = [
        _line("Ask Mr. Smith about C++", "Κάτι άσχετο"),
        _line("Plain follow-up line", "Ρώτα τον Mr. Smith για τη C++"),
    ]
    findings = audit_alignment(rows, "el", verbatim_terms=terms)
    assert findings == [{"start": 0, "end": 0, "delta": 1, "lines": [0], "strength": 9}]


def test_verbatim_glossary_prefers_longest_prefix_first():
    terms = ["New York", "New York City"]
    pattern = _compile_verbatim_pattern(terms)
    assert pattern is not None

    # Longest-first alternation matches the longer phrase instead of its prefix.
    assert _anchors("Welcome to New York City!", pattern) == {("g", "new york city")}
    # Both terms still match when they appear in separate spans.
    assert _anchors("From New York to New York City", pattern) == {
        ("g", "new york"),
        ("g", "new york city"),
    }


@pytest.mark.timing
def test_large_glossary_over_512_terms_is_fast_and_matches_baseline():
    # 550 terms exceeds Python's 512-entry re._cache; 1,500 cues mirrors a full episode.
    terms = [f"GlossaryTerm{i:03d}" for i in range(550)]
    rows = [
        _line(
            f"Dialogue line speaking about nothing special here",
            f"Γραμμή διαλόγου χωρίς ιδιαίτερο περιεχόμενο",
        )
        for _ in range(1500)
    ]

    # Inject a +1 shift using a term near the start of the glossary (index 001).
    rows[100] = _line("GlossaryTerm001 enters the room", "Κάτι εντελώς άσχετο")
    rows[101] = _line("Plain neighbour cue", "Ο GlossaryTerm001 μπαίνει στο δωμάτιο")

    # Inject a -1 shift using a term beyond the 512th glossary entry (index 549).
    rows[1200] = _line("Plain intro cue", "Ο GlossaryTerm549 φεύγει τώρα")
    rows[1201] = _line("GlossaryTerm549 leaves now", "Άλλη άσχετη μετάφραση")

    start = time.perf_counter()
    findings = audit_alignment(rows, "el", verbatim_terms=terms)
    elapsed = time.perf_counter() - start

    assert findings == [
        {"start": 100, "end": 100, "delta": 1, "lines": [100], "strength": len("glossaryterm001")},
        {"start": 1201, "end": 1201, "delta": -1, "lines": [1201], "strength": len("glossaryterm549")},
    ]
    # Pre-compiled alternation completes in ~0.02-0.04s vs >10s with per-term re.search.
    assert elapsed < 1.0, f"audit_alignment with 1500 cues x 550 terms took {elapsed:.3f}s"


# --- fail-closed overflow guard (preserve raw indices, never blind-merge) -----

def test_overflow_with_comma_and_lowercase_preserves_raw_indices(caplog):
    import logging
    # Model output N+1 lines with a comma/lowercase pair; must NOT blindly merge
    # or renumber 1..N (that shifts unrelated cues when the true split is later).
    results = [
        {"index": 1, "text": "Hello,"},
        {"index": 2, "text": "world"},
        {"index": 3, "text": "Goodbye."},
    ]
    with caplog.at_level(logging.WARNING, logger="omnisub.structured_output"):
        out = _fix_line_count_mismatch(results, expected_count=2)
    assert [m["index"] for m in out] == [1, 2, 3]
    assert [m["text"] for m in out] == ["Hello,", "world", "Goodbye."]
    assert any("Line-count mismatch" in rec.message for rec in caplog.records)


def test_partial_overflow_preserves_raw_indices_without_merging(caplog):
    import logging
    # Two surplus lines: neither pair is merged and raw indices 1..4 stay intact.
    results = [
        {"index": 1, "text": "Wait,"},
        {"index": 2, "text": "please"},
        {"index": 3, "text": "Stop."},
        {"index": 4, "text": "Now."},
    ]
    with caplog.at_level(logging.WARNING, logger="omnisub.structured_output"):
        out = _fix_line_count_mismatch(results, expected_count=2)
    assert [m["index"] for m in out] == [1, 2, 3, 4]
    assert [m["text"] for m in out] == ["Wait,", "please", "Stop.", "Now."]
    assert any("Line-count mismatch" in rec.message for rec in caplog.records)


def test_greek_question_mark_and_comma_overflow_leaves_all_cues_unmerged(caplog):
    import logging
    # Neither the Greek question mark nor the later comma pair is blindly merged;
    # callers see the raw 1..4 indices and escalate via retry or bounds checks.
    results = [
        {"index": 1, "text": "Πού πας;"},
        {"index": 2, "text": "Φεύγω τώρα,"},
        {"index": 3, "text": "θα τα πούμε αύριο."},
        {"index": 4, "text": "Καληνύχτα."},
    ]
    with caplog.at_level(logging.WARNING, logger="omnisub.structured_output"):
        out = _fix_line_count_mismatch(results, expected_count=3)
    assert [m["index"] for m in out] == [1, 2, 3, 4]
    assert [m["text"] for m in out] == [
        "Πού πας;",
        "Φεύγω τώρα,",
        "θα τα πούμε αύριο.",
        "Καληνύχτα.",
    ]
    assert any("Line-count mismatch" in rec.message for rec in caplog.records)


def test_greek_question_mark_overflow_without_split_leaves_surplus_unmerged(caplog):
    import logging
    # Surplus lines remain unmerged with raw indices so callers detect overflow.
    results = [
        {"index": 1, "text": "Είσαι καλά;"},
        {"index": 2, "text": "Ναι, είμαι."},
        {"index": 3, "text": "Ωραία."},
    ]
    with caplog.at_level(logging.WARNING, logger="omnisub.structured_output"):
        out = _fix_line_count_mismatch(results, expected_count=2)
    assert len(out) == 3
    assert [m["index"] for m in out] == [1, 2, 3]
    assert [m["text"] for m in out] == ["Είσαι καλά;", "Ναι, είμαι.", "Ωραία."]
    assert any("Line-count mismatch" in rec.message for rec in caplog.records)


def test_non_greek_semicolon_with_lowercase_continuation_preserves_raw_indices(caplog):
    import logging
    # Even with ';' + lowercase continuation, fail-closed parsing preserves raw
    # indices instead of guessing where to merge.
    results = [
        {"index": 1, "text": "He stayed;"},
        {"index": 2, "text": "she left."},
        {"index": 3, "text": "The end."},
    ]
    with caplog.at_level(logging.WARNING, logger="omnisub.structured_output"):
        out = _fix_line_count_mismatch(results, expected_count=2)
    assert [m["index"] for m in out] == [1, 2, 3]
    assert [m["text"] for m in out] == ["He stayed;", "she left.", "The end."]
    assert any("Line-count mismatch" in rec.message for rec in caplog.records)


# --- source-echo markup stripping ---------------------------------------------

def test_echo_tokens_strips_ass_html_and_line_breaks():
    assert _echo_tokens(
        r"{\an8\pos(320,240)\fs28\fnArial\c&HFFFFFF&}Hello\Nworld\nagain\hnow",
        8,
    ) == ["hello", "world", "again", "now"]
    assert _echo_tokens(
        '<font face="Arial" size="24" color="#FFFF00"><i>Alpha</i> <b>beta</b></font>',
        8,
    ) == ["alpha", "beta"]
    assert _echo_tokens(r"{\an8\pos(100,200)}<i></i>\N\n\h", 8) == []


def test_source_echo_keeps_aligned_ass_override_cue():
    src = [
        r"{\an8\pos(640,120)\fnArial\fs48\b1\c&HFFFFFF&\3c&H000000&}Welcome\Nto Tokyo",
        "Welcome to the lobby",
    ]
    items = [
        {"index": 1, "text": "Καλώς ήρθατε στο Τόκιο", "src_head": "Welcome to Tokyo"},
    ]
    kept, dropped = filter_by_source_echo(items, src)
    assert dropped == 0
    assert kept == items


def test_source_echo_keeps_aligned_html_font_cue():
    src = [
        '<font face="Arial" size="24" color="#FFFF00"><i>The train departs now</i></font>',
        "The train arrives later",
    ]
    items = [
        {"index": 1, "text": "Το τρένο αναχωρεί τώρα", "src_head": "The train departs"},
    ]
    kept, dropped = filter_by_source_echo(items, src)
    assert dropped == 0
    assert kept == items


def test_source_echo_drops_shifted_cue_with_shared_ass_prefix():
    prefix = r"{\an8\pos(320,240)\fs28\fnNotoSans\b1\c&HFFFFFF&}"
    src = [
        prefix + "Opening credits begin",
        prefix + "Directed by Akira",
    ]
    # Shift detected when echo carries the shared ASS prefix.
    kept_prefixed, dropped_prefixed = filter_by_source_echo(
        [{"index": 1, "text": "Σκηνοθεσία Ακίρα", "src_head": prefix + "Directed by Akira"}],
        src,
    )
    assert dropped_prefixed == 1
    assert kept_prefixed == []

    # Shift also detected when echo contains only the neighbour's visible words.
    kept_plain, dropped_plain = filter_by_source_echo(
        [{"index": 1, "text": "Σκηνοθεσία Ακίρα", "src_head": "Directed by Akira"}],
        src,
    )
    assert dropped_plain == 1
    assert kept_plain == []


def test_source_echo_tag_only_cues_are_safe_noops():
    # Empty token sets after stripping markup must always return True in _echo_consistent.
    assert _echo_consistent(r"{\pos(100,200)}", "Some visible dialogue") is True
    assert _echo_consistent("Some visible dialogue", r"{\an8\fs24}") is True
    assert _echo_consistent("<i></i>", '<font color="#fff"></font>') is True
    assert _echo_consistent(r"\N\n\h", "Visible line") is True

    src = [r"{\an8\pos(320,240)}", '<font color="#fff"></font>', "Visible line"]
    items = [
        {"index": 1, "text": "", "src_head": r"{\an8}"},
        {"index": 2, "text": "", "src_head": "<i></i>"},
        {"index": 3, "text": "Ορατή γραμμή", "src_head": "Visible line"},
    ]
    kept, dropped = filter_by_source_echo(items, src)
    assert dropped == 0
    assert kept == items


def test_source_echo_paraphrased_echo_not_dropped_next_to_markup_only_neighbours():
    # A markup-only / tokenless neighbour (e.g. <i>...</i> or {\an8}) must NOT
    # vacuously match a paraphrased echo and drop a valid cue.
    src = [
        "<i>...</i>",
        "We should leave right now",
        r"{\an8}",
        "Another spoken sentence",
    ]
    items = [
        {"index": 2, "text": "Πρέπει να φύγουμε αμέσως", "src_head": "Let us depart immediately"},
    ]
    kept, dropped = filter_by_source_echo(items, src)
    assert dropped == 0
    assert kept == items

    # A genuine shift to a non-empty neighbour is still dropped even when a
    # markup-only neighbour is also within ±max_delta.
    shifted_items = [
        {"index": 2, "text": "Άλλη προφορική πρόταση", "src_head": "Another spoken sentence"},
    ]
    kept_shifted, dropped_shifted = filter_by_source_echo(shifted_items, src)
    assert dropped_shifted == 1
    assert kept_shifted == []
# --- duplicate-index guard & whole-episode retry gating -----------------------

def test_duplicate_index_overflow_skips_merge_and_renumber(caplog):
    import logging
    results = [
        {"index": 1, "text": "Wait,"},
        {"index": 2, "text": "let us go."},
        {"index": 3, "text": "Stay here."},
        {"index": 4, "text": "First four."},
        {"index": 4, "text": "Duplicate four."},
        {"index": 5, "text": "Done."},
    ]
    with caplog.at_level(logging.WARNING, logger="omnisub.structured_output"):
        out = _fix_line_count_mismatch(results, expected_count=5)

    assert len(out) == 6
    assert [m["index"] for m in out] == [1, 2, 3, 4, 4, 5]
    assert out[0]["text"] == "Wait,"
    assert out[1]["text"] == "let us go."
    assert any("Duplicate line indices detected" in rec.message and "4" in rec.message for rec in caplog.records)


def test_duplicate_index_same_length_preserves_indices_and_warns(caplog):
    import logging
    results = [
        {"index": 1, "text": "One."},
        {"index": 2, "text": "Two A."},
        {"index": 2, "text": "Two B."},
        {"index": 4, "text": "Four."},
        {"index": 5, "text": "Five."},
    ]
    with caplog.at_level(logging.WARNING, logger="omnisub.structured_output"):
        out = _fix_line_count_mismatch(results, expected_count=5)

    assert len(out) == 5
    assert [m["index"] for m in out] == [1, 2, 2, 4, 5]
    assert any("Duplicate line indices detected" in rec.message and "2" in rec.message for rec in caplog.records)


def _setup_whole_episode_retry_env(tmp_path, monkeypatch, job_id: str):
    import utils.storage as storage
    import utils.metadata_index as metadata_index
    from utils.jobs_manager import jobs, JobStatus

    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)
    monkeypatch.setattr(
        "utils.storage.load_global_config",
        lambda: {"structured_output_enabled": True, "source_echo_enabled": False},
    )

    storage.create_project("TP_DUP", {
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-2.5-flash"},
    })
    rows = [
        {
            "id": str(i + 1),
            "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},500",
            "original": f"Source line {i + 1}",
            "translated": "",
            "translations": {},
        }
        for i in range(5)
    ]
    storage.save_episode("TP_DUP", "E01", rows, {"arr_media_path": None})
    jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])
    return storage, jobs


def _whole_episode_config():
    return {
        "tm_enabled": False,
        "episode_summaries_enabled": False,
        "intra_episode_reconcile_enabled": False,
        "conformance_enabled": False,
        "condense_enabled": False,
        "enable_reviewer": False,
        "character_profiles_enabled": False,
        "glossary_enforce_enabled": False,
        "repair_pass_enabled": False,
        "new_terms_suggest_enabled": False,
        "source_clean_enabled": False,
        "context_cache_enabled": False,
        "script_guard_enabled": False,
        "structured_output_enabled": True,
        "source_echo_enabled": False,
        "episode_request_mode": "whole",
        "whole_episode_max_cues": 1200,
        "incremental_save_throttle_seconds": 0,
        "translation_engine": "model",
        "second_engine": "off",
    }


def _verified_echo_response():
    import json
    return json.dumps({
        "lines": [
            {"i": i + 1, "s": f"Source line {i + 1}", "t": f"Μετάφραση {i + 1}"}
            for i in range(5)
        ]
    })


import pytest


@pytest.mark.asyncio
async def test_whole_episode_lean_pass_retries_with_source_echo_on_duplicate_n_plus_1(tmp_path, monkeypatch):
    import asyncio
    import json
    from services import translation_service
    from utils.rate_limiter import no_op_rate_limiter
    from utils.structured_output import SceneTranslationResponse, VerifiedEpisodeTranslationResponse

    job_id = "itest_whole_dup_n_plus_1"
    storage, jobs = _setup_whole_episode_retry_env(tmp_path, monkeypatch, job_id)
    schemas = []

    async def scripted_generate(model_name, prompt, **kwargs):
        schemas.append(kwargs.get("response_schema"))
        if len(schemas) == 1:
            return json.dumps({
                "lines": [
                    {"i": 1, "t": "Περίμενε,"},
                    {"i": 2, "t": "πάμε τώρα."},
                    {"i": 3, "t": "Μείνε εδώ."},
                    {"i": 4, "t": "Τέσσερα Α."},
                    {"i": 4, "t": "Τέσσερα Β."},
                    {"i": 5, "t": "Τέλος."},
                ]
            })
        return _verified_echo_response()

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)

    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP_DUP",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=_whole_episode_config(),
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert schemas == [SceneTranslationResponse, VerifiedEpisodeTranslationResponse]
    assert any("retrying with source_echo verification" in log for log in jobs[job_id].logs)
    data = storage.load_episode("TP_DUP", "E01")["data"]
    assert [row["translations"]["el"] for row in data] == [f"Μετάφραση {i + 1}" for i in range(5)]


@pytest.mark.asyncio
async def test_whole_episode_lean_pass_retries_with_source_echo_on_duplicate_plus_omitted(tmp_path, monkeypatch):
    import asyncio
    import json
    from services import translation_service
    from utils.rate_limiter import no_op_rate_limiter
    from utils.structured_output import SceneTranslationResponse, VerifiedEpisodeTranslationResponse

    job_id = "itest_whole_dup_omitted"
    storage, jobs = _setup_whole_episode_retry_env(tmp_path, monkeypatch, job_id)
    schemas = []

    async def scripted_generate(model_name, prompt, **kwargs):
        schemas.append(kwargs.get("response_schema"))
        if len(schemas) == 1:
            return json.dumps({
                "lines": [
                    {"i": 1, "t": "Ένα."},
                    {"i": 2, "t": "Δύο Α."},
                    {"i": 2, "t": "Δύο Β."},
                    {"i": 4, "t": "Τέσσερα."},
                    {"i": 5, "t": "Πέντε."},
                ]
            })
        return _verified_echo_response()

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)

    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP_DUP",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=_whole_episode_config(),
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert schemas == [SceneTranslationResponse, VerifiedEpisodeTranslationResponse]
    assert any("retrying with source_echo verification" in log for log in jobs[job_id].logs)
    data = storage.load_episode("TP_DUP", "E01")["data"]
    assert [row["translations"]["el"] for row in data] == [f"Μετάφραση {i + 1}" for i in range(5)]


@pytest.mark.asyncio
async def test_whole_episode_lean_pass_accepts_unique_consecutive_indices_without_retry(tmp_path, monkeypatch):
    import asyncio
    import json
    from services import translation_service
    from utils.rate_limiter import no_op_rate_limiter
    from utils.structured_output import SceneTranslationResponse

    job_id = "itest_whole_clean"
    storage, jobs = _setup_whole_episode_retry_env(tmp_path, monkeypatch, job_id)
    schemas = []

    async def scripted_generate(model_name, prompt, **kwargs):
        schemas.append(kwargs.get("response_schema"))
        return json.dumps({
            "lines": [
                {"i": i + 1, "t": f"Καθαρή {i + 1}"}
                for i in range(5)
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)

    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP_DUP",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=_whole_episode_config(),
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert schemas == [SceneTranslationResponse]
    assert not any("retrying with source_echo verification" in log for log in jobs[job_id].logs)
    data = storage.load_episode("TP_DUP", "E01")["data"]
    assert [row["translations"]["el"] for row in data] == [f"Καθαρή {i + 1}" for i in range(5)]


def _setup_custom_whole_episode_env(
    tmp_path,
    monkeypatch,
    job_id: str,
    rows,
    glossary=None,
):
    import utils.storage as storage
    import utils.metadata_index as metadata_index
    from utils.jobs_manager import jobs, JobStatus

    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)
    monkeypatch.setattr(
        "utils.storage.load_global_config",
        lambda: {"structured_output_enabled": True, "source_echo_enabled": False},
    )

    project_meta = {
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-2.5-flash"},
    }
    if glossary is not None:
        project_meta["glossary"] = glossary
    storage.create_project("TP_LEAN", project_meta)
    storage.save_episode("TP_LEAN", "E01", rows, {"arr_media_path": None})
    jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])
    return storage, jobs


def _make_rows(count: int, originals=None):
    return [
        {
            "id": str(i + 1),
            "timecode": f"00:{i // 60:02d}:{i % 60:02d},000 --> 00:{i // 60:02d}:{i % 60:02d},500",
            "original": originals[i] if originals is not None else f"Source line {i + 1}",
            "translated": "",
            "translations": {},
        }
        for i in range(count)
    ]


@pytest.mark.asyncio
async def test_whole_episode_lean_pass_retains_599_of_600_and_repairs_omission_with_glossary(tmp_path, monkeypatch):
    import asyncio
    import json
    from services import translation_service
    from utils.rate_limiter import no_op_rate_limiter
    from utils.structured_output import SceneTranslationResponse

    job_id = "itest_whole_clean_omission_599_600"
    glossary = {"terms": [{"term": "Sephiroth", "translation": "Sephiroth", "keep_original": True}]}
    rows = _make_rows(600)
    storage, jobs = _setup_custom_whole_episode_env(tmp_path, monkeypatch, job_id, rows, glossary=glossary)

    translation_schemas = []
    repair_calls = []

    async def scripted_generate(model_name, prompt, **kwargs):
        role = kwargs.get("role")
        if role == "translation":
            translation_schemas.append(kwargs.get("response_schema"))
            # Omit cue 300 (1-based index 300 -> global index 299)
            return json.dumps({
                "lines": [
                    {"i": i + 1, "t": f"Καθαρή {i + 1}"}
                    for i in range(600)
                    if i != 299
                ]
            })
        raise AssertionError(f"Unexpected generate call with role={role}")

    async def spy_repair_pass(parsed_srt, tickets, target_lang_code, target_lang_name, primary_code, model_name, rate_limiter, glossary=None, vocab=None):
        repair_calls.append({"tickets": list(tickets), "glossary": glossary, "vocab": vocab})
        for t in tickets:
            idx = t["index"]
            parsed_srt[idx].setdefault("translations", {})[target_lang_code] = f"Επισκευή {idx + 1}"
            if target_lang_code == primary_code:
                parsed_srt[idx]["translated"] = f"Επισκευή {idx + 1}"
        return len(tickets)

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
    monkeypatch.setattr("utils.qc_funnel.run_repair_pass", spy_repair_pass)

    cfg = {**_whole_episode_config(), "repair_pass_enabled": True}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP_LEAN",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert translation_schemas == [SceneTranslationResponse]
    assert len(repair_calls) == 1
    assert [t["index"] for t in repair_calls[0]["tickets"]] == [299]
    # The repair pass gets the resolved project glossary, whose terms carry an "inherited" flag.
    repair_terms = [
        {k: v for k, v in t.items() if k != "inherited"} for t in repair_calls[0]["glossary"]["terms"]
    ]
    assert repair_terms == glossary["terms"]
    assert not any("retrying with source_echo verification" in log for log in jobs[job_id].logs)
    assert any("1 omitted cue(s)" in log and "targeted repair" in log for log in jobs[job_id].logs)

    data = storage.load_episode("TP_LEAN", "E01")["data"]
    assert data[0]["translations"]["el"] == "Καθαρή 1"
    assert data[298]["translations"]["el"] == "Καθαρή 299"
    assert data[299]["translations"]["el"] == "Επισκευή 300"
    assert data[599]["translations"]["el"] == "Καθαρή 600"


@pytest.mark.asyncio
async def test_whole_episode_lean_pass_retries_with_source_echo_on_out_of_range_index(tmp_path, monkeypatch):
    import asyncio
    import json
    from services import translation_service
    from utils.rate_limiter import no_op_rate_limiter
    from utils.structured_output import SceneTranslationResponse, VerifiedEpisodeTranslationResponse

    job_id = "itest_whole_out_of_range"
    rows = _make_rows(10)
    storage, jobs = _setup_custom_whole_episode_env(tmp_path, monkeypatch, job_id, rows)
    schemas = []

    async def scripted_generate(model_name, prompt, **kwargs):
        schemas.append(kwargs.get("response_schema"))
        if len(schemas) == 1:
            # 9 valid in-range indices (90% coverage) + 1 out-of-range index 11
            lines = [{"i": i + 1, "t": f"Καθαρή {i + 1}"} for i in range(9)]
            lines.append({"i": 11, "t": "Εκτός ορίων 11"})
            return json.dumps({"lines": lines})
        return json.dumps({
            "lines": [
                {"i": i + 1, "s": f"Source line {i + 1}", "t": f"Μετάφραση {i + 1}"}
                for i in range(10)
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)

    cfg = {**_whole_episode_config(), "repair_pass_enabled": True}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP_LEAN",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert schemas == [SceneTranslationResponse, VerifiedEpisodeTranslationResponse]
    assert any(
        "out-of-range indices" in log
        and "1 omitted cue(s)" in log
        and "retrying with source_echo verification" in log
        for log in jobs[job_id].logs
    )
    data = storage.load_episode("TP_LEAN", "E01")["data"]
    assert [row["translations"]["el"] for row in data] == [f"Μετάφραση {i + 1}" for i in range(10)]


@pytest.mark.asyncio
async def test_whole_episode_lean_pass_retries_with_source_echo_on_low_coverage(tmp_path, monkeypatch):
    import asyncio
    import json
    from services import translation_service
    from utils.rate_limiter import no_op_rate_limiter
    from utils.structured_output import SceneTranslationResponse, VerifiedEpisodeTranslationResponse

    job_id = "itest_whole_low_coverage"
    rows = _make_rows(10)
    storage, jobs = _setup_custom_whole_episode_env(tmp_path, monkeypatch, job_id, rows)
    schemas = []

    async def scripted_generate(model_name, prompt, **kwargs):
        schemas.append(kwargs.get("response_schema"))
        if len(schemas) == 1:
            # Only 8 of 10 unique in-range lines (80% < 90%)
            return json.dumps({
                "lines": [{"i": i + 1, "t": f"Καθαρή {i + 1}"} for i in range(8)]
            })
        return json.dumps({
            "lines": [
                {"i": i + 1, "s": f"Source line {i + 1}", "t": f"Μετάφραση {i + 1}"}
                for i in range(10)
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)

    cfg = {**_whole_episode_config(), "repair_pass_enabled": True}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP_LEAN",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert schemas == [SceneTranslationResponse, VerifiedEpisodeTranslationResponse]
    assert any(
        "low coverage (8/10)" in log
        and "2 omitted cue(s)" in log
        and "retrying with source_echo verification" in log
        for log in jobs[job_id].logs
    )
    data = storage.load_episode("TP_LEAN", "E01")["data"]
    assert [row["translations"]["el"] for row in data] == [f"Μετάφραση {i + 1}" for i in range(10)]


@pytest.mark.asyncio
async def test_whole_episode_lean_pass_retries_with_source_echo_on_omission_with_drift(tmp_path, monkeypatch):
    import asyncio
    import json
    from services import translation_service
    from utils.rate_limiter import no_op_rate_limiter
    from utils.structured_output import SceneTranslationResponse, VerifiedEpisodeTranslationResponse

    job_id = "itest_whole_omission_with_drift"
    originals = [
        "Year 1985 starts now.",
        "Chapter 200 begins.",
        "Room 300 is locked.",
        "Code 400 failed.",
        "Sector 500 clear.",
        "Line six.",
        "Line seven.",
        "Line eight.",
        "Line nine.",
        "Line ten.",
    ]
    rows = _make_rows(10, originals=originals)
    storage, jobs = _setup_custom_whole_episode_env(tmp_path, monkeypatch, job_id, rows)
    schemas = []

    async def scripted_generate(model_name, prompt, **kwargs):
        schemas.append(kwargs.get("response_schema"))
        if len(schemas) == 1:
            # 9 of 10 unique in-range lines (index 10 omitted), but indices 2..4 are shifted up by 1
            return json.dumps({
                "lines": [
                    {"i": 1, "t": "Το έτος 1985 ξεκινά τώρα."},
                    {"i": 2, "t": "Το δωμάτιο 300 είναι κλειδωμένο."},
                    {"i": 3, "t": "Ο κωδικός 400 απέτυχε."},
                    {"i": 4, "t": "Ο τομέας 500 καθαρός."},
                    {"i": 5, "t": "Γραμμή έξι."},
                    {"i": 6, "t": "Γραμμή επτά."},
                    {"i": 7, "t": "Γραμμή οκτώ."},
                    {"i": 8, "t": "Γραμμή εννέα."},
                    {"i": 9, "t": "Γραμμή δέκα."},
                ]
            })
        return json.dumps({
            "lines": [
                {"i": i + 1, "s": originals[i], "t": f"Σωστή {i + 1}"}
                for i in range(10)
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)

    cfg = {**_whole_episode_config(), "repair_pass_enabled": True}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP_LEAN",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert schemas == [SceneTranslationResponse, VerifiedEpisodeTranslationResponse]
    assert any(
        "alignment drift" in log
        and "1 omitted cue(s)" in log
        and "retrying with source_echo verification" in log
        for log in jobs[job_id].logs
    )
    data = storage.load_episode("TP_LEAN", "E01")["data"]
    assert [row["translations"]["el"] for row in data] == [f"Σωστή {i + 1}" for i in range(10)]


@pytest.mark.asyncio
async def test_whole_episode_lean_pass_falls_back_to_scene_when_repair_disabled_or_incomplete(tmp_path, monkeypatch):
    import asyncio
    import json
    from services import translation_service
    from utils.rate_limiter import no_op_rate_limiter
    from utils.structured_output import SceneTranslationResponse

    for case_name, repair_enabled in [("disabled", False), ("incomplete", True)]:
        job_id = f"itest_whole_scene_fallback_{case_name}"
        rows = _make_rows(10)
        storage, jobs = _setup_custom_whole_episode_env(tmp_path / case_name, monkeypatch, job_id, rows)
        calls = []

        async def scripted_generate(model_name, prompt, **kwargs):
            calls.append({"role": kwargs.get("role"), "schema": kwargs.get("response_schema"), "prompt": prompt})
            if len(calls) == 1:
                # Whole-episode lean pass drops cue 10 (index 10 -> global index 9)
                return json.dumps({
                    "lines": [{"i": i + 1, "t": f"Καθαρή {i + 1}"} for i in range(9)]
                })
            # Scene fallback translates only the 1 missing cue
            return json.dumps({"lines": [{"i": 1, "t": "Σκηνή 10"}]})

        async def failing_repair_pass(**kwargs):
            return 0

        monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)
        if repair_enabled:
            monkeypatch.setattr("utils.qc_funnel.run_repair_pass", failing_repair_pass)

        cfg = {**_whole_episode_config(), "repair_pass_enabled": repair_enabled}
        ok = await translation_service._translate_episode_atomic(
            job_id=job_id,
            project_name="TP_LEAN",
            episode_name="E01",
            target_lang="Greek",
            shared_agent=None,
            rate_limiter=no_op_rate_limiter,
            semaphore=asyncio.Semaphore(2),
            global_config=cfg,
            total_episodes=1,
            episode_idx=0,
            start_progress=0.0,
            model_name="gemini-2.5-flash",
        )

        assert ok is True
        assert [c["schema"] for c in calls] == [SceneTranslationResponse, SceneTranslationResponse]
        assert not any("retrying with source_echo verification" in log for log in jobs[job_id].logs)
        assert any("1 omitted cue(s)" in log for log in jobs[job_id].logs)
        data = storage.load_episode("TP_LEAN", "E01")["data"]
        assert [row["translations"]["el"] for row in data[:9]] == [f"Καθαρή {i + 1}" for i in range(9)]
        assert data[9]["translations"]["el"] == "Σκηνή 10"


# --- neighbor-owned shared anchor regression tests ----------------------------

def test_aligned_spelled_out_number_next_to_neighbor_owning_same_digit_produces_no_findings():
    forward_rows = [
        _line("We need 100 soldiers", "Χρειαζόμαστε εκατό στρατιώτες"),
        _line("Send 100 soldiers now", "Στείλε 100 στρατιώτες τώρα"),
    ]
    assert audit_alignment(forward_rows, "el") == []
    assert alignment_tickets(forward_rows, "el") == []

    backward_rows = [
        _line("Send 100 soldiers now", "Στείλε 100 στρατιώτες τώρα"),
        _line("We need 100 soldiers", "Χρειαζόμαστε εκατό στρατιώτες"),
    ]
    assert audit_alignment(backward_rows, "el") == []
    assert alignment_tickets(backward_rows, "el") == []


def test_aligned_pronominalized_glossary_term_next_to_neighbor_owning_same_term_produces_no_findings():
    forward_rows = [
        _line("Naruto ran ahead", "Έτρεξε μπροστά"),
        _line("Naruto will protect us", "Ο Naruto θα μας προστατεύσει"),
    ]
    assert audit_alignment(forward_rows, "el", verbatim_terms=["Naruto"]) == []
    assert alignment_tickets(forward_rows, "el", verbatim_terms=["Naruto"]) == []

    backward_rows = [
        _line("Naruto will protect us", "Ο Naruto θα μας προστατεύσει"),
        _line("Naruto ran ahead", "Έτρεξε μπροστά"),
    ]
    assert audit_alignment(backward_rows, "el", verbatim_terms=["Naruto"]) == []
    assert alignment_tickets(backward_rows, "el", verbatim_terms=["Naruto"]) == []


def test_partially_aligned_neighbor_owning_shared_anchor_produces_no_false_drift():
    # Neighbor cue owns "100" in its own source, even though it only keeps 1 of 3
    # source anchors (self_score = 1/3 < 0.5). Subtracting neighbor source anchors
    # must still prevent cue 0 from voting a false shift onto cue 1.
    rows = [
        _line("Take 100 steps", "Κάνε εκατό βήματα"),
        _line(
            "100 steps, 200 meters, and 300 seconds",
            "100 βήματα, διακόσια μέτρα και τριακόσια δευτερόλεπτα",
        ),
    ]
    assert audit_alignment(rows, "el") == []
    assert alignment_tickets(rows, "el") == []


def test_genuine_shift_with_shared_and_unowned_anchor_reports_unowned_strength():
    # Cue 1 legitimately owns "Sephiroth" (len 9), but cue 0's translation leaked
    # into slot 1 bringing unowned anchor "1985" (len 4). The shift must still be
    # detected, and its strength must reflect only the unowned anchor (4, not 9).
    rows = [
        _line("Sephiroth arrived in 1985", "Κάτι εντελώς άσχετο"),
        _line("Sephiroth waited patiently", "Ο Sephiroth έφτασε το 1985"),
    ]
    findings = audit_alignment(rows, "el", verbatim_terms=["Sephiroth"])
    assert findings == [{"start": 0, "end": 0, "delta": 1, "lines": [0], "strength": 4}]


@pytest.mark.asyncio
async def test_whole_episode_lean_pass_with_neighbor_owned_shared_anchors_completes_without_retry(
    tmp_path, monkeypatch
):
    import asyncio
    import json
    import utils.storage as storage
    import utils.metadata_index as metadata_index
    from services import translation_service
    from utils.jobs_manager import jobs, JobStatus
    from utils.rate_limiter import no_op_rate_limiter
    from utils.structured_output import SceneTranslationResponse

    job_id = "itest_whole_neighbor_anchors"
    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(metadata_index, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_translated", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "count_project_episodes", lambda *a, **k: None)
    monkeypatch.setattr(metadata_index, "set_review_count", lambda *a, **k: None)
    monkeypatch.setattr(
        "utils.storage.load_global_config",
        lambda: {"structured_output_enabled": True, "source_echo_enabled": False},
    )

    storage.create_project("TP_ANCHOR", {
        "target_language": "Greek",
        "settings": {"translation_model": "gemini-2.5-flash"},
        "glossary": {"terms": [{"term": "Naruto", "keep_original": True}]},
    })
    source_lines = [
        "We need 100 soldiers",
        "Send 100 soldiers now",
        "Naruto ran ahead",
        "Naruto will protect us",
        "Stay calm",
    ]
    expected_translations = [
        "Χρειαζόμαστε εκατό στρατιώτες",
        "Στείλε 100 στρατιώτες τώρα",
        "Έτρεξε μπροστά",
        "Ο Naruto θα μας προστατεύσει",
        "Μείνε ψύχραιμος",
    ]
    rows = [
        {
            "id": str(i + 1),
            "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},500",
            "original": text,
            "translated": "",
            "translations": {},
        }
        for i, text in enumerate(source_lines)
    ]
    storage.save_episode("TP_ANCHOR", "E01", rows, {"arr_media_path": None})
    jobs[job_id] = JobStatus(id=job_id, status="running", progress=0.0, message="", logs=[])

    schemas = []

    async def scripted_generate(model_name, prompt, **kwargs):
        schemas.append(kwargs.get("response_schema"))
        return json.dumps({
            "lines": [
                {"i": i + 1, "t": text}
                for i, text in enumerate(expected_translations)
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)

    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP_ANCHOR",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=_whole_episode_config(),
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert schemas == [SceneTranslationResponse]
    assert not any("retrying with source_echo verification" in log for log in jobs[job_id].logs)
    data = storage.load_episode("TP_ANCHOR", "E01")["data"]
    assert [row["translations"]["el"] for row in data] == expected_translations


# --- N+1 overflow preservation & whole-episode force_echo escalation ----------

def _eleven_line_overflow_items():
    """11-line output for 10 expected cues where cues 1-2 have a normal comma +
    lowercase continuation and cue 9 was split across indices 9 and 10."""
    return [
        {"i": 1, "t": "Περίμενε,"},
        {"i": 2, "t": "δεν τελείωσα ακόμα."},
        {"i": 3, "t": "Άκουσέ με."},
        {"i": 4, "t": "Ήρθα νωρίς."},
        {"i": 5, "t": "Όλα είναι έτοιμα."},
        {"i": 6, "t": "Πάμε μέσα."},
        {"i": 7, "t": "Κλείσε την πόρτα."},
        {"i": 8, "t": "Κάτσε εδώ."},
        {"i": 9, "t": "Θα σου εξηγήσω"},
        {"i": 10, "t": "τα πάντα αύριο."},
        {"i": 11, "t": "Καληνύχτα."},
    ]


def test_parse_structured_overflow_json_preserves_raw_indices_without_merging(caplog):
    import json
    import logging
    from utils.structured_output import parse_structured

    payload = json.dumps({"lines": _eleven_line_overflow_items()})
    with caplog.at_level(logging.WARNING, logger="omnisub.structured_output"):
        parsed = parse_structured(payload, expected_count=10)

    assert len(parsed) == 11
    assert [item["index"] for item in parsed] == list(range(1, 12))
    assert parsed[0]["text"] == "Περίμενε,"
    assert parsed[1]["text"] == "δεν τελείωσα ακόμα."
    assert any("Line-count mismatch" in rec.message for rec in caplog.records)


def test_parse_structured_overflow_fallback_text_preserves_raw_indices_without_merging(caplog):
    import logging
    from utils.structured_output import parse_structured

    raw_text = "\n".join(f"{item['i']}| {item['t']}" for item in _eleven_line_overflow_items())
    with caplog.at_level(logging.WARNING, logger="omnisub.structured_output"):
        parsed = parse_structured(raw_text, expected_count=10)

    assert len(parsed) == 11
    assert [item["index"] for item in parsed] == list(range(1, 12))
    assert parsed[0]["text"] == "Περίμενε,"
    assert parsed[1]["text"] == "δεν τελείωσα ακόμα."
    assert any("Line-count mismatch" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_whole_episode_lean_pass_retries_with_source_echo_on_n_plus_1_json_overflow(tmp_path, monkeypatch):
    import asyncio
    import json
    from services import translation_service
    from utils.rate_limiter import no_op_rate_limiter
    from utils.structured_output import SceneTranslationResponse, VerifiedEpisodeTranslationResponse

    job_id = "itest_whole_n_plus_1_json_overflow"
    rows = _make_rows(10)
    storage, jobs = _setup_custom_whole_episode_env(tmp_path, monkeypatch, job_id, rows)
    schemas = []

    async def scripted_generate(model_name, prompt, **kwargs):
        schemas.append(kwargs.get("response_schema"))
        if len(schemas) == 1:
            return json.dumps({"lines": _eleven_line_overflow_items()})
        return json.dumps({
            "lines": [
                {"i": i + 1, "s": f"Source line {i + 1}", "t": f"Μετάφραση {i + 1}"}
                for i in range(10)
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)

    cfg = {**_whole_episode_config(), "repair_pass_enabled": True}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP_LEAN",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert schemas == [SceneTranslationResponse, VerifiedEpisodeTranslationResponse]
    assert any(
        "out-of-range indices" in log and "retrying with source_echo verification" in log
        for log in jobs[job_id].logs
    )
    data = storage.load_episode("TP_LEAN", "E01")["data"]
    assert [row["translations"]["el"] for row in data] == [f"Μετάφραση {i + 1}" for i in range(10)]


@pytest.mark.asyncio
async def test_whole_episode_lean_pass_retries_with_source_echo_on_n_plus_1_fallback_text_overflow(tmp_path, monkeypatch):
    import asyncio
    import json
    from services import translation_service
    from utils.rate_limiter import no_op_rate_limiter
    from utils.structured_output import SceneTranslationResponse, VerifiedEpisodeTranslationResponse

    job_id = "itest_whole_n_plus_1_text_overflow"
    rows = _make_rows(10)
    storage, jobs = _setup_custom_whole_episode_env(tmp_path, monkeypatch, job_id, rows)
    schemas = []

    async def scripted_generate(model_name, prompt, **kwargs):
        schemas.append(kwargs.get("response_schema"))
        if len(schemas) == 1:
            return "\n".join(f"{item['i']}| {item['t']}" for item in _eleven_line_overflow_items())
        return json.dumps({
            "lines": [
                {"i": i + 1, "s": f"Source line {i + 1}", "t": f"Μετάφραση {i + 1}"}
                for i in range(10)
            ]
        })

    monkeypatch.setattr("adk_agents.llm_factory.generate", scripted_generate)

    cfg = {**_whole_episode_config(), "repair_pass_enabled": True}
    ok = await translation_service._translate_episode_atomic(
        job_id=job_id,
        project_name="TP_LEAN",
        episode_name="E01",
        target_lang="Greek",
        shared_agent=None,
        rate_limiter=no_op_rate_limiter,
        semaphore=asyncio.Semaphore(2),
        global_config=cfg,
        total_episodes=1,
        episode_idx=0,
        start_progress=0.0,
        model_name="gemini-2.5-flash",
    )

    assert ok is True
    assert schemas == [SceneTranslationResponse, VerifiedEpisodeTranslationResponse]
    assert any(
        "out-of-range indices" in log and "retrying with source_echo verification" in log
        for log in jobs[job_id].logs
    )
    data = storage.load_episode("TP_LEAN", "E01")["data"]
    assert [row["translations"]["el"] for row in data] == [f"Μετάφραση {i + 1}" for i in range(10)]


def test_batch_translator_apply_scene_logs_overflow_warning_without_shifting(caplog):
    import json
    import logging
    from types import SimpleNamespace
    from services.batch_translator import BatchTranslator, _ItemPlan

    rows = _make_rows(10)
    plan = _ItemPlan(
        item={"project_name": "TP_BATCH", "episode_name": "E01"},
        rows=rows,
        target_code="el",
        is_primary=True,
        n_scenes=1,
    )
    req = SimpleNamespace(
        expected_count=10,
        index_map=list(range(10)),
        verify_echo=False,
    )
    payload = json.dumps({"lines": _eleven_line_overflow_items()})

    with caplog.at_level(logging.WARNING, logger="services.batch_translator"):
        BatchTranslator._apply_scene(plan, req, payload)

    assert any("line-count overflow" in rec.message for rec in caplog.records)
    # Cues 1 and 2 must remain unmerged and cues 3..8 must not be shifted earlier.
    assert rows[0]["translations"]["el"] == "Περίμενε,"
    assert rows[1]["translations"]["el"] == "δεν τελείωσα ακόμα."
    assert rows[2]["translations"]["el"] == "Άκουσέ με."
    assert rows[7]["translations"]["el"] == "Κάτσε εδώ."