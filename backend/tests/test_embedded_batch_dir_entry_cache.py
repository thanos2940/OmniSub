"""Regression tests for shared BatchDirEntryCache across both batch extractors."""

import os
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from integrations import embedded_subs
from integrations.embedded_subs import SubtitleTrack
from integrations.media_sync_engine import MediaSyncEngine
from routers.embedded import _extract_batch
from services.embedded_extractor import (
    BatchDirEntryCache,
    auto_extract_embedded_subs_for_episodes,
    extract_embedded_for_episode,
    normalize_dir_cache_key,
    _parent_dir_str,
)
from utils import media_probe_cache, storage
from utils.jobs_manager import create_job, jobs

_SAMPLE_ASS = (
    "[Script Info]\n"
    "Title: Cache Regression Test\n"
    "ScriptType: v4.00+\n"
    "PlayResX: 1920\n"
    "PlayResY: 1080\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
    "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
    "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
    "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello Cached World\n"
)


class _CountingDirEntry:
    """Proxy around ``os.DirEntry`` that counts NAS metadata ops while delegating everything."""

    def __init__(self, inner: os.DirEntry, counters: Dict[str, int]):
        self._inner = inner
        self._counters = counters

    @property
    def name(self) -> str:
        return self._inner.name

    @property
    def path(self) -> str:
        return self._inner.path

    def __fspath__(self) -> str:
        return os.fspath(self._inner)

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        self._counters["entry_is_file"] += 1
        return self._inner.is_file(follow_symlinks=follow_symlinks)

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        return self._inner.is_dir(follow_symlinks=follow_symlinks)

    def is_symlink(self) -> bool:
        return self._inner.is_symlink()

    def stat(self, *, follow_symlinks: bool = True):
        self._counters["entry_stat"] += 1
        return self._inner.stat(follow_symlinks=follow_symlinks)

    def inode(self) -> int:
        return self._inner.inode()


class _CountingScandirIterator:
    def __init__(self, inner_it, counters: Dict[str, int]):
        self._inner_it = inner_it
        self._counters = counters

    def __enter__(self):
        self._inner_it.__enter__()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return self._inner_it.__exit__(exc_type, exc_val, exc_tb)

    def __iter__(self):
        for entry in self._inner_it:
            yield _CountingDirEntry(entry, self._counters)


