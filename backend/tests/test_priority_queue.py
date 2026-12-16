import os
import pytest
import shutil
import asyncio
import tempfile
from pathlib import Path
from datetime import datetime, timezone

from utils.translation_queue import (
    TranslationQueue,
    PRIORITY_WEBHOOK,
    PRIORITY_MANUAL,
    PRIORITY_SYNC,
    PRIORITY_BACKLOG
)
from services.queue_service import enqueue_translation

@pytest.fixture
def temp_db():
    import gc
    import time
    # Setup temporary database
    db_fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(db_fd)
    yield Path(db_path)
    # Teardown
    gc.collect()  # Force garbage collection to close any SQLite connections
    for _ in range(5):
        try:
            if os.path.exists(db_path):
                os.unlink(db_path)
            break
        except PermissionError:
            time.sleep(0.1)
    else:
        # If still locked, ignore to prevent failing the test on cleanup
        pass

def test_priority_constants():
    assert PRIORITY_WEBHOOK == 0
    assert PRIORITY_MANUAL == 1
    assert PRIORITY_SYNC == 2
    assert PRIORITY_BACKLOG == 3

def test_queue_ordering(temp_db):
    queue = TranslationQueue(temp_db)
    
    # Enqueue in arbitrary order
    id_backlog = queue.enqueue("ShowA", "Ep4", priority=PRIORITY_BACKLOG)
    id_webhook = queue.enqueue("ShowA", "Ep1", priority=PRIORITY_WEBHOOK)
    id_manual = queue.enqueue("ShowA", "Ep2", priority=PRIORITY_MANUAL)
    id_sync = queue.enqueue("ShowA", "Ep3", priority=PRIORITY_SYNC)
    
    # Retrieve pending tasks
    # claim_next should claim according to priority: Manual (1 -> -2) > Webhook (0) > Sync (2) > Backlog (3)
    claimed_1 = queue.claim_next()
    assert claimed_1["id"] == id_manual
    assert claimed_1["status"] == "running"
    
    claimed_2 = queue.claim_next()
    assert claimed_2["id"] == id_webhook
    assert claimed_2["status"] == "running"
    
    claimed_3 = queue.claim_next()
    assert claimed_3["id"] == id_sync
    assert claimed_3["status"] == "running"
    
    claimed_4 = queue.claim_next()
    assert claimed_4["id"] == id_backlog
    assert claimed_4["status"] == "running"
    
    # Next claim should be None
    assert queue.claim_next() is None

@pytest.mark.asyncio
async def test_atomic_claim_concurrency(temp_db):
    queue = TranslationQueue(temp_db)
    
    # Enqueue multiple items
    item_ids = []
    for i in range(10):
        item_id = queue.enqueue("ShowConcurrency", f"Ep{i}", priority=PRIORITY_MANUAL)
        item_ids.append(item_id)
        
    claimed_items = []
    
    async def worker_task(worker_id):
        # Sleep slightly to stagger workers slightly if needed, or run completely concurrent
        await asyncio.sleep(0.01)
        item = queue.claim_next()
        if item:
            claimed_items.append((worker_id, item["id"]))
            
    # Launch 10 concurrent workers
    tasks = [worker_task(i) for i in range(10)]
    await asyncio.gather(*tasks)
    
    # Verify that:
    # 1. Exactly 10 items were claimed
    assert len(claimed_items) == 10
    
    # 2. Every claimed item is unique (no task double-processed)
    claimed_ids = [item_id for worker, item_id in claimed_items]
    assert len(set(claimed_ids)) == 10
    assert set(claimed_ids) == set(item_ids)

