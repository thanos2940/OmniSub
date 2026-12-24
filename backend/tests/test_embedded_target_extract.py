"""Tests for extracting embedded target-language (Greek) tracks without AI translation."""

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.autopilot import media_inspect
from speed import stall_limit_ms


def _make_fake_greek_track(stream_index: int = 18):
    track = SimpleNamespace(
        stream_index=stream_index,
        language="ell",
        codec="subrip",
        is_supported_text=True,
        is_ass=False,
        to_dict=lambda: {"stream_index": stream_index, "codec": "subrip", "is_ass": False},
    )
    return track


@pytest.fixture(autouse=True)
def _clean_queue():
    """Keep the session-wide test queue DB clean before and after each test."""
    from utils.translation_queue import TranslationQueue

    def wipe():
        with TranslationQueue()._conn() as conn:
            conn.execute("DELETE FROM translation_queue")
            conn.commit()

    wipe()
    yield
    wipe()


def _setup_isolated_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Ensure predictable global config for embedded target extraction tests."""
    from utils import storage

    cfg = {
        "default_target_language": "Greek",
        "autopilot_count_embedded_greek": True,
        "autopilot_extract_embedded_target": True,
        "arr_source_language": "en",
        "arr_path_mappings": [],
    }
    monkeypatch.setattr(storage, "load_global_config", lambda: dict(cfg))
    return cfg


def test_extract_embedded_target_writes_utf8_srt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    video = tmp_path / "JoJo - S06E10.mkv"
    video.write_bytes(b"fake-mkv")

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        out_path = Path(cmd[-1])
        out_path.write_text("1\n00:00:01,000 --> 00:00:03,000\nΓεια σου κόσμε!\n", encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("shutil.which", lambda name: "ffmpeg" if name == "ffmpeg" else None)
    monkeypatch.setattr("subprocess.run", fake_run)

    outputs = media_inspect.extract_embedded_target(
        str(video),
        {"stream_index": 18, "codec": "subrip", "is_ass": False},
        target_code="el",
    )
    expected = tmp_path / "JoJo - S06E10.el.srt"
    assert outputs == [str(expected)]
    assert expected.is_file()
    assert "Γεια σου κόσμε!" in expected.read_text(encoding="utf-8-sig")


def test_enqueue_translation_does_not_probe_or_extract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """enqueue_translation must never run ffprobe, ffmpeg, Path.is_file, or find_language_sidecars."""
    from utils import storage
    from services import queue_service
    from utils.translation_queue import TranslationQueue

    _setup_isolated_storage(tmp_path, monkeypatch)
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)

    project = "EnqueueFastShow"
    episode = "S01E01"
    video = tmp_path / "media" / "EnqueueFastShow - S01E01.mkv"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"fake-mkv")

    storage.save_project_metadata(project, {"target_language": "Greek"})
    storage.save_episode_metadata(project, episode, {
        "arr_media_path": str(video),
        "arr_has_target": False,
    })

    def _boom(*args, **kwargs):
        raise AssertionError("enqueue_translation must not probe, scan sidecars, or invoke subprocesses")

    monkeypatch.setattr(media_inspect, "probe_tracks", _boom)
    monkeypatch.setattr(media_inspect, "find_language_sidecars", _boom)
    monkeypatch.setattr(media_inspect, "extract_embedded_target", _boom)
    monkeypatch.setattr("subprocess.run", _boom)

    item_id = queue_service.enqueue_translation(project, episode)
    assert isinstance(item_id, str) and len(item_id) > 0

    item = TranslationQueue().get_item(item_id)
    assert item is not None
    assert item["project_name"] == project
    assert item["episode_name"] == episode
    assert item["status"] == "pending"


@pytest.mark.asyncio
async def test_worker_extracts_embedded_target_via_to_thread_with_zero_ai_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """process_translation_item extracts embedded target off the event loop, records metadata, and skips AI."""
    from utils import storage
    from utils.jobs_manager import jobs
    from utils.translation_queue import TranslationQueue
    from services import queue_service
    from services.worker import translation_item_worker as worker_mod

    _setup_isolated_storage(tmp_path, monkeypatch)
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)

    project = "WorkerEmbedShow"
    episode = "S01E02"
    video = tmp_path / "media" / "WorkerEmbedShow - S01E02.mkv"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"fake-mkv")

    storage.save_project_metadata(project, {"target_language": "Greek"})
    storage.save_episode_metadata(project, episode, {
        "arr_media_path": str(video),
        "arr_has_target": False,
        "arr_sub_fingerprint": "fp-abc123",
    })

    track = _make_fake_greek_track(stream_index=7)
    monkeypatch.setattr("integrations.embedded_subs.resolve_tools", lambda cfg: SimpleNamespace(ffprobe="ffprobe", ffmpeg="ffmpeg"))
    monkeypatch.setattr("integrations.embedded_subs.select_track", lambda tracks, code, kw: track)
    monkeypatch.setattr("shutil.which", lambda name: name if name in ("ffmpeg", "ffprobe") else None)

    helper_threads = []
    orig_probe = media_inspect.probe_tracks

    def fake_probe(path, tools):
        helper_threads.append(threading.current_thread())
        return [track]

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        out_path = Path(cmd[-1])
        out_path.write_text("1\n00:00:01,000 --> 00:00:02,000\nΚαλημέρα!\n", encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr(media_inspect, "probe_tracks", fake_probe)
    monkeypatch.setattr("subprocess.run", fake_run)

    ai_called = False

    async def _fail_ai(*args, **kwargs):
        nonlocal ai_called
        ai_called = True
        raise AssertionError("AI translation should not be invoked when embedded target is extracted")

    monkeypatch.setattr(worker_mod, "_translate_episode_atomic", _fail_ai)
    monkeypatch.setattr(worker_mod, "create_translation_pipeline", _fail_ai)

    to_thread_calls = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        to_thread_calls.append(getattr(func, "__name__", str(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(worker_mod.asyncio, "to_thread", spy_to_thread)

    item_id = queue_service.enqueue_translation(project, episode)
    q = TranslationQueue()
    item = q.get_item(item_id)
    main_thread = threading.current_thread()

    await worker_mod.process_translation_item(q, item, global_config=storage.load_global_config())

    expected_srt = video.parent / "WorkerEmbedShow - S01E02.el.srt"
    assert expected_srt.is_file()
    assert "Καλημέρα!" in expected_srt.read_text(encoding="utf-8-sig")
    assert not ai_called
    assert "try_extract_embedded_target_for_episode" in to_thread_calls
    assert helper_threads and helper_threads[0] is not main_thread

    updated_meta = storage.load_episode_metadata(project, episode)
    assert updated_meta["arr_has_target"] is True
    assert updated_meta["arr_target_path"] == str(expected_srt)
    assert updated_meta["arr_translated_from_fingerprint"] == "fp-abc123"

    updated_item = q.get_item(item_id)
    assert updated_item["status"] == "completed"
    job = jobs.get(f"bg_{item_id}")
    assert job is not None
    assert job.status == "completed"
    assert job.progress == 100.0


def test_agent_workspace_extracts_embedded_target_and_advances_to_next_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """WorkspacesMixin._build_workspace extracts embedded target, completes item, and advances to next pending item."""
    from utils import storage
    from utils.translation_queue import TranslationQueue
    from services import queue_service
    from services.agent_task_service import AgentTaskService

    _setup_isolated_storage(tmp_path, monkeypatch)
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)

    project = "AgentEmbedShow"
    ep1 = "S01E01"
    ep2 = "S01E02"
    video1 = tmp_path / "media" / "AgentEmbedShow - S01E01.mkv"
    video2 = tmp_path / "media" / "AgentEmbedShow - S01E02.mkv"
    video1.parent.mkdir(parents=True, exist_ok=True)
    video1.write_bytes(b"fake-mkv-1")
    video2.write_bytes(b"fake-mkv-2")

    storage.save_project_metadata(project, {"target_language": "Greek"})
    storage.save_episode_metadata(project, ep1, {
        "arr_media_path": str(video1),
        "arr_has_target": False,
    })
    storage.save_episode(project, ep1, [
        {"index": 1, "start": "00:00:01,000", "end": "00:00:02,000", "original": "Hello one", "translated": ""},
    ])
    storage.save_episode_metadata(project, ep2, {
        "arr_media_path": str(video2),
        "arr_has_target": False,
    })
    storage.save_episode(project, ep2, [
        {"index": 1, "start": "00:00:01,000", "end": "00:00:02,000", "original": "Hello two", "translated": ""},
    ])

    track = _make_fake_greek_track(stream_index=5)
    monkeypatch.setattr("integrations.embedded_subs.resolve_tools", lambda cfg: SimpleNamespace(ffprobe="ffprobe", ffmpeg="ffmpeg"))
    monkeypatch.setattr("integrations.embedded_subs.select_track", lambda tracks, code, kw: track if tracks else None)
    monkeypatch.setattr("shutil.which", lambda name: name if name in ("ffmpeg", "ffprobe") else None)
    monkeypatch.setattr(
        media_inspect,
        "probe_tracks",
        lambda path, tools: [track] if Path(path).name == video1.name else [],
    )

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        out_path = Path(cmd[-1])
        out_path.write_text("1\n00:00:01,000 --> 00:00:02,000\nΓεια ένα!\n", encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    id1 = queue_service.enqueue_translation(project, ep1)
    id2 = queue_service.enqueue_translation(project, ep2)

    tasks_dir = tmp_path / "agent_tasks"
    svc = AgentTaskService(tasks_dir=tasks_dir)
    monkeypatch.setattr(svc, "_broadcast", lambda *a, **k: None)

    res = svc.prepare_task_workspace()

    # Ep1 was extracted and finalized without creating a workspace; Ep2 was claimed.
    assert res["status"] == "claimed"
    assert res["episode_name"] == ep2
    assert res["queue_id"] == id2
    assert len(res.get("finalized_without_work") or []) == 1
    assert res["finalized_without_work"][0]["episode_name"] == ep1
    assert res["finalized_without_work"][0]["status"] == "nothing_to_translate"

    expected_srt1 = video1.parent / "AgentEmbedShow - S01E01.el.srt"
    assert expected_srt1.is_file()
    assert "Γεια ένα!" in expected_srt1.read_text(encoding="utf-8-sig")

    q = TranslationQueue()
    assert q.get_item(id1)["status"] == "completed"
    assert q.get_item(id2)["status"] == "running"

    ep1_meta = storage.load_episode_metadata(project, ep1)
    assert ep1_meta["arr_has_target"] is True
    assert ep1_meta["arr_target_path"] == str(expected_srt1)

    # Only one workspace directory exists (for ep2, not ep1).
    created_dirs = [p for p in tasks_dir.iterdir() if p.is_dir()]
    assert len(created_dirs) == 1
    assert ep2 in created_dirs[0].name


@pytest.mark.parametrize(
    "bypass_options",
    [
        {"force": True},
        {"mode": "full"},
        {"translation_type": "full"},
        {"translation_type": "original"},
        {"translation_type": "comparison"},
    ],
)
@pytest.mark.asyncio
async def test_bypass_rules_skip_embedded_extraction_in_helper_worker_and_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bypass_options: dict
):
    """force=True, mode='full', and translation_type in ('full', 'original', 'comparison') bypass embedded extraction."""
    from utils import storage
    from utils.translation_queue import TranslationQueue
    from services import queue_service
    from services.worker import translation_item_worker as worker_mod
    from services.agent_task_service import AgentTaskService

    _setup_isolated_storage(tmp_path, monkeypatch)
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)

    project = "BypassShow"
    episode = "S01E03"
    video = tmp_path / "media" / "BypassShow - S01E03.mkv"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"fake-mkv")

    storage.save_project_metadata(project, {"target_language": "Greek"})
    storage.save_episode_metadata(project, episode, {
        "arr_media_path": str(video),
        "arr_has_target": False,
        "has_source_sub": True,
        "line_count": 1,
    })
    storage.save_episode(project, episode, [
        {"index": 1, "start": "00:00:01,000", "end": "00:00:02,000", "original": "Bypass line", "translated": ""},
    ])

    def _must_not_probe(*args, **kwargs):
        raise AssertionError(f"Embedded target probe must be bypassed for options={bypass_options}")

    monkeypatch.setattr(media_inspect, "probe_tracks", _must_not_probe)
    monkeypatch.setattr(media_inspect, "extract_embedded_target", _must_not_probe)

    assert media_inspect.should_bypass_embedded_target(bypass_options) is True
    assert media_inspect.try_extract_embedded_target_for_episode(
        project, episode, options=bypass_options
    ) is None

    # 1. Worker proceeds past embedded check to translation / comparison handler.
    reached_translation = []
    if bypass_options.get("translation_type") == "comparison":
        import services.translation.batch_runner as batch_runner_mod

        async def fake_compare(**kwargs):
            reached_translation.append("comparison")

        monkeypatch.setattr(batch_runner_mod, "_process_retranslation_for_comparison", fake_compare)
    else:
        class _StopAtPipeline(RuntimeError):
            pass

        def fake_pipeline(*args, **kwargs):
            reached_translation.append("ai_pipeline")
            raise _StopAtPipeline("reached AI pipeline")

        monkeypatch.setattr(worker_mod, "create_translation_pipeline", fake_pipeline)

    item_id = queue_service.enqueue_translation(project, episode, options=dict(bypass_options))
    q = TranslationQueue()
    item = q.get_item(item_id)
    try:
        await worker_mod.process_translation_item(q, item, global_config=storage.load_global_config())
    except Exception:
        pass
    assert reached_translation, f"Worker did not proceed to translation for {bypass_options}"

    # 2. Agent workspace builder also bypasses embedded extraction and builds a workspace.
    q2_id = queue_service.enqueue_translation(project, episode, options=dict(bypass_options))
    svc = AgentTaskService(tasks_dir=tmp_path / "agent_tasks_bypass")
    monkeypatch.setattr(svc, "_broadcast", lambda *a, **k: None)
    agent_res = svc.prepare_task_workspace(queue_item_id=q2_id)
    assert agent_res["status"] == "claimed"


def test_config_flags_and_error_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Config flags disable extraction, and probe/extract errors return None without raising."""
    from utils import storage

    _setup_isolated_storage(tmp_path, monkeypatch)
    project = "FlagShow"
    episode = "S01E01"
    video = tmp_path / "media" / "FlagShow - S01E01.mkv"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"fake-mkv")

    storage.save_project_metadata(project, {"target_language": "Greek"})
    storage.save_episode_metadata(project, episode, {
        "arr_media_path": str(video),
        "arr_has_target": False,
    })

    probe_calls = []

    def failing_probe(*args, **kwargs):
        probe_calls.append(1)
        raise RuntimeError("ffprobe timed out on NAS")

    monkeypatch.setattr("integrations.embedded_subs.resolve_tools", lambda cfg: SimpleNamespace(ffprobe="ffprobe", ffmpeg="ffmpeg"))
    monkeypatch.setattr(media_inspect, "probe_tracks", failing_probe)

    # Disabled via autopilot_count_embedded_greek
    assert media_inspect.try_extract_embedded_target_for_episode(
        project,
        episode,
        global_config={"autopilot_count_embedded_greek": False, "autopilot_extract_embedded_target": True},
    ) is None
    assert not probe_calls

    # Disabled via autopilot_extract_embedded_target
    assert media_inspect.try_extract_embedded_target_for_episode(
        project,
        episode,
        global_config={"autopilot_count_embedded_greek": True, "autopilot_extract_embedded_target": False},
    ) is None
    assert not probe_calls

    # Enabled, but probe raises -> returns None cleanly so caller falls through to AI translation
    assert media_inspect.try_extract_embedded_target_for_episode(
        project,
        episode,
        global_config={"autopilot_count_embedded_greek": True, "autopilot_extract_embedded_target": True},
    ) is None
    assert len(probe_calls) == 1


