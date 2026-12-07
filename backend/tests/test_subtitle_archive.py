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
