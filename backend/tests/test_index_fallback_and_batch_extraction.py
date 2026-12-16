"""Tests for surgical index fallback guards, event-loop offloading, batch extraction
sidecar reuse / directory index caching, covering SQLite indexes, and deletion ordering."""

import asyncio
import sqlite3
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from integrations import embedded_subs
from integrations.embedded_subs import SubtitleTrack
from integrations.subtitle_scanner import SubtitleScannerService
from routers import embedded as embedded_router
from routers import episodes as episodes_router
from routers import queue as queue_router
from routers import review as review_router
from services import embedded_extractor, queue_service
from utils import metadata_index, storage
from utils.jobs_manager import create_job, jobs


SAMPLE_ASS = (
    "[Script Info]\n"
    "Title: Test\n"
    "ScriptType: v4.00+\n"
    "PlayResX: 1920\n"
    "PlayResY: 1080\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
    "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
    "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
    "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,"
    "100,0,0,1,2,2,2,10,10,10,1\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello World\n"
)

SAMPLE_SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello World\n"


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    db_file = tmp_path / "test_index.db"
    monkeypatch.setattr(storage, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(metadata_index, "DB_FILE", db_file)
    metadata_index._init()
    return tmp_path, projects_dir, db_file


# ---------------------------------------------------------------------------
# 1 & 2. Queue enqueue: populated empty index guard + fallback + asyncio.to_thread
# ---------------------------------------------------------------------------

def test_enqueue_missing_for_project_skips_disk_walk_when_populated_index_is_empty(isolated_env, monkeypatch):
    proj = "CompletedShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    storage.save_episode(
        proj,
        "S01E01",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": "Γεια"}],
        {"translated": True, "arr_has_target": True},
    )
    storage.save_original_subtitle(proj, "S01E01", SAMPLE_SRT, filename="S01E01.en.srt")

    assert metadata_index.is_populated() is True
    assert metadata_index.list_untranslated(proj) == []

    list_eps_mock = MagicMock(side_effect=AssertionError("storage.list_episodes must not be called"))
    monkeypatch.setattr(storage, "list_episodes", list_eps_mock)

    result = queue_service.enqueue_missing_for_project(proj)
    assert result == []
    assert not list_eps_mock.called


def test_enqueue_missing_for_project_falls_back_when_unpopulated_or_error(isolated_env, monkeypatch):
    proj = "FallbackShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    storage.save_episode(
        proj,
        "S01E01",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}],
        {"translated": False, "arr_has_target": False},
    )
    storage.save_original_subtitle(proj, "S01E01", SAMPLE_SRT, filename="S01E01.en.srt")

    enqueued = []
    monkeypatch.setattr(queue_service, "enqueue_translation", lambda p, e, pr, opts: enqueued.append(e) or f"id-{e}")

    # Case A: index not populated -> falls back to disk scan
    monkeypatch.setattr(metadata_index, "is_populated", lambda: False)
    res = queue_service.enqueue_missing_for_project(proj)
    assert res == ["id-S01E01"]
    assert enqueued == ["S01E01"]

    # Case B: index raises -> falls back to disk scan
    enqueued.clear()
    monkeypatch.setattr(metadata_index, "is_populated", lambda: True)
    monkeypatch.setattr(metadata_index, "list_untranslated", MagicMock(side_effect=RuntimeError("db locked")))
    res = queue_service.enqueue_missing_for_project(proj)
    assert res == ["id-S01E01"]
    assert enqueued == ["S01E01"]


@pytest.mark.asyncio
async def test_queue_enqueue_endpoint_runs_enqueue_missing_off_event_loop(monkeypatch):
    main_thread_id = threading.get_ident()
    observed_threads = []

    def fake_enqueue_missing(project_name, priority):
        observed_threads.append(threading.get_ident())
        return ["item-1"]

    monkeypatch.setattr(queue_service, "enqueue_missing_for_project", fake_enqueue_missing)

    req = queue_router.EnqueueRequest(project="SomeProject", episodes=None)
    resp = await queue_router.enqueue_episodes(req)
    assert resp == {"status": "success", "enqueued_count": 1, "item_ids": ["item-1"]}
    assert len(observed_threads) == 1
    assert observed_threads[0] != main_thread_id