def test_clear_queue(temp_db):
    queue = TranslationQueue(temp_db)
    
    # Enqueue a few items
    id_1 = queue.enqueue("ShowClear", "Ep1", priority=PRIORITY_MANUAL)
    id_2 = queue.enqueue("ShowClear", "Ep2", priority=PRIORITY_MANUAL)
    id_3 = queue.enqueue("ShowClear", "Ep3", priority=PRIORITY_MANUAL)
    
    # Set status
    queue.update_status(id_1, "completed")
    queue.update_status(id_2, "failed")
    queue.update_status(id_3, "pending")
    
    # Clear completed/failed
    cleared = queue.clear()
    assert cleared == 2
    
    # Only pending should remain
    items = queue.get_all()
    assert len(items) == 1
    assert items[0]["id"] == id_3


def test_scan_directory_index(tmp_path):
    from integrations.subtitle_scanner import SubtitleScannerService
    
    # Create mock media files
    video1 = tmp_path / "ShowName.S01E01.mkv"
    video2 = tmp_path / "ShowName.S01E02.mp4"
    video1.touch()
    video2.touch()
    
    # Subtitle files
    sub1_en = tmp_path / "ShowName.S01E01.en.srt"
    sub1_el = tmp_path / "ShowName.S01E01.el.srt"
    sub2_en = tmp_path / "ShowName.S01E02.en.srt"
    sub1_en.touch()
    sub1_el.touch()
    sub2_en.touch()
    
    scanner = SubtitleScannerService(source_lang_code="en", target_lang_code="el")
    
    # Test scan_directory_index
    index = scanner.scan_directory_index(str(tmp_path))
    
    assert "ShowName.S01E01" in index
    assert "ShowName.S01E02" in index
    
    res1 = index["ShowName.S01E01"]
    assert res1.has_source_sub is True
    assert res1.has_target_sub is True
    assert Path(res1.source_sub_path).name == "ShowName.S01E01.en.srt"
    assert Path(res1.target_sub_path).name == "ShowName.S01E01.el.srt"
    
    res2 = index["ShowName.S01E02"]
    assert res2.has_source_sub is True
    assert res2.has_target_sub is False
    assert Path(res2.source_sub_path).name == "ShowName.S01E02.en.srt"
    assert res2.target_sub_path is None
    
    # Test scan_media_file using the index
    res_index = scanner.scan_media_file(str(video1), dir_index=index)
    assert res_index.has_source_sub is True
    assert res_index.has_target_sub is True


def test_scan_directory_index_reduces_os_stat_on_large_dir(tmp_path, monkeypatch):
    from integrations.subtitle_scanner import SubtitleScannerService

    for i in range(100):
        stem = f"ShowName.S01E{i:03d}"
        (tmp_path / f"{stem}.mkv").touch()
        (tmp_path / f"{stem}.en.srt").touch()
        (tmp_path / f"{stem}.el.srt").touch()
    # Unrelated files and a subdirectory that should be skipped before stat/is_file
    for i in range(20):
        (tmp_path / f"poster_{i}.jpg").touch()
        (tmp_path / f"episode_{i}.nfo").touch()
    (tmp_path / "extras").mkdir()

    stat_calls = 0
    real_stat = os.stat

    def counting_stat(*args, **kwargs):
        nonlocal stat_calls
        stat_calls += 1
        return real_stat(*args, **kwargs)

    monkeypatch.setattr(os, "stat", counting_stat)

    scanner = SubtitleScannerService(source_lang_code="en", target_lang_code="el")
    index = scanner.scan_directory_index(str(tmp_path))

    assert len(index) == 100
    assert stat_calls == 0
    sample = index["ShowName.S01E050"]
    assert sample.has_source_sub is True
    assert sample.has_target_sub is True
    assert Path(sample.source_sub_path).name == "ShowName.S01E050.en.srt"
    assert Path(sample.target_sub_path).name == "ShowName.S01E050.el.srt"


