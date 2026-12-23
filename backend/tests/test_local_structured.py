import json
import logging
import pytest
from unittest.mock import patch
from utils.structured_output import use_structured_output, use_source_echo, parse_structured, SceneTranslationResponse


def test_use_structured_output_enabled_by_default():
    """Test structured output is enabled for Gemini models."""
    mock_config = {"structured_output_enabled": True}
    with patch("utils.storage.load_global_config", return_value=mock_config):
        assert use_structured_output("gemini-2.5-flash") is True
        assert use_structured_output("gemini-flash-lite-latest") is True


def test_use_structured_output_disabled():
    """Test structured output can be globally disabled."""
    mock_config = {"structured_output_enabled": False}
    with patch("utils.storage.load_global_config", return_value=mock_config):
        assert use_structured_output("gemini-2.5-flash") is False


def test_use_source_echo_setting():
    """Test source-echo guard depends on structured output and setting."""
    mock_config = {"structured_output_enabled": True, "source_echo_enabled": True}
    with patch("utils.storage.load_global_config", return_value=mock_config):
        assert use_source_echo("gemini-2.5-flash") is True

    mock_config_off = {"structured_output_enabled": True, "source_echo_enabled": False}
    with patch("utils.storage.load_global_config", return_value=mock_config_off):
        assert use_source_echo("gemini-2.5-flash") is False


def test_parse_structured_json():
    """Test parsing structured output JSON responses."""
    json_text = '{"lines": [{"i": 1, "t": "Γεια σας"}, {"i": 2, "t": "Κόσμε"}]}'
    res = parse_structured(json_text)
    assert len(res) == 2
    assert res[0]["index"] == 1
    assert res[0]["text"] == "Γεια σας"
    assert res[1]["index"] == 2
    assert res[1]["text"] == "Κόσμε"


def test_parse_structured_duplicate_n_plus_1_skips_merge_and_renumber(caplog):
    """Duplicate indices in an N+1 JSON batch must skip heuristic merging and 1..N renumbering."""
    payload = json.dumps({
        "lines": [
            {"i": 1, "t": "Wait,"},
            {"i": 2, "t": "let us go."},
            {"i": 3, "t": "Stay here."},
            {"i": 4, "t": "First four."},
            {"i": 4, "t": "Duplicate four."},
            {"i": 5, "t": "Done."},
        ]
    })
    with caplog.at_level(logging.WARNING, logger="omnisub.structured_output"):
        res = parse_structured(payload, expected_count=5)

    assert len(res) == 6
    assert [r["index"] for r in res] == [1, 2, 3, 4, 4, 5]
    assert res[0]["text"] == "Wait,"
    assert res[1]["text"] == "let us go."
    assert any("Duplicate line indices detected" in rec.message and "4" in rec.message for rec in caplog.records)


def test_parse_structured_duplicate_plus_omitted_preserves_duplicate_index(caplog):
    """Duplicate plus omitted index in an N-length JSON batch must preserve the duplicate index."""
    payload = json.dumps({
        "lines": [
            {"i": 1, "t": "One."},
            {"i": 2, "t": "Two A."},
            {"i": 2, "t": "Two B."},
            {"i": 4, "t": "Four."},
            {"i": 5, "t": "Five."},
        ]
    })
    with caplog.at_level(logging.WARNING, logger="omnisub.structured_output"):
        res = parse_structured(payload, expected_count=5)

    assert len(res) == 5
    assert [r["index"] for r in res] == [1, 2, 2, 4, 5]
    assert any("Duplicate line indices detected" in rec.message and "2" in rec.message for rec in caplog.records)


def test_parse_structured_preserves_recap_without_source_echo():
    """Recap subtitles must not be wiped when source echo is omitted or blank."""
    payload = json.dumps({
        "lines": [
            {"i": 1, "t": "Προηγουμένως στη σειρά Spy x Family"},
            {"i": 2, "t": "Previously on Spy x Family", "s": ""},
            {"i": 3, "t": "Προηγουμένως στη σειρά...", "s": "   "},
        ]
    })
    res = parse_structured(payload)

    assert len(res) == 3
    assert res[0]["text"] == "Προηγουμένως στη σειρά Spy x Family"
    assert res[0]["src_head"] == ""
    assert res[0]["source_text"] == ""
    assert res[1]["text"] == "Previously on Spy x Family"
    assert res[1]["src_head"] == ""
    assert res[1]["source_text"] == ""
    assert res[2]["text"] == "Προηγουμένως στη σειρά..."
    assert res[2]["src_head"] == "   "
    assert res[2]["source_text"] == "   "


def test_parse_structured_wipes_summary_tag_and_non_recap_summary_echo():
    """Summary tags still wipe without source echo, and recap phrases wipe with non-recap source."""
    payload = json.dumps({
        "lines": [
            {"i": 1, "t": "[S01E04] Οι Φόρτζερ φτάνουν στην Ακαδημία"},
            {"i": 2, "s": "Where is Anya?", "t": "Προηγουμένως στη σειρά, η Άνια πέρασε."},
        ]
    })
    res = parse_structured(payload)

    assert len(res) == 2
    assert res[0]["text"] == ""
    assert res[1]["text"] == ""


