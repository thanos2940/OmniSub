"""Tests for Plan 1: File Safety, Export Unification, Priority/Ignore Enforcement, and Sidecar Filtering."""

from pathlib import Path
from unittest.mock import patch

import pytest

from services.autopilot.media_inspect import find_language_sidecars
from services.disk_sync_service import DiskSyncService
from services.queue_service import enqueue_extraction, enqueue_translation
from services.translation.export_formatter import auto_export_translated_subtitle
from utils import storage
from utils.language_codes import matches_language
from utils.translation_queue import (
    KIND_EXPORT_RETRY,
    KIND_EXTRACTION,
    PRIORITY_BACKLOG,
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PRIORITY_MANUAL,
    PRIORITY_RUN_NOW,
    PRIORITY_SYNC,
    TranslationQueue,
)


def test_enqueue_upgrade_and_base_priority_restore(tmp_path, monkeypatch):
    q = TranslationQueue(tmp_path / "q.db")
    monkeypatch.setattr("services.queue_service.TranslationQueue", lambda: q)
    monkeypatch.setattr("services.queue_service._wake_worker", lambda: None)
    monkeypatch.setattr("services.queue_service._wake_runner", lambda: None)

    storage.create_project("TestPrioProj", {"target_language": "Greek", "translation_priority": "high"})
    # Enqueue automatic sync item -> mapped to PRIORITY_HIGH (-1) with base_priority=2
    item_id = enqueue_translation("TestPrioProj", "S01E01", priority=PRIORITY_SYNC)
    row = q.get_item(item_id)
    assert row["priority"] == PRIORITY_HIGH

    # Manual request on the same pending row upgrades from -1 to PRIORITY_MANUAL (1)
    enqueue_translation("TestPrioProj", "S01E01", priority=PRIORITY_MANUAL)
    assert q.get_item(item_id)["priority"] == PRIORITY_MANUAL

    # Automatic item with base_priority=3 (BACKLOG) restores to 3 when tier returns to normal
    ext_id = enqueue_extraction("TestPrioProj", "S01E02", priority=PRIORITY_BACKLOG, options={"media_path": "/x.mkv"})
    assert q.get_item(ext_id)["priority"] == PRIORITY_HIGH
    q.update_project_priority("TestPrioProj", "normal")
    assert q.get_item(ext_id)["priority"] == PRIORITY_BACKLOG

    # Low tier never downgrades explicit manual priority
    storage.save_project_metadata("TestPrioProj", {"target_language": "Greek", "translation_priority": "low"})
    manual_id = enqueue_translation("TestPrioProj", "S01E03", priority=PRIORITY_MANUAL)
    assert q.get_item(manual_id)["priority"] == PRIORITY_MANUAL

    # Ignored project blocks automatic extraction
    storage.save_project_metadata("TestPrioProj", {"target_language": "Greek", "translation_priority": "ignored"})
    assert enqueue_extraction("TestPrioProj", "S01E04", priority=PRIORITY_SYNC, options={"media_path": "/y.mkv"}) == ""


