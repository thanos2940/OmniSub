"""Regression tests for project path field restrictions and root containment on export/scan sinks."""

import logging
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from main import app
from routers.projects import _client_project_fields
from services.disk_sync_service import DiskSyncService
from services.translation.export_formatter import (
    auto_export_translated_subtitle,
    resolve_cross_share_media,
)
from utils import paths, storage
from utils.paths import get_allowed_project_roots, resolve_contained_dir


def _sample_cues():
    return [
        {
            "index": 1,
            "start": "00:00:01,000",
            "end": "00:00:02,000",
            "timecode": "00:00:01,000 --> 00:00:02,000",
            "original": "Hello",
            "translated": "Hello canary",
        }
    ]


def test_client_project_fields_strips_fallback_media_path_aliases():
    kept = _client_project_fields(
        {
            "path": "/outside/path",
            "media_path": "/outside/media",
            "root_folder_path": "/outside/root",
            "series_path": "/outside/series",
            "folder": "/outside/folder",
            "arr_path": "/outside/arr",
            "context_guide": "Keep me",
        }
    )
    assert kept == {"context_guide": "Keep me"}


def test_resolve_contained_dir_allows_data_dir_and_mappings_and_blocks_escapes(tmp_path):
    mapped_root = tmp_path / "mapped_media"
    mapped_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    gc = {"strict_media_roots": True, "arr_path_mappings": [{"remote": "/remote/media", "local": str(mapped_root)}]}
    roots = get_allowed_project_roots(global_config=gc)
    assert paths.DATA_DIR.resolve() in roots
    assert mapped_root.resolve() in roots

    # Allowed: inside DATA_DIR (including not-yet-created leaf)
    inside_data = paths.DATA_DIR / "exports" / "show"
    assert resolve_contained_dir(str(inside_data), global_config=gc) == inside_data.resolve()

    # Allowed: inside mapped local root
    inside_mapped = mapped_root / "Show" / "Exports"
    assert resolve_contained_dir(str(inside_mapped), global_config=gc) == inside_mapped.resolve()

    # Blocked: outside directory
    assert resolve_contained_dir(str(outside), global_config=gc) is None
    assert resolve_contained_dir(str(paths.DATA_DIR / ".." / "outside"), global_config=gc) is None
    assert resolve_contained_dir("", global_config=gc) is None
    assert resolve_contained_dir("   ", global_config=gc) is None
    assert resolve_contained_dir(str(inside_data) + "\x00bad", global_config=gc) is None

    # Blocked: symlink inside an allowed root pointing outside
    escape_link = mapped_root / "escape_link"
    try:
        escape_link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks not supported in this environment")
    assert resolve_contained_dir(str(escape_link), global_config=gc) is None
    assert resolve_contained_dir(str(escape_link / "nested_new"), global_config=gc) is None


def test_put_project_blocks_fallback_aliases_and_validates_auto_export_dir(tmp_path):
    storage.create_project("GuardProj", {"target_language": "Greek"})
    mapped_root = tmp_path / "mapped_root"
    mapped_root.mkdir()
    outside_export = tmp_path / "outside_export"
    outside_media = tmp_path / "outside_media"
    outside_media.mkdir()

    storage.save_global_config(
        {"strict_media_roots": True, "arr_path_mappings": [{"remote": "/tv", "local": str(mapped_root)}]}
    )

    with TestClient(app) as client:
        # 1. External auto_export_dir -> HTTP 400 and no metadata mutation
        res_bad = client.put(
            "/projects/GuardProj",
            json={
                "path": str(outside_media),
                "media_path": str(outside_media),
                "root_folder_path": str(outside_media),
                "series_path": str(outside_media),
                "folder": str(outside_media),
                "settings": {
                    "auto_export_enabled": True,
                    "auto_export_dir": str(outside_export),
                },
            },
        )
        assert res_bad.status_code == 400
        meta_after_bad = storage.load_project_metadata("GuardProj")
        for key in ("path", "media_path", "root_folder_path", "series_path", "folder"):
            assert key not in meta_after_bad
        assert not (meta_after_bad.get("settings") or {}).get("auto_export_dir")

        # 2. Symlink inside allowed root pointing outside -> HTTP 400
        symlink_dir = mapped_root / "bad_link"
        try:
            symlink_dir.symlink_to(outside_media, target_is_directory=True)
        except OSError:
            symlink_dir = None
        if symlink_dir is not None:
            res_sym = client.put(
                "/projects/GuardProj",
                json={
                    "settings": {
                        "auto_export_enabled": True,
                        "auto_export_dir": str(symlink_dir / "subs"),
                    }
                },
            )
            assert res_sym.status_code == 400

        # 3. Valid auto_export_dir under mapped_root -> HTTP 200, fallback aliases still stripped
        valid_mapped_export = mapped_root / "GuardProj" / "exports"
        res_ok_mapped = client.put(
            "/projects/GuardProj",
            json={
                "media_path": str(outside_media),
                "folder": str(outside_media),
                "settings": {
                    "auto_export_enabled": True,
                    "auto_export_dir": str(valid_mapped_export),
                },
            },
        )
        assert res_ok_mapped.status_code == 200
        meta_mapped = storage.load_project_metadata("GuardProj")
        assert "media_path" not in meta_mapped
        assert "folder" not in meta_mapped
        assert meta_mapped["settings"]["auto_export_dir"] == str(valid_mapped_export)

        # 4. Valid auto_export_dir under DATA_DIR -> HTTP 200
        valid_data_export = paths.DATA_DIR / "exports" / "GuardProj"
        res_ok_data = client.put(
            "/projects/GuardProj",
            json={
                "settings": {
                    "auto_export_enabled": True,
                    "auto_export_dir": str(valid_data_export),
                }
            },
        )
        assert res_ok_data.status_code == 200
        assert storage.load_project_metadata("GuardProj")["settings"]["auto_export_dir"] == str(valid_data_export)

        # 5. Clearing auto_export_dir to "" -> HTTP 200
        res_clear = client.put(
            "/projects/GuardProj",
            json={"settings": {"auto_export_enabled": False, "auto_export_dir": ""}},
        )
        assert res_clear.status_code == 200
        assert storage.load_project_metadata("GuardProj")["settings"]["auto_export_dir"] == ""


