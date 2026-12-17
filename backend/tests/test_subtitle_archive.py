"""Tests for permanent subtitle archive & auto-resync (zero-token reuse on upgrades/redownloads)."""

from pathlib import Path
import os
import sqlite3
import sys
import pysubs2
import pytest

from services import subtitle_archive
from utils import paths


@pytest.fixture(autouse=True)
def _close_archive_conn():
    yield
    subtitle_archive._close_thread_connection()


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


def test_find_existing_row_query_plans_use_composite_indexes_without_temp_sort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", tmp_path / "archive")

    sub_file = _make_srt(tmp_path / "sample.el.srt", [(1000, 3000, "Γεια σου")])
    subtitle_archive.archive_subtitle(
        project_name="Matrix",
        episode_name="Matrix",
        lang="el",
        target_path=sub_file,
        proj_meta={"media_type": "movie", "tmdb_id": "603", "imdb_id": "tt0133093", "arr_radarr_id": 11},
    )
    subtitle_archive.archive_subtitle(
        project_name="Breaking Bad",
        episode_name="S01E01",
        lang="el",
        target_path=sub_file,
        proj_meta={"media_type": "series", "tvdb_id": "81189", "tmdb_id": "1396", "arr_sonarr_id": 22},
        ep_meta={"season": 1, "episode": 1},
    )

    expected_queries = [
        (
            "idx_archive_movie_tmdb",
            "SELECT * FROM archived_subtitles WHERE lang = ? AND kind = 'movie' AND tmdb_id = ? ORDER BY updated_at DESC LIMIT 1",
            ("el", "603"),
        ),
        (
            "idx_archive_movie_imdb",
            "SELECT * FROM archived_subtitles WHERE lang = ? AND kind = 'movie' AND imdb_id = ? ORDER BY updated_at DESC LIMIT 1",
            ("el", "tt0133093"),
        ),
        (
            "idx_archive_movie_radarr",
            "SELECT * FROM archived_subtitles WHERE lang = ? AND kind = 'movie' AND radarr_id = ? ORDER BY updated_at DESC LIMIT 1",
            ("el", 11),
        ),
        (
            "idx_archive_ep_tvdb",
            "SELECT * FROM archived_subtitles WHERE lang = ? AND kind = 'episode' AND tvdb_id = ? AND season = ? AND episode = ? ORDER BY updated_at DESC LIMIT 1",
            ("el", "81189", 1, 1),
        ),
        (
            "idx_archive_ep_tmdb",
            "SELECT * FROM archived_subtitles WHERE lang = ? AND kind = 'episode' AND tmdb_id = ? AND season = ? AND episode = ? ORDER BY updated_at DESC LIMIT 1",
            ("el", "1396", 1, 1),
        ),
        (
            "idx_archive_ep_sonarr",
            "SELECT * FROM archived_subtitles WHERE lang = ? AND kind = 'episode' AND sonarr_series_id = ? AND season = ? AND episode = ? ORDER BY updated_at DESC LIMIT 1",
            ("el", 22, 1, 1),
        ),
        (
            "idx_archive_fallback",
            "SELECT * FROM archived_subtitles WHERE lang = ? AND norm_project = ? AND norm_episode = ? ORDER BY updated_at DESC LIMIT 1",
            ("el", "breaking bad", "s01e01"),
        ),
        (
            "idx_archive_movie_project",
            "SELECT * FROM archived_subtitles WHERE lang = ? AND kind = 'movie' AND norm_project = ? ORDER BY updated_at DESC LIMIT 1",
            ("el", "matrix"),
        ),
    ]

    with subtitle_archive._connect() as con:
        indexes = {
            row["name"]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'archived_subtitles'"
            ).fetchall()
        }
        assert "idx_archive_lookup" not in indexes
        assert "idx_archive_ids" not in indexes
        for idx_name, _, _ in expected_queries:
            assert idx_name in indexes

        for idx_name, sql, params in expected_queries:
            plan_rows = con.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            details = " | ".join(str(r["detail"]) for r in plan_rows)
            assert f"USING INDEX {idx_name}" in details, f"Expected {idx_name} for {sql}, got: {details}"
            assert "SCAN " not in details, f"Unexpected table scan for {sql}: {details}"
            assert "TEMP B-TREE" not in details, f"Unexpected temp sort for {sql}: {details}"


