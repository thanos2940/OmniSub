"""QC funnel (v2 D6) — validator and batched-repair behavior."""

import pytest
from unittest.mock import AsyncMock, patch

from utils.qc_funnel import (
    FOREIGN_SCRIPT_NOTE_PATTERNS,
    _ends_terminal,
    _is_greek_code,
    _latin_ratio,
    _looks_truncated,
    _strip_tags,
    build_repair_prompt,
    normalize_post_repair_text,
    reconcile_review_flags,
    run_repair_pass,
    validate_line,
    validate_lines,
)


def _line(orig, trans):
    return {"original": orig, "translated": trans, "translations": {"el": trans}}


def test_validator_flags_untranslated_latin_for_greek_target():
    rows = [
        _line("How are you today", "Πώς είσαι σήμερα"),       # fine
        _line("This line was not translated", "This line was not translated"),  # untranslated
    ]
    tickets = validate_lines(rows, "el")
    assert len(tickets) == 1
    assert tickets[0]["index"] == 1
    assert "untranslated" in tickets[0]["issues"][0]


def test_validator_flags_dropped_inline_tags():
    rows = [
        _line("<i>Whispering</i> in the dark", "Ψιθυρίζοντας στο σκοτάδι"),  # tags dropped
        _line("<i>Quiet</i> now", "<i>Ησυχία</i> τώρα"),                      # tags kept
    ]
    tickets = validate_lines(rows, "el")
    assert len(tickets) == 1
    assert tickets[0]["index"] == 0
    assert "tags" in tickets[0]["issues"][0]


def test_validator_skips_latin_targets():
    rows = [_line("Hello there friend", "Hallo daar vriend")]  # Dutch target — Latin is fine
    assert validate_lines(rows, "nl") == []


def test_validator_flags_half_translated_long_line():
    # The screenshot case: a long, complete EN cue split by the whole-episode
    # model so only the first clause survives (ends mid-clause on a comma).
    rows = [
        _line(
            "Even if my Archer-class ability to sustain my life reaches its limits, "
            "given the vast difference in our fighting abilities, it won't even prove "
            "to be a handicap.",
            "Ακόμη κι αν η ικανότητα του Τοξότη να με συντηρεί φτάσει στα όριά της,",
        ),
    ]
    tickets = validate_lines(rows, "el")
    assert len(tickets) == 1
    assert "truncated" in tickets[0]["issues"][0]


def test_validator_does_not_flag_complete_long_translation():
    # A full Greek rendering of the same source must NOT be flagged.
    rows = [
        _line(
            "Even if my Archer-class ability to sustain my life reaches its limits, "
            "given the vast difference in our fighting abilities, it won't even prove "
            "to be a handicap.",
            "Ακόμη κι αν η ικανότητα του Τοξότη να με συντηρεί φτάσει στα όριά της, "
            "δεδομένης της τεράστιας διαφοράς στις ικανότητές μας στη μάχη, δεν θα "
            "αποδειχθεί καν μειονέκτημα.",
        ),
    ]
    assert validate_lines(rows, "el") == []


def test_validator_does_not_flag_short_or_midsentence_source():
    rows = [
        _line("And, Emiya Shirou…", "Και, Έμιγια Σίρου…"),          # short source
        # Long source that itself ends mid-sentence (continues next cue) — a short
        # target here is legitimate, not a truncation.
        _line(
            "Even if my Archer-class ability to sustain my life reaches its limits,",
            "Ακόμη κι αν η ικανότητα του Τοξότη να με συντηρεί,",
        ),
    ]
    assert validate_lines(rows, "el") == []


@pytest.mark.asyncio
async def test_repair_pass_is_one_batched_call_and_applies_fixes():
    rows = [
        _line("This was not translated", "This was not translated"),
        _line("<i>Hi</i> there", "Γεια σου"),
    ]
    tickets = validate_lines(rows, "el")
    assert len(tickets) == 2

    calls = {"n": 0}

    async def fake_generate(model_name, prompt, **kwargs):
        calls["n"] += 1
        assert kwargs.get("role") == "repair"
        # Item numbers from the repair prompt, not global indices.
        return "1| Αυτό δεν μεταφράστηκε\n2| <i>Γεια</i> σου"

    class _NoLimiter:
        async def acquire(self):
            return

    with patch("adk_agents.llm_factory.generate", fake_generate):
        fixed = await run_repair_pass(rows, tickets, "el", "Greek", "el",
                                      "gemini-2.5-flash", _NoLimiter())

    assert calls["n"] == 1          # ONE batched call, never per-line
    assert fixed == 2
    assert rows[0]["translations"]["el"] == "Αυτό δεν μεταφράστηκε"
    assert rows[1]["translations"]["el"] == "<i>Γεια</i> σου"


def test_validator_flags_wrong_script_characters():
    rows = [
        _line("Major!", "Ταγματάρχה!"),                 # Hebrew he spliced in
        _line("Can you hear me?", "Με ακούsheτε;"),      # Latin fragment in a Greek word
        _line("Yes, of course.", "Ναι, φυσικά."),        # clean
    ]
    tickets = validate_lines(rows, "el")
    assert [t["index"] for t in tickets] == [0, 1]
    assert "writing system" in tickets[0]["issues"][0]
    assert "mixes alphabets" in tickets[1]["issues"][0]


@pytest.mark.asyncio
async def test_repair_pass_does_not_accept_a_still_contaminated_fix():
    """A 'corrected' line that still has wrong-script characters stays flagged."""
    rows = [_line("Major!", "Ταγματάρχה!")]
    tickets = validate_lines(rows, "el")
    assert len(tickets) == 1

    async def fake_generate(model_name, prompt, **kwargs):
        return "1| Ταγματάρχה!!"          # model returned the same contamination

    class _NoLimiter:
        async def acquire(self):
            return

    with patch("adk_agents.llm_factory.generate", fake_generate):
        fixed = await run_repair_pass(rows, tickets, "el", "Greek", "el",
                                      "gemini-2.5-flash", _NoLimiter())

    assert fixed == 0
    assert rows[0]["needs_review"] is True
    assert "writing system" in rows[0]["review_issues"]


def test_repair_prompt_contains_sources_and_issues():
    rows = [_line("Stay close", "Stay close")]
    tickets = validate_lines(rows, "el")
    prompt = build_repair_prompt(rows, tickets, "el", "Greek")
    assert "EN: Stay close" in prompt
    assert "ISSUES:" in prompt
    assert "1|" in prompt


def test_validator_passes_styled_and_multiline_greek_cues():
    rows = [
        _line(
            r"{\an8\pos(320,240)\fs28\fnArial}First line\NSecond line",
            r"{\an8\pos(320,240)\fs28\fnArial}Πρώτη\NΔεύτερη",
        ),
        _line(
            r"<i>Quiet</i>\n<b>now</b>",
            r"<i>Ησυχία</i>\n<b>τώρα</b>",
        ),
        _line(
            r"One\htwo",
            r"Ένα\hδύο",
        ),
    ]
    assert validate_lines(rows, "el") == []


def test_validator_still_flags_untranslated_or_wrong_script_styled_cues():
    rows = [
        _line(
            r"{\an8}This line was\Nnot translated",
            r"{\an8}This line was\Nnot translated",
        ),
        _line(
            r"{\an8}Major!\NLet's go",
            r"{\an8}Ταγματάρχה!\NΠάμε",
        ),
        _line(
            r"<i>Can you hear me?</i>",
            r"<i>Με ακούsheτε;</i>",
        ),
        _line(
            r"{\an8}Hello there",
            r"Γεια σου",
        ),
    ]
    tickets = validate_lines(rows, "el")
    assert [t["index"] for t in tickets] == [0, 1, 2, 3]
    assert "untranslated" in tickets[0]["issues"][0]
    assert "writing system" in tickets[1]["issues"][0]
    assert "mixes alphabets" in tickets[2]["issues"][0]
    assert "tags" in tickets[3]["issues"][0]


def test_validator_passes_styled_greek_font_and_ass_cues():
    rows = [
        _line(
            '<font color="#ffcc00" face="Arial">Yes</font>',
            '<font color="#ffcc00" face="Arial">Ναι</font>',
        ),
        _line(
            '<font color="#ffffff" size="24">How are you?</font>',
            '<font color="#ffffff" size="24">Πώς είσαι;</font>',
        ),
        _line(
            r"{\an8\pos(320,240)\fs28\fnArial}Let's go!",
            r"{\an8\pos(320,240)\fs28\fnArial}Πάμε!",
        ),
        # Single-word source whose tag attributes contain spaces must not inflate word count.
        _line(
            '<font color="#ffffff" face="Arial">OK</font>',
            '<font color="#ffffff" face="Arial">OK</font>',
        ),
    ]
    assert validate_lines(rows, "el") == []


