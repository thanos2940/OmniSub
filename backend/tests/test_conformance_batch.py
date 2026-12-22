"""Tests for POST /projects/{project_name}/conformance/measure-batch."""

from unittest.mock import patch

from fastapi.testclient import TestClient

from main import app
from routers.review import (
    MeasureConformanceBatchRequest,
    MeasureConformanceRequest,
    measure_conformance_batch,
)
from utils import storage, subtitle_conformance


client = TestClient(app)


def test_measure_conformance_batch_matches_single_endpoint_and_loads_config_once():
    """Batch endpoint returns identical fields to single-line endpoint and loads global config once."""
    custom_config = {
        "max_cps": 18.0,
        "max_chars_per_line": 40,
        "max_lines": 2,
    }
    storage.save_global_config(custom_config)

    items = [
        # Conformant short line with HTML/ASS tags
        {
            "text": "<i>Hello world</i>",
            "timecode": "00:00:01,000 --> 00:00:04,000",
        },
        # Violates CPS, max line length, and line count
        {
            "text": (
                "This line is intentionally way longer than forty visible characters\n"
                "Second line of text\n"
                "Third line exceeds max lines"
            ),
            "timecode": "00:00:05,000 --> 00:00:06,000",
        },
        # ASS line break \N and override tag
        {
            "text": "{\\an8}Line one\\NLine two",
            "timecode": "00:00:10,000 --> 00:00:13,000",
        },
    ]

    expected_single = []
    for item in items:
        res = client.post("/projects/DemoShow/conformance/measure", json=item)
        assert res.status_code == 200
        expected_single.append(res.json())

    # HTTP route check: default_limits runs once for the entire batch
    with patch.object(
        subtitle_conformance, "default_limits", wraps=subtitle_conformance.default_limits
    ) as mock_limits:
        batch_res = client.post(
            "/projects/DemoShow/conformance/measure-batch",
            json={"items": items},
        )
        assert batch_res.status_code == 200
        assert mock_limits.call_count == 1

    body = batch_res.json()
    assert "results" in body
    assert len(body["results"]) == len(items)

    for actual, expected in zip(body["results"], expected_single):
        assert actual == expected
        assert set(actual.keys()) == {"metrics", "limits", "is_conformant", "issues"}

    assert body["results"][0]["is_conformant"] is True
    assert body["results"][0]["issues"] == []
    assert body["results"][1]["is_conformant"] is False
    assert len(body["results"][1]["issues"]) == 3

    # Direct handler check (isolated from auth middleware): load_global_config runs exactly once
    req = MeasureConformanceBatchRequest(
        items=[MeasureConformanceRequest(**item) for item in items]
    )
    with patch.object(storage, "load_global_config", wraps=storage.load_global_config) as mock_load:
        direct_body = measure_conformance_batch("DemoShow", req)
        assert mock_load.call_count == 1
    assert direct_body == body


def test_measure_conformance_batch_empty_items():
    """Empty batch returns an empty results list without loading global config."""
    res = client.post(
        "/projects/DemoShow/conformance/measure-batch",
        json={"items": []},
    )
    assert res.status_code == 200
    assert res.json() == {"results": []}

    req = MeasureConformanceBatchRequest(items=[])
    with patch.object(storage, "load_global_config", wraps=storage.load_global_config) as mock_load:
        assert measure_conformance_batch("DemoShow", req) == {"results": []}
        assert mock_load.call_count == 0
