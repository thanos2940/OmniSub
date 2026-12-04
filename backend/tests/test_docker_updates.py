"""Updates of a Docker install (the image sets OMNISUB_DOCKER=1): nothing is installed in place. The check compares
the image's version (or, for the `main` image, its commit) with GitHub and the answer says to pull the new image;
a restart is exit code 42 for the entrypoint's loop. Offline: the GitHub API is faked."""

import io
import json
from urllib.error import HTTPError

import pytest
from fastapi.testclient import TestClient

import version
from services import update_service as us
from services.update_service import UpdateService
from utils import storage

SHA_IMAGE = "c" * 40
SHA_NEWER = "d" * 40


@pytest.fixture
def docker(monkeypatch, tmp_path):
    monkeypatch.setenv("OMNISUB_DOCKER", "1")
    monkeypatch.setenv("OMNISUB_COMMIT", SHA_IMAGE)
    monkeypatch.setenv("OMNISUB_IMAGE_TAG", "latest")
    monkeypatch.setattr(storage, "load_global_config", lambda: {"update_channel": "main", "auto_update_enabled": True})
    s = UpdateService()
    monkeypatch.setattr(s, "CHECK_CACHE_FILE", tmp_path / "update_check.json")
    monkeypatch.setattr(s, "RELEASE_VERSION_FILE", tmp_path / "release_version.json")

    def no_git(*a, **k):
        pytest.fail("a Docker install has no git checkout to run git in")

    monkeypatch.setattr(s, "_run_git", no_git)
    return s


def fake_github(monkeypatch, svc, answers):
    """answers: path -> dict (JSON body) or int (HTTP error code) or Exception."""
    calls = []

    def github_json(path):
        calls.append(path)
        answer = answers[path]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            raise HTTPError(f"https://api.github.com/{path}", answer, "error", {}, io.BytesIO(b""))
        return answer

    monkeypatch.setattr(svc, "_github_json", github_json)
    return calls


def test_the_image_says_it_is_docker_and_which_build_it_is(docker, monkeypatch):
    assert us.install_kind() == "docker"
    assert us.docker_image() == {"tag": "latest", "commit": SHA_IMAGE}
    assert docker.get_current_version_info()["commit_short"] == SHA_IMAGE[:7]
    assert docker.get_installed_release()["tag_name"] == f"v{version.__version__}"
    # The image tag decides the channel, whatever the update_channel setting says.
    assert docker.resolve_channel() == us.CHANNEL_RELEASES
    monkeypatch.setenv("OMNISUB_IMAGE_TAG", "main")
    assert docker.resolve_channel() == us.CHANNEL_MAIN


def test_without_the_variable_it_is_not_docker(monkeypatch):
    monkeypatch.delenv("OMNISUB_DOCKER", raising=False)
    monkeypatch.delenv("OMBISUB_DOCKER", raising=False)
    assert us.install_kind() in ("git", "folder")


@pytest.mark.asyncio
async def test_a_newer_release_is_an_update_to_pull(docker, monkeypatch):
    monkeypatch.setattr(version, "__version__", "1.0.0")
    monkeypatch.setattr(us, "__version__", "1.0.0")
    calls = fake_github(monkeypatch, docker, {"releases/latest": {
        "tag_name": "v1.2.0", "name": "Omnisub 1.2.0", "body": "- Better glossary", "published_at": "2026-12-01T10:00:00Z",
        "html_url": "https://github.com/thanos2940/OmniSub/releases/tag/v1.2.0"}})
    status = await docker.check_for_updates(force=True)
    assert calls == ["releases/latest"]
    assert status["update_available"] is True and status["release_status"] == "new_release_available"
    assert status["latest_release"]["tag_name"] == "v1.2.0" and status["checked"] is True


@pytest.mark.asyncio
async def test_the_same_or_an_older_release_is_not_an_update(docker, monkeypatch):
    monkeypatch.setattr(us, "__version__", "1.2.0")
    fake_github(monkeypatch, docker, {"releases/latest": {"tag_name": "v1.2.0"}})
    assert (await docker.check_for_updates(force=True))["update_available"] is False
    fake_github(monkeypatch, docker, {"releases/latest": {"tag_name": "v1.1.9"}})
    assert (await docker.check_for_updates(force=True))["update_available"] is False


@pytest.mark.asyncio
async def test_no_release_yet_and_no_network_are_told_apart(docker, monkeypatch):
    fake_github(monkeypatch, docker, {"releases/latest": 404})
    status = await docker.check_for_updates(force=True)
    assert status["release_status"] == "no_releases_published" and status["checked"] is True
    assert status["update_available"] is False

    fake_github(monkeypatch, docker, {"releases/latest": OSError("offline")})
    status = await docker.check_for_updates(force=True)
    assert status["checked"] is False and "GitHub" in status["error"]


@pytest.mark.asyncio
async def test_the_main_image_compares_its_commit_with_main(docker, monkeypatch):
    monkeypatch.setenv("OMNISUB_IMAGE_TAG", "main")
    fake_github(monkeypatch, docker, {"commits/main": {
        "sha": SHA_NEWER, "commit": {"message": "Fix the editor\n\nbody", "author": {"name": "dev", "date": "2026-12-02T08:00:00Z"}}}})
    status = await docker.check_for_updates(force=True)
    assert status["channel"] == "main" and status["update_available"] is True
    assert status["commits"][0]["message"] == "Fix the editor"

    fake_github(monkeypatch, docker, {"commits/main": {"sha": SHA_IMAGE, "commit": {"message": "Same"}}})
    assert (await docker.check_for_updates(force=True))["update_available"] is False


