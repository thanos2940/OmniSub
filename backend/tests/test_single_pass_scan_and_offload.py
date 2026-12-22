"""
Tests for single-pass directory scan reuse, executor offload, and PathResolver root caching.
"""

import os
import threading
from pathlib import Path

import pytest

from integrations.media_sync_engine import MediaSyncEngine, SyncResult
from integrations.path_resolver import PathResolver
from integrations.radarr import RadarrConfig
from integrations.sonarr import SonarrConfig
from integrations.subtitle_scanner import DirectoryScanResult, SubtitleScannerService
from utils import storage
from utils.srt_parser import parse_srt


SAMPLE_SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello World\n"
SAMPLE_ASS = (
    "[Script Info]\nTitle: Test\nScriptType: v4.00+\n\n"
    "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
    "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
    "Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
    "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
    "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello World\n"
)


@pytest.fixture
def isolated_storage(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    return projects_dir


# ---------------------------------------------------------------------------
# 1. SubtitleScannerService.scan_directory single-pass behavior
# ---------------------------------------------------------------------------

def test_scan_directory_single_pass_and_index_compat(tmp_path, monkeypatch):
    season_dir = tmp_path / "Season 1"
    season_dir.mkdir()
    (season_dir / "Show.S01E01.mkv").write_text("v")
    (season_dir / "Show.S01E01.en.ass").write_text(SAMPLE_ASS, encoding="utf-8")
    (season_dir / "Show.S01E01.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    scandir_calls = []
    iterdir_calls = []
    listdir_calls = []
    real_scandir = os.scandir
    real_iterdir = Path.iterdir
    real_listdir = os.listdir

    def counted_scandir(path="."):
        if os.fspath(path) == str(season_dir):
            scandir_calls.append(os.fspath(path))
        return real_scandir(path)

    def counted_iterdir(self):
        if str(self) == str(season_dir):
            iterdir_calls.append(str(self))
        return real_iterdir(self)

    def counted_listdir(path="."):
        if os.fspath(path) == str(season_dir):
            listdir_calls.append(os.fspath(path))
        return real_listdir(path)

    monkeypatch.setattr(os, "scandir", counted_scandir)
    monkeypatch.setattr(Path, "iterdir", counted_iterdir)
    monkeypatch.setattr(os, "listdir", counted_listdir)

    scanner = SubtitleScannerService(source_lang_code="en", target_lang_code="el", include_ass=True)
    dir_scan = scanner.scan_directory(str(season_dir))

    assert isinstance(dir_scan, DirectoryScanResult)
    assert dir_scan.accessible is True
    assert len(dir_scan.files) == 3
    assert "Show.S01E01" in dir_scan.index
    assert dir_scan.index["Show.S01E01"].has_source_sub is True
    assert len(dir_scan.index["Show.S01E01"].source_subs) == 2
    assert len(scandir_calls) == 1
    assert iterdir_calls == []
    assert listdir_calls == []

    # Backward-compatible scan_directory_index still returns a dict
    idx = scanner.scan_directory_index(str(season_dir))
    assert isinstance(idx, dict)
    assert "Show.S01E01" in idx

    # Missing directory returns accessible=False
    missing = scanner.scan_directory(str(tmp_path / "does_not_exist"))
    assert missing.accessible is False
    assert missing.files == []
    assert missing.index == {}


# ---------------------------------------------------------------------------
# 2. Series sync lists a season folder once total for N dual-format episodes
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_series_sync_single_directory_listing_for_dual_format_episodes(
    isolated_storage, tmp_path, monkeypatch
):
    season_dir = tmp_path / "Show" / "Season 1"
    season_dir.mkdir(parents=True)

    num_episodes = 4
    episodes_payload = []
    ep_files_payload = []
    for i in range(1, num_episodes + 1):
        stem = f"Show.S01E{i:02d}"
        mkv = season_dir / f"{stem}.mkv"
        mkv.write_text("video")
        (season_dir / f"{stem}.en.ass").write_text(SAMPLE_ASS, encoding="utf-8")
        (season_dir / f"{stem}.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")
        episodes_payload.append({
            "id": 100 + i,
            "seasonNumber": 1,
            "episodeNumber": i,
            "title": f"Ep {i}",
            "hasFile": True,
            "episodeFileId": 200 + i,
        })
        ep_files_payload.append({"id": 200 + i, "path": f"/remote/Show/Season 1/{stem}.mkv"})

    project_name = "Show"
    storage.create_project(project_name, {
        "show_name": "Show",
        "target_language": "Greek",
        "settings": {"translate_all_source_formats": True},
    })

    async def mock_get_episodes(cfg, s_id):
        return episodes_payload

    async def mock_get_episode_files(cfg, s_id):
        return ep_files_payload

    monkeypatch.setattr("integrations.media_sync_engine.get_episodes", mock_get_episodes)
    monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", mock_get_episode_files)

    scandir_calls = []
    iterdir_calls = []
    listdir_calls = []
    real_scandir = os.scandir
    real_iterdir = Path.iterdir
    real_listdir = os.listdir

    def counted_scandir(path="."):
        if os.fspath(path) == str(season_dir):
            scandir_calls.append(os.fspath(path))
        return real_scandir(path)

    def counted_iterdir(self):
        if str(self) == str(season_dir):
            iterdir_calls.append(str(self))
        return real_iterdir(self)

    def counted_listdir(path="."):
        if os.fspath(path) == str(season_dir):
            listdir_calls.append(os.fspath(path))
        return real_listdir(path)

    monkeypatch.setattr(os, "scandir", counted_scandir)
    monkeypatch.setattr(Path, "iterdir", counted_iterdir)
    monkeypatch.setattr(os, "listdir", counted_listdir)

    resolver = PathResolver([{"remote": "/remote/Show", "local": str(tmp_path / "Show")}])
    engine = MediaSyncEngine(
        sonarr_config=SonarrConfig(base_url="http://localhost:8989", api_key="k", enabled=True),
        resolver=resolver,
        target_lang_code="el",
        target_language="Greek",
    )

    result = SyncResult()
    await engine._sync_series(
        {"id": 1, "title": "Show", "path": "/remote/Show"},
        project_name,
        result,
        storage,
        parse_srt,
        {project_name},
    )

    assert len(scandir_calls) == 1, f"Expected 1 os.scandir for season folder, got {scandir_calls}"
    assert iterdir_calls == [], f"Expected 0 Path.iterdir calls for season folder, got {iterdir_calls}"
    assert listdir_calls == [], (
        f"Expected 0 os.listdir calls for season folder, got {listdir_calls}"
    )
    eps = storage.list_episodes(project_name)
    for i in range(1, num_episodes + 1):
        assert f"S01E{i:02d}" in eps
        assert f"S01E{i:02d} [srt]" in eps


# ---------------------------------------------------------------------------
# 3. Movie sync lists a movie folder once total (including dual-format)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_movie_sync_single_directory_listing_for_dual_format(
    isolated_storage, tmp_path, monkeypatch
):
    movie_dir = tmp_path / "Movies" / "Inception (2010)"
    movie_dir.mkdir(parents=True)
    mkv = movie_dir / "Inception.2010.mkv"
    mkv.write_text("video")
    (movie_dir / "Inception.2010.en.ass").write_text(SAMPLE_ASS, encoding="utf-8")
    (movie_dir / "Inception.2010.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    project_name = "Inception (2010)"
    storage.create_project(project_name, {
        "show_name": "Inception",
        "target_language": "Greek",
        "type": "movie",
        "settings": {"translate_all_source_formats": True},
    })

    scandir_calls = []
    iterdir_calls = []
    listdir_calls = []
    real_scandir = os.scandir
    real_iterdir = Path.iterdir
    real_listdir = os.listdir

    def counted_scandir(path="."):
        if os.fspath(path) == str(movie_dir):
            scandir_calls.append(os.fspath(path))
        return real_scandir(path)

    def counted_iterdir(self):
        if str(self) == str(movie_dir):
            iterdir_calls.append(str(self))
        return real_iterdir(self)

    def counted_listdir(path="."):
        if os.fspath(path) == str(movie_dir):
            listdir_calls.append(os.fspath(path))
        return real_listdir(path)

    monkeypatch.setattr(os, "scandir", counted_scandir)
    monkeypatch.setattr(Path, "iterdir", counted_iterdir)
    monkeypatch.setattr(os, "listdir", counted_listdir)

    resolver = PathResolver([{"remote": "/remote/movies", "local": str(tmp_path / "Movies")}])
    engine = MediaSyncEngine(
        radarr_config=RadarrConfig(base_url="http://localhost:7878", api_key="k", enabled=True),
        resolver=resolver,
        target_lang_code="el",
        target_language="Greek",
    )

    result = SyncResult()
    movie_data = {
        "id": 42,
        "title": "Inception",
        "year": 2010,
        "movieFile": {"path": "/remote/movies/Inception (2010)/Inception.2010.mkv"},
    }
    await engine._sync_movie(movie_data, project_name, result, storage, parse_srt, {project_name})

    assert len(scandir_calls) == 1, f"Expected 1 os.scandir for movie folder, got {scandir_calls}"
    assert iterdir_calls == [], f"Expected 0 Path.iterdir calls for movie folder, got {iterdir_calls}"
    assert listdir_calls == [], (
        f"Expected 0 os.listdir calls for movie folder, got {listdir_calls}"
    )
    eps = storage.list_episodes(project_name)
    assert project_name in eps
    assert f"{project_name} [srt]" in eps


# ---------------------------------------------------------------------------
# 4. Unreachable directories recorded once with zero follow-up scans
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_unreachable_series_and_movie_dirs_skip_followup_scan(
    isolated_storage, tmp_path, monkeypatch
):
    missing_season = tmp_path / "OfflineNAS" / "Show" / "Season 1"
    missing_movie = tmp_path / "OfflineNAS" / "Movies" / "Missing (2020)"

    scan_media_calls = []

    async def mock_get_episodes(cfg, s_id):
        return [{
            "id": 101,
            "seasonNumber": 1,
            "episodeNumber": 1,
            "title": "Pilot",
            "hasFile": True,
            "episodeFileId": 201,
        }]

    async def mock_get_episode_files(cfg, s_id):
        return [{"id": 201, "path": str(missing_season / "Show.S01E01.mkv")}]

    monkeypatch.setattr("integrations.media_sync_engine.get_episodes", mock_get_episodes)
    monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", mock_get_episode_files)

    engine = MediaSyncEngine(
        sonarr_config=SonarrConfig(base_url="http://localhost:8989", api_key="k", enabled=True),
        radarr_config=RadarrConfig(base_url="http://localhost:7878", api_key="k", enabled=True),
        resolver=PathResolver(),
        target_lang_code="el",
        target_language="Greek",
    )

    real_scan_media = engine.scanner.scan_media_file

    def tracked_scan_media(*args, **kwargs):
        scan_media_calls.append(args)
        return real_scan_media(*args, **kwargs)

    monkeypatch.setattr(engine.scanner, "scan_media_file", tracked_scan_media)

    # Series sync on unreachable season directory
    series_res = SyncResult()
    await engine._sync_series(
        {"id": 1, "title": "OfflineShow", "path": str(missing_season.parent)},
        "OfflineShow",
        series_res,
        storage,
        parse_srt,
        set(),
    )
    assert str(missing_season) in series_res.unreachable_paths
    assert scan_media_calls == []

    # Movie sync on unreachable movie directory
    movie_res = SyncResult()
    await engine._sync_movie(
        {"id": 9, "title": "Missing", "year": 2020, "movieFile": {"path": str(missing_movie / "Missing.mkv")}},
        "Missing (2020)",
        movie_res,
        storage,
        parse_srt,
        set(),
    )
    assert str(missing_movie) in movie_res.unreachable_paths
    assert scan_media_calls == []


# ---------------------------------------------------------------------------
# 5. Blocking I/O in async sync & webhooks runs off the event loop thread
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_async_sync_and_webhooks_offload_blocking_calls(
    isolated_storage, tmp_path, monkeypatch
):
    loop_thread_id = threading.get_ident()
    call_threads = {}

    def record(name):
        call_threads.setdefault(name, []).append(threading.get_ident())

    # Prepare series files (one episode with target sub, one with no source sub)
    series_dir = tmp_path / "Show" / "Season 1"
    series_dir.mkdir(parents=True)
    ep1 = series_dir / "Show.S01E01.mkv"
    ep1.write_text("v")
    (series_dir / "Show.S01E01.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")
    (series_dir / "Show.S01E01.el.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nΓεια\n", encoding="utf-8")

    ep2 = series_dir / "Show.S01E02.mkv"
    ep2.write_text("v")

    # Prepare movie file (with source + target)
    movie_dir = tmp_path / "Movie"
    movie_dir.mkdir(parents=True)
    mov = movie_dir / "Movie.2024.mkv"
    mov.write_text("v")
    (movie_dir / "Movie.2024.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")
    (movie_dir / "Movie.2024.el.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nΓεια\n", encoding="utf-8")

    resolver = PathResolver()
    real_resolve = resolver.resolve

    def tracked_resolve(p):
        record("resolve")
        return real_resolve(p)

    monkeypatch.setattr(resolver, "resolve", tracked_resolve)

    engine = MediaSyncEngine(
        sonarr_config=SonarrConfig(base_url="http://localhost:8989", api_key="k", enabled=True),
        radarr_config=RadarrConfig(base_url="http://localhost:7878", api_key="k", enabled=True),
        resolver=resolver,
        target_lang_code="el",
        target_language="Greek",
    )

    real_mark = engine._mark_queue_item_completed
    real_reuse = engine._reuse_and_export_existing_translation
    real_load_sync_state = storage.load_episodes_sync_state

    def tracked_mark(*args, **kwargs):
        record("mark_queue")
        return real_mark(*args, **kwargs)

    def tracked_reuse(*args, **kwargs):
        record("reuse")
        return real_reuse(*args, **kwargs)

    def tracked_load_sync_state(*args, **kwargs):
        record("load_episodes_sync_state")
        return real_load_sync_state(*args, **kwargs)

    monkeypatch.setattr(engine, "_mark_queue_item_completed", tracked_mark)
    monkeypatch.setattr(engine, "_reuse_and_export_existing_translation", tracked_reuse)
    monkeypatch.setattr(storage, "load_episodes_sync_state", tracked_load_sync_state)

    # Seed S01E02 metadata so _reuse_and_export_existing_translation and load_episodes_sync_state run
    storage.create_project("Show", {"show_name": "Show", "target_language": "Greek"})
    storage.save_episode("Show", "S01E02", [], {"arr_source": True, "has_source_sub": True, "line_count": 0})

    async def mock_get_episodes(cfg, s_id):
        return [
            {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "title": "E1", "hasFile": True, "episodeFileId": 11},
            {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "title": "E2", "hasFile": True, "episodeFileId": 12},
        ]

    async def mock_get_episode_files(cfg, s_id):
        return [
            {"id": 11, "path": str(ep1)},
            {"id": 12, "path": str(ep2)},
        ]

    monkeypatch.setattr("integrations.media_sync_engine.get_episodes", mock_get_episodes)
    monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", mock_get_episode_files)

    # 1. Series sync
    await engine._sync_series({"id": 1, "title": "Show", "path": str(series_dir.parent)}, "Show", SyncResult(), storage, parse_srt, {"Show"})

    # 2. Movie sync
    await engine._sync_movie(
        {"id": 2, "title": "Movie", "year": 2024, "movieFile": {"path": str(mov)}},
        "Movie (2024)",
        SyncResult(),
        storage,
        parse_srt,
        set(),
    )

    # 3. Sonarr webhook
    await engine.process_sonarr_webhook(
        {
            "eventType": "Download",
            "series": {"id": 1, "title": "WebhookShow"},
            "episodes": [{"id": 1, "seasonNumber": 1, "episodeNumber": 1, "title": "E1"}],
            "episodeFile": {"path": str(ep1)},
        },
        storage,
        parse_srt,
    )

    # 4. Radarr webhook
    await engine.process_radarr_webhook(
        {
            "eventType": "Download",
            "movie": {"id": 99, "title": "WebhookMovie", "year": 2024},
            "movieFile": {"path": str(mov)},
        },
        storage,
        parse_srt,
    )

    for fn_name in ("resolve", "mark_queue", "reuse", "load_episodes_sync_state"):
        assert fn_name in call_threads, f"Expected {fn_name} to be called"
        assert all(tid != loop_thread_id for tid in call_threads[fn_name]), (
            f"{fn_name} ran on the event loop thread! threads={call_threads[fn_name]}, loop={loop_thread_id}"
        )
    assert storage.load_episode_metadata("Show", "S01E02")["has_source_sub"] is False


# ---------------------------------------------------------------------------
# 6. PathResolver hostname caching, UNC root TTL cache, clear_cache, validate_mappings
# ---------------------------------------------------------------------------

def test_path_resolver_caches_offline_unc_root_and_hostname(monkeypatch):
    hostname_calls = []

    def mock_gethostname():
        hostname_calls.append(1)
        return "LocalPC"

    exists_calls = []

    def mock_exists(p):
        exists_calls.append(p)
        return False

    monkeypatch.setattr("socket.gethostname", mock_gethostname)
    monkeypatch.setattr(os.path, "exists", mock_exists)
    monkeypatch.setattr(os.path, "isdir", lambda p: False)

    resolver = PathResolver(
        mappings=[{"remote": "/tv", "local": r"\\OfflineNAS\media\tv"}],
        root_cache_ttl=60.0,
    )

    for i in range(1, 11):
        out = resolver.resolve(f"/tv/Show/Season 1/Show.S01E{i:02d}.mkv")
        assert out == rf"\\OfflineNAS\media\tv\Show\Season 1\Show.S01E{i:02d}.mkv"

    # Offline UNC share root must be probed only ONCE across all 10 episodes
    unc_probes = [p for p in exists_calls if "OfflineNAS" in p]
    assert unc_probes == [r"\\OfflineNAS\media"]

    # After clear_cache(), next resolve probes the root again
    resolver.clear_cache()
    resolver.resolve("/tv/Show/Season 1/Show.S01E01.mkv")
    unc_probes_after = [p for p in exists_calls if "OfflineNAS" in p]
    assert unc_probes_after == [r"\\OfflineNAS\media", r"\\OfflineNAS\media"]

    # Hostname lookup is cached once per PathResolver instance
    hostname_calls.clear()
    resolver.resolve(r"\\OtherServer\e\Show\ep1.mkv")
    resolver.resolve(r"\\OtherServer\e\Show\ep2.mkv")
    assert len(hostname_calls) == 1


def test_path_resolver_validate_mappings_bypasses_root_cache(monkeypatch):
    share_online = {"state": False}

    def mock_os_exists(p):
        if "FlakyNAS" in str(p):
            return share_online["state"]
        return False

    def mock_path_exists(self):
        if "FlakyNAS" in str(self):
            return share_online["state"]
        return False

    monkeypatch.setattr(os.path, "exists", mock_os_exists)
    monkeypatch.setattr(Path, "exists", mock_path_exists)

    resolver = PathResolver(
        mappings=[{"remote": "/tv", "local": r"\\FlakyNAS\tv"}],
        root_cache_ttl=300.0,
    )

    # Prime the cache while offline
    resolver.resolve("/tv/Show/ep1.mkv")
    assert resolver.is_reachable(r"\\FlakyNAS\tv") is False

    # Share comes back online within the TTL
    share_online["state"] = True

    # Cached is_reachable still sees False until TTL/clear_cache,
    # but validate_mappings() MUST bypass the cache and reflect live mount state
    status = resolver.validate_mappings()
    assert status["valid"] is True
    assert status["mappings"][0]["reachable"] is True


# ---------------------------------------------------------------------------
# 7. Pure prefix mapping, DirEntry retention, and scanned-entry series sync
# ---------------------------------------------------------------------------

def test_path_resolver_map_prefix_no_filesystem_io(monkeypatch):
    def fail_io(*args, **kwargs):
        raise AssertionError(f"Unexpected filesystem I/O in map_prefix: {args}")

    monkeypatch.setattr(os.path, "exists", fail_io)
    monkeypatch.setattr(os, "stat", fail_io)

    resolver = PathResolver([
        {"remote": "/data/tv/", "local": "P:\\Media\\TV"},
        {"remote": "/mnt/anime", "local": "/local/anime"},
    ])

    assert resolver.map_prefix("/data/tv/Show/S01E01.mkv") == "P:\\Media\\TV\\Show\\S01E01.mkv"
    assert resolver.map_prefix("/data/tv") == "P:\\Media\\TV"
    assert resolver.map_prefix("/data/tv_other/Show/S01E01.mkv") is None
    assert resolver.map_prefix("/mnt/anime/Ep1.mkv") == "/local/anime/Ep1.mkv"
    assert resolver.map_prefix("/unmapped/Ep1.mkv") is None
    assert resolver.map_prefix("") is None


def test_scan_directory_retains_dir_entries_without_stat(tmp_path, monkeypatch):
    season_dir = tmp_path / "Season 1"
    season_dir.mkdir()
    mkv = season_dir / "Show.S01E01.mkv"
    srt = season_dir / "Show.S01E01.en.srt"
    mkv.write_text("video")
    srt.write_text(SAMPLE_SRT, encoding="utf-8")

    stat_calls = 0
    real_stat = os.stat

    def counting_stat(*args, **kwargs):
        nonlocal stat_calls
        stat_calls += 1
        return real_stat(*args, **kwargs)

    monkeypatch.setattr(os, "stat", counting_stat)

    scanner = SubtitleScannerService(source_lang_code="en", target_lang_code="el", include_ass=True)
    dir_scan = scanner.scan_directory(str(season_dir))

    assert dir_scan.accessible is True
    assert stat_calls == 0
    assert str(mkv) in dir_scan.entries
    assert str(srt) in dir_scan.entries
    assert isinstance(dir_scan.entries[str(srt)], os.DirEntry)

    # Fingerprinting with DirEntry matches Path.stat() fingerprint
    monkeypatch.setattr(os, "stat", real_stat)
    fp_entry = MediaSyncEngine._fingerprint(str(srt), dir_scan.entries[str(srt)])
    fp_path = MediaSyncEngine._fingerprint(str(srt))
    assert fp_entry is not None
    assert fp_entry == fp_path


@pytest.mark.asyncio
async def test_series_sync_steady_state_single_format_reuses_scan_entries(
    isolated_storage, tmp_path, monkeypatch
):
    season_dir = tmp_path / "Show" / "Season 1"
    season_dir.mkdir(parents=True)

    num_episodes = 5
    episodes_payload = []
    ep_files_payload = []
    for i in range(1, num_episodes + 1):
        stem = f"Show.S01E{i:02d}"
        (season_dir / f"{stem}.mkv").write_text("video")
        (season_dir / f"{stem}.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")
        episodes_payload.append({
            "id": 100 + i,
            "seasonNumber": 1,
            "episodeNumber": i,
            "title": f"Ep {i}",
            "hasFile": True,
            "episodeFileId": 200 + i,
        })
        ep_files_payload.append({"id": 200 + i, "path": f"/remote/Show/Season 1/{stem}.mkv"})

    project_name = "SingleFormatShow"
    storage.create_project(project_name, {"show_name": "Show", "target_language": "Greek"})

    async def mock_get_episodes(cfg, s_id):
        return episodes_payload

    async def mock_get_episode_files(cfg, s_id):
        return ep_files_payload

    monkeypatch.setattr("integrations.media_sync_engine.get_episodes", mock_get_episodes)
    monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", mock_get_episode_files)

    resolver = PathResolver([{"remote": "/remote/Show", "local": str(tmp_path / "Show")}])
    engine = MediaSyncEngine(
        sonarr_config=SonarrConfig(base_url="http://localhost:8989", api_key="k", enabled=True),
        resolver=resolver,
        target_lang_code="el",
        target_language="Greek",
    )

    # First sync seeds storage to reach steady state
    await engine._sync_series(
        {"id": 1, "title": "Show", "path": "/remote/Show"},
        project_name,
        SyncResult(),
        storage,
        parse_srt,
        {project_name},
    )

    resolve_calls = []
    monkeypatch.setattr(resolver, "resolve", lambda p: (resolve_calls.append(p), p)[1])

    mkv_exists_calls = []
    real_exists = os.path.exists

    def tracked_exists(p):
        if str(p).endswith(".mkv"):
            mkv_exists_calls.append(str(p))
        return real_exists(p)

    monkeypatch.setattr(os.path, "exists", tracked_exists)

    fp_calls = []
    real_fp = MediaSyncEngine._fingerprint

    def tracked_fp(path, dir_entry=None):
        fp_calls.append((path, dir_entry))
        return real_fp(path, dir_entry)

    monkeypatch.setattr(engine, "_fingerprint", tracked_fp)

    # Steady-state second sync
    res = SyncResult()
    await engine._sync_series(
        {"id": 1, "title": "Show", "path": "/remote/Show"},
        project_name,
        res,
        storage,
        parse_srt,
        {project_name},
    )

    assert resolve_calls == [], f"Expected 0 resolver.resolve calls on steady-state sync, got {resolve_calls}"
    assert mkv_exists_calls == [], f"Expected 0 Step 1 os.path.exists calls on .mkv files, got {mkv_exists_calls}"
    assert len(fp_calls) == num_episodes
    assert all(isinstance(entry, os.DirEntry) for _, entry in fp_calls)
    assert res.new_episodes == 0
    assert res.updated_episodes == 0
    assert res.unreachable_paths == []


@pytest.mark.asyncio
async def test_series_sync_steady_state_dual_format_reuses_scan_entries(
    isolated_storage, tmp_path, monkeypatch
):
    season_dir = tmp_path / "DualShow" / "Season 1"
    season_dir.mkdir(parents=True)

    num_episodes = 4
    episodes_payload = []
    ep_files_payload = []
    for i in range(1, num_episodes + 1):
        stem = f"DualShow.S01E{i:02d}"
        (season_dir / f"{stem}.mkv").write_text("video")
        (season_dir / f"{stem}.en.ass").write_text(SAMPLE_ASS, encoding="utf-8")
        (season_dir / f"{stem}.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")
        episodes_payload.append({
            "id": 300 + i,
            "seasonNumber": 1,
            "episodeNumber": i,
            "title": f"Ep {i}",
            "hasFile": True,
            "episodeFileId": 400 + i,
        })
        ep_files_payload.append({"id": 400 + i, "path": f"/remote/DualShow/Season 1/{stem}.mkv"})

    project_name = "DualShow"
    storage.create_project(project_name, {
        "show_name": "DualShow",
        "target_language": "Greek",
        "settings": {"translate_all_source_formats": True},
    })

    async def mock_get_episodes(cfg, s_id):
        return episodes_payload

    async def mock_get_episode_files(cfg, s_id):
        return ep_files_payload

    monkeypatch.setattr("integrations.media_sync_engine.get_episodes", mock_get_episodes)
    monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", mock_get_episode_files)

    resolver = PathResolver([{"remote": "/remote/DualShow", "local": str(tmp_path / "DualShow")}])
    engine = MediaSyncEngine(
        sonarr_config=SonarrConfig(base_url="http://localhost:8989", api_key="k", enabled=True),
        resolver=resolver,
        target_lang_code="el",
        target_language="Greek",
    )

    # Seed steady state
    await engine._sync_series(
        {"id": 2, "title": "DualShow", "path": "/remote/DualShow"},
        project_name,
        SyncResult(),
        storage,
        parse_srt,
        {project_name},
    )

    resolve_calls = []
    monkeypatch.setattr(resolver, "resolve", lambda p: (resolve_calls.append(p), p)[1])

    fp_calls = []
    real_fp = MediaSyncEngine._fingerprint

    def tracked_fp(path, dir_entry=None):
        fp_calls.append((path, dir_entry))
        return real_fp(path, dir_entry)

    monkeypatch.setattr(engine, "_fingerprint", tracked_fp)

    res = SyncResult()
    await engine._sync_series(
        {"id": 2, "title": "DualShow", "path": "/remote/DualShow"},
        project_name,
        res,
        storage,
        parse_srt,
        {project_name},
    )

    assert resolve_calls == []
    # Exactly 2 fingerprints per episode (primary .ass + secondary .srt), all from DirEntry
    assert len(fp_calls) == num_episodes * 2
    assert all(isinstance(entry, os.DirEntry) for _, entry in fp_calls)
    eps = storage.list_episodes(project_name)
    for i in range(1, num_episodes + 1):
        assert f"S01E{i:02d}" in eps
        assert f"S01E{i:02d} [srt]" in eps


@pytest.mark.asyncio
async def test_series_sync_missing_file_falls_back_to_resolver_resolve(
    isolated_storage, tmp_path, monkeypatch
):
    season_dir = tmp_path / "Show" / "Season 1"
    season_dir.mkdir(parents=True)
    # Episode 1 exists; Episode 2 is missing from the mapped folder
    (season_dir / "Show.S01E01.mkv").write_text("video")
    (season_dir / "Show.S01E01.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    fallback_dir = tmp_path / "Fallback" / "Season 1"
    fallback_dir.mkdir(parents=True)
    fallback_ep2 = fallback_dir / "Show.S01E02.mkv"
    fallback_ep2.write_text("video")
    (fallback_dir / "Show.S01E02.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    project_name = "MissingFallbackShow"
    storage.create_project(project_name, {"show_name": "Show", "target_language": "Greek"})

    async def mock_get_episodes(cfg, s_id):
        return [
            {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "title": "E1", "hasFile": True, "episodeFileId": 11},
            {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "title": "E2", "hasFile": True, "episodeFileId": 12},
        ]

    async def mock_get_episode_files(cfg, s_id):
        return [
            {"id": 11, "path": "/remote/Show/Season 1/Show.S01E01.mkv"},
            {"id": 12, "path": "/remote/Show/Season 1/Show.S01E02.mkv"},
        ]

    monkeypatch.setattr("integrations.media_sync_engine.get_episodes", mock_get_episodes)
    monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", mock_get_episode_files)

    resolver = PathResolver([{"remote": "/remote/Show", "local": str(tmp_path / "Show")}])
    loop_thread_id = threading.get_ident()
    resolve_calls = []

    def custom_resolve(p):
        resolve_calls.append((p, threading.get_ident()))
        if p.endswith("Show.S01E02.mkv"):
            return str(fallback_ep2)
        return resolver.map_prefix(p) or p

    monkeypatch.setattr(resolver, "resolve", custom_resolve)

    engine = MediaSyncEngine(
        sonarr_config=SonarrConfig(base_url="http://localhost:8989", api_key="k", enabled=True),
        resolver=resolver,
        target_lang_code="el",
        target_language="Greek",
    )

    res = SyncResult()
    await engine._sync_series(
        {"id": 3, "title": "Show", "path": "/remote/Show"},
        project_name,
        res,
        storage,
        parse_srt,
        {project_name},
    )

    # Only the missing episode should trigger resolver.resolve(), off the event loop thread
    assert len(resolve_calls) == 1
    assert resolve_calls[0][0] == "/remote/Show/Season 1/Show.S01E02.mkv"
    assert resolve_calls[0][1] != loop_thread_id
    eps = storage.list_episodes(project_name)
    assert "S01E01" in eps
    assert "S01E02" in eps
    assert res.unreachable_paths == []


@pytest.mark.asyncio
async def test_series_sync_unreachable_unc_folder_falls_back_to_local_dir(
    isolated_storage, tmp_path, monkeypatch
):
    local_season = tmp_path / "LocalDrive" / "Show" / "Season 1"
    local_season.mkdir(parents=True)
    local_mkv = local_season / "Show.S01E01.mkv"
    local_mkv.write_text("video")
    (local_season / "Show.S01E01.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    project_name = "UncFallbackShow"
    storage.create_project(project_name, {"show_name": "Show", "target_language": "Greek"})

    async def mock_get_episodes(cfg, s_id):
        return [
            {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "title": "E1", "hasFile": True, "episodeFileId": 11},
        ]

    async def mock_get_episode_files(cfg, s_id):
        return [
            {"id": 11, "path": "/remote/Show/Season 1/Show.S01E01.mkv"},
        ]

    monkeypatch.setattr("integrations.media_sync_engine.get_episodes", mock_get_episodes)
    monkeypatch.setattr("integrations.media_sync_engine.get_episode_files", mock_get_episode_files)

    # Prefix maps to an unreachable UNC share; fallback resolves to the local drive copy
    resolver = PathResolver([{"remote": "/remote/Show", "local": r"\\OfflineNAS\e\Show"}])
    loop_thread_id = threading.get_ident()
    resolve_calls = []

    def fallback_resolve(p):
        resolve_calls.append((p, threading.get_ident()))
        return str(local_mkv)

    monkeypatch.setattr(resolver, "resolve", fallback_resolve)

    engine = MediaSyncEngine(
        sonarr_config=SonarrConfig(base_url="http://localhost:8989", api_key="k", enabled=True),
        resolver=resolver,
        target_lang_code="el",
        target_language="Greek",
    )

    res = SyncResult()
    await engine._sync_series(
        {"id": 4, "title": "Show", "path": "/remote/Show"},
        project_name,
        res,
        storage,
        parse_srt,
        {project_name},
    )

    assert len(resolve_calls) == 1
    assert resolve_calls[0][1] != loop_thread_id
    assert "S01E01" in storage.list_episodes(project_name)
    # Abandoned UNC share must not be recorded as unreachable when fallback succeeded
    assert res.unreachable_paths == []