# ---------------------------------------------------------------------------
# 3. Review resolve-all: populated empty index guard + fallback + worker thread
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_resolve_all_review_items_skips_disk_walk_when_clean_and_populated(isolated_env, monkeypatch):
    proj = "CleanShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    storage.save_episode(
        proj,
        "S01E01",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": "Γεια"}],
        {"translated": True},
    )

    assert metadata_index.is_populated() is True
    assert metadata_index.list_with_review(proj) == []

    main_thread_id = threading.get_ident()
    index_threads = []
    orig_list_with_review = metadata_index.list_with_review

    def tracked_list_with_review(project=None):
        index_threads.append(threading.get_ident())
        return orig_list_with_review(project)

    monkeypatch.setattr(metadata_index, "list_with_review", tracked_list_with_review)
    list_eps_mock = MagicMock(side_effect=AssertionError("storage.list_episodes must not be called"))
    monkeypatch.setattr(storage, "list_episodes", list_eps_mock)

    res = await review_router.resolve_all_review_items(proj)
    assert res == {"status": "resolved", "count": 0, "delivered_episodes": []}
    assert not list_eps_mock.called
    assert index_threads and index_threads[0] != main_thread_id


@pytest.mark.asyncio
async def test_resolve_all_review_items_falls_back_when_unpopulated_or_error(isolated_env, monkeypatch):
    proj = "ReviewFallback"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    monkeypatch.setattr("services.translation.export_formatter.auto_export_translated_subtitle", lambda *a, **k: None)

    # Case A: unpopulated index
    storage.save_episode(
        proj,
        "S01E01",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": "Γεια", "needs_review": True}],
        {"translated": True},
    )
    monkeypatch.setattr(metadata_index, "list_with_review", lambda p=None: [])
    monkeypatch.setattr(metadata_index, "is_populated", lambda: False)

    res = await review_router.resolve_all_review_items(proj)
    assert res["count"] == 1

    # Case B: index raises exception
    storage.save_episode(
        proj,
        "S01E01",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": "Γεια", "needs_review": True}],
        {"translated": True},
    )
    monkeypatch.setattr(metadata_index, "list_with_review", MagicMock(side_effect=RuntimeError("boom")))
    res = await review_router.resolve_all_review_items(proj)
    assert res["count"] == 1


# ---------------------------------------------------------------------------
# 4. embedded_extractor: no missing method, dir_index cache, executor import
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_extract_embedded_for_episode_no_update_episode_metadata(isolated_env, monkeypatch):
    tmp_path, _, _ = isolated_env
    proj = "SingleExtract"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek", "series_type": "anime"})

    media_file = tmp_path / "SingleExtract.S01E01.mkv"
    media_file.write_bytes(b"video")
    storage.save_episode(proj, "S01E01", [], {"arr_media_path": str(media_file)})

    tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="Full", frames=10)]
    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: tracks)

    async def fake_extract(*a, **k):
        return SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)
    assert not hasattr(metadata_index, "update_episode_metadata")

    res = await embedded_extractor.extract_embedded_for_episode(proj, "S01E01", force=True)
    assert res["status"] == "success"
    assert res["line_count"] == 1


@pytest.mark.asyncio
async def test_auto_extract_caches_dir_index_and_offloads_import(isolated_env, monkeypatch):
    tmp_path, _, _ = isolated_env
    proj = "AutoDirCache"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})

    media_dir = tmp_path / "Season 01"
    media_dir.mkdir()
    for ep in ("S01E01", "S01E02"):
        mkv = media_dir / f"Show.{ep}.mkv"
        mkv.write_bytes(b"video")
        srt = media_dir / f"Show.{ep}.en.srt"
        srt.write_text(SAMPLE_SRT, encoding="utf-8")
        storage.save_episode(proj, ep, [], {"arr_media_path": str(mkv), "has_source_sub": False, "line_count": 0})

    scan_dir_calls = []
    scan_file_dir_indexes = []
    orig_scan_dir = SubtitleScannerService.scan_directory_index
    orig_scan_file = SubtitleScannerService.scan_media_file

    def tracked_scan_dir(self, dir_path, files=None):
        scan_dir_calls.append(dir_path)
        return orig_scan_dir(self, dir_path, files=files)

    def tracked_scan_file(self, media_path, dir_index=None, dir_files=None):
        scan_file_dir_indexes.append(dir_index)
        return orig_scan_file(self, media_path, dir_index=dir_index, dir_files=dir_files)

    monkeypatch.setattr(SubtitleScannerService, "scan_directory_index", tracked_scan_dir)
    monkeypatch.setattr(SubtitleScannerService, "scan_media_file", tracked_scan_file)

    main_thread_id = threading.get_ident()
    import_threads = []
    orig_import = embedded_extractor.import_and_clean_srt

    def tracked_import(*a, **k):
        import_threads.append(threading.get_ident())
        return orig_import(*a, **k)

    monkeypatch.setattr(embedded_extractor, "import_and_clean_srt", tracked_import)

    count = await embedded_extractor.auto_extract_embedded_subs_for_episodes(proj)
    assert count == 2
    assert len(scan_dir_calls) == 1
    assert len(scan_file_dir_indexes) == 2
    assert all(di is not None for di in scan_file_dir_indexes)
    assert len(import_threads) == 2
    assert all(tid != main_thread_id for tid in import_threads)


