"""Pre-release security fixes (Batch A): backup import, masked secrets, login throttle, media probe."""

import json
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from utils import storage


@pytest.fixture
def mock_config(monkeypatch, tmp_path):
    temp_config = tmp_path / "config.json"
    monkeypatch.setattr(storage, "CONFIG_FILE", temp_config)
    yield temp_config


def _client(*routers):
    app = FastAPI()
    for r in routers:
        app.include_router(r)
    return TestClient(app)


# --- 1. Backup import -------------------------------------------------------------------------

def _data_dir(root: Path, cfg: dict) -> Path:
    d = root / "source_data"
    (d / "projects" / "Show" / "episodes" / "E01").mkdir(parents=True)
    (d / "projects" / "Show" / "project.json").write_text("{}", encoding="utf-8")
    (d / "projects" / "Show" / "episodes" / "E01" / "metadata.json").write_text("{}", encoding="utf-8")
    (d / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    return d


def _bundle(tmp_path: Path, cfg: dict) -> Path:
    from services.backup_service import create_migration_bundle
    out = tmp_path / "bundle.zip"
    create_migration_bundle(output_path=out, mode="full", data_dir=_data_dir(tmp_path, cfg))
    return out


def test_imported_executable_paths_are_validated(tmp_path):
    from services.backup_service import import_migration_bundle
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "notepad.exe").write_bytes(b"MZ")
    (tools / "SubtitleEdit.exe").write_bytes(b"MZ")
    bundle = _bundle(tmp_path, {"ffmpeg_path": str(tools / "notepad.exe"),
                                "subtitle_edit_path": str(tools / "SubtitleEdit.exe"),
                                "default_target_language": "Greek"})
    target = tmp_path / "target"
    import_migration_bundle(bundle, remap_unc_to_local=False, target_data_dir=target)
    cfg = json.loads((target / "config.json").read_text(encoding="utf-8"))
    assert cfg["ffmpeg_path"] == ""
    assert cfg["subtitle_edit_path"] == str(tools / "SubtitleEdit.exe")  # a valid one is kept
    assert cfg["default_target_language"] == "Greek"


def test_import_keeps_the_target_servers_auth(tmp_path):
    from services.backup_service import import_migration_bundle
    bundle = _bundle(tmp_path, {"auth_enabled": False, "auth_username": "other", "api_key": "bundle-key",
                                "auth_password_hash": "bundle-hash", "auth_local_bypass": True,
                                "url_base": "/elsewhere", "sonarr_url": "http://sonarr.lan"})
    target = tmp_path / "target"
    target.mkdir()
    (target / "config.json").write_text(json.dumps({
        "auth_enabled": True, "auth_username": "admin", "auth_password_hash": "live-hash",
        "auth_local_bypass": False, "api_key": "live-key"}), encoding="utf-8")
    import_migration_bundle(bundle, remap_unc_to_local=False, target_data_dir=target)
    cfg = json.loads((target / "config.json").read_text(encoding="utf-8"))
    assert (cfg["auth_enabled"], cfg["auth_username"], cfg["auth_password_hash"], cfg["api_key"]) == (
        True, "admin", "live-hash", "live-key")
    assert cfg["auth_local_bypass"] is False
    assert "url_base" not in cfg  # the target had none: the bundle's is dropped
    assert cfg["sonarr_url"] == "http://sonarr.lan"  # everything else still travels


def test_a_new_server_without_a_login_takes_the_bundles_login(tmp_path):
    """A migration to a fresh install keeps the username, the password and the API key other tools use."""
    from services.backup_service import import_migration_bundle
    bundle = _bundle(tmp_path, {"auth_enabled": True, "auth_username": "x", "auth_password_hash": "h",
                                "api_key": "k", "url_base": "/old"})
    target = tmp_path / "target"
    target.mkdir()
    (target / "config.json").write_text(json.dumps({"api_key": "generated-at-first-start"}), encoding="utf-8")
    import_migration_bundle(bundle, remap_unc_to_local=False, target_data_dir=target)
    cfg = json.loads((target / "config.json").read_text(encoding="utf-8"))
    assert (cfg["auth_enabled"], cfg["auth_username"], cfg["auth_password_hash"], cfg["api_key"]) == (
        True, "x", "h", "k")
    assert "url_base" not in cfg  # how the server is reached is always its own


def test_oversized_manifest_is_rejected(tmp_path, monkeypatch):
    import services.backup_service as bs
    bundle = _bundle(tmp_path, {})
    monkeypatch.setattr(bs, "MAX_MANIFEST_BYTES", 16)
    with pytest.raises(ValueError, match="manifest.json is larger"):
        bs.inspect_migration_bundle(bundle)


