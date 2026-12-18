"""Tests for permanent subtitle archive & auto-resync (zero-token reuse on upgrades/redownloads)."""

from pathlib import Path
import pysubs2
import pytest

from services import subtitle_archive
from utils import paths


def _make_srt(path: Path, lines: list[tuple[int, int, str]]) -> Path:
    subs = pysubs2.SSAFile()
    for start, end, text in lines:
        subs.events.append(pysubs2.SSAEvent(start=start, end=end, text=text))
    path.write_text(subs.to_string("srt"), encoding="utf-8-sig")
    return path


def _make_ass(path: Path, lines: list[tuple[int, int, str]]) -> Path:
    subs = pysubs2.SSAFile()
    for start, end, text in lines:
        subs.events.append(pysubs2.SSAEvent(start=start, end=end, text=text))
    path.write_text(subs.to_string("ass"), encoding="utf-8-sig")
    return path


def _sample_dialogue(n: int = 24, offset_ms: int = 0, scale: float = 1.0):
    en = []
    el = []
    for i in range(n):
        base_s = 10_000 + i * 15_000
        s = int(round(base_s * scale + offset_ms))
        e = s + 2500
        en.append((s, e, f"Unique English dialogue line number {i} for sync test."))
        el.append((s, e, f"Μοναδική ελληνική γραμμή διαλόγου {i} για δοκιμή."))
    return en, el


def test_archive_and_restore_constant_offset_ass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", tmp_path / "archive")

    old_en, old_el = _sample_dialogue(24, offset_ms=0, scale=1.0)
    new_en, _ = _sample_dialogue(24, offset_ms=4200, scale=1.0)

    old_dir = tmp_path / "old_release"
    old_dir.mkdir()
    old_en_path = _make_ass(old_dir / "Spider-Man.2002.WEBDL.en.ass", old_en)
    old_el_path = _make_ass(old_dir / "Spider-Man.2002.WEBDL.el.ass", old_el)

    archive_id = subtitle_archive.archive_subtitle(
        project_name="Spider-Man (2002)",
        episode_name="Spider-Man (2002)",
        lang="el",
        target_path=old_el_path,
        source_path=old_en_path,
        proj_meta={"media_type": "movie", "tmdb_id": "557"},
    )
    assert archive_id is not None

    # Simulate deleting the movie completely and re-downloading a BluRay release a week later
    new_dir = tmp_path / "new_release"
    new_dir.mkdir()
    new_video = new_dir / "Spider-Man (2002) Bluray-1080p.mkv"
    new_video.write_bytes(b"fake-mkv")
    new_en_path = _make_srt(new_dir / "Spider-Man (2002) Bluray-1080p.en.srt", new_en)

    res = subtitle_archive.restore_and_resync(
        media_path=new_video,
        project_name="Spider-Man",
        episode_name="Spider-Man",
        lang="el",
        new_source_path=new_en_path,
        proj_meta={"media_type": "movie", "tmdb_id": "557"},
    )
    assert res is not None
    assert res["method"] == "anchor_linear"
    out_ass = new_dir / "Spider-Man (2002) Bluray-1080p.el.ass"
    out_srt = new_dir / "Spider-Man (2002) Bluray-1080p.el.srt"
    assert out_ass.is_file()
    assert out_srt.is_file()
    assert str(out_ass) in res["outputs"]
    assert str(out_srt) in res["outputs"]

    restored = pysubs2.load(str(out_ass))
    assert len(restored.events) == 24
    # First cue shifted from 10_000ms -> 14_200ms
    assert abs(restored.events[0].start - 14_200) <= 20
    assert "ελληνική γραμμή" in restored.events[0].text


