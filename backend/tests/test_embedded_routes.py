import asyncio
import json
import pytest
from pathlib import Path
from unittest.mock import patch, MagicMock

from fastapi.testclient import TestClient

from main import app
from utils import storage
from integrations import embedded_subs
from integrations.embedded_subs import SubtitleTrack


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def sample_project(tmp_path, monkeypatch):
    """Setup isolated test storage."""
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    storage.save_global_config({"arr_path_mappings": [{"remote": "/media", "local": str(tmp_path)}]})

    proj_name = "TestAnime"
    storage.create_project(proj_name, {
        "show_name": "Test Anime Show",
        "target_language": "Greek",
        "type": "show",
        "series_type": "anime",
        "settings": {
            "prefer_ass_format": "auto",
        }
    })
    return proj_name, projects_dir


def test_probe_episode_embedded_no_media(client, sample_project):
    proj_name, _ = sample_project
    ep_name = "S01E01"
    storage.save_episode(proj_name, ep_name, [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}])
    
    resp = client.get(f"/projects/{proj_name}/episodes/{ep_name}/embedded/probe")
    assert resp.status_code == 200
    data = resp.json()
    assert data["has_media"] is False
    assert "No media file linked" in data["error"]


def test_probe_episode_embedded_with_media(client, sample_project, tmp_path, monkeypatch):
    proj_name, _ = sample_project
    ep_name = "S01E01"
    media_file = tmp_path / "TestAnime.S01E01.mkv"
    media_file.write_bytes(b"dummy video container")

    ep_meta = {
        "arr_media_path": str(media_file),
        "original_format": "srt",
    }
    storage.save_episode(proj_name, ep_name, [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}], metadata=ep_meta)

    fake_tracks = [
        SubtitleTrack(index=2, codec="ass", language="eng", title="Signs & Songs", frames=20),
        SubtitleTrack(index=3, codec="ass", language="eng", title="Full Dialogue", frames=500),
    ]

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: fake_tracks)

    resp = client.get(f"/projects/{proj_name}/episodes/{ep_name}/embedded/probe")
    assert resp.status_code == 200
    data = resp.json()
    assert data["has_media"] is True
    assert data["tools_available"] is True
    assert len(data["tracks"]) == 2
    assert data["recommended_stream_index"] == 3
    assert data["tracks"][1]["is_recommended"] is True


def test_extract_episode_embedded_success(client, sample_project, tmp_path, monkeypatch):
    proj_name, _ = sample_project
    ep_name = "S01E01"
    media_file = tmp_path / "TestAnime.S01E01.mkv"
    media_file.write_bytes(b"dummy video container")

    ep_meta = {
        "arr_media_path": str(media_file),
        "original_format": "srt",
        "arr_sub_path": str(tmp_path / "TestAnime.S01E01.en.srt"),
    }
    storage.save_episode(proj_name, ep_name, [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello World", "translated": "Γεια σου κόσμε"}], metadata=ep_meta)

    fake_ass = (
        "[Script Info]\n"
        "Title: Test\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1920\n"
        "PlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello Extracted ASS World\n"
    )

    fake_tracks = [
        SubtitleTrack(index=2, codec="ass", language="eng", title="Full Dialogue", frames=1),
    ]

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: fake_tracks)

    async def fake_extract(*a, **k):
        return fake_ass

    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    resp = client.post(
        f"/projects/{proj_name}/episodes/{ep_name}/embedded/extract",
        json={"stream_index": 2, "force": True, "migrate_srt": True}
    )
    assert resp.status_code == 200
    res_data = resp.json()
    assert res_data["status"] == "success"
    assert res_data["stream_index"] == 2

    # Verify episode was updated
    ep = storage.load_episode(proj_name, ep_name)
    assert ep is not None
    assert "Hello Extracted ASS World" in ep["data"][0]["original"]

    updated_meta = storage.load_episode_metadata(proj_name, ep_name)
    assert updated_meta["embedded_extracted"] is True
    assert updated_meta["original_format"] == "ass"


def test_get_project_embedded_status(client, sample_project, tmp_path):
    proj_name, _ = sample_project
    ep_meta = {
        "arr_media_path": str(tmp_path / "Test.mkv"),
        "original_format": "srt",
    }
    (tmp_path / "Test.mkv").write_bytes(b"dummy")
    storage.save_episode(proj_name, "S01E01", [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}], metadata=ep_meta)

    resp = client.get(f"/projects/{proj_name}/embedded/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["project_name"] == proj_name
    assert data["total_episodes"] == 1
    assert data["episodes_with_media"] == 1
    assert data["srt_episodes"] == 1


def test_test_media_probe_endpoint(client, tmp_path, monkeypatch):
    test_video = tmp_path / "sample_video.mkv"
    test_video.write_bytes(b"dummy")

    fake_tracks = [
        SubtitleTrack(index=1, codec="ass", language="eng", title="English", frames=120),
    ]
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"arr_path_mappings": [{"remote": "/media", "local": str(tmp_path)}]},
    )
    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: fake_tracks)

    resp = client.post("/api/settings/test-media-probe", json={"media_path": str(test_video)})
    assert resp.status_code == 200
    data = resp.json()
    assert data["media_filename"] == "sample_video.mkv"
    assert data["ass_tracks_count"] == 1
    assert data["recommended_stream_index"] == 1


