"""Regression tests for cold episode listing performance, edge cases, and safety."""
import builtins
import json
import os
from pathlib import Path

import pytest

from utils import storage
from utils.storage_modules import atomic_io, episode_store


def _make_episode(project_name: str, ep_name: str, meta=None, *, raw_meta: str = None):
    ep_dir = storage.episode_dir(project_name, ep_name)
    ep_dir.mkdir(parents=True, exist_ok=True)
    if raw_meta is not None:
        (ep_dir / "metadata.json").write_text(raw_meta, encoding="utf-8")
    elif meta is not None:
        (ep_dir / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    return ep_dir


def test_single_metadata_read_and_minimal_resolve_calls(monkeypatch):
    project = "PerfShow"
    storage.create_project(project, {"target_language": "Greek"})
    num_episodes = 25
    for i in range(num_episodes):
        ep = f"S01E{i + 1:02d}"
        _make_episode(
            project,
            ep,
            {
                "season": 1,
                "line_count": 50 if i % 2 == 0 else 0,
                "has_source_sub": i % 2 == 0,
                "arr_media_path": f"/media/{ep}.mkv",
                "clean_to_orig_map": {"1": "1"},
            },
        )

    episode_store._invalidate_episodes_list_cache(project)

    meta_reads = 0
    orig_open = builtins.open

    def counting_open(file, *args, **kwargs):
        nonlocal meta_reads
        if str(file).endswith("metadata.json"):
            meta_reads += 1
        return orig_open(file, *args, **kwargs)

    resolve_calls = 0
    orig_resolve = Path.resolve

    def counting_resolve(self, *args, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    monkeypatch.setattr(Path, "resolve", counting_resolve)

    episodes = storage.list_episodes_with_metadata(project)

    assert len(episodes) == num_episodes
    assert [e["name"] for e in episodes] == sorted(e["name"] for e in episodes)
    assert meta_reads == num_episodes, f"Expected {num_episodes} metadata.json reads, got {meta_reads}"
    # Only _safe_project_dir(project) should call Path.resolve (2 calls: candidate and root)
    assert resolve_calls <= 2, f"Expected <= 2 Path.resolve calls, got {resolve_calls}"
    for ep in episodes:
        assert "clean_to_orig_map" not in ep["metadata"]


def test_proj_dir_scanned_at_most_once_on_fallback_video_discovery(monkeypatch):
    project = "FallbackShow"
    storage.create_project(project, {"target_language": "Greek"})
    proj_dir = storage.project_dir(project)
    (proj_dir / "FallbackShow.S01E02.mkv").write_bytes(b"")
    (proj_dir / "FallbackShow.S01E05.MP4").write_bytes(b"")

    for i in range(1, 11):
        ep = f"S01E{i:02d}"
        ep_dir = _make_episode(project, ep, {"season": 1, "line_count": 10})
        if i == 1:
            (ep_dir / "local_video.mkv").write_bytes(b"")

    episode_store._invalidate_episodes_list_cache(project)

    proj_dir_resolved = proj_dir.resolve()
    proj_dir_scans = 0
    orig_scandir = os.scandir

    def counting_scandir(path="."):
        nonlocal proj_dir_scans
        if Path(path) == proj_dir_resolved:
            proj_dir_scans += 1
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)

    episodes = storage.list_episodes_with_metadata(project)
    by_name = {e["name"]: e for e in episodes}

    assert proj_dir_scans == 1, f"Expected proj_dir to be scanned once, got {proj_dir_scans}"
    assert by_name["S01E01"]["has_media"] is True
    assert by_name["S01E01"]["media_path"].endswith("local_video.mkv")
    assert by_name["S01E02"]["has_media"] is True
    assert by_name["S01E02"]["media_path"].endswith("FallbackShow.S01E02.mkv")
    assert by_name["S01E05"]["has_media"] is True
    assert by_name["S01E05"]["media_path"].endswith("FallbackShow.S01E05.MP4")
    assert by_name["S01E03"]["has_media"] is False
    assert by_name["S01E03"]["media_path"] is None


def test_proj_dir_not_scanned_when_all_episodes_have_media_path(monkeypatch):
    project = "HasMediaShow"
    storage.create_project(project, {"target_language": "Greek"})
    proj_dir_resolved = storage.project_dir(project).resolve()

    for i in range(1, 6):
        ep = f"S01E{i:02d}"
        _make_episode(project, ep, {"line_count": 10, "arr_media_path": f"/video/{ep}.mkv"})

    episode_store._invalidate_episodes_list_cache(project)

    proj_dir_scans = 0
    orig_scandir = os.scandir

    def counting_scandir(path="."):
        nonlocal proj_dir_scans
        if Path(path) == proj_dir_resolved:
            proj_dir_scans += 1
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)

    episodes = storage.list_episodes_with_metadata(project)
    assert len(episodes) == 5
    assert proj_dir_scans == 0


