"""Alignment audit — deterministic, zero-token detection of translation/source drift."""

from utils.alignment_audit import (
    _expanded_finding_indices,
    audit_alignment,
    alignment_tickets,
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