def test_batch_extract_embedded_endpoint(client, sample_project, tmp_path, monkeypatch):
    proj_name, _ = sample_project
    media_file = tmp_path / "TestAnime.S01E01.mkv"
    media_file.write_bytes(b"dummy video container")

    ep_meta = {
        "arr_media_path": str(media_file),
        "original_format": "srt",
    }
    storage.save_episode(proj_name, "S01E01", [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}], metadata=ep_meta)

    fake_ass = (
        "[Script Info]\n"
        "Title: Test\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1920\n"
        "PlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Batch Extracted World\n"
    )
    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="Full Dialogue", frames=1)]

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: fake_tracks)

    async def fake_extract(*a, **k):
        return fake_ass

    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    resp = client.post(
        f"/projects/{proj_name}/embedded/extract-all",
        json={"force": True, "migrate_srt": True}
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "job_id" in data


def test_extract_missing_tools_fails(client, sample_project, tmp_path, monkeypatch):
    proj_name, _ = sample_project
    media_file = tmp_path / "TestAnime.S01E01.mkv"
    media_file.write_bytes(b"dummy")
    storage.save_episode(proj_name, "S01E01", [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi"}], metadata={"arr_media_path": str(media_file)})

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: None)

    resp = client.post(f"/projects/{proj_name}/episodes/S01E01/embedded/extract", json={})
    assert resp.status_code == 400
    assert "ffmpeg / ffprobe not found" in resp.json()["detail"]


def test_full_ingest_pipeline_endpoint(client, sample_project):
    proj_name, _ = sample_project
    resp = client.post(f"/projects/{proj_name}/pipeline/full-ingest")
    assert resp.status_code == 200
    data = resp.json()
    assert "job_id" in data


def test_get_project_embedded_status_batches_scandir_per_season(client, sample_project, tmp_path, monkeypatch):
    import os

    proj_name, _ = sample_project
    nas_root = tmp_path / "nas_seasons"
    season_dirs = [nas_root / f"Season {s:02d}" for s in (1, 2, 3)]
    for d in season_dirs:
        d.mkdir(parents=True)

    dummy_sub = [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}]
    expected_extractable = []
    for s_idx, s_dir in enumerate(season_dirs, start=1):
        for e_idx in range(1, 5):
            ep_name = f"S{s_idx:02d}E{e_idx:02d}"
            media_file = s_dir / f"Show.{ep_name}.mkv"
            media_file.write_bytes(b"video")
            expected_extractable.append(ep_name)
            storage.save_episode(
                proj_name,
                ep_name,
                dummy_sub,
                metadata={"arr_media_path": str(media_file), "original_format": "srt"},
            )

    # Episode whose file is missing inside an existing season folder
    storage.save_episode(
        proj_name,
        "S01E99",
        dummy_sub,
        metadata={"arr_media_path": str(season_dirs[0] / "Show.S01E99.mkv"), "original_format": "srt"},
    )
    # Episode with no media path linked
    storage.save_episode(
        proj_name,
        "S02E99",
        dummy_sub,
        metadata={"original_format": "ass"},
    )

    nas_prefix = str(nas_root)
    orig_scandir = os.scandir
    orig_exists = Path.exists
    scandir_calls = []
    exists_calls = []

    def spy_scandir(path=".", *args, **kwargs):
        if str(path).startswith(nas_prefix):
            scandir_calls.append(str(path))
        return orig_scandir(path, *args, **kwargs)

    def spy_exists(self: Path) -> bool:
        if str(self).startswith(nas_prefix):
            exists_calls.append(str(self))
        return orig_exists(self)

    monkeypatch.setattr(os, "scandir", spy_scandir)
    monkeypatch.setattr(Path, "exists", spy_exists)

    resp = client.get(f"/projects/{proj_name}/embedded/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_episodes"] == 14
    assert data["episodes_with_media"] == 12
    assert data["srt_episodes"] == 13
    assert data["ass_episodes"] == 1
    assert data["extractable_episodes"] == expected_extractable
    assert len(scandir_calls) == 3
    assert exists_calls == []


def test_get_project_embedded_status_missing_unreadable_and_symlinks(client, sample_project, tmp_path, monkeypatch):
    import os

    proj_name, _ = sample_project
    dummy_sub = [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}]

    # 1. Missing parent directory
    missing_media = tmp_path / "does_not_exist" / "S01E01.mkv"
    storage.save_episode(
        proj_name,
        "S01E01",
        dummy_sub,
        metadata={"arr_media_path": str(missing_media), "original_format": "srt"},
    )

    # 2. Unreadable directory (os.scandir raises PermissionError -> fallback to Path.exists)
    unreadable_dir = tmp_path / "unreadable_dir"
    unreadable_dir.mkdir()
    unreadable_existing = unreadable_dir / "S01E02.mkv"
    unreadable_existing.write_bytes(b"video")
    unreadable_missing = unreadable_dir / "S01E03.mkv"
    storage.save_episode(
        proj_name,
        "S01E02",
        dummy_sub,
        metadata={"arr_media_path": str(unreadable_existing), "original_format": "srt"},
    )
    storage.save_episode(
        proj_name,
        "S01E03",
        dummy_sub,
        metadata={"arr_media_path": str(unreadable_missing), "original_format": "srt"},
    )

    # 3. Valid and broken symlinks
    symlink_dir = tmp_path / "symlinks"
    symlink_dir.mkdir()
    target_file = tmp_path / "real_target.mkv"
    target_file.write_bytes(b"video")
    valid_link = symlink_dir / "S01E04.mkv"
    broken_link = symlink_dir / "S01E05.mkv"
    symlinks_supported = True
    try:
        valid_link.symlink_to(target_file)
        broken_link.symlink_to(tmp_path / "missing_target.mkv")
    except OSError:
        symlinks_supported = False

    if symlinks_supported:
        storage.save_episode(
            proj_name,
            "S01E04",
            dummy_sub,
            metadata={"arr_media_path": str(valid_link), "original_format": "srt"},
        )
        storage.save_episode(
            proj_name,
            "S01E05",
            dummy_sub,
            metadata={"arr_media_path": str(broken_link), "original_format": "srt"},
        )

    orig_scandir = os.scandir

    def fake_scandir(path=".", *args, **kwargs):
        if Path(path) == unreadable_dir:
            raise PermissionError("Simulated traverse-only folder")
        return orig_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", fake_scandir)

    resp = client.get(f"/projects/{proj_name}/embedded/status")
    assert resp.status_code == 200
    data = resp.json()
    if symlinks_supported:
        assert data["total_episodes"] == 5
        assert data["episodes_with_media"] == 2
        assert data["extractable_episodes"] == ["S01E02", "S01E04"]
    else:
        assert data["total_episodes"] == 3
        assert data["episodes_with_media"] == 1
        assert data["extractable_episodes"] == ["S01E02"]