def test_scan_directory_reduces_os_stat_on_large_dir(tmp_path, monkeypatch):
    from integrations.subtitle_scanner import SubtitleScannerService

    for i in range(100):
        stem = f"ShowName.S01E{i:03d}"
        (tmp_path / f"{stem}.mkv").touch()
        (tmp_path / f"{stem}.en.srt").touch()
        (tmp_path / f"{stem}.el.srt").touch()
    # Unrelated files and a subdirectory that should be skipped before stat/is_file
    for i in range(20):
        (tmp_path / f"poster_{i}.jpg").touch()
        (tmp_path / f"episode_{i}.nfo").touch()
    (tmp_path / "extras").mkdir()

    stat_calls = 0
    real_stat = os.stat

    def counting_stat(*args, **kwargs):
        nonlocal stat_calls
        stat_calls += 1
        return real_stat(*args, **kwargs)

    monkeypatch.setattr(os, "stat", counting_stat)

    scanner = SubtitleScannerService(source_lang_code="en", target_lang_code="el")
    dir_scan = scanner.scan_directory(str(tmp_path))

    assert dir_scan.accessible is True
    assert len(dir_scan.index) == 100
    assert len(dir_scan.files) == 300
    assert stat_calls == 0
    sample = dir_scan.index["ShowName.S01E050"]
    assert sample.has_source_sub is True
    assert sample.has_target_sub is True
    assert Path(sample.source_sub_path).name == "ShowName.S01E050.en.srt"
    assert Path(sample.target_sub_path).name == "ShowName.S01E050.el.srt"


def test_scan_directory_edge_cases(tmp_path, monkeypatch):
    from integrations.subtitle_scanner import SubtitleScannerService

    scanner = SubtitleScannerService(source_lang_code="en", target_lang_code="el")

    # Passing a file path instead of a directory returns accessible=False
    regular_file = tmp_path / "not_a_dir.mkv"
    regular_file.touch()
    file_scan = scanner.scan_directory(str(regular_file))
    assert file_scan.accessible is False
    assert file_scan.files == []
    assert file_scan.index == {}

    # Symlinked media/subtitles are discovered while broken symlinks are skipped
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real_vid = real_dir / "Show.S01E01.mkv"
    real_sub = real_dir / "Show.S01E01.en.srt"
    real_vid.touch()
    real_sub.touch()

    link_dir = tmp_path / "links"
    link_dir.mkdir()
    os.symlink(real_vid, link_dir / "Show.S01E01.mkv")
    os.symlink(real_sub, link_dir / "Show.S01E01.en.srt")
    os.symlink(tmp_path / "missing_target.mkv", link_dir / "Broken.S01E02.mkv")
    os.symlink(tmp_path / "missing_target.en.srt", link_dir / "Broken.S01E02.en.srt")

    link_scan = scanner.scan_directory(str(link_dir))
    assert link_scan.accessible is True
    assert "Show.S01E01" in link_scan.index
    assert link_scan.index["Show.S01E01"].has_source_sub is True
    assert "Broken.S01E02" not in link_scan.index
    assert len(link_scan.files) == 2

    # PermissionError from os.scandir returns accessible=False
    def deny_scandir(path="."):
        raise PermissionError(f"Permission denied: {path}")

    monkeypatch.setattr(os, "scandir", deny_scandir)
    denied_scan = scanner.scan_directory(str(link_dir))
    assert denied_scan.accessible is False
    assert denied_scan.files == []
    assert denied_scan.index == {}


def test_scan_directory_files_list_every_sidecar_format(tmp_path):
    """``files`` stands in for a directory listing, so it keeps subtitle formats the scanner
    does not index (.vtt, and .ass when include_ass is off); unrelated files stay out."""
    from integrations.subtitle_scanner import SubtitleScannerService

    for name in ("Show.S01E01.mkv", "Show.S01E01.en.srt", "Show.S01E01.el.ass",
                 "Show.S01E01.gr.vtt", "Show.S01E01.el.sub", "Show.S01E01.nfo"):
        (tmp_path / name).touch()

    scanner = SubtitleScannerService(source_lang_code="en", target_lang_code="el", include_ass=False)
    scan = scanner.scan_directory(str(tmp_path))
    names = sorted(p.name for p in scan.files)
    assert names == sorted([
        "Show.S01E01.mkv", "Show.S01E01.en.srt", "Show.S01E01.el.ass",
        "Show.S01E01.gr.vtt", "Show.S01E01.el.sub",
    ])
    # Indexing still covers only the formats this scanner reads.
    assert scan.index["Show.S01E01"].has_target_sub is False


