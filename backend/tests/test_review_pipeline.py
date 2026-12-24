import json
import logging

from adk_agents.reviewer_agent import _build_glossary_ref
from utils.review_pipeline import (
    ReviewResult,
    _compile_person_pattern,
    _parse_review_response,
    apply_review_results,
    select_lines_for_review,
)


def _sample_item(index=1, accuracy=0.4, issues="Wrong term", suggestion="Σωστή απόδοση"):
    return {
        "index": index,
        "scores": {"accuracy": accuracy},
        "issues": issues,
        "suggestion": suggestion,
    }


def test_parse_review_response_strips_think_block_with_brackets():
    payload = (
        "<think>\n"
        "Checking line [1] and [2] against glossary [Hero].\n"
        "Line [1] has a mistranslation.\n"
        "</think>\n"
        + json.dumps([_sample_item(index=1, accuracy=0.4)])
    )

    results = _parse_review_response(payload, retranslation_threshold=0.70, allowed_indices=[0, 1])
    assert len(results) == 1
    assert results[0].line_index == 0
    assert results[0].avg_score == 0.4
    assert results[0].needs_retranslation is True
    assert results[0].suggestion == "Σωστή απόδοση"


def test_parse_review_response_strips_reasoning_block():
    payload = (
        "[REASONING]\n"
        "Inspecting batch [1, 2, 3]. Line 2 needs a fix.\n"
        "[/REASONING]\n"
        + json.dumps([_sample_item(index=2, accuracy=0.5, issues="Awkward phrasing", suggestion="Καλύτερη φράση")])
    )

    results = _parse_review_response(payload, retranslation_threshold=0.70, allowed_indices=[0, 1, 2])
    assert len(results) == 1
    assert results[0].line_index == 1
    assert results[0].issues == "Awkward phrasing"
    assert results[0].suggestion == "Καλύτερη φράση"
    assert results[0].needs_retranslation is True


def test_parse_review_response_handles_bracketed_prose_and_numeric_list_preamble():
    payload = (
        "[Reviewer Summary] Reviewed lines [1, 5]:\n"
        + json.dumps([_sample_item(index=5, accuracy=0.6, issues="Glossary mismatch", suggestion="Διορθωμένο")])
    )

    results = _parse_review_response(payload, retranslation_threshold=0.70, allowed_indices=[0, 4])
    assert len(results) == 1
    assert results[0].line_index == 4
    assert results[0].issues == "Glossary mismatch"
    assert results[0].suggestion == "Διορθωμένο"


def test_parse_review_response_handles_fenced_json_inside_prose():
    payload = (
        "Here are the review findings for lines [1, 2]:\n"
        "```json\n"
        + json.dumps([_sample_item(index=1, accuracy=0.8, issues="Minor tone issue", suggestion="Πιο φυσικό")])
        + "\n```\n"
        "All other lines [2] look fine."
    )

    results = _parse_review_response(payload, retranslation_threshold=0.70, allowed_indices=[0, 1])
    assert len(results) == 1
    assert results[0].line_index == 0
    assert results[0].avg_score == 0.8
    assert results[0].needs_retranslation is False


def test_parse_review_response_preserves_brackets_inside_json_strings():
    payload = json.dumps([
        _sample_item(
            index=1,
            accuracy=0.45,
            issues="Missing [KEEP] glossary marker and [SFX] cue",
            suggestion="[SFX] Σωστή μετάφραση",
        )
    ])

    results = _parse_review_response(payload, retranslation_threshold=0.70, allowed_indices=[0])
    assert len(results) == 1
    assert results[0].issues == "Missing [KEEP] glossary marker and [SFX] cue"
    assert results[0].suggestion == "[SFX] Σωστή μετάφραση"


def test_parse_review_response_clean_empty_array_without_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="utils.review_pipeline"):
        assert _parse_review_response("[]") == []
        assert _parse_review_response("<think>Checked [1, 2], all good.</think>\n```json\n[]\n```") == []
        assert _parse_review_response("Reviewed lines [1, 5]:\n[]") == []

    assert caplog.records == []


def test_parse_review_response_empty_or_whitespace_returns_empty_without_raising():
    assert _parse_review_response("") == []
    assert _parse_review_response("   \n\t  ") == []
    assert _parse_review_response(None) == []  # type: ignore[arg-type]


def test_parse_review_response_malformed_json_logs_warning_and_returns_empty(caplog):
    with caplog.at_level(logging.WARNING, logger="utils.review_pipeline"):
        res1 = _parse_review_response("No issues found in this batch.")
        res2 = _parse_review_response('Reviewed lines [1, 5]: [{"index": 1, "scores": {broken')

    assert res1 == []
    assert res2 == []
    assert len(caplog.records) == 2


