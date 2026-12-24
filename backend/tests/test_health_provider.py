import pytest
from unittest.mock import MagicMock, patch, AsyncMock
from routers.health import full_health


@pytest.mark.asyncio
async def test_health_api_key_configured():
    """Test health check passes when Gemini API key is configured."""
    mock_config = {}

    with patch("utils.storage.load_global_config", return_value=mock_config), \
         patch("routers.health.has_api_key", return_value=True), \
         patch("routers.health._verify_api_key", new_callable=AsyncMock, return_value={"valid": True, "error": None}), \
         patch("routers.health._sample_media_dir", return_value=""), \
         patch("routers.health.shutil.disk_usage", return_value=MagicMock(free=10**10)), \
         patch("routers.health.sonarr_test", new_callable=AsyncMock), \
         patch("routers.health.radarr_test", new_callable=AsyncMock), \
         patch("services.background_worker.worker.running_task", MagicMock(done=lambda: False)), \
         patch("utils.translation_queue.TranslationQueue.get_summary", return_value={}):

        res = await full_health()
        assert res["api_key"]["status"] == "pass"
        assert res["api_key"]["detail"] == "configured"


@pytest.mark.asyncio
async def test_health_api_key_missing_fails():
    """Test health check fails when Gemini API key is missing."""
    mock_config = {}

    with patch("utils.storage.load_global_config", return_value=mock_config), \
         patch("routers.health.has_api_key", return_value=False), \
         patch("routers.health._sample_media_dir", return_value=""), \
         patch("routers.health.shutil.disk_usage", return_value=MagicMock(free=10**10)), \
         patch("routers.health.sonarr_test", new_callable=AsyncMock), \
         patch("routers.health.radarr_test", new_callable=AsyncMock), \
         patch("services.background_worker.worker.running_task", MagicMock(done=lambda: False)), \
         patch("utils.translation_queue.TranslationQueue.get_summary", return_value={}):

        res = await full_health()
        assert res["api_key"]["status"] == "fail"
        assert res["overall"] == "fail"


def _health_patches(verdict):
    return [
        patch("utils.storage.load_global_config", return_value={}),
        patch("routers.health.has_api_key", return_value=True),
        patch("routers.health._verify_api_key", new_callable=AsyncMock, return_value=verdict),
        patch("routers.health._sample_media_dir", return_value=""),
        patch("routers.health.shutil.disk_usage", return_value=MagicMock(free=10**10)),
        patch("routers.health.sonarr_test", new_callable=AsyncMock),
        patch("routers.health.radarr_test", new_callable=AsyncMock),
        patch("services.background_worker.worker.running_task", MagicMock(done=lambda: False)),
        patch("utils.translation_queue.TranslationQueue.get_summary", return_value={}),
    ]


@pytest.mark.asyncio
async def test_health_fails_a_key_gemini_rejects():
    """A present-but-revoked key used to show PASS while every translation failed."""
    from contextlib import ExitStack
    with ExitStack() as stack:
        for p in _health_patches({"valid": False, "error": "400 API key not valid"}):
            stack.enter_context(p)
        res = await full_health()
    assert res["api_key"]["status"] == "fail"
    assert "API key not valid" in res["api_key"]["hint"]
    assert res["overall"] == "fail"


@pytest.mark.asyncio
async def test_health_does_not_fail_the_key_when_gemini_is_unreachable():
    from contextlib import ExitStack
    with ExitStack() as stack:
        for p in _health_patches({"valid": None, "error": "connect timeout"}):
            stack.enter_context(p)
        res = await full_health()
    assert res["api_key"]["status"] == "pass"
    assert "could not verify" in res["api_key"]["detail"]


@pytest.mark.asyncio
async def test_key_verification_classifies_and_caches(monkeypatch):
    from routers import settings as settings_router

    calls = []

    class FakeModels:
        async def list(self, config=None):
            calls.append(1)
            raise RuntimeError("400 INVALID_ARGUMENT. API key not valid. Please pass a valid API key.")

    class FakeClient:
        def __init__(self, api_key=None):
            self.aio = MagicMock(models=FakeModels())

    monkeypatch.setattr("google.genai.Client", FakeClient)
    settings_router._key_checks.clear()

    first = await settings_router.verify_gemini_key("bad-key")
    again = await settings_router.verify_gemini_key("bad-key")
    assert first == again and first["valid"] is False
    assert len(calls) == 1, "the verdict is cached"

    class Offline(FakeModels):
        async def list(self, config=None):
            raise OSError("getaddrinfo failed")

    FakeClient.__init__ = lambda self, api_key=None: setattr(self, "aio", MagicMock(models=Offline()))
    assert (await settings_router.verify_gemini_key("other-key"))["valid"] is None