@pytest.mark.asyncio
@pytest.mark.timing
async def test_batch_translate_24_episodes_does_not_stall_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """24-episode batch_translate holds locks briefly, keeps event-loop lag low, and does not block health checks."""
    from fastapi import BackgroundTasks
    from utils import storage
    from services import queue_service
    from routers import pipeline as pipeline_router
    from routers.schemas import BatchTranslateRequest

    _setup_isolated_storage(tmp_path, monkeypatch)
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)
    monkeypatch.setattr(pipeline_router, "validate_api_key", lambda: None)

    project = "Bench24Show"
    storage.save_project_metadata(project, {"target_language": "Greek"})
    episodes = [f"S01E{i:02d}" for i in range(1, 25)]
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    for ep in episodes:
        mkv = media_dir / f"{project} - {ep}.mkv"
        mkv.write_bytes(b"fake-mkv")
        storage.save_episode_metadata(project, ep, {
            "arr_media_path": str(mkv),
            "arr_has_target": False,
        })

    def _boom(*args, **kwargs):
        raise AssertionError("batch_translate must not invoke probe/extract subprocesses on enqueue")

    monkeypatch.setattr(media_inspect, "probe_tracks", _boom)
    monkeypatch.setattr(media_inspect, "extract_embedded_target", _boom)

    # Measure event-loop lag concurrently while batch_translate runs
    max_lag_ms = 0.0
    stop_monitor = asyncio.Event()

    async def _lag_monitor():
        nonlocal max_lag_ms
        interval = 0.005
        while not stop_monitor.is_set():
            t0 = time.perf_counter()
            await asyncio.sleep(interval)
            lag_ms = max(0.0, (time.perf_counter() - t0 - interval) * 1000.0)
            if lag_ms > max_lag_ms:
                max_lag_ms = lag_ms

    async def _concurrent_health():
        await asyncio.sleep(0)
        return {"status": "ok"}

    monitor_task = asyncio.create_task(_lag_monitor())
    try:
        req = BatchTranslateRequest(episode_names=episodes, model="gemini-2.5-flash")
        bg = BackgroundTasks()
        t_start = time.perf_counter()
        resp, health = await asyncio.gather(
            pipeline_router.batch_translate(project, bg, req),
            _concurrent_health(),
        )
        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
    finally:
        stop_monitor.set()
        await monitor_task

    assert health == {"status": "ok"}
    assert len(resp["item_ids"]) == 24
    assert all(isinstance(iid, str) and len(iid) > 0 for iid in resp["item_ids"])
    assert elapsed_ms < 500.0, f"24-episode batch_translate took {elapsed_ms:.1f}ms"
    assert max_lag_ms < stall_limit_ms(50.0), f"Max event-loop lag was {max_lag_ms:.1f}ms"