def test_archive_and_restore_framerate_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", tmp_path / "archive")

    # 23.976 -> 25 fps (~0.95904 speed factor) + 1.5s intro shift
    scale = 23.976 / 25.0
    old_en, old_el = _sample_dialogue(30, offset_ms=0, scale=1.0)
    new_en, _ = _sample_dialogue(30, offset_ms=1500, scale=scale)

    old_dir = tmp_path / "old_ep"
    old_dir.mkdir()
    old_en_p = _make_srt(old_dir / "Show.S01E03.en.srt", old_en)
    old_el_p = _make_srt(old_dir / "Show.S01E03.el.srt", old_el)

    subtitle_archive.archive_subtitle(
        project_name="My Show",
        episode_name="S01E03",
        lang="el",
        target_path=old_el_p,
        source_path=old_en_p,
        proj_meta={"media_type": "series", "tvdb_id": "99999"},
        ep_meta={"season": 1, "episode": 3},
    )

    new_dir = tmp_path / "new_ep"
    new_dir.mkdir()
    new_video = new_dir / "My Show - S01E03 - Bluray.mkv"
    new_video.write_bytes(b"fake")
    new_en_p = _make_srt(new_dir / "My Show - S01E03 - Bluray.en.srt", new_en)

    res = subtitle_archive.restore_and_resync(
        media_path=new_video,
        project_name="My Show",
        episode_name="S01E03",
        lang="el",
        new_source_path=new_en_p,
        proj_meta={"media_type": "series", "tvdb_id": "99999"},
        ep_meta={"season": 1, "episode": 3},
    )
    assert res is not None
    restored = pysubs2.load(res["outputs"][0])
    expected_last = int(round((10_000 + 29 * 15_000) * scale + 1500))
    assert abs(restored.events[-1].start - expected_last) <= 30


def test_restore_refuses_mismatched_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", tmp_path / "archive")

    old_en, old_el = _sample_dialogue(24, offset_ms=0, scale=1.0)
    different_en = [(10_000 + i * 12_000, 12_000 + i * 12_000, f"Completely unrelated script line {i}") for i in range(24)]

    old_dir = tmp_path / "old"
    old_dir.mkdir()
    old_en_p = _make_srt(old_dir / "Movie.en.srt", old_en)
    old_el_p = _make_srt(old_dir / "Movie.el.srt", old_el)
    subtitle_archive.archive_subtitle(
        project_name="Some Movie",
        episode_name="Some Movie",
        lang="el",
        target_path=old_el_p,
        source_path=old_en_p,
        proj_meta={"media_type": "movie"},
    )

    new_dir = tmp_path / "new"
    new_dir.mkdir()
    new_video = new_dir / "Some Movie Directors Cut.mkv"
    new_video.write_bytes(b"fake")
    new_en_p = _make_srt(new_dir / "Some Movie Directors Cut.en.srt", different_en)

    res = subtitle_archive.restore_and_resync(
        media_path=new_video,
        project_name="Some Movie",
        episode_name="Some Movie",
        lang="el",
        new_source_path=new_en_p,
        proj_meta={"media_type": "movie"},
    )
    assert res is None


