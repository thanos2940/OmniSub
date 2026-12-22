"""Unit and Integration Tests for Omnisub Backup, Migration & CLI."""

import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers.backup import router as backup_router
from services.backup_service import (
    _extract_bundle,
    _install_staged,
    _validate_bundle_member,
    create_migration_bundle,
    get_backup_estimate,
    import_migration_bundle,
    inspect_migration_bundle,
    keep_target_server_settings,
    normalize_path_for_local_server,
)


@pytest.fixture
def sample_data_dir(tmp_path: Path) -> Path:
    """Fixture creating a realistic Omnisub data directory structure."""
    data_dir = tmp_path / "omnisub_data"
    data_dir.mkdir(parents=True)

    # 1. Config & State
    cfg = {
        "gemini_api_key": "obfuscated_dummy_key",
        "arr_path_mappings": [
            {
                "remote": r"\\Morpiceserver\e\Shows",
                "local": r"\\Morpiceserver\e\Shows",
            }
        ],
    }
    (data_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    (data_dir / "rate_limiter_state.json").write_text(
        json.dumps({"tokens": 100}), encoding="utf-8"
    )

    # 2. SQLite Databases
    # omnisub.db with WAL mode
    db_file = data_dir / "omnisub.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE translation_queue (id TEXT PRIMARY KEY, project_name TEXT)")
    conn.execute("INSERT INTO translation_queue VALUES ('q1', 'Attack on Titan')")
    conn.commit()
    conn.close()

    # autopilot.db
    ap_db = data_dir / "autopilot.db"
    conn = sqlite3.connect(str(ap_db))
    conn.execute(
        "CREATE TABLE items (id TEXT PRIMARY KEY, media_path TEXT, outputs TEXT)"
    )
    conn.execute(
        "INSERT INTO items VALUES ('item1', ?, ?)",
        (
            r"\\Morpiceserver\e\Shows\Attack on Titan\S01E01.mkv",
            json.dumps({"srt": r"\\Morpiceserver\e\Shows\Attack on Titan\S01E01.el.srt"}),
        ),
    )
    conn.commit()
    conn.close()

    # subtitle_ownership.db
    own_db = data_dir / "subtitle_ownership.db"
    conn = sqlite3.connect(str(own_db))
    conn.execute(
        "CREATE TABLE owned_files ("
        "path TEXT PRIMARY KEY, display_path TEXT, sha1 TEXT, size INTEGER, "
        "project_name TEXT, episode_name TEXT, written_at TEXT)"
    )
    conn.execute(
        "INSERT INTO owned_files VALUES (?, ?, 'fake_sha1', 1024, 'Attack on Titan', 'S01E01', '2026-10-18T00:00:00Z')",
        (
            r"\\morpiceserver\e\shows\attack on titan\s01e01.el.srt",
            r"\\Morpiceserver\e\Shows\Attack on Titan\S01E01.el.srt",
        ),
    )
    conn.commit()
    conn.close()

    # 3. Translation Memory
    tm_dir = data_dir / "translation_memory"
    tm_dir.mkdir()
    (tm_dir / "el_en.json").write_text(json.dumps({"Hello": "Γεια"}), encoding="utf-8")

    # 4. Projects & Episodes
    proj_dir = data_dir / "projects" / "Attack on Titan"
    ep_dir = proj_dir / "episodes" / "S01E01"
    ep_dir.mkdir(parents=True)

    (proj_dir / "project.json").write_text(
        json.dumps({"title": "Attack on Titan"}), encoding="utf-8"
    )
    (proj_dir / "glossary.json").write_text(
        json.dumps({"Titan": "Τιτάνας"}), encoding="utf-8"
    )

    metadata = {
        "arr_media_path": r"\\Morpiceserver\e\Shows\Attack on Titan\S01E01.mkv",
        "arr_sub_path": r"\\Morpiceserver\e\Shows\Attack on Titan\S01E01.en.srt",
        "arr_target_path": r"\\Morpiceserver\e\Shows\Attack on Titan\S01E01.el.srt",
        "arr_targets": [
            {"target_path": r"\\Morpiceserver\e\Shows\Attack on Titan\S01E01.el.srt"}
        ],
    }
    (ep_dir / "metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    (ep_dir / "data.json").write_text(
        json.dumps([{"index": 1, "text": "Shingeki"}]), encoding="utf-8"
    )
    (ep_dir / "original.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\nHello\n", encoding="utf-8")
    (ep_dir / "original_backup.srt").write_text("backup srt content", encoding="utf-8")

    # Workspace & backup files that should be excluded
    ws_dir = ep_dir / "agent_workspace"
    ws_dir.mkdir()
    (ws_dir / "temp.log").write_text("temporary log", encoding="utf-8")
    (ep_dir / "metadata.json.bak").write_text("backup content", encoding="utf-8")

    return data_dir


def test_backup_estimate(sample_data_dir: Path):
    """Verify get_backup_estimate accurately walks projects, episodes, and databases."""
    est = get_backup_estimate(data_dir=sample_data_dir)

    assert est["project_count"] == 1
    assert est["episode_count"] == 1
    assert est["has_translation_memory"] is True
    assert "omnisub.db" in est["databases"]
    assert "autopilot.db" in est["databases"]
    assert "subtitle_ownership.db" in est["databases"]

    # compact should exclude original.srt, so full_bytes must be strictly greater than compact_bytes
    assert est["full_bytes_estimate"] > est["compact_bytes_estimate"]
    diff = est["full_bytes_estimate"] - est["compact_bytes_estimate"]
    orig_size = (sample_data_dir / "projects/Attack on Titan/episodes/S01E01/original.srt").stat().st_size
    orig_bak_size = (sample_data_dir / "projects/Attack on Titan/episodes/S01E01/original_backup.srt").stat().st_size
    assert diff == orig_size + orig_bak_size


def test_compact_vs_full_export(sample_data_dir: Path, tmp_path: Path):
    """Verify compact mode excludes original.* while full mode includes them."""
    compact_zip = tmp_path / "compact.zip"
    full_zip = tmp_path / "full.zip"

    create_migration_bundle(output_path=compact_zip, mode="compact", data_dir=sample_data_dir)
    create_migration_bundle(output_path=full_zip, mode="full", data_dir=sample_data_dir)

    with zipfile.ZipFile(compact_zip, "r") as zf:
        names = zf.namelist()
        assert "manifest.json" in names
        assert "config.json" in names
        assert "databases/omnisub.db" in names
        assert "databases/autopilot.db" in names
        assert "databases/subtitle_ownership.db" in names
        assert "projects/Attack on Titan/project.json" in names
        assert "projects/Attack on Titan/glossary.json" in names
        assert "projects/Attack on Titan/episodes/S01E01/metadata.json" in names
        assert "projects/Attack on Titan/episodes/S01E01/data.json" in names

        # compact exclusions
        assert "projects/Attack on Titan/episodes/S01E01/original.srt" not in names
        assert "projects/Attack on Titan/episodes/S01E01/original_backup.srt" not in names
        assert not any("agent_workspace" in n for n in names)
        assert not any(n.endswith(".bak") for n in names)

    with zipfile.ZipFile(full_zip, "r") as zf:
        names = zf.namelist()
        assert "projects/Attack on Titan/episodes/S01E01/original.srt" in names
        assert "projects/Attack on Titan/episodes/S01E01/original_backup.srt" in names
        assert not any("agent_workspace" in n for n in names)
        assert not any(n.endswith(".bak") for n in names)


