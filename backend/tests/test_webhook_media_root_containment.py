"""Regression tests for canonical media-root containment on Sonarr/Radarr webhooks.

Covers:
- Shared media-root containment helpers in utils.media_roots (excluding DATA_DIR / PROJECTS_DIR by default).
- Synchronous HTTP 400 validation in POST /api/webhook/sonarr and POST /api/webhook/radarr
  for Download, EpisodeFileRenamed, MovieFileRenamed, and Rename in both standard sync and
  Autopilot modes.
- Rejection of outside-root raw paths, '..' traversal escapes, symlink escapes, internal
  DATA_DIR/PROJECTS_DIR targets, and unconfigured media roots (fail-closed).
- Defense-in-depth refusal when MediaSyncEngine or ArrWatcher (AutopilotWatcher) are invoked
  directly with unvalidated payloads.
- Continued normal operation for valid payloads inside configured arr_path_mappings.
"""

import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from integrations.media_sync_engine import MediaSyncEngine
from integrations.path_resolver import PathResolver
from main import app
from routers import integrations as integrations_router
from services.autopilot import service as service_module
from services.autopilot.store import AutopilotStore, iso_utc
from services.autopilot.watcher import ArrWatcher
from utils import media_roots
from utils import paths as paths_mod
from utils import storage
from utils.srt_parser import parse_srt

T0 = datetime(2026, 10, 14, 12, 0, 0, tzinfo=timezone.utc)
REMOTE_ROOT = "/remote/media"
WEBHOOK_SECRET = "super-secret-webhook-token-xyz"


def _write_srt(path: Path, text: str = "Hello world") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"1\n00:00:01,000 --> 00:00:02,000\n{text}\n", encoding="utf-8")
    return path


@pytest.fixture
def webhook_env(tmp_path, monkeypatch):
    allowed = tmp_path / "allowed-media"
    outside = tmp_path / "outside-media"
    allowed.mkdir()
    outside.mkdir()

    # Canary subtitle outside allowed root (matches task acceptance proof)
    canary_srt = _write_srt(outside / "CanaryShow.S01E01.en.srt", "CANARY SECRET LINE")
    canary_mkv = outside / "CanaryShow.S01E01.mkv"
    canary_mkv.write_bytes(b"fake-mkv")

    # Symlink inside allowed root escaping to outside root
    escape_link = allowed / "escape_link"
    os.symlink(outside, escape_link)

    cfg = {
        "webhook_secret": WEBHOOK_SECRET,
        "strict_media_roots": True,
        "default_target_language": "Greek",
        "arr_source_language": "en",
        "arr_path_mappings": [{"remote": REMOTE_ROOT, "local": str(allowed)}],
        "autopilot_enabled": False,
        "autopilot_grace_minutes": 5,
        "autopilot_enabled_at": iso_utc(T0 - timedelta(days=1)),
    }
    storage.save_global_config(cfg)

    store = AutopilotStore(tmp_path / "ap.db", clock=lambda: T0)
    watcher = ArrWatcher(store, clock=lambda: T0)
    monkeypatch.setattr(service_module, "get_service", lambda: SimpleNamespace(watcher=watcher))
    integrations_router._webhook_deduplicator.clear()

    client = TestClient(app)

    def set_config(**overrides):
        updated = {**cfg, **overrides}
        storage.save_global_config(updated)
        return updated

    def post(source: str, payload: dict):
        return client.post(
            f"/api/webhook/{source}",
            json=payload,
            headers={"X-Omnisub-Token": WEBHOOK_SECRET},
        )

    env = SimpleNamespace(
        allowed=allowed,
        outside=outside,
        escape_link=escape_link,
        canary_srt=canary_srt,
        canary_mkv=canary_mkv,
        store=store,
        watcher=watcher,
        cfg=cfg,
        client=client,
        set_config=set_config,
        post=post,
    )
    yield env
    integrations_router._webhook_deduplicator.clear()
    store.close()


# ---------------------------------------------------------------------------
# 1. Shared media-root containment helpers
# ---------------------------------------------------------------------------

