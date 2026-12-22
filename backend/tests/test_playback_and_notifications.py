"""1.2.0: translate what people start watching (Plex, Tautulli, Jellyfin, Emby webhooks), notifications to a webhook of
one's own, the .omnisub-skip marker file, and the language code style in subtitle file names. Offline: the queue
lives in the per-test database and HTTP calls are faked."""
import json

import pytest
from fastapi.testclient import TestClient

from main import app
from services import notify_webhook, playback
from utils import paths, skip_marker, storage
from utils.language_codes import file_lang_tag, file_lang_tags, matches_language
from utils.translation_queue import PRIORITY_HIGH, TranslationQueue

SRT = "1\n00:00:01,000 --> 00:00:02,000\nHello.\n"
TOKEN = "t0ken"


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A show with five episodes (S01E01-S01E03, S02E01-S02E02); S01E02 is translated, S02E02 has no source."""
    import services.queue_service as queue_service
    monkeypatch.setattr(queue_service, "TranslationQueue", lambda *a, **k: TranslationQueue(paths.DB_FILE))
    monkeypatch.setattr(queue_service, "_wake_worker", lambda: None)
    monkeypatch.setattr(queue_service, "_wake_runner", lambda: None)
    playback.reset()
    storage.save_global_config({"playback_queue_enabled": True, "playback_queue_ahead": 1, "webhook_secret": TOKEN,
                                "default_target_language": "Greek"})
    media = tmp_path / "media" / "Harbour Lights"
    storage.create_project("Harbour Lights", {"show_name": "Harbour Lights", "target_language": "Greek",
                                              "arr_media_type": "series", "arr_tvdb_id": "4242"})
    for ep in ("S01E01", "S01E02", "S01E03", "S02E01", "S02E02"):
        season = media / f"Season {ep[1:3]}"
        season.mkdir(parents=True, exist_ok=True)
        (season / f"Harbour Lights - {ep}.mkv").write_bytes(b"x")
        if ep != "S02E02":
            storage.save_original_subtitle("Harbour Lights", ep, SRT, f"{ep}.en.srt")
        meta = storage.load_episode_metadata("Harbour Lights", ep) or {}
        meta["arr_media_path"] = str(season / f"Harbour Lights - {ep}.mkv")
        meta["arr_has_target"] = ep == "S01E02"
        storage.save_episode_metadata("Harbour Lights", ep, meta)
    return media


def queued():
    q = TranslationQueue(paths.DB_FILE)
    return {r["episode_name"]: r for r in q.get_all() if r["project_name"] == "Harbour Lights"}


# ------------------------------------------------------------------ payload parsing

PLEX = {"event": "media.play", "Metadata": {"type": "episode", "grandparentTitle": "Harbour Lights",
                                            "parentIndex": 1, "index": 1}}
TAUTULLI = {"event": "playback.start", "media_type": "episode", "show_name": "Harbour Lights",
            "season_num": "1", "episode_num": "1"}
JELLYFIN = {"NotificationType": "PlaybackStart", "ItemType": "Episode", "SeriesName": "Harbour Lights",
            "SeasonNumber": 1, "EpisodeNumber": 1}
EMBY = {"Event": "playback.start", "Item": {"Type": "Episode", "SeriesName": "Harbour Lights",
                                            "ParentIndexNumber": 1, "IndexNumber": 1}}


@pytest.mark.parametrize("source,payload", [("plex", PLEX), ("tautulli", TAUTULLI), ("jellyfin", JELLYFIN), ("emby", EMBY)])
def test_each_server_payload_is_read(source, payload):
    event = playback.parse_event(source, payload)
    assert event["kind"] == "episode" and event["show"] == "Harbour Lights"
    assert (event["season"], event["episode"]) == (1, 1)


def test_stops_pauses_and_music_are_not_playback_starts():
    assert playback.parse_event("plex", {"event": "media.stop", "Metadata": PLEX["Metadata"]}) is None
    assert playback.parse_event("plex", {"event": "media.play", "Metadata": {"type": "track"}}) is None
    assert playback.parse_event("jellyfin", {**JELLYFIN, "NotificationType": "PlaybackStop"}) is None


def test_a_movie_payload_carries_title_year_and_ids():
    event = playback.parse_event("plex", {"event": "media.play", "Metadata": {
        "type": "movie", "title": "Arrival", "year": 2016, "Guid": [{"id": "tmdb://329865"}, {"id": "imdb://tt2543164"}]}})
    assert event == {"kind": "movie", "title": "Arrival", "year": 2016, "ids": {"tmdb": "329865", "imdb": "tt2543164"}}


# ------------------------------------------------------------------ queueing

def test_the_watched_episode_and_the_next_untranslated_one_are_queued_at_the_top(library):
    result = playback.handle("plex", PLEX)
    rows = queued()
    # S01E01 watched (queued); S01E02 is translated, so "next 1" stops there and does not reach S01E03
    assert result["status"] == "ok" and result["queued"] == ["S01E01"]
    assert set(rows) == {"S01E01"} and rows["S01E01"]["priority"] == PRIORITY_HIGH


def test_the_next_episodes_cross_into_the_next_season(library):
    storage.save_global_config({"playback_queue_ahead": 3})
    result = playback.handle("jellyfin", {**JELLYFIN, "SeasonNumber": 1, "EpisodeNumber": 3})
    # S01E03 watched, then S02E01 and S02E02 (no English source: nothing to queue)
    assert result["queued"] == ["S01E03", "S02E01"]


def test_an_episode_already_queued_is_moved_to_the_front_and_repeats_count_once(library):
    from services.queue_service import enqueue_translation
    from utils.translation_queue import PRIORITY_BACKLOG
    item = enqueue_translation("Harbour Lights", "S01E01", PRIORITY_BACKLOG)
    assert queued()["S01E01"]["priority"] == PRIORITY_BACKLOG
    assert playback.handle("emby", EMBY)["moved_up"] == ["S01E01"]
    assert queued()["S01E01"]["id"] == item and queued()["S01E01"]["priority"] == PRIORITY_HIGH
    again = playback.handle("emby", EMBY)   # a second client, or a resume
    assert again["queued"] == [] and again["moved_up"] == []


def test_nothing_happens_when_off_ignored_skip_marked_or_unknown(library):
    storage.save_global_config({"playback_queue_enabled": False})
    assert playback.handle("plex", PLEX)["status"] == "ignored"
    storage.save_global_config({"playback_queue_enabled": True})

    assert playback.handle("plex", {**PLEX, "Metadata": {**PLEX["Metadata"], "grandparentTitle": "Unknown Show"}})["status"] == "ignored"

    (library / skip_marker.MARKER).write_text("")
    result = playback.handle("plex", PLEX)
    assert result["queued"] == [] and result["skipped"] == ["S01E01"]
    (library / skip_marker.MARKER).unlink()

    meta = storage.load_project_metadata("Harbour Lights")
    storage.save_project_metadata("Harbour Lights", {**meta, "translation_priority": "ignored"})
    assert playback.handle("plex", PLEX)["reason"] == "the show is marked Ignored"
    assert queued() == {}


def test_media_already_in_the_target_language_is_left_alone(library):
    meta = storage.load_project_metadata("Harbour Lights")
    storage.save_project_metadata("Harbour Lights", {**meta, "arr_original_language": "Greek"})
    assert playback.handle("plex", PLEX)["reason"] == "the media is already in the target language"


def test_the_show_is_found_by_its_tvdb_id_when_the_title_differs(library):
    payload = {**TAUTULLI, "show_name": "Harbour Lights (UK)", "thetvdb_id": "4242"}
    assert playback.handle("tautulli", payload)["queued"] == ["S01E01"]


def test_the_endpoint_needs_the_token_and_reads_plex_multipart(library):
    client = TestClient(app)
    assert client.post("/api/webhook/plex", data={"payload": json.dumps(PLEX)}).status_code == 401
    resp = client.post(f"/api/webhook/plex?token={TOKEN}", data={"payload": json.dumps(PLEX)})
    assert resp.status_code == 200 and resp.json()["queued"] == ["S01E01"]
    assert client.post(f"/api/webhook/kodi?token={TOKEN}", json={}).status_code == 404
    assert TestClient(app).post(f"/api/webhook/jellyfin?token={TOKEN}", json={"NotificationType": "Test"}).json()["status"] == "ignored"


# ------------------------------------------------------------------ skip marker and "Translate all missing"

def test_the_skip_marker_applies_to_the_season_and_show_folders(library, monkeypatch):
    episode = library / "Season 01" / "Harbour Lights - S01E01.mkv"
    assert skip_marker.marked_folder(str(episode)) is None
    (library / "Season 01" / skip_marker.MARKER).write_text("")
    assert skip_marker.marked_folder(str(episode)) == str(library / "Season 01")
    assert not skip_marker.is_skipped(str(library / "Season 02" / "Harbour Lights - S02E01.mkv"))

    from services.queue_service import enqueue_missing_for_project
    from utils import metadata_index
    monkeypatch.setattr(metadata_index, "is_populated", lambda: False)
    enqueue_missing_for_project("Harbour Lights")
    assert set(queued()) == {"S02E01"}   # S01E01/S01E03 are under the marked season, S01E02 is translated


# ------------------------------------------------------------------ notifications

class FakeResponse:
    status_code = 200


def test_json_and_text_notifications(monkeypatch):
    import ipaddress
    import httpx
    from utils import url_validation

    sent = []
    monkeypatch.setattr(url_validation, "_resolve_host", lambda host, port: [ipaddress.IPv4Address("93.184.216.34")])
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda self, url, **kw: sent.append((url, {**kw, "follow_redirects": self.follow_redirects})) or FakeResponse(),
    )
    cfg = {"notify_webhook_url": "https://hooks.example/omnisub", "notify_webhook_format": "json"}
    assert notify_webhook.send_sync("translation_completed", "Done", "S01E01 is translated", {"show": "X"}, config=cfg)
    body = sent[-1][1]["json"]
    assert body["event"] == "translation_completed" and body["title"] == "Done" and body["details"] == {"show": "X"}
    assert sent[-1][1]["follow_redirects"] is False

    cfg["notify_webhook_format"] = "text"
    assert notify_webhook.send_sync("translation_failed", "Failed", "S01E02 failed", config=cfg)
    kw = sent[-1][1]
    assert kw["content"] == "S01E02 failed".encode() and kw["headers"]["Title"] == "Failed"
    assert kw["follow_redirects"] is False

    assert notify_webhook.send_sync("x", "t", "m", config={}) is False   # none set: nothing sent


def test_the_test_endpoint_sends_to_a_typed_url(monkeypatch, library):
    import ipaddress
    import httpx
    from utils import url_validation

    sent = []
    monkeypatch.setattr(url_validation, "_resolve_host", lambda host, port: [ipaddress.IPv4Address("144.126.249.138")])
    monkeypatch.setattr(httpx.Client, "post", lambda self, url, **kw: sent.append(url) or FakeResponse())
    client = TestClient(app)
    assert client.post("/api/settings/test-notification", json={}).status_code == 400
    assert client.post("/api/settings/test-notification", json={"url": "https://ntfy.sh/t", "format": "text"}).status_code == 200
    assert sent == ["https://ntfy.sh/t"]


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://127.0.0.1:9999/canary",
        "file:///etc/passwd",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://0.0.0.0:8080/hook",
        "http://user:pass@localhost:8080/hook",
    ],
)
def test_test_notification_rejects_disallowed_urls_without_opening_sockets(monkeypatch, library, bad_url):
    import httpx

    called = []
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **kw: called.append((a, kw)) or FakeResponse())
    resp = TestClient(app).post("/api/settings/test-notification", json={"url": bad_url, "format": "json"})
    assert resp.status_code == 400
    assert called == []


def test_test_notification_allows_local_and_lan_webhooks(monkeypatch, library):
    import httpx

    sent = []
    monkeypatch.setattr(httpx.Client, "post", lambda self, url, **kw: sent.append(url) or FakeResponse())
    client = TestClient(app)
    for ok_url in ("http://localhost:8080/notify", "http://192.168.1.50:8080/message"):
        resp = client.post("/api/settings/test-notification", json={"url": ok_url, "format": "json"})
        assert resp.status_code == 200
    assert sent == ["http://localhost:8080/notify", "http://192.168.1.50:8080/message"]


def test_the_notification_url_is_a_masked_secret(library):
    storage.save_global_config({"notify_webhook_url": "https://hooks.example/secret"})
    body = TestClient(app).get("/api/settings").json()
    assert body["notify_webhook_url"] != "https://hooks.example/secret" and body["secrets_set"]["notify_webhook_url"]


# ------------------------------------------------------------------ file name style

def test_language_code_styles():
    assert [file_lang_tag("el", s) for s in ("iso639_1", "iso639_2b", "iso639_2t")] == ["el", "gre", "ell"]
    assert [file_lang_tag("de", s) for s in ("iso639_1", "iso639_2b", "iso639_2t")] == ["de", "ger", "deu"]
    assert file_lang_tag("es", "iso639_2b") == file_lang_tag("es", "iso639_2t") == "spa"
    assert file_lang_tags("el") == {"el", "gre", "ell"}


def test_every_style_is_recognised_so_changing_it_never_retranslates():
    for tag in file_lang_tags("el"):
        assert matches_language(f"Show.S01E01.{tag}.srt", "Show.S01E01", "el")