def test_tag_only_strings_and_literal_brackets_edge_cases():
    for tag_only in ("<i></i>", r"{\an8}"):
        assert _strip_tags(tag_only) == ""
        assert _latin_ratio(tag_only) == 0.0
        assert _ends_terminal(tag_only) is False
        assert _looks_truncated(tag_only, tag_only, "el") is False

    assert validate_lines([_line("<i></i>", "<i></i>"), _line(r"{\an8}", r"{\an8}")], "el") == []

    # Literal angle brackets and non-ASS braces stay intact.
    assert _strip_tags("2 < 3") == "2 < 3"
    assert _strip_tags("{laughs}") == "{laughs}"
    assert _latin_ratio("{laughs}") == 1.0
    assert _ends_terminal("2 < 3.") is True
    assert _ends_terminal("{laughs}.") is True

    rows = [
        _line("{laughs} very loudly", "{laughs} very loudly"),
        _line("Check 2 < 3 now", "Έλεγξε 2 < 3 τώρα"),
    ]
    tickets = validate_lines(rows, "el")
    assert [t["index"] for t in tickets] == [0]
    assert "untranslated" in tickets[0]["issues"][0]


def test_validator_truncation_checks_on_styled_cues():
    long_en = (
        "Even if my Archer-class ability to sustain my life reaches its limits, "
        "given the vast difference in our fighting abilities, it won't even prove "
        "to be a handicap."
    )
    trunc_el = "Ακόμη κι αν η ικανότητα του Τοξότη να με συντηρεί φτάσει στα όριά της,"
    full_el = (
        "Ακόμη κι αν η ικανότητα του Τοξότη να με συντηρεί φτάσει στα όριά της, "
        "δεδομένης της τεράστιας διαφοράς στις ικανότητές μας στη μάχη, δεν θα "
        "αποδειχθεί καν μειονέκτημα."
    )

    # Truncated cues ending in closing HTML/ASS tags must still trigger truncation tickets.
    truncated_rows = [
        _line(f"<i>{long_en}</i>", f"<i>{trunc_el}</i>"),
        _line(
            f'<font color="#ffcc00" face="Arial">{long_en}</font>',
            f'<font color="#ffcc00" face="Arial">{trunc_el}</font>',
        ),
        _line(f"{{\\i1}}{long_en}{{\\i0}}", f"{{\\i1}}{trunc_el}{{\\i0}}"),
    ]
    tickets = validate_lines(truncated_rows, "el")
    assert [t["index"] for t in tickets] == [0, 1, 2]
    for ticket in tickets:
        assert any("truncated" in issue for issue in ticket["issues"])

    # Complete styled long cues and short cues padded by long tags must pass.
    complete_rows = [
        _line(f"<i>{long_en}</i>", f"<i>{full_el}</i>"),
        _line(
            f'<font color="#ffcc00" face="Arial">{long_en}</font>',
            f'<font color="#ffcc00" face="Arial">{full_el}</font>',
        ),
        _line(f"{{\\i1}}{long_en}{{\\i0}}", f"{{\\i1}}{full_el}{{\\i0}}"),
        _line(
            '<font color="#ffcc00" face="Helvetica Neue" size="28">Short sentence here.</font>',
            '<font color="#ffcc00" face="Helvetica Neue" size="28">Σύντομη</font>',
        ),
    ]
    assert validate_lines(complete_rows, "el") == []


def test_validator_strips_tags_before_latin_target_english_check():
    rows = [
        {
            "original": '<font face="Helvetica" color="#ffffff" size="24">This is the</font>',
            "translated": '<font face="Helvetica" color="#ffffff" size="24">This is the</font>',
            "translations": {
                "nl": '<font face="Helvetica" color="#ffffff" size="24">This is the</font>'
            },
        },
        {
            "original": '<font face="Helvetica" color="#ffffff" size="24">Hello there friend</font>',
            "translated": '<font face="Helvetica" color="#ffffff" size="24">Hallo daar vriend</font>',
            "translations": {
                "nl": '<font face="Helvetica" color="#ffffff" size="24">Hallo daar vriend</font>'
            },
        },
    ]
    tickets = validate_lines(rows, "nl")
    assert [t["index"] for t in tickets] == [0]
    assert "untranslated" in tickets[0]["issues"][0]



class _NoLimiter:
    async def acquire(self):
        return


def test_validate_line_runs_all_deterministic_checks():
    glossary = {"terms": [{"term": "Guild", "translation": "Συντεχνία"}]}

    assert validate_line("How are you today?", "Πώς είσαι σήμερα;", "el") == []
    assert any("tags" in i for i in validate_line("<i>Hello</i>", "Γεια", "el"))
    assert any("untranslated" in i for i in validate_line("This is English", "This is English", "el"))
    assert any(
        "untranslated" in i
        for i in validate_line("I don't know what you are talking about", "I don't know what you are talking about", "es")
    )
    assert any("writing system" in i for i in validate_line("Major!", "Ταγματάρχה!", "el"))
    long_src = (
        "Even if my Archer-class ability to sustain my life reaches its limits, "
        "given the vast difference in our fighting abilities, it won't even prove "
        "to be a handicap."
    )
    assert any(
        "truncated" in i
        for i in validate_line(long_src, "Ακόμη κι αν η ικανότητα του Τοξότη να με συντηρεί φτάσει στα όριά της,", "el")
    )
    assert any(
        "missing glossary term" in i
        for i in validate_line("Welcome to the Guild.", "Καλώς ήρθες στην ομάδα.", "el", glossary=glossary)
    )
    assert validate_line("Welcome to the Guild.", "Καλώς ήρθες στη Συντεχνία.", "el", glossary=glossary) == []


def test_reconcile_review_flags_handles_pipe_and_legacy_semicolon_separators():
    row_pipe = {
        "needs_review": True,
        "review_issues": "Conformance: line too long (45>42); too many lines (3>2) | Wrong-script characters in translation",
    }
    still_flagged = reconcile_review_flags(
        row_pipe,
        resolved_issues=["Wrong-script characters in translation"],
        resolved_patterns=FOREIGN_SCRIPT_NOTE_PATTERNS,
    )
    assert still_flagged is True
    assert row_pipe["needs_review"] is True
    assert row_pipe["review_issues"] == "Conformance: line too long (45>42); too many lines (3>2)"

    row_semi = {
        "needs_review": True,
        "review_issues": "Conformance: CPS 24 > 20; line too long; Wrong-script characters in translation",
    }
    still_flagged = reconcile_review_flags(
        row_semi,
        resolved_issues=["Wrong-script characters in translation"],
        resolved_patterns=FOREIGN_SCRIPT_NOTE_PATTERNS,
    )
    assert still_flagged is True
    assert row_semi["review_issues"] == "Conformance: CPS 24 > 20; line too long"

    row_clean = {
        "needs_review": True,
        "review_issues": "inline formatting tags were changed; copy the source tags verbatim around the translated text",
    }
    still_flagged = reconcile_review_flags(
        row_clean,
        resolved_issues=["inline formatting tags were changed; copy the source tags verbatim around the translated text"],
    )
    assert still_flagged is False
    assert "needs_review" not in row_clean
    assert "review_issues" not in row_clean


@pytest.mark.asyncio
async def test_repair_pass_rejects_untranslated_english_and_retains_unrelated_flags():
    rows = [_line("This line was not translated", "This line was not translated")]
    rows[0]["needs_review"] = True
    rows[0]["review_issues"] = "Conformance: CPS 25 > 20"
    tickets = validate_lines(rows, "el")
    assert len(tickets) == 1

    async def fake_generate(model_name, prompt, **kwargs):
        return "1| This line was not translated"

    with patch("adk_agents.llm_factory.generate", fake_generate):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter()
        )

    assert fixed == 0
    assert rows[0]["needs_review"] is True
    assert "Conformance: CPS 25 > 20" in rows[0]["review_issues"]
    assert "untranslated" in rows[0]["review_issues"]


@pytest.mark.asyncio
async def test_repair_pass_rejects_missing_html_and_ass_tags():
    rows = [
        _line("<i>Whispering</i> in the dark", "Ψιθυρίζοντας στο σκοτάδι"),
        _line(r"{\an8}Stay alert", "Μείνε σε εγρήγορση"),
    ]
    tickets = validate_lines(rows, "el")
    assert len(tickets) == 2

    async def fake_generate(model_name, prompt, **kwargs):
        return "1| Ψιθυρίζοντας στο σκοτάδι\n2| Μείνε σε εγρήγορση"

    with patch("adk_agents.llm_factory.generate", fake_generate):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter()
        )

    assert fixed == 0
    assert rows[0]["needs_review"] is True
    assert "tags" in rows[0]["review_issues"]
    assert rows[1]["needs_review"] is True
    assert "tags" in rows[1]["review_issues"]


