"""Strict media roots: embedded extraction (#580), the health write test (#581), backup import (#582)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from integrations import embedded_subs
from integrations.embedded_subs import SubtitleTrack
from routers import health
from routers.embedded import _extract_batch
from services.backup_service import (
    import_migration_bundle,
    _is_safe_imported_dir_path,
    _is_safe_imported_file_path,
)
from services.embedded_extractor import (
    _confine_scan,
    auto_extract_embedded_subs_for_episodes,
    extract_embedded_for_episode,
)
from integrations.subtitle_scanner import ScanResult
from utils import storage
from utils.jobs_manager import create_job, jobs

PROJECT = "SecProj"
OUTSIDE_SRT = "1\n00:00:01,000 --> 00:00:02,000\nOutside secret\n"
EXTRACTED_SRT = "1\n00:00:01,000 --> 00:00:02,000\nExtracted dialogue\n"


def _link_dir(link, target):
    """A folder link out of the root: a symlink, or a junction where Windows refuses symlinks."""
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            pytest.skip("folder links are not available")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


def _link_file(link, target, monkeypatch):
    """A file symlink; where the account may not create one, a copy that the path checks see as a link."""
    try:
        link.symlink_to(target)
        return
    except OSError:
        link.write_bytes(target.read_bytes())
    real_realpath, real_islink, real_is_symlink = os.path.realpath, os.path.islink, Path.is_symlink
    name = os.path.normcase(str(link))

    def is_link(path):
        return os.path.normcase(os.fspath(path)) == name

    monkeypatch.setattr(os.path, "realpath", lambda p, **k: str(target) if is_link(p) else real_realpath(p, **k))
    monkeypatch.setattr(os.path, "islink", lambda p: is_link(p) or real_islink(p))
    monkeypatch.setattr(Path, "is_symlink", lambda self: is_link(self) or real_is_symlink(self))


@pytest.fixture
def library(tmp_path, monkeypatch):
    allowed, outside = tmp_path / "allowed", tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    storage.save_global_config({
        "strict_media_roots": True,
        "arr_path_mappings": [{"remote": "/media", "local": str(allowed)}],
    })
    storage.create_project(PROJECT, {"show_name": PROJECT, "target_language": "Greek"})
    probed = []

    def probe(path, *_a, **_k):
        probed.append(str(path))
        return [SubtitleTrack(index=2, codec="subrip", language="eng", title="Full", frames=1)]

    async def extract(*_a, **_k):
        return EXTRACTED_SRT

    monkeypatch.setattr(embedded_subs, "resolve_tools", lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", probe)
    monkeypatch.setattr(embedded_subs, "extract_track", extract)
    return allowed, outside, probed


def _episode(name, media):
    storage.save_episode(PROJECT, name, [], metadata={"arr_media_path": str(media)})


def _tree(folder):
    return sorted(p.name for p in folder.rglob("*"))


async def _run(lane, episode):
    if lane == "single":
        with pytest.raises(ValueError, match="not allowed|No reachable"):
            await extract_embedded_for_episode(PROJECT, episode, force=True)
    elif lane == "batch":
        job_id = create_job("embedded", project_name=PROJECT)
        await _extract_batch(job_id, PROJECT, [episode], True, False, None, False)
        return jobs[job_id]
    else:
        await auto_extract_embedded_subs_for_episodes(PROJECT, [episode], force=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["single", "batch", "auto"])
@pytest.mark.parametrize("linked", [False, True], ids=["direct", "through-link"])
async def test_extraction_refuses_media_outside_the_roots(library, lane, linked):
    allowed, outside, probed = library
    (outside / "ep01.mkv").write_bytes(b"video")
    (outside / "ep01.en.srt").write_text(OUTSIDE_SRT, encoding="utf-8")
    folder = outside
    if linked:
        folder = allowed / "link_out"
        _link_dir(folder, outside)
    media = folder / "ep01.mkv"
    _episode("ep01", media)

    await _run(lane, "ep01")

    assert probed == []
    assert _tree(outside) == ["ep01.en.srt", "ep01.mkv"]
    assert (outside / "ep01.en.srt").read_text(encoding="utf-8") == OUTSIDE_SRT
    assert not (storage.load_episode(PROJECT, "ep01") or {}).get("data")
    assert storage.load_episode_metadata(PROJECT, "ep01")["arr_media_path"] == str(media)


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["single", "batch", "auto"])
async def test_a_symlinked_sidecar_is_neither_read_nor_written(library, lane, monkeypatch):
    allowed, outside, _ = library
    media = allowed / "ep02.mkv"
    media.write_bytes(b"video")
    secret = outside / "secret.srt"
    secret.write_text(OUTSIDE_SRT, encoding="utf-8")
    sidecar = allowed / "ep02.en.srt"
    _link_file(sidecar, secret, monkeypatch)
    _episode("ep02", media)

    await _run(lane, "ep02")

    assert secret.read_text(encoding="utf-8") == sidecar.read_text(encoding="utf-8") == OUTSIDE_SRT
    assert "secret" not in json.dumps(storage.load_episode(PROJECT, "ep02") or {})


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["single", "batch"])
async def test_an_allowed_video_still_extracts_in_strict_mode(library, lane):
    allowed, _, _ = library
    media = allowed / "ep03.mkv"
    media.write_bytes(b"video")
    _episode("ep03", "/media/ep03.mkv")   # as the media server writes it: mapped into the root

    if lane == "single":
        await extract_embedded_for_episode(PROJECT, "ep03", force=True)
    else:
        await _run(lane, "ep03")

    assert (allowed / "ep03.en.srt").is_file()
    assert storage.load_episode(PROJECT, "ep03")["data"][0]["original"] == "Extracted dialogue"


@pytest.mark.asyncio
async def test_without_strict_mode_any_folder_extracts(library):
    _, outside, _ = library
    storage.save_global_config({"strict_media_roots": False})
    (outside / "ep04.mkv").write_bytes(b"video")
    _episode("ep04", outside / "ep04.mkv")
    await extract_embedded_for_episode(PROJECT, "ep04", force=True)
    assert (outside / "ep04.en.srt").is_file()


def test_confine_scan_drops_refused_files_and_leaves_the_shared_scan_alone(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    good, bad = str(root / "a.en.srt"), str(outside / "a.en.ass")
    scan = ScanResult(str(root / "a.mkv"), True, True, source_sub_path=bad,
                      target_sub_path=str(outside / "a.el.srt"), source_subs=[bad, good])
    confined = _confine_scan(scan, [root.resolve()], "p/e")
    assert (confined.source_sub_path, confined.source_subs) == (good, [good])
    assert (confined.has_target_sub, confined.target_sub_path) == (False, None)
    assert scan.source_sub_path == bad and scan.has_target_sub
    assert _confine_scan(scan, None, "p/e") is scan


# --- #581 -------------------------------------------------------------------------------------------


def _health_write_test():
    return health._check_paths(storage.load_global_config())["write_test"]


@pytest.mark.parametrize("linked", [False, True], ids=["direct", "through-link"])
def test_health_never_writes_outside_the_roots(library, linked):
    allowed, outside, _ = library
    canary = outside / ".omnisub_write_test"
    canary.write_text("CANARY", encoding="utf-8")
    folder = outside
    if linked:
        folder = allowed / "link_out"
        _link_dir(folder, outside)
    _episode("ep01", folder / "ep01.mkv")

    result = _health_write_test()

    assert result["status"] == "skip"
    assert canary.read_text(encoding="utf-8") == "CANARY"


def test_health_moves_on_to_an_allowed_folder(library):
    allowed, outside, _ = library
    _episode("ep01", outside / "ep01.mkv")
    _episode("ep02", allowed / "ep02.mkv")
    result = _health_write_test()
    assert result["status"] == "pass" and str(allowed) in result["detail"]
    assert _tree(allowed) == []


@pytest.mark.parametrize("strict", [True, False])
def test_health_refuses_a_symlinked_probe_file(library, strict, monkeypatch):
    allowed, outside, _ = library
    storage.save_global_config({
        "strict_media_roots": strict, "arr_path_mappings": [{"remote": "/media", "local": str(allowed)}]})
    victim = outside / "victim.txt"
    victim.write_text("CANARY", encoding="utf-8")
    probe = allowed / ".omnisub_write_test"
    _link_file(probe, victim, monkeypatch)
    _episode("ep01", allowed / "ep01.mkv")

    assert _health_write_test()["status"] == "fail"
    assert victim.read_text(encoding="utf-8") == "CANARY"
    assert probe.is_symlink() and probe.read_text(encoding="utf-8") == "CANARY"


# --- #582 -------------------------------------------------------------------------------------------


def test_import_checks_paths_whose_folder_does_not_exist_yet(tmp_path):
    root = tmp_path / "allowed"
    root.mkdir()
    missing = tmp_path / "not_yet" / "nested"
    inside = root / "Season 02"
    roots, raw = [root.resolve()], [str(root)]
    assert not missing.parent.exists() and not inside.exists()

    ok, reason = _is_safe_imported_file_path(str(missing / "S01E01.el.srt"), allowed_roots=roots)
    assert (ok, reason) == (False, "resolves outside allowed roots")
    assert _is_safe_imported_file_path(str(inside / "S02E01.el.srt"), allowed_roots=roots)[0]
    assert _is_safe_imported_file_path(str(missing / "S01E01.el.srt"), allowed_roots=None)[0]

    ok, reason = _is_safe_imported_dir_path(str(missing), roots, raw, require_contained=False)
    assert (ok, reason) == (False, "resolves outside allowed roots")
    assert _is_safe_imported_dir_path(str(inside), roots, raw, require_contained=False)[0]
    assert _is_safe_imported_dir_path(str(missing), None, raw, require_contained=False)[0]


def test_import_fails_closed_when_a_path_cannot_be_resolved(tmp_path, monkeypatch):
    from utils import media_roots

    def broken(*_a, **_k):
        raise OSError("share is gone")

    monkeypatch.setattr(media_roots, "is_path_within_roots", broken)
    ok, reason = _is_safe_imported_file_path(str(tmp_path / "a.srt"), allowed_roots=[tmp_path])
    assert not ok and "share is gone" in reason
    ok, reason = _is_safe_imported_dir_path(str(tmp_path / "a"), [tmp_path], [str(tmp_path)], require_contained=False)
    assert not ok and "share is gone" in reason


def test_bundle_import_strips_outside_paths_under_missing_folders(tmp_path):
    from tests.test_executable_and_backup_validation import _make_bundle_bytes

    root, target = tmp_path / "allowed", tmp_path / "target"
    root.mkdir()
    target.mkdir()
    missing, inside = tmp_path / "not_yet" / "nested", root / "Season 02"

    def episode(folder):
        return {
            "arr_media_path": str(folder / "e.mkv"), "arr_sub_path": str(folder / "e.en.srt"),
            "arr_target_path": str(folder / "e.el.srt"), "arr_target_paths": {"fr": str(folder / "e.fr.srt")},
        }

    entries = {
        "config.json": {"strict_media_roots": True, "arr_path_mappings": [{"remote": "/m", "local": str(root)}]},
        "projects/P/project.json": {"show_name": "P", "arr_path": str(missing)},
        "projects/P/episodes/bad/metadata.json": episode(missing),
        "projects/P/episodes/good/metadata.json": episode(inside),
    }
    bundle = tmp_path / "bundle.zip"
    bundle.write_bytes(_make_bundle_bytes({k: json.dumps(v).encode("utf-8") for k, v in entries.items()}))
    import_migration_bundle(bundle, remap_unc_to_local=False, target_data_dir=target)

    assert "not_yet" not in (target / "projects/P/project.json").read_text(encoding="utf-8")
    assert "not_yet" not in (target / "projects/P/episodes/bad/metadata.json").read_text(encoding="utf-8")
    kept = json.loads((target / "projects/P/episodes/good/metadata.json").read_text(encoding="utf-8"))
    assert {k: kept[k] for k in episode(inside)} == episode(inside)
