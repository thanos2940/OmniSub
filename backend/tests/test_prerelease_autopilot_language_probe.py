"""Pre-release fixes: the autopilot follows the configured target language, a failed probe is
retried (never cached as "no tracks"), a video still being written waits, the probe cache
cannot be mutated by callers, and ``write_sidecar`` never writes the target non-atomically.

Offline: reuses the pipeline test environment (fake probes, temp media folder, isolated queue).
"""

import os
import subprocess
import time
from pathlib import Path

import pytest

from integrations import embedded_subs
from services.autopilot import language as ap_language
from services.autopilot import media_inspect
from services.autopilot import pipeline as pipeline_module
from services.autopilot.pipeline import AutopilotPipeline
from services.autopilot.watcher import ArrWatcher
from utils import storage

from test_autopilot_pipeline import (  # noqa: F401  (fixtures)
    GREEK_SRT, SRT, empty_queue, env, play_translation_worker, track,
)

REAL_PROBE = embedded_subs.probe_subtitle_tracks


def _spanish(extra=None):
    cfg = storage.load_global_config() or {}
    cfg.update({"default_target_language": "Spanish", **(extra or {})})
    storage.save_global_config(cfg)


# --- Task 1: target language -------------------------------------------------------

def test_resolvers_read_the_config():
    assert ap_language.default_target({})[0] == "el"
    assert ap_language.default_target({"default_target_language": "Spanish"})[0] == "es"
    assert ap_language.default_target({"default_target_language": "es"})[0] == "es"
    assert ap_language.target(None, {})[0] == "el"
    assert ap_language.target(None, {"default_target_language": "Spanish"})[0] == "es"


def _age_media(item):
    old = time.time() - 120
    os.utime(item["media_path"], (old, old))


def test_expected_outputs_follow_the_target(env):
    item = env.make(sidecars=[(".en.srt", SRT)])
    assert [p.name for p in AutopilotPipeline._expected_outputs(item, {"original_filename": "x.en.ass"})] == [
        "Show.S01E01.el.ass", "Show.S01E01.el.srt"]
    _spanish()
    assert [p.name for p in AutopilotPipeline._expected_outputs(item, {"original_filename": "x.en.ass"}, None, "es")] == [
        "Show.S01E01.es.ass", "Show.S01E01.es.srt"]


def test_original_language_matches_the_target():
    assert ap_language.is_language("Greek", "el")
    assert ap_language.is_language("ελληνικά", "el")
    assert ap_language.is_language("gre", "el")
    assert not ap_language.is_language("Greek", "es")
    assert ap_language.is_language("Spanish", "es")
    assert ap_language.is_language("spa", "es")
    assert not ap_language.is_language("", "es")


@pytest.mark.asyncio
async def test_spanish_sidecar_counts_as_present(env):
    _spanish()
    item = env.make(sidecars=[(".en.srt", SRT), (".es.srt", SRT)])
    _age_media(item)
    done = await env.run(item)
    assert (done["state"], done["reason"]) == ("has_greek", "greek_sidecar")
    assert "Show.S01E01.es.srt" in done["detail"]


@pytest.mark.asyncio
async def test_greek_sidecar_does_not_stand_a_spanish_autopilot_down(env):
    _spanish()
    storage.create_project("Show", {"target_language": "Spanish"})
    item = env.make(sidecars=[(".en.srt", SRT), (".el.srt", GREEK_SRT)])
    _age_media(item)
    routed = await env.run(item)
    assert routed["state"] == "translating"
    play_translation_worker(env, ["Show.S01E01.es.srt"])
    assert await env.pipeline.track_active() == 1
    done = env.store.get(item["id"])
    assert done["state"] == "done" and done["outputs"] == [str(env.media / "Show.S01E01.es.srt")]


@pytest.mark.asyncio
async def test_embedded_spanish_track_counts_and_greek_does_not(env):
    _spanish()
    item = env.make(tracks=[track(2, "subrip", lang="spa"), track(3, "ass")])
    _age_media(item)
    done = await env.run(item)
    assert (done["state"], done["reason"]) == ("has_greek", "embedded_greek_text")

    other = env.make("Show.S01E02.mkv", episode=2, tracks=[track(2, "subrip", lang="ell"), track(3, "ass")])
    _age_media(other)
    assert (await env.run(other))["state"] == "extracting"


@pytest.mark.asyncio
async def test_default_config_still_greek(env):
    item = env.make(sidecars=[(".en.srt", SRT), (".es.srt", SRT)])
    _age_media(item)
    assert (await env.run(item))["state"] == "translating"
    play_translation_worker(env, ["Show.S01E01.el.srt"])
    await env.pipeline.track_active()
    assert env.store.get(item["id"])["outputs"] == [str(env.media / "Show.S01E01.el.srt")]


def test_rename_sidecars_follows_the_target(tmp_path, monkeypatch):
    old, new = tmp_path / "Old.mkv", tmp_path / "New.mkv"
    new.write_bytes(b"x")
    (tmp_path / "Old.es.srt").write_text(SRT)
    (tmp_path / "Old.el.srt").write_text(SRT)
    moved = ArrWatcher.rename_sidecars(str(old), str(new), lang_code="es")
    assert [Path(b).name for _, b in moved] == ["New.es.srt"]
    assert (tmp_path / "Old.el.srt").exists()


# --- Task 2: probe failures and unfinished files --------------------------------------