def test_disk_sync_preserves_cues_and_respects_export_retry(tmp_path, monkeypatch):
    q = TranslationQueue(tmp_path / "q.db")
    monkeypatch.setattr("services.disk_sync_service.TranslationQueue", lambda: q)

    media_dir = tmp_path / "media"
    media_dir.mkdir()
    media_file = media_dir / "Show.S01E01.mkv"
    media_file.write_bytes(b"")
    src_sub = media_dir / "Show.S01E01.en.srt"
    src_sub.write_text("1\n00:00:01,000 --> 00:00:03,000\nHello\n", encoding="utf-8")

    storage.create_project("DiskSafetyProj", {"target_language": "Greek", "arr_path": str(media_dir)})
    cues = [{"index": 1, "timecode": "00:00:01,000 --> 00:00:03,000", "original": "Hello", "translated": "Γεια", "translations": {"el": "Γεια"}}]
    storage.save_episode(
        "DiskSafetyProj",
        "S01E01",
        cues,
        {
            "arr_media_path": str(media_file),
            "arr_sub_path": str(src_sub),
            "arr_has_target": True,
            "arr_target_path": str(media_dir / "Show.S01E01.el.srt"),
            "translated": True,
            "translation_status": "completed",
        },
    )

    # Pending export retry prevents clearing arr_has_target
    q.enqueue("DiskSafetyProj", "S01E01", PRIORITY_SYNC, {"target_path": str(media_dir / "Show.S01E01.el.srt")}, "el", KIND_EXPORT_RETRY)
    svc = DiskSyncService()
    svc.sync_project_disk("DiskSafetyProj")
    meta = storage.load_episode_metadata("DiskSafetyProj", "S01E01")
    assert meta["arr_has_target"] is True

    # Even after export retry completes and target is missing, stored cues are NEVER wiped
    retry_row = q.find_item("DiskSafetyProj", "S01E01", "el", KIND_EXPORT_RETRY)
    q.update_status(retry_row["id"], status="completed")
    svc.sync_project_disk("DiskSafetyProj")
    meta = storage.load_episode_metadata("DiskSafetyProj", "S01E01")
    assert meta["arr_has_target"] is False
    assert meta["arr_target_path"] is None
    saved_cues = storage.load_episode_data("DiskSafetyProj", "S01E01")
    assert saved_cues[0]["translated"] == "Γεια"
    assert saved_cues[0]["translations"]["el"] == "Γεια"


def test_secondary_lang_export_and_sidecar_filtering(tmp_path):
    media_dir = tmp_path / "show"
    media_dir.mkdir()
    storage.save_global_config({"arr_path_mappings": [{"remote": "/media", "local": str(media_dir)}]})
    media_file = media_dir / "Show.S01E01.mkv"
    media_file.write_bytes(b"")

    storage.create_project("SecLangProj", {"target_language": "Greek"})
    storage.save_original_subtitle("SecLangProj", "S01E01", "1\n00:00:01,000 --> 00:00:03,000\nHello\n", "srt")
    rows = [{"index": 1, "timecode": "00:00:01,000 --> 00:00:03,000", "original": "Hello", "translated": "Γεια", "translations": {"el": "Γεια", "es": "Hola"}}]
    ep_meta = {"arr_media_path": str(media_file), "original_filename": "Show.S01E01.en.srt"}
    storage.save_episode("SecLangProj", "S01E01", rows, ep_meta)

    with patch("services.plex_refresh.request_refresh"):
        es_path = auto_export_translated_subtitle("SecLangProj", "S01E01", rows, ep_meta, lang_code="es")
    assert es_path is not None
    assert Path(es_path).name == "Show.S01E01.es.srt"
    assert "Hola" in Path(es_path).read_text(encoding="utf-8-sig")
    assert ep_meta["arr_target_paths"]["es"] == es_path
    assert "arr_target_path" not in ep_meta

    # Sidecar filtering & neutral tags
    (media_dir / "Show.S01E01.en.hi.srt").write_text("hi", encoding="utf-8")
    (media_dir / "Show.S01E01.en.forced.srt").write_text("forced", encoding="utf-8")
    (media_dir / "Show.S01E01.en.signs.ass").write_text("signs", encoding="utf-8")

    assert matches_language("Show.S01E01.en.hi.srt", "Show.S01E01", "en") is True
    assert matches_language("Show.S01E01.en.default.srt", "Show.S01E01", "en") is True
    assert matches_language("Show.S01E01.en.forced.srt", "Show.S01E01", "en") is False

    dialogue_only = find_language_sidecars(str(media_file), "en", include_non_dialogue=False)
    assert len(dialogue_only) == 1 and dialogue_only[0].endswith(".en.hi.srt")
    all_en = find_language_sidecars(str(media_file), "en", include_non_dialogue=True)
    assert len(all_en) == 3