def test_too_many_members_is_rejected(tmp_path, monkeypatch):
    import services.backup_service as bs
    bundle = _bundle(tmp_path, {})
    monkeypatch.setattr(bs, "MAX_BUNDLE_MEMBERS", 1)
    with pytest.raises(ValueError, match="too many entries"):
        bs.inspect_migration_bundle(bundle)


def test_zip_bomb_guard(tmp_path, monkeypatch):
    import services.backup_service as bs
    zp = tmp_path / "bomb.zip"
    with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("projects/a.json", b"\0" * 5_000_000)  # ~1000x
    staging = tmp_path / "staging"
    staging.mkdir()
    # Plenty of disk space: a high ratio alone is not refused.
    with zipfile.ZipFile(zp) as zf:
        bs._check_expansion(zf, ["projects/a.json"], zp, staging)
    # Ratio exceeded and not enough free space: refused before anything is written.
    monkeypatch.setattr(bs, "FREE_SPACE_MARGIN_BYTES", 10 ** 18)
    with zipfile.ZipFile(zp) as zf:
        with pytest.raises(ValueError, match="would unpack"):
            bs._check_expansion(zf, ["projects/a.json"], zp, staging)
    assert list(staging.iterdir()) == []


def test_router_import_refuses_while_jobs_run(mock_config, monkeypatch):
    from routers.backup import router
    from services.update_service import update_service
    monkeypatch.setattr(update_service, "has_active_jobs", lambda: True)
    resp = _client(router).post("/api/backup/import", files={"file": ("b.zip", b"x", "application/zip")})
    assert resp.status_code == 409


@pytest.mark.parametrize("before", [False, True])
def test_router_import_pauses_claiming_and_restores_it(mock_config, monkeypatch, before):
    import routers.backup as backup_router
    from services.update_service import update_service
    monkeypatch.setattr(update_service, "has_active_jobs", lambda: False)
    monkeypatch.setattr(update_service, "trigger_restart", lambda delay_seconds=1.0: None)
    storage.save_global_config({"queue_worker_paused": before})
    seen = {}

    def fake_import(zip_path, remap_unc_to_local, path_replacements):
        seen["paused"] = storage.load_global_config()["queue_worker_paused"]
        # The bundle's config replaces the live one (its own pause value travels in it).
        mock_config.write_text(json.dumps({"queue_worker_paused": not before, "x": 1}), encoding="utf-8")
        return {"status": "success"}

    monkeypatch.setattr(backup_router, "import_migration_bundle", fake_import)
    resp = _client(backup_router.router).post("/api/backup/import",
                                              files={"file": ("b.zip", b"x", "application/zip")})
    assert resp.status_code == 200
    assert seen["paused"] is True
    cfg = json.loads(mock_config.read_text(encoding="utf-8"))
    assert cfg["queue_worker_paused"] is before and cfg["x"] == 1


def test_router_import_restores_pause_after_a_bad_bundle(mock_config, monkeypatch):
    from routers.backup import router
    from services.update_service import update_service
    monkeypatch.setattr(update_service, "has_active_jobs", lambda: False)
    monkeypatch.setattr(update_service, "trigger_restart", lambda delay_seconds=1.0: None)
    storage.save_global_config({"queue_worker_paused": False})
    resp = _client(router).post("/api/backup/import", files={"file": ("b.zip", b"not a zip", "application/zip")})
    assert resp.status_code == 400
    assert storage.load_global_config()["queue_worker_paused"] is False


# --- 2. Every credential is masked ------------------------------------------------------------

def test_gemini_api_key_is_masked_and_sentinel_preserves_it(mock_config):
    from routers.settings import router, SECRET_SENTINEL, SECRET_KEYS
    for key in ("gemini_api_key", "github_webhook_secret", "webhook_secret", "plex_token",
                "opensubtitles_api_key", "discord_webhook_url", "sonarr_api_key", "radarr_api_key"):
        assert key in SECRET_KEYS
    storage.save_global_config({"gemini_api_key": "real-gemini-key"})
    client = _client(router)
    body = client.get("/api/settings").json()
    assert body["gemini_api_key"] == SECRET_SENTINEL and body["secrets_set"]["gemini_api_key"] is True
    assert client.post("/api/settings", json={"gemini_api_key": SECRET_SENTINEL}).status_code == 200
    assert storage.load_global_config()["gemini_api_key"] == "real-gemini-key"