def _install_nas_op_counters(monkeypatch: pytest.MonkeyPatch, nas_root: Path) -> Dict[str, int]:
    """Instrument NAS metadata syscalls under ``nas_root``."""
    counters: Dict[str, int] = {
        "scandir": 0,
        "iterdir": 0,
        "entry_is_file": 0,
        "entry_stat": 0,
        "os_stat": 0,
        "path_exists": 0,
        "non_tmp_path_exists": 0,
        "path_is_file": 0,
    }
    nas_prefix = os.path.normcase(os.path.normpath(str(nas_root)))

    def _is_nas(p) -> bool:
        try:
            s = os.fspath(p)
        except TypeError:
            return False
        if not isinstance(s, str):
            return False
        return os.path.normcase(os.path.normpath(s)).startswith(nas_prefix)

    orig_scandir = os.scandir
    orig_iterdir = Path.iterdir
    orig_os_stat = os.stat
    orig_path_exists = Path.exists
    orig_path_is_file = Path.is_file

    def spy_scandir(path=".", *args, **kwargs):
        it = orig_scandir(path, *args, **kwargs)
        if _is_nas(path):
            counters["scandir"] += 1
            return _CountingScandirIterator(it, counters)
        return it

    def spy_iterdir(self: Path):
        if _is_nas(self):
            counters["iterdir"] += 1
        return orig_iterdir(self)

    def spy_os_stat(path, *args, **kwargs):
        if _is_nas(path):
            counters["os_stat"] += 1
        return orig_os_stat(path, *args, **kwargs)

    def spy_path_exists(self: Path, *args, **kwargs):
        if _is_nas(self):
            counters["path_exists"] += 1
            if ".omnisub-tmp-" not in self.name:
                counters["non_tmp_path_exists"] += 1
        return orig_path_exists(self, *args, **kwargs)

    def spy_path_is_file(self: Path, *args, **kwargs):
        if _is_nas(self):
            counters["path_is_file"] += 1
        return orig_path_is_file(self, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", spy_scandir)
    monkeypatch.setattr(Path, "iterdir", spy_iterdir)
    monkeypatch.setattr(os, "stat", spy_os_stat)
    monkeypatch.setattr(Path, "exists", spy_path_exists)
    monkeypatch.setattr(Path, "is_file", spy_path_is_file)
    return counters


def _total_nas_metadata_ops(counters: Dict[str, int]) -> int:
    """Total NAS metadata syscalls (scandir + iterdir + dir_entry.stat + os.stat).
    Note: DirEntry.is_file() uses d_type from readdir (0 extra syscalls for regular files),
    and Path.exists()/is_file() delegate to os.stat so counting os_stat avoids double-counting."""
    return (
        counters["scandir"]
        + counters["iterdir"]
        + counters["entry_stat"]
        + counters["os_stat"]
    )


def _create_100_ep_nas_library(
    isolate_test_data_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    project_name: str,
    *,
    with_sidecars: bool = False,
):
    test_db = isolate_test_data_dir / "omnisub_test.db"
    monkeypatch.setattr("utils.translation_queue.DB_FILE", test_db)
    monkeypatch.setattr("utils.jobs_manager.DB_FILE", test_db)
    jobs.clear()

    nas_root = tmp_path / "nas" / project_name
    storage.create_project(
        project_name,
        {
            "show_name": project_name,
            "target_language": "Greek",
            "type": "show",
            "series_type": "anime",
            "settings": {"prefer_ass_format": "auto"},
        },
    )

    ep_names: List[str] = []
    media_files: List[Path] = []
    for season in range(1, 5):
        season_dir = nas_root / f"Season {season:02d}"
        season_dir.mkdir(parents=True, exist_ok=True)
        # Non-media clutter files that scan_directory must skip before entry.is_file()
        for clutter_idx in range(1, 11):
            (season_dir / f"poster_{clutter_idx}.jpg").write_bytes(b"img")
            (season_dir / f"episode_{clutter_idx}.nfo").write_text("<xml/>", encoding="utf-8")
        for ep_num in range(1, 26):
            ep_name = f"S{season:02d}E{ep_num:02d}"
            ep_names.append(ep_name)
            mkv = season_dir / f"{project_name}.{ep_name}.mkv"
            mkv.write_bytes(f"mkv-{ep_name}".encode())
            media_files.append(mkv)
            if with_sidecars:
                sc = embedded_subs.sidecar_path_for(str(mkv), "en", ext="ass")
                sc.write_text(_SAMPLE_ASS, encoding="utf-8")
            storage.save_episode(
                project_name,
                ep_name,
                [],
                metadata={"arr_media_path": str(mkv), "has_source_sub": False, "line_count": 0},
                update_stats=False,
            )

    return nas_root, ep_names, media_files


@pytest.mark.asyncio
async def test_100_episode_nas_syscall_budget_and_dir_entry_forwarding(
    isolate_test_data_dir, tmp_path, monkeypatch
):
    """100-episode fresh and sidecar-reuse runs stay within NAS metadata syscall budgets
    and forward cached os.DirEntry in both batch extractors."""
    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]

    async def fake_extract(*args, **kwargs):
        return _SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", lambda *a, **k: fake_tracks)

    # Pre-warm probe cache and spy on get_or_probe_tracks + MediaSyncEngine._fingerprint
    orig_get_or_probe = media_probe_cache.get_or_probe_tracks
    orig_fingerprint = MediaSyncEngine._fingerprint

    probe_dir_entries: List[Optional[os.DirEntry]] = []
    fp_dir_entries: List[Optional[os.DirEntry]] = []

    def spy_get_or_probe(*args, **kwargs):
        probe_dir_entries.append(kwargs.get("dir_entry"))
        return orig_get_or_probe(*args, **kwargs)

    def spy_fingerprint(path, dir_entry=None):
        fp_dir_entries.append(dir_entry)
        return orig_fingerprint(path, dir_entry=dir_entry)

    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", spy_get_or_probe)
    monkeypatch.setattr(MediaSyncEngine, "_fingerprint", staticmethod(spy_fingerprint))

    # --- 1. Fresh 100-episode extraction: auto_extract_embedded_subs_for_episodes ---
    nas_root, ep_names, media_files = _create_100_ep_nas_library(
        isolate_test_data_dir, tmp_path, monkeypatch, "BenchAutoFresh", with_sidecars=False
    )
    media_probe_cache.clear()
    for mkv in media_files:
        fp = media_probe_cache.compute_fingerprint(str(mkv))
        media_probe_cache.put(str(mkv), fp, embedded_subs.describe_candidates(fake_tracks))

    probe_dir_entries.clear()
    fp_dir_entries.clear()
    counters = _install_nas_op_counters(monkeypatch, nas_root)
    extracted = await auto_extract_embedded_subs_for_episodes("BenchAutoFresh", ep_names)
    assert extracted == 100
    assert counters["iterdir"] == 0, f"auto_extract fresh must not call Path.iterdir(), got {counters['iterdir']}"
    assert counters["scandir"] == 4, f"Expected 4 scandir calls (1 per season), got {counters['scandir']}"
    assert counters["non_tmp_path_exists"] == 0, f"Expected 0 NAS media/sidecar Path.exists() calls, got {counters['non_tmp_path_exists']}"
    assert counters["entry_is_file"] == 100, f"Expected entry.is_file() only on 100 media files (skipping 80 clutter files), got {counters['entry_is_file']}"
    assert len(probe_dir_entries) == 100 and all(de is not None for de in probe_dir_entries)
    # Newly written sidecars must compute fresh fingerprints from disk (dir_entry=None)
    assert len(fp_dir_entries) == 100 and all(de is None for de in fp_dir_entries)
    total_auto_fresh = _total_nas_metadata_ops(counters)
    assert total_auto_fresh <= 404, f"auto_extract fresh ops {total_auto_fresh} > 404: {counters}"

    # --- 2. Fresh 100-episode extraction: _extract_batch ---
    nas_root2, ep_names2, media_files2 = _create_100_ep_nas_library(
        isolate_test_data_dir, tmp_path, monkeypatch, "BenchBatchFresh", with_sidecars=False
    )
    for mkv in media_files2:
        fp = media_probe_cache.compute_fingerprint(str(mkv))
        media_probe_cache.put(str(mkv), fp, embedded_subs.describe_candidates(fake_tracks))

    probe_dir_entries.clear()
    fp_dir_entries.clear()
    counters = _install_nas_op_counters(monkeypatch, nas_root2)
    job_id = create_job("batch_extract_embedded", project_name="BenchBatchFresh")
    await _extract_batch(job_id, "BenchBatchFresh", ep_names2, force=False, migrate_srt=False, prefer=None, translate_after=False)
    assert jobs[job_id].status == "completed"
    assert jobs[job_id].result["extracted"] == 100
    assert counters["iterdir"] == 0
    assert counters["scandir"] == 4
    assert counters["non_tmp_path_exists"] == 0
    assert counters["entry_is_file"] == 100
    assert len(probe_dir_entries) == 100 and all(de is not None for de in probe_dir_entries)
    assert len(fp_dir_entries) == 100 and all(de is None for de in fp_dir_entries)
    total_batch_fresh = _total_nas_metadata_ops(counters)
    assert total_batch_fresh <= 404, f"_extract_batch fresh ops {total_batch_fresh} > 404: {counters}"

    # --- 3. Sidecar-reuse 100-episode extraction: auto_extract_embedded_subs_for_episodes ---
    nas_root3, ep_names3, _ = _create_100_ep_nas_library(
        isolate_test_data_dir, tmp_path, monkeypatch, "BenchAutoReuse", with_sidecars=True
    )
    probe_dir_entries.clear()
    fp_dir_entries.clear()
    counters = _install_nas_op_counters(monkeypatch, nas_root3)
    extracted = await auto_extract_embedded_subs_for_episodes("BenchAutoReuse", ep_names3)
    assert extracted == 100
    assert counters["iterdir"] == 0
    assert counters["scandir"] == 4
    assert counters["non_tmp_path_exists"] == 0
    assert counters["os_stat"] == 0, f"Expected 0 uncached os.stat on auto_extract reuse, got {counters['os_stat']}"
    assert counters["entry_is_file"] == 200
    assert len(fp_dir_entries) == 100 and all(de is not None for de in fp_dir_entries)
    total_auto_reuse = _total_nas_metadata_ops(counters)
    assert total_auto_reuse <= 204, f"auto_extract reuse ops {total_auto_reuse} > 204: {counters}"

    # --- 4. Sidecar-reuse 100-episode extraction: _extract_batch ---
    nas_root4, ep_names4, media_files4 = _create_100_ep_nas_library(
        isolate_test_data_dir, tmp_path, monkeypatch, "BenchBatchReuse", with_sidecars=True
    )
    for mkv in media_files4:
        fp = media_probe_cache.compute_fingerprint(str(mkv))
        media_probe_cache.put(str(mkv), fp, embedded_subs.describe_candidates(fake_tracks))

    probe_dir_entries.clear()
    fp_dir_entries.clear()
    counters = _install_nas_op_counters(monkeypatch, nas_root4)
    job_id2 = create_job("batch_extract_embedded", project_name="BenchBatchReuse")
    await _extract_batch(job_id2, "BenchBatchReuse", ep_names4, force=False, migrate_srt=False, prefer=None, translate_after=False)
    assert jobs[job_id2].status == "completed"
    assert jobs[job_id2].result["extracted"] == 100
    assert counters["iterdir"] == 0
    assert counters["scandir"] == 4
    assert counters["non_tmp_path_exists"] == 0
    assert counters["os_stat"] == 0, f"Expected 0 uncached os.stat on _extract_batch reuse, got {counters['os_stat']}"
    assert counters["entry_is_file"] == 200
    assert len(probe_dir_entries) == 100 and all(de is not None for de in probe_dir_entries)
    assert len(fp_dir_entries) == 100 and all(de is not None for de in fp_dir_entries)
    total_batch_reuse = _total_nas_metadata_ops(counters)
    assert total_batch_reuse <= 204, f"_extract_batch reuse ops {total_batch_reuse} > 204: {counters}"
    jobs.clear()