def test_parse_review_response_preserves_index_and_threshold_validation():
    payload = (
        "<think>Evaluating lines [1, 2, 3]</think>\n"
        + json.dumps([
            {"index": 0, "scores": {"accuracy": 0.2}, "issues": "zero", "suggestion": "x"},
            {"index": 3, "scores": {"accuracy": 0.2}, "issues": "unrequested", "suggestion": "x"},
            {"index": 1, "scores": {"accuracy": 0.65, "fluency": 0.70}, "issues": "below", "suggestion": "fix1"},
            {"index": 2, "scores": {"accuracy": 0.70, "fluency": 0.80}, "issues": "above", "suggestion": "fix2"},
        ])
    )

    results = _parse_review_response(payload, retranslation_threshold=0.70, allowed_indices=[0, 1])
    assert len(results) == 2
    assert results[0].line_index == 0
    assert results[0].avg_score == 0.675
    assert results[0].needs_retranslation is True
    assert results[1].line_index == 1
    assert results[1].avg_score == 0.75
    assert results[1].needs_retranslation is False


def test_apply_review_results_accepts_visual_twin_suggestion_and_rejects_unmapped_fragment():
    parsed_srt = [
        {
            "original": "I don't know what happened.",
            "translated": "Δεν ξέρω τι συνέβη.",
            "translations": {"el": "Δεν ξέρω τι συνέβη."},
        },
        {
            "original": "Can you hear me?",
            "translated": "Με ακούς;",
            "translations": {"el": "Με ακούς;"},
        },
        {
            "original": "Major!",
            "translated": "Ταγματάρχη!",
            "translations": {"el": "Ταγματάρχη!"},
        },
    ]
    results = [
        ReviewResult(
            line_index=0,
            scores={"accuracy": 0.4},
            avg_score=0.4,
            issues="Awkward verb choice",
            suggestion="Δεv ξέρω τι έγινε.",  # Latin 'v' visual twin
            needs_retranslation=True,
        ),
        ReviewResult(
            line_index=1,
            scores={"accuracy": 0.4},
            avg_score=0.4,
            issues="Plural needed",
            suggestion="Με ακούsheτε;",  # unmapped Latin fragment
            needs_retranslation=True,
        ),
        ReviewResult(
            line_index=2,
            scores={"accuracy": 0.4},
            avg_score=0.4,
            issues="Tone",
            suggestion="Ταγματάρχה!",  # stray Hebrew character
            needs_retranslation=True,
        ),
    ]

    stats = apply_review_results(parsed_srt, results, lang_code="el", primary_code="el")

    assert stats["retranslated"] == 1
    assert stats["rejected"] == 2
    assert parsed_srt[0]["translated"] == "Δεν ξέρω τι έγινε."
    assert parsed_srt[0]["translations"]["el"] == "Δεν ξέρω τι έγινε."
    assert parsed_srt[1]["translated"] == "Με ακούς;"
    assert parsed_srt[1]["needs_review"] is True
    assert parsed_srt[2]["translated"] == "Ταγματάρχη!"
    assert parsed_srt[2]["needs_review"] is True


def test_compile_person_pattern_accepts_character_person_mixed_and_case_variants():
    glossary = {
        "terms": [
            {"term": "Tanjiro", "translation": "Τάντζιρο", "type": "character"},
            {"term": "tanjiro", "translation": "Τάντζιρο", "type": "person"},
            {"term": "Tanjiro Kamado", "translation": "Τάντζιρο Καμάντο", "type": "Character"},
            {"term": "Nezuko", "translation": "Νέζουκο", "type": "  PERSON  "},
            {"term": "Tokyo", "translation": "Τόκιο", "type": "location"},
            {"term": "MissingType", "translation": "Χωρίς τύπο"},
            {"term": "NoneType", "translation": "Κενός τύπος", "type": None},
            {"term": "IntType", "translation": "Αριθμός", "type": 42},
            {"term": "ListType", "translation": "Λίστα", "type": ["character"]},
        ]
    }

    pattern = _compile_person_pattern(glossary)
    assert pattern is not None

    # Longest-first alternation matches full character name instead of shorter prefix
    match = pattern.search("We saw Tanjiro Kamado and Nezuko arrive.")
    assert match is not None
    assert match.group(0) == "Tanjiro Kamado"
    assert pattern.search("Nezuko stayed calm.") is not None
    assert pattern.search("Tokyo MissingType NoneType IntType ListType") is None