def test_test_media_probe_endpoint_single_stat_and_errors(client, tmp_path, monkeypatch):
    test_video = tmp_path / "single_stat.mkv"
    payload = b"x" * (2 * 1024 * 1024)
    test_video.write_bytes(payload)

    fake_tracks = [
        SubtitleTrack(index=1, codec="ass", language="eng", title="English", frames=120),
    ]
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"arr_path_mappings": [{"remote": "/media", "local": str(tmp_path)}]},
    )
    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: fake_tracks)

    orig_stat = Path.stat
    stat_calls = []

    def spy_stat(self: Path, *args, **kwargs):
        if self == test_video:
            stat_calls.append(str(self))
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", spy_stat)

    resp = client.post("/api/settings/test-media-probe", json={"media_path": str(test_video)})
    assert resp.status_code == 200
    data = resp.json()
    assert data["media_filename"] == "single_stat.mkv"
    assert data["file_size_mb"] == 2.0
    assert len(stat_calls) == 1

    # Missing file returns HTTP 400 "File does not exist"
    missing = tmp_path / "missing.mkv"
    resp_missing = client.post("/api/settings/test-media-probe", json={"media_path": str(missing)})
    assert resp_missing.status_code == 400
    assert "File does not exist" in resp_missing.json()["detail"]

    # Directory with video extension returns HTTP 400 "Not a video file"
    folder_mkv = tmp_path / "dir.mkv"
    folder_mkv.mkdir()
    resp_dir = client.post("/api/settings/test-media-probe", json={"media_path": str(folder_mkv)})
    assert resp_dir.status_code == 400
    assert "Not a video file" in resp_dir.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.timing