def test_legacy_indexes_dropped_on_upgrade_preserving_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    archive_dir = tmp_path / "legacy_archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", archive_dir)
    subtitle_archive._close_thread_connection()

    target_file = _make_srt(tmp_path / "legacy.el.srt", [(1000, 2000, "Παλιός υπότιτλος")])
    db_path = archive_dir / "index.db"
    raw = sqlite3.connect(str(db_path))
    try:
        raw.execute(
            """
            CREATE TABLE archived_subtitles (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                lang TEXT NOT NULL,
                tmdb_id TEXT,
                tvdb_id TEXT,
                imdb_id TEXT,
                radarr_id INTEGER,
                sonarr_series_id INTEGER,
                season INTEGER,
                episode INTEGER,
                norm_project TEXT NOT NULL,
                norm_episode TEXT NOT NULL,
                project_name TEXT NOT NULL,
                episode_name TEXT NOT NULL,
                ext TEXT NOT NULL,
                cue_count INTEGER NOT NULL DEFAULT 0,
                target_file TEXT NOT NULL,
                source_file TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        raw.execute("CREATE INDEX idx_archive_lookup ON archived_subtitles (lang, norm_project, norm_episode)")
        raw.execute("CREATE INDEX idx_archive_ids ON archived_subtitles (lang, tmdb_id, tvdb_id, imdb_id)")
        raw.execute(
            """
            INSERT INTO archived_subtitles (
                id, kind, lang, tmdb_id, tvdb_id, imdb_id, radarr_id, sonarr_series_id,
                season, episode, norm_project, norm_episode, project_name, episode_name,
                ext, cue_count, target_file, source_file, created_at, updated_at
            ) VALUES (
                'legacy1', 'movie', 'el', '1234', NULL, NULL, NULL, NULL,
                NULL, NULL, 'legacy movie', 'legacy movie', 'Legacy Movie', 'Legacy Movie',
                'srt', 1, ?, NULL, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'
            )
            """,
            (str(target_file),),
        )
        raw.commit()
    finally:
        raw.close()

    hit = subtitle_archive.lookup_archive(
        project_name="Legacy Movie",
        episode_name="Legacy Movie",
        lang="el",
        proj_meta={"media_type": "movie", "tmdb_id": "1234"},
    )
    assert hit is not None
    assert hit["id"] == "legacy1"

    with subtitle_archive._connect() as con:
        indexes = {
            row["name"]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'archived_subtitles'"
            ).fetchall()
        }
        assert "idx_archive_lookup" not in indexes
        assert "idx_archive_ids" not in indexes
        assert "idx_archive_movie_tmdb" in indexes


def test_schema_init_once_and_thread_local_connection_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    dir1 = tmp_path / "archive_one"
    dir2 = tmp_path / "archive_two"
    opens: list[str] = []
    real_open = subtitle_archive._open_connection

    def spy_open(path):
        opens.append(str(path))
        return real_open(path)

    monkeypatch.setattr(subtitle_archive, "_open_connection", spy_open)
    subtitle_archive._close_thread_connection()

    sub_file = _make_srt(tmp_path / "ep.el.srt", [(1000, 3000, "Δοκιμή")])

    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", dir1)
    subtitle_archive.archive_subtitle(
        project_name="Show One",
        episode_name="S01E01",
        lang="el",
        target_path=sub_file,
        proj_meta={"media_type": "series", "tvdb_id": "101"},
        ep_meta={"season": 1, "episode": 1},
    )
    assert len(opens) == 1

    for _ in range(25):
        hit = subtitle_archive.lookup_archive(
            project_name="Show One",
            episode_name="S01E01",
            lang="el",
            proj_meta={"media_type": "series", "tvdb_id": "101"},
            ep_meta={"season": 1, "episode": 1},
        )
        assert hit is not None
    assert len(opens) == 1

    # Switching SUBTITLE_ARCHIVE_DIR closes the old connection and opens a new one
    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", dir2)
    subtitle_archive.archive_subtitle(
        project_name="Show Two",
        episode_name="S01E02",
        lang="el",
        target_path=sub_file,
        proj_meta={"media_type": "series", "tvdb_id": "202"},
        ep_meta={"season": 1, "episode": 2},
    )
    assert len(opens) == 2

    assert subtitle_archive.lookup_archive(
        project_name="Show Two",
        episode_name="S01E02",
        lang="el",
        proj_meta={"media_type": "series", "tvdb_id": "202"},
        ep_meta={"season": 1, "episode": 2},
    ) is not None
    assert len(opens) == 2
    subtitle_archive._close_thread_connection()


def test_no_leaked_file_descriptors_across_repeated_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fd_dir = Path("/proc/self/fd")
    if not fd_dir.is_dir():
        pytest.skip("/proc/self/fd not available on this platform")

    subtitle_archive._close_thread_connection()
    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", tmp_path / "fd_archive")
    sub_file = _make_srt(tmp_path / "fd.el.srt", [(1000, 3000, "Έλεγχος")])

    subtitle_archive.archive_subtitle(
        project_name="FD Show",
        episode_name="S01E01",
        lang="el",
        target_path=sub_file,
        proj_meta={"media_type": "series", "tvdb_id": "555"},
        ep_meta={"season": 1, "episode": 1},
    )
    baseline_fds = len(os.listdir(fd_dir))

    for i in range(100):
        subtitle_archive.lookup_archive(
            project_name="FD Show",
            episode_name=f"S01E{i + 10:02d}",
            lang="el",
            proj_meta={"media_type": "series", "tvdb_id": "555"},
            ep_meta={"season": 1, "episode": i + 10},
        )
        with subtitle_archive._connect(reuse=False) as con:
            con.execute("SELECT 1").fetchone()

    after_loop_fds = len(os.listdir(fd_dir))
    assert after_loop_fds <= baseline_fds + 2, f"FD count grew from {baseline_fds} to {after_loop_fds}"

    subtitle_archive._close_thread_connection()
    after_close_fds = len(os.listdir(fd_dir))
    assert after_close_fds <= baseline_fds


def test_deleted_db_and_sqlite_error_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    archive_dir = tmp_path / "recover_archive"
    monkeypatch.setattr(paths, "SUBTITLE_ARCHIVE_DIR", archive_dir)
    subtitle_archive._close_thread_connection()

    sub_file = _make_srt(tmp_path / "recover.el.srt", [(1000, 3000, "Ανάκτηση")])
    subtitle_archive.archive_subtitle(
        project_name="Recover Movie",
        episode_name="Recover Movie",
        lang="el",
        target_path=sub_file,
        proj_meta={"media_type": "movie", "tmdb_id": "777"},
    )
    assert subtitle_archive.lookup_archive(
        project_name="Recover Movie",
        episode_name="Recover Movie",
        lang="el",
        proj_meta={"media_type": "movie", "tmdb_id": "777"},
    ) is not None

    # Delete index.db (on POSIX while the thread holds a cached handle; on Windows
    # open files cannot be unlinked, so close the handle first while keeping the
    # path in _initialized_paths to verify stale-init eviction and re-creation).
    db_path = archive_dir / "index.db"
    db_key = subtitle_archive._resolve_db_path(db_path)
    if sys.platform == "win32":
        subtitle_archive._close_thread_connection()
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            p.unlink()

    assert subtitle_archive.lookup_archive(
        project_name="Recover Movie",
        episode_name="Recover Movie",
        lang="el",
        proj_meta={"media_type": "movie", "tmdb_id": "777"},
    ) is None
    assert getattr(subtitle_archive._thread_local, "conn", None) is None
    assert db_key not in subtitle_archive._initialized_paths

    # Re-archiving at the same path re-initializes schema cleanly
    subtitle_archive.archive_subtitle(
        project_name="Recover Movie",
        episode_name="Recover Movie",
        lang="el",
        target_path=sub_file,
        proj_meta={"media_type": "movie", "tmdb_id": "777"},
    )
    assert subtitle_archive.lookup_archive(
        project_name="Recover Movie",
        episode_name="Recover Movie",
        lang="el",
        proj_meta={"media_type": "movie", "tmdb_id": "777"},
    ) is not None

    # Simulate a broken/closed thread-local handle raising sqlite3.Error
    con = getattr(subtitle_archive._thread_local, "conn", None)
    assert con is not None
    con.close()

    with pytest.raises(sqlite3.Error):
        subtitle_archive.lookup_archive(
            project_name="Recover Movie",
            episode_name="Recover Movie",
            lang="el",
            proj_meta={"media_type": "movie", "tmdb_id": "777"},
        )
    assert getattr(subtitle_archive._thread_local, "conn", None) is None

    # Subsequent call reopens and hits cleanly
    assert subtitle_archive.lookup_archive(
        project_name="Recover Movie",
        episode_name="Recover Movie",
        lang="el",
        proj_meta={"media_type": "movie", "tmdb_id": "777"},
    ) is not None
    subtitle_archive._close_thread_connection()