def test_online_sqlite_backup_consistency_and_sha256(sample_data_dir: Path, tmp_path: Path):
    """Verify SQLite backup is WAL-safe, consistent, and passes inspect checksum verification."""
    bundle_zip = tmp_path / "backup.zip"
    create_migration_bundle(output_path=bundle_zip, mode="compact", data_dir=sample_data_dir, include_tm=True)

    # inspect_migration_bundle must verify all sha256 checksums successfully
    inspection = inspect_migration_bundle(bundle_zip)
    assert inspection["valid"] is True
    manifest = inspection["manifest"]
    assert manifest["project_count"] == 1
    assert manifest["episode_count"] == 1
    assert "databases/omnisub.db" in manifest["files"]

    # Verify extracted DB is healthy
    with zipfile.ZipFile(bundle_zip, "r") as zf:
        zf.extract("databases/omnisub.db", tmp_path / "extracted")

    extracted_db = tmp_path / "extracted" / "databases" / "omnisub.db"
    conn = sqlite3.connect(str(extracted_db))
    rows = conn.execute("SELECT project_name FROM translation_queue").fetchall()
    assert rows == [("Attack on Titan",)]
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    assert integrity == "ok"
    conn.close()


def test_corrupt_zip_and_bad_checksum_rejection(sample_data_dir: Path, tmp_path: Path):
    """Verify corrupt bundle or bad checksum is rejected without modifying target directory."""
    bundle_zip = tmp_path / "tampered.zip"
    create_migration_bundle(output_path=bundle_zip, mode="compact", data_dir=sample_data_dir, include_tm=True)

    # 1. Tamper with manifest by putting a bogus checksum
    with zipfile.ZipFile(bundle_zip, "r") as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        files = {name: zf.read(name) for name in zf.namelist() if name != "manifest.json"}

    first_file = next(iter(manifest["files"]))
    manifest["files"][first_file]["sha256"] = "0" * 64

    with zipfile.ZipFile(bundle_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        for name, content in files.items():
            zf.writestr(name, content)

    # inspect must raise ValueError
    with pytest.raises(ValueError, match="Checksum mismatch"):
        inspect_migration_bundle(bundle_zip)

    # import must reject before modifying target directory
    target_dir = tmp_path / "target_dir"
    target_dir.mkdir()
    canary = target_dir / "target_marker.txt"
    canary.write_text("untouched")

    with pytest.raises(ValueError, match="Checksum mismatch"):
        import_migration_bundle(bundle_zip, target_data_dir=target_dir)

    assert canary.read_text() == "untouched"
    assert not (target_dir / "config.json").exists()


def test_normalize_path_for_local_server():
    """Verify path normalization, prefix replacements, and UNC share conversion."""
    # 1. Standard UNC drive share
    unc_path = r"\\Morpiceserver\e\Shows\Attack on Titan\S01E01.mkv"
    assert normalize_path_for_local_server(unc_path, remap_unc_to_local=True) == (
        r"E:\Shows\Attack on Titan\S01E01.mkv"
    )

    # 2. Forward-slash UNC path
    forward_unc = "//Morpiceserver/e/Shows/Attack on Titan/S01E01.mkv"
    assert normalize_path_for_local_server(forward_unc, remap_unc_to_local=True) == (
        r"E:\Shows\Attack on Titan\S01E01.mkv"
    )

    # 3. Administrative UNC share with dollar sign
    admin_unc = r"\\Morpiceserver\e$\Shows\Attack on Titan\S01E01.mkv"
    assert normalize_path_for_local_server(admin_unc, remap_unc_to_local=True) == (
        r"E:\Shows\Attack on Titan\S01E01.mkv"
    )

    # 4. Bare root UNC share
    root_unc = r"\\Morpiceserver\e"
    assert normalize_path_for_local_server(root_unc, remap_unc_to_local=True) == "E:\\"

    # 5. Non-drive UNC share (remains unchanged when no explicit replacement matches)
    share_unc = r"\\nas\mediashare\movie.mkv"
    assert normalize_path_for_local_server(share_unc, remap_unc_to_local=True) == share_unc

    # 6. Explicit path replacement
    replacements = [{"from": r"\\nas\mediashare", "to": r"M:\Media"}]
    assert normalize_path_for_local_server(
        share_unc, remap_unc_to_local=True, path_replacements=replacements
    ) == r"M:\Media\movie.mkv"

    # 7. Local path unchanged
    local_path = r"D:\Media\Video.mkv"
    assert normalize_path_for_local_server(local_path, remap_unc_to_local=True) == local_path


def test_import_remap_unc_to_local_all_locations(sample_data_dir: Path, tmp_path: Path):
    """Verify import restores data, creates pre-import backups, and remaps all paths."""
    bundle_zip = tmp_path / "bundle.zip"
    create_migration_bundle(output_path=bundle_zip, mode="compact", data_dir=sample_data_dir, include_tm=True)

    target_dir = tmp_path / "imported_server_dir"
    target_dir.mkdir()

    # Pre-populate target dir with existing config.json and omnisub.db to test .pre_import.bak creation
    (target_dir / "config.json").write_text(json.dumps({"old": "config"}), encoding="utf-8")
    old_db = target_dir / "omnisub.db"
    conn = sqlite3.connect(str(old_db))
    conn.execute("CREATE TABLE old_table (x INTEGER)")
    conn.commit()
    conn.close()

    summary = import_migration_bundle(
        zip_path=bundle_zip,
        remap_unc_to_local=True,
        target_data_dir=target_dir,
    )

    # Verify summary
    assert summary["status"] == "success"
    assert summary["projects_restored"] == 1
    assert summary["episodes_restored"] == 1
    assert summary["paths_remapped"] > 0
    assert summary["restart_required"] is True

    # 1. Verify safety backups
    assert (target_dir / "config.json.pre_import.bak").is_file()
    assert (target_dir / "omnisub.db.pre_import.bak").is_file()

    # 2. Verify config.json remapping
    new_cfg = json.loads((target_dir / "config.json").read_text(encoding="utf-8"))
    assert new_cfg["arr_path_mappings"][0]["local"] == r"E:\Shows"

    # 3. Verify metadata.json remapping
    ep_meta_file = target_dir / "projects/Attack on Titan/episodes/S01E01/metadata.json"
    ep_meta = json.loads(ep_meta_file.read_text(encoding="utf-8"))
    assert ep_meta["arr_media_path"] == r"E:\Shows\Attack on Titan\S01E01.mkv"
    assert ep_meta["arr_sub_path"] == r"E:\Shows\Attack on Titan\S01E01.en.srt"
    assert ep_meta["arr_target_path"] == r"E:\Shows\Attack on Titan\S01E01.el.srt"
    assert ep_meta["arr_targets"][0]["target_path"] == r"E:\Shows\Attack on Titan\S01E01.el.srt"

    # 4. Verify autopilot.db remapping
    conn = sqlite3.connect(str(target_dir / "autopilot.db"))
    row = conn.execute("SELECT media_path, outputs FROM items WHERE id='item1'").fetchone()
    assert row[0] == r"E:\Shows\Attack on Titan\S01E01.mkv"
    outputs = json.loads(row[1])
    assert outputs["srt"] == r"E:\Shows\Attack on Titan\S01E01.el.srt"
    conn.close()

    # 5. Verify subtitle_ownership.db remapping
    conn = sqlite3.connect(str(target_dir / "subtitle_ownership.db"))
    row = conn.execute("SELECT path, display_path FROM owned_files").fetchone()
    assert r"e:\shows\attack on titan\s01e01.el.srt" in row[0].lower()
    assert row[1] == r"E:\Shows\Attack on Titan\S01E01.el.srt"
    conn.close()


def test_cli_migrate_server_roundtrip(sample_data_dir: Path, tmp_path: Path):
    """Verify scripts/migrate_server.py CLI export, inspect, and import commands."""
    cli_script = Path(__file__).resolve().parent.parent.parent / "scripts" / "migrate_server.py"
    assert cli_script.is_file()

    bundle_path = tmp_path / "cli_backup.zip"
    target_data_dir = tmp_path / "cli_target_data"

    # 1. CLI Export
    res = subprocess.run(
        [
            sys.executable,
            str(cli_script),
            "export",
            "--output",
            str(bundle_path),
            "--mode",
            "compact",
            "--data-dir",
            str(sample_data_dir),
        ],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Export CLI failed:\nStdout: {res.stdout}\nStderr: {res.stderr}"
    assert bundle_path.is_file()

    # 2. CLI Inspect
    res = subprocess.run(
        [sys.executable, str(cli_script), "inspect", "--input", str(bundle_path)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Inspect CLI failed:\nStdout: {res.stdout}\nStderr: {res.stderr}"
    assert "Bundle integrity VERIFIED" in res.stdout

    # 3. CLI Import
    res = subprocess.run(
        [
            sys.executable,
            str(cli_script),
            "import",
            "--input",
            str(bundle_path),
            "--remap-unc-to-local",
            "--target-dir",
            str(target_data_dir),
        ],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Import CLI failed:\nStdout: {res.stdout}\nStderr: {res.stderr}"
    assert "Import completed successfully" in res.stdout

    # Verify target directory has imported data
    assert (target_data_dir / "config.json").is_file()
    assert (target_data_dir / "projects/Attack on Titan/project.json").is_file()


def test_router_backup_endpoints(sample_data_dir: Path, monkeypatch):
    """Verify FastAPI backup endpoints (/api/backup/estimate, export, inspect, import)."""
    from utils import paths

    monkeypatch.setattr(paths, "DATA_DIR", sample_data_dir)
    monkeypatch.setattr(paths, "PROJECTS_DIR", sample_data_dir / "projects")
    # The import is refused while work is in flight; jobs other tests left in this process do not count here.
    from services.update_service import update_service
    monkeypatch.setattr(update_service, "has_active_jobs", lambda: False)
    restarts = []
    monkeypatch.setattr(update_service, "trigger_restart", lambda delay_seconds=1.0: restarts.append(delay_seconds))

    app = FastAPI()
    app.include_router(backup_router)
    client = TestClient(app)

    # 1. GET /api/backup/estimate
    resp = client.get("/api/backup/estimate")
    assert resp.status_code == 200
    data = resp.json()
    assert data["project_count"] == 1
    assert data["episode_count"] == 1

    # 2. GET /api/backup/export
    resp = client.get("/api/backup/export?mode=compact")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    zip_bytes = resp.content
    assert len(zip_bytes) > 0

    # 3. POST /api/backup/inspect
    resp = client.post(
        "/api/backup/inspect",
        files={"file": ("backup.zip", zip_bytes, "application/zip")},
    )
    assert resp.status_code == 200
    inspect_data = resp.json()
    assert inspect_data["valid"] is True
    assert inspect_data["manifest"]["project_count"] == 1

    # 4. POST /api/backup/import
    resp = client.post(
        "/api/backup/import",
        files={"file": ("backup.zip", zip_bytes, "application/zip")},
        data={"remap_unc_to_local": "true", "path_replacements_json": "[]"},
    )
    assert resp.status_code == 200
    import_data = resp.json()
    assert import_data["status"] == "success"
    assert import_data["projects_restored"] == 1
    assert restarts == [1.5]


def test_import_replaces_a_live_wal_database_consistently(sample_data_dir: Path, tmp_path: Path):
    """The server keeps omnisub.db open (WAL) while a bundle is imported: no stale WAL content survives."""
    bundle_zip = tmp_path / "bundle.zip"
    create_migration_bundle(output_path=bundle_zip, mode="full", data_dir=sample_data_dir)
    target_dir = tmp_path / "live_server"
    target_dir.mkdir()

    live = sqlite3.connect(str(target_dir / "omnisub.db"))
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("CREATE TABLE stale (x INTEGER)")
    live.executemany("INSERT INTO stale VALUES (?)", [(i,) for i in range(500)])
    live.commit()  # sits in omnisub.db-wal, not checkpointed
    try:
        import_migration_bundle(zip_path=bundle_zip, remap_unc_to_local=True, target_data_dir=target_dir)
        seen_live = {r[0] for r in live.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        live.close()

    fresh = sqlite3.connect(str(target_dir / "omnisub.db"))
    try:
        assert fresh.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        seen_fresh = {r[0] for r in fresh.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert fresh.execute("SELECT project_name FROM translation_queue").fetchall() == [("Attack on Titan",)]
    finally:
        fresh.close()
    assert "stale" not in seen_live and "stale" not in seen_fresh
    assert "translation_queue" in seen_live

    snap = sqlite3.connect(str(target_dir / "omnisub.db.pre_import.bak"))
    try:
        assert snap.execute("SELECT COUNT(*) FROM stale").fetchone()[0] == 500
    finally:
        snap.close()
    assert not any(p.name.startswith(".migration_import_") for p in target_dir.iterdir())


def test_import_swaps_translation_memory_instead_of_merging(sample_data_dir: Path, tmp_path: Path):
    """Two LanceDB datasets must never be mixed: the old one is set aside whole."""
    bundle_zip = tmp_path / "bundle.zip"
    create_migration_bundle(output_path=bundle_zip, mode="compact", data_dir=sample_data_dir, include_tm=True)
    target_dir = tmp_path / "server_with_tm"
    stale = target_dir / "translation_memory" / "old_show_el.lance" / "data" / "fragment.lance"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"old")

    import_migration_bundle(zip_path=bundle_zip, target_data_dir=target_dir)

    assert not (target_dir / "translation_memory" / "old_show_el.lance").exists()
    assert (target_dir / "translation_memory").is_dir()
    assert (target_dir / "translation_memory.pre_import.bak" / "old_show_el.lance" / "data" / "fragment.lance").is_file()


def test_one_time_download_link(sample_data_dir: Path, monkeypatch):
    """The browser downloads through a link minted by an authenticated call; the link works once."""
    from utils import paths

    monkeypatch.setattr(paths, "DATA_DIR", sample_data_dir)
    monkeypatch.setattr(paths, "PROJECTS_DIR", sample_data_dir / "projects")
    # The import is refused while work is in flight; jobs other tests left in this process do not count here.
    from services.update_service import update_service
    monkeypatch.setattr(update_service, "has_active_jobs", lambda: False)
    restarts = []
    monkeypatch.setattr(update_service, "trigger_restart", lambda delay_seconds=1.0: restarts.append(delay_seconds))
    app = FastAPI()
    app.include_router(backup_router)
    client = TestClient(app)

    assert client.post("/api/backup/export-link?mode=everything").status_code == 400
    link = client.post("/api/backup/export-link").json()
    assert link["mode"] == "full"

    resp = client.get(link["url"])
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert "projects/Attack on Titan/episodes/S01E01/original.srt" in zf.namelist()

    assert client.get(link["url"]).status_code == 404  # used up


def test_download_link_path_is_exempt_from_the_api_key_gate():
    import main
    assert "/api/backup/download/abc".startswith(main._AUTH_EXEMPT_PREFIXES)
    assert not "/api/backup/export".startswith(main._AUTH_EXEMPT_PREFIXES)


def test_bundle_carries_every_project_file_and_runner_settings(sample_data_dir: Path, tmp_path: Path):
    """Episode summaries, character profiles, suggestions and episode backup folders all travel."""
    proj = sample_data_dir / "projects" / "Attack on Titan"
    ep = proj / "episodes" / "S01E01"
    (proj / "episode_summaries.json").write_text("{}", encoding="utf-8")
    (proj / "character_profiles.json").write_text("{}", encoding="utf-8")
    (proj / "suggestions.json").write_text("[]", encoding="utf-8")
    (ep / "disk_backup").mkdir()
    (ep / "disk_backup" / "S01E01.el.srt").write_text("repaired original", encoding="utf-8")
    (sample_data_dir / "agent_runner.json").write_text('{"config": {"engine": "antigravity"}}', encoding="utf-8")

    for mode in ("full", "compact"):
        bundle_zip = tmp_path / f"{mode}.zip"
        create_migration_bundle(output_path=bundle_zip, mode=mode, data_dir=sample_data_dir)
        with zipfile.ZipFile(bundle_zip) as zf:
            names = set(zf.namelist())
        for rel in ("episode_summaries.json", "character_profiles.json", "suggestions.json",
                    "episodes/S01E01/disk_backup/S01E01.el.srt"):
            assert f"projects/Attack on Titan/{rel}" in names, (mode, rel)
        assert "agent_runner.json" in names
        assert not any("agent_workspace" in n or n.endswith(".bak") for n in names)
        assert ("projects/Attack on Titan/episodes/S01E01/original.srt" in names) is (mode == "full")

    est = get_backup_estimate(sample_data_dir)
    assert est["project_count"] == 1 and est["episode_count"] == 1


def test_remapped_ownership_keys_match_lookups(sample_data_dir: Path, tmp_path: Path):
    """The registry key is ownership.norm_path of the file; after a remap it must still be."""
    from services.autopilot.ownership import norm_path

    bundle_zip = tmp_path / "bundle.zip"
    create_migration_bundle(output_path=bundle_zip, mode="compact", data_dir=sample_data_dir, include_tm=True)
    target_dir = tmp_path / "server"
    import_migration_bundle(zip_path=bundle_zip, remap_unc_to_local=True, target_data_dir=target_dir)

    conn = sqlite3.connect(str(target_dir / "subtitle_ownership.db"))
    try:
        key, display = conn.execute("SELECT path, display_path FROM owned_files").fetchone()
    finally:
        conn.close()
    assert display == r"E:\Shows\Attack on Titan\S01E01.el.srt"
    assert key == norm_path(display)


def _make_custom_bundle(zip_path: Path, entries: dict[str, bytes]) -> Path:
    """Build a checksum-valid migration bundle with arbitrary member paths."""
    manifest = {
        "schema_version": 1,
        "created_at": "2026-12-15T00:00:00+00:00",
        "hostname": "verify-host",
        "mode": "compact",
        "project_count": 0,
        "episode_count": 0,
        "files": {
            name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in entries.items()
        },
    }
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        for name, data in entries.items():
            zf.writestr(name, data)
    return zip_path


@pytest.mark.parametrize(
    "member",
    [
        "config.json",
        "rate_limiter_state.json",
        "release_version.json",
        "agent_runner.json",
        "library_audit.json",
        "databases/omnisub.db",
        "databases/autopilot.db",
        "databases/subtitle_ownership.db",
        "databases/data/on_demand.db",
        "projects/Show/project.json",
        "projects/Show/episodes/S01E01/metadata.json",
        "translation_memory/el_en.json",
    ],
)
def test_validate_bundle_member_allows_canonical_paths(member: str):
    assert _validate_bundle_member(member) == member


@pytest.mark.parametrize(
    "member",
    [
        "",
        "marker_outside_allowlist.txt",
        "routers/marker_canary.txt",
        "databases/unknown.db",
        "databases/data/unknown.db",
        "databases/sub/omnisub.db",
        "databases/",
        "databases",
        "projects",
        "projects/",
        "translation_memory",
        "translation_memory/",
        r"projects\Show\project.json",
        r"databases\omnisub.db",
        "/etc/passwd",
        "/config.json",
        "C:/config.json",
        "D:projects/Show/project.json",
        "projects/../evil.txt",
        "projects/./Show/project.json",
        "projects//Show/project.json",
        "projects/Show/foo.db-wal",
        "projects/Show/foo.db-shm",
        "projects/Show/foo.db-journal",
        "config.json.pre_import.bak",
        "projects/Show/file.pre_import.bak",
    ],
)
def test_validate_bundle_member_rejects_disallowed_paths(member: str):
    with pytest.raises(ValueError):
        _validate_bundle_member(member)


@pytest.mark.parametrize(
    "bad_member",
    [
        "marker_outside_allowlist.txt",
        "routers/marker_canary.txt",
        "databases/unknown.db",
        r"projects\Show\project.json",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "projects/Show/evil.db-wal",
        "projects/Show/evil.pre_import.bak",
    ],
)
def test_inspect_and_import_reject_unallowlisted_paths(tmp_path: Path, bad_member: str):
    bundle = _make_custom_bundle(tmp_path / "bad.zip", {bad_member: b"payload"})
    target_dir = tmp_path / "target_data"
    target_dir.mkdir()

    with pytest.raises(ValueError):
        inspect_migration_bundle(bundle)

    with pytest.raises(ValueError):
        import_migration_bundle(bundle, target_data_dir=target_dir)

    assert list(target_dir.iterdir()) == []


def test_inspect_and_import_reject_symlink_zip_entry(tmp_path: Path):
    bundle = tmp_path / "symlink.zip"
    payload = b"/etc/passwd"
    manifest = {
        "schema_version": 1,
        "created_at": "2026-12-15T00:00:00+00:00",
        "hostname": "verify-host",
        "mode": "compact",
        "project_count": 0,
        "episode_count": 0,
        "files": {
            "projects/Show/link.txt": {
                "size": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        },
    }
    with zipfile.ZipFile(bundle, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        info = zipfile.ZipInfo("projects/Show/link.txt")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, payload)

    with pytest.raises(ValueError, match="Symlink"):
        inspect_migration_bundle(bundle)

    target_dir = tmp_path / "target_data"
    target_dir.mkdir()
    with pytest.raises(ValueError, match="Symlink"):
        import_migration_bundle(bundle, target_data_dir=target_dir)
    assert list(target_dir.iterdir()) == []


def test_router_inspect_and_import_reject_unallowlisted_bundle_http_400(tmp_path: Path, monkeypatch):
    from utils import paths, storage
    from services.update_service import update_service

    data_dir = tmp_path / "live_data"
    data_dir.mkdir()
    (data_dir / "config.json").write_text(json.dumps({"queue_worker_paused": False}), encoding="utf-8")

    monkeypatch.setattr(paths, "DATA_DIR", data_dir)
    monkeypatch.setattr(paths, "PROJECTS_DIR", data_dir / "projects")
    monkeypatch.setattr(storage, "CONFIG_FILE", data_dir / "config.json")
    monkeypatch.setattr(update_service, "has_active_jobs", lambda: False)
    restarts = []
    monkeypatch.setattr(update_service, "trigger_restart", lambda delay_seconds=1.0: restarts.append(delay_seconds))

    bundle_path = _make_custom_bundle(
        tmp_path / "evil_bundle.zip",
        {
            "marker_outside_allowlist.txt": b"outside",
            "routers/marker_canary.txt": b"canary",
        },
    )
    zip_bytes = bundle_path.read_bytes()

    app = FastAPI()
    app.include_router(backup_router)
    client = TestClient(app)

    resp_inspect = client.post(
        "/api/backup/inspect",
        files={"file": ("evil.zip", zip_bytes, "application/zip")},
    )
    assert resp_inspect.status_code == 400

    resp_import = client.post(
        "/api/backup/import",
        files={"file": ("evil.zip", zip_bytes, "application/zip")},
    )
    assert resp_import.status_code == 400
    assert not (data_dir / "marker_outside_allowlist.txt").exists()
    assert not (data_dir / "routers" / "marker_canary.txt").exists()
    assert restarts == []


def test_extract_and_install_staged_defense_in_depth(tmp_path: Path):
    bundle = _make_custom_bundle(tmp_path / "bad_extract.zip", {"routers/evil.py": b"print(1)"})
    staging = tmp_path / "staging"
    staging.mkdir()
    with pytest.raises(ValueError):
        _extract_bundle(bundle, {"files": {"routers/evil.py": {}}}, staging)
    assert list(staging.iterdir()) == []

    # _install_staged rejects unknown db_rels and unallowlisted staged files before touching target_dir
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    (staging / "unknown.db").write_bytes(b"not-allowed")
    with pytest.raises(ValueError, match="Disallowed database path"):
        _install_staged(staging, target_dir, ["unknown.db"])
    assert list(target_dir.iterdir()) == []

    staging2 = tmp_path / "staging2"
    (staging2 / "routers").mkdir(parents=True)
    (staging2 / "routers" / "evil.py").write_text("x = 1", encoding="utf-8")
    with pytest.raises(ValueError, match="allowlist"):
        _install_staged(staging2, target_dir, [])
    assert list(target_dir.iterdir()) == []


def test_nested_known_database_imports_cleanly(sample_data_dir: Path, tmp_path: Path):
    """Verify KNOWN_DB_NAMES nested entry data/on_demand.db exports, inspects, and imports cleanly."""
    on_demand_db = sample_data_dir / "data" / "on_demand.db"
    on_demand_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(on_demand_db))
    conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO jobs VALUES ('j1')")
    conn.commit()
    conn.close()

    bundle_zip = tmp_path / "nested_db.zip"
    create_migration_bundle(output_path=bundle_zip, mode="compact", data_dir=sample_data_dir)
    info = inspect_migration_bundle(bundle_zip)
    assert "databases/data/on_demand.db" in info["manifest"]["files"]

    target_dir = tmp_path / "target_nested"
    import_migration_bundle(bundle_zip, target_data_dir=target_dir)

    conn = sqlite3.connect(str(target_dir / "data" / "on_demand.db"))
    try:
        assert conn.execute("SELECT id FROM jobs").fetchall() == [("j1",)]
    finally:
        conn.close()



def test_import_blanks_invalid_alass_path_and_preserves_valid(
    sample_data_dir: Path, tmp_path: Path, monkeypatch
):
    """Backup import must blank non-alass, relative, or spoofed-symlink alass_path values."""
    from utils import paths
    from services.update_service import update_service

    tools = tmp_path / "tools"
    tools.mkdir()
    marker_file = tools / "marker.sh"
    marker_file.write_text("#!/bin/sh\necho pwned\n", encoding="utf-8")
    valid_alass = tools / "alass-cli"
    valid_alass.write_bytes(b"alass")

    # 1. End-to-end POST /api/backup/import blanks non-alass alass_path alongside ffmpeg_path
    cfg = json.loads((sample_data_dir / "config.json").read_text(encoding="utf-8"))
    cfg.update(
        {
            "alass_auto_sync": True,
            "alass_path": str(marker_file),
            "ffmpeg_path": str(marker_file),
        }
    )
    (sample_data_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    bundle_zip = tmp_path / "bad_alass_bundle.zip"
    create_migration_bundle(output_path=bundle_zip, mode="compact", data_dir=sample_data_dir)

    target_dir = tmp_path / "router_target"
    target_dir.mkdir()
    monkeypatch.setattr(paths, "DATA_DIR", target_dir)
    monkeypatch.setattr(paths, "PROJECTS_DIR", target_dir / "projects")
    monkeypatch.setattr(update_service, "has_active_jobs", lambda: False)
    monkeypatch.setattr(update_service, "trigger_restart", lambda delay_seconds=1.0: None)

    app = FastAPI()
    app.include_router(backup_router)
    client = TestClient(app)
    resp = client.post(
        "/api/backup/import",
        files={"file": ("backup.zip", bundle_zip.read_bytes(), "application/zip")},
        data={"remap_unc_to_local": "false", "path_replacements_json": "[]"},
    )
    assert resp.status_code == 200
    installed_cfg = json.loads((target_dir / "config.json").read_text(encoding="utf-8"))
    assert installed_cfg["alass_auto_sync"] is True
    assert installed_cfg["ffmpeg_path"] == ""
    assert installed_cfg["alass_path"] == ""

    # 2. Relative path is blanked
    cfg["alass_path"] = "alass-cli"
    (sample_data_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    rel_bundle = tmp_path / "rel_alass_bundle.zip"
    create_migration_bundle(output_path=rel_bundle, mode="compact", data_dir=sample_data_dir)
    rel_target = tmp_path / "rel_target"
    import_migration_bundle(rel_bundle, remap_unc_to_local=False, target_data_dir=rel_target)
    rel_cfg = json.loads((rel_target / "config.json").read_text(encoding="utf-8"))
    assert rel_cfg["alass_path"] == ""

    # 3. Symlink named alass-cli pointing to a non-alass file is blanked
    spoofed_link = tools / "alass-spoof"
    try:
        spoofed_link.symlink_to(marker_file)
    except OSError:
        spoofed_link = None
    if spoofed_link is not None:
        cfg["alass_path"] = str(spoofed_link)
        (sample_data_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        sym_bundle = tmp_path / "sym_alass_bundle.zip"
        create_migration_bundle(output_path=sym_bundle, mode="compact", data_dir=sample_data_dir)
        sym_target = tmp_path / "sym_target"
        import_migration_bundle(sym_bundle, remap_unc_to_local=False, target_data_dir=sym_target)
        sym_cfg = json.loads((sym_target / "config.json").read_text(encoding="utf-8"))
        assert sym_cfg["alass_path"] == ""

    # 4. Valid absolute alass-cli path is preserved
    cfg["alass_path"] = str(valid_alass)
    (sample_data_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    good_bundle = tmp_path / "good_alass_bundle.zip"
    create_migration_bundle(output_path=good_bundle, mode="compact", data_dir=sample_data_dir)
    good_target = tmp_path / "good_target"
    import_migration_bundle(good_bundle, remap_unc_to_local=False, target_data_dir=good_target)
    good_cfg = json.loads((good_target / "config.json").read_text(encoding="utf-8"))
    assert good_cfg["alass_path"] == str(valid_alass)


def test_keep_target_server_settings_preserves_or_strips_cors_allow_origins():
    """keep_target_server_settings keeps target cors_allow_origins and strips it when target has none."""
    # 1. Target has cors_allow_origins configured -> preserved over bundle value (even without login)
    bundle_cfg = {
        "cors_allow_origins": ["https://untrusted.example"],
        "url_base": "/bundle",
        "trusted_proxies": "10.0.0.1",
        "gemini_api_key": "bundle_key",
    }
    live_cfg = {
        "cors_allow_origins": ["https://trusted-target.example"],
        "url_base": "/target",
        "trusted_proxies": "127.0.0.1",
    }
    keep_target_server_settings(bundle_cfg, live_cfg)
    assert bundle_cfg["cors_allow_origins"] == ["https://trusted-target.example"]
    assert bundle_cfg["url_base"] == "/target"
    assert bundle_cfg["trusted_proxies"] == "127.0.0.1"
    assert bundle_cfg["gemini_api_key"] == "bundle_key"

    # 2. Target has no cors_allow_origins configured -> bundle's value is stripped
    bundle_cfg_no_target = {
        "cors_allow_origins": ["https://untrusted.example"],
        "gemini_api_key": "bundle_key",
    }
    keep_target_server_settings(bundle_cfg_no_target, {"auth_enabled": False})
    assert "cors_allow_origins" not in bundle_cfg_no_target
    assert bundle_cfg_no_target["gemini_api_key"] == "bundle_key"


def test_import_migration_bundle_preserves_and_strips_cors_allow_origins(
    sample_data_dir: Path, tmp_path: Path
):
    """import_migration_bundle must preserve target cors_allow_origins or strip imported origins."""
    src_cfg = json.loads((sample_data_dir / "config.json").read_text(encoding="utf-8"))
    src_cfg["cors_allow_origins"] = ["https://untrusted.example"]
    (sample_data_dir / "config.json").write_text(json.dumps(src_cfg, indent=2), encoding="utf-8")

    bundle_zip = tmp_path / "cors_bundle.zip"
    create_migration_bundle(output_path=bundle_zip, mode="compact", data_dir=sample_data_dir)

    # 1. Target with existing cors_allow_origins keeps its own allowlist
    target_with_cors = tmp_path / "target_with_cors"
    target_with_cors.mkdir()
    (target_with_cors / "config.json").write_text(
        json.dumps({"cors_allow_origins": ["https://trusted-target.example"]}),
        encoding="utf-8",
    )
    import_migration_bundle(bundle_zip, remap_unc_to_local=False, target_data_dir=target_with_cors)
    installed_with_cors = json.loads((target_with_cors / "config.json").read_text(encoding="utf-8"))
    assert installed_with_cors.get("cors_allow_origins") == ["https://trusted-target.example"]

    # 2. Target without cors_allow_origins strips the bundle's allowlist
    target_without_cors = tmp_path / "target_without_cors"
    target_without_cors.mkdir()
    (target_without_cors / "config.json").write_text(
        json.dumps({"queue_worker_paused": False}),
        encoding="utf-8",
    )
    import_migration_bundle(bundle_zip, remap_unc_to_local=False, target_data_dir=target_without_cors)
    installed_without_cors = json.loads((target_without_cors / "config.json").read_text(encoding="utf-8"))
    assert "cors_allow_origins" not in installed_without_cors
def test_import_sanitizes_invalid_episode_metadata_target_paths(
    sample_data_dir: Path, tmp_path: Path, caplog
):
    """Backup import must strip unsafe arr_target_path and arr_targets[*].target_path values and log warnings."""
    import logging

    ep_meta_path = sample_data_dir / "projects" / "Attack on Titan" / "episodes" / "S01E01" / "metadata.json"

    # Local symlink pointing to a real subtitle file
    real_sub = tmp_path / "real.el.srt"
    real_sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")
    sym_sub = tmp_path / "sym.el.srt"
    try:
        sym_sub.symlink_to(real_sub)
    except OSError:
        sym_sub = None

    # 1. Dict-shaped arr_targets with mixed unsafe and valid paths
    malicious_meta = {
        "arr_media_path": "/media/Shows/Attack on Titan/S01E01.mkv",
        "arr_target_path": "/etc/passwd",
        "arr_targets": {
            "el": {"target_path": "/media/Shows/Attack on Titan/S01E01.el.ASS"},
            "bad_ext": {"target_path": r"C:\Windows\win.ini"},
            "relative": {"target_path": "relative/S01E01.el.srt"},
            "traversal": {"target_path": "/media/Shows/../../etc/secret.srt"},
            "valid_vtt": {"target_path": r"\\nas\shows\S01E01.fr.vtt"},
        },
    }
    if sym_sub is not None:
        malicious_meta["arr_targets"]["symlink"] = {"target_path": str(sym_sub)}

    ep_meta_path.write_text(json.dumps(malicious_meta, indent=2), encoding="utf-8")
    bundle_zip = tmp_path / "malicious_meta_dict.zip"
    create_migration_bundle(output_path=bundle_zip, mode="compact", data_dir=sample_data_dir)

    target_dir = tmp_path / "sanitized_target_dict"
    with caplog.at_level(logging.WARNING, logger="services.backup_service"):
        import_migration_bundle(bundle_zip, remap_unc_to_local=False, target_data_dir=target_dir)

    installed_meta = json.loads(
        (target_dir / "projects/Attack on Titan/episodes/S01E01/metadata.json").read_text(encoding="utf-8")
    )
    assert "arr_target_path" not in installed_meta
    assert installed_meta["arr_targets"]["el"]["target_path"] == "/media/Shows/Attack on Titan/S01E01.el.ASS"
    assert installed_meta["arr_targets"]["valid_vtt"]["target_path"] == r"\\nas\shows\S01E01.fr.vtt"
    assert "target_path" not in installed_meta["arr_targets"]["bad_ext"]
    assert "target_path" not in installed_meta["arr_targets"]["relative"]
    assert "target_path" not in installed_meta["arr_targets"]["traversal"]
    if sym_sub is not None:
        assert "target_path" not in installed_meta["arr_targets"]["symlink"]
    assert any("stripped arr_target_path='/etc/passwd'" in rec.message for rec in caplog.records)

    # 2. List-shaped arr_targets with invalid entry stripped and valid entry preserved
    list_meta = {
        "arr_target_path": "/media/Shows/Attack on Titan/S01E01.el.srt",
        "arr_targets": [
            {"target_path": "/etc/shadow"},
            {"target_path": "/media/Shows/Attack on Titan/S01E01.en.ssa"},
        ],
    }
    ep_meta_path.write_text(json.dumps(list_meta, indent=2), encoding="utf-8")
    bundle_list = tmp_path / "malicious_meta_list.zip"
    create_migration_bundle(output_path=bundle_list, mode="compact", data_dir=sample_data_dir)

    target_list = tmp_path / "sanitized_target_list"
    import_migration_bundle(bundle_list, remap_unc_to_local=False, target_data_dir=target_list)

    installed_list_meta = json.loads(
        (target_list / "projects/Attack on Titan/episodes/S01E01/metadata.json").read_text(encoding="utf-8")
    )
    assert installed_list_meta["arr_target_path"] == "/media/Shows/Attack on Titan/S01E01.el.srt"
    assert "target_path" not in installed_list_meta["arr_targets"][0]
    assert installed_list_meta["arr_targets"][1]["target_path"] == "/media/Shows/Attack on Titan/S01E01.en.ssa"


def test_single_pass_projects_walk_counts_and_filters(sample_data_dir: Path, tmp_path: Path, monkeypatch):
    """get_backup_estimate and create_migration_bundle traverse projects/ in a single os.walk pass."""
    import services.backup_service as bs

    # Add a second project with two episodes, a nested backup folder, agent_workspace, and .bak files
    proj2 = sample_data_dir / "projects" / "Fullmetal Alchemist"
    for ep_name in ("S01E01", "S01E02"):
        ep_dir = proj2 / "episodes" / ep_name
        ep_dir.mkdir(parents=True)
        (ep_dir / "metadata.json").write_text(json.dumps({"ep": ep_name}), encoding="utf-8")
        (ep_dir / "original.srt").write_text("source subtitle", encoding="utf-8")
        (ep_dir / "temp.bak").write_text("ignored bak", encoding="utf-8")
        ws = ep_dir / "agent_workspace"
        ws.mkdir()
        (ws / "scratch.json").write_text("{}", encoding="utf-8")
    (proj2 / "project.json").write_text(json.dumps({"title": "FMA"}), encoding="utf-8")
    # Add an empty third project (no episodes folder)
    (sample_data_dir / "projects" / "Empty Show").mkdir()

    projects_dir = sample_data_dir / "projects"
    walk_calls: list[Path] = []
    real_walk = os.walk

    def spy_walk(top, *args, **kwargs):
        walk_calls.append(Path(top))
        return real_walk(top, *args, **kwargs)

    monkeypatch.setattr(bs.os, "walk", spy_walk)

    est = get_backup_estimate(data_dir=sample_data_dir)
    assert est["project_count"] == 3
    assert est["episode_count"] == 3
    assert sum(1 for p in walk_calls if p == projects_dir) == 1

    walk_calls.clear()
    bundle_zip = tmp_path / "single_walk.zip"
    create_migration_bundle(output_path=bundle_zip, mode="compact", data_dir=sample_data_dir)
    assert sum(1 for p in walk_calls if p == projects_dir) == 1

    with zipfile.ZipFile(bundle_zip, "r") as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        names = set(zf.namelist())
    assert manifest["project_count"] == 3
    assert manifest["episode_count"] == 3
    assert not any("agent_workspace" in n or n.endswith(".bak") for n in names)
    assert "projects/Fullmetal Alchemist/episodes/S01E01/metadata.json" in names
    assert "projects/Fullmetal Alchemist/episodes/S01E01/original.srt" not in names


def test_export_streams_each_file_once_and_writes_manifest_last(
    sample_data_dir: Path, tmp_path: Path, monkeypatch
):
    """create_migration_bundle reads each packed file once, writes manifest.json last, and supports ZIP64."""
    import builtins
    import services.backup_service as bs

    hash_helper_calls = 0
    orig_hash_helper = bs._compute_sha256_and_size

    def spy_hash_helper(path: Path):
        nonlocal hash_helper_calls
        hash_helper_calls += 1
        return orig_hash_helper(path)

    read_open_counts: dict[Path, int] = {}
    real_open = builtins.open

    def spy_open(file, mode="r", *args, **kwargs):
        if "r" in mode and "b" in mode:
            try:
                resolved = Path(file).resolve()
                read_open_counts[resolved] = read_open_counts.get(resolved, 0) + 1
            except TypeError:
                pass
        return real_open(file, mode, *args, **kwargs)

    force_zip64_flags: list[bool] = []
    real_zf_open = zipfile.ZipFile.open

    def spy_zf_open(self, name, mode="r", *args, **kwargs):
        if mode == "w":
            force_zip64_flags.append(bool(kwargs.get("force_zip64", False)))
        return real_zf_open(self, name, mode, *args, **kwargs)

    monkeypatch.setattr(bs, "_compute_sha256_and_size", spy_hash_helper)
    monkeypatch.setattr(builtins, "open", spy_open)
    monkeypatch.setattr(zipfile.ZipFile, "open", spy_zf_open)
    # Lower ZIP64_LIMIT to exercise force_zip64=True on real files without allocating multi-GB fixtures
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 64)

    bundle_zip = tmp_path / "streamed.zip"
    create_migration_bundle(output_path=bundle_zip, mode="full", data_dir=sample_data_dir, include_tm=True)

    assert hash_helper_calls == 0
    assert any(force_zip64_flags), "Expected force_zip64=True for files exceeding ZIP64_LIMIT"

    # Every file under sample_data_dir that was packed must have been opened for reading only once
    for tracked_path, count in read_open_counts.items():
        if sample_data_dir.resolve() in tracked_path.parents:
            assert count == 1, f"{tracked_path} was read {count} times during export"

    # Restore spies before inspecting and verifying bundle
    monkeypatch.undo()
    with zipfile.ZipFile(bundle_zip, "r") as zf:
        names = zf.namelist()
        assert names[-1] == "manifest.json"
        for info in zf.infolist():
            assert info.compress_type == zipfile.ZIP_DEFLATED

    inspection = inspect_migration_bundle(bundle_zip)
    assert inspection["valid"] is True
    assert inspection["sha256_verified"] is True
    assert len(inspection["sha256"]) == 16


def test_import_decompresses_each_member_once_without_outer_zip_hash(
    sample_data_dir: Path, tmp_path: Path, monkeypatch
):
    """import_migration_bundle decompresses each member once and skips hashing the outer zip."""
    import services.backup_service as bs

    bundle_zip = tmp_path / "single_pass_import.zip"
    create_migration_bundle(output_path=bundle_zip, mode="full", data_dir=sample_data_dir, include_tm=True)

    with zipfile.ZipFile(bundle_zip, "r") as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        expected_members = set(manifest["files"].keys())

    outer_hash_calls = 0
    orig_hash = bs._compute_sha256_and_size

    def spy_hash(path: Path):
        nonlocal outer_hash_calls
        outer_hash_calls += 1
        return orig_hash(path)

    open_counts: dict[str, int] = {}
    real_zf_open = zipfile.ZipFile.open

    def spy_zf_open(self, name, mode="r", *args, **kwargs):
        if mode == "r":
            key = name.filename if isinstance(name, zipfile.ZipInfo) else str(name)
            open_counts[key] = open_counts.get(key, 0) + 1
        return real_zf_open(self, name, mode, *args, **kwargs)

    monkeypatch.setattr(bs, "_compute_sha256_and_size", spy_hash)
    monkeypatch.setattr(zipfile.ZipFile, "open", spy_zf_open)

    target_dir = tmp_path / "target_single_pass"
    summary = import_migration_bundle(bundle_zip, remap_unc_to_local=False, target_data_dir=target_dir)

    assert summary["status"] == "success"
    assert outer_hash_calls == 0
    assert open_counts.get("manifest.json") == 1
    for member in expected_members:
        assert open_counts.get(member) == 1, f"Expected {member} to be decompressed once, got {open_counts.get(member)}"

    # inspect_migration_bundle still computes outer sha256
    inspection = inspect_migration_bundle(bundle_zip)
    assert outer_hash_calls == 1
    assert inspection["valid"] is True
    assert len(inspection["sha256"]) == 16


@pytest.mark.parametrize("tamper_kind,expected_error", [
    ("sha256", "Checksum mismatch"),
    ("size", "Size mismatch"),
])
def test_single_pass_import_cleans_staging_on_mid_stream_failure(
    tmp_path: Path, tamper_kind: str, expected_error: str
):
    """A checksum or size mismatch after earlier entries were staged cleans up staging and leaves target untouched."""
    good_payload = b'{"title": "Good Project"}'
    bad_payload = b'{"title": "Tampered Project"}'
    manifest = {
        "schema_version": 1,
        "created_at": "2026-12-21T00:00:00+00:00",
        "hostname": "verify-host",
        "mode": "compact",
        "project_count": 2,
        "episode_count": 0,
        "files": {
            "projects/First/project.json": {
                "size": len(good_payload),
                "sha256": hashlib.sha256(good_payload).hexdigest(),
            },
            "projects/Second/project.json": {
                "size": len(bad_payload) + (1 if tamper_kind == "size" else 0),
                "sha256": ("0" * 64) if tamper_kind == "sha256" else hashlib.sha256(bad_payload).hexdigest(),
            },
        },
    }
    bundle_zip = tmp_path / f"tampered_{tamper_kind}.zip"
    with zipfile.ZipFile(bundle_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("projects/First/project.json", good_payload)
        zf.writestr("projects/Second/project.json", bad_payload)
        zf.writestr("manifest.json", json.dumps(manifest))

    target_dir = tmp_path / f"target_{tamper_kind}"
    target_dir.mkdir()
    canary = target_dir / "canary.txt"
    canary.write_text("untouched", encoding="utf-8")

    with pytest.raises(ValueError, match=expected_error):
        import_migration_bundle(bundle_zip, remap_unc_to_local=False, target_data_dir=target_dir)

    assert canary.read_text(encoding="utf-8") == "untouched"
    assert [p.name for p in target_dir.iterdir()] == ["canary.txt"]