async def test_probe_endpoints_offload_slow_nas_io(sample_project, tmp_path, monkeypatch):
    import threading
    import time
    import httpx

    proj_name, _ = sample_project
    ep_name = "S01E01"
    media_file = tmp_path / "SlowNas.S01E01.mkv"
    media_file.write_bytes(b"dummy video container")
    probe_test_file = tmp_path / "ProbeTest.mkv"
    probe_test_file.write_bytes(b"dummy video container")
    storage.save_episode(
        proj_name,
        ep_name,
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}],
        metadata={"arr_media_path": str(media_file), "original_format": "srt"},
    )

    fake_tracks = [
        SubtitleTrack(index=1, codec="ass", language="eng", title="English", frames=100),
    ]
    monkeypatch.setattr(
        storage,
        "load_global_config",
        lambda: {"arr_path_mappings": [{"remote": "/media", "local": str(tmp_path)}]},
    )
    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: fake_tracks)
    monkeypatch.setattr(
        "utils.media_probe_cache.get_or_probe_tracks",
        lambda *a, **k: fake_tracks,
    )

    import routers.embedded as embedded_router

    main_tid = threading.current_thread().ident
    observed = {"tools_and_config": [], "proj_meta": [], "sidecar_exists": [], "probe_stat": []}
    sidecar_target = embedded_subs.sidecar_path_for(str(media_file), "en")

    orig_get_tools_and_cfg = embedded_router._get_tools_and_config
    orig_load_proj_meta = storage.load_project_metadata
    orig_exists = Path.exists
    orig_stat = Path.stat

    def slow_tools_and_cfg():
        observed["tools_and_config"].append(threading.current_thread().ident)
        time.sleep(0.08)
        return orig_get_tools_and_cfg()

    def slow_load_proj_meta(name):
        if name == proj_name:
            observed["proj_meta"].append(threading.current_thread().ident)
            time.sleep(0.08)
        return orig_load_proj_meta(name)

    def slow_sidecar_exists(self: Path) -> bool:
        if self == sidecar_target:
            observed["sidecar_exists"].append(threading.current_thread().ident)
            time.sleep(0.08)
        return orig_exists(self)

    def slow_probe_stat(self: Path, *args, **kwargs):
        if self == probe_test_file:
            observed["probe_stat"].append(threading.current_thread().ident)
            time.sleep(0.08)
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(embedded_router, "_get_tools_and_config", slow_tools_and_cfg)
    monkeypatch.setattr(storage, "load_project_metadata", slow_load_proj_meta)
    monkeypatch.setattr(Path, "exists", slow_sidecar_exists)
    monkeypatch.setattr(Path, "stat", slow_probe_stat)

    async def _measure_gaps(coro):
        gaps_ms = []
        done = asyncio.Event()

        async def _beat():
            last = time.perf_counter()
            while not done.is_set():
                await asyncio.sleep(0.01)
                now = time.perf_counter()
                gaps_ms.append((now - last) * 1000.0)
                last = now

        task = asyncio.create_task(_beat())
        try:
            res = await coro
        finally:
            done.set()
            await task
        return res, gaps_ms

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as aclient:
        warm = await aclient.get("/api/health")
        assert warm.status_code == 200
        for bucket in observed.values():
            bucket.clear()

        (resp_ep, resp_test), gaps_ms = await _measure_gaps(
            asyncio.gather(
                aclient.get(f"/projects/{proj_name}/episodes/{ep_name}/embedded/probe"),
                aclient.post("/api/settings/test-media-probe", json={"media_path": str(probe_test_file)}),
            )
        )

    assert resp_ep.status_code == 200
    assert resp_ep.json()["has_media"] is True
    assert resp_ep.json()["sidecar_exists"] is False

    assert resp_test.status_code == 200
    assert resp_test.json()["media_filename"] == "ProbeTest.mkv"

    # Exactly 1 _get_tools_and_config call per handler (2 total)
    assert len(observed["tools_and_config"]) == 2
    assert len(observed["proj_meta"]) == 1
    assert len(observed["sidecar_exists"]) == 1
    assert len(observed["probe_stat"]) == 1

    for key, tids in observed.items():
        assert tids, f"Expected thread observation for {key}"
        assert main_tid not in tids, f"{key} ran on the main event-loop thread!"

    assert gaps_ms
    assert max(gaps_ms) < 60.0, f"Event loop stalled during slow NAS probe: {max(gaps_ms):.2f}ms"