@pytest.mark.asyncio
async def test_install_and_update_requests_say_to_pull_the_image(docker):
    result = await docker.apply_update()
    assert result["success"] is False and result["status"] == "docker"
    assert "docker compose pull" in result["message"]
    answer = docker.request_update_when_idle(source="GitHub push")
    assert answer["status"] == "docker" and answer["pending_update"] is None
    assert docker.pending_update_info() is None


def test_endpoints_describe_the_docker_install(docker, monkeypatch):
    from main import app
    import routers.system as system_router
    monkeypatch.setattr(system_router, "update_service", docker)
    monkeypatch.setattr(docker, "schedule_refresh", lambda: False)
    client = TestClient(app)

    body = client.get("/api/system/updates/status").json()
    assert body["install_kind"] == "docker" and body["image_tag"] == "latest"
    assert body["update_commands"] == ["docker compose pull", "docker compose up -d"]
    assert body["version"] == version.__version__ and body["repo"] == "thanos2940/OmniSub"

    resp = client.post("/api/system/updates/apply", json={})
    assert resp.status_code == 409 and "docker compose pull" in resp.json()["detail"]


def test_a_restart_in_docker_is_exit_code_42_for_the_entrypoint(docker, monkeypatch):
    monkeypatch.setenv("OMNISUB_SUPERVISOR", "docker")
    scheduled = []

    class FakeTimer:
        def __init__(self, delay, fn):
            scheduled.append((delay, fn))

        def start(self):
            pass

    monkeypatch.setattr(us.threading, "Timer", FakeTimer)
    exits = []
    monkeypatch.setattr(us.os, "_exit", lambda code: exits.append(code))
    assert docker.trigger_restart() is True
    scheduled[0][1]()
    assert exits == [42]


@pytest.mark.parametrize("candidate,current,newer", [
    ("v1.0.1", "1.0.0", True), ("1.1", "1.0.9", True), ("v2.0.0", "1.9.9", True),
    ("v1.0.0", "1.0.0", False), ("v0.9.0", "1.0.0", False), ("nightly", "1.0.0", False), ("v1.0.0", "", True),
])
def test_version_comparison(candidate, current, newer):
    assert version.is_newer(candidate, current) is newer


def test_a_stale_lock_with_this_process_pid_does_not_block_the_start(tmp_path):
    import os
    import run_server
    (tmp_path / run_server.LOCK_NAME).write_text(json.dumps({"pid": os.getpid(), "port": 2945}), encoding="utf-8")
    path, problem = run_server.acquire_lock(tmp_path, 2945)
    assert problem is None and path is not None
    run_server.release_lock(path)
    assert not (tmp_path / run_server.LOCK_NAME).exists()


@pytest.mark.asyncio
async def test_a_copy_without_git_compares_its_version_with_the_newest_release(monkeypatch, tmp_path):
    """An unzipped download has no git history: it is told about a newer release, not "1 new commit" forever."""
    monkeypatch.delenv("OMNISUB_DOCKER", raising=False)
    monkeypatch.delenv("OMBISUB_DOCKER", raising=False)
    monkeypatch.setattr(us, "install_kind", lambda: "folder")
    monkeypatch.setattr(us, "__version__", "1.0.0")
    monkeypatch.setattr(storage, "load_global_config", lambda: {"update_channel": "main"})
    s = UpdateService()
    monkeypatch.setattr(s, "CHECK_CACHE_FILE", tmp_path / "update_check.json")
    assert s.resolve_channel() == us.CHANNEL_RELEASES
    assert s.get_installed_release()["tag_name"] == "v1.0.0"
    fake_github(monkeypatch, s, {"releases/latest": {"tag_name": "v1.0.0"}})
    assert (await s.check_for_updates(force=True))["update_available"] is False
    fake_github(monkeypatch, s, {"releases/latest": {"tag_name": "v1.0.1"}})
    assert (await s.check_for_updates(force=True))["update_available"] is True


@pytest.mark.asyncio
async def test_a_checkout_ahead_of_the_newest_release_is_not_offered_that_release(monkeypatch, tmp_path):
    """main runs 1.1.0 while the newest release is 1.0.1: installing it would go back, so it is no update."""
    monkeypatch.delenv("OMNISUB_DOCKER", raising=False)
    monkeypatch.setattr(us, "__version__", "1.1.0")
    monkeypatch.setattr(storage, "load_global_config", lambda: {"update_channel": "releases"})
    s = UpdateService()
    monkeypatch.setattr(s, "CHECK_CACHE_FILE", tmp_path / "update_check.json")
    monkeypatch.setattr(s, "is_git_repo", lambda: True)
    monkeypatch.setattr(s, "get_current_version_info", lambda: {"commit_hash": "a" * 40, "commit_short": "aaaaaaa", "branch": "main"})
    monkeypatch.setattr(s, "get_installed_release", lambda: {"tag_name": "v1.0.1-17-gaaaaaaa", "commit_sha": "a" * 40})
    monkeypatch.setattr(s, "fetch_latest_github_release", lambda: {"tag_name": "v1.0.1", "target_commitish": "b" * 40})
    status = await s.check_for_updates(force=True)
    assert status["update_available"] is False
    monkeypatch.setattr(s, "fetch_latest_github_release", lambda: {"tag_name": "v1.2.0", "target_commitish": "b" * 40})
    assert (await s.check_for_updates(force=True))["update_available"] is True