def test_configured_media_roots_collects_all_mapping_keys_and_excludes_app_dirs(tmp_path):
    r1 = tmp_path / "arr_root"
    r2 = tmp_path / "plex_root"
    r3 = tmp_path / "generic_root"
    cfg = {
        "arr_path_mappings": [{"remote": "/r1", "local": str(r1)}],
        "plex_path_mappings": [{"remote": "/r2", "local_path": str(r2)}],
        "path_mappings": [{"remote": "/r3", "local": str(r3)}],
    }

    webhook_roots = media_roots.configured_media_roots(cfg, include_app_dirs=False)
    assert r1.resolve() in webhook_roots
    assert r2.resolve() in webhook_roots
    assert r3.resolve() in webhook_roots
    assert paths_mod.DATA_DIR.resolve() not in webhook_roots
    assert storage.PROJECTS_DIR.resolve() not in webhook_roots

    app_roots = media_roots.configured_media_roots(cfg, include_app_dirs=True)
    assert paths_mod.DATA_DIR.resolve() in app_roots
    assert storage.PROJECTS_DIR.resolve() in app_roots


def test_validate_media_path_containment_fails_closed_when_unconfigured(tmp_path):
    canonical, err = media_roots.validate_media_path_containment(str(tmp_path / "a.mkv"), [])
    assert canonical is None
    assert err and "No media root directories are configured" in err


def test_validate_media_path_containment_rejects_traversal_and_symlinks(tmp_path):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    link = allowed / "link_out"
    os.symlink(outside, link)

    roots = [allowed.resolve()]

    # Valid path inside root
    c, err = media_roots.validate_media_path_containment(str(allowed / "Show" / "ep.mkv"), roots)
    assert err is None and c == (allowed / "Show" / "ep.mkv").resolve(strict=False)

    # '..' traversal escape
    c, err = media_roots.validate_media_path_containment(str(allowed / ".." / "outside" / "ep.mkv"), roots)
    assert c is None and err is not None

    # Symlink escape
    c, err = media_roots.validate_media_path_containment(str(link / "ep.mkv"), roots)
    assert c is None and err is not None

    # Null byte
    c, err = media_roots.validate_media_path_containment(f"{allowed}/ep.mkv\x00.srt", roots)
    assert c is None and err is not None


# ---------------------------------------------------------------------------
# 2. HTTP Webhook Rejection Tests (Standard Sync & Autopilot Modes)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("autopilot", [False, True])
def test_sonarr_download_canary_outside_root_returns_400_and_imports_nothing(webhook_env, autopilot, caplog):
    """Reproduces the exact acceptance proof script: outside-root canary must return HTTP 400."""
    webhook_env.set_config(autopilot_enabled=autopilot)
    payload = {
        "eventType": "Download",
        "series": {"id": 999, "title": "CanaryShow", "path": str(webhook_env.outside)},
        "episodes": [{"id": 1, "seasonNumber": 1, "episodeNumber": 1, "title": "Canary"}],
        "episodeFile": {"id": 1, "path": str(webhook_env.canary_mkv)},
    }

    with caplog.at_level(logging.WARNING):
        resp = webhook_env.post("sonarr", payload)

    assert resp.status_code == 400
    assert WEBHOOK_SECRET not in resp.text
    assert WEBHOOK_SECRET not in caplog.text
    assert not (storage.PROJECTS_DIR / "CanaryShow" / "episodes" / "S01E01" / "data.json").exists()
    assert webhook_env.store.list()[0] == []