def test_has_original_file_skipped_when_line_count_or_arr_sub_path_truthy(monkeypatch):
    project = "SkipOrigCheckShow"
    storage.create_project(project, {"target_language": "Greek"})
    _make_episode(project, "S01E01", {"line_count": 42, "arr_media_path": "/v/1.mkv"})
    _make_episode(
        project,
        "S01E02",
        {"line_count": 0, "has_source_sub": True, "arr_sub_path": "/sub/2.srt", "arr_media_path": "/v/2.mkv"},
    )

    episode_store._invalidate_episodes_list_cache(project)

    calls = []
    real_has_orig = episode_store._has_original_file

    def spy_has_orig(ep_dir, meta):
        calls.append(ep_dir.name)
        return real_has_orig(ep_dir, meta)

    monkeypatch.setattr(episode_store, "_has_original_file", spy_has_orig)

    episodes = storage.list_episodes_with_metadata(project)
    by_name = {e["name"]: e for e in episodes}

    assert calls == [], f"Expected _has_original_file to be skipped, called for {calls}"
    assert by_name["S01E01"]["has_source"] is True
    assert by_name["S01E02"]["has_source"] is True


def test_edge_cases_missing_episodes_dir_and_missing_or_corrupt_metadata():
    # Missing episodes directory
    storage.create_project("EmptyShow", {"target_language": "Greek"})
    episode_store._invalidate_episodes_list_cache("EmptyShow")
    assert storage.list_episodes_with_metadata("EmptyShow") == []

    # Missing/corrupt metadata with and without original.srt
    project = "EdgeShow"
    storage.create_project(project, {"target_language": "Greek"})

    ep1 = _make_episode(project, "S01E01")  # no metadata.json, has original.srt
    (ep1 / "original.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")

    _make_episode(project, "S01E02")  # no metadata.json, no original.*

    ep3 = _make_episode(project, "S01E03", raw_meta="{corrupt json")
    (ep3 / "original.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")

    _make_episode(project, "S01E04", raw_meta="{corrupt json")

    episode_store._invalidate_episodes_list_cache(project)
    episodes = storage.list_episodes_with_metadata(project)
    by_name = {e["name"]: e for e in episodes}

    assert by_name["S01E01"]["has_source"] is True
    assert by_name["S01E02"]["has_source"] is False
    assert by_name["S01E03"]["has_source"] is True
    assert by_name["S01E04"]["has_source"] is False