@pytest.mark.asyncio
@pytest.mark.parametrize("series_type,codec,ext,sample_content", [
    ("anime", "ass", "ass", SAMPLE_ASS),
    ("standard", "subrip", "srt", SAMPLE_SRT),
])
async def test_auto_extract_embedded_batch_reuses_dir_index_and_setup(
    isolated_env, monkeypatch, series_type, codec, ext, sample_content
):
    tmp_path, _, _ = isolated_env
    proj = f"BatchReuse_{series_type}"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek", "series_type": series_type})

    media_dir = tmp_path / "Season 01"
    media_dir.mkdir()
    ep_names = [f"S01E{i:02d}" for i in range(1, 5)]
    for ep in ep_names:
        mkv = media_dir / f"Show.{ep}.mkv"
        mkv.write_bytes(b"video")
        storage.save_episode(proj, ep, [], {"arr_media_path": str(mkv), "has_source_sub": False, "line_count": 0})

    tracks = [SubtitleTrack(index=2, codec=codec, language="eng", title="Full", frames=10)]
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: tracks)

    async def fake_extract(*a, **k):
        return sample_content

    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    # Track setup / cache / scan calls
    scan_dir_calls = []
    unindexed_scan_calls = []
    orig_scan_dir = SubtitleScannerService.scan_directory_index
    orig_scan_file = SubtitleScannerService.scan_media_file

    def tracked_scan_dir(self, dir_path, files=None):
        scan_dir_calls.append(dir_path)
        return orig_scan_dir(self, dir_path, files=files)

    def tracked_scan_file(self, media_path, dir_index=None, dir_files=None):
        if dir_index is None and dir_files is None:
            unindexed_scan_calls.append(media_path)
        return orig_scan_file(self, media_path, dir_index=dir_index, dir_files=dir_files)

    monkeypatch.setattr(SubtitleScannerService, "scan_directory_index", tracked_scan_dir)
    monkeypatch.setattr(SubtitleScannerService, "scan_media_file", tracked_scan_file)

    global_config_calls = 0
    orig_load_global = storage.load_global_config

    def tracked_load_global():
        nonlocal global_config_calls
        global_config_calls += 1
        return orig_load_global()

    proj_meta_calls = 0
    orig_load_proj = storage.load_project_metadata

    def tracked_load_proj(name):
        nonlocal proj_meta_calls
        proj_meta_calls += 1
        return orig_load_proj(name)

    resolve_tools_calls = 0

    def tracked_resolve_tools(*a, **k):
        nonlocal resolve_tools_calls
        resolve_tools_calls += 1
        return embedded_subs.EmbeddedTools("ffmpeg", "ffprobe")

    from integrations import path_resolver as pr_mod
    resolver_inits = 0
    orig_pr_init = pr_mod.PathResolver.__init__

    def tracked_pr_init(self, *a, **k):
        nonlocal resolver_inits
        resolver_inits += 1
        return orig_pr_init(self, *a, **k)

    invalidate_calls = 0
    orig_invalidate = storage._invalidate_episodes_list_cache

    def tracked_invalidate(name):
        nonlocal invalidate_calls
        invalidate_calls += 1
        return orig_invalidate(name)

    monkeypatch.setattr(storage, "load_global_config", tracked_load_global)
    monkeypatch.setattr(storage, "load_project_metadata", tracked_load_proj)
    monkeypatch.setattr(embedded_subs, "resolve_tools", tracked_resolve_tools)
    monkeypatch.setattr(pr_mod.PathResolver, "__init__", tracked_pr_init)
    monkeypatch.setattr(storage, "_invalidate_episodes_list_cache", tracked_invalidate)

    count = await embedded_extractor.auto_extract_embedded_subs_for_episodes(proj)
    assert count == len(ep_names)
    assert len(scan_dir_calls) == 1
    assert unindexed_scan_calls == []
    assert global_config_calls == 1
    assert proj_meta_calls == 1
    assert resolve_tools_calls == 1
    assert resolver_inits == 1
    assert invalidate_calls == 1
    for ep in ep_names:
        assert (media_dir / f"Show.{ep}.en.{ext}").exists()