def test_scan_media_file_case_insensitive_dir_index_no_fallback(tmp_path, monkeypatch):
    from integrations.subtitle_scanner import SubtitleScannerService

    (tmp_path / "ShowName.S01E01.mkv").touch()
    (tmp_path / "ShowName.S01E01.en.srt").touch()
    (tmp_path / "ShowName.S01E01.el.srt").touch()

    scanner = SubtitleScannerService(source_lang_code="en", target_lang_code="el")
    index = scanner.scan_directory_index(str(tmp_path))

    def fail_scandir(*args, **kwargs):
        raise AssertionError("scan_media_file should not walk filesystem on case-insensitive dir_index hit")

    monkeypatch.setattr(os, "scandir", fail_scandir)

    res = scanner.scan_media_file(str(tmp_path / "showname.s01e01.mkv"), dir_index=index)
    assert res.has_source_sub is True
    assert res.has_target_sub is True
    assert Path(res.source_sub_path).name == "ShowName.S01E01.en.srt"
    assert Path(res.target_sub_path).name == "ShowName.S01E01.el.srt"


def test_scan_media_file_unreachable_dir_index_no_fallback(tmp_path, monkeypatch):
    from integrations.subtitle_scanner import SubtitleScannerService

    missing_dir = tmp_path / "unreachable_mount"
    scanner = SubtitleScannerService(source_lang_code="en", target_lang_code="el")
    index = scanner.scan_directory_index(str(missing_dir))

    assert index == {}
    assert index.reachable is False

    def fail_scandir(*args, **kwargs):
        raise AssertionError("scan_media_file should not walk filesystem when dir_index is unreachable")

    monkeypatch.setattr(os, "scandir", fail_scandir)

    res = scanner.scan_media_file(str(missing_dir / "Show.S01E01.mkv"), dir_index=index)
    assert res.has_source_sub is False
    assert res.has_target_sub is False
    assert res.source_sub_path is None
    assert res.target_sub_path is None


def test_scan_media_file_unlisted_video_extension_resolved_from_dir_index(tmp_path, monkeypatch):
    from integrations.subtitle_scanner import SubtitleScannerService

    # Unlisted extension (.rmvb) plus expanded indexed extension (.webm)
    unlisted = tmp_path / "ShowName.S01E01.rmvb"
    unlisted.touch()
    (tmp_path / "ShowName.S01E01.en.srt").touch()
    (tmp_path / "ShowName.S01E01.el.srt").touch()

    webm_video = tmp_path / "ShowName.S01E02.webm"
    webm_video.touch()
    (tmp_path / "ShowName.S01E02.en.ass").touch()

    scanner = SubtitleScannerService(source_lang_code="en", target_lang_code="el")
    index = scanner.scan_directory_index(str(tmp_path))

    assert "ShowName.S01E02" in index
    assert index["ShowName.S01E02"].has_source_sub is True
    assert "ShowName.S01E01" not in index

    def fail_scandir(*args, **kwargs):
        raise AssertionError("scan_media_file should resolve unlisted extension from dir_index.subs_by_stem")

    monkeypatch.setattr(os, "scandir", fail_scandir)

    res = scanner.scan_media_file(str(unlisted), dir_index=index)
    assert res.media_path == str(unlisted)
    assert res.has_source_sub is True
    assert res.has_target_sub is True
    assert Path(res.source_sub_path).name == "ShowName.S01E01.en.srt"
    assert Path(res.target_sub_path).name == "ShowName.S01E01.el.srt"