@pytest.mark.asyncio
async def test_repair_pass_rejects_truncated_greek_reply():
    long_src = (
        "Even if my Archer-class ability to sustain my life reaches its limits, "
        "given the vast difference in our fighting abilities, it won't even prove "
        "to be a handicap."
    )
    truncated = "Ακόμη κι αν η ικανότητα του Τοξότη να με συντηρεί φτάσει στα όριά της,"
    rows = [_line(long_src, truncated)]
    tickets = validate_lines(rows, "el")
    assert len(tickets) == 1

    async def fake_generate(model_name, prompt, **kwargs):
        return f"1| {truncated}"

    with patch("adk_agents.llm_factory.generate", fake_generate):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter()
        )

    assert fixed == 0
    assert rows[0]["needs_review"] is True
    assert "truncated" in rows[0]["review_issues"]


@pytest.mark.asyncio
async def test_repair_pass_rejects_missing_glossary_term_and_accepts_fixed_term():
    glossary = {"terms": [{"term": "Guild", "translation": "Συντεχνία"}]}
    rows = [_line("Welcome to the Guild.", "Καλώς ήρθες στην ομάδα.")]
    tickets = validate_lines(rows, "el", glossary=glossary)
    assert len(tickets) == 1

    async def bad_generate(model_name, prompt, **kwargs):
        return "1| Καλώς ήρθες στην παρέα."

    with patch("adk_agents.llm_factory.generate", bad_generate):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter(), glossary=glossary
        )

    assert fixed == 0
    assert rows[0]["needs_review"] is True
    assert "missing glossary term" in rows[0]["review_issues"]
    assert rows[0]["translated"] == "Καλώς ήρθες στην ομάδα."

    async def good_generate(model_name, prompt, **kwargs):
        return "1| Καλώς ήρθες στη Συντεχνία."

    with patch("adk_agents.llm_factory.generate", good_generate):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter(), glossary=glossary
        )

    assert fixed == 1
    assert rows[0]["translated"] == "Καλώς ήρθες στη Συντεχνία."
    assert "needs_review" not in rows[0]
    assert "review_issues" not in rows[0]


@pytest.mark.asyncio
async def test_repair_pass_revalidates_alignment_drift_tickets():
    # Three consecutive lines shifted by +1 using strong numeric anchors.
    rows = [
        _line("Sector 1042 is clear.", "Ο τομέας 2089 δέχεται επίθεση."),
        _line("Sector 2089 is under attack.", "Ο τομέας 3095 χρειάζεται ενισχύσεις."),
        _line("Sector 3095 needs backup.", "Ο τομέας 4011 είναι ασφαλής."),
        _line("Sector 4011 is secure.", "Ο τομέας 4011 είναι ασφαλής."),
    ]
    tickets = validate_lines(rows, "el")
    drift_indices = [t["index"] for t in tickets if any("mis-aligned" in i for i in t["issues"])]
    assert len(drift_indices) >= 2

    # Returning the same shifted translations must be rejected.
    async def still_shifted(model_name, prompt, **kwargs):
        lines = []
        for n, t in enumerate(tickets, start=1):
            lines.append(f"{n}| {rows[t['index']]['translated']}")
        return "\n".join(lines)

    with patch("adk_agents.llm_factory.generate", still_shifted):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter()
        )

    assert fixed == 0
    for idx in drift_indices:
        assert rows[idx]["needs_review"] is True
        assert "mis-aligned" in rows[idx]["review_issues"]

    # Returning properly aligned translations must be accepted and cleared.
    corrected_map = {
        0: "Ο τομέας 1042 είναι καθαρός.",
        1: "Ο τομέας 2089 δέχεται επίθεση.",
        2: "Ο τομέας 3095 χρειάζεται ενισχύσεις.",
        3: "Ο τομέας 4011 είναι ασφαλής.",
    }

    async def fixed_alignment(model_name, prompt, **kwargs):
        return "\n".join(f"{n}| {corrected_map[t['index']]}" for n, t in enumerate(tickets, start=1))

    with patch("adk_agents.llm_factory.generate", fixed_alignment):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter()
        )

    assert fixed == len(tickets)
    for idx in drift_indices:
        assert rows[idx]["translated"] == corrected_map[idx]
        assert "needs_review" not in rows[idx]
        assert "review_issues" not in rows[idx]


@pytest.mark.asyncio
async def test_repair_pass_preserves_unrelated_flags_and_normalizes_greek_question_mark():
    rows = [
        {
            **_line("<i>Hi</i> there", "Γεια σου"),
            "needs_review": True,
            "review_issues": "Conformance: CPS 24 > 20; line too long",
        },
        {
            **_line("This was not translated", "This was not translated"),
            "needs_review": True,
            "review_issues": "Reproduced a blacklisted translation",
        },
        _line("How are you today?", "How are you today?"),
    ]
    tickets = validate_lines(rows, "el")
    assert len(tickets) == 3

    async def fake_generate(model_name, prompt, **kwargs):
        return "1| <i>Γεια</i> σου\n2| Αυτό δεν μεταφράστηκε\n3| Πώς είσαι σήμερα?"

    with patch("adk_agents.llm_factory.generate", fake_generate):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter()
        )

    assert fixed == 3
    assert rows[0]["translated"] == "<i>Γεια</i> σου"
    assert rows[0]["needs_review"] is True
    assert rows[0]["review_issues"] == "Conformance: CPS 24 > 20; line too long"

    assert rows[1]["translated"] == "Αυτό δεν μεταφράστηκε"
    assert rows[1]["needs_review"] is True
    assert rows[1]["review_issues"] == "Reproduced a blacklisted translation"

    assert rows[2]["translated"] == "Πώς είσαι σήμερα;"
    assert "needs_review" not in rows[2]
    assert "review_issues" not in rows[2]


def test_validate_line_glossary_strips_ass_escapes_overrides_and_html_tags():
    glossary = {
        "terms": [
            {"term": "Guild", "translation": "Συντεχνία"},
            {"term": "red", "translation": "κόκκινο"},
            {"term": "Arial", "translation": "Άριαλ"},
        ]
    }

    # Valid ASS/HTML cues where \N, \n, \h, override blocks, or HTML tags touch a glossary term
    assert validate_line(
        r"Welcome to the\NGuild.",
        r"Καλώς ήρθες στη\NΣυντεχνία.",
        "el",
        glossary=glossary,
    ) == []
    assert validate_line(
        r"Welcome to the\nGuild.",
        r"Καλώς ήρθες στη\nΣυντεχνία.",
        "el",
        glossary=glossary,
    ) == []
    assert validate_line(
        r"Welcome to the\hGuild.",
        r"Καλώς ήρθες στη\hΣυντεχνία.",
        "el",
        glossary=glossary,
    ) == []
    assert validate_line(
        r"{\an8\fnArial}Welcome to the\NGuild.",
        r"{\an8\fnArial}Καλώς ήρθες στη\NΣυντεχνία.",
        "el",
        glossary=glossary,
    ) == []
    assert validate_line(
        '<font color="red">Welcome to the Guild.</font>',
        '<font color="red">Καλώς ήρθες στη Συντεχνία.</font>',
        "el",
        glossary=glossary,
    ) == []

    # Tag attributes and ASS override parameters must NOT trigger false glossary matches
    assert validate_line(
        '<font color="red">Hello there.</font>',
        '<font color="red">Γεια σου.</font>',
        "el",
        glossary=glossary,
    ) == []
    assert validate_line(
        r"{\an8\fnArial}Hello there.",
        r"{\an8\fnArial}Γεια σου.",
        "el",
        glossary=glossary,
    ) == []

    # Real glossary violations preceded by \N, \n, \h, ASS overrides, or HTML tags must still be caught
    for orig, trans in (
        (r"Welcome to the\NGuild.", r"Καλώς ήρθες στην\Nομάδα."),
        (r"Welcome to the\nGuild.", r"Καλώς ήρθες στην\nομάδα."),
        (r"Welcome to the\hGuild.", r"Καλώς ήρθες στην\hομάδα."),
        (r"{\an8}Welcome to the\NGuild.", r"{\an8}Καλώς ήρθες στην\Nομάδα."),
        ('<font color="red">Welcome to the Guild.</font>', '<font color="red">Καλώς ήρθες στην ομάδα.</font>'),
    ):
        issues = validate_line(orig, trans, "el", glossary=glossary)
        assert any("missing glossary term 'Guild'" in issue for issue in issues), (orig, trans, issues)


