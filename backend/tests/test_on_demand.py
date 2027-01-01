"""On-demand subtitle requests (services/on_demand.py, routers/on_demand.py).

Network-free: Sonarr/Radarr calls are mocked, container probes are served from a
fake probe cache, and the queue lives in the per-test DB conftest provides.
"""
import asyncio
import json
from collections import Counter
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from utils import paths, storage
from utils.translation_queue import (
    KIND_EXTRACTION,
    KIND_TRANSLATION,
    PRIORITY_MANUAL,
    TranslationQueue,
)

SAMPLE_SRT = """1
00:00:01,000 --> 00:00:04,000
Hello, Mark.

2
00:00:05,000 --> 00:00:08,000
Welcome to Lumon.
"""

ENG_ASS_TRACK = {"index": 2, "codec": "ass", "language": "eng", "title": "Full Subtitles", "frames": 400}
PGS_TRACK = {"index": 3, "codec": "hdmv_pgs_subtitle", "language": "eng", "title": "", "frames": 400}


def _episode(number, has_file=True, file_id=None):
    return {
        "id": 100 + number, "seriesId": 7, "seasonNumber": 1, "episodeNumber": number,
        "title": f"Episode {number}", "hasFile": has_file,
        "episodeFileId": file_id if has_file else 0,
    }


@pytest.fixture
def od_env(tmp_path, monkeypatch):
    """Isolated config, queue, probe cache and a small Sonarr series on disk."""
    import services.queue_service as queue_service
    from integrations import embedded_subs

    db = paths.DB_FILE
    monkeypatch.setattr(queue_service, "TranslationQueue", lambda *a, **k: TranslationQueue(db))
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)

    media_root = tmp_path / "media"
    storage.save_global_config({
        "sonarr_enabled": True, "sonarr_api_key": "k", "sonarr_url": "http://sonarr",
        "radarr_enabled": True, "radarr_api_key": "k", "radarr_url": "http://radarr",
        "default_target_language": "Greek",
        "arr_source_language": "en",
        "embedded_extraction_enabled": True,
        "arr_path_mappings": [{"remote": "/remote", "local": str(media_root)}],
    })

    season = media_root / "Severance" / "Season 01"
    season.mkdir(parents=True)
    probe_cache = {}

    def media(number, *sidecars, tracks=()):
        stem = f"Severance.S01E{number:02d}"
        (season / f"{stem}.mkv").write_bytes(b"\x1aE\xdf\xa3")
        for lang in sidecars:
            (season / f"{stem}.{lang}.srt").write_text(SAMPLE_SRT, encoding="utf-8")
        probe_cache[f"{stem}.mkv"] = [dict(t) for t in tracks]

    media(1, "en")                          # English sidecar -> translate
    media(2, tracks=[ENG_ASS_TRACK])        # muxed ASS only -> extract, then translate
    media(3, "el")                          # Greek already there
    media(5, tracks=[PGS_TRACK])            # image subtitles only
    media(6, "en")                          # never requested: must not be imported

    monkeypatch.setattr("utils.media_probe_cache.get",
                        lambda path, fp, *a, **k: probe_cache.get(Path(path).name))
    monkeypatch.setattr("utils.media_probe_cache.put", lambda *a, **k: None)
    monkeypatch.setattr(embedded_subs, "resolve_tools",
                        lambda *a, **k: embedded_subs.EmbeddedTools("ffmpeg", "ffprobe"))

    series = {"id": 7, "title": "Severance", "year": 2022, "tvdbId": 371980,
              "path": "/remote/Severance", "seriesType": "standard"}
    episodes = [_episode(1, file_id=201), _episode(2, file_id=202), _episode(3, file_id=203),
                _episode(4, has_file=False), _episode(5, file_id=205), _episode(6, file_id=206)]
    files = [{"id": 200 + n, "path": f"/remote/Severance/Season 01/Severance.S01E{n:02d}.mkv"}
             for n in (1, 2, 3, 5, 6)]

    monkeypatch.setattr("integrations.sonarr.find_series_by_tvdb", AsyncMock(return_value=series))
    for target in ("integrations.sonarr", "integrations.media_sync_engine"):
        monkeypatch.setattr(f"{target}.get_episodes", AsyncMock(return_value=episodes))
        monkeypatch.setattr(f"{target}.get_episode_files", AsyncMock(return_value=files))

    return {"queue": TranslationQueue(db), "season_dir": season, "tmp": tmp_path, "add_episode": lambda number, *sidecars, tracks=(): (
        media(number, *sidecars, tracks=tracks),
        episodes.append(_episode(number, file_id=200 + number)),
        files.append({"id": 200 + number, "path": f"/remote/Severance/Season 01/Severance.S01E{number:02d}.mkv"}),
    )}


def _states(response):
    return {e["episode_name"]: (e["state"], e.get("detail")) for e in response["episodes"]}


def _options(row):
    return json.loads(row["options"])


# ---------------------------------------------------------------------------
# Creating a request
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_series_request_routes_each_episode_to_the_right_entry_point(od_env):
    from services import on_demand

    response = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1, 2, 3, 4, 5]),
        requested_by="nikos", client="morpicehub", client_ref="42",
    )

    assert response["project_name"] == "Severance"
    assert response["language"] == "el"
    assert _states(response) == {
        "S01E01": ("queued", None),
        "S01E02": ("extracting", None),
        "S01E03": ("available", "Severance.S01E03.el.srt"),
        "S01E04": ("not_downloaded", None),
        "S01E05": ("unavailable", "image_subtitles_only"),
    }
    assert response["status"] == "in_progress"

    queue = od_env["queue"]
    translation = queue.find_item("Severance", "S01E01", "", KIND_TRANSLATION)
    assert translation["priority"] == PRIORITY_MANUAL
    opts = _options(translation)
    assert opts["ensure_context"] is True
    assert opts["on_demand_request_id"] == response["id"]
    assert opts["target_language_name"] == "Greek"

    extraction = queue.find_item("Severance", "S01E02", "", KIND_EXTRACTION)
    assert extraction["priority"] == PRIORITY_MANUAL
    ext_opts = _options(extraction)
    assert ext_opts["stream_index"] == 2
    assert ext_opts["translate_after"]["options"]["ensure_context"] is True
    assert ext_opts["translate_after"]["lang"] == ""

    # Nothing was queued for the episodes that need nothing / cannot be done.
    for ep in ("S01E03", "S01E04", "S01E05"):
        assert queue.find_item("Severance", ep, "", KIND_TRANSLATION) is None


@pytest.mark.asyncio
async def test_request_only_imports_requested_episodes_and_never_prunes(od_env):
    from services import on_demand

    # An episode the project already had, which this request does not cover.
    storage.create_project("Severance", {"show_name": "Severance", "target_language": "Greek",
                                         "arr_source": True, "arr_media_type": "series"})
    storage.episode_dir("Severance", "S01E09").mkdir(parents=True, exist_ok=True)
    storage.save_episode("Severance", "S01E09", [], {"arr_source": True, "line_count": 0})

    await on_demand.create_request(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1]))

    assert storage.load_episode_metadata("Severance", "S01E09") is not None, "filtered sync must not prune"
    assert storage.load_episode_metadata("Severance", "S01E06") is None, "unrequested episode was imported"
    assert storage.original_subtitle_exists("Severance", "S01E01")


@pytest.mark.asyncio
async def test_whole_season_request_covers_downloaded_episodes_only(od_env):
    from services import on_demand

    response = await on_demand.create_request(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1))
    names = [e["episode_name"] for e in response["episodes"]]
    assert names == ["S01E01", "S01E02", "S01E03", "S01E05", "S01E06"]


@pytest.mark.asyncio
async def test_request_over_the_episode_limit_is_refused_before_any_work(od_env):
    from services import on_demand

    storage.save_global_config({"on_demand_max_episodes": 2})
    with pytest.raises(on_demand.OnDemandError) as exc:
        await on_demand.create_request(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1))
    assert exc.value.code == "too_many_episodes"
    assert storage.load_project_metadata("Severance") is None


@pytest.mark.asyncio
async def test_extraction_lane_off_queues_translation_for_inline_extraction(od_env):
    from services import on_demand

    storage.save_global_config({"embedded_extraction_enabled": False})
    response = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[2])
    )
    assert _states(response)["S01E02"] == ("queued", None)
    assert od_env["queue"].find_item("Severance", "S01E02", "", KIND_TRANSLATION) is not None
    assert od_env["queue"].find_item("Severance", "S01E02", "", KIND_EXTRACTION) is None


@pytest.mark.asyncio
async def test_unknown_series_is_a_404_not_a_crash(od_env, monkeypatch):
    from services import on_demand

    monkeypatch.setattr("integrations.sonarr.find_series_by_tvdb", AsyncMock(return_value=None))
    with pytest.raises(on_demand.OnDemandError) as exc:
        await on_demand.create_request(on_demand.MediaQuery(media_type="series", tvdb_id=1, season=1))
    assert exc.value.status_code == 404
    assert exc.value.code == "not_in_library"


@pytest.mark.asyncio
async def test_movie_request_uses_radarr_and_the_disambiguated_project_name(od_env, monkeypatch):
    from services import on_demand

    movie_dir = od_env["tmp"] / "media" / "Movies" / "Arrival (2016)"
    movie_dir.mkdir(parents=True)
    (movie_dir / "Arrival.2016.mkv").write_bytes(b"\x1aE\xdf\xa3")
    (movie_dir / "Arrival.2016.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")
    movie = {"id": 55, "title": "Arrival", "year": 2016, "tmdbId": 329865, "hasFile": True,
             "movieFile": {"path": "/remote/Movies/Arrival (2016)/Arrival.2016.mkv"}}
    monkeypatch.setattr("integrations.radarr.find_movie_by_tmdb", AsyncMock(return_value=movie))

    response = await on_demand.create_request(on_demand.MediaQuery(media_type="movie", tmdb_id=329865))

    assert response["project_name"] == "Arrival (2016)"
    assert _states(response) == {"Arrival (2016)": ("queued", None)}
    assert od_env["queue"].find_item("Arrival (2016)", "Arrival (2016)", "", KIND_TRANSLATION)


# ---------------------------------------------------------------------------
# Live status
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_status_follows_the_queue_through_to_completion(od_env):
    from services import on_demand

    created = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1, 2, 3, 5])
    )
    queue = od_env["queue"]
    tr1 = queue.find_item("Severance", "S01E01", "", KIND_TRANSLATION)
    ex2 = queue.find_item("Severance", "S01E02", "", KIND_EXTRACTION)

    queue.update_status(tr1["id"], status="running")
    assert _states(on_demand.get_request(created["id"]))["S01E01"][0] == "translating"

    # Extraction finished; the chained translation is on its way.
    queue.update_status(ex2["id"], status="completed")
    assert _states(on_demand.get_request(created["id"]))["S01E02"][0] == "queued"

    for ep in ("S01E01", "S01E02"):
        row = queue.find_item("Severance", ep, "", KIND_TRANSLATION) or \
            {"id": queue.enqueue("Severance", ep, PRIORITY_MANUAL)}
        queue.update_status(row["id"], status="completed")
        meta = storage.load_episode_metadata("Severance", ep)
        meta.update({"arr_has_target": True, "arr_target_path": f"/x/Severance.{ep}.el.srt"})
        storage.save_episode_metadata("Severance", ep, meta)

    final = on_demand.get_request(created["id"])
    assert _states(final) == {
        "S01E01": ("completed", "Severance.S01E01.el.srt"),
        "S01E02": ("completed", "Severance.S01E02.el.srt"),
        "S01E03": ("available", "Severance.S01E03.el.srt"),
        "S01E05": ("unavailable", "image_subtitles_only"),
    }
    assert final["status"] == "partial"


@pytest.mark.asyncio
async def test_failed_translation_surfaces_a_short_reason(od_env):
    from services import on_demand

    created = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1])
    )
    row = od_env["queue"].find_item("Severance", "S01E01", "", KIND_TRANSLATION)
    od_env["queue"].update_status(row["id"], status="failed",
                                  error="Model refused\n\nTraceback (most recent call last): ...")
    status = on_demand.get_request(created["id"])
    assert _states(status)["S01E01"] == ("failed", "Model refused")
    assert status["status"] == "failed"


def test_rollup():
    from services.on_demand import _rollup
    assert _rollup(["queued", "available"]) == "in_progress"
    assert _rollup(["available", "completed"]) == "completed"
    assert _rollup(["completed", "unavailable"]) == "partial"
    assert _rollup(["unavailable", "not_downloaded"]) == "unavailable"
    assert _rollup(["failed", "unavailable"]) == "failed"


# ---------------------------------------------------------------------------
# Lookup (read-only)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_lookup_reports_per_episode_state_without_side_effects(od_env):
    from services import on_demand

    result = await on_demand.lookup(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1, 2, 3, 4, 5])
    )
    rows = {e["episode_name"]: (e["state"], e.get("source"), e.get("detail")) for e in result["episodes"]}
    assert rows == {
        "S01E01": ("requestable", "sidecar", None),
        "S01E02": ("requestable", "embedded", None),
        "S01E03": ("available", None, "Severance.S01E03.el.srt"),
        "S01E04": ("not_downloaded", None, None),
        "S01E05": ("unavailable", None, "image_subtitles_only"),
    }
    assert result["project"]["exists"] is False
    assert storage.load_project_metadata("Severance") is None
    assert od_env["queue"].find_item("Severance", "S01E01", "", KIND_TRANSLATION) is None


@pytest.mark.asyncio
async def test_lookup_reports_work_already_in_progress(od_env):
    from services import on_demand

    await on_demand.create_request(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1]))
    result = await on_demand.lookup(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1]))
    assert result["episodes"][0]["state"] == "in_progress"
    assert result["episodes"][0]["detail"] == "queued"


@pytest.mark.asyncio
async def test_lookup_whole_series_summarises_by_season(od_env):
    from services import on_demand

    result = await on_demand.lookup(on_demand.MediaQuery(media_type="series", tvdb_id=371980))
    assert result["episodes"] == []
    assert result["seasons"] == [{"season": 1, "episodes": 6, "downloaded": 5, "with_subtitle": 1}]