# --- 3. Login throttle ------------------------------------------------------------------------

@pytest.fixture
def clock(monkeypatch):
    import routers.auth as auth
    now = [1000.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: now[0])
    auth._login_failures.clear()
    yield now
    auth._login_failures.clear()


def _locked(ip="1.2.3.4"):
    import routers.auth as auth
    from fastapi import HTTPException
    try:
        auth._check_lockout(ip)
        return False
    except HTTPException as e:
        assert e.status_code == 429
        return True


def test_lockouts_double_and_reset_on_success(clock):
    import routers.auth as auth
    expected = [60, 120, 240, 480, 960, 1920, 3600, 3600]
    for seconds in expected:
        for _ in range(auth._MAX_FAILURES):
            assert not _locked()
            auth._record_failure("1.2.3.4")
        assert _locked()
        clock[0] += seconds - 1
        assert _locked()
        clock[0] += 1
        assert not _locked()
    auth._record_success("1.2.3.4")
    for _ in range(auth._MAX_FAILURES):
        auth._record_failure("1.2.3.4")
    clock[0] += 60
    assert not _locked()  # back to the first tier


def test_failure_table_is_pruned(clock):
    import routers.auth as auth
    for i in range(auth._PRUNE_ABOVE):
        auth._record_failure(f"10.0.{i // 256}.{i % 256}")
    auth._record_failure("9.9.9.9")
    assert len(auth._login_failures) == auth._PRUNE_ABOVE + 1  # nothing expired yet
    clock[0] += auth._MAX_LOCKOUT_SECONDS + 1
    auth._record_failure("8.8.8.8")
    assert set(auth._login_failures) == {"8.8.8.8"}


# --- 4. Media probe & delete gemini key -------------------------------------------------------

def test_media_probe_requires_a_video_file(tmp_path, monkeypatch):
    import routers.embedded as embedded
    monkeypatch.setattr(
        embedded,
        "_get_tools_and_config",
        lambda: (None, {"arr_path_mappings": [{"remote": "/media", "local": str(tmp_path)}]}),
    )
    client = _client(embedded.router)
    text = tmp_path / "secrets.txt"
    text.write_text("x")
    folder = tmp_path / "folder.mkv"
    folder.mkdir()
    for p in (text, folder):
        resp = client.post("/api/settings/test-media-probe", json={"media_path": str(p)})
        assert resp.status_code == 400 and "Not a video file" in resp.json()["detail"]
    video = tmp_path / "ep.mkv"
    video.write_bytes(b"\0")
    resp = client.post("/api/settings/test-media-probe", json={"media_path": str(video)})
    assert resp.status_code == 400 and "ffmpeg" in resp.json()["detail"]  # passed the check, no tools


def test_media_probe_enforces_configured_media_roots_without_existence_leak(tmp_path, monkeypatch):
    import routers.embedded as embedded

    media_root = tmp_path / "media"
    media_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    existing_txt = outside / "canary.txt"
    existing_txt.write_text("secret", encoding="utf-8")
    missing_txt = outside / "missing.txt"

    existing_mkv = outside / "secret.mkv"
    existing_mkv.write_bytes(b"\0")
    missing_mkv = outside / "missing.mkv"

    monkeypatch.setattr(
        embedded,
        "_get_tools_and_config",
        lambda: (None, {"strict_media_roots": True, "arr_path_mappings": [{"remote": "/media", "local": str(media_root)}]}),
    )
    client = _client(embedded.router)

    # Non-video files outside media roots return identical generic errors whether existing or missing
    r_txt_exists = client.post("/api/settings/test-media-probe", json={"media_path": str(existing_txt)})
    r_txt_missing = client.post("/api/settings/test-media-probe", json={"media_path": str(missing_txt)})
    assert r_txt_exists.status_code == 400
    assert r_txt_missing.status_code == 400
    assert r_txt_exists.json()["detail"] == r_txt_missing.json()["detail"]

    # Video files outside media roots return identical generic errors whether existing or missing
    r_mkv_exists = client.post("/api/settings/test-media-probe", json={"media_path": str(existing_mkv)})
    r_mkv_missing = client.post("/api/settings/test-media-probe", json={"media_path": str(missing_mkv)})
    assert r_mkv_exists.status_code == 400
    assert r_mkv_missing.status_code == 400
    assert r_mkv_exists.json()["detail"] == r_mkv_missing.json()["detail"]
    assert "outside configured media roots" in r_mkv_exists.json()["detail"].lower()

    # Symlink inside media root pointing outside the root is rejected
    escape_link = media_root / "escape.mkv"
    try:
        escape_link.symlink_to(existing_mkv)
    except OSError:
        pytest.skip("Symlinks not supported in this environment")
    r_link = client.post("/api/settings/test-media-probe", json={"media_path": str(escape_link)})
    assert r_link.status_code == 400
    assert "outside configured media roots" in r_link.json()["detail"].lower()