@pytest.mark.asyncio
async def test_repair_pass_accepts_valid_ass_repair_with_glossary_after_newline():
    glossary = {"terms": [{"term": "Guild", "translation": "Συντεχνία"}]}
    rows = [_line(r"Welcome to the\NGuild.", r"Καλώς ήρθες στην\Nομάδα.")]
    tickets = validate_lines(rows, "el", glossary=glossary)
    assert len(tickets) == 1
    assert any("missing glossary term 'Guild'" in issue for issue in tickets[0]["issues"])

    async def good_generate(model_name, prompt, **kwargs):
        return r"1| Καλώς ήρθες στη\NΣυντεχνία."

    with patch("adk_agents.llm_factory.generate", good_generate):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter(), glossary=glossary
        )

    assert fixed == 1
    assert rows[0]["translated"] == r"Καλώς ήρθες στη\NΣυντεχνία."
    assert "needs_review" not in rows[0]
    assert "review_issues" not in rows[0]


def test_strip_tags_replaces_case_sensitive_ass_escapes_and_trims():
    assert _strip_tags(r"Good\Nmorning") == "Good morning"
    assert _strip_tags(r"We\Nhave\Nto\Ngo") == "We have to go"
    assert _strip_tags(r"Line\none\htwo") == "Line one two"

    # Escape-only strings trim to empty and stay safe across downstream helpers.
    for escape_only in (r"\N", r"\n", r"\h", r"<i>\N</i>", r"{\an8}\h"):
        assert _strip_tags(escape_only) == ""
        assert _latin_ratio(escape_only) == 0.0
        assert _ends_terminal(escape_only) is False
        assert _looks_truncated(escape_only, escape_only, "el") is False

    # Case sensitivity: literal \H and \B sequences stay intact.
    assert _strip_tags(r"Path\Hvalue\Bend") == r"Path\Hvalue\Bend"


def test_validator_flags_untranslated_ass_escape_cues():
    el_issues = validate_line(r"Good\Nmorning", r"Good\Nmorning", "el")
    assert any("untranslated" in issue for issue in el_issues)

    es_issues = validate_line(r"They\Nhave\Nto\Ngo", r"They\Nhave\Nto\Ngo", "es")
    assert any("untranslated" in issue for issue in es_issues)


def test_looks_truncated_handles_trailing_ass_newline_escape():
    long_src = (
        "Even if my Archer-class ability to sustain my life reaches its limits, "
        "given the vast difference in our fighting abilities, it won't even prove "
        "to be a handicap."
    )
    short_complete_el = "Εντάξει, δεν θα είναι καν μειονέκτημα."
    truncated_el = "Ακόμη κι αν η ικανότητα του Τοξότη να με συντηρεί φτάσει στα όριά της,"

    assert _ends_terminal(short_complete_el + r"\N") is True
    assert _looks_truncated(long_src, short_complete_el + r"\N", "el") is False
    assert _looks_truncated(long_src + r"\N", truncated_el, "el") is True
    assert _looks_truncated(long_src + r"\N", truncated_el + r"\N", "el") is True


def test_validate_line_skips_english_check_for_english_locale_profiles():
    english_line = "They have to go before it gets dark."
    for code in ("en", "en-US", "en_GB", "eng", "", "xx", "tlh"):
        assert validate_line(english_line, english_line, code) == []

    # Known non-English Latin targets still catch untranslated English text.
    for code in ("es", "fr"):
        issues = validate_line(english_line, english_line, code)
        assert any("untranslated" in issue for issue in issues)


def test_validate_line_grk_alias_catches_untranslated_latin_lines():
    issues = validate_line("Hello world", "Hello world", "grk")
    assert any("untranslated" in issue for issue in issues)
    assert validate_line("Hello world", "Γεια σου κόσμε", "grk") == []


def test_greek_locale_profiles_enable_normalization_and_glossary_stemming():
    for code in ("el", "el-GR", "el_GR", "ell", "gre", "grk", "Greek"):
        assert _is_greek_code(code) is True
    for code in ("en", "en-US", "es", "fr", "", None):
        assert _is_greek_code(code) is False

    assert normalize_post_repair_text("Πώς είσαι σήμερα?", "el-GR") == "Πώς είσαι σήμερα;"
    assert normalize_post_repair_text("Πώς είσαι σήμερα?", "grk") == "Πώς είσαι σήμερα;"

    # Inflected Greek glossary term ("Ιππότη" for base "Ιππότης") requires Greek stemming.
    glossary = {"terms": [{"term": "Knight", "translation": "Ιππότης"}]}
    assert validate_line(
        "The sword of the Knight shone.",
        "Το σπαθί του Ιππότη έλαμψε.",
        "el-GR",
        glossary=glossary,
    ) == []
    rows = [
        {
            "original": "The sword of the Knight shone.",
            "translated": "Το σπαθί του Ιππότη έλαμψε.",
            "translations": {"el-GR": "Το σπαθί του Ιππότη έλαμψε."},
        }
    ]
    assert validate_lines(rows, "el-GR", glossary=glossary) == []

def test_validate_line_and_lines_respect_case_sensitive_and_sense_glossary_rules():
    glossary = {
        "terms": [
            {"term": "Will", "translation": "Γουίλ", "case_sensitive": True},
            {"term": "Load", "translation": "Φόρτωση", "sense": "the menu command"},
            {"term": "Guild", "translation": "Συντεχνία", "case_sensitive": False, "sense": "   "},
        ]
    }

    # Case-sensitive false positive: lowercase "will" must not match "Will"
    assert validate_line("I will help you.", "Θα σε βοηθήσω.", "el", glossary=glossary) == []

    # Case-sensitive true positive: capitalized "Will" must match
    issues_true = validate_line("Ask Will now.", "Ρώτα τον τώρα.", "el", glossary=glossary)
    assert any("missing glossary term 'Will'" in issue for issue in issues_true)

    # Mixed occurrence: lowercase "will" followed by capitalized "Will" must still match
    issues_mixed = validate_line("I will tell Will.", "Θα του το πω.", "el", glossary=glossary)
    assert any("missing glossary term 'Will'" in issue for issue in issues_mixed)

    # All-caps shouting line matches initial-letter casing check
    issues_caps = validate_line("WILL!", "Έλα!", "el", glossary=glossary)
    assert any("missing glossary term 'Will'" in issue for issue in issues_caps)

    # Sense-scoped term ("Load" with non-empty sense) is skipped even if capitalized
    assert validate_line("That is a heavy load.", "Αυτό είναι βαρύ φορτίο.", "el", glossary=glossary) == []
    assert validate_line("Load the cargo.", "Φόρτωσε το φορτίο.", "el", glossary=glossary) == []

    # case_sensitive=False with whitespace-only sense still matches lowercase source
    issues_ci = validate_line("Welcome to the guild.", "Καλώς ήρθες στην ομάδα.", "el", glossary=glossary)
    assert any("missing glossary term 'Guild'" in issue for issue in issues_ci)

    # validate_lines end-to-end check
    rows = [
        _line("I will help you.", "Θα σε βοηθήσω."),
        _line("That is a heavy load.", "Αυτό είναι βαρύ φορτίο."),
        _line("Ask Will now.", "Ρώτα τον τώρα."),
        _line("I will tell Will.", "Θα του το πω."),
        _line("Welcome to the guild.", "Καλώς ήρθες στην ομάδα."),
    ]
    tickets = validate_lines(rows, "el", glossary=glossary)
    assert [t["index"] for t in tickets] == [2, 3, 4]
    assert any("'Will'" in issue for issue in tickets[0]["issues"])
    assert any("'Will'" in issue for issue in tickets[1]["issues"])
    assert any("'Guild'" in issue for issue in tickets[2]["issues"])


@pytest.mark.asyncio
async def test_everyday_lowercase_and_sentence_initial_words_produce_zero_tickets_llm_calls_and_flags():
    glossary = {
        "terms": [
            {"term": "Light", "translation": "Λάιτ"},
            {"term": "Guard", "translation": "Φύλακας"},
        ]
    }
    rows = [
        _line("Turn off the light before you sleep.", "Σβήσε το φως πριν κοιμηθείς."),
        _line("Keep your guard up in the alley.", "Να είσαι σε επιφυλακή στο σοκάκι."),
        _line("Light the fire.", "Άναψε τη φωτιά."),
        _line("Guard the door.", "Φύλαξε την πόρτα."),
    ]

    for row in rows:
        assert validate_line(row["original"], row["translated"], "el", glossary=glossary) == []

    tickets = validate_lines(rows, "el", glossary=glossary)
    assert tickets == []

    llm_calls = []

    async def fail_if_called(*args, **kwargs):
        llm_calls.append((args, kwargs))
        raise AssertionError("LLM repair pass should not be invoked for everyday words")

    with patch("adk_agents.llm_factory.generate", fail_if_called):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter(), glossary=glossary
        )

    assert fixed == 0
    assert llm_calls == []
    for row in rows:
        assert not row.get("needs_review")
        assert "review_issues" not in row