def test_archive_in_memory_fast_path_zero_target_reads_and_byte_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Passing target_content and cue_count avoids reading/statting target_path, matches
    _atomic_write_text byte-for-byte (including CRLF), and works with restore_and_resync."""
    from services.translation.export_formatter import _atomic_write_text

    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", tmp_path / "archive")

    old_en, old_el = _sample_dialogue(24, offset_ms=0, scale=1.0)
    new_en, _ = _sample_dialogue(24, offset_ms=3000, scale=1.0)

    en_subs = pysubs2.SSAFile()
    for start, end, text in old_en:
        en_subs.events.append(pysubs2.SSAEvent(start=start, end=end, text=text))
    en_content = en_subs.to_string("srt")

    el_subs = pysubs2.SSAFile()
    for start, end, text in old_el:
        el_subs.events.append(pysubs2.SSAEvent(start=start, end=end, text=text))
    # Use CRLF line endings to verify no newline translation occurs.
    el_content_crlf = el_subs.to_string("srt").replace("\r\n", "\n").replace("\n", "\r\n")

    # Write a reference file with _atomic_write_text to verify byte-for-byte parity.
    ref_file = tmp_path / "ref.el.srt"
    _atomic_write_text(ref_file, el_content_crlf, "utf-8-sig")
    expected_bytes = ref_file.read_bytes()

    # Non-existent target_path proves target_p.is_file() / open() is never called.
    missing_target = tmp_path / "nonexistent_share" / "Movie.2020.el.srt"

    def _forbid(*args, **kwargs):
        raise AssertionError("Disk read/copy should not be called on in-memory fast path")

    monkeypatch.setattr(subtitle_archive.pysubs2, "load", _forbid)
    monkeypatch.setattr(subtitle_archive.shutil, "copy2", _forbid)

    archive_id = subtitle_archive.archive_subtitle(
        project_name="Fast Path Movie (2020)",
        episode_name="Fast Path Movie (2020)",
        lang="el",
        target_path=missing_target,
        target_content=el_content_crlf,
        cue_count=len(old_el),
        source_content=en_content,
        source_ext=".srt",
        proj_meta={"media_type": "movie", "tmdb_id": "12345"},
    )
    assert archive_id is not None

    record = subtitle_archive.lookup_archive(
        project_name="Fast Path Movie (2020)",
        episode_name="Fast Path Movie (2020)",
        lang="el",
        proj_meta={"media_type": "movie", "tmdb_id": "12345"},
    )
    assert record is not None
    assert record["cue_count"] == 24
    assert Path(record["target_file"]).read_bytes() == expected_bytes

    # Restore pysubs2.load so restore_and_resync can parse the archived files.
    monkeypatch.undo()
    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", tmp_path / "archive")

    new_dir = tmp_path / "new_release"
    new_dir.mkdir()
    new_video = new_dir / "Fast Path Movie (2020) Bluray.mkv"
    new_video.write_bytes(b"fake-mkv")
    new_en_path = _make_srt(new_dir / "Fast Path Movie (2020) Bluray.en.srt", new_en)

    res = subtitle_archive.restore_and_resync(
        media_path=new_video,
        project_name="Fast Path Movie",
        episode_name="Fast Path Movie",
        lang="el",
        new_source_path=new_en_path,
        proj_meta={"media_type": "movie", "tmdb_id": "12345"},
    )
    assert res is not None
    restored = pysubs2.load(res["outputs"][0])
    assert len(restored.events) == 24
    assert abs(restored.events[0].start - 13_000) <= 20


def test_archive_in_memory_without_cue_count_parses_in_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Passing target_content with cue_count=None computes cue_count in memory without disk I/O."""
    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", tmp_path / "archive")

    _, el = _sample_dialogue(5)
    subs = pysubs2.SSAFile()
    for start, end, text in el:
        subs.events.append(pysubs2.SSAEvent(start=start, end=end, text=text))
    srt_text = subs.to_string("srt")

    def _forbid(*args, **kwargs):
        raise AssertionError("Disk load/copy should not be called when target_content is provided")

    monkeypatch.setattr(subtitle_archive.pysubs2, "load", _forbid)
    monkeypatch.setattr(subtitle_archive.shutil, "copy2", _forbid)

    archive_id = subtitle_archive.archive_subtitle(
        project_name="InMem Parse",
        episode_name="S01E01",
        lang="el",
        target_path=tmp_path / "missing.el.srt",
        target_content=srt_text,
        cue_count=None,
    )
    assert archive_id is not None

    record = subtitle_archive.lookup_archive(
        project_name="InMem Parse",
        episode_name="S01E01",
        lang="el",
    )
    assert record is not None
    assert record["cue_count"] == 5
    assert Path(record["target_file"]).read_bytes() == srt_text.encode("utf-8-sig")


def test_archive_empty_target_content_does_not_fallback_to_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Empty string target_content must not fall back to reading target_path from disk."""
    from services.translation.export_formatter import _atomic_write_text

    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", tmp_path / "archive")

    # Put a real non-empty file at target_path to prove it is NOT read when target_content="".
    disk_file = _make_srt(tmp_path / "Show.S01E02.el.srt", [(1000, 2000, "Should not be read")])

    def _forbid(*args, **kwargs):
        raise AssertionError("Disk load/copy should not be called for empty target_content")

    monkeypatch.setattr(subtitle_archive.pysubs2, "load", _forbid)
    monkeypatch.setattr(subtitle_archive.shutil, "copy2", _forbid)

    archive_id = subtitle_archive.archive_subtitle(
        project_name="Empty Sub",
        episode_name="S01E02",
        lang="el",
        target_path=disk_file,
        target_content="",
        cue_count=None,
    )
    assert archive_id is not None

    ref_empty = tmp_path / "ref_empty.srt"
    _atomic_write_text(ref_empty, "", "utf-8-sig")

    record = subtitle_archive.lookup_archive(
        project_name="Empty Sub",
        episode_name="S01E02",
        lang="el",
    )
    assert record is not None
    assert record["cue_count"] == 0
    assert Path(record["target_file"]).read_bytes() == ref_empty.read_bytes()


def test_archive_target_path_only_backward_compatibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Existing target_path-only callers continue to return None for missing files and copy from disk."""
    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", tmp_path / "archive")

    assert (
        subtitle_archive.archive_subtitle(
            project_name="Missing",
            episode_name="S01E01",
            lang="el",
            target_path=tmp_path / "does_not_exist.el.srt",
        )
        is None
    )

    srt_path = _make_srt(
        tmp_path / "Legacy.S01E01.el.srt",
        [(1000, 2000, "Line 1"), (3000, 4000, "Line 2"), (5000, 6000, "Line 3")],
    )
    archive_id = subtitle_archive.archive_subtitle(
        project_name="Legacy",
        episode_name="S01E01",
        lang="el",
        target_path=srt_path,
    )
    assert archive_id is not None
    record = subtitle_archive.lookup_archive(
        project_name="Legacy",
        episode_name="S01E01",
        lang="el",
    )
    assert record is not None
    assert record["cue_count"] == 3
    assert Path(record["target_file"]).read_bytes() == srt_path.read_bytes()