def test_ambiguous_title_needs_a_year():
    from services.on_demand import MediaQuery, OnDemandError, _match_library

    library = [{"title": "Dune", "year": 1984}, {"title": "Dune", "year": 2021}]
    with pytest.raises(OnDemandError) as exc:
        _match_library(library, MediaQuery(media_type="movie", title="dune"))
    assert exc.value.code == "ambiguous"
    assert _match_library(library, MediaQuery(media_type="movie", title="Dune", year=2021))["year"] == 2021
    assert _match_library(library, MediaQuery(media_type="movie", tmdb_id=5, title="x")) is None


# ---------------------------------------------------------------------------
# Extraction chains into translation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_on_demand_extraction_chains_straight_into_translation(od_env, monkeypatch):
    from services.worker.extraction_worker import process_extraction_item
    import services.queue_service as queue_service

    season = od_env["season_dir"]
    media_path = season / "Severance.S01E02.mkv"
    (season / "Severance.S01E02.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")  # already extracted
    storage.create_project("Severance", {"show_name": "Severance", "target_language": "Greek"})

    captured = []
    monkeypatch.setattr(queue_service, "enqueue_translation",
                        lambda *a, **k: captured.append((a, k)) or "id")

    item = {
        "id": "x1", "project_name": "Severance", "episode_name": "S01E02", "attempts": 1, "priority": 1,
        "options": json.dumps({
            "media_path": str(media_path), "stream_index": 2, "source_lang_code": "en",
            "output_format": "srt", "track": {"codec": "subrip"},
            "translate_after": {"options": {"ensure_context": True}, "lang": ""},
        }),
    }
    await process_extraction_item(od_env["queue"], item, storage.load_global_config())

    assert storage.original_subtitle_exists("Severance", "S01E02")
    assert captured == [(("Severance", "S01E02", 1, {"ensure_context": True}), {"lang": ""})]


@pytest.mark.asyncio
async def test_an_extraction_without_a_follow_up_translates_nothing(od_env, monkeypatch):
    """The old library-wide auto-translate flag on a queued extraction is ignored: only the Autopilot,
    an on-demand request or an explicit "Translate missing" (all via ``translate_after``) chain a translation."""
    from services.worker.extraction_worker import process_extraction_item
    import services.queue_service as queue_service

    season = od_env["season_dir"]
    media_path = season / "Severance.S01E02.mkv"
    (season / "Severance.S01E02.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")
    storage.create_project("Severance", {"show_name": "Severance", "target_language": "Greek"})

    captured = []
    monkeypatch.setattr(queue_service, "enqueue_translation", lambda *a, **k: captured.append((a, k)) or "id")

    item = {
        "id": "x2", "project_name": "Severance", "episode_name": "S01E02", "attempts": 1, "priority": 2,
        "options": json.dumps({
            "media_path": str(media_path), "stream_index": 2, "source_lang_code": "en",
            "output_format": "srt", "track": {"codec": "subrip"}, "auto_translate": True,
        }),
    }
    await process_extraction_item(od_env["queue"], item, storage.load_global_config())

    assert storage.original_subtitle_exists("Severance", "S01E02")
    assert captured == []


# ---------------------------------------------------------------------------
# Project context bootstrap
# ---------------------------------------------------------------------------

@pytest.fixture
def fake_models(monkeypatch):
    calls = Counter()

    async def research(show, lines, target, model_name=None):
        calls["research"] += 1
        await asyncio.sleep(0.01)
        return {"findings": f"{show} findings ({len(lines)} lines)"}, {}

    async def enhance(findings, show, target_language=None, model_name=None):
        calls["enhance"] += 1
        return "TONE: dry corporate satire.", {}

    async def glossary(lines, show, target, model_name=None, enable_research=False, **_):
        calls["glossary"] += 1
        assert isinstance(lines, list), "glossary input must be a list of lines"
        return {"terms": [{"term": "Lumon", "translation": "Lumon"}]}, {}

    monkeypatch.setattr("adk_agents.operations.research_project_adk", research)
    monkeypatch.setattr("adk_agents.operations.enhance_context_guide_adk", enhance)
    monkeypatch.setattr("adk_agents.operations.generate_glossary_adk", glossary)

    class _Sessions:
        async def update_context(self, *a, **k):
            pass

        async def update_glossary(self, *a, **k):
            pass

    import adk_config
    monkeypatch.setattr(adk_config, "adk_session_manager", _Sessions(), raising=False)
    return calls


def _project_with_episode(name="Severance"):
    storage.create_project(name, {"show_name": name, "target_language": "Greek"})
    storage.episode_dir(name, "S01E01").mkdir(parents=True, exist_ok=True)
    storage.save_episode(name, "S01E01", [
        {"id": 1, "start": "00:00:01,000", "end": "00:00:04,000", "original": "Hello, Mark."},
        {"id": 2, "start": "00:00:05,000", "end": "00:00:08,000", "original": "Welcome to Lumon."},
    ], {"line_count": 2})


@pytest.mark.asyncio
async def test_bootstrap_builds_guide_and_glossary_once_under_concurrency(fake_models):
    from services.project_bootstrap import ensure_project_context

    _project_with_episode()
    results = await asyncio.gather(*[
        ensure_project_context("Severance", "S01E01", "Greek", want_context=True) for _ in range(4)
    ])

    assert fake_models == Counter({"research": 1, "enhance": 1, "glossary": 1})
    assert all(guide == "TONE: dry corporate satire." for _, guide in results)
    meta = storage.load_project_metadata("Severance")
    assert meta["context_guide"] == "TONE: dry corporate satire."
    assert meta["glossary"]["terms"][0]["term"] == "Lumon"


@pytest.mark.asyncio
async def test_bootstrap_only_seeds_glossary_unless_context_is_wanted(fake_models):
    from services.project_bootstrap import ensure_project_context

    _project_with_episode()
    glossary, guide = await ensure_project_context("Severance", "S01E01", "Greek", want_context=False)
    assert fake_models == Counter({"glossary": 1})
    assert guide == ""
    assert glossary["terms"]


@pytest.mark.asyncio
async def test_bootstrap_is_a_no_op_for_a_ready_project(fake_models):
    from services.project_bootstrap import ensure_project_context

    _project_with_episode()
    meta = storage.load_project_metadata("Severance")
    meta.update({"context_guide": "existing", "glossary": {"terms": [{"term": "Kier"}]}})
    storage.save_project_metadata("Severance", meta)

    glossary, guide = await ensure_project_context("Severance", "S01E01", "Greek", want_context=True)
    assert not fake_models
    assert guide == "existing" and glossary["terms"][0]["term"] == "Kier"


# ---------------------------------------------------------------------------
# HTTP surface
# ---------------------------------------------------------------------------

@pytest.fixture
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import on_demand as on_demand_router

    app = FastAPI()
    app.include_router(on_demand_router.router)
    return TestClient(app)


def test_router_validates_media_type_and_identity(client):
    assert client.post("/api/on-demand/subtitles", json={"media_type": "cartoon", "title": "x"}).status_code == 422
    assert client.post("/api/on-demand/subtitles", json={"media_type": "movie"}).status_code == 422


def test_router_maps_service_errors_to_status_and_code(client, monkeypatch):
    from services import on_demand

    async def refuse(*a, **k):
        raise on_demand.OnDemandError(404, "not_in_library", "Not here.")

    monkeypatch.setattr(on_demand, "create_request", refuse)
    response = client.post("/api/on-demand/subtitles", json={"media_type": "show", "tvdb_id": 1, "season": 1})
    assert response.status_code == 404
    assert response.json() == {"detail": "Not here.", "code": "not_in_library"}


def test_router_unknown_request_id_is_404(client):
    assert client.get("/api/on-demand/subtitles/nope").status_code == 404


# ---------------------------------------------------------------------------
# What a waiting viewer sees: progress, place in the queue, cancel
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_progress_of_an_episode_the_agent_runner_translates(od_env, monkeypatch):
    """The agent runner keeps no worker job, so the progress comes from the lane that holds the episode."""
    import threading
    from types import SimpleNamespace
    from services import agent_runner, on_demand

    created = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1]))
    row = od_env["queue"].find_item("Severance", "S01E01", "", KIND_TRANSLATION)
    od_env["queue"].update_status(row["id"], status="running")
    lanes = {0: {"project": "Severance", "episode": "S01E01", "units_done": 3, "units_total": 12}}
    monkeypatch.setattr(agent_runner, "_runner", SimpleNamespace(lock=threading.RLock(), lanes=lanes))
    episode = on_demand.get_request(created["id"])["episodes"][0]
    assert (episode["state"], episode["progress"]) == ("translating", 25)


@pytest.mark.asyncio
async def test_a_waiting_episode_says_how_many_are_ahead_of_it(od_env):
    from services import on_demand

    queue = od_env["queue"]
    queue.enqueue("Other Show", "S01E01", PRIORITY_MANUAL)   # queued earlier, same priority: ahead
    queue.enqueue("Other Show", "S01E02", 3)                  # backlog: behind
    created = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1]))
    episode = on_demand.get_request(created["id"])["episodes"][0]
    assert (episode["state"], episode["ahead"]) == ("queued", 1)


@pytest.mark.asyncio
async def test_cancelling_a_request_stops_only_its_own_unfinished_work(od_env):
    from services import on_demand

    first = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1, 2, 3]),
        client="morpicehub", client_ref="a")
    # A second viewer asks for episode 1 too: its queue row now serves that request.
    second = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1]),
        client="morpicehub", client_ref="b")

    cancelled = on_demand.cancel_request(first["id"])
    states = _states(cancelled)
    assert states["S01E02"] == ("cancelled", None)                     # the extraction it queued
    assert states["S01E01"][0] == "queued"                               # taken over by the second request
    assert states["S01E03"] == ("available", "Severance.S01E03.el.srt")  # already done, untouched
    assert cancelled["status"] == "in_progress"   # episode 1 still comes, for the second viewer
    assert _states(on_demand.get_request(second["id"]))["S01E01"][0] == "queued"

    only = on_demand.cancel_request(second["id"])
    assert only["status"] == "cancelled" and _states(only)["S01E01"] == ("cancelled", None)
    assert on_demand.cancel_request("nope") is None


def test_router_cancel_of_an_unknown_request_is_404(client):
    assert client.post("/api/on-demand/subtitles/nope/cancel").status_code == 404


def test_rollup_of_a_cancelled_request():
    from services.on_demand import _rollup
    assert _rollup(["cancelled", "cancelled"]) == "cancelled"
    assert _rollup(["cancelled", "not_downloaded"]) == "cancelled"
    assert _rollup(["cancelled", "failed"]) == "failed"


@pytest.mark.asyncio
async def test_an_extraction_cancelled_while_it_ran_does_not_chain_a_translation(od_env, monkeypatch):
    from services.worker.extraction_worker import process_extraction_item
    import services.queue_service as queue_service

    season = od_env["season_dir"]
    media_path = season / "Severance.S01E02.mkv"
    (season / "Severance.S01E02.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")
    storage.create_project("Severance", {"show_name": "Severance", "target_language": "Greek"})
    captured = []
    monkeypatch.setattr(queue_service, "enqueue_translation", lambda *a, **k: captured.append((a, k)) or "id")

    queue = od_env["queue"]
    item_id = queue.enqueue("Severance", "S01E02", PRIORITY_MANUAL, kind=KIND_EXTRACTION)
    queue.cancel(item_id)   # cancelled while it was being extracted
    item = {
        "id": item_id, "project_name": "Severance", "episode_name": "S01E02", "attempts": 1, "priority": 1,
        "options": json.dumps({
            "media_path": str(media_path), "stream_index": 2, "source_lang_code": "en",
            "output_format": "srt", "track": {"codec": "subrip"},
            "translate_after": {"options": {"ensure_context": True}, "lang": ""},
        }),
    }
    await process_extraction_item(queue, item, storage.load_global_config())
    assert captured == []
    assert queue.get_item(item_id)["status"] == "cancelled"
    assert storage.original_subtitle_exists("Severance", "S01E02")   # the extracted source is kept


def test_status_says_whether_anything_takes_the_queue(od_env, monkeypatch):
    from types import SimpleNamespace
    from services import agent_runner, on_demand

    monkeypatch.setattr(agent_runner, "_runner", SimpleNamespace(status="idle"))
    caps = on_demand.capabilities()
    assert (caps["engine"], caps["runner"], caps["paused"]) == ("agent", "idle", False)
    assert caps["sonarr"] and caps["radarr"] and caps["max_episodes"] == 30 and caps["default_language"] == "el"
    storage.save_global_config({"queue_worker_paused": True})
    assert on_demand.capabilities()["paused"] is True
    storage.save_global_config({"translation_engine": "model"})
    assert on_demand.capabilities()["runner"] is None


@pytest.mark.asyncio
async def test_an_old_extraction_for_the_main_language_is_not_another_language_in_progress(od_env):
    """S01E02's video was extracted for the Greek translation long ago: asking about Spanish must not read that
    finished extraction as "Spanish on its way" (it said in_progress/queued forever, so it was never requested)."""
    from services import on_demand

    await on_demand.create_request(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[2]))
    queue = od_env["queue"]
    extraction = queue.find_item("Severance", "S01E02", "", KIND_EXTRACTION)
    assert _options(extraction)["translate_after"]["lang"] == ""          # it chains the Greek translation
    queue.update_status(extraction["id"], status="completed")

    spanish = await on_demand.lookup(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[2],
                                                          language="es"))
    assert spanish["episodes"][0]["state"] == "requestable"


# ---------------------------------------------------------------------------
# Retranslation, Timing fix, Rich status, Multi-season, Cancellation (Batch D)
# ---------------------------------------------------------------------------

