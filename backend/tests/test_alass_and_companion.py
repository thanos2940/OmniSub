"""Tests for alass-cli pre-translation audio sync and plain SRT companion conformance."""

import subprocess
from pathlib import Path

from services import subtitle_timing
from services.translation.export_formatter import _ass_rows_to_srt, _write_plain_srt_companion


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


def test_ass_rows_to_srt_and_companion_strip_overrides_without_dropping_or_leaking(tmp_path):
    media = tmp_path / "Show - S01E02.mkv"
    media.write_bytes(b"fake")
    rows = [
        {
            "_ass": {"kind": "dialogue", "translatable": True},
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": "Cue 1",
            "translated": "{\\i1Hello world",
            "translations": {"el": "{\\i1Hello world"},
        },
        {
            "_ass": {"kind": "dialogue", "translatable": True},
            "timecode": "00:00:04,000 --> 00:00:06,000",
            "original": "Cue 2",
            "translated": "{\\i1Hello {world}",
            "translations": {"el": "{\\i1Hello {world}"},
        },
        {
            "_ass": {"kind": "dialogue", "translatable": True},
            "timecode": "00:00:07,000 --> 00:00:09,000",
            "original": "Cue 3",
            "translated": "Keep {this} word",
            "translations": {"el": "Keep {this} word"},
        },
        {
            "_ass": {"kind": "dialogue", "translatable": True},
            "timecode": "00:00:10,000 --> 00:00:12,000",
            "original": "Cue 4",
            "translated": r"{\an8{\i1}Hello\Nline\nbreak\hhere",
            "translations": {"el": r"{\an8{\i1}Hello\Nline\nbreak\hhere"},
        },
        {
            "_ass": {"kind": "dialogue", "translatable": True},
            "timecode": "00:00:13,000 --> 00:00:15,000",
            "original": "Cue 5",
            "translated": "{\\i1}{\\i0}",
            "translations": {"el": "{\\i1}{\\i0}"},
        },
    ]

    expected_srt = (
        "1\n00:00:01,000 --> 00:00:03,000\nHello world\n\n"
        "2\n00:00:04,000 --> 00:00:06,000\nHello world\n\n"
        "3\n00:00:07,000 --> 00:00:09,000\nKeep this word\n\n"
        "4\n00:00:10,000 --> 00:00:12,000\nHello\nline\nbreak here\n"
    )
    assert _ass_rows_to_srt(rows, "el") == expected_srt

    out_path = _write_plain_srt_companion(
        rows,
        media,
        "el",
        metadata={},
        project_name="Show",
        episode_name="S01E02",
        protect=False,
        force=True,
        global_config={"max_chars_per_line": 42, "max_lines": 3},
    )
    assert out_path is not None
    written = Path(out_path).read_text(encoding="utf-8-sig")
    assert "{\\i1" not in written
    assert "{" not in written and "}" not in written
    assert "1\n00:00:01,000 --> 00:00:03,000\nHello world\n" in written
    assert "2\n00:00:04,000 --> 00:00:06,000\nHello world\n" in written
    assert "3\n00:00:07,000 --> 00:00:09,000\nKeep this word\n" in written
    assert "4\n00:00:10,000 --> 00:00:12,000\nHello\n" in written
    assert "break here" in written
    # Override-only cue 5 was dropped
    assert "00:00:13,000 --> 00:00:15,000" not in written
    # Original caller rows were not mutated
    assert rows[0]["translated"] == "{\\i1Hello world"


def test_ass_rows_to_srt_and_companion_collapse_internal_blank_lines(tmp_path):
    from utils.srt_parser import parse_srt

    media = tmp_path / "Show - S01E03.mkv"
    media.write_bytes(b"fake")
    rows = [
        {
            "_ass": {"kind": "dialogue", "translatable": True},
            "timecode": "00:00:01,000 --> 00:00:03,000",
            "original": "First\nSecond",
            "translated": "Line 1\n\nLine 2",
            "translations": {"el": "Line 1\n\nLine 2"},
        },
        {
            "_ass": {"kind": "dialogue", "translatable": True},
            "timecode": "00:00:04,000 --> 00:00:06,000",
            "original": "Whitespace blank",
            "translated": "Alpha\r\n  \t \r\n\r\nBeta",
            "translations": {"el": "Alpha\r\n  \t \r\n\r\nBeta"},
        },
        {
            "_ass": {"kind": "dialogue", "translatable": True},
            "timecode": "00:00:07,000 --> 00:00:09,000",
            "original": "ASS double break",
            "translated": r"{\i1}Top\N\NBottom{\i0}",
            "translations": {"el": r"{\i1}Top\N\NBottom{\i0}"},
        },
        {
            # Stacked duplicate that only differs by internal blank line -> deduplicated
            "_ass": {"kind": "dialogue", "translatable": True},
            "timecode": "00:00:07,000 --> 00:00:09,000",
            "original": "ASS single break duplicate",
            "translated": r"Top\NBottom",
            "translations": {"el": r"Top\NBottom"},
        },
        {
            # Whitespace/newline-only cue -> skipped
            "_ass": {"kind": "dialogue", "translatable": True},
            "timecode": "00:00:10,000 --> 00:00:12,000",
            "original": "Blank only",
            "translated": r"\N   \N\h",
            "translations": {"el": r"\N   \N\h"},
        },
    ]

    direct_srt = _ass_rows_to_srt(rows, "el")
    parsed_direct = parse_srt(direct_srt)
    assert [c["id"] for c in parsed_direct] == ["1", "2", "3"]
    assert [c["original"] for c in parsed_direct] == [
        "Line 1\nLine 2",
        "Alpha\nBeta",
        "Top\nBottom",
    ]

    out_path = _write_plain_srt_companion(
        rows,
        media,
        "el",
        metadata={},
        project_name="Show",
        episode_name="S01E03",
        protect=False,
        force=True,
        global_config={"max_chars_per_line": 42, "max_lines": 2},
    )
    assert out_path is not None
    written = Path(out_path).read_text(encoding="utf-8-sig")
    parsed_companion = parse_srt(written)
    assert [c["id"] for c in parsed_companion] == ["1", "2", "3"]
    assert [c["original"] for c in parsed_companion] == [
        "Line 1\nLine 2",
        "Alpha\nBeta",
        "Top\nBottom",
    ]