@pytest.mark.asyncio
async def test_probe_timeout_is_retried_and_never_cached(env, monkeypatch):
    item = env.make()
    old = time.time() - 120
    os.utime(item["media_path"], (old, old))
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", REAL_PROBE)
    puts = []
    monkeypatch.setattr("utils.media_probe_cache.put", lambda *a, **k: puts.append(a))

    def timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)
    monkeypatch.setattr(embedded_subs.subprocess, "run", timeout)

    done = await env.run(item)
    assert done["state"] == "waiting" and done["reason"] == "retry"
    assert "could not probe" in done["detail"]
    assert puts == []
    assert item["media_path"] not in embedded_subs._PROBE_STAT_CACHE

    info = media_inspect.inspect(item["media_path"], probe=True)
    assert info["probe_failed"] and info["reason"] == "probe_failed"


@pytest.mark.asyncio
async def test_probe_that_keeps_failing_parks_the_item_as_failed(env, monkeypatch):
    item = env.make()
    old = time.time() - 120
    os.utime(item["media_path"], (old, old))
    monkeypatch.setattr(pipeline_module, "MEDIA_MISSING_ATTEMPTS", 1)
    monkeypatch.setattr(embedded_subs, "probe_subtitle_tracks", REAL_PROBE)
    monkeypatch.setattr(embedded_subs.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "I/O error"))
    done = await env.run(item)
    assert (done["state"], done["reason"]) == ("failed", "probe_failed")


def test_probe_subtitle_tracks_raises_only_when_asked(tmp_path, monkeypatch):
    video = tmp_path / "v.mkv"
    video.write_bytes(b"x")
    tools = embedded_subs.EmbeddedTools("ffmpeg", "ffprobe")
    monkeypatch.setattr(embedded_subs.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "boom"))
    assert REAL_PROBE(str(video), tools) == []
    with pytest.raises(embedded_subs.ProbeFailed):
        REAL_PROBE(str(video), tools, raise_on_failure=True)
    assert str(video) not in embedded_subs._PROBE_STAT_CACHE


@pytest.mark.asyncio
async def test_fresh_or_empty_video_waits_and_old_one_proceeds(env, monkeypatch):
    monkeypatch.setattr(pipeline_module, "MIN_MEDIA_AGE_SECONDS", 60)
    fresh = env.make(sidecars=[(".en.srt", SRT)])
    done = await env.run(fresh)
    assert done["state"] == "waiting" and "still being written" in done["detail"]

    empty = env.make("Show.S01E02.mkv", episode=2, sidecars=[(".en.srt", SRT)])
    Path(empty["media_path"]).write_bytes(b"")
    old = time.time() - 3600
    os.utime(empty["media_path"], (old, old))
    done = await env.run(empty)
    assert done["state"] == "waiting" and "empty file" in done["detail"]

    settled = env.make("Show.S01E03.mkv", episode=3, sidecars=[(".en.srt", SRT)])
    os.utime(settled["media_path"], (old, old))
    assert (await env.run(settled))["state"] == "translating"


# --- Task 3: cache copies and atomic sidecar writes -------------------------------------

def test_select_track_cannot_mutate_the_probe_cache(tmp_path, monkeypatch):
    video = tmp_path / "v.mkv"
    video.write_bytes(b"x")
    payload = ('{"streams": [{"index": 2, "codec_name": "ass", "tags": {"language": "eng", "title": "Signs"}},'
               ' {"index": 3, "codec_name": "ass", "tags": {"language": "eng", "title": "Full"}}]}')
    monkeypatch.setattr(embedded_subs.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, payload, ""))
    tools = embedded_subs.EmbeddedTools("ffmpeg", "ffprobe")
    embedded_subs._PROBE_STAT_CACHE.pop(str(video), None)
    try:
        first = REAL_PROBE(str(video), tools)
        chosen = embedded_subs.select_track(first, "en", ["signs"])
        assert chosen.index == 3
        assert first[0].penalized and first[0].penalty_reasons  # callers still see the ranking
        second = REAL_PROBE(str(video), tools)  # served from the in-memory cache
        assert [t.index for t in second] == [2, 3]
        assert not any(t.penalized or t.penalty_reasons for t in second)
    finally:
        embedded_subs._PROBE_STAT_CACHE.pop(str(video), None)


def test_write_sidecar_raises_and_leaves_nothing_when_replace_keeps_failing(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def locked(src, dst):
        raise PermissionError("locked")
    monkeypatch.setattr(embedded_subs.os, "replace", locked)
    folder = tmp_path / "media"
    folder.mkdir()
    target = folder / "Show.en.ass"
    with pytest.raises(OSError):
        embedded_subs.write_sidecar(target, "[Script Info]\n")
    assert not target.exists()
    assert list(folder.iterdir()) == []  # no partial target, no temp file


def test_a_file_dated_in_the_future_is_not_held_back(tmp_path, monkeypatch):
    """Clock skew between this machine and the NAS must not park a file until the retries run out."""
    import os
    import time
    from services.autopilot import pipeline
    monkeypatch.setattr(pipeline, "MIN_MEDIA_AGE_SECONDS", 60)
    video = tmp_path / "skewed.mkv"
    video.write_bytes(b"x" * 10)
    ahead = time.time() + 600
    os.utime(video, (ahead, ahead))
    assert pipeline._still_being_written(str(video)) is None