def test_router_passes_retranslate_and_offset(client, monkeypatch):
    from services import on_demand

    seen = {}

    async def create(q, **k):
        seen["create"] = q.retranslate
        return {"ok": True}

    async def shift(q, offset_ms):
        seen["shift"] = (q.season, q.episodes, offset_ms)
        return {"ok": True}

    monkeypatch.setattr(on_demand, "create_request", create)
    monkeypatch.setattr(on_demand, "shift_subtitles", shift)
    client.post("/api/on-demand/subtitles", json={"media_type": "show", "tvdb_id": 1, "season": 1, "retranslate": True})
    client.post("/api/on-demand/subtitles/shift",
                json={"media_type": "show", "tvdb_id": 1, "season": 1, "episodes": [3], "offset_ms": 1500})
    assert seen == {"create": True, "shift": (1, [3], 1500)}


@pytest.mark.asyncio
async def test_retranslate_existing_target_queues_a_fresh_full_translation(od_env):
    from services import on_demand

    od_env["add_episode"](7, "en", "el")    # English source + a Greek file from elsewhere
    response = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[7], retranslate=True)
    )

    assert _states(response) == {"S01E07": ("queued", None)}
    assert response["retranslate"] is True
    assert response["episodes"][0]["retranslate"] is True
    opts = _options(od_env["queue"].find_item("Severance", "S01E07", "", KIND_TRANSLATION))
    assert opts["force"] is True and opts["disable_tm"] is True
    assert opts["translation_type"] == "original"
    assert opts["ensure_context"] is True
    assert storage.load_episode_metadata("Severance", "S01E07")["replace_target_once"] is True


@pytest.mark.asyncio
async def test_without_retranslate_an_existing_target_is_left_alone(od_env):
    from services import on_demand

    od_env["add_episode"](7, "en", "el")
    response = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[7])
    )
    assert _states(response) == {"S01E07": ("available", "Severance.S01E07.el.srt")}
    assert od_env["queue"].find_item("Severance", "S01E07", "", KIND_TRANSLATION) is None


@pytest.mark.asyncio
async def test_retranslate_with_nothing_to_translate_from_keeps_the_subtitle(od_env):
    from services import on_demand

    response = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[3], retranslate=True)
    )
    assert _states(response) == {"S01E03": ("unavailable", "no_source_language")}
    assert od_env["queue"].find_item("Severance", "S01E03", "", KIND_TRANSLATION) is None
    assert not (storage.load_episode_metadata("Severance", "S01E03") or {}).get("replace_target_once")
    assert (od_env["season_dir"] / "Severance.S01E03.el.srt").exists()


@pytest.mark.asyncio
async def test_retranslate_from_an_embedded_source_chains_extraction(od_env):
    from services import on_demand

    od_env["add_episode"](8, "el", tracks=[ENG_ASS_TRACK])
    response = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[8], retranslate=True)
    )
    assert _states(response) == {"S01E08": ("extracting", None)}
    ext = _options(od_env["queue"].find_item("Severance", "S01E08", "", KIND_EXTRACTION))
    assert ext["translate_after"]["options"]["force"] is True
    assert ext["translate_after"]["options"]["disable_tm"] is True


@pytest.mark.asyncio
async def test_retranslate_season_also_fills_the_gaps(od_env):
    from services import on_demand

    od_env["add_episode"](7, "en", "el")
    response = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1, 7], retranslate=True)
    )
    assert _states(response) == {"S01E01": ("queued", None), "S01E07": ("queued", None)}
    plain = _options(od_env["queue"].find_item("Severance", "S01E01", "", KIND_TRANSLATION))
    assert "disable_tm" not in plain and "force" not in plain
    assert not response["episodes"][0]["retranslate"]


@pytest.mark.asyncio
async def test_retranslate_replaces_a_completed_queue_row(od_env):
    """The queue keeps one row per episode: a finished one must go back to pending."""
    from services import on_demand

    od_env["add_episode"](7, "en", "el")
    queue = od_env["queue"]
    old = queue.enqueue("Severance", "S01E07", PRIORITY_MANUAL)
    queue.update_status(old, status="completed")
    await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[7], retranslate=True)
    )
    row = queue.find_item("Severance", "S01E07", "", KIND_TRANSLATION)
    assert row["status"] == "pending"
    assert _options(row)["force"] is True


@pytest.mark.asyncio
async def test_retranslation_is_not_reported_done_until_its_own_translation_finishes(od_env):
    from services import on_demand

    od_env["add_episode"](7, "en", "el")
    created = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[7], retranslate=True)
    )
    queue = od_env["queue"]
    meta = storage.load_episode_metadata("Severance", "S01E07")
    meta.update({"arr_has_target": True, "arr_target_path": str(od_env["season_dir"] / "Severance.S01E07.el.srt")})
    storage.save_episode_metadata("Severance", "S01E07", meta)
    assert _states(on_demand.get_request(created["id"]))["S01E07"][0] == "queued"

    row = queue.find_item("Severance", "S01E07", "", KIND_TRANSLATION)
    queue.update_status(row["id"], status="completed", completed_at="9999-01-01T00:00:00+00:00")
    assert _states(on_demand.get_request(created["id"]))["S01E07"][0] == "completed"


@pytest.mark.asyncio
async def test_lookup_says_where_an_existing_subtitle_came_from(od_env):
    from services import on_demand
    from services.autopilot import ownership

    od_env["add_episode"](7, "en", "el")
    od_env["add_episode"](8, "en", "el")
    ownership.register_file(od_env["season_dir"] / "Severance.S01E08.el.srt", "Severance", "S01E08")

    result = await on_demand.lookup(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[3, 7, 8])
    )
    rows = {e["episode_name"]: (e["state"], e.get("origin"), e.get("retranslatable")) for e in result["episodes"]}
    assert rows == {
        "S01E03": ("available", "other", False),
        "S01E07": ("available", "other", True),
        "S01E08": ("available", "omnisub", True),
    }


@pytest.mark.asyncio
async def test_queued_episodes_report_their_place_in_line(od_env):
    from services import on_demand

    queue = od_env["queue"]
    queue.enqueue("Other Show", "S01E01", PRIORITY_MANUAL)   # older work, same priority
    created = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1])
    )
    episode = on_demand.get_request(created["id"])["episodes"][0]
    assert episode["state"] == "queued"
    assert episode["queue_position"] == 2


def test_throughput_reports_a_quota_pause(monkeypatch):
    import time
    import threading
    from services import agent_runner, on_demand

    storage.save_global_config({"translation_engine": "agent"})

    class FakeRunner:
        enabled = True
        lock = threading.Lock()
        pauses = {"gemini-pro": time.time() + 3600, "gemini-flash": time.time() + 7200}

        def _models(self):
            return ["gemini-pro", "gemini-flash"]

    monkeypatch.setattr(agent_runner, "_runner", FakeRunner())
    status = on_demand.throughput()
    assert status["reason"] == "quota"
    assert status["paused_until"] is not None

    FakeRunner.pauses = {"gemini-pro": 0, "gemini-flash": time.time() + 7200}
    assert on_demand.throughput() == {"reason": None, "paused_until": None}

    storage.save_global_config({"queue_worker_paused": True})
    assert on_demand.throughput()["reason"] == "paused"


def test_shift_text_moves_every_cue_and_never_below_zero():
    from services.subtitle_timing import shift_text

    later = shift_text(SAMPLE_SRT, "srt", 1500)
    assert "00:00:02,500 --> 00:00:05,500" in later
    earlier = shift_text(SAMPLE_SRT, "srt", -2000)
    assert "00:00:00,000 --> 00:00:02,000" in earlier
    assert "00:00:03,000 --> 00:00:06,000" in earlier


@pytest.mark.asyncio
async def test_shift_a_foreign_subtitle_changes_only_the_file(od_env):
    from services import on_demand

    od_env["add_episode"](7, "en", "el")
    out = await on_demand.shift_subtitles(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[7]), 1000
    )
    assert out["files"] == ["Severance.S01E07.el.srt"]
    assert out["total_offset_ms"] is None
    text = (od_env["season_dir"] / "Severance.S01E07.el.srt").read_text(encoding="utf-8-sig")
    assert "00:00:02,000 --> 00:00:05,000" in text
    # The English source is not touched.
    assert "00:00:01,000 --> 00:00:04,000" in (od_env["season_dir"] / "Severance.S01E07.en.srt").read_text("utf-8")


@pytest.mark.asyncio
async def test_shift_an_own_subtitle_is_kept_by_later_exports(od_env):
    from services import on_demand
    from services.autopilot import ownership

    od_env["add_episode"](7, "en", "el")
    await on_demand.create_request(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[7]))
    greek = od_env["season_dir"] / "Severance.S01E07.el.srt"
    ownership.register_file(greek, "Severance", "S01E07")

    out = await on_demand.shift_subtitles(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[7]), -500
    )
    assert out["total_offset_ms"] == -500
    assert ownership.is_ours(greek), "a shifted own file must stay ours"
    meta = storage.load_episode_metadata("Severance", "S01E07")
    assert meta["timing_offset_ms"] == -500
    assert meta["timing_offsets"][-1]["offset_ms"] == -500


@pytest.mark.asyncio
async def test_shift_refuses_what_it_cannot_do(od_env):
    from services import on_demand

    q = on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1])
    with pytest.raises(on_demand.OnDemandError) as exc:
        await on_demand.shift_subtitles(q, 500)          # only English beside it
    assert exc.value.code == "no_target"
    with pytest.raises(on_demand.OnDemandError) as exc:
        await on_demand.shift_subtitles(q, 0)
    assert exc.value.code == "bad_offset"
    with pytest.raises(on_demand.OnDemandError) as exc:
        await on_demand.shift_subtitles(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1), 500)
    assert exc.value.code == "episode_required"


def _export(media, metadata, ext="srt", content="NEW"):
    from unittest.mock import patch
    from services.translation import export_formatter as ef

    rows = [{"original": "Hello", "translated": "Γεια", "translations": {"el": "Γεια"},
             "timecode": "00:00:01,000 --> 00:00:02,000"}]
    with patch("utils.storage.load_project_metadata", return_value={"target_language": "Greek"}), \
         patch("utils.storage.load_global_config", return_value={"autopilot_protect_foreign_subs": True, "arr_path_mappings": [{"remote": "/media", "local": str(Path(media).parent)}]}), \
         patch("utils.storage.save_episode_metadata"), \
         patch("utils.storage.load_original_subtitle", return_value=("", "." + ext)), \
         patch("utils.source_clean.reconstruct_cleaned_srt", return_value=content):
        return ef.auto_export_translated_subtitle("proj", "S01E01", rows, metadata)


def test_replace_mark_overwrites_a_foreign_file_once(tmp_path):
    media = tmp_path / "Show.S01E01.mkv"
    media.write_text("x")
    foreign = tmp_path / "Show.S01E01.el.srt"
    foreign.write_text("bad greek", encoding="utf-8")

    meta = {"arr_media_path": str(media), "replace_target_once": True}
    assert _export(media, meta) == str(foreign)
    assert foreign.read_text(encoding="utf-8-sig") == "NEW"
    assert "replace_target_once" not in meta, "the mark is used up by one export"


def test_replace_mark_removes_other_dialogue_sidecars_but_keeps_forced(tmp_path):
    media = tmp_path / "Show.S01E01.mkv"
    media.write_text("x")
    (tmp_path / "Show.S01E01.el.ass").write_text("old styled", encoding="utf-8")
    (tmp_path / "Show.S01E01.gr.srt").write_text("other copy", encoding="utf-8")
    (tmp_path / "Show.S01E01.el.forced.srt").write_text("signs", encoding="utf-8")

    _export(media, {"arr_media_path": str(media), "replace_target_once": True})

    names = sorted(p.name for p in tmp_path.iterdir() if p.is_file())
    assert names == ["Show.S01E01.el.forced.srt", "Show.S01E01.el.srt", "Show.S01E01.mkv"]


def test_stored_timing_offset_is_applied_at_export(tmp_path):
    media = tmp_path / "Show.S01E01.mkv"
    media.write_text("x")
    _export(media, {"arr_media_path": str(media), "timing_offset_ms": 1000}, content=SAMPLE_SRT)
    text = (tmp_path / "Show.S01E01.el.srt").read_text(encoding="utf-8-sig")
    assert "00:00:02,000 --> 00:00:05,000" in text


def test_select_episodes_supports_multi_season_and_whole_show():
    from services.on_demand import OnDemandError, _select_episodes

    eps = [
        {"seasonNumber": 0, "episodeNumber": 1, "hasFile": True},
        {"seasonNumber": 1, "episodeNumber": 1, "hasFile": True},
        {"seasonNumber": 1, "episodeNumber": 2, "hasFile": False},
        {"seasonNumber": 2, "episodeNumber": 1, "hasFile": True},
        {"seasonNumber": 3, "episodeNumber": 1, "hasFile": True},
    ]
    multi = _select_episodes(eps, None, [], seasons=[1, 3])
    assert [(e["seasonNumber"], e["episodeNumber"]) for e in multi] == [(1, 1), (3, 1)]

    whole = _select_episodes(eps, None, [], seasons=[])
    assert [(e["seasonNumber"], e["episodeNumber"]) for e in whole] == [(1, 1), (2, 1), (3, 1)]

    with pytest.raises(OnDemandError) as exc:
        _select_episodes(eps, None, [1], seasons=[1, 2])
    assert exc.value.code == "single_season_required"


