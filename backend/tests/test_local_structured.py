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
