import json
import os
from pathlib import Path
import pytest

from utils.storage_modules import atomic_io
from utils.storage_modules.atomic_io import write_text_atomic, write_json_atomic


def test_write_text_atomic_creates_file_and_leaves_no_temp(tmp_path: Path):
    target = tmp_path / "test.txt"
    content = "Hello, atomic world!"
    write_text_atomic(target, content)

    assert target.exists()
    assert target.read_text(encoding="utf-8") == content

    # Verify no temp files are left behind in the directory
    files_in_dir = [p for p in tmp_path.iterdir() if p.is_file()]
    assert files_in_dir == [target]


def test_write_text_atomic_overwrites_existing_file(tmp_path: Path):
    target = tmp_path / "overwrite.txt"
    write_text_atomic(target, "first version")
    assert target.read_text(encoding="utf-8") == "first version"

    write_text_atomic(target, "second version")
    assert target.read_text(encoding="utf-8") == "second version"

    files_in_dir = [p for p in tmp_path.iterdir() if p.is_file()]
    assert files_in_dir == [target]


def test_write_text_atomic_preserves_crlf_byte_for_byte(tmp_path: Path):
    target = tmp_path / "crlf.txt"
    crlf_content = "line1\r\nline2\r\nline3\r\n"
    write_text_atomic(target, crlf_content)

    # Read back in binary mode to ensure \r\n line endings are preserved byte for byte
    assert target.read_bytes() == b"line1\r\nline2\r\nline3\r\n"

    # Also test mixed endings: \n, \r\n, \r
    mixed_target = tmp_path / "mixed.txt"
    mixed_content = "unix\nwindows\r\nclassic_mac\rend\n"
    write_text_atomic(mixed_target, mixed_content)
    assert mixed_target.read_bytes() == b"unix\nwindows\r\nclassic_mac\rend\n"


def test_write_text_atomic_replace_failure_leaves_original_untouched_and_cleans_temp(tmp_path: Path, monkeypatch):
    target = tmp_path / "protected.txt"
    original_content = "original content to protect"
    write_text_atomic(target, original_content)

    # Monkeypatch time.sleep in atomic_io so retries are instant
    monkeypatch.setattr(atomic_io.time, "sleep", lambda s: None)

    # Monkeypatch os.replace to raise OSError on every attempt
    def fail_replace(src, dst):
        raise OSError("Simulated replace error")

    monkeypatch.setattr(os, "replace", fail_replace)

    with pytest.raises(OSError, match="Simulated replace error"):
        write_text_atomic(target, "new content that should fail")

    # Original file content must be untouched
    assert target.read_text(encoding="utf-8") == original_content

    # No leftover temp file
    temp_files = [f for f in tmp_path.iterdir() if f.is_file() and f != target]
    assert temp_files == []


def test_fsync_called_before_replace_in_write_text_and_write_json(tmp_path: Path, monkeypatch):
    call_order = []
    real_fsync = os.fsync
    real_replace = os.replace

    def mock_fsync(fd):
        call_order.append("fsync")
        try:
            return real_fsync(fd)
        except OSError:
            pass

    def mock_replace(src, dst):
        call_order.append("replace")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", mock_fsync)
    monkeypatch.setattr(os, "replace", mock_replace)

    # 1. Test write_text_atomic
    call_order.clear()
    text_file = tmp_path / "fsync_text.txt"
    write_text_atomic(text_file, "text to fsync")
    assert call_order == ["fsync", "replace"]
    assert text_file.read_text(encoding="utf-8") == "text to fsync"

    # 2. Test write_json_atomic
    call_order.clear()
    json_file = tmp_path / "fsync_json.json"
    write_json_atomic(json_file, {"key": "val", "num": 123})
    assert call_order == ["fsync", "replace"]
    with open(json_file, "r", encoding="utf-8") as f:
        assert json.load(f) == {"key": "val", "num": 123}


def test_fsync_oserror_suppressed_gracefully(tmp_path: Path, monkeypatch):
    def broken_fsync(fd):
        raise OSError("Network FS rejects fsync")

    monkeypatch.setattr(os, "fsync", broken_fsync)

    text_file = tmp_path / "network_text.txt"
    write_text_atomic(text_file, "saved despite fsync error")
    assert text_file.read_text(encoding="utf-8") == "saved despite fsync error"

    json_file = tmp_path / "network_json.json"
    write_json_atomic(json_file, {"persisted": True})
    with open(json_file, "r", encoding="utf-8") as f:
        assert json.load(f) == {"persisted": True}