@pytest.mark.asyncio
async def test_project_vocabulary_suppresses_domain_everyday_words_while_enforcing_real_terms():
    from utils.glossary_judgment import vocabulary

    glossary = {
        "terms": [
            {"term": "Pillar", "translation": "Πυλώνας"},
            {"term": "Survey Corps", "translation": "Σώμα Αναγνώρισης"},
            {"term": "Will", "translation": "Γουίλ", "case_sensitive": True},
        ]
    }
    project_vocab = vocabulary(["the pillar fell", "behind the pillar", "a stone pillar"])

    # Domain-specific everyday word "Pillar" is skipped once present in project_vocabulary
    assert validate_line("The pillar collapsed.", "Η κολόνα κατέρρευσε.", "el", glossary=glossary, vocab=project_vocab) == []
    assert validate_line("Pillar of smoke rose.", "Στήλη καπνού υψώθηκε.", "el", glossary=glossary, vocab=project_vocab) == []

    # True violations on multi-word and explicit case_sensitive=True terms are still ticketed in glossary order
    rows = [
        _line("The pillar collapsed.", "Η κολόνα κατέρρευσε."),
        _line("Will joined the Survey Corps.", "Ο φίλος μπήκε στην ομάδα."),
    ]
    tickets = validate_lines(rows, "el", glossary=glossary, vocab=project_vocab)
    assert [t["index"] for t in tickets] == [1]
    assert len(tickets[0]["issues"]) == 2
    assert "'Survey Corps'" in tickets[0]["issues"][0]
    assert "'Will'" in tickets[0]["issues"][1]

    # Valid inflected repair clears review flags when revalidated with the same vocab
    async def good_repair(model_name, prompt, **kwargs):
        return "1| Ο Γουίλ μπήκε στο Σώμα Αναγνώρισης."

    with patch("adk_agents.llm_factory.generate", good_repair):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter(),
            glossary=glossary, vocab=project_vocab,
        )

    assert fixed == 1
    assert rows[1]["translated"] == "Ο Γουίλ μπήκε στο Σώμα Αναγνώρισης."
    assert "needs_review" not in rows[1]
    assert "review_issues" not in rows[1]


def test_review_pipeline_accepts_everyday_word_suggestions_with_project_vocabulary(monkeypatch):
    from utils.glossary_judgment import vocabulary
    from utils.review_pipeline import ReviewResult, apply_review_results

    glossary = {
        "terms": [
            {"term": "Light", "translation": "Λάιτ"},
            {"term": "Pillar", "translation": "Πυλώνας"},
        ]
    }
    project_vocab = vocabulary(["the pillar fell", "behind the pillar", "a stone pillar"])
    monkeypatch.setattr("utils.glossary_judgment.project_vocabulary", lambda proj: project_vocab)

    rows = [
        _line("Turn off the light before you sleep.", "Σβήσε το λαμπάκι."),
        _line("The pillar collapsed.", "Το πράγμα έπεσε."),
    ]
    results = [
        ReviewResult(
            line_index=0,
            issues="awkward phrasing",
            suggestion="Σβήσε το φως πριν κοιμηθείς.",
            needs_retranslation=True,
        ),
        ReviewResult(
            line_index=1,
            issues="too vague",
            suggestion="Η κολόνα κατέρρευσε.",
            needs_retranslation=True,
        ),
    ]

    stats = apply_review_results(
        rows,
        results,
        project="DemoShow",
        episode="S01E01",
        lang_code="el",
        primary_code="el",
        glossary=glossary,
    )
    assert stats["rejected"] == 0
    assert stats["retranslated"] == 2
    assert rows[0]["translated"] == "Σβήσε το φως πριν κοιμηθείς."
    assert rows[1]["translated"] == "Η κολόνα κατέρρευσε."


def test_build_repair_prompt_injects_matched_glossary_terms_and_omits_unmatched():
    from utils.glossary_judgment import vocabulary
    from utils.qc_funnel import build_repair_prompt_items

    glossary = {
        "terms": [
            {"term": "Guild", "translation": "Συντεχνία"},
            {"term": "Survey Corps", "translation": "Σώμα Αναγνώρισης"},
            {"term": "Pillar", "translation": "Πυλώνας"},
            {"term": "Citadel", "translation": "Ακρόπολη"},
        ]
    }
    project_vocab = vocabulary(["the pillar fell", "behind the pillar", "a stone pillar"])

    rows = [
        {"original": "Welcome to the Guild and the Survey Corps.", "translated": "", "translations": {}},
        {"original": "The pillar collapsed.", "translated": "", "translations": {}},
        {"original": "Welcome to the Guild.", "translated": "Καλώς ήρθες στην ομάδα.", "translations": {"el": "Καλώς ήρθες στην ομάδα."}},
    ]
    missing_ticket = {"index": 0, "issues": ["translation missing — line was dropped or untranslated"]}
    vocab_only_ticket = {"index": 1, "issues": ["translation missing — line was dropped or untranslated"]}
    already_listed_ticket = {
        "index": 2,
        "issues": [
            "missing glossary term 'Guild' -> render as 'Συντεχνία' (inflect case/article naturally for Greek syntax)"
        ],
    }
    tickets = [missing_ticket, vocab_only_ticket, already_listed_ticket]

    prompt = build_repair_prompt(
        rows,
        tickets,
        "el",
        "Greek",
        glossary=glossary,
        vocab=project_vocab,
    )

    # Matched terms for missing line 1 are injected
    assert "'Guild' -> 'Συντεχνία'" in prompt
    assert "'Survey Corps' -> 'Σώμα Αναγνώρισης'" in prompt
    # Unmatched term and vocab-suppressed ambiguous term are omitted
    assert "Citadel" not in prompt
    assert "Ακρόπολη" not in prompt
    assert "Pillar" not in prompt
    assert "Πυλώνας" not in prompt
    # Line 3 already listed 'Guild' in its issues, so no duplicate glossary instruction is appended
    item3_block = prompt.split("3| EN: Welcome to the Guild.")[1]
    assert item3_block.count("'Guild'") == 1
    assert "use glossary term" not in item3_block
    # Input tickets must not be mutated
    assert missing_ticket["issues"] == ["translation missing — line was dropped or untranslated"]

    # Direct build_repair_prompt_items call also supports glossary and vocab
    direct_prompt = build_repair_prompt_items(
        [{"source": "Welcome to the Guild.", "current": "", "issues": ["translation missing"]}],
        "Greek",
        glossary=glossary,
        vocab=project_vocab,
    )
    assert "'Guild' -> 'Συντεχνία'" in direct_prompt
    assert "Citadel" not in direct_prompt


def test_build_repair_prompt_items_deduplicates_batch_glossary_and_uses_compact_cached_reminder():
    from utils.qc_funnel import build_repair_prompt_items

    shared_terms = [
        ("Guild", "Συντεχνία"),
        ("Survey Corps", "Σώμα Αναγνώρισης"),
        ("Citadel", "Ακρόπολη"),
        ("Aegis", "Αιγίδα"),
        ("Valkyrie", "Βαλκυρία"),
    ]
    glossary = {
        "terms": [
            {"term": src, "translation": tgt} for src, tgt in shared_terms
        ] + [{"term": "UnmatchedTerm", "translation": "Αταίριαστος"}]
    }

    items = [
        {
            "source": "Guild, Survey Corps, Citadel, Aegis, and Valkyrie marched together.",
            "current": "Untranslated line",
            "issues": ["line appears untranslated"],
        }
        for _ in range(20)
    ]
    # Include an explicit missing glossary issue from validate_lines on ticket 20 to verify it is preserved.
    explicit_issue = (
        "missing glossary term 'Guild' -> render as 'Συντεχνία' "
        "(inflect case/article naturally for Greek syntax)"
    )
    items[-1]["issues"] = [explicit_issue]
    original_issues_snapshot = [list(item["issues"]) for item in items]

    uncached_prompt = build_repair_prompt_items(items, "Greek", glossary=glossary)
    header, listing = uncached_prompt.split("1| EN:", 1)

    assert "Required glossary terms (inflect naturally for Greek):" in header
    for src, tgt in shared_terms:
        assert header.count(f"'{src}' -> '{tgt}'") == 1
    assert "UnmatchedTerm" not in uncached_prompt
    assert "use glossary term" not in listing
    # Non-glossary tickets have no glossary mappings appended to their ISSUES lines
    assert listing.count("Σώμα Αναγνώρισης") == 0
    assert listing.count("Ακρόπολη") == 0
    # Explicit missing glossary term issue from validate_lines is preserved
    assert explicit_issue in listing

    cached_prompt = build_repair_prompt_items(
        items,
        "Greek",
        glossary=glossary,
        cache_name="cachedContents/ep_repair_1",
    )
    cached_header, cached_listing = cached_prompt.split("1| EN:", 1)

    assert "Glossary terms in this batch:" in cached_header
    assert "Required glossary terms" not in cached_header
    for src, tgt in shared_terms:
        assert cached_header.count(src) == 1
        assert tgt not in cached_header
    assert "UnmatchedTerm" not in cached_prompt
    assert explicit_issue in cached_listing

    # Input items and their issues lists must never be mutated
    assert [item["issues"] for item in items] == original_issues_snapshot