def test_scan_directory_index_stem_ending_in_neutral_tag(tmp_path):
    from integrations.subtitle_scanner import SubtitleScannerService

    video = tmp_path / "Show.S01E01.Clean.mkv"
    video.touch()
    (tmp_path / "Show.S01E01.Clean.en.srt").touch()
    (tmp_path / "Show.S01E01.Clean.el.srt").touch()

    scanner = SubtitleScannerService(source_lang_code="en", target_lang_code="el")
    index = scanner.scan_directory_index(str(tmp_path))

    assert "Show.S01E01.Clean" in index
    res = index["Show.S01E01.Clean"]
    assert res.has_source_sub is True
    assert res.has_target_sub is True
    assert Path(res.source_sub_path).name == "Show.S01E01.Clean.en.srt"
    assert Path(res.target_sub_path).name == "Show.S01E01.Clean.el.srt"


def test_scan_media_file_plain_dict_miss_keeps_fallback_and_symlinks(tmp_path):
    from integrations.subtitle_scanner import SubtitleScannerService

    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real_video = real_dir / "Show.S01E01.mkv"
    real_sub = real_dir / "Show.S01E01.en.srt"
    real_video.touch()
    real_sub.touch()

    link_dir = tmp_path / "links"
    link_dir.mkdir()
    link_video = link_dir / "Show.S01E01.mkv"
    link_sub = link_dir / "Show.S01E01.en.srt"
    os.symlink(real_video, link_video)
    os.symlink(real_sub, link_sub)

    scanner = SubtitleScannerService(source_lang_code="en", target_lang_code="el")

    # Plain dict miss falls back to scanning link_dir and follows symlinks
    res_fallback = scanner.scan_media_file(str(link_video), dir_index={})
    assert res_fallback.has_source_sub is True
    assert Path(res_fallback.source_sub_path) == link_sub

    # scan_directory_index also follows symlinks
    index = scanner.scan_directory_index(str(link_dir))
    assert "Show.S01E01" in index
    assert index["Show.S01E01"].has_source_sub is True
    assert Path(index["Show.S01E01"].source_sub_path) == link_sub


def test_arr_library_cached_stats(monkeypatch, tmp_path):
    import utils.storage as storage
    monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path)
    storage.invalidate_arr_library_cache()
    
    project_name = "TestShow"
    
    # Create the project with initial metadata and custom cached stats
    metadata = {
        "show_name": "Test Show",
        "target_language": "Greek",
        "type": "show",
        "arr_source": True,
        "arr_media_type": "series",
        "arr_total_episodes": 12,
        "arr_translated_episodes": 4,
    }
    storage.create_project(project_name, metadata)
    
    # Verify get_arr_library returns cached stats and doesn't do a manual scan
    library = storage.get_arr_library()
    assert len(library["series"]) == 1
    show = library["series"][0]
    assert show["name"] == project_name
    assert show["episode_count"] == 12
    assert show["translated_count"] == 4
    
    # Now save an episode (which triggers update_project_stats_on_change)
    episode_name = "S01E01"
    storage.save_episode(project_name, episode_name, [{"index": 1, "text": "Hello"}], {
        "arr_has_target": False
    })
    
    # Total episodes becomes max(12, 1) -> 12, translated becomes 0
    library = storage.get_arr_library()
    show = library["series"][0]
    assert show["episode_count"] == 12
    assert show["translated_count"] == 0
    
    # Now save episode metadata marking it as translated
    storage.save_episode_metadata(project_name, episode_name, {
        "arr_has_target": True
    })
    
    # Recalculated stats should update translated to 1
    library = storage.get_arr_library()
    show = library["series"][0]
    assert show["episode_count"] == 12
    assert show["translated_count"] == 1