def test_compile_person_pattern_returns_none_for_missing_or_invalid_types_only():
    glossary = {
        "terms": [
            {"term": "Mount Sagiri", "translation": "Όρος Σαγκίρι", "type": "location"},
            {"term": "NoType", "translation": "Χωρίς τύπο"},
            {"term": "NullType", "translation": "Κενό", "type": None},
            {"term": "NumericType", "translation": "Αριθμός", "type": 123},
        ]
    }
    assert _compile_person_pattern(glossary) is None


def test_select_lines_for_review_selects_character_and_person_glossary_terms():
    rows = [
        {"original": "The mountain road is quiet.", "translated": "Ο ορεινός δρόμος είναι ήσυχος."},
        {"original": "Tanjiro walked toward the village.", "translated": "Ο Τάντζιρο περπάτησε προς το χωριό."},
        {"original": "Nezuko waited inside the cabin.", "translated": "Η Νέζουκο περίμενε μέσα στην καλύβα."},
        {"original": "Zenitsu watched the lantern.", "translated": "Ο Ζένιτσου κοίταζε το φανάρι."},
        {"original": "The wind blew over Mount Sagiri.", "translated": "Ο άνεμος φυσούσε στο Όρος Σαγκίρι."},
    ]
    glossary = {
        "terms": [
            {"term": "Tanjiro", "translation": "Τάντζιρο", "type": "character"},
            {"term": "Nezuko", "translation": "Νέζουκο", "type": "CHARACTER"},
            {"term": "Zenitsu", "translation": "Ζένιτσου", "type": "person"},
            {"term": "Mount Sagiri", "translation": "Όρος Σαγκίρι", "type": "location"},
            {"term": "village", "translation": "χωριό"},
            {"term": "cabin", "translation": "καλύβα", "type": None},
            {"term": "lantern", "translation": "φανάρι", "type": 99},
        ]
    }

    selected = select_lines_for_review(rows, glossary, max_review_pct=1.0, target_lang_code="el")
    assert set(selected) == {1, 2, 3}


def test_build_glossary_ref_prioritizes_character_and_person_over_30_plus_other_terms():
    location_terms = [
        {"term": f"Location{i}", "translation": f"Τοποθεσία{i}", "type": "location"}
        for i in range(32)
    ]
    glossary = {
        "terms": [
            *location_terms,
            {"term": "MissingTypeTerm", "translation": "Χωρίς τύπο"},
            {"term": "NoneTypeTerm", "translation": "Κενό", "type": None},
            {"term": "NonStringTypeTerm", "translation": "Μη συμβολοσειρά", "type": 123},
            {"term": "Tanjiro", "translation": "Τάντζιρο", "type": "character", "gender": "masculine"},
            {"term": "Nezuko", "translation": "Νέζουκο", "type": "Character", "gender": "feminine"},
            {"term": "Inosuke", "translation": "Ινόσουκε", "type": "person", "gender": "masculine"},
        ]
    }

    ref = _build_glossary_ref(glossary, max_terms=30)
    lines = ref.splitlines()

    assert len(lines) == 30
    assert lines[0] == "- Tanjiro -> Τάντζιρο (character, masculine)"
    assert lines[1] == "- Nezuko -> Νέζουκο (Character, feminine)"
    assert lines[2] == "- Inosuke -> Ινόσουκε (person, masculine)"
    assert "Tanjiro" in ref
    assert "Nezuko" in ref
    assert "Inosuke" in ref


def test_build_glossary_ref_handles_missing_none_and_non_string_types_safely():
    glossary = {
        "terms": [
            {"term": "Mystery", "translation": "Μυστήριο"},
            {"term": "NullMeta", "translation": "Κενό", "type": None},
            {"term": "NumericMeta", "translation": "Αριθμός", "type": 404},
            {"term": "Hero", "translation": "Ήρωας", "type": "  CHARACTER  "},
        ]
    }

    ref = _build_glossary_ref(glossary, max_terms=30)
    lines = ref.splitlines()

    assert lines[0] == "- Hero -> Ήρωας (CHARACTER)"
    assert "- Mystery -> Μυστήριο" in lines
    assert "- NullMeta -> Κενό" in lines
    assert "- NumericMeta -> Αριθμός" in lines

def test_apply_review_results_accepts_english_suggestion_when_lang_codes_omitted():
    parsed_srt = [
        {
            "original": "We must leave before nightfall.",
            "translated": "We must go before dark.",
        },
    ]
    results = [
        ReviewResult(
            line_index=0,
            scores={"accuracy": 0.5},
            avg_score=0.5,
            issues="More natural phrasing",
            suggestion="We have to go before it gets dark.",
            needs_retranslation=True,
        ),
    ]

    stats = apply_review_results(parsed_srt, results, lang_code=None, primary_code=None)

    assert stats["retranslated"] == 1
    assert stats["rejected"] == 0
    assert parsed_srt[0]["translated"] == "We have to go before it gets dark."

