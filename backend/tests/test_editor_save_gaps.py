"""An editor save that leaves lines untranslated is recorded as incomplete, not as fully translated."""
from fastapi.testclient import TestClient

from main import app
from utils import storage

SRT = "\n\n".join([
    "1\n00:00:01,000 --> 00:00:03,000\nHello there.",
    "2\n00:00:04,000 --> 00:00:06,000\nWhere are we going?",
    "3\n00:00:07,000 --> 00:00:09,000\nTo the harbor, Captain.",
]) + "\n"


def _save(client, name, translations):
    client.post("/projects", json={"name": name, "target_language": "Greek", "type": "show"})
    res = client.post(f"/projects/{name}/episodes/S01E01/upload", files={"file": ("ep.srt", SRT, "text/plain")})
    assert res.status_code == 200
    data = client.get(f"/projects/{name}/episodes/S01E01").json()["data"]
    for line, text in zip(data, translations):
        line["translated"] = text
    assert client.post(f"/projects/{name}/episodes/S01E01/save", json={"data": data}).status_code == 200
    return storage.load_episode_metadata(name, "S01E01")


def test_partial_save_counts_the_untranslated_lines():
    with TestClient(app) as client:
        meta = _save(client, "GapSavePartial", ["Γεια σου.", "", ""])
    assert meta["translated"] is True
    assert meta["translation_gaps"]["dialogue"] == 2


def test_full_save_has_no_gaps():
    with TestClient(app) as client:
        meta = _save(client, "GapSaveFull", ["Γεια σου.", "Πού πάμε;", "Στο λιμάνι, καπετάνιε."])
    assert meta["translation_gaps"]["dialogue"] == 0