@pytest.mark.asyncio
async def test_auto_extract_dual_format_migration_without_unindexed_scan(isolated_env, monkeypatch):
    tmp_path, _, _ = isolated_env
    proj = "DualFormatMigrate"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek", "series_type": "anime"})

    media_dir = tmp_path / "Season 01"
    media_dir.mkdir()
    mkv = media_dir / "Anime.S01E01.mkv"
    mkv.write_bytes(b"video")
    existing_srt = media_dir / "Anime.S01E01.en.srt"
    existing_srt.write_text(SAMPLE_SRT, encoding="utf-8")

    # Episode previously imported from .srt with existing translation
    storage.save_episode(
        proj,
        "S01E01",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hello World", "translated": "Γεια σου Κόσμε"}],
        {
            "arr_media_path": str(mkv),
            "arr_sub_path": str(existing_srt),
            "original_extension": ".srt",
            "original_format": "srt",
            "has_source_sub": True,
            "has_ass": False,
            "translated": True,
            "line_count": 1,
        },
    )

    tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="Full", frames=10)]
    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: tracks)

    async def fake_extract(*a, **k):
        return SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    unindexed_scan_calls = []
    orig_scan_file = SubtitleScannerService.scan_media_file

    def tracked_scan_file(self, media_path, dir_index=None, dir_files=None):
        if dir_index is None and dir_files is None:
            unindexed_scan_calls.append(media_path)
        return orig_scan_file(self, media_path, dir_index=dir_index, dir_files=dir_files)

    monkeypatch.setattr(SubtitleScannerService, "scan_media_file", tracked_scan_file)

    count = await embedded_extractor.auto_extract_embedded_subs_for_episodes(proj)
    assert count == 1
    assert unindexed_scan_calls == []
    # Existing .srt translation must be preserved under the dual-format sibling slot
    sibling_meta = storage.load_episode_metadata(proj, "S01E01 [srt]")
    assert sibling_meta is not None
    assert sibling_meta.get("arr_secondary_of") == "S01E01"
    assert sibling_meta.get("arr_source_format") == "srt"
    # Primary slot now holds the extracted .ass
    primary_meta = storage.load_episode_metadata(proj, "S01E01")
    assert primary_meta is not None
    assert primary_meta.get("arr_sub_path", "").endswith(".ass")


@pytest.mark.asyncio
async def test_auto_extract_missing_tools_resolves_once(isolated_env, monkeypatch):
    tmp_path, _, _ = isolated_env
    proj = "MissingToolsShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})

    media_dir = tmp_path / "Season 01"
    media_dir.mkdir()
    for ep in ("S01E01", "S01E02", "S01E03"):
        mkv = media_dir / f"Show.{ep}.mkv"
        mkv.write_bytes(b"video")
        storage.save_episode(proj, ep, [], {"arr_media_path": str(mkv), "has_source_sub": False, "line_count": 0})

    resolve_calls = 0

    def fake_resolve(*a, **k):
        nonlocal resolve_calls
        resolve_calls += 1
        return None

    monkeypatch.setattr(embedded_subs, "resolve_tools", fake_resolve)

    count = await embedded_extractor.auto_extract_embedded_subs_for_episodes(proj)
    assert count == 0
    assert resolve_calls == 1


@pytest.mark.asyncio
async def test_extract_embedded_ignores_mismatched_dir_cache_on_path_remap(isolated_env, monkeypatch):
    tmp_path, _, _ = isolated_env
    proj = "RemapShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})

    stale_dir = tmp_path / "remote_dir"
    stale_dir.mkdir()
    resolved_dir = tmp_path / "local_dir"
    resolved_dir.mkdir()

    stale_mkv = stale_dir / "Show.S01E01.mkv"
    resolved_mkv = resolved_dir / "Show.S01E01.mkv"
    resolved_mkv.write_bytes(b"video")
    # Existing target sub lives ONLY in the resolved directory
    target_srt = resolved_dir / "Show.S01E01.el.srt"
    target_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nΓεια\n", encoding="utf-8")

    storage.save_episode(proj, "S01E01", [], {"arr_media_path": str(stale_mkv), "has_source_sub": False, "line_count": 0})

    class FakeRemapResolver:
        def find_media_file(self, path, episode_name=None):
            return str(resolved_mkv)

        def resolve(self, path):
            return str(resolved_mkv)

    tracks = [SubtitleTrack(index=2, codec="subrip", language="eng", title="Full", frames=10)]
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: tracks)

    async def fake_extract(*a, **k):
        return SAMPLE_SRT

    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    scanner = SubtitleScannerService(source_lang_code="en", target_lang_code="el", include_ass=True)
    stale_files = [stale_mkv]
    stale_index = scanner.scan_directory_index(str(stale_dir), files=stale_files)

    res = await embedded_extractor.extract_embedded_for_episode(
        proj,
        "S01E01",
        path_resolver=FakeRemapResolver(),
        tools=embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"),
        scanner=scanner,
        dir_index=stale_index,
        dir_files=stale_files,
    )
    assert res["status"] == "success"
    ep_meta = storage.load_episode_metadata(proj, "S01E01")
    # Must have fallen back to scanning resolved_dir and detected the .el.srt target sub
    assert ep_meta["arr_has_target"] is True
    assert ep_meta["arr_target_path"] == str(target_srt)


