import json
import logging

from utils.review_pipeline import _parse_review_response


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
