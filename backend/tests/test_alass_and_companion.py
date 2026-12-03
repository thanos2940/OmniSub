"""Tests for alass-cli pre-translation audio sync and plain SRT companion conformance."""

import subprocess
from pathlib import Path

from services import subtitle_timing
from services.translation.export_formatter import _write_plain_srt_companion


SAMPLE_SRT = (
    "1\n"
    "00:00:01,000 --> 00:00:03,000\n"
    "Hello world\n"
)


def test_no_hardcoded_personal_paths_in_subtitle_timing(tmp_path, monkeypatch):
    assert not hasattr(subtitle_timing, "DEFAULT_ALASS_PATH")
    assert not hasattr(subtitle_timing, "DEFAULT_FFMPEG_BIN")

    fake_exe = tmp_path / "alass-cli.exe"
    fake_exe.write_bytes(b"exe")
    monkeypatch.setenv("ALASS_PATH", str(fake_exe))
    assert subtitle_timing.resolve_alass_cli() == str(fake_exe)


def test_sync_srt_falls_back_when_media_missing(tmp_path):
    text, ok = subtitle_timing.sync_srt_to_media_audio(str(tmp_path / "missing.mkv"), SAMPLE_SRT)
    assert ok is False
    assert text == SAMPLE_SRT


def test_sync_srt_success_and_timeout_fallback(tmp_path, monkeypatch):
    media = tmp_path / "ep.mkv"
    media.write_bytes(b"fake")
    fake_exe = tmp_path / "alass-cli.exe"
    fake_exe.write_bytes(b"exe")

    synced_payload = "1\n00:00:02,500 --> 00:00:04,500\nHello world\n"

    def fake_run(cmd, **kwargs):
        Path(cmd[3]).write_text(synced_payload, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subtitle_timing.subprocess, "run", fake_run)
    text, ok = subtitle_timing.sync_srt_to_media_audio(
        str(media), SAMPLE_SRT, alass_path=str(fake_exe)
    )
    assert ok is True
    assert "00:00:02,500 --> 00:00:04,500" in text

    # Timeout falls back cleanly to original SRT without raising
    def boom_timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 10)

    monkeypatch.setattr(subtitle_timing.subprocess, "run", boom_timeout)
    text2, ok2 = subtitle_timing.sync_srt_to_media_audio(
        str(media), SAMPLE_SRT, alass_path=str(fake_exe), timeout=10
    )
    assert ok2 is False
    assert text2 == SAMPLE_SRT


def test_plain_srt_companion_applies_output_conformance(tmp_path):
    media = tmp_path / "Show - S01E01.mkv"
    media.write_bytes(b"fake")
    long_line = (
        "Αυτή είναι μια πάρα πολύ μεγάλη ελληνική πρόταση υποτίτλων που ξεπερνά "
        "άνετα το όριο των σαράντα δύο χαρακτήρων ανά γραμμή."
    )
    rows = [
        {
            "_ass": {"kind": "dialogue", "translatable": True},
            "timecode": "00:00:01,000 --> 00:00:06,000",
            "original": "This is a very long English subtitle sentence exceeding forty two characters.",
            "translated": f"{{\\i1}}{long_line}{{\\i0}}",
            "translations": {"el": f"{{\\i1}}{long_line}{{\\i0}}"},
        }
    ]
    out_path = _write_plain_srt_companion(
        rows,
        media,
        "el",
        metadata={},
        project_name="Show",
        episode_name="S01E01",
        protect=False,
        force=True,
        global_config={"max_chars_per_line": 42, "max_lines": 2},
    )
    assert out_path is not None
    written = Path(out_path).read_text(encoding="utf-8-sig")
    assert "{\\i1}" not in written
    # Wrapped onto 2 lines rather than staying as one giant 125-char line
    cue_lines = [l for l in written.splitlines() if l and not l.isdigit() and "-->" not in l]
    assert len(cue_lines) >= 2
    # Original caller rows were not mutated
    assert "{\\i1}" in rows[0]["translated"]