@pytest.mark.asyncio
async def test_standalone_extract_embedded_loads_global_config_once(isolated_env, monkeypatch):
    tmp_path, _, _ = isolated_env
    proj = "StandaloneConfigOnce"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})

    mkv = tmp_path / "Standalone.S01E01.mkv"
    mkv.write_bytes(b"video")
    storage.save_episode(proj, "S01E01", [], {"arr_media_path": str(mkv)})

    tracks = [SubtitleTrack(index=2, codec="subrip", language="eng", title="Full", frames=10)]
    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: tracks)

    async def fake_extract(*a, **k):
        return SAMPLE_SRT

    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    global_config_calls = 0
    orig_load_global = storage.load_global_config

    def tracked_load_global():
        nonlocal global_config_calls
        global_config_calls += 1
        return orig_load_global()

    monkeypatch.setattr(storage, "load_global_config", tracked_load_global)

    res = await embedded_extractor.extract_embedded_for_episode(proj, "S01E01")
    assert res["status"] == "success"
    assert global_config_calls == 1


@pytest.mark.asyncio
async def test_standalone_extract_embedded_respects_get_tools_and_config_patch(isolated_env, monkeypatch):
    tmp_path, _, _ = isolated_env
    proj = "ToolsSeamShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})

    mkv = tmp_path / "Seam.S01E01.mkv"
    mkv.write_bytes(b"video")
    storage.save_episode(proj, "S01E01", [], {"arr_media_path": str(mkv)})

    # Simulate ffmpeg/ffprobe present on PATH (like ubuntu-latest CI)
    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    # Existing tests patch _get_tools_and_config to simulate missing tools
    monkeypatch.setattr(embedded_extractor, "_get_tools_and_config", lambda *a, **k: (None, {}))

    with pytest.raises(ValueError, match="ffmpeg / ffprobe not found"):
        await embedded_extractor.extract_embedded_for_episode(proj, "S01E01")


# ---------------------------------------------------------------------------
# 5. routers/embedded.py _extract_batch: sidecar reuse, dir_index, no backfill
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_batch_extract_reuses_sidecar_caches_dir_index_and_skips_backfill(isolated_env, monkeypatch):
    tmp_path, _, _ = isolated_env
    proj = "BatchShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek", "series_type": "anime"})

    media_dir = tmp_path / "Season 01"
    media_dir.mkdir()
    mkv1 = media_dir / "BatchShow.S01E01.mkv"
    mkv2 = media_dir / "BatchShow.S01E02.mkv"
    mkv1.write_bytes(b"video1")
    mkv2.write_bytes(b"video2")

    # Pre-create a valid sidecar for S01E01 so force=False should reuse it.
    sidecar1 = embedded_subs.sidecar_path_for(str(mkv1), "en", ext="ass")
    sidecar1.write_text(SAMPLE_ASS, encoding="utf-8")

    storage.save_episode(proj, "S01E01", [], {"arr_media_path": str(mkv1), "has_source_sub": False, "line_count": 0})
    storage.save_episode(proj, "S01E02", [], {"arr_media_path": str(mkv2), "has_source_sub": False, "line_count": 0})

    tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="Full", frames=10)]
    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: tracks)

    extract_calls = []

    async def fake_extract(media_path, track, **kwargs):
        extract_calls.append(Path(media_path).name)
        return SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    backfill_mock = MagicMock(side_effect=AssertionError("metadata_index.backfill must not be called"))
    monkeypatch.setattr(metadata_index, "backfill", backfill_mock)

    scan_dir_calls = []
    scan_file_calls = []
    orig_scan_dir = SubtitleScannerService.scan_directory_index
    orig_scan_file = SubtitleScannerService.scan_media_file

    def tracked_scan_dir(self, dir_path, files=None):
        scan_dir_calls.append(dir_path)
        return orig_scan_dir(self, dir_path, files=files)

    def tracked_scan_file(self, media_path, dir_index=None, dir_files=None):
        scan_file_calls.append((Path(media_path).name, dir_index is not None, dir_files is not None))
        return orig_scan_file(self, media_path, dir_index=dir_index, dir_files=dir_files)

    monkeypatch.setattr(SubtitleScannerService, "scan_directory_index", tracked_scan_dir)
    monkeypatch.setattr(SubtitleScannerService, "scan_media_file", tracked_scan_file)

    job_id = create_job("embedded_batch", project_name=proj)
    await embedded_router._extract_batch(job_id, proj, ["S01E01", "S01E02"], force=False, migrate_srt=True, prefer=None, translate_after=False)

    assert jobs[job_id].status == "completed"
    # S01E01 reused its existing valid sidecar; only S01E02 called extract_track.
    assert extract_calls == ["BatchShow.S01E02.mkv"]
    # Directory scanned at most once via scan_directory_index.
    assert len(scan_dir_calls) == 1
    # Both episodes passed dir_index to scan_media_file (plus one in-memory dir_files refresh for S01E02).
    dir_index_calls = [c for c in scan_file_calls if c[1]]
    assert len(dir_index_calls) == 2
    assert not backfill_mock.called