def test_symlink_episode_escape_rejected(tmp_path):
    project = "SymlinkEscapeShow"
    storage.create_project(project, {"target_language": "Greek"})
    episodes_dir = storage.project_dir(project) / "episodes"
    episodes_dir.mkdir(parents=True, exist_ok=True)

    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir()
    (outside_dir / "metadata.json").write_text(json.dumps({"line_count": 5}), encoding="utf-8")

    escape_link = episodes_dir / "S01E99"
    try:
        os.symlink(outside_dir, escape_link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks not permitted in this environment")

    episode_store._invalidate_episodes_list_cache(project)
    with pytest.raises(ValueError, match="escapes projects directory"):
        storage.list_episodes_with_metadata(project)


def test_safe_episode_dir_resolves_root_once(monkeypatch):
    resolve_calls = 0
    orig_resolve = Path.resolve

    def counting_resolve(self, *args, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counting_resolve)

    ep_dir = atomic_io._safe_episode_dir("Show", "S01E01")
    assert ep_dir.name == "S01E01"
    # 1 for _get_projects_dir().resolve() + 1 for candidate.resolve()
    assert resolve_calls == 2


# --- P1-8a: _episodes_list_cache generation counter & copy isolation ---------


def test_episodes_list_cache_generation_prevents_stale_cache_poisoning(monkeypatch):
    import threading

    project = "GenRaceShow"
    storage.create_project(project, {"target_language": "Greek"})
    storage.save_episode(
        project,
        "S01E01",
        [{"id": "1", "original": "Hello", "translated": ""}],
        {"season": 1, "line_count": 1, "translated": False, "arr_media_path": "/v/1.mkv"},
    )
    episode_store._invalidate_episodes_list_cache(project)

    mid_scan = threading.Event()
    writer_done = threading.Event()
    orig_loader = episode_store._load_episode_metadata_from_dir
    intercepted = False

    def slow_first_scan(proj, ep, ep_dir):
        nonlocal intercepted
        res = orig_loader(proj, ep, ep_dir)
        if proj == project and not intercepted:
            intercepted = True
            mid_scan.set()
            assert writer_done.wait(timeout=5.0)
        return res

    monkeypatch.setattr(episode_store, "_load_episode_metadata_from_dir", slow_first_scan)

    stale_result = []

    def reader():
        stale_result.append(storage.list_episodes_with_metadata(project))

    t = threading.Thread(target=reader)
    t.start()
    assert mid_scan.wait(timeout=5.0)

    # Concurrent save_episode invalidates and bumps generation while reader is mid-scan
    storage.save_episode(
        project,
        "S01E01",
        [{"id": "1", "original": "Hello", "translated": "Γεια", "translations": {"el": "Γεια"}}],
        {"season": 1, "line_count": 1, "translated": True, "arr_media_path": "/v/1.mkv"},
    )
    writer_done.set()
    t.join(timeout=5.0)
    assert not t.is_alive()

    # Reader returned its in-flight pre-save snapshot, but MUST NOT have poisoned the cache
    assert stale_result[0][0]["translated"] is False
    assert project not in episode_store._episodes_list_cache

    # Next caller sees the fresh translated=True state and populates the cache cleanly
    fresh = storage.list_episodes_with_metadata(project)
    assert fresh[0]["translated"] is True
    assert project in episode_store._episodes_list_cache


def test_episodes_list_cache_returns_isolated_copies():
    project = "CopyIsolationShow"
    storage.create_project(project, {"target_language": "Greek"})
    storage.save_episode(
        project,
        "S01E01",
        [{"id": "1", "original": "Hi", "translated": ""}],
        {
            "season": 1,
            "line_count": 1,
            "translated": False,
            "arr_media_path": "/v/1.mkv",
            "arr_alt_formats": ["srt"],
        },
    )
    episode_store._invalidate_episodes_list_cache(project)

    first = storage.list_episodes_with_metadata(project)
    first[0]["translated"] = True
    first[0]["metadata"]["arr_alt_formats"].append("ass")
    first.append({"name": "Injected"})

    second = storage.list_episodes_with_metadata(project)
    assert len(second) == 1
    assert second[0]["translated"] is False
    assert second[0]["metadata"]["arr_alt_formats"] == ["srt"]

    # Mutating the cached hit copy also does not leak into a third call
    second[0]["metadata"]["arr_alt_formats"].append("vtt")
    third = storage.list_episodes_with_metadata(project)
    assert third[0]["metadata"]["arr_alt_formats"] == ["srt"]

