"""QC funnel (v2 D6) — validator and batched-repair behavior."""

import pytest
from unittest.mock import AsyncMock, patch

from utils.qc_funnel import (
    _ends_terminal,
    _latin_ratio,
    _looks_truncated,
    _strip_tags,
    build_repair_prompt,
    run_repair_pass,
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