@pytest.mark.asyncio
async def test_renamed_release_fallback_succeeds_in_both_batch_extractors(
    isolate_test_data_dir, tmp_path, monkeypatch
):
    """When arr_media_path misses the cached dir entries (e.g. renamed release on NAS),
    both batch extractors fall back to PathResolver.find_media_file() and succeed."""
    test_db = isolate_test_data_dir / "omnisub_test.db"
    monkeypatch.setattr("utils.translation_queue.DB_FILE", test_db)
    monkeypatch.setattr("utils.jobs_manager.DB_FILE", test_db)
    jobs.clear()

    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]

    async def fake_extract(*args, **kwargs):
        return _SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **k: fake_tracks)
    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    for idx, runner in enumerate(("auto", "batch")):
        proj = f"RenamedRelease_{runner}"
        season_dir = tmp_path / f"nas_{idx}" / "Season 01"
        season_dir.mkdir(parents=True)
        stale_path = season_dir / "Show.S01E01.720p.OLD.mkv"
        upgraded_path = season_dir / "Show.S01E01.1080p.REMUX.mkv"
        upgraded_path.write_bytes(b"upgraded video")

        storage.create_project(
            proj,
            {"show_name": proj, "target_language": "Greek", "series_type": "anime"},
        )
        storage.save_episode(
            proj,
            "S01E01",
            [],
            metadata={"arr_media_path": str(stale_path), "has_source_sub": False, "line_count": 0},
        )

        if runner == "auto":
            count = await auto_extract_embedded_subs_for_episodes(proj, ["S01E01"])
            assert count == 1
        else:
            job_id = create_job("batch_extract_embedded", project_name=proj)
            await _extract_batch(job_id, proj, ["S01E01"], force=False, migrate_srt=False, prefer=None, translate_after=False)
            assert jobs[job_id].status == "completed"
            assert jobs[job_id].result["extracted"] == 1

        updated_meta = storage.load_episode_metadata(proj, "S01E01")
        assert updated_meta["arr_media_path"] == str(upgraded_path)
        assert updated_meta["has_source_sub"] is True
    jobs.clear()


