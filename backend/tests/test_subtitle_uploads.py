"""An uploaded subtitle in any common encoding imports (not only UTF-8), and a huge file is refused."""
from fastapi.testclient import TestClient

from main import app
from routers import source_subs
from utils import storage

SRT = "1\n00:00:01,000 --> 00:00:02,000\nCafé, señor?\n"


def test_a_windows_1252_or_utf16_srt_imports():
    storage.create_project("Upload Show", {"target_language": "Greek"})
    client = TestClient(app)
    for i, raw in enumerate((SRT.encode("cp1252"), SRT.encode("utf-16"))):
        res = client.post(f"/projects/Upload Show/episodes/S01E0{i + 1}/upload",
                          files={"file": ("ep.srt", raw, "application/x-subrip")})
        assert res.status_code == 200, res.text
        assert storage.load_episode_data("Upload Show", f"S01E0{i + 1}")[0]["original"] == "Café, señor?"


def test_a_huge_upload_is_refused(monkeypatch):
    monkeypatch.setattr(source_subs, "MAX_SUBTITLE_BYTES", 100)
    storage.create_project("Upload Show", {"target_language": "Greek"})
    res = TestClient(app).post("/projects/Upload Show/episodes/S01E01/upload",
                               files={"file": ("ep.srt", b"x" * 500, "application/x-subrip")})
    assert res.status_code == 413