_HEADER_ONLY_ASS = (
    "[Script Info]\n"
    "ScriptType: v4.00+\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize\n"
    "Style: Default,Arial,20\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
)

_COMPLEX_ASS = (
    "[Script Info]\n"
    "ScriptType: v4.00+\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize\n"
    "Style: Default,Arial,20\n"
    "Style: Sign,Arial,24\n"
    "Style: OP-Romaji,Arial,18\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,Γεια σου κόσμε!\n"
    "Dialogue: 1,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\bord2}Γεια σου κόσμε!\n"
    "Dialogue: 0,0:00:04.00,0:00:06.00,Sign,,0,0,0,,{\\pos(320,100)}TOKYO STATION\n"
    "Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,{\\pos(320,100)}TOKYO STATION\n"
    "Dialogue: 0,0:00:07.00,0:00:09.00,OP-Romaji,,0,0,0,,{\\k20}Wa{\\k20}ta{\\k20}shi\n"
    "Dialogue: 0,0:00:07.00,0:00:09.00,Default,,0,0,0,fx,Watashi\n"
    "Dialogue: 0,0:00:10.00,0:00:12.50,Default,,0,0,0,,{\\i1}Καλημέρα{\\i0}\\Nφίλε μου\n"
)

_SIGNS_ONLY_ASS = (
    "[Script Info]\n"
    "ScriptType: v4.00+\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize\n"
    "Style: Sign,Arial,24\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:04.00,0:00:06.00,Sign,,0,0,0,,{\\pos(320,100)}TOKYO STATION\n"
)