@pytest.mark.asyncio
async def test_run_repair_pass_injects_glossary_and_accepts_compliant_missing_line_reply():
    from utils.glossary_judgment import vocabulary

    glossary = {
        "terms": [
            {"term": "Pillar", "translation": "Πυλώνας"},
            {"term": "Survey Corps", "translation": "Σώμα Αναγνώρισης"},
            {"term": "Will", "translation": "Γουίλ", "case_sensitive": True},
            {"term": "Citadel", "translation": "Ακρόπολη"},
        ]
    }
    project_vocab = vocabulary(["the pillar fell", "behind the pillar", "a stone pillar"])

    rows = [
        {"original": "Will joined the Survey Corps by the pillar.", "translated": "", "translations": {}},
        {"original": "Just a regular sentence.", "translated": "", "translations": {}},
    ]
    tickets = [
        {"index": 0, "issues": ["translation missing — line was dropped or untranslated"]},
        {"index": 1, "issues": ["translation missing — line was dropped or untranslated"]},
    ]
    captured_prompts = []

    async def fake_generate(model_name, prompt, **kwargs):
        captured_prompts.append(prompt)
        return (
            "1| Ο Γουίλ μπήκε στο Σώμα Αναγνώρισης δίπλα στην κολόνα.\n"
            "2| Απλώς μια κανονική πρόταση."
        )

    with patch("adk_agents.llm_factory.generate", fake_generate):
        fixed = await run_repair_pass(
            rows,
            tickets,
            "el",
            "Greek",
            "el",
            "gemini-2.5-flash",
            _NoLimiter(),
            glossary=glossary,
            vocab=project_vocab,
        )

    assert fixed == 2
    assert len(captured_prompts) == 1
    prompt = captured_prompts[0]
    assert "'Survey Corps' -> 'Σώμα Αναγνώρισης'" in prompt
    assert "'Will' -> 'Γουίλ'" in prompt
    assert "Citadel" not in prompt
    assert "Pillar" not in prompt
    assert rows[0]["translations"]["el"] == "Ο Γουίλ μπήκε στο Σώμα Αναγνώρισης δίπλα στην κολόνα."
    assert rows[1]["translations"]["el"] == "Απλώς μια κανονική πρόταση."
    assert "needs_review" not in rows[0]
    assert "needs_review" not in rows[1]

@pytest.mark.asyncio
async def test_repair_pass_strips_markdown_fences_and_preserves_two_speaker_newlines():
    rows = [
        _line("- Where are you going?\n- Home.", "- Where are you going?\n- Home."),
        _line("This was not translated", "This was not translated"),
    ]
    tickets = validate_lines(rows, "el")
    assert [t["index"] for t in tickets] == [0, 1]

    async def fenced_generate(model_name, prompt, **kwargs):
        return (
            "```text\n"
            "1| - Πού πας;\n"
            "- Στο σπίτι.\n"
            "2| Αυτό δεν μεταφράστηκε.\n"
            "```\n"
            "Hope this helps!"
        )

    with patch("adk_agents.llm_factory.generate", fenced_generate):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter()
        )

    assert fixed == 2
    assert rows[0]["translated"] == "- Πού πας;\n- Στο σπίτι."
    assert rows[1]["translated"] == "Αυτό δεν μεταφράστηκε."
    assert "```" not in rows[1]["translated"]
    assert "Hope this helps" not in rows[1]["translated"]


@pytest.mark.asyncio
async def test_repair_pass_forwards_source_and_language_context_to_parser():
    rows = [
        {
            "original": "How are you doing today?",
            "translated": "How are you doing today?",
            "translations": {"es": "How are you doing today?"},
        },
        {
            "original": "<i>He - No!</i>",
            "translated": "El - ¡No!",
            "translations": {"es": "El - ¡No!"},
        },
    ]
    tickets = validate_lines(rows, "es")
    assert [t["index"] for t in tickets] == [0, 1]

    async def leaky_generate(model_name, prompt, **kwargs):
        return (
            "1| How are you doing today? -> ¿Cómo estás hoy?\n"
            "2| <i>El - ¡No!</i>"
        )

    from utils.llm_utils import parse_translations_from_text as real_parse

    captured_calls = []

    def spy_parse(*args, **kwargs):
        captured_calls.append(kwargs)
        return real_parse(*args, **kwargs)

    with (
        patch("adk_agents.llm_factory.generate", leaky_generate),
        patch("utils.llm_utils.parse_translations_from_text", side_effect=spy_parse),
    ):
        fixed = await run_repair_pass(
            rows, tickets, "es", "Spanish", "es", "gemini-2.5-flash", _NoLimiter()
        )

    assert fixed == 2
    assert len(captured_calls) == 1
    assert captured_calls[0]["source_lines"] == [
        "How are you doing today?",
        "<i>He - No!</i>",
    ]
    assert captured_calls[0]["target_lang"] == "Spanish"
    assert captured_calls[0]["target_lang_code"] == "es"
    # Source-matched Latin-to-Latin arrow leak stripped; legitimate "El - ¡No!" preserved.
    assert rows[0]["translations"]["es"] == "¿Cómo estás hoy?"
    assert rows[1]["translations"]["es"] == "<i>El - ¡No!</i>"

@pytest.mark.asyncio
async def test_repair_pass_preserves_wrong_script_flags_when_rejected_candidate_adds_tag():
    rows = [
        {
            **_line("Watch out ahead.", "Πρόσεχε μπροστά שלום."),
            "needs_review": True,
            "review_issues": "Wrong-script characters in translation",
        }
    ]
    tickets = validate_lines(rows, "el")
    assert len(tickets) == 1
    assert any("wrong writing system" in issue for issue in tickets[0]["issues"])

    async def bad_tag_generate(model_name, prompt, **kwargs):
        return "1| <i>Πρόσεχε μπροστά.</i>"

    with patch("adk_agents.llm_factory.generate", bad_tag_generate):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter()
        )

    assert fixed == 0
    assert rows[0]["translated"] == "Πρόσεχε μπροστά שלום."
    assert rows[0]["needs_review"] is True
    assert "Wrong-script characters in translation" in rows[0]["review_issues"]
    assert "wrong writing system" in rows[0]["review_issues"]
    assert "inline formatting tags" not in rows[0]["review_issues"]


@pytest.mark.asyncio
async def test_repair_pass_preserves_cooccurring_glossary_flag_on_alignment_rejection():
    glossary = {"terms": [{"term": "Guild", "translation": "Συντεχνία"}]}
    rows = [
        _line("Guild sector 1042 is clear.", "Ο τομέας 2089 δέχεται επίθεση."),
        _line("Sector 2089 is under attack.", "Ο τομέας 3095 χρειάζεται ενισχύσεις."),
        _line("Sector 3095 needs backup.", "Ο τομέας 4011 είναι ασφαλής."),
        _line("Sector 4011 is secure.", "Ο τομέας 4011 είναι ασφαλής."),
    ]
    tickets = validate_lines(rows, "el", glossary=glossary)
    row0_ticket = next(t for t in tickets if t["index"] == 0)
    assert any("missing glossary term" in issue for issue in row0_ticket["issues"])
    assert any("mis-aligned" in issue for issue in row0_ticket["issues"])

    async def still_shifted_with_glossary(model_name, prompt, **kwargs):
        lines = []
        for n, t in enumerate(tickets, start=1):
            if t["index"] == 0:
                lines.append(f"{n}| Ο τομέας 2089 της Συντεχνίας δέχεται επίθεση.")
            else:
                lines.append(f"{n}| {rows[t['index']]['translated']}")
        return "\n".join(lines)

    with patch("adk_agents.llm_factory.generate", still_shifted_with_glossary):
        fixed = await run_repair_pass(
            rows,
            tickets,
            "el",
            "Greek",
            "el",
            "gemini-2.5-flash",
            _NoLimiter(),
            glossary=glossary,
        )

    assert fixed == 0
    assert rows[0]["translated"] == "Ο τομέας 2089 δέχεται επίθεση."
    assert rows[0]["needs_review"] is True
    assert "missing glossary term" in rows[0]["review_issues"]
    assert "mis-aligned" in rows[0]["review_issues"]