@pytest.mark.asyncio
async def test_rich_status_errors_progress_and_logs(od_env):
    from services import on_demand
    from utils.jobs_manager import JobStatus, jobs, update_job

    created = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1, 2])
    )
    queue = od_env["queue"]
    tr1 = queue.find_item("Severance", "S01E01", "", KIND_TRANSLATION)
    ex2 = queue.find_item("Severance", "S01E02", "", KIND_EXTRACTION)

    queue.update_status(tr1["id"], status="running", logs=["[tr] started"])
    jid = f"bg_{tr1['id']}"
    jobs[jid] = JobStatus(id=jid, status="running", project_name="Severance", episode_name="S01E01")
    update_job(jid, status="running", progress=45.0, log="Translating batch 1/2")
    try:
        mid = on_demand.get_request(created["id"])
        assert mid["status"] == "in_progress"
        assert mid["stage"] == "translating"
        assert mid["progress"] == 22  # (45 + 0) / 2
        assert mid["last_error"] is None
        assert any("Translating batch 1/2" in line for line in mid["logs"])
        ep1 = next(e for e in mid["episodes"] if e["episode_name"] == "S01E01")
        assert ep1["progress"] == 45
        assert any("Translating batch 1/2" in line for line in ep1["logs"])
    finally:
        jobs.pop(jid, None)

    queue.update_status(tr1["id"], status="failed", error="Quota exceeded on model")
    queue.update_status(ex2["id"], status="cancelled")
    err_view = on_demand.get_request(created["id"])
    assert err_view["status"] == "failed"
    assert err_view["last_error"] == "Quota exceeded on model"
    assert err_view["error"] == "Quota exceeded on model"
    ep2 = next(e for e in err_view["episodes"] if e["episode_name"] == "S01E02")
    assert ep2["state"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_request_cancels_queue_and_extraction_items(od_env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers.on_demand import router
    from services import on_demand

    created = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1, 2, 3])
    )
    queue = od_env["queue"]
    tr1 = queue.find_item("Severance", "S01E01", "", KIND_TRANSLATION)
    ex2 = queue.find_item("Severance", "S01E02", "", KIND_EXTRACTION)
    assert tr1["status"] == "pending"
    assert ex2["status"] == "pending"

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    res = client.post(f"/api/on-demand/subtitles/{created['id']}/cancel")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "cancelled"
    assert body["stage"] == "cancelled"
    assert body["cancelled_at"] is not None

    assert queue.get_item(tr1["id"])["status"] == "cancelled"
    assert queue.get_item(ex2["id"])["status"] == "cancelled"

    fetched = on_demand.get_request(created["id"])
    assert fetched["status"] == "cancelled"
    assert _states(fetched)["S01E01"][0] == "cancelled"
    assert _states(fetched)["S01E02"][0] == "cancelled"
    assert _states(fetched)["S01E03"][0] == "available"

    assert client.post("/api/on-demand/subtitles/does-not-exist/cancel").status_code == 404


# ---------------------------------------------------------------------------
# Single-pass directory scan reuse and pre-probed track enqueueing
# ---------------------------------------------------------------------------

ENG_SRT_TRACK = {"index": 4, "codec": "subrip", "language": "eng", "title": "English SRT", "frames": 350}


def test_media_inspect_reuses_dir_index_and_dir_files_without_scanning(tmp_path, monkeypatch):
    import os
    from integrations.subtitle_scanner import SubtitleScannerService
    from services.autopilot import media_inspect

    season = tmp_path / "Show" / "Season 01"
    season.mkdir(parents=True)

    # Dual-format .ass + .srt source with matching .ass target + extra .gr.vtt + forced sidecar
    ep1 = season / "Show.S01E01.mkv"
    ep1.write_bytes(b"\x1aE\xdf\xa3")
    (season / "Show.S01E01.en.ass").write_text("[Script Info]\n", encoding="utf-8")
    (season / "Show.S01E01.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")
    (season / "Show.S01E01.el.ass").write_text("[Script Info]\n", encoding="utf-8")
    (season / "Show.S01E01.gr.vtt").write_text("WEBVTT\n", encoding="utf-8")
    (season / "Show.S01E01.el.forced.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    # Source-only episode
    ep2 = season / "Show.S01E02.mkv"
    ep2.write_bytes(b"\x1aE\xdf\xa3")
    (season / "Show.S01E02.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    # Target-only episode
    ep3 = season / "Show.S01E03.mkv"
    ep3.write_bytes(b"\x1aE\xdf\xa3")
    (season / "Show.S01E03.el.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    scanner = SubtitleScannerService("en", "el", include_ass=True)
    dir_scan = scanner.scan_directory(str(season))
    assert dir_scan.accessible is True

    compared_keys = ("has_target", "target_file", "target_paths", "has_source", "source_paths", "source_choice")
    baseline = {
        ep: {k: media_inspect.inspect(str(ep), "el", "en", probe=False)[k] for k in compared_keys}
        for ep in (ep1, ep2, ep3)
    }

    scandir_calls = []
    list_dir_calls = []
    real_scandir = os.scandir

    def guarded_scandir(path="."):
        scandir_calls.append(str(path))
        return real_scandir(path)

    def guarded_list_dir(directory):
        list_dir_calls.append(str(directory))
        return []

    monkeypatch.setattr(os, "scandir", guarded_scandir)
    monkeypatch.setattr(media_inspect, "_list_dir_files", guarded_list_dir)

    for ep in (ep1, ep2, ep3):
        reused = media_inspect.inspect(
            str(ep), "el", "en", probe=False,
            dir_index=dir_scan.index, dir_files=dir_scan.files,
        )
        assert {k: reused[k] for k in compared_keys} == baseline[ep]

    # Explicit empty dir_files list also skips _list_dir_files
    empty_res = media_inspect.inspect(str(ep1), "el", "en", probe=False, dir_files=[])
    assert empty_res["has_target"] is False
    assert empty_res["target_paths"] == []

    assert scandir_calls == []
    assert list_dir_calls == []


@pytest.mark.asyncio
async def test_on_demand_operations_scan_each_season_directory_once(od_env, monkeypatch):
    import os
    from integrations.subtitle_scanner import SubtitleScannerService
    from services import on_demand
    from services.autopilot import media_inspect

    season = od_env["season_dir"]
    # Add more episodes including target-only episodes (which trigger probe_into in season lookup)
    for num in range(7, 17):
        if num % 3 == 0:
            od_env["add_episode"](num, "el", tracks=[ENG_ASS_TRACK])   # target-only + embedded source
        elif num % 3 == 1:
            od_env["add_episode"](num, "en")                           # source sidecar
        else:
            od_env["add_episode"](num, tracks=[ENG_ASS_TRACK])         # embedded only

    scan_dir_calls = []
    list_dir_calls = []
    iterdir_calls = []
    scandir_calls = []
    inspect_calls = []
    probe_into_calls = []

    real_scan_directory = SubtitleScannerService.scan_directory
    real_list_dir_files = media_inspect._list_dir_files
    real_iterdir = Path.iterdir
    real_scandir = os.scandir
    real_inspect_media = on_demand._inspect_media
    real_probe_into = media_inspect.probe_into

    def tracked_scan_directory(self, dir_path):
        if Path(dir_path) == season:
            scan_dir_calls.append(dir_path)
        return real_scan_directory(self, dir_path)

    def tracked_list_dir_files(directory):
        if Path(directory) == season:
            list_dir_calls.append(str(directory))
        return real_list_dir_files(directory)

    def tracked_iterdir(self):
        if self == season:
            iterdir_calls.append(str(self))
        return real_iterdir(self)

    def tracked_scandir(path="."):
        if Path(path) == season:
            scandir_calls.append(str(path))
        return real_scandir(path)

    def tracked_inspect_media(*args, **kwargs):
        inspect_calls.append(args[1])
        return real_inspect_media(*args, **kwargs)

    def tracked_probe_into(*args, **kwargs):
        probe_into_calls.append(args[1])
        return real_probe_into(*args, **kwargs)

    monkeypatch.setattr(SubtitleScannerService, "scan_directory", tracked_scan_directory)
    monkeypatch.setattr(media_inspect, "_list_dir_files", tracked_list_dir_files)
    monkeypatch.setattr(Path, "iterdir", tracked_iterdir)
    monkeypatch.setattr(os, "scandir", tracked_scandir)
    monkeypatch.setattr(on_demand, "_inspect_media", tracked_inspect_media)
    monkeypatch.setattr(media_inspect, "probe_into", tracked_probe_into)

    def reset_counters():
        scan_dir_calls.clear()
        list_dir_calls.clear()
        iterdir_calls.clear()
        scandir_calls.clear()
        inspect_calls.clear()
        probe_into_calls.clear()

    # 1. Whole-series lookup: 1 scan_directory / 1 directory walk across all downloaded episodes
    reset_counters()
    whole = await on_demand.lookup(on_demand.MediaQuery(media_type="series", tvdb_id=371980))
    assert whole["seasons"][0]["downloaded"] == 15
    assert len(scan_dir_calls) == 1
    assert len(iterdir_calls) + len(scandir_calls) == 1
    assert list_dir_calls == []

    # 2. Season lookup: 1 scan_directory / 1 directory walk even with target-only episodes triggering probe_into
    reset_counters()
    season_res = await on_demand.lookup(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1))
    assert len(season_res["episodes"]) == 15
    assert len(scan_dir_calls) == 1
    assert len(iterdir_calls) + len(scandir_calls) == 1
    assert list_dir_calls == []
    # Each downloaded episode was inspected at most once (target-only episodes used probe_into, not a 2nd inspect)
    assert len(inspect_calls) == len(set(inspect_calls)) == 15
    # Target-only episodes (E03, E09, E12, E15) triggered probe_into in place
    ep_map = {e["episode_name"]: e for e in season_res["episodes"]}
    assert ep_map["S01E09"]["state"] == "available"
    assert ep_map["S01E09"]["retranslatable"] is True
    assert ep_map["S01E03"]["retranslatable"] is False

    # Verify per-operation cache scope: a newly added target subtitle is visible on the next lookup
    (season / "Severance.S01E01.el.srt").write_text(SAMPLE_SRT, encoding="utf-8")
    after_add = await on_demand.lookup(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1])
    )
    assert after_add["episodes"][0]["state"] == "available"
    (season / "Severance.S01E01.el.srt").unlink()

    # 3. create_request: 1 scan in _sync_series reused by _DirScanCache across all N episodes, 0 _list_dir_files
    reset_counters()
    req = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1, 2, 3, 7, 8, 9, 10])
    )
    assert len(req["episodes"]) == 7
    assert len(scan_dir_calls) == 1  # _sync_series scan reused by _DirScanCache
    assert len(iterdir_calls) + len(scandir_calls) == 1
    assert list_dir_calls == []

    # 4. translate_missing: 1 scan in _sync_series reused by _DirScanCache across pending episodes, 0 _list_dir_files
    monkeypatch.setattr(
        "integrations.sonarr.get_series",
        AsyncMock(return_value={
            "id": 7, "title": "Severance", "year": 2022, "tvdbId": 371980,
            "path": "/remote/Severance", "seriesType": "standard",
        }),
    )
    reset_counters()
    report = await on_demand.translate_missing("Severance", include_imported=False)
    assert report["status"] == "success"
    assert len(scan_dir_calls) == 1  # _sync_series scan reused by _DirScanCache
    assert len(iterdir_calls) + len(scandir_calls) == 1
    assert list_dir_calls == []


@pytest.mark.asyncio
async def test_route_to_pipeline_enqueues_pre_probed_tracks_without_reprobing(od_env, monkeypatch):
    from integrations.media_sync_engine import MediaSyncEngine, SyncResult
    from services import on_demand
    from utils import media_probe_cache

    # Add an episode with an embedded .srt track alongside existing S01E02 (embedded .ass track)
    od_env["add_episode"](7, tracks=[ENG_SRT_TRACK])

    probe_calls = []
    enqueue_track_calls = []
    probe_and_enqueue_calls = []

    real_get_or_probe = media_probe_cache.get_or_probe_tracks
    real_enqueue_track = MediaSyncEngine._enqueue_extraction_track
    real_probe_and_enqueue = MediaSyncEngine._probe_and_enqueue_extraction

    def tracked_get_or_probe(*args, **kwargs):
        probe_calls.append(Path(args[0]).name)
        return real_get_or_probe(*args, **kwargs)

    def tracked_enqueue_track(self, *args, **kwargs):
        enqueue_track_calls.append(args[1] if len(args) > 1 else kwargs.get("episode_name"))
        return real_enqueue_track(self, *args, **kwargs)

    def tracked_probe_and_enqueue(self, *args, **kwargs):
        probe_and_enqueue_calls.append(args[1] if len(args) > 1 else kwargs.get("episode_name"))
        return real_probe_and_enqueue(self, *args, **kwargs)

    monkeypatch.setattr(media_probe_cache, "get_or_probe_tracks", tracked_get_or_probe)
    monkeypatch.setattr(MediaSyncEngine, "_enqueue_extraction_track", tracked_enqueue_track)
    monkeypatch.setattr(MediaSyncEngine, "_probe_and_enqueue_extraction", tracked_probe_and_enqueue)

    response = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[2, 7])
    )
    assert _states(response) == {"S01E02": ("extracting", None), "S01E07": ("extracting", None)}

    # Each episode was probed exactly once (during inspect), never a second time in _route_to_pipeline
    assert Counter(probe_calls) == Counter({"Severance.S01E02.mkv": 1, "Severance.S01E07.mkv": 1})
    assert set(enqueue_track_calls) == {"S01E02", "S01E07"}
    assert probe_and_enqueue_calls == []

    # Verify queued extraction jobs for both .ass and .srt tracks match _probe_and_enqueue_extraction output
    queue = od_env["queue"]
    ass_job = _options(queue.find_item("Severance", "S01E02", "", KIND_EXTRACTION))
    srt_job = _options(queue.find_item("Severance", "S01E07", "", KIND_EXTRACTION))

    assert ass_job["stream_index"] == 2
    assert ass_job["output_format"] == "ass"
    assert ass_job["track"]["codec"] == "ass"
    assert len(ass_job["candidates"]) == 1
    assert ass_job["translate_after"]["lang"] == ""

    assert srt_job["stream_index"] == 4
    assert srt_job["output_format"] == "srt"
    assert srt_job["track"]["codec"] == "subrip"
    assert len(srt_job["candidates"]) == 1
    assert srt_job["translate_after"]["lang"] == ""

    # Compare against fallback _probe_and_enqueue_extraction when pre-probed track metadata is missing
    config = storage.load_global_config()
    engine = on_demand._engine(config)
    unit = on_demand._Unit(
        episode_name="S01E07", season=1, episode=7, title="Episode 7",
        has_file=True,
        import_metadata={"arr_sonarr_episode_id": 107, "episode_title": "Episode 7", "season": 1, "episode": 7},
        raw_media_path="/remote/Severance/Season 01/Severance.S01E07.mkv",
    )
    fallback_entry = {"episode_name": "S01E07", "season": 1, "episode": 7, "title": "Episode 7"}
    fallback_info = {"embedded_source": True, "source_choice": None, "candidates": None, "reason": None}
    translation_opts = dict(srt_job["translate_after"]["options"])

    routed = await on_demand._route_to_pipeline(
        engine, config, "Severance", unit,
        str(od_env["season_dir"] / "Severance.S01E07.mkv"),
        fallback_info, "", translation_opts, SyncResult(), PRIORITY_MANUAL, fallback_entry,
    )
    assert routed["initial_state"] == "extracting"
    assert probe_and_enqueue_calls == ["S01E07"]

    fallback_job = _options(queue.find_item("Severance", "S01E07", "", KIND_EXTRACTION))
    assert fallback_job == srt_job