def test_parse_structured_skips_non_scalar_and_boolean_indices():
    """Malformed list, dict, boolean, or non-numeric indices are skipped without dropping valid items."""
    payload = json.dumps({
        "lines": [
            {"i": 1, "t": "Πρώτη γραμμή"},
            {"i": [2], "t": "Bad list index"},
            {"i": {"n": 3}, "t": "Bad dict index"},
            {"i": True, "t": "Bad bool true"},
            {"i": False, "t": "Bad bool false"},
            {"i": "bad", "t": "Bad string index"},
            {"i": "3", "t": "Τρίτη γραμμή"},
        ]
    })
    res = parse_structured(payload)

    assert [(r["index"], r["text"]) for r in res] == [
        (1, "Πρώτη γραμμή"),
        (3, "Τρίτη γραμμή"),
    ]


def test_parse_structured_all_invalid_indices_falls_back():
    """When every JSON item has an invalid index, parse_structured keeps its empty fallback."""
    payload = json.dumps({
        "lines": [
            {"i": [1], "t": "List index"},
            {"i": True, "t": "Bool index"},
            {"i": {"k": 2}, "t": "Dict index"},
        ]
    })
    assert parse_structured(payload) == []


def test_parse_structured_preserves_commas_before_brackets_in_strings():
    """Valid JSON strings containing ', ]' or ', }' must not be mutated."""
    from utils.llm_utils import loads_tolerant

    payload = json.dumps({
        "lines": [
            {"i": 1, "t": "Wait, ] really?"},
            {"i": 2, "t": "Hello, } world"},
            {"i": 3, "t": 'Wait, " ] " } really?'},
        ]
    })
    decoded = loads_tolerant(payload)
    assert decoded["lines"][0]["t"] == "Wait, ] really?"
    assert decoded["lines"][1]["t"] == "Hello, } world"
    assert decoded["lines"][2]["t"] == 'Wait, " ] " } really?'

    res = parse_structured(payload)
    assert [(r["index"], r["text"]) for r in res] == [
        (1, "Wait, ] really?"),
        (2, "Hello, } world"),
        (3, 'Wait, " ] " } really?'),
    ]


def test_parse_structured_repairs_trailing_comma_without_mutating_strings():
    """Real trailing commas are repaired while ', ]' and ', }' inside strings stay intact."""
    from utils.llm_utils import loads_tolerant

    payload = (
        '{"lines": ['
        '{"i": 1, "t": "Wait, ] really?"}, '
        '{"i": 2, "t": "Hello, } world",}, '
        '{"i": 3, "t": "Escaped \\" , ] \\" and slash \\\\"},'
        '],}'
    )
    decoded = loads_tolerant(payload)
    assert decoded["lines"][0]["t"] == "Wait, ] really?"
    assert decoded["lines"][1]["t"] == "Hello, } world"
    assert decoded["lines"][2]["t"] == 'Escaped " , ] " and slash \\'

    res = parse_structured(payload)
    assert [(r["index"], r["text"]) for r in res] == [
        (1, "Wait, ] really?"),
        (2, "Hello, } world"),
        (3, 'Escaped " , ] " and slash \\'),
    ]


def test_parse_structured_handles_prose_with_braces_around_json():
    """Prose with balanced or unmatched braces before/after JSON must not break extraction."""
    from utils.llm_utils import extract_json_text, loads_tolerant

    # Balanced {note} before a JSON array
    prefixed_array = 'Here is the translation {note}: [{"i": 1, "t": "Line one"}, {"i": 2, "t": "Line two"}]'
    assert extract_json_text(prefixed_array) == '[{"i": 1, "t": "Line one"}, {"i": 2, "t": "Line two"}]'
    assert loads_tolerant(prefixed_array) == [{"i": 1, "t": "Line one"}, {"i": 2, "t": "Line two"}]
    res_array = parse_structured(prefixed_array)
    assert [(r["index"], r["text"]) for r in res_array] == [(1, "Line one"), (2, "Line two")]

    # Unmatched '{' in prose before a JSON object
    unmatched_prefix = 'Note { draft output: {"lines": [{"i": 1, "t": "Recovered"}]}'
    assert loads_tolerant(unmatched_prefix) == {"lines": [{"i": 1, "t": "Recovered"}]}
    res_unmatched = parse_structured(unmatched_prefix)
    assert [(r["index"], r["text"]) for r in res_unmatched] == [(1, "Recovered")]

    # Trailing prose containing {...} after a JSON object
    trailing_prose = '{"lines": [{"i": 1, "t": "Done"}]} Hope this helps {extra}!'
    assert extract_json_text(trailing_prose) == '{"lines": [{"i": 1, "t": "Done"}]}'
    assert loads_tolerant(trailing_prose) == {"lines": [{"i": 1, "t": "Done"}]}
    res_trailing = parse_structured(trailing_prose)
    assert [(r["index"], r["text"]) for r in res_trailing] == [(1, "Done")]