def test_auto_export_skips_uncontained_dir_and_allows_contained_dirs(tmp_path, caplog):
    outside_dir = tmp_path / "outside_export_dir"
    mapped_root = tmp_path / "mapped_exports"
    mapped_root.mkdir()
    storage.save_global_config(
        {"strict_media_roots": True, "arr_path_mappings": [{"remote": "/remote", "local": str(mapped_root)}]}
    )

    storage.create_project(
        "ExportGuard",
        {
            "target_language": "Greek",
            "settings": {
                "auto_export_enabled": True,
                "auto_export_dir": str(outside_dir),
            },
        },
    )
    storage.save_original_subtitle("ExportGuard", "S01E01", "1\n00:00:01,000 --> 00:00:02,000\nHello\n", "srt")

    # 1. Pre-existing uncontained auto_export_dir in metadata must not create dir or write .srt
    with caplog.at_level(logging.WARNING):
        auto_export_translated_subtitle("ExportGuard", "S01E01", _sample_cues(), {})
    assert not outside_dir.exists()
    assert any("outside allowed roots" in rec.message for rec in caplog.records)

    # 2. Symlink inside allowed root pointing outside must also be skipped
    symlink_export = mapped_root / "escape_export"
    try:
        symlink_export.symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        symlink_export = None
    if symlink_export is not None:
        meta = storage.load_project_metadata("ExportGuard")
        meta["settings"]["auto_export_dir"] = str(symlink_export / "escaped_subdir")
        storage.save_project_metadata("ExportGuard", meta)
        auto_export_translated_subtitle("ExportGuard", "S01E01", _sample_cues(), {})
        assert not (tmp_path / "escaped_subdir").exists()

    # 3. Valid auto_export_dir inside mapped_root exports normally
    valid_export = mapped_root / "ExportGuard"
    meta = storage.load_project_metadata("ExportGuard")
    meta["settings"]["auto_export_dir"] = str(valid_export)
    storage.save_project_metadata("ExportGuard", meta)
    auto_export_translated_subtitle("ExportGuard", "S01E01", _sample_cues(), {})
    assert (valid_export / "S01E01.el.srt").is_file()

    # 4. Valid auto_export_dir inside DATA_DIR exports normally
    valid_data_export = paths.DATA_DIR / "custom_exports"
    meta["settings"]["auto_export_dir"] = str(valid_data_export)
    storage.save_project_metadata("ExportGuard", meta)
    auto_export_translated_subtitle("ExportGuard", "S01E01", _sample_cues(), {})
    assert (valid_data_export / "S01E01.el.srt").is_file()


