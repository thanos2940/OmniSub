"""Tests for SubtitleEdit timeout handling in utils.subtitle_fixer."""

import os
import subprocess
import sys
from pathlib import Path
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from utils import subtitle_fixer
from utils.subtitle_fixer import (
    SE_TIMEOUT_SECONDS,
    SubtitleEditUnavailable,
    fix_subtitles_with_se,
    _run_se_cli,
    apply_common_fixes,
)


@pytest.fixture
def fake_se_executable(tmp_path, monkeypatch):
    """Provide a mock SubtitleEdit executable path in global config."""
    fake_exe = tmp_path / "SubtitleEdit.exe"
    fake_exe.touch()
    fake_config = {"subtitle_edit_path": str(fake_exe)}
    monkeypatch.setattr(subtitle_fixer, "load_global_config", lambda: fake_config)
    return fake_exe


def test_se_timeout_constant():
    assert SE_TIMEOUT_SECONDS == 180


def test_fix_subtitles_with_se_timeout_fallback(fake_se_executable, monkeypatch):
    recorded_calls = []

    def mock_run(*args, **kwargs):
        recorded_calls.append({"args": args, "kwargs": kwargs})
        cmd = kwargs.get("cmd") or (args[0] if args else [])
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout"))

    monkeypatch.setattr(subprocess, "run", mock_run)

    parsed_data = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:04,000",
            "original": "Hello world",
            "translated": "Γεια σου κόσμε",
        }
    ]

    result = fix_subtitles_with_se(parsed_data, target_lang_code="el")

    # Assert subprocess.run received the timeout and stdin=subprocess.DEVNULL arguments
    assert len(recorded_calls) == 1
    call_kwargs = recorded_calls[0]["kwargs"]
    assert call_kwargs.get("timeout") == SE_TIMEOUT_SECONDS
    assert call_kwargs.get("stdin") == subprocess.DEVNULL

    # Assert fallback: returns parsed_data unmodified instead of raising TimeoutExpired
    assert result == parsed_data


def test_run_se_cli_timeout_raises_unavailable(fake_se_executable, monkeypatch):
    recorded_calls = []

    def mock_run(*args, **kwargs):
        recorded_calls.append({"args": args, "kwargs": kwargs})
        cmd = kwargs.get("cmd") or (args[0] if args else [])
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout"))

    monkeypatch.setattr(subprocess, "run", mock_run)

    srt_content = "1\n00:00:01,000 --> 00:00:04,000\nHello world\n"

    with pytest.raises(SubtitleEditUnavailable) as exc_info:
        _run_se_cli(srt_content)

    assert len(recorded_calls) == 1
    call_kwargs = recorded_calls[0]["kwargs"]
    assert call_kwargs.get("timeout") == SE_TIMEOUT_SECONDS
    assert call_kwargs.get("stdin") == subprocess.DEVNULL

    # Error message should state that SubtitleEdit did not finish within N seconds
    msg = str(exc_info.value)
    assert f"{SE_TIMEOUT_SECONDS} seconds" in msg or "did not finish within" in msg


def test_apply_common_fixes_propagates_unavailable_on_timeout(fake_se_executable, monkeypatch):
    def mock_run(*args, **kwargs):
        cmd = kwargs.get("cmd") or (args[0] if args else [])
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout"))

    monkeypatch.setattr(subprocess, "run", mock_run)

    parsed_data = [
        {
            "id": "1",
            "timecode": "00:00:01,000 --> 00:00:04,000",
            "original": "Hello world",
            "translated": "Γεια σου κόσμε",
        }
    ]

    with pytest.raises(SubtitleEditUnavailable):
        apply_common_fixes(parsed_data, track="source", lang_code="el", primary_code="el")