def test_validate_line_and_lines_do_not_match_sentence_initial_words_to_uppercase_acronyms():
    glossary = {
        "terms": [
            {"term": "IT", "translation": "Πληροφορική", "case_sensitive": True},
            {"term": "US", "translation": "ΗΠΑ", "case_sensitive": True},
            {"term": "AI", "translation": "Τεχνητή Νοημοσύνη", "case_sensitive": True},
            {"term": "iPhone", "translation": "Άιφον", "case_sensitive": True},
            {"term": "Will", "translation": "Γουίλ", "case_sensitive": True},
        ]
    }

    # Sentence-initial everyday words and wrong-case variants produce zero missing-glossary issues
    assert validate_line("It is raining outside.", "Βρέχει έξω.", "el", glossary=glossary) == []
    assert validate_line("It's raining outside.", "Βρέχει έξω.", "el", glossary=glossary) == []
    assert validate_line("Us? We didn't do it!", "Εμείς; Δεν το κάναμε εμείς!", "el", glossary=glossary) == []
    assert validate_line("Ai is the best idol.", "Η Άι είναι το καλύτερο είδωλο.", "el", glossary=glossary) == []
    assert validate_line("Iphone is on the table.", "Το κινητό είναι στο τραπέζι.", "el", glossary=glossary) == []

    # True uppercase acronym occurrences, inflections, mixed-case exact/shouting, and proper-noun shouting still flag
    issues_it = validate_line("Call IT now.", "Κάλεσε το τμήμα τώρα.", "el", glossary=glossary)
    assert any("missing glossary term 'IT'" in issue for issue in issues_it)

    issues_it_poss = validate_line("IT's servers are down.", "Οι διακομιστές έπεσαν.", "el", glossary=glossary)
    assert any("missing glossary term 'IT'" in issue for issue in issues_it_poss)

    issues_us = validate_line("He left the US.", "Έφυγε από τη χώρα.", "el", glossary=glossary)
    assert any("missing glossary term 'US'" in issue for issue in issues_us)

    issues_ai = validate_line("The AI answered.", "Το σύστημα απάντησε.", "el", glossary=glossary)
    assert any("missing glossary term 'AI'" in issue for issue in issues_ai)

    issues_ais = validate_line("The AIs answered.", "Τα συστήματα απάντησαν.", "el", glossary=glossary)
    assert any("missing glossary term 'AI'" in issue for issue in issues_ais)

    issues_iphone = validate_line("CHECK YOUR IPHONE!", "Έλεγξε το κινητό σου!", "el", glossary=glossary)
    assert any("missing glossary term 'iPhone'" in issue for issue in issues_iphone)

    issues_will = validate_line("WILL!", "Έλα!", "el", glossary=glossary)
    assert any("missing glossary term 'Will'" in issue for issue in issues_will)


def test_normalize_post_repair_text_scrubs_confusables_and_preserves_markup_and_bidi():
    # Greek visual-twin Latin 'v' (U+0076) is deterministically rewritten to Greek 'ν'
    scrubbed = normalize_post_repair_text("Δεv ξέρω τι έγινε.", "el")
    assert scrubbed == "Δεν ξέρω τι έγινε."
    assert validate_line("I don't know what happened.", scrubbed, "el") == []

    # Greek punctuation normalization and subtitle markup remain intact
    styled = normalize_post_repair_text(r"{\an8}<i>Δεv</i>\Nξέρω τι έγινε?", "el")
    assert styled == r"{\an8}<i>Δεν</i>\Nξέρω τι έγινε;"
    assert validate_line(r"{\an8}<i>I don't</i>\Nknow what happened?", styled, "el") == []

    # Non-Greek LTR targets normalize NFD combining marks and strip zero-width artifacts
    assert normalize_post_repair_text("Cafe\u0301\u200b\ufeff con leche", "es") == "Café con leche"

    # RTL targets normalize NFD combining marks and strip zero-width chars while preserving BiDi marks
    rtl_input = "\u200fمرحبا\u200b بالعالم\u200e\u202b!\u202c"
    assert normalize_post_repair_text(rtl_input, "ar") == "\u200fمرحبا بالعالم\u200e\u202b!\u202c"

    # Unmapped foreign-script fragments remain unrewritten and still fail validate_line
    for src, bad in (
        ("Can you hear me?", "Με ακούsheτε;"),
        ("Major!", "Ταγματάρχה!"),
    ):
        unchanged = normalize_post_repair_text(bad, "el")
        assert unchanged == bad
        assert validate_line(src, unchanged, "el")


@pytest.mark.asyncio
async def test_repair_pass_accepts_visual_twin_reply_and_rejects_unmapped_foreign_fragment():
    rows = [
        _line("I don't know what happened.", "Ταγματάρχה!"),
        _line("Can you hear me?", "Ταγματάρχה;"),
    ]
    tickets = validate_lines(rows, "el")
    assert [t["index"] for t in tickets] == [0, 1]

    async def fake_generate(model_name, prompt, **kwargs):
        return "1| Δεv ξέρω τι έγινε.\n2| Με ακούsheτε;"

    class _NoLimiter:
        async def acquire(self):
            return

    with patch("adk_agents.llm_factory.generate", fake_generate):
        fixed = await run_repair_pass(
            rows,
            tickets,
            "el",
            "Greek",
            "el",
            "gemini-2.5-flash",
            _NoLimiter(),
        )

    assert fixed == 1
    assert rows[0]["translations"]["el"] == "Δεν ξέρω τι έγινε."
    assert rows[0]["translated"] == "Δεν ξέρω τι έγινε."
    assert not rows[0].get("needs_review")
    assert rows[1]["translated"] == "Ταγματάρχה;"
    assert rows[1]["needs_review"] is True


def test_validate_line_flags_remaining_leaked_source_term_when_target_already_present():
    glossary = {
        "terms": [
            {"term": "Peter", "translation": "Πέτρος", "type": "person"},
        ]
    }
    cases = [
        ("Peter, I saw Peter.", "Πέτρος, είδα τον Peter."),
        ("<i>Peter</i>, I saw <b>Peter</b>.", "<i>Πέτρος</i>, είδα τον <b>Peter</b>."),
        (r"{\i1}Peter{\i0}\NI saw Peter.", r"{\i1}Πέτρος{\i0}\NΕίδα τον Peter."),
    ]
    for orig, trans in cases:
        issues = validate_line(orig, trans, "el", glossary=glossary)
        assert any("'Peter'" in issue and "'Πέτρος'" in issue for issue in issues), (orig, trans, issues)

    # Once every occurrence is translated/inflected, QC passes cleanly.
    assert validate_line("Peter, I saw Peter.", "Πέτρος, είδα τον Πέτρο.", "el", glossary=glossary) == []
    # Word-boundary guard: substring inside another word does not false-positive.
    assert validate_line("Peter met Peterpan.", "Ο Πέτρος συνάντησε τον Peterpan.", "el", glossary=glossary) == []


def test_validate_line_skips_leaked_source_check_when_target_contains_source():
    glossary = {
        "terms": [
            {"term": "Alpha", "translation": "Ομάδα Alpha"},
            {"term": "Peter", "translation": "Peter"},
            {"term": "Nova", "translation": "nova team", "case_sensitive": False},
        ]
    }
    assert validate_line("Alpha arrived.", "Η Ομάδα Alpha έφτασε.", "el", glossary=glossary) == []
    assert validate_line("Peter arrived.", "Ο Peter έφτασε.", "el", glossary=glossary) == []
    assert validate_line("Nova arrived.", "Η nova team έφτασε.", "el", glossary=glossary) == []


def test_validate_line_leaked_source_respects_case_sensitive_and_markup():
    glossary = {
        "terms": [
            {"term": "Will", "translation": "Γουίλ", "case_sensitive": True},
            {"term": "Guild", "translation": "Συντεχνία", "case_sensitive": False},
            {"term": "red", "translation": "κόκκινο", "case_sensitive": False},
            {"term": "Arial", "translation": "Άριαλ", "case_sensitive": False},
        ]
    }
    # case_sensitive=True ignores lowercase 'will' in visible text, flags exact 'Will'
    assert validate_line("Will spoke.", "Ο Γουίλ είπε will.", "el", glossary=glossary) == []
    issues_cs = validate_line("Will met Will.", "Ο Γουίλ συνάντησε τον Will.", "el", glossary=glossary)
    assert any("'Will'" in issue and "'Γουίλ'" in issue for issue in issues_cs)

    # case_sensitive=False catches lowercase leaked 'guild'
    issues_ci = validate_line("Guild and guild.", "Η Συντεχνία και το guild.", "el", glossary=glossary)
    assert any("'Guild'" in issue and "'Συντεχνία'" in issue for issue in issues_ci)

    # HTML attributes and ASS overrides containing the source term never trigger leaked-source alerts
    assert validate_line(
        '<font color="red">Red light.</font>',
        '<font color="red">Κόκκινο φως.</font>',
        "el",
        glossary=glossary,
    ) == []
    assert validate_line(
        r"{\an8\fnArial}Arial font.",
        r"{\an8\fnArial}Γραμματοσειρά Άριαλ.",
        "el",
        glossary=glossary,
    ) == []