# ---------------------------------------------------------------------------
# 6. metadata_index: covering indexes + backfill avoids original_subtitle_exists
# ---------------------------------------------------------------------------

def test_metadata_index_creates_covering_indexes_and_backfill_avoids_double_read(isolated_env, monkeypatch):
    _, _, db_file = isolated_env
    conn = sqlite3.connect(db_file)
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    conn.close()

    assert "idx_ei_review" in indexes
    assert "idx_ei_translated" in indexes
    assert "idx_ei_project_untranslated" in indexes

    proj = "BackfillShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    storage.save_episode(proj, "S01E01", [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}], {})
    storage.save_original_subtitle(proj, "S01E01", SAMPLE_SRT, filename="S01E01.en.srt")

    orig_exists_mock = MagicMock(side_effect=AssertionError("storage.original_subtitle_exists must not be called by backfill"))
    monkeypatch.setattr(storage, "original_subtitle_exists", orig_exists_mock)

    count = metadata_index.backfill()
    assert count == 1
    assert not orig_exists_mock.called
    assert metadata_index.list_untranslated(proj) == [(proj, "S01E01")]


# ---------------------------------------------------------------------------
# 7 & 8. Deletion fixes: no 3-arg upsert; remove from index before stats update
# ---------------------------------------------------------------------------

def test_delete_episode_translation_does_not_call_broken_upsert(isolated_env, monkeypatch):
    proj = "DelTransShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    storage.save_episode(
        proj,
        "S01E01",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": "Γεια"}],
        {"translated": True, "arr_has_target": True},
    )

    upsert_calls = []
    orig_upsert = metadata_index.upsert

    def tracked_upsert(*args, **kwargs):
        upsert_calls.append(len(args))
        return orig_upsert(*args, **kwargs)

    monkeypatch.setattr(metadata_index, "upsert", tracked_upsert)

    res = episodes_router._delete_episode_translation(proj, "S01E01", delete_disk_file=False)
    assert isinstance(res, dict)
    assert res["status"] == "translation-deleted"
    # Every upsert call must have the valid 5-argument signature (none with 3 args).
    assert upsert_calls and all(n == 5 for n in upsert_calls)