def test_sample_media_dir_deduplicates_and_caps_probes(monkeypatch, tmp_path):
    """_sample_media_dir probes each unique parent once and respects probe/read caps."""
    from pathlib import Path
    from routers import health as health_router

    # 30 projects x 20 episodes, all pointing to offline directories.
    # Within each project, all episodes share the same parent directory.
    projects = [f"show_{i}" for i in range(30)]
    episodes = [f"ep_{j:02d}" for j in range(20)]

    read_calls = []
    exists_calls = []

    monkeypatch.setattr(health_router.storage, "list_projects", lambda: projects)
    monkeypatch.setattr(health_router.storage, "list_episodes", lambda p: episodes)

    offline_root = tmp_path / "offline_mount"

    def fake_load_meta(p, ep):
        read_calls.append((p, ep))
        return {"arr_media_path": str(offline_root / p / "Season 1" / f"{ep}.mkv")}

    monkeypatch.setattr(health_router.storage, "load_episode_metadata", fake_load_meta)

    orig_exists = Path.exists

    def tracking_exists(self):
        if self.is_relative_to(offline_root):
            exists_calls.append(str(self))
            return False
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", tracking_exists)

    result = health_router._sample_media_dir()
    assert result == ""
    # Each unique directory is probed at most once, capped at _MAX_MEDIA_DIR_PROBES (10).
    assert len(exists_calls) == health_router._MAX_MEDIA_DIR_PROBES
    assert len(set(exists_calls)) == len(exists_calls)
    # Total metadata reads are strictly bounded.
    assert len(read_calls) <= health_router._MAX_MEDIA_EPISODE_READS


def test_sample_media_dir_skips_empty_paths_and_finds_reachable(monkeypatch, tmp_path):
    """Empty arr_media_path entries do not exhaust the unique dir cap before finding a reachable dir."""
    from routers import health as health_router

    reachable_dir = tmp_path / "media" / "ShowC" / "Season 1"
    reachable_dir.mkdir(parents=True)
    missing_media_path = tmp_path / "definitely_missing_mount_xyz" / "Show" / "ep.mkv"

    projects = ["empty_show_1", "empty_show_2", "offline_show", "reachable_show"]
    episodes_by_project = {
        "empty_show_1": [f"e{i}" for i in range(20)],
        "empty_show_2": [f"e{i}" for i in range(20)],
        "offline_show": ["e1", "e2", "e3"],
        "reachable_show": ["e1", "e2"],
    }

    monkeypatch.setattr(health_router.storage, "list_projects", lambda: projects)
    monkeypatch.setattr(health_router.storage, "list_episodes", lambda p: episodes_by_project[p])

    def fake_load_meta(p, ep):
        if p.startswith("empty_show"):
            return {}
        if p == "offline_show":
            return {"arr_media_path": str(missing_media_path)}
        return {"arr_media_path": str(reachable_dir / f"{ep}.mkv")}

    monkeypatch.setattr(health_router.storage, "load_episode_metadata", fake_load_meta)

    found = health_router._sample_media_dir()
    assert found == str(reachable_dir)