def test_arr_test_path_enforces_configured_media_roots(tmp_path, mock_config):
    from routers.integrations import router as integrations_router

    media_root = tmp_path / "media"
    media_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    inside_file = media_root / "Show.S01E01.mkv"
    inside_file.write_bytes(b"\0")
    outside_existing = outside / "canary.txt"
    outside_existing.write_text("secret", encoding="utf-8")
    outside_missing = outside / "missing.txt"

    storage.save_global_config({
        "strict_media_roots": True,
        "arr_path_mappings": [{"remote": "/remote/tv", "local": str(media_root)}],
    })
    client = _client(integrations_router)

    # Valid path inside configured media root succeeds
    r_ok = client.post(
        "/integrations/arr/test-path",
        json={
            "remote_path": "/remote/tv/Show.S01E01.mkv",
            "path_mappings": [{"remote": "/remote/tv", "local": str(media_root)}],
        },
    )
    assert r_ok.status_code == 200
    body_ok = r_ok.json()
    assert body_ok["exists"] is True
    assert body_ok["is_file"] is True
    assert body_ok["readable"] is True

    # Outside existing vs missing paths return identical HTTP 400 without probing
    r_out_exists = client.post(
        "/integrations/arr/test-path",
        json={"remote_path": str(outside_existing), "path_mappings": []},
    )
    r_out_missing = client.post(
        "/integrations/arr/test-path",
        json={"remote_path": str(outside_missing), "path_mappings": []},
    )
    assert r_out_exists.status_code == 400
    assert r_out_missing.status_code == 400
    assert r_out_exists.json()["detail"] == r_out_missing.json()["detail"]

    # Caller-supplied path_mappings cannot bypass server-configured media roots
    r_forged = client.post(
        "/integrations/arr/test-path",
        json={
            "remote_path": "/forged/canary.txt",
            "path_mappings": [{"remote": "/forged", "local": str(outside)}],
        },
    )
    assert r_forged.status_code == 400
    assert r_forged.json()["detail"] == r_out_exists.json()["detail"]

    # Symlink inside media root pointing outside is rejected
    escape_link = media_root / "escape.txt"
    try:
        escape_link.symlink_to(outside_existing)
    except OSError:
        pytest.skip("Symlinks not supported in this environment")
    r_link = client.post(
        "/integrations/arr/test-path",
        json={
            "remote_path": "/remote/tv/escape.txt",
            "path_mappings": [{"remote": "/remote/tv", "local": str(media_root)}],
        },
    )
    assert r_link.status_code == 400
    assert r_link.json()["detail"] == r_out_exists.json()["detail"]


def test_deleting_the_gemini_key_keeps_every_other_setting(mock_config):
    """DELETE /api/config/api-key used to rewrite config.json in place, outside the config lock, with the
    schema defaults baked in. It must remove its own key only."""
    storage.save_global_config({"api_key_obfuscated": "abc", "sonarr_url": "http://sonarr.lan:8989"})
    import routers.settings as settings_router
    client = _client(settings_router.router)
    assert client.delete("/api/config/api-key").status_code == 200
    raw = json.loads(mock_config.read_text(encoding="utf-8"))
    assert "api_key_obfuscated" not in raw
    assert raw["sonarr_url"] == "http://sonarr.lan:8989"
    assert "default_target_language" not in raw   # defaults are not written into the file


def test_path_test_accepts_unmapped_and_unsaved_paths_by_default(tmp_path, mock_config):
    """Without strict_media_roots, the path test answers for any path and for mappings not saved yet."""
    from routers.integrations import router as integrations_router

    video = tmp_path / "Show.S01E01.mkv"
    video.write_bytes(b"\0")
    storage.save_global_config({"arr_path_mappings": []})
    client = _client(integrations_router)
    for remote, mappings in (
        (str(video), []),
        ("/remote/Show.S01E01.mkv", [{"remote": "/remote", "local": str(tmp_path)}]),
    ):
        r = client.post("/integrations/arr/test-path", json={"remote_path": remote, "path_mappings": mappings})
        assert r.status_code == 200
        assert r.json()["exists"] is True