def test_delete_episode_removes_from_index_before_updating_project_stats(isolated_env, monkeypatch):
    proj = "DelOrderShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})
    storage.save_episode(
        proj,
        "S01E01",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": "Γεια"}],
        {"translated": True, "arr_has_target": True},
    )
    storage.save_episode(
        proj,
        "S01E02",
        [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Bye", "translated": "Αντίο"}],
        {"translated": True, "arr_has_target": True},
    )

    call_order = []
    orig_remove = metadata_index.remove

    def tracked_remove(p, e):
        call_order.append("remove")
        return orig_remove(p, e)

    from utils.storage_modules import stats_and_index
    orig_update_stats = stats_and_index.update_project_stats_on_change

    def tracked_update_stats(p):
        call_order.append("update_stats")
        return orig_update_stats(p)

    monkeypatch.setattr(metadata_index, "remove", tracked_remove)
    monkeypatch.setattr(stats_and_index, "update_project_stats_on_change", tracked_update_stats)

    assert storage.delete_episode(proj, "S01E01") is True
    assert call_order == ["remove", "update_stats"]
    pmeta = storage.load_project_metadata(proj)
    assert pmeta["arr_translated_episodes"] == 1


# ---------------------------------------------------------------------------
# 9. Cached project status, zero redundant metadata.json reads, thread-local
#    SQLite reuse, and unified needs_review upserts
# ---------------------------------------------------------------------------

def test_index_episode_avoids_redundant_metadata_and_project_reads(isolated_env, monkeypatch):
    from utils.storage_modules import episode_store, project_store, stats_and_index, subtitle_store

    proj = "CachedStatusShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})

    proj_reads = 0
    orig_load_proj = project_store.load_project_metadata

    def tracked_load_proj(name):
        nonlocal proj_reads
        proj_reads += 1
        return orig_load_proj(name)

    meta_reads = 0
    orig_load_meta = episode_store.load_episode_metadata

    def tracked_load_meta(p, e):
        nonlocal meta_reads
        meta_reads += 1
        return orig_load_meta(p, e)

    orig_exists_mock = MagicMock(
        side_effect=AssertionError("original_subtitle_exists must not be called by _index_episode")
    )

    monkeypatch.setattr(project_store, "load_project_metadata", tracked_load_proj)
    monkeypatch.setattr(episode_store, "load_episode_metadata", tracked_load_meta)
    monkeypatch.setattr(subtitle_store, "original_subtitle_exists", orig_exists_mock)

    cues = [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": ""}]
    for i in range(1, 6):
        ep = f"S01E{i:02d}"
        storage.save_episode(proj, ep, cues, {"episode_name": ep, "line_count": 1}, update_stats=False)
        # Episode saves or library invalidations must NOT evict the project priority cache.
        stats_and_index.invalidate_arr_library_cache()
        storage.save_episode_metadata(
            proj, ep, {"episode_name": ep, "line_count": 1, "arr_sub_fingerprint": f"fp{i}"}, update_stats=False
        )

    assert proj_reads == 1
    assert meta_reads == 0
    assert not orig_exists_mock.called

    # Verify original.<ext> detection via _has_original_file still works for both .srt and .ass.
    storage.save_original_subtitle(proj, "S01E01", SAMPLE_SRT, filename="S01E01.en.srt", update_stats=False)
    storage.save_original_subtitle(proj, "S01E02", SAMPLE_ASS, filename="S01E02.en.ass", update_stats=False)
    storage.save_episode_metadata(
        proj, "S01E01", {"episode_name": "S01E01", "original_extension": "srt"}, update_stats=False
    )
    storage.save_episode_metadata(
        proj, "S01E02", {"episode_name": "S01E02", "original_extension": "ass"}, update_stats=False
    )
    assert sorted(metadata_index.list_untranslated(proj)) == [(proj, "S01E01"), (proj, "S01E02")]


def test_project_disabled_cache_invalidation_and_edge_cases(isolated_env, monkeypatch):
    import json
    from utils.storage_modules import project_store, stats_and_index

    _, projects_dir, _ = isolated_env
    proj = "PriorityToggleShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek", "translation_priority": "normal"})

    # Prime cache: normal -> disabled=0
    storage.save_episode_metadata(proj, "S01E01", {"episode_name": "S01E01"}, update_stats=False)
    with metadata_index._conn() as c:
        row = c.execute(
            "SELECT disabled FROM episodes_index WHERE project=? AND episode=?", (proj, "S01E01")
        ).fetchone()
    assert row["disabled"] == 0

    # 1. Change priority via save_project_metadata -> evicts cache -> disabled=1
    pmeta = storage.load_project_metadata(proj)
    pmeta["translation_priority"] = "ignored"
    storage.save_project_metadata(proj, pmeta)
    storage.save_episode_metadata(proj, "S01E01", {"episode_name": "S01E01"}, update_stats=False)
    with metadata_index._conn() as c:
        row = c.execute(
            "SELECT disabled FROM episodes_index WHERE project=? AND episode=?", (proj, "S01E01")
        ).fetchone()
    assert row["disabled"] == 1

    # 2. Direct out-of-band edit to project.json on disk -> caught by (st_mtime_ns, st_size)
    project_file = projects_dir / proj / "project.json"
    disk_meta = json.loads(project_file.read_text(encoding="utf-8"))
    disk_meta["translation_priority"] = "normal"
    disk_meta["arr_disabled"] = False
    disk_meta["_out_of_band_marker"] = "changed_size_and_mtime"
    project_file.write_text(json.dumps(disk_meta), encoding="utf-8")

    storage.save_episode_metadata(proj, "S01E01", {"episode_name": "S01E01"}, update_stats=False)
    with metadata_index._conn() as c:
        row = c.execute(
            "SELECT disabled FROM episodes_index WHERE project=? AND episode=?", (proj, "S01E01")
        ).fetchone()
    assert row["disabled"] == 0

    # 3. delete_project evicts the cache entry and missing project.json resolves to disabled=False
    assert storage.delete_project(proj) is True
    assert stats_and_index._is_project_disabled(proj) is False
    assert stats_and_index._is_project_disabled("NonExistentProject") is False