@pytest.mark.asyncio
async def test_repair_pass_fixes_partially_enforced_greek_oblique_leak():
    glossary = {"terms": [{"term": "Peter", "translation": "Πέτρος", "type": "person"}]}
    rows = [_line("Peter, I saw Peter.", "Πέτρος, είδα τον Peter.")]

    tickets = validate_lines(rows, "el", glossary=glossary)
    assert len(tickets) == 1
    assert any("'Peter'" in issue and "'Πέτρος'" in issue for issue in tickets[0]["issues"])

    async def still_leaked(model_name, prompt, **kwargs):
        return "1| Πέτρος, είδα τον Peter."

    with patch("adk_agents.llm_factory.generate", still_leaked):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter(), glossary=glossary
        )

    assert fixed == 0
    assert rows[0]["needs_review"] is True
    assert "'Peter'" in rows[0]["review_issues"]

    async def inflected_fix(model_name, prompt, **kwargs):
        return "1| Πέτρος, είδα τον Πέτρο."

    with patch("adk_agents.llm_factory.generate", inflected_fix):
        fixed = await run_repair_pass(
            rows, tickets, "el", "Greek", "el", "gemini-2.5-flash", _NoLimiter(), glossary=glossary
        )

    assert fixed == 1
    assert rows[0]["translated"] == "Πέτρος, είδα τον Πέτρο."
    assert "needs_review" not in rows[0]
    assert "review_issues" not in rows[0]


def test_validate_line_allows_latin_cues_with_diacritics_and_cognates_and_flags_english():
    valid_cases = [
        ("de", "I want to come closer.", "Ich will näher kommen."),
        ("de", "It was higher earlier.", "Es war früher höher."),
        ("de", "Earlier and closer!", "Fru\u0308her und na\u0308her!"),
        ("nl", "We had talked about my leg.", "We had over mijn been gepraat."),
        ("nl", "<i>We are talking about it.</i>", "<i>We praten er over.</i>"),
        ("da", "Come over here for a bit.", "Kom over her for lidt."),
        ("tr", "Take a note for every day.", "Her gün için not al."),
    ]
    for lang, src, trans in valid_cases:
        assert validate_line(src, trans, lang) == [], f"unexpected issue for ({lang}): {trans!r}"

    # Real untranslated English cues in Latin-script targets still trigger validate_line
    for lang in ("de", "nl", "da", "tr"):
        issues = validate_line(
            "Where are they going?",
            "They are going over there with your friend.",
            lang,
        )
        assert any("English" in issue for issue in issues), f"expected English issue for {lang}"


@pytest.mark.asyncio
async def test_validate_lines_and_repair_skip_passthrough_cues_without_starving_dialogue():
    """45 romaji karaoke + ASS drawing passthrough cues must not fill the 40-ticket cap
    or be overwritten by run_repair_pass, preserving full repair coverage for dialogue."""
    rows = [
        {
            **_line(f"Kimi no na wa line {i}", f"Kimi no na wa line {i}"),
            "_ass": {"kind": "lyrics", "style": "OP_Romaji", "translatable": False},
        }
        for i in range(45)
    ]
    rows.extend(
        [
            {
                **_line("m 0 0 l 100 0 100 100 0 100", "m 0 0 l 100 0 100 100 0 100"),
                "_ass": {"kind": "drawing", "style": "Default", "translatable": False},
            },
            {
                **_line("m 10 10 l 200 10 200 200", "m 10 10 l 200 10 200 200"),
                "_ass": {"kind": "drawing", "style": "Sign", "translatable": False},
            },
        ]
    )
    dialogue_idx_1 = len(rows)
    rows.append(_line("We need to leave right now.", "We need to leave right now."))
    dialogue_idx_2 = len(rows)
    rows.append(_line("<i>Watch out</i> behind you!", "Πρόσεχε πίσω σου!"))

    tickets = validate_lines(rows, "el", translate_lyrics=True)
    assert [t["index"] for t in tickets] == [dialogue_idx_1, dialogue_idx_2]

    captured_prompts = []

    async def fake_generate(model_name, prompt, **kwargs):
        captured_prompts.append(prompt)
        return "1| Πρέπει να φύγουμε αμέσως.\n2| <i>Πρόσεχε</i> πίσω σου!"

    with patch("adk_agents.llm_factory.generate", fake_generate):
        fixed = await run_repair_pass(
            rows,
            tickets,
            "el",
            "Greek",
            "el",
            "gemini-2.5-flash",
            _NoLimiter(),
            translate_lyrics=True,
        )

    assert fixed == 2
    assert len(captured_prompts) == 1
    assert "Kimi no na wa" not in captured_prompts[0]
    assert "m 0 0 l 100" not in captured_prompts[0]
    assert rows[dialogue_idx_1]["translations"]["el"] == "Πρέπει να φύγουμε αμέσως."
    assert rows[dialogue_idx_2]["translations"]["el"] == "<i>Πρόσεχε</i> πίσω σου!"
    for i in range(45):
        assert rows[i]["translations"]["el"] == f"Kimi no na wa line {i}"
    assert rows[45]["translations"]["el"] == "m 0 0 l 100 0 100 100 0 100"
    assert rows[46]["translations"]["el"] == "m 10 10 l 200 10 200 200"


@pytest.mark.asyncio
async def test_run_repair_pass_all_passthrough_tickets_returns_zero_without_llm_call():
    rows = [
        {
            **_line("Kimi no na wa", "Kimi no na wa"),
            "_ass": {"kind": "lyrics", "style": "OP_Romaji", "translatable": False},
        },
        {
            **_line("m 0 0 l 100 0 100 100", "m 0 0 l 100 0 100 100"),
            "_ass": {"kind": "drawing", "style": "Default", "translatable": False},
        },
        {
            **_line("Shining stars above us", "Shining stars above us"),
            "_ass": {"kind": "lyrics", "style": "OP_English", "translatable": True},
        },
    ]
    direct_tickets = [
        {"index": 0, "issues": ["appears untranslated"]},
        {"index": 1, "issues": ["appears untranslated"]},
        {"index": 2, "issues": ["appears untranslated"]},
    ]

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("LLM should not be called when all tickets are passthrough cues")

    with patch("adk_agents.llm_factory.generate", fail_if_called):
        fixed = await run_repair_pass(
            rows,
            direct_tickets,
            "el",
            "Greek",
            "el",
            "gemini-2.5-flash",
            _NoLimiter(),
            translate_lyrics=False,
        )

    assert fixed == 0
    assert rows[0]["translations"]["el"] == "Kimi no na wa"
    assert rows[1]["translations"]["el"] == "m 0 0 l 100 0 100 100"
    assert rows[2]["translations"]["el"] == "Shining stars above us"


@pytest.mark.asyncio
async def test_run_repair_pass_filters_mixed_passthrough_tickets_and_preserves_translatable_lyrics_and_short_dialogue():
    rows = [
        {
            **_line("Kimi no na wa", "Kimi no na wa"),
            "_ass": {"kind": "lyrics", "style": "OP_Romaji", "translatable": False},
        },
        {
            **_line("Shining stars above us", "Shining stars above us"),
            "_ass": {"kind": "lyrics", "style": "OP_English", "translatable": True},
        },
        _line("Stay back!", "Stay back!"),
    ]

    # With translate_lyrics=True, translatable song lyrics and short Latin dialogue still get tickets,
    # while _ass.translatable=False romaji karaoke is skipped.
    tickets_with_lyrics = validate_lines(rows, "el", translate_lyrics=True)
    assert [t["index"] for t in tickets_with_lyrics] == [1, 2]

    # With translate_lyrics=False, song lyrics are skipped too, leaving only dialogue.
    tickets_without_lyrics = validate_lines(rows, "el", translate_lyrics=False)
    assert [t["index"] for t in tickets_without_lyrics] == [2]

    # Even if a caller passes a direct ticket for the passthrough row alongside translatable rows,
    # run_repair_pass filters it out before prompt generation and never overwrites it.
    direct_mixed_tickets = [
        {"index": 0, "issues": ["appears untranslated"]},
        {"index": 1, "issues": ["appears untranslated"]},
        {"index": 2, "issues": ["appears untranslated"]},
    ]
    captured_prompts = []

    async def fake_generate(model_name, prompt, **kwargs):
        captured_prompts.append(prompt)
        return "1| Λαμπερά αστέρια πάνω μας\n2| Μείνε πίσω!"

    with patch("adk_agents.llm_factory.generate", fake_generate):
        fixed = await run_repair_pass(
            rows,
            direct_mixed_tickets,
            "el",
            "Greek",
            "el",
            "gemini-2.5-flash",
            _NoLimiter(),
            translate_lyrics=True,
        )

    assert fixed == 2
    assert len(captured_prompts) == 1
    assert "Kimi no na wa" not in captured_prompts[0]
    assert rows[0]["translations"]["el"] == "Kimi no na wa"
    assert rows[1]["translations"]["el"] == "Λαμπερά αστέρια πάνω μας"
    assert rows[2]["translations"]["el"] == "Μείνε πίσω!"
