def test_normalize_dir_cache_key_handles_unc_windows_drive_and_posix():
    """Path normalization matches across Windows UNC, Windows drive, and POSIX paths."""
    # Windows UNC: slash direction and case normalized
    assert (
        normalize_dir_cache_key(r"\\NAS\Media\Anime\Season 01\Show.S01E01.mkv")
        == normalize_dir_cache_key("//nas/media/anime/season 01/./Show.S01E01.mkv")
    )
    assert _parent_dir_str(r"\\NAS\Media\Anime\Season 01\Show.S01E01.mkv") == r"\\NAS\Media\Anime\Season 01"
    assert (
        normalize_dir_cache_key(_parent_dir_str("//NAS/Media/Anime/Season 01/Show.S01E01.mkv"))
        == normalize_dir_cache_key(r"\\nas\media\anime\season 01")
    )

    # Windows drive: slash direction and case normalized
    assert (
        normalize_dir_cache_key(r"C:\Shows\S01\Ep01.mkv")
        == normalize_dir_cache_key("c:/shows/S01/./Ep01.mkv")
    )
    assert normalize_dir_cache_key(_parent_dir_str("C:/Shows/S01/Ep01.mkv")) == r"c:\shows\s01"

    # POSIX: dot segments normalized, case sensitivity preserved on every OS
    assert normalize_dir_cache_key("/nas/Show/./S01/Ep01.mkv") == "/nas/Show/S01/Ep01.mkv"
    assert _parent_dir_str("/nas/Show/./S01/Ep01.mkv") == "/nas/Show/S01"
    assert normalize_dir_cache_key("/nas/Show/S01/Ep01.mkv") != normalize_dir_cache_key("/nas/show/s01/ep01.mkv")