def test_metadata_index_thread_local_connection_reuse_and_db_switch(isolated_env, monkeypatch):
    import sys

    tmp_path, _, db_file_a = isolated_env

    # Repeated _conn() calls on the same thread reuse the same Connection object.
    with metadata_index._conn() as c1:
        pass
    with metadata_index._conn() as c2:
        pass
    assert c1 is c2

    # Monkeypatching DB_FILE to a different path opens a fresh Connection.
    db_file_b = tmp_path / "test_index_b.db"
    monkeypatch.setattr(metadata_index, "DB_FILE", db_file_b)
    metadata_index._init()
    with metadata_index._conn() as c3:
        assert c3.row_factory is sqlite3.Row
        timeout_row = c3.execute("PRAGMA busy_timeout").fetchone()
        assert timeout_row[0] == 30000
    assert c3 is not c1

    # Re-running _init() (including after unlinking the DB file on POSIX) opens a fresh Connection.
    metadata_index.upsert("ProjB", "S01E01", {"translated": True}, True, False)
    assert metadata_index.is_populated() is True
    with metadata_index._conn() as c_before_reinit:
        pass
    if sys.platform != "win32":
        db_file_b.unlink()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{db_file_b}{suffix}")
            if sidecar.exists():
                sidecar.unlink()
        metadata_index._init()
        assert metadata_index.is_populated() is False
    else:
        metadata_index._init()
    with metadata_index._conn() as c_after_reinit:
        pass
    assert c_after_reinit is not c_before_reinit

    # A sqlite3.Error inside _conn() closes and discards the cached connection.
    with pytest.raises(sqlite3.Error):
        with metadata_index._conn() as c_err:
            c_err.execute("SELECT * FROM nonexistent_table_xyz")
    with metadata_index._conn() as c_after_err:
        pass
    assert c_after_err is not c_after_reinit


def test_save_episode_unifies_needs_review_and_save_episode_metadata_preserves_it(isolated_env, monkeypatch):
    proj = "ReviewUnifyShow"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek"})

    set_review_mock = MagicMock(
        side_effect=AssertionError("save_episode must not call metadata_index.set_review_count separately")
    )
    monkeypatch.setattr(metadata_index, "set_review_count", set_review_mock)

    # 1. Initial save_episode with 2 needs_review lines updates needs_review in a single upsert.
    cues_flagged = [
        {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "A", "translated": "Α", "needs_review": True},
        {"id": "2", "timecode": "00:00:03,000 --> 00:00:04,000", "original": "B", "translated": "Β", "needs_review": True},
        {"id": "3", "timecode": "00:00:05,000 --> 00:00:06,000", "original": "C", "translated": "Γ", "needs_review": False},
    ]
    storage.save_episode(proj, "S01E01", cues_flagged, {"episode_name": "S01E01", "translated": True}, update_stats=False)
    assert not set_review_mock.called
    assert metadata_index.count_review(proj) == 2
    assert metadata_index.list_with_review(proj) == [(proj, "S01E01")]

    # 2. Metadata-only save (without review_count) must NOT clobber needs_review.
    storage.save_episode_metadata(
        proj,
        "S01E01",
        {"episode_name": "S01E01", "translated": True, "arr_sub_fingerprint": "new_fp"},
        update_stats=False,
    )
    assert metadata_index.count_review(proj) == 2

    # 3. Direct 5-arg MetadataIndex.upsert (review_count omitted) also preserves needs_review.
    metadata_index.get_metadata_index().upsert(
        proj, "S01E01", {"translated": True, "arr_sub_fingerprint": "fp2"}, False, False
    )
    assert metadata_index.count_review(proj) == 2

    # 4. Subsequent save_episode with 0 needs_review lines resets needs_review to 0 in a single upsert.
    cues_clean = [
        {"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "A", "translated": "Α", "needs_review": False},
    ]
    storage.save_episode(proj, "S01E01", cues_clean, {"episode_name": "S01E01", "translated": True}, update_stats=False)
    assert not set_review_mock.called
    assert metadata_index.count_review(proj) == 0
    assert metadata_index.list_with_review(proj) == []

