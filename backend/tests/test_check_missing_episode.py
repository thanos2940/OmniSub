"""`GET /projects/{p}/check-missing?episode=`: one episode, reported even when nothing is missing, with the number of
lines it has. The episode menu's "Check missing lines" said "0 source lines" for every complete episode (the count
was the number of missing lines)."""
from fastapi.testclient import TestClient

from main import app
from utils import storage

client = TestClient(app)


def _show():
    storage.create_project("Check Show", {"show_name": "Check Show", "target_language": "Greek"})
    storage.save_episode("Check Show", "S01E01", [
        {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello", "translated": "Γεια", "translations": {"el": "Γεια"}},
        {"id": "2", "timecode": "00:00:03,000 --> 00:00:04,000", "original": "Bye", "translated": "", "translations": {}},
        {"id": "3", "timecode": "00:00:05,000 --> 00:00:06,000", "original": " ", "translated": "", "translations": {}},
    ])
    storage.save_episode("Check Show", "S01E02", [
        {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": "Γεια", "translations": {"el": "Γεια"}},
    ])


def test_one_episode_with_a_gap():
    _show()
    body = client.get("/projects/Check Show/check-missing", params={"episode": "S01E01"}).json()
    [ep] = body["results"]
    assert ep["episode_name"] == "S01E01" and ep["total_lines"] == 2 and ep["missing_count"] == 1
    assert [line["line_index"] for line in ep["lines"]] == [1]


def test_a_complete_episode_is_reported_with_its_line_count():
    _show()
    [ep] = client.get("/projects/Check Show/check-missing", params={"episode": "S01E02"}).json()["results"]
    assert ep["missing_count"] == 0 and ep["total_lines"] == 1


def test_the_whole_project_still_lists_only_episodes_with_gaps():
    _show()
    body = client.get("/projects/Check Show/check-missing").json()
    assert [r["episode_name"] for r in body["results"]] == ["S01E01"] and body["total_missing"] == 1