def _make_custom_ffmpeg_dir(tmp_path: Path):
    bin_dir = tmp_path / "custom_ffmpeg"
    bin_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_bin = bin_dir / "ffmpeg"
    ffprobe_bin = bin_dir / "ffprobe"
    ffmpeg_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    ffprobe_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    return ffmpeg_bin, ffprobe_bin


def test_extract_embedded_target_resolves_custom_ffmpeg_outside_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from integrations.embedded_subs import EmbeddedTools
    from utils import storage

    ffmpeg_bin, ffprobe_bin = _make_custom_ffmpeg_dir(tmp_path)
    monkeypatch.setattr("shutil.which", lambda _name: None)

    seen_cmds = []

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        seen_cmds.append(cmd)
        Path(cmd[-1]).write_text("1\n00:00:01,000 --> 00:00:03,000\nΓεια σου!\n", encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    # 1. Explicit pre-resolved tools
    v1 = tmp_path / "Show.S01E01.mkv"
    v1.write_bytes(b"fake")
    out1 = media_inspect.extract_embedded_target(
        str(v1),
        {"stream_index": 2, "codec": "subrip", "is_ass": False},
        target_code="el",
        tools=EmbeddedTools(ffmpeg=str(ffmpeg_bin), ffprobe=str(ffprobe_bin)),
    )
    assert out1 == [str(tmp_path / "Show.S01E01.el.srt")]
    assert seen_cmds[-1][0] == str(ffmpeg_bin)

    # 2. Explicit config dict with ffmpeg_path
    v2 = tmp_path / "Show.S01E02.mkv"
    v2.write_bytes(b"fake")
    out2 = media_inspect.extract_embedded_target(
        str(v2),
        {"stream_index": 2, "codec": "subrip", "is_ass": False},
        target_code="el",
        config={"ffmpeg_path": str(ffmpeg_bin)},
    )
    assert out2 == [str(tmp_path / "Show.S01E02.el.srt")]
    assert seen_cmds[-1][0] == str(ffmpeg_bin)

    # 3. Global config fallback when neither tools nor config is passed
    storage.save_global_config({"ffmpeg_path": str(ffmpeg_bin)})
    v3 = tmp_path / "Show.S01E03.mkv"
    v3.write_bytes(b"fake")
    out3 = media_inspect.extract_embedded_target(
        str(v3),
        {"stream_index": 2, "codec": "subrip", "is_ass": False},
        target_code="el",
    )
    assert out3 == [str(tmp_path / "Show.S01E03.el.srt")]
    assert seen_cmds[-1][0] == str(ffmpeg_bin)


def test_extract_embedded_target_repairs_utf8_cp1253_mojibake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from integrations.embedded_subs import EmbeddedTools
    from utils import text_repair

    clean_srt = (
        "1\n00:00:01,000 --> 00:00:03,000\nΓεια σου κόσμε! Καλημέρα σας.\n\n"
        "2\n00:00:04,000 --> 00:00:06,000\nΔεν ξέρω τι να σου πω, φίλε μου.\n"
    )
    mojibake_utf8 = clean_srt.encode("cp1253").decode("cp1252", errors="replace").encode("utf-8")

    video = tmp_path / "Mojibake.S01E01.mkv"
    video.write_bytes(b"fake")

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        Path(cmd[-1]).write_bytes(mojibake_utf8)
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    outputs = media_inspect.extract_embedded_target(
        str(video),
        {"stream_index": 3, "codec": "subrip", "is_ass": False},
        target_code="el",
        tools=EmbeddedTools(ffmpeg="ffmpeg", ffprobe="ffprobe"),
    )
    expected = tmp_path / "Mojibake.S01E01.el.srt"
    assert outputs == [str(expected)]
    written = expected.read_text(encoding="utf-8-sig")
    assert written == text_repair.decode_subtitle_bytes(mojibake_utf8)
    assert "Γεια σου κόσμε!" in written
    assert "Ãåéá" not in written


@pytest.mark.parametrize(
    "codec,is_ass,payload,ext",
    [
        ("ass", True, _HEADER_ONLY_ASS, ".ass"),
        ("subrip", False, "Not a valid srt\nNo timecodes at all\n", ".srt"),
        ("subrip", False, "", ".srt"),
    ],
)
def test_extract_embedded_target_rejects_unusable_tracks_and_cleans_temps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codec: str, is_ass: bool, payload: str, ext: str
):
    from integrations.embedded_subs import EmbeddedTools

    video = tmp_path / "EmptyTrack.S01E01.mkv"
    video.write_bytes(b"fake")

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        Path(cmd[-1]).write_text(payload, encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    status = {}
    outputs = media_inspect.extract_embedded_target(
        str(video),
        {"stream_index": 4, "codec": codec, "is_ass": is_ass},
        target_code="el",
        tools=EmbeddedTools(ffmpeg="ffmpeg", ffprobe="ffprobe"),
        status=status,
    )
    assert outputs == []
    assert status.get("reason") == "unusable"
    assert not (tmp_path / f"EmptyTrack.S01E01.el{ext}").exists()
    assert not (tmp_path / "EmptyTrack.S01E01.el.srt").exists()
    assert list(tmp_path.glob("*.omnisub-tmp-*")) == []


def test_extract_embedded_target_guards_existing_file_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from integrations.embedded_subs import EmbeddedTools

    tools = EmbeddedTools(ffmpeg="ffmpeg", ffprobe="ffprobe")

    # 1. Pre-existing header-only ASS is NOT returned when extraction also yields unusable output
    video_bad = tmp_path / "StaleHeader.S01E01.mkv"
    video_bad.write_bytes(b"fake")
    stale_ass = tmp_path / "StaleHeader.S01E01.el.ass"
    stale_ass.write_text(_HEADER_ONLY_ASS, encoding="utf-8-sig")

    def fake_run_header_only(cmd, capture_output=True, timeout=90, check=False):
        Path(cmd[-1]).write_text(_HEADER_ONLY_ASS, encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run_header_only)
    assert (
        media_inspect.extract_embedded_target(
            str(video_bad),
            {"stream_index": 2, "codec": "ass", "is_ass": True},
            target_code="el",
            tools=tools,
        )
        == []
    )

    # 2. Pre-existing VALID sidecar is preserved without invoking ffmpeg
    video_ok = tmp_path / "AlreadyValid.S01E01.mkv"
    video_ok.write_bytes(b"fake")
    valid_srt = tmp_path / "AlreadyValid.S01E01.el.srt"
    original_content = "1\n00:00:01,000 --> 00:00:03,000\nΥπάρχων υπότιτλος.\n"
    valid_srt.write_text(original_content, encoding="utf-8-sig")

    called = False

    def fail_if_called(*_a, **_k):
        nonlocal called
        called = True
        raise AssertionError("ffmpeg should not run when a valid sidecar already exists")

    monkeypatch.setattr("subprocess.run", fail_if_called)
    outputs = media_inspect.extract_embedded_target(
        str(video_ok),
        {"stream_index": 2, "codec": "subrip", "is_ass": False},
        target_code="el",
        tools=tools,
    )
    assert outputs == [str(valid_srt)]
    assert not called
    assert valid_srt.read_text(encoding="utf-8-sig") == original_content


def test_extract_embedded_target_ass_companion_exports_deduplicated_dialogue_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from integrations.embedded_subs import EmbeddedTools

    video = tmp_path / "Anime.S01E01.mkv"
    video.write_bytes(b"fake")

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        Path(cmd[-1]).write_text(_COMPLEX_ASS, encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    outputs = media_inspect.extract_embedded_target(
        str(video),
        {"stream_index": 5, "codec": "ass", "is_ass": True},
        target_code="el",
        tools=EmbeddedTools(ffmpeg="ffmpeg", ffprobe="ffprobe"),
    )
    out_ass = tmp_path / "Anime.S01E01.el.ass"
    out_srt = tmp_path / "Anime.S01E01.el.srt"
    assert outputs == [str(out_ass), str(out_srt)]
    assert out_ass.is_file()
    assert out_srt.is_file()

    srt_text = out_srt.read_text(encoding="utf-8-sig")
    assert "TOKYO STATION" not in srt_text
    assert "Watashi" not in srt_text
    assert "{\\" not in srt_text
    assert srt_text.count("Γεια σου κόσμε!") == 1
    assert "Καλημέρα\nφίλε μου" in srt_text
    assert "1\n00:00:01,000 --> 00:00:03,000\nΓεια σου κόσμε!" in srt_text
    assert "2\n00:00:10,000 --> 00:00:12,500\nΚαλημέρα\nφίλε μου" in srt_text
    assert "3\n" not in srt_text


def test_extract_embedded_target_ass_signs_only_keeps_ass_and_skips_empty_srt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from integrations.embedded_subs import EmbeddedTools

    video = tmp_path / "SignsOnly.S01E01.mkv"
    video.write_bytes(b"fake")

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        Path(cmd[-1]).write_text(_SIGNS_ONLY_ASS, encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    outputs = media_inspect.extract_embedded_target(
        str(video),
        {"stream_index": 5, "codec": "ass", "is_ass": True},
        target_code="el",
        tools=EmbeddedTools(ffmpeg="ffmpeg", ffprobe="ffprobe"),
    )
    out_ass = tmp_path / "SignsOnly.S01E01.el.ass"
    out_srt = tmp_path / "SignsOnly.S01E01.el.srt"
    assert outputs == [str(out_ass)]
    assert out_ass.is_file()
    assert not out_srt.exists()


@pytest.mark.asyncio
async def test_autopilot_pipeline_falls_through_when_embedded_target_is_unusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from datetime import datetime, timedelta, timezone
    from integrations import embedded_subs
    from integrations.media_sync_engine import MediaSyncEngine
    from integrations.path_resolver import PathResolver
    from integrations.sonarr import SonarrConfig
    from services import queue_service
    from services.autopilot.pipeline import AutopilotPipeline
    from services.autopilot.store import AutopilotStore
    from utils import storage
    from utils.translation_queue import TranslationQueue

    ffmpeg_bin, _ = _make_custom_ffmpeg_dir(tmp_path)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr("services.autopilot.pipeline.MIN_MEDIA_AGE_SECONDS", 0)
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)
    monkeypatch.setattr("utils.media_probe_cache.get", lambda *a, **k: None)
    monkeypatch.setattr("utils.media_probe_cache.put", lambda *a, **k: None)

    media_dir = tmp_path / "tv" / "Season 01"
    media_dir.mkdir(parents=True)
    video = media_dir / "Show.S01E01.mkv"
    video.write_bytes(b"\x1aE\xdf\xa3")

    storage.save_global_config(
        {
            "ffmpeg_path": str(ffmpeg_bin),
            "embedded_extraction_enabled": True,
            "default_target_language": "Greek",
            "arr_source_language": "en",
            "autopilot_count_embedded_greek": True,
            "autopilot_extract_embedded_target": True,
        }
    )

    tracks = [
        embedded_subs.SubtitleTrack(index=2, codec="ass", language="gre", frames=10),
        embedded_subs.SubtitleTrack(index=3, codec="ass", language="eng", frames=400),
    ]
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *_a, **_k: list(tracks))

    seen_cmds = []

    def fake_run(cmd, capture_output=True, timeout=90, check=False):
        seen_cmds.append(cmd)
        Path(cmd[-1]).write_text(_HEADER_ONLY_ASS, encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setattr("subprocess.run", fake_run)

    with TranslationQueue()._conn() as conn:
        conn.execute("DELETE FROM translation_queue")
        conn.commit()

    store = AutopilotStore(tmp_path / "ap.db")

    def engine_factory():
        return MediaSyncEngine(
            sonarr_config=SonarrConfig(base_url="http://sonarr", api_key="k", enabled=True),
            radarr_config=None,
            resolver=PathResolver(),
            source_lang_code="en",
            target_lang_code="el",
            target_language="Greek",
            embedded_extraction=True,
        )

    pipeline = AutopilotPipeline(
        store,
        engine_factory=engine_factory,
        media_info=lambda _item: {
            "title": "Show",
            "original_language": "English",
            "tags": [],
            "monitored": True,
            "series_type": "standard",
        },
    )
    item, _ = store.upsert_detection(
        source="sonarr",
        kind="episode",
        arr_item_id=101,
        arr_parent_id=7,
        arr_file_id=201,
        media_path=str(video),
        project_name="Show",
        episode_name="S01E01",
        title="Show",
        season=1,
        episode=1,
        detected_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        grace_seconds=300,
    )

    done = await pipeline.process_item(item)
    assert seen_cmds and seen_cmds[0][0] == str(ffmpeg_bin)
    assert done["state"] == "extracting"
    assert done["state"] != "has_greek"
    assert not (media_dir / "Show.S01E01.el.ass").exists()
    assert not (media_dir / "Show.S01E01.el.srt").exists()
