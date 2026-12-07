"""Tests for extracting embedded target-language (Greek) tracks without AI translation."""

from pathlib import Path
from unittest.mock import MagicMock
import pytest

from services.autopilot import media_inspect


def test_extract_embedded_target_writes_utf8_srt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    video = tmp_path / "JoJo - S06E10.mkv"
    video.write_bytes(b"fake-mkv")

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        out_path = Path(cmd[-1])
        out_path.write_text("1\n00:00:01,000 --> 00:00:03,000\nΓεια σου κόσμε!\n", encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("shutil.which", lambda name: "ffmpeg" if name == "ffmpeg" else None)
    monkeypatch.setattr("subprocess.run", fake_run)

    outputs = media_inspect.extract_embedded_target(
        str(video),
        {"stream_index": 18, "codec": "subrip", "is_ass": False},
        target_code="el",
    )
    expected = tmp_path / "JoJo - S06E10.el.srt"
    assert outputs == [str(expected)]
    assert expected.is_file()
    assert "Γεια σου κόσμε!" in expected.read_text(encoding="utf-8-sig")
