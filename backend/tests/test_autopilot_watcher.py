"""Autopilot watcher (services/autopilot/watcher.py): history polling, webhooks, reconcile.

Sonarr/Radarr are faked by replacing the client functions; nothing touches the network.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_media_settle_wait(monkeypatch):
    monkeypatch.setattr("services.autopilot.pipeline.MIN_MEDIA_AGE_SECONDS", 0)

from integrations import radarr as radarr_api
from integrations import sonarr as sonarr_api
from services.autopilot.store import AutopilotStore, iso_utc, parse_iso
from services.autopilot.watcher import ArrMediaInfo, ArrWatcher
from utils import storage
from utils.translation_queue import KIND_EXTRACTION, PRIORITY_WEBHOOK, TranslationQueue

T0 = datetime(2026, 10, 14, 12, 0, 0, tzinfo=timezone.utc)
SONARR_ROOT = "/remote/tv"


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


class FakeArr:
    """In-memory Sonarr + Radarr behind the client functions the watcher uses."""

    def __init__(self, monkeypatch):
        self.history = {"sonarr": [], "radarr": []}
        self.episodes = {}      # id -> episode dict
        self.episode_files = {}  # id -> file dict
        self.series = {}
        self.movies = {}
        self.movie_files = {}
        self.tags = []
        self.down = {"sonarr": False, "radarr": False}
        self.fail_episode = set()
        self.history_calls = []

        async def s_history(cfg, since, event_type):
            self.history_calls.append(("sonarr", since, event_type))
            return self._history("sonarr", since, event_type)

        async def r_history(cfg, since, event_type):
            self.history_calls.append(("radarr", since, event_type))
            return self._history("radarr", since, event_type)

        async def get_episode(cfg, episode_id):
            if self.down["sonarr"] or episode_id in self.fail_episode:
                return None
            return self.episodes.get(episode_id)

        async def get_episode_file(cfg, file_id):
            return self.episode_files.get(file_id)

        async def get_series(cfg, series_id):
            return self.series.get(series_id)

        async def get_all_series(cfg):
            if self.down["sonarr"]:
                raise ConnectionError("sonarr down")
            return list(self.series.values())

        async def get_episodes(cfg, series_id):
            return [e for e in self.episodes.values() if e["seriesId"] == series_id]

        async def get_episode_files(cfg, series_id):
            return [f for f in self.episode_files.values() if f.get("seriesId") == series_id]

        async def get_movie(cfg, movie_id):
            return self.movies.get(movie_id)

        async def get_movie_file(cfg, file_id):
            return self.movie_files.get(file_id)

        async def get_all_movies(cfg):
            if self.down["radarr"]:
                raise ConnectionError("radarr down")
            return list(self.movies.values())

        async def get_tags(cfg):
            return self.tags

        for name, fn in dict(get_history_since=s_history, get_episode=get_episode,
                             get_episode_file=get_episode_file, get_series=get_series,
                             get_all_series=get_all_series, get_episodes=get_episodes,
                             get_episode_files=get_episode_files, get_tags=get_tags).items():
            monkeypatch.setattr(sonarr_api, name, fn)
        for name, fn in dict(get_history_since=r_history, get_movie=get_movie, get_movie_file=get_movie_file,
                             get_all_movies=get_all_movies, get_tags=get_tags).items():
            monkeypatch.setattr(radarr_api, name, fn)

    def _history(self, source, since, event_type):
        if self.down[source]:
            return None
        cut = parse_iso(since)
        return [dict(r) for r in self.history[source]
                if r["eventType"] == event_type and parse_iso(r["date"]) >= cut]

    # -- builders --
    def add_series(self, sid=7, title="Severance", **extra):
        self.series[sid] = {"id": sid, "title": title, "monitored": True, "seriesType": "standard",
                            "statistics": {"episodeFileCount": 1}, **extra}

    def add_episode(self, ep_id, number, file_id, path, date_added, series_id=7, season=1, monitored=True):
        self.episodes[ep_id] = {"id": ep_id, "seriesId": series_id, "seasonNumber": season,
                                "episodeNumber": number, "title": f"Ep {number}", "hasFile": bool(file_id),
                                "episodeFileId": file_id, "monitored": monitored}
        if file_id:
            self.episode_files[file_id] = {"id": file_id, "seriesId": series_id, "path": path,
                                           "dateAdded": date_added}

    def sonarr_event(self, rec_id, date, event, episode_id, series_id=7, **extra):
        self.history["sonarr"].append({
            "id": rec_id, "date": date, "eventType": event, "episodeId": episode_id, "seriesId": series_id,
            "data": extra.pop("data", {}), "episode": dict(self.episodes.get(episode_id, {})) or None,
            "series": dict(self.series.get(series_id, {})) or None, **extra})

    def add_movie(self, mid, title, year, file_id, path, date_added, **extra):
        mf = {"id": file_id, "path": path, "dateAdded": date_added} if file_id else None
        self.movies[mid] = {"id": mid, "title": title, "year": year, "hasFile": bool(file_id), "monitored": True,
                            "movieFile": mf, **extra}

    def radarr_event(self, rec_id, date, event, movie_id):
        movie = dict(self.movies[movie_id])
        movie.pop("movieFile", None)  # history records carry the movie without its file
        self.history["radarr"].append({"id": rec_id, "date": date, "eventType": event, "movieId": movie_id,
                                       "data": {}, "movie": movie})


@pytest.fixture
def env(monkeypatch, tmp_path):
    clock = Clock()
    media = tmp_path / "tv"
    media.mkdir()
    storage.save_global_config({
        "sonarr_enabled": True, "sonarr_api_key": "k", "sonarr_url": "http://sonarr",
        "radarr_enabled": True, "radarr_api_key": "k", "radarr_url": "http://radarr",
        "arr_path_mappings": [{"remote": SONARR_ROOT, "local": str(media)}],
        "autopilot_enabled": True, "autopilot_grace_minutes": 5,
        "autopilot_enabled_at": iso_utc(T0 - timedelta(days=1)),
    })
    arr = FakeArr(monkeypatch)
    store = AutopilotStore(tmp_path / "ap.db", clock=clock)
    watcher = ArrWatcher(store, clock=clock)
    return type("Env", (), {"arr": arr, "store": store, "watcher": watcher, "clock": clock, "media": media})


def local(env, name):
    return str(env.media / name)


def make_file(env, name, content=b"x"):
    path = env.media / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


async def start(env):
    """First poll: the cursor is planted at 'now'."""
    summary = await env.watcher.poll_once()
    assert summary["sonarr"]["initialized"]
    return summary


# --- polling ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_first_run_starts_the_cursor_at_now_and_ignores_the_past(env):
    env.arr.add_series()
    env.arr.add_episode(101, 1, 201, f"{SONARR_ROOT}/Severance.S01E01.mkv", "2026-10-01T00:00:00Z")
    env.arr.sonarr_event(1, "2026-10-01T00:00:00Z", "downloadFolderImported", 101)
    summary = await env.watcher.poll_once()
    assert summary["sonarr"]["initialized"] and summary["radarr"]["initialized"]
    assert env.store.get_cursor("sonarr") == {"date": iso_utc(T0), "ids": []}
    assert env.store.counts()["waiting"] == 0
    assert env.arr.history_calls == []  # the first run only plants the cursor


@pytest.mark.asyncio
async def test_imported_episode_becomes_an_item_due_after_the_grace(env):
    await start(env)
    env.clock.advance(minutes=1)
    env.arr.add_series()
    env.arr.add_episode(101, 2, 201, f"{SONARR_ROOT}/Season 01/Severance.S01E02.mkv", "2026-10-14T12:00:50Z")
    env.arr.sonarr_event(1, "2026-10-14T12:00:50.1234567Z", "downloadFolderImported", 101,
                         data={"importedPath": f"{SONARR_ROOT}/Season 01/Severance.S01E02.mkv"})
    summary = await env.watcher.poll_once()
    assert summary["sonarr"]["created"] == 1
    (item,), total = env.store.list()
    assert (item["source"], item["kind"], item["state"]) == ("sonarr", "episode", "waiting")
    assert (item["project_name"], item["episode_name"], item["title"]) == ("Severance", "S01E02", "Severance")
    assert (item["arr_item_id"], item["arr_parent_id"], item["arr_file_id"]) == (101, 7, 201)
    assert (item["season"], item["episode"]) == (1, 2)
    assert item["media_path"] == str(env.media / "Season 01" / "Severance.S01E02.mkv")  # path mapping applied
    assert item["detected_at"] == "2026-10-14T12:00:50Z"
    assert item["due_at"] == "2026-10-14T12:05:50Z"
    assert env.store.get_cursor("sonarr")["ids"] == [1]


@pytest.mark.asyncio
async def test_history_queries_ask_for_every_event_type_from_the_cursor_date(env):
    await start(env)
    await env.watcher.poll_once()
    sonarr = [c for c in env.arr.history_calls if c[0] == "sonarr"]
    assert [c[2] for c in sonarr] == ["downloadFolderImported", "episodeFileRenamed", "episodeFileDeleted"]
    assert {c[1] for c in sonarr} == {iso_utc(T0)}
    radarr = [c for c in env.arr.history_calls if c[0] == "radarr"]
    assert [c[2] for c in radarr] == ["downloadFolderImported", "movieFileRenamed", "movieFileDeleted"]


@pytest.mark.asyncio
async def test_paging_by_date_skips_ids_already_seen_at_the_cursor_date(env):
    await start(env)
    env.arr.add_series()
    for n, (ep, fid) in enumerate([(101, 201), (102, 202), (103, 203)], start=1):
        env.arr.add_episode(ep, n, fid, f"{SONARR_ROOT}/E{n}.mkv", "2026-10-14T12:01:00Z")
    env.arr.sonarr_event(1, "2026-10-14T12:01:00Z", "downloadFolderImported", 101)
    env.arr.sonarr_event(2, "2026-10-14T12:01:00Z", "downloadFolderImported", 102)
    await env.watcher.poll_once()
    assert env.store.counts()["waiting"] == 2
    assert env.store.get_cursor("sonarr") == {"date": "2026-10-14T12:01:00.000Z", "ids": [1, 2]}

    # The next poll asks from the same date again and gets records 1 and 2 back, plus a new one.
    env.arr.sonarr_event(3, "2026-10-14T12:01:00Z", "downloadFolderImported", 103)
    summary = await env.watcher.poll_once()
    assert summary["sonarr"]["records"] == 1 and summary["sonarr"]["created"] == 1
    assert env.store.counts()["waiting"] == 3
    assert env.store.get_cursor("sonarr")["ids"] == [1, 2, 3]

    # A later record moves the date on and resets the id set.
    env.arr.add_episode(104, 4, 204, f"{SONARR_ROOT}/E4.mkv", "2026-10-14T12:03:00Z")
    env.arr.sonarr_event(4, "2026-10-14T12:03:00Z", "downloadFolderImported", 104)
    await env.watcher.poll_once()
    assert env.store.get_cursor("sonarr") == {"date": "2026-10-14T12:03:00.000Z", "ids": [4]}
    assert env.store.counts()["waiting"] == 4


@pytest.mark.asyncio
async def test_replaying_the_same_records_creates_nothing_new(env):
    await start(env)
    env.arr.add_series()
    env.arr.add_episode(101, 1, 201, f"{SONARR_ROOT}/E1.mkv", "2026-10-14T12:01:00Z")
    env.arr.sonarr_event(1, "2026-10-14T12:01:00Z", "downloadFolderImported", 101)
    await env.watcher.poll_once()
    # Cursor lost (e.g. restored from an old backup): the same file is deduplicated by its id.
    env.store.set_cursor("sonarr", {"date": iso_utc(T0), "ids": []})
    summary = await env.watcher.poll_once()
    assert summary["sonarr"]["created"] == 0 and env.store.counts()["waiting"] == 1


@pytest.mark.asyncio
async def test_upgrade_import_supersedes_the_old_item(env):
    await start(env)
    env.arr.add_series()
    env.arr.add_episode(101, 1, 201, f"{SONARR_ROOT}/E1.v1.mkv", "2026-10-14T12:01:00Z")
    env.arr.sonarr_event(1, "2026-10-14T12:01:00Z", "downloadFolderImported", 101)
    await env.watcher.poll_once()
    env.arr.add_episode(101, 1, 305, f"{SONARR_ROOT}/E1.v2.mkv", "2026-10-14T12:30:00Z")
    env.arr.sonarr_event(2, "2026-10-14T12:30:00Z", "downloadFolderImported", 101)
    await env.watcher.poll_once()
    states = {i["arr_file_id"]: i["state"] for i in env.store.list()[0]}
    assert states == {201: "superseded", 305: "waiting"}


@pytest.mark.asyncio
async def test_radarr_import_resolves_the_movie_file_and_adopts_an_existing_project(env):
    storage.create_project("The Old Name", {"arr_radarr_id": 50, "show_name": "Dune"})
    await start(env)
    env.arr.add_movie(50, "Dune", 2021, 900, f"{SONARR_ROOT}/Dune.mkv", "2026-10-14T12:01:00Z")
    env.arr.movie_files[900] = env.arr.movies[50]["movieFile"]
    env.arr.movies[50]["movieFile"] = None  # only reachable through the moviefile endpoint
    env.arr.movies[50]["movieFileId"] = 900
    env.arr.radarr_event(1, "2026-10-14T12:01:00Z", "downloadFolderImported", 50)
    summary = await env.watcher.poll_once()
    assert summary["radarr"]["created"] == 1
    (item,), _ = env.store.list()
    assert (item["source"], item["kind"], item["arr_item_id"], item["arr_file_id"]) == ("radarr", "movie", 50, 900)
    assert item["project_name"] == "The Old Name" and item["episode_name"] == "The Old Name"
    assert item["season"] is None and item["media_path"] == str(env.media / "Dune.mkv")


@pytest.mark.asyncio
async def test_radarr_new_movie_gets_the_year_suffixed_project_name(env):
    await start(env)
    env.arr.add_movie(51, "Arrival", 2016, 901, f"{SONARR_ROOT}/Arrival.mkv", "2026-10-14T12:01:00Z")
    env.arr.radarr_event(1, "2026-10-14T12:01:00Z", "downloadFolderImported", 51)
    await env.watcher.poll_once()
    (item,), _ = env.store.list()
    assert item["project_name"] == "Arrival (2016)"


@pytest.mark.asyncio
async def test_renamed_video_updates_the_item_and_moves_greek_sidecars(env):
    old = make_file(env, "Severance.S01E01.old.mkv")
    greek = make_file(env, "Severance.S01E01.old.el.srt", b"greek")
    english = make_file(env, "Severance.S01E01.old.en.srt", b"english")
    await start(env)
    env.arr.add_series()
    env.arr.add_episode(101, 1, 201, f"{SONARR_ROOT}/Severance.S01E01.old.mkv", "2026-10-14T12:01:00Z")
    env.arr.sonarr_event(1, "2026-10-14T12:01:00Z", "downloadFolderImported", 101)
    await env.watcher.poll_once()
    (item,), _ = env.store.list()
    env.store.transition(item["id"], "done", outputs=[str(greek)])

    env.arr.episode_files[201]["path"] = f"{SONARR_ROOT}/Severance.S01E01.new.mkv"
    env.arr.sonarr_event(2, "2026-10-14T12:10:00Z", "episodeFileRenamed", 101)
    summary = await env.watcher.poll_once()
    assert summary["sonarr"]["renamed"] == 1
    item = env.store.get(item["id"])
    assert item["media_path"] == str(env.media / "Severance.S01E01.new.mkv") and item["state"] == "done"
    assert (env.media / "Severance.S01E01.new.el.srt").read_bytes() == b"greek"
    assert not greek.exists() and not english.exists()  # both Greek and source sidecars follow the rename
    assert item["outputs"] == [str(env.media / "Severance.S01E01.new.el.srt")]
    assert old.exists()


@pytest.mark.asyncio
async def test_deleted_file_marks_its_item_gone_and_cancels_its_queue_rows(env):
    await start(env)
    env.arr.add_series()
    env.arr.add_episode(101, 1, 201, f"{SONARR_ROOT}/E1.mkv", "2026-10-14T12:01:00Z")
    env.arr.sonarr_event(1, "2026-10-14T12:01:00Z", "downloadFolderImported", 101)
    await env.watcher.poll_once()
    (item,), _ = env.store.list()
    env.store.transition(item["id"], "extracting")
    queue = TranslationQueue()
    row_id = queue.enqueue("Severance", "S01E01", PRIORITY_WEBHOOK, {"x": 1}, "", KIND_EXTRACTION)

    env.arr.episodes[101]["episodeFileId"] = 0  # the file is gone from Sonarr
    env.arr.sonarr_event(2, "2026-10-14T12:20:00Z", "episodeFileDeleted", 101)
    summary = await env.watcher.poll_once()
    assert summary["sonarr"]["gone"] == 1
    item = env.store.get(item["id"])
    assert item["state"] == "gone" and item["reason"] == "file_deleted"
    assert queue.get_item(row_id)["status"] == "cancelled"
    queue.delete_item(row_id)


@pytest.mark.asyncio
async def test_deleting_the_old_file_of_an_upgrade_keeps_the_new_item(env):
    await start(env)
    env.arr.add_series()
    env.arr.add_episode(101, 1, 201, f"{SONARR_ROOT}/E1.v1.mkv", "2026-10-14T12:01:00Z")
    env.arr.sonarr_event(1, "2026-10-14T12:01:00Z", "downloadFolderImported", 101)
    await env.watcher.poll_once()
    env.arr.add_episode(101, 1, 305, f"{SONARR_ROOT}/E1.v2.mkv", "2026-10-14T12:30:00Z")
    env.arr.sonarr_event(2, "2026-10-14T12:30:00Z", "downloadFolderImported", 101)
    env.arr.sonarr_event(3, "2026-10-14T12:30:01Z", "episodeFileDeleted", 101)
    await env.watcher.poll_once()
    states = {i["arr_file_id"]: i["state"] for i in env.store.list()[0]}
    assert states == {201: "superseded", 305: "waiting"}


@pytest.mark.asyncio
async def test_unresolvable_record_holds_the_cursor_then_is_skipped(env):
    await start(env)
    env.arr.add_series()
    env.arr.add_episode(101, 1, 201, f"{SONARR_ROOT}/E1.mkv", "2026-10-14T12:01:00Z")
    env.arr.add_episode(102, 2, 202, f"{SONARR_ROOT}/E2.mkv", "2026-10-14T12:02:00Z")
    env.arr.episodes[101] = {"id": 101, "seriesId": 7}  # incomplete record data -> must be fetched
    env.arr.sonarr_event(1, "2026-10-14T12:01:00Z", "downloadFolderImported", 101)
    env.arr.sonarr_event(2, "2026-10-14T12:02:00Z", "downloadFolderImported", 102)
    env.arr.fail_episode.add(101)
    for _ in range(4):
        summary = await env.watcher.poll_once()
        assert "deferred" in summary["sonarr"]
        assert env.store.counts()["waiting"] == 0  # nothing behind the stuck record is processed either
        assert env.store.get_cursor("sonarr")["date"] == iso_utc(T0)[:-1] + ".000Z"
        assert env.watcher.health()["sonarr"]["ok"] is True
    summary = await env.watcher.poll_once()  # fifth try: give up on the record, move on
    assert "deferred" not in summary["sonarr"]
    assert [i["episode_name"] for i in env.store.list()[0]] == ["S01E02"]


@pytest.mark.asyncio
async def test_resolution_failure_that_clears_is_retried(env):
    await start(env)
    env.arr.add_series()
    env.arr.add_episode(101, 1, 201, f"{SONARR_ROOT}/E1.mkv", "2026-10-14T12:01:00Z")
    stripped = dict(env.arr.episodes[101])
    env.arr.sonarr_event(1, "2026-10-14T12:01:00Z", "downloadFolderImported", 101)
    env.arr.history["sonarr"][0]["episode"] = None
    env.arr.fail_episode.add(101)
    assert "deferred" in (await env.watcher.poll_once())["sonarr"]
    env.arr.fail_episode.clear()
    assert (await env.watcher.poll_once())["sonarr"]["created"] == 1
    assert env.arr.episodes[101] == stripped


# --- outages -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_outage_backs_off_reports_and_recovers(env):
    await start(env)
    env.arr.down["sonarr"] = True
    summary = await env.watcher.poll_once()
    assert summary["sonarr"]["ok"] is False and summary["radarr"]["ok"] is True  # per-source isolation
    health = env.watcher.health()
    assert health["sonarr"]["ok"] is False and "history request failed" in health["sonarr"]["error"]
    assert health["sonarr"]["since"] == iso_utc(T0) and health["radarr"]["ok"] is True
    assert health["sonarr"]["cursor"]["date"] == iso_utc(T0)

    calls = len(env.arr.history_calls)
    env.clock.advance(seconds=30)
    assert (await env.watcher.poll_once())["sonarr"]["skipped"] == "backoff"
    assert len([c for c in env.arr.history_calls[calls:] if c[0] == "sonarr"]) == 0

    env.clock.advance(seconds=31)  # 61 s after the first failure: one try, fails again, backs off for 2 min
    assert (await env.watcher.poll_once())["sonarr"]["ok"] is False
    env.clock.advance(seconds=100)
    assert (await env.watcher.poll_once())["sonarr"]["skipped"] == "backoff"
    env.clock.advance(seconds=21)
    env.arr.down["sonarr"] = False
    assert (await env.watcher.poll_once())["sonarr"]["ok"] is True
    health = env.watcher.health()["sonarr"]
    assert health["ok"] is True and health["error"] is None and health["since"] == iso_utc(env.clock())


@pytest.mark.asyncio
async def test_backoff_delays_grow_and_cap(env):
    await start(env)
    env.arr.down["sonarr"] = True
    waits = []
    for _ in range(6):
        await env.watcher.poll_once()
        waits.append((env.watcher._state["sonarr"].next_try - env.clock()).total_seconds())
        env.clock.advance(seconds=waits[-1])
    assert waits == [60, 120, 300, 600, 600, 600]


@pytest.mark.asyncio
async def test_unconfigured_source_is_skipped_and_reported(env):
    storage.save_global_config({"radarr_enabled": False})
    summary = await env.watcher.poll_once()
    assert summary["radarr"] == {"skipped": "not_configured"}
    health = env.watcher.health()
    assert health["radarr"]["configured"] is False and health["radarr"]["ok"] is None
    assert health["sonarr"]["configured"] is True


# --- webhooks ----------------------------------------------------------------

def sonarr_payload(**kw):
    return {"eventType": "Download", "series": {"id": 7, "title": "Severance"},
            "episodes": [{"id": 101, "seriesId": 7, "seasonNumber": 1, "episodeNumber": 3, "title": "T"}],
            "episodeFile": {"id": 201, "path": f"{SONARR_ROOT}/Severance.S01E03.mkv"}, **kw}


def test_webhook_creates_an_item_and_is_deduplicated(env):
    first = env.watcher.ingest_webhook("sonarr", sonarr_payload())
    assert first["state"] == "waiting" and first["episode_name"] == "S01E03"
    assert first["media_path"] == str(env.media / "Severance.S01E03.mkv")
    assert first["due_at"] == iso_utc(T0 + timedelta(minutes=5))
    again = env.watcher.ingest_webhook("sonarr", sonarr_payload())
    assert again["id"] == first["id"] and env.store.counts()["waiting"] == 1


@pytest.mark.asyncio
async def test_webhook_and_poll_deduplicate_each_other(env):
    await start(env)
    env.arr.add_series()
    env.arr.add_episode(101, 3, 201, f"{SONARR_ROOT}/Severance.S01E03.mkv", "2026-10-14T12:01:00Z")
    env.arr.sonarr_event(1, "2026-10-14T12:01:00Z", "downloadFolderImported", 101)
    env.watcher.ingest_webhook("sonarr", sonarr_payload())
    await env.watcher.poll_once()
    assert env.store.counts()["waiting"] == 1


def test_webhook_radarr_and_ignored_events(env):
    item = env.watcher.ingest_webhook("radarr", {
        "eventType": "Download", "movie": {"id": 60, "title": "Heat", "year": 1995},
        "movieFile": {"id": 700, "path": f"{SONARR_ROOT}/Heat.mkv"}})
    assert item["project_name"] == "Heat (1995)" and item["arr_file_id"] == 700 and item["kind"] == "movie"
    assert env.watcher.ingest_webhook("radarr", {"eventType": "Test"}) is None
    assert env.watcher.ingest_webhook("sonarr", {"eventType": "Download"}) is None
    assert env.watcher.ingest_webhook("plex", {}) is None
    assert env.watcher.ingest_webhook("sonarr", "nope") is None


def test_webhook_delete_and_rename(env):
    item = env.watcher.ingest_webhook("sonarr", sonarr_payload())
    renamed = env.watcher.ingest_webhook("sonarr", sonarr_payload(
        eventType="EpisodeFileRenamed", episodeFile={"id": 201, "path": f"{SONARR_ROOT}/Renamed.mkv"}))
    assert renamed["media_path"] == str(env.media / "Renamed.mkv")
    gone = env.watcher.ingest_webhook("sonarr", sonarr_payload(eventType="EpisodeFileDelete"))
    assert gone["id"] == item["id"] and gone["state"] == "gone"


# --- reconcile ----------------------------------------------------------------

def library(env, added_after, added_before):
    """Three episodes: one new (after enabling), two old; one of the old has Greek."""
    env.arr.add_series()
    specs = [(101, 1, 201, added_after), (102, 2, 202, added_before), (103, 3, 203, added_before)]
    for ep, n, fid, added in specs:
        make_file(env, f"S01E0{n}.mkv")
        env.arr.add_episode(ep, n, fid, f"{SONARR_ROOT}/S01E0{n}.mkv", added)


@pytest.mark.asyncio
async def test_reconcile_queues_new_files_without_greek_and_ignores_old_ones(env):
    library(env, added_after="2026-10-14T10:00:00Z", added_before="2026-01-01T00:00:00Z")
    make_file(env, "S01E02.el.srt")
    summary = await env.watcher.reconcile_once()
    assert summary["created"] == 1 and summary["backlog"] == 0
    (item,), _ = env.store.list()
    assert item["episode_name"] == "S01E01" and item["state"] == "waiting"
    assert item["due_at"] == item["detected_at"] == "2026-10-14T10:00:00Z"  # due now
    assert env.store.due_items(env.clock())[0]["id"] == item["id"]
    # idempotent
    assert (await env.watcher.reconcile_once())["created"] == 0


@pytest.mark.asyncio
async def test_reconcile_skips_new_files_that_already_have_greek(env):
    library(env, added_after="2026-10-14T10:00:00Z", added_before="2026-01-01T00:00:00Z")
    make_file(env, "S01E01.gre.srt")
    assert (await env.watcher.reconcile_once())["created"] == 0


@pytest.mark.asyncio
async def test_reconcile_does_not_duplicate_what_polling_found(env):
    library(env, added_after="2026-10-14T10:00:00Z", added_before="2026-01-01T00:00:00Z")
    env.watcher.ingest_webhook("sonarr", {
        "eventType": "Download", "series": {"id": 7, "title": "Severance"},
        "episodes": [env.arr.episodes[101]], "episodeFile": {"id": 201, "path": f"{SONARR_ROOT}/S01E01.mkv"}})
    assert (await env.watcher.reconcile_once())["created"] == 0
    assert env.store.counts()["waiting"] == 1


@pytest.mark.asyncio
async def test_reconcile_respects_monitored_only(env):
    library(env, added_after="2026-10-14T10:00:00Z", added_before="2026-10-14T10:00:00Z")
    env.arr.episodes[102]["monitored"] = False
    env.arr.series[7]["monitored"] = True
    assert (await env.watcher.reconcile_once())["created"] == 2
    storage.save_global_config({"autopilot_monitored_only": False})
    assert (await env.watcher.reconcile_once())["created"] == 1


@pytest.mark.asyncio
async def test_reconcile_missing_enabled_at_never_sweeps_the_whole_library(env):
    storage.save_global_config({"autopilot_enabled_at": None})
    library(env, added_after="2026-10-14T10:00:00Z", added_before="2026-01-01T00:00:00Z")
    assert (await env.watcher.reconcile_once())["created"] == 0  # cut-off defaults to "now"
    env.clock.advance(hours=1)
    assert (await env.watcher.reconcile_once())["created"] == 0


@pytest.mark.asyncio
async def test_reconcile_requeues_no_source_items_whose_file_gained_a_source(env):
    library(env, added_after="2026-10-14T10:00:00Z", added_before="2026-01-01T00:00:00Z")
    await env.watcher.reconcile_once()
    (item,), _ = env.store.list()
    env.store.transition(item["id"], "no_source", reason="no_subtitles", attempts=2)
    assert (await env.watcher.reconcile_once())["requeued"] == 0
    make_file(env, "S01E01.en.srt")
    assert (await env.watcher.reconcile_once())["requeued"] == 1
    item = env.store.get(item["id"])
    assert item["state"] == "waiting" and item["attempts"] == 0


@pytest.mark.asyncio
async def test_backlog_newest_is_limited_per_day(env):
    storage.save_global_config({"autopilot_backlog_mode": "newest", "autopilot_backlog_daily_limit": 2})
    env.arr.add_series()
    for n, added in enumerate(["2026-01-01T00:00:00Z", "2026-03-01T00:00:00Z", "2026-02-01T00:00:00Z",
                               "2026-04-01T00:00:00Z"], start=1):
        make_file(env, f"S01E0{n}.mkv")
        env.arr.add_episode(100 + n, n, 200 + n, f"{SONARR_ROOT}/S01E0{n}.mkv", added)
    summary = await env.watcher.reconcile_once()
    assert summary["backlog"] == 2 and summary["created"] == 0
    assert sorted(i["episode_name"] for i in env.store.list()[0]) == ["S01E02", "S01E04"]  # the two newest
    assert (await env.watcher.reconcile_once())["backlog"] == 0  # the day's quota is spent
    env.clock.advance(days=1)
    assert (await env.watcher.reconcile_once())["backlog"] == 2
    assert env.store.counts()["waiting"] == 4


@pytest.mark.asyncio
async def test_backlog_oldest_first_and_greek_files_do_not_use_the_quota(env):
    storage.save_global_config({"autopilot_backlog_mode": "oldest", "autopilot_backlog_daily_limit": 1})
    env.arr.add_series()
    for n, added in enumerate(["2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z", "2026-03-01T00:00:00Z"], start=1):
        make_file(env, f"S01E0{n}.mkv")
        env.arr.add_episode(100 + n, n, 200 + n, f"{SONARR_ROOT}/S01E0{n}.mkv", added)
    make_file(env, "S01E01.el.srt")
    assert (await env.watcher.reconcile_once())["backlog"] == 1
    assert [i["episode_name"] for i in env.store.list()[0]] == ["S01E02"]


@pytest.mark.asyncio
async def test_reconcile_walks_radarr_movies(env):
    make_file(env, "Heat.mkv")
    make_file(env, "Old.mkv")
    env.arr.add_movie(60, "Heat", 1995, 700, f"{SONARR_ROOT}/Heat.mkv", "2026-10-14T09:00:00Z")
    env.arr.add_movie(61, "Old", 1950, 701, f"{SONARR_ROOT}/Old.mkv", "2020-01-01T00:00:00Z")
    env.arr.add_movie(62, "NoFile", 2000, None, "", None)
    summary = await env.watcher.reconcile_once()
    assert summary["created"] == 1
    (item,), _ = env.store.list()
    assert item["project_name"] == "Heat (1995)" and item["source"] == "radarr"


@pytest.mark.asyncio
async def test_reconcile_outage_is_reported_without_stopping_the_other_source(env):
    make_file(env, "Heat.mkv")
    env.arr.add_movie(60, "Heat", 1995, 700, f"{SONARR_ROOT}/Heat.mkv", "2026-10-14T09:00:00Z")
    env.arr.down["sonarr"] = True
    summary = await env.watcher.reconcile_once()
    assert summary["sonarr"]["ok"] is False and summary["radarr"]["ok"] is True and summary["created"] == 1
    assert env.watcher.health()["sonarr"]["ok"] is False


# --- media facts ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_media_info_reads_series_facts_with_tag_names(env):
    env.arr.add_series(tags=[1, 3], originalLanguage={"id": 1, "name": "Greek"})
    env.arr.add_episode(101, 1, 201, f"{SONARR_ROOT}/E1.mkv", "2026-10-14T12:01:00Z", monitored=False)
    env.arr.tags = [{"id": 1, "label": "No-Greek"}, {"id": 2, "label": "x"}, {"id": 3, "label": "4k"}]
    info = ArrMediaInfo()
    facts = await info({"source": "sonarr", "arr_parent_id": 7, "arr_item_id": 101})
    assert facts == {"title": "Severance", "original_language": "Greek", "tags": ["No-Greek", "4k"],
                     "monitored": False, "series_type": "standard"}


@pytest.mark.asyncio
async def test_media_info_radarr_and_unconfigured(env):
    env.arr.add_movie(60, "Heat", 1995, 700, "/x.mkv", "2026-10-14T09:00:00Z", tags=[2],
                      originalLanguage={"name": "English"})
    env.arr.tags = [{"id": 2, "label": "ombisub-skip"}]
    facts = await ArrMediaInfo()({"source": "radarr", "arr_item_id": 60, "arr_parent_id": None})
    assert facts["tags"] == ["ombisub-skip"] and facts["original_language"] == "English" and facts["monitored"]
    storage.save_global_config({"radarr_enabled": False})
    assert await ArrMediaInfo()({"source": "radarr", "arr_item_id": 60}) == {}
    with pytest.raises(RuntimeError):
        await ArrMediaInfo()({"source": "sonarr", "arr_parent_id": 999, "arr_item_id": 1})


# --- reconcile caches & thread offloading ------------------------------------

@pytest.mark.asyncio
async def test_reconcile_radarr_reads_each_project_metadata_at_most_once(env, monkeypatch):
    from integrations.media_sync_engine import MediaSyncEngine
    from utils.storage_modules import project_store

    storage.create_project("Legacy Dune", {"arr_radarr_id": 50, "show_name": "Dune"})
    storage.create_project("Ignored Film (2020)", {"arr_radarr_id": 51, "translation_priority": "ignored"})
    storage.create_project("Spanish Film (2021)", {"arr_radarr_id": 52, "target_language": "Spanish"})
    for idx in range(3):
        storage.create_project(f"Other Project {idx}", {"show_name": f"Other {idx}"})

    for mid, title, year, fname in [
        (50, "Dune", 2021, "Dune.mkv"),
        (51, "Ignored Film", 2020, "Ignored.mkv"),
        (52, "Spanish Film", 2021, "Spanish.mkv"),
        (53, "Arrival", 2016, "Arrival.mkv"),
        (54, "Heat", 1995, "Heat.mkv"),
    ]:
        make_file(env, fname)
        env.arr.add_movie(mid, title, year, 700 + mid, f"{SONARR_ROOT}/{fname}", "2026-10-14T09:00:00Z")
    make_file(env, "Spanish.es.srt")  # satisfies Spanish Film's per-project target language

    meta_reads = []
    orig_load_meta = project_store.load_project_metadata

    def spy_load_meta(project_name):
        meta_reads.append(project_name)
        return orig_load_meta(project_name)

    def fail_find_by_radarr(*args, **kwargs):
        raise AssertionError("_find_project_by_radarr_id must not be called during reconcile_once")

    monkeypatch.setattr(storage, "load_project_metadata", spy_load_meta)
    monkeypatch.setattr(project_store, "load_project_metadata", spy_load_meta)
    monkeypatch.setattr(MediaSyncEngine, "_find_project_by_radarr_id", staticmethod(fail_find_by_radarr))

    summary = await env.watcher.reconcile_once()
    assert summary["created"] == 3
    # Warm projects_index supplies arr_radarr_id, priority/arr_disabled, and target_language
    # with zero per-project project.json reads.
    assert meta_reads == []

    projects = sorted(i["project_name"] for i in env.store.list()[0])
    assert projects == ["Arrival (2016)", "Heat (1995)", "Legacy Dune"]


def test_reconcile_context_indexed_summary_parity_and_stale_backfill(env, monkeypatch):
    import sqlite3
    from services.autopilot.watcher import _ReconcileContext
    from utils import metadata_index
    from utils.storage_modules import atomic_io, project_store

    storage.create_project("Alpha Duplicate", {"arr_radarr_id": 77, "target_language": "French"})
    storage.create_project("Beta Duplicate", {"arr_radarr_id": 77, "target_language": "German"})
    storage.create_project("Ignored Tier", {"arr_radarr_id": 78, "translation_priority": "ignored"})
    storage.create_project("Legacy Disabled", {"arr_radarr_id": 79, "arr_disabled": True})
    storage.create_project(
        "High Overrides Disabled",
        {"arr_radarr_id": 80, "translation_priority": "high", "arr_disabled": True, "target_language": "Spanish"},
    )

    cfg = storage.load_global_config()
    meta_reads = []
    orig_load = project_store.load_project_metadata

    def spy_load(name):
        meta_reads.append(name)
        return orig_load(name)

    monkeypatch.setattr(storage, "load_project_metadata", spy_load)
    monkeypatch.setattr(project_store, "load_project_metadata", spy_load)

    # Warm index: exact field parity with zero project.json reads.
    ctx = _ReconcileContext.build(cfg)
    assert meta_reads == []
    assert ctx.radarr_id_to_project == {
        "77": "Alpha Duplicate",
        "78": "Ignored Tier",
        "79": "Legacy Disabled",
        "80": "High Overrides Disabled",
    }
    assert ctx.ignored_projects == {"Ignored Tier", "Legacy Disabled"}
    assert ctx.project_target_codes == {
        "Alpha Duplicate": "fr",
        "Beta Duplicate": "de",
        "Ignored Tier": "el",
        "Legacy Disabled": "el",
        "High Overrides Disabled": "es",
    }

    # Simulate legacy DB upgraded before arr_radarr_id existed: stale marker set and column NULL.
    projects_root = str(atomic_io._get_resolved_projects_dir())
    with sqlite3.connect(metadata_index.DB_FILE) as conn:
        conn.execute("UPDATE projects_index SET arr_radarr_id = NULL WHERE projects_root = ?", (projects_root,))
        conn.execute(
            "INSERT OR REPLACE INTO projects_index_radarr_stale (projects_root) VALUES (?)",
            (projects_root,),
        )
        conn.commit()
    assert metadata_index.is_radarr_index_stale(projects_root) is True

    # First build after stale flag performs one-time backfill from project.json and clears stale flag.
    ctx_backfilled = _ReconcileContext.build(cfg)
    assert len(meta_reads) == 5
    assert metadata_index.is_radarr_index_stale(projects_root) is False
    assert ctx_backfilled.radarr_id_to_project == ctx.radarr_id_to_project
    assert ctx_backfilled.ignored_projects == ctx.ignored_projects
    assert ctx_backfilled.project_target_codes == ctx.project_target_codes

    # Subsequent build uses the backfilled SQLite index with zero project.json reads.
    meta_reads.clear()
    ctx_warm_again = _ReconcileContext.build(cfg)
    assert meta_reads == []
    assert ctx_warm_again.radarr_id_to_project == ctx.radarr_id_to_project

    # Error handling: list_project_summaries failure degrades gracefully to empty maps.
    monkeypatch.setattr(storage, "list_project_summaries", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    ctx_err = _ReconcileContext.build(cfg)
    assert ctx_err.radarr_id_to_project == {}
    assert ctx_err.ignored_projects == set()
    assert ctx_err.project_target_codes == {}


@pytest.mark.asyncio
async def test_reconcile_lists_each_season_directory_once_per_pass_and_resets_between_passes(env, monkeypatch):
    storage.save_global_config({"autopilot_backlog_mode": "oldest", "autopilot_backlog_daily_limit": 2})
    env.arr.add_series()
    season_dir = env.media / "Season 01"
    season_dir.mkdir(parents=True, exist_ok=True)

    # Ep 1: already tracked as no_source, now has an external English subtitle -> requeued
    make_file(env, "Season 01/S01E01.mkv")
    make_file(env, "Season 01/S01E01.en.srt")
    env.arr.add_episode(101, 1, 201, f"{SONARR_ROOT}/Season 01/S01E01.mkv", "2026-10-14T10:00:00Z")
    it1, _ = env.store.upsert_detection(
        source="sonarr", kind="episode", arr_item_id=101, arr_parent_id=7, arr_file_id=201,
        media_path=str(season_dir / "S01E01.mkv"), project_name="Severance", episode_name="S01E01",
        title="Severance", season=1, episode=1, detected_at=T0, grace_seconds=0,
    )
    env.store.transition(it1["id"], "no_source", reason="no_subtitles")

    # Ep 2: new, already has Greek sidecar -> skipped
    make_file(env, "Season 01/S01E02.mkv")
    make_file(env, "Season 01/S01E02.el.srt")
    env.arr.add_episode(102, 2, 202, f"{SONARR_ROOT}/Season 01/S01E02.mkv", "2026-10-14T10:00:00Z")

    # Ep 3: new, no Greek -> created
    make_file(env, "Season 01/S01E03.mkv")
    env.arr.add_episode(103, 3, 203, f"{SONARR_ROOT}/Season 01/S01E03.mkv", "2026-10-14T10:00:00Z")

    # Ep 4: old backlog candidate, no Greek -> added to backlog
    make_file(env, "Season 01/S01E04.mkv")
    env.arr.add_episode(104, 4, 204, f"{SONARR_ROOT}/Season 01/S01E04.mkv", "2026-01-01T00:00:00Z")

    import os

    season_scandir_calls = 0
    season_iterdir_calls = 0
    orig_scandir = os.scandir
    orig_iterdir = Path.iterdir

    def spy_scandir(path="."):
        nonlocal season_scandir_calls
        if Path(path) == season_dir:
            season_scandir_calls += 1
        return orig_scandir(path)

    def spy_iterdir(self):
        nonlocal season_iterdir_calls
        if self == season_dir:
            season_iterdir_calls += 1
        return orig_iterdir(self)

    monkeypatch.setattr(os, "scandir", spy_scandir)
    monkeypatch.setattr(Path, "iterdir", spy_iterdir)

    summary1 = await env.watcher.reconcile_once()
    assert summary1["requeued"] == 1
    assert summary1["created"] == 1
    assert summary1["backlog"] == 1
    assert season_scandir_calls == 1
    assert season_iterdir_calls == 0
    assert env.store.get(it1["id"])["state"] == "waiting"

    # A second pass starts with a fresh cache and sees newly arrived files on disk.
    make_file(env, "Season 01/S01E05.mkv")
    env.arr.add_episode(105, 5, 205, f"{SONARR_ROOT}/Season 01/S01E05.mkv", "2026-10-14T11:00:00Z")
    summary2 = await env.watcher.reconcile_once()
    assert summary2["created"] == 1
    assert season_scandir_calls == 2
    assert season_iterdir_calls == 0


@pytest.mark.asyncio
async def test_apply_rename_resolves_target_language_and_transitions_off_event_loop(env, monkeypatch):
    import threading
    from services.autopilot import language as ap_language

    old_vid = make_file(env, "Severance.S01E01.old.mkv")
    old_sub = make_file(env, "Severance.S01E01.old.el.srt", b"greek")
    item, _ = env.store.upsert_detection(
        source="sonarr", kind="episode", arr_item_id=101, arr_parent_id=7, arr_file_id=201,
        media_path=str(old_vid), project_name="Severance", episode_name="S01E01",
        title="Severance", season=1, episode=1, detected_at=T0, grace_seconds=0,
    )
    item = env.store.transition(item["id"], "done", outputs=[str(old_sub)])

    loop_thread = threading.get_ident()
    seen_threads = {}

    orig_target = ap_language.target
    orig_transition = env.store.transition

    def spy_target(*args, **kwargs):
        seen_threads["language_target"] = threading.get_ident()
        return orig_target(*args, **kwargs)

    def spy_transition(*args, **kwargs):
        seen_threads["store_transition"] = threading.get_ident()
        return orig_transition(*args, **kwargs)

    monkeypatch.setattr(ap_language, "target", spy_target)
    monkeypatch.setattr(env.store, "transition", spy_transition)

    new_path = str(env.media / "Severance.S01E01.new.mkv")
    assert await env.watcher._apply_rename(item, new_path) == 1
    assert seen_threads["language_target"] != loop_thread
    assert seen_threads["store_transition"] != loop_thread
    assert (env.media / "Severance.S01E01.new.el.srt").exists()
    assert env.store.get(item["id"])["media_path"] == new_path


@pytest.mark.asyncio
async def test_reconcile_context_scandir_zero_stat_and_cached_greek_present_avoids_thread_and_resort(env, monkeypatch):
    import asyncio
    import os
    from services.autopilot import media_inspect
    from services.autopilot.watcher import _ReconcileContext

    shared = env.media / "SharedMovies"
    shared.mkdir(parents=True, exist_ok=True)
    v1 = make_file(env, "SharedMovies/Alpha.2024.mkv")
    make_file(env, "SharedMovies/Alpha.2024.el.srt", b"el")
    v2 = make_file(env, "SharedMovies/Beta.2024.mkv")
    make_file(env, "SharedMovies/Beta.2024.el.forced.srt", b"forced")
    make_file(env, "SharedMovies/Beta.2024.en.srt", b"en")
    v3 = make_file(env, "SharedMovies/Gamma.2024.mkv")
    make_file(env, "SharedMovies/poster.jpg", b"img")

    ctx = _ReconcileContext.build(storage.load_global_config(), load_projects=False)

    stat_calls = 0
    scandir_calls = 0
    orig_stat = os.stat
    orig_scandir = os.scandir

    def spy_stat(*args, **kwargs):
        nonlocal stat_calls
        stat_calls += 1
        return orig_stat(*args, **kwargs)

    def spy_scandir(path="."):
        nonlocal scandir_calls
        if Path(path) == shared:
            scandir_calls += 1
        return orig_scandir(path)

    monkeypatch.setattr(os, "stat", spy_stat)
    monkeypatch.setattr(os, "scandir", spy_scandir)

    files = ctx.get_dir_files(str(v1))
    assert files is not None
    assert len(files) == 7
    assert scandir_calls == 1
    assert stat_calls == 0

    to_thread_calls = 0
    build_calls = 0
    orig_to_thread = asyncio.to_thread
    orig_build = media_inspect.build_sorted_sidecars

    async def spy_to_thread(*args, **kwargs):
        nonlocal to_thread_calls
        to_thread_calls += 1
        return await orig_to_thread(*args, **kwargs)

    def spy_build(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(media_inspect, "build_sorted_sidecars", spy_build)

    assert await env.watcher._greek_present(str(v1), ctx=ctx) is True
    assert await env.watcher._greek_present(str(v2), ctx=ctx) is False
    assert await env.watcher._greek_present(str(v3), ctx=ctx) is False
    assert to_thread_calls == 0
    assert build_calls == 0

    # Cache miss and ctx=None still offload filesystem I/O via asyncio.to_thread.
    fresh_ctx = _ReconcileContext.build(storage.load_global_config(), load_projects=False)
    assert await env.watcher._greek_present(str(v1), ctx=fresh_ctx) is True
    assert to_thread_calls == 1
    assert await env.watcher._greek_present(str(v1), ctx=None) is True
    assert to_thread_calls == 2


def test_sorted_sidecars_bisect_matches_uncached_find_language_sidecars_parity(env):
    from services.autopilot import media_inspect

    shared = env.media / "ParityFolder"
    shared.mkdir(parents=True, exist_ok=True)

    # Multi-dot stem with all supported SIDECAR_EXTENSIONS, gr alias, mixed case, and non-dialogue tags.
    v_multi = make_file(env, "ParityFolder/Show.2024.S01E01.1080p.WEB-DL.mkv")
    for suffix in (
        ".el.srt",
        ".ell.ass",
        ".gre.ssa",
        ".gr.vtt",
        ".Greek.SUB",
        ".el.smi",
        ".el.forced.srt",
        ".el.signs.ass",
        ".el.songs.srt",
        ".el.s&s.ass",
        ".en.srt",
        ".el.txt",
    ):
        make_file(env, f"ParityFolder/Show.2024.S01E01.1080p.WEB-DL{suffix}", b"sub")

    # Language-suffixed video stem (.en.mkv) where sidecars match raw stem, clean stem, or both.
    v_lang_stem = make_file(env, "ParityFolder/Show.S01E02.en.mkv")
    for suffix in (
        "Show.S01E02.el.srt",
        "Show.S01E02.en.el.srt",
        "Show.S01E02.en.gr.ass",
        "Show.S01E02.en.el.forced.srt",
        "Show.S01E02.en.srt",
        "Show.S01E020.el.srt",
        "Show.S01E02_extra.el.srt",
    ):
        make_file(env, f"ParityFolder/{suffix}", b"sub")

    # Video with no matching sidecars.
    v_none = make_file(env, "ParityFolder/Unmatched.Movie.2025.mkv")

    dir_files = media_inspect._list_dir_files(shared)
    sorted_sidecars = media_inspect.build_sorted_sidecars(dir_files)

    # Only files with SIDECAR_EXTENSIONS are retained in the sorted sidecar snapshot.
    assert all(Path(p).suffix.lower() in media_inspect.SIDECAR_EXTENSIONS for p in sorted_sidecars.paths)
    assert list(sorted_sidecars.names) == sorted(sorted_sidecars.names)

    for video in (v_multi, v_lang_stem, v_none):
        for lang in ("el", "en"):
            for include_non_dialogue in (False, True):
                uncached = media_inspect.find_language_sidecars(
                    str(video), lang, include_non_dialogue=include_non_dialogue
                )
                cached = media_inspect.find_language_sidecars(
                    str(video), lang, include_non_dialogue=include_non_dialogue, dir_entries=sorted_sidecars
                )
                assert cached == uncached
                # No duplicates even when both raw and clean stems match.
                assert len(cached) == len(set(cached))
                # Output order matches lowercase filename order.
                assert [Path(p).name.lower() for p in cached] == sorted(Path(p).name.lower() for p in cached)

    # Spot-check expected counts for multi-dot and language-suffixed stems.
    multi_dialogue = media_inspect.find_language_sidecars(
        str(v_multi), "el", include_non_dialogue=False, dir_entries=sorted_sidecars
    )
    assert len(multi_dialogue) == 6  # all 6 SIDECAR_EXTENSIONS, excluding 4 non-dialogue and .txt
    multi_all = media_inspect.find_language_sidecars(
        str(v_multi), "el", include_non_dialogue=True, dir_entries=sorted_sidecars
    )
    assert len(multi_all) == 10

    lang_stem_dialogue = media_inspect.find_language_sidecars(
        str(v_lang_stem), "el", include_non_dialogue=False, dir_entries=sorted_sidecars
    )
    assert [Path(p).name for p in lang_stem_dialogue] == [
        "Show.S01E02.el.srt",
        "Show.S01E02.en.el.srt",
        "Show.S01E02.en.gr.ass",
    ]


@pytest.mark.asyncio
async def test_reconcile_sonarr_bounded_concurrency_and_pre_filtering(env, monkeypatch):
    import asyncio

    # 20 eligible series + 2 unmonitored + 2 with 0 episodeFileCount
    for sid in range(1, 21):
        env.arr.add_series(sid=sid, title=f"Show {sid:02d}")
        make_file(env, f"Show {sid:02d}/S01E01.mkv")
        env.arr.add_episode(
            1000 + sid, 1, 2000 + sid,
            f"{SONARR_ROOT}/Show {sid:02d}/S01E01.mkv",
            "2026-10-14T10:00:00Z",
            series_id=sid,
        )
    env.arr.add_series(sid=101, title="Unmonitored 1", monitored=False)
    env.arr.add_series(sid=102, title="Unmonitored 2", monitored=False)
    env.arr.add_series(sid=103, title="Empty 1", statistics={"episodeFileCount": 0})
    env.arr.add_series(sid=104, title="Empty 2", statistics={"episodeFileCount": 0})

    in_flight = 0
    peak_in_flight = 0
    fetched_series_ids = []
    orig_get_episodes = sonarr_api.get_episodes
    orig_get_episode_files = sonarr_api.get_episode_files

    async def slow_get_episodes(cfg, series_id):
        nonlocal in_flight, peak_in_flight
        fetched_series_ids.append(("episodes", series_id))
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            await asyncio.sleep(0.01)
            return await orig_get_episodes(cfg, series_id)
        finally:
            in_flight -= 1

    async def slow_get_episode_files(cfg, series_id):
        nonlocal in_flight, peak_in_flight
        fetched_series_ids.append(("files", series_id))
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            await asyncio.sleep(0.01)
            return await orig_get_episode_files(cfg, series_id)
        finally:
            in_flight -= 1

    monkeypatch.setattr(sonarr_api, "get_episodes", slow_get_episodes)
    monkeypatch.setattr(sonarr_api, "get_episode_files", slow_get_episode_files)

    summary = await env.watcher.reconcile_once()
    assert summary["created"] == 20
    assert 2 < peak_in_flight <= 16
    seen_sids = {sid for _, sid in fetched_series_ids}
    assert seen_sids == set(range(1, 21))
    assert seen_sids.isdisjoint({101, 102, 103, 104})


@pytest.mark.asyncio
async def test_reconcile_sonarr_deterministic_order_when_fetches_finish_out_of_order(env, monkeypatch):
    import asyncio

    # 10 series; each has episodes inserted in reverse order (S02E01, S01E02, S01E01)
    for sid in range(1, 11):
        env.arr.add_series(sid=sid, title=f"Series {sid:02d}")
        for idx, (season, ep_num) in enumerate([(2, 1), (1, 2), (1, 1)], start=1):
            ep_id = sid * 100 + idx
            file_id = sid * 1000 + idx
            fname = f"Series {sid:02d}/S{season:02d}E{ep_num:02d}.mkv"
            make_file(env, fname)
            env.arr.add_episode(
                ep_id, ep_num, file_id, f"{SONARR_ROOT}/{fname}",
                "2026-10-14T10:00:00Z", series_id=sid, season=season,
            )

    orig_get_episodes = sonarr_api.get_episodes
    orig_get_episode_files = sonarr_api.get_episode_files

    async def staggered_get_episodes(cfg, series_id):
        # Earlier series finish later so gather results complete out of order
        await asyncio.sleep((11 - series_id) * 0.005)
        return await orig_get_episodes(cfg, series_id)

    async def staggered_get_episode_files(cfg, series_id):
        await asyncio.sleep((11 - series_id) * 0.005)
        return await orig_get_episode_files(cfg, series_id)

    monkeypatch.setattr(sonarr_api, "get_episodes", staggered_get_episodes)
    monkeypatch.setattr(sonarr_api, "get_episode_files", staggered_get_episode_files)

    considered_order = []
    orig_consider = env.watcher._consider

    async def spy_consider(source, fields, *args, **kwargs):
        if source == "sonarr":
            considered_order.append((fields["arr_parent_id"], fields["season"], fields["episode"]))
        return await orig_consider(source, fields, *args, **kwargs)

    monkeypatch.setattr(env.watcher, "_consider", spy_consider)

    summary = await env.watcher.reconcile_once()
    assert summary["created"] == 30
    expected_order = [
        (sid, season, ep_num)
        for sid in range(1, 11)
        for season, ep_num in [(1, 1), (1, 2), (2, 1)]
    ]
    assert considered_order == expected_order


@pytest.mark.asyncio
async def test_reconcile_sonarr_skips_empty_or_none_series_and_propagates_401(env, monkeypatch):
    # Series 1: empty episodes; Series 2: files is None; Series 3: valid
    for sid in (1, 2, 3):
        env.arr.add_series(sid=sid, title=f"Show {sid}")
        make_file(env, f"Show {sid}/S01E01.mkv")
        env.arr.add_episode(
            100 + sid, 1, 200 + sid, f"{SONARR_ROOT}/Show {sid}/S01E01.mkv",
            "2026-10-14T10:00:00Z", series_id=sid,
        )

    orig_get_episodes = sonarr_api.get_episodes
    orig_get_episode_files = sonarr_api.get_episode_files

    async def partial_get_episodes(cfg, series_id):
        if series_id == 1:
            return []
        return await orig_get_episodes(cfg, series_id)

    async def partial_get_episode_files(cfg, series_id):
        if series_id == 2:
            return None
        return await orig_get_episode_files(cfg, series_id)

    monkeypatch.setattr(sonarr_api, "get_episodes", partial_get_episodes)
    monkeypatch.setattr(sonarr_api, "get_episode_files", partial_get_episode_files)

    summary = await env.watcher.reconcile_once()
    assert summary["sonarr"]["ok"] is True
    assert summary["created"] == 1
    items, _ = env.store.list()
    assert [i["arr_parent_id"] for i in items] == [3]

    # Now simulate HTTP 401 PermissionError from Sonarr while Radarr remains healthy
    make_file(env, "Heat.mkv")
    env.arr.add_movie(60, "Heat", 1995, 700, f"{SONARR_ROOT}/Heat.mkv", "2026-10-14T09:00:00Z")

    async def auth_fail_episodes(cfg, series_id):
        if series_id == 2:
            raise PermissionError("Sonarr returned 401 Unauthorized")
        return await orig_get_episodes(cfg, series_id)

    monkeypatch.setattr(sonarr_api, "get_episodes", auth_fail_episodes)
    monkeypatch.setattr(sonarr_api, "get_episode_files", orig_get_episode_files)

    summary2 = await env.watcher.reconcile_once()
    assert summary2["sonarr"]["ok"] is False
    assert "401" in summary2["sonarr"]["error"]
    assert env.watcher.health()["sonarr"]["ok"] is False
    assert summary2["radarr"]["ok"] is True
    assert summary2["created"] == 1


@pytest.mark.asyncio
async def test_reconcile_preloads_store_once_updates_in_pass_index_and_keeps_fallback(env, monkeypatch):
    from services.autopilot.config import AutopilotSettings
    from services.autopilot.watcher import _ReconcileContext

    # Populate Sonarr (3 episodes: 1 done, 1 no_source with external .en.srt, 1 old ignored) and Radarr (1 done movie)
    env.arr.add_series(sid=7, title="Severance")
    for idx, (ep_id, fid, state) in enumerate([(101, 201, "done"), (102, 202, "no_source")], start=1):
        p = make_file(env, f"S01E0{idx}.mkv")
        env.arr.add_episode(ep_id, idx, fid, f"{SONARR_ROOT}/S01E0{idx}.mkv", "2026-10-14T10:00:00Z")
        it, _ = env.store.upsert_detection(
            source="sonarr", kind="episode", arr_item_id=ep_id, arr_parent_id=7, arr_file_id=fid,
            media_path=str(p), project_name="Severance", episode_name=f"S01E0{idx}",
            title="Severance", season=1, episode=idx, detected_at=T0, grace_seconds=0,
        )
        env.store.transition(it["id"], state)
    make_file(env, "S01E02.en.srt")

    movie_p = make_file(env, "Heat.mkv")
    env.arr.add_movie(60, "Heat", 1995, 700, f"{SONARR_ROOT}/Heat.mkv", "2026-10-14T09:00:00Z")
    m_it, _ = env.store.upsert_detection(
        source="radarr", kind="movie", arr_item_id=60, arr_parent_id=None, arr_file_id=700,
        media_path=str(movie_p), project_name="Heat (1995)", episode_name="Heat (1995)",
        title="Heat", season=None, episode=None, detected_at=T0, grace_seconds=0,
    )
    env.store.transition(m_it["id"], "done")

    calls = {"list_lookup_keys": 0, "find_by_file": 0, "find_for_media": 0}
    orig_bulk = env.store.list_lookup_keys
    orig_by_file = env.store.find_by_file
    orig_for_media = env.store.find_for_media

    def spy_bulk():
        calls["list_lookup_keys"] += 1
        return orig_bulk()

    def spy_by_file(*args, **kwargs):
        calls["find_by_file"] += 1
        return orig_by_file(*args, **kwargs)

    def spy_for_media(*args, **kwargs):
        calls["find_for_media"] += 1
        return orig_for_media(*args, **kwargs)

    monkeypatch.setattr(env.store, "list_lookup_keys", spy_bulk)
    monkeypatch.setattr(env.store, "find_by_file", spy_by_file)
    monkeypatch.setattr(env.store, "find_for_media", spy_for_media)

    summary = await env.watcher.reconcile_once()
    assert summary["requeued"] == 1
    assert summary["created"] == 0
    assert calls["list_lookup_keys"] == 1
    assert calls["find_by_file"] == 0
    assert calls["find_for_media"] == 0

    # Verify in-pass index updates prevent duplicate requeue or duplicate creation within the same pass
    cfg = storage.load_global_config()
    settings = AutopilotSettings.from_config(cfg)
    enabled_at = T0 - timedelta(days=1)

    no_src_p = make_file(env, "S01E09.mkv")
    make_file(env, "S01E09.en.srt")
    ns_item, _ = env.store.upsert_detection(
        source="sonarr", kind="episode", arr_item_id=109, arr_parent_id=7, arr_file_id=209,
        media_path=str(no_src_p), project_name="Severance", episode_name="S01E09",
        title="Severance", season=1, episode=9, detected_at=T0, grace_seconds=0,
    )
    env.store.transition(ns_item["id"], "no_source")
    new_p = make_file(env, "S01E10.mkv")

    ctx = _ReconcileContext.build(cfg, store=env.store)
    counts = {"created": 0, "requeued": 0}
    candidates = []
    ns_fields = dict(
        source="sonarr", kind="episode", arr_item_id=109, arr_parent_id=7, arr_file_id=209,
        media_path=str(no_src_p), project_name="Severance", episode_name="S01E09",
        title="Severance", season=1, episode=9,
    )
    new_fields = dict(
        source="sonarr", kind="episode", arr_item_id=110, arr_parent_id=7, arr_file_id=210,
        media_path=str(new_p), project_name="Severance", episode_name="S01E10",
        title="Severance", season=1, episode=10,
    )

    await env.watcher._consider("sonarr", ns_fields, T0, cfg, settings, enabled_at, candidates, counts, ctx=ctx)
    await env.watcher._consider("sonarr", ns_fields, T0, cfg, settings, enabled_at, candidates, counts, ctx=ctx)
    await env.watcher._consider("sonarr", new_fields, T0, cfg, settings, enabled_at, candidates, counts, ctx=ctx)
    await env.watcher._consider("sonarr", new_fields, T0, cfg, settings, enabled_at, candidates, counts, ctx=ctx)
    assert counts == {"created": 1, "requeued": 1}
    assert calls["find_by_file"] == 0

    # Verify fallback when _consider is called without a _ReconcileContext
    await env.watcher._consider("sonarr", ns_fields, T0, cfg, settings, enabled_at, candidates, counts, ctx=None)
    assert calls["find_by_file"] == 1
    no_file_fields = dict(new_fields, arr_item_id=111, arr_file_id=None)
    prev_for_media = calls["find_for_media"]
    await env.watcher._consider("sonarr", no_file_fields, T0, cfg, settings, enabled_at, candidates, counts, ctx=None)
    assert calls["find_for_media"] > prev_for_media


@pytest.mark.asyncio
async def test_reconcile_zero_backlog_quota_runs_zero_backlog_scandirs(env, monkeypatch):
    import os

    storage.save_global_config({"autopilot_backlog_mode": "newest", "autopilot_backlog_daily_limit": 2})
    env.arr.add_series(sid=7, title="ShowA")
    for n in range(1, 5):
        make_file(env, f"ShowA/Season {n:02d}/S{n:02d}E01.mkv")
        env.arr.add_episode(
            100 + n, 1, 200 + n,
            f"{SONARR_ROOT}/ShowA/Season {n:02d}/S{n:02d}E01.mkv",
            f"2026-0{n}-01T00:00:00Z",
            series_id=7, season=n,
        )
    for n in range(1, 4):
        make_file(env, f"Movie{n}/Movie{n}.mkv")
        env.arr.add_movie(
            300 + n, f"Movie{n}", 2020 + n, 400 + n,
            f"{SONARR_ROOT}/Movie{n}/Movie{n}.mkv",
            f"2025-0{n}-01T00:00:00Z",
        )

    # Exhaust today's backlog quota
    env.store.set_cursor("backlog", {"day": env.clock().strftime("%Y-%m-%d"), "count": 2})

    scanned_dirs = []
    real_scandir = os.scandir

    def counting_scandir(path="."):
        # Only media folders count: on Python 3.12+ Path.iterdir() (used by storage.list_projects)
        # also goes through os.scandir.
        if "omnisub_test_data" not in Path(path).parts:
            scanned_dirs.append(Path(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)

    summary = await env.watcher.reconcile_once()
    assert summary["backlog"] == 0 and summary["created"] == 0
    assert scanned_dirs == []

    # A new file still gets scanned and queued even when backlog quota is 0, without scanning older folders
    new_movie = make_file(env, "FreshMovie/FreshMovie.mkv")
    env.arr.add_movie(
        500, "FreshMovie", 2026, 600,
        f"{SONARR_ROOT}/FreshMovie/FreshMovie.mkv",
        "2026-10-14T11:00:00Z",
    )
    summary = await env.watcher.reconcile_once()
    assert summary["created"] == 1 and summary["backlog"] == 0
    assert scanned_dirs == [new_movie.parent]


@pytest.mark.asyncio
async def test_reconcile_small_backlog_quota_scans_only_top_ranked_folders_and_skips_missing(env, monkeypatch):
    import os

    storage.save_global_config({"autopilot_backlog_mode": "newest", "autopilot_backlog_daily_limit": 2})
    env.arr.add_series(sid=7, title="BacklogShow")

    # 6 older episodes in 6 distinct folders, ranked newest-first: S06 -> S01
    # S06: missing on disk (should not consume quota)
    # S05: already has target .el.srt sidecar (should not consume quota)
    # S04 & S03: valid backlog candidates -> should be queued
    # S02 & S01: lower-ranked -> must never be scanned
    for n in range(1, 7):
        rel = f"BacklogShow/Season {n:02d}/S{n:02d}E01.mkv"
        if n != 6:
            make_file(env, rel)
        if n == 5:
            make_file(env, f"BacklogShow/Season {n:02d}/S{n:02d}E01.el.srt")
        env.arr.add_episode(
            100 + n, 1, 200 + n,
            f"{SONARR_ROOT}/{rel}",
            f"2026-0{n}-01T00:00:00Z",
            series_id=7, season=n,
        )

    scanned_dirs = []
    real_scandir = os.scandir

    def counting_scandir(path="."):
        # Only media folders count: on Python 3.12+ Path.iterdir() (used by storage.list_projects)
        # also goes through os.scandir.
        if "omnisub_test_data" not in Path(path).parts:
            scanned_dirs.append(Path(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)

    summary = await env.watcher.reconcile_once()
    assert summary["backlog"] == 2 and summary["created"] == 0
    queued = sorted(i["episode_name"] for i in env.store.list()[0])
    assert queued == ["S03E01", "S04E01"]

    scanned_names = [p.name for p in scanned_dirs]
    assert "Season 01" not in scanned_names
    assert "Season 02" not in scanned_names
    # Each top-ranked folder scanned at most once (ctx.media_exists populates sidecars for _greek_present)
    assert scanned_names == ["Season 06", "Season 05", "Season 04", "Season 03"]


@pytest.mark.asyncio
async def test_reconcile_backlog_multiple_episodes_same_folder_scans_once(env, monkeypatch):
    import os

    storage.save_global_config({"autopilot_backlog_mode": "newest", "autopilot_backlog_daily_limit": 2})
    env.arr.add_series(sid=7, title="SameSeason")
    for n in range(1, 4):
        make_file(env, f"SameSeason/Season 01/S01E0{n}.mkv")
        env.arr.add_episode(
            100 + n, n, 200 + n,
            f"{SONARR_ROOT}/SameSeason/Season 01/S01E0{n}.mkv",
            f"2026-0{n}-01T00:00:00Z",
            series_id=7, season=1,
        )

    scanned_dirs = []
    real_scandir = os.scandir

    def counting_scandir(path="."):
        # Only media folders count: on Python 3.12+ Path.iterdir() (used by storage.list_projects)
        # also goes through os.scandir.
        if "omnisub_test_data" not in Path(path).parts:
            scanned_dirs.append(Path(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)

    summary = await env.watcher.reconcile_once()
    assert summary["backlog"] == 2
    assert len(scanned_dirs) == 1
    assert scanned_dirs[0].name == "Season 01"


@pytest.mark.asyncio
async def test_direct_consider_and_add_backlog_compat_without_ctx(env, monkeypatch):
    import os
    from services.autopilot.watcher import AutopilotSettings

    storage.save_global_config({"autopilot_backlog_mode": "newest", "autopilot_backlog_daily_limit": 1})
    cfg = storage.load_global_config()
    settings = AutopilotSettings.from_config(cfg)
    enabled_at = T0 - timedelta(days=1)

    existing_path = make_file(env, "Compat/S01E01.mkv")
    missing_path = env.media / "Compat" / "S01E02.mkv"

    missing_fields = dict(
        source="sonarr", kind="episode", arr_item_id=102, arr_parent_id=7, arr_file_id=202,
        media_path=str(missing_path), project_name="Compat", episode_name="S01E02",
        title="Compat", season=1, episode=2,
    )
    existing_fields = dict(
        source="sonarr", kind="episode", arr_item_id=101, arr_parent_id=7, arr_file_id=201,
        media_path=str(existing_path), project_name="Compat", episode_name="S01E01",
        title="Compat", season=1, episode=1,
    )

    exists_calls = []
    real_exists = os.path.exists

    def tracking_exists(p):
        exists_calls.append(str(p))
        return real_exists(p)

    monkeypatch.setattr(os.path, "exists", tracking_exists)

    candidates = []
    counts = {"created": 0, "requeued": 0}
    # Direct _consider calls omitting collect_backlog and ctx=None should defer existence checks for older files
    await env.watcher._consider(
        "sonarr", missing_fields, parse_iso("2026-03-01T00:00:00Z"),
        cfg, settings, enabled_at, candidates, counts, ctx=None,
    )
    await env.watcher._consider(
        "sonarr", existing_fields, parse_iso("2026-02-01T00:00:00Z"),
        cfg, settings, enabled_at, candidates, counts, ctx=None,
    )
    assert len(candidates) == 2
    assert exists_calls == []

    # Direct _add_backlog call omitting quota and ctx=None skips missing file without consuming quota
    added = await env.watcher._add_backlog(candidates, settings, ctx=None)
    assert added == 1
    assert exists_calls == [str(missing_path), str(existing_path)]
    assert [i["episode_name"] for i in env.store.list()[0]] == ["S01E01"]


@pytest.mark.asyncio
async def test_reconcile_fast_path_skips_live_exists_for_mapped_files_and_falls_back_for_unmapped_or_missing(
    env, monkeypatch
):
    import os
    from integrations.path_resolver import PathResolver

    storage.save_global_config({"autopilot_backlog_mode": "newest", "autopilot_backlog_daily_limit": 5})

    # Mapped existing new episode, mapped existing no_source episode, mapped existing backlog episode,
    # and mapped existing movie
    env.arr.add_series(sid=7, title="FastShow")
    make_file(env, "FastShow/Season 01/S01E01.mkv")
    env.arr.add_episode(101, 1, 201, f"{SONARR_ROOT}/FastShow/Season 01/S01E01.mkv", "2026-10-14T10:00:00Z")

    no_src_p = make_file(env, "FastShow/Season 01/S01E02.mkv")
    make_file(env, "FastShow/Season 01/S01E02.en.srt")
    env.arr.add_episode(102, 2, 202, f"{SONARR_ROOT}/FastShow/Season 01/S01E02.mkv", "2026-10-14T10:00:00Z")
    ns_item, _ = env.store.upsert_detection(
        source="sonarr", kind="episode", arr_item_id=102, arr_parent_id=7, arr_file_id=202,
        media_path=str(no_src_p), project_name="FastShow", episode_name="S01E02",
        title="FastShow", season=1, episode=2, detected_at=T0, grace_seconds=0,
    )
    env.store.transition(ns_item["id"], "no_source")

    make_file(env, "FastShow/Season 01/S01E03.mkv")
    env.arr.add_episode(103, 3, 203, f"{SONARR_ROOT}/FastShow/Season 01/S01E03.mkv", "2026-05-01T00:00:00Z")

    make_file(env, "FastMovie/FastMovie.mkv")
    env.arr.add_movie(60, "FastMovie", 2026, 700, f"{SONARR_ROOT}/FastMovie/FastMovie.mkv", "2026-10-14T10:30:00Z")

    path_exists_calls = []
    os_exists_calls = []
    resolve_calls = []
    orig_path_exists = PathResolver._path_exists
    orig_os_exists = os.path.exists
    orig_resolve = PathResolver.resolve

    def spy_path_exists(self, path_str):
        path_exists_calls.append(path_str)
        return orig_path_exists(self, path_str)

    def spy_os_exists(path):
        p = str(path)
        if str(env.media) in p or SONARR_ROOT in p:
            os_exists_calls.append(p)
        return orig_os_exists(path)

    def spy_resolve(self, remote_path):
        resolve_calls.append(remote_path)
        return orig_resolve(self, remote_path)

    monkeypatch.setattr(PathResolver, "_path_exists", spy_path_exists)
    monkeypatch.setattr(os.path, "exists", spy_os_exists)
    monkeypatch.setattr(PathResolver, "resolve", spy_resolve)

    summary = await env.watcher.reconcile_once()
    assert summary["created"] == 2
    assert summary["requeued"] == 1
    assert summary["backlog"] == 1
    assert path_exists_calls == []
    assert os_exists_calls == []
    assert resolve_calls == []

    # Now add a mapped missing file and an unmapped local file; both must fall back to PathResolver.resolve()
    missing_remote = f"{SONARR_ROOT}/FastShow/Season 01/S01E04.mkv"
    env.arr.add_episode(104, 4, 204, missing_remote, "2026-10-14T11:00:00Z")

    unmapped_local = make_file(env, "Unmapped/Unmapped.mkv")
    env.arr.add_movie(61, "Unmapped", 2026, 701, str(unmapped_local), "2026-10-14T11:00:00Z")

    summary2 = await env.watcher.reconcile_once()
    assert summary2["created"] == 1
    assert missing_remote in resolve_calls
    assert str(unmapped_local) in resolve_calls


@pytest.mark.asyncio
async def test_reconcile_concurrent_same_directory_checks_deduplicate_scandir(env, monkeypatch):
    import os
    import time

    env.arr.add_series(sid=7, title="BusySeason")
    for n in range(1, 13):
        make_file(env, f"BusySeason/Season 01/S01E{n:02d}.mkv")
        env.arr.add_episode(
            100 + n, n, 200 + n,
            f"{SONARR_ROOT}/BusySeason/Season 01/S01E{n:02d}.mkv",
            "2026-10-14T10:00:00Z",
            series_id=7, season=1,
        )

    season_dir = env.media / "BusySeason" / "Season 01"
    scandir_count = 0
    real_scandir = os.scandir

    def slow_scandir(path="."):
        nonlocal scandir_count
        if Path(path) == season_dir:
            scandir_count += 1
            time.sleep(0.03)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", slow_scandir)

    summary = await env.watcher.reconcile_once()
    assert summary["created"] == 12
    assert scandir_count == 1


@pytest.mark.asyncio
async def test_reconcile_concurrent_sources_failure_isolation_and_deterministic_backlog_quota(env, monkeypatch):
    import asyncio

    storage.save_global_config({"autopilot_backlog_mode": "newest", "autopilot_backlog_daily_limit": 5})

    # 1) Verify Sonarr and Radarr run concurrently in reconcile_once
    env.arr.add_series(sid=7, title="ShowConc")
    make_file(env, "ShowConc/S01E01.mkv")
    env.arr.add_episode(101, 1, 201, f"{SONARR_ROOT}/ShowConc/S01E01.mkv", "2026-10-14T10:00:00Z")

    make_file(env, "MovieConc/MovieConc.mkv")
    env.arr.add_movie(60, "MovieConc", 2026, 700, f"{SONARR_ROOT}/MovieConc/MovieConc.mkv", "2026-10-14T10:00:00Z")

    both_started = asyncio.Event()
    started = set()
    orig_get_all_series = sonarr_api.get_all_series
    orig_get_all_movies = radarr_api.get_all_movies

    async def barrier_series(cfg):
        started.add("sonarr")
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=2.0)
        return await orig_get_all_series(cfg)

    async def barrier_movies(cfg):
        started.add("radarr")
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=2.0)
        return await orig_get_all_movies(cfg)

    monkeypatch.setattr(sonarr_api, "get_all_series", barrier_series)
    monkeypatch.setattr(radarr_api, "get_all_movies", barrier_movies)

    summary = await env.watcher.reconcile_once()
    assert summary["sonarr"]["ok"] is True
    assert summary["radarr"]["ok"] is True
    assert summary["created"] == 2
    assert started == {"sonarr", "radarr"}

    # Restore APIs and test failure isolation: Sonarr down does not abort Radarr
    monkeypatch.setattr(sonarr_api, "get_all_series", orig_get_all_series)
    monkeypatch.setattr(radarr_api, "get_all_movies", orig_get_all_movies)
    env.arr.down["sonarr"] = True
    make_file(env, "MovieIso/MovieIso.mkv")
    env.arr.add_movie(61, "MovieIso", 2026, 701, f"{SONARR_ROOT}/MovieIso/MovieIso.mkv", "2026-10-14T10:30:00Z")

    summary_iso = await env.watcher.reconcile_once()
    assert summary_iso["sonarr"]["ok"] is False
    assert summary_iso["radarr"]["ok"] is True
    assert summary_iso["created"] == 1
    env.arr.down["sonarr"] = False

    # 2) Verify _add_backlog enforces quota=5 and deterministic newest-first sort order across mixed sources
    #    with concurrent batch prefetch (10 older candidates, including 1 missing and 1 already having .el.srt)
    for n in range(1, 11):
        day = f"2026-01-{n:02d}T00:00:00Z"
        if n % 2 == 1:
            rel = f"BacklogS/Season {n:02d}/S{n:02d}E01.mkv"
            if n != 9:  # n=9 missing
                make_file(env, rel)
            env.arr.add_episode(
                500 + n, 1, 600 + n, f"{SONARR_ROOT}/{rel}", day, series_id=7, season=n,
            )
        else:
            rel = f"BacklogM{n:02d}/Movie{n:02d}.mkv"
            make_file(env, rel)
            if n == 8:  # n=8 already has target subtitle
                make_file(env, f"BacklogM{n:02d}/Movie{n:02d}.el.srt")
            env.arr.add_movie(700 + n, f"Movie{n:02d}", 2020, 800 + n, f"{SONARR_ROOT}/{rel}", day)

    commit_order = []
    orig_upsert = env.watcher._upsert_detection_and_cancel

    def spy_upsert(*args, **kwargs):
        commit_order.append((kwargs["source"], kwargs["arr_file_id"]))
        return orig_upsert(*args, **kwargs)

    monkeypatch.setattr(env.watcher, "_upsert_detection_and_cancel", spy_upsert)

    summary_bl = await env.watcher.reconcile_once()
    assert summary_bl["backlog"] == 5
    # Newest first: 10 (valid), 9 (missing), 8 (has .el.srt), 7 (valid), 6 (valid), 5 (valid), 4 (valid) -> 5 items
    assert commit_order == [
        ("radarr", 810),
        ("sonarr", 607),
        ("radarr", 806),
        ("sonarr", 605),
        ("radarr", 804),
    ]


# --- P1-9: Bounded ArrMediaInfo._cache LRU + TTL eviction --------------------


@pytest.mark.asyncio
async def test_arr_media_info_cache_bounds_size_with_lru_and_ttl_eviction(monkeypatch):
    from services.autopilot import watcher as watcher_module

    now = [100.0]
    monkeypatch.setattr(watcher_module.time, "monotonic", lambda: now[0])

    default_info = ArrMediaInfo()
    assert default_info._max_entries == watcher_module.MEDIA_INFO_CACHE_MAX == 2048

    info = ArrMediaInfo(ttl_seconds=60.0, max_entries=3)
    calls = []

    async def make_fetch(key_label):
        calls.append(key_label)
        return {"v": key_label}

    # Populate 3 entries: k1, k2, k3
    assert await info._cached(("ep", 1), lambda: make_fetch("k1")) == {"v": "k1"}
    now[0] += 1.0
    assert await info._cached(("ep", 2), lambda: make_fetch("k2")) == {"v": "k2"}
    now[0] += 1.0
    assert await info._cached(("ep", 3), lambda: make_fetch("k3")) == {"v": "k3"}
    assert len(info._cache) == 3

    # Touch k1 to promote it to MRU (LRU order becomes k2, k3, k1)
    assert await info._cached(("ep", 1), lambda: make_fetch("k1-miss")) == {"v": "k1"}
    assert calls == ["k1", "k2", "k3"]

    # Adding k4 evicts LRU entry k2 while keeping k1, k3, k4
    now[0] += 1.0
    assert await info._cached(("ep", 4), lambda: make_fetch("k4")) == {"v": "k4"}
    assert len(info._cache) == 3
    assert ("ep", 2) not in info._cache
    assert {("ep", 1), ("ep", 3), ("ep", 4)} == set(info._cache.keys())

    # Advance past TTL for k1/k3/k4: expired entries are swept before LRU eviction on insert
    now[0] += 120.0
    assert await info._cached(("ep", 5), lambda: make_fetch("k5")) == {"v": "k5"}
    assert list(info._cache.keys()) == [("ep", 5)]

    # Reading an expired entry removes it and refetches
    now[0] += 120.0
    assert await info._cached(("ep", 5), lambda: make_fetch("k5-fresh")) == {"v": "k5-fresh"}
    assert calls[-1] == "k5-fresh"