@pytest.mark.parametrize("autopilot", [False, True])
@pytest.mark.parametrize("attack_kind", ["outside_raw", "dotdot_escape", "symlink_escape", "data_dir", "projects_dir"])
def test_sonarr_download_rejects_escape_vectors(webhook_env, autopilot, attack_kind):
    webhook_env.set_config(autopilot_enabled=autopilot)

    if attack_kind == "outside_raw":
        bad_path = str(webhook_env.outside / "CanaryShow.S01E01.mkv")
    elif attack_kind == "dotdot_escape":
        bad_path = f"{REMOTE_ROOT}/../outside-media/CanaryShow.S01E01.mkv"
    elif attack_kind == "symlink_escape":
        bad_path = f"{REMOTE_ROOT}/escape_link/CanaryShow.S01E01.mkv"
    elif attack_kind == "data_dir":
        bad_path = str(paths_mod.DATA_DIR / "config.json")
    else:
        bad_path = str(storage.PROJECTS_DIR / "CanaryShow" / "S01E01.mkv")

    payload = {
        "eventType": "Download",
        "series": {"id": 999, "title": "CanaryShow"},
        "episodes": [{"id": 1, "seasonNumber": 1, "episodeNumber": 1, "title": "Canary"}],
        "episodeFile": {"id": 1, "path": bad_path},
    }

    resp = webhook_env.post("sonarr", payload)
    assert resp.status_code == 400
    assert not (storage.PROJECTS_DIR / "CanaryShow" / "episodes" / "S01E01" / "data.json").exists()
    assert webhook_env.store.list()[0] == []


@pytest.mark.parametrize("autopilot", [False, True])
@pytest.mark.parametrize("attack_kind", ["outside_file", "dotdot_file", "symlink_file", "outside_movie_path", "outside_folder_path"])
def test_radarr_download_rejects_escape_vectors(webhook_env, autopilot, attack_kind):
    webhook_env.set_config(autopilot_enabled=autopilot)

    movie = {"id": 55, "title": "CanaryMovie", "year": 2024}
    file_path = f"{REMOTE_ROOT}/CanaryMovie.mkv"

    if attack_kind == "outside_file":
        file_path = str(webhook_env.outside / "CanaryMovie.mkv")
    elif attack_kind == "dotdot_file":
        file_path = f"{REMOTE_ROOT}/../outside-media/CanaryMovie.mkv"
    elif attack_kind == "symlink_file":
        file_path = f"{REMOTE_ROOT}/escape_link/CanaryMovie.mkv"
    elif attack_kind == "outside_movie_path":
        movie["path"] = str(webhook_env.outside)
    elif attack_kind == "outside_folder_path":
        movie["folderPath"] = str(webhook_env.outside)

    payload = {
        "eventType": "Download",
        "movie": movie,
        "movieFile": {"id": 501, "path": file_path},
    }

    resp = webhook_env.post("radarr", payload)
    assert resp.status_code == 400
    assert webhook_env.store.list()[0] == []


@pytest.mark.parametrize("autopilot", [False, True])
def test_webhooks_fail_closed_when_no_media_roots_configured(webhook_env, autopilot):
    webhook_env.set_config(
        autopilot_enabled=autopilot,
        arr_path_mappings=[],
        plex_path_mappings=[],
        path_mappings=[],
    )

    sonarr_resp = webhook_env.post("sonarr", {
        "eventType": "Download",
        "series": {"id": 1, "title": "Show"},
        "episodes": [{"id": 10, "seasonNumber": 1, "episodeNumber": 1}],
        "episodeFile": {"id": 20, "path": str(webhook_env.allowed / "Show.S01E01.mkv")},
    })
    assert sonarr_resp.status_code == 400
    assert "No media root directories are configured" in sonarr_resp.json()["detail"]["details"]

    radarr_resp = webhook_env.post("radarr", {
        "eventType": "Download",
        "movie": {"id": 2, "title": "Movie"},
        "movieFile": {"id": 30, "path": str(webhook_env.allowed / "Movie.mkv")},
    })
    assert radarr_resp.status_code == 400
    assert "No media root directories are configured" in radarr_resp.json()["detail"]["details"]