def test_disk_sync_and_stale_media_skip_uncontained_fallback_dirs_but_keep_arr_path(tmp_path):
    outside_media = tmp_path / "outside_media"
    outside_media.mkdir()
    (outside_media / "Show.S01E01.mkv").write_bytes(b"video")
    (outside_media / "Show.S01E01.el.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nExternal sub\n", encoding="utf-8"
    )

    mapped_root = tmp_path / "allowed_media"
    allowed_show = mapped_root / "AllowedShow"
    allowed_show.mkdir(parents=True)
    allowed_video = allowed_show / "AllowedShow.S01E01.mkv"
    allowed_video.write_bytes(b"video")

    arr_only_dir = tmp_path / "sonarr_direct"
    arr_only_dir.mkdir()
    arr_video = arr_only_dir / "ArrShow.S01E01.mkv"
    arr_video.write_bytes(b"video")

    gc = {"strict_media_roots": True, "arr_path_mappings": [{"remote": "/tv", "local": str(mapped_root)}]}
    storage.save_global_config(gc)

    # Fallback aliases pointing outside are ignored by _get_project_directories & resolve_cross_share_media
    uncontained_meta = {
        "target_language": "Greek",
        "path": str(outside_media),
        "media_path": str(outside_media),
        "root_folder_path": str(outside_media),
        "series_path": str(outside_media),
        "folder": str(outside_media),
    }
    storage.create_project("UncontainedFallback", uncontained_meta)
    svc = DiskSyncService()
    dirs = svc._get_project_directories("UncontainedFallback", uncontained_meta, [], global_config=gc)
    assert all(d.resolve() != outside_media.resolve() for d in dirs)

    stale_meta = {"project_name": "UncontainedFallback", "arr_media_path": "/stale/Show.S01E01.mkv"}
    found_uncontained = resolve_cross_share_media(
        "/stale/Show.S01E01.mkv",
        episode_name="S01E01",
        metadata=stale_meta,
        global_config=gc,
        project_name="UncontainedFallback",
    )
    assert found_uncontained is None

    # Contained fallback alias under mapped_root still works (and skips escaping symlinks inside it)
    escape_sub = allowed_show / "Season 01"
    try:
        escape_sub.symlink_to(outside_media, target_is_directory=True)
    except OSError:
        escape_sub = None
    contained_meta = {"target_language": "Greek", "media_path": str(allowed_show)}
    storage.create_project("ContainedFallback", contained_meta)
    dirs_allowed = svc._get_project_directories("ContainedFallback", contained_meta, [], global_config=gc)
    assert any(d.resolve() == allowed_show.resolve() for d in dirs_allowed)
    if escape_sub is not None:
        assert all(d.resolve() != outside_media.resolve() for d in dirs_allowed)

    found_allowed = resolve_cross_share_media(
        "/stale/AllowedShow.S01E01.mkv",
        episode_name="S01E01",
        metadata={"project_name": "ContainedFallback"},
        global_config=gc,
        project_name="ContainedFallback",
    )
    assert found_allowed == allowed_video.resolve()

    # Server-owned arr_path continues to work even without arr_path_mappings
    arr_meta = {"target_language": "Greek", "arr_path": str(arr_only_dir)}
    storage.create_project("ServerArrPath", arr_meta)
    dirs_arr = svc._get_project_directories("ServerArrPath", arr_meta, [], global_config={})
    assert any(d.resolve() == arr_only_dir.resolve() for d in dirs_arr)

    found_arr = resolve_cross_share_media(
        "/stale/ArrShow.S01E01.mkv",
        episode_name="S01E01",
        metadata={"project_name": "ServerArrPath"},
        global_config={},
        project_name="ServerArrPath",
    )
    assert found_arr == arr_video


def test_canary_local_proof_flow(tmp_path):
    """End-to-end verification of the canary proof flow from the task spec."""
    outside_media_dir = tmp_path / "outside_media_dir"
    outside_media_dir.mkdir()
    (outside_media_dir / "canary_proj.S01E01.el.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nOutside translation\n", encoding="utf-8"
    )
    outside_export_dir = tmp_path / "outside_export_dir"

    storage.save_global_config({"strict_media_roots": True})
    storage.create_project("canary_proj", {"target_language": "Greek"})

    with TestClient(app) as client:
        # Step 1: PUT with external media_path and external auto_export_dir -> rejected with 400
        res_put = client.put(
            "/projects/canary_proj",
            json={
                "media_path": str(outside_media_dir),
                "settings": {
                    "auto_export_enabled": True,
                    "auto_export_dir": str(outside_export_dir),
                },
            },
        )
        assert res_put.status_code == 400

        # Even if client retries without auto_export_dir, media_path is stripped
        res_put2 = client.put(
            "/projects/canary_proj",
            json={"media_path": str(outside_media_dir)},
        )
        assert res_put2.status_code == 200
        assert "media_path" not in storage.load_project_metadata("canary_proj")

        # Step 2: Save episode -> nothing created in outside_export_dir
        res_ep = client.put(
            "/projects/canary_proj/episodes/S01E01",
            json={
                "lang": "el",
                "data": [
                    {
                        "index": 1,
                        "start": "00:00:01,000",
                        "end": "00:00:02,000",
                        "original": "Hello",
                        "translated": "Hello canary",
                    }
                ],
            },
        )
        assert res_ep.status_code == 200
        assert not outside_export_dir.exists()

        # Step 3: Sync disk -> does not scan outside_media_dir
        res_sync = client.post("/projects/canary_proj/sync-disk", json={})
        assert res_sync.status_code == 200
        assert res_sync.json().get("translations_found", 0) == 0


def test_auto_export_dir_is_not_restricted_by_default(tmp_path):
    """Without strict_media_roots, a folder outside every mapping works (no mappings is a documented setup)."""
    export_dir = tmp_path / "Subtitles"
    storage.save_global_config({"arr_path_mappings": []})
    storage.create_project("OpenExport", {"target_language": "Greek"})
    storage.save_original_subtitle("OpenExport", "S01E01", "1\n00:00:01,000 --> 00:00:02,000\nHello\n", "srt")

    with TestClient(app) as client:
        res = client.put(
            "/projects/OpenExport",
            json={"settings": {"auto_export_enabled": True, "auto_export_dir": str(export_dir)}},
        )
    assert res.status_code == 200
    auto_export_translated_subtitle("OpenExport", "S01E01", _sample_cues(), {})
    assert (export_dir / "S01E01.el.srt").is_file()
