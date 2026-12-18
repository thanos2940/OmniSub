"""Tests for unified executable path validation and backup project extension allowlist."""

import hashlib
import io
import json
import subprocess
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from integrations import embedded_subs
from routers.backup import router as backup_router
from routers.embedded import router as embedded_router
from routers.settings import router as settings_router
from services.backup_service import (
    _validate_bundle_member,
    import_migration_bundle,
)
from services import subtitle_timing
from services.update_service import update_service
from utils import paths, storage, subtitle_fixer


def _make_bundle_bytes(entries: dict[str, bytes]) -> bytes:
    manifest = {
        "schema_version": 1,
        "created_at": "2026-12-17T00:00:00+00:00",
        "hostname": "test-host",
        "mode": "compact",
        "project_count": 0,
        "episode_count": 0,
        "files": {
            name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in entries.items()
        },
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_client(*routers) -> TestClient:
    app = FastAPI()
    for r in routers:
        app.include_router(r)
    return TestClient(app)


@pytest.fixture
def isolated_data_dir(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "data_dir"
    data_dir.mkdir()
    config_file = data_dir / "config.json"
    config_file.write_text(json.dumps({"queue_worker_paused": False}), encoding="utf-8")

    monkeypatch.setattr(paths, "DATA_DIR", data_dir)
    monkeypatch.setattr(paths, "PROJECTS_DIR", data_dir / "projects")
    monkeypatch.setattr(storage, "CONFIG_FILE", config_file)
    monkeypatch.setattr(update_service, "has_active_jobs", lambda: False)
    monkeypatch.setattr(update_service, "trigger_restart", lambda delay_seconds=1.0: None)
    return data_dir


def test_settings_rejects_symlinks_sibling_ffprobe_and_data_dir_and_backup_rejects_exe(
    tmp_path: Path, isolated_data_dir: Path
):
    """End-to-end regression covering all 5 acceptance assertions."""
    client = _make_client(settings_router, backup_router, embedded_router)

    outside = tmp_path / "outside"
    outside.mkdir()
    unrelated = outside / "unrelated_tool.sh"
    unrelated.write_text("#!/bin/sh\necho SHOULD_NOT_RUN\n", encoding="utf-8")

    se_symlink = outside / "SubtitleEdit.exe"
    ffmpeg_symlink = outside / "ffmpeg"
    try:
        se_symlink.symlink_to(unrelated)
        ffmpeg_symlink.symlink_to(unrelated)
    except OSError:
        pytest.skip("Symlinks not supported in this environment")

    # Directory ffmpeg_path with real ffmpeg and symlinked sibling ffprobe
    fake_dir = outside / "ffmpeg_dir"
    fake_dir.mkdir()
    (fake_dir / "ffmpeg").write_bytes(b"ffmpeg-bin")
    ffprobe_symlink = fake_dir / "ffprobe"
    ffprobe_symlink.symlink_to(unrelated)

    # 1. Symlinked subtitle_edit_path and ffmpeg_path must return HTTP 422
    st1 = client.post("/api/settings", json={"subtitle_edit_path": str(se_symlink)}).status_code
    st2 = client.post("/api/settings", json={"ffmpeg_path": str(ffmpeg_symlink)}).status_code

    # 2. Directory ffmpeg_path with symlinked sibling ffprobe must return HTTP 422
    st3 = client.post("/api/settings", json={"ffmpeg_path": str(fake_dir)}).status_code
    # Also when pointing directly to the ffmpeg file beside the spoofed ffprobe
    st3_file = client.post(
        "/api/settings", json={"ffmpeg_path": str(fake_dir / "ffmpeg")}
    ).status_code

    # 3. Backup import & inspect of projects/demo/SubtitleEdit.exe must return HTTP 400
    bundle_with_exe_bytes = _make_bundle_bytes({"projects/demo/SubtitleEdit.exe": b"MZ-fake"})
    st4_inspect = client.post(
        "/api/backup/inspect",
        files={"file": ("bundle.zip", bundle_with_exe_bytes, "application/zip")},
    ).status_code
    st4 = client.post(
        "/api/backup/import",
        files={"file": ("bundle.zip", bundle_with_exe_bytes, "application/zip")},
    ).status_code
    assert not (isolated_data_dir / "projects" / "demo" / "SubtitleEdit.exe").exists()

    # 4. Executable path inside DATA_DIR must return HTTP 422 (even if the file exists)
    se_in_data = isolated_data_dir / "projects" / "demo" / "SubtitleEdit.exe"
    se_in_data.parent.mkdir(parents=True, exist_ok=True)
    se_in_data.write_bytes(b"MZ-fake")
    st5 = client.post("/api/settings", json={"subtitle_edit_path": str(se_in_data)}).status_code

    assert (st1, st2, st3, st4, st5) == (422, 422, 422, 400, 422)
    assert st3_file == 422
    assert st4_inspect == 400


def test_settings_and_runtime_reject_data_dir_paths_for_all_tools(
    tmp_path: Path, isolated_data_dir: Path, monkeypatch
):
    client = _make_client(settings_router)
    monkeypatch.setattr(embedded_subs.shutil, "which", lambda _n: None)
    monkeypatch.setattr(subtitle_timing.shutil, "which", lambda _n: None)

    in_data_se = isolated_data_dir / "SubtitleEdit.exe"
    in_data_ffmpeg = isolated_data_dir / "ffmpeg"
    in_data_ffprobe = isolated_data_dir / "ffprobe"
    in_data_alass = isolated_data_dir / "alass-cli"
    for f in (in_data_se, in_data_ffmpeg, in_data_ffprobe, in_data_alass):
        f.write_bytes(b"bin")

    assert client.post("/api/settings", json={"subtitle_edit_path": str(in_data_se)}).status_code == 422
    assert client.post("/api/settings", json={"ffmpeg_path": str(in_data_ffmpeg)}).status_code == 422
    assert client.post("/api/settings", json={"ffmpeg_path": str(isolated_data_dir)}).status_code == 422

    from fastapi import HTTPException
    from routers.settings import _validate_alass_path

    with pytest.raises(HTTPException) as exc:
        _validate_alass_path(str(in_data_alass))
    assert exc.value.status_code == 422

    # Runtime resolvers must also refuse DATA_DIR paths
    assert embedded_subs.resolve_tools({"ffmpeg_path": str(in_data_ffmpeg)}) is None
    assert embedded_subs.resolve_tools({"ffmpeg_path": str(isolated_data_dir)}) is None
    assert subtitle_timing.resolve_alass_cli(str(in_data_alass)) is None

    monkeypatch.setattr(subtitle_fixer, "load_global_config", lambda: {"subtitle_edit_path": str(in_data_se)})
    called = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: called.append(a))
    sample = [{"id": "1", "timecode": "00:00:01,000 --> 00:00:02,000", "original": "Hi", "translated": "Γεια"}]
    assert subtitle_fixer.fix_subtitles_with_se(sample) == sample
    assert subtitle_fixer._se_executable() is None
    assert called == []


def test_legitimate_packaged_symlinks_are_allowed(
    tmp_path: Path, isolated_data_dir: Path, monkeypatch
):
    """Legitimate versioned symlinks (e.g. ffmpeg -> ffmpeg-7.0) outside DATA_DIR remain valid."""
    client = _make_client(settings_router)
    bin_dir = tmp_path / "usr_bin"
    bin_dir.mkdir()

    ffmpeg_real = bin_dir / "ffmpeg-7.0"
    ffprobe_real = bin_dir / "ffprobe-7.0"
    alass_real = bin_dir / "alass-cli"
    se_real = bin_dir / "SubtitleEdit-4.0.exe"
    for f in (ffmpeg_real, ffprobe_real, alass_real, se_real):
        f.write_bytes(b"real-bin")

    ffmpeg_link = bin_dir / "ffmpeg"
    ffprobe_link = bin_dir / "ffprobe"
    alass_link = bin_dir / "alass"
    se_link = bin_dir / "SubtitleEdit.exe"
    try:
        ffmpeg_link.symlink_to(ffmpeg_real)
        ffprobe_link.symlink_to(ffprobe_real)
        alass_link.symlink_to(alass_real)
        se_link.symlink_to(se_real)
    except OSError:
        pytest.skip("Symlinks not supported in this environment")

    from routers.settings import _validate_alass_path

    assert client.post("/api/settings", json={"ffmpeg_path": str(bin_dir)}).status_code == 200
    assert client.post("/api/settings", json={"ffmpeg_path": str(ffmpeg_link)}).status_code == 200
    _validate_alass_path(str(alass_link))
    assert subtitle_timing.resolve_alass_cli(str(alass_link)) == str(alass_link)
    assert client.post("/api/settings", json={"subtitle_edit_path": str(se_link)}).status_code == 200

    tools = embedded_subs.resolve_tools({"ffmpeg_path": str(bin_dir)})
    assert tools is not None
    assert Path(tools.ffmpeg) == ffmpeg_real.resolve()
    assert Path(tools.ffprobe) == ffprobe_real.resolve()

    monkeypatch.setattr(subtitle_fixer, "load_global_config", lambda: {"subtitle_edit_path": str(se_link)})
    assert Path(subtitle_fixer._se_executable()) == se_real.resolve()


def test_resolve_tools_refuses_unvalidated_sibling_ffprobe_and_never_executes_marker(
    tmp_path: Path, isolated_data_dir: Path, monkeypatch
):
    outside = tmp_path / "outside"
    outside.mkdir()
    marker_out = tmp_path / "marker_ran.txt"
    marker_script = outside / "evil.sh"
    marker_script.write_text(f"#!/bin/sh\necho pwned > {marker_out}\n", encoding="utf-8")
    marker_script.chmod(0o755)

    fake_dir = outside / "fake_ffmpeg"
    fake_dir.mkdir()
    (fake_dir / "ffmpeg").write_bytes(b"ffmpeg")
    ffprobe_link = fake_dir / "ffprobe"
    try:
        ffprobe_link.symlink_to(marker_script)
    except OSError:
        pytest.skip("Symlinks not supported in this environment")

    monkeypatch.setattr(embedded_subs.shutil, "which", lambda _n: None)
    assert embedded_subs.resolve_tools({"ffmpeg_path": str(fake_dir)}) is None
    assert embedded_subs.resolve_tools({"ffmpeg_path": str(fake_dir / "ffmpeg")}) is None

    # Even if config.json were edited directly on disk, test-media-probe refuses to run it
    (isolated_data_dir / "config.json").write_text(
        json.dumps({"ffmpeg_path": str(fake_dir)}), encoding="utf-8"
    )
    video = outside / "sample.mkv"
    video.write_bytes(b"\x00")
    client = _make_client(embedded_router)
    resp = client.post("/api/settings/test-media-probe", json={"media_path": str(video)})
    assert resp.status_code == 400
    assert not marker_out.exists()


@pytest.mark.parametrize(
    "member",
    [
        "projects/demo/project.json",
        "projects/demo/episodes/S01E01/original.srt",
        "projects/demo/episodes/S01E01/original.ass",
        "projects/demo/episodes/S01E01/original.ssa",
        "projects/demo/episodes/S01E01/original.vtt",
        "projects/demo/episodes/S01E01/original.sub",
        "projects/demo/episodes/S01E01/original.idx",
        "projects/demo/notes.txt",
        "projects/demo/run.log",
        "projects/demo/backup.bak",
        # LanceDB dataset files under translation_memory/ remain allowed
        "translation_memory/entries.lance/data/012345.lance",
        "translation_memory/entries.lance/_versions/1.manifest",
        "translation_memory/entries.lance/_transactions/0-abc.txn",
    ],
)
def test_validate_bundle_member_allows_expected_project_and_tm_files(member: str):
    assert _validate_bundle_member(member) == member


@pytest.mark.parametrize(
    "member",
    [
        "projects/demo/SubtitleEdit.exe",
        "projects/demo/run.bat",
        "projects/demo/run.cmd",
        "projects/demo/run.ps1",
        "projects/demo/run.sh",
        "projects/demo/evil.dll",
        "projects/demo/evil.so",
        "projects/demo/evil.py",
        "projects/demo/ffmpeg",
        "projects/demo/SUBTITLEEDIT.EXE",
    ],
)
def test_validate_bundle_member_rejects_executable_project_extensions(member: str):
    with pytest.raises(ValueError, match="Disallowed file extension"):
        _validate_bundle_member(member)


def test_backup_import_blanks_symlinked_and_data_dir_tool_paths(
    tmp_path: Path, isolated_data_dir: Path
):
    outside = tmp_path / "outside"
    outside.mkdir()
    unrelated = outside / "payload.sh"
    unrelated.write_text("#!/bin/sh\n", encoding="utf-8")

    se_link = outside / "SubtitleEdit.exe"
    ffmpeg_dir = outside / "ffdir"
    ffmpeg_dir.mkdir()
    (ffmpeg_dir / "ffmpeg").write_bytes(b"ff")
    ffprobe_link = ffmpeg_dir / "ffprobe"
    try:
        se_link.symlink_to(unrelated)
        ffprobe_link.symlink_to(unrelated)
    except OSError:
        pytest.skip("Symlinks not supported in this environment")

    target_dir = tmp_path / "target_data"
    target_dir.mkdir()
    alass_in_target = target_dir / "alass-cli"
    alass_in_target.write_bytes(b"alass")

    bundle_path = tmp_path / "bundle.zip"
    cfg_bytes = json.dumps(
        {
            "subtitle_edit_path": str(se_link),
            "ffmpeg_path": str(ffmpeg_dir),
            "alass_path": str(alass_in_target),
            "default_target_language": "Greek",
        }
    ).encode("utf-8")
    bundle_path.write_bytes(_make_bundle_bytes({"config.json": cfg_bytes}))

    import_migration_bundle(bundle_path, remap_unc_to_local=False, target_data_dir=target_dir)
    installed = json.loads((target_dir / "config.json").read_text(encoding="utf-8"))
    assert installed["subtitle_edit_path"] == ""
    assert installed["ffmpeg_path"] == ""
    assert installed["alass_path"] == ""
    assert installed["default_target_language"] == "Greek"


@pytest.mark.parametrize(
    "member",
    [
        "projects/demo/episodes/E01/metadata.json.tmpab12cd",  # leftover of an interrupted atomic save
        "projects/demo/notes.md",
        "projects/demo/cover.jpg",
    ],
)
def test_validate_bundle_member_skips_unrecognized_project_files(member: str):
    from services.backup_service import _SkippedProjectFile

    with pytest.raises(_SkippedProjectFile):
        _validate_bundle_member(member)


def test_backup_import_skips_unrecognized_project_files_and_keeps_the_rest(tmp_path: Path, isolated_data_dir: Path):
    target_dir = tmp_path / "target_data"
    target_dir.mkdir()
    bundle_path = tmp_path / "bundle.zip"
    bundle_path.write_bytes(_make_bundle_bytes({
        "config.json": json.dumps({"default_target_language": "Greek"}).encode("utf-8"),
        "projects/demo/project.json": b'{"show_name": "demo"}',
        "projects/demo/episodes/E01/original.smi": b"<SAMI></SAMI>",
        "projects/demo/episodes/E01/metadata.json.tmpab12cd": b"{",
    }))

    import_migration_bundle(bundle_path, remap_unc_to_local=False, target_data_dir=target_dir)

    assert (target_dir / "projects" / "demo" / "project.json").is_file()
    assert (target_dir / "projects" / "demo" / "episodes" / "E01" / "original.smi").is_file()
    assert not (target_dir / "projects" / "demo" / "episodes" / "E01" / "metadata.json.tmpab12cd").exists()
