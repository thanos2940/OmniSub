"""Tests for the unified probe cache facade, bounded L1 LRU cache, thread-local
SQLite connections, NAS-safe path normalization, and anti-poisoning behavior.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from integrations import embedded_subs
from integrations.embedded_subs import EmbeddedTools, ProbeFailed, SubtitleTrack
from main import app
from utils import media_probe_cache, storage


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def sample_project(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    _real_load_cfg = storage.load_global_config
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {**_real_load_cfg(), "arr_path_mappings": [{"remote": "/media", "local": str(tmp_path)}]},
    )
    proj_name = "ProbeCacheTestShow"
    storage.create_project(proj_name, {
        "show_name": "Probe Cache Test Show",
        "target_language": "Greek",
        "type": "show",
        "series_type": "anime",
        "settings": {"prefer_ass_format": "auto"},
    })
    return proj_name, projects_dir


_TRACK_PAYLOAD_V1 = json.dumps({
    "streams": [
        {"index": 2, "codec_name": "ass", "tags": {"language": "eng", "title": "Full Dialogue"}},
    ]
})
_TRACK_PAYLOAD_V2 = json.dumps({
    "streams": [
        {"index": 3, "codec_name": "subrip", "tags": {"language": "eng", "title": "Updated SRT"}},
    ]
})


def _tools() -> EmbeddedTools:
    return EmbeddedTools(ffmpeg="ffmpeg", ffprobe="ffprobe")


def _sqlite_row_count(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='media_probe_cache'"
        )
        if not cur.fetchone():
            return 0
        return conn.execute("SELECT COUNT(*) FROM media_probe_cache").fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. Multi-DB initialization and isolation
# ---------------------------------------------------------------------------

def test_two_distinct_db_paths_both_initialize_and_hit(tmp_path):
    db1 = tmp_path / "primary.db"
    db2 = tmp_path / "secondary.db"
    t1 = [SubtitleTrack(index=2, codec="ass", language="eng", title="DB1").to_dict()]
    t2 = [SubtitleTrack(index=4, codec="subrip", language="eng", title="DB2").to_dict()]

    media_probe_cache.put("/media/show/ep1.mkv", "fp1", t1, db_path=db1)
    media_probe_cache.put("/media/show/ep1.mkv", "fp1", t2, db_path=db2)

    assert media_probe_cache.get("/media/show/ep1.mkv", "fp1", db_path=db1) == t1
    assert media_probe_cache.get("/media/show/ep1.mkv", "fp1", db_path=db2) == t2

    # Cold L1 check: clear L1 only and confirm both SQLite DBs still hit
    media_probe_cache._L1_CACHE.clear()
    assert media_probe_cache.get("/media/show/ep1.mkv", "fp1", db_path=db1) == t1
    assert media_probe_cache.get("/media/show/ep1.mkv", "fp1", db_path=db2) == t2


# ---------------------------------------------------------------------------
# 2. Thread-local connection reuse, path switching, and sqlite3.Error recovery
# ---------------------------------------------------------------------------

def test_thread_local_connection_reuse_and_db_switch(tmp_path, monkeypatch):
    db1 = tmp_path / "one.db"
    db2 = tmp_path / "two.db"
    opens = []
    real_open = media_probe_cache._open_connection

    def spy_open(path):
        opens.append(str(path))
        return real_open(path)

    monkeypatch.setattr(media_probe_cache, "_open_connection", spy_open)
    media_probe_cache._close_thread_connection()

    tracks = [SubtitleTrack(index=1, codec="ass", language="eng").to_dict()]
    media_probe_cache.put("/media/a.mkv", "fp1", tracks, db_path=db1)
    assert len(opens) == 1

    # Multiple cold-L1 SQLite reads on db1 must reuse the single connection
    for _ in range(10):
        media_probe_cache._L1_CACHE.clear()
        assert media_probe_cache.get("/media/a.mkv", "fp1", db_path=db1) == tracks
    assert len(opens) == 1

    # Switching to db2 opens a new connection (and closes the old one)
    media_probe_cache.put("/media/a.mkv", "fp1", tracks, db_path=db2)
    assert len(opens) == 2


def test_thread_local_connection_recovers_after_sqlite_error(tmp_path):
    db = tmp_path / "recover.db"
    tracks = [SubtitleTrack(index=1, codec="ass", language="eng").to_dict()]
    media_probe_cache.put("/media/recover.mkv", "fp1", tracks, db_path=db)

    # Simulate a broken/closed connection on the thread local
    conn = getattr(media_probe_cache._thread_local, "conn", None)
    assert conn is not None
    conn.close()

    # Cold L1 read hits ProgrammingError (subclass of sqlite3.Error), cleans up, returns None
    media_probe_cache._L1_CACHE.clear()
    assert media_probe_cache.get("/media/recover.mkv", "fp1", db_path=db) is None
    assert getattr(media_probe_cache._thread_local, "conn", None) is None

    # Next read cleanly reopens and hits SQLite
    assert media_probe_cache.get("/media/recover.mkv", "fp1", db_path=db) == tracks


@pytest.mark.timing
def test_200_sequential_lookups_performance(tmp_path, monkeypatch):
    db = tmp_path / "bench.db"
    tracks = [SubtitleTrack(index=2, codec="ass", language="eng").to_dict()]
    for i in range(200):
        media_probe_cache.put(f"/media/bench/ep_{i:03d}.mkv", f"fp_{i}", tracks, db_path=db)

    # Cold L1 -> 200 sequential SQLite L2 lookups reusing thread-local connection
    media_probe_cache._L1_CACHE.clear()
    opened = []
    real_open = media_probe_cache._open_connection
    monkeypatch.setattr(media_probe_cache, "_open_connection", lambda path: opened.append(path) or real_open(path))
    t0 = time.perf_counter()
    for i in range(200):
        res = media_probe_cache.get(f"/media/bench/ep_{i:03d}.mkv", f"fp_{i}", db_path=db)
        assert res == tracks
    l2_ms = (time.perf_counter() - t0) * 1000.0
    assert opened == []
    assert l2_ms < 150.0

    # Warm L1 -> 200 sequential L1 lookups
    t1 = time.perf_counter()
    for i in range(200):
        res = media_probe_cache.get(f"/media/bench/ep_{i:03d}.mkv", f"fp_{i}", db_path=db)
        assert res == tracks
    l1_ms = (time.perf_counter() - t1) * 1000.0
    assert l1_ms < l2_ms


def test_connection_pragmas_synchronous_normal_and_wal_across_threads(tmp_path):
    db = tmp_path / "pragmas.db"

    # Direct _open_connection sets per-connection synchronous=NORMAL (1) and busy_timeout
    direct_conn = media_probe_cache._open_connection(db)
    try:
        assert direct_conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert direct_conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    finally:
        direct_conn.close()

    # _connect + _ensure_table enables WAL mode once per DB and keeps synchronous=NORMAL
    try:
        with media_probe_cache._connect(db) as (conn, db_key):
            media_probe_cache._ensure_table(conn, db_key)
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
            assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        media_probe_cache._close_thread_connection()

    # Multiple worker threads each get synchronous=NORMAL and observe WAL journal mode
    barrier = threading.Barrier(4)

    def _worker():
        try:
            barrier.wait(timeout=5.0)
            with media_probe_cache._connect(db) as (conn, db_key):
                media_probe_cache._ensure_table(conn, db_key)
                sync_mode = conn.execute("PRAGMA synchronous").fetchone()[0]
                journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
                return threading.get_ident(), sync_mode, journal_mode
        finally:
            media_probe_cache._close_thread_connection()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [f.result() for f in [pool.submit(_worker) for _ in range(4)]]

    assert len({tid for tid, _, _ in results}) == 4
    for _, sync_mode, journal_mode in results:
        assert sync_mode == 1
        assert journal_mode == "wal"


def test_ensure_table_ignores_wal_sqlite_error(tmp_path):
    db = tmp_path / "wal_fallback.db"
    db_key = media_probe_cache._resolve_db_path(db)
    real_conn = sqlite3.connect(db)
    wal_attempts = 0

    class _NoWalConn:
        def execute(self, sql, *args, **kwargs):
            nonlocal wal_attempts
            if "journal_mode=WAL" in sql:
                wal_attempts += 1
                raise sqlite3.OperationalError("WAL unsupported on filesystem")
            return real_conn.execute(sql, *args, **kwargs)

        def commit(self):
            return real_conn.commit()

    try:
        media_probe_cache._ensure_table(_NoWalConn(), db_key)
        assert wal_attempts == 1
        assert db_key in media_probe_cache._initialized_paths
        row = real_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='media_probe_cache'"
        ).fetchone()
        assert row is not None
    finally:
        with media_probe_cache._init_lock:
            media_probe_cache._initialized_paths.discard(db_key)
        real_conn.close()


@pytest.mark.timing
def test_200_concurrent_puts_performance(tmp_path):
    db = tmp_path / "bench_concurrent_puts.db"
    tracks = [SubtitleTrack(index=2, codec="ass", language="eng").to_dict()]
    per_worker = 50
    num_workers = 4

    def _worker(worker_id: int) -> None:
        base = worker_id * per_worker
        try:
            for i in range(base, base + per_worker):
                media_probe_cache.put(
                    f"/media/bench_concurrent/ep_{i:03d}.mkv",
                    f"fp_{i}",
                    tracks,
                    db_path=db,
                )
        finally:
            media_probe_cache._close_thread_connection()

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=num_workers) as pool:
        futures = [pool.submit(_worker, wid) for wid in range(num_workers)]
        for fut in futures:
            fut.result()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert _sqlite_row_count(db) == per_worker * num_workers
    assert elapsed_ms < 500.0


# ---------------------------------------------------------------------------
# 3. NAS-safe path normalization & legacy raw-key fallback
# ---------------------------------------------------------------------------

def test_path_normalization_unc_windows_and_posix(tmp_path):
    db = tmp_path / "nas.db"
    tracks = [SubtitleTrack(index=2, codec="ass", language="eng").to_dict()]

    # UNC mixed slashes and case hit the same cache entry
    media_probe_cache.put(r"\\NAS01\Media\Anime\Ep01.mkv", "fp_unc", tracks, db_path=db)
    assert media_probe_cache.get("//nas01/media/Anime/Ep01.mkv", "fp_unc", db_path=db) == tracks
    media_probe_cache._L1_CACHE.clear()
    assert media_probe_cache.get(r"//NAS01\media/Anime\Ep01.mkv", "fp_unc", db_path=db) == tracks

    # Windows drive letter case and slash variants hit the same cache entry
    media_probe_cache.put(r"D:\Media\TV\Show.mkv", "fp_win", tracks, db_path=db)
    assert media_probe_cache.get("d:/Media/TV/Show.mkv", "fp_win", db_path=db) == tracks
    media_probe_cache._L1_CACHE.clear()
    assert media_probe_cache.get(r"d:\media\tv\show.mkv", "fp_win", db_path=db) == tracks

    # POSIX paths differing only by case stay distinct
    t_upper = [SubtitleTrack(index=1, codec="ass", language="eng", title="Upper").to_dict()]
    t_lower = [SubtitleTrack(index=2, codec="ass", language="eng", title="Lower").to_dict()]
    media_probe_cache.put("/media/TV/Show.mkv", "fp_p", t_upper, db_path=db)
    media_probe_cache.put("/media/TV/show.mkv", "fp_p", t_lower, db_path=db)
    assert media_probe_cache.get("/media/TV/Show.mkv", "fp_p", db_path=db) == t_upper
    assert media_probe_cache.get("/media/TV/show.mkv", "fp_p", db_path=db) == t_lower


def test_legacy_raw_path_fallback_and_invalidation(tmp_path):
    db = tmp_path / "legacy.db"
    legacy_raw = "E:/Backup/Remapped/Movie.mkv"
    tracks = [SubtitleTrack(index=0, codec="subrip", language="eng").to_dict()]

    # Bootstrap table, then insert an unnormalized legacy raw path directly (like backup_service remap)
    media_probe_cache.put("/bootstrap.mkv", "fp0", [], db_path=db)
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO media_probe_cache (media_path, fingerprint, tracks, probed_at) VALUES (?, ?, ?, ?)",
            (legacy_raw, "fp_legacy", json.dumps(tracks), "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()
    finally:
        conn.close()

    media_probe_cache._L1_CACHE.clear()
    assert media_probe_cache.get(legacy_raw, "fp_legacy", db_path=db) == tracks

    # Invalidate must also remove the legacy raw row
    media_probe_cache.invalidate(legacy_raw, db_path=db)
    assert media_probe_cache.get(legacy_raw, "fp_legacy", db_path=db) is None


# ---------------------------------------------------------------------------
# 4. Bounded L1 LRU eviction & dict-like _PROBE_STAT_CACHE
# ---------------------------------------------------------------------------

def test_bounded_lru_cache_eviction():
    cache = media_probe_cache.BoundedLRUCache(maxsize=2)
    cache["a"] = 1
    cache["b"] = 2
    assert cache.get("a") == 1  # 'a' is now most recently used
    cache["c"] = 3              # 'b' should be evicted
    assert "b" not in cache
    assert "a" in cache and "c" in cache
    assert len(cache) == 2


# ---------------------------------------------------------------------------
# 5. Unified facade: single os.stat, invalidation, clear, force_refresh, missing file
# ---------------------------------------------------------------------------

def test_genuine_cache_miss_executes_single_os_stat(tmp_path, monkeypatch):
    db = tmp_path / "stat.db"
    video = tmp_path / "episode.mkv"
    video.write_bytes(b"video-bytes")

    stat_calls = 0
    real_stat = os.stat

    def counting_stat(path, *args, **kwargs):
        nonlocal stat_calls
        if str(path) == str(video):
            stat_calls += 1
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(media_probe_cache.os, "stat", counting_stat)
    monkeypatch.setattr(embedded_subs.os, "stat", counting_stat)
    monkeypatch.setattr(
        embedded_subs.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, _TRACK_PAYLOAD_V1, ""),
    )

    tracks = media_probe_cache.get_or_probe_tracks(str(video), _tools(), db_path=db)
    assert len(tracks) == 1 and tracks[0].index == 2
    assert stat_calls == 1


def test_invalidate_clear_and_force_refresh_sync_l1_and_l2(tmp_path, monkeypatch):
    db = tmp_path / "sync_tiers.db"
    video = tmp_path / "movie.mkv"
    video.write_bytes(b"movie-bytes")

    payload = [_TRACK_PAYLOAD_V1]
    probe_calls = 0

    def fake_run(cmd, **kw):
        nonlocal probe_calls
        probe_calls += 1
        return subprocess.CompletedProcess(cmd, 0, payload[0], "")

    monkeypatch.setattr(embedded_subs.subprocess, "run", fake_run)

    # First call: miss -> probes v1, populates both L1 and L2
    tracks = media_probe_cache.get_or_probe_tracks(str(video), _tools(), db_path=db)
    assert [t.index for t in tracks] == [2]
    assert probe_calls == 1
    assert str(video) in embedded_subs._PROBE_STAT_CACHE

    # Second call: cache hit -> no ffprobe
    tracks2 = media_probe_cache.get_or_probe_tracks(str(video), _tools(), db_path=db)
    assert [t.index for t in tracks2] == [2]
    assert probe_calls == 1

    # Invalidate evicts both L1 (_L1_CACHE and _PROBE_STAT_CACHE) and SQLite L2
    media_probe_cache.invalidate(str(video), db_path=db)
    assert str(video) not in embedded_subs._PROBE_STAT_CACHE
    assert _sqlite_row_count(db) == 0

    # Re-probe after invalidate hits ffprobe again
    payload[0] = _TRACK_PAYLOAD_V2
    tracks3 = media_probe_cache.get_or_probe_tracks(str(video), _tools(), db_path=db)
    assert [t.index for t in tracks3] == [3]
    assert probe_calls == 2

    # force_refresh=True bypasses and refreshes both L1 and L2
    payload[0] = _TRACK_PAYLOAD_V1
    tracks4 = media_probe_cache.get_or_probe_tracks(str(video), _tools(), force_refresh=True, db_path=db)
    assert [t.index for t in tracks4] == [2]
    assert probe_calls == 3

    # Subsequent non-forced call returns refreshed v1 without ffprobe
    tracks5 = media_probe_cache.get_or_probe_tracks(str(video), _tools(), db_path=db)
    assert [t.index for t in tracks5] == [2]
    assert probe_calls == 3

    # clear() wipes both tiers
    media_probe_cache.clear(db_path=db)
    assert str(video) not in embedded_subs._PROBE_STAT_CACHE
    assert _sqlite_row_count(db) == 0


def test_unstattable_file_skips_ffprobe_and_never_caches(tmp_path, monkeypatch):
    db = tmp_path / "missing.db"
    missing = str(tmp_path / "does_not_exist.mkv")
    called = []
    monkeypatch.setattr(embedded_subs.subprocess, "run", lambda *a, **k: called.append(a))

    assert media_probe_cache.get_or_probe_tracks(missing, _tools(), db_path=db) == []
    with pytest.raises(ProbeFailed):
        media_probe_cache.get_or_probe_tracks(missing, _tools(), raise_on_failure=True, db_path=db)

    assert called == []
    assert missing not in embedded_subs._PROBE_STAT_CACHE
    assert _sqlite_row_count(db) == 0


# ---------------------------------------------------------------------------
# 6. Transient ffprobe failure never poisons L1 or SQLite across call sites
# ---------------------------------------------------------------------------

def test_sync_engine_does_not_poison_cache_on_ffprobe_timeout(tmp_path, monkeypatch):
    from integrations.media_sync_engine import MediaSyncEngine, SyncResult

    video = tmp_path / "sync_ep.mkv"
    video.write_bytes(b"video")
    media_probe_cache.clear()

    def timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(embedded_subs.subprocess, "run", timeout)

    engine = MediaSyncEngine.__new__(MediaSyncEngine)
    engine._get_embedded_tools = lambda: _tools()
    engine.source_lang_code = "en"
    engine.embedded_keywords = []

    res = SyncResult()
    ok = engine._probe_and_enqueue_extraction("SyncTestProj", "S01E01", str(video), {}, 1, res)
    assert ok is False
    fp = media_probe_cache.compute_fingerprint(str(video))
    assert media_probe_cache.get(str(video), fp) is None
    assert str(video) not in embedded_subs._PROBE_STAT_CACHE


def test_embedded_probe_route_does_not_poison_cache_on_failure(client, sample_project, tmp_path, monkeypatch):
    proj_name, _ = sample_project
    ep_name = "S01E01"
    video = tmp_path / "route_ep.mkv"
    video.write_bytes(b"video")
    media_probe_cache.clear()

    storage.save_episode(
        proj_name,
        ep_name,
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}],
        metadata={"arr_media_path": str(video), "original_format": "srt"},
    )
    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: _tools())
    monkeypatch.setattr(
        embedded_subs.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "SMB error"),
    )

    resp = client.get(f"/projects/{proj_name}/episodes/{ep_name}/embedded/probe")
    assert resp.status_code == 200
    body = resp.json()
    assert body["tracks"] == []
    assert "Failed to probe" in (body.get("error") or "")

    fp = media_probe_cache.compute_fingerprint(str(video))
    assert media_probe_cache.get(str(video), fp) is None
    assert str(video) not in embedded_subs._PROBE_STAT_CACHE


@pytest.mark.asyncio
async def test_embedded_extractor_does_not_poison_cache_on_failure(sample_project, tmp_path, monkeypatch):
    from services.embedded_extractor import extract_embedded_for_episode

    proj_name, _ = sample_project
    ep_name = "S01E02"
    video = tmp_path / "extract_ep.mkv"
    video.write_bytes(b"video")
    media_probe_cache.clear()

    storage.save_episode(
        proj_name,
        ep_name,
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}],
        metadata={"arr_media_path": str(video), "original_format": "srt"},
    )
    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: _tools())
    monkeypatch.setattr(
        embedded_subs.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "I/O error"),
    )

    with pytest.raises(ValueError, match="Failed to probe"):
        await extract_embedded_for_episode(proj_name, ep_name)

    fp = media_probe_cache.compute_fingerprint(str(video))
    assert media_probe_cache.get(str(video), fp) is None
    assert str(video) not in embedded_subs._PROBE_STAT_CACHE


@pytest.mark.asyncio
async def test_batch_extract_does_not_poison_cache_on_failure(sample_project, tmp_path, monkeypatch):
    from routers.embedded import _extract_batch
    from utils.jobs_manager import create_job, jobs

    proj_name, _ = sample_project
    ep_name = "S01E03"
    video = tmp_path / "batch_ep.mkv"
    video.write_bytes(b"video")
    media_probe_cache.clear()

    storage.save_episode(
        proj_name,
        ep_name,
        [],
        metadata={"arr_media_path": str(video), "has_source_sub": False, "line_count": 0},
    )
    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: _tools())
    monkeypatch.setattr(
        embedded_subs.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "timeout/smb"),
    )

    job_id = create_job("batch_extract_embedded", project_name=proj_name)
    await _extract_batch(job_id, proj_name, [ep_name], force=True, migrate_srt=False, prefer=None, translate_after=False)

    assert jobs[job_id].result["failed"] == 1
    fp = media_probe_cache.compute_fingerprint(str(video))
    assert media_probe_cache.get(str(video), fp) is None
    assert str(video) not in embedded_subs._PROBE_STAT_CACHE


def test_compute_fingerprint_and_get_or_probe_tracks_reuse_dir_entry_and_fingerprint(tmp_path, monkeypatch):
    from integrations.media_sync_engine import MediaSyncEngine

    video = tmp_path / "cached_ep.mkv"
    video.write_bytes(b"fake mkv payload")
    media_probe_cache.clear()

    expected_fp = media_probe_cache.compute_fingerprint(str(video))
    assert expected_fp is not None

    with os.scandir(tmp_path) as it:
        dir_entry = next(e for e in it if e.name == video.name)

    assert expected_fp == MediaSyncEngine._fingerprint(str(video), dir_entry)

    # Seed L1/L2 cache with a track via put()
    fake_track = embedded_subs.SubtitleTrack(index=3, codec="ass", language="eng", title="English", frames=42)
    media_probe_cache.put(str(video), expected_fp, embedded_subs.describe_candidates([fake_track]))

    # Track os.stat calls against the media path
    real_stat = os.stat
    media_stat_calls = 0

    def counting_stat(path, *args, **kwargs):
        nonlocal media_stat_calls
        try:
            if os.fspath(path) == str(video):
                media_stat_calls += 1
        except TypeError:
            pass
        return real_stat(path, *args, **kwargs)

    # Verify dir_entry.stat(follow_symlinks=True) is called and os.stat is skipped
    follow_symlinks_args = []

    class TrackingDirEntry:
        def __init__(self, inner):
            self._inner = inner

        def stat(self, *, follow_symlinks=True):
            follow_symlinks_args.append(follow_symlinks)
            return self._inner.stat(follow_symlinks=follow_symlinks)

    tracked_entry = TrackingDirEntry(dir_entry)
    monkeypatch.setattr(os, "stat", counting_stat)
    monkeypatch.setattr(
        embedded_subs,
        "probe_subtitle_tracks",
        lambda *a, **k: pytest.fail("Warm L1 cache hit must not invoke ffprobe"),
    )

    assert media_probe_cache.compute_fingerprint(str(video), dir_entry=tracked_entry) == expected_fp
    assert follow_symlinks_args == [True]
    assert media_stat_calls == 0

    tracks_from_entry = media_probe_cache.get_or_probe_tracks(
        str(video), _tools(), dir_entry=tracked_entry
    )
    assert len(tracks_from_entry) == 1
    assert tracks_from_entry[0].to_dict() == fake_track.to_dict()
    assert media_stat_calls == 0

    # Pre-computed fingerprint skips both dir_entry.stat and os.stat
    prev_entry_calls = len(follow_symlinks_args)
    assert media_probe_cache.compute_fingerprint(str(video), fingerprint=expected_fp) == expected_fp
    tracks_from_fp = media_probe_cache.get_or_probe_tracks(
        str(video), _tools(), fingerprint=expected_fp
    )
    assert len(tracks_from_fp) == 1
    assert tracks_from_fp[0].to_dict() == fake_track.to_dict()
    assert len(follow_symlinks_args) == prev_entry_calls
    assert media_stat_calls == 0

    # Omitting both dir_entry and fingerprint falls back to os.stat with identical result
    tracks_default = media_probe_cache.get_or_probe_tracks(str(video), _tools())
    assert len(tracks_default) == 1
    assert tracks_default[0].to_dict() == fake_track.to_dict()
    assert media_stat_calls == 1

    # Missing file without dir_entry/fingerprint preserves raise_on_failure behavior
    missing = str(tmp_path / "does_not_exist.mkv")
    assert media_probe_cache.get_or_probe_tracks(missing, _tools(), raise_on_failure=False) == []
    with pytest.raises(embedded_subs.ProbeFailed):
        media_probe_cache.get_or_probe_tracks(missing, _tools(), raise_on_failure=True)

