"""The real Sonarr/Radarr rename webhook (eventType "Rename").

The webhook connection sends ``{"eventType": "Rename", "series"|"movie": {...},
"renamedEpisodeFiles"|"renamedMovieFiles": [{"id", "path", "previousPath", ...}]}``;
``EpisodeFileRenamed`` / ``MovieFileRenamed`` are history event names, still accepted in their
old single-file shape. Offline: the store and watcher are real, Sonarr is a stub.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from integrations import sonarr as sonarr_api
from integrations.media_sync_engine import MediaSyncEngine
from main import app
from routers import integrations as integrations_router
from services.autopilot import service as service_module
from services.autopilot.store import AutopilotStore, iso_utc
from services.autopilot.watcher import ArrWatcher
from utils import storage

T0 = datetime(2026, 10, 14, 12, 0, 0, tzinfo=timezone.utc)
ROOT = "/remote/tv"
TOKEN = "s3cret"


@pytest.fixture
def env(monkeypatch, tmp_path):
    media = tmp_path / "tv"
    media.mkdir()
    cfg = {
        "webhook_secret": TOKEN, "default_target_language": "Greek",
        "sonarr_enabled": True, "sonarr_api_key": "k", "sonarr_url": "http://sonarr",
        "radarr_enabled": True, "radarr_api_key": "k", "radarr_url": "http://radarr",
        "arr_path_mappings": [{"remote": ROOT, "local": str(media)}],
        "autopilot_enabled": True, "autopilot_grace_minutes": 5,
        "autopilot_enabled_at": iso_utc(T0 - timedelta(days=1)),
    }
    storage.save_global_config(cfg)
    store = AutopilotStore(tmp_path / "ap.db", clock=lambda: T0)
    watcher = ArrWatcher(store, clock=lambda: T0)
    monkeypatch.setattr(service_module, "get_service", lambda: SimpleNamespace(watcher=watcher))
    integrations_router._webhook_deduplicator.clear()
    e = SimpleNamespace(media=media, store=store, watcher=watcher, cfg=cfg, client=TestClient(app))

    def autopilot(on):
        storage.save_global_config({**cfg, "autopilot_enabled": on})

    def post(source, payload):
        return e.client.post(f"/api/webhook/{source}?token={TOKEN}", json=payload)

    e.autopilot, e.post = autopilot, post
    yield e
    integrations_router._webhook_deduplicator.clear()
    store.close()


def make_file(env, name, content=b"x"):
    path = env.media / name
    path.write_bytes(content)
    return path


def sonarr_download(ep_id, number, file_id, name):
    return {"eventType": "Download", "series": {"id": 7, "title": "Severance"},
            "episodes": [{"id": ep_id, "seriesId": 7, "seasonNumber": 1, "episodeNumber": number}],
            "episodeFile": {"id": file_id, "path": f"{ROOT}/{name}"}}


def renamed(file_id, old, new):
    return {"id": file_id, "relativePath": new, "path": f"{ROOT}/{new}",
            "previousRelativePath": old, "previousPath": f"{ROOT}/{old}"}


def sonarr_rename(*files):
    return {"eventType": "Rename", "series": {"id": 7, "title": "Severance", "path": f"{ROOT}", "tvdbId": 1},
            "renamedEpisodeFiles": list(files)}


def test_sonarr_rename_with_two_files_updates_both_items_and_moves_greek_sidecars(env):
    make_file(env, "Sev.S01E01.old.mkv")
    greek = make_file(env, "Sev.S01E01.old.el.srt", b"greek")
    make_file(env, "Sev.S01E02.old.mkv")
    one = env.post("sonarr", sonarr_download(101, 1, 201, "Sev.S01E01.old.mkv")).json()["item_id"]
    two = env.post("sonarr", sonarr_download(102, 2, 202, "Sev.S01E02.old.mkv")).json()["item_id"]
    env.store.transition(one, "done", outputs=[str(greek)])
    (env.media / "Sev.S01E01.old.mkv").rename(env.media / "Sev.S01E01.new.mkv")
    (env.media / "Sev.S01E02.old.mkv").rename(env.media / "Sev.S01E02.new.mkv")

    r = env.post("sonarr", sonarr_rename(renamed(201, "Sev.S01E01.old.mkv", "Sev.S01E01.new.mkv"),
                                          renamed(202, "Sev.S01E02.old.mkv", "Sev.S01E02.new.mkv")))
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "queued" and body["autopilot"] is True
    assert body["files"] == 2 and body["renamed"] == 2
    first, second = env.store.get(one), env.store.get(two)
    assert first["media_path"] == str(env.media / "Sev.S01E01.new.mkv") and first["state"] == "done"
    assert second["media_path"] == str(env.media / "Sev.S01E02.new.mkv") and second["state"] == "waiting"
    assert (env.media / "Sev.S01E01.new.el.srt").read_bytes() == b"greek" and not greek.exists()
    assert first["outputs"] == [str(env.media / "Sev.S01E01.new.el.srt")]


def test_sonarr_rename_matches_by_previous_path_when_the_file_id_is_unknown(env):
    item = env.post("sonarr", sonarr_download(101, 1, 201, "Sev.S01E01.old.mkv")).json()["item_id"]
    entry = renamed(None, "Sev.S01E01.old.mkv", "Sev.S01E01.new.mkv")
    body = env.post("sonarr", {**sonarr_rename(entry), "series": {"id": 99, "title": "Renamed Show"}}).json()
    assert body["renamed"] == 1
    assert env.store.get(item)["media_path"] == str(env.media / "Sev.S01E01.new.mkv")


def test_radarr_rename_updates_the_movie_item(env):
    make_file(env, "Heat.old.mkv")
    greek = make_file(env, "Heat.old.el.srt", b"greek")
    item = env.post("radarr", {"eventType": "Download", "movie": {"id": 60, "title": "Heat", "year": 1995},
                               "movieFile": {"id": 700, "path": f"{ROOT}/Heat.old.mkv"}}).json()["item_id"]
    env.store.transition(item, "done", outputs=[str(greek)])
    (env.media / "Heat.old.mkv").rename(env.media / "Heat.new.mkv")

    r = env.post("radarr", {"eventType": "Rename",
                            "movie": {"id": 60, "title": "Heat", "folderPath": ROOT},
                            "renamedMovieFiles": [renamed(700, "Heat.old.mkv", "Heat.new.mkv")]})
    assert r.status_code == 200 and r.json()["files"] == 1 and r.json()["renamed"] == 1
    got = env.store.get(item)
    assert got["media_path"] == str(env.media / "Heat.new.mkv")
    assert (env.media / "Heat.new.el.srt").read_bytes() == b"greek"
    assert got["outputs"] == [str(env.media / "Heat.new.el.srt")]


def test_rename_right_after_the_download_is_not_dropped_as_a_duplicate(env, monkeypatch):
    env.autopilot(False)
    imports, renames = [], []

    async def fake_import(payload):
        imports.append(payload)

    async def fake_rename(payload):
        renames.append(payload)

    monkeypatch.setattr(integrations_router, "_process_sonarr_webhook", fake_import)
    monkeypatch.setattr(integrations_router, "_process_sonarr_rename", fake_rename)
    assert env.post("sonarr", sonarr_download(101, 1, 201, "Sev.S01E01.old.mkv")).json()["status"] == "queued"
    rename = sonarr_rename(renamed(201, "Sev.S01E01.old.mkv", "Sev.S01E01.new.mkv"))
    body = env.post("sonarr", rename).json()
    assert body == {"status": "queued", "files": 1}
    assert len(imports) == 1 and renames == [rename]
    # the same rename again within the window is a duplicate
    assert env.post("sonarr", rename).json()["reason"] == "duplicate"


def test_rename_with_autopilot_off_reimports_each_file_like_the_single_file_rename(env, monkeypatch):
    env.autopilot(False)
    calls = []

    async def get_episodes(cfg, series_id):
        assert series_id == 7
        return [{"id": 101, "seriesId": 7, "seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 201},
                {"id": 103, "seriesId": 7, "seasonNumber": 1, "episodeNumber": 4, "episodeFileId": 202},
                {"id": 102, "seriesId": 7, "seasonNumber": 1, "episodeNumber": 3, "episodeFileId": 202}]

    async def process(self, payload, storage_mod, parse_srt):
        calls.append(payload)

    monkeypatch.setattr(sonarr_api, "get_episodes", get_episodes)
    monkeypatch.setattr(MediaSyncEngine, "process_sonarr_webhook", process)
    body = env.post("sonarr", sonarr_rename(renamed(201, "a.mkv", "A.mkv"), renamed(202, "b.mkv", "B.mkv"),
                                            renamed(203, "c.mkv", "C.mkv"))).json()
    assert body == {"status": "queued", "files": 3}
    assert [c["episodeFile"] for c in calls] == [{"id": 201, "path": f"{ROOT}/A.mkv"},
                                                {"id": 202, "path": f"{ROOT}/B.mkv"}]
    assert [e["id"] for e in calls[1]["episodes"]] == [102, 103]  # lowest episode first, as the import reads [0]


def test_radarr_rename_with_autopilot_off_reimports_the_movie(env, monkeypatch):
    env.autopilot(False)
    calls = []

    async def process(self, payload, storage_mod, parse_srt):
        calls.append(payload)

    monkeypatch.setattr(MediaSyncEngine, "process_radarr_webhook", process)
    movie = {"id": 60, "title": "Heat", "folderPath": ROOT}
    body = env.post("radarr", {"eventType": "Rename", "movie": movie,
                               "renamedMovieFiles": [renamed(700, "Heat.old.mkv", "Heat.new.mkv")]}).json()
    assert body == {"status": "queued", "files": 1}
    assert calls == [{"eventType": "Rename", "movie": movie, "movieFile": {"id": 700, "path": f"{ROOT}/Heat.new.mkv"}}]


def test_legacy_episode_file_renamed_shape_still_works(env):
    item = env.post("sonarr", sonarr_download(101, 1, 201, "Sev.S01E01.old.mkv")).json()["item_id"]
    legacy = {**sonarr_download(101, 1, 201, "Sev.S01E01.new.mkv"), "eventType": "EpisodeFileRenamed"}
    r = env.post("sonarr", legacy)
    assert r.status_code == 200 and r.json()["item_id"] == item
    assert env.store.get(item)["media_path"] == str(env.media / "Sev.S01E01.new.mkv")


@pytest.mark.parametrize("on", [True, False])
def test_rename_with_an_empty_list_is_answered_without_error(env, on):
    env.autopilot(on)
    r = env.post("sonarr", sonarr_rename())
    assert r.status_code == 200 and r.json() == {"status": "ignored", "eventType": "Rename", "files": 0}
    r = env.post("radarr", {"eventType": "Rename", "movie": {"id": 60, "title": "Heat"}, "renamedMovieFiles": []})
    assert r.status_code == 200 and r.json()["files"] == 0


def test_malformed_rename_is_rejected(env):
    assert env.post("sonarr", {"eventType": "Rename", "renamedEpisodeFiles": []}).status_code == 400
    assert env.post("sonarr", {"eventType": "Rename", "series": {"title": "X"}}).status_code == 400
    assert env.post("radarr", {"eventType": "Rename", "movie": {"title": "X"},
                               "renamedMovieFiles": [{"id": 1}]}).status_code == 400


def test_bulk_rename_webhook_scans_each_parent_dir_once_and_never_calls_store_list(env, monkeypatch):
    import os
    from utils import media_roots

    s1 = env.media / "Season 1"
    s2 = env.media / "Season 2"
    s1.mkdir()
    s2.mkdir()

    item_ids = []
    entries = []
    for idx, (folder_name, ep_num) in enumerate(
        [("Season 1", 1), ("Season 1", 2), ("Season 1", 3), ("Season 2", 1), ("Season 2", 2)],
        start=1,
    ):
        old_rel = f"{folder_name}/Show.S0{1 if folder_name == 'Season 1' else 2}E0{ep_num}.old.mkv"
        new_rel = f"{folder_name}/Show.S0{1 if folder_name == 'Season 1' else 2}E0{ep_num}.new.mkv"
        make_file(env, old_rel)
        greek_srt = make_file(env, old_rel.replace(".mkv", ".el.srt"), b"el-srt")
        greek_ass = make_file(env, old_rel.replace(".mkv", ".el.ass"), b"el-ass")
        make_file(env, old_rel.replace(".mkv", ".en.srt"), b"en-srt")

        item_id = env.post("sonarr", sonarr_download(100 + idx, ep_num, 200 + idx, old_rel)).json()["item_id"]
        env.store.transition(item_id, "done", outputs=[str(greek_srt), str(greek_ass)])
        (env.media / old_rel).rename(env.media / new_rel)
        item_ids.append((item_id, new_rel))
        entries.append(renamed(200 + idx, old_rel, new_rel))

    def _forbid_list(*args, **kwargs):
        raise AssertionError("store.list must not be called during Rename webhooks")

    monkeypatch.setattr(env.store, "list", _forbid_list)

    scandir_calls = []
    orig_scandir = os.scandir

    def _counting_scandir(path="."):
        scandir_calls.append(os.path.normcase(os.path.normpath(str(path))))
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", _counting_scandir)

    mapped_roots_calls = []
    orig_mapped_roots = media_roots.mapped_roots

    def _counting_mapped_roots(*args, **kwargs):
        mapped_roots_calls.append(1)
        return orig_mapped_roots(*args, **kwargs)

    monkeypatch.setattr(media_roots, "mapped_roots", _counting_mapped_roots)

    moved_items = env.watcher.ingest_rename_webhook("sonarr", sonarr_rename(*entries))
    assert len(moved_items) == 5
    assert len(mapped_roots_calls) == 1
    assert len(scandir_calls) == 2
    assert set(scandir_calls) == {
        os.path.normcase(os.path.normpath(str(s1))),
        os.path.normcase(os.path.normpath(str(s2))),
    }

    for item_id, new_rel in item_ids:
        got = env.store.get(item_id)
        assert got["media_path"] == str(env.media / new_rel)
        assert (env.media / new_rel.replace(".mkv", ".el.srt")).read_bytes() == b"el-srt"
        assert (env.media / new_rel.replace(".mkv", ".el.ass")).read_bytes() == b"el-ass"
        assert (env.media / new_rel.replace(".mkv", ".en.srt")).read_bytes() == b"en-srt"


def test_bulk_rename_webhook_path_fallback_uses_batch_lookup_without_store_list(env, monkeypatch):
    import os

    s1 = env.media / "Season 1"
    s1.mkdir()

    item_ids = []
    entries = []
    for ep_num in range(1, 5):
        old_rel = f"Season 1/Show.S01E0{ep_num}.old.mkv"
        new_rel = f"Season 1/Show.S01E0{ep_num}.new.mkv"
        make_file(env, old_rel)
        make_file(env, old_rel.replace(".mkv", ".el.srt"), b"greek")
        item_id = env.post("sonarr", sonarr_download(100 + ep_num, ep_num, 300 + ep_num, old_rel)).json()["item_id"]
        (env.media / old_rel).rename(env.media / new_rel)
        item_ids.append((item_id, new_rel))
        entries.append(renamed(None, old_rel, new_rel))

    def _forbid_list(*args, **kwargs):
        raise AssertionError("store.list must not be called during Rename path fallback")

    monkeypatch.setattr(env.store, "list", _forbid_list)

    scandir_calls = []
    orig_scandir = os.scandir

    def _counting_scandir(path="."):
        scandir_calls.append(str(path))
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", _counting_scandir)

    r = env.post("sonarr", {**sonarr_rename(*entries), "series": {"id": 99, "title": "Renamed Show", "path": ROOT}})
    assert r.status_code == 200
    body = r.json()
    assert body["files"] == 4 and body["renamed"] == 4
    assert len(scandir_calls) == 1
    for item_id, new_rel in item_ids:
        assert env.store.get(item_id)["media_path"] == str(env.media / new_rel)
        assert (env.media / new_rel.replace(".mkv", ".el.srt")).read_bytes() == b"greek"