# ---------------------------------------------------------------------------
# Batched status / lookup queries and equivalence
# ---------------------------------------------------------------------------

def _capture_sql(monkeypatch):
    """Capture every SQL statement executed via TranslationQueue._conn and on_demand_store._connect."""
    import contextlib
    from utils import on_demand_store

    statements = []
    real_tq_conn = TranslationQueue._conn
    real_store_connect = on_demand_store._connect

    def _record(sql):
        normalized = " ".join(str(sql).split())
        if normalized.upper().startswith(("BEGIN", "COMMIT", "ROLLBACK", "PRAGMA")):
            return
        statements.append(normalized)

    @contextlib.contextmanager
    def traced_tq_conn(self):
        with real_tq_conn(self) as conn:
            conn.set_trace_callback(_record)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)

    def traced_store_connect():
        conn = real_store_connect()
        conn.set_trace_callback(_record)
        return conn

    monkeypatch.setattr(TranslationQueue, "_conn", traced_tq_conn)
    monkeypatch.setattr(on_demand_store, "_connect", traced_store_connect)
    return statements


def _unbatched_render(record):
    """Reference render using direct per-episode _live_state(..., snapshot=None)."""
    from services import on_demand

    queue = TranslationQueue(paths.DB_FILE)
    request_cancelled = bool(record.get("cancelled_at"))
    raw_episodes = record.get("episodes") or []
    episodes = []
    aggregated_logs = []
    multi = len(raw_episodes) > 1
    for entry in raw_episodes:
        live = on_demand._live_state(
            queue,
            record["project_name"],
            entry,
            record.get("lang_key") or "",
            request_cancelled=request_cancelled,
            snapshot=None,
        )
        ep_row = {
            "episode_name": entry["episode_name"],
            "season": entry.get("season"),
            "episode": entry.get("episode"),
            "title": entry.get("title"),
            "retranslate": bool(entry.get("retranslate")),
            **live,
        }
        episodes.append(ep_row)
        for line in ep_row.get("logs") or []:
            aggregated_logs.append(f"[{entry['episode_name']}] {line}" if multi else line)
    states = [e["state"] for e in episodes]
    if request_cancelled and not any(s in on_demand.ACTIVE_STATES for s in states):
        status = "cancelled"
    else:
        status = on_demand._rollup(states)
    stage = on_demand._detailed_stage(status, states)
    last_error = next(
        (
            e.get("last_error") or (e.get("detail") if e.get("state") == "failed" else None)
            for e in episodes
            if e.get("last_error") or e.get("state") == "failed"
        ),
        None,
    )
    return {
        "id": record["id"],
        "created_at": record["created_at"],
        "cancelled_at": record.get("cancelled_at"),
        "requested_by": record.get("requested_by"),
        "client": record.get("client"),
        "client_ref": record.get("client_ref"),
        "media_type": record["media_type"],
        "title": record["title"],
        "year": record.get("year"),
        "project_name": record["project_name"],
        "language": record["language"],
        "retranslate": any(e.get("retranslate") for e in raw_episodes),
        "status": status,
        "stage": stage,
        "progress": on_demand._overall_progress(status, episodes),
        "last_error": last_error,
        "error": last_error,
        "logs": aggregated_logs[-50:],
        "summary": dict(Counter(states)),
        "throughput": on_demand.throughput() if status == "in_progress" else {"reason": None, "paused_until": None},
        "episodes": episodes,
    }


def test_batched_list_and_get_request_equivalence_and_constant_queries(od_env, monkeypatch):
    from datetime import datetime, timezone
    from services import on_demand
    from utils import on_demand_store
    from utils.jobs_manager import JobStatus, jobs
    from utils.translation_queue import PRIORITY_BACKLOG, PRIORITY_HIGH, PRIORITY_RUN_NOW

    queue = od_env["queue"]

    # Seed background pending items across priorities and equal timestamps to exercise ahead ordering & rowid tie-break
    with queue._conn() as conn:
        bg_rows = [
            ("bg-rn-1", "OtherShow", "S01E01", PRIORITY_RUN_NOW, "queued", "2026-01-01T00:00:00+00:00"),
            ("bg-m-1", "OtherShow", "S01E02", PRIORITY_MANUAL, "pending", "2026-01-01T00:00:05+00:00"),
            ("bg-m-2", "OtherShow", "S01E03", PRIORITY_MANUAL, "pending", "2026-01-01T00:00:05+00:00"),
            ("bg-h-1", "OtherShow", "S01E04", PRIORITY_HIGH, "pending", "2026-01-01T00:00:01+00:00"),
        ]
        for rid, proj, ep, prio, st, created in bg_rows:
            conn.execute(
                "INSERT INTO translation_queue "
                "(id, project_name, episode_name, priority, status, created_at, kind, lang) "
                "VALUES (?, ?, ?, ?, ?, ?, 'translation', '')",
                (rid, proj, ep, prio, st, created),
            )

        # Project "Alpha" (mixed casing in request vs queue to test COLLATE NOCASE)
        # S01E01: queued (same timestamp as bg-m-1/bg-m-2 -> rowid tie-break) + job_history fallback logs
        # S01E02: postponed + inline logs
        # S01E03: extracting (running) + live jobs_manager logs
        # S01E04: translating (running) + live jobs_manager progress & logs
        # S01E05: completed with target on disk + job_history fallback logs
        # S01E06: failed with error
        # S01E07: cancelled
        # S01E08: retranslate with old completed row before requested_at -> treated as still queued (no tr)
        # S01E09: retranslate unavailable -> short-circuited
        alpha_rows = [
            ("a-e1", "Alpha", "S01E01", PRIORITY_MANUAL, "pending", "2026-01-01T00:00:05+00:00", None, None, None, "translation", ""),
            ("a-e2", "Alpha", "S01E02", PRIORITY_BACKLOG, "postponed", "2026-01-01T00:00:06+00:00", None, "rate limited", json.dumps(["inline-1", "inline-2"]), "translation", ""),
            ("a-e3-ex", "Alpha", "S01E03", PRIORITY_MANUAL, "running", "2026-01-01T00:00:07+00:00", None, None, None, "extraction", ""),
            ("a-e4", "Alpha", "S01E04", PRIORITY_MANUAL, "running", "2026-01-01T00:00:08+00:00", None, None, None, "translation", ""),
            ("a-e5", "Alpha", "S01E05", PRIORITY_MANUAL, "completed", "2026-01-01T00:00:09+00:00", "2026-01-01T00:05:00+00:00", None, None, "translation", ""),
            ("a-e6", "Alpha", "S01E06", PRIORITY_MANUAL, "failed", "2026-01-01T00:00:10+00:00", None, "Model failed\ntraceback", None, "translation", ""),
            ("a-e7", "Alpha", "S01E07", PRIORITY_MANUAL, "cancelled", "2026-01-01T00:00:11+00:00", None, None, None, "translation", ""),
            ("a-e8", "Alpha", "S01E08", PRIORITY_MANUAL, "completed", "2026-01-01T00:00:01+00:00", "2026-01-01T00:01:00+00:00", None, None, "translation", ""),
        ]
        for rid, proj, ep, prio, st, created, completed, err, logs_json, kind, lang in alpha_rows:
            opts = json.dumps({"translate_after": {"lang": ""}}) if kind == "extraction" else "{}"
            conn.execute(
                "INSERT INTO translation_queue "
                "(id, project_name, episode_name, priority, status, created_at, completed_at, last_error, logs, options, kind, lang) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, proj, ep, prio, st, created, completed, err, logs_json, opts, kind, lang),
            )

        # Fallback job_history logs for a-e1 and a-e5
        now_iso = datetime.now(timezone.utc).isoformat()
        for jid, log_lines in (
            ("bg_a-e1", [f"hist-e1-{i}" for i in range(25)]),
            ("bg_a-e5", ["hist-e5-done"]),
        ):
            conn.execute(
                "INSERT INTO job_history (id, job_type, project_name, episode_name, status, created_at, logs) "
                "VALUES (?, 'translation', 'Alpha', 'S01E01', 'completed', ?, ?)",
                (jid, now_iso, json.dumps(log_lines)),
            )
        conn.commit()

    # Episode metadata for completed S01E05 and retranslate S01E08
    storage.create_project("Alpha", {"show_name": "Alpha", "target_language": "Greek"})
    storage.episode_dir("Alpha", "S01E05").mkdir(parents=True, exist_ok=True)
    storage.save_episode("Alpha", "S01E05", [], {"arr_has_target": True, "arr_target_path": "/media/Alpha.S01E05.el.srt"})
    storage.episode_dir("Alpha", "S01E08").mkdir(parents=True, exist_ok=True)
    storage.save_episode("Alpha", "S01E08", [], {"arr_has_target": True, "arr_target_path": "/media/Alpha.S01E08.el.srt"})

    # Live jobs_manager entries for a-e3-ex and a-e4
    for jid, prog, log_msg in (("bg_a-e3-ex", 42.0, "extracting track 2"), ("bg_a-e4", 67.0, "translating chunk 3")):
        jobs[jid] = JobStatus(id=jid, status="running", progress=prog, logs=[log_msg])

    try:
        rec1 = on_demand_store.create({
            "id": "req-alpha-mixed",
            "media_type": "series",
            "title": "Alpha",
            "project_name": "alpha",  # lowercase to verify COLLATE NOCASE
            "language": "el",
            "lang_key": "",
            "episodes": [
                {"episode_name": "s01e01", "season": 1, "episode": 1, "initial_state": "queued"},
                {"episode_name": "S01E02", "season": 1, "episode": 2, "initial_state": "queued"},
                {"episode_name": "S01E03", "season": 1, "episode": 3, "initial_state": "extracting"},
                {"episode_name": "S01E04", "season": 1, "episode": 4, "initial_state": "queued"},
                {"episode_name": "S01E05", "season": 1, "episode": 5, "initial_state": "queued"},
                {"episode_name": "S01E06", "season": 1, "episode": 6, "initial_state": "queued"},
                {"episode_name": "S01E07", "season": 1, "episode": 7, "initial_state": "queued"},
                {
                    "episode_name": "S01E08", "season": 1, "episode": 8,
                    "initial_state": "queued", "retranslate": True, "requested_at": "2026-01-01T00:10:00+00:00",
                },
                {
                    "episode_name": "S01E09", "season": 1, "episode": 9,
                    "initial_state": "unavailable", "detail": "no_source_language", "retranslate": True,
                },
            ],
        })

        # Create 10 more active requests with 10 queued episodes each so query count scales O(1) not O(N)
        extra_records = []
        for r_idx in range(10):
            proj = f"Show{r_idx}"
            eps = []
            for e_idx in range(1, 11):
                ep_name = f"S01E{e_idx:02d}"
                queue.enqueue(proj, ep_name, PRIORITY_MANUAL)
                eps.append({"episode_name": ep_name, "season": 1, "episode": e_idx, "initial_state": "queued"})
            extra_records.append(on_demand_store.create({
                "id": f"req-show-{r_idx}",
                "media_type": "series",
                "title": proj,
                "project_name": proj,
                "language": "el",
                "lang_key": "",
                "episodes": eps,
            }))

        # Track throughput() calls
        throughput_calls = []
        real_throughput = on_demand.throughput

        def spy_throughput():
            val = real_throughput()
            throughput_calls.append(val)
            return val

        monkeypatch.setattr(on_demand, "throughput", spy_throughput)

        # 1. list_requests(): constant SQLite query count and throughput() called at most once
        sql_log = _capture_sql(monkeypatch)
        batched_list = on_demand.list_requests(limit=50)
        list_queries = list(sql_log)

        assert len(batched_list) == 11
        # 1 on_demand_requests + 1 translation_queue + 1 ahead + 1 job_history = 4 queries for 109 episodes!
        assert len(list_queries) == 4, f"Expected 4 queries, got {len(list_queries)}: {list_queries}"
        assert len(throughput_calls) == 1, f"Expected throughput() once, got {len(throughput_calls)}"

        # Verify exact payload equivalence against unbatched per-episode rendering
        all_records = on_demand_store.list_recent(50)
        expected_list = [_unbatched_render(r) for r in all_records]
        assert batched_list == expected_list

        # Spot-check key fields on the mixed-state request
        alpha_out = next(r for r in batched_list if r["id"] == rec1["id"])
        ep_by_name = {e["episode_name"]: e for e in alpha_out["episodes"]}
        assert ep_by_name["s01e01"]["state"] == "queued"
        assert ep_by_name["s01e01"]["ahead"] == 3  # bg-rn-1, bg-m-1, bg-m-2
        assert ep_by_name["s01e01"]["queue_position"] == 4
        assert len(ep_by_name["s01e01"]["logs"]) == 20
        assert ep_by_name["s01e01"]["logs"][-1] == "hist-e1-24"
        assert ep_by_name["S01E02"]["state"] == "queued"
        assert ep_by_name["S01E02"]["detail"] == "postponed"
        assert ep_by_name["S01E02"]["logs"] == ["inline-1", "inline-2"]
        assert ep_by_name["S01E03"]["state"] == "extracting"
        assert ep_by_name["S01E03"]["progress"] == 42
        assert ep_by_name["S01E04"]["state"] == "translating"
        assert ep_by_name["S01E04"]["progress"] == 67
        assert ep_by_name["S01E05"]["state"] == "completed"
        assert ep_by_name["S01E05"]["logs"] == ["hist-e5-done"]
        assert ep_by_name["S01E06"]["state"] == "failed"
        assert ep_by_name["S01E07"]["state"] == "cancelled"
        assert ep_by_name["S01E08"]["state"] == "queued"  # old completed row ignored for retranslate
        assert ep_by_name["S01E09"]["state"] == "unavailable"

        # 2. get_request(): constant SQLite query count and exact equivalence
        sql_log.clear()
        batched_one = on_demand.get_request(rec1["id"])
        get_queries = list(sql_log)
        assert len(get_queries) == 4, f"Expected 4 queries for get_request, got {len(get_queries)}: {get_queries}"
        assert batched_one == _unbatched_render(rec1)
    finally:
        for jid in ("bg_a-e3-ex", "bg_a-e4"):
            jobs.pop(jid, None)