def test_auto_export_passes_in_memory_target_and_se_cue_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """auto_export_translated_subtitle passes target_content and cue_count=len(export_rows) normally,
    and cue_count=None when SubtitleEdit CLI modifies the exported SRT."""
    from unittest.mock import patch
    from services import translation_service as ts

    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", tmp_path / "archive")

    media = tmp_path / "Show.S01E05.mkv"
    media.write_text("x", encoding="utf-8")
    rows = [
        {"original": "First", "translated": "Πρώτη", "translations": {"el": "Πρώτη"}},
        {"original": "Second", "translated": "Δεύτερη", "translations": {"el": "Δεύτερη"}},
    ]
    raw_srt = (
        "1\n00:00:01,000 --> 00:00:02,000\nΠρώτη\n\n"
        "2\n00:00:02,000 --> 00:00:03,000\nΔεύτερη\n"
    )
    se_split_srt = (
        "1\n00:00:01,000 --> 00:00:01,500\nΠρώτη Α\n\n"
        "2\n00:00:01,500 --> 00:00:02,000\nΠρώτη Β\n\n"
        "3\n00:00:02,000 --> 00:00:03,000\nΔεύτερη\n"
    )

    # 1. Without SubtitleEdit: cue_count=len(export_rows) and no disk read by archive_subtitle.
    with patch("utils.storage.load_project_metadata", return_value={"target_language": "Greek"}), \
         patch("utils.storage.load_global_config", return_value={"apply_subtitle_edit_fixes": False}), \
         patch("utils.storage.load_original_subtitle", return_value=("orig", ".srt")), \
         patch("utils.storage.save_episode_metadata"), \
         patch("utils.source_clean.reconstruct_cleaned_srt", return_value=raw_srt), \
         patch.object(subtitle_archive, "archive_subtitle", wraps=subtitle_archive.archive_subtitle) as spy:
        ts.auto_export_translated_subtitle("Show", "S01E05", rows, {"arr_media_path": str(media)})

    assert spy.call_count == 1
    assert spy.call_args.kwargs["target_content"] == raw_srt
    assert spy.call_args.kwargs["cue_count"] == 2
    rec = subtitle_archive.lookup_archive(project_name="Show", episode_name="S01E05", lang="el")
    assert rec is not None
    assert rec["cue_count"] == 2
    assert Path(rec["target_file"]).read_bytes() == (tmp_path / "Show.S01E05.el.srt").read_bytes()

    # 2. With SubtitleEdit splitting 2 rows into 3 cues: cue_count=None -> parsed in memory as 3.
    with patch("utils.storage.load_project_metadata", return_value={"target_language": "Greek"}), \
         patch("utils.storage.load_global_config", return_value={"apply_subtitle_edit_fixes": True}), \
         patch("utils.storage.load_original_subtitle", return_value=("orig", ".srt")), \
         patch("utils.storage.save_episode_metadata"), \
         patch("utils.source_clean.reconstruct_cleaned_srt", return_value=raw_srt), \
         patch("services.translation_service._run_se_cli", return_value=se_split_srt), \
         patch.object(subtitle_archive, "archive_subtitle", wraps=subtitle_archive.archive_subtitle) as spy:
        ts.auto_export_translated_subtitle("Show", "S01E05", rows, {"arr_media_path": str(media)}, force=True)

    assert spy.call_count == 1
    assert spy.call_args.kwargs["target_content"] == se_split_srt
    assert spy.call_args.kwargs["cue_count"] is None
    rec = subtitle_archive.lookup_archive(project_name="Show", episode_name="S01E05", lang="el")
    assert rec is not None
    assert rec["cue_count"] == 3
    assert Path(rec["target_file"]).read_bytes() == (tmp_path / "Show.S01E05.el.srt").read_bytes()