@pytest.mark.parametrize("autopilot", [False, True])
def test_rename_and_legacy_renamed_webhooks_reject_outside_paths(webhook_env, autopilot):
    webhook_env.set_config(autopilot_enabled=autopilot)

    # Legacy EpisodeFileRenamed with traversal
    resp = webhook_env.post("sonarr", {
        "eventType": "EpisodeFileRenamed",
        "series": {"id": 7, "title": "Severance"},
        "episodes": [{"id": 101, "seasonNumber": 1, "episodeNumber": 1}],
        "episodeFile": {"id": 201, "path": f"{REMOTE_ROOT}/../outside-media/New.mkv"},
    })
    assert resp.status_code == 400

    # Legacy MovieFileRenamed with symlink escape
    resp = webhook_env.post("radarr", {
        "eventType": "MovieFileRenamed",
        "movie": {"id": 60, "title": "Heat"},
        "movieFile": {"id": 700, "path": f"{REMOTE_ROOT}/escape_link/Heat.new.mkv"},
    })
    assert resp.status_code == 400

    # Sonarr Rename with outside path
    resp = webhook_env.post("sonarr", {
        "eventType": "Rename",
        "series": {"id": 7, "title": "Severance", "path": REMOTE_ROOT},
        "renamedEpisodeFiles": [
            {"id": 201, "path": str(webhook_env.outside / "New.mkv"), "previousPath": f"{REMOTE_ROOT}/Old.mkv"},
        ],
    })
    assert resp.status_code == 400

    # Sonarr Rename with outside previousPath
    resp = webhook_env.post("sonarr", {
        "eventType": "Rename",
        "series": {"id": 7, "title": "Severance", "path": REMOTE_ROOT},
        "renamedEpisodeFiles": [
            {"id": 201, "path": f"{REMOTE_ROOT}/New.mkv", "previousPath": str(webhook_env.outside / "Old.mkv")},
        ],
    })
    assert resp.status_code == 400

    # Sonarr Rename with outside series.path
    resp = webhook_env.post("sonarr", {
        "eventType": "Rename",
        "series": {"id": 7, "title": "Severance", "path": str(webhook_env.outside)},
        "renamedEpisodeFiles": [
            {"id": 201, "path": f"{REMOTE_ROOT}/New.mkv", "previousPath": f"{REMOTE_ROOT}/Old.mkv"},
        ],
    })
    assert resp.status_code == 400

    # Radarr Rename with traversal in renamedMovieFiles[*].path
    resp = webhook_env.post("radarr", {
        "eventType": "Rename",
        "movie": {"id": 60, "title": "Heat", "path": REMOTE_ROOT},
        "renamedMovieFiles": [
            {"id": 700, "path": f"{REMOTE_ROOT}/../outside-media/Heat.new.mkv", "previousPath": f"{REMOTE_ROOT}/Heat.old.mkv"},
        ],
    })
    assert resp.status_code == 400

    # Radarr Rename with outside previousPath
    resp = webhook_env.post("radarr", {
        "eventType": "Rename",
        "movie": {"id": 60, "title": "Heat", "path": REMOTE_ROOT},
        "renamedMovieFiles": [
            {"id": 700, "path": f"{REMOTE_ROOT}/Heat.new.mkv", "previousPath": str(webhook_env.outside / "Heat.old.mkv")},
        ],
    })
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# 3. Valid Webhook Workflows Inside Configured Media Roots Still Succeed
# ---------------------------------------------------------------------------

def test_valid_sonarr_download_imports_inside_allowed_root_standard_sync(webhook_env):
    webhook_env.set_config(autopilot_enabled=False)
    valid_mkv = webhook_env.allowed / "ValidShow.S01E01.mkv"
    valid_mkv.write_bytes(b"video")
    _write_srt(webhook_env.allowed / "ValidShow.S01E01.en.srt", "Valid subtitle line")

    resp = webhook_env.post("sonarr", {
        "eventType": "Download",
        "series": {"id": 10, "title": "ValidShow", "path": REMOTE_ROOT},
        "episodes": [{"id": 101, "seasonNumber": 1, "episodeNumber": 1, "title": "Pilot"}],
        "episodeFile": {"id": 201, "path": f"{REMOTE_ROOT}/ValidShow.S01E01.mkv"},
    })
    assert resp.status_code == 200
    assert resp.json() == {"status": "queued"}
    assert (storage.PROJECTS_DIR / "ValidShow" / "episodes" / "S01E01" / "data.json").exists()