@pytest.mark.asyncio
async def test_lookup_uses_single_project_snapshot_without_ahead_or_job_history(od_env, monkeypatch):
    from services import on_demand

    # Add episodes 7..16 so lookup inspects 15 downloaded episodes
    for n in range(7, 17):
        od_env["add_episode"](n, "en")

    # Queue several episodes so _live_state hits pending/running/completed paths
    queue = od_env["queue"]
    for ep in ("S01E01", "S01E07", "S01E08", "S01E09", "S01E10"):
        queue.enqueue("Severance", ep, PRIORITY_MANUAL)
    running_row = queue.find_item("Severance", "S01E07", "", KIND_TRANSLATION)
    queue.update_status(running_row["id"], status="running")

    # Reference lookup without snapshot (unbatched _live_state)
    real_live_state = on_demand._live_state
    monkeypatch.setattr(
        on_demand,
        "_live_state",
        lambda q, p, e, lk, **kw: real_live_state(q, p, e, lk, request_cancelled=kw.get("request_cancelled", False), snapshot=None),
    )
    expected = await on_demand.lookup(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1))
    monkeypatch.setattr(on_demand, "_live_state", real_live_state)

    sql_log = _capture_sql(monkeypatch)
    actual = await on_demand.lookup(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1))

    assert actual == expected
    assert len(sql_log) == 1, f"Expected 1 SQLite query in lookup(), got {len(sql_log)}: {sql_log}"
    assert "job_history" not in sql_log[0].lower()
    assert "ORDER BY" not in sql_log[0].upper()


def test_batched_snapshot_chunks_over_500_ids_and_handles_missing_history_and_ahead_failure(od_env, monkeypatch):
    from services import on_demand
    from utils import on_demand_store

    queue = od_env["queue"]

    # Insert 520 queued items for one project to exercise >500 chunking on job_history IN clause
    with queue._conn() as conn:
        for i in range(520):
            conn.execute(
                "INSERT INTO translation_queue "
                "(id, project_name, episode_name, priority, status, created_at, kind, lang) "
                "VALUES (?, 'BigShow', ?, ?, 'pending', ?, 'translation', '')",
                (f"big-{i:04d}", f"S01E{i:04d}", PRIORITY_MANUAL, f"2026-01-01T00:00:{i // 60:02d}.{i % 60:02d}+00:00"),
            )
        conn.commit()

    rec = on_demand_store.create({
        "id": "req-big",
        "media_type": "series",
        "title": "BigShow",
        "project_name": "BigShow",
        "language": "el",
        "lang_key": "",
        "episodes": [{"episode_name": f"S01E{i:04d}", "season": 1, "episode": i, "initial_state": "queued"} for i in range(520)],
    })

    sql_log = _capture_sql(monkeypatch)
    rendered = on_demand.get_request(rec["id"])
    assert len(rendered["episodes"]) == 520
    assert rendered["episodes"][0]["ahead"] == 0
    assert rendered["episodes"][519]["ahead"] == 519
    # 1 on_demand_requests + 1 translation_queue + 1 ahead + 2 chunked job_history (500 + 20) = 5 queries
    assert len(sql_log) == 5, f"Expected 5 queries (with 2 job_history chunks), got {len(sql_log)}"

    # Graceful fallback when job_history table is missing
    with queue._conn() as conn:
        conn.execute("DROP TABLE job_history")
        conn.commit()
    snap = on_demand._build_render_snapshot(queue, ["BigShow"])
    assert snap.job_history_logs == {}
    assert snap.ahead({"id": "big-0000"}) == 0

    # Graceful None propagation when ahead_by_id is None (simulating ahead query error)
    failed_snap = on_demand._RenderSnapshot(
        items=snap.items,
        ahead_by_id=None,
        job_history_logs={},
        include_ahead=True,
        include_logs=True,
    )
    live = on_demand._live_state(
        queue,
        "BigShow",
        {"episode_name": "S01E0000", "initial_state": "queued"},
        "",
        snapshot=failed_snap,
    )
    assert live["state"] == "queued"
    assert live["ahead"] is None
    assert live["queue_position"] is None


def test_render_snapshot_omits_logs_when_include_logs_false_and_preserves_options(od_env, monkeypatch):
    from services import on_demand

    queue = od_env["queue"]
    tr_id = queue.enqueue("Severance", "S01E01", PRIORITY_MANUAL)
    ext_id = queue.enqueue(
        "Severance",
        "S01E02",
        PRIORITY_MANUAL,
        options={"translate_after": {"lang": ""}},
        kind=KIND_EXTRACTION,
    )
    persisted_logs = json.dumps(["heavy log entry 1", "heavy log entry 2"])
    with queue._conn() as conn:
        conn.execute(
            "UPDATE translation_queue SET logs = ? WHERE id IN (?, ?)",
            (persisted_logs, tr_id, ext_id),
        )
        conn.commit()

    sql_log = _capture_sql(monkeypatch)
    snap_no_logs = on_demand._build_render_snapshot(
        queue,
        ["Severance"],
        include_ahead=False,
        include_logs=False,
    )
    assert len(sql_log) == 1
    assert "SELECT *" not in sql_log[0].upper()
    assert "logs" not in sql_log[0].lower()

    tr_row = snap_no_logs.find_item("Severance", "S01E01", "", KIND_TRANSLATION)
    ext_row = snap_no_logs.find_item("Severance", "S01E02", "", KIND_EXTRACTION)
    assert tr_row is not None and "logs" not in tr_row
    assert ext_row is not None and "logs" not in ext_row
    assert "options" in ext_row
    assert on_demand._chains_to(ext_row, "") is True

    snap_with_logs = on_demand._build_render_snapshot(
        queue,
        ["Severance"],
        include_ahead=False,
        include_logs=True,
    )
    tr_row_full = snap_with_logs.find_item("Severance", "S01E01", "", KIND_TRANSLATION)
    assert tr_row_full is not None and tr_row_full["logs"] == persisted_logs


@pytest.mark.asyncio
async def test_single_pass_sonarr_dir_scan_and_zero_redundant_exists(od_env, monkeypatch):
    """create_request and translate_missing perform 1x Sonarr fetch, 1x dir scan, and 0 redundant Path.exists()."""
    from integrations import media_sync_engine, sonarr
    from integrations.subtitle_scanner import SubtitleScannerService
    from services import on_demand
    from services.autopilot import media_inspect

    season = od_env["season_dir"]
    for ep_num in range(7, 11):
        od_env["add_episode"](ep_num, tracks=[ENG_ASS_TRACK])

    get_episodes_calls = []
    get_episode_files_calls = []
    scan_dir_calls = []
    media_exists_calls = []

    real_get_episodes = sonarr.get_episodes
    real_get_episode_files = sonarr.get_episode_files
    real_scan_directory = SubtitleScannerService.scan_directory
    real_exists = Path.exists
    real_inspect = media_inspect.inspect

    async def tracked_get_episodes(*args, **kwargs):
        get_episodes_calls.append(args)
        return await real_get_episodes(*args, **kwargs)

    async def tracked_get_episode_files(*args, **kwargs):
        get_episode_files_calls.append(args)
        return await real_get_episode_files(*args, **kwargs)

    def tracked_scan_directory(self, dir_path):
        scan_dir_calls.append(dir_path)
        return real_scan_directory(self, dir_path)

    in_inspect = False

    def tracked_exists(self):
        if in_inspect and str(self).startswith(str(season)):
            media_exists_calls.append(str(self))
        return real_exists(self)

    def tracked_inspect(*args, **kwargs):
        nonlocal in_inspect
        in_inspect = True
        try:
            return real_inspect(*args, **kwargs)
        finally:
            in_inspect = False

    monkeypatch.setattr(sonarr, "get_episodes", tracked_get_episodes)
    monkeypatch.setattr(sonarr, "get_episode_files", tracked_get_episode_files)
    monkeypatch.setattr(media_sync_engine, "get_episodes", tracked_get_episodes)
    monkeypatch.setattr(media_sync_engine, "get_episode_files", tracked_get_episode_files)
    monkeypatch.setattr(SubtitleScannerService, "scan_directory", tracked_scan_directory)
    monkeypatch.setattr(Path, "exists", tracked_exists)
    monkeypatch.setattr(media_inspect, "inspect", tracked_inspect)

    def reset():
        get_episodes_calls.clear()
        get_episode_files_calls.clear()
        scan_dir_calls.clear()
        media_exists_calls.clear()

    # 1. Series create_request
    reset()
    req = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1, 2, 7, 8, 9])
    )
    assert len(req["episodes"]) == 5
    assert len(get_episodes_calls) == 1
    assert len(get_episode_files_calls) == 1
    assert len(scan_dir_calls) == 1
    assert media_exists_calls == []

    # 2. Series translate_missing
    monkeypatch.setattr(
        "integrations.sonarr.get_series",
        AsyncMock(return_value={
            "id": 7, "title": "Severance", "year": 2022, "tvdbId": 371980,
            "path": "/remote/Severance", "seriesType": "standard",
        }),
    )
    reset()
    report = await on_demand.translate_missing("Severance", include_imported=False)
    assert report["status"] == "success"
    assert len(get_episodes_calls) == 1
    assert len(get_episode_files_calls) == 1
    assert len(scan_dir_calls) == 1
    assert media_exists_calls == []

    # 3. Movie create_request: 1x scan_directory and 0 redundant Path.exists()
    movie_dir = od_env["tmp"] / "media" / "Inception (2010)"
    movie_dir.mkdir(parents=True, exist_ok=True)
    (movie_dir / "Inception.mkv").write_bytes(b"video")
    (movie_dir / "Inception.en.srt").write_text(SAMPLE_SRT, encoding="utf-8")
    monkeypatch.setattr(
        "integrations.radarr.find_movie_by_tmdb",
        AsyncMock(return_value={
            "id": 42, "title": "Inception", "year": 2010, "tmdbId": 27205,
            "hasFile": True,
            "movieFile": {"path": "/remote/Inception (2010)/Inception.mkv"},
        }),
    )

    def tracked_exists_movie(self):
        if in_inspect and str(self).startswith(str(movie_dir)):
            media_exists_calls.append(str(self))
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", tracked_exists_movie)
    reset()
    movie_req = await on_demand.create_request(
        on_demand.MediaQuery(media_type="movie", tmdb_id=27205)
    )
    assert len(movie_req["episodes"]) == 1
    assert len(scan_dir_calls) == 1
    assert media_exists_calls == []


@pytest.mark.asyncio
async def test_non_default_target_language_skips_duplicate_scan_and_detects_sidecars(od_env, monkeypatch):
    """Requesting a non-default language reuses dir_scan.files without rescanning and ignores default-lang index."""
    from integrations.subtitle_scanner import SubtitleScannerService
    from services import on_demand

    season = od_env["season_dir"]
    # S01E01 has English source + default Greek (.el.srt), NO French (.fr.srt)
    (season / "Severance.S01E01.el.srt").write_text(SAMPLE_SRT, encoding="utf-8")
    # S01E02 has French (.fr.srt) sidecar, NO Greek (.el.srt)
    (season / "Severance.S01E02.fr.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    scan_dir_calls = []
    real_scan_directory = SubtitleScannerService.scan_directory

    def tracked_scan_directory(self, dir_path):
        scan_dir_calls.append((self.target_lang_code, dir_path))
        return real_scan_directory(self, dir_path)

    monkeypatch.setattr(SubtitleScannerService, "scan_directory", tracked_scan_directory)

    req = await on_demand.create_request(
        on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1, episodes=[1, 2], language="fr")
    )
    assert len(scan_dir_calls) == 1
    by_ep = {e["episode_name"]: e for e in req["episodes"]}
    # S01E01 must NOT be falsely reported as available from the Greek (.el) index
    assert by_ep["S01E01"]["state"] == "queued"
    # S01E02 must detect the French (.fr.srt) sidecar in memory from dir_scan.files
    assert by_ep["S01E02"]["state"] == "available"
    assert by_ep["S01E02"]["detail"] == "Severance.S01E02.fr.srt"


def test_media_inspect_dir_files_fast_path_and_exists_fallback(tmp_path, monkeypatch):
    """media_inspect.inspect() skips Path.exists() when media_path is in dir_files and falls back otherwise."""
    from services.autopilot import media_inspect

    video_mkv = tmp_path / "Show.S01E01.mkv"
    video_mkv.write_bytes(b"fake-mkv")
    video_iso = tmp_path / "Show.S01E02.iso"  # unlisted video extension
    video_iso.write_bytes(b"fake-iso")
    missing_mkv = tmp_path / "Show.S01E03.mkv"

    exists_calls = []
    real_exists = Path.exists

    def tracked_exists(self):
        exists_calls.append(str(self))
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", tracked_exists)

    # 1. Present in dir_files -> 0 Path.exists() calls, reachable=True
    exists_calls.clear()
    info = media_inspect.inspect(str(video_mkv), "el", "en", probe=False, dir_files=[video_mkv])
    assert info["reachable"] is True
    assert exists_calls == []

    # 2. Missing from dir_files (e.g. unlisted extension) but exists on disk -> falls back to Path.exists()
    exists_calls.clear()
    info_iso = media_inspect.inspect(str(video_iso), "el", "en", probe=False, dir_files=[video_mkv])
    assert info_iso["reachable"] is True
    assert exists_calls == [str(video_iso)]

    # 3. Missing from dir_files and missing on disk -> falls back to Path.exists(), returns media_unreachable
    exists_calls.clear()
    info_missing = media_inspect.inspect(str(missing_mkv), "el", "en", probe=False, dir_files=[video_mkv])
    assert info_missing["reachable"] is False
    assert info_missing["reason"] == "media_unreachable"
    assert exists_calls == [str(missing_mkv)]