@pytest.mark.asyncio
async def test_standalone_extract_embedded_backward_compatible(isolate_test_data_dir, tmp_path, monkeypatch):
    """Standalone extract_embedded_for_episode() works without optional dir cache kwargs."""
    proj = "StandaloneCompat"
    storage.create_project(proj, {"show_name": proj, "target_language": "Greek", "series_type": "anime"})
    mkv = tmp_path / "Standalone.S01E01.mkv"
    mkv.write_bytes(b"video")
    storage.save_episode(proj, "S01E01", [], metadata={"arr_media_path": str(mkv)})

    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]

    async def fake_extract(*args, **kwargs):
        return _SAMPLE_ASS

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", lambda *a, **k: fake_tracks)
    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    res = await extract_embedded_for_episode(proj, "S01E01")
    assert res["status"] == "success"
    assert res["format"] == "ass"
    assert res["line_count"] == 1


@pytest.mark.asyncio
async def test_batch_preflight_uses_map_prefix_without_resolver_stat_on_hit(
    isolate_test_data_dir, tmp_path, monkeypatch
):
    """Mapped batch paths must avoid PathResolver.resolve() filesystem probes when the
    mapped file is present in BatchDirEntryCache (critical on Windows drive/mapped paths)."""
    from integrations.path_resolver import PathResolver

    proj = "MappedNoStat"
    nas_dir = tmp_path / "nas_mapped" / "Season 01"
    nas_dir.mkdir(parents=True, exist_ok=True)
    mkv = nas_dir / "Mapped.S01E01.mkv"
    mkv.write_bytes(b"video")

    remote_path = "/remote/shows/Season 01/Mapped.S01E01.mkv"
    cfg = storage.load_global_config()
    cfg["arr_path_mappings"] = [{"remote": "/remote/shows", "local": str(tmp_path / "nas_mapped")}]
    storage.save_global_config(cfg)

    storage.create_project(proj, {"show_name": proj, "target_language": "Greek", "series_type": "anime"})
    storage.save_episode(
        proj,
        "S01E01",
        [],
        metadata={"arr_media_path": remote_path, "has_source_sub": False, "line_count": 0},
        update_stats=False,
    )

    fake_tracks = [SubtitleTrack(index=2, codec="ass", language="eng", title="English", frames=10)]
    fp = media_probe_cache.compute_fingerprint(str(mkv))
    media_probe_cache.put(str(mkv), fp, embedded_subs.describe_candidates(fake_tracks))

    async def fake_extract(*args, **kwargs):
        return _SAMPLE_ASS

    resolve_calls = []
    orig_resolve = PathResolver.resolve

    def spy_resolve(self, p):
        resolve_calls.append(p)
        return orig_resolve(self, p)

    monkeypatch.setattr(PathResolver, "resolve", spy_resolve)
    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "extract_track", fake_extract)

    extracted = await auto_extract_embedded_subs_for_episodes(proj, ["S01E01"])
    assert extracted == 1
    assert resolve_calls == [], f"Expected 0 PathResolver.resolve() calls on cache hit, got {resolve_calls}"