def test_valid_autopilot_download_and_rename_moves_sidecars_inside_allowed_root(webhook_env):
    webhook_env.set_config(autopilot_enabled=True)
    old_mkv = webhook_env.allowed / "ValidShow.S01E01.old.mkv"
    old_mkv.write_bytes(b"video")
    old_sidecar = _write_srt(webhook_env.allowed / "ValidShow.S01E01.old.el.srt", "Greek line")

    dl = webhook_env.post("sonarr", {
        "eventType": "Download",
        "series": {"id": 10, "title": "ValidShow", "path": REMOTE_ROOT},
        "episodes": [{"id": 101, "seasonNumber": 1, "episodeNumber": 1, "title": "Pilot"}],
        "episodeFile": {"id": 201, "path": f"{REMOTE_ROOT}/ValidShow.S01E01.old.mkv"},
    })
    assert dl.status_code == 200
    item_id = dl.json()["item_id"]
    webhook_env.store.transition(item_id, "done", outputs=[str(old_sidecar)])

    old_mkv.rename(webhook_env.allowed / "ValidShow.S01E01.new.mkv")
    ren = webhook_env.post("sonarr", {
        "eventType": "Rename",
        "series": {"id": 10, "title": "ValidShow", "path": REMOTE_ROOT},
        "renamedEpisodeFiles": [{
            "id": 201,
            "path": f"{REMOTE_ROOT}/ValidShow.S01E01.new.mkv",
            "previousPath": f"{REMOTE_ROOT}/ValidShow.S01E01.old.mkv",
        }],
    })
    assert ren.status_code == 200
    assert ren.json()["renamed"] == 1
    assert (webhook_env.allowed / "ValidShow.S01E01.new.el.srt").exists()
    assert not old_sidecar.exists()


# ---------------------------------------------------------------------------
# 4. Defense-in-Depth Direct Invocation Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_media_sync_engine_refuses_outside_root_paths_directly(webhook_env):
    resolver = PathResolver([{"remote": REMOTE_ROOT, "local": str(webhook_env.allowed)}])
    engine = MediaSyncEngine(resolver=resolver, target_lang_code="el", target_language="Greek")
    engine.scanner.scan_media_file = MagicMock(side_effect=AssertionError("scanner must not be called"))

    for bad_path in (
        str(webhook_env.canary_mkv),
        f"{REMOTE_ROOT}/../outside-media/CanaryShow.S01E01.mkv",
        f"{REMOTE_ROOT}/escape_link/CanaryShow.S01E01.mkv",
    ):
        res = await engine.process_sonarr_webhook(
            {
                "eventType": "Download",
                "series": {"id": 999, "title": "CanaryShow"},
                "episodes": [{"id": 1, "seasonNumber": 1, "episodeNumber": 1, "title": "Canary"}],
                "episodeFile": {"id": 1, "path": bad_path},
            },
            storage,
            parse_srt,
        )
        assert res is None

        res_radarr = await engine.process_radarr_webhook(
            {
                "eventType": "Download",
                "movie": {"id": 55, "title": "CanaryMovie"},
                "movieFile": {"id": 501, "path": bad_path},
            },
            storage,
            parse_srt,
        )
        assert res_radarr is None

    engine.scanner.scan_media_file.assert_not_called()