@pytest.mark.asyncio
async def test_sync_series_prefetched_none_and_empty_files_preserve_int_p0_01(od_env, monkeypatch):
    """Prefetched episode_files=None or [] skips Sonarr calls while preserving INT-P0-01 pruning safeguards."""
    from integrations import media_sync_engine
    from integrations.media_sync_engine import SyncResult
    from services import on_demand
    from utils import storage
    from utils.srt_parser import parse_srt

    config = storage.load_global_config()
    engine = on_demand._engine(config)

    series_data = {
        "id": 7, "title": "Severance", "year": 2022, "tvdbId": 371980,
        "path": "/remote/Severance", "seriesType": "standard",
    }
    episodes = [{
        "id": 101, "seriesId": 7, "seasonNumber": 1, "episodeNumber": 1,
        "title": "Ep 1", "hasFile": True, "episodeFileId": 201,
    }]

    # Seed project + episode so pruning would delete it if INT-P0-01 did not fire
    storage.create_project("Severance", {"show_name": "Severance", "arr_source": True, "arr_sonarr_id": 7})
    storage.save_original_subtitle("Severance", "S01E01", SAMPLE_SRT)
    storage.save_episode_metadata("Severance", "S01E01", {"arr_source": True})

    get_ep_mock = AsyncMock(side_effect=AssertionError("get_episodes should not be called"))
    get_files_mock = AsyncMock(side_effect=AssertionError("get_episode_files should not be called"))
    monkeypatch.setattr(media_sync_engine, "get_episodes", get_ep_mock)
    monkeypatch.setattr(media_sync_engine, "get_episode_files", get_files_mock)

    # Case A: prefetched episode_files=None (API error)
    res_none = SyncResult()
    await engine._sync_series(
        series_data, "Severance", res_none, storage, parse_srt, {"Severance"},
        episodes=episodes, episode_files=None,
    )
    assert any("returned an error" in w for w in res_none.warnings)
    assert storage.original_subtitle_exists("Severance", "S01E01")

    # Case B: prefetched episode_files=[] with hasFile=True (empty anomaly)
    res_empty = SyncResult()
    await engine._sync_series(
        series_data, "Severance", res_empty, storage, parse_srt, {"Severance"},
        episodes=episodes, episode_files=[],
    )
    assert any("returned 0 files" in w for w in res_empty.warnings)
    assert storage.original_subtitle_exists("Severance", "S01E01")


# ---------------------------------------------------------------------------
# Batched episodes_index reads and batched queue cancellation
# ---------------------------------------------------------------------------

def test_render_snapshot_uses_episodes_index_and_falls_back_when_needed(od_env, monkeypatch):
    from services import on_demand
    from utils import metadata_index, on_demand_store

    queue = od_env["queue"]
    storage.create_project("IndexShow", {"show_name": "IndexShow", "target_language": "Greek"})

    # S01E01: indexed, no target, pending -> must NOT load episode metadata from disk
    storage.episode_dir("IndexShow", "S01E01").mkdir(parents=True, exist_ok=True)
    storage.save_episode("IndexShow", "S01E01", [], {"arr_has_target": False})
    queue.enqueue("IndexShow", "S01E01", PRIORITY_MANUAL)

    # S01E02: indexed, has_target=True but stale fingerprints, pending -> must NOT load from disk
    storage.episode_dir("IndexShow", "S01E02").mkdir(parents=True, exist_ok=True)
    storage.save_episode(
        "IndexShow",
        "S01E02",
        [],
        {
            "arr_has_target": True,
            "arr_sub_fingerprint": "fp-new",
            "arr_translated_from_fingerprint": "fp-old",
            "arr_target_path": "/media/IndexShow.S01E02.el.srt",
        },
    )
    queue.enqueue("IndexShow", "S01E02", PRIORITY_MANUAL)

    # S01E03: indexed, has_target=True fresh, retranslate=True with pending row -> must NOT load from disk
    storage.episode_dir("IndexShow", "S01E03").mkdir(parents=True, exist_ok=True)
    storage.save_episode(
        "IndexShow",
        "S01E03",
        [],
        {
            "arr_has_target": True,
            "arr_sub_fingerprint": "fp-3",
            "arr_translated_from_fingerprint": "fp-3",
            "arr_target_path": "/media/IndexShow.S01E03.el.srt",
        },
    )
    queue.enqueue("IndexShow", "S01E03", PRIORITY_MANUAL)

    # S01E04: indexed, has_target=True fresh, completed -> MUST load from disk for arr_target_path basename
    storage.episode_dir("IndexShow", "S01E04").mkdir(parents=True, exist_ok=True)
    storage.save_episode(
        "IndexShow",
        "S01E04",
        [],
        {
            "arr_has_target": True,
            "arr_sub_fingerprint": "fp-4",
            "arr_translated_from_fingerprint": "fp-4",
            "arr_target_path": "/media/IndexShow.S01E04.el.srt",
        },
    )
    e4_id = queue.enqueue("IndexShow", "S01E04", PRIORITY_MANUAL)
    queue.update_status(e4_id, status="completed")

    # S01E05: unindexed (removed from episodes_index), completed on disk -> MUST fall back to disk
    storage.episode_dir("IndexShow", "S01E05").mkdir(parents=True, exist_ok=True)
    storage.save_episode(
        "IndexShow",
        "S01E05",
        [],
        {
            "arr_has_target": True,
            "arr_target_path": "/media/IndexShow.S01E05.el.srt",
        },
    )
    metadata_index.remove("IndexShow", "S01E05")

    # S01E06: secondary language (fr) stored in arr_targets -> MUST fall back to disk
    storage.episode_dir("IndexShow", "S01E06").mkdir(parents=True, exist_ok=True)
    storage.save_episode(
        "IndexShow",
        "S01E06",
        [],
        {
            "arr_has_target": False,
            "arr_targets": {
                "fr": {
                    "has_target": True,
                    "target_path": "/media/IndexShow.S01E06.fr.srt",
                }
            },
        },
    )

    rec_primary = on_demand_store.create({
        "id": "req-idx-primary",
        "media_type": "series",
        "title": "IndexShow",
        "project_name": "IndexShow",
        "language": "el",
        "lang_key": "",
        "episodes": [
            {"episode_name": "S01E01", "season": 1, "episode": 1, "initial_state": "queued"},
            {"episode_name": "S01E02", "season": 1, "episode": 2, "initial_state": "queued"},
            {
                "episode_name": "S01E03", "season": 1, "episode": 3,
                "initial_state": "queued", "retranslate": True, "requested_at": "2026-01-01T00:10:00+00:00",
            },
            {"episode_name": "S01E04", "season": 1, "episode": 4, "initial_state": "queued"},
            {"episode_name": "S01E05", "season": 1, "episode": 5, "initial_state": "queued"},
        ],
    })
    rec_secondary = on_demand_store.create({
        "id": "req-idx-secondary",
        "media_type": "series",
        "title": "IndexShow",
        "project_name": "IndexShow",
        "language": "fr",
        "lang_key": "fr",
        "episodes": [
            {"episode_name": "S01E06", "season": 1, "episode": 6, "initial_state": "queued"},
        ],
    })

    loaded_episodes = []
    real_load = storage.load_episode_metadata

    def spy_load(project_name, episode_name):
        loaded_episodes.append((project_name, episode_name))
        return real_load(project_name, episode_name)

    monkeypatch.setattr(storage, "load_episode_metadata", spy_load)
    batched = on_demand.list_requests(limit=50)
    monkeypatch.setattr(storage, "load_episode_metadata", real_load)

    # Only completed (S01E04), unindexed (S01E05), and secondary-language (S01E06) touched disk metadata.
    assert loaded_episodes == [
        ("IndexShow", "S01E06"),
        ("IndexShow", "S01E04"),
        ("IndexShow", "S01E05"),
    ] or set(loaded_episodes) == {
        ("IndexShow", "S01E04"),
        ("IndexShow", "S01E05"),
        ("IndexShow", "S01E06"),
    }
    assert len(loaded_episodes) == 3

    # Exact parity with unbatched rendering
    all_records = on_demand_store.list_recent(50)
    expected = [_unbatched_render(r) for r in all_records]
    assert batched == expected

    primary_out = next(r for r in batched if r["id"] == rec_primary["id"])
    by_ep = {e["episode_name"]: e for e in primary_out["episodes"]}
    assert by_ep["S01E01"]["state"] == "queued"
    assert by_ep["S01E02"]["state"] == "queued"
    assert by_ep["S01E03"]["state"] == "queued"
    assert by_ep["S01E04"]["state"] == "completed"
    assert by_ep["S01E04"]["detail"] == "IndexShow.S01E04.el.srt"
    assert by_ep["S01E05"]["state"] == "completed"
    assert by_ep["S01E05"]["detail"] == "IndexShow.S01E05.el.srt"

    secondary_out = next(r for r in batched if r["id"] == rec_secondary["id"])
    assert secondary_out["episodes"][0]["state"] == "completed"
    assert secondary_out["episodes"][0]["detail"] == "IndexShow.S01E06.fr.srt"


def test_metadata_index_get_episode_targets_chunks_over_500_projects(od_env):
    from utils import metadata_index

    projects = [f"ChunkProj{i:04d}" for i in range(520)]
    with metadata_index._conn() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO episodes_index "
            "(project, episode, has_target, translated, src_fp, translated_fp, original_exists, disabled) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, 0)",
            [(p, "S01E01", i % 2, 0, f"src-{i}", f"tr-{i}" if i % 2 else None) for i, p in enumerate(projects)],
        )
        conn.commit()

    targets = metadata_index.get_episode_targets_by_projects(projects)
    assert len(targets) == 520
    assert targets[("ChunkProj0000", "S01E01")] == (False, "src-0", None)
    assert targets[("ChunkProj0519", "S01E01")] == (True, "src-519", "tr-519")


def test_cancel_request_batches_lookups_commits_and_reuses_mark_cancelled_record(od_env, monkeypatch):
    import contextlib
    from services import on_demand
    from services.agent_task_service import agent_task_service
    from services.background_worker import worker
    from utils import on_demand_store
    from utils.jobs_manager import JobStatus, jobs

    queue = od_env["queue"]
    req_id = "req-batch-cancel-24"
    episodes = []
    owned_ids = []

    # 20 pending translations owned by req_id
    for i in range(1, 21):
        ep = f"S01E{i:02d}"
        item_id = queue.enqueue("BatchShow", ep, PRIORITY_MANUAL, options={"on_demand_request_id": req_id})
        owned_ids.append(item_id)
        episodes.append({"episode_name": ep, "season": 1, "episode": i, "initial_state": "queued"})

    # 1 running translation with live job + agent_task_id
    running_id = queue.enqueue(
        "BatchShow",
        "S01E21",
        PRIORITY_MANUAL,
        options={"on_demand_request_id": req_id, "agent_task_id": "agent-task-21"},
    )
    queue.update_status(running_id, status="running")
    owned_ids.append(running_id)
    episodes.append({"episode_name": "S01E21", "season": 1, "episode": 21, "initial_state": "queued"})

    # 2 pending extractions owned by req_id
    for i in (22, 23):
        ep = f"S01E{i:02d}"
        ex_id = queue.enqueue(
            "BatchShow",
            ep,
            PRIORITY_MANUAL,
            options={"translate_after": {"lang": "", "options": {"on_demand_request_id": req_id}}},
            kind=KIND_EXTRACTION,
        )
        owned_ids.append(ex_id)
        episodes.append({"episode_name": ep, "season": 1, "episode": i, "initial_state": "extracting"})

    # 1 episode owned by a DIFFERENT request (must NOT be cancelled)
    foreign_id = queue.enqueue(
        "BatchShow",
        "S01E24",
        PRIORITY_MANUAL,
        options={"on_demand_request_id": "other-req"},
    )
    episodes.append({"episode_name": "S01E24", "season": 1, "episode": 24, "initial_state": "queued"})

    on_demand_store.create({
        "id": req_id,
        "media_type": "series",
        "title": "BatchShow",
        "project_name": "BatchShow",
        "language": "el",
        "lang_key": "",
        "episodes": episodes,
    })

    # Spy on side effects: jobs_manager, worker.cancel_task, agent_task_service, _changed, on_demand_store.get
    live_job = JobStatus(id=f"bg_{running_id}", status="running")
    jobs[f"bg_{running_id}"] = live_job
    worker_cancelled = []
    agent_cancelled = []
    changed_events = []
    store_get_calls = []

    monkeypatch.setattr(worker, "cancel_task", lambda item_id: worker_cancelled.append(str(item_id)))
    monkeypatch.setattr(agent_task_service, "cancel_agent_task", lambda tid: agent_cancelled.append(tid) or True)

    real_changed = TranslationQueue._changed
    monkeypatch.setattr(
        TranslationQueue,
        "_changed",
        lambda self, reason, **scope: (changed_events.append(reason), real_changed(self, reason, **scope)),
    )

    real_store_get = on_demand_store.get
    monkeypatch.setattr(
        on_demand_store,
        "get",
        lambda rid: (store_get_calls.append(rid), real_store_get(rid))[1],
    )

    # Capture ALL SQL statements including COMMITs on queue + on_demand_store
    selects = []
    commits = []
    real_tq_conn = TranslationQueue._conn
    real_store_connect = on_demand_store._connect

    def _trace(sql):
        norm = " ".join(str(sql).split())
        upper = norm.upper()
        if upper.startswith("SELECT"):
            selects.append(norm)
        elif upper.startswith("COMMIT"):
            commits.append(norm)

    @contextlib.contextmanager
    def traced_tq_conn(self):
        with real_tq_conn(self) as conn:
            conn.set_trace_callback(_trace)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)

    def traced_store_connect():
        conn = real_store_connect()
        conn.set_trace_callback(_trace)
        return conn

    monkeypatch.setattr(TranslationQueue, "_conn", traced_tq_conn)
    monkeypatch.setattr(on_demand_store, "_connect", traced_store_connect)

    try:
        result = on_demand.cancel_request(req_id)
    finally:
        jobs.pop(f"bg_{running_id}", None)

    cancel_selects = list(selects)
    cancel_commits = list(commits)

    assert result is not None
    assert result["cancelled_at"] is not None
    # S01E24 belongs to other-req and stays queued, so the rendered request reports in_progress with 23 cancelled + 1 queued.
    assert result["status"] == "in_progress"
    assert result["summary"] == {"cancelled": 23, "queued": 1}

    # All 23 owned items cancelled; foreign item untouched
    for oid in owned_ids:
        assert queue.get_item(oid)["status"] == "cancelled"
    assert queue.get_item(foreign_id)["status"] == "pending"

    # All runtime side effects fired
    assert live_job.cancelled is True
    assert set(worker_cancelled) == set(owned_ids)
    assert agent_cancelled == ["agent-task-21"]
    assert changed_events == ["cancel"]

    # on_demand_store.get called only for initial lookup + inside mark_cancelled (no redundant 3rd get)
    assert len(store_get_calls) == 2

    # Constant commits (1 cancel_many + 1 mark_cancelled) and bounded selects (not O(N))
    assert len(cancel_commits) == 2, f"Expected 2 commits, got {len(cancel_commits)}: {cancel_commits}"
    assert len(cancel_selects) <= 6, f"Expected <=6 selects for 24-episode cancel, got {len(cancel_selects)}: {cancel_selects}"