@pytest.mark.asyncio
@pytest.mark.timing
async def test_full_health_runs_probes_concurrently_and_keeps_event_loop_responsive():
    """Slow probes overlap via asyncio.gather and blocking I/O is offloaded off the event loop."""
    import asyncio
    import time
    from contextlib import ExitStack

    delay = 0.12  # 120 ms per probe; 7 probes sequentially would take >= 840 ms

    def slow_config():
        time.sleep(0.03)
        return {
            "sonarr_api_key": "sonarr-key",
            "sonarr_enabled": True,
            "radarr_api_key": "radarr-key",
            "radarr_enabled": True,
            "embedded_extraction_enabled": True,
            "webhook_secret": "s3cr3t",
        }

    async def slow_verify():
        await asyncio.sleep(delay)
        return {"valid": True, "error": None}

    async def slow_arr(_cfg):
        await asyncio.sleep(delay)
        return {"connected": True, "version": "4.0"}

    def slow_check_paths(_cfg):
        time.sleep(delay)
        return {"mappings": [], "write_test": {"status": "skip", "detail": "none", "hint": ""}}

    def slow_queue_summary():
        time.sleep(delay)
        return {"pending": 0}

    def slow_tools_status(_cfg):
        time.sleep(delay)
        return {"available": True, "ffmpeg": "/usr/bin/ffmpeg"}

    def slow_disk_usage(_path):
        time.sleep(delay)
        return MagicMock(free=10 * 1024 ** 3)

    max_gap = 0.0
    stop = False

    async def heartbeat():
        nonlocal max_gap
        prev = time.perf_counter()
        while not stop:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gap = now - prev - 0.005
            if gap > max_gap:
                max_gap = gap
            prev = now

    with ExitStack() as stack:
        stack.enter_context(patch("utils.storage.load_global_config", side_effect=slow_config))
        stack.enter_context(patch("routers.health.has_api_key", return_value=True))
        stack.enter_context(patch("routers.health._verify_api_key", side_effect=slow_verify))
        stack.enter_context(patch("routers.health.sonarr_test", side_effect=slow_arr))
        stack.enter_context(patch("routers.health.radarr_test", side_effect=slow_arr))
        stack.enter_context(patch("routers.health._check_paths", side_effect=slow_check_paths))
        stack.enter_context(patch("services.background_worker.worker.running_task", MagicMock(done=lambda: False)))
        stack.enter_context(patch("utils.translation_queue.TranslationQueue.get_summary", side_effect=slow_queue_summary))
        stack.enter_context(patch("integrations.embedded_subs.tools_status", side_effect=slow_tools_status))
        stack.enter_context(patch("routers.health.shutil.disk_usage", side_effect=slow_disk_usage))

        hb_task = asyncio.create_task(heartbeat())
        t0 = time.perf_counter()
        res = await full_health()
        elapsed = time.perf_counter() - t0
        stop = True
        await hb_task

    assert res["overall"] == "pass"
    assert res["api_key"]["status"] == "pass"
    assert res["sonarr"]["status"] == "pass"
    assert res["radarr"]["status"] == "pass"
    assert res["worker"]["status"] == "pass"
    assert res["ffmpeg"]["status"] == "pass"
    assert res["disk"]["status"] == "pass"
    # 7 probes x 120ms = 840ms sequentially; concurrently should be ~150ms (30ms config + 120ms probes).
    assert elapsed < 0.50, f"Probes did not overlap concurrently: elapsed={elapsed:.3f}s"
    # Event loop must not stall for the 120ms blocking SQLite/disk/tools calls.
    assert max_gap < 0.08, f"Event loop stalled for {max_gap * 1000:.1f} ms"


@pytest.mark.asyncio
async def test_full_health_isolates_probe_exceptions():
    """An unexpected exception in one probe does not prevent other sections from reporting."""
    from contextlib import ExitStack

    with ExitStack() as stack:
        stack.enter_context(patch("utils.storage.load_global_config", return_value={}))
        stack.enter_context(patch("routers.health.has_api_key", return_value=True))
        stack.enter_context(patch("routers.health._verify_api_key", side_effect=RuntimeError("boom api")))
        stack.enter_context(patch("routers.health._check_paths", side_effect=RuntimeError("boom paths")))
        stack.enter_context(patch("routers.health.shutil.disk_usage", return_value=MagicMock(free=10 ** 10)))
        stack.enter_context(patch("routers.health.sonarr_test", new_callable=AsyncMock))
        stack.enter_context(patch("routers.health.radarr_test", new_callable=AsyncMock))
        stack.enter_context(patch("services.background_worker.worker.running_task", MagicMock(done=lambda: False)))
        stack.enter_context(patch("utils.translation_queue.TranslationQueue.get_summary", return_value={}))

        res = await full_health()

    assert res["api_key"]["status"] == "fail"
    assert "boom api" in res["api_key"]["detail"]
    assert res["paths"]["status"] == "fail"
    assert "boom paths" in res["paths"]["detail"]
    assert res["worker"]["status"] == "pass"
    assert res["disk"]["status"] == "pass"
    assert res["overall"] == "fail"