def test_autopilot_watcher_refuses_outside_root_paths_and_never_renames_sidecars(webhook_env):
    webhook_env.set_config(autopilot_enabled=True)

    # Seed one valid item inside allowed root
    valid_mkv = webhook_env.allowed / "Show.S01E01.mkv"
    valid_mkv.write_bytes(b"video")
    valid_item = webhook_env.watcher.ingest_webhook("sonarr", {
        "eventType": "Download",
        "series": {"id": 7, "title": "Show", "path": REMOTE_ROOT},
        "episodes": [{"id": 101, "seriesId": 7, "seasonNumber": 1, "episodeNumber": 1}],
        "episodeFile": {"id": 201, "path": f"{REMOTE_ROOT}/Show.S01E01.mkv"},
    })
    assert valid_item is not None

    webhook_env.watcher.rename_sidecars = MagicMock(side_effect=AssertionError("rename_sidecars must not be called"))

    # Direct Download with outside path, traversal, and symlink escape -> refused
    for bad_path in (
        str(webhook_env.canary_mkv),
        f"{REMOTE_ROOT}/../outside-media/CanaryShow.S01E01.mkv",
        f"{REMOTE_ROOT}/escape_link/CanaryShow.S01E01.mkv",
    ):
        assert webhook_env.watcher.ingest_webhook("sonarr", {
            "eventType": "Download",
            "series": {"id": 999, "title": "CanaryShow"},
            "episodes": [{"id": 2, "seriesId": 999, "seasonNumber": 1, "episodeNumber": 1}],
            "episodeFile": {"id": 999, "path": bad_path},
        }) is None

        assert webhook_env.watcher.ingest_webhook("radarr", {
            "eventType": "Download",
            "movie": {"id": 888, "title": "CanaryMovie"},
            "movieFile": {"id": 888, "path": bad_path},
        }) is None

        # Direct EpisodeFileRenamed targeting outside path -> refused, no rename_sidecars
        assert webhook_env.watcher.ingest_webhook("sonarr", {
            "eventType": "EpisodeFileRenamed",
            "series": {"id": 7, "title": "Show"},
            "episodes": [{"id": 101, "seriesId": 7, "seasonNumber": 1, "episodeNumber": 1}],
            "episodeFile": {"id": 201, "path": bad_path},
        }) is None

        # Direct Rename webhook targeting outside path -> refused, no rename_sidecars
        assert webhook_env.watcher.ingest_rename_webhook("sonarr", {
            "eventType": "Rename",
            "series": {"id": 7, "title": "Show", "path": REMOTE_ROOT},
            "renamedEpisodeFiles": [{"id": 201, "path": bad_path, "previousPath": f"{REMOTE_ROOT}/Show.S01E01.mkv"}],
        }) == []

    webhook_env.watcher.rename_sidecars.assert_not_called()
    assert webhook_env.store.get(valid_item["id"])["media_path"] == str(valid_mkv.resolve())


# ---------------------------------------------------------------------------
# 5. Default: strict_media_roots off
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("autopilot", [False, True])
def test_webhooks_work_without_any_mapping_by_default(webhook_env, autopilot):
    """Media mounted at the same path everywhere needs no mapping (README), so webhooks must work without one."""
    webhook_env.set_config(autopilot_enabled=autopilot, strict_media_roots=False, arr_path_mappings=[])
    video = webhook_env.allowed / "OpenShow.S01E01.mkv"
    video.write_bytes(b"video")
    _write_srt(webhook_env.allowed / "OpenShow.S01E01.en.srt", "Plain line")

    resp = webhook_env.post("sonarr", {
        "eventType": "Download",
        "series": {"id": 10, "title": "OpenShow", "path": str(webhook_env.allowed)},
        "episodes": [{"id": 101, "seasonNumber": 1, "episodeNumber": 1, "title": "Pilot"}],
        "episodeFile": {"id": 201, "path": str(video)},
    })
    assert resp.status_code == 200
    if autopilot:
        assert webhook_env.store.get(resp.json()["item_id"])["media_path"] == str(video)
    else:
        assert (storage.PROJECTS_DIR / "OpenShow" / "episodes" / "S01E01" / "data.json").exists()


@pytest.mark.parametrize("bad", ["{allowed}/../outside-media/CanaryShow.S01E01.mkv", "{projects}/Show/S01E01.mkv"])
def test_webhooks_refuse_traversal_and_own_data_by_default(webhook_env, bad):
    webhook_env.set_config(strict_media_roots=False, arr_path_mappings=[])
    path = bad.format(allowed=webhook_env.allowed, projects=storage.PROJECTS_DIR)
    resp = webhook_env.post("sonarr", {
        "eventType": "Download",
        "series": {"id": 999, "title": "CanaryShow"},
        "episodes": [{"id": 1, "seasonNumber": 1, "episodeNumber": 1}],
        "episodeFile": {"id": 1, "path": path},
    })
    assert resp.status_code == 400