def test_cancel_request_secondary_language_cancels_translation_and_extraction_and_cancel_items_prefetch(od_env, monkeypatch):
    from services import on_demand, queue_service
    from services.agent_task_service import agent_task_service
    from utils import on_demand_store

    queue = od_env["queue"]
    req_id = "req-sec-lang-cancel"

    # Secondary-language translation (lang="fr") owned by req_id
    tr_fr = queue.enqueue(
        "SecShow",
        "S01E01",
        PRIORITY_MANUAL,
        lang="fr",
        options={"on_demand_request_id": req_id},
    )
    # Extraction row ALWAYS uses lang="" even for secondary-language requests
    ex_fr = queue.enqueue(
        "SecShow",
        "S01E02",
        PRIORITY_MANUAL,
        lang="",
        options={"translate_after": {"lang": "fr", "options": {"on_demand_request_id": req_id}}},
        kind=KIND_EXTRACTION,
    )
    # Primary-language translation on the same episode owned by another request must stay pending
    tr_primary = queue.enqueue(
        "SecShow",
        "S01E01",
        PRIORITY_MANUAL,
        lang="",
        options={"on_demand_request_id": "primary-req"},
    )

    on_demand_store.create({
        "id": req_id,
        "media_type": "series",
        "title": "SecShow",
        "project_name": "SecShow",
        "language": "fr",
        "lang_key": "fr",
        "episodes": [
            {"episode_name": "S01E01", "season": 1, "episode": 1, "initial_state": "queued"},
            {"episode_name": "S01E02", "season": 1, "episode": 2, "initial_state": "extracting"},
        ],
    })

    res = on_demand.cancel_request(req_id)
    assert res is not None
    assert res["status"] == "cancelled"
    assert queue.get_item(tr_fr)["status"] == "cancelled"
    assert queue.get_item(ex_fr)["status"] == "cancelled"
    assert queue.get_item(tr_primary)["status"] == "pending"

    # Verify queue_service.cancel_items without rows_by_id prefetches options and cancels agent workspace
    agent_id = queue.enqueue(
        "SecShow",
        "S01E03",
        PRIORITY_MANUAL,
        options={"agent_task_id": "agent-prefetch-3"},
    )
    queue.update_status(agent_id, status="running")
    closed_tasks = []
    monkeypatch.setattr(agent_task_service, "cancel_agent_task", lambda tid: closed_tasks.append(tid) or True)
    count = queue_service.cancel_items([agent_id], queue=queue)
    assert count == 1
    assert closed_tasks == ["agent-prefetch-3"]
    assert queue.get_item(agent_id)["status"] == "cancelled"


@pytest.mark.asyncio
async def test_lookup_resolves_mapped_paths_via_dir_scan_cache_without_os_path_exists(od_env, monkeypatch):
    import os
    from integrations.path_resolver import PathResolver
    from services import on_demand

    media_root = od_env["tmp"] / "media"
    season1 = od_env["season_dir"]
    season2 = media_root / "Severance" / "Season 02"
    season2.mkdir(parents=True)

    probe_cache = {}
    episodes = []
    files = []

    def add_ep(season_num: int, ep_num: int, season_dir: Path, sidecars=(), tracks=()):
        stem = f"Severance.S{season_num:02d}E{ep_num:02d}"
        (season_dir / f"{stem}.mkv").write_bytes(b"\x1aE\xdf\xa3")
        for suffix in sidecars:
            (season_dir / f"{stem}.{suffix}").write_text(SAMPLE_SRT, encoding="utf-8")
        probe_cache[f"{stem}.mkv"] = [dict(t) for t in tracks]
        file_id = season_num * 1000 + ep_num
        episodes.append({
            "id": file_id,
            "seriesId": 7,
            "seasonNumber": season_num,
            "episodeNumber": ep_num,
            "title": f"S{season_num}E{ep_num}",
            "hasFile": True,
            "episodeFileId": file_id,
        })
        files.append({
            "id": file_id,
            "path": f"/remote/Severance/Season {season_num:02d}/{stem}.mkv",
        })

    # Season 1: mix of source sidecar, dual-format target sidecars (.srt + .ass), target-only + embedded source, embedded-only
    add_ep(1, 1, season1, sidecars=("en.srt",))
    add_ep(1, 2, season1, sidecars=("el.srt", "el.ass"))
    add_ep(1, 3, season1, sidecars=("el.srt",), tracks=[ENG_ASS_TRACK])
    add_ep(1, 4, season1, tracks=[ENG_ASS_TRACK])
    # Season 2: 4 episodes across a second season folder
    add_ep(2, 1, season2, sidecars=("el.srt",))
    add_ep(2, 2, season2, sidecars=("en.srt",))
    add_ep(2, 3, season2, sidecars=("el.ass",))
    add_ep(2, 4, season2, sidecars=("en.srt",))

    monkeypatch.setattr("utils.media_probe_cache.get", lambda path, fp, *a, **k: probe_cache.get(Path(path).name))
    for target in ("integrations.sonarr", "integrations.media_sync_engine"):
        monkeypatch.setattr(f"{target}.get_episodes", AsyncMock(return_value=episodes))
        monkeypatch.setattr(f"{target}.get_episode_files", AsyncMock(return_value=files))

    exists_calls = []
    scandir_calls = []
    resolve_calls = []

    real_exists = os.path.exists
    real_scandir = os.scandir
    real_resolve = PathResolver.resolve

    media_root_str = str(media_root)

    def tracked_exists(path):
        path_str = os.fspath(path)
        if media_root_str in path_str:
            exists_calls.append(path_str)
        return real_exists(path)

    def tracked_scandir(path="."):
        if Path(path) in (season1, season2):
            scandir_calls.append(str(path))
        return real_scandir(path)

    def tracked_resolve(self, remote_path):
        resolve_calls.append(remote_path)
        return real_resolve(self, remote_path)

    monkeypatch.setattr(os.path, "exists", tracked_exists)
    monkeypatch.setattr(os, "scandir", tracked_scandir)
    monkeypatch.setattr(PathResolver, "resolve", tracked_resolve)

    # 1. Whole-series lookup (_count): 0 os.path.exists, 0 PathResolver.resolve, 1 scandir per season
    whole = await on_demand.lookup(on_demand.MediaQuery(media_type="series", tvdb_id=371980))
    assert whole["seasons"] == [
        {"season": 1, "episodes": 4, "downloaded": 4, "with_subtitle": 2},
        {"season": 2, "episodes": 4, "downloaded": 4, "with_subtitle": 2},
    ]
    assert exists_calls == []
    assert resolve_calls == []
    assert len(scandir_calls) == 2

    # 2. Season detail lookup (describe): 0 os.path.exists, 0 PathResolver.resolve, 1 scandir
    exists_calls.clear()
    scandir_calls.clear()
    resolve_calls.clear()

    season_res = await on_demand.lookup(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1))
    assert exists_calls == []
    assert resolve_calls == []
    assert len(scandir_calls) == 1

    ep_map = {e["episode_name"]: e for e in season_res["episodes"]}
    assert ep_map["S01E01"]["state"] == "requestable"
    assert ep_map["S01E01"]["source"] == "sidecar"
    # Dual-format .srt + .ass target sidecars preserved
    assert ep_map["S01E02"]["state"] == "available"
    assert ep_map["S01E02"]["origin"] == "other"
    assert ep_map["S01E02"]["detail"] in ("Severance.S01E02.el.srt", "Severance.S01E02.el.ass")
    assert ep_map["S01E02"]["retranslatable"] is False
    # Target-only episode with embedded English track triggers probe_into -> retranslatable True
    assert ep_map["S01E03"]["state"] == "available"
    assert ep_map["S01E03"]["origin"] == "other"
    assert ep_map["S01E03"]["retranslatable"] is True
    assert ep_map["S01E04"]["state"] == "requestable"
    assert ep_map["S01E04"]["source"] == "embedded"


@pytest.mark.asyncio
async def test_lookup_falls_back_to_path_resolver_for_unmapped_missing_and_unc_fallback(od_env, monkeypatch):
    from integrations.path_resolver import PathResolver
    from services import on_demand

    tmp = od_env["tmp"]
    unmapped_dir = tmp / "direct_local" / "Season 01"
    unmapped_dir.mkdir(parents=True)
    unmapped_media = unmapped_dir / "Severance.S01E01.mkv"
    unmapped_media.write_bytes(b"\x1aE\xdf\xa3")
    (unmapped_dir / "Severance.S01E01.el.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    fallback_dir = tmp / "fallback_local" / "Season 01"
    fallback_dir.mkdir(parents=True)
    fallback_media = fallback_dir / "Severance.S01E03.mkv"
    fallback_media.write_bytes(b"\x1aE\xdf\xa3")
    (fallback_dir / "Severance.S01E03.el.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    episodes = [
        _episode(1, file_id=301),  # unmapped path (no prefix match)
        _episode(2, file_id=302),  # mapped path, file missing on disk -> media_unreachable
        _episode(3, file_id=303),  # mapped path missing, UNC-to-local fallback resolves to fallback_media
    ]
    files = [
        {"id": 301, "path": str(unmapped_media)},
        {"id": 302, "path": "/remote/Severance/Season 01/Severance.S01E99.missing.mkv"},
        {"id": 303, "path": "/remote/Severance/Season 01/Severance.S01E03.unc.mkv"},
    ]

    for target in ("integrations.sonarr", "integrations.media_sync_engine"):
        monkeypatch.setattr(f"{target}.get_episodes", AsyncMock(return_value=episodes))
        monkeypatch.setattr(f"{target}.get_episode_files", AsyncMock(return_value=files))

    real_fallback = PathResolver._try_unc_local_fallback

    def fake_unc_fallback(self, path_str):
        if path_str.endswith("Severance.S01E03.unc.mkv"):
            return str(fallback_media)
        return real_fallback(self, path_str)

    monkeypatch.setattr(PathResolver, "_try_unc_local_fallback", fake_unc_fallback)

    # Whole-series (_count): E01 (unmapped) and E03 (fallback) have subtitles, E02 is missing
    whole = await on_demand.lookup(on_demand.MediaQuery(media_type="series", tvdb_id=371980))
    assert whole["seasons"] == [{"season": 1, "episodes": 3, "downloaded": 3, "with_subtitle": 2}]

    # Season detail (describe): exact states and details for all three fallback paths
    season_res = await on_demand.lookup(on_demand.MediaQuery(media_type="series", tvdb_id=371980, season=1))
    ep_map = {e["episode_name"]: e for e in season_res["episodes"]}
    assert ep_map["S01E01"]["state"] == "available"
    assert ep_map["S01E01"]["detail"] == "Severance.S01E01.el.srt"
    assert ep_map["S01E02"]["state"] == "unavailable"
    assert ep_map["S01E02"]["detail"] == "media_unreachable"
    assert ep_map["S01E03"]["state"] == "available"
    assert ep_map["S01E03"]["detail"] == "Severance.S01E03.el.srt"
    assert ep_map["S01E03"]["origin"] == "other"


@pytest.mark.asyncio
async def test_dir_scan_cache_resolve_handles_normcase_case_folding(od_env, monkeypatch):
    import os
    from integrations.path_resolver import PathResolver
    from services import on_demand

    config = storage.load_global_config()
    engine = on_demand._engine(config)

    # Simulate Windows case-folding via os.path.normcase
    monkeypatch.setattr(os.path, "normcase", lambda p: p.lower())
    resolve_calls = []
    monkeypatch.setattr(
        PathResolver,
        "resolve",
        lambda self, p: (resolve_calls.append(p), p)[1],
    )

    cache = on_demand._DirScanCache(engine, "el")
    # Disk has Severance.S01E01.mkv; remote path has different filename casing
    raw_mixed_case = "/remote/Severance/Season 01/severance.s01e01.MKV"

    media_path, dir_index, dir_files = cache.resolve_sync(raw_mixed_case)
    assert media_path.endswith("severance.s01e01.MKV")
    assert dir_index is not None
    assert dir_files is not None
    assert resolve_calls == []

    # Async resolve hits the same cache entry without calling PathResolver.resolve
    media_path_async, dir_index_async, dir_files_async = await cache.resolve(raw_mixed_case)
    assert media_path_async == media_path
    assert dir_index_async is dir_index
    assert dir_files_async is dir_files
    assert resolve_calls == []

