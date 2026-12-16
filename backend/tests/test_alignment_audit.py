"""Alignment audit — deterministic, zero-token detection of translation/source drift."""

import time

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


# --- renumber-guard regression (the other silent-shift source) ----------------

def test_full_overflow_reconciliation_renumbers():
    # Model split one line into two; the merge fully accounts for the surplus, so
    # renumbering to a clean 1..N is safe.
    results = [
        {"index": 1, "text": "Hello,"},
        {"index": 2, "text": "world"},
        {"index": 3, "text": "Goodbye."},
    ]
    merged = _fix_line_count_mismatch(results, expected_count=2)
    assert [m["index"] for m in merged] == [1, 2]
    assert merged[0]["text"] == "Hello, world"


def test_partial_overflow_does_not_renumber():
    # Two surplus lines but only one confidently merges → must NOT renumber (that
    # would shift the tail). Echoed indices are preserved so callers gap-map safely.
    results = [
        {"index": 1, "text": "Wait,"},
        {"index": 2, "text": "please"},   # merges into 1 (incomplete + lowercase)
        {"index": 3, "text": "Stop."},
        {"index": 4, "text": "Now."},     # cannot merge — both complete/capitalised
    ]
    merged = _fix_line_count_mismatch(results, expected_count=2)
    # "Stop." keeps its echoed index 3, NOT a renumbered 2.
    assert {m["index"] for m in merged} == {1, 3, 4}
    assert merged[0]["text"] == "Wait, please"


def test_greek_question_mark_not_merged_when_later_split_exists():
    # In Greek, ';' is the question mark, not an incomplete clause. A +1 overflow
    # must leave the complete question intact and merge the genuine comma-split cue.
    results = [
        {"index": 1, "text": "Πού πας;"},
        {"index": 2, "text": "Φεύγω τώρα,"},
        {"index": 3, "text": "θα τα πούμε αύριο."},
        {"index": 4, "text": "Καληνύχτα."},
    ]
    merged = _fix_line_count_mismatch(results, expected_count=3)
    assert [m["index"] for m in merged] == [1, 2, 3]
    assert [m["text"] for m in merged] == [
        "Πού πας;",
        "Φεύγω τώρα, θα τα πούμε αύριο.",
        "Καληνύχτα.",
    ]


def test_greek_question_mark_overflow_without_split_leaves_surplus_unmerged():
    # Without a genuine split, a Greek question mark must not be falsely merged to
    # hide the overflow — callers rely on len(parsed) != expected_count to trigger
    # source_echo retry.
    results = [
        {"index": 1, "text": "Είσαι καλά;"},
        {"index": 2, "text": "Ναι, είμαι."},
        {"index": 3, "text": "Ωραία."},
    ]
    merged = _fix_line_count_mismatch(results, expected_count=2)
    assert len(merged) == 3
    assert [m["index"] for m in merged] == [1, 2, 3]
    assert [m["text"] for m in merged] == ["Είσαι καλά;", "Ναι, είμαι.", "Ωραία."]


def test_non_greek_semicolon_with_lowercase_continuation_still_merges():
    # A non-Greek clause split at ';' followed by a lowercase continuation still
    # merges via next_starts_lower.
    results = [
        {"index": 1, "text": "He stayed;"},
        {"index": 2, "text": "she left."},
        {"index": 3, "text": "The end."},
    ]
    merged = _fix_line_count_mismatch(results, expected_count=2)
    assert [m["index"] for m in merged] == [1, 2]
    assert [m["text"] for m in merged] == ["He stayed; she left.", "The end."]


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