def test_resolve_alass_cli_rejects_invalid_paths_and_falls_through(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("ALASS_PATH", raising=False)
    monkeypatch.delenv("ALASS_CLI", raising=False)
    monkeypatch.setattr(subtitle_timing.shutil, "which", lambda _name: None)

    marker = tmp_path / "marker.sh"
    marker.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    alass_dir = tmp_path / "alass-dir"
    alass_dir.mkdir()

    with caplog.at_level("WARNING", logger=subtitle_timing.__name__):
        assert subtitle_timing.resolve_alass_cli(str(marker)) is None
        assert subtitle_timing.resolve_alass_cli("alass-cli") is None
        assert subtitle_timing.resolve_alass_cli(str(alass_dir)) is None
    assert "Ignoring invalid configured alass_path" in caplog.text

    # Symlink named alass-cli pointing to a non-alass binary must also be rejected
    spoofed = tmp_path / "alass-cli"
    try:
        spoofed.symlink_to(marker)
    except OSError:
        spoofed = None
    if spoofed is not None:
        assert subtitle_timing.resolve_alass_cli(str(spoofed)) is None

    # Falls through to valid ALASS_PATH env var when configured_path is invalid
    valid_env = tmp_path / "alass-cli.exe"
    valid_env.write_bytes(b"exe")
    monkeypatch.setenv("ALASS_PATH", str(valid_env))
    assert subtitle_timing.resolve_alass_cli(str(marker)) == str(valid_env)

    # Falls through to PATH lookup when both configured_path and env are invalid/unset
    monkeypatch.delenv("ALASS_PATH", raising=False)
    monkeypatch.setattr(
        subtitle_timing.shutil,
        "which",
        lambda name: "/usr/bin/alass-cli" if name == "alass-cli" else None,
    )
    assert subtitle_timing.resolve_alass_cli(str(marker)) == "/usr/bin/alass-cli"
    assert subtitle_timing.resolve_alass_cli("") == "/usr/bin/alass-cli"


def test_resolve_alass_cli_accepts_valid_alass_binaries(tmp_path, monkeypatch):
    monkeypatch.delenv("ALASS_PATH", raising=False)
    monkeypatch.delenv("ALASS_CLI", raising=False)
    monkeypatch.setattr(subtitle_timing.shutil, "which", lambda _name: None)

    for name in ("alass", "alass-cli", "alass-cli.exe"):
        exe = tmp_path / name
        exe.write_bytes(b"exe")
        assert subtitle_timing.resolve_alass_cli(str(exe)) == str(exe)


def test_validate_alass_path_rules(tmp_path):
    import pytest
    from fastapi import HTTPException
    from routers.settings import _validate_alass_path

    # Empty string is allowed (falls back to PATH)
    _validate_alass_path("")

    # Valid alass* absolute paths succeed
    for name in ("alass", "alass-cli", "alass-cli.exe"):
        exe = tmp_path / name
        exe.write_bytes(b"exe")
        _validate_alass_path(str(exe))

    # Relative path rejected
    with pytest.raises(HTTPException) as exc:
        _validate_alass_path("alass-cli")
    assert exc.value.status_code == 422

    # Missing file rejected
    with pytest.raises(HTTPException) as exc:
        _validate_alass_path(str(tmp_path / "alass-missing"))
    assert exc.value.status_code == 422

    # Directory rejected
    d = tmp_path / "alass"
    if not d.exists():
        d.mkdir()
    else:
        d = tmp_path / "alass-folder"
        d.mkdir()
    with pytest.raises(HTTPException) as exc:
        _validate_alass_path(str(d))
    assert exc.value.status_code == 422

    # Non-alass file rejected
    other = tmp_path / "not_alass.exe"
    other.write_bytes(b"exe")
    with pytest.raises(HTTPException) as exc:
        _validate_alass_path(str(other))
    assert exc.value.status_code == 422

    # Symlink named alass-link pointing to non-alass target rejected
    link = tmp_path / "alass-link"
    try:
        link.symlink_to(other)
    except OSError:
        link = None
    if link is not None:
        with pytest.raises(HTTPException) as exc:
            _validate_alass_path(str(link))
        assert exc.value.status_code == 422

